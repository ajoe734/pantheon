from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from services.search.filters import SearchCapabilityUnavailableError
from services.search.tests.test_retrieval_eval_minimum_cohort import (
    _install_cited_cohort, _install_meetings, _meeting_request,
)


@pytest.fixture
def client_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("SEARCH_INDEX_STORE_BACKEND", "jsonl")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    from services.search.main import create_app

    def factory(backend):
        return TestClient(create_app(
            index_store_path=tmp_path / "i.jsonl", evidence_store_path=tmp_path / "e.jsonl",
            materialize_store_path=tmp_path / "m.jsonl", pipeline_store_path=tmp_path / "p.jsonl",
            durable_index_only=True, retrieval_backend=backend))
    return factory


def _backend():
    backend = Mock()
    backend.check_health.return_value = {"status": "ok", "backend": "postgres_pgvector"}
    backend.search.return_value = []
    return backend


BODY = {"query": "台積電 法說", "retrieval_mode": "hybrid", "request_id": "r1",
        "caller_decision_type": "cycle_review", "source_event_id": "evt-1",
        "access_context": {"persona_id": "p1", "workspace_id": "w1"}}


def test_every_served_query_is_recorded(client_factory):
    from services.search.filters import SearchAccessContext, SearchRequest

    backend = _backend()
    with client_factory(backend) as client:
        assert client.post("/api/search/query", json=BODY).status_code == 200
    kwargs = backend.record_query.call_args.kwargs
    assert kwargs["query"] == "台積電 法說" and kwargs["retrieval_mode"] == "hybrid"
    assert kwargs["caller_decision_type"] == "cycle_review" and kwargs["source_event_id"] == "evt-1"
    assert kwargs["request_id"] == "r1" and kwargs["latency_ms"] >= 0
    assert isinstance(kwargs["request"], SearchRequest)
    assert isinstance(kwargs["context"], SearchAccessContext)
    assert kwargs["request"].request_id == "r1"
    assert kwargs["request"].query == "台積電 法說"
    assert kwargs["context"].persona_id == "p1" and kwargs["context"].workspace_id == "w1"


def test_log_records_only_gateway_validated_hits(client_factory):
    """A backend candidate with no canonical owner is dropped by the gateway and must not be logged."""
    from services.search.pg_retrieval import RetrievalHitItem
    backend = _backend()
    backend.search.return_value = [RetrievalHitItem(
        id="stale-no-canonical-owner", record_kind="knowledge_object", score=1.0, title="t", search_text="s",
        content_ref=None, citation_label=None, evidence_bundle_id=None, evidence_item_id=None,
        component_scores={}, metadata={}, updated_at=None, ranker_version="postgres-hybrid-v1")]
    with client_factory(backend) as client:
        response = client.post("/api/search/query", json=BODY)
    assert response.status_code == 200 and response.json()["results"] == []
    assert backend.record_query.call_args.kwargs["hits"] == []


def test_query_fails_closed_when_log_unavailable(client_factory):
    backend = _backend()
    backend.record_query.side_effect = RuntimeError("db down")
    with client_factory(backend) as client:
        response = client.post("/api/search/query", json=BODY)
    assert response.status_code == 501
    assert "retrieval_query_log_unavailable" in response.text


class _Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


def test_logged_latency_covers_the_request_from_authentication_to_the_finished_body(tmp_path, monkeypatch):
    """The 2026-12-07 case file timed out at 8 s while the log said 859 ms: time outside the gateway was not counted.

    An injected clock advances 2.0 s in authentication, 0.5 s in the backend search and 1.5 s in the
    capabilities probe that fills the response body; the log write itself (9 s here) is not counted.
    """
    from services.search import main as search_main

    monkeypatch.setenv("SEARCH_INDEX_STORE_BACKEND", "jsonl")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    clock = _Clock()
    backend = Mock()
    backend.search.side_effect = lambda **kwargs: (setattr(clock, "now", clock.now + 0.5), [])[1]
    backend.check_health.side_effect = lambda: (
        setattr(clock, "now", clock.now + 1.5), {"status": "ok", "backend": "postgres_pgvector"})[1]
    backend.record_query.side_effect = lambda **kwargs: setattr(clock, "now", clock.now + 9.0)

    original_auth = search_main._authenticate_search_request

    def slow_auth(authorization, **kwargs):
        clock.now += 2.0
        return original_auth(authorization, **kwargs)

    monkeypatch.setattr(search_main, "_authenticate_search_request", slow_auth)
    app = search_main.create_app(
        index_store_path=tmp_path / "i.jsonl", evidence_store_path=tmp_path / "e.jsonl",
        materialize_store_path=tmp_path / "m.jsonl", pipeline_store_path=tmp_path / "p.jsonl",
        durable_index_only=True, retrieval_backend=backend, clock=clock)
    with TestClient(app) as client:
        backend.check_health.reset_mock()  # app start-up probes are not the query
        clock.now = 500.0
        for path in ("/api/search/query", "/api/search/v2/query"):
            backend.record_query.reset_mock()
            clock.now = 500.0
            assert client.post(path, json=BODY).status_code == 200
            logged = backend.record_query.call_args.kwargs["latency_ms"]
            assert logged == pytest.approx((2.0 + 0.5 + 1.5) * 1000.0), (path, logged)


def test_keyword_terms_are_bounded_with_400_and_forwarded_when_valid(client_factory):
    backend = _backend()
    with client_factory(backend) as client:
        ok = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": ["鴻海", "2317"]})
        assert ok.status_code == 200, ok.text
        assert backend.search.call_args.kwargs["keyword_terms"] == ["鴻海", "2317"]
        assert backend.search.call_args.kwargs["query"] == BODY["query"]
        assert ok.json()["filters_applied"]["keyword_terms"] == ["鴻海", "2317"]

        backend.search.reset_mock()
        absent = client.post("/api/search/v2/query", json=BODY)
        assert absent.status_code == 200 and "keyword_terms" not in backend.search.call_args.kwargs
        assert "keyword_terms" not in absent.json()["filters_applied"]

        sixteen = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": [f"t{i}" for i in range(16)]})
        assert sixteen.status_code == 200
        sixty_four = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": ["字" * 64]})
        assert sixty_four.status_code == 200

        backend.search.reset_mock()
        too_many = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": [f"t{i}" for i in range(17)]})
        too_long = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": ["字" * 65]})
        not_text = client.post("/api/search/v2/query", json={**BODY, "keyword_terms": ["ok", 2317]})
        for refused in (too_many, too_long, not_text):
            assert refused.status_code == 400, refused.text
        assert "at most 16" in too_many.json()["detail"] and "64 characters" in too_long.json()["detail"]
        backend.search.assert_not_called()  # refused before any retrieval work


def test_pg_query_log_private_scope_and_eval_unavailable():
    """Real PostgreSQL: persona-private rows never reach another persona; eval is unavailable <150."""
    import os
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalIndexRecord

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")
    engine = Mock(dimension=1024, model_name="test-model")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()
    vector = [1.0] + [0.0] * 1023
    engine.embed_query.return_value = vector
    import uuid
    rid = f"qlog-{uuid.uuid4().hex}"
    tenant = "qlog-tenant"
    backend.upsert_documents([RetrievalIndexRecord(
        id="qlog-private", record_kind="knowledge_object", tenant_id=tenant, persona_id="owner",
        title="私有備忘", search_text="私有 備忘 台積電", embedding=vector)])
    try:
        owner = SearchAccessContext(tenant_id=tenant, persona_id="owner")
        hits = backend.search("台積電", context=owner, mode="hybrid")
        assert [h.id for h in hits] == ["qlog-private"]
        backend.record_query(context=owner, request_id=rid, query="台積電", retrieval_mode="hybrid",
                             hits=hits, latency_ms=3.0, caller_decision_type="cycle_review", source_event_id="e1")
        assert rid in [r["request_id"] for r in backend.list_query_log(owner)]
        assert rid not in [r["request_id"] for r in backend.list_query_log(SearchAccessContext(tenant_id=tenant, persona_id="other"))]
        row = next(r for r in backend.list_query_log(owner) if r["request_id"] == rid)
        assert row["persona_private"] and row["model_name"] == "test-model" and row["returned_ids"] == ["qlog-private"]
        from services.search.evaluation.run_retrieval_eval import main
        assert main(["--dsn", dsn, "--tenant", tenant]) == 2
    finally:
        backend.delete_document("qlog-private", tenant_id=tenant, hard=True)


def test_pg_query_log_private_regardless_of_hits_and_labels_inherit_scope():
    """Real PostgreSQL: a persona's query is private even with zero or public-only hits; labels follow."""
    import os, uuid
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")
    engine = Mock(dimension=1024, model_name="test-model")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()
    tenant = "qlog-private-tenant"
    owner = SearchAccessContext(tenant_id=tenant, persona_id="owner")
    other = SearchAccessContext(tenant_id=tenant, persona_id="other")
    rid = f"zero-{uuid.uuid4().hex}"
    backend.record_query(context=owner, request_id=rid, query="私人決策文字", retrieval_mode="hybrid",
                         hits=[], latency_ms=1.0, caller_decision_type="cycle_review", source_event_id="evt-private")
    row = next(r for r in backend.list_query_log(owner) if r["request_id"] == rid)
    assert row["persona_private"] is True
    assert rid not in [r["request_id"] for r in backend.list_query_log(other)]
    backend.record_label(tenant_id=tenant, query_log_id=str(row["query_log_id"]),
                         source_event_id="evt-x", labelled_by="reviewer", persona_id="owner")
    with backend._get_connection() as conn:
        with conn.cursor() as cur:
            for persona, expected in (("owner", 1), ("other", 0)):
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona,))
                cur.execute("SELECT count(*) AS n FROM retrieval_query_labels WHERE query_log_id = %s", (row["query_log_id"],))
                assert cur.fetchone()["n"] == expected


def test_rebuild_entry_point_fails_closed_without_model(monkeypatch):
    from services.search import pg_retrieval
    fake = Mock()
    fake.check_health.return_value = {"status": "unavailable", "reason": "embedding_model_unavailable"}
    monkeypatch.setattr(pg_retrieval, "PostgresRetrievalBackend", Mock(return_value=fake))
    with pytest.raises(RuntimeError, match="embedding_model_unavailable"):
        pg_retrieval.rebuild_index()
    fake.setup_schema.assert_not_called()


def test_eval_scores_above_threshold_fixture_not_quality_evidence(monkeypatch, tmp_path):
    """Wiring regression only: fabricated rows prove ranx runs; the numbers are not retrieval-quality evidence."""
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path))
    pytest.importorskip("ranx")
    from services.search.evaluation.run_retrieval_eval import score

    rows, labels = [], {}
    for i in range(150):
        qid = f"00000000-0000-0000-0000-{i:012d}"
        rows.append({"query_log_id": qid, "query_text": "查詢" * (i + 1) + f" {i}",
                     "model_name": "fixture", "retrieval_mode": "hybrid",
                     "returned_source_event_ids": [f"e{i}", "other"], "latency_ms": 5.0})
        labels[qid] = {f"e{i}"}
    out = score(rows, labels)
    assert out["labelled_queries"] == 150
    assert out["group_diagnostics"][0]["recall@10"] == 1.0
    # One mode reaching the threshold is a diagnostic, never a comparison.
    comparison = out["comparison"]
    assert comparison["status"] == "incomplete" and comparison["metrics"] == []
    assert {(m.get("mode"), m["reason"]) for m in comparison["missing"]} == {
        ("keyword_fallback", "no_replayed_sample"),
        ("lexical", "no_replayed_sample"),
        ("dense", "no_replayed_sample"),
        ("hybrid", "no_replayed_sample"),  # a logged ranking is never a comparison candidate
        ("hybrid_rerank", "no_replayed_sample"),
    }


