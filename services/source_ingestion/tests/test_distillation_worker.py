"""Tests for the source-to-strategy distillation worker.

Covers the three acceptance criteria from LOOP-AUTO-KNOW-001:
  AC-1: New normalized sources enqueue distillation jobs.
  AC-2: Distillation updates mutable draft only.
  AC-3: Manual re-distill and catch-up paths are idempotent.
"""

from __future__ import annotations

import json
import dataclasses
import tempfile
from pathlib import Path
from typing import Any

import pytest
import sqlite3

from services.source_ingestion.connectors.base import SourceRecord, SourceRecordStatus
from services.source_ingestion.distillation_worker import (
    DistillationError,
    DistillationJob,
    DistillationJobQueue,
    DistillationJobStatus,
    DistillationRunResult,
    DistillationWorker,
    MARKET_SOURCE_SKIP_REASON,
    RegistrySyncRequest,
    RegistrySyncResult,
    _canonical_json,
    _stable_bundle_id,
    _stable_item_id,
    _stable_job_id,
    _synthesize_evidence_bundle,
    _synthesize_evidence_item,
    source_version_digest,
    source_version_digest_matches,
    source_version_identity,
)
from services.source_ingestion.strategy_seed_builder import StrategySpecSeedStatus
from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalized_source(
    source_id: str = "src-tw-001",
    title: str = "LightGBM TW equity momentum factor paper",
    source_type: str = "internal_note",
    trust_score: float = 0.8,
    **metadata_overrides: Any,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        connector_id="conn-papers",
        source_type=source_type,
        title=title,
        content_ref=f"https://doi.org/10.1000/{source_id}",
        status="normalized",
        metadata={
            "trust_score": trust_score,
            "access_scope": ["research"],
            "license_scope": "internal",
            "keywords": ["momentum", "lightgbm", "equity"],
            **metadata_overrides,
        },
    )


def _rejected_source(source_id: str = "src-rejected-001") -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        connector_id="conn-papers",
        source_type="paper",
        title="Rejected source",
        content_ref="https://doi.org/rejected",
        status="rejected",
    )


def _make_worker(tmp_path: Path) -> tuple[DistillationWorker, DistillationJobQueue, StrategySpecSeedStore]:
    queue = DistillationJobQueue(tmp_path / "queue.jsonl")
    seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
    worker = DistillationWorker(queue, seed_store, created_by="test_worker")
    return worker, queue, seed_store


def _versioned_bundle_id(source: SourceRecord) -> str:
    return _stable_bundle_id(source.source_id, source_version_digest(source))


@pytest.mark.parametrize("conflict", [None, "tenant", "content"])
def test_registry_ack_replay_after_capacity_eviction_and_restart(tmp_path, monkeypatch, conflict):
    import copy
    from datetime import datetime, timezone
    from services.source_ingestion.distillation_controller import (
        DistillationControllerConfig, _make_registry_sync,
    )

    config = DistillationControllerConfig(
        database_url="unused", registry_url="http://unused", interval_seconds=60,
        max_ticks=1, state_path=tmp_path / "state", alive_path=None,
        job_queue_path=tmp_path / "queue.sqlite", seed_store_path=tmp_path / "seeds.jsonl",
        evidence_store_path=tmp_path / "evidence", source_dirs=[],
    )
    registry = {}
    writes = []

    def post(url, payload):
        writes.append(payload["registry_id"])
        entry = copy.deepcopy(payload)
        entry["artifact_type"] = "strategy_spec"
        entry["metadata"]["strategy_spec"] = entry.pop("strategy_spec")
        registry[payload["registry_id"]] = {"entry": entry}

    mod = "services.source_ingestion.distillation_controller"
    monkeypatch.setattr(f"{mod}._get_registry_entry", lambda url, key: registry.get(key))
    monkeypatch.setattr(f"{mod}._register_strategy_spec_if_absent", post)
    clock = {"value": datetime(2026, 11, 13, 15, 17, 11, tzinfo=timezone.utc)}
    monkeypatch.setattr("services.source_ingestion.strategy_seed_builder._utc_now", lambda: clock["value"])
    queue = DistillationJobQueue(config.job_queue_path, now=lambda: clock["value"].timestamp())
    store = StrategySpecSeedStore(config.seed_store_path, max_total_seeds=1)
    sync = _make_registry_sync(config)

    def lost_ack(request):
        sync(request)
        raise RuntimeError("timed out after Registry commit before queue acknowledgement")

    worker = DistillationWorker(queue, store, registry_sync=lost_ack, retry_base_seconds=0)
    source = _normalized_source(tenant_id="test")
    job = worker.enqueue_from_source_record(source)
    unowned = worker.enqueue_from_source_record(_normalized_source("legacy-unowned"))
    first = worker.run_pending(now="2026-11-13T15:17:11Z", tenant_id="test")
    assert first.failed == first.retried == 1
    assert len(writes) == 1
    original_checksum = registry[writes[0]]["entry"]["checksum"]

    # Exercise the real capacity eviction, then recreate both queue/store objects.
    clock["value"] = datetime(2026, 11, 18, tzinfo=timezone.utc)
    eviction_worker = DistillationWorker(
        DistillationJobQueue(tmp_path / "eviction.sqlite"), store,
    )
    other = _normalized_source("other-source", tenant_id="test")
    eviction_worker.enqueue_from_source_record(other)
    assert eviction_worker.run_pending(tenant_id="test").created == 1
    assert store.list_by_bundle(_versioned_bundle_id(source)) == []
    if conflict == "tenant":
        registry[writes[0]]["entry"]["metadata"]["tenant_id"] = "foreign"
    elif conflict == "content":
        registry[writes[0]]["entry"]["metadata"]["strategy_spec"]["title"] = "different"
    before = copy.deepcopy(registry)

    restarted_queue = DistillationJobQueue(config.job_queue_path)
    restarted_store = StrategySpecSeedStore(config.seed_store_path, max_total_seeds=1)
    restarted = DistillationWorker(restarted_queue, restarted_store, registry_sync=sync, retry_base_seconds=0)
    result = restarted.run_pending(now="2026-11-18T00:00:00Z", tenant_id="test")
    receipt = DistillationJobQueue(config.job_queue_path).get(job.source_id, job.source_digest)
    assert receipt is not None
    if conflict:
        assert result.failed == result.retried == 1
        assert receipt.status == DistillationJobStatus.RETRY_WAIT
        assert receipt.checksum is None
    else:
        assert result.registry_synced == 1
        assert receipt.status == DistillationJobStatus.DONE
        assert receipt.checksum == original_checksum
        assert restarted.run_pending(tenant_id="test").processed == 0
    assert registry == before
    assert len(writes) == 1
    assert restarted_queue.get(unowned.source_id, unowned.source_digest).status == DistillationJobStatus.PENDING


# ---------------------------------------------------------------------------
# AC-1: New normalized sources enqueue distillation jobs
# ---------------------------------------------------------------------------

