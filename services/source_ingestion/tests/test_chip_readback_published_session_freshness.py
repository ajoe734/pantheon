"""Stored-session regression cases for the actual bounded refresh readback chain."""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES
from services.source_ingestion.controller_worker import ControllerTickError
from services.source_ingestion.runtime import SourceIngestionRuntime
from services.source_ingestion.scheduler import IngestReceipt
from services.source_ingestion.tests.test_controller_worker import (
    _actual_readback, _reconcile, _schedule, _validate_terminal_readback,
)


def freshness(connector_id, now, session, *, record_run="run-chip", timestamp=None):
    stamp = now.isoformat()
    receipt = IngestReceipt(
        ingest_run_id="run-chip", connector_id=connector_id, status="completed",
        trigger_type="scheduled", trace_id="trace-chip", started_at=stamp, finished_at=stamp,
        raw_count=1, normalized_count=1, rejected_count=0, watermark=session,
        source_timestamp=timestamp or f"{session}T16:30:00Z", source_timestamp_status="valid",
    )
    record = SimpleNamespace(metadata={"date": session, "source_ingest_run_id": record_run})
    runtime = SourceIngestionRuntime.__new__(SourceIngestionRuntime)
    runtime.DEFAULT_STALE_THRESHOLD_SECONDS = 86400
    runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = 300
    run = SimpleNamespace(ingest_run_id="run-chip", status="completed", trigger_type="scheduled",
                          finished_at=now, started_at=now, raw_count=1, normalized_count=1,
                          rejected_count=0, to_dict=lambda: {"finished_at": stamp})
    result = runtime._connector_freshness_summary_from_snapshot(
        connector_id, connector_metadata={},
        schedule=SimpleNamespace(enabled=True, interval_seconds=86400),
        watermark=None, runs=(run,), receipts=(receipt,), now=now, latest_record=record,
    )
    return result, receipt


def terminal(connector_id, now, session, result):
    actual = _actual_readback()
    actual["captured_at"] = now.isoformat()
    item = actual["connectors"][0]
    item["connector_id"] = connector_id
    item["connector"]["connector_id"] = connector_id
    item["schedule"]["connector_id"] = connector_id
    dataset = CHIP_PUBLICATION_SCHEDULES[connector_id].dataset
    item["desired_state"]["dataset"] = dataset
    item["freshness"] = result
    record = item["latest_source_record"]
    record.update(connector_id=connector_id, metadata={"date": session})
    record["provenance"].update(dataset=dataset, available_time=f"{session}T16:30:00Z",
                                source_ingest_run_id="run-chip")
    item["source_health"]["source_id"] = connector_id
    item["source_health"]["metadata"]["last_ingest_run_id"] = "run-chip"
    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0].update(connector_id=connector_id, dataset=dataset)
    _validate_terminal_readback(reconcile=reconcile, schedule=_schedule(), actual=actual, now=now)
    return actual


@pytest.mark.parametrize("connector_id", CHIP_PUBLICATION_SCHEDULES)
def test_monday_friday_is_fresh_in_both_readbacks(connector_id):
    now = datetime.fromisoformat("2026-11-29T23:40:00+00:00")  # Monday 07:40 Taipei
    result, _ = freshness(connector_id, now, "2026-11-27")
    assert result["status"] == "fresh"
    assert result["stale"] is False
    terminal(connector_id, now, "2026-11-27", result)


@pytest.mark.parametrize("connector_id", [c for c in CHIP_PUBLICATION_SCHEDULES if c.startswith("tw-taifex-")])
@pytest.mark.parametrize("clock,status", [("23:40:00", "not_yet_published"), ("01:30:00", "provider_publication_late")])
def test_tuesday_prior_session_has_bounded_typed_outcome(connector_id, clock, status):
    day = "2026-11-30" if clock.startswith("23") else "2026-12-01"
    now = datetime.fromisoformat(f"{day}T{clock}+00:00")
    result, _ = freshness(connector_id, now, "2026-11-27")
    assert result["status"] == status
    assert result["chip_publication"]["expected_session"] == "2026-11-30"
    if status == "not_yet_published":
        assert result["stale"] is False
        terminal(connector_id, now, "2026-11-27", result)
    else:
        with pytest.raises(ControllerTickError, match="provider_publication_late"):
            terminal(connector_id, now, "2026-11-27", result)


