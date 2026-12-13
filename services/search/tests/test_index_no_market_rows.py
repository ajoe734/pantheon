"""Search index stops indexing market rows and retires existing ones on real PostgreSQL + pgvector.

Exercises the real production read/write path:
- source_ingest.source_evidence via PostgresSourceEvidenceRepository (owner writer)
- PostgresStreamingEvidenceRepository (search read-only streaming view)
- PostgresRetrievalBackend (search_retrieval_index with pgvector + RLS)
- IncrementalIndexPipeline (Phases A, B, C, D, force_full, freshness_status)

Tests run against a disposable ``pgvector/pgvector:pg16`` container labelled via
``scripts.disposable_container.label_args`` and skip cleanly when Docker is unavailable.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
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
from services.search.pg_retrieval import PostgresRetrievalBackend
from services.search.pg_store import PostgresStreamingEvidenceRepository
from services.source_ingestion.connectors.base import SourceRecord
from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository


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
    name = f"pantheon-no-market-rows-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        [
            "docker", "run", "--rm", "-d", *label_args("search-no-market-rows-test"), "--name", name,
            "-e", "POSTGRES_PASSWORD=postgres", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg16",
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
        if conn.execute("SELECT to_regclass('source_ingest.source_evidence')").fetchone()[0] is not None:
            conn.execute("TRUNCATE source_ingest.source_evidence RESTART IDENTITY")
    owner_repo = PostgresSourceEvidenceRepository(dsn=dsn, table="source_ingest.source_evidence", bootstrap=True)
    stream_repo = PostgresStreamingEvidenceRepository(dsn=dsn, table="source_ingest.source_evidence")
    return backend, embedder, owner_repo, stream_repo


def _add_real_shaped_object(
    repo: InMemoryEvidenceRepository | PostgresSourceEvidenceRepository,
    *,
    ko_id: str,
    source_type: str,
    title: str,
    body: str,
    created_at: str,
    event_time: str | None = None,
    connector_id: str = "conn-collector",
    license_scope: str = "collector_public_web",
    source_dedupe_key: str | None = None,
    extra_meta: dict | None = None,
    tenant_id: str = "default",
) -> KnowledgeObject:
    suffix = ko_id.replace("ko-", "", 1)
    content_ref = f"https://example.test/{source_type}/{suffix}"
    src = SourceRecord(
        source_id=f"src-{suffix}",
        connector_id=connector_id,
        source_type=source_type,
        title=title,
        content_ref=content_ref,
        metadata={"tenant_id": tenant_id},
        created_at=created_at,
    )
    ev_time = event_time or created_at
    item = EvidenceItem(
        evidence_item_id=f"evi-{suffix}",
        source_id=src.source_id,
        item_type="market_snapshot" if source_type == "market" else "text_chunk",
        content_ref=content_ref,
        citation_label=f"cite-{suffix}",
        body=body,
        event_time=ev_time,
        available_time=ev_time,
        metadata={"tenant_id": tenant_id},
    )
    bundle = EvidenceBundle(
        evidence_bundle_id=f"evb-{suffix}",
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary=f"bundle {suffix}",
        citation_refs=[item.citation_label],
        confidence=1.0,
        license_scope=license_scope,
        access_scope=["research"],
        created_by="source-ingest",
        metadata={"tenant_id": tenant_id},
    )
    meta = {"tenant_id": tenant_id, "created_at": created_at}
    if source_dedupe_key:
        meta["source_dedupe_key"] = source_dedupe_key
    if extra_meta:
        meta.update(extra_meta)
    ko = KnowledgeObject(
        knowledge_object_id=ko_id,
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title=title,
        text=body,
        source_type=source_type,
        license_scope=license_scope,
        access_scope=["research"],
        environment_scope=["paper"],
        keywords=[source_type, suffix],
        metadata=meta,
        created_at=created_at,
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko)
    return ko


def _index_rows(dsn: str, where: str = "TRUE") -> list[tuple]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        return conn.execute(
            "SELECT id, source_type, is_active, embedding IS NOT NULL AS has_embedding, "
            "superseded_by, version, updated_at, title, search_text "
            f"FROM search_retrieval_index WHERE tenant_id = 'default' AND {where} ORDER BY id"
        ).fetchall()


def _seed_legacy_market_index_rows(dsn: str, count: int, prefix: str = "ko-mkt-legacy") -> list[str]:
    """Seed pre-existing active + embedded market rows directly into search_retrieval_index
    (matching the 58,480 hosted dev rows written before this change)."""
    vec = "[" + ",".join(["0.25"] * 1024) + "]"
    ids: list[str] = []
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL row_security = off")
            batch = []
            for i in range(count):
                rid = f"{prefix}-{i:04d}"
                ids.append(rid)
                batch.append((
                    rid, "knowledge_object", "default", "market",
                    f"TWSE 2330 daily close snapshot {i}",
                    f"TWSE 2330 close=1065.0 volume=38200000 market_legacy_marker_{i}",
                    f"twse 2330 daily close snapshot {i}",
                    datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc) + timedelta(minutes=i),
                    vec,
                    json.dumps({"tenant_id": "default", "connector_id": "tw_official_twse"}),
                    True,
                ))
            cur.executemany(
                "INSERT INTO search_retrieval_index "
                "(id, record_kind, tenant_id, source_type, title, search_text, lexical_text, "
                "event_time, embedding, metadata, is_active) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::vector,%s::jsonb,%s)",
                batch,
            )
        conn.commit()
    return ids


def test_pipeline_indexes_no_market_rows_and_preserves_other_types_and_source_store(dsn, env, tmp_path):
    """AC1 & AC6: no market KO (ordinary or collector_market_bundle) is indexed; macro, news,
    social, paper, and internal_note behave as before; source_evidence is completely untouched."""
    backend, embedder, owner_repo, stream_repo = env
    ts = "2026-12-11T09:00:00Z"

    # Real-shaped market objects from different connectors (none should be indexed; no per-connector rules)
    _add_real_shaped_object(
        owner_repo, ko_id="ko-mkt-twse-2330", source_type="market",
        title="TWSE 2330 daily bar", body="MARKET_SENTINEL_TWSE 2330 close=1065 volume=38200000",
        created_at=ts, connector_id="tw_official_twse", license_scope="official_reference",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-mkt-yahoo-2317", source_type="market",
        title="Yahoo 2317 quote", body="MARKET_SENTINEL_YAHOO 2317 close=214.5",
        created_at=ts, connector_id="yahoo_taiwan", license_scope="open",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-mkt-crypto-btc", source_type="market",
        title="CoinGecko BTC spot", body="MARKET_SENTINEL_CRYPTO BTC close=98500",
        created_at=ts, connector_id="crypto-coingecko-spot", license_scope="open",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-mkt-bundle-1", source_type="market",
        title="Collector market bundle", body="MARKET_SENTINEL_BUNDLE partition_rows=18000",
        created_at=ts, connector_id="collector-tw", license_scope="official_reference",
        extra_meta={"collector_market_bundle": True},
    )

    # Non-market research & internal objects that MUST continue working identically
    non_market = [
        ("ko-news-2330", "news", "台積電 2330 11月營收創高", "台積電 2330 先進製程 AI 伺服器需求強勁", "url:https://news.cnyes.com/1", "collector_public_web"),
        ("ko-social-2317", "social", "鴻海 2317 討論", "鴻海 2317 GB200 出貨進度討論", "url:https://www.cmoney.tw/forum/stock/2317#1", "collector_public_web"),
        ("ko-paper-mom", "paper", "Cross-Sectional Momentum", "Buying winners and selling losers momentum factor study", "doi:10.1111/mom.1993", "open"),
        ("ko-macro-cpi", "macro", "TW CPI 2026-11", "Taiwan consumer price index macro series observation", "series:TW_CPI", "official_reference"),
        ("ko-note-strat", "internal_note", "Internal momentum review", "Internal strategy note on 2330 momentum drawdown", None, "internal"),
    ]
    for ko_id, stype, title, body, key, lic in non_market:
        _add_real_shaped_object(
            owner_repo, ko_id=ko_id, source_type=stype, title=title, body=body,
            created_at=ts, source_dedupe_key=key, license_scope=lic,
        )

    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(stream_repo, store, retrieval_backend=backend, max_batch_size=32)
    snap = pipeline.run(triggered_by="test_no_market")

    assert snap.incremental_count == 5
    assert snap.indexed_count == 5
    assert snap.backlog_remaining == 0

    rows = _index_rows(dsn)
    assert [r[0] for r in rows] == sorted(x[0] for x in non_market)
    assert all(r[1] != "market" and r[2] is True and r[3] is True for r in rows)
    assert not any("MARKET_SENTINEL_" in t for t in embedder.embedded_texts)

    # Every non-market source type remains searchable
    ctx = SearchAccessContext(
        environment="paper", access_scopes=["research"],
        license_scopes=["internal", "open", "collector_public_web", "official_reference"],
    )
    for stype, query, expected_id in [
        ("news", "台積電 2330", "ko-news-2330"),
        ("social", "鴻海 2317", "ko-social-2317"),
        ("paper", "momentum factor", "ko-paper-mom"),
        ("macro", "consumer price index", "ko-macro-cpi"),
        ("internal_note", "Internal strategy note", "ko-note-strat"),
    ]:
        hits = backend.search(
            query=query, mode="hybrid", access_context=ctx,
            filters=SearchFilters(source_types=[stype]), limit=5,
        )
        assert [h.id for h in hits] == [expected_id], stype

    # Source owner store (source_ingest.source_evidence) is completely untouched — all 9 records stay
    with psycopg.connect(dsn, autocommit=True) as conn:
        counts = dict(
            conn.execute(
                "SELECT record_type, count(*) FROM source_ingest.source_evidence GROUP BY 1"
            ).fetchall()
        )
        mkt_kos = conn.execute(
            "SELECT count(*) FROM source_ingest.source_evidence "
            "WHERE record_type = 'knowledge_object' AND payload->>'source_type' = 'market'"
        ).fetchone()[0]
    assert counts == {"source_record": 9, "evidence_item": 9, "evidence_bundle": 9, "knowledge_object": 9}
    assert mkt_kos == 4


def test_existing_market_rows_retired_in_bounded_batches_and_never_reindexed(dsn, env, tmp_path, monkeypatch):
    """AC2 & AC3: existing market rows in search_retrieval_index become inactive and lose their
    embedding via the existing bounded Phase D retire step; rolling audit, update sweep, and
    force_full never re-index or re-activate a market row (verified over two runs after retirement)."""
    backend, embedder, owner_repo, stream_repo = env
    ts = "2026-12-06T12:00:00Z"

    # Seed 75 pre-existing active + embedded market rows in search_retrieval_index
    legacy_ids = _seed_legacy_market_index_rows(dsn, count=75)
    # Also put matching market KOs into source_evidence (as on hosted dev) plus 2 non-market KOs
    for rid in legacy_ids[:5]:
        _add_real_shaped_object(
            owner_repo, ko_id=rid, source_type="market",
            title=f"TWSE 2330 {rid}", body=f"MARKET_RETIRE_BODY {rid}", created_at=ts,
            connector_id="tw_official_twse", license_scope="official_reference",
        )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-news-keep", source_type="news",
        title="台積電新聞保留", body="台積電 2330 先進封裝產能擴充",
        created_at=ts, source_dedupe_key="url:https://news.cnyes.com/keep",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-macro-keep", source_type="macro",
        title="TW CPI 保留", body="TW CPI macro observation",
        created_at=ts, source_dedupe_key="series:TW_CPI", license_scope="official_reference",
    )

    # Also seed 5 duplicate social captures on one page in search_retrieval_index to prove both
    # duplicate-page retirement and market retirement share Phase D cleanly within the batch cap.
    vec = "[" + ",".join(["0.3"] * 1024) + "]"
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL row_security = off")
            for idx in range(6):
                cur.execute(
                    "INSERT INTO search_retrieval_index "
                    "(id, record_kind, tenant_id, source_type, title, search_text, lexical_text, "
                    "event_time, embedding, metadata, is_active) "
                    "VALUES (%s,'knowledge_object','default','social','cmoney','2330','2330',%s,%s::vector,%s::jsonb,TRUE)",
                    (
                        f"ko-soc-dup-{idx}",
                        datetime(2026, 12, 1 + idx, tzinfo=timezone.utc),
                        vec,
                        json.dumps({"tenant_id": "default", "source_dedupe_key": "url:https://www.cmoney.tw/forum/stock/2330"}),
                    ),
                )
        conn.commit()

    # 5 social duplicates + 75 market rows = 80 total retire targets; at cap=30 -> 3 bounded runs.
    monkeypatch.setenv("SEARCH_INDEX_RETIRE_BATCH_SIZE", "30")
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(stream_repo, store, retrieval_backend=backend, max_batch_size=32)

    retired_per_run = []
    for _ in range(3):
        pipeline.run(triggered_by="scheduled_refresh")
        retired_per_run.append(pipeline.last_retire_stats["retired"])
        assert pipeline.last_retire_stats["retired"] <= 30

    assert retired_per_run == [30, 30, 20]
    assert pipeline.last_retire_stats == {"retired": 20, "remaining": 0}

    # Verify all 75 market rows are inactive, embedding=NULL, superseded_by=NULL, content kept for audit
    mkt_rows = _index_rows(dsn, where="source_type = 'market'")
    assert len(mkt_rows) == 75
    assert all(r[2] is False and r[3] is False and r[4] is None for r in mkt_rows)
    assert all("TWSE 2330" in r[7] and "market_legacy_marker_" in r[8] for r in mkt_rows)

    # Non-market rows (news, macro, newest social capture) remain active and embedded
    active_non_mkt = _index_rows(dsn, where="is_active")
    assert [r[0] for r in active_non_mkt] == ["ko-macro-keep", "ko-news-keep", "ko-soc-dup-5"]
    assert all(r[3] is True for r in active_non_mkt)

    # Snapshot exact (version, updated_at, is_active, has_embedding) for every market row
    market_state_after_retire = [(r[0], r[2], r[3], r[5], r[6]) for r in mkt_rows]
    embed_count_after_retire = len(embedder.embedded_texts)

    # AC3: Trigger Phase B in-place update sweep on a market KO (bump updated_at to 2099),
    # Phase C rolling audit, force_full=True, and TWO subsequent pipeline runs -> ZERO market writes!
    touched_mkt = owner_repo.get_knowledge_object(legacy_ids[0], tenant_id="default")
    assert touched_mkt is not None
    owner_repo.add_knowledge_object(
        KnowledgeObject(**{
            **touched_mkt.to_dict(),
            "metadata": {**dict(touched_mkt.metadata), "updated_at": "2099-01-01T00:00:00Z"},
        })
    )

    # Run 1 after retirement: Phase B update sweep + Phase C rolling audit
    run_after_1 = pipeline.run(triggered_by="audit_and_update_sweep_1")
    assert run_after_1.incremental_count == 0
    assert pipeline.last_retire_stats == {"retired": 0, "remaining": 0}

    # Run 2 after retirement: second rolling audit pass
    run_after_2 = pipeline.run(triggered_by="audit_and_update_sweep_2")
    assert run_after_2.incremental_count == 0
    assert pipeline.last_retire_stats == {"retired": 0, "remaining": 0}
    assert len(embedder.embedded_texts) == embed_count_after_retire

    # force_full=True re-indexes ONLY the 2 non-market KOs, never touches any market row
    full_snap = pipeline.run(triggered_by="force_full_check", force_full=True)
    assert full_snap.incremental_count == 2
    assert not any("MARKET_RETIRE_BODY" in t for t in embedder.embedded_texts)

    # Two more steady runs after force_full
    assert pipeline.run(triggered_by="post_full_1").incremental_count == 0
    assert pipeline.run(triggered_by="post_full_2").incremental_count == 0

    # Zero writes to any market row (identical version and updated_at, still inactive, still NULL embedding)
    mkt_rows_final = _index_rows(dsn, where="source_type = 'market'")
    assert [(r[0], r[2], r[3], r[5], r[6]) for r in mkt_rows_final] == market_state_after_retire


def test_news_behind_1000_market_objects_is_indexed_in_first_run(dsn, env, tmp_path):
    """AC4: backlog count and Phase A scan pass over 1,000 real-shaped market objects in append
    order without embedding them, indexing the news object behind them in the very first run."""
    backend, embedder, owner_repo, stream_repo = env
    base_ts = datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc)

    # Seed a valid parent source/item/bundle and 1,000 real-shaped market KnowledgeObjects in append order
    parent_ts = base_ts.isoformat().replace("+00:00", "Z")
    parent_src = SourceRecord(
        source_id="src-mkt-queue-parent", connector_id="tw_official_twse", source_type="market",
        title="TWSE daily snapshot batch", content_ref="twse://tw_price_daily/batch",
        metadata={"tenant_id": "default"}, created_at=parent_ts,
    )
    parent_item = EvidenceItem(
        evidence_item_id="evi-mkt-queue-parent", source_id=parent_src.source_id, item_type="market_snapshot",
        content_ref=parent_src.content_ref, citation_label="twse:batch", body="TWSE daily snapshot",
        event_time=parent_ts, available_time=parent_ts, metadata={"tenant_id": "default"},
    )
    parent_bundle = EvidenceBundle(
        evidence_bundle_id="evb-mkt-queue-parent", source_ids=[parent_src.source_id],
        evidence_item_ids=[parent_item.evidence_item_id], summary="TWSE market batch",
        citation_refs=[parent_item.citation_label], confidence=1.0, license_scope="official_reference",
        access_scope=["research"], created_by="source-ingest", metadata={"tenant_id": "default"},
    )
    owner_repo.add_source_record(parent_src)
    owner_repo.add_evidence_item(parent_item)
    owner_repo.add_bundle(parent_bundle)

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            batch = []
            for i in range(1000):
                ts = (base_ts + timedelta(minutes=i)).isoformat().replace("+00:00", "Z")
                ko = KnowledgeObject(
                    knowledge_object_id=f"ko-mkt-queue-{i:04d}",
                    source_id=parent_src.source_id,
                    evidence_item_id=parent_item.evidence_item_id,
                    evidence_bundle_id=parent_bundle.evidence_bundle_id,
                    title=f"TWSE daily snapshot {2300 + (i % 50)} #{i}",
                    text=f"MARKET_QUEUE_SKIP_{i:04d} close=1065.0 volume=38200000",
                    source_type="market",
                    license_scope="official_reference",
                    access_scope=["research"],
                    environment_scope=["paper"],
                    keywords=["market", "twse"],
                    metadata={"tenant_id": "default", "created_at": ts, "connector_id": "tw_official_twse"},
                    created_at=ts,
                )
                batch.append(("knowledge_object", f"@t7:default:{ko.knowledge_object_id}", json.dumps(ko.to_dict())))
            cur.executemany(
                "INSERT INTO source_ingest.source_evidence (record_type, record_id, payload) VALUES (%s, %s, %s::jsonb)",
                batch,
            )
        conn.commit()

    # Append a real-shaped news object BEHIND the 1,000 market objects (append_id = 1001)
    news_ts = "2026-12-11T08:00:00Z"
    _add_real_shaped_object(
        owner_repo, ko_id="ko-news-behind-1000", source_type="news",
        title="台積電（2330）CoWoS 先進封裝產能倍增",
        body="台積電（2330）宣布 2027 年 CoWoS 產能持續倍增，AI 晶片需求暢旺。",
        created_at=news_ts, event_time=news_ts,
        source_dedupe_key="url:https://news.cnyes.com/news/id/behind1000",
    )

    # Backlog count excludes all 1,000 market objects
    assert stream_repo.count_knowledge_objects(0, indexable_only=False) == 1001
    assert stream_repo.count_knowledge_objects(0, indexable_only=True) == 1

    # Single first run with small batch size indexes the news object immediately
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(stream_repo, store, retrieval_backend=backend, max_batch_size=16, chunk_size=4)
    first_snap = pipeline.run(triggered_by="first_run_over_1000_market")

    assert first_snap.incremental_count == 1
    assert first_snap.indexed_count == 1
    assert first_snap.backlog_remaining == 0
    assert len(embedder.embedded_texts) == 1
    assert "CoWoS" in embedder.embedded_texts[0]
    assert not any("MARKET_QUEUE_SKIP_" in t for t in embedder.embedded_texts)
    assert [r[0] for r in _index_rows(dsn, where="is_active")] == ["ko-news-behind-1000"]


def test_freshness_status_reports_backlog_and_oldest_waiting_age_on_real_pg(dsn, env, tmp_path):
    """Additional requirement: freshness_status reports backlog_count and oldest_waiting_age_seconds
    and reports fresh ONLY when that age is within freshness_sla_seconds, keeping all BFF fields."""
    backend, _, owner_repo, stream_repo = env
    now = datetime.now(timezone.utc)
    five_days_ago = (now - timedelta(days=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    four_days_ago = (now - timedelta(days=4)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    ten_min_ago = (now - timedelta(minutes=10)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    # Seed 1 indexed news, then 10 old market rows (5 days ago), 1 stale news (4 days ago), 1 fresh news (10 min ago)
    _add_real_shaped_object(
        owner_repo, ko_id="ko-news-1-indexed", source_type="news",
        title="Indexed news 1", body="First news item", created_at=five_days_ago,
        source_dedupe_key="url:https://news.cnyes.com/f1",
    )
    for i in range(10):
        _add_real_shaped_object(
            owner_repo, ko_id=f"ko-mkt-wait-{i:02d}", source_type="market",
            title=f"Old market {i}", body=f"Old market payload {i}", created_at=five_days_ago,
            connector_id="tw_official_twse", license_scope="official_reference",
        )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-news-2-stale-waiting", source_type="news",
        title="Four-day-old waiting news", body="Waiting behind backlog for four days",
        created_at=four_days_ago, source_dedupe_key="url:https://news.cnyes.com/f2",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-news-3-recent-waiting", source_type="news",
        title="Ten-minute-old waiting news", body="Recently captured news",
        created_at=ten_min_ago, source_dedupe_key="url:https://news.cnyes.com/f3",
    )

    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(
        stream_repo, store, freshness_sla_seconds=3600, retrieval_backend=backend, max_batch_size=1, chunk_size=1
    )

    # Tick 1 indexes only ko-news-1-indexed right now -> last run is <5s ago, BUT ko-news-2 is 4 days old!
    snap1 = pipeline.run(triggered_by="scheduled_refresh")
    assert snap1.incremental_count == 1
    assert snap1.backlog_remaining == 2

    st1 = pipeline.freshness_status()
    # Existing BFF fields preserved
    for key in (
        "status", "last_indexed_at", "staleness_seconds", "sla_seconds", "is_fresh",
        "within_sla", "last_run_at", "seconds_since_last_run",
        "last_pipeline_run_id", "last_indexed_count", "last_triggered_by",
    ):
        assert key in st1, key
    assert st1["seconds_since_last_run"] < 30
    assert st1["backlog_count"] == 2  # excludes all 10 market rows
    assert st1["oldest_waiting_object_at"] == four_days_ago
    assert st1["oldest_waiting_age_seconds"] >= 4 * 86400 - 60
    assert st1["status"] == "stale"
    assert st1["is_fresh"] is False
    assert st1["within_sla"] is False
    assert st1["staleness_seconds"] >= st1["oldest_waiting_age_seconds"]

    # Tick 2 drains the 4-day-old news; only the 10-minute-old news waits (within 3600s SLA)
    snap2 = pipeline.run(triggered_by="scheduled_refresh")
    assert snap2.incremental_count == 1
    assert snap2.backlog_remaining == 1

    st2 = pipeline.freshness_status()
    assert st2["backlog_count"] == 1
    assert st2["oldest_waiting_object_at"] == ten_min_ago
    assert 500 <= st2["oldest_waiting_age_seconds"] <= 3600
    assert st2["status"] == "fresh"
    assert st2["is_fresh"] is True
    assert st2["within_sla"] is True

    # Tick 3 drains the last news; append another 5-day-old market row -> backlog_count stays 0, stays fresh
    snap3 = pipeline.run(triggered_by="scheduled_refresh")
    assert snap3.backlog_remaining == 0
    _add_real_shaped_object(
        owner_repo, ko_id="ko-mkt-trailing-old", source_type="market",
        title="Trailing old market", body="Market only behind cursor", created_at=five_days_ago,
        connector_id="tw_official_twse", license_scope="official_reference",
    )
    st3 = pipeline.freshness_status()
    assert st3["backlog_count"] == 0
    assert st3["oldest_waiting_object_at"] is None
    assert st3["oldest_waiting_age_seconds"] is None
    assert st3["status"] == "fresh"
    assert st3["is_fresh"] is True
    assert st3["within_sla"] is True


def test_freshness_status_mixed_timezone_offsets_and_malformed_timestamps_on_real_pg(dsn, env, tmp_path):
    """Regression: indexable_backlog_summary must compare normalized instants, not timestamp TEXT.

    With a 5-minute-old -05:00 timestamp (lexicographically smaller) and a 2-hour-old +08:00
    timestamp (lexicographically larger), freshness_status must select the 2-hour-old instant
    and report stale against a 3600s SLA while safely ignoring malformed/missing timestamps and
    Postgres special date keywords.
    """
    backend, _, owner_repo, stream_repo = env
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    tz_minus5 = timezone(timedelta(hours=-5))
    tz_plus8 = timezone(timedelta(hours=8))

    indexed_ts = (now_utc - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    five_min_minus5 = (now_utc - timedelta(minutes=5)).astimezone(tz_minus5).isoformat()
    two_hr_utc = now_utc - timedelta(hours=2)
    two_hr_plus8 = two_hr_utc.astimezone(tz_plus8).isoformat()
    two_hr_utc_iso = two_hr_utc.isoformat().replace("+00:00", "Z")
    # Sanity-check that naive TEXT comparison would indeed pick the newer -05:00 timestamp
    assert five_min_minus5 < two_hr_plus8

    # 1. Seed and index one baseline news object so last_run is fresh (< 30s ago)
    _add_real_shaped_object(
        owner_repo, ko_id="ko-tz-indexed-0", source_type="news",
        title="Baseline indexed news", body="Indexed before mixed-offset waiting rows",
        created_at=indexed_ts, source_dedupe_key="url:https://news.cnyes.com/tz0",
    )
    store = JsonlIndexPipelineStore(tmp_path / "pipeline-tz.jsonl")
    pipeline = IncrementalIndexPipeline(
        stream_repo, store, freshness_sla_seconds=3600, retrieval_backend=backend, max_batch_size=1, chunk_size=1
    )
    snap = pipeline.run(triggered_by="scheduled_refresh")
    assert snap.incremental_count == 1
    assert snap.backlog_remaining == 0

    # 2. Write the two mixed-offset waiting news KOs through PostgresSourceEvidenceRepository
    _add_real_shaped_object(
        owner_repo, ko_id="ko-tz-recent-minus5", source_type="news",
        title="Recent US-offset news", body="Captured 5 minutes ago in UTC-5",
        created_at=five_min_minus5, source_dedupe_key="url:https://news.cnyes.com/tz-minus5",
    )
    _add_real_shaped_object(
        owner_repo, ko_id="ko-tz-old-plus8", source_type="news",
        title="Stale Taipei-offset news", body="Captured 2 hours ago in UTC+8",
        created_at=two_hr_plus8, source_dedupe_key="url:https://news.cnyes.com/tz-plus8",
    )

    st = pipeline.freshness_status()
    assert st["seconds_since_last_run"] < 30
    assert st["backlog_count"] == 2
    assert st["oldest_waiting_object_at"] == two_hr_utc_iso
    assert st["oldest_waiting_age_seconds"] >= 7200 - 10
    assert st["status"] == "stale"
    assert st["is_fresh"] is False
    assert st["within_sla"] is False
    assert st["staleness_seconds"] >= st["oldest_waiting_age_seconds"]

    # 3. Add waiting rows with malformed metadata timestamps, Postgres keywords (-infinity / now),
    #    calendar-invalid dates (2026-02-30), and completely missing timestamps; none may raise or
    #    corrupt the oldest valid instant.
    one_min_iso = (now_utc - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    _add_real_shaped_object(
        owner_repo, ko_id="ko-tz-bad-updated-fallback", source_type="news",
        title="News with malformed updated_at", body="Falls back to valid created_at",
        created_at=one_min_iso, source_dedupe_key="url:https://news.cnyes.com/tz-bad-upd",
        extra_meta={"updated_at": "-infinity", "indexed_at": "2026-02-30T12:00:00Z"},
    )
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO source_ingest.source_evidence (record_type, record_id, payload) VALUES (%s, %s, %s::jsonb)",
            (
                "knowledge_object",
                "@t7:default:ko-tz-all-malformed",
                json.dumps({
                    "knowledge_object_id": "ko-tz-all-malformed",
                    "source_id": "src-tz-all-malformed",
                    "evidence_item_id": "evi-tz-all-malformed",
                    "evidence_bundle_id": "evb-tz-all-malformed",
                    "title": "Malformed timestamps only",
                    "text": "Missing and invalid timestamp fields",
                    "source_type": "news",
                    "created_at": "not-a-timestamp",
                    "metadata": {
                        "tenant_id": "default",
                        "updated_at": "2026-02-30T99:00:00Z",
                        "indexed_at": "now",
                        "created_at": "",
                    },
                }),
            ),
        )
        conn.commit()

    st_malformed = pipeline.freshness_status()
    assert st_malformed["backlog_count"] == 4
    assert st_malformed["oldest_waiting_object_at"] == two_hr_utc_iso
    assert st_malformed["oldest_waiting_age_seconds"] >= 7200 - 10
    assert st_malformed["status"] == "stale"
    assert st_malformed["is_fresh"] is False

    # 4. A naive ISO timestamp (3 hours old, no offset) must normalize as UTC regardless of
    #    PostgreSQL session TimeZone (matching index_pipeline._as_utc).
    three_hr_utc = now_utc - timedelta(hours=3)
    three_hr_naive = three_hr_utc.replace(tzinfo=None).isoformat()
    three_hr_utc_iso = three_hr_utc.isoformat().replace("+00:00", "Z")
    _add_real_shaped_object(
        owner_repo, ko_id="ko-tz-naive-utc", source_type="news",
        title="Naive UTC news", body="Timestamp stored without offset",
        created_at=three_hr_naive, source_dedupe_key="url:https://news.cnyes.com/tz-naive",
    )
    ny_stream_repo = PostgresStreamingEvidenceRepository(
        dsn=f"{dsn}?options=-c%20timezone%3DAmerica%2FNew_York",
        table="source_ingest.source_evidence",
    )
    count_ny, oldest_ny = ny_stream_repo.indexable_backlog_summary(snap.indexed_append_cursor)
    assert count_ny == 5
    assert oldest_ny == three_hr_utc_iso


def test_freshness_status_all_waiting_timestamps_malformed_fails_closed_on_real_pg(dsn, env, tmp_path):
    """When every waiting object has missing/malformed timestamps, freshness_status does not crash
    and fails closed to stale with oldest_waiting_object_at=None."""
    backend, _, owner_repo, stream_repo = env
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    _add_real_shaped_object(
        owner_repo, ko_id="ko-only-bad-indexed", source_type="news",
        title="Baseline indexed news", body="Valid indexed news",
        created_at=now_iso, source_dedupe_key="url:https://news.cnyes.com/only-bad-0",
    )
    store = JsonlIndexPipelineStore(tmp_path / "pipeline-only-bad.jsonl")
    pipeline = IncrementalIndexPipeline(
        stream_repo, store, freshness_sla_seconds=3600, retrieval_backend=backend, max_batch_size=1, chunk_size=1
    )
    pipeline.run(triggered_by="scheduled_refresh")

    with psycopg.connect(dsn) as conn:
        conn.execute(
            "INSERT INTO source_ingest.source_evidence (record_type, record_id, payload) VALUES (%s, %s, %s::jsonb)",
            (
                "knowledge_object",
                "@t7:default:ko-only-bad-waiting",
                json.dumps({
                    "knowledge_object_id": "ko-only-bad-waiting",
                    "source_id": "src-only-bad-waiting",
                    "evidence_item_id": "evi-only-bad-waiting",
                    "evidence_bundle_id": "evb-only-bad-waiting",
                    "title": "Waiting news with invalid timestamps",
                    "text": "No valid timestamp present",
                    "source_type": "news",
                    "created_at": "",
                    "metadata": {"tenant_id": "default", "updated_at": "2026-02-30T00:00:00Z"},
                }),
            ),
        )
        conn.commit()

    st = pipeline.freshness_status()
    assert st["backlog_count"] == 1
    assert st["oldest_waiting_object_at"] is None
    assert st["oldest_waiting_age_seconds"] is None
    assert st["status"] == "stale"
    assert st["is_fresh"] is False
    assert st["within_sla"] is False


def test_non_streaming_jsonl_pipeline_also_excludes_and_retires_market_rows(dsn, env, tmp_path):
    """Non-streaming JsonlEvidenceRepository path obeys the exact same market exclusion and
    zero-market-write invariants across repeated runs and force_full."""
    backend, embedder, _, _ = env
    _seed_legacy_market_index_rows(dsn, count=4, prefix="ko-jsonl-mkt")

    repo = JsonlEvidenceRepository(tmp_path / "evidence.jsonl")
    ts = "2026-12-11T09:00:00Z"
    _add_real_shaped_object(
        repo, ko_id="ko-jsonl-mkt-0000", source_type="market",
        title="TWSE 2330", body="JSONL_MARKET_EXCLUDED", created_at=ts,
        connector_id="tw_official_twse", license_scope="official_reference",
    )
    _add_real_shaped_object(
        repo, ko_id="ko-jsonl-news-1", source_type="news",
        title="台積電新聞", body="JSONL_NEWS_INDEXED", created_at=ts,
        source_dedupe_key="url:https://news.cnyes.com/jsonl1",
    )

    store = JsonlIndexPipelineStore(tmp_path / "jsonl-pipeline.jsonl")
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend)
    snap1 = pipeline.run(triggered_by="initial")
    assert snap1.indexed_count == 1
    assert snap1.incremental_count == 1
    assert snap1.indexed_object_ids == ["ko-jsonl-news-1"]
    assert not any("JSONL_MARKET_EXCLUDED" in t for t in embedder.embedded_texts)

    # All 4 legacy market rows retired by Phase D
    mkt_rows = _index_rows(dsn, where="source_type = 'market'")
    assert len(mkt_rows) == 4
    assert all(r[2] is False and r[3] is False for r in mkt_rows)
    snapshot = [(r[0], r[5], r[6]) for r in mkt_rows]

    # Two more runs + force_full -> zero market writes
    assert pipeline.run(triggered_by="repeat-1").incremental_count == 0
    assert pipeline.run(triggered_by="repeat-2").incremental_count == 0
    assert pipeline.run(triggered_by="full", force_full=True).incremental_count == 1
    assert [(r[0], r[5], r[6]) for r in _index_rows(dsn, where="source_type = 'market'")] == snapshot