class TestEnqueueFromSourceRecord:
    def test_enqueue_normalized_source_creates_pending_job(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        source = _normalized_source()

        job = worker.enqueue_from_source_record(source)

        assert job.status == DistillationJobStatus.PENDING
        assert job.source_id == "src-tw-001"
        # Job identity is per source *version*, not per source id.
        digest = source_version_digest(source)
        assert job.source_digest == digest
        assert job.job_id == _stable_job_id("src-tw-001", digest)

    def test_enqueue_twice_returns_same_job(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        source = _normalized_source()

        job_a = worker.enqueue_from_source_record(source)
        job_b = worker.enqueue_from_source_record(source)

        assert job_a.job_id == job_b.job_id
        assert queue.count() == 1

    def test_rejected_source_cannot_be_enqueued(self, tmp_path: Path) -> None:
        worker, _, _ = _make_worker(tmp_path)
        source = _rejected_source()

        with pytest.raises(DistillationError, match="Only normalized source"):
            worker.enqueue_from_source_record(source)

    def test_run_pending_tenant_scope_does_not_claim_foreign_or_unowned_jobs(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        tenant_source = _normalized_source("src-tenant-a", tenant_id="tenant-a")
        foreign_source = _normalized_source("src-tenant-b", tenant_id="tenant-b")
        unowned_source = _normalized_source("src-unowned")
        for source in (tenant_source, foreign_source, unowned_source):
            worker.enqueue_from_source_record(source)

        claimed = queue.claim_due(worker_id="tenant-a-worker", tenant_id="tenant-a")

        assert [job.source_id for job in claimed] == ["src-tenant-a"]
        assert queue.get("src-tenant-b", source_version_digest(foreign_source)).status == "pending"
        assert queue.get("src-unowned", source_version_digest(unowned_source)).status == "pending"
        with pytest.raises(DistillationError, match="foreign or unowned tenant scope"):
            worker.catch_up([foreign_source], tenant_id="tenant-a")

    def test_run_pending_processes_enqueued_job(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        worker.enqueue_from_source_record(source)

        result = worker.run_pending({source.source_id: source})

        assert result.processed == 1
        assert result.created == 1
        assert result.failed == 0
        assert queue.list_pending() == []
        done_jobs = [j for j in queue.list_all() if j.status == DistillationJobStatus.DONE]
        assert len(done_jobs) == 1
        assert done_jobs[0].seed_id is not None

    def test_run_pending_creates_seed_for_source(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        worker.enqueue_from_source_record(source)

        worker.run_pending({source.source_id: source})

        bundle_id = _versioned_bundle_id(source)
        seeds = seed_store.list_by_bundle(bundle_id)
        assert len(seeds) == 1
        seed = seeds[0]
        assert seed.status == StrategySpecSeedStatus.DRAFT
        assert "momentum" in seed.feature_hints or "lightgbm" in " ".join(seed.feature_hints).lower()

    def test_source_only_execution_recipe_materializes_without_evidence_authority(
        self, tmp_path: Path
    ) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        recipe = {"entry": {"signal": "momentum_up"}, "exit": {"hold_days": 5}}
        source = _normalized_source(
            strategy_seed={"execution_recipe": recipe, "note": "keep"}
        )
        original = json.loads(json.dumps(source.metadata))

        item = _synthesize_evidence_item(source)
        assert "execution_recipe" not in item.metadata
        assert "execution_recipe" not in item.metadata["strategy_seed"]
        assert item.metadata["strategy_seed"]["note"] == "keep"
        assert source.metadata == original

        worker.enqueue_from_source_record(source)
        result = worker.run_pending({source.source_id: source})

        assert result.failed == 0
        seeds = seed_store.list_by_bundle(_versioned_bundle_id(source))
        assert len(seeds) == 1
        assert seeds[0].status == StrategySpecSeedStatus.DRAFT
        assert seeds[0].metadata["execution_recipe"] == recipe
        assert source.metadata == original

    def test_legacy_run_pending_missing_source_marks_failed(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        source = _normalized_source()
        queue.enqueue(source.source_id)

        result = worker.run_pending({})  # legacy jobs still require caller lookup

        assert result.processed == 1
        assert result.failed == 1
        failed_jobs = [j for j in queue.list_all() if j.status == DistillationJobStatus.FAILED]
        assert len(failed_jobs) == 1
        assert "not found" in failed_jobs[0].error.lower()

    def test_run_pending_does_not_process_beyond_limit(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        sources = [_normalized_source(source_id=f"src-{i:03d}") for i in range(5)]
        records_map = {s.source_id: s for s in sources}
        for s in sources:
            worker.enqueue_from_source_record(s)

        result = worker.run_pending(records_map, limit=3)

        assert result.processed == 3
        assert len(queue.list_pending()) == 2


# ---------------------------------------------------------------------------
# AC-2: Distillation updates mutable draft only
# ---------------------------------------------------------------------------

class TestMutableDraftOnly:
    def test_existing_draft_seed_is_refreshed(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        records_map = {source.source_id: source}

        # First pass: creates the seed
        worker.enqueue_from_source_record(source)
        result1 = worker.run_pending(records_map)
        assert result1.created == 1

        # Second pass after redispatch: refreshes the draft seed
        worker.redispatch(source.source_id, source)
        result2 = worker.run_pending(records_map)

        assert result2.processed == 1
        assert result2.refreshed == 1
        bundle_id = _versioned_bundle_id(source)
        seeds = seed_store.list_by_bundle(bundle_id)
        assert len(seeds) == 1
        assert seeds[0].status == StrategySpecSeedStatus.DRAFT

    def test_accepted_seed_is_not_overwritten(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        records_map = {source.source_id: source}

        # First pass: creates seed
        worker.enqueue_from_source_record(source)
        worker.run_pending(records_map)

        # Advance the seed to ACCEPTED
        bundle_id = _versioned_bundle_id(source)
        seeds = seed_store.list_by_bundle(bundle_id)
        seed = seeds[0]
        seed_store.record_review_decision(
            seed.seed_id,
            decision="accept",
            reviewer_id="test_reviewer",
            reason="evidence looks good",
        )

        # Redispatch and re-run: should be skipped, not overwritten
        worker.redispatch(source.source_id, source)
        result = worker.run_pending(records_map)

        assert result.skipped == 1
        assert result.created == 0
        assert result.refreshed == 0
        # Seed must still be ACCEPTED
        refreshed_seeds = seed_store.list_by_bundle(bundle_id)
        assert refreshed_seeds[0].status == StrategySpecSeedStatus.ACCEPTED

    def test_rejected_seed_is_not_overwritten(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        records_map = {source.source_id: source}

        worker.enqueue_from_source_record(source)
        worker.run_pending(records_map)

        bundle_id = _versioned_bundle_id(source)
        seeds = seed_store.list_by_bundle(bundle_id)
        seed_store.record_review_decision(
            seeds[0].seed_id,
            decision="reject",
            reviewer_id="test_reviewer",
            reason="evidence insufficient",
        )

        worker.redispatch(source.source_id, source)
        result = worker.run_pending(records_map)

        assert result.skipped == 1
        refreshed_seeds = seed_store.list_by_bundle(bundle_id)
        assert refreshed_seeds[0].status == StrategySpecSeedStatus.REJECTED

    def test_rejected_source_record_is_skipped_in_run(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        rejected = _rejected_source()

        # Manually inject a pending job as if it was created before the source became rejected
        queue.enqueue("src-rejected-001", requested_by="test")
        result = worker.run_pending({rejected.source_id: rejected})

        assert result.skipped == 1
        assert result.created == 0


# ---------------------------------------------------------------------------
# AC-3: Manual re-distill and catch-up paths are idempotent
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_run_pending_twice_does_not_duplicate_seeds(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()
        records_map = {source.source_id: source}

        worker.enqueue_from_source_record(source)
        worker.run_pending(records_map)
        # Second run_pending with no pending jobs is a no-op
        result2 = worker.run_pending(records_map)

        assert result2.processed == 0
        bundle_id = _versioned_bundle_id(source)
        assert len(seed_store.list_by_bundle(bundle_id)) == 1

    def test_catch_up_is_idempotent(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        sources = [_normalized_source(source_id=f"src-cu-{i:03d}") for i in range(3)]

        result_a = worker.catch_up(sources)
        result_b = worker.catch_up(sources)

        # Only creates seeds once
        assert result_a.created == 3
        # Second catch_up: no new pending jobs (all done), no re-processing
        assert result_b.processed == 0
        assert result_b.enqueued == 0

    def test_catch_up_enqueues_new_sources_only(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        sources = [_normalized_source(source_id=f"src-new-{i:03d}") for i in range(2)]

        result_a = worker.catch_up(sources)
        assert result_a.enqueued == 2

        extra = _normalized_source(source_id="src-new-extra")
        result_b = worker.catch_up([*sources, extra])
        assert result_b.enqueued == 1
        assert result_b.created == 1

    def test_redispatch_is_idempotent_when_already_pending(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        source = _normalized_source()

        worker.enqueue_from_source_record(source)
        job_a = worker.redispatch(source.source_id, source)
        job_b = worker.redispatch(source.source_id, source)

        assert job_a.job_id == job_b.job_id
        assert queue.count() == 1

    def test_redispatch_allows_re_processing_failed_job(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        source = _normalized_source()

        # A legacy unversioned job still depends on the caller map.
        queue.enqueue(source.source_id)
        worker.run_pending({})  # fails

        failed = [j for j in queue.list_all() if j.status == DistillationJobStatus.FAILED]
        assert len(failed) == 1

        # Redispatch and re-run with the correct map
        worker.redispatch(source.source_id, source)
        result = worker.run_pending({source.source_id: source})

        assert result.created == 1
        done = [j for j in queue.list_all() if j.status == DistillationJobStatus.DONE]
        assert len(done) == 1

    def test_catch_up_skips_rejected_sources(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        sources: list[SourceRecord] = [
            _normalized_source(source_id="src-good-001"),
            _rejected_source("src-bad-001"),
        ]

        result = worker.catch_up(sources)

        # Only the normalized source should have been processed
        assert result.enqueued == 1
        assert result.created == 1

    def test_multiple_sources_independent(self, tmp_path: Path) -> None:
        worker, queue, seed_store = _make_worker(tmp_path)
        sources = [
            _normalized_source(source_id="src-a", title="Taiwan equity momentum research"),
            _normalized_source(source_id="src-b", title="Cross-sectional factor analysis TWSE"),
        ]
        result = worker.catch_up(sources)

        assert result.created == 2
        assert result.failed == 0
        all_seeds = seed_store.list_all()
        assert len(all_seeds) == 2
        seed_source_ids: set[str] = set()
        for seed in all_seeds:
            seed_source_ids.update(seed.source_ids)
        assert "src-a" in seed_source_ids
        assert "src-b" in seed_source_ids


# ---------------------------------------------------------------------------
# Unit tests for helpers
# ---------------------------------------------------------------------------

class TestHelpers:
    def test_stable_job_id_is_deterministic(self) -> None:
        assert _stable_job_id("src-001") == _stable_job_id("src-001")
        assert _stable_job_id("src-001") != _stable_job_id("src-002")

    def test_stable_bundle_id_is_deterministic(self) -> None:
        assert _stable_bundle_id("src-001") == _stable_bundle_id("src-001")
        assert _stable_bundle_id("src-001") != _stable_bundle_id("src-002")

    def test_synthesize_evidence_item_uses_body_from_metadata(self) -> None:
        source = _normalized_source(abstract="This is the abstract text.")
        item = _synthesize_evidence_item(source)
        assert item.body == "This is the abstract text."

    def test_synthesize_evidence_item_falls_back_to_title(self) -> None:
        source = _normalized_source(title="Fallback title")
        item = _synthesize_evidence_item(source)
        assert item.body == "Fallback title"

    def test_synthesize_evidence_item_confidence_from_trust_score(self) -> None:
        source = _normalized_source(trust_score=0.65)
        item = _synthesize_evidence_item(source)
        assert item.confidence == pytest.approx(0.65)

    def test_synthesize_evidence_bundle_links_source_and_item(self) -> None:
        source = _normalized_source()
        item = _synthesize_evidence_item(source)
        bundle = _synthesize_evidence_bundle(source, item)

        assert source.source_id in bundle.source_ids
        assert item.evidence_item_id in bundle.evidence_item_ids
        assert item.citation_label in bundle.citation_refs

    def test_distillation_job_roundtrip(self) -> None:
        job = DistillationJob(
            job_id="distill-abc123",
            source_id="src-001",
            idempotency_key="distill:src-001:worker",
            status=DistillationJobStatus.PENDING,
            enqueued_at="2026-06-27T10:00:00Z",
        )
        restored = DistillationJob.from_dict(job.to_dict())
        assert restored.job_id == job.job_id
        assert restored.source_id == job.source_id
        assert restored.status == job.status

    def test_distillation_job_is_pending(self) -> None:
        job = DistillationJob(
            job_id="j", source_id="s", idempotency_key="k",
            status=DistillationJobStatus.PENDING, enqueued_at="2026-06-27T10:00:00Z",
        )
        assert job.is_pending is True
        assert job.is_terminal is False

    def test_distillation_job_done_is_terminal(self) -> None:
        job = DistillationJob(
            job_id="j", source_id="s", idempotency_key="k",
            status=DistillationJobStatus.DONE, enqueued_at="2026-06-27T10:00:00Z",
        )
        assert job.is_terminal is True
        assert job.is_pending is False


# ---------------------------------------------------------------------------
# DistillationJobQueue unit tests
# ---------------------------------------------------------------------------

class TestDistillationJobQueue:
    def test_enqueue_creates_pending_job(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.enqueue("src-001")
        assert job.status == DistillationJobStatus.PENDING
        assert job.source_id == "src-001"

    def test_enqueue_idempotent(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        j1 = q.enqueue("src-001")
        j2 = q.enqueue("src-001")
        assert j1.job_id == j2.job_id
        assert q.count() == 1

    def test_mark_done_transitions_status(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.enqueue("src-001")
        q.mark_done(job.job_id, seed_id="seed-abc")
        stored = q.get("src-001")
        assert stored.status == DistillationJobStatus.DONE
        assert stored.seed_id == "seed-abc"

    def test_mark_failed_transitions_status(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.enqueue("src-001")
        q.mark_failed(job.job_id, error="something went wrong")
        stored = q.get("src-001")
        assert stored.status == DistillationJobStatus.FAILED
        assert "wrong" in stored.error

    def test_mark_skipped_transitions_status(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.enqueue("src-001")
        q.mark_skipped(job.job_id, reason="seed is immutable")
        stored = q.get("src-001")
        assert stored.status == DistillationJobStatus.SKIPPED
        assert "immutable" in stored.skip_reason

    def test_list_pending_returns_only_pending(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        j1 = q.enqueue("src-001")
        j2 = q.enqueue("src-002")
        q.mark_done(j1.job_id, seed_id="seed-1")

        pending = q.list_pending()
        assert len(pending) == 1
        assert pending[0].source_id == "src-002"

    def test_reset_to_pending_from_done(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.enqueue("src-001")
        q.mark_done(job.job_id, seed_id="seed-1")
        reset = q.reset_to_pending("src-001")
        assert reset.status == DistillationJobStatus.PENDING
        assert q.list_pending()[0].source_id == "src-001"

    def test_reset_to_pending_idempotent_when_already_pending(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        q.enqueue("src-001")
        q.reset_to_pending("src-001")
        q.reset_to_pending("src-001")
        assert q.count() == 1
        assert len(q.list_pending()) == 1

    def test_reset_to_pending_creates_new_job_if_none_exists(self, tmp_path: Path) -> None:
        q = DistillationJobQueue(tmp_path / "q.jsonl")
        job = q.reset_to_pending("src-fresh")
        assert job.status == DistillationJobStatus.PENDING
        assert q.count() == 1

    @pytest.mark.parametrize("sidecar_names", [(), ("-wal",), ("-wal", "-shm")])
    def test_corrupt_queue_is_not_quarantined_or_replaced_online(
        self, tmp_path: Path, sidecar_names: tuple[str, ...]
    ) -> None:
        # This intentionally replaces the old auto-recovery expectation:
        # process-local locking cannot authorize replacing a shared DB family.
        path = tmp_path / "family.sqlite3"
        damaged = b"SQLite format 3\x00" + b"\xff" * 200
        path.write_bytes(damaged)
        inode = path.stat().st_ino
        for suffix in sidecar_names:
            Path(f"{path}{suffix}").write_bytes(f"stale{suffix}".encode())
        for _ in range(2):
            with pytest.raises(sqlite3.DatabaseError):
                DistillationJobQueue(path)
            assert path.stat().st_ino == inode
            assert path.read_bytes() == damaged
            assert not list(tmp_path.glob("*.corrupt-*"))
            assert not Path(f"{path}.sqlite3").exists()

    def test_legacy_jsonl_requires_explicit_offline_migration(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.jsonl"
        original = b'{"source_id":"legacy-source","status":"pending"}\n'
        path.write_bytes(original)
        with pytest.raises(sqlite3.DatabaseError):
            DistillationJobQueue(path)
        assert path.read_bytes() == original
        assert not Path(f"{path}.sqlite3").exists()

    def test_non_corruption_database_error_is_not_swallowed(self, tmp_path: Path) -> None:
        """Only genuine corruption should trigger quarantine-and-recreate;
        other DatabaseErrors must still propagate."""
        path = tmp_path / "q.jsonl"
        path.mkdir()

        with pytest.raises(Exception):
            DistillationJobQueue(path)


class TestEventAdmissionSharesQueueWithCatchUp:
    """L12-GAP-F02: a commit-time enqueue and the controller's catch_up poll
    must resolve to the same durable queue, not two independent mechanisms."""

    def test_commit_time_admission_is_visible_without_a_catch_up_poll(self, tmp_path: Path) -> None:
        queue_path = tmp_path / "shared_job_queue.sqlite3"
        source = _normalized_source(source_id="src-event-001")

        # Simulate the ingest-side admission: a fresh queue handle opened on
        # the same durable path as the distillation controller would use.
        ingest_side_queue = DistillationJobQueue(queue_path)
        admitted = ingest_side_queue.enqueue_source_record(source, requested_by="source-ingest")

        # A second, independent handle on the same path is what the
        # distillation controller opens on its own tick; it must already see
        # the admitted job without running catch_up's enqueue step first.
        controller_side_queue = DistillationJobQueue(queue_path)
        pending = controller_side_queue.list_pending()
        assert len(pending) == 1
        assert pending[0].job_id == admitted.job_id
        assert pending[0].source_digest == source_version_digest(source)

    def test_catch_up_does_not_duplicate_an_already_admitted_job(self, tmp_path: Path) -> None:
        queue_path = tmp_path / "shared_job_queue.sqlite3"
        source = _normalized_source(source_id="src-event-002")

        ingest_side_queue = DistillationJobQueue(queue_path)
        admitted = ingest_side_queue.enqueue_source_record(source, requested_by="source-ingest")

        with tempfile.TemporaryDirectory() as seed_dir:
            worker = DistillationWorker(
                DistillationJobQueue(queue_path),
                StrategySpecSeedStore(Path(seed_dir) / "seeds.jsonl"),
            )
            result = worker.catch_up([source])

        # catch_up's own enqueue step is a no-op recovery path here: the job
        # was already admitted at commit time, so nothing new is enqueued,
        # and the exact same job_id is what gets processed.
        assert result.enqueued == 0
        assert result.processed == 1
        assert DistillationJobQueue(queue_path).get(source.source_id, source_version_digest(source)).job_id == (
            admitted.job_id
        )


class TestTransientDeadLetterRedrive:
    def _dead_letter(self, tmp_path: Path, error: Exception):
        from services.source_ingestion.distillation_worker import RegistrySyncResult

        queue = DistillationJobQueue(tmp_path / "queue.jsonl", default_max_attempts=1)
        seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
        state = {"error": error}

        def sync(request):
            if state["error"] is not None:
                raise state["error"]
            return RegistrySyncResult(registry_id="reg-1", status="synced")

        worker = DistillationWorker(
            queue, seed_store, created_by="test_worker", registry_sync=sync, retry_base_seconds=0
        )
        source = _normalized_source()
        worker.enqueue_from_source_record(source)
        result = worker.run_pending()
        assert result.dead_lettered == 1
        return worker, queue, state

    def test_transient_registry_dead_letter_is_redriven_and_completes(self, tmp_path: Path) -> None:
        worker, queue, state = self._dead_letter(tmp_path, RuntimeError("Failed to query registry: timed out"))
        assert len(queue.list_dead_letters()) == 1

        state["error"] = None
        redriven = queue.redrive_transient_dead_letters(requested_by="ctl", note="n")
        assert len(redriven) == 1
        assert queue.list_dead_letters() == []
        result = worker.run_pending()
        assert result.registry_synced == 1
        assert queue.metrics()["dead_letter"] == 0
        assert queue.metrics()["done"] == 1
        with sqlite3.connect(queue.path) as conn:
            row = conn.execute(
                "SELECT redrive_count, last_redrive_actor, last_redrive_note FROM distillation_dead_letters"
            ).fetchone()
        assert row == (1, "ctl", "n")

    def test_permanent_failure_stays_dead_lettered(self, tmp_path: Path) -> None:
        _, queue, _ = self._dead_letter(
            tmp_path, RuntimeError("Registry artifact x exists with conflicting distillation lineage")
        )
        assert queue.redrive_transient_dead_letters(requested_by="ctl") == []
        assert len(queue.list_dead_letters()) == 1
        assert queue.metrics()["dead_letter"] == 1

    def test_redrive_is_idempotent_and_bounded(self, tmp_path: Path) -> None:
        worker, queue, _ = self._dead_letter(tmp_path, RuntimeError("registry down: Failed to query registry: timed out"))
        assert len(queue.redrive_transient_dead_letters(requested_by="ctl")) == 1
        assert queue.redrive_transient_dead_letters(requested_by="ctl") == []
        # Still failing: dead-letters again; redrive budget caps total redrives.
        for _ in range(10):
            worker.run_pending()
            queue.redrive_transient_dead_letters(requested_by="ctl", max_redrives=2)
        with sqlite3.connect(queue.path) as conn:
            count = conn.execute("SELECT redrive_count FROM distillation_dead_letters").fetchone()[0]
        assert count == 2
        assert len(queue.list_dead_letters()) == 1

    def test_tenant_scoped_redrive_leaves_foreign_and_unowned_untouched(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.jsonl", default_max_attempts=1)
        worker = DistillationWorker(
            queue,
            StrategySpecSeedStore(tmp_path / "seeds.jsonl"),
            created_by="test_worker",
            registry_sync=lambda request: (_ for _ in ()).throw(RuntimeError("Failed to query registry: timed out")),
            retry_base_seconds=0,
        )
        for sid, tenant in (("src-dev", "tenant-dev"), ("src-other", "tenant-other")):
            worker.enqueue_from_source_record(_normalized_source(sid, tenant_id=tenant))
        assert worker.run_pending().dead_lettered == 2

        redriven = queue.redrive_transient_dead_letters(requested_by="ctl", tenant_id="tenant-dev")
        assert len(redriven) == 1
        with sqlite3.connect(queue.path) as conn:
            rows = dict(
                conn.execute(
                    "SELECT o.source_id, o.status || ':' || o.attempts || ':' || d.redrive_count"
                    " FROM distillation_outbox o JOIN distillation_dead_letters d ON d.job_id = o.job_id"
                ).fetchall()
            )
            actors = conn.execute(
                "SELECT COUNT(*) FROM distillation_dead_letters WHERE last_redrive_actor IS NOT NULL"
            ).fetchone()[0]
        assert rows["src-dev"] == "pending:0:1"
        assert rows["src-other"] == "dead_letter:1:0"
        assert actors == 1
        assert queue.redrive_transient_dead_letters(requested_by="ctl", tenant_id="tenant-missing") == []


AUTH_401 = "registry_sync_failed: HTTPError: HTTP Error 401: Unauthorized"


def _force_dead_letter(queue: DistillationJobQueue, job, reason: str = AUTH_401, attempts: int = 3) -> None:
    """Put an admitted job into the dead-letter state the hosted rows are in."""
    with sqlite3.connect(queue.path) as conn:
        conn.execute(
            "UPDATE distillation_outbox SET status='dead_letter', attempts=?, last_error=?, processed_at=1 WHERE job_id=?",
            (attempts, reason, job.job_id),
        )
        event_id = conn.execute(
            "SELECT event_id FROM distillation_outbox WHERE job_id=?", (job.job_id,)
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO distillation_dead_letters (job_id, event_id, source_id, source_digest, payload_json,"
            " attempts, reason, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (job.job_id, event_id, job.source_id, job.source_digest, "{}", attempts, reason, 1.0),
        )


def _force_status(queue: DistillationJobQueue, job, status: str) -> None:
    with sqlite3.connect(queue.path) as conn:
        conn.execute("UPDATE distillation_outbox SET status=? WHERE job_id=?", (status, job.job_id))


class TestAuthDeadLetterRecovery:
    def test_is_auth_registry_failure_classification(self) -> None:
        from services.source_ingestion.distillation_worker import (
            is_auth_registry_failure,
            is_transient_registry_failure,
        )

        assert is_auth_registry_failure(AUTH_401)
        assert is_auth_registry_failure("registry_sync_failed: RuntimeError: Failed to register strategy spec: HTTP Error 403: Forbidden")
        assert not is_auth_registry_failure("registry_sync_failed: HTTPError: HTTP Error 500: boom")
        assert not is_auth_registry_failure("Registry artifact x exists with conflicting distillation lineage")
        assert not is_transient_registry_failure(AUTH_401)

    def test_short_auth_outage_does_not_dead_letter(self, tmp_path: Path) -> None:
        from services.source_ingestion.distillation_worker import AUTH_RETRY_MAX_ATTEMPTS

        queue = DistillationJobQueue(tmp_path / "queue.jsonl", default_max_attempts=3)
        state = {"fail": True}

        def sync(request):
            if state["fail"]:
                raise RuntimeError("HTTPError: HTTP Error 401: Unauthorized")
            return RegistrySyncResult(registry_id="reg-1", status="synced")

        worker = DistillationWorker(
            queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"), created_by="t",
            registry_sync=sync, retry_base_seconds=5,
        )
        worker.enqueue_from_source_record(_normalized_source())
        clock = [__import__("time").time()]
        queue._now = lambda: clock[0]  # type: ignore[method-assign]
        covered = 0.0
        # Every attempt fails; walk the clock to each retry's availability.
        for _ in range(AUTH_RETRY_MAX_ATTEMPTS - 1):
            result = worker.run_pending()
            assert result.dead_lettered == 0
            with sqlite3.connect(queue.path) as conn:
                status, available_at = conn.execute(
                    "SELECT status, available_at FROM distillation_outbox"
                ).fetchone()
            assert status == "retry_wait"
            covered += available_at - clock[0]
            clock[0] = available_at
        # Waits outlast a 60 minute credential outage (hosted: max_attempts 3, 5s base = 15s).
        assert covered > 3600
        state["fail"] = False
        result = worker.run_pending()
        assert result.registry_synced == 1
        assert queue.metrics()["dead_letter"] == 0

    def test_persistent_auth_failure_eventually_dead_letters(self, tmp_path: Path) -> None:
        from services.source_ingestion.distillation_worker import AUTH_RETRY_MAX_ATTEMPTS

        queue = DistillationJobQueue(tmp_path / "queue.jsonl", default_max_attempts=3)
        worker = DistillationWorker(
            queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"), created_by="t",
            registry_sync=lambda r: (_ for _ in ()).throw(RuntimeError("HTTPError: HTTP Error 401: Unauthorized")),
            retry_base_seconds=5,
        )
        worker.enqueue_from_source_record(_normalized_source())
        clock = [__import__("time").time()]
        queue._now = lambda: clock[0]  # type: ignore[method-assign]
        for _ in range(AUTH_RETRY_MAX_ATTEMPTS):
            worker.run_pending()
            clock[0] += 1000
        assert queue.metrics()["dead_letter"] == 1

    def test_non_auth_failure_keeps_three_attempt_behaviour(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.jsonl", default_max_attempts=3)
        worker = DistillationWorker(
            queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"), created_by="t",
            registry_sync=lambda r: (_ for _ in ()).throw(RuntimeError("HTTPError: HTTP Error 500: boom")),
            retry_base_seconds=0,
        )
        worker.enqueue_from_source_record(_normalized_source())
        for _ in range(3):
            worker.run_pending()
        assert queue.metrics()["dead_letter"] == 1
        assert queue.redrive_auth_dead_letters(requested_by="ctl")["redriven"] == []
        assert queue.dead_letter_count() == 1

    def test_latest_auth_dead_letter_is_redriven_and_delivered(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        job = queue.enqueue_source_record(_normalized_source())
        _force_dead_letter(queue, job)
        out = queue.redrive_auth_dead_letters(requested_by="ctl")
        assert out == {"redriven": [job.job_id], "superseded": []}
        assert queue.dead_letter_count() == 0
        assert queue.metrics()["pending"] == 1
        # exhausted budget: a second dead-lettering is not redriven past max_redrives
        _force_status(queue, job, "dead_letter")
        with sqlite3.connect(queue.path) as conn:
            conn.execute("UPDATE distillation_dead_letters SET resolved_at=NULL WHERE job_id=?", (job.job_id,))
        assert queue.redrive_auth_dead_letters(requested_by="ctl", max_redrives=1)["redriven"] == []
        assert queue.dead_letter_count() == 1

    def test_superseded_by_delivered_version_is_resolved_not_delivered(self, tmp_path: Path) -> None:
        calls: list[str] = []
        queue = DistillationJobQueue(tmp_path / "queue.jsonl")
        worker = DistillationWorker(
            queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"), created_by="t",
            registry_sync=lambda r: calls.append(r.job.job_id) or RegistrySyncResult(registry_id="r", status="synced"),
        )
        old = queue.enqueue_source_record(_normalized_source(title="v1"), enqueued_at=100.0)
        new = queue.enqueue_source_record(_normalized_source(title="v2"), enqueued_at=200.0)
        assert old.job_id != new.job_id
        _force_dead_letter(queue, old)
        _force_status(queue, new, "done")
        out = queue.redrive_auth_dead_letters(requested_by="ctl")
        assert out == {"redriven": [], "superseded": [old.job_id]}
        assert queue.dead_letter_count() == 0
        assert queue.metrics()["dead_letter"] == 0
        worker.run_pending()
        assert calls == []  # the stale version never reaches the Registry
        with sqlite3.connect(queue.path) as conn:
            status, reason = conn.execute(
                "SELECT status, skip_reason FROM distillation_outbox WHERE job_id=?", (old.job_id,)
            ).fetchone()
        assert status == "skipped" and new.job_id in reason

    def test_newer_dead_lettered_version_handled_once_through_newest(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.jsonl")
        old = queue.enqueue_source_record(_normalized_source(title="v1"), enqueued_at=100.0)
        new = queue.enqueue_source_record(_normalized_source(title="v2"), enqueued_at=200.0)
        _force_dead_letter(queue, old)
        _force_dead_letter(queue, new)
        out = queue.redrive_auth_dead_letters(requested_by="ctl")
        assert out["redriven"] == [new.job_id]
        assert out["superseded"] == [old.job_id]
        assert queue.dead_letter_count() == 0
        assert queue.redrive_auth_dead_letters(requested_by="ctl") == {"redriven": [], "superseded": []}

    def test_redrive_per_call_cap(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.jsonl")
        for i in range(5):
            _force_dead_letter(queue, queue.enqueue_source_record(_normalized_source(f"s-{i}")))
        assert len(queue.redrive_auth_dead_letters(requested_by="ctl", limit=2)["redriven"]) == 2
        assert queue.dead_letter_count() == 3

    def test_old_reader_reads_queue_left_by_recovery(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.jsonl")
        old = queue.enqueue_source_record(_normalized_source(title="v1"), enqueued_at=100.0)
        new = queue.enqueue_source_record(_normalized_source(title="v2"), enqueued_at=200.0)
        _force_dead_letter(queue, old)
        _force_dead_letter(queue, new)
        queue.redrive_auth_dead_letters(requested_by="ctl")
        with sqlite3.connect(queue.path) as conn:
            cols_before = {r[1] for r in conn.execute("PRAGMA table_info(distillation_outbox)")}
        # Same schema as before the change; statuses stay inside the existing CHECK set.
        assert "skip_reason" in cols_before
        reopened = DistillationJobQueue(queue.path)
        assert {getattr(j.status, "value", j.status) for j in reopened.list_all()} == {"skipped", "pending"}


def _legacy_raw_refs_digest(source: SourceRecord) -> str:
    import hashlib

    metadata = dict(source.metadata)
    for volatile_key in ("ingest_run_id", "source_ingest_run_id", "trace_id"):
        metadata.pop(volatile_key, None)
    identity = _canonical_json(
        {
            "source_id": source.source_id,
            "connector_id": source.connector_id,
            "source_type": source.source_type.value,
            "title": source.title,
            "content_ref": source.content_ref,
            "metadata": metadata,
        }
    )
    return "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


class TestCollectorRunIdentity:
    def test_refetch_keeps_first_seen_snapshot_across_restart(self, tmp_path):
        from services.source_ingestion.tests.test_collector_bundle_connector import _news_refetch_records

        first, later = _news_refetch_records(tmp_path)
        before = _canonical_json(first.to_dict())
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        original = queue.enqueue_source_record(first)
        queue = DistillationJobQueue(queue.path)
        assert queue.enqueue_source_record(later).job_id == original.job_id
        assert queue.version_count(first.source_id) == queue.count() == 1
        stored = queue.source_for_job(original)
        assert _canonical_json(stored.to_dict()) == before
        assert stored.metadata["available_time"] == first.metadata["available_time"]
        assert stored.metadata["pit"] == first.metadata["pit"]
        assert _canonical_json(first.to_dict()) == before  # projection did not mutate nested PIT

    @pytest.mark.parametrize("path", [
        ("title",), ("content_ref",), ("metadata", "body"), ("metadata", "content_hash"),
        ("metadata", "event_time"), ("metadata", "tenant_id"),
        ("metadata", "license_scope"), ("metadata", "access_scope"),
        ("metadata", "pit", "event_time"), ("metadata", "pit", "validated"),
        ("metadata", "collector", "fetch_policy_hash"),
        ("metadata", "collector", "collector_version"),
        ("metadata", "collector", "bundle_status"),
        ("metadata", "governance", "direct_execution_allowed"),
    ])
    def test_content_and_governed_changes_create_versions(self, tmp_path, path):
        from services.source_ingestion.tests.test_collector_bundle_connector import _news_refetch_records

        first, later = _news_refetch_records(tmp_path)
        payload = later.to_dict()
        # to_dict only shallow-copies metadata; isolate nested mappings too.
        payload = json.loads(json.dumps(payload))
        parent = payload
        for key in path[:-1]:
            parent = parent[key]
        parent[path[-1]] = "changed"
        changed = SourceRecord.from_dict(payload)
        assert source_version_digest(changed) != source_version_digest(first)
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        assert queue.enqueue_source_record(first).job_id != queue.enqueue_source_record(changed).job_id
        assert queue.version_count(first.source_id) == 2

    @pytest.mark.parametrize("raw_refs", [False, True])
    @pytest.mark.parametrize("terminal", [False, True])
    def test_old_digest_refetch_reuses_committed_job_and_registry_lineage(
        self, tmp_path, raw_refs, terminal,
    ):
        from services.source_ingestion.tests.test_collector_bundle_connector import _news_refetch_records
        from services.source_ingestion.distillation_controller import _build_registry_payload
        from services.source_ingestion.strategy_seed_builder import StrategySpecSeedBuilder
        from services.source_ingestion.hypothesis_card import ExtractionLedger, extraction_input_digest

        first, later = _news_refetch_records(tmp_path)
        # Model the same already-extracted seed enrichment on both snapshots.
        for source in (first, later):
            source.metadata["strategy_seed"] = {"hypothesis": "Revenue momentum predicts returns"}
        first.metadata["raw_storage_refs"] = [{"raw_blob_path": "raw/first.json"}]
        later.metadata["raw_storage_refs"] = [{"raw_blob_path": "raw/later.json"}]
        # Independent historical projections, including both raw-refs generations.
        historical = first.to_dict()
        if not raw_refs:
            historical["metadata"].pop("raw_storage_refs")
        old_digest = _legacy_raw_refs_digest(SourceRecord.from_dict(historical))
        assert source_version_digest_matches(first, old_digest)
        assert not source_version_digest_matches(later, old_digest)
        assert not source_version_digest_matches(first, "sha256:" + "0" * 64)
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        old_job = queue._insert_source_version_and_job(
            source_id=first.source_id, source_digest=old_digest,
            payload_json=_canonical_json(first.to_dict()), requested_by="pre-repair",
            enqueued_at=100.0, event_version="source_record.normalized.v1", versioned=True,
        )
        if terminal:
            queue.mark_done(old_job.job_id, seed_id="previously-paid-seed")
        queue = DistillationJobQueue(queue.path)
        admitted = queue.enqueue_source_record(later)
        assert admitted.job_id == old_job.job_id
        assert admitted.source_digest == old_digest != source_version_digest(later)
        with sqlite3.connect(queue.path) as conn:
            event_id = conn.execute(
                "SELECT event_id FROM distillation_outbox WHERE job_id=?", (admitted.job_id,),
            ).fetchone()[0]
        assert event_id == f"source-normalized:{first.source_id}:{old_digest}"
        assert admitted.idempotency_key == old_job.idempotency_key
        assert queue.get(first.source_id, source_version_digest(later)).job_id == old_job.job_id
        assert queue.version_count(first.source_id) == queue.count() == 1
        assert queue.source_for_job(admitted).metadata["pit"] == first.metadata["pit"]
        stored = queue.source_for_job(admitted)
        item = _synthesize_evidence_item(stored, old_digest)
        bundle = _synthesize_evidence_bundle(stored, item, old_digest)
        seed = StrategySpecSeedBuilder().build_seed(bundle, source_records=[stored], evidence_items=[item])
        request = RegistrySyncRequest(stored, seed, admitted, item, bundle, old_digest)
        payload = _build_registry_payload(request=request, registry_id="reg-test")
        assert payload["source_digest"] == old_digest

        # input_answers is keyed by extraction input, not the source-version
        # digest. Its cached card and event retain their historical references.
        ledger = ExtractionLedger(tmp_path / "ledger.sqlite3")
        event_id = ledger.record(first.source_id, "card", old_digest)
        input_digest = extraction_input_digest(
            first.metadata["body"], source_record_id=first.source_id, origin="news",
        )
        ledger.put_input_answer(
            first.source_id, input_digest, outcome="card", detail="original answer",
            event_id=event_id, card={"source_digest": old_digest},
        )
        answer = ledger.input_answer(first.source_id, input_digest)
        events = ledger.events(first.source_id)
        worker = DistillationWorker(queue, StrategySpecSeedStore(tmp_path / "seeds.jsonl"))
        result = worker.catch_up([later], tenant_id="tenant-dev")
        assert result.failed == result.enqueued == 0
        assert result.processed == (0 if terminal else 1)
        assert worker.catch_up([later], tenant_id="tenant-dev").processed == 0
        assert ledger.input_answer(first.source_id, input_digest) == answer
        assert ledger.events(first.source_id) == events


def _tw_market_source(
    *,
    source_id: str = "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
    connector_id: str = "tw-twse-tpex-official-market",
    source_type: str = "market",
    title: str = "TWSE 2330 daily price 2026-10-15",
    content_ref: str = "tw-official://tw_price_daily/TWSE/2330/2026-10-15/e4b598d99f084c19",
    raw_storage_refs: list[dict[str, Any]] | None = None,
    ingest_run_id: str = "ingest-ac0cc7b00496",
    trace_id: str = "trace-batch-1",
    **extra_metadata: Any,
) -> SourceRecord:
    refs = (
        raw_storage_refs
        if raw_storage_refs is not None
        else [
            {
                "dataset": "TaiwanStockPrice",
                "raw_blob_path": f"raw/{ingest_run_id}/twse_2330_{idx:02d}.json",
                "sha256": f"{idx:064x}",
            }
            for idx in range(4)
        ]
    )
    return SourceRecord(
        source_id=source_id,
        connector_id=connector_id,
        source_type=source_type,
        title=title,
        content_ref=content_ref,
        status="normalized",
        trace_id=trace_id,
        metadata={
            "tenant_id": "tenant-dev",
            "dataset": "TaiwanStockPrice",
            "symbol": "2330",
            "market": "TWSE",
            "date": "2026-10-15",
            "normalized_row": {
                "symbol": "2330",
                "date": "2026-10-15",
                "close": 1045.0,
                "volume": 38120000,
            },
            "trust_score": 0.9,
            "access_scope": ["research"],
            "license_scope": "internal",
            "keywords": ["twse", "2330", "daily_price"],
            "ingest_run_id": ingest_run_id,
            "source_ingest_run_id": ingest_run_id,
            "trace_id": trace_id,
            "raw_storage_refs": refs,
            **extra_metadata,
        },
    )


class TestBatchRawStorageRefsIdentity:
    def test_batch_raw_storage_refs_and_run_local_fields_resolve_to_single_version_and_job(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        batch_one = _tw_market_source(
            ingest_run_id="ingest-ac0cc7b00496",
            trace_id="trace-1",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-1/part-0.json", "sha256": "11" * 32},
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-1/part-1.json", "sha256": "22" * 32},
            ],
        )
        batch_two = _tw_market_source(
            ingest_run_id="ingest-84555a4c38a4",
            trace_id="trace-2",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-2/part-0.json", "sha256": "aa" * 32},
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/run-2/part-1.json", "sha256": "bb" * 32},
            ],
        )

        assert "raw_storage_refs" not in source_version_identity(batch_one)["metadata"]
        assert source_version_identity(batch_one) == source_version_identity(batch_two)
        assert source_version_digest(batch_one) == source_version_digest(batch_two)

        job_one = queue.enqueue_source_record(batch_one)
        job_two = queue.enqueue_source_record(batch_two)

        assert job_one.job_id == job_two.job_id
        assert job_one.source_digest == job_two.source_digest == source_version_digest(batch_one)
        assert queue.version_count(batch_one.source_id) == 1
        assert queue.count() == 1

    def test_governed_fields_and_metadata_still_yield_distinct_digest_and_job(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        base = _tw_market_source(ingest_run_id="run-1", trace_id="t-1")
        same_content_new_raw_refs = _tw_market_source(
            ingest_run_id="run-2",
            trace_id="t-2",
            raw_storage_refs=[{"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/other.json"}],
        )
        assert source_version_digest(base) == source_version_digest(same_content_new_raw_refs)

        base_job = queue.enqueue_source_record(base)
        variants = [
            _tw_market_source(title="TWSE 2330 revised close price"),
            _tw_market_source(content_ref="tw-official://tw_price_daily/TWSE/2330/2026-10-16/revised"),
            _tw_market_source(source_type="paper"),
            _tw_market_source(connector_id="tw-finmind-market"),
            _tw_market_source(
                normalized_row={
                    "symbol": "2330",
                    "date": "2026-10-15",
                    "close": 1050.0,
                    "volume": 38120000,
                }
            ),
        ]
        seen_digests = {base_job.source_digest}
        seen_job_ids = {base_job.job_id}
        for variant in variants:
            digest = source_version_digest(variant)
            assert digest not in seen_digests
            job = queue.enqueue_source_record(variant)
            assert job.job_id not in seen_job_ids
            seen_digests.add(digest)
            seen_job_ids.add(job.job_id)

        assert queue.version_count(base.source_id) == 1 + len(variants)
        assert queue.count() == 1 + len(variants)

    def test_reingest_of_previous_projection_ledger_row_resolves_to_existing_version_and_job(
        self, tmp_path: Path
    ) -> None:
        queue_path = tmp_path / "queue.sqlite3"
        queue = DistillationJobQueue(queue_path)
        initial = _tw_market_source(
            ingest_run_id="ingest-ac0cc7b00496",
            trace_id="trace-legacy",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/legacy/batch-1.json", "sha256": "11" * 32}
            ],
        )
        legacy_digest = _legacy_raw_refs_digest(initial)
        legacy_job_id = _stable_job_id(initial.source_id, legacy_digest)
        legacy_event_id = f"source-normalized:{initial.source_id}:{legacy_digest}"
        legacy_idempotency_key = f"distill:{initial.source_id}:{legacy_digest}"

        with sqlite3.connect(queue_path) as conn:
            conn.execute(
                """
                INSERT INTO distillation_source_versions (
                    source_id, source_digest, event_version, payload_json, committed_at
                ) VALUES (?, ?, 'source_record.normalized.v1', ?, 1792481535.0)
                """,
                (initial.source_id, legacy_digest, _canonical_json(initial.to_dict())),
            )
            conn.execute(
                """
                INSERT INTO distillation_outbox (
                    job_id, event_id, source_id, source_digest, event_version,
                    idempotency_key, status, enqueued_at, available_at, max_attempts, updated_at
                ) VALUES (?, ?, ?, ?, 'source_record.normalized.v1', ?, 'pending', 1792481535.0, 1792481535.0, 3, 1792481535.0)
                """,
                (
                    legacy_job_id,
                    legacy_event_id,
                    initial.source_id,
                    legacy_digest,
                    legacy_idempotency_key,
                ),
            )
            conn.commit()

        assert legacy_digest != source_version_digest(initial)

        reingested = _tw_market_source(
            ingest_run_id="ingest-84555a4c38a4",
            trace_id="trace-reingest",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/reingest/batch-2.json", "sha256": "99" * 32}
            ],
        )

        admitted = queue.enqueue_source_record(reingested)
        assert admitted.job_id == legacy_job_id
        assert admitted.source_digest == legacy_digest
        assert queue.version_count(initial.source_id) == 1
        assert queue.count() == 1
        assert queue.get(initial.source_id, source_version_digest(reingested)).job_id == legacy_job_id

        seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
        worker = DistillationWorker(
            queue,
            seed_store,
            created_by="test_worker",
        )
        catch_up_result = worker.catch_up([reingested], tenant_id="tenant-dev")
        assert catch_up_result.enqueued == 0
        assert catch_up_result.processed == 1
        assert catch_up_result.created == 0
        assert catch_up_result.skipped == 1
        assert len(seed_store.list_all()) == 1
        assert queue.version_count(initial.source_id) == 1
        assert queue.count() == 1
        resolved_job = queue.get(initial.source_id, legacy_digest)
        assert resolved_job is not None
        assert resolved_job.status == DistillationJobStatus.SKIPPED
        assert resolved_job.skip_reason == MARKET_SOURCE_SKIP_REASON
        assert resolved_job.seed_id == seed_store.list_all()[0].seed_id
        assert resolved_job.registry_id is None


# ---------------------------------------------------------------------------
# SOURCE-DISTILL-NO-MARKET-REGISTRY-DRAFTS-20261106: Market sources skip
# Registry strategy draft creation while preserving seed/evidence flow
# ---------------------------------------------------------------------------


class TestMarketSourceNoRegistryDrafts:
    """Verify source_type=market skips Registry reads/writes with one stable reason."""

    def test_market_source_skips_registry_with_zero_registry_calls_and_never_retries_or_dead_letters(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3", default_max_attempts=2)
        seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
        registry_calls: list[RegistrySyncRequest] = []

        def _forbidden_registry_sync(request: RegistrySyncRequest) -> RegistrySyncResult:
            registry_calls.append(request)
            raise AssertionError("Registry sync must not be called for source_type=market")

        worker = DistillationWorker(
            queue,
            seed_store,
            created_by="test_worker",
            registry_sync=_forbidden_registry_sync,
        )
        market_source = _tw_market_source(
            ingest_run_id="ingest-market-skip-001",
            trace_id="trace-market-skip-001",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/2330/bar.json", "sha256": "ab" * 32}
            ],
        )

        # Evidence item and bundle synthesis for market sources behave as today.
        digest = source_version_digest(market_source)
        evidence_item = _synthesize_evidence_item(market_source, digest)
        evidence_bundle = _synthesize_evidence_bundle(market_source, evidence_item, digest)
        assert evidence_item.source_id == market_source.source_id
        assert list(evidence_bundle.evidence_item_ids) == [evidence_item.evidence_item_id]

        run_result = worker.catch_up([market_source], tenant_id="tenant-dev")
        assert run_result.enqueued == 1
        assert run_result.processed == 1
        assert run_result.created == 0
        assert run_result.skipped == 1
        assert run_result.failed == 0
        assert run_result.registry_synced == 0
        assert run_result.retried == 0
        assert run_result.dead_lettered == 0
        assert registry_calls == []

        seeds = seed_store.list_all()
        assert len(seeds) == 1
        job = queue.get(market_source.source_id, digest)
        assert job is not None
        assert job.status == DistillationJobStatus.SKIPPED
        assert job.skip_reason == MARKET_SOURCE_SKIP_REASON
        assert job.seed_id == seeds[0].seed_id
        assert job.registry_id is None
        assert job.attempts == 1
        assert queue.list_dead_letters() == []
        assert queue.metrics()["retry_wait"] == 0
        assert queue.metrics()["dead_letter"] == 0

    def test_non_market_internal_note_source_produces_and_reads_back_registry_draft(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
        registry_store: dict[str, dict[str, Any]] = {}
        registry_reads: list[str] = []
        registry_writes: list[str] = []

        def _fake_registry_sync(request: RegistrySyncRequest) -> RegistrySyncResult:
            reg_id = f"reg-strategy-spec-{request.source.source_id}-{(request.version_key or '')[:12]}"
            registry_reads.append(reg_id)
            registry_store[reg_id] = {
                "registry_id": reg_id,
                "strategy_id": f"strat-{request.seed.seed_id}",
                "version": "0.1.0-draft",
                "checksum": "chk-internal-note-001",
                "source_type": request.source.source_type.value,
            }
            registry_writes.append(reg_id)
            readback = registry_store[reg_id]
            registry_reads.append(reg_id)
            return RegistrySyncResult(
                registry_id=readback["registry_id"],
                strategy_id=readback["strategy_id"],
                version=readback["version"],
                checksum=readback["checksum"],
                status="synced",
            )

        worker = DistillationWorker(
            queue,
            seed_store,
            created_by="test_worker",
            registry_sync=_fake_registry_sync,
        )
        note_source = _normalized_source(
            source_id="src-internal-note-001",
            title="Desk internal note on TW semiconductor inventory cycle",
            source_type="internal_note",
        )
        run_result = worker.catch_up([note_source])
        assert run_result.enqueued == 1
        assert run_result.processed == 1
        assert run_result.created == 1
        assert run_result.skipped == 0
        assert run_result.failed == 0
        assert run_result.registry_synced == 1
        assert len(registry_writes) == 1
        assert len(registry_reads) == 2

        job = queue.get(note_source.source_id)
        assert job is not None
        assert job.status == DistillationJobStatus.DONE
        assert job.registry_id == registry_writes[0]
        assert job.registry_id in registry_store

    def test_replaying_market_job_that_already_produced_draft_stays_terminal_and_does_not_fail(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        seed_store = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
        market_source = _tw_market_source(
            ingest_run_id="ingest-historical-market-001",
            trace_id="trace-historical-market-001",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/2330/hist.json", "sha256": "cd" * 32}
            ],
        )
        digest = source_version_digest(market_source)
        enqueued = queue.enqueue_source_record(market_source, requested_by="legacy_worker", enqueued_at=1000.0)
        claimed = queue.claim_due(worker_id="legacy_worker", lease_seconds=30.0, now=1000.0)
        assert len(claimed) == 1

        # Simulate a historical market job that already produced a seed and Registry draft before this change.
        from services.source_ingestion.seed_materializer import (
            MaterializationMode,
            SeedMaterializationService,
        )

        item = _synthesize_evidence_item(market_source, digest)
        bundle = _synthesize_evidence_bundle(market_source, item, digest)
        seed_result = SeedMaterializationService(
            store=seed_store,
            created_by="legacy_worker",
        ).materialize(
            bundle,
            source_records=[market_source],
            evidence_items=[item],
            mode=MaterializationMode.CREATE_IF_ABSENT,
            requested_by="legacy_worker",
            idempotency_key=enqueued.idempotency_key,
        )
        legacy_registry_id = f"reg-strategy-spec-{market_source.source_id}-{digest[:12]}"
        queue.mark_done(
            claimed[0].job_id,
            seed_id=seed_result.seed.seed_id,
            registry_id=legacy_registry_id,
            strategy_id="strat-legacy-2330",
            version="0.1.0-draft",
            checksum="chk-legacy-2330",
            processed_at=1001.0,
            claim_token=claimed[0].lease_token,
        )

        registry_calls: list[RegistrySyncRequest] = []
        worker_with_guard = DistillationWorker(
            queue,
            seed_store,
            created_by="test_worker",
            registry_sync=lambda req: (
                registry_calls.append(req) or RegistrySyncResult(registry_id="", status="synced")
            ),
        )

        # 1. Replaying via catch_up / on_source_normalized with new batch metadata keeps the job terminal (DONE).
        reingested = _tw_market_source(
            ingest_run_id="ingest-historical-market-002",
            trace_id="trace-historical-market-002",
            raw_storage_refs=[
                {"dataset": "TaiwanStockPrice", "raw_blob_path": "raw/2330/hist-2.json", "sha256": "ef" * 32}
            ],
        )
        replay_result = worker_with_guard.catch_up([reingested], tenant_id="tenant-dev")
        assert replay_result.enqueued == 0
        assert replay_result.processed == 0
        assert replay_result.failed == 0
        assert registry_calls == []
        existing_job = queue.get(market_source.source_id, digest)
        assert existing_job is not None
        assert existing_job.status == DistillationJobStatus.DONE
        assert existing_job.registry_id == legacy_registry_id

        # 2. Explicit redispatch of that historical market job refreshes the seed and ends terminal (SKIPPED) without failing or touching Registry.
        worker_with_guard.redispatch(market_source.source_id, reingested)
        redispatch_result = worker_with_guard.run_pending(tenant_id="tenant-dev")
        assert redispatch_result.processed == 1
        assert redispatch_result.skipped == 1
        assert redispatch_result.failed == 0
        assert registry_calls == []
        after_redispatch = queue.get(market_source.source_id, digest)
        assert after_redispatch is not None
        assert after_redispatch.status == DistillationJobStatus.SKIPPED
        assert after_redispatch.skip_reason == MARKET_SOURCE_SKIP_REASON
        assert queue.list_dead_letters() == []




def test_catch_up_limit_counts_new_versions_and_preserves_pending(tmp_path):
    worker, queue, _ = _make_worker(tmp_path)
    old = [_normalized_source(source_id=f"old-{i}") for i in range(4)]
    for source in old:
        queue.enqueue_source_record(source)
    # Known sources must not use all admission slots and starve later sources.
    new = [_normalized_source(source_id=f"new-{i}") for i in range(3)]
    result = worker.catch_up([*old, *new], limit=2)
    assert result.enqueued == 2
    assert result.processed == 6  # queued work is independent of admission
    assert queue.get(new[2].source_id) is None
    assert worker.catch_up([*old, *new], limit=2).enqueued == 1
    revised = _normalized_source(source_id=old[0].source_id, title="Revised")
    assert worker.catch_up([*old, revised], limit=1).enqueued == 1
    assert queue.version_count(old[0].source_id) == 2


def test_catch_up_reports_lost_leases(tmp_path, monkeypatch):
    worker, _, _ = _make_worker(tmp_path)
    monkeypatch.setattr(worker, "run_pending", lambda *a, **kw: DistillationRunResult(processed=0, created=0, refreshed=0, skipped=0, failed=0, lease_lost=("lost-job",)))
    assert worker.catch_up([]).lease_lost == ("lost-job",)


def test_outbox_exact_source_version_lookup_uses_index(tmp_path):
    import sqlite3

    from services.source_ingestion.distillation_worker import DistillationJobQueue as DistillationQueue

    queue = DistillationQueue(tmp_path / "queue.sqlite3")
    with sqlite3.connect(queue.path) as connection:
        plan = " ".join(
            str(row[-1]) for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM distillation_outbox "
                "WHERE source_id = ? AND source_digest = ?", ("s", "d"))
        )
    assert "SCAN" not in plan.replace("SEARCH", "")
    assert "distillation_outbox_source_version_idx" in plan


def test_metrics_count_every_planned_deferral_reason_and_not_delivery_retries(tmp_path) -> None:
    """L2-HYPOTHESIS-CARD-ADAPTER-SCHEMA-CONTRACT-20261126: ``extraction_tick_budget``
    is released without ``deferred_since`` and was not counted as deferred, so
    the controller failed every tick on registry_sync."""
    from services.source_ingestion.distillation_worker import (
        DEFERRAL_EXTRACTION_TICK_BUDGET, PLANNED_DEFERRAL_REASONS,
    )

    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    for index in range(5):
        queue.enqueue_source_record(_normalized_source(f"src-{index}", tenant_id="test"))
    jobs = queue.claim_due(worker_id="w", lease_seconds=30, limit=5, tenant_id="test")
    assert len(jobs) == 5
    for job in jobs:
        queue.begin_job(job, lease_seconds=30)
    future = 4_000_000_000.0
    queue.defer_budget(jobs[0], now=future, reason=DEFERRAL_EXTRACTION_TICK_BUDGET, next_window=False)
    queue.defer_budget(jobs[1], now=future, reason="budget_exhausted")
    queue.defer_budget(jobs[2], now=future, reason="attempts_deferred")
    queue.mark_retry_or_dead_letter(jobs[3], error="registry_sync_failed: timed out", base_delay_seconds=60)
    queue.defer_budget(jobs[4], now=future, reason="extraction_unavailable", next_window=False)
    metrics = queue.metrics()
    assert metrics["retry_wait"] == 5
    assert metrics["deferred"] == 4
    assert {"budget_exhausted", "attempts_deferred", "extraction_tick_budget", "extraction_unavailable"} == PLANNED_DEFERRAL_REASONS


def test_defer_budget_refuses_an_unplanned_reason(tmp_path) -> None:
    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    queue.enqueue_source_record(_normalized_source("src-x", tenant_id="test"))
    job = queue.claim_due(worker_id="w", lease_seconds=30, limit=1, tenant_id="test")[0]
    queue.begin_job(job, lease_seconds=30)
    with pytest.raises(ValueError, match="unplanned"):
        queue.defer_budget(job, now=4_000_000_000.0, reason="registry_down")


class TestHostedShapeSupersededDeadLettersAndDefectReattempt:
    """DISTILLATION-FIXED-CAUSE-REATTEMPT-20261126: 59 of 60 dead letters have a
    newer terminal outbox version and are resolved as superseded; the 1 newest
    extraction-unavailable dead letter stays actionable until redriven."""

    def test_resolve_superseded_dead_letters_hosted_60_breakdown(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        anyof_reason = (
            'hypothesis_extraction_failed: invalid_schema: '
            '{"error_code":"OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",'
            '"message":"unsupported schema keyword(s) [\'anyOf\']"}'
        )
        timeout_reason = "hypothesis_extraction_unavailable: timeout: OPENCLAW_RESPONSES_TIMEOUT"
        lease_reason = "lease_expired_repeatedly: 5 lease expiries"

        def add_superseded_pair(prefix: str, count: int, dl_reason: str, newer_status: str, newer_skip: str | None = None):
            for idx in range(count):
                sid = f"{prefix}-{idx}"
                old_job = queue.enqueue_source_record(
                    _normalized_source(sid, title="v1", tenant_id="default"), enqueued_at=100.0
                )
                _force_dead_letter(queue, old_job, reason=dl_reason)
                new_job = queue.enqueue_source_record(
                    _normalized_source(sid, title="v2", tenant_id="default"), enqueued_at=200.0
                )
                with sqlite3.connect(queue.path) as conn:
                    conn.execute(
                        "UPDATE distillation_outbox SET status=?, skip_reason=?, processed_at=200.0 WHERE job_id=?",
                        (newer_status, newer_skip, new_job.job_id),
                    )

        # Hosted 60 dead letters: 44 timeout -> skipped anyOf, 8 timeout -> skipped disabled,
        # 6 lease_expired -> done, 1 lease_expired -> skipped irrelevant, 1 timeout newest.
        add_superseded_pair("timeout-anyof", 44, timeout_reason, "skipped", anyof_reason)
        add_superseded_pair("timeout-disabled", 8, timeout_reason, "skipped", "l2_extraction_disabled")
        add_superseded_pair("lease-done", 6, lease_reason, "done", None)
        add_superseded_pair("lease-irrel", 1, lease_reason, "skipped", "l2_irrelevant: no_finance_signal")
        newest_only = queue.enqueue_source_record(
            _normalized_source("timeout-newest-only", title="v1", tenant_id="default"), enqueued_at=300.0
        )
        _force_dead_letter(queue, newest_only, reason=timeout_reason)

        assert queue.dead_letter_count() == 60
        resolved = queue.resolve_superseded_dead_letters(
            requested_by="strategy-distillation-controller", limit=100, tenant_id="default"
        )
        assert len(resolved) == 59
        assert queue.dead_letter_count() == 1
        assert [row["job_id"] for row in queue.list_dead_letters(include_payload=False)] == [newest_only.job_id]
        assert queue.metrics()["dead_letter"] == 1

        all_dead_letters = queue.list_dead_letters(include_payload=False, include_resolved=True)
        assert len(all_dead_letters) == 60
        resolved_rows = [row for row in all_dead_letters if row["resolved_at"] is not None]
        assert len(resolved_rows) == 59
        assert all(row["last_redrive_actor"] == "strategy-distillation-controller" for row in resolved_rows)
        assert all(str(row["last_redrive_note"]).startswith("superseded by newer version ") for row in resolved_rows)

    def test_redrive_lease_expired_dead_letters_resolves_superseded_version(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        old_job = queue.enqueue_source_record(
            _normalized_source("src-lease", title="v1", tenant_id="default"), enqueued_at=100.0
        )
        _force_dead_letter(queue, old_job, reason="lease_expired_repeatedly: 5 lease expiries")
        new_job = queue.enqueue_source_record(
            _normalized_source("src-lease", title="v2", tenant_id="default"), enqueued_at=200.0
        )
        _force_status(queue, new_job, "done")

        redriven = queue.redrive_lease_expired_dead_letters(
            requested_by="strategy-distillation-controller", tenant_id="default"
        )
        assert redriven == []
        assert queue.dead_letter_count() == 0
        assert queue.metrics()["dead_letter"] == 0
        row = queue.list_dead_letters(include_payload=False, include_resolved=True)[0]
        assert row["resolved_at"] is not None
        assert row["last_redrive_actor"] == "strategy-distillation-controller"
        assert row["last_redrive_note"] == f"superseded by newer version {new_job.job_id} (done)"

    def test_claim_due_orders_fresh_records_before_defect_reattempts(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        anyof_reason = (
            'hypothesis_extraction_failed: invalid_schema: '
            '{"error_code":"OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",'
            '"message":"unsupported schema keyword(s) [\'anyOf\']"}'
        )
        defect_job = queue.enqueue_source_record(
            _normalized_source("src-defect-old", tenant_id="default"), enqueued_at=100.0
        )
        with sqlite3.connect(queue.path) as conn:
            conn.execute(
                "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=100.0 WHERE job_id=?",
                (anyof_reason, defect_job.job_id),
            )
        reopened = queue.reattempt_fixed_defect_records(
            requested_by="ctl", tenant_id="default", now=200.0
        )
        assert reopened == [defect_job.job_id]
        fresh_job = queue.enqueue_source_record(
            _normalized_source("src-fresh-new", tenant_id="default"), enqueued_at=300.0
        )
        claimed = queue.claim_due(worker_id="w", lease_seconds=30.0, now=400.0, limit=1, tenant_id="default")
        assert [j.source_id for j in claimed] == ["src-fresh-new"]
        assert fresh_job.job_id == claimed[0].job_id

    def test_reattempt_fixed_defect_records_reopens_ritual_defect_once_and_keeps_genuine_abstentions_closed(
        self, tmp_path: Path
    ) -> None:
        from services.source_ingestion.hypothesis_card import (
            RESERVED,
            ExtractionLedger,
            fixed_defect_for_skip_reason,
        )

        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        ledger = ExtractionLedger(tmp_path / "ledger.sqlite3", daily_cap=400)
        ritual_no_hyp_reason = (
            "no_hypothesis: Workspace setup is still open — I\u2019d go by Finch, "
            "a calm, direct AI assistant \U0001f426. What should we call each other?"
        )
        ritual_failed_reason = (
            "hypothesis_extraction_failed: openclaw_workspace_first_run_ritual: "
            "First-time setup is pending, so I haven't extracted the document yet. "
            "You can call me Finch; what should I call you?"
        )
        genuine_reason = (
            "no_hypothesis: The article describes cybersecurity requirements "
            "but does not link them to a testable market outcome."
        )
        genuine_first_run_reason = (
            "no_hypothesis: The paper reports the experiment's first run without a testable market hypothesis."
        )
        assert fixed_defect_for_skip_reason(ritual_no_hyp_reason) is not None
        assert fixed_defect_for_skip_reason(ritual_no_hyp_reason).code == "openclaw_workspace_first_run_ritual"
        assert fixed_defect_for_skip_reason(ritual_failed_reason) is not None
        assert fixed_defect_for_skip_reason(ritual_failed_reason).code == "openclaw_workspace_first_run_ritual"
        assert fixed_defect_for_skip_reason(genuine_reason) is None
        assert fixed_defect_for_skip_reason(genuine_first_run_reason) is None

        ritual_no_hyp_job = queue.enqueue_source_record(
            _normalized_source("src-ritual-no-hyp", tenant_id="default"), enqueued_at=100.0
        )
        ritual_failed_job = queue.enqueue_source_record(
            _normalized_source("src-ritual-failed", tenant_id="default"), enqueued_at=105.0
        )
        genuine_job = queue.enqueue_source_record(
            _normalized_source("src-genuine-closed", tenant_id="default"), enqueued_at=110.0
        )
        genuine_first_run_job = queue.enqueue_source_record(
            _normalized_source("src-genuine-first-run", tenant_id="default"), enqueued_at=115.0
        )
        # Seed historical ledger outcome = no_hypothesis after 1 attempt, and confirm can_attempt == RESERVED.
        assert ledger.reserve_attempt("src-ritual-no-hyp", ritual_no_hyp_job.source_digest) == RESERVED
        ledger.record("src-ritual-no-hyp", "no_hypothesis", ritual_no_hyp_reason.removeprefix("no_hypothesis: "))
        assert ledger.can_attempt("src-ritual-no-hyp", ritual_no_hyp_job.source_digest) == RESERVED

        with sqlite3.connect(queue.path) as conn:
            idx_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='distillation_outbox_defect_reattempt_idx'"
            ).fetchone()[0]
            assert "no_hypothesis:%" in idx_sql
            assert "hypothesis_compiler_failed:%" in idx_sql
            for job, reason, ts in (
                (ritual_no_hyp_job, ritual_no_hyp_reason, 100.0),
                (ritual_failed_job, ritual_failed_reason, 105.0),
                (genuine_job, genuine_reason, 110.0),
                (genuine_first_run_job, genuine_first_run_reason, 115.0),
            ):
                conn.execute(
                    "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=? WHERE job_id=?",
                    (reason, ts, job.job_id),
                )

        reopened = queue.reattempt_fixed_defect_records(
            requested_by="ctl", tenant_id="default", now=200.0, ledger=ledger
        )
        assert reopened == [ritual_no_hyp_job.job_id, ritual_failed_job.job_id]
        assert queue.get("src-ritual-no-hyp").status == DistillationJobStatus.PENDING
        assert queue.get("src-ritual-failed").status == DistillationJobStatus.PENDING
        assert queue.get("src-genuine-closed").status == DistillationJobStatus.SKIPPED
        assert queue.get("src-genuine-closed").skip_reason == genuine_reason
        assert queue.get("src-genuine-first-run").status == DistillationJobStatus.SKIPPED
        assert queue.get("src-genuine-first-run").skip_reason == genuine_first_run_reason

        # Even if closed again with ritual text, defect_reattempted=1 prevents a second re-open.
        with sqlite3.connect(queue.path) as conn:
            conn.execute(
                "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=250.0 WHERE job_id=?",
                (ritual_no_hyp_reason, ritual_no_hyp_job.job_id),
            )
            conn.execute(
                "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=250.0 WHERE job_id=?",
                (ritual_failed_reason, ritual_failed_job.job_id),
            )
        assert queue.reattempt_fixed_defect_records(
            requested_by="ctl", tenant_id="default", now=300.0, ledger=ledger
        ) == []

    def test_proposer_failed_dead_letter_and_skipped_row_redriven_at_most_once(
        self, tmp_path: Path
    ) -> None:
        queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
        proposer_reason = (
            "hypothesis_compiler_failed: proposer_failed:SemanticExtractionClientError"
        )
        dl_job = queue.enqueue_source_record(
            _normalized_source("src-proposer-dl", tenant_id="default"), enqueued_at=100.0
        )
        _force_dead_letter(queue, dl_job, reason=proposer_reason)

        skipped_job = queue.enqueue_source_record(
            _normalized_source("src-proposer-skip", tenant_id="default"), enqueued_at=110.0
        )
        with sqlite3.connect(queue.path) as conn:
            conn.execute(
                "UPDATE distillation_outbox SET status='skipped', skip_reason=?, processed_at=110.0 WHERE job_id=?",
                (proposer_reason, skipped_job.job_id),
            )

        out = queue.redrive_extraction_unavailable_dead_letters(
            requested_by="ctl", tenant_id="default", now=200.0
        )
        assert out == {"redriven": [dl_job.job_id], "superseded": []}
        assert queue.dead_letter_count() == 0

        reopened = queue.reattempt_fixed_defect_records(
            requested_by="ctl", tenant_id="default", now=200.0
        )
        assert reopened == [skipped_job.job_id]

        # If the redriven dead letter is claimed and fails with proposer_failed again,
        # mark_retry_or_dead_letter returns it directly to dead_letter and it is not redriven a second time.
        claimed = queue.claim_due(
            worker_id="w", lease_seconds=30.0, now=200.0, job_ids=[dl_job.job_id]
        )[0]
        started = queue.begin_job(claimed, lease_seconds=30.0, now=200.0)
        status = queue.mark_retry_or_dead_letter(
            started, error=proposer_reason, base_delay_seconds=5.0, now=201.0
        )
        assert status == DistillationJobStatus.DEAD_LETTER
        assert queue.dead_letter_count() == 1
        assert queue.redrive_extraction_unavailable_dead_letters(
            requested_by="ctl", tenant_id="default", now=300.0
        ) == {"redriven": [], "superseded": []}
        assert queue.reattempt_fixed_defect_records(
            requested_by="ctl", tenant_id="default", now=300.0
        ) == []





# ---------------------------------------------------------------------------
# DISTILLATION-SAME-ARTICLE-REPAID-PER-REFETCH-20261127: a newer version of a
# source supersedes its older waiting versions; only the newest is eligible.
# ---------------------------------------------------------------------------

def _version(n: int, source_id: str = "src-refetch") -> SourceRecord:
    return _normalized_source(source_id, content_sha256=f"sha256:{n:064x}")


def _superseded_reason(job) -> str:
    return f"superseded_by_newer_version: {job.job_id}"


class TestNewerVersionSupersedesOlder:
    def test_older_pending_and_retry_wait_versions_closed_in_admission_order(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "q.sqlite")
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=200.0)
        assert queue.get(v1.source_id, v1.source_digest).skip_reason == _superseded_reason(v2)
        _force_status(queue, v2, "retry_wait")
        v3 = queue.enqueue_source_record(_version(3), enqueued_at=300.0)
        assert queue.get(v2.source_id, v2.source_digest).status == "skipped"
        assert queue.get(v2.source_id, v2.source_digest).skip_reason == _superseded_reason(v3)
        # Re-admitting an existing older version does not supersede the newer one.
        again = queue.enqueue_source_record(_version(2), enqueued_at=400.0)
        assert again.job_id == v2.job_id
        assert queue.get(v3.source_id, v3.source_digest).status == "pending"
        # Another source is untouched.
        other = queue.enqueue_source_record(_version(1, "src-other"), enqueued_at=150.0)
        assert queue.get(other.source_id).status == "pending"
        waiting = [j for j in queue.list_all() if j.status in ("pending", "retry_wait")]
        assert sorted(j.job_id for j in waiting) == sorted([v3.job_id, other.job_id])

    def test_concurrent_lease_on_older_version_is_closed_at_start_without_a_call(self, tmp_path: Path) -> None:
        from services.source_ingestion.distillation_worker import DistillationSupersededError

        queue = DistillationJobQueue(tmp_path / "q.sqlite")
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        (claimed,) = queue.claim_due(worker_id="w1", lease_seconds=60, now=110.0, job_ids=[v1.job_id])
        # The newer version arrives while another worker holds the older one.
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=120.0)
        assert queue.get(v1.source_id, v1.source_digest).status == "leased"
        with pytest.raises(DistillationSupersededError):
            queue.begin_job(claimed, lease_seconds=60, now=125.0)
        closed = queue.get(v1.source_id, v1.source_digest)
        assert closed.status == "skipped" and closed.skip_reason == _superseded_reason(v2)
        assert closed.attempts == 0
        with sqlite3.connect(queue.path) as conn:
            inbox = conn.execute(
                "SELECT status, lease_token FROM distillation_inbox WHERE job_id=?", (v1.job_id,)
            ).fetchone()
        assert inbox == ("skipped", None)
        (next_job,) = queue.claim_due(worker_id="w2", lease_seconds=60, now=130.0)
        assert next_job.job_id == v2.job_id

    def test_started_older_version_finishes_and_newer_stays_eligible(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "q.sqlite")
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        (claimed,) = queue.claim_due(worker_id="w1", lease_seconds=60, now=110.0, job_ids=[v1.job_id])
        started = queue.begin_job(claimed, lease_seconds=60, now=111.0)
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=120.0)
        queue.mark_skipped(started.job_id, reason="no_hypothesis: x", processed_at=130.0,
                           claim_token=started.lease_token)
        assert queue.get(v1.source_id, v1.source_digest).skip_reason == "no_hypothesis: x"
        assert queue.get(v2.source_id, v2.source_digest).status == "pending"

    def test_claim_skips_older_versions_left_from_before_the_switch(self, tmp_path: Path) -> None:
        worker, queue, _ = _make_worker(tmp_path)
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=200.0)
        # Backlog admitted before this change: both versions still pending.
        with sqlite3.connect(queue.path) as conn:
            conn.execute(
                "UPDATE distillation_outbox SET status='pending', skip_reason=NULL, processed_at=NULL WHERE job_id=?",
                (v1.job_id,),
            )
            conn.execute("UPDATE distillation_inbox SET status='pending' WHERE job_id=?", (v1.job_id,))
        result = worker.run_pending()
        assert result.superseded_versions == 1
        assert result.to_dict()["superseded_versions"] == 1
        assert result.processed == 1
        assert queue.get(v1.source_id, v1.source_digest).skip_reason == _superseded_reason(v2)
        assert queue.get(v2.source_id, v2.source_digest).status == "done"


class TestCommittedReplayIsNotSuperseded:
    """A retry_wait row whose seed is committed (Registry replay pending) is lineage, not a paid call."""

    def test_registry_failed_retry_keeps_committed_seed_and_survives_newer_version(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "q.sqlite")
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        (claimed,) = queue.claim_due(worker_id="w1", lease_seconds=60, now=110.0, job_ids=[v1.job_id])
        started = queue.begin_job(claimed, lease_seconds=60, now=111.0)
        status = queue.mark_retry_or_dead_letter(
            started, error="registry_sync_failed: RuntimeError: outage",
            base_delay_seconds=0, now=112.0, committed_seed_id="seed-committed-1",
        )
        assert status.value == "retry_wait"
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=200.0)
        old = queue.get(v1.source_id, v1.source_digest)
        assert old.status == "retry_wait" and old.seed_id == "seed-committed-1"
        # The replay is still claimable and begins without being superseded.
        claimed_ids = {j.job_id for j in queue.claim_due(worker_id="w2", lease_seconds=60, now=210.0)}
        assert claimed_ids == {v1.job_id, v2.job_id}

    def test_retry_without_committed_seed_is_still_superseded(self, tmp_path: Path) -> None:
        queue = DistillationJobQueue(tmp_path / "q.sqlite")
        v1 = queue.enqueue_source_record(_version(1), enqueued_at=100.0)
        (claimed,) = queue.claim_due(worker_id="w1", lease_seconds=60, now=110.0, job_ids=[v1.job_id])
        started = queue.begin_job(claimed, lease_seconds=60, now=111.0)
        queue.mark_retry_or_dead_letter(started, error="l2 timeout", base_delay_seconds=0, now=112.0)
        v2 = queue.enqueue_source_record(_version(2), enqueued_at=200.0)
        old = queue.get(v1.source_id, v1.source_digest)
        assert old.status == "skipped" and old.skip_reason == _superseded_reason(v2)


# L2-COMPILER-PROPOSAL-CONTRACT-STATED-20261130

def _closed_compile_job(queue, ledger, sid, reason, *, card=True, enqueued_at=100):
    from services.source_ingestion.tests.test_hypothesis_extraction import _card, _source

    job = queue.enqueue_source_record(_source(sid), enqueued_at=enqueued_at)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?,processed_at=? WHERE job_id=?",
                  (reason, enqueued_at, job.job_id))
    if card:
        ledger.put_card(sid, job.source_digest, _card(sid=sid, testability="testable"))
    return job


def test_compile_shape_reattempt_migrates_index_selects_once_and_excludes_content(tmp_path):
    from services.source_ingestion.hypothesis_card import (
        COMPILER_CONTRACT_DEFECT, COMPILER_CONTRACT_SHAPE_PREFIXES, ExtractionLedger,
        fixed_defect_for_skip_reason,
    )

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    jobs = [_closed_compile_job(queue, ledger, f"defect-{i}", reason)
            for i, reason in enumerate(COMPILER_CONTRACT_SHAPE_PREFIXES)]
    excluded = [
        "hypothesis_not_expressible: event-driven trigger unavailable",
        "hypothesis_not_expressible: invalid_pairing:hold_in_pool_default_requires_long",
        "hypothesis_not_expressible: narrative mentions invalid_pairing:'inputs'",
        "hypothesis_needs_data: invalid_pairing:'inputs'",
        "hypothesis_needs_data: tw_unknown",
    ]
    for i, reason in enumerate(excluded):
        assert fixed_defect_for_skip_reason(reason) is None
        _closed_compile_job(queue, ledger, f"exclude-{i}", reason)
    missing = _closed_compile_job(queue, ledger, "missing-card", COMPILER_CONTRACT_SHAPE_PREFIXES[0], card=False)
    # One of these cards was already re-extracted for an earlier citation fix.
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET defect_reattempted=1,priority_reason=? WHERE job_id=?",
                  ("fixed_defect_reattempt:citation_verbatim_offsets_untrusted:ctl", jobs[0].job_id))
    # An existing old partial index must actually be replaced at startup.
    with sqlite3.connect(queue.path) as c:
        c.execute("DROP INDEX distillation_outbox_defect_reattempt_idx")
        c.execute("""CREATE INDEX distillation_outbox_defect_reattempt_idx ON distillation_outbox(enqueued_at)
                     WHERE status='skipped' AND defect_reattempted=0 AND
                     (skip_reason LIKE 'hypothesis_extraction_failed:%' OR skip_reason LIKE 'no_hypothesis:%'
                      OR skip_reason LIKE 'hypothesis_compiler_failed:%' OR skip_reason LIKE 'hypothesis_rejected:%')""")
    queue = DistillationJobQueue(queue.path)
    with queue._connect() as c:
        index = c.execute("SELECT sql FROM sqlite_master WHERE name='distillation_outbox_defect_reattempt_idx'").fetchone()[0]
        assert "hypothesis_not_expressible:%" in index
        assert "defect_reattempted" not in index
    assert "citation_verbatim_offsets_untrusted" in queue.get(jobs[0].source_id).defect_reattempts
    reopened = queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, limit=2, now=200)
    assert set(reopened) <= {j.job_id for j in jobs} and len(reopened) == 2
    remaining = queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200)
    assert set(reopened + remaining) == {j.job_id for j in jobs}
    for job in jobs:
        row = queue.get(job.source_id)
        assert row.defect_reattempted
        assert next(reversed(row.defect_reattempts)) == COMPILER_CONTRACT_DEFECT
        assert fixed_defect_for_skip_reason(COMPILER_CONTRACT_SHAPE_PREFIXES[0]).fix == (
            "L2-COMPILER-PROPOSAL-CONTRACT-STATED-20261130")
    for job in jobs:
        queue.reset_to_pending(job.source_id)
        assert COMPILER_CONTRACT_DEFECT in queue.get(job.source_id).defect_reattempts
    # Even replaying the old terminal reason after a crash cannot select this
    # fix twice. Retain the per-fix marker when manual reset/claim scoring run.
    with sqlite3.connect(queue.path) as c:
        for job in jobs:
            c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                      (COMPILER_CONTRACT_SHAPE_PREFIXES[0], job.job_id))
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == []
    assert queue.get(missing.source_id).status == "skipped"
    for i in range(len(excluded)):
        assert queue.get(f"exclude-{i}").status == "skipped"
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == []


def test_compile_shape_reattempt_respects_cap_and_source_limits(tmp_path, monkeypatch):
    from services.source_ingestion import hypothesis_card as hc

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    for sid in ("daily", "total", "eligible"):
        _closed_compile_job(queue, ledger, sid, hc.COMPILER_CONTRACT_SHAPE_PREFIXES[0])
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-29")
    for _ in range(3):
        assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3):
        assert ledger.reserve_attempt("daily", step="compile") == hc.RESERVED
        assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    # One remaining daily call; all other reservations are unrelated sources.
    for i in range(393):
        assert ledger.reserve_attempt(f"unrelated-{i}", step="compile") == hc.RESERVED
    assert ledger.remaining_daily_calls() == 1
    reopened = queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200)
    assert reopened == [queue.get("eligible").job_id]
    assert queue.get("daily").status == queue.get("total").status == "skipped"
    assert ledger.reserve_attempt("last", step="compile") == hc.RESERVED
    _closed_compile_job(queue, ledger, "cap", hc.COMPILER_CONTRACT_SHAPE_PREFIXES[0])
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == []
    assert queue.get("cap").status == "skipped"


@pytest.mark.parametrize("refuse", [False, True])
def test_compile_shape_reuses_ledger_card_retires_cache_and_makes_one_compile_call(tmp_path, refuse):
    from services.source_ingestion.hypothesis_card import ExtractionLedger, HypothesisExtractor, COMPILER_CONTRACT_SHAPE_PREFIXES
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler, card_key, NOT_EXPRESSIBLE
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    seeds = StrategySpecSeedStore(tmp_path / "s.jsonl")
    job = _closed_compile_job(queue, ledger, "compile-only", COMPILER_CONTRACT_SHAPE_PREFIXES[0])
    card = ledger.get_card(job.source_id, job.source_digest)
    store = CompilerStore()
    store.record_outcome(card_key(card), NOT_EXPRESSIBLE, COMPILER_CONTRACT_SHAPE_PREFIXES[0].split(": ", 1)[1])
    calls = []

    def card_transport(_):
        pytest.fail("compiler-only reattempt must never call the card model")

    def propose(*_):
        calls.append(1)
        return {"outcome": "not_expressible", "reason": "event-driven"} if refuse else _proposal()

    worker = DistillationWorker(queue, seeds,
        hypothesis_extractor=HypothesisExtractor(SemanticExtractionClient(transport_fn=card_transport), ledger),
        hypothesis_compiler=HypothesisCompiler(propose, store, ledger))
    result = worker.run_pending()
    assert result.defect_reattempted == 1 and len(calls) == ledger.calls_today() == 1
    assert len(seeds.list_all()) == (0 if refuse else 1)
    assert ledger.get_card(job.source_id, job.source_digest) == card
    assert store.get_outcome(card_key(card))["status"] == (NOT_EXPRESSIBLE if refuse else "compiled")
    assert worker.run_pending().processed == 0 and len(calls) == 1
    assert next(reversed(queue.get(job.source_id).defect_reattempts)) == "compiler_contract_shape"
    if not refuse:
        assert "rule_fingerprint" in json.dumps(seeds.list_all()[0].to_dict())


HISTORICAL_ANYOF_REASON = (
    "hypothesis_extraction_failed: invalid_schema: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH: "
    "unsupported schema keyword(s) ['anyOf']"
)
LIVE_ANYOF_REASON = (
    "hypothesis_extraction_failed: invalid_schema: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH: "
    "tool call argument 'hypothesis_card' matches none of the 2 declared anyOf branches"
)
CITATION_DEFECT_REASON = (
    "hypothesis_rejected: citation_unverifiable: quote is not an exact substring of the stored text; "
    "normalized_match=true; exact_text=historical excerpt"
)


def test_anyof_fixed_defect_matches_only_historical_adapter_refusal():
    from services.source_ingestion.hypothesis_card import fixed_defect_for_skip_reason

    assert fixed_defect_for_skip_reason(HISTORICAL_ANYOF_REASON).code == "adapter_anyof_schema_mismatch"
    assert fixed_defect_for_skip_reason(LIVE_ANYOF_REASON) is None


@pytest.mark.parametrize("dead_letter", [False, True])
def test_each_fix_can_reopen_once_across_priority_writes_and_restart(tmp_path, dead_letter):
    from services.source_ingestion.hypothesis_card import ExtractionLedger
    from services.source_ingestion.distillation_worker import DEFERRAL_BUDGET_EXHAUSTED

    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    ledger = ExtractionLedger(tmp_path / "ledger.sqlite", daily_cap=400)
    job = queue.enqueue_source_record(_normalized_source("two-fixes"), enqueued_at=100)

    def close(reason):
        if dead_letter:
            with sqlite3.connect(queue.path) as c:
                exists = c.execute("SELECT 1 FROM distillation_dead_letters WHERE job_id=?", (job.job_id,)).fetchone()
                if exists:
                    c.execute("UPDATE distillation_outbox SET status='dead_letter',last_error=? WHERE job_id=?", (reason, job.job_id))
                    c.execute("UPDATE distillation_dead_letters SET reason=?,resolved_at=NULL WHERE job_id=?", (reason, job.job_id))
            if not exists:
                _force_dead_letter(queue, queue.get(job.source_id), reason=reason)
        else:
            with sqlite3.connect(queue.path) as c:
                c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                          (reason, job.job_id))

    def reopen(now):
        kwargs = dict(requested_by="ctl", ledger=ledger, now=now)
        if dead_letter:
            return queue.redrive_extraction_unavailable_dead_letters(**kwargs)["redriven"]
        return queue.reattempt_fixed_defect_records(**kwargs)

    for i, reason in enumerate((HISTORICAL_ANYOF_REASON, CITATION_DEFECT_REASON)):
        close(reason)
        assert reopen(200 + i) == [job.job_id]
        claimed = queue.claim_due(worker_id="w", lease_seconds=30, now=200 + i)[0]
        queue.defer_budget(claimed, now=200 + i, reason=DEFERRAL_BUDGET_EXHAUSTED)
        queue.reset_to_pending(job.source_id)
        queue = DistillationJobQueue(queue.path)
        close(reason)
        assert reopen(250 + i) == []
    saved = queue.get(job.source_id)
    assert saved.defect_reattempts == {"adapter_anyof_schema_mismatch": 200, "citation_verbatim_offsets_untrusted": 201}
    assert DistillationJob.from_dict(saved.to_dict()).defect_reattempts == saved.defect_reattempts
    # Old reasons and the live schema violation cannot spend another retry.
    for reason in (HISTORICAL_ANYOF_REASON, LIVE_ANYOF_REASON):
        close(reason)
        assert reopen(300) == []


@pytest.mark.parametrize("dead_letter", [False, True])
def test_legacy_29_citation_rows_with_demand_priority_reopen_once(tmp_path, dead_letter):
    from services.source_ingestion.hypothesis_card import ExtractionLedger

    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    ledger = ExtractionLedger(tmp_path / "ledger.sqlite")
    jobs = [queue.enqueue_source_record(_normalized_source(f"legacy-{i}"), enqueued_at=100+i) for i in range(29)]
    for job in jobs:
        if dead_letter:
            _force_dead_letter(queue, job, reason=CITATION_DEFECT_REASON)
    with sqlite3.connect(queue.path) as c:
        c.execute("""UPDATE distillation_outbox SET status=?,skip_reason=?,defect_reattempted=1,
                     priority_reason='research_demand:rd-live'""",
                  ("dead_letter" if dead_letter else "skipped", CITATION_DEFECT_REASON))
    kwargs = dict(requested_by="ctl", ledger=ledger, now=200, limit=100)
    if dead_letter:
        reopen = lambda: queue.redrive_extraction_unavailable_dead_letters(**kwargs)["redriven"]
    else:
        reopen = lambda: queue.reattempt_fixed_defect_records(**kwargs)
    assert set(reopen()) == {j.job_id for j in jobs}
    for job in jobs:
        assert queue.get(job.source_id).defect_reattempts == {"citation_verbatim_offsets_untrusted": 200}
        if dead_letter:
            with sqlite3.connect(queue.path) as c:
                c.execute("UPDATE distillation_outbox SET status='dead_letter' WHERE job_id=?", (job.job_id,))
                c.execute("UPDATE distillation_dead_letters SET resolved_at=NULL WHERE job_id=?", (job.job_id,))
    if not dead_letter:
        with sqlite3.connect(queue.path) as c:
            c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?", (CITATION_DEFECT_REASON,))
    assert reopen() == []


@pytest.mark.parametrize("dead_letter", [False, True])
def test_legacy_anyof_live_answer_is_never_reopened(tmp_path, dead_letter):
    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    job = queue.enqueue_source_record(_normalized_source("live-schema"), enqueued_at=100)
    if dead_letter:
        _force_dead_letter(queue, job, reason=LIVE_ANYOF_REASON)
    else:
        with sqlite3.connect(queue.path) as c:
            c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                      (LIVE_ANYOF_REASON, job.job_id))
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", now=200) == []
    assert queue.redrive_extraction_unavailable_dead_letters(requested_by="ctl", now=200)["redriven"] == []
    assert queue.get(job.source_id).defect_reattempts == {}


@pytest.mark.parametrize("dead_letter", [False, True])
def test_per_fix_reopening_keeps_daily_total_and_global_caps(tmp_path, monkeypatch, dead_letter):
    from services.source_ingestion import hypothesis_card as hc

    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "ledger.sqlite", daily_cap=400)
    jobs = [queue.enqueue_source_record(_normalized_source(sid), enqueued_at=100+i)
            for i, sid in enumerate(("daily", "total", "eligible"))]
    for job in jobs:
        if dead_letter:
            _force_dead_letter(queue, job, reason=CITATION_DEFECT_REASON)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status=?,skip_reason=?,defect_reattempted=1",
                  ("dead_letter" if dead_letter else "skipped", CITATION_DEFECT_REASON))
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-29")
    for _ in range(3):
        assert ledger.reserve_attempt("total") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3):
        assert ledger.reserve_attempt("daily") == hc.RESERVED
        assert ledger.reserve_attempt("total") == hc.RESERVED
    for i in range(393):
        assert ledger.reserve_attempt(f"other-{i}") == hc.RESERVED
    kwargs = dict(requested_by="ctl", ledger=ledger, now=200)
    reopen = (lambda: queue.redrive_extraction_unavailable_dead_letters(**kwargs)["redriven"]) if dead_letter else (
        lambda: queue.reattempt_fixed_defect_records(**kwargs))
    assert reopen() == [jobs[2].job_id]
    assert queue.get("daily").defect_reattempts == queue.get("total").defect_reattempts == {}
    assert ledger.reserve_attempt("last") == hc.RESERVED
    assert reopen() == []


def test_answer_shape_history_preserves_later_fix_and_version_scope(tmp_path):
    from services.source_ingestion.hypothesis_card import MODEL_ANSWER_SHAPE_RETRY, ExtractionLedger
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    src = _normalized_source("shape-fix")
    job = queue.enqueue_source_record(src, enqueued_at=100)
    def close(reason):
        with sqlite3.connect(queue.path) as c:
            c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                      (reason, job.job_id))
    close(LIVE_ANYOF_REASON)
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", ledger=ledger, now=200) == [job.job_id]
    claimed = queue.claim_due(worker_id="w", lease_seconds=30, now=200)[0]
    queue.defer_budget(claimed, now=200, reason="budget_exhausted")
    queue.reset_to_pending(job.source_id)
    queue = DistillationJobQueue(queue.path)
    close(CITATION_DEFECT_REASON)
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=201) == [job.job_id]
    assert queue.get(src.source_id).defect_reattempts == {
        MODEL_ANSWER_SHAPE_RETRY: 200, "citation_verbatim_offsets_untrusted": 201}
    close(LIVE_ANYOF_REASON)
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", ledger=ledger, now=202) == []
    # A newer source version has its own one-retry allowance; the old row stays closed.
    newer = queue.enqueue_source_record(dataclasses.replace(src, title="new version"), enqueued_at=300)
    assert newer.job_id != job.job_id
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                  (LIVE_ANYOF_REASON, newer.job_id))
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", ledger=ledger, now=301) == [newer.job_id]


@pytest.mark.parametrize("reason", [
    "hypothesis_extraction_failed: refusal: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",
    "hypothesis_extraction_failed: budget_breach: OPENCLAW_TOOL_ARGS_INVALID_JSON",
    "l2_admission_denied: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",
    "no_hypothesis: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",
    "hypothesis_extraction_failed: invalid_schema: SOME_OTHER_CODE: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH",
    HISTORICAL_ANYOF_REASON,
    "hypothesis_extraction_failed: invalid_schema: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH_EXTRA",
])
def test_answer_shape_never_retries_other_outcomes(tmp_path, reason):
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    job = queue.enqueue_source_record(_normalized_source("not-shape"), enqueued_at=100)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?", (reason,))
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", now=200) == []
    assert queue.get(job.source_id).defect_reattempts == {}


def test_answer_shape_keeps_daily_total_global_caps_and_latest_unpruned_scope(tmp_path, monkeypatch):
    from services.source_ingestion import hypothesis_card as hc
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    jobs = {sid: queue.enqueue_source_record(_normalized_source(sid), enqueued_at=100+i)
            for i, sid in enumerate(("daily", "total", "eligible", "old", "pruned"))}
    queue.enqueue_source_record(dataclasses.replace(_normalized_source("old"), title="newer"), enqueued_at=150)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE enqueued_at < 150", (LIVE_ANYOF_REASON,))
        c.execute("UPDATE distillation_outbox SET pruned_at=101 WHERE source_id='pruned'")
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-29")
    for _ in range(3):
        assert ledger.reserve_attempt("total") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3):
        assert ledger.reserve_attempt("daily") == hc.RESERVED
        assert ledger.reserve_attempt("total") == hc.RESERVED
    for i in range(393):
        assert ledger.reserve_attempt(f"other-{i}") == hc.RESERVED
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", ledger=ledger, now=200) == [jobs["eligible"].job_id]
    for sid in ("daily", "total", "old", "pruned"):
        assert queue.get(sid, jobs[sid].source_digest).defect_reattempts == {}
    assert ledger.reserve_attempt("last") == hc.RESERVED
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", ledger=ledger, now=201) == []


def test_answer_shape_matches_json_error_code_and_fresh_claim_priority(tmp_path):
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    retry = queue.enqueue_source_record(_normalized_source("shape"), enqueued_at=100)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?", (
            'hypothesis_extraction_failed: invalid_schema: {"status":"error", "error_code":"OPENCLAW_TOOL_ARGS_INVALID_JSON", "message":"arbitrary"}',))
    assert queue.reattempt_model_answer_shape_records(requested_by="ctl", now=200) == [retry.job_id]
    fresh = queue.enqueue_source_record(_normalized_source("fresh-shape"), enqueued_at=201)
    assert [j.job_id for j in queue.claim_due(worker_id="w", now=202, limit=2)] == [fresh.job_id, retry.job_id]


# L2-COMPILER-NULL-ABSTENTION-EMPTY-NODES-MARKET-20261201
NULL_COMPILE_FAILURE = (
    "hypothesis_compiler_failed: proposer_failed:SemanticExtractionClientError: invalid_schema: "
    "OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH: tool call argument 'parameters' expected type 'object'"
)


@pytest.mark.parametrize("state", ["skipped", "deferred", "exhausted", "dead_letter"])
def test_null_compile_failure_reopens_once_only_with_retained_card_and_budget(tmp_path, state):
    from services.source_ingestion.hypothesis_card import (
        ExtractionLedger, COMPILER_NULL_EMPTY_MARKET_DEFECT, RESERVED, fixed_defect_for_skip_reason,
    )
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    job = _closed_compile_job(queue, ledger, "null-refusal", NULL_COMPILE_FAILURE)
    assert ledger.reserve_attempt(job.source_id, step="compile") == RESERVED
    ledger.note_call_failure(job.source_id, job.source_digest, "invalid_schema", NULL_COMPILE_FAILURE)
    if state == "deferred":
        with sqlite3.connect(queue.path) as c:
            c.execute("""UPDATE distillation_outbox SET status='retry_wait',deferred_since=100,
                      last_error='attempts_deferred',skip_reason='attempts_deferred: deferred' WHERE job_id=?""",
                      (job.job_id,))
    elif state == "exhausted":
        with sqlite3.connect(queue.path) as c:
            c.execute("UPDATE distillation_outbox SET skip_reason='l2_extraction_attempts_exhausted: 6 calls' WHERE job_id=?",
                      (job.job_id,))
    elif state == "dead_letter":
        _force_dead_letter(queue, queue.get(job.source_id), reason=NULL_COMPILE_FAILURE)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET priority_reason=? WHERE job_id=?",
                  ("fixed_defect_reattempt:compiler_contract_shape:ctl", job.job_id))
    assert fixed_defect_for_skip_reason(NULL_COMPILE_FAILURE).code == COMPILER_NULL_EMPTY_MARKET_DEFECT
    def reopen():
        if state == "dead_letter":
            return queue.redrive_extraction_unavailable_dead_letters(requested_by="ctl", ledger=ledger, now=200)["redriven"]
        return queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200)
    assert reopen() == [job.job_id]
    assert next(reversed(queue.get(job.source_id).defect_reattempts)) == COMPILER_NULL_EMPTY_MARKET_DEFECT
    assert ledger.record_attempts(job.source_id)["total"] == 1  # selection spends no call
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                  (NULL_COMPILE_FAILURE, job.job_id))
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=201) == []


def test_new_compile_fix_respects_cap_limits_and_excludes_content_needs_data_and_missing_card(tmp_path, monkeypatch):
    from services.source_ingestion import hypothesis_card as hc
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    reasons = [*hc.COMPILER_EMPTY_MARKET_PREFIXES, NULL_COMPILE_FAILURE]
    for i, reason in enumerate(reasons):
        _closed_compile_job(queue, ledger, f"eligible-{i}", reason)
    for sid in ("daily-limit", "total-limit"):
        _closed_compile_job(queue, ledger, sid, NULL_COMPILE_FAILURE)
    _closed_compile_job(queue, ledger, "missing-card", reasons[0], card=False)
    for i, reason in enumerate((
        "hypothesis_needs_data: " + reasons[0],
        "hypothesis_not_expressible: model_declared_not_expressible; reason=" + reasons[0],
        "hypothesis_not_expressible: event trigger missing",
        "hypothesis_extraction_failed: OPENCLAW_TOOL_ARGS_SCHEMA_MISMATCH: tool call argument 'parameters' expected type 'object'",
        "hypothesis_not_expressible: narrative mentions screen market must be TW",
    )):
        _closed_compile_job(queue, ledger, f"excluded-{i}", reason)
        assert hc.fixed_defect_for_skip_reason(reason) is None
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3): assert ledger.reserve_attempt("total-limit", step="compile") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-12-01")
    for _ in range(3):
        assert ledger.reserve_attempt("daily-limit", step="compile") == hc.RESERVED
        assert ledger.reserve_attempt("total-limit", step="compile") == hc.RESERVED
    for i in range(393): assert ledger.reserve_attempt(f"other-{i}", step="compile") == hc.RESERVED
    assert ledger.remaining_daily_calls() == 1
    reopened = queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200)
    assert reopened == [queue.get("eligible-0").job_id]
    assert ledger.reserve_attempt("final", step="compile") == hc.RESERVED
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == []
    assert queue.get("daily-limit").status == queue.get("total-limit").status == "skipped"
    assert queue.get("missing-card").status == "skipped"
    assert all(queue.get(f"excluded-{i}").status == "skipped" for i in range(5))


@pytest.mark.parametrize("reason", [
    "hypothesis_not_expressible: invalid_factor_rule:factor expression node must have keys {'op', 'args'}",
    "hypothesis_not_expressible: invalid_factor_rule:screen market must be TW",
    NULL_COMPILE_FAILURE,
])
def test_new_compile_fix_reuses_card_retires_only_old_cache_and_writes_matching_seed(tmp_path, reason):
    from services.source_ingestion.hypothesis_card import ExtractionLedger, HypothesisExtractor, COMPILER_NULL_EMPTY_MARKET_DEFECT
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler, card_key, NOT_EXPRESSIBLE
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    seeds = StrategySpecSeedStore(tmp_path / "s.jsonl")
    job = _closed_compile_job(queue, ledger, "compile-new-fix", reason)
    card = ledger.get_card(job.source_id, job.source_digest)
    store = CompilerStore()
    if reason.startswith("hypothesis_not_expressible:"):
        store.record_outcome(card_key(card), NOT_EXPRESSIBLE, reason.split(": ", 1)[1])
    calls = []
    def propose(*_):
        calls.append(1)
        return _proposal()
    def card_transport(_): pytest.fail("compiler-only retry must reuse the retained card")
    worker = DistillationWorker(queue, seeds,
        hypothesis_extractor=HypothesisExtractor(SemanticExtractionClient(transport_fn=card_transport), ledger),
        hypothesis_compiler=HypothesisCompiler(propose, store, ledger))
    result = worker.run_pending()
    assert result.defect_reattempted == 1 and len(calls) == ledger.calls_today() == 1
    assert len(seeds.list_all()) == 1
    draft = store.drafts()[0]
    seed = seeds.list_all()[0].to_dict()
    assert draft["fingerprint"] in json.dumps(seed)
    assert ledger.get_card(job.source_id, job.source_digest) == card
    assert store.get_outcome(card_key(card))["status"] == "compiled"
    assert next(reversed(queue.get(job.source_id).defect_reattempts)) == COMPILER_NULL_EMPTY_MARKET_DEFECT
    assert worker.run_pending().processed == 0 and len(calls) == 1


# L2-COMPILER-FIXED-NUMBERS-AS-POINT-RANGE-CONTROLS-20261201

def _fixed_number_reason(key="neg_one", legacy=False):
    machine = f"invalid_factor_rule:factor_rule_v1 numeric constant '{key}' must be a mutable control, not in immutable_parameters"
    return "hypothesis_not_expressible: " + (machine[:90] if legacy else machine) + "; dataset=tw_price_daily; reason=model text"


def test_fixed_numeric_selector_uses_machine_reason_not_model_context():
    from services.source_ingestion import hypothesis_card as hc
    for key in ("neg_one", "liquidity_window", "entry_threshold", "reclaim_threshold"):
        for legacy in (False, True):
            d = hc.fixed_defect_for_skip_reason(_fixed_number_reason(key, legacy))
            assert d.code == hc.COMPILER_FIXED_NUMBERS_DEFECT
            assert d.fix == "L2-COMPILER-FIXED-NUMBERS-AS-POINT-RANGE-CONTROLS-20261201"
    for reason in (
        "hypothesis_not_expressible: model_declared_not_expressible; dataset=; reason=" + _fixed_number_reason(),
        "hypothesis_needs_data: " + _fixed_number_reason(),
        "hypothesis_not_expressible: unknown_field; dataset=; reason=" + _fixed_number_reason(),
        _fixed_number_reason().replace("must be a mutable control, not in immutable_parameters", "must be declared in mutation_surface.controls"),
        _fixed_number_reason(legacy=True).replace("must be", "might be"),
    ):
        assert hc.fixed_defect_for_skip_reason(reason) is None


def test_fixed_numeric_reopen_once_preserves_other_fix_history_and_limits(tmp_path, monkeypatch):
    from services.source_ingestion import hypothesis_card as hc
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    jobs = [_closed_compile_job(queue, ledger, k, _fixed_number_reason(k, legacy=True))
            for k in ("eligible", "daily", "total", "missing-card")]
    # Existing card and compile attempts are shared with the new retry, never reset.
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3): assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-12-01")
    for _ in range(3):
        assert ledger.reserve_attempt("daily", step="compile") == hc.RESERVED
        assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    with sqlite3.connect(tmp_path / "l.sqlite") as c:
        c.execute("DELETE FROM cards WHERE source_id='missing-card'")
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET priority_reason=? WHERE job_id=?",
                  ('fixed_defect_reattempt:compiler_contract_shape:ctl', jobs[0].job_id))
    for i in range(393): assert ledger.reserve_attempt(f"other-{i}", step="compile") == hc.RESERVED
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == [jobs[0].job_id]
    assert list(queue.get("eligible").defect_reattempts) == ["compiler_contract_shape", hc.COMPILER_FIXED_NUMBERS_DEFECT]
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                  (_fixed_number_reason("eligible"), jobs[0].job_id))
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=201) == []
    assert all(queue.get(k).status == "skipped" for k in ("daily", "total", "missing-card"))
    assert ledger.reserve_attempt("last", step="compile") == hc.RESERVED
    _closed_compile_job(queue, ledger, "cap-blocked", _fixed_number_reason())
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=202) == []


