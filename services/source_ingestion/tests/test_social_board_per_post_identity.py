"""cmoney articles and Instagram reels keep one source identity per post.

Before this change normalize_url dropped the ``#article-``/``#reel-`` fragment, so every post of one
board page got the key ``url:<board page>`` and resolved to the first post's source record.
"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from services.knowledge.evidence import EvidenceBundleBuilder, InMemoryEvidenceRepository
from services.knowledge.evidence.normalization import (
    _source_dedupe_key,
    normalize_source_record,
    normalize_url,
)
from services.source_ingestion.connectors.collector_bundle import CollectorDelivery
from services.source_ingestion.distillation_worker import DistillationJobQueue
from services.source_ingestion.ingest_manager import IngestManager
from services.source_ingestion.pipeline import (
    SOCIAL_BOARD_POST_SOURCES,
    persist_source_evidence_refs,
    social_board_post_key,
)
from services.source_ingestion.scheduler import ScheduledIngestResult
from services.source_ingestion.tests.test_collector_bundle_connector import (
    _make_social_theme_bundle,
    adapter_for,
)

CMONEY = "collector-tw-cmoney-forum"
INSTAGRAM = "collector-tw-instagram-popular"
BOARD = "https://www.cmoney.tw/forum/stock/2330"
REELS = "https://www.instagram.com/popular/%E5%8F%B0%E8%82%A1/"


def _cmoney_posts(n=3, day=1):
    return [
        {"id": f"cmoney-{100 + i}", "url": f"{BOARD}#article-{100 + i}", "title": f"文章 {i}",
         "text": f"台積電第 {i} 則討論 內容 {day}",
         "fetched_at": f"2026-12-0{day}T09:00:00Z", "published_at": f"2026-12-0{day}T09:00:00Z"}
        for i in range(n)
    ]


def _instagram_posts(n=2):
    return [
        {"id": f"ig-reel-{900 + i}", "url": f"{REELS}#reel-{900 + i}", "title": f"reel {i}",
         "text": f"台股 reel {i}", "fetched_at": "2026-12-02T09:00:00Z", "published_at": "2026-12-02T09:00:00Z"}
        for i in range(n)
    ]


def _records(tmp_path, source_id, platform, posts, run="run-a"):
    files, entry, _ = _make_social_theme_bundle(
        posts, source_id=source_id, run_id=run, date="2026-12-02", finished="2026-12-02T09:30:00Z",
        terms_ref="https://example.test/terms",
    )
    adapter = adapter_for(files, [entry], tmp_path / run, source_id=source_id, platform=platform)
    return adapter, [r for r in adapter.pull().records if r.source_type.value == "social"]


def _persist(adapter, records, repo, *, delivered=True, queue=None, ingest_run_id=None):
    manager = IngestManager()
    manager.register_connector(adapter.connector())
    run = manager.start_ingest_run(connector_id=adapter.connector_id, trace_id="t", trigger_type="manual")
    if ingest_run_id:
        run = replace(run, ingest_run_id=ingest_run_id)
    records = tuple(replace(r, status="normalized") for r in records)
    result = ScheduledIngestResult(
        run=run, records=records, audit_actions=(), watermark=None,
        collector_delivery=CollectorDelivery(records, lambda: None) if delivered else None,
    )
    return persist_source_evidence_refs(manager, repo, EvidenceBundleBuilder(repo), queue or _queue(), result)


def _queue():
    import tempfile
    from pathlib import Path

    return DistillationJobQueue(Path(tempfile.mkdtemp()) / "queue.jsonl")


def _keys(repo):
    return sorted(str(s.metadata["source_dedupe_key"]) for s in repo.list_source_records())


def test_each_cmoney_post_gets_its_own_source_record_title_and_times(tmp_path):
    adapter, records = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(3))
    repo = InMemoryEvidenceRepository()
    refs = _persist(adapter, records, repo)

    assert len(refs["source_ids"]) == 3 == len(repo.list_source_records())
    assert _keys(repo) == [f"collector-post:{CMONEY}:cmoney-{100 + i}" for i in range(3)]
    kos = {ko.title: ko for ko in repo.list_knowledge_objects()}
    assert sorted(kos) == ["文章 0", "文章 1", "文章 2"]
    assert len({ko.source_id for ko in kos.values()}) == 3
    for i, post in enumerate(_cmoney_posts(3)):
        ko = kos[f"文章 {i}"]
        source = repo.get_source_record(ko.source_id)
        item = repo.get_evidence_item(ko.evidence_item_id)
        assert source.title == post["title"] and item.source_id == source.source_id
        assert source.metadata["source_dedupe_key"] == ko.metadata["source_dedupe_key"] == f"collector-post:{CMONEY}:cmoney-{100 + i}"
        assert source.metadata["event_time"] == "2026-12-01T09:00:00Z" == item.metadata["event_time"]
        assert source.content_ref == BOARD  # the stored page URL form is unchanged


def test_two_posts_of_one_board_never_resolve_to_one_owner_even_in_one_batch(tmp_path):
    adapter, records = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(2))
    repo = InMemoryEvidenceRepository()
    _persist(adapter, records, repo)
    owners = {repo.get_evidence_item(ko.evidence_item_id).source_id for ko in repo.list_knowledge_objects()}
    assert len(owners) == 2


def test_each_instagram_reel_gets_its_own_source_record(tmp_path):
    adapter, records = _records(tmp_path, INSTAGRAM, "instagram", _instagram_posts(2))
    repo = InMemoryEvidenceRepository()
    _persist(adapter, records, repo)
    assert _keys(repo) == [f"collector-post:{INSTAGRAM}:ig-reel-900", f"collector-post:{INSTAGRAM}:ig-reel-901"]
    assert sorted(ko.title for ko in repo.list_knowledge_objects()) == ["reel 0", "reel 1"]


def test_same_post_twice_is_idempotent_and_a_recapture_keeps_one_source_and_one_key(tmp_path):
    adapter, records = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(2), run="run-a")
    repo = InMemoryEvidenceRepository()
    first = _persist(adapter, records, repo)
    counts = (len(repo.list_source_records()), len(repo.list_evidence_items()), len(repo.list_knowledge_objects()))
    again = _persist(adapter, records, repo)
    assert again["knowledge_object_ids"] == first["knowledge_object_ids"]
    assert (len(repo.list_source_records()), len(repo.list_evidence_items()), len(repo.list_knowledge_objects())) == counts

    # The same posts collected again with changed raw bytes (views, text) are new captures of the same posts.
    changed = [dict(p, text=p["text"] + " 更新", fetched_at="2026-12-03T09:00:00Z", published_at="2026-12-03T09:00:00Z")
               for p in _cmoney_posts(2)]
    adapter2, records2 = _records(tmp_path, CMONEY, "cmoney", changed, run="run-b")
    _persist(adapter2, records2, repo)
    assert len(repo.list_source_records()) == 2  # no new source record per recapture
    assert _keys(repo) == [f"collector-post:{CMONEY}:cmoney-100", f"collector-post:{CMONEY}:cmoney-101"]
    assert {ko.metadata["source_dedupe_key"] for ko in repo.list_knowledge_objects()} == set(_keys(repo))
    assert len(repo.list_knowledge_objects()) == 4  # the search row per key is chosen by the index, not here


def test_ptt_threads_and_undelivered_cmoney_keep_their_url_keys(tmp_path):
    ptt_adapter, ptt = _records(tmp_path, "collector-tw-ptt-stock", "ptt", [
        {"id": "ptt-1", "text": "ptt 一"}, {"id": "ptt-2", "text": "ptt 二"}], run="run-ptt")
    threads_adapter, threads = _records(tmp_path, "collector-tw-threads", "threads", [
        {"id": "threads-1", "url": "https://www.threads.com/t/AAA", "text": "t 一"},
        {"id": "threads-2", "url": "https://www.threads.com/t/BBB", "text": "t 二"}], run="run-th")
    for adapter, records, expected in (
        (ptt_adapter, ptt, {"url:https://www.ptt.cc/bbs/Stock/ptt-1.html", "url:https://www.ptt.cc/bbs/Stock/ptt-2.html"}),
        (threads_adapter, threads, {"url:https://www.threads.com/t/AAA", "url:https://www.threads.com/t/BBB"}),
    ):
        repo = InMemoryEvidenceRepository()
        _persist(adapter, records, repo)
        assert set(_keys(repo)) == expected

    cm_adapter, cm = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(2), run="run-cm")
    repo = InMemoryEvidenceRepository()
    _persist(cm_adapter, cm, repo, delivered=False)  # only a verified collector delivery earns the per-post key
    assert _keys(repo) == [f"url:{BOARD}"]


def test_post_key_helper_only_accepts_native_ids_of_the_two_board_sources():
    assert set(SOCIAL_BOARD_POST_SOURCES) == {CMONEY, INSTAGRAM}
    assert social_board_post_key(CMONEY, "cmoney-123") == f"collector-post:{CMONEY}:cmoney-123"
    assert social_board_post_key(INSTAGRAM, "ig-reel-9") == f"collector-post:{INSTAGRAM}:ig-reel-9"
    for source, post in ((CMONEY, "ig-reel-9"), (CMONEY, "cmoney-"), (CMONEY, "cmoney-1 2"), (CMONEY, ""), (CMONEY, None),
                         ("collector-tw-ptt-stock", "ptt-stock-1"), ("collector-tw-threads", "threads-1"), ("", "cmoney-1")):
        assert social_board_post_key(source, post) is None


def test_normalize_url_and_page_key_output_is_pinned_for_every_other_caller(tmp_path):
    # The fragment is still dropped and the page key is still the URL: only the pipeline overrides it.
    assert normalize_url(f"{BOARD}#article-100") == BOARD
    assert normalize_url("https://www.instagram.com/popular/x/#reel-1") == "https://www.instagram.com/popular/x"
    assert _source_dedupe_key(canonical_doi=None, canonical_repo=None, canonical_url=BOARD, content_hash="sha256:a") == f"url:{BOARD}"
    assert _source_dedupe_key(canonical_doi="10.1/x", canonical_repo=None, canonical_url=BOARD, content_hash="sha256:a") == "doi:10.1/x"
    assert _source_dedupe_key(canonical_doi=None, canonical_repo="https://github.com/a/b", canonical_url=BOARD, content_hash="h") == "repo:https://github.com/a/b"
    assert _source_dedupe_key(canonical_doi=None, canonical_repo=None, canonical_url=None, content_hash="sha256:a") == "content:sha256:a"
    _, records = _records(tmp_path, CMONEY, "cmoney", _cmoney_posts(1))
    assert normalize_source_record(records[0]).metadata["source_dedupe_key"] == f"url:{BOARD}"