@pytest.mark.parametrize("connector_id", CHIP_PUBLICATION_SCHEDULES)
def test_two_sessions_behind_never_gets_publication_grace(connector_id):
    from services.source_ingestion.chip_publication_schedule import evaluate_chip_provider_session
    now = datetime.fromisoformat("2026-11-30T23:40:00+00:00")
    verdict = evaluate_chip_provider_session(connector_id, provider_session="2026-11-26", now=now)
    assert verdict.is_failure
    result, _ = freshness(connector_id, now, "2026-11-26")
    assert result["stale"]
    with pytest.raises(ControllerTickError):
        terminal(connector_id, now, "2026-11-26", result)


@pytest.mark.parametrize("now,session", [
    ("2026-02-23T23:40:00+00:00", "2026-02-23"),
    ("2026-02-22T23:40:00+00:00", "2026-02-11"),  # Lunar New Year closure
    ("2026-10-25T23:40:00+00:00", "2026-10-22"),  # governed emergency closure 10/23
])
def test_governed_holiday_and_typhoon_gaps(now, session):
    now = datetime.fromisoformat(now)
    result, _ = freshness("tw-taifex-tx-daily", now, session)
    assert result["status"] == "fresh"
    terminal("tw-taifex-tx-daily", now, session, result)


@pytest.mark.parametrize("session,record_run", [("", "run-chip"), ("bad-date", "run-chip"), ("2026-11-27", "old-run")])
def test_receipt_time_cannot_make_missing_or_unbound_session_fresh(session, record_run):
    now = datetime.fromisoformat("2026-11-29T23:40:00+00:00")
    result, _ = freshness("tw-taifex-tx-daily", now, session, record_run=record_run, timestamp=now.isoformat())
    assert result["stale"]


def test_terminal_recomputes_session_instead_of_trusting_fresh_label():
    now = datetime.fromisoformat("2026-12-01T01:30:00+00:00")
    result, _ = freshness("tw-taifex-tx-daily", now, "2026-11-27")
    result.update(status="fresh", stale=False)
    with pytest.raises(ControllerTickError, match="provider_publication_late"):
        terminal("tw-taifex-tx-daily", now, "2026-11-27", result)


def test_unrelated_connector_keeps_source_age_rule():
    now = datetime.fromisoformat("2026-11-29T23:40:00+00:00")
    result, _ = freshness("unrelated-daily", now, "2026-11-27")
    assert result["status"] == "stale"


@pytest.mark.parametrize("path", ["single", "registry", "controller"])
def test_runtime_projects_receipt_bound_record_session_on_every_read_path(tmp_path, monkeypatch, path):
    from dataclasses import replace
    from services.source_ingestion import runtime as runtime_module
    from services.source_ingestion.connectors import TaifexDerivativesChipAdapter
    from services.source_ingestion.tests.test_runtime_latest_source_record import _make_record

    now = datetime.fromisoformat("2026-11-29T23:40:00+00:00")

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    runtime = SourceIngestionRuntime(data_dir=tmp_path)
    cid = "tw-taifex-tx-daily"
    connector = replace(TaifexDerivativesChipAdapter().connector(), connector_id=cid)
    runtime.manager.register_connector(connector)
    runtime.connector_store.upsert_config(connector, {"mode": "static_records", "records": []})
    runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)
    _, receipt = freshness(cid, now, "2026-11-27")
    runtime.store.upsert_receipt(receipt)
    runtime.evidence_repository.add_source_record(_make_record(
        "chip-friday", cid, dataset="taifex_tx_daily", run_id="run-chip", trade_date="2026-11-27",
        available_time="2026-11-27T16:30:00Z", created_at=now.isoformat(),
    ))
    # A later row from an unaccepted run must not hide the successful receipt's row.
    runtime.evidence_repository.add_source_record(_make_record(
        "chip-unaccepted", cid, dataset="taifex_tx_daily", run_id="unaccepted", trade_date="2026-11-26",
        available_time=now.isoformat(), created_at=now.isoformat(),
    ))
    monkeypatch.setattr(runtime_module, "datetime", FrozenDateTime)
    if path == "single":
        result = runtime._connector_freshness_summary(cid)
    else:
        entries = runtime._source_connector_entries() if path == "registry" else runtime._controller_connector_readbacks()
        result = next(item["freshness"] for item in entries if item["connector_id"] == cid)
    assert result["status"] == "fresh"
    assert result["chip_publication"]["provider_session"] == "2026-11-27"