def test_fixed_numeric_worker_reuses_card_retires_cache_and_compiles_seed_once(tmp_path):
    from services.source_ingestion.hypothesis_card import ExtractionLedger, HypothesisExtractor, COMPILER_FIXED_NUMBERS_DEFECT
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler, card_key, NOT_EXPRESSIBLE
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    seeds = StrategySpecSeedStore(tmp_path / "s.jsonl")
    reason = _fixed_number_reason("z", legacy=True)
    job = _closed_compile_job(queue, ledger, "fixed-number", reason)
    card = ledger.get_card(job.source_id, job.source_digest)
    store = CompilerStore()
    store.record_outcome(card_key(card), NOT_EXPRESSIBLE, reason.split(": ", 1)[1])
    calls = []
    def propose(*_):
        calls.append(1)
        p = _proposal()
        p["mutation_surface"]["controls"] = [c for c in p["mutation_surface"]["controls"] if c["parameter_key"] != "z"]
        p["mutation_surface"]["immutable_parameters"] = ["z"]
        return p
    def card_transport(_): pytest.fail("fixed number retry must reuse retained card")
    worker = DistillationWorker(queue, seeds,
        hypothesis_extractor=HypothesisExtractor(SemanticExtractionClient(transport_fn=card_transport), ledger),
        hypothesis_compiler=HypothesisCompiler(propose, store, ledger))
    result = worker.run_pending()
    assert result.defect_reattempted == 1 and len(calls) == ledger.calls_today() == 1
    assert ledger.get_card(job.source_id, job.source_digest) == card
    draft = store.drafts()[0]
    assert draft["artifact"]["converted_one_point_controls"] == 1
    assert draft["fingerprint"] in json.dumps(seeds.list_all()[0].to_dict())
    assert store.get_outcome(card_key(card))["status"] == "compiled"
    assert next(reversed(queue.get(job.source_id).defect_reattempts)) == COMPILER_FIXED_NUMBERS_DEFECT
    assert worker.run_pending().processed == 0 and len(calls) == 1


