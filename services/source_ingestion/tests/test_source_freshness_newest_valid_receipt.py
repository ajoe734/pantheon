"""A later backfill must not hide current data already accepted by a connector."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.source_ingestion.runtime import SourceIngestionRuntime
from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES
from services.source_ingestion.scheduler import IngestReceipt

CONNECTOR = "collector-tw-twse-price-history"
NOW = datetime(2026, 12, 2, 16, 10, tzinfo=timezone.utc)
CURRENT = "2026-12-02T06:00:00Z"
OLD = "2025-12-02T06:00:00Z"


def receipt(run_id, source_timestamp, finished_at, **changes):
    return IngestReceipt(
        ingest_run_id=run_id, connector_id=CONNECTOR, status="completed",
        trigger_type="scheduled", trace_id="freshness-replay", started_at=finished_at,
        finished_at=finished_at, created_at=finished_at, raw_count=1, normalized_count=1,
        rejected_count=0, watermark=None, source_timestamp=source_timestamp,
        source_timestamp_status="valid", **changes,
    )


def summary(receipts, *, preordered=False, connector_id=CONNECTOR, runs=(), latest_record=None):
    runtime = SourceIngestionRuntime.__new__(SourceIngestionRuntime)
    runtime.DEFAULT_STALE_THRESHOLD_SECONDS = 86400
    runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = 300
    return runtime._connector_freshness_summary_from_snapshot(
        connector_id, connector_metadata={},
        schedule=SimpleNamespace(enabled=True, interval_seconds=86400),
        watermark=None, runs=runs, receipts=receipts, now=NOW,
        _preordered_receipts=preordered, latest_record=latest_record,
    )


@pytest.mark.parametrize("preordered", [False, True])
def test_current_session_then_backfill_keeps_current_data_and_latest_run(preordered):
    current = receipt("current", CURRENT, "2026-12-02T16:00:00Z")
    backfill = receipt("backfill", OLD, "2026-12-02T16:05:00Z")
    run = SimpleNamespace(
        ingest_run_id="backfill", status="completed", trigger_type="scheduled",
        finished_at=backfill.finished_at, started_at=backfill.started_at,
        raw_count=1, normalized_count=1, rejected_count=0,
        to_dict=lambda: {"finished_at": backfill.finished_at},
    )
    result = summary([current, backfill], preordered=preordered, runs=[run])
    assert result["source_timestamp"] == CURRENT
    assert result["age_seconds"] == 36600
    assert result["source_timestamp_status"] == "valid"
    assert result["stale"] is False and result["status"] == "fresh"
    assert result["last_success_at"] == backfill.finished_at
    assert result["next_due_at"] == "2026-12-03T16:05:00Z"
    assert result["latest_run"]["ingest_run_id"] == "backfill"
    assert result["latest_receipt"]["ingest_run_id"] == "backfill"
    assert result["latest_receipt"]["source_timestamp"] == OLD


@pytest.mark.parametrize("timestamp", ["2026-12-02T16:15:01Z", "not-a-date", None])
def test_invalid_or_future_completed_timestamp_cannot_hide_valid_history(timestamp):
    current = receipt("current", CURRENT, "2026-12-02T16:00:00Z")
    invalid = receipt("invalid", timestamp, "2026-12-02T16:05:00Z")
    result = summary([current, invalid])
    assert result["source_timestamp"] == CURRENT
    assert result["stale"] is False
    assert result["last_success_at"] == invalid.finished_at


def test_chooses_maximum_timestamp_across_all_successes_not_first_valid():
    receipts = [
        receipt("old", OLD, "2026-12-02T15:50:00Z"),
        receipt("current", CURRENT, "2026-12-02T15:55:00Z"),
        receipt("previous", "2026-12-01T06:00:00Z", "2026-12-02T16:00:00Z"),
        receipt("backfill", OLD, "2026-12-02T16:05:00Z"),
    ]
    assert summary(list(reversed(receipts)))["source_timestamp"] == CURRENT


@pytest.mark.parametrize("status", ["failed", "rejected", "running"])
def test_uncompleted_receipt_cannot_make_old_history_fresh(status):
    old = receipt("old", OLD, "2026-12-02T16:00:00Z")
    later = replace(receipt("failed", CURRENT, "2026-12-02T16:05:00Z"), status=status)
    result = summary([old, later])
    assert result["source_timestamp"] == OLD
    assert result["stale"] is True and result["status"] == "stale"
    assert result["last_success_at"] == old.finished_at


def test_newer_failed_receipt_preserves_current_timestamp_and_failure_fields():
    current = receipt("current", CURRENT, "2026-12-02T16:00:00Z")
    failed = replace(receipt("failed", OLD, "2026-12-02T16:05:00Z"),
                     status="failed", typed_failure={"code": "provider_unavailable"})
    result = summary([current, failed])
    assert result["source_timestamp"] == CURRENT and result["stale"] is False
    assert result["status"] == "degraded"
    assert result["last_success_at"] == current.finished_at
    assert result["last_failure_at"] == failed.finished_at
    assert result["last_typed_failure"] == failed.typed_failure


def test_only_old_receipts_stay_stale():
    result = summary([receipt("old", OLD, "2026-12-02T16:05:00Z")])
    assert result["source_timestamp"] == OLD
    assert result["age_seconds"] == 31572600
    assert result["stale"] is True and result["status"] == "stale"


@pytest.mark.parametrize("timestamp,status", [
    ("not-a-date", "invalid"), ("2027-12-02T06:00:00Z", "future"), (None, "missing"),
])
def test_no_valid_receipt_keeps_diagnostic_and_does_not_claim_fresh(timestamp, status):
    item = receipt("invalid", timestamp, "2026-12-02T16:05:00Z")
    result = summary([item])
    assert result["source_timestamp_status"] == status
    assert result["age_seconds"] is None and result["stale"] is True


@pytest.mark.parametrize("timestamp", [None, ""])
@pytest.mark.parametrize("receipt_status,expected_status", [
    ("invalid", "invalid"), ("future", "future"), ("unknown", "unknown"),
    ("missing", "missing"), ("valid", "missing"),
])
def test_absent_timestamp_preserves_failure_diagnostic(timestamp, receipt_status, expected_status):
    # The ingestion pipeline clears an unparseable timestamp but keeps its
    # invalid diagnostic. Readback must not relabel that failure as missing.
    item = replace(receipt("invalid", timestamp, "2026-12-02T16:05:00Z"),
                   source_timestamp_status=receipt_status)
    result = summary([item])
    assert result["source_timestamp_status"] == expected_status
    assert result["source_timestamp"] == timestamp
    assert result["age_seconds"] is None and result["stale"] is True


def test_future_tolerance_boundary_is_inclusive_and_age_is_clamped():
    timestamp = (NOW + timedelta(seconds=300)).isoformat()
    result = summary([receipt("boundary", timestamp, "2026-12-02T16:05:00Z")])
    assert result["source_timestamp"] == timestamp
    assert result["age_seconds"] == 0 and result["stale"] is False


@pytest.mark.parametrize("connector_id", ["tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements"])
def test_fundamental_publication_path_keeps_latest_completed_receipt(connector_id):
    current = receipt("current", "2026-11-14T10:00:00Z", "2026-12-02T16:00:00Z")
    backfill = receipt("backfill", OLD, "2026-12-02T16:05:00Z")
    result = summary([current, backfill], connector_id=connector_id)
    assert result["source_timestamp"] == OLD and result["stale"] is True


@pytest.mark.parametrize("connector_id", CHIP_PUBLICATION_SCHEDULES)
def test_chip_publication_path_keeps_latest_receipt_and_accepted_record_lineage(connector_id):
    current = receipt("current", CURRENT, "2026-12-02T16:00:00Z")
    backfill = receipt("backfill", OLD, "2026-12-02T16:05:00Z")
    record = SimpleNamespace(metadata={"date": "2025-12-02", "source_ingest_run_id": "backfill"})
    before_backfill = summary([backfill], connector_id=connector_id, latest_record=record)
    with_current_history = summary([current, backfill], connector_id=connector_id, latest_record=record)
    assert with_current_history == before_backfill
    assert with_current_history["stale"] is True


def test_uses_parsed_time_not_lexical_order_and_revalidates_status():
    current = replace(receipt("current", "2026-12-02T14:00:00+08:00", "2026-12-02T16:00:00Z"),
                      source_timestamp_status="future")
    backfill = receipt("backfill", "2026-12-02T05:59:59Z", "2026-12-02T16:05:00Z")
    result = summary([current, backfill])
    assert result["source_timestamp"] == current.source_timestamp
    assert result["source_timestamp_status"] == "valid" and result["age_seconds"] == 36600


def test_no_completed_receipts_cannot_supply_source_timestamp():
    failed = replace(receipt("failed", CURRENT, "2026-12-02T16:05:00Z"), status="failed")
    result = summary([failed])
    assert result["source_timestamp"] is None and result["age_seconds"] is None
    assert result["stale"] is True and result["last_success_at"] is None