def test_pg_eval_reads_private_rows_only_in_authorized_persona_scope(monkeypatch):
    """Real PostgreSQL: --persona scope exposes private rows only. Manual annotations never qualify."""
    import os, uuid
    from services.search.evaluation.run_retrieval_eval import load_recorded
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")
    engine = Mock(dimension=1024, model_name="test-model")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()
    tenant = f"eval-tenant-{uuid.uuid4().hex[:8]}"
    owner = SearchAccessContext(tenant_id=tenant, persona_id="owner")
    rid = f"eval-{uuid.uuid4().hex}"
    backend.record_query(context=owner, request_id=rid, query="私人查詢", retrieval_mode="hybrid", hits=[],
                         latency_ms=1.0, caller_decision_type="cycle_review", source_event_id="evt-1")
    row = next(r for r in backend.list_query_log(owner) if r["request_id"] == rid)
    backend.record_label(tenant_id=tenant, query_log_id=str(row["query_log_id"]),
                         source_event_id="evt-x", labelled_by="reviewer", persona_id="owner")
    _install_meetings(monkeypatch, {}, tenant=tenant)
    for personas, expected in (([], 0), (["other"], 0), (["owner"], 1), (["other", "owner"], 1)):
        rows, labels = load_recorded(dsn, tenant, personas)
        assert len(rows) == expected, personas
        assert labels == {}, personas


# ---- RETRIEVAL-CASE-FILE-QUERY-ATTRIBUTION-20261130 -------------------------
# The shared decision case-file composer is the production caller of
# POST /api/search/v2/query. These fixtures drive the real composer into the
# real authenticated Search route and assert what the existing query logger
# receives. No new writer, store, endpoint or query mode is involved.

_CF_JWT_SECRET = "case-file-attribution-test-secret"


def _case_file_bridge(client):
    """Route the composer's Search POST into the Search app; other owners answer empty."""
    from services.knowledge import case_file as cf

    sent = []

    def http_json(endpoint, path, *, tenant_id, params=None, method="GET", body=None, timeout=None):
        if path == "/api/search/v2/query":
            sent.append(body)
            headers = {"X-Tenant-Id": tenant_id}
            if endpoint is not None and endpoint.token:
                headers["Authorization"] = f"Bearer {endpoint.token}"
            response = client.post(path, json=body, headers=headers)
            assert response.status_code == 200, response.text
            return response.json()
        if path.startswith("/api/registry/entries/"):
            return {"entry": {"registry_id": path.rsplit("/", 1)[-1], "strategy_id": "fam-a"}}
        return {} if path != "/api/memory/retrieve" else {"hits": []}

    return cf, http_json, sent


def _case_file_owners(cf):
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256
    token = encode_jwt_hs256({"sub": "svc-case-file", "roles": ["researcher"], "tenant_id": "t1",
                              "exp": int(time.time()) + 600}, secret=_CF_JWT_SECRET)
    ep = cf.OwnerEndpoint("http://owner")
    return cf.Owners(registry=ep, research=ep, pool=ep, telemetry=ep, memory=ep,
                     search=cf.OwnerEndpoint("http://search", token=token))


@pytest.mark.parametrize("decision_type,source_event_id,expected_event,expected_reason", [
    ("weight_change", "ooda-persona-" + "a" * 64, "ooda-persona-" + "a" * 64, None),
    ("consult", "mtg-20261130-0001", "mtg-20261130-0001", None),
    ("research_demand", "rd-" + "b" * 64, "rd-" + "b" * 64, None),
    ("evolution_proposal", "evo-dec-42", "evo-dec-42", None),
    ("trial_admission", "", None, "missing:source_event_id"),
    ("consult", "  ", None, "missing:source_event_id"),
    ("consult", "bad id\nwith-newline", None, "missing:source_event_id"),
    ("consult", "x" * 257, None, "missing:source_event_id"),
])
def test_case_file_composer_attribution_reaches_existing_query_logger(
        client_factory, monkeypatch, decision_type, source_event_id, expected_event, expected_reason):
    from unittest import mock
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", _CF_JWT_SECRET)
    backend = _backend()
    with client_factory(backend) as client:
        cf, bridge, sent = _case_file_bridge(client)
        subject = cf.Subject(decision_type=decision_type, persona_id="p1", tenant_id="t1",
                             strategy_family="fam-a", underlyings=("2330.TWSE",), member_artifact_refs=("reg-1",))
        caller = cf.Caller(actor_id="svc-case-file", actor_roles=("researcher",), session_id="s-1",
                           source_event_id=source_event_id)
        with mock.patch.object(cf, "http_json", bridge):
            cf.compose_case_file(subject, caller, _case_file_owners(cf))
    assert len(sent) == 1 and sent[0]["retrieval_mode"] == "hybrid"
    assert sent[0]["caller_decision_type"] == decision_type
    assert sent[0]["source_event_id"] == expected_event
    kwargs = backend.record_query.call_args.kwargs
    assert kwargs["caller_decision_type"] == decision_type
    assert kwargs["source_event_id"] == expected_event
    assert kwargs["request_id"] == "case-file-s-1" and kwargs["retrieval_mode"] == "hybrid"
    # The existing logger derives the attribution reason; mirror its rule exactly.
    missing = [n for n, v in (("caller_decision_type", kwargs["caller_decision_type"]),
                              ("source_event_id", kwargs["source_event_id"])) if not v]
    assert (("missing:" + ",".join(missing)) if missing else None) == expected_reason


def test_pg_case_file_attribution_row_and_private_scope():
    """Real PostgreSQL: attributed case-file rows keep both fields and persona-private RLS; missing stays named."""
    import os, uuid
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")
    engine = Mock(dimension=1024, model_name="test-model")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()
    tenant = f"cf-attr-{uuid.uuid4().hex[:8]}"
    owner = SearchAccessContext(tenant_id=tenant, persona_id="owner")
    ok, gap = f"case-file-{uuid.uuid4().hex}", f"case-file-{uuid.uuid4().hex}"
    backend.record_query(context=owner, request_id=ok, query="q", retrieval_mode="hybrid", hits=[],
                         latency_ms=1.0, caller_decision_type="weight_change",
                         source_event_id="ooda-persona-" + "c" * 64)
    backend.record_query(context=owner, request_id=gap, query="q", retrieval_mode="hybrid", hits=[],
                         latency_ms=1.0, caller_decision_type="consult", source_event_id=None)
    rows = {r["request_id"]: r for r in backend.list_query_log(owner)}
    assert rows[ok]["attribution_missing_reason"] is None
    assert rows[ok]["source_event_id"] == "ooda-persona-" + "c" * 64
    assert rows[gap]["attribution_missing_reason"] == "missing:source_event_id"
    other = {r["request_id"] for r in backend.list_query_log(SearchAccessContext(tenant_id=tenant, persona_id="other"))}
    assert ok not in other and gap not in other


# ---- RETRIEVAL-EVAL-OWNER-LABELS-20261203 -----------------------------------
# Read-only owner-receipt label recovery joined against genuine served queries.
# Covers owner citations, durable Memory helped marks, unrelated returned items,
# absent/unavailable owner data, unverified scope, duplicate requests for the
# same event, synthetic requests, non-promotion of prompt/timestamp/candidates,
# read bounds/cost, and real PostgreSQL tenant + persona RLS isolation.


def _signed_case_file(
    *,
    decision_type: str,
    tenant_id: str,
    persona_id: str,
    evidence_ids: list[str],
    lesson_ids: list[str] | None = None,
    search_request_id: str | None = None,
) -> dict:
    from services.search.evaluation.run_retrieval_eval import _case_file_digest

    ev_group: dict = {
        "status": "ok" if evidence_ids else "empty",
        "items": [
            {
                "item_id": f"evidence:search_excerpt:{eid}",
                "group": "evidence",
                "kind": "search_excerpt",
                "source_owner": "search",
                "source_id": eid,
                "excerpt": f"excerpt {eid}",
                "retrieval_score": 0.9,
                "retrieval_mode": "hybrid",
                "subject_fields": {},
            }
            for eid in evidence_ids
        ],
        "truncated": False,
        "unavailable": [],
    }
    if search_request_id:
        ev_group["search_request_id"] = search_request_id
    les_items = [
        {
            "item_id": f"lessons:memory_persona_private:{lid}",
            "group": "lessons",
            "kind": "memory_persona_private",
            "source_owner": "memory",
            "source_id": lid,
            "source_event_id": lid,
            "excerpt": f"lesson {lid}",
            "retrieval_score": 0.8,
            "retrieval_mode": "hindsight",
            "subject_fields": {},
        }
        for lid in (lesson_ids or [])
    ]
    body = {
        "schema_version": "decision_case_file.v1",
        "composed_at": "2026-12-03T10:00:00+00:00",
        "subject": {
            "decision_type": decision_type,
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "strategy_family": "fam-a",
            "underlyings": ["2330"],
            "instrument_class": "equity",
            "member_artifact_refs": ["reg-1"],
            "backtest_run_refs": [],
            "regime_tag": "trend",
        },
        "caller": {"actor_id": "persona-cycle-controller", "is_subject_persona": True},
        "lesson_query": {"query": "fam-a 2330", "tags": ["family:fam-a"]},
        "budgets": {"max_items_per_group": 8, "max_excerpt_chars": 400, "max_total_chars": 12000},
        "groups": {
            "facts": {"status": "empty", "items": [], "truncated": False, "unavailable": []},
            "similar_history": {"status": "empty", "items": [], "truncated": False, "unavailable": []},
            "lessons": {
                "status": "ok" if les_items else "empty",
                "items": les_items,
                "truncated": False,
                "unavailable": [],
            },
            "evidence": ev_group,
        },
        "execution_may_read": False,
    }
    digest = _case_file_digest(body)
    return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}


def _query_row(
    qid: str,
    *,
    tenant_id: str = "t1",
    persona_id: str | None = "p1",
    persona_private: bool = True,
    caller_decision_type: str | None = "weight_change",
    source_event_id: str | None = "ooda-persona-" + "1" * 64,
    request_id: str | None = None,
    returned_ids: list[str] | None = None,
    returned_source_event_ids: list[str] | None = None,
    origin: str = "live_request",
    attribution_missing_reason: str | None = None,
    recorded_at: str = "2026-12-03T10:00:00Z",
) -> dict:
    return {
        "query_log_id": qid,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "persona_private": persona_private,
        "request_id": request_id if request_id is not None else f"case-file-{source_event_id or 'none'}",
        "query_text": f"真實查詢 {qid}",
        "caller_decision_type": caller_decision_type,
        "source_event_id": source_event_id,
        "attribution_missing_reason": attribution_missing_reason,
        "retrieval_mode": "hybrid",
        "model_name": "intfloat/multilingual-e5-large",
        "returned_ids": returned_ids if returned_ids is not None else ["ko-1", "ko-2"],
        "returned_source_event_ids": returned_source_event_ids if returned_source_event_ids is not None else ["src-1", "src-2"],
        "latency_ms": 12.0,
        "origin": origin,
        "recorded_at": recorded_at,
    }