# L2-COMPILER-GOVERNED-INPUT-LAG-OWNED-20261201

def _governed_lag_reason(idx=0, dataset="tw_monthly_revenue", field="yoy", lag=0, minimum=10, unit="days", legacy=False):
    if unit == "minutes":
        machine = f"invalid_factor_rule:inputs[{idx}] ({dataset}.{field}) availability_lag_minutes={lag} is below governed minimum {minimum} minutes"
    else:
        machine = f"invalid_factor_rule:inputs[{idx}] ({dataset}.{field}) availability_lag_days={lag} is below governed minimum {minimum}"
    return "hypothesis_not_expressible: " + (machine[:90] if legacy else machine) + f"; dataset={dataset}; reason=model text"


def test_governed_lag_selector_matches_all_forms_and_excludes_non_lag():
    from services.source_ingestion import hypothesis_card as hc
    matching = (
        # Exact 90-char historical forms observed on hosted (gross_margin cuts right at availability_lag_days).
        _governed_lag_reason(0, "tw_quarterly_statements", "gross_margin", 0, 45, legacy=True),
        _governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10, legacy=True),
        _governed_lag_reason(2, "tw_monthly_revenue", "yoy", 0, 10, legacy=True),
        _governed_lag_reason(0, "tw_quarterly_statements", "operating_margin", 0, 45, legacy=True),
        _governed_lag_reason(0, "tw_macro_cbc", "m1b_yoy", 0, 25, legacy=True),
        # Bare stable prefix form.
        "hypothesis_not_expressible: invalid_factor_rule:inputs[1] (tw_monthly_revenue.yoy) availability_lag_days; dataset=tw_monthly_revenue; reason=ok",
        # Full day-unit and minute-unit forms (and 90-char truncated minute-unit form).
        _governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10, legacy=False),
        _governed_lag_reason(1, "tw_quarterly_statements", "gross_margin", 10, 45, legacy=False),
        _governed_lag_reason(0, "tw_price_1m", "close", 0, 5, unit="minutes", legacy=False),
        _governed_lag_reason(0, "tw_price_1m", "close", 0, 5, unit="minutes", legacy=True),
    )
    for reason in matching:
        d = hc.fixed_defect_for_skip_reason(reason)
        assert d is not None, reason
        assert d.code == hc.COMPILER_GOVERNED_INPUT_LAG_DEFECT
        assert d.fix == "L2-COMPILER-GOVERNED-INPUT-LAG-OWNED-20261201"
        assert d.code in hc.COMPILER_ONLY_DEFECTS

    excluded = (
        "hypothesis_not_expressible: model_declared_not_expressible; dataset=; reason=" + _governed_lag_reason(),
        "hypothesis_needs_data: " + _governed_lag_reason(),
        "hypothesis_not_expressible: unknown_field:tw_price_daily.foo; dataset=; reason=" + _governed_lag_reason(),
        "hypothesis_not_expressible: invalid_factor_rule:inputs[0] (tw_price_1m.close) is minute-unit; availability_lag_days must be 0; dataset=tw_price_1m; reason=ok",
        "hypothesis_not_expressible: invalid_factor_rule:inputs[0].availability_lag_days must be a non-negative integer; dataset=tw_monthly_revenue; reason=ok",
        "hypothesis_not_expressible: invalid_factor_rule:inputs[0].availability_lag_minutes must be a non-negative integer on a minute-unit feature; dataset=tw_monthly_revenue; reason=ok",
        "hypothesis_not_expressible: invalid_factor_rule:inputs[0] (tw_monthly_revenue.yoy) availability_lag_days=0 is wrong; dataset=tw_monthly_revenue; reason=ok",
    )
    for reason in excluded:
        assert hc.fixed_defect_for_skip_reason(reason) is None, reason


