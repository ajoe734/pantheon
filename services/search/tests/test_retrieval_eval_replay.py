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
from services.search.evaluation.replay_context import build_replay_context
from services.search.filters import SearchAccessContext, SearchRequest
from services.search.tests.test_index_one_active_row_per_page import dsn as pgvector_dsn  # noqa: F401 - fixture
from services.source_ingestion.connectors import SourceRecord

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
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


KEY = b"test-signing-key"


def _sign(row, entry):
    return {**entry, "signature": replay_rankings.sign_context(KEY, row["query_text"], entry)}


def _context(row, *, access_scopes=("research",), as_of=None, keyword_terms=()):
    context = SearchAccessContext(
        tenant_id=row["tenant_id"], persona_id=row["persona_id"], workspace_id=row["workspace_id"],
        access_scopes=access_scopes, as_of=as_of,
    )
    request = SearchRequest(
        query=row["query_text"], request_id=row["request_id"], retrieval_mode=row["retrieval_mode"],
        persona_id=context.persona_id, workspace_id=context.workspace_id, keyword_terms=keyword_terms,
    )
    return build_replay_context(
        request, context, query_log_id=row["query_log_id"], signing_key=KEY, query_text=row["query_text"]
    )


class _Index:
    """Stand-in for the PostgreSQL backend. It authorizes nothing, so the gateway's checks are what is tested."""

    embedding_engine = SimpleNamespace(model_name="test-vectors", manifest={"revision": "test"})

    def __init__(self, repository, *, leave_out=(), broken_mode=None):
        order = ["long", "short", "flagged"]
        objects = repository.list_knowledge_objects()
        self.repository = repository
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
        from services.search.index_pipeline import _knowledge_object_to_retrieval_record

        projected = {o.knowledge_object_id: _knowledge_object_to_retrieval_record(o, self.repository)
                     for o in self.objects}
        return [
            SimpleNamespace(id=o.knowledge_object_id, ranker_version=ranker, score=0.5, component_scores={},
                            matched_terms=(), metadata={}, evidence_item_id=o.evidence_item_id,
                            evidence_bundle_id=o.evidence_bundle_id,
                            title=projected[o.knowledge_object_id].title,
                            search_text=projected[o.knowledge_object_id].search_text)
            for o in self.objects if o.knowledge_object_id not in set(exclude_ids or ())
        ][:top_k]


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())


@pytest.fixture
def plain_text(monkeypatch):
    """The test corpus is already space separated, so no segmentation dictionary is needed."""
    monkeypatch.setattr(replay_rankings, "lexical_text", str)


def _replay(rows, contexts, repository, backend):
    return replay_rankings.replay(
        {runner._query_identity(row): [row] for row in rows}, contexts,
        backend=backend, repository=repository, modes=MODES, signing_key=KEY)


def _by_mode(ranked):
    return {row["ranker_version"]: row for rows in ranked.values() for row in rows}


@pytest.mark.parametrize("broken,reason", [
    (None, "access_context_unavailable"),
    ({"tenant_id": "other"}, "access_context_mismatch"),
    ({"persona_id": "other"}, "access_context_mismatch"),
    ({"workspace_id": "other"}, "access_context_mismatch"),
    ({"request_id": "other"}, "access_context_mismatch"),
    ({"query_log_id": "other"}, "access_context_mismatch"),
    ({"role_refs": []}, "access_context_invalid"),
    ({"license_scopes": []}, "access_context_invalid"),
    ({"access_scopes": "research"}, "access_context_invalid"),
    ({"filters": {"source_type": ["news"]}}, "access_context_invalid"),
    ({"as_of": "yesterday"}, "access_context_invalid"),
    ({"tenant": "default"}, "access_context_invalid"),
    ("missing_field", "access_context_invalid"),
    ("missing_query_log_id", "access_context_invalid"),
])
def test_one_unusable_context_reads_no_document(broken, reason):
    rows = [_row(0), _row(1)]
    contexts = {row["query_log_id"]: _context(row) for row in rows}
    if broken is None:
        del contexts["q1"]
    elif broken == "missing_field":
        del contexts["q1"]["entitlements"]
    elif broken == "missing_query_log_id":
        del contexts["q1"]["query_log_id"]
    else:
        contexts["q1"] = _sign(rows[1], {**contexts["q1"], **broken})
    # No backend and no repository: any read would fail this test.
    ranked, refusals = _replay(rows, contexts, repository=None, backend=None)
    assert ranked == {}
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [(reason, ["q1"])]


