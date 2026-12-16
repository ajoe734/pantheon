"""One active search-index row per page (news, social, paper) on real PostgreSQL + pgvector.

Row shapes come from the hosted duplicates seen on 2026-12-10: the cmoney 2330 forum page
(and its three real index row ids and event times), Instagram tag posts, and repeated DOI paper
captures. Tests run against a throwaway container of the image docker-compose.yml pins for
retrieval-postgres (``PGVECTOR_IMAGE``), labelled via
``scripts.disposable_container.label_args`` and skip when Docker is unavailable.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest

from scripts.disposable_container import label_args
from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceItem,
    InMemoryEvidenceRepository,
    JsonlEvidenceRepository,
    KnowledgeObject,
)
from services.search.filters import SearchAccessContext, SearchFilters
from services.search.index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalIndexRecord
from services.source_ingestion.connectors import SourceRecord

# Same version and digest as retrieval-postgres in docker-compose.yml (test_retrieval_activation checks it).
PGVECTOR_IMAGE = "pgvector/pgvector:0.8.0-pg16@sha256:a132765ec351c65111b5b675928a3a0515a466a40f97277329db8b8209ad8bc9"
CMONEY_KEY = "url:https://www.cmoney.tw/forum/stock/2330"
# (row id, row event_time) of three real cmoney rows; the newest capture is the first.
CMONEY_ROWS = [
    ("ko-evi-005121a7a7b5855b-7229d5c27dd7", "2026-12-05T18:18:45Z"),
    ("ko-evi-008995b414afea16-d33cb40c2381", "2026-11-25T12:19:28Z"),
    ("ko-evi-00ce4a56cd24d990-4d5b172c788f", "2026-11-11T06:17:45Z"),
]
# Re-keyed distinct per-post keys (owned by source-ingest cb4f6795 once fragment normalization lands).
CMONEY_REKEYS = {
    "ko-evi-005121a7a7b5855b-7229d5c27dd7": "url:https://www.cmoney.tw/forum/stock/2330#article-1001",
    "ko-evi-008995b414afea16-d33cb40c2381": "url:https://www.cmoney.tw/forum/stock/2330#article-1002",
    "ko-evi-00ce4a56cd24d990-4d5b172c788f": "url:https://www.cmoney.tw/forum/stock/2330#article-1003",
}
# All three carry the same metadata.pit times, so the metadata alone cannot order them.
CMONEY_PIT = {"event_time": "2026-11-12T06:18:44Z", "available_time": "2026-11-12T06:18:44Z"}
DOI_KEY = "doi:10.1016/0304-405x(86)90065-6"


class _CountingEmbedder:
    dimension = 1024
    model_name = "test-counting-embedder"

    def __init__(self) -> None:
        self.embedded_texts: list[str] = []

    def is_ready(self) -> bool:
        return True

    def embed_documents(self, texts, batch_size: int = 64):
        self.embedded_texts.extend(texts)
        return [self._vec(t) for t in texts]

    def embed_query(self, query: str):
        return self._vec(query)

    @staticmethod
    def _vec(text: str) -> list[float]:
        seed = (sum(ord(c) for c in text) % 97) + 1
        return [((seed + i) % 13 + 1) / 14.0 for i in range(1024)]


@pytest.fixture(scope="module")
def dsn():
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker not available for live PostgreSQL + pgvector tests")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    name = f"pantheon-one-row-page-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        [
            "docker", "run", "--rm", "-d", *label_args("search-one-row-per-page-test"), "--name", name,
            "-e", "POSTGRES_PASSWORD=postgres", "-p", f"127.0.0.1:{port}:5432", PGVECTOR_IMAGE,
        ],
        capture_output=True, text=True,
    )
    if started.returncode != 0:
        pytest.skip(f"pgvector container unavailable: {started.stderr}")
    url = f"postgresql://postgres:postgres@127.0.0.1:{port}/postgres"
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                with psycopg.connect(url, connect_timeout=2) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                if time.monotonic() > deadline:
                    pytest.skip("pgvector container did not become healthy")
                time.sleep(0.5)
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


@pytest.fixture(autouse=True)
def _jieba_dictionary(monkeypatch):
    """The service image ships /opt/search/dict.txt.big; elsewhere use jieba's bundled dict or a
    word tokenizer when the host worker venv omits the optional jieba dependency."""
    try:
        import jieba
    except ImportError:
        monkeypatch.setattr(
            "services.search.pg_retrieval.lexical_text",
            lambda text: " ".join(re.findall(r"\w+", str(text or "").lower())),
        )
        return
    if not os.path.isfile(os.getenv("SEARCH_JIEBA_DICTIONARY", "/opt/search/dict.txt.big")):
        from services.search.zh_segmentation import _tokenizer

        monkeypatch.setenv("SEARCH_JIEBA_DICTIONARY", str(Path(jieba.__file__).parent / "dict.txt"))
        _tokenizer.cache_clear()


@pytest.fixture()
def env(dsn):
    embedder = _CountingEmbedder()
    backend = PostgresRetrievalBackend(dsn=dsn, embedding_engine=embedder)
    backend.setup_schema()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        conn.execute("TRUNCATE retrieval_query_labels, retrieval_query_log, search_retrieval_index")
    return backend, embedder


def _record(
    row_id,
    *,
    key=CMONEY_KEY,
    source_type="social",
    event_time="2026-12-05T18:18:45Z",
    available_time=CMONEY_PIT["available_time"],
    tenant="default",
    text="台積電 2330 討論",
    meta=None,
    is_active=True,
):
    metadata = {"tenant_id": tenant, "pit": dict(CMONEY_PIT)}
    if key is not None:
        metadata["source_dedupe_key"] = key
    metadata.update(meta or {})
    return RetrievalIndexRecord(
        id=row_id,
        record_kind="knowledge_object",
        tenant_id=tenant,
        access_scope=["public"],
        license_scope="open",
        source_type=source_type,
        title=f"cmoney {row_id}",
        search_text=f"{text} {row_id}",
        content_ref=f"https://www.cmoney.tw/forum/stock/2330#{row_id[-12:]}",
        citation_label=f"cite-{row_id[-12:]}",
        evidence_item_id=f"evi-{row_id[-12:]}",
        event_time=event_time,
        available_time=available_time,
        metadata=metadata,
        is_active=is_active,
    )


def _rows(dsn, tenant="default", where="TRUE"):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        return conn.execute(
            "SELECT id, is_active, embedding IS NOT NULL AS has_embedding, superseded_by, "
            "search_text, title, metadata ->> 'source_dedupe_key' AS page_key "
            f"FROM search_retrieval_index WHERE tenant_id = %s AND {where} ORDER BY id",
            (tenant,),
        ).fetchall()


def _active(dsn, **kw):
    return [r[0] for r in _rows(dsn, where="is_active", **kw)]


def test_three_real_cmoney_rows_keep_the_newest_in_any_arrival_order(dsn, env):
    backend, _ = env
    for order in itertools.permutations(CMONEY_ROWS):
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            conn.execute("TRUNCATE search_retrieval_index")
        for row_id, event_time in order:
            backend.index_documents([_record(row_id, event_time=event_time)])
        assert _active(dsn) == ["ko-evi-005121a7a7b5855b-7229d5c27dd7"], order
        # Whole batch at once gives the same deterministic winner.
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            conn.execute("TRUNCATE search_retrieval_index")
        backend.index_documents([_record(i, event_time=t) for i, t in order])
        assert _active(dsn) == ["ko-evi-005121a7a7b5855b-7229d5c27dd7"], order


def test_deterministic_tie_breaking_and_pre_epoch_vs_null_timestamps(dsn, env):
    backend, _ = env
    # Identical timestamps (like repeated DOI captures within one ingest run): id DESC wins.
    same_ts = "2026-12-08T10:00:00Z"
    doi_ids = ["ko-paper-a", "ko-paper-c", "ko-paper-b"]
    backend.index_documents([
        _record(pid, key=DOI_KEY, source_type="paper", event_time=same_ts, available_time=same_ts)
        for pid in doi_ids
    ])
    assert _active(dsn) == ["ko-paper-c"]

    # Historical pre-1970 event_time still beats NULL event_time (NULLS LAST in both Python and SQL).
    hist_key = "doi:10.1016/historical-1965"
    backend.index_documents([
        _record("ko-paper-null", key=hist_key, source_type="paper", event_time=None, available_time=None),
        _record("ko-paper-1965", key=hist_key, source_type="paper", event_time="1965-06-01T00:00:00Z", available_time=None),
    ])
    hist_active = [r[0] for r in _rows(dsn, where=f"is_active AND metadata ->> 'source_dedupe_key' = '{hist_key}'")]
    assert hist_active == ["ko-paper-1965"]


def test_superseded_rows_keep_id_and_content_but_no_embedding(dsn, env):
    backend, embedder = env
    # Oldest -> middle -> newest so we also verify superseded_by repointing when the winner advances.
    for row_id, event_time in reversed(CMONEY_ROWS):
        backend.index_documents([_record(row_id, event_time=event_time)])
    rows = {r[0]: r for r in _rows(dsn)}
    kept = rows["ko-evi-005121a7a7b5855b-7229d5c27dd7"]
    assert kept[1] and kept[2] and kept[3] is None
    for row_id in ("ko-evi-008995b414afea16-d33cb40c2381", "ko-evi-00ce4a56cd24d990-4d5b172c788f"):
        row = rows[row_id]
        assert not row[1] and not row[2], "superseded row must be inactive without embedding"
        assert row[3] == kept[0], "all older rows repoint to the current winner"
        assert row_id in row[4] and row_id in row[5], "content stays for audit"
    # Older capture indexed after the newest one is neither activated nor embedded.
    before = len(embedder.embedded_texts)
    backend.index_documents([_record("ko-evi-00ce4a56cd24d990-4d5b172c788f", event_time="2026-11-11T06:17:45Z")])
    assert len(embedder.embedded_texts) == before
    assert _active(dsn) == [kept[0]]


def test_untouched_rows_without_key_and_other_source_types(dsn, env):
    backend, _ = env
    for i in range(3):
        backend.index_documents([
            _record(f"macro-{i}", key="series:TW_CPI", source_type="macro"),
            _record(f"note-{i}", key="series:TW_CPI", source_type="internal_note"),
            _record(f"market-{i}", key="series:TW_CPI", source_type="market"),
            _record(f"nokey-{i}", key=None, source_type="news"),
            _record(f"blank-{i}", key="  ", source_type="news"),
        ])
    assert len(_active(dsn)) == 15
    # Across news/social/paper, uniqueness is per (tenant_id, source_dedupe_key); other tenants stay isolated.
    backend.index_documents([
        _record("news-a", key="url:https://x/1", source_type="news", event_time="2026-12-05T00:00:00Z"),
        _record("paper-a", key="url:https://x/1", source_type="paper", event_time="2026-12-06T00:00:00Z"),
        _record("news-other-tenant", key="url:https://x/1", source_type="news", tenant="tenant-b"),
    ])
    default_x1 = [r[0] for r in _rows(dsn, tenant="default", where="is_active AND metadata->>'source_dedupe_key'='url:https://x/1'")]
    assert default_x1 == ["paper-a"]
    assert _active(dsn, tenant="tenant-b") == ["news-other-tenant"]


def test_rekeying_three_cmoney_rows_activates_all_three_and_leaves_no_stale_old_key(dsn, env):
    """Re-indexing a row with a different source_dedupe_key recomputes supersession for both
    the old key and the new key in every re-key ordering."""
    backend, _ = env
    newest_id, middle_id, oldest_id = [r[0] for r in CMONEY_ROWS]
    ts_by_id = dict(CMONEY_ROWS)

    def _seed_three() -> None:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            conn.execute("TRUNCATE search_retrieval_index")
        backend.index_documents([_record(rid, event_time=ts) for rid, ts in CMONEY_ROWS])
        assert _active(dsn) == [newest_id]

    # Order 1: Winner re-keyed FIRST -> intermediate recompute promotes middle, then oldest, then old key empties.
    _seed_three()
    backend.index_documents([_record(newest_id, key=CMONEY_REKEYS[newest_id], event_time=ts_by_id[newest_id])])
    rows = {r[0]: r for r in _rows(dsn)}
    assert rows[newest_id][1] and rows[newest_id][2] and rows[newest_id][3] is None
    assert rows[middle_id][1] and rows[middle_id][2] and rows[middle_id][3] is None, "old key must promote next newest and embed it"
    assert not rows[oldest_id][1] and not rows[oldest_id][2] and rows[oldest_id][3] == middle_id

    backend.index_documents([_record(middle_id, key=CMONEY_REKEYS[middle_id], event_time=ts_by_id[middle_id])])
    rows = {r[0]: r for r in _rows(dsn)}
    assert rows[oldest_id][1] and rows[oldest_id][2] and rows[oldest_id][3] is None, "old key must promote final remaining row"

    backend.index_documents([_record(oldest_id, key=CMONEY_REKEYS[oldest_id], event_time=ts_by_id[oldest_id])])
    assert sorted(_active(dsn)) == sorted(ts_by_id)
    assert all(r[1] and r[2] and r[3] is None for r in _rows(dsn))
    assert _rows(dsn, where=f"metadata ->> 'source_dedupe_key' = '{CMONEY_KEY}'") == []

    # Order 2: Superseded rows re-keyed BEFORE winner -> all three end active + embedded, old key has no stale active row.
    _seed_three()
    for rid in (middle_id, oldest_id, newest_id):
        backend.index_documents([_record(rid, key=CMONEY_REKEYS[rid], event_time=ts_by_id[rid])])
    assert sorted(_active(dsn)) == sorted(ts_by_id)
    assert all(r[1] and r[2] and r[3] is None for r in _rows(dsn))
    assert _rows(dsn, where=f"is_active AND metadata ->> 'source_dedupe_key' = '{CMONEY_KEY}'") == []

    # Order 3: All three re-keyed together in one batch.
    _seed_three()
    backend.index_documents([
        _record(rid, key=CMONEY_REKEYS[rid], event_time=ts_by_id[rid]) for rid, _ in CMONEY_ROWS
    ])
    assert sorted(_active(dsn)) == sorted(ts_by_id)
    assert all(r[1] and r[2] and r[3] is None for r in _rows(dsn))
    assert _rows(dsn, where=f"metadata ->> 'source_dedupe_key' = '{CMONEY_KEY}'") == []

    # Search confirms all three re-keyed posts are now independently retrievable in hybrid mode.
    ctx = SearchAccessContext(environment="paper", access_scopes=["public"], license_scopes=["open"])
    hits = backend.search(
        query="台積電 2330 討論", mode="hybrid", access_context=ctx,
        filters=SearchFilters(source_types=["social"]), limit=8,
    )
    assert sorted(h.id for h in hits) == sorted(ts_by_id)

    # Order 4: Re-keying the winner onto a key that ALREADY holds a newer capture promotes old key's runner-up
    # and supersedes the moved row on the target key.
    _seed_three()
    target_key = "url:https://www.cmoney.tw/forum/stock/2330#article-newer"
    backend.index_documents([_record("ko-existing-newer", key=target_key, event_time="2026-12-09T00:00:00Z")])
    backend.index_documents([_record(newest_id, key=target_key, event_time=ts_by_id[newest_id])])
    rows = {r[0]: r for r in _rows(dsn)}
    assert rows["ko-existing-newer"][1] and rows["ko-existing-newer"][2]
    assert not rows[newest_id][1] and not rows[newest_id][2] and rows[newest_id][3] == "ko-existing-newer"
    assert rows[middle_id][1] and rows[middle_id][2] and rows[middle_id][3] is None


def test_search_results_citations_query_log_and_owner_store_unchanged(dsn, env, tmp_path):
    backend, _ = env
    repo = _pipeline_repo(tmp_path)
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    IncrementalIndexPipeline(repo, store, retrieval_backend=backend, max_batch_size=50).run(triggered_by="seed")

    kept = "ko-evi-005121a7a7b5855b-7229d5c27dd7"
    ctx = SearchAccessContext(environment="paper", access_scopes=["research"], license_scopes=["internal"])
    for mode in ("keyword", "semantic", "hybrid"):
        hits = backend.search(
            query="台積電 討論", mode=mode, access_context=ctx,
            filters=SearchFilters(source_types=["social"]), limit=8,
        )
        assert [h.id for h in hits] == [kept], mode
        assert [h.citation_label for h in hits] == ["cite-7229d5c27dd7"], mode

    # Query log records only the kept row and its citation/evidence item.
    backend.record_query(
        context=ctx,
        request_id="req-one-row-1",
        query="台積電 討論",
        retrieval_mode="hybrid",
        hits=hits,
        latency_ms=12.5,
        caller_decision_type="case_file",
        source_event_id="evt-1",
    )
    logged = backend.list_query_log(ctx, limit=10)
    assert len(logged) == 1
    assert logged[0]["returned_ids"] == [kept]
    assert logged[0]["returned_source_event_ids"] == ["evi-7229d5c27dd7"]

    # Owner store (source_evidence) is completely untouched: all 3 captures remain intact.
    assert len(repo.list_source_records()) == 3
    assert len(repo.list_evidence_items()) == 3
    assert len(repo.list_bundles()) == 3
    assert sorted(ko.knowledge_object_id for ko in repo.list_knowledge_objects()) == sorted(r[0] for r in CMONEY_ROWS)


def test_concurrent_captures_of_one_page_end_with_one_active_row(dsn, env):
    backend, _ = env
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(n: int, key: str) -> None:
        try:
            barrier.wait()
            backend.index_documents([
                _record(f"cap-{key}-{n}", key=key, event_time=f"2026-12-0{n % 8 + 1}T00:00:00Z")
            ])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    for attempt in range(5):
        key = f"url:https://example.test/page/{attempt}"
        threads = [threading.Thread(target=worker, args=(n, key)) for n in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert not errors, errors
    for attempt in range(5):
        key = f"url:https://example.test/page/{attempt}"
        active = [r[0] for r in _rows(dsn, where=f"is_active AND metadata->>'source_dedupe_key' = '{key}'")]
        assert active == [f"cap-{key}-7"], (key, active)
        inactive = _rows(dsn, where=f"NOT is_active AND metadata->>'source_dedupe_key' = '{key}'")
        assert len(inactive) == 7
        assert all(not r[2] and r[3] == f"cap-{key}-7" for r in inactive)


def _seed_backlog(dsn, pages, copies, source_type="social", prefix="legacy"):
    """Legacy state: every capture active and embedded (rows written before this change)."""
    vec = "[" + ",".join(["0.5"] * 1024) + "]"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        for p in range(pages):
            for c in range(copies):
                conn.execute(
                    "INSERT INTO search_retrieval_index (id, tenant_id, source_type, record_kind, title, search_text, "
                    "lexical_text, event_time, embedding, metadata) VALUES (%s,'default',%s,'knowledge_object','t','s','s',"
                    "%s::timestamptz, %s::vector, jsonb_build_object('source_dedupe_key', %s::text))",
                    (f"{prefix}-{p}-{c}", source_type, datetime(2026, 11, 1 + c, tzinfo=timezone.utc), vec, f"url:{prefix}/{p}"),
                )


def test_backlog_is_retired_in_bounded_batches_and_keeps_newest(dsn, env):
    backend, _ = env
    _seed_backlog(dsn, pages=20, copies=5, source_type="social", prefix="legacy")  # 100 rows, 80 duplicates
    _seed_backlog(dsn, pages=1, copies=4, source_type="macro", prefix="macro")  # 4 macro rows sharing one key
    totals, runs = 0, 0
    while True:
        result = backend.retire_superseded_duplicates("default", 30)
        runs += 1
        totals += result["retired"]
        assert result["retired"] <= 30
        if result["remaining"] == 0:
            break
    assert (totals, runs) == (80, 3)
    legacy_active = _rows(dsn, where="is_active AND id LIKE 'legacy-%%'")
    assert len(legacy_active) == 20
    assert all(r[0].endswith("-4") and r[2] for r in legacy_active), "newest capture (day 5) stays, embedded"
    assert not any(r[2] for r in _rows(dsn, where="NOT is_active")), "retired rows lose embeddings"
    assert len(_rows(dsn, where="is_active AND id LIKE 'macro-%%'")) == 4, "macro rows must never be collapsed"
    assert backend.retire_superseded_duplicates("default", 30) == {"retired": 0, "remaining": 0}


def _populate_cmoney_repo(repo: InMemoryEvidenceRepository) -> None:
    for row_id, event_time in reversed(CMONEY_ROWS):
        suffix = row_id[-12:]
        src = SourceRecord(
            source_id=f"src-{suffix}",
            connector_id="conn-cmoney",
            source_type="social",
            title="cmoney 2330",
            content_ref="https://www.cmoney.tw/forum/stock/2330",
            metadata={"tenant_id": "default"},
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-{suffix}",
            source_id=src.source_id,
            item_type="text_chunk",
            content_ref=src.content_ref,
            citation_label=f"cite-{suffix}",
            body=f"台積電 討論 {suffix}",
            event_time=event_time,
            available_time=CMONEY_PIT["available_time"],
            metadata={"tenant_id": "default"},
        )
        bundle = EvidenceBundle(
            evidence_bundle_id=f"evb-{suffix}",
            source_ids=[src.source_id],
            evidence_item_ids=[item.evidence_item_id],
            summary="b",
            citation_refs=[item.citation_label],
            confidence=1.0,
            license_scope="internal",
            access_scope=["research"],
            created_by="source-ingest",
            entitlement_tags=[],
            metadata={"tenant_id": "default"},
        )
        ko = KnowledgeObject(
            knowledge_object_id=row_id,
            source_id=src.source_id,
            evidence_item_id=item.evidence_item_id,
            evidence_bundle_id=bundle.evidence_bundle_id,
            title="cmoney 2330",
            text=item.body,
            source_type="social",
            license_scope="internal",
            access_scope=["research"],
            environment_scope=["paper"],
            metadata={"tenant_id": "default", "source_dedupe_key": CMONEY_KEY},
            created_at="2026-12-09T00:00:00Z",
        )
        repo.add_source_record(src)
        repo.add_evidence_item(item)
        repo.add_bundle(bundle)
        repo.add_knowledge_object(ko)


def _pipeline_repo(tmp_path: Path) -> JsonlEvidenceRepository:
    repo = JsonlEvidenceRepository(tmp_path / "evidence.jsonl")
    _populate_cmoney_repo(repo)
    return repo


class _StreamingEvidenceRepo(InMemoryEvidenceRepository):
    """In-memory streaming repository exercising IncrementalIndexPipeline._run_streaming (Phases A/B/C/D)."""

    def __init__(self) -> None:
        super().__init__()
        self._append_order: list[str] = []

    def add_knowledge_object(self, obj: KnowledgeObject) -> None:
        super().add_knowledge_object(obj)
        if obj.knowledge_object_id not in self._append_order:
            self._append_order.append(obj.knowledge_object_id)

    def fetch_knowledge_object_page(
        self, after_append_id: int, limit: int | None = None, *, max_append_id: int | None = None, touched_since: str | None = None
    ) -> list[tuple[int, KnowledgeObject]]:
        by_id = {o.knowledge_object_id: o for o in self.list_knowledge_objects()}
        out: list[tuple[int, KnowledgeObject]] = []
        for idx, oid in enumerate(self._append_order, start=1):
            if idx <= after_append_id or (max_append_id is not None and idx > max_append_id):
                continue
            obj = by_id.get(oid)
            if obj is None:
                continue
            if touched_since is not None:
                updated = str((obj.metadata or {}).get("updated_at") or obj.created_at or "")
                if updated < touched_since:
                    continue
            out.append((idx, obj))
        return out[: (limit or 256)]

    def count_knowledge_objects(self, after_append_id: int = 0, *, max_append_id: int | None = None, indexable_only: bool = False) -> int:
        return sum(
            1
            for idx in range(1, len(self._append_order) + 1)
            if idx > after_append_id and (max_append_id is None or idx <= max_append_id)
        )


def test_streaming_pipeline_audit_update_sweep_and_force_full_never_reactivate_or_reembed_superseded(
    dsn, env, tmp_path
):
    """Streaming pipeline (Phases A, B update sweep, C rolling audit, and force_full) treats
    superseded rows as correctly indexed: zero re-activation and zero re-embedding."""
    backend, embedder = env
    repo = _StreamingEvidenceRepo()
    _populate_cmoney_repo(repo)
    store = JsonlIndexPipelineStore(tmp_path / "streaming-pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend, max_batch_size=50)

    kept = "ko-evi-005121a7a7b5855b-7229d5c27dd7"
    superseded_id = "ko-evi-008995b414afea16-d33cb40c2381"

    # Phase A initial run
    pipeline.run(triggered_by="initial")
    assert _active(dsn) == [kept]
    assert len(embedder.embedded_texts) == 1
    snapshot = {r[0]: r[1:4] for r in _rows(dsn)}

    # Two rolling-audit runs (Phase C): zero re-activation, zero re-embedding
    for label in ("audit-1", "audit-2"):
        snap = pipeline.run(triggered_by=label)
        assert snap.incremental_count == 0, label
        assert _active(dsn) == [kept], label
        assert len(embedder.embedded_texts) == 1, label
        assert {r[0]: r[1:4] for r in _rows(dsn)} == snapshot

    # Phase B in-place update sweep touching a superseded row (updated_at bumped, same key)
    touched = next(o for o in repo.list_knowledge_objects() if o.knowledge_object_id == superseded_id)
    updated_ko = KnowledgeObject(**{
        **touched.to_dict(),
        "metadata": {**dict(touched.metadata), "updated_at": "2099-01-01T00:00:00Z"},
    })
    repo.add_knowledge_object(updated_ko)
    pipeline.run(triggered_by="update-sweep")
    assert _active(dsn) == [kept]
    assert len(embedder.embedded_texts) == 1, "update sweep must not re-embed a superseded row"
    assert {r[0]: r[1:4] for r in _rows(dsn)} == snapshot

    # force_full and subsequent audit: only the kept row is embedded during force_full
    pipeline.run(triggered_by="force-full", force_full=True)
    assert _active(dsn) == [kept]
    assert len(embedder.embedded_texts) == 2
    assert all("7229d5c27dd7" in text for text in embedder.embedded_texts)
    assert {r[0]: r[1:4] for r in _rows(dsn)} == snapshot

    pipeline.run(triggered_by="after-full")
    assert _active(dsn) == [kept]
    assert len(embedder.embedded_texts) == 2
    assert {r[0]: r[1:4] for r in _rows(dsn)} == snapshot


def test_rekeying_through_streaming_pipeline_activates_all_three_without_manual_step(dsn, env, tmp_path):
    """When source-ingest re-keys the three cmoney rows in place, the streaming pipeline detects
    the new keys, recomputes supersession for old and new keys, and leaves all three active."""
    backend, _ = env
    repo = _StreamingEvidenceRepo()
    _populate_cmoney_repo(repo)
    store = JsonlIndexPipelineStore(tmp_path / "rekey-pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend, max_batch_size=50)

    pipeline.run(triggered_by="initial")
    assert _active(dsn) == ["ko-evi-005121a7a7b5855b-7229d5c27dd7"]

    # Simulate cb4f6795 re-keying all three rows in source_evidence (even without bumping updated_at).
    for obj in list(repo.list_knowledge_objects()):
        new_key = CMONEY_REKEYS[obj.knowledge_object_id]
        repo.add_knowledge_object(KnowledgeObject(**{
            **obj.to_dict(),
            "metadata": {**dict(obj.metadata), "source_dedupe_key": new_key},
        }))

    # Rolling audit picks up key drift within at most 2 ticks (first tick may wrap audit_cursor).
    pipeline.run(triggered_by="rekey-tick-1")
    if len(_active(dsn)) < 3:
        pipeline.run(triggered_by="rekey-tick-2")
    assert sorted(_active(dsn)) == sorted(CMONEY_REKEYS)
    assert all(r[1] and r[2] and r[3] is None for r in _rows(dsn))
    assert _rows(dsn, where=f"is_active AND metadata ->> 'source_dedupe_key' = '{CMONEY_KEY}'") == []
    # Next run converges cleanly to zero work.
    assert pipeline.run(triggered_by="post-rekey-noop").incremental_count == 0


def test_non_streaming_pipeline_runs_twice_without_reactivating_or_reembedding_superseded_rows(dsn, env, tmp_path):
    backend, embedder = env
    repo = _pipeline_repo(tmp_path)
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend, max_batch_size=50)
    pipeline.run(triggered_by="first")
    kept = "ko-evi-005121a7a7b5855b-7229d5c27dd7"
    assert _active(dsn) == [kept]
    assert len(embedder.embedded_texts) == 1, "only the kept capture is embedded"
    snapshot = {r[0]: r[1:4] for r in _rows(dsn)}
    for label, kwargs in (("audit-1", {}), ("audit-2", {}), ("force_full", {"force_full": True}), ("after-full", {})):
        pipeline.run(triggered_by=label, **kwargs)
        assert _active(dsn) == [kept], label
        assert all("7229d5c27dd7" in text for text in embedder.embedded_texts), (
            f"{label}: superseded row was re-embedded"
        )
        if label != "force_full":
            assert len(embedder.embedded_texts) == (2 if label == "after-full" else 1), label
        assert {r[0]: r[1:4] for r in _rows(dsn)} == snapshot, label


def test_pipeline_retires_existing_duplicates_without_manual_sql(dsn, env, tmp_path, monkeypatch):
    backend, _ = env
    _seed_backlog(dsn, pages=12, copies=5)  # 48 duplicates
    repo = _StreamingEvidenceRepo()
    _populate_cmoney_repo(repo)
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    monkeypatch.setenv("SEARCH_INDEX_RETIRE_BATCH_SIZE", "20")
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend, max_batch_size=50)
    runs = 0
    while pipeline.last_retire_stats["remaining"] or runs == 0:
        pipeline.run(triggered_by=f"run-{runs}")
        runs += 1
        assert runs < 10
    assert runs == 3  # ceil(48 / 20)
    legacy_active = [r[0] for r in _rows(dsn, where="is_active AND id LIKE 'legacy-%%'")]
    assert len(legacy_active) == 12
    cmoney_active = [r[0] for r in _rows(dsn, where="is_active AND id LIKE 'ko-evi-%%'")]
    assert cmoney_active == ["ko-evi-005121a7a7b5855b-7229d5c27dd7"]


def test_soft_delete_of_winner_promotes_runner_up_and_keeps_deleted_row_inactive(dsn, env):
    backend, _ = env
    newest_id, middle_id, oldest_id = [r[0] for r in CMONEY_ROWS]
    backend.index_documents([_record(rid, event_time=ts) for rid, ts in CMONEY_ROWS])
    assert _active(dsn) == [newest_id]

    # Soft-deleting the winner must NOT reactivate the deleted row; it promotes the next newest capture.
    assert backend.delete_document(newest_id, tenant_id="default", hard=False) is True
    rows = {r[0]: r for r in _rows(dsn)}
    assert not rows[newest_id][1] and rows[newest_id][3] is None, "soft-deleted row stays inactive with no superseded_by"
    assert rows[middle_id][1] and rows[middle_id][2] and rows[middle_id][3] is None
    assert not rows[oldest_id][1] and not rows[oldest_id][2] and rows[oldest_id][3] == middle_id