def test_owner_label_recovery_verified_citation_and_helped_mark_excludes_unrelated(tmp_path):
    """All 5 caller paths + Memory helped mark recover only exact returned & cited/helped sources."""
    import json
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        _case_decision_id,
        recover_owner_labels,
    )

    pkt_cite = "ooda-persona-" + "a" * 64
    pkt_help = "ooda-persona-" + "b" * 64
    pkt_hurt = "ooda-persona-" + "c" * 64
    mtg_id = "mtg-20261203-0001"
    cr_id = "cr-0123456789ab"
    rd_confirmed = "rd-confirmed0000000001"
    rd_unknown = "rd-unknown000000000002"
    evd_id = "evd-pool-0123456789abcdef01234567"

    cf_cite = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                                evidence_ids=["ko-cited", "ko-unrelated"])
    cf_mtg = _signed_case_file(decision_type="consult", tenant_id="t1", persona_id="p1",
                               evidence_ids=["ko-mtg-cited", "ko-mtg-candidate"],
                               search_request_id=f"case-file-meeting-{mtg_id}")
    cf_panel = _signed_case_file(decision_type="trial_admission", tenant_id="t1", persona_id="p1",
                                 evidence_ids=["ko-panel-cited", "ko-panel-rejected"])
    cf_rd_ok = _signed_case_file(decision_type="research_demand", tenant_id="t1", persona_id="p1",
                                 evidence_ids=["ko-rd-ok", "ko-rd-unselected"])
    cf_rd_unk = _signed_case_file(decision_type="research_demand", tenant_id="t1", persona_id="p1",
                                  evidence_ids=["ko-rd-cand"])
    cf_evd = _signed_case_file(decision_type="evolution_proposal", tenant_id="t1", persona_id="p1",
                               evidence_ids=["ko-evd-cited", "ko-evd-unused"])

    ooda_path = tmp_path / "ooda_packets.jsonl"
    ooda_rows = [
        {
            "packet_id": pkt_cite, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf_cite["case_file_id"]: cf_cite},
                "decisions": [{
                    "case_file_id": cf_cite["case_file_id"],
                    "case_file_digest": cf_cite["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-cited"],
                }],
            },
        },
    ]
    ooda_path.write_text("\n".join(json.dumps(r) for r in ooda_rows) + "\n", encoding="utf-8")

    help_dec_id = _case_decision_id("t1", "p1", pkt_help, 0)
    hurt_dec_id = _case_decision_id("t1", "p1", pkt_hurt, 0)
    pm_path = tmp_path / "persona_memory.json"
    pm_path.write_text(json.dumps([
        {
            "memory_id": "pm-helped-1",
            "tenant_id": "t1",
            "persona_id": "p1",
            "source_event_id": "src-help-hit",
            "usefulness_marks": {
                help_dec_id: {
                    "decision_id": help_dec_id,
                    "case_file_id": "casefile-help",
                    "cited_item_ids": ["lessons:memory_persona_private:pm-helped-1"],
                    "outcome": "helped",
                    "reason": "frozen_pool_net_of_costs_daily_return_sum",
                    "evidence_refs": [pkt_help, "ooda-persona-" + "f" * 64],
                    "window_end": "2026-12-03",
                },
            },
        },
        {
            "memory_id": "pm-hurt-1",
            "tenant_id": "t1",
            "persona_id": "p1",
            "source_event_id": "src-hurt-hit",
            "usefulness_marks": {
                hurt_dec_id: {
                    "decision_id": hurt_dec_id,
                    "case_file_id": "casefile-hurt",
                    "cited_item_ids": ["lessons:memory_persona_private:pm-hurt-1"],
                    "outcome": "hurt",
                    "reason": "frozen_pool_net_of_costs_daily_return_sum",
                    "evidence_refs": [pkt_hurt],
                    "window_end": "2026-12-03",
                },
            },
        },
    ]), encoding="utf-8")

    calls: list[tuple[str, str]] = []

    def fake_http_get(endpoint, owner, path, *, tenant_id, budget, params=None):
        assert tenant_id == "t1"
        assert path != "/api/memory/retrieve", "evaluator must never call mutating /api/memory/retrieve"
        budget.owner_reads_attempted += 1
        budget.owner_reads_succeeded += 1
        calls.append((owner, path))
        if path == "/api/personas/p1":
            return {"persona_id": "p1", "tenant_id": "t1", "metadata": {}}
        if path == "/api/memory/entries":
            return {"entries": []}
        if path == f"/api/consult/meetings/{mtg_id}":
            return {
                "meeting_id": mtg_id, "tenant_id": "t1", "status": "closed",
                "topic": "mention ko-mtg-candidate in topic prompt",
                "case_file": cf_mtg,
                "evidence_refs": ["evidence:search_excerpt:ko-mtg-cited", "evidence:search_excerpt:ko-mtg-candidate"],
                "rounds": [{"round": 1, "positions": [{"citations": ["evidence:search_excerpt:ko-mtg-cited"]}]}],
                "synthesis": {
                    "outcome": "PROPOSE",
                    "proposals": [{"proposal_id": "prop-1", "citations": ["evidence:search_excerpt:ko-mtg-cited"]}],
                    "rejected_proposals": [{"proposal_id": "prop-rej", "citations": ["evidence:search_excerpt:ko-mtg-candidate"]}],
                },
            }
        if path == f"/api/consult/requests/{cr_id}":
            return {"request_id": cr_id, "tenant_id": "t1", "status": "published"}
        if path == f"/api/consult/requests/{cr_id}/transcript":
            return {
                "request_id": cr_id,
                "events": [
                    {
                        "event_type": "panel_case_file_attached",
                        "content": {
                            "request_id": cr_id, "initiator_persona_id": "p1",
                            "case_file_id": cf_panel["case_file_id"], "digest": cf_panel["digest"],
                            "case_file": cf_panel,
                        },
                    },
                    {
                        "event_type": "panel_contribution_rejected",
                        "actor": {"actor_type": "service", "actor_id": "exec"},
                        "content": {
                            "case_file_id": cf_panel["case_file_id"], "digest": cf_panel["digest"],
                            "claims": [{"claim": "bad", "evidence_refs": ["evidence:search_excerpt:ko-panel-rejected"]}],
                        },
                    },
                    {
                        "event_type": "persona_opinion",
                        "actor": {"actor_type": "persona", "actor_id": "p1"},
                        "content": {
                            "case_file_id": cf_panel["case_file_id"], "digest": cf_panel["digest"],
                            "claims": [{"claim": "good", "evidence_refs": ["evidence:search_excerpt:ko-panel-cited"]}],
                            "summary_evidence_refs": ["evidence:search_excerpt:ko-panel-cited"],
                        },
                    },
                ],
            }
        if path == "/api/research/persona-demands":
            return {
                "demands": [
                    {
                        "demand_id": rd_confirmed, "tenant_id": "t1", "persona_id": "p1",
                        "case_file": cf_rd_ok, "case_file_id": cf_rd_ok["case_file_id"],
                        "case_file_digest": cf_rd_ok["digest"],
                        "retrieval_influence": {
                            "influence_state": "confirmed_influence",
                            "metadata": {
                                "tenant_id": "t1", "demand_id": rd_confirmed,
                                "case_file_id": cf_rd_ok["case_file_id"], "case_file_digest": cf_rd_ok["digest"],
                                "cited_item_ids": ["evidence:search_excerpt:ko-rd-ok"],
                            },
                        },
                    },
                    {
                        "demand_id": rd_unknown, "tenant_id": "t1", "persona_id": "p1",
                        "case_file": cf_rd_unk, "case_file_id": cf_rd_unk["case_file_id"],
                        "case_file_digest": cf_rd_unk["digest"],
                        "retrieval_influence": {
                            "influence_state": "influence_unknown",
                            "metadata": {
                                "tenant_id": "t1", "demand_id": rd_unknown,
                                "case_file_id": cf_rd_unk["case_file_id"], "case_file_digest": cf_rd_unk["digest"],
                                "cited_item_ids": ["evidence:search_excerpt:ko-rd-cand"],
                            },
                        },
                    },
                ],
            }
        if path == "/api/research-orchestrator/runs":
            return {
                "items": [{
                    "run_id": "run-1", "tenant_id": "t1", "status": "completed", "outcome": "candidate_created",
                    "parameters": {"decision_id": evd_id, "tenant_id": "t1", "pool_member": {"persona_id": "p1"}},
                    "evolution_case_file": cf_evd,
                    "evolution_child_context": {
                        "case_file_id": cf_evd["case_file_id"],
                        "case_file_digest": cf_evd["digest"],
                        "addresses_lessons": {"lesson_ids": ["evidence:search_excerpt:ko-evd-cited"]},
                    },
                }],
                "next_cursor": None,
            }
        raise _OwnerReadError(owner, "http_404")

    ep = OwnerEndpoint("http://owner.local", token="tok")
    cfg = OwnerEvidenceConfig(
        persona=ep, research=ep, memory=ep, consultation=ep,
        ooda_packet_store=ooda_path, persona_memory_store=pm_path,
    )
    rows = [
        _query_row("q-cite", source_event_id=pkt_cite,
                   returned_ids=["ko-cited", "ko-unrelated"],
                   returned_source_event_ids=["src-cited", "src-unrelated"]),
        _query_row("q-help", source_event_id=pkt_help,
                   returned_ids=["pm-helped-1", "ko-other"],
                   returned_source_event_ids=["src-help-hit", "src-other"]),
        _query_row("q-hurt", source_event_id=pkt_hurt,
                   returned_ids=["pm-hurt-1"], returned_source_event_ids=["src-hurt-hit"]),
        _query_row("q-mtg", caller_decision_type="consult", source_event_id=mtg_id,
                   request_id=f"case-file-meeting-{mtg_id}",
                   returned_ids=["ko-mtg-cited", "ko-mtg-candidate"],
                   returned_source_event_ids=["src-mtg-cited", "src-mtg-cand"]),
        _query_row("q-panel", caller_decision_type="trial_admission", source_event_id=cr_id,
                   request_id=f"case-file-consult-{cr_id}",
                   returned_ids=["ko-panel-cited", "ko-panel-rejected"],
                   returned_source_event_ids=["src-panel-cited", "src-panel-rej"]),
        _query_row("q-rd-ok", caller_decision_type="research_demand", source_event_id=rd_confirmed,
                   returned_ids=["ko-rd-ok", "ko-rd-unselected"],
                   returned_source_event_ids=["src-rd-ok", "src-rd-unselected"]),
        _query_row("q-rd-unk", caller_decision_type="research_demand", source_event_id=rd_unknown,
                   returned_ids=["ko-rd-cand"], returned_source_event_ids=["src-rd-cand"]),
        _query_row("q-evd", caller_decision_type="evolution_proposal", source_event_id=evd_id,
                   returned_ids=["ko-evd-cited", "ko-evd-unused"],
                   returned_source_event_ids=["src-evd-cited", "src-evd-unused"]),
    ]

    labels, summary = recover_owner_labels(
        rows, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=fake_http_get,
    )

    assert labels == {
        "q-cite": {"src-cited"},
        "q-help": {"src-help-hit"},
        "q-mtg": {"src-mtg-cited"},
        "q-panel": {"src-panel-cited"},
        "q-rd-ok": {"src-rd-ok"},
        "q-evd": {"src-evd-cited"},
    }
    assert "q-hurt" not in labels
    assert "q-rd-unk" not in labels
    assert summary["read_only"] is True
    assert summary["writes_performed"] == 0
    assert summary["totals"]["labelled"] == 6
    assert summary["totals"]["labelled_from_owner_citation"] == 5
    assert summary["totals"]["labelled_from_memory_helped"] == 1
    assert summary["by_caller_path"]["research_demand"]["excluded_by_reason"]["unconfirmed_candidate_attachment"] == 1
    assert summary["by_caller_path"]["persona_cycle"]["excluded_by_reason"]["no_owner_citation_or_helped_mark"] == 1


