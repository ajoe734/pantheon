"""Tests for the incremental search indexing pipeline.

Covers:
- Full rebuild on first run (no prior snapshot)
- Incremental update (only new/modified objects processed)
- Stale source handling (object removed from repository)
- Freshness SLA tracking (fresh vs stale)
- Schema versioning in pipeline snapshots
- Retention pruning in JsonlIndexPipelineStore
- HTTP endpoints: /api/search/index/refresh, /freshness, /pipeline-runs
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest import mock

import pytest

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceItem,
    InMemoryEvidenceRepository,
    KnowledgeObject,
)
from services.source_ingestion.connectors.base import SourceRecord

from services.search.index_pipeline import (
    IndexPipelineSnapshot,
    IncrementalIndexPipeline,
    JsonlIndexPipelineStore,
    PIPELINE_SCHEMA_VERSION,
)
from services.source_ingestion.pipeline import notify_search_index_refresh as _notify_search_index_refresh


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_repo_with_objects(object_ids: list[str], created_at: str | None = None) -> InMemoryEvidenceRepository:
    repo = InMemoryEvidenceRepository()
    at = created_at or "2026-04-30T01:00:00Z"
    for oid in object_ids:
        src = SourceRecord(
            source_id=f"src-{oid}",
            connector_id="test-connector",
            source_type="paper",
            title=f"Source {oid}",
            content_ref=f"ref://{oid}",
            trace_id=f"trace-{oid}",
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-{oid}",
            source_id=src.source_id,
            item_type="text_chunk",
            content_ref=f"ref://{oid}#evi",
            citation_label=f"cite-{oid}",
            body=f"Body for {oid}",
        )
        bundle = EvidenceBundle(
            evidence_bundle_id=f"evb-{oid}",
            source_ids=[src.source_id],
            evidence_item_ids=[item.evidence_item_id],
            summary=f"Bundle {oid}",
            citation_refs=[item.citation_label],
            confidence=1.0,
            license_scope="internal",
            access_scope=["operator"],
            created_by="test",
        )
        ko = KnowledgeObject(
            knowledge_object_id=oid,
            source_id=src.source_id,
            evidence_item_id=item.evidence_item_id,
            evidence_bundle_id=bundle.evidence_bundle_id,
            title=f"Object {oid}",
            text=f"Text for {oid}",
            source_type="paper",
            license_scope="internal",
            access_scope=["operator"],
            environment_scope=["paper"],
            keywords=["test"],
            metadata={"created_at": at},
        )
        repo.add_source_record(src)
        repo.add_evidence_item(item)
        repo.add_bundle(bundle)
        repo.add_knowledge_object(ko)
    return repo


def _make_pipeline_store(tmp_path: Path) -> JsonlIndexPipelineStore:
    return JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl", max_retention=10)


def _make_pipeline(repo: InMemoryEvidenceRepository, store: JsonlIndexPipelineStore, sla: int = 3600) -> IncrementalIndexPipeline:
    return IncrementalIndexPipeline(repo, store, freshness_sla_seconds=sla)


# ---------------------------------------------------------------------------
# JsonlIndexPipelineStore
# ---------------------------------------------------------------------------

def test_pipeline_store_empty_on_init(tmp_path):
    store = _make_pipeline_store(tmp_path)
    assert store.get_latest() is None
    assert store.list_runs() == []


def test_pipeline_store_record_and_reload(tmp_path):
    store = _make_pipeline_store(tmp_path)
    snap = IndexPipelineSnapshot(
        pipeline_run_id="run-001",
        schema_version=PIPELINE_SCHEMA_VERSION,
        triggered_by="manual",
        trigger_ref=None,
        indexed_count=5,
        incremental_count=3,
        removed_count=0,
        indexed_watermarks={"paper": "2026-04-30T01:00:00Z"},
        indexed_at="2026-04-30T02:00:00Z",
        is_full_rebuild=True,
        freshness_sla_seconds=3600,
        indexed_object_ids=["ko-a", "ko-b"],
    )
    returned = store.record_run(snap)
    assert returned.pipeline_run_id == "run-001"
    assert store.get_latest() is not None
    assert store.get_latest().pipeline_run_id == "run-001"

    # Reload from disk
    store2 = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl")
    assert store2.get_latest() is not None
    latest = store2.get_latest()
    assert latest.pipeline_run_id == "run-001"
    assert latest.schema_version == PIPELINE_SCHEMA_VERSION
    assert latest.indexed_count == 5
    assert latest.incremental_count == 3
    assert latest.indexed_object_ids == ["ko-a", "ko-b"]


def test_pipeline_store_latest_is_last_written(tmp_path):
    store = _make_pipeline_store(tmp_path)
    for i in range(3):
        store.record_run(IndexPipelineSnapshot(
            pipeline_run_id=f"run-{i:03d}",
            schema_version=PIPELINE_SCHEMA_VERSION,
            triggered_by="test",
            trigger_ref=None,
            indexed_count=i,
            incremental_count=0,
            removed_count=0,
            indexed_watermarks={},
            indexed_at=f"2026-04-30T0{i}:00:00Z",
            is_full_rebuild=False,
            freshness_sla_seconds=3600,
        ))
    assert store.get_latest().pipeline_run_id == "run-002"


def test_pipeline_store_retention_prune(tmp_path):
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl", max_retention=50)
    for i in range(10):
        store.record_run(IndexPipelineSnapshot(
            pipeline_run_id=f"run-{i:03d}",
            schema_version=PIPELINE_SCHEMA_VERSION,
            triggered_by="test",
            trigger_ref=None,
            indexed_count=i,
            incremental_count=0,
            removed_count=0,
            indexed_watermarks={},
            indexed_at=f"2026-04-30T{i:02d}:00:00Z",
            is_full_rebuild=False,
            freshness_sla_seconds=3600,
        ))

    pruned = store.prune(max_keep=5)
    assert pruned == 5
    assert len(store.list_runs()) == 5
    assert store.get_latest().pipeline_run_id == "run-009"
    assert store.list_runs()[0].pipeline_run_id == "run-005"

    # After prune, disk file also has only 5 entries
    reloaded = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl", max_retention=5)
    assert len(reloaded.list_runs()) == 5


def test_pipeline_store_auto_retention_prunes_to_limit(tmp_path):
    store = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl", max_retention=5)
    for i in range(10):
        store.record_run(IndexPipelineSnapshot(
            pipeline_run_id=f"run-{i:03d}",
            schema_version=PIPELINE_SCHEMA_VERSION,
            triggered_by="test",
            trigger_ref=None,
            indexed_count=i,
            incremental_count=0,
            removed_count=0,
            indexed_watermarks={},
            indexed_at=f"2026-04-30T{i:02d}:00:00Z",
            is_full_rebuild=False,
            freshness_sla_seconds=3600,
        ))

    assert len(store.list_runs(limit=100)) == 5
    assert store.list_runs()[0].pipeline_run_id == "run-005"
    assert store.get_latest().pipeline_run_id == "run-009"

    reloaded = JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl", max_retention=5)
    assert [run.pipeline_run_id for run in reloaded.list_runs(limit=100)] == [
        "run-005",
        "run-006",
        "run-007",
        "run-008",
        "run-009",
    ]


def test_pipeline_store_list_runs_limit(tmp_path):
    store = _make_pipeline_store(tmp_path)
    for i in range(8):
        store.record_run(IndexPipelineSnapshot(
            pipeline_run_id=f"run-{i}",
            schema_version=PIPELINE_SCHEMA_VERSION,
            triggered_by="test",
            trigger_ref=None,
            indexed_count=i,
            incremental_count=0,
            removed_count=0,
            indexed_watermarks={},
            indexed_at="2026-04-30T00:00:00Z",
            is_full_rebuild=False,
            freshness_sla_seconds=3600,
        ))
    assert len(store.list_runs(limit=3)) == 3
    assert len(store.list_runs(limit=100)) == 8


# ---------------------------------------------------------------------------
# IncrementalIndexPipeline — full rebuild
# ---------------------------------------------------------------------------

def test_pipeline_first_run_is_full_rebuild(tmp_path):
    repo = _make_repo_with_objects(["ko-a", "ko-b", "ko-c"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)

    snap = pipeline.run(triggered_by="manual")

    assert snap.is_full_rebuild is True
    assert snap.indexed_count == 3
    assert snap.incremental_count == 3
    assert snap.removed_count == 0
    assert snap.triggered_by == "manual"
    assert snap.schema_version == PIPELINE_SCHEMA_VERSION
    assert set(snap.indexed_object_ids) == {"ko-a", "ko-b", "ko-c"}


def test_pipeline_force_full_always_full_rebuild(tmp_path):
    repo = _make_repo_with_objects(["ko-a"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)

    pipeline.run()  # First run
    snap = pipeline.run(force_full=True, triggered_by="operator")

    assert snap.is_full_rebuild is True
    assert snap.incremental_count == 1


# ---------------------------------------------------------------------------
# IncrementalIndexPipeline — incremental update
# ---------------------------------------------------------------------------

def test_pipeline_incremental_only_new_objects(tmp_path):
    old_time = "2026-04-29T10:00:00Z"
    new_time = "2026-04-30T10:00:00Z"

    # First run with 2 old objects
    repo = _make_repo_with_objects(["ko-old-1", "ko-old-2"], created_at=old_time)
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)
    first_snap = pipeline.run()

    assert first_snap.is_full_rebuild is True
    assert first_snap.indexed_count == 2

    # Add 1 new object to repo, keep existing ones
    src = SourceRecord(
        source_id="src-new",
        connector_id="test-connector",
        source_type="paper",
        title="New source",
        content_ref="ref://new",
    )
    item = EvidenceItem(
        evidence_item_id="evi-new",
        source_id="src-new",
        item_type="text_chunk",
        content_ref="ref://new#evi",
        citation_label="cite-new",
        body="New body",
    )
    bundle = EvidenceBundle(
        evidence_bundle_id="evb-new",
        source_ids=["src-new"],
        evidence_item_ids=["evi-new"],
        summary="New bundle",
        citation_refs=["cite-new"],
        confidence=1.0,
        license_scope="internal",
        access_scope=["operator"],
        created_by="test",
    )
    ko_new = KnowledgeObject(
        knowledge_object_id="ko-new",
        source_id="src-new",
        evidence_item_id="evi-new",
        evidence_bundle_id="evb-new",
        title="New object",
        text="New text",
        source_type="paper",
        license_scope="internal",
        access_scope=["operator"],
        environment_scope=["paper"],
        keywords=["new"],
        metadata={"created_at": new_time},
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko_new)

    second_snap = pipeline.run(triggered_by="ingest_completion", trigger_ref="run-xyz")

    assert second_snap.is_full_rebuild is False
    assert second_snap.indexed_count == 3
    assert "ko-new" in second_snap.indexed_object_ids
    # The new object must be counted as incremental; old objects below the watermark must not be.
    assert second_snap.incremental_count == 1
    assert second_snap.triggered_by == "ingest_completion"
    assert second_snap.trigger_ref == "run-xyz"


# ---------------------------------------------------------------------------
# IncrementalIndexPipeline — stale source (removal) handling
# ---------------------------------------------------------------------------

def test_pipeline_tracks_removed_objects(tmp_path):
    repo = _make_repo_with_objects(["ko-a", "ko-b", "ko-c"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)
    first = pipeline.run()
    assert first.indexed_count == 3

    # Simulate object removal: create fresh repo with only 2 objects
    repo2 = _make_repo_with_objects(["ko-a", "ko-b"])
    pipeline2 = IncrementalIndexPipeline(repo2, store, freshness_sla_seconds=3600)
    second = pipeline2.run()

    assert second.removed_count == 1
    assert second.indexed_count == 2
    assert "ko-c" not in second.indexed_object_ids


def test_pipeline_removed_count_is_zero_when_no_removals(tmp_path):
    repo = _make_repo_with_objects(["ko-x"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)
    pipeline.run()
    second = pipeline.run()
    assert second.removed_count == 0


# ---------------------------------------------------------------------------
# IncrementalIndexPipeline — freshness SLA
# ---------------------------------------------------------------------------

def test_freshness_status_never_indexed(tmp_path):
    repo = _make_repo_with_objects([])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store, sla=60)
    status = pipeline.freshness_status()

    assert status["status"] == "never_indexed"
    assert status["is_fresh"] is False
    assert status["last_indexed_at"] is None


def test_freshness_status_fresh_immediately_after_run(tmp_path):
    repo = _make_repo_with_objects(["ko-z"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store, sla=3600)
    pipeline.run()
    status = pipeline.freshness_status()

    assert status["status"] == "fresh"
    assert status["is_fresh"] is True
    assert status["staleness_seconds"] is not None
    assert status["staleness_seconds"] < 5


def test_freshness_status_stale_when_past_sla(tmp_path):
    repo = _make_repo_with_objects(["ko-z"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store, sla=1)
    pipeline.run()

    # Patch indexed_at to be in the past
    latest = store.get_latest()
    old_snap = IndexPipelineSnapshot(
        pipeline_run_id=latest.pipeline_run_id,
        schema_version=latest.schema_version,
        triggered_by=latest.triggered_by,
        trigger_ref=latest.trigger_ref,
        indexed_count=latest.indexed_count,
        incremental_count=latest.incremental_count,
        removed_count=latest.removed_count,
        indexed_watermarks=dict(latest.indexed_watermarks),
        indexed_at="2020-01-01T00:00:00Z",  # very old
        is_full_rebuild=latest.is_full_rebuild,
        freshness_sla_seconds=1,
        indexed_object_ids=list(latest.indexed_object_ids),
    )
    store._runs[-1] = old_snap

    status = pipeline.freshness_status()
    assert status["status"] == "stale"
    assert status["is_fresh"] is False
    assert status["staleness_seconds"] > 1


# ---------------------------------------------------------------------------
# Schema versioning
# ---------------------------------------------------------------------------

def test_pipeline_snapshot_schema_version(tmp_path):
    repo = _make_repo_with_objects(["ko-ver"])
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)
    snap = pipeline.run()
    assert snap.schema_version == PIPELINE_SCHEMA_VERSION

    # Round-trip to dict and back
    data = snap.to_dict()
    assert data["schema_version"] == PIPELINE_SCHEMA_VERSION
    restored = IndexPipelineSnapshot.from_dict(data)
    assert restored.schema_version == PIPELINE_SCHEMA_VERSION
    assert restored.pipeline_run_id == snap.pipeline_run_id


# ---------------------------------------------------------------------------
# HTTP endpoints via create_app
# ---------------------------------------------------------------------------

def _make_test_app(tmp_path: Path):
    from fastapi.testclient import TestClient
    from services.search.main import create_app

    repo = _make_repo_with_objects(["ko-http-1", "ko-http-2"], created_at="2026-04-30T00:00:00Z")
    # Persist repo to JSONL evidence file
    from services.knowledge.evidence import JsonlEvidenceRepository
    evidence_path = tmp_path / "evidence.jsonl"
    disk_repo = JsonlEvidenceRepository(evidence_path)
    for src in repo.list_source_records():
        disk_repo.add_source_record(src)
    for item in repo.list_evidence_items():
        disk_repo.add_evidence_item(item)
    for bundle in repo.list_bundles():
        disk_repo.add_bundle(bundle)
    for ko in repo.list_knowledge_objects():
        disk_repo.add_knowledge_object(ko)

    app = create_app(
        index_store_path=tmp_path / "search-index.jsonl",
        evidence_store_path=evidence_path,
        materialize_store_path=tmp_path / "materialize.jsonl",
        pipeline_store_path=tmp_path / "pipeline.jsonl",
        freshness_sla_seconds=3600,
        pipeline_retention_runs=20,
    )
    return TestClient(app)


def test_http_refresh_endpoint(tmp_path):
    client = _make_test_app(tmp_path)
    resp = client.post("/api/search/index/refresh", json={"triggered_by": "test"})
    assert resp.status_code == 200
    body = resp.json()
    assert "pipeline_snapshot" in body
    snap = body["pipeline_snapshot"]
    assert snap["schema_version"] == PIPELINE_SCHEMA_VERSION
    assert snap["indexed_count"] == 2
    assert snap["is_full_rebuild"] is True
    assert snap["triggered_by"] == "test"


def test_http_refresh_with_no_body(tmp_path):
    client = _make_test_app(tmp_path)
    resp = client.post("/api/search/index/refresh")
    assert resp.status_code == 200
    assert resp.json()["pipeline_snapshot"]["triggered_by"] == "manual"


def test_http_freshness_never_indexed(tmp_path):
    from fastapi.testclient import TestClient
    from services.search.main import create_app
    evidence_path = tmp_path / "evidence.jsonl"
    evidence_path.write_text("")
    app = create_app(
        index_store_path=tmp_path / "search-index.jsonl",
        evidence_store_path=evidence_path,
        materialize_store_path=tmp_path / "materialize.jsonl",
        pipeline_store_path=tmp_path / "pipeline.jsonl",
    )
    client = TestClient(app)
    resp = client.get("/api/search/index/freshness")
    assert resp.status_code == 200
    assert resp.json()["status"] == "never_indexed"


def test_http_freshness_after_refresh(tmp_path):
    client = _make_test_app(tmp_path)
    client.post("/api/search/index/refresh")
    resp = client.get("/api/search/index/freshness")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "fresh"
    assert data["is_fresh"] is True


def test_http_pipeline_runs_empty(tmp_path):
    from fastapi.testclient import TestClient
    from services.search.main import create_app
    evidence_path = tmp_path / "evidence.jsonl"
    evidence_path.write_text("")
    app = create_app(
        index_store_path=tmp_path / "search-index.jsonl",
        evidence_store_path=evidence_path,
        materialize_store_path=tmp_path / "materialize.jsonl",
        pipeline_store_path=tmp_path / "pipeline.jsonl",
    )
    client = TestClient(app)
    resp = client.get("/api/search/index/pipeline-runs")
    assert resp.status_code == 200
    assert resp.json()["runs"] == []


def test_http_pipeline_runs_after_refresh(tmp_path):
    client = _make_test_app(tmp_path)
    client.post("/api/search/index/refresh", json={"triggered_by": "test_run"})
    resp = client.get("/api/search/index/pipeline-runs")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["runs"]) == 1
    assert body["runs"][0]["triggered_by"] == "test_run"


def test_http_health_reports_pipeline_retention_and_sla(tmp_path):
    client = _make_test_app(tmp_path)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["pipeline_retention_runs"] == 20
    assert body["freshness_sla_seconds"] == 3600


def test_http_refresh_incremental_second_run(tmp_path):
    client = _make_test_app(tmp_path)
    first = client.post("/api/search/index/refresh").json()["pipeline_snapshot"]
    second = client.post("/api/search/index/refresh").json()["pipeline_snapshot"]
    assert first["is_full_rebuild"] is True
    assert second["is_full_rebuild"] is False
    assert second["indexed_count"] == first["indexed_count"]


# ---------------------------------------------------------------------------
# Source-ingest notification
# ---------------------------------------------------------------------------

def test_notify_search_index_refresh_fires_on_completed_run():
    """_notify_search_index_refresh is called when SEARCH_INGEST_NOTIFY_URL is set and run completes."""
    with mock.patch.dict("os.environ", {"SEARCH_INGEST_NOTIFY_URL": "http://search-svc:8098"}):
        import importlib
        import services.source_ingestion.main as ingest_main
        importlib.reload(ingest_main)
        # Reload to pick up env var
        assert ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL == "http://search-svc:8098"
        fake_response = mock.Mock()
        fake_response.__enter__ = mock.Mock(return_value=fake_response)
        fake_response.__exit__ = mock.Mock(return_value=None)
        fake_response.read.return_value = json.dumps(
            {
                "truth": {
                    "index_refreshed": True,
                    "pipeline_run_id": "pipe-run-abc",
                    "freshness_status": "fresh",
                    "freshness_within_sla": True,
                    "materialized": True,
                    "materialized_matches_completion": True,
                }
            }
        ).encode("utf-8")
        fake_response.getcode.return_value = 200
        with mock.patch("urllib.request.urlopen") as mock_open:
            mock_open.return_value = fake_response
            summary = _notify_search_index_refresh(
                ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL,
                "run-abc",
                connector_id="conn-test",
                source_type="paper",
                trace_id="trace-run-abc",
                normalized_count=2,
                evidence_refs={
                    "source_ids": ["src-a"],
                    "evidence_bundle_id": "evbundle-a",
                    "knowledge_object_ids": ["ko-a"],
                },
            )
        mock_open.assert_called_once()
        req = mock_open.call_args.args[0]
        assert req.full_url == "http://search-svc:8098/api/search/index/source-completions"
        assert req.get_method() == "POST"
        assert json.loads(req.data.decode("utf-8")) == {
            "ingest_run_id": "run-abc",
            "connector_id": "conn-test",
            "source_type": "paper",
            "trace_id": "trace-run-abc",
            "normalized_count": 2,
            "source_ids": ["src-a"],
            "evidence_bundle_id": "evbundle-a",
            "knowledge_object_ids": ["ko-a"],
            "materialize": True,
        }
        assert summary["status"] == "refreshed"
        assert summary["search_service"]["pipeline_run_id"] == "pipe-run-abc"
        assert summary["search_service"]["materialized_matches_completion"] is True
        ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL = ""


def test_notify_search_index_refresh_noop_when_url_empty():
    """No HTTP call is made when SEARCH_INGEST_NOTIFY_URL is not set."""
    import services.source_ingestion.main as ingest_main
    with mock.patch("urllib.request.urlopen") as mock_open:
        with mock.patch.dict("os.environ", {"SEARCH_INGEST_NOTIFY_URL": ""}):
            ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL = ""
            summary = _notify_search_index_refresh(ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL, "run-abc")
        mock_open.assert_not_called()
        assert summary["status"] == "not_configured"
        assert summary["configured"] is False


def test_notify_search_index_refresh_ignores_network_errors():
    """Network errors during notification do not propagate."""
    import services.source_ingestion.main as ingest_main
    with mock.patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
        ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL = "http://search-svc:8098"
        summary = _notify_search_index_refresh(ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL, "run-abc")  # must not raise
        assert summary["status"] == "notify_failed"
        assert "connection refused" in summary["error"]
        ingest_main.runtime.SEARCH_INGEST_NOTIFY_URL = ""


def test_unchanged_refresh_stays_incremental_when_readback_reloads_after_writer_reload(tmp_path):
    # Interleaving: a readback starts reloading the shared store right after the pipeline's own
    # reload returned and before the pipeline reads its checkpoint. The readback's (slow) reload
    # must not make the checkpoint disappear: an unchanged refresh stays incremental with 0 work.
    import threading
    import time

    repo = _make_repo_with_objects(["a", "b", "c"], created_at="2026-04-30T01:00:00Z")
    store = _make_pipeline_store(tmp_path)
    pipeline = _make_pipeline(repo, store)
    pipeline.run(triggered_by="seed")

    real_read_text = Path.read_text
    reading = threading.Event()

    def slow_read_text(self, *args, **kwargs):
        if self == store.path:
            reading.set()
            time.sleep(0.2)
        return real_read_text(self, *args, **kwargs)

    real_reload = store.reload
    readbacks: list[threading.Thread] = []

    def reload_then_interleave():
        real_reload()
        if not readbacks:
            reading.clear()
            t = threading.Thread(target=real_reload)
            readbacks.append(t)
            t.start()
            assert reading.wait(5)  # readback is now mid-reload

    with mock.patch.object(Path, "read_text", slow_read_text):
        store.reload = reload_then_interleave
        run = pipeline.run(triggered_by="scheduled_refresh")
        for t in readbacks:
            t.join()
    assert run.is_full_rebuild is False
    assert run.incremental_count == 0
    assert store.count_runs() == 2


class _FakeBackend:
    def __init__(self) -> None:
        self.docs: set[str] = set()
        self.active: dict[str, bool] = {}
        self.indexed_batches: list[list[str]] = []

    def index_documents(self, records):
        self.indexed_batches.append([r.id for r in records])
        self.docs.update(r.id for r in records)
        self.active.update({r.id: r.is_active for r in records})
        return len(records)

    def delete_document(self, document_id, *a, **k):
        self.docs.discard(document_id)

    def indexed_document_states(self, tenant_id, ids):
        return {i: self.active.get(i, True) for i in ids if i in self.docs}


def test_retained_checkpoint_with_empty_backend_reindexes_existing_objects(tmp_path):
    repo = _make_repo_with_objects(["a", "b", "c"])
    store = _make_pipeline_store(tmp_path)
    # Retained checkpoint written before the hybrid backend existed (or its volume was wiped).
    IncrementalIndexPipeline(repo, store).run(triggered_by="legacy")
    backend = _FakeBackend()
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend)
    run = pipeline.run(triggered_by="scheduled_refresh")
    assert backend.docs == {"a", "b", "c"}
    assert run.incremental_count == 3 and run.is_full_rebuild is False
    # Healthy backend: nothing further to do.
    again = pipeline.run(triggered_by="scheduled_refresh")
    assert again.incremental_count == 0 and len(backend.indexed_batches) == 1


def test_underfilled_backend_only_receives_missing_objects(tmp_path):
    repo = _make_repo_with_objects(["a", "b", "c"])
    store = _make_pipeline_store(tmp_path)
    backend = _FakeBackend()
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend)
    pipeline.run(triggered_by="seed")
    backend.docs.discard("b")
    run = pipeline.run(triggered_by="scheduled_refresh")
    assert backend.indexed_batches[-1] == ["b"]
    assert run.incremental_count == 1 and backend.docs == {"a", "b", "c"}


def test_inactive_canonical_object_is_not_treated_as_missing(tmp_path):
    repo = _make_repo_with_objects(["a", "b"])
    repo.get_knowledge_object("b").metadata["is_active"] = False
    store = _make_pipeline_store(tmp_path)
    IncrementalIndexPipeline(repo, store).run(triggered_by="legacy")
    backend = _FakeBackend()
    pipeline = IncrementalIndexPipeline(repo, store, retrieval_backend=backend)
    first = pipeline.run(triggered_by="scheduled_refresh")
    assert first.incremental_count == 2
    assert backend.active == {"a": True, "b": False}
    for _ in range(2):
        again = pipeline.run(triggered_by="scheduled_refresh")
        assert again.incremental_count == 0
    assert len(backend.indexed_batches) == 1


def test_index_record_projects_upstream_test_origin_and_entitlement_tags_and_clears_on_correction():
    from services.search.filters import INDEX_TEST_ORIGIN_METADATA_KEY
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record

    repo = InMemoryEvidenceRepository()
    src = SourceRecord(
        source_id="src-up-1",
        connector_id="conn-ordinary",
        source_type="paper",
        title="Deployed E2E wording discussion",
        content_ref="note://research/up-1",
        metadata={"tenant_id": "tenant-x"},
    )
    item = EvidenceItem(
        evidence_item_id="evi-up-1",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref="note://research/up-1",
        citation_label="cite-up-1",
        body="Meaningful wording resembling test run_token without test provenance.",
        metadata={"tenant_id": "tenant-x", "e2e_run_token": "tok-item-only"},
    )
    bundle = EvidenceBundle(
        evidence_bundle_id="evb-up-1",
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary="Bundle",
        citation_refs=[item.citation_label],
        confidence=1.0,
        license_scope="collector_public_web",
        access_scope=["research"],
        created_by="source-ingest",
        entitlement_tags=["paper-research"],
        metadata={"tenant_id": "tenant-x"},
    )
    ko = KnowledgeObject(
        knowledge_object_id="ko-up-1",
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title=src.title,
        text=item.body,
        source_type="paper",
        license_scope="collector_public_web",
        access_scope=["research"],
        environment_scope=["paper"],
        metadata={"tenant_id": "tenant-x"},
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko)

    # Upstream-only marker on EvidenceItem projects _index_test_origin=True without mutating ko.metadata.
    rec_marked = _knowledge_object_to_retrieval_record(ko, repo)
    assert rec_marked.metadata.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True
    assert rec_marked.metadata.get("entitlement_tags") == ["paper-research"]
    assert INDEX_TEST_ORIGIN_METADATA_KEY not in ko.metadata

    # When corrected (upstream marker removed), re-indexing clears _index_test_origin.
    clean_item = EvidenceItem(
        evidence_item_id="evi-up-1",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref="note://research/up-1",
        citation_label="cite-up-1",
        body=item.body,
        metadata={"tenant_id": "tenant-x"},
    )
    repo.add_evidence_item(clean_item)
    rec_clean = _knowledge_object_to_retrieval_record(ko, repo)
    assert INDEX_TEST_ORIGIN_METADATA_KEY not in rec_clean.metadata
    assert rec_clean.metadata.get("entitlement_tags") == ["paper-research"]


def test_incremental_pipeline_refreshes_bundle_and_item_provenance_and_entitlement_drift(tmp_path):
    """Normal incremental runs detect in-place EvidenceBundle/EvidenceItem provenance and
    entitlement corrections via indexed_document_eligibility_states without force_full."""
    from services.knowledge.evidence import EvidenceBundle, EvidenceItem, JsonlEvidenceRepository, KnowledgeObject
    from services.search.filters import INDEX_TEST_ORIGIN_METADATA_KEY
    from services.source_ingestion.connectors import SourceRecord

    class _TrackingBackend:
        def __init__(self) -> None:
            self.rows: dict[tuple[str, str], Any] = {}
            self.index_calls: list[list[str]] = []

        def index_documents(self, records):
            self.index_calls.append([r.id for r in records])
            for r in records:
                self.rows[(r.tenant_id, r.id)] = r
            return len(records)

        def indexed_document_eligibility_states(self, tenant_id: str, document_ids):
            out = {}
            for doc_id in document_ids:
                rec = self.rows.get((tenant_id, doc_id))
                if rec is None:
                    continue
                meta = dict(rec.metadata or {})
                out[doc_id] = (
                    bool(rec.is_active),
                    bool(meta.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True),
                    tuple(sorted(str(v).strip() for v in (meta.get("entitlement_tags") or ()) if str(v).strip())),
                    str(rec.license_scope or "internal"),
                )
            return out

    repo = JsonlEvidenceRepository(tmp_path / "evidence.jsonl")
    src = SourceRecord(
        source_id="src-corr-1",
        connector_id="conn-ordinary",
        source_type="paper",
        title="2330 momentum corrected",
        content_ref="note://research/corr-1",
        metadata={"tenant_id": "tenant-c"},
    )
    item = EvidenceItem(
        evidence_item_id="evi-corr-1",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref="note://research/corr-1",
        citation_label="cite-corr-1",
        body="2330 momentum study",
        metadata={"tenant_id": "tenant-c"},
    )
    bundle = EvidenceBundle(
        evidence_bundle_id="evb-corr-1",
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary="Bundle",
        citation_refs=[item.citation_label],
        confidence=1.0,
        license_scope="internal",
        access_scope=["research"],
        created_by="source-ingest",
        entitlement_tags=[],
        metadata={"tenant_id": "tenant-c", "data_origin": "fixture"},
    )
    ko = KnowledgeObject(
        knowledge_object_id="ko-corr-1",
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title=src.title,
        text=item.body,
        source_type="paper",
        license_scope="internal",
        access_scope=["research"],
        environment_scope=["paper"],
        metadata={"tenant_id": "tenant-c"},
        created_at="2026-04-30T01:00:00Z",
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko)

    backend = _TrackingBackend()
    pipeline = IncrementalIndexPipeline(repo, _make_pipeline_store(tmp_path), retrieval_backend=backend)
    first = pipeline.run(triggered_by="initial")
    assert first.incremental_count == 1
    assert backend.rows[("tenant-c", "ko-corr-1")].metadata.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True

    # Unchanged run does zero work.
    noop = pipeline.run(triggered_by="noop")
    assert noop.incremental_count == 0

    # Remove bundle fixture marker in place WITHOUT changing KO or timestamps.
    clean_bundle = EvidenceBundle(**{**bundle.to_dict(), "metadata": {"tenant_id": "tenant-c"}})
    repo.add_bundle(clean_bundle)
    second = pipeline.run(triggered_by="bundle_corrected")
    assert second.incremental_count == 1
    assert INDEX_TEST_ORIGIN_METADATA_KEY not in backend.rows[("tenant-c", "ko-corr-1")].metadata

    # Update bundle entitlement_tags in place -> normal incremental detects and refreshes.
    ent_bundle = EvidenceBundle(**{**clean_bundle.to_dict(), "entitlement_tags": ["paper-research"]})
    repo.add_bundle(ent_bundle)
    third = pipeline.run(triggered_by="entitlement_updated")
    assert third.incremental_count == 1
    assert backend.rows[("tenant-c", "ko-corr-1")].metadata.get("entitlement_tags") == ["paper-research"]

    # Add upstream-only item marker later -> normal incremental detects and marks test origin.
    bad_item = EvidenceItem(**{**item.to_dict(), "metadata": {"tenant_id": "tenant-c", "e2e_run_token": "tok-new"}})
    repo.add_evidence_item(bad_item)
    fourth = pipeline.run(triggered_by="item_disallowed")
    assert fourth.incremental_count == 1
    assert backend.rows[("tenant-c", "ko-corr-1")].metadata.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True

    # Next unchanged run converges back to 0.
    converged = pipeline.run(triggered_by="post_converged")
    assert converged.incremental_count == 0


def test_streaming_audit_refreshes_bundle_provenance_drift_within_bounds(tmp_path):
    """Streaming Phase C rolling audit detects in-place bundle provenance/entitlement changes
    in bounded pages without forcing a full rebuild."""
    from services.knowledge.evidence import EvidenceBundle, EvidenceItem, InMemoryEvidenceRepository, KnowledgeObject
    from services.search.filters import INDEX_TEST_ORIGIN_METADATA_KEY
    from services.source_ingestion.connectors import SourceRecord

    class _StreamingRepo(InMemoryEvidenceRepository):
        def fetch_knowledge_object_page(self, after_append_id, limit=None, *, max_append_id=None, touched_since=None):
            objs = sorted(self.list_knowledge_objects(), key=lambda o: o.knowledge_object_id)
            rows = [(idx + 1, obj) for idx, obj in enumerate(objs)]
            out = [
                (aid, obj)
                for aid, obj in rows
                if aid > after_append_id and (max_append_id is None or aid <= max_append_id)
            ]
            if touched_since is not None:
                return []  # simulate KO-only touched_since missing bundle-only in-place edit
            return out[: (limit or 256)]

        def count_knowledge_objects(self, after_append_id=0, *, max_append_id=None, indexable_only=False):
            objs = sorted(self.list_knowledge_objects(), key=lambda o: o.knowledge_object_id)
            return sum(
                1
                for idx, _ in enumerate(objs, start=1)
                if idx > after_append_id and (max_append_id is None or idx <= max_append_id)
            )

    class _TrackingBackend:
        def __init__(self) -> None:
            self.rows: dict[tuple[str, str], Any] = {}

        def index_documents(self, records):
            for r in records:
                self.rows[(r.tenant_id, r.id)] = r
            return len(records)

        def indexed_document_eligibility_states(self, tenant_id: str, document_ids):
            out = {}
            for doc_id in document_ids:
                rec = self.rows.get((tenant_id, doc_id))
                if rec is None:
                    continue
                meta = dict(rec.metadata or {})
                out[doc_id] = (
                    bool(rec.is_active),
                    bool(meta.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True),
                    tuple(sorted(str(v).strip() for v in (meta.get("entitlement_tags") or ()) if str(v).strip())),
                    str(rec.license_scope or "internal"),
                )
            return out

    repo = _StreamingRepo()
    src = SourceRecord(
        source_id="src-st-1", connector_id="conn-ordinary", source_type="paper",
        title="2330 streaming", content_ref="note://research/st-1", metadata={"tenant_id": "tenant-s"},
    )
    item = EvidenceItem(
        evidence_item_id="evi-st-1", source_id=src.source_id, item_type="text_chunk",
        content_ref="note://research/st-1", citation_label="cite-st-1", body="2330 streaming body",
        metadata={"tenant_id": "tenant-s"},
    )
    bundle = EvidenceBundle(
        evidence_bundle_id="evb-st-1", source_ids=[src.source_id], evidence_item_ids=[item.evidence_item_id],
        summary="Bundle", citation_refs=[item.citation_label], confidence=1.0,
        license_scope="internal", access_scope=["research"], created_by="source-ingest",
        metadata={"tenant_id": "tenant-s", "data_origin": "fixture"},
    )
    ko = KnowledgeObject(
        knowledge_object_id="ko-st-1", source_id=src.source_id, evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id, title=src.title, text=item.body,
        source_type="paper", license_scope="internal", access_scope=["research"],
        environment_scope=["paper"], metadata={"tenant_id": "tenant-s"},
        created_at="2026-04-30T01:00:00Z",
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko)

    backend = _TrackingBackend()
    pipeline = IncrementalIndexPipeline(repo, _make_pipeline_store(tmp_path), retrieval_backend=backend, max_batch_size=4)
    first = pipeline.run(triggered_by="initial")
    assert first.incremental_count == 1
    assert backend.rows[("tenant-s", "ko-st-1")].metadata.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True

    # Remove bundle fixture marker in place -> streaming Phase C rolling audit detects and repairs.
    repo.add_bundle(EvidenceBundle(**{**bundle.to_dict(), "metadata": {"tenant_id": "tenant-s"}}))
    repaired = pipeline.run(triggered_by="audit_tick_1")
    if repaired.incremental_count == 0:
        repaired = pipeline.run(triggered_by="audit_tick_2")
    assert repaired.incremental_count == 1
    assert INDEX_TEST_ORIGIN_METADATA_KEY not in backend.rows[("tenant-s", "ko-st-1")].metadata
    assert pipeline.run(triggered_by="audit_converged").incremental_count == 0


def test_streaming_pipeline_detects_page_key_drift_and_runs_bounded_retire(tmp_path, monkeypatch):
    """Database-free contract: Phase C detects source_dedupe_key drift via indexed_document_page_keys
    and Phase D calls retire_superseded_duplicates with the configured batch cap."""
    from services.knowledge.evidence import EvidenceBundle, EvidenceItem, InMemoryEvidenceRepository, KnowledgeObject
    from services.source_ingestion.connectors import SourceRecord

    class _StreamingRepo(InMemoryEvidenceRepository):
        def fetch_knowledge_object_page(self, after_append_id, limit=None, *, max_append_id=None, touched_since=None):
            objs = sorted(self.list_knowledge_objects(), key=lambda o: o.knowledge_object_id)
            if touched_since is not None:
                return []
            return [
                (idx, obj)
                for idx, obj in enumerate(objs, start=1)
                if idx > after_append_id and (max_append_id is None or idx <= max_append_id)
            ][: (limit or 256)]

        def count_knowledge_objects(self, after_append_id=0, *, max_append_id=None, indexable_only=False):
            return sum(
                1
                for idx in range(1, len(self.list_knowledge_objects()) + 1)
                if idx > after_append_id and (max_append_id is None or idx <= max_append_id)
            )

    class _RetireAndKeyBackend:
        def __init__(self) -> None:
            self.rows: dict[tuple[str, str], Any] = {}
            self.retire_calls: list[tuple[str, int]] = []
            self.remaining = 25

        def index_documents(self, records):
            for r in records:
                self.rows[(r.tenant_id, r.id)] = r
            return len(records)

        def indexed_document_eligibility_states(self, tenant_id, document_ids):
            return {
                doc_id: (True, False, (), str(self.rows[(tenant_id, doc_id)].license_scope or "internal"))
                for doc_id in document_ids
                if (tenant_id, doc_id) in self.rows
            }

        def indexed_document_page_keys(self, tenant_id, document_ids):
            return {
                doc_id: str((self.rows[(tenant_id, doc_id)].metadata or {}).get("source_dedupe_key") or "").strip() or None
                for doc_id in document_ids
                if (tenant_id, doc_id) in self.rows
            }

        def retire_superseded_duplicates(self, tenant_id: str, limit: int) -> dict[str, int]:
            self.retire_calls.append((tenant_id, limit))
            retired = min(self.remaining, limit)
            self.remaining -= retired
            return {"retired": retired, "remaining": self.remaining}

    repo = _StreamingRepo()
    src = SourceRecord(
        source_id="src-rk-1", connector_id="conn-cmoney", source_type="social",
        title="cmoney", content_ref="https://www.cmoney.tw/forum/stock/2330", metadata={"tenant_id": "default"},
    )
    item = EvidenceItem(
        evidence_item_id="evi-rk-1", source_id=src.source_id, item_type="text_chunk",
        content_ref=src.content_ref, citation_label="cite-rk-1", body="2330", metadata={"tenant_id": "default"},
    )
    bundle = EvidenceBundle(
        evidence_bundle_id="evb-rk-1", source_ids=[src.source_id], evidence_item_ids=[item.evidence_item_id],
        summary="b", citation_refs=[item.citation_label], confidence=1.0, license_scope="internal",
        access_scope=["research"], created_by="source-ingest", metadata={"tenant_id": "default"},
    )
    ko = KnowledgeObject(
        knowledge_object_id="ko-rk-1", source_id=src.source_id, evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id, title="cmoney", text="2330", source_type="social",
        license_scope="internal", access_scope=["research"], environment_scope=["paper"],
        metadata={"tenant_id": "default", "source_dedupe_key": "url:https://www.cmoney.tw/forum/stock/2330"},
        created_at="2026-12-09T00:00:00Z",
    )
    repo.add_source_record(src)
    repo.add_evidence_item(item)
    repo.add_bundle(bundle)
    repo.add_knowledge_object(ko)

    monkeypatch.setenv("SEARCH_INDEX_RETIRE_BATCH_SIZE", "15")
    backend = _RetireAndKeyBackend()
    pipeline = IncrementalIndexPipeline(repo, _make_pipeline_store(tmp_path), retrieval_backend=backend, max_batch_size=4)
    pipeline.run(triggered_by="init")
    assert backend.retire_calls == [("default", 15)]
    assert pipeline.last_retire_stats == {"retired": 15, "remaining": 10}

    # Re-key in place without changing updated_at -> Phase C detects key drift and Phase D finishes draining backlog.
    repo.add_knowledge_object(KnowledgeObject(**{
        **ko.to_dict(),
        "metadata": {"tenant_id": "default", "source_dedupe_key": "url:https://www.cmoney.tw/forum/stock/2330#article-1"},
    }))
    rekey_run = pipeline.run(triggered_by="rekey")
    if rekey_run.incremental_count == 0:
        rekey_run = pipeline.run(triggered_by="rekey-2")
    assert rekey_run.incremental_count == 1
    assert backend.rows[("default", "ko-rk-1")].metadata["source_dedupe_key"].endswith("#article-1")
    assert pipeline.last_retire_stats["remaining"] == 0


def test_indexable_excludes_all_market_objects_and_preserves_other_types():
    """AC1: _indexable rejects any source_type=='market' (and collector_market_bundle)
    while keeping news, social, paper, macro, filing, and internal_note indexable."""
    for stype in ("market", "MARKET", " market "):
        ko = KnowledgeObject(
            knowledge_object_id=f"ko-{stype.strip()}",
            source_id="src-1",
            evidence_item_id="evi-1",
            evidence_bundle_id="evb-1",
            title="Market row",
            text="close=1065",
            source_type=stype,
            license_scope="official_reference",
            access_scope=["research"],
            environment_scope=["paper"],
            metadata={},
        )
        assert IncrementalIndexPipeline._indexable(ko) is False

    for stype in ("news", "social", "paper", "macro", "filing", "internal_note"):
        ko = KnowledgeObject(
            knowledge_object_id=f"ko-{stype}",
            source_id="src-1",
            evidence_item_id="evi-1",
            evidence_bundle_id="evb-1",
            title=f"{stype} row",
            text="research body",
            source_type=stype,
            license_scope="collector_public_web",
            access_scope=["research"],
            environment_scope=["paper"],
            metadata={},
        )
        assert IncrementalIndexPipeline._indexable(ko) is True


def test_streaming_phase_a_skips_1000_market_objects_even_without_sql_prefilter(tmp_path):
    """AC4 (database-free): even when a streaming repository yields market rows from
    fetch_knowledge_object_page, Phase A skips 1,000 market objects and indexes the news
    object behind them in the first run without embedding any market row."""

    class _UnfilteredStreamingRepo(InMemoryEvidenceRepository):
        def __init__(self) -> None:
            super().__init__()
            self._rows: list[tuple[int, KnowledgeObject]] = []

        def append_ko(self, ko: KnowledgeObject) -> None:
            self.add_knowledge_object(ko)
            self._rows.append((len(self._rows) + 1, ko))

        def fetch_knowledge_object_page(self, after_append_id, limit=None, *, max_append_id=None, touched_since=None):
            size = limit or 200
            return [
                (aid, obj)
                for aid, obj in self._rows
                if aid > after_append_id and (max_append_id is None or aid <= max_append_id)
            ][:size]

        def count_knowledge_objects(self, after_append_id=0, *, max_append_id=None, indexable_only=False):
            return sum(
                1
                for aid, obj in self._rows
                if aid > after_append_id
                and (max_append_id is None or aid <= max_append_id)
                and (not indexable_only or IncrementalIndexPipeline._indexable(obj))
            )

    repo = _UnfilteredStreamingRepo()
    ts = "2026-12-06T00:00:00Z"
    for i in range(1000):
        src = SourceRecord(
            source_id=f"src-m-{i}", connector_id="tw_official_twse", source_type="market",
            title=f"TWSE {i}", content_ref=f"twse://2330/{i}",
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-m-{i}", source_id=src.source_id, item_type="market_snapshot",
            content_ref=src.content_ref, citation_label=f"c-m-{i}", body=f"close={1000 + i}",
        )
        bundle = EvidenceBundle(
            evidence_bundle_id=f"evb-m-{i}", source_ids=[src.source_id], evidence_item_ids=[item.evidence_item_id],
            summary="m", citation_refs=[item.citation_label], confidence=1.0,
            license_scope="official_reference", access_scope=["research"], created_by="source-ingest",
        )
        ko = KnowledgeObject(
            knowledge_object_id=f"ko-m-{i:04d}", source_id=src.source_id,
            evidence_item_id=item.evidence_item_id, evidence_bundle_id=bundle.evidence_bundle_id,
            title=src.title, text=item.body, source_type="market", license_scope="official_reference",
            access_scope=["research"], environment_scope=["paper"], metadata={"created_at": ts},
        )
        repo.add_source_record(src)
        repo.add_evidence_item(item)
        repo.add_bundle(bundle)
        repo.append_ko(ko)

    news_src = SourceRecord(
        source_id="src-news-1001", connector_id="conn-cnyes", source_type="news",
        title="2330 news", content_ref="https://news.cnyes.com/1001",
    )
    news_item = EvidenceItem(
        evidence_item_id="evi-news-1001", source_id=news_src.source_id, item_type="text_chunk",
        content_ref=news_src.content_ref, citation_label="c-news-1001", body="TSMC 2330 revenue growth",
    )
    news_bundle = EvidenceBundle(
        evidence_bundle_id="evb-news-1001", source_ids=[news_src.source_id], evidence_item_ids=[news_item.evidence_item_id],
        summary="n", citation_refs=[news_item.citation_label], confidence=1.0,
        license_scope="collector_public_web", access_scope=["research"], created_by="source-ingest",
    )
    news_ko = KnowledgeObject(
        knowledge_object_id="ko-news-1001", source_id=news_src.source_id,
        evidence_item_id=news_item.evidence_item_id, evidence_bundle_id=news_bundle.evidence_bundle_id,
        title=news_src.title, text=news_item.body, source_type="news", license_scope="collector_public_web",
        access_scope=["research"], environment_scope=["paper"], metadata={"created_at": "2026-12-11T08:00:00Z"},
    )
    repo.add_source_record(news_src)
    repo.add_evidence_item(news_item)
    repo.add_bundle(news_bundle)
    repo.append_ko(news_ko)

    backend = _FakeBackend()
    pipeline = IncrementalIndexPipeline(repo, _make_pipeline_store(tmp_path), retrieval_backend=backend, max_batch_size=16)
    snap = pipeline.run(triggered_by="first_run")

    assert snap.incremental_count == 1
    assert snap.backlog_remaining == 0
    assert backend.docs == {"ko-news-1001"}
    assert backend.indexed_batches == [["ko-news-1001"]]


def test_freshness_status_stale_when_waiting_backlog_older_than_sla(tmp_path):
    """Additional requirement: freshness_status must report stale when a waiting indexable
    object is older than freshness_sla_seconds even if the latest run just finished, while
    preserving all existing BFF reader fields and ignoring waiting market objects."""
    now = datetime.now(timezone.utc)
    four_days_ago = (now - timedelta(days=4)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    five_days_ago = (now - timedelta(days=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    repo = _make_repo_with_objects(["ko-1", "ko-2", "ko-3"], created_at=four_days_ago)
    # Add a 5-day-old market object that must NOT affect backlog_count or freshness
    m_src = SourceRecord(
        source_id="src-mkt", connector_id="twse", source_type="market", title="M", content_ref="twse://2330",
    )
    m_item = EvidenceItem(
        evidence_item_id="evi-mkt", source_id="src-mkt", item_type="market_snapshot",
        content_ref="twse://2330", citation_label="twse:2330", body="close=1065",
    )
    m_bundle = EvidenceBundle(
        evidence_bundle_id="evb-mkt", source_ids=["src-mkt"], evidence_item_ids=["evi-mkt"],
        summary="m", citation_refs=["twse:2330"], confidence=1.0,
        license_scope="official_reference", access_scope=["operator"], created_by="test",
    )
    m_ko = KnowledgeObject(
        knowledge_object_id="ko-mkt-old", source_id="src-mkt", evidence_item_id="evi-mkt",
        evidence_bundle_id="evb-mkt", title="M", text="close=1065", source_type="market",
        license_scope="official_reference", access_scope=["operator"], environment_scope=["paper"],
        metadata={"created_at": five_days_ago},
    )
    repo.add_source_record(m_src)
    repo.add_evidence_item(m_item)
    repo.add_bundle(m_bundle)
    repo.add_knowledge_object(m_ko)

    store = _make_pipeline_store(tmp_path)
    pipeline = IncrementalIndexPipeline(repo, store, freshness_sla_seconds=3600, max_batch_size=1, chunk_size=1)

    # First run indexes 1 of 3 paper objects right now; 2 paper objects remain waiting (4 days old)
    snap = pipeline.run(triggered_by="scheduled_refresh")
    assert snap.incremental_count == 1
    assert snap.backlog_remaining == 2

    status = pipeline.freshness_status()
    assert status["status"] == "stale"
    assert status["is_fresh"] is False
    assert status["within_sla"] is False
    assert status["seconds_since_last_run"] < 10
    assert status["backlog_count"] == 2
    assert status["oldest_waiting_object_at"] == four_days_ago
    assert status["oldest_waiting_age_seconds"] >= 4 * 86400 - 60
    assert status["staleness_seconds"] >= status["oldest_waiting_age_seconds"]
    assert status["last_run_at"] == status["last_indexed_at"]
    assert status["sla_seconds"] == 3600
    assert status["last_pipeline_run_id"] == snap.pipeline_run_id
    assert status["last_indexed_count"] == 1
    assert status["last_triggered_by"] == "scheduled_refresh"

    # Drain remaining 2 paper objects -> only 5-day-old market object remains -> fresh!
    pipeline.run(triggered_by="scheduled_refresh")
    pipeline.run(triggered_by="scheduled_refresh")
    after = pipeline.freshness_status()
    assert after["backlog_count"] == 0
    assert after["oldest_waiting_object_at"] is None
    assert after["oldest_waiting_age_seconds"] is None
    assert after["status"] == "fresh"
    assert after["is_fresh"] is True
    assert after["within_sla"] is True


def test_phase_d_retirement_runs_even_when_embedding_hits_time_budget(tmp_path, monkeypatch):
    """AC2: bounded Phase D retirement runs within the run time budget and is never starved
    when a slow embedding chunk exhausts the embedding budget."""
    import time as _time

    class _SlowEmbedAndRetireBackend:
        def __init__(self) -> None:
            self.retire_calls: list[tuple[str, int]] = []
            self.indexed: list[str] = []

        def index_documents(self, records):
            _time.sleep(0.05)  # exceeds tiny 0.02s budget on first chunk
            self.indexed.extend(r.id for r in records)
            return len(records)

        def retire_superseded_duplicates(self, tenant_id: str, limit: int) -> dict[str, int]:
            self.retire_calls.append((tenant_id, limit))
            return {"retired": min(10, limit), "remaining": 50}

    repo = _make_repo_with_objects(["ko-s1", "ko-s2", "ko-s3", "ko-s4"])
    backend = _SlowEmbedAndRetireBackend()
    monkeypatch.setenv("SEARCH_INDEX_RETIRE_BATCH_SIZE", "25")
    pipeline = IncrementalIndexPipeline(
        repo, _make_pipeline_store(tmp_path), retrieval_backend=backend,
        max_batch_size=4, chunk_size=2, time_budget_seconds=0.02,
    )
    snap = pipeline.run(triggered_by="scheduled_refresh")
    assert snap.incremental_count == 2  # stopped after 1 chunk due to 0.02s budget
    assert backend.retire_calls == [("default", 25)]
    assert pipeline.last_retire_stats == {"retired": 10, "remaining": 50}