def test_one_query_with_two_recorded_scopes_is_not_replayed():
    rows = [_row(0), _row(1, query=QUERIES[0])]
    contexts = {"q0": _context(rows[0]), "q1": _context(rows[1], access_scopes=["research", "operator"])}
    ranked, refusals = replay_rankings.replay(
        {runner._query_identity(rows[0]): rows}, contexts, backend=None, repository=None, modes=MODES,
        signing_key=KEY)
    assert ranked == {} and refusals[0]["reason"] == "access_context_conflict"


def test_unsigned_edited_or_misbound_context_is_refused_before_any_read():
    rows = [_row(0)]
    good = _context(rows[0])
    widened = {**good, "access_scopes": ["research", "risk-committee"]}  # edited after signing
    bad_time = _sign(rows[0], {**good, "filters": {"available_time_lte": "invalid"}})
    unsigned = {k: v for k, v in good.items() if k != "signature"}
    other_query = _sign({**rows[0], "query_text": QUERIES[1]}, unsigned)  # signed for another query text
    for entry, reason in ((widened, "access_context_untraceable"), (bad_time, "access_context_invalid"),
                          (other_query, "access_context_untraceable"), ({**unsigned, "signature": ""},
                                                                        "access_context_untraceable")):
        ranked, refusals = _replay(rows, {"q0": entry}, repository=None, backend=None)
        assert ranked == {} and [r["reason"] for r in refusals] == [reason]
    # no key configured: nothing is traceable
    ranked, refusals = replay_rankings.replay(
        {runner._query_identity(rows[0]): rows}, {"q0": good}, backend=None, repository=None, modes=MODES)
    assert ranked == {} and refusals[0]["reason"] == "access_context_untraceable"


def test_cli_checks_contexts_before_opening_the_evidence_file(tmp_path, monkeypatch, capsys):
    rows = [_row(i) for i in range(150)]
    store = tmp_path / "bad.jsonl"
    store.write_text("not json\n", encoding="utf-8")
    contexts = tmp_path / "contexts.json"
    contexts.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **k: (
        rows, {r["query_log_id"]: {"evi-long"} for r in rows},
        {"queries_scanned": 150, "queries_truncated": False, "duplicate_source_event_ids": []}))
    assert runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner",
                        "--replay-contexts", str(contexts), "--evidence-store", str(store)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert {m["reason"] for m in report["comparison"]["missing"]} >= {"access_context_unavailable"}
    assert "EvidenceValidationError" not in json.dumps(report) and report["comparison"]["metrics"] == []