def test_owner_label_recovery_refuses_prompt_timestamp_candidate_duplicate_synthetic_and_scope_gaps(tmp_path):
    """Negative contract: prompt/timestamp/candidate/absent/scope/duplicate/synthetic never become labels."""
    import json
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        _case_decision_id,
        recover_owner_labels,
    )

    pkt_prompt_only = "ooda-persona-" + "1" * 64
    pkt_ts_neighbor = "ooda-persona-" + "2" * 64
    pkt_ts_actual = "ooda-persona-" + "3" * 64
    pkt_dup = "ooda-persona-" + "4" * 64
    pkt_wrong_scope = "ooda-persona-" + "5" * 64
    pkt_not_returned = "ooda-persona-" + "6" * 64
    pkt_snapshot_only = "ooda-persona-" + "7" * 64
    pkt_forged_dec = "ooda-persona-" + "8" * 64

    cf_prompt = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                                  evidence_ids=["ko-cand"])
    cf_ts_other = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                                    evidence_ids=["ko-ts"])
    cf_dup = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                               evidence_ids=["ko-dup"])
    cf_not_ret = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                                   evidence_ids=["ko-elsewhere"])
    cf_wrong_persona = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p2",
                                         evidence_ids=["ko-p2"])

    ooda_path = tmp_path / "ooda.jsonl"
    ooda_path.write_text("\n".join(json.dumps(x) for x in [
        {
            "packet_id": pkt_prompt_only, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "created_at": "2026-12-03T10:00:00Z",
            "persona_cycle": {
                "phase": "terminal",
                "turn_prompt": "Candidate ko-cand and src-cand mentioned in prompt",
                "output": {"orient": "saw ko-cand"},
                "case_files": {cf_prompt["case_file_id"]: cf_prompt},
                "decisions": [{
                    "case_file_id": cf_prompt["case_file_id"],
                    "case_file_digest": cf_prompt["digest"],
                    "cited_case_file_item_ids": [],
                }],
            },
        },
        {
            # Same timestamp as pkt_ts_actual, different packet_id -> timestamp match must NOT join!
            "packet_id": pkt_ts_neighbor, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "created_at": "2026-12-03T10:00:00Z",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf_ts_other["case_file_id"]: cf_ts_other},
                "decisions": [{
                    "case_file_id": cf_ts_other["case_file_id"],
                    "case_file_digest": cf_ts_other["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-ts"],
                }],
            },
        },
        {
            "packet_id": pkt_dup, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf_dup["case_file_id"]: cf_dup},
                "decisions": [{
                    "case_file_id": cf_dup["case_file_id"],
                    "case_file_digest": cf_dup["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-dup"],
                }],
            },
        },
        {
            "packet_id": pkt_wrong_scope, "tenant_id": "t1", "persona_ids": ["p2"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf_wrong_persona["case_file_id"]: cf_wrong_persona},
                "decisions": [{
                    "case_file_id": cf_wrong_persona["case_file_id"],
                    "case_file_digest": cf_wrong_persona["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-p2"],
                }],
            },
        },
        {
            "packet_id": pkt_not_returned, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {cf_not_ret["case_file_id"]: cf_not_ret},
                "decisions": [{
                    "case_file_id": cf_not_ret["case_file_id"],
                    "case_file_digest": cf_not_ret["digest"],
                    "cited_case_file_item_ids": ["evidence:search_excerpt:ko-elsewhere"],
                }],
            },
        },
    ]) + "\n", encoding="utf-8")

    # Institutional Memory marks: one puts pkt_snapshot_only at evidence_refs[1] (snapshot, not deciding packet),
    # another uses a forged decision_id not bound to (t1, p1, pkt_forged_dec).
    valid_other_dec = _case_decision_id("t1", "p1", pkt_ts_neighbor, 0)
    def fake_http_get(endpoint, owner, path, *, tenant_id, budget, params=None):
        budget.owner_reads_attempted += 1
        if path == "/api/personas/p1":
            budget.owner_reads_succeeded += 1
            return {"persona_id": "p1", "tenant_id": "t1", "metadata": {}}
        if path == "/api/memory/entries":
            budget.owner_reads_succeeded += 1
            return {
                "entries": [
                    {
                        "entry_id": "inst-1", "tenant_id": "t1", "source_event_id": "src-snap",
                        "usefulness_marks": {
                            valid_other_dec: {
                                "decision_id": valid_other_dec,
                                "case_file_id": "cf-x",
                                "cited_item_ids": ["lessons:memory_institutional:inst-1"],
                                "outcome": "helped",
                                "reason": "frozen_pool_net_of_costs_daily_return_sum",
                                "evidence_refs": [pkt_ts_neighbor, pkt_snapshot_only],
                                "window_end": "2026-12-03",
                            },
                            "case-decision-forged": {
                                "decision_id": "case-decision-forged",
                                "case_file_id": "cf-y",
                                "cited_item_ids": ["lessons:memory_institutional:inst-1"],
                                "outcome": "helped",
                                "reason": "frozen_pool_net_of_costs_daily_return_sum",
                                "evidence_refs": [pkt_forged_dec],
                                "window_end": "2026-12-03",
                            },
                        },
                    }
                ]
            }
        budget.owner_reads_failed += 1
        raise _OwnerReadError(owner, "http_503")

    ep = OwnerEndpoint("http://owner.local", token="tok")
    cfg = OwnerEvidenceConfig(persona=ep, memory=ep, consultation=ep, ooda_packet_store=ooda_path)

    rows = [
        # 1. Prompt reference & candidate only -> unlabelled
        _query_row("q-prompt", source_event_id=pkt_prompt_only,
                   returned_ids=["ko-cand"], returned_source_event_ids=["src-cand"]),
        # 2. Timestamp neighbor only (exact event missing) -> owner_record_missing
        _query_row("q-ts", source_event_id=pkt_ts_actual,
                   returned_ids=["ko-ts"], returned_source_event_ids=["src-ts"]),
        # 3 & 4. Duplicate live requests for same event -> BOTH refused
        _query_row("q-dup-1", source_event_id=pkt_dup,
                   returned_ids=["ko-dup"], returned_source_event_ids=["src-dup"]),
        _query_row("q-dup-2", source_event_id=pkt_dup,
                   returned_ids=["ko-dup"], returned_source_event_ids=["src-dup"]),
        # 5. Owner record belongs to p2 while query belongs to p1 -> unverified_scope
        _query_row("q-owner-scope", source_event_id=pkt_wrong_scope,
                   returned_ids=["ko-p2"], returned_source_event_ids=["src-p2"]),
        # 6. Private query for unauthorized persona p2 -> unverified_scope
        _query_row("q-unauth-persona", persona_id="p2", source_event_id="ooda-persona-" + "9" * 64),
        # 7. Wrong tenant -> unverified_scope
        _query_row("q-wrong-tenant", tenant_id="other-tenant", source_event_id="ooda-persona-" + "a" * 64),
        # 8. Cited item not in returned results -> cited_item_not_in_returned_results
        _query_row("q-not-ret", source_event_id=pkt_not_returned,
                   returned_ids=["ko-different"], returned_source_event_ids=["src-different"]),
        # 9. Synthetic request -> synthetic_request
        _query_row("q-synth", request_id="smoke-case-file-1", source_event_id="ooda-persona-" + "b" * 64),
        # 10. Non-live origin -> non_live_origin
        _query_row("q-nonlive", origin="synthetic_backfill", source_event_id="ooda-persona-" + "c" * 64),
        # 11. Request ID mismatch -> unverified_request_binding
        _query_row("q-bad-req", request_id="unrelated-req-id", source_event_id="ooda-persona-" + "d" * 64),
        # 12. Snapshot packet at evidence_refs[1] (not deciding packet) -> owner_record_missing
        _query_row("q-snap", source_event_id=pkt_snapshot_only,
                   returned_ids=["inst-1"], returned_source_event_ids=["src-snap"]),
        # 13. Forged decision_id on Memory mark -> unverified_scope
        _query_row("q-forged", source_event_id=pkt_forged_dec,
                   returned_ids=["inst-1"], returned_source_event_ids=["src-snap"]),
        # 14. Unavailable consultation owner (HTTP 503) -> stays visible as unavailable evidence
        _query_row("q-mtg-503", caller_decision_type="consult", source_event_id="mtg-20261203-0503",
                   request_id="case-file-meeting-mtg-20261203-0503"),
    ]

    labels, summary = recover_owner_labels(
        rows, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=fake_http_get,
    )

    assert labels == {}
    assert summary["totals"]["labelled"] == 0
    assert summary["totals"]["excluded"] == len(rows)
    pc = summary["by_caller_path"]["persona_cycle"]["excluded_by_reason"]
    assert pc["no_owner_citation_or_helped_mark"] == 1
    assert pc["owner_record_missing"] == 2
    assert pc["duplicate_requests_for_event"] == 2
    assert pc["unverified_scope"] == 4
    assert pc["cited_item_not_in_returned_results"] == 1
    assert pc["synthetic_request"] == 1
    assert pc["non_live_origin"] == 1
    assert pc["unverified_request_binding"] == 1
    assert summary["by_caller_path"]["meeting"]["excluded_by_reason"]["owner_unavailable:consultation:http_503"] == 1
    assert any(u["owner"] == "consultation" and u["reason"] == "http_503" for u in summary["unavailable_sources"])


def test_owner_label_recovery_enforces_owner_read_budget_and_reports_cost():
    """Owner reads are bounded by max_owner_reads; excess reads fail closed and remain visible."""
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        recover_owner_labels,
    )

    def fake_http_get(endpoint, owner, path, *, tenant_id, budget, params=None):
        if budget.owner_reads_attempted >= budget.max_owner_reads:
            budget.owner_reads_skipped_budget += 1
            raise _OwnerReadError(owner, "owner_read_budget_exceeded")
        budget.owner_reads_attempted += 1
        budget.owner_reads_succeeded += 1
        budget.owner_bytes_read += 128
        return {"meeting_id": path.rsplit("/", 1)[-1], "tenant_id": tenant_id, "status": "closed"}

    cfg = OwnerEvidenceConfig(consultation=OwnerEndpoint("http://consult.local", token="tok"))
    rows = [
        _query_row(f"q-m-{i}", caller_decision_type="consult",
                   source_event_id=f"mtg-20261203-000{i}",
                   request_id=f"case-file-meeting-mtg-20261203-000{i}")
        for i in range(3)
    ]
    budget = ReadBudget(max_queries=10, max_owner_reads=1)
    labels, summary = recover_owner_labels(
        rows, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=budget, http_get=fake_http_get,
    )
    assert labels == {}
    cost = summary["bounds_and_cost"]
    assert cost["max_owner_reads"] == 1
    assert cost["owner_reads_attempted"] == 1
    assert cost["owner_reads_skipped_budget"] == 2
    assert cost["owner_bytes_read"] == 128
    assert any(u["reason"] == "owner_read_budget_exceeded" for u in summary["unavailable_sources"])