def test_governed_lag_reopen_once_preserves_history_and_respects_limits(tmp_path, monkeypatch):
    from services.source_ingestion import hypothesis_card as hc
    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "l.sqlite", daily_cap=400)
    jobs = [
        _closed_compile_job(queue, ledger, "eligible", _governed_lag_reason(0, "tw_quarterly_statements", "gross_margin", 0, 45, legacy=True)),
        _closed_compile_job(queue, ledger, "daily", _governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10, legacy=True)),
        _closed_compile_job(queue, ledger, "total", _governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10, legacy=False)),
        _closed_compile_job(queue, ledger, "missing-card", _governed_lag_reason(0, "tw_price_1m", "close", 0, 5, unit="minutes")),
        _closed_compile_job(queue, ledger, "declared", "hypothesis_not_expressible: model_declared_not_expressible; dataset=; reason=narrative"),
        _closed_compile_job(queue, ledger, "needs-data", "hypothesis_needs_data: missing_ds"),
    ]
    monkeypatch.setattr(hc, "_today", lambda: "2026-11-30")
    for _ in range(3):
        assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    monkeypatch.setattr(hc, "_today", lambda: "2026-12-01")
    for _ in range(3):
        assert ledger.reserve_attempt("daily", step="compile") == hc.RESERVED
        assert ledger.reserve_attempt("total", step="compile") == hc.RESERVED
    with sqlite3.connect(tmp_path / "l.sqlite") as c:
        c.execute("DELETE FROM cards WHERE source_id='missing-card'")
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET priority_reason=? WHERE job_id=?",
                  ("fixed_defect_reattempt:compiler_contract_shape:ctl", jobs[0].job_id))
    for i in range(393):
        assert ledger.reserve_attempt(f"other-{i}", step="compile") == hc.RESERVED
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200) == [jobs[0].job_id]
    assert list(queue.get("eligible").defect_reattempts) == [
        "compiler_contract_shape", hc.COMPILER_GOVERNED_INPUT_LAG_DEFECT,
    ]
    # Once closed again with the same reason, it must never reopen a second time for this defect.
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=? WHERE job_id=?",
                  (_governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10), jobs[0].job_id))
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=201) == []
    assert all(queue.get(k).status == "skipped" for k in ("daily", "total", "missing-card", "declared", "needs-data"))
    # Exhaust the 400-call daily cap: a fresh eligible row cannot reopen today.
    assert ledger.reserve_attempt("last", step="compile") == hc.RESERVED
    _closed_compile_job(queue, ledger, "cap-blocked", _governed_lag_reason())
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=202) == []


