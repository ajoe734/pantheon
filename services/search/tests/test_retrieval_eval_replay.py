"""Five-mode replay: context admission, authorization boundary, ranker independence.

The offline tests use a stand-in for the PostgreSQL backend: they exercise the
real gateway, KeywordRetriever and BM25 second stage, but say nothing about the
PostgreSQL lexical, dense or hybrid rankings. Only the test_pg_* tests do, and
they run on the throwaway pgvector container of test_index_one_active_row_per_page and skip
only when Docker is unavailable. Their vectors are fixed test
vectors, so no test here measures retrieval quality.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import permutations
import json
import math
from types import SimpleNamespace
import uuid

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, JsonlEvidenceRepository
from services.knowledge.evidence.models import KnowledgeObject
from services.search.evaluation import replay_rankings, run_retrieval_eval as runner
from services.search.filters import SearchAccessContext
from services.search.tests.test_index_one_active_row_per_page import dsn as pgvector_dsn  # noqa: F401 - fixture
from services.source_ingestion.connectors import SourceRecord

NOW = datetime.now(timezone.utc)
VOCAB = ("營收", "法說", "毛利", "訂單", "庫存", "匯率", "殖利", "擴產")
QUERIES = [" ".join(words) for words in permutations(VOCAB, 3)][:150]
MODES = runner.COMPARISON_MODES


def _add(repository, tenant, name, text, *, relevance=0.1, available=None, access=("research",), persona_scope=(), workspace_scope=()):
    meta = {"tenant_id": tenant}
    source = SourceRecord(
        source_id=f"src-{name}", connector_id="notes", source_type="internal_note", title=name,
        content_ref=f"note://{name}", metadata={**meta, "access_scope": list(access)})
    item = EvidenceItem(
        evidence_item_id=f"evi-{name}", source_id=source.source_id, item_type="text_chunk",
        content_ref=f"note://{name}#1", citation_label=f"{name}#1", body=text, access_scope=list(access),
        metadata=dict(meta), **({"available_time": available} if available else {}))
    builder = EvidenceBundleBuilder(repository)
    bundle = builder.build_bundle(
        source_records=[source], evidence_items=[item], summary=name, created_by="test",
        evidence_bundle_id=f"bundle-{name}")
    repository.add_knowledge_object(KnowledgeObject(
        knowledge_object_id=f"ko-{name}", source_id=source.source_id, evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id, title=name, text=text, source_type="internal_note",
        license_scope="internal",
        access_scope=list(access), persona_scope=list(persona_scope), workspace_scope=list(workspace_scope),
        metadata={**meta, "relevance_score": relevance}))


def _corpus(path, tenant="default"):
    """Three readable notes that the rankers order differently, and five that must never be ranked."""
    repository = JsonlEvidenceRepository(path)
    common = " ".join(VOCAB)
    filler = " ".join(f"雜訊{i}" for i in range(200))
    _add(repository, tenant, "long", " ".join([common] * 5) + " " + filler)
    _add(repository, tenant, "short", common + " " + common)
    _add(repository, tenant, "flagged", common, relevance=0.9)
    _add(repository, f"{tenant}-other", "foreign-tenant", common)
    _add(repository, tenant, "foreign-persona", common, persona_scope=["someone-else"])
    _add(repository, tenant, "foreign-workspace", common, workspace_scope=["elsewhere"])
    _add(repository, tenant, "restricted", common, access=("risk-committee",))
    _add(repository, tenant, "future", common, available=NOW + timedelta(days=1))
    return repository


READABLE = {"evi-long", "evi-short", "evi-flagged"}


def _row(index=0, query=None, tenant="default", **extra):
    return {
        "query_log_id": f"q{index}", "tenant_id": tenant, "persona_id": "owner", "workspace_id": "w1",
        "persona_private": True, "origin": "live_request", "request_id": f"r-{index}",
        "query_text": query or QUERIES[index], "recorded_at": NOW, "retrieval_mode": "hybrid",
        "model_name": "test-vectors", "returned_source_event_ids": ["evi-long"], "latency_ms": 5.0, **extra,
    }


def _context(row, **extra):
    return {
        "request_id": row["request_id"], "tenant_id": row["tenant_id"], "persona_id": row["persona_id"],
        "workspace_id": row["workspace_id"], "role_refs": ["researcher"], "environment": "paper",
        "access_scopes": ["research"], "license_scopes": ["internal", "open"],
        "sensitivity_scopes": ["public", "internal"], "capital_pool_scopes": [], "entitlements": [],
        "purpose": "research", "require_citations": True, "as_of": None, "filters": {},
        "keyword_terms": [], **extra,
    }


class _Index:
    """Stand-in for the PostgreSQL backend. It authorizes nothing, so the gateway's checks are what is tested."""

    embedding_engine = SimpleNamespace(model_name="test-vectors", manifest={"revision": "test"})

    def __init__(self, repository, *, leave_out=(), broken_mode=None):
        order = ["long", "short", "flagged"]
        objects = repository.list_knowledge_objects()
        self.objects = sorted(
            (o for o in objects if o.knowledge_object_id not in leave_out),
            key=lambda o: order.index(o.title) if o.title in order else len(order))
        self.broken_mode = broken_mode
        self.calls = []

    def search(self, *, query, context, filters, top_k, mode, record_kind, exclude_ids=(), keyword_terms=()):
        self.calls.append(mode)
        if mode == self.broken_mode:
            raise RuntimeError("boom")
        ranker = {"full_text": "postgres-fts-v1", "semantic": "postgres-pgvector-v1",
                  "hybrid": "postgres-hybrid-rrf-v1"}[mode]
        return [
            SimpleNamespace(id=o.knowledge_object_id, ranker_version=ranker, score=0.5, component_scores={},
                            matched_terms=(), metadata={}, evidence_item_id=o.evidence_item_id)
            for o in self.objects if o.knowledge_object_id not in set(exclude_ids or ())
        ][:top_k]


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")