def test_owner_label_recovery_persona_outcomes_bff_view_ambiguous_map_and_http_auth_bounds():
    """Covers Persona case_file_outcomes receipts, real BFF project_packet case_file_view, ambiguous return maps, and real HTTP GET auth/bytes bounds."""
    import copy
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import importlib
    import json
    import threading
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _case_decision_id,
        recover_owner_labels,
    )

    project_packet = importlib.import_module("services.control-plane.bff.agora.committee.owner").project_packet

    def _bff_projected_packet(pkt_id: str, case_file: dict, cited_ids: list[str]) -> dict:
        raw_pkt = {
            "packet_id": pkt_id,
            "tenant_id": "t1",
            "persona_ids": ["p1"],
            "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {case_file["case_file_id"]: case_file},
                "decisions": [{
                    "case_file_id": case_file["case_file_id"],
                    "case_file_digest": case_file["digest"],
                    "cited_case_file_item_ids": list(cited_ids),
                }],
            },
        }
        projected = copy.deepcopy(raw_pkt)
        projected["case_file_view"] = project_packet(raw_pkt)
        projected["persona_cycle"] = {k: v for k, v in projected["persona_cycle"].items() if k != "case_files"}
        return projected

    pkt_outcomes = "ooda-persona-" + "e" * 64
    pkt_bff = "ooda-persona-" + "d" * 64
    pkt_ambig = "ooda-persona-" + "9" * 64
    dec_outcomes = _case_decision_id("t1", "p1", pkt_outcomes, 0)
    cf_bff = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                               evidence_ids=["ko-bff-1", "ko-bff-2"])
    cf_ambig = _signed_case_file(decision_type="weight_change", tenant_id="t1", persona_id="p1",
                                 evidence_ids=["ko-dup-id"])
    bff_pkt_payload = _bff_projected_packet(pkt_bff, cf_bff, ["evidence:search_excerpt:ko-bff-1"])
    ambig_pkt_payload = _bff_projected_packet(pkt_ambig, cf_ambig, ["evidence:search_excerpt:ko-dup-id"])
    # Confirm real project_packet omits subject & per-item group and strips raw persona_cycle.case_files.
    assert "case_files" not in bff_pkt_payload["persona_cycle"]
    assert "subject" not in bff_pkt_payload["case_file_view"]["case_files"][0]
    assert "group" not in bff_pkt_payload["case_file_view"]["case_files"][0]["groups"]["evidence"]["items"][0]

    seen_requests: list[tuple[str, str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            seen_requests.append((
                self.command,
                self.path,
                self.headers.get("X-Tenant-Id", ""),
                self.headers.get("Authorization", ""),
            ))
            if self.path == "/api/personas/p1":
                payload = {
                    "persona_id": "p1",
                    "tenant_id": "t1",
                    "metadata": {
                        "case_file_outcomes": {
                            "decisions": {
                                dec_outcomes: {
                                    "decision_id": dec_outcomes,
                                    "packet_id": pkt_outcomes,
                                    "case_file_id": "casefile-o",
                                    "persona_id": "p1",
                                    "tenant_id": "t1",
                                    "cited_item_ids": ["evidence:search_excerpt:ko-oc-cited", "lessons:memory_persona_private:pm-oc-1"],
                                    "lessons": [{"layer": "persona", "entry_id": "pm-oc-1",
                                                 "item_ids": ["lessons:memory_persona_private:pm-oc-1"]}],
                                    "status": "observed",
                                    "outcome": "helped",
                                    "checks": [],
                                }
                            },
                            "outbox": {
                                dec_outcomes: {
                                    "status": "delivered",
                                    "receipt": {
                                        "source_event_id": dec_outcomes,
                                        "source_event_type": "case_file_usefulness",
                                        "sponsor_persona_id": "p1",
                                        "marks": [{
                                            "entry_id": "pm-oc-1", "layer": "persona",
                                            "decision_id": dec_outcomes, "outcome": "helped",
                                        }],
                                    },
                                }
                            },
                        }
                    },
                }
            elif self.path == f"/bff/ooda/packets/{pkt_bff}":
                payload = {"data": bff_pkt_payload}
            elif self.path == f"/bff/ooda/packets/{pkt_ambig}":
                payload = {"data": ambig_pkt_payload}
            elif self.path.startswith("/api/memory/entries"):
                # Oversized response test when requested on the second run; empty here.
                payload = {"entries": []}
            else:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b'{"detail":"not_found"}')
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        cfg = OwnerEvidenceConfig(
            persona=OwnerEndpoint(base, token="persona-bearer-tok"),
            memory=OwnerEndpoint(base, token="memory-bearer-tok"),
            bff=OwnerEndpoint(base, token="bff-bearer-tok"),
        )
        rows = [
            _query_row("q-oc", source_event_id=pkt_outcomes,
                       returned_ids=["ko-oc-cited", "pm-oc-1", "ko-oc-noise"],
                       returned_source_event_ids=["src-oc-cited", "src-pm-oc-1", "src-oc-noise"]),
            _query_row("q-bff", source_event_id=pkt_bff,
                       returned_ids=["ko-bff-1", "ko-bff-2"],
                       returned_source_event_ids=["src-bff-1", "src-bff-2"]),
            # Duplicate returned_id mapping to two distinct returned_source_event_ids -> refused
            _query_row("q-ambig", source_event_id=pkt_ambig,
                       returned_ids=["ko-dup-id", "ko-dup-id"],
                       returned_source_event_ids=["src-one", "src-two"]),
        ]
        labels, summary = recover_owner_labels(
            rows, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(),
        )
        assert labels == {
            "q-oc": {"src-oc-cited", "src-pm-oc-1"},
            "q-bff": {"src-bff-1"},
        }
        assert "q-ambig" not in labels
        assert summary["by_caller_path"]["persona_cycle"]["excluded_by_reason"]["ambiguous_returned_source_mapping"] == 1
        assert summary["writes_performed"] == 0
        assert summary["bounds_and_cost"]["owner_bytes_read"] > 0
        assert all(method == "GET" and tenant == "t1" and auth.startswith("Bearer ")
                   for method, _path, tenant, auth in seen_requests)

        # Verify response byte bound fails closed when response exceeds max_response_bytes.
        tiny_budget = ReadBudget(max_response_bytes=32)
        labels_tiny, summary_tiny = recover_owner_labels(
            [rows[1]], tenant_id="t1", personas=["p1"], owner_config=cfg, budget=tiny_budget,
        )
        assert labels_tiny == {}
        assert any(u["reason"] == "owner_response_budget_exceeded" for u in summary_tiny["unavailable_sources"])
    finally:
        server.shutdown()
        server.server_close()


def test_owner_label_recovery_real_research_list_runs_parameters_contract(tmp_path, monkeypatch):
    """Exercises real Research list_runs serialized rows (parameters.decision_id) and refusal handling."""
    from fastapi.testclient import TestClient
    from services.knowledge.case_file import OwnerEndpoint
    from services.research.tests.test_persona_demand_routes_auth import (
        AUDIENCE,
        ISSUER,
        SECRET,
        TENANT,
        _headers,
    )
    from services.research.tests.test_research_orchestrator_http_service import _load_service_module
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        recover_owner_labels,
    )

    for key, value in {
        "AUTH_MODE": "strict",
        "JWT_SECRET": SECRET,
        "JWT_ISSUER": ISSUER,
        "JWT_AUDIENCE": AUDIENCE,
        "MFA_REQUIRED": "false",
    }.items():
        monkeypatch.setenv("PANTHEON_RESEARCH_" + key, value)
    research_mod = _load_service_module(data_dir=str(tmp_path))
    client = TestClient(research_mod.app)

    evd_ok = "evd-real-000000000000000000000001"
    evd_refused = "evd-real-000000000000000000000002"
    evd_legacy_params = "evd-real-000000000000000000000003"
    cf_ok = _signed_case_file(
        decision_type="evolution_proposal", tenant_id=TENANT, persona_id="p1",
        evidence_ids=["ko-evd-real-1", "ko-evd-real-unused"],
    )
    cf_refused = _signed_case_file(
        decision_type="evolution_proposal", tenant_id=TENANT, persona_id="p1",
        evidence_ids=["ko-evd-refused"],
    )
    cf_legacy = _signed_case_file(
        decision_type="evolution_proposal", tenant_id=TENANT, persona_id="p1",
        evidence_ids=["ko-evd-legacy"],
    )

    # Create a real task + run via create_run (persists canonical `parameters`, never `params`).
    task_resp = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": evd_ok,
            "objective": "approved mutate",
            "constraints": {"tenant_id": TENANT},
            "actor_id": "evolution-dispatch-worker",
            "idempotency_key": f"task-{evd_ok}",
        },
    )
    assert task_resp.status_code in {200, 201}, task_resp.text
    task_id = task_resp.json()["task_id"]
    run_resp = client.post(
        f"/api/research-orchestrator/tasks/{task_id}/runs",
        json={
            "parameters": {
                "tenant_id": TENANT,
                "decision_id": evd_ok,
                "pool_member": {"persona_id": "p1"},
            },
            "actor_id": "evolution-dispatch-worker",
            "idempotency_key": f"run-{evd_ok}",
        },
    )
    assert run_resp.status_code in {200, 201}, run_resp.text
    created = run_resp.json()
    assert "parameters" in created and "params" not in created
    created["status"] = "completed"
    created["outcome"] = "candidate_created"
    created["evolution_case_file"] = cf_ok
    created["evolution_child_context"] = {
        "case_file_id": cf_ok["case_file_id"],
        "case_file_digest": cf_ok["digest"],
        "addresses_lessons": {"lesson_ids": ["evidence:search_excerpt:ko-evd-real-1"]},
    }
    research_mod.store.put_run(created)

    # Refused run with canonical parameters -> must NOT produce labels.
    research_mod.store.put_run({
        "run_id": "run-refused-1",
        "tenant_id": TENANT,
        "status": "completed",
        "outcome": "no_candidate",
        "created_at": "2026-12-03T10:01:00Z",
        "parameters": {"tenant_id": TENANT, "decision_id": evd_refused, "pool_member": {"persona_id": "p1"}},
        "evolution_case_file": cf_refused,
        "evolution_case_file_refusal": {"reason": "addresses_lessons_unknown_citation"},
        "evolution_child_context": {
            "case_file_id": cf_refused["case_file_id"],
            "case_file_digest": cf_refused["digest"],
            "addresses_lessons": {"lesson_ids": ["evidence:search_excerpt:ko-evd-refused"]},
        },
    })
    # Non-canonical `params`-only row -> must NOT match canonical parameters contract.
    research_mod.store.put_run({
        "run_id": "run-legacy-params-1",
        "tenant_id": TENANT,
        "status": "completed",
        "created_at": "2026-12-03T10:02:00Z",
        "params": {"decision_id": evd_legacy_params},
        "evolution_case_file": cf_legacy,
        "evolution_child_context": {
            "case_file_id": cf_legacy["case_file_id"],
            "case_file_digest": cf_legacy["digest"],
            "addresses_lessons": {"lesson_ids": ["evidence:search_excerpt:ko-evd-legacy"]},
        },
    })

    auth_headers = _headers(tenant=TENANT)

    def research_http_get(endpoint, owner, path, *, tenant_id, budget, params=None):
        budget.owner_reads_attempted += 1
        resp = client.get(path, params=list(params or ()), headers={**auth_headers, "X-Tenant-Id": tenant_id})
        if resp.status_code != 200:
            budget.owner_reads_failed += 1
            raise _OwnerReadError(owner, f"http_{resp.status_code}")
        budget.owner_reads_succeeded += 1
        return resp.json()

    cfg = OwnerEvidenceConfig(research=OwnerEndpoint("http://research.local", token="tok"))
    rows = [
        _query_row("q-evd-ok", tenant_id=TENANT, caller_decision_type="evolution_proposal", source_event_id=evd_ok,
                   returned_ids=["ko-evd-real-1", "ko-evd-real-unused"],
                   returned_source_event_ids=["src-evd-real-1", "src-evd-real-unused"]),
        _query_row("q-evd-refused", tenant_id=TENANT, caller_decision_type="evolution_proposal", source_event_id=evd_refused,
                   returned_ids=["ko-evd-refused"], returned_source_event_ids=["src-evd-refused"]),
        _query_row("q-evd-legacy", tenant_id=TENANT, caller_decision_type="evolution_proposal", source_event_id=evd_legacy_params,
                   returned_ids=["ko-evd-legacy"], returned_source_event_ids=["src-evd-legacy"]),
    ]
    labels, summary = recover_owner_labels(
        rows, tenant_id=TENANT, personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=research_http_get,
    )
    assert labels == {"q-evd-ok": {"src-evd-real-1"}}
    assert summary["bounds_and_cost"]["owner_reads_truncated"] is False
    evd_excl = summary["by_caller_path"]["evolution_child"]["excluded_by_reason"]
    assert evd_excl["owner_decision_not_accepted"] == 1
    assert evd_excl["owner_record_missing"] == 1


