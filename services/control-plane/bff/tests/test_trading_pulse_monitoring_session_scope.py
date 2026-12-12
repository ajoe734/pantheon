"""Trading Pulse joins reconciler sessions only through admitted bindings."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.control_plane.bff.core.owner_reads import selected_tenant
from services.control_plane.bff.management_read_models.service import (
    ManagementService,
    _pulse_matching_record,
)

SNAP = "2026-12-12T15:20:00Z"
SESSION = {
    "session_id": "session-1",
    "binding_id": "b-1",
    "runtime_id": "r-1",
    "deployment_stage": "paper",
    "status": "running",
    "active": True,
}


@pytest.fixture
def fleet():
    binding = {
        "id": "b-1",
        "runtime_id": "r-1",
        "persona_id": "p-1",
        "metadata": {"tenant_id": "tenant-a"},
        "deployment_stage": "paper",
        "status": "active",
    }
    telemetry = {
        "binding_id": "b-1", "runtime_id": "r-1", "tenant_id": "tenant-a",
        "collected_at": SNAP, "pnl": 1.0,
    }
    store = SimpleNamespace(
        list_runtime_bindings=lambda: [
            binding, {**binding, "id": "b-other", "metadata": {"tenant_id": "tenant-b"}},
        ],
        list_personas=lambda: [{"id": "p-1", "tenant_id": "tenant-a"}],
        list_telemetry_summaries=lambda: [telemetry],
        list_paper_runtime_monitoring_sessions=Mock(return_value=[]),
    )
    token = selected_tenant.set("tenant-a")
    try:
        yield store
    finally:
        selected_tenant.reset(token)


def _pulse(fleet, sessions):
    fleet.list_paper_runtime_monitoring_sessions.return_value = sessions
    data = ManagementService(read_store=fleet).get_trading_pulse(snapshot_at=SNAP)["data"]
    fleet.list_paper_runtime_monitoring_sessions.assert_called_once_with()
    row, = data["runtime_rows"]
    assert row["runtime_binding_id"] == "b-1"
    return row, data["summary"]


@pytest.mark.parametrize("key", ["binding_id", "runtime_binding_id"])
def test_scoped_session_without_tenant_survives_foreign_candidate(fleet, key):
    session = dict(SESSION)
    session[key] = session.pop("binding_id")
    foreign = {**SESSION, "tenant_id": "tenant-b", "session_id": "foreign"}
    row, summary = _pulse(fleet, [foreign, session])
    assert row["paper_runtime_monitoring"] == session
    assert row["row_health"]["status"] == "ok"
    assert summary["monitoring_coverage_count"] == 1
    assert summary["missing_monitoring_runtime_ids"] == []


@pytest.mark.parametrize("sessions", [
    [],
    [{**SESSION, "tenant_id": "tenant-b"}],
    [{**SESSION, "binding_id": "b-other"}],
    [{**SESSION, "binding_id": None}],
    [{**SESSION, "deployment_stage": "live"}],
    [{**SESSION, "last_event_at": "2026-12-13T00:00:00Z"}],
])
def test_missing_or_mismatched_session_is_unavailable(fleet, sessions):
    row, summary = _pulse(fleet, sessions)
    assert row["paper_runtime_monitoring"] is None
    assert row["row_health"]["checks"]["paper_runtime_monitoring"]["status"] == "unavailable"
    assert summary["monitoring_coverage_count"] == 0
    assert summary["missing_monitoring_runtime_ids"] == ["r-1"]


def test_source_index_excludes_unscoped_binding_even_with_matching_tenant(fleet):
    fleet.list_paper_runtime_monitoring_sessions.return_value = [
        {**SESSION, "binding_id": "b-other", "tenant_id": "tenant-a"},
        {**SESSION, "tenant_id": "tenant-a"},
    ]
    sources = ManagementService(read_store=fleet)._get_trading_pulse_sources(snapshot_at=SNAP)
    assert set(sources["monitoring_by_binding_id"]) == {"b-1"}


@pytest.mark.parametrize("terminal", [
    {"status": "ended", "active": False, "ended_at": SNAP},
    {"status": "stale"},
])
def test_terminal_session_counts_as_covered_but_degrades_health(fleet, terminal):
    row, summary = _pulse(fleet, [{**SESSION, **terminal}])
    assert row["paper_runtime_monitoring"]["status"] == terminal["status"]
    assert row["row_health"]["status"] == "degraded"
    assert row["row_health"]["checks"]["paper_runtime_monitoring"]["status"] == "degraded"
    assert summary["monitoring_coverage_count"] == 1
    assert summary["missing_monitoring_runtime_ids"] == []


def test_telemetry_still_requires_the_binding_tenant(fleet):
    telemetry, = fleet.list_telemetry_summaries()
    binding = {**fleet.list_runtime_bindings()[0], "tenant_id": telemetry.pop("tenant_id")}
    assert not _pulse_matching_record(telemetry, binding, SNAP)
    row, summary = _pulse(fleet, [SESSION])
    assert row["telemetry_summary"] is None
    assert summary["telemetry_coverage_count"] == 0