@pytest.fixture
def plain_text(monkeypatch):
    """The test corpus is already space separated, so no segmentation dictionary is needed."""
    monkeypatch.setattr(replay_rankings, "lexical_text", str)


def _replay(rows, contexts, repository, backend):
    return replay_rankings.replay(
        {runner._query_identity(row): [row] for row in rows}, contexts,
        backend=backend, repository=repository, modes=MODES)


def _by_mode(ranked):
    return {row["ranker_version"]: row for rows in ranked.values() for row in rows}


@pytest.mark.parametrize("broken,reason", [
    (None, "access_context_unavailable"),
    ({"tenant_id": "other"}, "access_context_mismatch"),
    ({"persona_id": "other"}, "access_context_mismatch"),
    ({"workspace_id": "other"}, "access_context_mismatch"),
    ({"request_id": "other"}, "access_context_mismatch"),
    ({"role_refs": []}, "access_context_invalid"),
    ({"license_scopes": []}, "access_context_invalid"),
    ({"access_scopes": "research"}, "access_context_invalid"),
    ({"filters": {"source_type": ["news"]}}, "access_context_invalid"),
    ({"as_of": "yesterday"}, "access_context_invalid"),
    ({"tenant": "default"}, "access_context_invalid"),
    ("missing_field", "access_context_invalid"),
])
def test_one_unusable_context_reads_no_document(broken, reason):
    rows = [_row(0), _row(1)]
    contexts = {row["query_log_id"]: _context(row) for row in rows}
    if broken is None:
        del contexts["q1"]
    elif broken == "missing_field":
        del contexts["q1"]["entitlements"]
    else:
        contexts["q1"].update(broken)
    # No backend and no repository: any read would fail this test.
    ranked, refusals = _replay(rows, contexts, repository=None, backend=None)
    assert ranked == {}
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [(reason, ["q1"])]


def test_one_query_with_two_recorded_scopes_is_not_replayed():
    rows = [_row(0), _row(1, query=QUERIES[0])]
    contexts = {"q0": _context(rows[0]), "q1": _context(rows[1], access_scopes=["research", "operator"])}
    ranked, refusals = replay_rankings.replay(
        {runner._query_identity(rows[0]): rows}, contexts, backend=None, repository=None, modes=MODES)
    assert ranked == {} and refusals[0]["reason"] == "access_context_conflict"