def test_keyword_terms_are_never_dropped_for_the_fallback_mode(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row()
    ranked, refusals = _replay([row], {"q0": _context(row, keyword_terms=["unmatchedword"])},
                               repository, _Index(repository))
    assert [(r["mode"], r["reason"]) for r in refusals] == [("keyword_fallback", "mode_unavailable")]
    assert "keyword_terms_require_postgres_retrieval" in refusals[0]["detail"]


def test_index_row_that_is_not_the_repository_document_is_a_scope_mismatch(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    row = _row()

    class _Swapped(_Index):
        def search(self, **kwargs):
            hits = super().search(**kwargs)
            for hit in hits:
                if hit.id == "ko-long":
                    hit.evidence_item_id = "evi-other-version"
            return hits

    ranked, refusals = _replay([row], {"q0": _context(row)}, repository, _Swapped(repository))
    assert ranked == {} and [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]


def test_rows_report_the_query_log_id_whose_context_was_used(tmp_path, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    newer, older = _row(0, query=QUERIES[0]), _row(1, query=QUERIES[0])
    older["recorded_at"] = NOW - timedelta(seconds=60)
    contexts = {"q0": _context(newer), "q1": _context(older)}
    ranked, refusals = replay_rankings.replay(
        {runner._query_identity(newer): [newer, older]}, contexts, backend=_Index(repository),
        repository=repository, modes=MODES, signing_key=KEY)
    rows = [r for group in ranked.values() for r in group]
    assert refusals == [] and {r["query_log_id"] for r in rows} == {"q1"}
    assert all(abs((replay_rankings._timestamp(r["as_of"]) - older["recorded_at"]).total_seconds()) < 1 for r in rows)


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
    rows = [_row(i) for i in range(150)]
    contexts = tmp_path / "contexts.json"
    contexts.write_text(json.dumps({r["query_log_id"]: _context(r) for r in rows}), encoding="utf-8")
    monkeypatch.setattr(runner, "load_recorded_cohort", lambda *a, **k: (
        rows, {r["query_log_id"]: {"evi-long"} for r in rows},
        {"queries_scanned": 150, "queries_truncated": False, "duplicate_source_event_ids": []}))
    assert runner.main(["--dsn", "postgresql://unused/unused", "--persona", "owner",
                        "--replay-contexts", str(contexts)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "unavailable" and "--evidence-store" in report["reason"]


def test_keyword_fallback_reads_bounded_verified_view_without_relisting(tmp_path, monkeypatch, plain_text):
    repository = _corpus(tmp_path / "e.jsonl")
    backend = _Index(repository)
    row = _row()
    list_calls: list[object] = []
    original_list = repository.list_knowledge_objects

    def _counting_list(tenant_id=replay_rankings._UNSCOPED):
        list_calls.append(tenant_id)
        return original_list(tenant_id=tenant_id)

    monkeypatch.setattr(repository, "list_knowledge_objects", _counting_list)
    ranked, refusals = _replay([row], {"q0": _context(row)}, repository, backend)
    assert refusals == []
    # Only the initial scope scan calls list_knowledge_objects (tenant + legacy); keyword_fallback
    # and hybrid_rerank read the bounded verified view without re-listing the repository.
    assert list_calls == ["default", None]
    assert set(_by_mode(ranked)) == set(runner.RANKER_MODES)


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
    context = SearchAccessContext(
        tenant_id=pg_corpus.tenant, persona_id="owner", workspace_id="w1", access_scopes=("research",),
    )
    entries = {}
    hit = SimpleNamespace(id="ko-long", metadata={}, evidence_item_id="evi-long")
    for i, query in enumerate(QUERIES):
        request = SearchRequest(
            request_id=f"r-{i}", query=query, retrieval_mode="hybrid",
            persona_id=context.persona_id, workspace_id=context.workspace_id,
        )
        query_log_id = pg_corpus.backend.record_query(
            context=context, request_id=request.request_id, query=query, retrieval_mode=request.retrieval_mode, hits=[hit],
            latency_ms=3.0)
        entry = build_replay_context(
            request, context, query_log_id=query_log_id, signing_key=KEY, query_text=query
        )
        entries[query_log_id] = entry
        pg_corpus.backend.record_label(
            tenant_id=pg_corpus.tenant, query_log_id=query_log_id, source_event_id="evi-long",
            labelled_by="reviewer", persona_id="owner")
    logged = pg_corpus.backend.list_query_log(context)
    contexts = tmp_path / "contexts.json"
    contexts.write_text(json.dumps(entries), encoding="utf-8")
    report_path = tmp_path / "report.json"
    assert runner.main([
        "--dsn", pg_corpus.dsn, "--tenant", pg_corpus.tenant, "--persona", "owner",
        "--replay-contexts", str(contexts), "--evidence-store", str(pg_corpus.store),
        "--report", str(report_path)]) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert [m["mode"] for m in report["comparison"]["metrics"]] == list(MODES)
    assert len(pg_corpus.backend.list_query_log(context)) == len(logged) == 150


def test_pg_keyword_terms_that_fallback_cannot_keep_make_that_mode_unavailable(pg_corpus):
    row = _row(query="營收", tenant=pg_corpus.tenant)
    ranked, refusals = _replay(
        [row], {"q0": _context(row, keyword_terms=["unmatchedword"])}, pg_corpus.repository,
        replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn))
    assert [(r["mode"], r["reason"]) for r in refusals if r["mode"] == "keyword_fallback"] == [
        ("keyword_fallback", "mode_unavailable")]
    assert "keyword_fallback" not in {r["mode"] for rows in ranked.values() for r in rows}


def test_pg_index_row_naming_another_evidence_item_is_a_scope_mismatch(pg_corpus):
    import psycopg

    with psycopg.connect(pg_corpus.dsn) as conn:
        conn.execute("UPDATE search_retrieval_index SET evidence_item_id = 'evi-other-version' WHERE id = 'ko-long'")
    row = _row(query="營收", tenant=pg_corpus.tenant)
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, pg_corpus.repository,
        replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn))
    assert ranked == {} and [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]


def test_pg_index_row_with_different_content_is_a_scope_mismatch(pg_corpus):
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record

    ko = next(o for o in pg_corpus.repository.list_knowledge_objects() if o.knowledge_object_id == "ko-long")
    record = _knowledge_object_to_retrieval_record(ko, pg_corpus.repository)
    changed = record.__class__(**{**record.__dict__, "search_text": "different content",
                                  "embedding": _FixedVectors().embed_documents(["different content"])[0]})
    assert pg_corpus.backend.upsert_documents([changed]) == 1
    row = _row(query="營收", tenant=pg_corpus.tenant)
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, pg_corpus.repository,
        replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn))
    assert ranked == {} and [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]


