from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import pytest

from services.source_ingestion import IngestManager
from services.source_ingestion.connectors.collector_bundle import CollectorDelivery
from services.source_ingestion.scheduler import IngestBatch, IngestionScheduler, JsonlIngestScheduleStore
from services.foundation import DeadLetterQueue
from services.source_ingestion.connectors import (
    ConnectorMode,
    IngestRunStatus,
    SourceConnector,
    SourceEvidenceError,
    SourceRecord,
)


@dataclass(frozen=True)
class ReleasableDelivery(CollectorDelivery):
    """Isolated #9380 contract, using the native proof and validation."""

    release: Callable[[], None] | None = None


def test_connector_requires_source_type_provider_and_license_scope() -> None:
    connector = SourceConnector(
        connector_id="conn-openalex",
        source_type="paper",
        provider="OpenAlex",
        license_scope="open",
        supported_modes=[ConnectorMode.BATCH],
    )

    assert connector.to_dict()["provider"] == "OpenAlex"
    assert connector.to_dict()["source_type"] == "paper"

    with pytest.raises(SourceEvidenceError, match="provider is required"):
        SourceConnector(
            connector_id="bad",
            source_type="paper",
            provider="",
            license_scope="open",
        )


def test_ingest_run_lifecycle_emits_start_and_completion_events() -> None:
    manager = IngestManager()
    manager.register_connector(
        SourceConnector(
            connector_id="conn-notes",
            source_type="internal_note",
            provider="Pantheon Notes",
            license_scope="internal",
        )
    )

    run = manager.start_ingest_run(
        connector_id="conn-notes",
        trigger_type="manual",
        trace_id="trace-sd03-001",
    )
    assert run.status == IngestRunStatus.FETCHING
    assert [event.event_type for event in run.events][-1] == "IngestRunStarted"

    manager.complete_run(run.ingest_run_id, raw_count=3, normalized_count=2, rejected_count=1)

    assert run.status == IngestRunStatus.COMPLETED
    assert run.finished_at is not None
    assert [event.event_type for event in run.events][-3:] == [
        "SourceNormalizingStarted",
        "EvidenceIndexingStarted",
        "IngestRunCompleted",
    ]
    assert run.to_dict()["trace_id"] == "trace-sd03-001"


def test_ingest_run_rejects_invalid_transition() -> None:
    manager = IngestManager()
    manager.register_connector(
        SourceConnector(
            connector_id="conn-repo",
            source_type="repo",
            provider="GitHub",
            license_scope="internal",
        )
    )
    run = manager.start_ingest_run(
        connector_id="conn-repo",
        trigger_type="manual",
        trace_id="trace-sd03-002",
    )

    with pytest.raises(SourceEvidenceError, match="Cannot transition"):
        manager.advance_run(run.ingest_run_id, IngestRunStatus.COMPLETED)


