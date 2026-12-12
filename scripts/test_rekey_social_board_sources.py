"""Re-key tool for stored cmoney/Instagram board posts, on a hosted-shaped PostgreSQL fixture.

The fixture is built by the base ingest behaviour (per-board key), then the dry-run, resumable apply and the
one-row-per-page search index pipeline run on real PostgreSQL + pgvector in a throwaway container labelled via
``scripts.disposable_container.label_args`` (skipped when Docker is unavailable).
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
import uuid
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest

from scripts import rekey_social_board_sources as rk
from scripts.disposable_container import label_args
from services.knowledge.evidence import EvidenceBundleBuilder, InMemoryEvidenceRepository
from services.search.index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
from services.search.pg_retrieval import PostgresRetrievalBackend
from services.search.pg_store import PostgresStreamingEvidenceRepository
from services.source_ingestion import pipeline as pipeline_module
from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
from services.source_ingestion.tests.test_social_board_per_post_identity import (
    BOARD,
    CMONEY,
    INSTAGRAM,
    REELS,
    _cmoney_posts,
    _instagram_posts,
    _persist,
    _records,
)

PTT = "collector-tw-ptt-stock"
CMONEY_POSTS = 12
IG_POSTS = 5


class _Embedder:
    dimension = 1024
    model_name = "test-embedder"

    def is_ready(self):
        return True

    def embed_documents(self, texts, batch_size=64):
        return [self._vec(t) for t in texts]

    def embed_query(self, query):
        return self._vec(query)

    @staticmethod
    def _vec(text):
        seed = (sum(ord(c) for c in text) % 97) + 1
        return [((seed + i) % 13 + 1) / 14.0 for i in range(1024)]


@pytest.fixture(scope="module")
def dsn():
    if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("Docker not available for live PostgreSQL + pgvector tests")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    name = f"pantheon-rekey-social-{uuid.uuid4().hex[:8]}"
    started = subprocess.run(
        ["docker", "run", "--rm", "-d", *label_args("rekey-social-board-test"), "--name", name,
         "-e", "POSTGRES_PASSWORD=postgres", "-p", f"127.0.0.1:{port}:5432", "pgvector/pgvector:pg16"],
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
def _tokenizer(monkeypatch):
    monkeypatch.setattr("services.search.pg_retrieval.lexical_text",
                        lambda text: " ".join(re.findall(r"\w+", str(text or "").lower())))


def _ingest_base_shape(repo, tmp_path, monkeypatch):
    """What hosted holds today: every cmoney/IG post keyed by its board page (the base behaviour)."""
    with pytest.MonkeyPatch.context() as base:
        base.setattr(pipeline_module, "SOCIAL_BOARD_POST_SOURCES", {})
        _ingest_boards(repo, tmp_path)


def _ingest_boards(repo, tmp_path):
    posts = _cmoney_posts(CMONEY_POSTS)
    for run, chunk in (("run-1", posts[:7]), ("run-2", posts[7:])):  # two collector runs of one board
        adapter, records = _records(tmp_path, CMONEY, "cmoney", chunk, run=run)
        _persist(adapter, records, repo)
    # A post captured again later with changed text: a second evidence item of the same post.
    again = [dict(posts[2], text=posts[2]["text"] + " 更新", fetched_at="2026-12-03T09:00:00Z", published_at="2026-12-03T09:00:00Z")]
    adapter, records = _records(tmp_path, CMONEY, "cmoney", again, run="run-3")
    _persist(adapter, records, repo)
    adapter, records = _records(tmp_path, INSTAGRAM, "instagram", _instagram_posts(IG_POSTS), run="run-ig")
    _persist(adapter, records, repo)
    adapter, records = _records(tmp_path, PTT, "ptt", [{"id": "ptt-1", "text": "ptt 一"}, {"id": "ptt-2", "text": "ptt 二"}], run="run-ptt")
    _persist(adapter, records, repo)


def _rows(dsn, where="TRUE"):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        return conn.execute(
            "SELECT id, is_active, embedding IS NOT NULL, title, event_time, available_time, "
            "metadata ->> 'source_dedupe_key', source_type, evidence_item_id "
            f"FROM search_retrieval_index WHERE {where} ORDER BY id"
        ).fetchall()


def _snapshot(dsn, table, where):
    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute(f"SELECT record_type, record_id, payload::text FROM {table} WHERE {where} ORDER BY 1, 2").fetchall()


def _drain(pipeline, runs=40):
    for _ in range(runs):
        snap = pipeline.run(triggered_by="test")
        if snap.backlog_remaining == 0 and snap.incremental_count == 0:
            return snap
    raise AssertionError("search index did not drain")


@pytest.fixture()
def stack(dsn, tmp_path, monkeypatch):
    schema = f"rekey_{uuid.uuid4().hex[:8]}"
    table = f"{schema}.source_evidence"
    repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
    backend = PostgresRetrievalBackend(dsn=dsn, embedding_engine=_Embedder())
    backend.setup_schema()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        conn.execute("TRUNCATE retrieval_query_labels, retrieval_query_log, search_retrieval_index")
    _ingest_base_shape(repo, tmp_path, monkeypatch)
    reader = PostgresStreamingEvidenceRepository(dsn, table=table)
    pipeline = IncrementalIndexPipeline(
        reader, JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl"), retrieval_backend=backend,
        max_batch_size=200, chunk_size=20, time_budget_seconds=120,
    )
    yield repo, table, pipeline, backend
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _active_social(dsn):
    return _rows(dsn, "is_active AND source_type = 'social'")


def test_base_keeps_one_row_per_board_then_dry_run_apply_restores_one_row_per_post(dsn, stack):
    repo, table, pipeline, _ = stack
    _drain(pipeline)
    base_rows = _active_social(dsn)
    base_keys = sorted(r[6] for r in base_rows)
    assert base_keys == sorted([f"url:{BOARD}", f"url:{REELS.rstrip('/')}", "url:https://www.ptt.cc/bbs/Stock/ptt-1.html",
                                "url:https://www.ptt.cc/bbs/Stock/ptt-2.html"]), "base: one row per board"
    other_before = _snapshot(dsn, table, "payload->'metadata'->'collector'->>'source_id' = 'collector-tw-ptt-stock'")

    # -- dry run: reports and writes nothing -------------------------------------------------------------
    before = _snapshot(dsn, table, "TRUE")
    dry = rk.run(repo)
    assert dry["mode"] == "dry_run" and _snapshot(dsn, table, "TRUE") == before
    cm, ig = dry["connectors"][CMONEY], dry["connectors"][INSTAGRAM]
    assert (cm["evidence_items_found"], cm["knowledge_objects_found"], cm["posts"], cm["posts_pending"]) == (CMONEY_POSTS + 1, CMONEY_POSTS + 1, CMONEY_POSTS, CMONEY_POSTS)
    assert cm["source_records_to_rekey_in_place"] == 1 and cm["source_records_to_create"] == CMONEY_POSTS - 1
    assert cm["new_keys_sample"][0].startswith(f"collector-post:{CMONEY}:cmoney-")
    assert (ig["posts"], ig["posts_pending"], ig["unmappable_rows"]) == (IG_POSTS, IG_POSTS, 0)
    assert dry["unmappable_rows_total"] == 0 and dry["estimated_bytes_to_write"] > 0
    assert set(dry["connectors"]) == {CMONEY, INSTAGRAM}

    # -- apply in resumable pieces, then a no-op rerun -------------------------------------------------
    first = rk.run(repo, apply=True, limit=5)["applied"]
    assert first["posts_rekeyed"] == 5 and first["posts_remaining"] == CMONEY_POSTS + IG_POSTS - 5
    rest = rk.run(repo, apply=True)["applied"]
    assert rest["posts_rekeyed"] == CMONEY_POSTS + IG_POSTS - 5 and rest["posts_remaining"] == 0
    rerun = rk.run(repo, apply=True)
    assert rerun["applied"]["posts_rekeyed"] == 0 and rerun["applied"]["rows_written"] == {}
    assert all(c["posts_pending"] == 0 for c in rerun["connectors"].values())
    assert _snapshot(dsn, table, "payload->'metadata'->'collector'->>'source_id' = 'collector-tw-ptt-stock'") == other_before
    assert rest["bytes_written"] > 0

    # -- one search row per post, own title and own times --------------------------------------------------
    _drain(pipeline)
    rows = _active_social(dsn)
    by_key = {r[6]: r for r in rows}
    assert len(rows) == len(by_key) == CMONEY_POSTS + IG_POSTS + 2
    assert not [r for r in rows if r[6] in (f"url:{BOARD}", f"url:{REELS.rstrip('/')}")], "no board key stays active"
    assert all(r[2] for r in rows), "every active row keeps its embedding"
    posts = {p["id"]: p for p in _cmoney_posts(CMONEY_POSTS)}
    for post_id, post in posts.items():
        row = by_key[f"collector-post:{CMONEY}:{post_id}"]
        assert row[3] == post["title"]
        assert row[4].isoformat().replace("+00:00", "Z") == post["published_at"] or post_id == "cmoney-102"
    # The recaptured post keeps the newest capture of its own key, never another post's time.
    recaptured = by_key[f"collector-post:{CMONEY}:cmoney-102"]
    assert recaptured[4].isoformat().startswith("2026-12-03")
    # Point in time: no row carries a time earlier than its own post's (all posts have distinct times only by id here).
    for post_id in posts:
        row = by_key[f"collector-post:{CMONEY}:{post_id}"]
        assert row[4] is not None and row[5] is not None and row[5] >= row[4]
    assert {r[3] for r in rows if r[6].startswith(f"collector-post:{INSTAGRAM}")} == {f"reel {i}" for i in range(IG_POSTS)}
    # The superseded capture of the recaptured post is retired (inactive, no embedding), not deleted.
    old_capture = _rows(dsn, f"NOT is_active AND metadata ->> 'source_dedupe_key' = 'collector-post:{CMONEY}:cmoney-102'")
    assert len(old_capture) == 1 and not old_capture[0][2]


def test_unmappable_rows_are_reported_and_left_untouched(dsn, stack):
    repo, table, pipeline, _ = stack
    victim = next(i for i in repo.list_evidence_items() if i.metadata.get("post_id") == "cmoney-105")
    data = victim.to_dict()
    data["metadata"] = {k: v for k, v in data["metadata"].items() if k != "post_id"}
    repo.add_evidence_item(type(victim).from_dict(data))
    before = _snapshot(dsn, table, f"record_id = '{victim.evidence_item_id}'")
    out = rk.run(repo, apply=True)
    assert out["unmappable_rows_total"] == 1
    assert out["connectors"][CMONEY]["unmappable_reasons"] == {"no_native_post_id": 1}
    assert out["connectors"][CMONEY]["unmappable_sample"][0]["evidence_item_id"] == victim.evidence_item_id
    assert out["connectors"][CMONEY]["posts"] == CMONEY_POSTS - 1
    assert _snapshot(dsn, table, f"record_id = '{victim.evidence_item_id}'") == before


def test_reingest_after_apply_resolves_to_the_rekeyed_owner_and_adds_no_second_search_row(dsn, stack, tmp_path):
    repo, table, pipeline, _ = stack
    rk.run(repo, apply=True)
    owner_ids = {s.source_id for s in repo.list_source_records() if str(s.metadata.get("source_dedupe_key", "")).startswith("collector-post:")}
    posts = _cmoney_posts(CMONEY_POSTS)
    changed = [dict(posts[4], text=posts[4]["text"] + " 又更新", fetched_at="2026-12-04T09:00:00Z", published_at="2026-12-04T09:00:00Z")]
    adapter, records = _records(tmp_path, CMONEY, "cmoney", changed, run="run-after")
    _persist(adapter, records, repo)
    after = {s.source_id for s in repo.list_source_records() if str(s.metadata.get("source_dedupe_key", "")).startswith("collector-post:")}
    assert after == owner_ids, "the recapture resolves to the re-keyed owner, no new source record"
    _drain(pipeline)
    rows = _active_social(dsn)
    assert len({r[6] for r in rows}) == len(rows) == CMONEY_POSTS + IG_POSTS + 2


def _cardinality(repo):
    return (len(repo.list_source_records()), len(repo.list_evidence_items()), len(repo.list_knowledge_objects()))


def _assert_bundle_membership(repo):
    for ko in repo.list_knowledge_objects():
        bundle = repo.get_bundle(ko.evidence_bundle_id)
        item = repo.get_evidence_item(ko.evidence_item_id)
        assert ko.evidence_item_id in bundle.evidence_item_ids
        assert item.source_id == ko.source_id and ko.source_id in bundle.source_ids


@pytest.mark.parametrize("same_run", [False, True], ids=["fresh_run", "same_run"])
@pytest.mark.parametrize("applied_first", [True, False], ids=["after_apply", "before_apply"])
def test_replay_of_an_unchanged_old_capture_adds_no_evidence_or_knowledge(tmp_path, monkeypatch, same_run, applied_first):
    repo = InMemoryEvidenceRepository()
    adapter, records = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(2))
    with pytest.MonkeyPatch.context() as base:
        base.setattr(pipeline_module, "SOCIAL_BOARD_POST_SOURCES", {})
        _persist(adapter, records, repo, ingest_run_id="run-original")
    item_ids = {i.evidence_item_id for i in repo.list_evidence_items()}
    ko_ids = {k.knowledge_object_id for k in repo.list_knowledge_objects()}
    if applied_first:
        rk.run(repo, apply=True)

    _persist(adapter, records, repo, ingest_run_id="run-original" if same_run else "run-replay")
    if not applied_first:
        rk.run(repo, apply=True)

    assert _cardinality(repo) == (2, 2, 2)
    assert {i.evidence_item_id for i in repo.list_evidence_items()} == item_ids
    assert {k.knowledge_object_id for k in repo.list_knowledge_objects()} == ko_ids
    assert len({k.source_id for k in repo.list_knowledge_objects()}) == 2
    assert sorted(k.title for k in repo.list_knowledge_objects()) == ["文章 0", "文章 1"]
    _assert_bundle_membership(repo)


@pytest.mark.parametrize("same_run", [False, True], ids=["fresh_run", "same_run"])
def test_replay_after_apply_on_postgres_keeps_cardinality_and_one_search_row_per_post(dsn, stack, tmp_path, same_run):
    repo, _, pipeline, _ = stack
    rk.run(repo, apply=True)
    _drain(pipeline)
    before = _cardinality(repo)
    posts = _cmoney_posts(CMONEY_POSTS)[:7]  # exactly what the fixture's collector run-1 delivered
    adapter, records = _records(tmp_path, CMONEY, "cmoney", posts, run="run-1")
    original = next(k for k in repo.list_knowledge_objects() if k.title == posts[0]["title"])
    run_id = repo.get_bundle(original.evidence_bundle_id).metadata["ingest_run_id"] if same_run else "run-replay"
    _persist(adapter, records, repo, ingest_run_id=run_id)

    assert _cardinality(repo) == before
    _assert_bundle_membership(repo)
    _drain(pipeline)
    rows = _active_social(dsn)
    assert len({r[6] for r in rows}) == len(rows) == CMONEY_POSTS + IG_POSTS + 2


def test_rekey_in_memory_repository_is_idempotent(tmp_path, monkeypatch):
    repo = InMemoryEvidenceRepository()
    _ingest_base_shape(repo, tmp_path, monkeypatch)
    first = rk.run(repo, apply=True)
    assert first["applied"]["posts_remaining"] == 0
    again = rk.run(repo, apply=True)
    assert again["applied"]["posts_rekeyed"] == 0
    keys = [str(s.metadata["source_dedupe_key"]) for s in repo.list_source_records() if s.connector_id in (CMONEY, INSTAGRAM) or True]
    assert len([k for k in keys if k.startswith("collector-post:")]) == CMONEY_POSTS + IG_POSTS


def test_hosted_scale_run_states_rows_bytes_and_runtime(dsn, tmp_path, monkeypatch):
    """1,580 stored rows (971 cmoney + 609 Instagram) as one board each: the one-off numbers the operator sees."""
    schema = f"rekeyscale_{uuid.uuid4().hex[:8]}"
    table = f"{schema}.source_evidence"
    repo = PostgresSourceEvidenceRepository(dsn, table=table, startup_replay=False)
    try:
        base = pytest.MonkeyPatch()
        base.setattr(pipeline_module, "SOCIAL_BOARD_POST_SOURCES", {})
        for source, platform, posts, run in (
            (CMONEY, "cmoney", [dict(p, id=f"cmoney-{i}", url=f"{BOARD}#article-{i}", title=f"文章 {i}", text=f"討論 {i}")
                                for i, p in enumerate([{}] * 971)], "scale-cm"),
            (INSTAGRAM, "instagram", [dict(p, id=f"ig-reel-{i}", url=f"{REELS}#reel-{i}", title=f"reel {i}", text=f"reel {i}")
                                      for i, p in enumerate([{}] * 609)], "scale-ig"),
        ):
            for start in range(0, len(posts), 50):
                adapter, records = _records(tmp_path, source, platform, posts[start:start + 50], run=f"{run}-{start}")
                _persist(adapter, records, repo)
        base.undo()
        dry = rk.run(repo)
        assert sum(c["knowledge_objects_found"] for c in dry["connectors"].values()) == 971 + 609
        applied = rk.run(repo, apply=True)
        stats = {"rows": 971 + 609, "dry_run_seconds": dry["runtime_seconds"], "dry_run_bytes_to_write": dry["estimated_bytes_to_write"],
                 "apply_seconds": applied["runtime_seconds"], "apply_bytes_written": applied["applied"]["bytes_written"],
                 "apply_rows_written": applied["applied"]["rows_written"]}
        print("HOSTED_SCALE_STATS " + json.dumps(stats, sort_keys=True))
        assert applied["applied"]["posts_remaining"] == 0 and applied["applied"]["posts_rekeyed"] == 971 + 609
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