def test_governed_lag_worker_reuses_card_retires_cache_and_compiles_seed_once(tmp_path):
    from services.source_ingestion.hypothesis_card import (
        COMPILER_GOVERNED_INPUT_LAG_DEFECT, ExtractionLedger, HypothesisExtractor,
    )
    from services.source_ingestion.hypothesis_compiler import (
        CompilerStore, HypothesisCompiler, NOT_EXPRESSIBLE, card_key,
    )
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    seeds = StrategySpecSeedStore(tmp_path / "s.jsonl")
    reason = _governed_lag_reason(0, "tw_monthly_revenue", "yoy", 0, 10, legacy=True)
    job = _closed_compile_job(queue, ledger, "lag-reopen", reason)
    card = ledger.get_card(job.source_id, job.source_digest)
    store = CompilerStore()
    store.record_outcome(card_key(card), NOT_EXPRESSIBLE, reason.split(": ", 1)[1])
    calls = []

    def propose(*_):
        calls.append(1)
        p = _proposal(dataset="tw_monthly_revenue", field="yoy")
        p["strategy_logic"]["inputs"][0]["availability_lag_days"] = 0
        return p

    def card_transport(_):
        pytest.fail("governed lag retry must reuse retained card without a card call")

    worker = DistillationWorker(
        queue, seeds,
        hypothesis_extractor=HypothesisExtractor(SemanticExtractionClient(transport_fn=card_transport), ledger),
        hypothesis_compiler=HypothesisCompiler(propose, store, ledger),
    )
    result = worker.run_pending()
    assert result.defect_reattempted == 1 and len(calls) == ledger.calls_today() == 1
    assert ledger.get_card(job.source_id, job.source_digest) == card
    draft = store.drafts()[0]
    assert draft["artifact"]["raised_governed_input_lags"] == 1
    by_name = {i["name"]: i["availability_lag_days"] for i in draft["artifact"]["strategy_logic"]["inputs"]}
    assert by_name["x"] == 10
    assert draft["fingerprint"] in json.dumps(seeds.list_all()[0].to_dict())
    assert store.get_outcome(card_key(card))["status"] == "compiled"
    assert next(reversed(queue.get(job.source_id).defect_reattempts)) == COMPILER_GOVERNED_INPUT_LAG_DEFECT
    assert worker.run_pending().processed == 0 and len(calls) == 1