def test_owner_label_recovery_real_bff_project_packet_decoding_and_scope_guards():
    """Real project_packet output: recovers evidence/lessons, ignores facts, enforces persona/digest/uniqueness."""
    import copy
    import hashlib
    import importlib
    import json
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        recover_owner_labels,
    )

    project_packet = importlib.import_module("services.control-plane.bff.agora.committee.owner").project_packet

    def _signed_case_with_groups(*, persona_id: str, tenant_id: str = "t1") -> dict:
        body = {
            "schema_version": 1,
            "subject": {"decision_type": "weight_change", "tenant_id": tenant_id, "persona_id": persona_id},
            "composed_at": "2026-12-03T10:00:00Z",
            "execution_may_read": False,
            "groups": {
                "facts": {
                    "status": "ok", "reason": None, "unavailable": [], "truncated": False,
                    "items": [{
                        "item_id": "facts:pool:ko-fact-1", "group": "facts", "kind": "pool",
                        "source_owner": "persona", "source_id": "ko-fact-1", "excerpt": "fact only",
                    }],
                },
                "similar_history": {"status": "empty", "reason": None, "items": [], "unavailable": [], "truncated": False},
                "lessons": {
                    "status": "ok", "reason": None, "unavailable": [], "truncated": False,
                    "items": [{
                        "item_id": "lessons:memory_persona_private:pm-priv-1",
                        "group": "lessons", "kind": "memory_persona_private",
                        "relevance_scope": "persona_private",
                        "source_owner": "memory", "source_id": "pm-priv-1", "excerpt": "private lesson",
                    }],
                },
                "evidence": {
                    "status": "ok", "reason": None, "unavailable": [], "truncated": False,
                    "items": [{
                        "item_id": "evidence:search_excerpt:ko-ev-1", "group": "evidence",
                        "kind": "search_excerpt", "source_owner": "search", "source_id": "ko-ev-1",
                        "excerpt": "cited evidence",
                    }],
                },
            },
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        return {"case_file_id": f"casefile-{digest[:24]}", "digest": digest, **body}

    def _project_detail(pkt_id: str, case_file: dict, cited_ids: list[str], *, digest_override: str | None = None) -> dict:
        raw = {
            "packet_id": pkt_id, "tenant_id": "t1", "persona_ids": ["p1"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal",
                "case_files": {case_file["case_file_id"]: case_file},
                "decisions": [{
                    "case_file_id": case_file["case_file_id"],
                    "case_file_digest": digest_override if digest_override is not None else case_file["digest"],
                    "cited_case_file_item_ids": cited_ids,
                }],
            },
        }
        out = copy.deepcopy(raw)
        out["case_file_view"] = project_packet(raw)
        out["persona_cycle"] = {k: v for k, v in out["persona_cycle"].items() if k != "case_files"}
        return out

    cf_ok = _signed_case_with_groups(persona_id="p1")
    cf_wrong_persona = _signed_case_with_groups(persona_id="p2")

    pkt_ok = "ooda-persona-" + "1" * 64
    pkt_fact_only = "ooda-persona-" + "2" * 64
    pkt_wrong_p = "ooda-persona-" + "3" * 64
    pkt_bad_digest = "ooda-persona-" + "4" * 64
    pkt_dup_cf = "ooda-persona-" + "5" * 64

    det_ok = _project_detail(pkt_ok, cf_ok, ["evidence:search_excerpt:ko-ev-1", "lessons:memory_persona_private:pm-priv-1"])
    det_fact = _project_detail(pkt_fact_only, cf_ok, ["facts:pool:ko-fact-1"])
    det_wrong_p = _project_detail(pkt_wrong_p, cf_wrong_persona, ["evidence:search_excerpt:ko-ev-1"])
    det_bad_digest = _project_detail(pkt_bad_digest, cf_ok, ["evidence:search_excerpt:ko-ev-1"], digest_override="0" * 64)
    det_dup_cf = _project_detail(pkt_dup_cf, cf_ok, ["evidence:search_excerpt:ko-ev-1"])
    det_dup_cf["case_file_view"]["case_files"].append(copy.deepcopy(det_dup_cf["case_file_view"]["case_files"][0]))

    # Assert real BFF projection output omits subject and item.group.
    proj_cf = det_ok["case_file_view"]["case_files"][0]
    assert "subject" not in proj_cf
    assert proj_cf["persona_id"] == "p1" and proj_cf["decision_type"] == "weight_change"
    assert all("group" not in item for g in proj_cf["groups"].values() for item in g["items"])

    by_path = {
        f"/bff/ooda/packets/{pkt_ok}": {"data": det_ok},
        f"/bff/ooda/packets/{pkt_fact_only}": {"data": det_fact},
        f"/bff/ooda/packets/{pkt_wrong_p}": {"data": det_wrong_p},
        f"/bff/ooda/packets/{pkt_bad_digest}": {"data": det_bad_digest},
        f"/bff/ooda/packets/{pkt_dup_cf}": {"data": det_dup_cf},
    }

    def fake_http_get(endpoint, owner, path, *, tenant_id, budget, params=None):
        budget.owner_reads_attempted += 1
        if path in by_path:
            budget.owner_reads_succeeded += 1
            return by_path[path]
        if path == "/api/personas/p1":
            budget.owner_reads_succeeded += 1
            return {"persona_id": "p1", "tenant_id": tenant_id, "metadata": {}}
        if path == "/api/memory/entries":
            budget.owner_reads_succeeded += 1
            return {"entries": []}
        budget.owner_reads_failed += 1
        raise _OwnerReadError(owner, "http_404")

    ep = OwnerEndpoint("http://owner.local", token="tok")
    cfg = OwnerEvidenceConfig(persona=ep, memory=ep, bff=ep)
    rows = [
        _query_row("q-proj-ok", source_event_id=pkt_ok,
                   returned_ids=["ko-ev-1", "pm-priv-1", "ko-fact-1"],
                   returned_source_event_ids=["src-ev-1", "src-priv-1", "src-fact-1"]),
        _query_row("q-proj-fact", source_event_id=pkt_fact_only,
                   returned_ids=["ko-fact-1"], returned_source_event_ids=["src-fact-1"]),
        _query_row("q-proj-wrong-p", source_event_id=pkt_wrong_p,
                   returned_ids=["ko-ev-1"], returned_source_event_ids=["src-ev-1"]),
        _query_row("q-proj-bad-digest", source_event_id=pkt_bad_digest,
                   returned_ids=["ko-ev-1"], returned_source_event_ids=["src-ev-1"]),
        _query_row("q-proj-dup-cf", source_event_id=pkt_dup_cf,
                   returned_ids=["ko-ev-1"], returned_source_event_ids=["src-ev-1"]),
    ]
    labels, summary = recover_owner_labels(
        rows, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=fake_http_get,
    )
    assert labels == {"q-proj-ok": {"src-ev-1", "src-priv-1"}}
    excl = summary["by_caller_path"]["persona_cycle"]["excluded_by_reason"]
    assert excl["no_owner_citation_or_helped_mark"] == 1
    assert excl["unverified_scope"] == 1
    assert excl["case_file_binding_invalid"] == 2


def test_owner_label_recovery_incomplete_research_pagination_cache_and_max_pages():
    """Incomplete or MAX_RUN_PAGES-truncated Research run reads preserve errors across cache and never label."""
    from services.knowledge.case_file import OwnerEndpoint
    from services.search.evaluation.run_retrieval_eval import (
        MAX_RUN_PAGES,
        OwnerEvidenceConfig,
        ReadBudget,
        _OwnerReadError,
        recover_owner_labels,
    )

    evd_1 = "evd-page-000000000000000000000001"
    evd_2 = "evd-page-000000000000000000000002"
    evd_dup = "evd-page-000000000000000000000003"
    cf_1 = _signed_case_file(decision_type="evolution_proposal", tenant_id="t1", persona_id="p1", evidence_ids=["ko-p1"])
    cf_2 = _signed_case_file(decision_type="evolution_proposal", tenant_id="t1", persona_id="p1", evidence_ids=["ko-p2"])
    cf_dup = _signed_case_file(decision_type="evolution_proposal", tenant_id="t1", persona_id="p1", evidence_ids=["ko-p3"])

    def _run_row(run_id: str, evd_id: str, cf: dict, cited: str) -> dict:
        return {
            "run_id": run_id, "tenant_id": "t1", "status": "completed", "outcome": "candidate_created",
            "parameters": {"tenant_id": "t1", "decision_id": evd_id, "pool_member": {"persona_id": "p1"}},
            "evolution_case_file": cf,
            "evolution_child_context": {
                "case_file_id": cf["case_file_id"],
                "case_file_digest": cf["digest"],
                "addresses_lessons": {"lesson_ids": [cited]},
            },
        }

    # Case 1: Page 1 has matching runs for evd_1 & evd_2 (and 2x evd_dup), Page 2 returns http_503.
    # Both first call (evd_1) and cache hit (evd_2) must stay unlabelled with http_503.
    calls_503: list[tuple[tuple[str, str], ...]] = []

    def http_page2_503(endpoint, owner, path, *, tenant_id, budget, params=None):
        budget.owner_reads_attempted += 1
        param_tuple = tuple(params or ())
        calls_503.append(param_tuple)
        param_map = dict(param_tuple)
        if "cursor" not in param_map:
            budget.owner_reads_succeeded += 1
            return {
                "items": [
                    _run_row("r1", evd_1, cf_1, "evidence:search_excerpt:ko-p1"),
                    _run_row("r2", evd_2, cf_2, "evidence:search_excerpt:ko-p2"),
                    _run_row("r3a", evd_dup, cf_dup, "evidence:search_excerpt:ko-p3"),
                    _run_row("r3b", evd_dup, cf_dup, "evidence:search_excerpt:ko-p3"),
                ],
                "next_cursor": "cursor-page-2",
            }
        budget.owner_reads_failed += 1
        raise _OwnerReadError(owner, "http_503")

    cfg = OwnerEvidenceConfig(research=OwnerEndpoint("http://research.local", token="tok"))
    rows_503 = [
        _query_row("q-p1", caller_decision_type="evolution_proposal", source_event_id=evd_1,
                   returned_ids=["ko-p1"], returned_source_event_ids=["src-p1"]),
        _query_row("q-p2", caller_decision_type="evolution_proposal", source_event_id=evd_2,
                   returned_ids=["ko-p2"], returned_source_event_ids=["src-p2"]),
        _query_row("q-p3-dup", caller_decision_type="evolution_proposal", source_event_id=evd_dup,
                   returned_ids=["ko-p3"], returned_source_event_ids=["src-p3"]),
    ]
    labels_503, summary_503 = recover_owner_labels(
        rows_503, tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=http_page2_503,
    )
    assert labels_503 == {}
    assert len(calls_503) == 2  # page 1 + failed page 2; q-p2 and q-p3-dup used cached incomplete result
    assert summary_503["bounds_and_cost"]["owner_reads_truncated"] is True
    excl_503 = summary_503["by_caller_path"]["evolution_child"]["excluded_by_reason"]
    assert excl_503["owner_unavailable:research:http_503"] == 2
    assert excl_503["unverified_request_binding"] == 1
    assert any(u["owner"] == "research" and u["reason"] == "http_503" for u in summary_503["unavailable_sources"])

    # Case 2: MAX_RUN_PAGES exhausted with non-empty next_cursor -> treated as truncated, never labels, cached across hits.
    calls_trunc: list[tuple[tuple[str, str], ...]] = []

    def http_endless_pages(endpoint, owner, path, *, tenant_id, budget, params=None):
        budget.owner_reads_attempted += 1
        budget.owner_reads_succeeded += 1
        param_tuple = tuple(params or ())
        calls_trunc.append(param_tuple)
        page_num = len(calls_trunc)
        items = (
            [
                _run_row("r1", evd_1, cf_1, "evidence:search_excerpt:ko-p1"),
                _run_row("r2", evd_2, cf_2, "evidence:search_excerpt:ko-p2"),
            ]
            if page_num == 1
            else []
        )
        return {"items": items, "next_cursor": f"cursor-{page_num + 1}"}

    labels_trunc, summary_trunc = recover_owner_labels(
        rows_503[:2], tenant_id="t1", personas=["p1"], owner_config=cfg, budget=ReadBudget(), http_get=http_endless_pages,
    )
    assert labels_trunc == {}
    assert len(calls_trunc) == MAX_RUN_PAGES
    assert summary_trunc["bounds_and_cost"]["owner_reads_truncated"] is True
    excl_trunc = summary_trunc["by_caller_path"]["evolution_child"]["excluded_by_reason"]
    assert excl_trunc["owner_unavailable:research:owner_pagination_truncated"] == 2
    assert any(
        u["owner"] == "research" and u["reason"] == "owner_pagination_truncated"
        for u in summary_trunc["unavailable_sources"]
    )


def test_pg_owner_label_recovery_tenant_and_persona_isolation_end_to_end(tmp_path, monkeypatch):
    """Real PostgreSQL RLS: evaluator joins owner citations & helped marks strictly within tenant+persona scope."""
    import json
    import os
    import uuid
    from services.search.evaluation.run_retrieval_eval import _case_decision_id, main
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalHitItem

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")

    for var in (
        "PANTHEON_PERSONA_API_URL", "PANTHEON_RESEARCH_API_URL",
        "PANTHEON_MEMORY_API_URL", "PANTHEON_CONSULTATION_API_URL",
        "PANTHEON_CONSULTATION_SERVICE_URL", "PANTHEON_BFF_URL",
        "PANTHEON_BFF_OODA_PACKET_STORE", "PANTHEON_PERSONA_MEMORY_STORE_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    engine = Mock(dimension=1024, model_name="intfloat/multilingual-e5-large")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()

    tag = uuid.uuid4().hex[:8]
    tenant_a, tenant_b = f"eval-own-a-{tag}", f"eval-own-b-{tag}"

    def _hit(ko_id: str, src_id: str) -> RetrievalHitItem:
        return RetrievalHitItem(
            id=ko_id, record_kind="knowledge_object", score=0.9, title=ko_id, search_text=ko_id,
            content_ref=None, citation_label=None, evidence_bundle_id=None, evidence_item_id=src_id,
            component_scores={}, metadata={"source_event_id": src_id}, updated_at=None,
            ranker_version="postgres-hybrid-rrf-v1",
        )

    pkt_a_cite = f"ooda-persona-a1-{tag}-" + "1" * 40
    pkt_a_help = f"ooda-persona-a2-{tag}-" + "2" * 40
    pkt_a_dup = f"ooda-persona-ad-{tag}-" + "3" * 40
    pkt_a_other = f"ooda-persona-ao-{tag}-" + "4" * 40
    pkt_b_owner = f"ooda-persona-b1-{tag}-" + "5" * 40

    ctx_a_owner = SearchAccessContext(tenant_id=tenant_a, persona_id="owner")
    ctx_a_other = SearchAccessContext(tenant_id=tenant_a, persona_id="other")
    ctx_b_owner = SearchAccessContext(tenant_id=tenant_b, persona_id="owner")

    backend.record_query(
        context=ctx_a_owner, request_id=f"case-file-{pkt_a_cite}", query="台積電 法說 毛利率",
        retrieval_mode="hybrid", hits=[_hit("ko-a-cited", "src-a-cited"), _hit("ko-a-unrel", "src-a-unrel")],
        latency_ms=4.0, caller_decision_type="weight_change", source_event_id=pkt_a_cite,
    )
    backend.record_query(
        context=ctx_a_owner, request_id=f"case-file-{pkt_a_help}", query="記憶體 庫存 週期",
        retrieval_mode="hybrid", hits=[_hit("pm-a-helped", "src-a-helped"), _hit("ko-a-noise", "src-a-noise")],
        latency_ms=5.0, caller_decision_type="weight_change", source_event_id=pkt_a_help,
    )
    # Duplicate retry for pkt_a_dup -> both rows must remain unlabelled
    for _ in range(2):
        backend.record_query(
            context=ctx_a_owner, request_id=f"case-file-{pkt_a_dup}", query="重複查詢 事件",
            retrieval_mode="hybrid", hits=[_hit("ko-a-dup", "src-a-dup")],
            latency_ms=3.0, caller_decision_type="weight_change", source_event_id=pkt_a_dup,
        )
    # Other persona in Tenant A -> invisible to --persona owner
    backend.record_query(
        context=ctx_a_other, request_id=f"case-file-{pkt_a_other}", query="他者私有查詢",
        retrieval_mode="hybrid", hits=[_hit("ko-other", "src-other")],
        latency_ms=3.0, caller_decision_type="weight_change", source_event_id=pkt_a_other,
    )
    # Same persona name in Tenant B -> invisible to --tenant tenant_a
    backend.record_query(
        context=ctx_b_owner, request_id=f"case-file-{pkt_b_owner}", query="跨租戶私有查詢",
        retrieval_mode="hybrid", hits=[_hit("ko-b-owner", "src-b-owner")],
        latency_ms=3.0, caller_decision_type="weight_change", source_event_id=pkt_b_owner,
    )

    cf_a = _signed_case_file(decision_type="weight_change", tenant_id=tenant_a, persona_id="owner",
                             evidence_ids=["ko-a-cited", "ko-a-unrel"])
    cf_a_dup = _signed_case_file(decision_type="weight_change", tenant_id=tenant_a, persona_id="owner",
                                 evidence_ids=["ko-a-dup"])
    cf_a_other = _signed_case_file(decision_type="weight_change", tenant_id=tenant_a, persona_id="other",
                                   evidence_ids=["ko-other"])
    cf_b_owner = _signed_case_file(decision_type="weight_change", tenant_id=tenant_b, persona_id="owner",
                                   evidence_ids=["ko-b-owner"])

    ooda_store = tmp_path / "pg_ooda.jsonl"
    ooda_store.write_text("\n".join(json.dumps(pkt) for pkt in [
        {
            "packet_id": pkt_a_cite, "tenant_id": tenant_a, "persona_ids": ["owner"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal", "case_files": {cf_a["case_file_id"]: cf_a},
                "decisions": [{"case_file_id": cf_a["case_file_id"], "case_file_digest": cf_a["digest"],
                               "cited_case_file_item_ids": ["evidence:search_excerpt:ko-a-cited"]}],
            },
        },
        {
            "packet_id": pkt_a_dup, "tenant_id": tenant_a, "persona_ids": ["owner"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal", "case_files": {cf_a_dup["case_file_id"]: cf_a_dup},
                "decisions": [{"case_file_id": cf_a_dup["case_file_id"], "case_file_digest": cf_a_dup["digest"],
                               "cited_case_file_item_ids": ["evidence:search_excerpt:ko-a-dup"]}],
            },
        },
        {
            "packet_id": pkt_a_other, "tenant_id": tenant_a, "persona_ids": ["other"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal", "case_files": {cf_a_other["case_file_id"]: cf_a_other},
                "decisions": [{"case_file_id": cf_a_other["case_file_id"], "case_file_digest": cf_a_other["digest"],
                               "cited_case_file_item_ids": ["evidence:search_excerpt:ko-other"]}],
            },
        },
        {
            "packet_id": pkt_b_owner, "tenant_id": tenant_b, "persona_ids": ["owner"], "status": "closed",
            "persona_cycle": {
                "phase": "terminal", "case_files": {cf_b_owner["case_file_id"]: cf_b_owner},
                "decisions": [{"case_file_id": cf_b_owner["case_file_id"], "case_file_digest": cf_b_owner["digest"],
                               "cited_case_file_item_ids": ["evidence:search_excerpt:ko-b-owner"]}],
            },
        },
    ]) + "\n", encoding="utf-8")

    help_dec = _case_decision_id(tenant_a, "owner", pkt_a_help, 0)
    pm_store = tmp_path / "pg_pm.json"
    pm_store.write_text(json.dumps([{
        "memory_id": "pm-a-helped", "tenant_id": tenant_a, "persona_id": "owner",
        "source_event_id": "src-a-helped",
        "usefulness_marks": {
            help_dec: {
                "decision_id": help_dec, "case_file_id": "cf-help",
                "cited_item_ids": ["lessons:memory_persona_private:pm-a-helped"],
                "outcome": "helped", "reason": "frozen_pool_net_of_costs_daily_return_sum",
                "evidence_refs": [pkt_a_help], "window_end": "2026-12-03",
            },
        },
    }]), encoding="utf-8")

    # 1. Tenant A + authorized persona 'owner': sees 4 rows (cite, help, 2x dup), labels exactly 2, zero cross-scope leakage.
    rep_a_owner = tmp_path / "rep_a_owner.json"
    code = main([
        "--dsn", dsn, "--tenant", tenant_a, "--persona", "owner",
        "--ooda-packet-store", str(ooda_store), "--persona-memory-store", str(pm_store),
        "--report", str(rep_a_owner),
    ])
    assert code == 2  # still enforces MIN_QUERIES=150
    out_a = json.loads(rep_a_owner.read_text(encoding="utf-8"))
    assert out_a["status"] == "unavailable"
    assert "Only 2 real labelled queries" in out_a["reason"]
    rec_a = out_a["label_recovery"]
    assert rec_a["read_only"] is True and rec_a["writes_performed"] == 0
    assert rec_a["totals"]["scanned"] == 4
    assert rec_a["totals"]["labelled"] == 2
    assert rec_a["totals"]["labelled_from_owner_citation"] == 1
    assert rec_a["totals"]["labelled_from_memory_helped"] == 1
    assert rec_a["by_caller_path"]["persona_cycle"]["excluded_by_reason"]["duplicate_requests_for_event"] == 2

    # 2. Tenant A without --persona: sees 0 private rows and 0 labels.
    rep_a_pub = tmp_path / "rep_a_pub.json"
    assert main(["--dsn", dsn, "--tenant", tenant_a, "--ooda-packet-store", str(ooda_store),
                 "--report", str(rep_a_pub)]) == 2
    out_pub = json.loads(rep_a_pub.read_text(encoding="utf-8"))
    assert out_pub["label_recovery"]["totals"]["scanned"] == 0
    assert out_pub["label_recovery"]["totals"]["labelled"] == 0

    # 3. Tenant A + --persona other: sees only 'other' (1 scanned, 1 labelled); never sees 'owner'.
    rep_a_other = tmp_path / "rep_a_other.json"
    assert main(["--dsn", dsn, "--tenant", tenant_a, "--persona", "other",
                 "--ooda-packet-store", str(ooda_store), "--persona-memory-store", str(pm_store),
                 "--report", str(rep_a_other)]) == 2
    out_other = json.loads(rep_a_other.read_text(encoding="utf-8"))
    assert out_other["label_recovery"]["totals"]["scanned"] == 1
    assert out_other["label_recovery"]["totals"]["labelled"] == 1

    # 4. Tenant B + --persona owner: sees only Tenant B's row (1 scanned, 1 labelled); never sees Tenant A.
    rep_b = tmp_path / "rep_b.json"
    assert main(["--dsn", dsn, "--tenant", tenant_b, "--persona", "owner",
                 "--ooda-packet-store", str(ooda_store), "--persona-memory-store", str(pm_store),
                 "--report", str(rep_b)]) == 2
    out_b = json.loads(rep_b.read_text(encoding="utf-8"))
    assert out_b["label_recovery"]["totals"]["scanned"] == 1
    assert out_b["label_recovery"]["totals"]["labelled"] == 1

    # 5. Bounded cohort (--max-queries 1) reports truncation AND still refuses duplicate retry even when only 1 copy fits in LIMIT.
    rep_bounded = tmp_path / "rep_bounded.json"
    assert main(["--dsn", dsn, "--tenant", tenant_a, "--persona", "owner", "--max-queries", "1",
                 "--ooda-packet-store", str(ooda_store), "--persona-memory-store", str(pm_store),
                 "--report", str(rep_bounded)]) == 2
    out_bounded = json.loads(rep_bounded.read_text(encoding="utf-8"))
    assert out_bounded["label_recovery"]["bounds_and_cost"]["max_queries"] == 1
    assert out_bounded["label_recovery"]["bounds_and_cost"]["queries_scanned"] == 1
    assert out_bounded["label_recovery"]["bounds_and_cost"]["queries_truncated"] is True
    assert out_bounded["label_recovery"]["totals"]["labelled"] == 0
    assert out_bounded["label_recovery"]["by_caller_path"]["persona_cycle"]["excluded_by_reason"]["duplicate_requests_for_event"] == 1

    # 6. Confirm zero writes occurred in retrieval_query_labels.
    with backend._get_connection() as conn, conn.cursor() as cur:
        for t, p in ((tenant_a, "owner"), (tenant_a, "other"), (tenant_b, "owner")):
            cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (t,))
            cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (p,))
            cur.execute("SELECT count(*) AS n FROM retrieval_query_labels")
            assert cur.fetchone()["n"] == 0


