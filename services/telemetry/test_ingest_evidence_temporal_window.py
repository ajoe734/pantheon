"""E-4 regressions using the hosted pending-settlement timestamp pairs.

Only the timestamp pairs are hosted evidence; identity values below are local
fixtures. Bindings use the registry model and events keep the producer's
trade_decision/pending_settlement shape, rather than bypassing E-1 through E-3.
"""

import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.runtime_manager.runtime_binding import RuntimeBinding
from services.telemetry.dead_letter import TAG_TEMPORAL_VIOLATION
from services.telemetry.ingest_svc import RuntimeBindingProtocol, TelemetryIngestService


@pytest.fixture
def rows():
    binding = RuntimeBinding(
        binding_id="12345678-1234-4234-8234-123456789abc",
        runtime_id="rt-paper-temporal-regression",
        capital_pool_id="pool-paper-temporal-regression",
        artifact_id="artifact-paper-temporal-regression",
        artifact_version="1.0.0",
        deployment_mode="paper",
        execution_mode="paper",
        effective_at="2026-11-16T07:05:24Z",
        retired_at="2026-11-16T07:14:58Z",
        status="retired",
        plan_id="plan-paper-temporal-regression",
        persona_capital_binding_id="pcb-paper-temporal-regression",
    )
    event = {
        key: getattr(binding, key)
        for key in (
            "binding_id", "runtime_id", "capital_pool_id", "artifact_id",
            "artifact_version", "plan_id", "persona_capital_binding_id",
        )
    }
    event.update(
        event_id="87654321-4321-4321-8321-cba987654321",
        event_type="trade_decision",
        created_at="2026-11-16T15:05:57+08:00",
        execution_mode="paper",
        deployment_stage="paper",
        target={"strategy_id": binding.artifact_id},
        metrics={"action": "trade_decision_recorded"},
        metadata={"decision_status": "pending_settlement"},
    )
    store = Mock(spec=RuntimeBindingProtocol)
    store.get_binding.return_value = binding
    service = TelemetryIngestService(
        binding_store=store,
        schema_path=str(Path(__file__).with_name("telemetry_event.schema.json")),
    )
    return service, store, binding, event


@pytest.mark.parametrize("created,effective,retired,allowed", [
    # Hosted Root 46486694825 pairs from the task brief.
    ("2026-11-16T15:05:57+08:00", "2026-11-16T07:05:24Z", "2026-11-16T07:14:58Z", True),
    ("2026-11-18T07:47:14+08:00", "2026-11-17T00:00:00Z", "2026-11-18T06:59:58Z", True),
    # Thirty minutes after retirement; before activation despite sorting later.
    ("2026-11-16T15:44:58+08:00", "2026-11-16T07:05:24Z", "2026-11-16T07:14:58Z", False),
    ("2026-11-16T15:00:00+08:00", "2026-11-16T07:05:24Z", "2026-11-16T07:14:58Z", False),
    # Both inclusive ends, written with different offsets on either side.
    ("2026-11-16T15:05:24+08:00", "2026-11-16T07:05:24Z", "2026-11-16T07:14:58Z", True),
    ("2026-11-16T15:14:58+08:00", "2026-11-16T07:05:24Z", "2026-11-16T07:14:58Z", True),
    ("2026-11-16T07:05:24Z", "2026-11-16T02:05:24-05:00", "2026-11-16T15:14:58+08:00", True),
    ("2026-11-16T07:14:58Z", "2026-11-16T15:05:24+08:00", "2026-11-16T02:14:58-05:00", True),
    ("2026-11-16T07:05:57", "2026-11-16T07:05:24", "2026-11-16T07:14:58", True),
    ("2026-11-16T07:05:57Z", "2026-11-16T07:05:24Z", None, True),
])
def test_temporal_window_compares_instants(rows, created, effective, retired, allowed):
    service, store, binding, event = rows
    binding = replace(binding, effective_at=effective, retired_at=retired)
    store.get_binding.return_value = binding
    event["created_at"] = created
    valid, error, resolved = service._validate_evidence_contract(event)
    assert valid is allowed
    if allowed:
        assert error is None
        assert resolved is binding
    else:
        field = "effective_at" if created.endswith("15:00:00+08:00") else "retired_at"
        relation = "precedes binding effective_at" if field == "effective_at" else "is after binding retired_at"
        assert error == (
            f"Event created_at {created!r} {relation} "
            f"{getattr(binding, field)!r} — temporal violation (Evidence E-4)"
        )
        assert resolved is None


@pytest.mark.parametrize("field", ["created_at", "effective_at", "retired_at"])
@pytest.mark.parametrize("aware", [True, False])
def test_datetime_values_are_supported_without_mutating_raw_rows(rows, field, aware):
    service, store, binding, event = rows
    raw = datetime.fromisoformat(
        "2026-11-16T15:05:57+08:00" if aware else "2026-11-16T07:05:57"
    )
    if field == "created_at":
        event[field] = raw
    else:
        binding = replace(binding, **{field: raw})
        store.get_binding.return_value = binding
    assert service._validate_evidence_contract(event) == (True, None, binding)
    assert (event[field] if field == "created_at" else getattr(binding, field)) is raw


@pytest.mark.parametrize("field", ["created_at", "effective_at", "retired_at"])
@pytest.mark.parametrize("raw", ["not-a-timestamp", "", "   ", 0])
def test_unparseable_stamp_is_refused_with_field_and_raw_value(rows, field, raw):
    service, store, binding, event = rows
    if field == "created_at":
        event[field] = raw
    else:
        store.get_binding.return_value = replace(binding, **{field: raw})
    valid, error, resolved = service._validate_evidence_contract(event)
    assert valid is False
    assert resolved is None
    assert "Evidence E-4" in error
    assert field in error
    assert repr(raw) in error


@pytest.mark.parametrize("field", ["created_at", "effective_at"])
def test_required_stamp_cannot_be_missing(rows, field):
    service, store, binding, event = rows
    if field == "created_at":
        event.pop(field)
    else:
        store.get_binding.return_value = replace(binding, effective_at=None)
    valid, error, resolved = service._validate_evidence_contract(event)
    assert valid is False
    assert resolved is None
    assert "Evidence E-4" in error and field in error and "None" in error


@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("field", ["created_at", "effective_at", "retired_at"])
def test_invalid_timestamp_keeps_existing_dlq_tag_on_both_paths(rows, field, duplicate):
    async def scenario():
        service, store, binding, event = rows
        if duplicate:
            assert await service.ingest(event)
        if field == "created_at":
            event = {**event, field: "not-a-timestamp"}
        else:
            store.get_binding.return_value = replace(binding, **{field: "not-a-timestamp"})
        assert not await service.ingest(event)
        entries = service._dlq.get_entries()
        assert len(entries) == 1
        assert entries[0].tags == [TAG_TEMPORAL_VIOLATION]
        assert "Evidence E-4" in entries[0].reason

    asyncio.run(scenario())