def test_run_pending_shared_deadline_bounds_extraction_and_avoids_defer_storm(tmp_path) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: after a 60s cold read, a 210s shared tick
    deadline allows one 90s extraction attempt, cleanly defers at most one job when remaining
    time cannot fit another 90s call, and leaves the other 98 jobs unclaimed (zero defer storm)."""
    from services.source_ingestion.hypothesis_card import ExtractionOutcome

    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    seeds = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
    for idx in range(100):
        queue.enqueue_source_record(
            _normalized_source(f"news-{idx:03d}", source_type="news", tenant_id="test"),
        )
    clock_state = {"now": 60.0}  # 60s already spent in cold source read
    calls: list[str] = []

    class _SlowTimeoutExtractor:
        call_deadline_seconds = 90.0

        class ledger:  # noqa: N801
            @staticmethod
            def summary() -> dict[str, Any]:
                return {}

        def extract(self, source, *, digest="", reuse_answers=True):
            calls.append(source.source_id)
            clock_state["now"] += 90.0
            return ExtractionOutcome("unavailable", detail="timeout: OPENCLAW_RESPONSES_TIMEOUT")

    worker = DistillationWorker(
        queue,
        seeds,
        hypothesis_extractor=_SlowTimeoutExtractor(),
    )
    result = worker.run_pending(
        limit=100,
        tenant_id="test",
        deadline=210.0,
        monotonic=lambda: clock_state["now"],
    )
    assert calls == ["news-000"]
    assert result.extraction_retried == 1
    assert result.deferred == 1
    assert result.failed == 0
    assert result.tick_deadline_reached is True
    assert clock_state["now"] == 150.0
    metrics = queue.metrics()
    assert metrics["leased"] == 0
    assert metrics["pending"] == 98
    assert metrics["extraction_retry"] == 1
    assert metrics["deferred"] == 1
    # Deferred job burned zero attempts and remains immediately due next tick.
    deferred_job = queue.get("news-001")
    assert deferred_job is not None
    assert deferred_job.attempts == 0


def test_run_pending_defers_compiler_before_deadline_preserving_cached_card(tmp_path) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: when extraction leaves less than one call
    deadline before the shared tick deadline, compiler execution defers to the next tick
    while retaining the cached card in ExtractionLedger so no second model call is made."""
    from services.source_ingestion.hypothesis_card import ExtractionLedger, ExtractionOutcome
    from services.source_ingestion.hypothesis_compiler import COMPILED, CompileOutcome

    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    seeds = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
    ledger = ExtractionLedger(tmp_path / "ledger.sqlite", daily_cap=400)
    source = _normalized_source("news-compile-defer", source_type="news", tenant_id="test")
    queue.enqueue_source_record(source)

    clock_state = {"now": 60.0}
    extract_calls = 0
    compile_calls = 0
    synced: list[str] = []

    sample_card = {
        "claim": "Revenue momentum predicts 1m excess return",
        "mechanism": "Earnings drift",
        "signal_inputs": ["monthly_revenue_yoy"],
        "rule_sketch": "rank by monthly_revenue_yoy",
        "horizon": "1m",
        "universe": "TWSE",
        "direction": "long",
        "conditions": [],
        "cited_spans": [{"source_record_id": source.source_id, "start": 0, "end": 4, "exact_text": "test"}],
        "testability": "testable",
        "origin": "news",
    }

    class _CachingExtractor:
        call_deadline_seconds = 90.0

        def __init__(self) -> None:
            self.ledger = ledger

        def extract(self, src, *, digest="", reuse_answers=True):
            nonlocal extract_calls
            cached = self.ledger.get_card(src.source_id, digest)
            if cached is not None:
                return ExtractionOutcome("card", card=cached, detail="cached")
            extract_calls += 1
            clock_state["now"] += 70.0  # leaves 210 - 130 = 80s < 90s call deadline
            self.ledger.record(src.source_id, "card", "testable")
            self.ledger.put_card(src.source_id, digest, sample_card)
            return ExtractionOutcome("card", card=sample_card)

    class _Compiler:
        ledger = None

        def compile(self, card, *, source_id="", digest="", **_attribution):
            nonlocal compile_calls
            compile_calls += 1
            clock_state["now"] += 15.0
            return CompileOutcome(
                COMPILED,
                artifact={"rule_name": "rev_mom", "strategy_logic": {"inputs": []}},
                fingerprint="fp-rev-mom",
            )

    worker = DistillationWorker(
        queue,
        seeds,
        hypothesis_extractor=_CachingExtractor(),
        hypothesis_compiler=_Compiler(),
        registry_sync=lambda req: (
            synced.append(req.source.source_id)
            or RegistrySyncResult(registry_id=f"reg-{req.source.source_id}", status="synced")
        ),
    )

    # Tick 1: extraction finishes at t=130s, leaving 80s <= 90s; compile defers without burning attempts.
    tick1 = worker.run_pending(
        limit=10,
        tenant_id="test",
        deadline=210.0,
        monotonic=lambda: clock_state["now"],
    )
    assert extract_calls == 1
    assert compile_calls == 0
    assert synced == []
    assert tick1.deferred == 1
    assert tick1.tick_deadline_reached is True
    assert queue.metrics()["leased"] == 0
    assert queue.get(source.source_id).attempts == 0

    # Tick 2: fresh budget reuses cached card (0 new extract calls), compiles, and syncs to Registry.
    clock_state["now"] = 300.0
    tick2 = worker.run_pending(
        limit=10,
        tenant_id="test",
        deadline=510.0,
        monotonic=lambda: clock_state["now"],
    )
    assert extract_calls == 1
    assert compile_calls == 1
    assert synced == [source.source_id]
    assert tick2.created == 1
    assert tick2.registry_synced == 1
    assert queue.get(source.source_id).status == DistillationJobStatus.DONE