# ---- RETRIEVAL-MODEL-EVAL-REAL-QUERIES-20261113-DEV -------------------------
# Same-batch five-mode completeness. Every row is an offline fixture: it proves
# the admission logic and ranx wiring, never retrieval quality or hosted coverage.
# The replay itself is covered in test_retrieval_eval_replay.py.

_FIVE_RANKERS = (
    "keyword-v1", "postgres-fts-v1", "postgres-pgvector-v1", "postgres-hybrid-rrf-v1", "hybrid-bm25-rerank-v1",
)


def _mode_rows(mode, queries=range(150)):
    """Logged requests of one retrieval_mode."""
    return [{"query_log_id": f"{mode}-{i}", "tenant_id": "default", "persona_id": None,
             "workspace_id": None, "query_text": "查詢" * (i + 1) + f" {i}", "model_name": "fixture-model",
             "retrieval_mode": mode, "returned_source_event_ids": [f"e{i}", "other"], "latency_ms": 5.0}
            for i in queries]


def _ranked(logged, rankers=_FIVE_RANKERS):
    """One replayed ranking per (logged query, ranker)."""
    return [{**row, "ranker_version": ranker} for ranker in rankers for row in logged]


def _labels(rows):
    return {r["query_log_id"]: {r["returned_source_event_ids"][0]} for r in rows}