def test_scheduled_ingest_resumes_from_persisted_watermark_after_restart(tmp_path) -> None:
    manager = IngestManager()
    manager.register_connector(
        SourceConnector(
            connector_id="conn-openalex",
            source_type="paper",
            provider="OpenAlex",
            license_scope="open",
        )
    )
    first_store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    first_scheduler = IngestionScheduler(
        manager=manager,
        store=first_store,
        dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )

    first_scheduler.run_once(
        connector_id="conn-openalex",
        trace_id="trace-scheduled-001",
        fetch_batch=lambda watermark: IngestBatch(
            records=[
                SourceRecord(
                    source_id="src-paper-1",
                    connector_id="conn-openalex",
                    source_type="paper",
                    title="Paper 1",
                    content_ref="https://example.test/paper-1",
                )
            ],
            next_watermark="2026-04-28T09:00:00Z",
        ),
    )

    replayed_store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    seen_watermarks: list[str | None] = []
    replayed_scheduler = IngestionScheduler(
        manager=manager,
        store=replayed_store,
        dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    result = replayed_scheduler.run_once(
        connector_id="conn-openalex",
        trace_id="trace-scheduled-002",
        fetch_batch=lambda watermark: seen_watermarks.append(watermark)
        or IngestBatch(
            records=[
                SourceRecord(
                    source_id="src-paper-2",
                    connector_id="conn-openalex",
                    source_type="paper",
                    title="Paper 2",
                    content_ref="https://example.test/paper-2",
                )
            ],
            next_watermark="2026-04-28T10:00:00Z",
        ),
    )

    assert seen_watermarks == ["2026-04-28T09:00:00Z"]
    assert result.run.status == IngestRunStatus.COMPLETED
    assert result.watermark is not None
    assert result.watermark.value == "2026-04-28T10:00:00Z"
    assert JsonlIngestScheduleStore(tmp_path / "schedule.jsonl").get_watermark("conn-openalex").value == (
        "2026-04-28T10:00:00Z"
    )


def test_scheduled_ingest_failure_uses_shared_dlq_and_audit_path(tmp_path) -> None:
    manager = IngestManager()
    manager.register_connector(
        SourceConnector(
            connector_id="conn-repo",
            source_type="repo",
            provider="GitHub",
            license_scope="internal",
        )
    )
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    scheduler = IngestionScheduler(
        manager=manager,
        store=JsonlIngestScheduleStore(tmp_path / "schedule.jsonl"),
        dead_letter_queue=queue,
        max_attempts=2,
    )
    attempts = 0

    def fail(_watermark: str | None) -> IngestBatch:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("upstream rate limit")

    result = scheduler.run_once(
        connector_id="conn-repo",
        trace_id="trace-scheduled-fail",
        fetch_batch=fail,
    )

    assert attempts == 2
    assert result.run.status == IngestRunStatus.FAILED
    assert result.dlq_entries[0].event.event_type == "source_ingestion.scheduled_run_failed"
    assert result.dlq_entries[0].tags == ("source_ingestion", "scheduled_ingest", "retry_exhausted")
    assert result.audit_actions[0].action_type == "source_ingestion.scheduled_run.dead_lettered"
    assert queue.load_from_spill() == 1


def test_rejected_source_records_use_shared_dlq_and_do_not_advance_watermark(tmp_path) -> None:
    manager = IngestManager()
    manager.register_connector(
        SourceConnector(
            connector_id="conn-openalex",
            source_type="paper",
            provider="OpenAlex",
            license_scope="open",
        )
    )
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    scheduler = IngestionScheduler(manager=manager, store=store, dead_letter_queue=queue)

    result = scheduler.run_once(
        connector_id="conn-openalex",
        trace_id="trace-rejected-record",
        fetch_batch=lambda _watermark: IngestBatch(
            records=[
                SourceRecord(
                    source_id="src-rejected-paper",
                    connector_id="conn-openalex",
                    source_type="paper",
                    title="Rejected paper",
                    content_ref="https://example.test/rejected",
                    status="rejected",
                    metadata={"reject_reason": "license scope denied"},
                )
            ],
            next_watermark="2026-04-28T11:00:00Z",
        ),
    )

    assert result.run.status == IngestRunStatus.REJECTED
    assert result.watermark is None
    assert store.get_watermark("conn-openalex") is None
    assert result.dlq_entries[0].event.event_type == "source_ingestion.source_record_rejected"
    assert result.dlq_entries[0].reason == "license scope denied"
    assert result.dlq_entries[0].tags == ("source_ingestion", "scheduled_ingest", "source_record_rejected")
    assert result.audit_actions[0].action_type == "source_ingestion.source_record.dead_lettered"
    assert queue.load_from_spill() == 1


def test_crawl_frontier_persists_retry_backoff_replay_and_done_state(tmp_path) -> None:
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")

    queued = store.enqueue_frontier(
        connector_id="conn-openalex",
        trace_id="trace-frontier",
        max_attempts=2,
        available_at="2026-04-30T00:00:00Z",
    )
    assert queued.status == "queued"

    running = store.claim_due_frontier(limit=1, now="2026-04-30T00:00:01Z")[0]
    assert running.status == "running"
    assert running.attempts == 1

    retry = store.fail_frontier(
        running.frontier_id,
        error="upstream rate limit",
        backoff_seconds=300,
        ingest_run_id="ingest-failed",
    )
    assert retry.status == "retry"
    assert retry.available_at is not None

    replayed_store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    replayed_retry = replayed_store.get_frontier(queued.frontier_id)
    assert replayed_retry is not None
    assert replayed_retry.status == "retry"
    assert replayed_store.claim_due_frontier(limit=1, now="1970-01-01T00:00:00Z") == []

    replayed_store.replay_frontier(queued.frontier_id, trace_id="trace-frontier-replay")
    replay_claim = replayed_store.claim_frontier(queued.frontier_id)
    assert replay_claim.status == "running"
    assert replay_claim.attempts == 2

    done = replayed_store.complete_frontier(queued.frontier_id, ingest_run_id="ingest-replayed")
    assert done.status == "done"
    assert done.ingest_run_id == "ingest-replayed"

    final_store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    final_item = final_store.get_frontier(queued.frontier_id)
    assert final_item is not None
    assert final_item.status == "done"


def test_tenant_fetch_exhausts_plain_iterator_before_stamping(monkeypatch):
    from types import SimpleNamespace

    from services.source_ingestion import pipeline

    connector = SourceConnector("macro-feed", "macro", "test", "internal", metadata={"tenant_id": "tenant"})

    def fetch(cursor):
        yield SourceRecord("row", "macro-feed", "macro", "title", "ref")
        raise OSError("incomplete fetch")

    runtime = SimpleNamespace(
        _assert_connector_lifecycle_allows_run=lambda connector: None,
        store=SimpleNamespace(get_watermark=lambda connector_id: None),
        scheduler=SimpleNamespace(run_once=lambda **kwargs: kwargs["fetch_batch"](None)),
    )
    monkeypatch.setattr(pipeline, "stamp_source_record_tenant", lambda *args: pytest.fail("partial fetch"))
    with pytest.raises(OSError, match="incomplete fetch"):
        pipeline.IngestPipelineService(runtime).run_job(
            connector=connector, trace_id="plain", trigger_type="scheduled", fetch_batch=fetch,
        )


@pytest.mark.parametrize("failure", [
    "stamp", "derived_stamp", "replace", "classify", "processing", "audit", "storage", "snapshot",
    "evidence", "health", "index_state", "completed", "ack", "watermark", "observed", "success",
])
def test_pipeline_owns_deferred_delivery_until_ack(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from services.source_ingestion import pipeline
    from services.source_ingestion.scheduler import SourceWatermark

    manager = IngestManager()
    connector = SourceConnector("macro-feed", "macro", "test", "internal", metadata={"tenant_id": "tenant"})
    manager.register_connector(connector)
    store = JsonlIngestScheduleStore(tmp_path / "schedule.jsonl")
    initial = SourceWatermark("macro-feed", "macro", "start", "2026-12-22T00:00:00Z")
    store.update_watermark(initial)
    scheduler = IngestionScheduler(
        manager=manager, store=store, dead_letter_queue=DeadLetterQueue(tmp_path / "dlq.jsonl"), max_attempts=1,
    )
    events = []

    def check(stage):
        if failure == stage:
            raise OSError(stage)
        return {}

    runtime = SimpleNamespace(
        manager=manager, store=store, scheduler=scheduler,
        SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS=300, SEARCH_INGEST_NOTIFY_URL="",
        _assert_connector_lifecycle_allows_run=lambda connector: None,
        _append_audit_actions=lambda actions: check("audit"),
        record_run_observed_state=lambda *args, **kw: check("observed") if kw["run_status"] == "completed" else None,
        latest_market_snapshot_store=None, evidence_repository=None, evidence_builder=None, distillation_job_queue=None,
    )
    service = pipeline.IngestPipelineService(runtime)
    monkeypatch.setattr(service, "_persist_collector_market_storage", lambda result: check("storage"))
    monkeypatch.setattr(pipeline, "persist_latest_market_snapshots", lambda *a, **kw: check("snapshot"))
    monkeypatch.setattr(pipeline, "persist_source_evidence_refs", lambda *a, **kw: check("evidence"))
    monkeypatch.setattr(service, "update_source_health_and_usage", lambda **kw: check("health"))
    if failure == "classify":
        monkeypatch.setattr(service, "_empty_industry_list_failure", lambda *a: check("classify"))
    if failure == "index_state":
        monkeypatch.setattr(service, "_pending_corporate_action_index_state", lambda **kw: check("index_state"))
    if failure == "replace":
        monkeypatch.setattr(pipeline, "replace", lambda *a, **kw: check("replace"))

    stamp = pipeline.stamp_source_record_tenant
    upsert = store.upsert_receipt
    update = store.update_watermark

    def stamp_record(record, tenant):
        check(record.source_id)
        return stamp(record, tenant)

    def save_receipt(receipt):
        if receipt.status in {"processing", "completed"}:
            assert not events
            check(receipt.status)
        return upsert(receipt)

    def save_watermark(watermark):
        assert events == ["ack"]
        check("watermark")
        return update(watermark)

    monkeypatch.setattr(pipeline, "stamp_source_record_tenant", stamp_record)
    monkeypatch.setattr(store, "upsert_receipt", save_receipt)
    monkeypatch.setattr(store, "update_watermark", save_watermark)

    def acknowledge():
        events.append("ack")
        check("ack")

    record = SourceRecord("stamp", "macro-feed", "macro", "title", "ref")
    derived = SourceRecord("derived_stamp", "macro-feed", "market", "series", "ref",
                           metadata={"dataset": "tw_macro_series"})
    delivery = ReleasableDelivery((derived, record), acknowledge, lambda: events.append("release"))
    batch = IngestBatch(records=(record,), derived_records=(derived,), collector_delivery=delivery,
                        next_watermark="next")

    def run():
        return service.run_job(connector=connector, trace_id="ownership", trigger_type="scheduled",
                               fetch_batch=lambda cursor: batch)[0]

    if failure in {"stamp", "derived_stamp", "replace"}:
        result = run()
        assert result.run.status == IngestRunStatus.FAILED
        assert result.dlq_entries[0].reason == failure
    elif failure == "success":
        assert run().run.status == IngestRunStatus.COMPLETED
    else:
        with pytest.raises(OSError, match=failure):
            run()
    if failure in {"success", "watermark", "observed"}:
        assert events == ["ack"]
    else:
        assert events == (["ack", "release"] if failure == "ack" else ["release"])
    if failure == "success":
        assert store.get_watermark("macro-feed").value == "next"
    else:
        assert store.get_watermark("macro-feed") == initial