def test_run_pending_non_extraction_deadline_leaves_zero_orphaned_leases(tmp_path) -> None:
    """DISTILLATION-COLD-TICK-BOUND-20261204: when L2 extraction is off and Registry sync is
    slow, stopping on the shared tick deadline claims one job at a time and leaves zero leased rows."""
    queue = DistillationJobQueue(tmp_path / "queue.sqlite3")
    seeds = StrategySpecSeedStore(tmp_path / "seeds.jsonl")
    for idx in range(10):
        queue.enqueue_source_record(
            _normalized_source(f"note-{idx:02d}", source_type="internal_note", tenant_id="test"),
        )
    clock_state = {"now": 100.0}
    synced: list[str] = []

    def slow_registry_sync(req: RegistrySyncRequest) -> RegistrySyncResult:
        clock_state["now"] += 25.0
        synced.append(req.source.source_id)
        return RegistrySyncResult(registry_id=f"reg-{req.source.source_id}", status="synced")

    worker = DistillationWorker(queue, seeds, registry_sync=slow_registry_sync)
    tick1 = worker.run_pending(
        limit=10,
        tenant_id="test",
        deadline=160.0,
        monotonic=lambda: clock_state["now"],
    )
    # 3 syncs advance clock 100 -> 125 -> 150 -> 175 >= 160; stops before claiming note-03.
    assert tick1.registry_synced == 3
    assert tick1.tick_deadline_reached is True
    assert queue.metrics()["done"] == 3
    assert queue.metrics()["pending"] == 7
    assert queue.metrics()["leased"] == 0

    # Tick 2 finishes the remaining 7 with terminal Registry acknowledgement.
    tick2 = worker.run_pending(
        limit=10,
        tenant_id="test",
        deadline=clock_state["now"] + 500.0,
        monotonic=lambda: clock_state["now"],
    )
    assert tick2.registry_synced == 7
    assert tick2.tick_deadline_reached is False
    assert len(synced) == 10
    assert queue.metrics()["done"] == 10
    assert queue.metrics()["pending"] == 0
    assert queue.metrics()["leased"] == 0


# DISTILLATION-SHARED-BUDGET-COMPILE-HANDOFF-20261204


def test_reopen_and_redrive_use_step_aware_can_attempt_at_compile_reserve_boundary(
    tmp_path, monkeypatch
) -> None:
    """At 5/6 calls with compile reserve active, reopening/redriving allows jobs that
    already have a persisted card (needing step='compile') while blocking extraction-only
    retries (needing step='extraction'), and blocks both at the true 6/6 hard limit."""
    from services.source_ingestion import hypothesis_card as hc

    day = ["2026-12-03"]
    monkeypatch.setattr(hc, "_today", lambda: day[0])

    queue = DistillationJobQueue(tmp_path / "queue.sqlite")
    ledger = hc.ExtractionLedger(tmp_path / "ledger.sqlite", daily_cap=400, reserve_compile_slot=True)

    # Source A: closed compiler-only defect WITH persisted card at 5/6 calls -> eligible to reopen.
    compile_job = _closed_compile_job(queue, ledger, "src-compile-5", _fixed_number_reason("z", legacy=True))
    # Source B: closed extraction defect WITHOUT card at 5/6 calls -> blocked by compile reserve.
    extract_job = queue.enqueue_source_record(_normalized_source("src-extract-5"), enqueued_at=101)
    with sqlite3.connect(queue.path) as c:
        c.execute(
            "UPDATE distillation_outbox SET status='skipped', skip_reason=? WHERE job_id=?",
            (CITATION_DEFECT_REASON, extract_job.job_id),
        )
    # Source C: dead-lettered extraction unavailable WITH persisted card at 5/6 calls -> eligible to redrive.
    dl_card_job = queue.enqueue_source_record(_normalized_source("src-dl-card-5"), enqueued_at=102)
    ledger.put_card(dl_card_job.source_id, dl_card_job.source_digest, {"claim": "c", "testability": "testable"})
    _force_dead_letter(queue, dl_card_job, reason="hypothesis_extraction_unavailable: timeout")
    # Source D: dead-lettered extraction unavailable WITHOUT card at 5/6 calls -> blocked by compile reserve.
    dl_nocard_job = queue.enqueue_source_record(_normalized_source("src-dl-nocard-5"), enqueued_at=103)
    _force_dead_letter(queue, dl_nocard_job, reason="hypothesis_extraction_unavailable: timeout")

    # Spend 3 calls on Day 1 and 2 calls on Day 2 for all four sources (total=5, today=2).
    for sid in ("src-compile-5", "src-extract-5", "src-dl-card-5", "src-dl-nocard-5"):
        for _ in range(3):
            assert ledger.reserve_attempt(sid) == hc.RESERVED
    day[0] = "2026-12-04"
    for sid in ("src-compile-5", "src-extract-5", "src-dl-card-5", "src-dl-nocard-5"):
        for _ in range(2):
            assert ledger.reserve_attempt(sid) == hc.RESERVED

    reopened = queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=200)
    assert reopened == [compile_job.job_id]
    assert queue.get("src-extract-5").status == DistillationJobStatus.SKIPPED

    redriven = queue.redrive_extraction_unavailable_dead_letters(requested_by="ctl", ledger=ledger, now=200)
    assert redriven["redriven"] == [dl_card_job.job_id]
    assert queue.get("src-dl-nocard-5").status == DistillationJobStatus.DEAD_LETTER

    # Consume the 6th call via compile on a fresh compile-defect job -> true hard limit blocks reopen.
    compile_at_6 = _closed_compile_job(queue, ledger, "src-compile-6", _fixed_number_reason("y", legacy=True))
    day[0] = "2026-12-03"
    for _ in range(3):
        assert ledger.reserve_attempt("src-compile-6") == hc.RESERVED
    day[0] = "2026-12-04"
    for _ in range(2):
        assert ledger.reserve_attempt("src-compile-6") == hc.RESERVED
    assert ledger.reserve_attempt("src-compile-6", step="compile") == hc.RESERVED
    assert queue.reattempt_fixed_defect_records(requested_by="ctl", ledger=ledger, now=201) == []
    assert queue.get("src-compile-6").status == DistillationJobStatus.SKIPPED


def test_unparsable_alias_close_is_reclaimed_once_on_isolated_queue(tmp_path):
    from services.source_ingestion.hypothesis_card import (
        COMPILER_UNPARSABLE_ALIAS_DEFECT, ExtractionLedger, HypothesisExtractor, fixed_defect_for_skip_reason,
    )
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
    from services.source_ingestion.tests.test_hypothesis_extraction import _card, _source

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    seeds = StrategySpecSeedStore(tmp_path / "s.jsonl")
    reason = "hypothesis_needs_data: unparsable_signal_input"
    assert fixed_defect_for_skip_reason(reason).code == COMPILER_UNPARSABLE_ALIAS_DEFECT
    # A real missing dataset is never reopened.
    assert fixed_defect_for_skip_reason("hypothesis_needs_data: tw_unlisted_orders") is None
    job = queue.enqueue_source_record(_source("alias"), enqueued_at=100)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?,processed_at=100 WHERE job_id=?",
                  (reason, job.job_id))
    ledger.put_card("alias", job.source_digest, _card(
        sid="alias", testability="needs_data:unparsable_signal_input", signal_inputs=["close", "tw_price_daily.volume"]))
    calls = []

    def propose(*_):
        calls.append(1)
        return _proposal()

    def card_transport(_):
        pytest.fail("compiler-only retry must reuse the retained card")

    worker = DistillationWorker(
        queue, seeds,
        hypothesis_extractor=HypothesisExtractor(SemanticExtractionClient(transport_fn=card_transport), ledger),
        hypothesis_compiler=HypothesisCompiler(propose, CompilerStore(), ledger))
    result = worker.run_pending()
    assert result.defect_reattempted == 1 and len(calls) == 1
    assert next(reversed(queue.get("alias").defect_reattempts)) == COMPILER_UNPARSABLE_ALIAS_DEFECT
    assert worker.run_pending().processed == 0 and len(calls) == 1


@pytest.mark.parametrize("inputs,reopened", [(["close"], True), (["not a field"], False), (["close", "not a field"], False)])
def test_unparsable_close_is_reopened_only_when_the_retained_card_proves_the_alias(tmp_path, inputs, reopened):
    from services.source_ingestion.hypothesis_card import ExtractionLedger, HypothesisExtractor
    from services.source_ingestion.hypothesis_compiler import CompilerStore, HypothesisCompiler
    from services.source_ingestion.semantic_extraction_client import SemanticExtractionClient
    from services.source_ingestion.tests.test_hypothesis_compiler import _proposal
    from services.source_ingestion.tests.test_hypothesis_extraction import _card, _source

    queue = DistillationJobQueue(tmp_path / "q.sqlite")
    ledger = ExtractionLedger(tmp_path / "l.sqlite")
    job = queue.enqueue_source_record(_source("quarantine"), enqueued_at=100)
    with sqlite3.connect(queue.path) as c:
        c.execute("UPDATE distillation_outbox SET status='skipped',skip_reason=?,processed_at=100 WHERE job_id=?",
                  ("hypothesis_needs_data: unparsable_signal_input", job.job_id))
    ledger.put_card("quarantine", job.source_digest, _card(sid="quarantine", signal_inputs=inputs, testability="testable"))
    calls = []
    worker = DistillationWorker(
        queue, StrategySpecSeedStore(tmp_path / "s.jsonl"),
        hypothesis_extractor=HypothesisExtractor(
            SemanticExtractionClient(transport_fn=lambda _: pytest.fail("no card call")), ledger),
        hypothesis_compiler=HypothesisCompiler(lambda *_: calls.append(1) or _proposal(), CompilerStore(), ledger))
    result = worker.run_pending()
    assert result.defect_reattempted == int(reopened) and len(calls) == int(reopened)