@pytest.fixture
def runner(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path))
    from services.search.evaluation import run_retrieval_eval
    return run_retrieval_eval


def _reasons(comparison):
    return {(m.get("mode"), m["reason"]) for m in comparison["missing"]}


def test_complete_same_batch_scores_all_five_modes(runner):
    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    out = runner.score(rows, _labels(rows), _ranked(rows))
    assert out["labelled_queries"] == 150  # five rankings of a query are one query
    comparison = out["comparison"]
    assert comparison["status"] == "complete" and comparison["missing"] == []
    assert [m["mode"] for m in comparison["metrics"]] == list(runner.COMPARISON_MODES)
    assert all(m["queries"] == 150 and m["recall@10"] == 1.0 and m["p95_latency_ms"] == 5.0
               for m in comparison["metrics"])


def test_every_comparison_mode_has_exactly_one_ranker(runner):
    from services.search.evaluation.replay_rankings import KEYWORD_RANKER, RERANK_RANKER

    assert sorted(runner.RANKER_MODES) == sorted(_FIVE_RANKERS)
    assert sorted(runner.RANKER_MODES.values()) == sorted(runner.COMPARISON_MODES)
    assert runner.RANKER_MODES[KEYWORD_RANKER] == "keyword_fallback"
    assert runner.RANKER_MODES[RERANK_RANKER] == "hybrid_rerank"


def test_logged_rankings_of_every_mode_are_not_a_comparison(runner):
    rows = [r for mode in ("keyword", "full_text", "semantic", "hybrid") for r in _mode_rows(mode)]
    comparison, _ = runner.assess_comparison(rows, _labels(rows))
    assert comparison["status"] == "incomplete" and comparison["batch_queries"] == 150
    assert _reasons(comparison) == {(mode, "no_replayed_sample") for mode in runner.COMPARISON_MODES}


def test_repeating_queries_across_modes_does_not_reach_the_threshold(runner):
    rows = [r for mode in ("keyword", "semantic", "hybrid") for r in _mode_rows(mode, range(30))]
    with pytest.raises(ValueError, match="Only 30 real labelled queries"):
        runner.score(rows, _labels(rows))


@pytest.mark.parametrize("defect,expected", [
    ("absent_query", ("dense", "missing_queries")),
    ("absent_mode", ("dense", "no_replayed_sample")),
    ("duplicate", ("dense", "duplicate_samples")),
    ("latency_none", ("dense", "missing_latency")),
    ("latency_zero", ("dense", "missing_latency")),
    ("latency_nan", ("dense", "missing_latency")),
    ("labels_differ", (None, "label_mismatch")),
    ("unlabelled", (None, "label_mismatch")),
    ("other_persona", ("dense", "missing_queries")),
    ("mixed_model", (None, "mixed_model_identity")),
    ("no_model", (None, "missing_model_identity")),
    ("refused", ("dense", "mode_unavailable")),
    ("truncated", (None, "cohort_truncated")),
])
def test_one_defect_leaves_the_batch_incomplete(runner, defect, expected):
    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    labels = _labels(rows)
    ranked = _ranked(rows)
    target = next(r for r in ranked if r["ranker_version"] == "postgres-pgvector-v1")
    qid = target["query_log_id"]
    refusals = []
    if defect in ("absent_query", "refused"):
        ranked.remove(target)
        if defect == "refused":
            refusals = [{"reason": "mode_unavailable", "mode": "dense", "detail": "boom", "query_log_ids": [qid]}]
    elif defect == "absent_mode":
        ranked = [r for r in ranked if r["ranker_version"] != "postgres-pgvector-v1"]
    elif defect == "duplicate":
        ranked.append(dict(target))
    elif defect.startswith("latency_"):
        target["latency_ms"] = {"none": None, "zero": 0.0, "nan": float("nan")}[defect[8:]]
    elif defect in ("labels_differ", "unlabelled"):
        rows.append({**rows[0], "query_log_id": "again"})  # the same query served twice
        if defect == "labels_differ":
            labels["again"] = {"different"}
    elif defect == "other_persona":
        target["persona_id"] = "p2"
    elif defect in ("mixed_model", "no_model"):
        target["model_name"] = "other-model" if defect == "mixed_model" else ""
    out = runner.score(rows, labels, ranked, refusals=refusals, cohort_truncated=defect == "truncated")
    assert out["comparison"]["status"] == "incomplete" and out["comparison"]["metrics"] == []
    assert expected in _reasons(out["comparison"])
    assert out["group_diagnostics"]  # diagnostics survive an incomplete comparison


def _run_cli(runner, monkeypatch, capsys, rows, labels, rankers=_FIVE_RANKERS):
    """Formal CLI path with the database read and the replay replaced."""
    import json

    for index, row in enumerate(rows):
        row.setdefault("origin", "live_request")
        if row["persona_id"] is None:
            row["persona_id"] = "owner"
        row.setdefault("persona_private", True)
        row.setdefault("request_id", f"r-{index}")
    _install_cited_cohort(monkeypatch, rows, citations=labels)

    def _replay(eligible, eligible_labels, **_):
        batch, _mismatched = runner.query_batch(eligible, eligible_labels)
        return _ranked([group[0] for group in batch.values()], rankers), []

    monkeypatch.setattr(runner, "replay_batch", _replay)
    code = runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner"])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("rankers,code,status", [
    (_FIVE_RANKERS, 0, "comparison_complete_pending_independent_review"),
    (_FIVE_RANKERS[:-1], 2, "comparison_incomplete"),
])
def test_cli_exit_status_follows_batch_completeness(runner, monkeypatch, capsys, rankers, code, status):
    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    got, report = _run_cli(runner, monkeypatch, capsys, rows, _labels(rows), rankers)
    assert got == code
    assert report["status"] == status and report["accepted"] is False
    assert report["label_recovery"]["totals"]["labelled_from_owner_citation"] == 150
    assert len(report["replay"]) == 150 * len(rankers)
    assert not {"query_text", "persona_id"} & set(report["replay"][0])


def test_cli_without_recorded_contexts_reads_nothing_and_stays_incomplete(runner, monkeypatch, capsys):
    """The real replay step: with no recorded context no backend or repository is even built."""
    import json

    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    for index, row in enumerate(rows):
        row.update(origin="live_request", persona_id="owner", persona_private=True, request_id=f"r-{index}")
    _install_cited_cohort(monkeypatch, rows, citations=_labels(rows))
    assert runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "comparison_incomplete" and report["replay"] == []
    refused = next(m for m in report["comparison"]["missing"] if m["reason"] == "access_context_unavailable")
    assert refused["rows"] == 150 and len(refused["query_log_ids"]) == 20
    assert report["group_diagnostics"][0]["mode"] == "hybrid"


@pytest.mark.parametrize("probe_mode", ["semantic", "hybrid"])
@pytest.mark.parametrize("ineligible", [
    {"request_id": "probe-{i}"},
    {"origin": "backfill"},
    {"tenant_id": "other"},
    {"persona_id": "unauthorized", "persona_private": True},
])
def test_cli_ineligible_requests_are_not_in_the_batch(runner, monkeypatch, capsys, ineligible, probe_mode):
    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    labels = _labels(rows)
    for i, row in enumerate(_mode_rows(probe_mode)):
        row["query_log_id"] = f"excluded-{i}"
        row["query_text"] += " 排除"
        row.update({k: v.format(i=i) if isinstance(v, str) else v for k, v in ineligible.items()})
        if "request_id" not in ineligible:
            labels[row["query_log_id"]] = {"other"}
        rows.append(row)
    code, report = _run_cli(runner, monkeypatch, capsys, rows, labels)
    assert report["label_recovery"]["totals"]["excluded"] == 150
    assert report["comparison"]["batch_queries"] == 150
    assert not any(r["query_log_id"].startswith("excluded-") for r in report["replay"])
    assert code == 0


def test_cli_eligible_unlabelled_requests_stay_a_mismatch_diagnostic(runner, monkeypatch, capsys):
    pytest.importorskip("ranx")
    rows = _mode_rows("hybrid")
    labels = _labels(rows)
    rows += _mode_rows("semantic")
    code, report = _run_cli(runner, monkeypatch, capsys, rows, labels)
    assert code == 2
    assert (None, "label_mismatch") in _reasons(report["comparison"])


@pytest.mark.parametrize("failure", ["templated", "scoring_error"])
def test_cli_never_reports_complete_when_scoring_fails(runner, monkeypatch, capsys, failure):
    rows = _mode_rows("hybrid")
    labels = _labels(rows)
    if failure == "templated":
        for index, row in enumerate(rows):
            row["query_text"] = f"台積電 {index} 營收"
    else:
        def _boom(samples):
            raise RuntimeError("ranx failed")

        monkeypatch.setattr(runner, "_evaluate", _boom)
    code, report = _run_cli(runner, monkeypatch, capsys, rows, labels)
    assert code == 2 and report["status"] == "unavailable"
    comparison = report["comparison"]
    assert comparison["status"] == "incomplete" and comparison["metrics"] == []
    assert comparison["missing"][-1] == {"reason": "scoring_unavailable", "detail": report["reason"]}


def test_pg_cli_single_mode_above_threshold_is_comparison_incomplete(monkeypatch, tmp_path):
    """Real PostgreSQL: 150 labelled hybrid rows score as diagnostics and never as a comparison."""
    import json
    import os
    import uuid
    from services.search.evaluation.run_retrieval_eval import main
    from services.search.filters import SearchAccessContext
    from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalHitItem

    dsn = os.getenv("PANTHEON_RETRIEVAL_INTEGRATION_DSN")
    if not dsn:
        pytest.skip("Set PANTHEON_RETRIEVAL_INTEGRATION_DSN for isolated pgvector integration")
    pytest.importorskip("ranx")
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path))
    engine = Mock(dimension=1024, model_name="intfloat/multilingual-e5-large")
    engine.is_ready.return_value = True
    backend = PostgresRetrievalBackend(dsn, embedding_engine=engine)
    backend.setup_schema()
    tenant = f"eval-batch-{uuid.uuid4().hex[:8]}"
    context = SearchAccessContext(tenant_id=tenant, persona_id="owner")
    hit = RetrievalHitItem(
        id="ko-1", record_kind="knowledge_object", score=1.0, title="t", search_text="s", content_ref=None,
        citation_label=None, evidence_bundle_id=None, evidence_item_id="src-1", component_scores={},
        metadata={}, updated_at=None, ranker_version="postgres-hybrid-rrf-v1")
    _install_meetings(monkeypatch, {i: {"ko-1"} for i in range(150)}, tenant=tenant)
    for i in range(150):
        backend.record_query(
            context=context, **_meeting_request(i), query="查詢" * (i + 1) + f" {i}", retrieval_mode="hybrid",
            hits=[hit], latency_ms=3.0)
    report_path = tmp_path / "report.json"
    assert main(["--dsn", dsn, "--tenant", tenant, "--persona", "owner", "--report", str(report_path)]) == 2
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "comparison_incomplete" and report["labelled_queries"] == 150
    assert report["group_diagnostics"][0]["mode"] == "hybrid"
    assert report["comparison"]["batch_queries"] == 150
    assert ("dense", "no_replayed_sample") in _reasons(report["comparison"])
    assert (None, "access_context_unavailable") in _reasons(report["comparison"])
