"""Bounded streaming replay tests: offline edge cases and isolated PostgreSQL + pgvector."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import permutations
import json
import math
import tracemalloc
from types import SimpleNamespace
import uuid

import pytest

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceItem,
    InMemoryEvidenceRepository,
    JsonlEvidenceRepository,
    KnowledgeObject,
)
from services.knowledge.evidence.models import EvidenceValidationError
from services.knowledge.evidence.repository import _UNSCOPED
from services.search import pg_store
from services.search.evaluation import replay_rankings, run_retrieval_eval as runner
from services.search.evaluation.replay_context import build_replay_context
from services.search.filters import SearchAccessContext, SearchRequest
from services.search.index_pipeline import _knowledge_object_to_retrieval_record
from services.search.tests.test_index_one_active_row_per_page import dsn as pgvector_dsn  # noqa: F401 - fixture
from services.search.tests.test_retrieval_eval_minimum_cohort import _install_meetings, _meeting_request
from services.source_ingestion.connectors import SourceRecord

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
VOCAB = ("營收", "法說", "毛利", "訂單", "庫存", "匯率", "殖利", "擴產")
QUERIES = [" ".join(words) for words in permutations(VOCAB, 3)][:150]
MODES = runner.COMPARISON_MODES
KEY = b"test-streaming-signing-key"
READABLE = {"evi-long", "evi-short", "evi-flagged"}


def _make_bundle(
    tenant: str | None,
    name: str,
    text: str,
    *,
    ko_id: str | None = None,
    relevance: float = 0.1,
    available: datetime | None = None,
    access: tuple[str, ...] = ("research",),
    persona_scope: tuple[str, ...] = (),
    workspace_scope: tuple[str, ...] = (),
) -> tuple[SourceRecord, EvidenceItem, EvidenceBundle, KnowledgeObject]:
    meta = {"tenant_id": tenant} if tenant is not None else {}
    src = SourceRecord(
        source_id=f"src-{name}",
        connector_id="notes",
        source_type="internal_note",
        title=name,
        content_ref=f"note://{name}",
        metadata={**meta, "access_scope": list(access)},
    )
    item = EvidenceItem(
        evidence_item_id=f"evi-{name}",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref=f"note://{name}#1",
        citation_label=f"{name}#1",
        body=text,
        access_scope=list(access),
        metadata=dict(meta),
        **({"available_time": available} if available else {}),
    )
    bundle = EvidenceBundle(
        evidence_bundle_id=f"bundle-{name}",
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary=name,
        citation_refs=[item.citation_label],
        confidence=0.8,
        license_scope="internal",
        access_scope=list(access),
        created_by="test",
        metadata=dict(meta),
    )
    ko = KnowledgeObject(
        knowledge_object_id=ko_id or f"ko-{name}",
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title=name,
        text=text,
        source_type="internal_note",
        license_scope="internal",
        access_scope=list(access),
        persona_scope=list(persona_scope),
        workspace_scope=list(workspace_scope),
        metadata={**meta, "relevance_score": relevance},
    )
    return src, item, bundle, ko


def _row(index: int = 0, query: str | None = None, tenant: str = "default", **extra):
    return {
        "query_log_id": f"q{index}",
        "tenant_id": tenant,
        "persona_id": "owner",
        "workspace_id": "w1",
        "persona_private": True,
        "origin": "live_request",
        "request_id": f"r-{index}",
        "query_text": query or QUERIES[index],
        "recorded_at": NOW,
        "retrieval_mode": "hybrid",
        "model_name": "test-vectors",
        "returned_source_event_ids": ["evi-long"],
        "latency_ms": 5.0,
        **extra,
    }


def _context(row, *, access_scopes=("research",), as_of=None, keyword_terms=()):
    context = SearchAccessContext(
        tenant_id=row["tenant_id"],
        persona_id=row["persona_id"],
        workspace_id=row["workspace_id"],
        access_scopes=access_scopes,
        as_of=as_of,
    )
    request = SearchRequest(
        query=row["query_text"],
        request_id=row["request_id"],
        retrieval_mode=row["retrieval_mode"],
        persona_id=context.persona_id,
        workspace_id=context.workspace_id,
        keyword_terms=keyword_terms,
    )
    return build_replay_context(
        request, context, query_log_id=row["query_log_id"], signing_key=KEY, query_text=row["query_text"]
    )


class _FakeStreamingRepo(InMemoryEvidenceRepository):
    """Streaming repository stand-in whose list_knowledge_objects refuses to materialize rows."""

    table = "source_ingest.source_evidence"

    def __init__(self, *, page_size: int = 200, strict_upper_bound: bool = True) -> None:
        super().__init__()
        self.page_size = page_size
        self.strict_upper_bound = strict_upper_bound
        self._rows: list[tuple[int, KnowledgeObject]] = []
        self.list_calls = 0
        self.page_calls: list[tuple[int, int | None]] = []
        self.on_page_fetch = None

    def append_bundle_tuple(self, records: tuple[SourceRecord, EvidenceItem, EvidenceBundle, KnowledgeObject]) -> int:
        src, item, bundle, ko = records
        self.add_source_record(src)
        self.add_evidence_item(item)
        self.add_bundle(bundle)
        self.add_knowledge_object(ko)
        append_id = (self._rows[-1][0] + 1) if self._rows else 1
        self._rows.append((append_id, ko))
        return append_id

    def _query(self, sql: str, params: tuple = (), *, statement_timeout_ms: int | None = None):
        if "MAX(append_id)" in sql:
            return [(self._rows[-1][0] if self._rows else None,)]
        return []

    def fetch_knowledge_object_page(
        self,
        after_append_id: int,
        limit: int | None = None,
        *,
        max_append_id: int | None = None,
        touched_since: str | None = None,
        indexable_only: bool = False,
    ) -> list[tuple[int, KnowledgeObject]]:
        assert not indexable_only, "replay authorization must inspect all objects, not indexable_only"
        self.page_calls.append((after_append_id, max_append_id))
        if self.on_page_fetch is not None:
            self.on_page_fetch(after_append_id, max_append_id)
        size = min(limit or self.page_size, self.page_size)
        out = []
        for aid, ko in self._rows:
            if aid <= after_append_id:
                continue
            if self.strict_upper_bound and max_append_id is not None and aid > max_append_id:
                break
            out.append((aid, ko))
            if len(out) >= size:
                break
        return out

    def list_knowledge_objects(self, tenant_id=_UNSCOPED):
        self.list_calls += 1
        raise EvidenceValidationError(
            "list_knowledge_objects exceeds the bounded streaming cap; use fetch_knowledge_object_page"
        )


class _StreamingIndex:
    """Stand-in index built strictly from authorized/explicitly indexed objects."""

    embedding_engine = SimpleNamespace(model_name="test-vectors", manifest={"revision": "test"})

    def __init__(self, repository: InMemoryEvidenceRepository, objects: list[KnowledgeObject], *, leave_out=(), alter_item_ids=None):
        order = ["long", "short", "flagged"]
        self.repository = repository
        self.objects = sorted(
            (o for o in objects if o.knowledge_object_id not in leave_out),
            key=lambda o: order.index(o.title) if o.title in order else len(order),
        )
        self.alter_item_ids = dict(alter_item_ids or {})
        self.calls: list[str] = []

    def search(self, *, query, context, filters, top_k, mode, record_kind, exclude_ids=(), keyword_terms=()):
        self.calls.append(mode)
        ranker = {
            "full_text": "postgres-fts-v1",
            "semantic": "postgres-pgvector-v1",
            "hybrid": "postgres-hybrid-rrf-v1",
        }[mode]
        hits = []
        for ko in self.objects:
            if ko.tenant_id != context.tenant_id:
                continue
            if ko.knowledge_object_id in set(exclude_ids or ()):
                continue
            projected = _knowledge_object_to_retrieval_record(ko, self.repository)
            hits.append(
                SimpleNamespace(
                    id=ko.knowledge_object_id,
                    ranker_version=ranker,
                    score=0.5,
                    component_scores={},
                    matched_terms=(),
                    metadata={},
                    evidence_item_id=self.alter_item_ids.get(ko.knowledge_object_id, ko.evidence_item_id),
                    evidence_bundle_id=ko.evidence_bundle_id,
                    title=projected.title,
                    search_text=projected.search_text,
                )
            )
            if len(hits) >= top_k:
                break
        return hits


def _populate_streaming_corpus(
    repo: _FakeStreamingRepo,
    *,
    total: int,
    authorized_positions: dict[int, tuple[str, str, float]],
    tenant: str = "default",
    extra_filler_bytes: int = 0,
) -> list[KnowledgeObject]:
    common = " ".join(VOCAB)
    filler = " ".join(f"雜訊{i}" for i in range(200))
    authorized_kos: list[KnowledgeObject] = []
    unauth_text = ("x" * extra_filler_bytes) if extra_filler_bytes else common
    for pos in range(1, total + 1):
        if pos in authorized_positions:
            name, body_kind, rel = authorized_positions[pos]
            if body_kind == "long":
                text = " ".join([common] * 5) + " " + filler
            elif body_kind == "short":
                text = common + " " + common
            else:
                text = common
            rec = _make_bundle(tenant, name, text, relevance=rel, access=("research",))
            authorized_kos.append(rec[3])
        else:
            kind = pos % 4
            if kind == 0:
                rec = _make_bundle(tenant, f"unauth-{pos}", unauth_text, access=("risk-committee",))
            elif kind == 1:
                rec = _make_bundle(tenant, f"unauth-{pos}", unauth_text, persona_scope=("someone-else",))
            elif kind == 2:
                rec = _make_bundle(tenant, f"unauth-{pos}", unauth_text, workspace_scope=("elsewhere",))
            else:
                rec = _make_bundle(tenant, f"unauth-{pos}", unauth_text, available=NOW + timedelta(days=1))
        repo.append_bundle_tuple(rec)
    return authorized_kos


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    monkeypatch.setenv("IR_DATASETS_HOME", str(tmp_path / "ir"))
    monkeypatch.setenv(replay_rankings.SIGNING_KEY_ENV, KEY.decode())


@pytest.fixture
def plain_text(monkeypatch):
    monkeypatch.setattr(replay_rankings, "lexical_text", str)


def _run_formal_replay_batch(monkeypatch, tmp_path, row, repo, backend, *, labels=None):
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(json.dumps({row["query_log_id"]: _context(row)}), encoding="utf-8")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
    monkeypatch.setattr(pg_store, "build_search_evidence_repository", lambda *_a, **_k: repo)
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda _dsn: backend)
    return runner.replay_batch(
        [row],
        labels or {row["query_log_id"]: {"evi-long"}},
        dsn="postgresql://unused/unused",
        contexts_path=contexts_path,
        evidence_store=None,
    )


def test_streaming_replay_batch_2001_raw_same_tenant_few_authorized(monkeypatch, tmp_path, plain_text):
    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=2001,
        authorized_positions={
            1: ("long", "long", 0.1),
            1001: ("short", "short", 0.1),
            2001: ("flagged", "flagged", 0.9),
        },
    )
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, repo, _StreamingIndex(repo, authorized_kos),
    )
    assert refusals == []
    assert repo.list_calls == 0
    assert len(ranked) == 5
    by_ranker = {r["ranker_version"]: r for r in ranked}
    assert set(by_ranker) == set(runner.RANKER_MODES)
    assert all(r["candidate_count"] == 3 for r in ranked)
    assert all(set(r["returned_source_event_ids"]) == READABLE for r in ranked)
    assert by_ranker["keyword-v1"]["returned_source_event_ids"][0] == "evi-flagged"
    assert by_ranker["hybrid-bm25-rerank-v1"]["returned_source_event_ids"][0] == "evi-short"


@pytest.mark.parametrize("total", [200, 400, 401, 2000, 2001])
def test_streaming_exact_page_boundaries(monkeypatch, tmp_path, plain_text, total):
    repo = _FakeStreamingRepo(page_size=200)
    positions = {
        1: ("long", "long", 0.1),
        200: ("short", "short", 0.1),
    }
    if total >= 201:
        positions[201] = ("flagged", "flagged", 0.9)
        expected = READABLE
    else:
        expected = {"evi-long", "evi-short"}
    if total > 201:
        positions[total] = ("tail", "short", 0.2)
        expected = expected | {"evi-tail"}
    authorized_kos = _populate_streaming_corpus(repo, total=total, authorized_positions=positions)
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, repo, _StreamingIndex(repo, authorized_kos),
    )
    assert refusals == []
    assert repo.list_calls == 0
    assert len(ranked) == 5
    assert all(r["candidate_count"] == len(expected) for r in ranked)
    assert all(set(r["returned_source_event_ids"]) == expected for r in ranked)


def test_streaming_fixed_scan_boundary_ignores_mid_scan_append(monkeypatch, tmp_path, plain_text):
    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=405,
        authorized_positions={
            1: ("long", "long", 0.1),
            250: ("short", "short", 0.1),
            405: ("flagged", "flagged", 0.9),
        },
    )
    appended = False

    def _append_once(after_append_id, max_append_id):
        nonlocal appended
        assert max_append_id == 405
        if after_append_id > 0 and not appended:
            appended = True
            repo.append_bundle_tuple(_make_bundle("default", "appended-later", "營收 法說"))

    repo.on_page_fetch = _append_once
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, repo, _StreamingIndex(repo, authorized_kos),
    )
    assert appended is True
    assert refusals == []
    assert all(r["candidate_count"] == 3 for r in ranked)
    assert all("evi-appended-later" not in r["returned_source_event_ids"] for r in ranked)


@pytest.mark.parametrize("bad_mode", ["stalled", "past_bound"])
def test_streaming_cursor_guards_refuse_non_increasing_and_out_of_bound_pages(
    monkeypatch, tmp_path, plain_text, bad_mode,
):
    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=205,
        authorized_positions={1: ("long", "long", 0.1)},
    )
    first_rec = _make_bundle("default", "extra", "營收")
    repo.append_bundle_tuple(first_rec)

    def _bad_page(after_append_id, limit=None, *, max_append_id=None, **_kwargs):
        if bad_mode == "stalled":
            return [(after_append_id, authorized_kos[0])]
        return [(max_append_id + 1, first_rec[3])]

    monkeypatch.setattr(repo, "fetch_knowledge_object_page", _bad_page)
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, repo, _StreamingIndex(repo, authorized_kos),
    )
    assert ranked == []
    assert [r["reason"] for r in refusals] == ["candidate_scope_unavailable"]


def test_streaming_peak_memory_bounded_for_large_unauthorized_corpus(monkeypatch, tmp_path, plain_text):
    warm_repo = _FakeStreamingRepo(page_size=200)
    warm_kos = _populate_streaming_corpus(warm_repo, total=10, authorized_positions={1: ("long", "long", 0.1)})
    _run_formal_replay_batch(monkeypatch, tmp_path, _row(query="營收"), warm_repo, _StreamingIndex(warm_repo, warm_kos))

    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=2500,
        authorized_positions={
            1: ("long", "long", 0.1),
            1250: ("short", "short", 0.1),
            2500: ("flagged", "flagged", 0.9),
        },
        extra_filler_bytes=2048,
    )
    row = _row(query="營收")
    backend = _StreamingIndex(repo, authorized_kos)
    tracemalloc.start()
    try:
        ranked, refusals = _run_formal_replay_batch(monkeypatch, tmp_path, row, repo, backend)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert refusals == [] and repo.list_calls == 0
    assert all(r["candidate_count"] == 3 for r in ranked)
    # 2500 * 2 KiB > 5 MiB; bounded paging + 3-doc view keeps traced peak well below full corpus size.
    assert peak < 2_500_000, peak


def test_streaming_over_2000_authorized_refused_and_exact_2000_accepted(monkeypatch, tmp_path, plain_text):
    over_repo = _FakeStreamingRepo(page_size=200)
    over_positions = {i: (f"doc-{i}", "flagged", 0.1) for i in range(1, 2002)}
    over_kos = _populate_streaming_corpus(over_repo, total=2001, authorized_positions=over_positions)
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, over_repo, _StreamingIndex(over_repo, over_kos),
        labels={"q0": {"evi-doc-1"}},
    )
    assert ranked == []
    assert [r["reason"] for r in refusals] == ["candidate_scope_exceeds_bound"]
    assessment, _ = runner.assess_comparison([row], {"q0": {"evi-doc-1"}}, ranked, refusals=refusals)
    assert assessment["status"] == "incomplete" and assessment["metrics"] == []

    exact_repo = _FakeStreamingRepo(page_size=200)
    exact_positions = {i: (f"doc-{i}", "flagged", 0.1) for i in range(1, 2001)}
    exact_kos = _populate_streaming_corpus(exact_repo, total=2000, authorized_positions=exact_positions)
    ranked_ok, refusals_ok = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, exact_repo, _StreamingIndex(exact_repo, exact_kos),
        labels={"q0": {"evi-doc-1"}},
    )
    assert refusals_ok == [] and len(ranked_ok) == 5
    assert all(r["candidate_count"] == 2000 for r in ranked_ok)


def test_streaming_tenant_isolation_legacy_time_boundary_and_keyword_terms(monkeypatch, tmp_path, plain_text):
    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=405,
        authorized_positions={
            1: ("long", "long", 0.1),
            205: ("short", "short", 0.1),
            405: ("flagged", "flagged", 0.9),
        },
    )
    # Cross-tenant same knowledge_object_id twin must be ignored without collision.
    repo.append_bundle_tuple(_make_bundle("other-tenant", "foreign-twin", "營收", ko_id="ko-long"))
    # Past vs future available_time boundary.
    arrived = _make_bundle("default", "arrived", " ".join(VOCAB), available=NOW - timedelta(hours=1))
    repo.append_bundle_tuple(arrived)
    authorized_kos.append(arrived[3])

    row_old = _row(query="營收", recorded_at=NOW - timedelta(hours=2))
    ranked_old, refusals_old = _run_formal_replay_batch(
        monkeypatch, tmp_path, row_old, repo, _StreamingIndex(repo, authorized_kos),
    )
    assert refusals_old == []
    assert all("evi-arrived" not in r["returned_source_event_ids"] for r in ranked_old)

    row_kw = _row(query="營收")
    ctx_path = tmp_path / "ctx_kw.json"
    ctx_path.write_text(json.dumps({"q0": _context(row_kw, keyword_terms=["營收"])}), encoding="utf-8")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
    monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
    monkeypatch.setattr(pg_store, "build_search_evidence_repository", lambda *_a, **_k: repo)
    monkeypatch.setattr(replay_rankings, "ReplayReadOnlyBackend", lambda _dsn: _StreamingIndex(repo, authorized_kos))
    ranked_kw, refusals_kw = runner.replay_batch(
        [row_kw], {"q0": {"evi-long"}}, dsn="postgresql://unused/unused", contexts_path=ctx_path, evidence_store=None,
    )
    assert [(r["mode"], r["reason"]) for r in refusals_kw] == [("keyword_fallback", "mode_unavailable")]
    assert len(ranked_kw) == 4

    # Legacy tenant-less (tenant_id=None) permitted object still fails ownership check.
    repo.append_bundle_tuple(_make_bundle(None, "legacy-orphan", "營收"))
    ranked_leg, refusals_leg = _run_formal_replay_batch(
        monkeypatch, tmp_path, _row(query="營收"), repo, _StreamingIndex(repo, authorized_kos),
    )
    assert ranked_leg == [] and [r["reason"] for r in refusals_leg] == ["candidate_scope_mismatch"]


def test_streaming_small_corpus_parity_with_jsonl(monkeypatch, tmp_path, plain_text):
    jsonl_repo = JsonlEvidenceRepository(tmp_path / "small.jsonl")
    stream_repo = _FakeStreamingRepo(page_size=2)
    authorized_kos = []
    for name, text, rel in (
        ("long", " ".join([" ".join(VOCAB)] * 5), 0.1),
        ("short", " ".join(VOCAB) + " " + " ".join(VOCAB), 0.1),
        ("flagged", " ".join(VOCAB), 0.9),
    ):
        src, item, bundle, ko = _make_bundle("default", name, text, relevance=rel)
        jsonl_repo.add_source_record(src)
        jsonl_repo.add_evidence_item(item)
        jsonl_repo.add_bundle(bundle)
        jsonl_repo.add_knowledge_object(ko)
        stream_repo.append_bundle_tuple((src, item, bundle, ko))
        authorized_kos.append(ko)
    unauth = _make_bundle("default", "restricted", " ".join(VOCAB), access=("risk-committee",))
    jsonl_repo.add_source_record(unauth[0])
    jsonl_repo.add_evidence_item(unauth[1])
    jsonl_repo.add_bundle(unauth[2])
    jsonl_repo.add_knowledge_object(unauth[3])
    stream_repo.append_bundle_tuple(unauth)

    row = _row(query="營收")
    ranked_jsonl, refusals_jsonl = replay_rankings.replay(
        {runner._query_identity(row): [row]}, {"q0": _context(row)},
        backend=_StreamingIndex(jsonl_repo, authorized_kos), repository=jsonl_repo, modes=MODES, signing_key=KEY,
    )
    ranked_stream, refusals_stream = _run_formal_replay_batch(
        monkeypatch, tmp_path, row, stream_repo, _StreamingIndex(stream_repo, authorized_kos),
    )
    assert refusals_jsonl == [] and refusals_stream == []
    jsonl_by_mode = {r["mode"]: r for rows in ranked_jsonl.values() for r in rows}
    stream_by_mode = {r["mode"]: r for r in ranked_stream}
    assert set(jsonl_by_mode) == set(stream_by_mode) == set(MODES)
    for mode in MODES:
        assert stream_by_mode[mode]["returned_source_event_ids"] == jsonl_by_mode[mode]["returned_source_event_ids"]
        assert stream_by_mode[mode]["candidate_count"] == jsonl_by_mode[mode]["candidate_count"] == 3
        assert stream_by_mode[mode]["ranker_version"] == jsonl_by_mode[mode]["ranker_version"]


@pytest.mark.parametrize("defect", ["missing_index", "altered_item"])
def test_streaming_index_mismatch_refuses_comparison(monkeypatch, tmp_path, plain_text, defect):
    repo = _FakeStreamingRepo(page_size=200)
    authorized_kos = _populate_streaming_corpus(
        repo,
        total=405,
        authorized_positions={
            1: ("long", "long", 0.1),
            205: ("short", "short", 0.1),
            405: ("flagged", "flagged", 0.9),
        },
    )
    backend = (
        _StreamingIndex(repo, authorized_kos, leave_out={"ko-short"})
        if defect == "missing_index"
        else _StreamingIndex(repo, authorized_kos, alter_item_ids={"ko-long": "evi-other-version"})
    )
    row = _row(query="營收")
    ranked, refusals = _run_formal_replay_batch(monkeypatch, tmp_path, row, repo, backend)
    assert ranked == []
    assert [r["reason"] for r in refusals] == ["candidate_scope_mismatch"]
    assessment, _ = runner.assess_comparison([row], {"q0": {"evi-long"}}, ranked, refusals=refusals)
    assert assessment["status"] == "incomplete" and assessment["metrics"] == []


# ---- isolated PostgreSQL + pgvector streaming tests --------------------------


class _FixedVectors:
    """Deterministic vectors ordering long, short, flagged."""

    dimension = 1024
    model_name = "test-vectors"
    manifest = {"revision": "test"}

    def is_ready(self):
        return True

    def embed_query(self, query):
        return [1.0] + [0.0] * 1023

    def embed_documents(self, texts):
        def _angle(text: str) -> float:
            if "雜訊0" in text:
                return 0.1
            if "flagged" in text:
                return 0.5
            return 0.3

        return [[math.cos(_angle(t)), math.sin(_angle(t))] + [0.0] * 1022 for t in texts]


def _setup_pg_source_evidence(dsn: str, schema: str, records: list[tuple[SourceRecord, EvidenceItem, EvidenceBundle, KnowledgeObject]]) -> str:
    import psycopg

    table = f"{schema}.source_evidence"
    rows = []
    for src, item, bundle, ko in records:
        tenant = ko.tenant_id
        for rtype, obj, oid in (
            ("source_record", src, src.source_id),
            ("evidence_item", item, item.evidence_item_id),
            ("evidence_bundle", bundle, bundle.evidence_bundle_id),
            ("knowledge_object", ko, ko.knowledge_object_id),
        ):
            rows.append((pg_store._scoped_record_id(tenant, oid), rtype, json.dumps(obj.to_dict())))
    with psycopg.connect(dsn) as conn:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        conn.execute(
            f"""
            CREATE TABLE {table} (
                append_id   BIGSERIAL PRIMARY KEY,
                record_id   TEXT NOT NULL,
                record_type TEXT NOT NULL,
                payload     JSONB NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (record_type, record_id)
            )
            """
        )
        with conn.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {table} (record_id, record_type, payload) VALUES (%s, %s, %s::jsonb)",
                rows,
            )
        conn.commit()
    return table


def _to_index_record(
    src: SourceRecord,
    item: EvidenceItem,
    bundle: EvidenceBundle,
    ko: KnowledgeObject,
    *,
    title_marker: str = "",
) -> object:
    tmp_repo = InMemoryEvidenceRepository()
    tmp_repo.add_source_record(src)
    tmp_repo.add_evidence_item(item)
    tmp_repo.add_bundle(bundle)
    tmp_repo.add_knowledge_object(ko)
    projected = _knowledge_object_to_retrieval_record(ko, tmp_repo)
    vec = _FixedVectors().embed_documents([title_marker or projected.search_text])[0]
    return projected.__class__(**{**projected.__dict__, "embedding": vec})


@pytest.fixture
def pg_streaming_env(monkeypatch, pgvector_dsn):
    from services.search import pg_retrieval

    monkeypatch.setattr(pg_retrieval, "LocalEmbeddingEngine", _FixedVectors)
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    monkeypatch.setattr(replay_rankings, "lexical_text", str)
    backend = pg_retrieval.PostgresRetrievalBackend(pgvector_dsn)
    backend.setup_schema()
    return SimpleNamespace(dsn=pgvector_dsn, backend=backend)


def test_pg_streaming_replay_batch_2001_raw_same_tenant_few_authorized(pg_streaming_env, monkeypatch, tmp_path):
    import psycopg

    dsn = pg_streaming_env.dsn
    backend = pg_streaming_env.backend
    tenant = f"stream-{uuid.uuid4().hex[:8]}"
    schema = f"ev_{uuid.uuid4().hex[:8]}"
    common = " ".join(VOCAB)
    filler = " ".join(f"雜訊{i}" for i in range(200))

    records = []
    auth_tuples = []
    auth_map = {
        0: ("long", " ".join([common] * 5) + " " + filler, 0.1),
        1000: ("short", common + " " + common, 0.1),
        2000: ("flagged", common, 0.9),
    }
    for idx in range(2001):
        if idx in auth_map:
            name, text, rel = auth_map[idx]
            rec = _make_bundle(tenant, name, text, relevance=rel, access=("research",))
            auth_tuples.append(rec)
        else:
            rec = _make_bundle(tenant, f"unauth-{idx}", f"restricted {idx}", access=("risk-committee",))
        records.append(rec)
    foreign_twin = _make_bundle(f"{tenant}-other", "foreign-twin", common, ko_id="ko-long")
    records.append(foreign_twin)

    table = _setup_pg_source_evidence(dsn, schema, records)
    index_records = [
        _to_index_record(src, item, bundle, ko, title_marker="flagged" if ko.title == "flagged" else "")
        for src, item, bundle, ko in [*auth_tuples, foreign_twin]
    ]
    assert backend.upsert_documents(index_records) == len(index_records)

    try:
        monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
        monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
        monkeypatch.setenv("SEARCH_EVIDENCE_DSN", dsn)
        monkeypatch.setenv("SEARCH_EVIDENCE_TABLE", table)

        # Global streaming list cap remains intact.
        stream_repo = pg_store.build_search_evidence_repository(tmp_path / "unused.jsonl")
        assert isinstance(stream_repo, pg_store.PostgresStreamingEvidenceRepository)
        with pytest.raises(EvidenceValidationError, match="exceeds the bounded streaming cap"):
            stream_repo.list_knowledge_objects(tenant_id=tenant)

        row = _row(query="營收", tenant=tenant)
        ctx_path = tmp_path / "contexts.json"
        ctx_path.write_text(json.dumps({"q0": _context(row)}), encoding="utf-8")

        ranked, refusals = runner.replay_batch(
            [row], {"q0": {"evi-long"}}, dsn=dsn, contexts_path=ctx_path, evidence_store=None,
        )
        assert refusals == []
        assert len(ranked) == 5
        by_ranker = {r["ranker_version"]: r for r in ranked}
        assert set(by_ranker) == set(runner.RANKER_MODES)
        assert all(r["candidate_count"] == 3 for r in ranked)
        assert all(set(r["returned_source_event_ids"]) == READABLE for r in ranked)
        assert by_ranker["keyword-v1"]["returned_source_event_ids"][0] == "evi-flagged"
        assert by_ranker["postgres-fts-v1"]["returned_source_event_ids"][0] == "evi-long"
        assert by_ranker["postgres-hybrid-rrf-v1"]["returned_source_event_ids"][0] == "evi-long"
        assert by_ranker["hybrid-bm25-rerank-v1"]["returned_source_event_ids"][0] == "evi-short"
    finally:
        for idx_rec in index_records:
            backend.delete_document(idx_rec.id, tenant_id=idx_rec.tenant_id, hard=True)
        with psycopg.connect(dsn) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()


def test_pg_streaming_over_2000_authorized_refused(pg_streaming_env, monkeypatch, tmp_path):
    import psycopg

    dsn = pg_streaming_env.dsn
    tenant = f"over-{uuid.uuid4().hex[:8]}"
    schema = f"ev_{uuid.uuid4().hex[:8]}"
    records = [_make_bundle(tenant, f"doc-{i}", "營收 法說") for i in range(2001)]
    table = _setup_pg_source_evidence(dsn, schema, records)
    try:
        monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
        monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
        monkeypatch.setenv("SEARCH_EVIDENCE_DSN", dsn)
        monkeypatch.setenv("SEARCH_EVIDENCE_TABLE", table)

        row = _row(query="營收", tenant=tenant)
        ctx_path = tmp_path / "contexts.json"
        ctx_path.write_text(json.dumps({"q0": _context(row)}), encoding="utf-8")
        ranked, refusals = runner.replay_batch(
            [row], {"q0": {"evi-doc-0"}}, dsn=dsn, contexts_path=ctx_path, evidence_store=None,
        )
        assert ranked == []
        assert [r["reason"] for r in refusals] == ["candidate_scope_exceeds_bound"]
        assessment, _ = runner.assess_comparison([row], {"q0": {"evi-doc-0"}}, ranked, refusals=refusals)
        assert assessment["status"] == "incomplete" and assessment["metrics"] == []
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()


def test_pg_streaming_legacy_tenantless_index_mismatch_and_keyword_terms(pg_streaming_env, monkeypatch, tmp_path):
    import psycopg

    dsn = pg_streaming_env.dsn
    backend = pg_streaming_env.backend
    tenant = f"edge-{uuid.uuid4().hex[:8]}"
    schema = f"ev_{uuid.uuid4().hex[:8]}"
    common = " ".join(VOCAB)
    long_rec = _make_bundle(tenant, "long", common)
    records = [long_rec]
    table = _setup_pg_source_evidence(dsn, schema, records)
    index_rec = _to_index_record(*long_rec)
    assert backend.upsert_documents([index_rec]) == 1

    try:
        monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
        monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
        monkeypatch.setenv("SEARCH_EVIDENCE_DSN", dsn)
        monkeypatch.setenv("SEARCH_EVIDENCE_TABLE", table)

        # 1. keyword_terms refuses only keyword_fallback with mode_unavailable.
        row = _row(query="營收", tenant=tenant)
        ctx_kw = tmp_path / "ctx_kw.json"
        ctx_kw.write_text(json.dumps({"q0": _context(row, keyword_terms=["unmatchedword"])}), encoding="utf-8")
        ranked_kw, refusals_kw = runner.replay_batch(
            [row], {"q0": {"evi-long"}}, dsn=dsn, contexts_path=ctx_kw, evidence_store=None,
        )
        assert [(r["mode"], r["reason"]) for r in refusals_kw if r["mode"] == "keyword_fallback"] == [
            ("keyword_fallback", "mode_unavailable"),
        ]
        assert "keyword_fallback" not in {r["mode"] for r in ranked_kw}

        # 2. Index row pointing to a different evidence_item_id refuses with candidate_scope_mismatch.
        ctx_plain = tmp_path / "ctx_plain.json"
        ctx_plain.write_text(json.dumps({"q0": _context(row)}), encoding="utf-8")
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "UPDATE search_retrieval_index SET evidence_item_id = 'evi-other' WHERE tenant_id = %s AND id = 'ko-long'",
                (tenant,),
            )
            conn.commit()
        ranked_bad_idx, refusals_bad_idx = runner.replay_batch(
            [row], {"q0": {"evi-long"}}, dsn=dsn, contexts_path=ctx_plain, evidence_store=None,
        )
        assert ranked_bad_idx == [] and [r["reason"] for r in refusals_bad_idx] == ["candidate_scope_mismatch"]

        # 3. Restore index row, add a legacy tenant-less object -> still caught by candidate_scope_mismatch.
        assert backend.upsert_documents([index_rec]) == 1
        leg_src, leg_item, leg_bundle, leg_ko = _make_bundle(None, "legacy-orphan", common)
        with psycopg.connect(dsn) as conn:
            for rtype, obj, oid in (
                ("source_record", leg_src, leg_src.source_id),
                ("evidence_item", leg_item, leg_item.evidence_item_id),
                ("evidence_bundle", leg_bundle, leg_bundle.evidence_bundle_id),
                ("knowledge_object", leg_ko, leg_ko.knowledge_object_id),
            ):
                conn.execute(
                    f"INSERT INTO {table} (record_id, record_type, payload) VALUES (%s, %s, %s::jsonb)",
                    (pg_store._scoped_record_id(None, oid), rtype, json.dumps(obj.to_dict())),
                )
            conn.commit()
        ranked_leg, refusals_leg = runner.replay_batch(
            [row], {"q0": {"evi-long"}}, dsn=dsn, contexts_path=ctx_plain, evidence_store=None,
        )
        assert ranked_leg == [] and [r["reason"] for r in refusals_leg] == ["candidate_scope_mismatch"]
    finally:
        backend.delete_document(index_rec.id, tenant_id=index_rec.tenant_id, hard=True)
        with psycopg.connect(dsn) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()


def test_pg_streaming_cli_150_queries_2001_raw_objects_read_only(pg_streaming_env, monkeypatch, tmp_path):
    import psycopg

    pytest.importorskip("ranx")
    dsn = pg_streaming_env.dsn
    backend = pg_streaming_env.backend
    tenant = f"cli-{uuid.uuid4().hex[:8]}"
    schema = f"ev_{uuid.uuid4().hex[:8]}"
    common = " ".join(VOCAB)
    filler = " ".join(f"雜訊{i}" for i in range(200))

    records = []
    auth_tuples = []
    auth_map = {
        0: ("long", " ".join([common] * 5) + " " + filler, 0.1),
        1000: ("short", common + " " + common, 0.1),
        2000: ("flagged", common, 0.9),
    }
    for idx in range(2001):
        if idx in auth_map:
            name, text, rel = auth_map[idx]
            rec = _make_bundle(tenant, name, text, relevance=rel, access=("research",))
            auth_tuples.append(rec)
        else:
            rec = _make_bundle(tenant, f"unauth-{idx}", f"restricted {idx}", access=("risk-committee",))
        records.append(rec)

    table = _setup_pg_source_evidence(dsn, schema, records)
    index_records = [
        _to_index_record(src, item, bundle, ko, title_marker="flagged" if ko.title == "flagged" else "")
        for src, item, bundle, ko in auth_tuples
    ]
    assert backend.upsert_documents(index_records) == len(index_records)

    context = SearchAccessContext(
        tenant_id=tenant, persona_id="owner", workspace_id="w1", access_scopes=("research",),
    )
    try:
        monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "postgres")
        monkeypatch.setenv("SEARCH_EVIDENCE_LOAD_MODE", "streaming")
        monkeypatch.setenv("SEARCH_EVIDENCE_DSN", dsn)
        monkeypatch.setenv("SEARCH_EVIDENCE_TABLE", table)

        entries = {}
        for i, query in enumerate(QUERIES):
            caller = _meeting_request(i)
            req = SearchRequest(
                request_id=caller["request_id"], query=query, retrieval_mode="hybrid",
                persona_id=context.persona_id, workspace_id=context.workspace_id,
            )
            hits = backend.search(query, context=context, mode=req.retrieval_mode, top_k=req.top_k)
            assert any(h.id == "ko-long" and h.evidence_item_id == "evi-long" for h in hits)
            qid = backend.record_query(
                context=context, query=query, retrieval_mode=req.retrieval_mode,
                hits=hits, latency_ms=3.0, **caller,
            )
            entries[qid] = build_replay_context(
                req, context, query_log_id=qid, signing_key=KEY, query_text=query,
            )

        contexts_path = tmp_path / "contexts.json"
        contexts_path.write_text(json.dumps(entries), encoding="utf-8")
        meetings = _install_meetings(
            monkeypatch, {i: {"ko-long"} for i in range(len(QUERIES))},
            tenant=tenant, persona=context.persona_id,
        )
        logged_before = backend.list_query_log(context)
        assert len(logged_before) == 150
        assert runner.load_recorded(dsn, tenant, [context.persona_id])[1] == {
            qid: {"evi-long"} for qid in entries
        }

        def run_cli(filename, expected_code):
            report_path = tmp_path / filename
            code = runner.main([
                "--dsn", dsn, "--tenant", tenant, "--persona", context.persona_id,
                "--replay-contexts", str(contexts_path), "--report", str(report_path),
            ])
            assert code == expected_code
            assert backend.list_query_log(context) == logged_before
            return json.loads(report_path.read_text(encoding="utf-8"))

        report = run_cli("report.json", 0)
        assert report["status"] == "comparison_complete_pending_independent_review"
        assert report["label_recovery"]["totals"]["labelled_from_owner_citation"] == 150
        assert report["comparison"]["status"] == "complete"
        assert [m["mode"] for m in report["comparison"]["metrics"]] == list(MODES)
        assert len(report["replay"]) == 750
        assert {(r["query_log_id"], r["mode"]) for r in report["replay"]} == {
            (qid, mode) for qid in entries for mode in MODES
        }
        assert all(r["candidate_count"] == 3 for r in report["replay"])
        assert all(set(r["returned_source_event_ids"]) == READABLE for r in report["replay"])

        # A manual label for the same hit cannot replace a missing owner citation.
        first = _meeting_request(0)
        first_row = next(row for row in logged_before if row["request_id"] == first["request_id"])
        backend.record_label(
            tenant_id=tenant, query_log_id=str(first_row["query_log_id"]), source_event_id="evi-long",
            labelled_by="reviewer", persona_id=context.persona_id,
        )
        with monkeypatch.context() as missing:
            missing.setitem(meetings[first["source_event_id"]], "synthesis", {})
            partial = run_cli("report_partial.json", 2)
        assert partial["label_recovery"]["by_caller_path"]["meeting"]["excluded_by_reason"] == {
            "no_owner_citation": 1,
        }
        assert partial["comparison"]["batch_queries"] == 149
        assert any(m["reason"] == "batch_below_threshold" for m in partial["comparison"]["missing"])
        assert partial["replay"] == [] and partial["comparison"]["metrics"] == []

        # Altering an index row makes the formal CLI reject the comparison with no metrics.
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "UPDATE search_retrieval_index SET evidence_item_id = 'evi-other' WHERE tenant_id = %s AND id = 'ko-long'",
                (tenant,),
            )
            conn.commit()
        bad_report = run_cli("report_bad.json", 2)
        assert bad_report["comparison"]["batch_queries"] == 150
        assert bad_report["comparison"]["status"] == "incomplete"
        assert bad_report["comparison"]["metrics"] == []
        assert any(m["reason"] == "candidate_scope_mismatch" for m in bad_report["comparison"]["missing"])
    finally:
        for idx_rec in index_records:
            backend.delete_document(idx_rec.id, tenant_id=idx_rec.tenant_id, hard=True)
        with psycopg.connect(dsn) as conn:
            conn.execute("DELETE FROM retrieval_query_labels WHERE tenant_id = %s", (tenant,))
            conn.execute("DELETE FROM retrieval_query_log WHERE tenant_id = %s", (tenant,))
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            conn.commit()