def test_every_mode_ranks_only_the_authorized_documents_as_of_the_request(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row()
    ranked, refusals = _replay([row], {"q0": _context(row)}, repository, _Index(repository))
    assert refusals == []
    rankings = _by_mode(ranked)
    assert set(rankings) == set(runner.RANKER_MODES)
    for ranking in rankings.values():
        assert set(ranking["returned_source_event_ids"]) == READABLE
        assert ranking["candidate_count"] == 3 and ranking["latency_ms"] > 0
    assert rankings["hybrid-bm25-rerank-v1"]["model_revision"] == "test"
    assert rankings["keyword-v1"]["model_name"] == ""


def test_time_boundary_is_the_earlier_of_recorded_at_and_stated_as_of(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    _add(repository, "default", "arrived", " ".join(VOCAB), available=NOW - timedelta(hours=1))
    for stated, recorded, visible in (
        (None, NOW, True),
        (None, NOW - timedelta(hours=2), False),
        ((NOW - timedelta(hours=2)).isoformat(), NOW, False),
        ((NOW + timedelta(days=30)).isoformat(), NOW, True),  # cannot move the boundary later
    ):
        row = _row(recorded_at=recorded)
        ranked, refusals = _replay([row], {"q0": _context(row, as_of=stated)}, repository, _Index(repository))
        assert refusals == []
        for ranking in _by_mode(ranked).values():
            assert ("evi-arrived" in ranking["returned_source_event_ids"]) is visible
            assert "evi-future" not in ranking["returned_source_event_ids"]


def test_second_stage_reorders_hybrid_and_keyword_path_is_not_the_index(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row(query="營收")
    rankings = _by_mode(_replay([row], {"q0": _context(row)}, repository, _Index(repository))[0])
    assert rankings["postgres-hybrid-rrf-v1"]["returned_source_event_ids"] == [
        "evi-long", "evi-short", "evi-flagged"]
    assert rankings["hybrid-bm25-rerank-v1"]["returned_source_event_ids"] == [
        "evi-short", "evi-flagged", "evi-long"]
    # KeywordRetriever follows the recorded relevance score.
    assert rankings["keyword-v1"]["returned_source_event_ids"][0] == "evi-flagged"


def test_authorized_document_missing_from_the_index_stops_that_query(tmp_path):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row()
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, repository, _Index(repository, leave_out={"ko-short"}))
    assert ranked == {} and refusals[0]["reason"] == "candidate_scope_mismatch"


def test_candidate_scope_above_the_bound_is_refused_not_sampled(tmp_path, monkeypatch):
    repository = _corpus(tmp_path / "e.jsonl")
    monkeypatch.setattr(replay_rankings, "MAX_CANDIDATES", 2)
    row = _row()
    ranked, refusals = _replay([row], {"q0": _context(row)}, repository, _Index(repository))
    assert ranked == {} and refusals[0]["reason"] == "candidate_scope_exceeds_bound"


def test_unavailable_mode_is_named_and_others_still_rank(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row()
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, repository, _Index(repository, broken_mode="full_text"))
    assert [(r["mode"], r["reason"]) for r in refusals] == [("lexical", "mode_unavailable")]
    assert len(_by_mode(ranked)) == 4


@pytest.mark.parametrize("broken_mode,code", [(None, 0), ("full_text", 2)])
def test_cli_replays_150_queries_through_all_five_modes(tmp_path, monkeypatch, capsys, plain_text,
                                                        broken_mode, code):
    """CLI wiring with a stand-in index; only the database read and the PostgreSQL backend are replaced."""
    pytest.importorskip("ranx")
    store = tmp_path / "e.jsonl"
    repository = _corpus(store)
    rows = [_row(i) for i in range(150)]
    contexts = tmp_path / "contexts.json"
    contexts.write_text(json.dumps({r["query_log_id"]: _context(r) for r in rows}), encoding="utf-8")
    meta = {"queries_scanned": 150, "queries_truncated": False, "duplicate_source_event_ids": []}
    monkeypatch.setattr(runner, "load_recorded_cohort",
                        lambda *a, **k: (rows, {r["query_log_id"]: {"evi-long"} for r in rows}, meta))
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend",
                        lambda dsn: _Index(repository, broken_mode=broken_mode))
    assert runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner",
                        "--replay-contexts", str(contexts), "--evidence-store", str(store)]) == code
    report = json.loads(capsys.readouterr().out)
    comparison = report["comparison"]
    if broken_mode:
        assert comparison["metrics"] == []
        assert {(m.get("mode"), m["reason"]) for m in comparison["missing"]} == {
            ("lexical", "mode_unavailable"), ("lexical", "no_replayed_sample")}
        return
    assert comparison["missing"] == [] and comparison["batch_queries"] == 150
    assert [m["mode"] for m in comparison["metrics"]] == list(MODES)
    assert all(m["queries"] == 150 and m["recall@10"] == 1.0 and math.isfinite(m["p95_latency_ms"])
               for m in comparison["metrics"])
    assert len(report["replay"]) == 750