def test_pg_index_row_without_its_bundle_is_a_scope_mismatch(pg_corpus):
    import psycopg

    with psycopg.connect(pg_corpus.dsn) as conn:
        conn.execute("UPDATE search_retrieval_index SET evidence_bundle_id = NULL WHERE id = 'ko-short'")
    row = _row(query="營收", tenant=pg_corpus.tenant)
    ranked, refusals = _replay(
        [row], {"q0": _context(row)}, pg_corpus.repository,
        replay_rankings.ReplayReadOnlyBackend(pg_corpus.dsn))
    assert ranked == {} and [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]


def test_pg_legacy_tenantless_twin_is_not_compared_with_the_current_tenant_document(
        tmp_path, monkeypatch, pgvector_dsn):
    """A tenant-less document is projected into 'default' but the gateway refuses it there."""
    pytest.importorskip("ranx")
    from services.search import pg_retrieval
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record

    monkeypatch.setattr(pg_retrieval, "LocalEmbeddingEngine", _FixedVectors)
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    monkeypatch.setattr(replay_rankings, "lexical_text", str)
    suffix = uuid.uuid4().hex[:8]
    repository = JsonlEvidenceRepository(tmp_path / "legacy.jsonl")
    common = " ".join(VOCAB)
    _add(repository, None, f"legacy-{suffix}", common)
    _add(repository, "default", f"local-{suffix}", common)
    backend = pg_retrieval.PostgresRetrievalBackend(pgvector_dsn)
    backend.setup_schema()
    records = [_knowledge_object_to_retrieval_record(ko, repository)
               for ko in repository.list_knowledge_objects()]
    backend.upsert_documents([
        record.__class__(**{**record.__dict__, "embedding": _FixedVectors().embed_documents([record.search_text])[0]})
        for record in records])
    try:
        row = _row(query=QUERIES[0], tenant="default")
        ranked, refusals = _replay(
            [row], {"q0": _context(row)}, repository, replay_rankings.ReplayReadOnlyBackend(pgvector_dsn))
        assert ranked == {}
        assert [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]
    finally:
        for record in records:
            backend.delete_document(record.id, tenant_id=record.tenant_id, hard=True)