def test_cli_refuses_a_missing_evidence_store(tmp_path, monkeypatch, capsys):
    contexts = tmp_path / "contexts.json"
    contexts.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **k: (
        [], {}, {"queries_scanned": 0, "queries_truncated": False, "duplicate_source_event_ids": []}))
    assert runner.main(["--dsn", "postgresql://unused/unused", "--replay-contexts", str(contexts)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable" and "--evidence-store" in report["reason"]


# ---- isolated pgvector -------------------------------------------------------


class _FixedVectors:
    """Deterministic test vectors: documents are closest to every query in the order long, short, flagged."""

    dimension = 1024
    model_name = "test-vectors"
    manifest = {"revision": "test"}

    def is_ready(self):
        return True

    def embed_query(self, query):
        return [1.0] + [0.0] * 1023

    def embed_documents(self, texts):
        angle = lambda text: 0.1 if "雜訊0" in text else (0.5 if "flagged" in text else 0.3)
        return [[math.cos(angle(t)), math.sin(angle(t))] + [0.0] * 1022 for t in texts]


@pytest.fixture
def pg_corpus(tmp_path, monkeypatch, pgvector_dsn):
    dsn = pgvector_dsn
    pytest.importorskip("ranx")
    from services.search import pg_retrieval
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record

    monkeypatch.setattr(pg_retrieval, "LocalEmbeddingEngine", _FixedVectors)
    # The corpus is already space separated. A segmentation dictionary would change what
    # "營收" is (jieba's bundled one cuts it into single characters that BM25 drops), and
    # this test is about the rankers, not the dictionary.
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    monkeypatch.setattr(replay_rankings, "lexical_text", str)
    tenant = f"replay-{uuid.uuid4().hex[:10]}"
    store = tmp_path / "e.jsonl"
    repository = _corpus(store, tenant)
    backend = pg_retrieval.PostgresRetrievalBackend(dsn)
    backend.setup_schema()
    records = [_knowledge_object_to_retrieval_record(ko, repository)
               for ko in repository.list_knowledge_objects()]
    assert backend.upsert_documents([
        record.__class__(**{**record.__dict__,
                            "embedding": _FixedVectors().embed_documents([record.search_text])[0]})
        for record in records
    ]) == len(records)
    yield SimpleNamespace(dsn=dsn, tenant=tenant, store=store, repository=repository, backend=backend)
    for record in records:
        backend.delete_document(record.id, tenant_id=record.tenant_id, hard=True)


def test_pg_rankers_are_independent_and_scoped(pg_corpus):
    row = _row(query="營收", tenant=pg_corpus.tenant)
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, pg_corpus.repository, replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn))
    assert refusals == []
    rankings = _by_mode(ranked)
    assert set(rankings) == set(runner.RANKER_MODES)
    order = {ranker: r["returned_source_event_ids"] for ranker, r in rankings.items()}
    assert all(set(ids) == READABLE for ids in order.values()), order
    assert order["keyword-v1"][0] == "evi-flagged"
    assert order["postgres-fts-v1"][0] == "evi-long"
    assert order["postgres-hybrid-rrf-v1"][0] == "evi-long"
    assert order["hybrid-bm25-rerank-v1"][0] == "evi-short"


def test_pg_replay_session_refuses_writes(pg_corpus):
    import psycopg

    with replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn)._get_connection() as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM search_retrieval_index")


def test_pg_cli_five_mode_comparison_writes_nothing(pg_corpus, tmp_path):
    context = SearchAccessContext(tenant_id=pg_corpus.tenant, persona_id="owner", workspace_id="w1")
    hit = SimpleNamespace(id="ko-long", metadata={}, evidence_item_id="evi-long")
    for i, query in enumerate(QUERIES):
        query_log_id = pg_corpus.backend.record_query(
            context=context, request_id=f"r-{i}", query=query, retrieval_mode="hybrid", hits=[hit],
            latency_ms=3.0)
        pg_corpus.backend.record_label(
            tenant_id=pg_corpus.tenant, query_log_id=query_log_id, source_event_id="evi-long",
            labelled_by="reviewer", persona_id="owner")
    logged = pg_corpus.backend.list_query_log(context)
    contexts = tmp_path / "contexts.json"
    contexts.write_text(json.dumps({str(r["query_log_id"]): _context(r) for r in logged}), encoding="utf-8")
    report_path = tmp_path / "report.json"
    assert runner.main([
        "--dsn", pg_corpus.dsn, "--tenant", pg_corpus.tenant, "--persona", "owner",
        "--replay-contexts", str(contexts), "--evidence-store", str(pg_corpus.store),
        "--report", str(report_path)]) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [m["mode"] for m in report["comparison"]["metrics"]] == list(MODES)
    assert len(pg_corpus.backend.list_query_log(context)) == len(logged) == 150
