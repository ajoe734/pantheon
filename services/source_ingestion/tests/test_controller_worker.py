from __future__ import annotations

import json
import stat
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from services.source_ingestion import controller_worker
from services.source_ingestion.tests import wall_clock_bounds
from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
from services.source_ingestion import controller_state
from services.source_ingestion.controller_state import (
    ControllerState,
    ControllerStateError,
    ControllerStateStore,
    LEGACY_SCHEMA_VERSION,
    SCHEMA_VERSION,
)
from services.source_ingestion.controller_worker import (
    ControllerConfig,
    ControllerTickError,
    RECONCILE_ONLY_MODE,
    _personas_from_payload,
    _validate_due_state_readback,
    _validate_terminal_readback as _validate_terminal_readback_impl,
    run_controller_tick,
)
from services.source_ingestion.runtime import create_runtime


CONNECTOR_ID = "tw-official-market-datasets"


@pytest.fixture(autouse=True)
def _fixture_connector_has_taiwan_session_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    # The generic fixture connector stands in for a governed Taiwan session connector.
    monkeypatch.setattr(
        controller_worker,
        "_TAIWAN_SESSION_CONNECTOR_IDS",
        controller_worker._TAIWAN_SESSION_CONNECTOR_IDS | {CONNECTOR_ID},
    )
DATASET = "tw_price_daily"
FINAL_TRUTH_LEVEL = "reconciled_live_proof"
SIMULATION_CONNECTOR_ID = "dev-paper-us-equity-simulation"
SIMULATION_DATASET = "us_price_daily"


def _deployment() -> dict[str, Any]:
    return {
        "git_sha": "sha-test",
        "image_digest": "image-test",
        "build_time": "2026-07-14T08:00:00Z",
        "deployment_id": "deployment-test",
        "runtime_instance_id": "runtime-test",
        "identity_observed_at": "2026-07-14T08:00:00Z",
        "identity_complete": True,
    }


def _state(**overrides: Any) -> ControllerState:
    values: dict[str, Any] = {
        "controller_id": "source-ingestion-test:generation-test",
        "controller_name": "source-ingestion-controller",
        "environment": "test",
        "tenant_id": "tenant-test",
        "deployment": _deployment(),
        "started_at": "2026-07-13T00:00:00Z",
    }
    values.update(overrides)
    return ControllerState(**values)


def _config(
    tmp_path: Path,
    *,
    truth_level: str = FINAL_TRUTH_LEVEL,
    mode: str = controller_worker.RECONCILE_AND_PULL_MODE,
    force_connector_ids: tuple[str, ...] = (),
    exclusive_connector_ids: tuple[str, ...] = (),
    frontier_recovery_connector_ids: tuple[str, ...] = (),
) -> ControllerConfig:
    return ControllerConfig(
        api_url="http://source-ingest.test:8097",
        database_url="postgresql://unused",
        interval_seconds=60,
        max_concurrency=2,
        max_ticks=1,
        state_path=tmp_path / "controller-state.json",
        alive_path=None,
        timeout_seconds=5.0,
        lease_seconds=120,
        truth_level=truth_level,
        controller_token="controller-test-token-that-is-at-least-32-characters",
        mode=mode,
        force_connector_ids=force_connector_ids,
        exclusive_connector_ids=exclusive_connector_ids,
        frontier_recovery_connector_ids=frontier_recovery_connector_ids,
    )


def _requirement() -> dict[str, Any]:
    return {
        "dataset": DATASET,
        "market": "TW",
        "cadence": "daily",
        "source_class": "live_pull",
        "connector_candidates": [CONNECTOR_ID],
        "policy_gates": ["public-source-only"],
    }


def _personas() -> tuple[dict[str, Any], ...]:
    return (
        {
            "persona_id": "persona-source-test",
            "required_data_sources": [_requirement()],
        },
    )


def _desired_meta() -> dict[str, Any]:
    return {
        "authority": "file:///desired-state.json",
        "transport": "deployment_file",
        "sha256": "desired-state-sha",
        "persona_count": 1,
        "requirement_count": 1,
        "read_at": "2026-07-14T08:00:00Z",
    }


def _reconcile() -> dict[str, Any]:
    return {
        "desired_state_sha256": "desired-state-sha",
        "summary": {
            "persona_count": 1,
            "total": 1,
            "satisfied": 1,
            "mutated": 0,
            "skipped": 0,
            "conflicts": 0,
            "unsupported": 0,
        },
        "results": [
            {
                "persona_id": "persona-source-test",
                "actions": [
                    {
                        "dataset": DATASET,
                        "connector_id": CONNECTOR_ID,
                        "status": "satisfied",
                    }
                ],
            }
        ],
    }


def _schedule() -> dict[str, Any]:
    return {
        "summary": {
            "total_due": 1,
            "total_run": 1,
            "total_succeeded": 1,
            "total_failed": 0,
        }
    }


def _actual_readback() -> dict[str, Any]:
    captured_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "schema_version": "source_ingest_controller_readback.v1",
        "captured_at": captured_at,
        "controller_state": {
            "controller_id": "source-ingestion-test:generation-test",
            "sequence_no": 1,
            "deployment": _deployment(),
        },
        "requirement_snapshot": {
            "desired_state_sha256": "desired-state-sha",
            "authoritative": True,
            "sequence": 1,
        },
        "connector_count": 1,
        "source_record_count": 1,
        "dlq_count": 0,
        "pending_dlq_count": 0,
        "unresolved_dlq_count": 0,
        "dlq_status_counts": {
            "pending": 0,
            "replayed": 0,
            "duplicate_skipped": 0,
            "replay_failed": 0,
            "schema_rejected": 0,
        },
        "dlq_status_counts_by_connector": {},
        "frontier_backlog": 0,
        "frontier_backlog_by_connector": {},
        "max_lag_seconds": 5,
        "connectors": [
            {
                "connector_id": CONNECTOR_ID,
                "configured": True,
                "desired_state": {
                    "dataset": DATASET,
                    "market": "TW",
                    "cadence": "daily",
                    "source_class": "live_pull",
                    "policy_gates": ["public-source-only"],
                    "policy_gate_results": {
                        "public-source-only": {
                            "passed": True,
                            "authority": "connector_auth_policy",
                        }
                    },
                },
                "connector": {
                    "connector_id": CONNECTOR_ID,
                    "auth_type": "none",
                    "secret_ref_id": None,
                },
                "schedule": {
                    "connector_id": CONNECTOR_ID,
                    "enabled": True,
                    "interval_seconds": 86400,
                },
                "freshness": {
                    "status": "fresh",
                    "is_due": False,
                    "schedule_enabled": True,
                    "staleness_seconds": 5,
                    "last_ingest_run_id": "run-source-test",
                    "latest_run": {
                        "ingest_run_id": "run-source-test",
                        "status": "completed",
                    },
                },
                "latest_source_record": {
                    "source_id": "tw-official:tw_price_daily:test",
                    "connector_id": CONNECTOR_ID,
                    "status": "normalized",
                    "content_ref": "tw-official://tw_price_daily/TWSE/2330/2026-07-14/test",
                    "trace_id": "trace-source-test",
                    "created_at": "2026-07-14T08:00:04Z",
                    "provenance": {
                        "provider": "TWSE OpenAPI",
                        "dataset": DATASET,
                        "available_time": captured_at,
                        "api_endpoint": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                        "access_scope": "public",
                        "license_scope": "public_open_data",
                        "schema_hash": "tw-official-market-record.v1",
                        "source_ingest_run_id": "run-source-test",
                    },
                },
                "source_health": {
                    "source_id": CONNECTOR_ID,
                    "status": "ok",
                    "checked_at": "2026-07-14T08:00:05Z",
                    "last_success_at": "2026-07-14T08:00:04Z",
                    "metadata": {"last_ingest_run_id": "run-source-test"},
                },
            }
        ],
    }


def _large_actual_readback(connector_count: int = 260) -> dict[str, Any]:
    actual = _actual_readback()
    connector_template = actual["connectors"][0]
    connectors = []
    for index in range(connector_count):
        connector_id = f"connector-{index:03d}"
        connector = deepcopy(connector_template)
        connector["connector_id"] = connector_id
        connector["connector"]["connector_id"] = connector_id
        connector["schedule"]["connector_id"] = connector_id
        connector["latest_source_record"]["connector_id"] = connector_id
        connector["latest_source_record"]["source_id"] = f"source-{index:03d}"
        connectors.append(connector)
    actual["connector_count"] = connector_count
    actual["source_record_count"] = connector_count
    actual["connectors"] = connectors
    return actual


def _simulation_requirement() -> dict[str, Any]:
    return {
        "dataset": SIMULATION_DATASET,
        "market": "US",
        "cadence": "daily",
        "source_class": "live_pull",
        "connector_candidates": [SIMULATION_CONNECTOR_ID],
        "policy_gates": ["public-source-only"],
    }


def _validate_terminal_readback(
    *,
    reconcile: dict[str, Any],
    schedule: dict[str, Any],
    actual: dict[str, Any],
    expected_exclusive_connector_ids: tuple[str, ...] = (),
    now: datetime | None = None,
) -> None:
    controller_state = actual["controller_state"]
    _validate_terminal_readback_impl(
        reconcile=reconcile,
        schedule=schedule,
        actual=actual,
        expected_controller_id=controller_state["controller_id"],
        expected_sequence_no=controller_state["sequence_no"],
        expected_deployment=controller_state["deployment"],
        expected_exclusive_connector_ids=expected_exclusive_connector_ids,
        now=now,
    )


class RecordingStateStore(ControllerStateStore):
    def __init__(self, path: Path, events: list[str]) -> None:
        super().__init__(path)
        self.events = events

    def save(self, state: ControllerState) -> None:
        if state.total_successes:
            label = "store.success"
        elif state.total_failures:
            label = "store.failure"
        else:
            label = "store.tick_started"
        self.events.append(label)
        super().save(state)


class RecordingWriter:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.calls: list[dict[str, Any]] = []

    def _record(
        self,
        name: str,
        loop_id: str,
        truth_level: str,
        *,
        reason: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.events.append(f"writer.{name}")
        self.calls.append(
            {
                "name": name,
                "loop_id": loop_id,
                "truth_level": truth_level,
                "reason": reason,
                "kwargs": kwargs,
            }
        )

    async def record_heartbeat(
        self,
        loop_id: str,
        truth_level: str = "scheduled_tick",
        **kwargs: Any,
    ) -> None:
        self._record("heartbeat", loop_id, truth_level, **kwargs)

    async def record_tick(
        self,
        loop_id: str,
        truth_level: str = "scheduled_tick",
        **kwargs: Any,
    ) -> None:
        self._record("tick", loop_id, truth_level, **kwargs)

    async def record_success(
        self,
        loop_id: str,
        truth_level: str = "scheduled_tick",
        **kwargs: Any,
    ) -> None:
        self._record("success", loop_id, truth_level, **kwargs)

    async def record_failure(
        self,
        loop_id: str,
        reason: str,
        truth_level: str = "scheduled_tick",
        **kwargs: Any,
    ) -> None:
        self._record("failure", loop_id, truth_level, reason=reason, **kwargs)

    async def record_repair(
        self,
        loop_id: str,
        reason: str,
        truth_level: str = "scheduled_tick",
        **kwargs: Any,
    ) -> None:
        self._record("repair", loop_id, truth_level, reason=reason, **kwargs)


def _call(writer: RecordingWriter, name: str) -> dict[str, Any]:
    return next(call for call in writer.calls if call["name"] == name)


def _patch_successful_tick(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    expected_force_connector_ids: list[str] | None = None,
    expected_exclusive_connector_ids: list[str] | None = None,
) -> None:
    def load_desired_state(*, timeout_seconds: float) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
        assert timeout_seconds == 5.0
        events.append("load_desired_state")
        return _personas(), _desired_meta()

    def reconcile_desired_state(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["personas"] == _personas()
        events.append("reconcile_desired_state")
        return _reconcile()

    def run_schedule_tick(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["max_concurrency"] == 2
        assert kwargs["force_connector_ids"] == (expected_force_connector_ids or [])
        assert kwargs["exclusive_connector_ids"] == (expected_exclusive_connector_ids or [])
        assert kwargs["controller_token"] == "controller-test-token-that-is-at-least-32-characters"
        events.append("run_schedule_tick")
        schedule = _schedule()
        schedule["summary"]["exclusive_connector_count"] = len(expected_exclusive_connector_ids or [])
        return schedule

    def read_actual_state(**kwargs: Any) -> dict[str, Any]:
        events.append("read_actual_state")
        return _actual_readback()

    original_validate = controller_worker._validate_terminal_readback

    def validate_terminal_readback(**kwargs: Any) -> int:
        events.append("validate_terminal_readback")
        return original_validate(**kwargs)

    monkeypatch.setattr(controller_worker, "load_desired_state", load_desired_state)
    monkeypatch.setattr(controller_worker, "reconcile_desired_state", reconcile_desired_state)
    monkeypatch.setattr(controller_worker, "run_schedule_tick", run_schedule_tick)
    monkeypatch.setattr(controller_worker, "read_actual_state", read_actual_state)
    monkeypatch.setattr(controller_worker, "_validate_terminal_readback", validate_terminal_readback)


def _patch_successful_reconcile_only_tick(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
) -> None:
    def load_desired_state(*, timeout_seconds: float) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
        assert timeout_seconds == 5.0
        events.append("load_desired_state")
        return _personas(), _desired_meta()

    def reconcile_desired_state(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["personas"] == _personas()
        events.append("reconcile_desired_state")
        return _reconcile()

    def read_actual_state(**kwargs: Any) -> dict[str, Any]:
        events.append("read_actual_state")
        return _actual_readback()

    original_validate = controller_worker._validate_due_state_readback

    def validate_due_state_readback(**kwargs: Any) -> None:
        events.append("validate_due_state_readback")
        original_validate(**kwargs)

    def forbidden_provider_tick(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("reconcile-only controller must not execute provider schedules")

    monkeypatch.setattr(controller_worker, "load_desired_state", load_desired_state)
    monkeypatch.setattr(controller_worker, "reconcile_desired_state", reconcile_desired_state)
    monkeypatch.setattr(controller_worker, "read_actual_state", read_actual_state)
    monkeypatch.setattr(controller_worker, "_validate_due_state_readback", validate_due_state_readback)
    monkeypatch.setattr(controller_worker, "run_schedule_tick", forbidden_provider_tick)


def test_config_allows_unbounded_reconcile_only_without_provider_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MODE", "reconcile_only")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL", "scheduled_tick")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MAX_TICKS", "0")
    monkeypatch.delenv("SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS", raising=False)
    monkeypatch.setattr(
        controller_worker,
        "load_controller_token",
        lambda **kwargs: "controller-test-token-that-is-at-least-32-characters",
    )

    config = controller_worker.config_from_env()

    assert config.mode == "reconcile_only"
    assert config.max_ticks == 0
    assert config.force_connector_ids == ()
    assert config.exclusive_connector_ids == ()
    assert config.frontier_recovery_connector_ids == ()


def test_config_rejects_unbounded_provider_pull_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MODE", "reconcile_and_pull")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL", "reconciled_live_proof")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MAX_TICKS", "0")

    with pytest.raises(ValueError, match="MAX_TICKS between 1 and 24"):
        controller_worker.config_from_env()


def test_config_rejects_provider_selection_in_reconcile_only_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MODE", "reconcile_only")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL", "scheduled_tick")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MAX_TICKS", "0")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS", CONNECTOR_ID)

    with pytest.raises(ValueError, match="must not select provider"):
        controller_worker.config_from_env()


def test_config_rejects_frontier_recovery_in_reconcile_only_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MODE", "reconcile_only")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL", "scheduled_tick")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_MAX_TICKS", "0")
    monkeypatch.delenv("SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS", raising=False)
    monkeypatch.setenv(
        "SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS",
        "historical-static-connector",
    )

    with pytest.raises(ValueError, match="must not select provider"):
        controller_worker.config_from_env()


def test_controller_state_store_round_trips_all_restart_truth(tmp_path: Path) -> None:
    state = _state()
    state.record_tick_started()
    state.record_success(
        desired_state=_desired_meta(),
        reconcile={"connector_ids": [CONNECTOR_ID]},
        schedule={"summary": _schedule()["summary"]},
        actual_readback={"connector_count": 1, "source_record_count": 1},
    )
    store = ControllerStateStore(tmp_path / "controller-state.json")

    store.save(state)

    loaded = store.load()
    assert loaded == state
    assert loaded is not None
    assert loaded.to_dict() == state.to_dict()


def test_controller_state_store_rejects_checksum_corruption(tmp_path: Path) -> None:
    path = tmp_path / "controller-state.json"
    store = ControllerStateStore(path)
    store.save(_state())
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["state"]["deployment"]["git_sha"] = "tampered-without-checksum-update"
    path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(ControllerStateError, match="checksum mismatch"):
        store.load()


def test_controller_state_counts_ticks_missed_while_worker_was_down() -> None:
    now = datetime(2026, 7, 14, 8, 5, tzinfo=timezone.utc)
    state = _state(last_tick_at=(now - timedelta(seconds=190)).isoformat())

    missed = state.record_startup_missed(interval_seconds=60, now=now)

    assert missed == 2
    assert state.startup_missed_ticks == 2


def test_controller_state_failure_projection_stays_bounded_across_100_ticks() -> None:
    state = _state()
    serialized_sizes: list[int] = []

    for tick in range(100):
        actual = _large_actual_readback()
        actual["controller_state"] = {
            "controller_id": state.controller_id,
            "previous_snapshot": state.to_dict(),
        }
        actual["captured_at"] = f"2026-07-14T08:{tick:02d}:00Z"
        state.record_failure(
            stage="actual_readback",
            reason="bounded test failure",
            reconcile={"results": [{"actions": [{"connector_id": "connector-000"}]}]},
            schedule={"summary": {"total_due": 260, "total_failed": 1}},
            actual_readback=actual,
        )
        serialized = state.to_dict()
        serialized_sizes.append(len(json.dumps(serialized, sort_keys=True)))
        assert "controller_state" not in serialized["actual_readback"]
        assert serialized["actual_readback"]["terminal_connectors"]["count"] == 260
        assert len(serialized["actual_readback"]["terminal_connectors"]["items"]) == 260

    assert max(serialized_sizes) < 200_000
    assert max(serialized_sizes) - min(serialized_sizes) < 1_024


def test_controller_state_store_migrates_legacy_state_with_read_only_backup(tmp_path: Path) -> None:
    path = tmp_path / "controller-state.json"
    legacy_payload = _state().to_dict()
    legacy_payload["schema_version"] = LEGACY_SCHEMA_VERSION
    legacy_payload["reconcile"] = {
        "results": [
            {"actions": [{"connector_id": "connector-000"}, {"connector_id": "connector-259"}]}
        ]
    }
    legacy_payload["schedule"] = {"summary": {"total_due": 260, "total_succeeded": 260}}
    legacy_payload["actual_readback"] = _large_actual_readback()
    prior_snapshot = deepcopy(legacy_payload)
    legacy_payload["actual_readback"]["controller_state"] = {"prior_state": prior_snapshot}
    path.write_text(
        json.dumps(
            {
                "state": legacy_payload,
                "checksum_algorithm": "sha256",
                "checksum": controller_state._checksum(legacy_payload),
            }
        ),
        encoding="utf-8",
    )

    store = ControllerStateStore(path)
    migrated = store.load()

    assert migrated is not None
    assert migrated.reconcile["connector_inventory"]["connector_ids"] == ["connector-000", "connector-259"]
    assert migrated.schedule["summary"]["total_due"] == 260
    assert migrated.actual_readback["terminal_connectors"]["items"][259]["terminal"]["source_id"] == "source-259"
    assert "controller_state" not in migrated.actual_readback

    store.save(migrated)

    rewritten = json.loads(path.read_text(encoding="utf-8"))
    backups = list(tmp_path.glob("controller-state.json.legacy-v1-*.json"))
    assert rewritten["state"]["schema_version"] == SCHEMA_VERSION
    assert len(backups) == 1
    assert (backups[0].stat().st_mode & stat.S_IWUSR) == 0
    assert json.loads(backups[0].read_text(encoding="utf-8"))["state"]["schema_version"] == LEGACY_SCHEMA_VERSION


@pytest.mark.parametrize(
    "payload",
    [
        {"personas": ["not-a-persona-object"]},
        {
            "personas": [
                {
                    "persona_id": "persona-source-test",
                    "required_data_sources": ["not-a-requirement-object"],
                }
            ]
        },
    ],
)
def test_personas_from_payload_rejects_malformed_items(payload: dict[str, Any]) -> None:
    with pytest.raises(ControllerTickError) as raised:
        _personas_from_payload(payload)

    assert raised.value.stage == "desired_state_validate"


def test_personas_from_payload_rejects_duplicate_requirement_within_persona() -> None:
    requirement = _requirement()
    payload = {
        "personas": [
            {
                "persona_id": "persona-source-test",
                "required_data_sources": [requirement, deepcopy(requirement)],
            }
        ]
    }

    with pytest.raises(ControllerTickError) as raised:
        _personas_from_payload(payload)

    assert raised.value.stage == "desired_state_validate"
    assert "duplicate" in str(raised.value).lower()


@pytest.mark.parametrize(
    "persona",
    [
        {"persona_id": "persona-source-test"},
        {"persona_id": "persona-source-test", "required_data_sources": None},
        {"persona_id": "persona-source-test", "requiredDataSources": []},
    ],
)
def test_personas_from_payload_rejects_missing_or_null_required_data_sources(
    persona: dict[str, Any],
) -> None:
    with pytest.raises(ControllerTickError) as raised:
        _personas_from_payload({"personas": [persona]})

    assert raised.value.stage == "desired_state_validate"
    assert "required_data_sources" in str(raised.value)


def test_personas_from_payload_accepts_explicit_empty_required_data_sources() -> None:
    assert _personas_from_payload(
        {
            "personas": [
                {
                    "persona_id": "persona-source-test",
                    "required_data_sources": [],
                }
            ]
        }
    ) == (
        {
            "persona_id": "persona-source-test",
            "required_data_sources": [],
        },
    )


def test_personas_from_payload_accepts_authoritative_empty_snapshot() -> None:
    assert _personas_from_payload({"personas": [], "authoritative_snapshot": True}) == ()


def test_terminal_readback_accepts_fresh_matching_provenance_rich_connector() -> None:
    _validate_terminal_readback(
        reconcile=_reconcile(),
        schedule=_schedule(),
        actual=_actual_readback(),
    )


def test_due_state_readback_accepts_connector_schedule_without_provider_proof() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["latest_source_record"] = None
    actual["connectors"][0]["source_health"] = None
    actual["source_record_count"] = 0
    pre_actual = deepcopy(actual)

    _validate_due_state_readback(
        reconcile=_reconcile(),
        pre_actual=pre_actual,
        actual=actual,
        expected_controller_id="source-ingestion-test:generation-test",
        expected_sequence_no=1,
        expected_deployment=_deployment(),
    )


@pytest.mark.parametrize("field", ["source_record_count", "dlq_count", "frontier_backlog"])
def test_due_state_readback_rejects_provider_side_effects(field: str) -> None:
    pre_actual = _actual_readback()
    actual = deepcopy(pre_actual)
    actual[field] += 1

    with pytest.raises(ControllerTickError, match="reconcile-only tick changed") as raised:
        _validate_due_state_readback(
            reconcile=_reconcile(),
            pre_actual=pre_actual,
            actual=actual,
            expected_controller_id="source-ingestion-test:generation-test",
            expected_sequence_no=1,
            expected_deployment=_deployment(),
        )

    assert raised.value.stage == "provider_boundary"


def test_terminal_readback_accepts_resolved_historical_dead_letters() -> None:
    actual = _actual_readback()
    actual["dlq_count"] = 1
    actual["dlq_status_counts"]["replayed"] = 1

    _validate_terminal_readback(
        reconcile=_reconcile(),
        schedule=_schedule(),
        actual=actual,
    )


@pytest.mark.parametrize("value", [None, True, -1, "0"])
def test_terminal_readback_rejects_invalid_pending_dead_letter_count(value: object) -> None:
    actual = _actual_readback()
    actual["pending_dlq_count"] = value

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_missing_pending_dead_letter_count() -> None:
    actual = _actual_readback()
    actual.pop("pending_dlq_count")

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_unresolved_dead_letter() -> None:
    actual = _actual_readback()
    actual["dlq_count"] = 1
    actual["pending_dlq_count"] = 1
    actual["unresolved_dlq_count"] = 1
    actual["dlq_status_counts"]["pending"] = 1

    with pytest.raises(ControllerTickError, match="unresolved dead-letter") as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


@pytest.mark.parametrize("status", ["replay_failed", "schema_rejected"])
def test_terminal_readback_rejects_nonpending_unresolved_dead_letter(status: str) -> None:
    actual = _actual_readback()
    actual["dlq_count"] = 1
    actual["unresolved_dlq_count"] = 1
    actual["dlq_status_counts"][status] = 1

    with pytest.raises(ControllerTickError, match="unresolved dead-letter") as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda actual: actual.update({"dlq_count": 1}),
        lambda actual: actual["dlq_status_counts"].update({"pending": 1}),
        lambda actual: actual["dlq_status_counts"].pop("replayed"),
        lambda actual: actual["dlq_status_counts"].update({"unexpected": 0}),
    ],
)
def test_terminal_readback_rejects_contradictory_dead_letter_counts(mutate: Any) -> None:
    actual = _actual_readback()
    mutate(actual)

    with pytest.raises(ControllerTickError, match="contradictory dead-letter counts") as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


@pytest.mark.parametrize("value", [None, True, -1, "0"])
def test_terminal_readback_rejects_invalid_frontier_backlog(value: object) -> None:
    actual = _actual_readback()
    actual["frontier_backlog"] = value

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_unresolved_frontier_backlog() -> None:
    actual = _actual_readback()
    actual["frontier_backlog"] = 1
    actual["frontier_backlog_by_connector"] = {CONNECTOR_ID: 1}

    with pytest.raises(ControllerTickError, match="unresolved frontier") as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def _frontier_item(
    frontier_id: str,
    connector_id: str,
    *,
    status: str,
    attempts: int,
) -> dict[str, Any]:
    return {
        "frontier_id": frontier_id,
        "connector_id": connector_id,
        "status": status,
        "attempts": attempts,
        "max_attempts": 2,
        "available_at": "2026-08-21T04:44:11Z",
        "updated_at": "2026-08-21T04:44:11Z",
        "last_error": (
            "stale running frontier recovered after worker restart"
            if status == "retry"
            else None
        ),
    }


def test_explicit_frontier_recovery_runs_one_exact_connector_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frontier = [
        _frontier_item("frontier-a", "historical-a", status="retry", attempts=1),
        _frontier_item("frontier-b", "historical-b", status="queued", attempts=0),
        _frontier_item("frontier-primary", CONNECTOR_ID, status="queued", attempts=0),
    ]
    calls: list[dict[str, Any]] = []

    def read_frontier_state(**kwargs: Any) -> tuple[dict[str, Any], ...]:
        return tuple(deepcopy(frontier))

    def run_schedule_tick(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        connector_id = kwargs["exclusive_connector_ids"][0]
        item = next(
            row
            for row in frontier
            if row["connector_id"] == connector_id and row["status"] in {"queued", "retry"}
        )
        item["status"] = "done"
        ingest_run_id = f"ingest-{item['frontier_id']}"
        item["ingest_run_id"] = ingest_run_id
        return {
            "summary": {"total_ran": 1, "total_failed": 0},
            "failed": [],
            "ran": [
                {
                    "connector_id": connector_id,
                    "frontier": deepcopy(item),
                    "run": {"ingest_run_id": ingest_run_id, "status": "completed"},
                }
            ],
        }

    monkeypatch.setattr(controller_worker, "read_frontier_state", read_frontier_state)
    monkeypatch.setattr(controller_worker, "run_schedule_tick", run_schedule_tick)

    result = controller_worker.recover_explicit_frontier(
        api_url="http://source-ingest.test:8097",
        recovery_connector_ids=("historical-a", "historical-b"),
        allowed_pending_connector_ids=(CONNECTOR_ID,),
        controller_token="controller-test-token-that-is-at-least-32-characters",
        timeout_seconds=5.0,
    )

    assert result["status"] == "converged"
    assert result["requested_connector_count"] == 2
    assert result["recovered_item_count"] == 2
    assert [call["max_concurrency"] for call in calls] == [1, 1]
    assert [call["force_connector_ids"] for call in calls] == [
        ["historical-a"],
        ["historical-b"],
    ]
    assert [call["exclusive_connector_ids"] for call in calls] == [
        ["historical-a"],
        ["historical-b"],
    ]
    assert next(row for row in frontier if row["connector_id"] == CONNECTOR_ID)["status"] == "queued"


def test_explicit_frontier_recovery_rejects_unclassified_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        controller_worker,
        "read_frontier_state",
        lambda **kwargs: (
            _frontier_item("frontier-approved", "historical-a", status="retry", attempts=1),
            _frontier_item("frontier-unexpected", "unexpected", status="queued", attempts=0),
        ),
    )

    with pytest.raises(ControllerTickError, match="outside the explicit recovery boundary") as raised:
        controller_worker.recover_explicit_frontier(
            api_url="http://source-ingest.test:8097",
            recovery_connector_ids=("historical-a",),
            controller_token="controller-test-token-that-is-at-least-32-characters",
            timeout_seconds=5.0,
        )

    assert raised.value.stage == "frontier_recovery"


def test_explicit_frontier_recovery_rejects_nonterminal_scheduler_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _frontier_item("frontier-approved", "historical-a", status="retry", attempts=1)
    monkeypatch.setattr(
        controller_worker,
        "read_frontier_state",
        lambda **kwargs: (deepcopy(item),),
    )
    monkeypatch.setattr(
        controller_worker,
        "run_schedule_tick",
        lambda **kwargs: {
            "summary": {"total_ran": 0, "total_failed": 1},
            "failed": [{"connector_id": "historical-a", "error": "provider failed"}],
            "ran": [],
        },
    )

    with pytest.raises(ControllerTickError, match="did not terminalize") as raised:
        controller_worker.recover_explicit_frontier(
            api_url="http://source-ingest.test:8097",
            recovery_connector_ids=("historical-a",),
            controller_token="controller-test-token-that-is-at-least-32-characters",
            timeout_seconds=5.0,
        )

    assert raised.value.stage == "frontier_recovery"
def test_terminal_readback_accepts_unrelated_backlog_for_explicit_exclusive_scope() -> None:
    actual = _actual_readback()
    actual["frontier_backlog"] = 2
    actual["frontier_backlog_by_connector"] = {"unrelated-connector": 2}
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1

    validated_backlog = _validate_terminal_readback_impl(
        reconcile=_reconcile(),
        schedule=schedule,
        actual=actual,
        expected_controller_id=actual["controller_state"]["controller_id"],
        expected_sequence_no=actual["controller_state"]["sequence_no"],
        expected_deployment=actual["controller_state"]["deployment"],
        expected_exclusive_connector_ids=(CONNECTOR_ID,),
    )

    assert validated_backlog == 0


def test_terminal_readback_rejects_target_backlog_for_explicit_exclusive_scope() -> None:
    actual = _actual_readback()
    actual["frontier_backlog"] = 3
    actual["frontier_backlog_by_connector"] = {CONNECTOR_ID: 1, "unrelated-connector": 2}
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1

    with pytest.raises(ControllerTickError, match="selected connector scope"):
        _validate_terminal_readback(
            reconcile=_reconcile(),
            schedule=schedule,
            actual=actual,
            expected_exclusive_connector_ids=(CONNECTOR_ID,),
        )


@pytest.mark.parametrize(
    "backlog_by_connector",
    [None, {CONNECTOR_ID: 0}, {CONNECTOR_ID: True}, {CONNECTOR_ID: 2}],
)
def test_terminal_readback_rejects_contradictory_frontier_counts(
    backlog_by_connector: object,
) -> None:
    actual = _actual_readback()
    actual["frontier_backlog"] = 1
    actual["frontier_backlog_by_connector"] = backlog_by_connector

    with pytest.raises(ControllerTickError, match="contradictory frontier counts"):
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)


def test_failure_truth_uses_only_internally_consistent_unresolved_dlq_count() -> None:
    actual = _actual_readback()
    assert controller_worker._trusted_unresolved_dlq_count(actual) == 0

    actual["dlq_count"] = 1
    actual["pending_dlq_count"] = 1
    actual["unresolved_dlq_count"] = 1
    actual["dlq_status_counts"]["pending"] = 1
    assert controller_worker._trusted_unresolved_dlq_count(actual) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda actual: actual.update({"unresolved_dlq_count": -1}),
        lambda actual: actual.update({"pending_dlq_count": 1}),
        lambda actual: actual.update({"dlq_count": 1}),
        lambda actual: actual["dlq_status_counts"].pop("schema_rejected"),
    ],
)
def test_failure_truth_preserves_prior_dlq_count_on_contradictory_readback(mutate: Any) -> None:
    actual = _actual_readback()
    mutate(actual)

    assert controller_worker._trusted_unresolved_dlq_count(actual) is None


def test_terminal_readback_rejects_missing_authoritative_connector() -> None:
    actual = _actual_readback()
    actual["connectors"] = []

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_record_from_wrong_connector() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "wrong-connector"

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_stale_connector() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["freshness"].update(
        {"status": "due", "is_due": True, "staleness_seconds": 172800}
    )

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


@pytest.mark.parametrize("wrong_field", ["desired_state", "provenance"])
def test_terminal_readback_rejects_wrong_dataset(wrong_field: str) -> None:
    actual = _actual_readback()
    if wrong_field == "desired_state":
        actual["connectors"][0]["desired_state"]["dataset"] = "tw_institutional_flow"
    else:
        actual["connectors"][0]["latest_source_record"]["provenance"]["dataset"] = "tw_institutional_flow"

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


@pytest.mark.parametrize(
    "missing_key",
    ["provider", "dataset", "available_time", "api_endpoint", "license_scope", "schema_hash"],
)
def test_terminal_readback_rejects_incomplete_provenance(missing_key: str) -> None:
    actual = _actual_readback()
    actual["connectors"][0]["latest_source_record"]["provenance"].pop(missing_key)

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_failed_source_health() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["source_health"]["status"] = "failed"

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert raised.value.stage == "actual_readback"


def test_terminal_readback_rejects_stale_provider_data_even_after_fresh_ingest() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2020-01-01T00:00:00Z"

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback(reconcile=_reconcile(), schedule=_schedule(), actual=actual)

    assert "source_data_stale" in str(raised.value)


def test_terminal_readback_rejects_deployment_identity_contradiction() -> None:
    actual = _actual_readback()
    actual["controller_state"]["deployment"]["git_sha"] = "sha-contradicted"

    with pytest.raises(ControllerTickError) as raised:
        _validate_terminal_readback_impl(
            reconcile=_reconcile(),
            schedule=_schedule(),
            actual=actual,
            expected_controller_id="source-ingestion-test:generation-test",
            expected_sequence_no=1,
            expected_deployment=_deployment(),
        )

    assert raised.value.stage == "actual_readback"


def test_run_controller_tick_orders_terminal_success_after_readback_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(tmp_path)
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(monkeypatch, events)

    result = run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert result["status"] == "ok"
    assert state.total_ticks == 1
    assert state.total_successes == 1
    assert ControllerStateStore(config.state_path).load() == state
    assert events == [
        "store.tick_started",
        "read_actual_state",
        "load_desired_state",
        "writer.heartbeat",
        "writer.tick",
        "reconcile_desired_state",
        "run_schedule_tick",
        "read_actual_state",
        "validate_terminal_readback",
        "writer.success",
        "store.success",
    ]
    assert _call(writer, "heartbeat")["truth_level"] == "scheduled_tick"
    assert _call(writer, "tick")["truth_level"] == "scheduled_tick"
    assert _call(writer, "success")["truth_level"] == FINAL_TRUTH_LEVEL
    assert _call(writer, "success")["kwargs"]["dlq_count"] == 0


def test_run_controller_tick_reconcile_only_never_executes_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(
        tmp_path,
        truth_level="scheduled_tick",
        mode=RECONCILE_ONLY_MODE,
    )
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_reconcile_only_tick(monkeypatch, events)

    result = run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert result["status"] == "ok"
    assert result["controller_mode"] == "reconcile_only"
    assert result["provider_egress_attempted"] is False
    assert result["schedule_summary"] == {
        "total_reconciled_connectors": 1,
        "total_provider_pulls": 0,
    }
    assert events == [
        "store.tick_started",
        "read_actual_state",
        "load_desired_state",
        "writer.heartbeat",
        "writer.tick",
        "reconcile_desired_state",
        "read_actual_state",
        "validate_due_state_readback",
        "writer.success",
        "store.success",
    ]
    success = _call(writer, "success")
    assert success["truth_level"] == "scheduled_tick"
    assert success["kwargs"]["payload"]["provider_egress_attempted"] is False


def test_schedule_summary_bounds_failed_connectors_and_survives_resummary() -> None:
    schedule = {
        "failed": [{"connector_id": f"connector-{index:02d}", "error": f"error {index}"} for index in range(40)]
        + ["not-a-mapping"],
        "summary": {"total_failed": 41},
    }

    summary = controller_state.summarize_schedule(schedule)

    assert len(summary["failed"]) == controller_state.MAX_FAILED_CONNECTORS
    assert summary["failed"][0] == {"connector_id": "connector-00", "error": "error 0"}
    assert controller_state.summarize_schedule(summary) == summary
    assert controller_state.summarize_schedule({"summary": {"total_failed": 0}})["failed"] == []


def _run_main_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> dict[str, Any]:
    def failing_tick(**kwargs: Any) -> dict[str, Any]:
        raise error

    monkeypatch.setattr(controller_worker, "config_from_env", lambda: _config(tmp_path))
    monkeypatch.setattr(controller_worker, "_new_state", lambda: _state())
    monkeypatch.setattr(controller_worker, "build_loop_writer", lambda **kwargs: RecordingWriter([]))
    monkeypatch.setattr(controller_worker, "run_controller_tick", failing_tick)

    assert controller_worker.main() == 1
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_main_failure_line_names_failed_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = ControllerTickError(
        "schedule",
        "scheduled source tick reported 1 failed connector(s)",
        schedule={
            "failed": [{"connector_id": CONNECTOR_ID, "error": "upstream returned HTTP 503"}],
            "summary": {"total_failed": 1},
        },
    )

    line = _run_main_once(tmp_path, monkeypatch, capsys, error)

    assert line["status"] == "failed"
    assert line["stage"] == "schedule"
    assert line["failed_connectors"] == [{"connector_id": CONNECTOR_ID, "error": "upstream returned HTTP 503"}]


def test_main_failure_line_is_unchanged_without_schedule_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    line = _run_main_once(
        tmp_path,
        monkeypatch,
        capsys,
        ControllerTickError("reconcile_contract", "reconcile response is missing summary"),
    )

    assert set(line) == {"tick", "status", "stage", "error", "state_sequence_no"}


def test_main_skips_cadence_sleep_only_while_continuation_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    results = iter([{"status": "ok", "continuation_pending": True}, {"status": "ok", "continuation_pending": False}])
    sleeps: list[float] = []
    config = replace(_config(tmp_path), max_ticks=3, interval_seconds=60)
    monkeypatch.setattr(controller_worker, "config_from_env", lambda: config)
    monkeypatch.setattr(controller_worker, "_new_state", lambda: _state())
    monkeypatch.setattr(controller_worker, "build_loop_writer", lambda **kwargs: RecordingWriter([]))
    monkeypatch.setattr(controller_worker, "run_controller_tick", lambda **kwargs: next(results, {"status": "ok"}))
    monkeypatch.setattr(controller_worker.time, "sleep", sleeps.append)

    assert controller_worker.main() == 0
    capsys.readouterr()
    assert sleeps == [controller_worker.CONTINUATION_PAUSE_SECONDS, 60]


def test_run_controller_tick_exclusively_selects_governed_bounded_connector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(
        tmp_path,
        force_connector_ids=("unrelated-force",),
        exclusive_connector_ids=(CONNECTOR_ID,),
    )
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(
        monkeypatch,
        events,
        expected_force_connector_ids=[CONNECTOR_ID],
        expected_exclusive_connector_ids=[CONNECTOR_ID],
    )

    result = run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert result["status"] == "ok"
    assert events.count("run_schedule_tick") == 1
    success = _call(writer, "success")
    assert success["kwargs"]["backlog"] == 0
    assert success["kwargs"]["payload"]["actual_readback"]["validated_frontier_backlog"] == 0
    assert success["kwargs"]["payload"]["actual_readback"]["validated_frontier_connector_ids"] == [CONNECTOR_ID]


def test_run_controller_tick_recovers_explicit_frontier_before_primary_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(
        tmp_path,
        exclusive_connector_ids=(CONNECTOR_ID,),
        frontier_recovery_connector_ids=("historical-static",),
    )
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(
        monkeypatch,
        events,
        expected_force_connector_ids=[CONNECTOR_ID],
        expected_exclusive_connector_ids=[CONNECTOR_ID],
    )

    def recover_explicit_frontier(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["recovery_connector_ids"] == ("historical-static",)
        assert kwargs["allowed_pending_connector_ids"] == [CONNECTOR_ID]
        assert kwargs["controller_token"] == "controller-test-token-that-is-at-least-32-characters"
        events.append("recover_explicit_frontier")
        return {
            "status": "converged",
            "requested_connector_count": 1,
            "recovered_item_count": 1,
        }

    monkeypatch.setattr(
        controller_worker,
        "recover_explicit_frontier",
        recover_explicit_frontier,
    )

    result = run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert events.index("recover_explicit_frontier") < events.index("run_schedule_tick")
    assert result["frontier_recovery"] == {
        "status": "converged",
        "requested_connector_count": 1,
        "recovered_item_count": 1,
    }
    success = _call(writer, "success")
    assert success["kwargs"]["payload"]["frontier_recovery"] == result["frontier_recovery"]


def test_operation_fingerprint_binds_frontier_recovery_allowlist() -> None:
    without_recovery = controller_worker.compute_request_fingerprint(
        mode=controller_worker.RECONCILE_AND_PULL_MODE,
        exclusive_connector_ids=(CONNECTOR_ID,),
    )
    with_recovery = controller_worker.compute_request_fingerprint(
        mode=controller_worker.RECONCILE_AND_PULL_MODE,
        exclusive_connector_ids=(CONNECTOR_ID,),
        frontier_recovery_connector_ids=("historical-static",),
    )

    assert without_recovery != with_recovery


def test_run_controller_tick_persists_explicit_failure_with_nonterminal_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(tmp_path, truth_level="proven_live_evidence")
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)

    def read_pre_actual_state(**kwargs: Any) -> dict[str, Any]:
        events.append("read_actual_state")
        return _actual_readback()

    def fail_desired_state(*, timeout_seconds: float) -> Any:
        events.append("load_desired_state")
        raise ControllerTickError("desired_state_read", "authoritative snapshot unavailable")

    monkeypatch.setattr(controller_worker, "read_actual_state", read_pre_actual_state)
    monkeypatch.setattr(controller_worker, "load_desired_state", fail_desired_state)

    with pytest.raises(ControllerTickError) as raised:
        run_controller_tick(config=config, state=state, store=store, writer=writer)

    persisted = ControllerStateStore(config.state_path).load()
    assert raised.value.stage == "desired_state_read"
    assert persisted is not None
    assert persisted.last_failure_stage == "desired_state_read"
    assert persisted.last_failure_reason == "authoritative snapshot unavailable"
    assert persisted.consecutive_failures == 1
    assert persisted.total_failures == 1
    assert persisted.total_successes == 0
    assert events == [
        "store.tick_started",
        "read_actual_state",
        "load_desired_state",
        "store.failure",
        "writer.failure",
    ]
    assert _call(writer, "failure")["truth_level"] == "scheduled_tick"
    assert _call(writer, "failure")["kwargs"]["dlq_count"] is None


def test_run_controller_tick_records_repair_after_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    config = _config(tmp_path)
    state = _state(consecutive_failures=2, total_failures=2)
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(monkeypatch, events)

    run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert state.consecutive_failures == 0
    assert state.last_repair_at is not None
    assert [call["name"] for call in writer.calls][-2:] == ["success", "repair"]
    assert events.index("writer.success") < events.index("writer.repair")
    persisted = ControllerStateStore(config.state_path).load()
    assert persisted is not None
    assert persisted.last_repair_at == state.last_repair_at


def test_refresh_runtime_identity_replaces_stale_persisted_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state(sequence_no=7, total_successes=3)
    monkeypatch.setenv("GIT_SHA", "sha-current")
    monkeypatch.setenv("IMAGE_DIGEST", "image-current")
    monkeypatch.setenv("BUILD_TIME", "2026-07-14T08:00:00Z")
    monkeypatch.setenv("SOURCE_INGEST_DEPLOYMENT_ID", "deployment-current")
    monkeypatch.setenv("PANTHEON_ENV", "test")
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-test")
    monkeypatch.setenv("PANTHEON_CONTROLLER_ID", "source-ingestion-current")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_GENERATION_ID", "generation-current")

    refreshed = controller_worker.refresh_runtime_identity(state)

    assert refreshed.deployment["git_sha"] == "sha-current"
    assert refreshed.deployment["image_digest"] == "image-current"
    assert refreshed.deployment["build_time"] == "2026-07-14T08:00:00Z"
    assert refreshed.deployment["deployment_id"] == "deployment-current"
    assert refreshed.deployment["identity_complete"] is True
    assert refreshed.deployment["runtime_instance_id"]
    assert refreshed.controller_id == "source-ingestion-current:generation-current"
    assert refreshed.sequence_no == 7
    assert refreshed.total_successes == 3


def test_terminal_readback_accepts_weekend_taiwan_official_market_bounded_refresh() -> None:
    # Reproducer for run 33283640789:
    # Friday 2026-08-28 official session close evaluated on Sunday 2026-08-30 with fresh receipt.
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"].update(
        {
            "status": "fresh",
            "is_due": False,
            "staleness_seconds": 5,
            "last_success_at": "2026-08-30T01:00:00Z",
            "last_ingest_run_id": "run-tw-weekend",
            "latest_run": {"ingest_run_id": "run-tw-weekend", "status": "completed"},
        }
    )
    actual["connectors"][0]["latest_source_record"].update(
        {
            "source_id": "tw-official:tw_price_daily:TWSE:2330:weekend-proof",
            "connector_id": "tw-twse-tpex-official-market",
            "status": "normalized",
            "provenance": {
                "provider": "TWSE OpenAPI",
                "dataset": DATASET,
                "available_time": "2026-08-28T05:30:00Z",
                "api_endpoint": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                "access_scope": "public",
                "license_scope": "official_reference",
                "schema_hash": "tw_price_daily.v1",
                "source_ingest_run_id": "run-tw-weekend",
            },
        }
    )
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["metadata"]["last_ingest_run_id"] = "run-tw-weekend"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    _validate_terminal_readback(
        reconcile=reconcile,
        schedule=_schedule(),
        actual=actual,
        now=now,
    )


def _tw_oct22_close_readback(now: datetime) -> dict[str, Any]:
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    actual = _actual_readback()
    actual["captured_at"] = stamp
    conn = actual["connectors"][0]
    conn["connector_id"] = "tw-twse-tpex-official-market"
    conn["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    conn["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    conn["freshness"].update(
        {
            "status": "fresh",
            "is_due": False,
            "staleness_seconds": 5,
            "last_success_at": stamp,
            "last_ingest_run_id": "run-tw-1023",
            "latest_run": {"ingest_run_id": "run-tw-1023", "status": "completed"},
        }
    )
    conn["latest_source_record"].update(
        {
            "source_id": "tw-official:tw_price_daily:TWSE:2330:oct22-close",
            "connector_id": "tw-twse-tpex-official-market",
            "status": "normalized",
        }
    )
    conn["latest_source_record"]["provenance"].update(
        {
            "provider": "TWSE OpenAPI",
            "dataset": DATASET,
            "available_time": "2026-10-22T05:30:00Z",
            "api_endpoint": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
            "access_scope": "public",
            "license_scope": "official_reference",
            "schema_hash": "tw_price_daily.v1",
            "source_ingest_run_id": "run-tw-1023",
            "calendar_evidence": governed_taiwan_calendar_evidence(
                venue="TWSE", trade_date="2026-10-22"
            ),
        }
    )
    conn["source_health"]["source_id"] = "tw-twse-tpex-official-market"
    conn["source_health"]["metadata"]["last_ingest_run_id"] = "run-tw-1023"
    return actual


def _tw_reconcile() -> dict[str, Any]:
    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"
    return reconcile


def test_terminal_readback_accepts_oct22_close_during_oct23_emergency_closure() -> None:
    # Production default calendar pins: TWSE closed all of 2026-10-23 (official
    # 2026-10-22 20:10 announcement), so the 10/22 close is still the latest session.
    now = datetime(2026, 10, 23, 7, 5, 0, tzinfo=timezone.utc)
    _validate_terminal_readback(
        reconcile=_tw_reconcile(),
        schedule=_schedule(),
        actual=_tw_oct22_close_readback(now),
        now=now,
    )


def test_terminal_readback_rejects_oct22_close_after_next_completed_session() -> None:
    now = datetime(2026, 10, 27, 6, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ControllerTickError, match=r"source_data_stale"):
        _validate_terminal_readback(
            reconcile=_tw_reconcile(),
            schedule=_schedule(),
            actual=_tw_oct22_close_readback(now),
            now=now,
        )


def test_terminal_readback_rejects_stale_weekday_taiwan_official_data() -> None:
    now = datetime(2026, 8, 28, 6, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-28T06:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "2026-08-28T06:00:00Z"
    # Tuesday 2026-08-25 data evaluated on Friday 2026-08-28 without holiday proof
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-08-25T05:30:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:tuesday"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_calendar_unverifiable\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


def test_terminal_readback_rejects_stale_weekday_with_newer_trading_day_evidence() -> None:
    now = datetime(2026, 2, 23, 6, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-02-23T06:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "2026-02-23T06:00:00Z"
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-02-11T05:30:00Z"
    actual["connectors"][0]["latest_source_record"]["provenance"]["calendar_evidence"] = {
        "market": "TW",
        "venue": "TWSE",
        "timezone": "Asia/Taipei",
        "authority": "Taiwan Stock Exchange 115 年市場開休市日期",
        "source_url": "https://www.twse.com.tw/holidaySchedule/holidaySchedule?response=json&queryYear=115",
        "fetched_at": "2026-02-23T05:00:00Z",
        "version": "twse-2026-lny-v1",
        "checksum": "55b2e23b9bd30af666a99c98da2dbbfad568dcd655631b1c6347d12ee8381596",
        "coverage_start": "2026-02-11",
        "coverage_end": "2026-02-23",
        "holidays": {
            "2026-02-12": {"name": "市場無交易，僅辦理結算交割作業"},
            "2026-02-13": {"name": "市場無交易，僅辦理結算交割作業"},
            "2026-02-16": {"name": "農曆除夕及春節"},
            "2026-02-17": {"name": "農曆除夕及春節"},
            "2026-02-18": {"name": "農曆除夕及春節"},
            "2026-02-19": {"name": "農曆除夕及春節"},
            "2026-02-20": {"name": "農曆除夕及春節"},
        },
        "trading_days": ["2026-02-11", "2026-02-23"],
    }
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:lny"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_stale\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )




def test_terminal_readback_rejects_future_timestamp_taiwan_official_data() -> None:
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2099-01-01T00:00:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:future"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_invalid\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


def test_terminal_readback_rejects_non_official_lineage_taiwan_data() -> None:
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "mock-vendor:tw_price_daily:TWSE:2330:mock"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-08-28T05:30:00Z"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_non_official_lineage\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


def test_terminal_readback_rejects_stale_refresh_receipt() -> None:
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "2026-08-20T00:00:00Z"  # >24h stale receipt
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-08-28T05:30:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:stale-receipt"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_stale_refresh\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


def test_terminal_readback_rejects_missing_refresh_receipt_for_taiwan_official_data() -> None:
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = None
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-08-28T05:30:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:missing-receipt"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_stale_refresh\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


def test_terminal_readback_rejects_unparsable_refresh_receipt_for_taiwan_official_data() -> None:
    now = datetime(2026, 8, 30, 1, 0, 0, tzinfo=timezone.utc)
    actual = _actual_readback()
    actual["captured_at"] = "2026-08-30T01:00:00Z"
    actual["connectors"][0]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["connector"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["schedule"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["freshness"]["last_success_at"] = "not-a-valid-timestamp"
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = "2026-08-28T05:30:00Z"
    actual["connectors"][0]["latest_source_record"]["source_id"] = "tw-official:tw_price_daily:TWSE:2330:invalid-receipt"
    actual["connectors"][0]["latest_source_record"]["connector_id"] = "tw-twse-tpex-official-market"
    actual["connectors"][0]["source_health"]["source_id"] = "tw-twse-tpex-official-market"

    reconcile = _reconcile()
    reconcile["results"][0]["actions"][0]["connector_id"] = "tw-twse-tpex-official-market"

    with pytest.raises(ControllerTickError, match=r"source_data_stale\[market_input_stale_refresh\]"):
        _validate_terminal_readback(
            reconcile=reconcile,
            schedule=_schedule(),
            actual=actual,
            now=now,
        )


class _StubPersonaOwnerHandler:
    personas: list[dict[str, Any]] = []
    status_code: int = 200
    raw_body: bytes | None = None


def _make_stub_persona_server():
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(_StubPersonaOwnerHandler.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if _StubPersonaOwnerHandler.raw_body is not None:
                self.wfile.write(_StubPersonaOwnerHandler.raw_body)
            else:
                self.wfile.write(json.dumps(_StubPersonaOwnerHandler.personas).encode("utf-8"))

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


@pytest.fixture()
def baseline_desired_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The official-market-only holder (the deployment default minus the Collector admissions)."""

    payload = json.loads(controller_worker.DEFAULT_DESIRED_STATE_PATH.read_text(encoding="utf-8"))
    payload.pop("platform_sources")
    holder = payload["personas"][0]
    holder["required_data_sources"] = [
        req for req in holder["required_data_sources"] if req["connector_candidates"] == ["tw-twse-tpex-official-market"]
    ]
    path = tmp_path / "baseline_desired_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_PATH", str(path))
    return path


def test_load_desired_state_merges_default_and_active_personas(baseline_desired_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = _make_stub_persona_server()
    try:
        active_persona_1 = {
            "persona_id": "persona-paper-1",
            "lifecycle_state": "paper_running",
            "status": "active",
            "required_data_sources": [_simulation_requirement()],
        }
        active_persona_2 = {
            "persona_id": "persona-paper-2",
            "lifecycle_state": "paper_running",
            "status": "active",
            "required_data_sources": [_simulation_requirement()],
        }
        active_persona_no_req = {
            "persona_id": "persona-no-req",
            "lifecycle_state": "paper_running",
            "status": "active",
            "required_data_sources": [],
        }
        retired_persona = {
            "persona_id": "persona-retired",
            "lifecycle_state": "retired",
            "status": "active",
            "required_data_sources": [_simulation_requirement()],
        }
        archived_persona = {
            "persona_id": "persona-archived",
            "lifecycle_state": "paper_running",
            "status": "archived",
            "required_data_sources": [_simulation_requirement()],
        }
        _StubPersonaOwnerHandler.status_code = 200
        _StubPersonaOwnerHandler.raw_body = None
        _StubPersonaOwnerHandler.personas = [
            active_persona_1,
            active_persona_2,
            active_persona_no_req,
            retired_persona,
            archived_persona,
        ]

        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{port}/api/personas")

        personas, meta = controller_worker.load_desired_state(timeout_seconds=5.0)
        pids = [p["persona_id"] for p in personas]
        assert pids == ["persona-source-ingest-public-market"]
        holder = personas[0]
        req_datasets = [r["dataset"] for r in (holder.get("required_data_sources") or [])]
        assert "tw_price_daily" in req_datasets
        assert "us_price_daily" in req_datasets
        assert req_datasets.count("us_price_daily") == 1
        assert meta["persona_count"] == 1
        assert meta["requirement_count"] == 2
        assert meta["transport"] == "internal_http"
    finally:
        server.shutdown()
        server.server_close()


def test_load_desired_state_fails_closed_when_persona_owner_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = _make_stub_persona_server()
    try:
        _StubPersonaOwnerHandler.status_code = 500
        _StubPersonaOwnerHandler.raw_body = b'{"detail": "internal error"}'
        _StubPersonaOwnerHandler.personas = []

        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{port}/api/personas")

        with pytest.raises(ControllerTickError) as exc_info:
            controller_worker.load_desired_state(timeout_seconds=5.0)
        assert exc_info.value.stage == "persona_owner_read"
    finally:
        server.shutdown()
        server.server_close()


def test_load_desired_state_fails_closed_when_persona_owner_returns_malformed_list(monkeypatch: pytest.MonkeyPatch) -> None:
    server, port = _make_stub_persona_server()
    try:
        _StubPersonaOwnerHandler.status_code = 200
        _StubPersonaOwnerHandler.raw_body = b'{"not_a_persona_list": 123}'
        _StubPersonaOwnerHandler.personas = []

        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{port}/api/personas")

        with pytest.raises(ControllerTickError) as exc_info:
            controller_worker.load_desired_state(timeout_seconds=5.0)
        assert exc_info.value.stage == "persona_owner_read"
    finally:
        server.shutdown()
        server.server_close()


def test_two_controller_ticks_preserve_active_persona_only_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time
    import urllib.request
    import uvicorn
    import services.source_ingestion.main as sim

    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.setenv("FINMIND_API_TOKEN", "local-test-token")

    data_dir = tmp_path / "source_data"
    data_dir.mkdir()
    token = "test-token-1234567890-test-token-1234567890"
    (data_dir / "controller_token").write_text(token)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(data_dir / "controller_state.json"))

    runtime = create_runtime(data_dir=data_dir)
    monkeypatch.setattr(sim.runtime, "CONTROLLER_STATE_PATH", data_dir / "controller_state.json")
    app = sim.create_app(runtime)

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ingest_port = s.getsockname()[1]
    s.close()

    ingest_config = uvicorn.Config(app, host="127.0.0.1", port=ingest_port, log_level="error")
    ingest_server = uvicorn.Server(ingest_config)
    t_ingest = threading.Thread(target=ingest_server.run, daemon=True)
    t_ingest.start()

    persona_server, persona_port = _make_stub_persona_server()

    req_spec = [
        {
            "dataset": "tw_day_trading",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_pull",
            "connector_candidates": ["tw-finmind-datasets"],
            "policy_gates": ["require_connector_approved", "require_schedule_active", "require_source_health_ok"],
        }
    ]
    active_persona_1 = {
        "persona_id": "dev-paper-active-1",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper Active 1",
        "required_data_sources": list(req_spec),
    }
    active_persona_2 = {
        "persona_id": "dev-paper-active-2",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper Active 2",
        "required_data_sources": list(req_spec),
    }
    active_persona_3 = {
        "persona_id": "dev-paper-active-3",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper Active 3",
        "required_data_sources": list(req_spec),
    }
    persona_no_req = {
        "persona_id": "dev-paper-no-req",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper No Req",
        "required_data_sources": [],
    }
    all_personas = [active_persona_1, active_persona_2, active_persona_3, persona_no_req]
    _StubPersonaOwnerHandler.status_code = 200
    _StubPersonaOwnerHandler.raw_body = None
    _StubPersonaOwnerHandler.personas = all_personas

    for _ in range(50):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{ingest_port}/readyz")
            resp = urllib.request.urlopen(req, timeout=1)
            break
        except Exception:
            time.sleep(0.05)

    try:
        state_path = data_dir / "controller_state.json"
        alive_path = data_dir / "controller_alive"
        store = ControllerStateStore(state_path)
        deployment = _deployment()
        state = ControllerState(
            controller_id="test-controller",
            controller_name="test-controller-name",
            sequence_no=0,
            deployment=deployment,
            tenant_id="default",
            environment="dev",
        )
        store.save(state)

        config = ControllerConfig(
            api_url=f"http://127.0.0.1:{ingest_port}",
            database_url="",
            lease_seconds=60,
            interval_seconds=60,
            timeout_seconds=5.0,
            mode=RECONCILE_ONLY_MODE,
            truth_level="scheduled_tick",
            max_ticks=0,
            state_path=state_path,
            alive_path=alive_path,
            controller_token=token,
            max_concurrency=1,
        )

        class DummyWriter:
            async def record_heartbeat(self, *a, **k): pass
            async def record_tick(self, *a, **k): pass
            async def record_success(self, *a, **k): pass
            async def record_failure(self, *a, **k): pass
            async def record_repair(self, *a, **k): pass

        writer = DummyWriter()
        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{persona_port}/api/personas")

        # Tick 1: Provisions and enables the simulation connector schedule with exactly one binding
        run_controller_tick(config=config, state=state, store=store, writer=writer)
        sched1 = runtime.schedule_config_store.get_schedule("tw-finmind-datasets")
        assert sched1 is not None
        assert sched1.enabled is True
        bindings1 = [k for k, v in runtime.requirement_snapshot_store.latest.bindings.items() if v == "tw-finmind-datasets"]
        assert len(bindings1) == 1

        # Tick 2: Second tick preserves the simulation connector schedule enabled with exactly one binding
        run_controller_tick(config=config, state=state, store=store, writer=writer)
        sched2 = runtime.schedule_config_store.get_schedule("tw-finmind-datasets")
        assert sched2 is not None
        assert sched2.enabled is True
        bindings2 = [k for k, v in runtime.requirement_snapshot_store.latest.bindings.items() if v == "tw-finmind-datasets"]
        assert len(bindings2) == 1
        assert bindings1 == bindings2

        # Tick 3: Retire all personas -> connector schedule and connector are retired
        _StubPersonaOwnerHandler.personas = [{**p, "lifecycle_state": "retired"} for p in all_personas]
        run_controller_tick(config=config, state=state, store=store, writer=writer)
        sched3 = runtime.schedule_config_store.get_schedule("tw-finmind-datasets")
        assert sched3 is not None
        assert sched3.enabled is False
        connector_cfg = runtime.connector_store.get_config("tw-finmind-datasets")
        assert connector_cfg is not None
        assert connector_cfg.connector.status.value == "disabled"
    finally:
        ingest_server.should_exit = True
        persona_server.shutdown()
        persona_server.server_close()


def test_persona_owner_read_failure_leaves_every_connector_and_schedule_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time
    import urllib.request
    import uvicorn
    import services.source_ingestion.main as sim

    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.setenv("FINMIND_API_TOKEN", "local-test-token")

    data_dir = tmp_path / "source_data"
    data_dir.mkdir()
    token = "test-token-1234567890-test-token-1234567890"
    (data_dir / "controller_token").write_text(token)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(data_dir / "controller_state.json"))

    runtime = create_runtime(data_dir=data_dir)
    monkeypatch.setattr(sim.runtime, "CONTROLLER_STATE_PATH", data_dir / "controller_state.json")
    app = sim.create_app(runtime)

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ingest_port = s.getsockname()[1]
    s.close()

    ingest_config = uvicorn.Config(app, host="127.0.0.1", port=ingest_port, log_level="error")
    ingest_server = uvicorn.Server(ingest_config)
    t_ingest = threading.Thread(target=ingest_server.run, daemon=True)
    t_ingest.start()

    persona_server, persona_port = _make_stub_persona_server()

    active_persona = {
        "persona_id": "dev-paper-active-persona",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper Active Persona",
        "mandate": "Testing",
        "required_data_sources": [
            {
                "dataset": "tw_day_trading",
                "market": "TW",
                "cadence": "daily",
                "source_class": "live_pull",
                "connector_candidates": ["tw-finmind-datasets"],
                "policy_gates": ["require_connector_approved", "require_schedule_active", "require_source_health_ok"],
            }
        ],
    }
    _StubPersonaOwnerHandler.status_code = 200
    _StubPersonaOwnerHandler.raw_body = None
    _StubPersonaOwnerHandler.personas = [active_persona]

    for _ in range(50):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{ingest_port}/readyz")
            resp = urllib.request.urlopen(req, timeout=1)
            break
        except Exception:
            time.sleep(0.05)

    try:
        state_path = data_dir / "controller_state.json"
        alive_path = data_dir / "controller_alive"
        store = ControllerStateStore(state_path)
        deployment = _deployment()
        state = ControllerState(
            controller_id="test-controller",
            controller_name="test-controller-name",
            sequence_no=0,
            deployment=deployment,
            tenant_id="default",
            environment="dev",
        )
        store.save(state)

        config = ControllerConfig(
            api_url=f"http://127.0.0.1:{ingest_port}",
            database_url="",
            lease_seconds=60,
            interval_seconds=60,
            timeout_seconds=5.0,
            mode=RECONCILE_ONLY_MODE,
            truth_level="scheduled_tick",
            max_ticks=0,
            state_path=state_path,
            alive_path=alive_path,
            controller_token=token,
            max_concurrency=1,
        )

        class DummyWriter:
            async def record_heartbeat(self, *a, **k): pass
            async def record_tick(self, *a, **k): pass
            async def record_success(self, *a, **k): pass
            async def record_failure(self, *a, **k): pass
            async def record_repair(self, *a, **k): pass

        writer = DummyWriter()
        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{persona_port}/api/personas")

        # Initial tick sets up connectors
        run_controller_tick(config=config, state=state, store=store, writer=writer)

        configs_before = {c.connector.connector_id: c.to_dict() for c in runtime.connector_store.list_configs()}
        assert "tw-finmind-datasets" in configs_before
        schedules_before = {s.connector_id: s.to_dict() for s in runtime.schedule_config_store.list_schedules()}

        # Owner read now fails
        _StubPersonaOwnerHandler.status_code = 500
        _StubPersonaOwnerHandler.raw_body = b'{"error": "owner failure"}'

        with pytest.raises(ControllerTickError) as exc_info:
            run_controller_tick(config=config, state=state, store=store, writer=writer)
        assert exc_info.value.stage == "persona_owner_read"

        configs_after = {c.connector.connector_id: c.to_dict() for c in runtime.connector_store.list_configs()}
        schedules_after = {s.connector_id: s.to_dict() for s in runtime.schedule_config_store.list_schedules()}

        assert configs_before == configs_after
        assert schedules_before == schedules_after
    finally:
        ingest_server.should_exit = True
        persona_server.shutdown()
        persona_server.server_close()


def test_controller_worker_resolves_tenant_from_bff_tenant_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PANTHEON_TENANT_ID", raising=False)
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    assert controller_worker._controller_tenant_id() == "tenant-dev"

    state = controller_worker._new_state()
    assert state.tenant_id == "tenant-dev"

    refreshed = controller_worker.refresh_runtime_identity(state)
    assert refreshed.tenant_id == "tenant-dev"


def test_persona_with_bff_default_taiwan_requirements_adds_nothing_to_holder(baseline_desired_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bff_tw_requirements = [
        {
            "dataset": "tw_price_daily",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_pull",
            "connector_candidates": [
                "tw-twse-tpex-official-market",
                "tw-finmind-datasets",
            ],
            "policy_gates": [
                "require_connector_approved",
                "require_schedule_active",
                "require_source_health_ok",
            ],
        },
        {
            "dataset": "tw_broker_top",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_push",
            "connector_candidates": [
                "tw-finmind-broker-daily-report",
                "tw-finmind-broker-bulk-parquet",
            ],
            "policy_gates": [
                "require_connector_approved",
                "require_schedule_active",
                "require_payload_push_health",
            ],
        },
    ]
    active_persona = {
        "persona_id": "test-tw-persona",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Taiwan Active Persona",
        "required_data_sources": bff_tw_requirements,
    }
    persona_server, persona_port = _make_stub_persona_server()
    _StubPersonaOwnerHandler.status_code = 200
    _StubPersonaOwnerHandler.raw_body = None
    _StubPersonaOwnerHandler.personas = [active_persona]
    monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{persona_port}/api/personas")

    try:
        personas, meta = controller_worker.load_desired_state()
        holder = next(p for p in personas if str(p.get("persona_id")) == controller_worker.DEPLOYMENT_REQUIREMENT_HOLDER_ID)
        assert len(holder.get("required_data_sources") or []) == 1
        assert holder["required_data_sources"][0]["connector_candidates"] == ["tw-twse-tpex-official-market"]
    finally:
        persona_server.shutdown()
        persona_server.server_close()


def test_persona_finmind_only_merged_and_fails_closed_with_unsupported_1(baseline_desired_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time
    import urllib.request
    import uvicorn
    import services.source_ingestion.main as sim

    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    monkeypatch.delenv("TW_FINMIND_API_TOKEN", raising=False)

    data_dir = tmp_path / "source_data"
    data_dir.mkdir()
    token = "test-token-1234567890-test-token-1234567890"
    (data_dir / "controller_token").write_text(token)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(data_dir / "controller_state.json"))

    runtime = create_runtime(data_dir=data_dir)
    monkeypatch.setattr(sim.runtime, "CONTROLLER_STATE_PATH", data_dir / "controller_state.json")
    app = sim.create_app(runtime)

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ingest_port = s.getsockname()[1]
    s.close()

    ingest_config = uvicorn.Config(app, host="127.0.0.1", port=ingest_port, log_level="error")
    ingest_server = uvicorn.Server(ingest_config)
    t_ingest = threading.Thread(target=ingest_server.run, daemon=True)
    t_ingest.start()

    persona_server, persona_port = _make_stub_persona_server()

    finmind_only_req = [
        {
            "dataset": "tw_price_daily",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_pull",
            "connector_candidates": ["tw-finmind-datasets"],
            "policy_gates": ["require_connector_approved", "require_schedule_active", "require_source_health_ok"],
        }
    ]
    active_persona = {
        "persona_id": "dev-paper-finmind-only",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "FinMind Only Persona",
        "required_data_sources": finmind_only_req,
    }
    _StubPersonaOwnerHandler.status_code = 200
    _StubPersonaOwnerHandler.raw_body = None
    _StubPersonaOwnerHandler.personas = [active_persona]

    for _ in range(50):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{ingest_port}/readyz")
            resp = urllib.request.urlopen(req, timeout=1)
            break
        except Exception:
            time.sleep(0.05)

    try:
        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{persona_port}/api/personas")

        personas, meta = controller_worker.load_desired_state()
        holder = next(p for p in personas if str(p.get("persona_id")) == controller_worker.DEPLOYMENT_REQUIREMENT_HOLDER_ID)
        assert len(holder["required_data_sources"]) == 2
        assert holder["required_data_sources"][1]["connector_candidates"] == ["tw-finmind-datasets"]

        state_path = data_dir / "controller_state.json"
        alive_path = data_dir / "controller_alive"
        store = ControllerStateStore(state_path)
        deployment = _deployment()
        state = ControllerState(
            controller_id="test-controller",
            controller_name="test-controller-name",
            sequence_no=0,
            deployment=deployment,
            tenant_id="default",
            environment="dev",
        )
        store.save(state)

        config = ControllerConfig(
            api_url=f"http://127.0.0.1:{ingest_port}",
            database_url="",
            lease_seconds=60,
            interval_seconds=60,
            timeout_seconds=5.0,
            mode=RECONCILE_ONLY_MODE,
            truth_level="scheduled_tick",
            max_ticks=0,
            state_path=state_path,
            alive_path=alive_path,
            controller_token=token,
            max_concurrency=1,
        )

        class DummyWriter:
            async def record_heartbeat(self, *a, **k): pass
            async def record_tick(self, *a, **k): pass
            async def record_success(self, *a, **k): pass
            async def record_failure(self, *a, **k): pass
            async def record_repair(self, *a, **k): pass

        writer = DummyWriter()

        configs_before = {c.connector.connector_id: c.to_dict() for c in runtime.connector_store.list_configs()}
        schedules_before = {s.connector_id: s.to_dict() for s in runtime.schedule_config_store.list_schedules()}

        with pytest.raises(ControllerTickError) as exc_info:
            run_controller_tick(config=config, state=state, store=store, writer=writer)
        assert exc_info.value.stage == "reconcile"
        assert "unsupported=1" in str(exc_info.value)
        summary = (exc_info.value.context.get("reconcile") or {}).get("summary") or {}
        assert summary.get("unsupported") == 1

        configs_after = {c.connector.connector_id: c.to_dict() for c in runtime.connector_store.list_configs()}
        schedules_after = {s.connector_id: s.to_dict() for s in runtime.schedule_config_store.list_schedules()}

        assert configs_before == configs_after
        assert schedules_before == schedules_after
    finally:
        ingest_server.should_exit = True
        persona_server.shutdown()
        persona_server.server_close()


def test_two_controller_ticks_preserve_active_persona_taiwan_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time
    import urllib.request
    import uvicorn
    import services.source_ingestion.main as sim

    monkeypatch.setenv("PANTHEON_ENV", "dev")

    data_dir = tmp_path / "source_data"
    data_dir.mkdir()
    token = "test-token-1234567890-test-token-1234567890"
    (data_dir / "controller_token").write_text(token)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(data_dir / "controller_state.json"))

    runtime = create_runtime(data_dir=data_dir)
    monkeypatch.setattr(sim.runtime, "CONTROLLER_STATE_PATH", data_dir / "controller_state.json")
    app = sim.create_app(runtime)

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    ingest_port = s.getsockname()[1]
    s.close()

    ingest_config = uvicorn.Config(app, host="127.0.0.1", port=ingest_port, log_level="error")
    ingest_server = uvicorn.Server(ingest_config)
    t_ingest = threading.Thread(target=ingest_server.run, daemon=True)
    t_ingest.start()

    persona_server, persona_port = _make_stub_persona_server()

    bff_tw_requirements = [
        {
            "dataset": "tw_price_daily",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_pull",
            "connector_candidates": [
                "tw-twse-tpex-official-market",
                "tw-finmind-datasets",
            ],
            "policy_gates": [
                "require_connector_approved",
                "require_schedule_active",
                "require_source_health_ok",
            ],
        },
        {
            "dataset": "tw_broker_top",
            "market": "TW",
            "cadence": "daily",
            "source_class": "live_push",
            "connector_candidates": [
                "tw-finmind-broker-daily-report",
                "tw-finmind-broker-bulk-parquet",
            ],
            "policy_gates": [
                "require_connector_approved",
                "require_schedule_active",
                "require_payload_push_health",
            ],
        },
    ]
    active_persona = {
        "persona_id": "dev-paper-active-tw",
        "lifecycle_state": "paper_running",
        "status": "active",
        "name": "Dev Paper Active TW",
        "required_data_sources": bff_tw_requirements,
    }
    _StubPersonaOwnerHandler.status_code = 200
    _StubPersonaOwnerHandler.raw_body = None
    _StubPersonaOwnerHandler.personas = [active_persona]

    for _ in range(50):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{ingest_port}/readyz")
            resp = urllib.request.urlopen(req, timeout=1)
            break
        except Exception:
            time.sleep(0.05)

    try:
        state_path = data_dir / "controller_state.json"
        alive_path = data_dir / "controller_alive"
        store = ControllerStateStore(state_path)
        deployment = _deployment()
        state = ControllerState(
            controller_id="test-controller",
            controller_name="test-controller-name",
            sequence_no=0,
            deployment=deployment,
            tenant_id="default",
            environment="dev",
        )
        store.save(state)

        config = ControllerConfig(
            api_url=f"http://127.0.0.1:{ingest_port}",
            database_url="",
            lease_seconds=60,
            interval_seconds=60,
            timeout_seconds=5.0,
            mode=RECONCILE_ONLY_MODE,
            truth_level="scheduled_tick",
            max_ticks=0,
            state_path=state_path,
            alive_path=alive_path,
            controller_token=token,
            max_concurrency=1,
        )

        class DummyWriter:
            async def record_heartbeat(self, *a, **k): pass
            async def record_tick(self, *a, **k): pass
            async def record_success(self, *a, **k): pass
            async def record_failure(self, *a, **k): pass
            async def record_repair(self, *a, **k): pass

        writer = DummyWriter()
        monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", f"http://127.0.0.1:{persona_port}/api/personas")

        # Tick 1: Reconciles TW schedule
        res1 = run_controller_tick(config=config, state=state, store=store, writer=writer)
        assert res1["status"] == "ok"
        summary1 = res1.get("reconcile_summary") or {}
        assert summary1.get("conflicts", 0) == 0
        assert summary1.get("unsupported", 0) == 0

        sched1 = runtime.schedule_config_store.get_schedule("tw-twse-tpex-official-market")
        assert sched1 is not None
        assert sched1.enabled is True
        cfg1 = runtime.connector_store.get_config("tw-twse-tpex-official-market")
        assert cfg1 is not None
        reconcil1 = dict((cfg1.connector.metadata or {}).get("persona_source_reconciliation") or {})
        assert reconcil1.get("retired_by_authoritative_snapshot") is not True

        # Tick 2: Second tick preserves TW schedule enabled
        res2 = run_controller_tick(config=config, state=state, store=store, writer=writer)
        assert res2["status"] == "ok"
        summary2 = res2.get("reconcile_summary") or {}
        assert summary2.get("conflicts", 0) == 0
        assert summary2.get("unsupported", 0) == 0

        sched2 = runtime.schedule_config_store.get_schedule("tw-twse-tpex-official-market")
        assert sched2 is not None
        assert sched2.enabled is True
        cfg2 = runtime.connector_store.get_config("tw-twse-tpex-official-market")
        assert cfg2 is not None
        reconcil2 = dict((cfg2.connector.metadata or {}).get("persona_source_reconciliation") or {})
        assert reconcil2.get("retired_by_authoritative_snapshot") is not True
    finally:
        ingest_server.should_exit = True
        persona_server.shutdown()
        persona_server.server_close()






def test_run_controller_tick_publishes_projector_admissible_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    import jsonschema

    events: list[str] = []
    config = _config(tmp_path)
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(monkeypatch, events)

    run_controller_tick(config=config, state=state, store=store, writer=writer)

    schema = json.loads(
        (Path(__file__).resolve().parents[3] / "schemas" / "loop-controller-record.schema.json").read_text()
    )
    projector = importlib.import_module("services.loop-control.projector")
    for name in ("heartbeat", "success"):
        published = _call(writer, name)["kwargs"]
        now = datetime.now(timezone.utc)
        lease_seconds = published["lease_duration_seconds"]
        assert lease_seconds == config.lease_seconds
        row = {
            "loop_id": controller_worker.LOOP_ID,
            "tenant_id": state.tenant_id,
            "environment": state.environment,
            "controller_id": state.controller_id,
            "controller_name": state.controller_name,
            "deployment_sha": "test-sha",
            "desired_state_query": published.get("desired_state_query"),
            "actual_state_query": published.get("actual_state_query"),
            "desired_state": published["desired_state"],
            "downstream_actual_state": published["downstream_actual_state"],
            "last_heartbeat_at": now,
            "last_tick_at": None,
            "last_success_at": now if name == "success" else None,
            "last_failure_at": None,
            "last_failure_reason": None,
            "last_repair_at": None,
            "last_repair_reason": None,
            "backlog": published.get("backlog"),
            "lag": published.get("lag"),
            "dlq_count": published.get("dlq_count"),
            "evidence_refs": published["evidence_refs"],
            "truth_level": _call(writer, name)["truth_level"],
            "lease_token": "token",
            "lease_expires_at": now + timedelta(seconds=lease_seconds),
            "payload": published.get("payload") or {},
        }
        jsonschema.Draft7Validator(schema).validate(json.loads(json.dumps(row, default=lambda v: v.isoformat())))
        # Steady state: next tick is one interval away; record must stay healthy.
        projected = projector.project_controller_record_to_bff(
            row, now=now + timedelta(seconds=config.interval_seconds)
        )
        assert projected["desired_state_presence"]["authoritative"] is True
        assert projected["downstream_actual_state"]["authoritative"] is True
        assert projected["evidence_refs"]
        assert projected["controller_health"]["status"] == "healthy"


def test_bounded_pull_writes_hold_only_the_configured_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The isolated harness runs the bounded Taiwan pull with interval 10, lease
    # 10 and a 1800s request timeout, then starts the resident scheduler after
    # 15s. A write that fenced interval+timeout (1810s) locked it out.
    harness_pull = replace(_config(tmp_path), interval_seconds=10, lease_seconds=10, timeout_seconds=1800.0)
    assert controller_worker._controller_lease_seconds(harness_pull) == 10

    events: list[str] = []
    config = replace(_config(tmp_path), interval_seconds=10, lease_seconds=10)
    writer = RecordingWriter(events)
    _patch_successful_tick(monkeypatch, events)

    run_controller_tick(
        config=config,
        state=_state(),
        store=RecordingStateStore(config.state_path, events),
        writer=writer,
    )

    for name in ("heartbeat", "tick", "success"):
        assert _call(writer, name)["kwargs"]["lease_duration_seconds"] == 10


def _reconcile_with_unselected_connector() -> dict[str, Any]:
    reconcile = _reconcile()
    reconcile["results"][0]["actions"].append(
        {"dataset": "tw_price_daily", "connector_id": "unselected-official-market", "status": "satisfied"}
    )
    return reconcile


def test_terminal_readback_exclusive_scope_does_not_require_unselected_connector_freshness() -> None:
    # Reproducer shape for the TAIFEX bounded refresh: the desired state also lists the
    # official TW market connector, which an exclusive TAIFEX tick never pulls.
    actual = _actual_readback()
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1

    _validate_terminal_readback(
        reconcile=_reconcile_with_unselected_connector(),
        schedule=schedule,
        actual=actual,
        expected_exclusive_connector_ids=(CONNECTOR_ID,),
    )

    with pytest.raises(ControllerTickError, match="unselected-official-market"):
        _validate_terminal_readback(
            reconcile=_reconcile_with_unselected_connector(),
            schedule=_schedule(),
            actual=actual,
        )


def test_terminal_readback_exclusive_scope_fails_closed_when_selected_connector_not_reconciled() -> None:
    actual = _actual_readback()
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1

    with pytest.raises(ControllerTickError, match="exclusive_connector_not_reconciled"):
        _validate_terminal_readback(
            reconcile=_reconcile(),
            schedule=schedule,
            actual=actual,
            expected_exclusive_connector_ids=("tw-taifex-futures-options-chip",),
        )


def test_terminal_readback_exclusive_scope_still_validates_selected_connector_health() -> None:
    actual = _actual_readback()
    actual["connectors"][0]["source_health"]["status"] = "degraded"
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1

    with pytest.raises(ControllerTickError, match="source_health_not_ok"):
        _validate_terminal_readback(
            reconcile=_reconcile_with_unselected_connector(),
            schedule=schedule,
            actual=actual,
            expected_exclusive_connector_ids=(CONNECTOR_ID,),
        )


@pytest.fixture
def owner_dlq_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real owner counters/journal, with the existing terminal connector fixture.

    No provider request: connector provenance is the established official-market
    calendar fixture; the DLQ and requirement/controller stores use real writers.
    """
    from services.foundation import DeadLetterStatus, EnvironmentScope, EventEnvelope, TraceContext

    now = datetime(2026, 10, 23, 7, 5, tzinfo=timezone.utc)
    fixture = _tw_oct22_close_readback(now)
    official_id = "tw-twse-tpex-official-market"
    finmind_id = "tw-finmind-broker-daily-report"
    finmind = deepcopy(fixture["connectors"][0])
    finmind["connector_id"] = finmind_id
    finmind["connector"]["connector_id"] = finmind_id
    finmind["freshness"]["status"] = "degraded"
    finmind["source_health"]["status"] = "failed"
    fixture["connectors"].append(finmind)
    runtime = create_runtime(data_dir=tmp_path / "owner")
    monkeypatch.setattr(runtime, "_controller_connector_readbacks", lambda: deepcopy(fixture["connectors"]))
    ControllerStateStore(runtime.CONTROLLER_STATE_PATH).save(_state(sequence_no=1))
    digest = "a" * 64
    runtime.requirement_snapshot_store.append(
        desired_state_sha256=digest, bindings={}, persona_count=1, authority="test://dlq-scope"
    )
    reconcile = _tw_reconcile()
    reconcile["desired_state_sha256"] = digest
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1
    journal_bytes = {}

    def read(entries):
        for index, (connector_id, status) in enumerate(entries):
            event = EventEnvelope.new(
                event_type="source_ingestion.scheduled_run_failed",
                aggregate_type="source_ingest_run",
                aggregate_id=f"run-dlq-{index}",
                sequence_no=1,
                trace=TraceContext.new(environment=EnvironmentScope(name="dev")),
                producer_service="source-ingestion",
                payload={} if connector_id is None else {"connector_id": connector_id},
            )
            entry = runtime.dead_letter_queue.reject(
                event, reason="test source failure", tags=("source_ingestion", "retry_exhausted")
            )
            if status != "pending":
                runtime.dead_letter_queue.replace_entry(replace(entry, status=DeadLetterStatus(status)))
        # Reload the persisted owner queue before projecting, including latest statuses.
        runtime.dead_letter_queue.load_from_spill()
        before = runtime.DLQ_STORE_PATH.read_bytes() if entries else b""
        journal_bytes.update({path: path.read_bytes() for path in runtime.DATA_DIR.rglob("*.jsonl")})
        actual = runtime._controller_readback_payload()
        assert (runtime.DLQ_STORE_PATH.read_bytes() if entries else b"") == before
        return actual, before

    yield runtime, read, reconcile, schedule, now, official_id, finmind_id
    assert {path: path.read_bytes() for path in runtime.DATA_DIR.rglob("*.jsonl")} == journal_bytes


def _validate_owner_dlq(actual, reconcile, schedule, now, scope):
    return _validate_terminal_readback_impl(
        reconcile=reconcile, schedule=schedule, actual=actual,
        expected_controller_id="source-ingestion-test:generation-test",
        expected_sequence_no=1, expected_deployment=_deployment(),
        expected_exclusive_connector_ids=scope, now=now,
    )


@pytest.mark.parametrize("status", ["pending", "replay_failed", "schema_rejected"])
def test_owner_readback_accepts_official_scope_but_retains_finmind_failure(owner_dlq_readback, status):
    runtime, read, reconcile, schedule, now, official_id, finmind_id = owner_dlq_readback
    actual, before = read([(finmind_id, status)])
    assert actual["dlq_count"] == actual["unresolved_dlq_count"] == 1
    assert actual["dlq_status_counts"][status] == 1
    assert actual["dlq_status_counts_by_connector"][finmind_id][status] == 1
    assert _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,)) == 0
    with pytest.raises(ControllerTickError, match="unresolved dead-letter"):
        _validate_owner_dlq(actual, reconcile, schedule, now, ())
    summary = controller_state.summarize_actual_readback(actual)
    assert summary["unresolved_dlq_count"] == 1
    assert summary["dlq_status_counts_by_connector"] == actual["dlq_status_counts_by_connector"]
    assert controller_state.summarize_actual_readback(summary) == summary
    assert actual["connectors"][1]["freshness"]["status"] == "degraded"
    assert actual["connectors"][1]["source_health"]["status"] == "failed"
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("status", ["pending", "replay_failed", "schema_rejected"])
def test_owner_readback_rejects_own_and_mixed_dlq(owner_dlq_readback, mixed, status):
    runtime, read, reconcile, schedule, now, official_id, finmind_id = owner_dlq_readback
    entries = [(official_id, status)] + ([(finmind_id, "pending")] if mixed else [])
    actual, before = read(entries)
    with pytest.raises(ControllerTickError, match="selected connector scope"):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,))
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


@pytest.mark.parametrize("connector_id", [None, "", " ", "unknown-connector", 123])
def test_owner_readback_rejects_unknown_dlq_attribution(owner_dlq_readback, connector_id):
    runtime, read, reconcile, schedule, now, official_id, _ = owner_dlq_readback
    actual, before = read([(connector_id, "pending")])
    with pytest.raises(ControllerTickError, match="scoped dead-letter counts"):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,))
    assert actual["unresolved_dlq_count"] == 1
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


@pytest.mark.parametrize("mutation", [
    "missing", "null", "list", "empty", "status_missing", "status_extra",
    "negative", "bool", "string", "float", "status_swap", "unknown", "zero_bucket",
    "counts_null", "counts_list",
])
def test_owner_readback_rejects_incomplete_or_contradictory_dlq_map(owner_dlq_readback, mutation):
    runtime, read, reconcile, schedule, now, official_id, finmind_id = owner_dlq_readback
    actual, before = read([(finmind_id, "pending")])
    by_connector = actual["dlq_status_counts_by_connector"]
    counts = by_connector[finmind_id]
    if mutation == "missing":
        actual.pop("dlq_status_counts_by_connector")
    elif mutation in {"null", "list", "empty"}:
        actual["dlq_status_counts_by_connector"] = {"null": None, "list": [], "empty": {}}[mutation]
    elif mutation == "status_missing":
        counts.pop("replayed")
    elif mutation == "status_extra":
        counts["extra"] = 0
    elif mutation in {"negative", "bool", "string", "float"}:
        counts["pending"] = {"negative": -1, "bool": True, "string": "1", "float": 1.0}[mutation]
    elif mutation == "status_swap":
        counts.update(pending=0, replayed=1)
    elif mutation == "unknown":
        by_connector["unknown"] = by_connector.pop(finmind_id)
    elif mutation == "zero_bucket":
        by_connector[official_id] = {status: 0 for status in counts}
    elif mutation == "counts_null":
        by_connector[finmind_id] = None
    elif mutation == "counts_list":
        by_connector[finmind_id] = []
    with pytest.raises(ControllerTickError, match="scoped dead-letter counts"):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,))
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


@pytest.mark.parametrize("mutation", [
    "controller", "sequence", "deployment", "stale", "scope", "snapshot", "global",
    "target_health", "target_freshness", "scheduler_failed",
])
def test_owner_readback_scoped_dlq_preserves_existing_guards(owner_dlq_readback, mutation):
    runtime, read, reconcile, schedule, now, official_id, finmind_id = owner_dlq_readback
    actual, before = read([(finmind_id, "pending")])
    if mutation == "controller":
        actual["controller_state"]["controller_id"] = "forged"
    elif mutation == "sequence":
        actual["controller_state"]["sequence_no"] = 0
    elif mutation == "deployment":
        actual["controller_state"]["deployment"]["git_sha"] = "forged"
    elif mutation == "stale":
        actual["captured_at"] = (now - timedelta(seconds=301)).isoformat()
    elif mutation == "scope":
        schedule["summary"]["exclusive_connector_count"] = 0
    elif mutation == "snapshot":
        actual["requirement_snapshot"]["desired_state_sha256"] = "forged"
    elif mutation == "global":
        actual["unresolved_dlq_count"] = 0
    elif mutation == "target_health":
        actual["connectors"][0]["source_health"]["status"] = "failed"
    elif mutation == "target_freshness":
        actual["connectors"][0]["freshness"]["status"] = "stale"
    elif mutation == "scheduler_failed":
        schedule["summary"]["total_failed"] = 1
    with pytest.raises(ControllerTickError):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,))
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


def test_owner_readback_accepts_only_resolved_target_history(owner_dlq_readback):
    runtime, read, reconcile, schedule, now, official_id, finmind_id = owner_dlq_readback
    actual, before = read([(official_id, "replayed"), (official_id, "duplicate_skipped"), (finmind_id, "pending")])
    assert actual["dlq_count"] == 3
    assert actual["unresolved_dlq_count"] == 1
    assert _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,)) == 0
    schedule["summary"]["exclusive_connector_count"] = 2
    with pytest.raises(ControllerTickError, match="selected connector scope"):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id, finmind_id))
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


def test_scoped_tick_keeps_global_dlq_failure_in_success_readback(
    owner_dlq_readback, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    runtime, read, _, _, _, _, finmind_id = owner_dlq_readback
    actual, before = read([(finmind_id, "pending")])
    # Use the existing current-time tick connector fixture; owner DLQ projection
    # and controller/requirement identities remain the real stored readback.
    actual["connectors"][0] = _actual_readback()["connectors"][0]
    events = []
    config = _config(tmp_path, exclusive_connector_ids=(CONNECTOR_ID,))
    state = _state()
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    _patch_successful_tick(monkeypatch, events,
        expected_force_connector_ids=[CONNECTOR_ID], expected_exclusive_connector_ids=[CONNECTOR_ID])
    reconcile = _reconcile()
    reconcile["desired_state_sha256"] = actual["requirement_snapshot"]["desired_state_sha256"]
    monkeypatch.setattr(controller_worker, "reconcile_desired_state", lambda **kwargs: reconcile)
    monkeypatch.setattr(controller_worker, "read_actual_state", lambda **kwargs: deepcopy(actual))
    result = run_controller_tick(config=config, state=state, store=store, writer=writer)
    assert result["status"] == "ok"
    success = _call(writer, "success")["kwargs"]
    assert success["dlq_count"] == 1
    assert success["payload"]["actual_readback"]["unresolved_dlq_count"] == 1
    assert state.actual_readback["unresolved_dlq_count"] == 1
    assert state.actual_readback["dlq_status_counts_by_connector"] == actual["dlq_status_counts_by_connector"]
    ControllerStateStore(runtime.CONTROLLER_STATE_PATH).save(state)
    readiness = runtime._source_freshness_readiness()
    assert readiness["status"] == "degraded_data"
    assert readiness["data_ready"] is False
    assert runtime.DLQ_STORE_PATH.read_bytes() == before


def test_scoped_readback_requires_complete_map_even_when_globally_empty(owner_dlq_readback):
    _, read, reconcile, schedule, now, official_id, _ = owner_dlq_readback
    actual, _ = read([])
    assert _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,)) == 0
    actual.pop("dlq_status_counts_by_connector")
    with pytest.raises(ControllerTickError, match="scoped dead-letter counts"):
        _validate_owner_dlq(actual, reconcile, schedule, now, (official_id,))
    assert _validate_owner_dlq(actual, reconcile, schedule, now, ()) == 0


# --- COLLECTOR-STEADY-PULL-RESTORE-20261112: continuous Collector-only pull ---

STEADY = controller_worker.COLLECTOR_STEADY_PULL_MODE
COLLECTOR_CONNECTOR_ID = "collector-papers-main"
COLLECTOR_DEFINITION_ID = "strategy-seed-paper-corpus"


def _collector_actual(
    *,
    connector_id: str = COLLECTOR_CONNECTOR_ID,
    definition_id: str | None = COLLECTOR_DEFINITION_ID,
    status: str = "enabled",
    schedule_enabled: bool = True,
    extra_direct_connector: bool = False,
    is_due: bool = True,
    sequence_no: int = 1,
    fetch_binding: dict[str, str] | None = None,
) -> dict[str, Any]:
    from services.source_ingestion.connectors.collector_bundle import COLLECTOR_BUNDLE_ADAPTER_TOKEN

    actual = json.loads(json.dumps(_actual_readback()).replace(CONNECTOR_ID, connector_id))
    actual["controller_state"]["sequence_no"] = sequence_no
    item = actual["connectors"][0]
    item["fetch_binding"] = fetch_binding or {"mode": "provider_owned_adapter", "adapter": COLLECTOR_BUNDLE_ADAPTER_TOKEN}
    item["connector"].update({"status": status, "metadata": {"definition_id": definition_id, "tenant_id": "tenant-a"}})
    # Registered Collector records carry bundle provenance (tenant/PIT), not direct-provider provenance.
    record = item["latest_source_record"]
    record["provenance"] = {
        key: value
        for key, value in record["provenance"].items()
        if key not in {"provider", "dataset", "api_endpoint", "schema_hash"}
    }
    record["provenance"].setdefault("event_time", record["provenance"]["available_time"])
    record["provenance"]["tenant_id"] = "tenant-a"
    from services.source_ingestion.connector_definitions import get_connector_definition

    # The record carries the Collector's own source id, which is not always the definition id
    # (strategy-seed-paper-corpus is served as collector-papers).
    definition = get_connector_definition(definition_id or "")
    collector_source_id = (definition.metadata.get("collector") or {}).get("source_id", definition_id) if definition else definition_id
    record["metadata"] = {
        **(record.get("metadata") or {}),
        "collector": {"source_id": collector_source_id, "bundle_status": "complete"},
    }
    item["schedule"]["enabled"] = schedule_enabled
    item["freshness"]["is_due"] = is_due
    if extra_direct_connector:
        direct = deepcopy(item)
        direct["connector_id"] = "collector-looks-like-direct-provider"
        direct["connector"]["metadata"] = {"definition_id": "tw-twse-tpex-official-market"}
        actual["connectors"].append(direct)
    return actual


def _collector_reconcile(*connector_ids: str) -> dict[str, Any]:
    reconcile = _reconcile()
    reconcile["results"][0]["actions"] = [
        {"dataset": DATASET, "connector_id": cid, "status": "satisfied"} for cid in connector_ids
    ]
    return reconcile


def _steady_env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = {
        "SOURCE_INGEST_CONTROLLER_MODE": STEADY,
        "SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL": "scheduled_tick",
        "SOURCE_INGEST_CONTROLLER_MAX_TICKS": "0",
    }
    values.update(overrides)
    for key in (
        "SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS",
        "SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS",
        "SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        controller_worker,
        "load_controller_token",
        lambda **kwargs: "controller-test-token-that-is-at-least-32-characters",
    )


def test_config_accepts_unbounded_collector_steady_pull_without_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _steady_env(monkeypatch)
    config = controller_worker.config_from_env()
    assert config.mode == STEADY
    assert config.max_ticks == 0
    assert config.truth_level == "scheduled_tick"
    assert config.exclusive_connector_ids == ()


@pytest.mark.parametrize(
    "override",
    [
        {"SOURCE_INGEST_CONTROLLER_MAX_TICKS": "3"},
        {"SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS": "tw-twse-tpex-official-market"},
        {"SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS": COLLECTOR_CONNECTOR_ID},
        {"SOURCE_INGEST_CONTROLLER_FRONTIER_RECOVERY_CONNECTOR_IDS": COLLECTOR_CONNECTOR_ID},
        {"SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL": "reconciled_live_proof"},
    ],
)
def test_config_rejects_steady_pull_with_bounds_or_provider_selection(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, str]
) -> None:
    _steady_env(monkeypatch, **override)
    with pytest.raises(ValueError):
        controller_worker.config_from_env()


def test_ordinary_reconcile_and_pull_stays_finite_and_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    _steady_env(
        monkeypatch,
        SOURCE_INGEST_CONTROLLER_MODE="reconcile_and_pull",
        SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL="reconciled_live_proof",
    )
    with pytest.raises(ValueError, match="MAX_TICKS between 1 and 24"):
        controller_worker.config_from_env()


def test_one_shot_entry_rejects_steady_pull_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid controller mode"):
        controller_worker.run_controller_once(mode=STEADY, state_path=tmp_path / "state.json")


def test_selection_uses_registered_collector_definition_not_name_prefix() -> None:
    reconcile = _collector_reconcile(COLLECTOR_CONNECTOR_ID, "collector-looks-like-direct-provider")
    actual = _collector_actual(extra_direct_connector=True)
    assert controller_worker.select_collector_pull_connectors(actual, reconcile) == [COLLECTOR_CONNECTOR_ID]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "disabled"},
        {"schedule_enabled": False},
        {"definition_id": "tw-twse-tpex-official-market"},
        {"definition_id": None},
        {"is_due": False},
        {"fetch_binding": {"mode": "provider_owned_adapter", "adapter": "TaiwanOfficialMarketDatasetAdapter.records_from_payload"}},
        {"fetch_binding": {"mode": "static_records", "adapter": ""}},
        {"fetch_binding": {"mode": "external_feed", "adapter": ""}},
    ],
)
def test_selection_excludes_disabled_unscheduled_not_due_and_non_collector(kwargs: dict[str, Any]) -> None:
    assert (
        controller_worker.select_collector_pull_connectors(
            _collector_actual(**kwargs), _collector_reconcile(COLLECTOR_CONNECTOR_ID)
        )
        == []
    )


def test_selection_excludes_connector_not_admitted_by_reconcile() -> None:
    assert controller_worker.select_collector_pull_connectors(_collector_actual(), _collector_reconcile()) == []


def _patch_steady(
    monkeypatch: pytest.MonkeyPatch,
    state: ControllerState,
    actual_kwargs: dict[str, Any],
    schedule_calls: list[dict[str, Any]],
) -> None:
    connector_ids = [COLLECTOR_CONNECTOR_ID]
    monkeypatch.setattr(
        controller_worker, "load_desired_state", lambda **kw: (_personas(), _desired_meta())
    )
    monkeypatch.setattr(
        controller_worker, "reconcile_desired_state", lambda **kw: _collector_reconcile(*connector_ids)
    )
    for reader in ("read_actual_state", "read_actual_state_with_fetch_bindings"):
        monkeypatch.setattr(
            controller_worker,
            reader,
            lambda **kw: _collector_actual(sequence_no=state.sequence_no, **actual_kwargs),
        )

    def run_schedule_tick(**kwargs: Any) -> dict[str, Any]:
        schedule_calls.append(kwargs)
        return {
            "summary": {
                "total_ran": 1,
                "total_failed": 0,
                "total_skipped": 0,
                "exclusive_connector_count": len(kwargs["exclusive_connector_ids"]),
            }
        }

    monkeypatch.setattr(controller_worker, "run_schedule_tick", run_schedule_tick)


def test_successive_steady_ticks_invoke_scheduler_for_collector_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, truth_level="scheduled_tick", mode=STEADY)
    state = _state()
    events: list[str] = []
    store = RecordingStateStore(config.state_path, events)
    writer = RecordingWriter(events)
    calls: list[dict[str, Any]] = []
    _patch_steady(monkeypatch, state, {"extra_direct_connector": True}, calls)

    first = run_controller_tick(config=config, state=state, store=store, writer=writer)
    second = run_controller_tick(config=config, state=state, store=store, writer=writer)

    assert len(calls) == 2
    for call in calls:
        assert call["exclusive_connector_ids"] == [COLLECTOR_CONNECTOR_ID]
        assert call["force_connector_ids"] == []
    for result in (first, second):
        assert result["status"] == "ok"
        assert result["controller_mode"] == STEADY
        assert result["provider_egress_attempted"] is True
    assert [c["truth_level"] for c in writer.calls if c["name"] == "success"] == ["scheduled_tick"] * 2


@pytest.mark.parametrize(
    "actual_kwargs", [{"definition_id": "tw-twse-tpex-official-market"}, {"is_due": False}]
)
def test_steady_tick_without_due_collector_connector_pulls_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actual_kwargs: dict[str, Any]
) -> None:
    config = _config(tmp_path, truth_level="scheduled_tick", mode=STEADY)
    state = _state()
    store = RecordingStateStore(config.state_path, [])
    calls: list[dict[str, Any]] = []
    _patch_steady(monkeypatch, state, actual_kwargs, calls)
    # Without terminal pulls the due-state (no execution counts changed) path applies.
    result = run_controller_tick(config=config, state=state, store=store, writer=RecordingWriter([]))
    assert calls == []
    assert result["provider_egress_attempted"] is False
    assert result["schedule_summary"]["total_provider_pulls"] == 0


def test_steady_tick_surfaces_collector_source_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path, truth_level="scheduled_tick", mode=STEADY)
    state = _state()
    store = RecordingStateStore(config.state_path, [])
    calls: list[dict[str, Any]] = []
    _patch_steady(monkeypatch, state, {}, calls)
    monkeypatch.setattr(
        controller_worker,
        "run_schedule_tick",
        lambda **kw: {"summary": {"total_failed": 1, "exclusive_connector_count": 1}, "failed": []},
    )
    with pytest.raises(ControllerTickError, match="failed connector"):
        run_controller_tick(config=config, state=state, store=store, writer=RecordingWriter([]))
    assert state.consecutive_failures == 1


def test_steady_batch_is_bounded_by_scheduler_slots_and_starts_with_least_recent_success() -> None:
    actual = {
        "connectors": [
            {"connector_id": "collector-a", "freshness": {"last_success_at": "2026-11-12T01:00:00Z"}},
            {"connector_id": "collector-b", "freshness": {"last_success_at": None}},
            {"connector_id": "collector-c", "freshness": {"last_success_at": "2026-11-11T01:00:00Z"}},
        ]
    }
    selected = ["collector-a", "collector-b", "collector-c"]

    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=1) == ["collector-b"]
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=2) == ["collector-b", "collector-c"]
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=10) == selected
    assert controller_worker.limit_collector_pull_batch(actual, [], limit=2) == []


def _deferred_scope_validate(
    actual: dict[str, Any], now: datetime, items: list[dict[str, Any]] | None = None, selected_at: datetime | None = None
):
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1
    return _validate_terminal_readback_impl(
        reconcile=_reconcile(),
        schedule=schedule,
        actual=actual,
        expected_controller_id=actual["controller_state"]["controller_id"],
        expected_sequence_no=actual["controller_state"]["sequence_no"],
        expected_deployment=actual["controller_state"]["deployment"],
        expected_exclusive_connector_ids=(CONNECTOR_ID,),
        now=now,
        frontier_items=items or [],
        session_selected_at=selected_at,
    )


def _queued_item(run_date: str, **overrides: Any) -> dict[str, Any]:
    return {
        "frontier_id": "frontier-a0bceb2da89b", "connector_id": CONNECTOR_ID, "status": "queued",
        "attempts": 0, "last_error": None, "job_parameters": {"run_date": run_date}, **overrides,
    }


def _queued_actual(run_date: str, now: datetime, count: int = 1) -> dict[str, Any]:
    actual = _actual_readback()
    stamp = now.isoformat().replace("+00:00", "Z")
    actual["captured_at"] = stamp
    actual["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = stamp
    actual["frontier_backlog"] = count
    actual["frontier_backlog_by_connector"] = {CONNECTOR_ID: count}
    return actual


def test_terminal_readback_defers_untouched_queue_for_unclosed_later_session() -> None:
    now = datetime.now(timezone.utc)
    items = [_queued_item("2099-01-01")]  # later than any closed session
    assert _deferred_scope_validate(_queued_actual("2099-01-01", now), now, items) == 0


@pytest.mark.parametrize(
    "item",
    [
        _queued_item("2000-01-03"),  # requested/closed session stays a hard failure
        _queued_item("2099-01-01", attempts=1),
        _queued_item("2099-01-01", last_error="boom"),
        _queued_item("2099-01-01", status="retry"),
        _queued_item("2099-01-01", connector_id="other"),
    ],
)
def test_terminal_readback_still_rejects_non_deferrable_queue(item: dict[str, Any]) -> None:
    now = datetime.now(timezone.utc)
    with pytest.raises(ControllerTickError, match="unresolved frontier|contradict"):
        _deferred_scope_validate(_queued_actual(item["job_parameters"]["run_date"], now), now, [item])


@pytest.mark.parametrize(
    "now,connector,expected",
    [
        ("2026-11-13T02:48:00Z", "tw-twse-tpex-official-market", "2026-11-12"),  # 10:48 Taipei -> prior close
        ("2026-11-13T05:29:00Z", "tw-twse-tpex-official-market", "2026-11-12"),
        ("2026-11-13T05:30:00Z", "tw-twse-tpex-official-market", "2026-11-13"),  # 13:30 close
        ("2026-11-16T02:00:00Z", "tw-twse-tpex-official-market", "2026-11-13"),  # Monday -> Friday
        ("2026-12-24T22:49:00Z", "tw-taifex-futures-options-chip", "2026-12-23"),  # 12/25 06:49 Taipei
        ("2026-12-24T22:50:00Z", "tw-taifex-futures-options-chip", "2026-12-24"),  # 12/25 06:50 Taipei
        ("2026-12-26T00:25:00Z", "tw-taifex-futures-options-chip", "2026-12-24"),  # 12/26 08:25 Taipei
        ("2026-12-24T21:39:00Z", "tw-official-twse-margin-balances", "2026-12-23"),  # 12/25 05:39 Taipei
        ("2026-12-24T21:40:00Z", "tw-official-twse-margin-balances", "2026-12-24"),  # 12/25 05:40 Taipei
        ("2026-12-24T12:14:00Z", "tw-official-tpex-institutional-flow", "2026-12-23"),  # 12/24 20:14 Taipei
        ("2026-12-24T12:15:00Z", "tw-official-tpex-institutional-flow", "2026-12-24"),  # 12/24 20:15 Taipei
        ("2026-11-13T05:30:00Z", "tw-finmind-broker-daily-report", "2026-11-12"),  # FinMind 18:00 cutoff kept
        ("2026-11-13T10:00:00Z", "tw-finmind-broker-daily-report", "2026-11-13"),
    ],
)
def test_latest_eligible_session_boundaries(now: str, connector: str, expected: str) -> None:
    from services.source_ingestion.controller_worker import _latest_eligible_session

    parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
    assert _latest_eligible_session(connector, parsed).isoformat() == expected


def test_latest_eligible_session_honors_saturday_makeup_trading_day(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.source_ingestion.chip_publication_schedule import make_calendar_session_day

    sat_cal = make_calendar_session_day(["2026-10-05"], trading_days=["2026-10-03"])
    monkeypatch.setattr(controller_worker, "_governed_chip_session_day", sat_cal)
    assert controller_worker._latest_eligible_session(
        "tw-taifex-futures-options-chip", datetime.fromisoformat("2026-10-04T00:25:00+00:00")
    ).isoformat() == "2026-10-03"
    assert controller_worker._latest_eligible_session(
        "tw-twse-tpex-official-market", datetime.fromisoformat("2026-10-03T06:00:00+00:00")
    ).isoformat() == "2026-10-03"


NOV13_MORNING = datetime(2026, 11, 13, 2, 48, tzinfo=timezone.utc)  # actual 10:48 Taipei


def _nov(frontier_id: str, run_date: str, **overrides: Any) -> dict[str, Any]:
    return _queued_item(run_date, frontier_id=frontier_id, **overrides)


def test_terminal_readback_defers_only_session_after_real_latest_closed() -> None:
    from datetime import timedelta
    from services.source_ingestion.controller_worker import _latest_eligible_session

    now = datetime.now(timezone.utc)
    later = (_latest_eligible_session(CONNECTOR_ID, now) + timedelta(days=1)).isoformat()
    assert _deferred_scope_validate(_queued_actual(later, now), now, [_nov("frontier-a0bceb2da89b", later)]) == 0


@pytest.mark.parametrize(
    "items,count,match",
    [
        # requested-day work plus newly queued later work: never netted away
        ([_nov("f-req", "2026-11-12"), _nov("f-later", "2026-11-13")], 2, "unresolved frontier"),
        ([_nov("f-req", "2026-11-12")], 1, "unresolved frontier"),
        # concurrent enqueue: aggregate (1) predates the item list (2), or the reverse
        ([_nov("f-req", "2026-11-12"), _nov("f-later", "2026-11-13")], 1, "contradict"),
        ([_nov("f-later", "2026-11-13")], 2, "contradict"),
        ([_nov("f-later", "2026-11-13"), _nov("f-later", "2026-11-13")], 2, "malformed or duplicated"),
        # holiday/weekend: Sunday Nov15 morning-closed session is Fri Nov13, so Nov13 is requested work
        ([_nov("f-fri", "2026-11-13")], 1, None),
    ],
)
def test_terminal_readback_reconciles_frontier_items_exactly(items, count, match) -> None:
    now = NOV13_MORNING
    if match is None:
        now = datetime(2026, 11, 15, 3, 0, tzinfo=timezone.utc)
        with pytest.raises(ControllerTickError, match="unresolved frontier"):
            _deferred_scope_validate(_queued_actual("2026-11-13", now, count), now, items)
        return
    with pytest.raises(ControllerTickError, match=match):
        _deferred_scope_validate(_queued_actual("x", now, count), now, items)


def test_terminal_readback_does_not_defer_queued_work_for_non_taiwan_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real validator fixture: us_price_daily-style connector, queued run_date today, attempts 0, no error.
    monkeypatch.setattr(controller_worker, "_TAIWAN_SESSION_CONNECTOR_IDS", frozenset({"tw-taifex-futures-options-chip"}))
    now = datetime.fromisoformat("2026-11-13T02:48:00+00:00")
    assert controller_worker._latest_eligible_session(CONNECTOR_ID, now) is None
    with pytest.raises(Exception, match="unresolved frontier"):
        _deferred_scope_validate(_queued_actual("2026-11-13", now), now, [_queued_item("2026-11-13")])


def test_terminal_readback_binds_deferral_to_session_selected_at_across_close() -> None:
    selected = datetime(2026, 11, 13, 5, 29, 59, tzinfo=timezone.utc)  # Taipei 13:29:59, Nov12 still latest
    later = datetime(2026, 11, 13, 5, 31, tzinfo=timezone.utc)  # observed after 13:30 close
    items = [_nov("frontier-a0bceb2da89b", "2026-11-13")]
    actual = _queued_actual("2026-11-13", later)
    # Selected-session binding: later queued Nov13 work stays deferred.
    assert _deferred_scope_validate(actual, later, items, selected_at=selected) == 0
    # Without the binding the real clock retargets Nov13 and fails closed.
    with pytest.raises(ControllerTickError, match="unresolved frontier"):
        _deferred_scope_validate(actual, later, items)
    # Requested-session work (Nov12) is never deferred, and a future selection cannot hide it.
    req = [_nov("f-req", "2026-11-12")]
    with pytest.raises(ControllerTickError, match="unresolved frontier"):
        _deferred_scope_validate(_queued_actual("2026-11-12", later), later, req, selected_at=selected)
    # Failed/attempted later work is never deferred.
    with pytest.raises(ControllerTickError, match="unresolved frontier"):
        _deferred_scope_validate(actual, later, [_nov("f-x", "2026-11-13", attempts=1)], selected_at=selected)


def test_finmind_1800_cutoff_session_binds_to_selected_at() -> None:
    from services.source_ingestion.controller_worker import _latest_eligible_session

    finmind = "tw-finmind-broker-daily-report"
    selected = datetime(2026, 11, 13, 9, 59, 59, tzinfo=timezone.utc)  # 17:59:59 Taipei
    later = datetime(2026, 11, 13, 10, 1, tzinfo=timezone.utc)  # after 18:00 publication
    # The terminal validator evaluates min(observed now, selected_at): Nov12 stays the
    # requested session across the 18:00 cutoff, while the real clock would retarget Nov13.
    assert _latest_eligible_session(finmind, min(later, selected)).isoformat() == "2026-11-12"
    assert _latest_eligible_session(finmind, later).isoformat() == "2026-11-13"


def test_steady_request_carries_one_collector_pull_so_serial_pulls_fit_one_http_timeout() -> None:
    """Serial claimed pulls share one HTTP request; a steady tick must claim exactly one."""
    assert controller_worker.STEADY_PULLS_PER_REQUEST == 1
    import inspect

    src = inspect.getsource(controller_worker.run_controller_tick)
    assert "limit=STEADY_PULLS_PER_REQUEST" in src
    assert "STEADY_PULLS_PER_REQUEST if steady else config.max_concurrency" in src


# --- steady RPC timeouts -----------------------------------------------------------------


def test_steady_rpc_timeouts_derive_from_collector_read_budget_with_headroom() -> None:
    from services.source_ingestion.connectors.collector_bundle import (
        COLLECTOR_REQUEST_READ_BUDGET_SECONDS,
        LATEST_CLOSE_PERSISTED_ROWS_PER_PULL,
    )

    cw = controller_worker
    assert cw.STEADY_PULL_SERVER_BOUND_SECONDS >= (
        COLLECTOR_REQUEST_READ_BUDGET_SECONDS
        + LATEST_CLOSE_PERSISTED_ROWS_PER_PULL * cw.STEADY_PULL_POST_PROCESS_SECONDS_PER_ROW
        + cw.STEADY_PULL_SEARCH_NOTIFY_SECONDS
    )
    assert cw.STEADY_PULL_RPC_TIMEOUT_SECONDS >= 2 * 31
    assert cw.STEADY_RECONCILE_RPC_TIMEOUT_SECONDS >= 2 * 30


@pytest.mark.parametrize("symbols", [[], ["2330.TWSE"], ["2330"]], ids=["no-symbols", "qualified", "bare"])
def test_social_scheduled_handler_preserves_delivery_without_unneeded_price_reads(
    tmp_path, monkeypatch, symbols, record_property
):
    import time
    from fastapi.testclient import TestClient
    from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter
    from services.source_ingestion.main import create_app
    from services.source_ingestion.tests.test_collector_outcome_truth import setup_governed_pipeline

    authority_reader = CollectorBundleAdapter._instrument_authority
    runtime, connector, files = setup_governed_pipeline(tmp_path, monkeypatch, "social", producer=True)
    # Replace the fixture's authority stub with the production run-file reader.
    monkeypatch.setattr(CollectorBundleAdapter, "_instrument_authority", authority_reader)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    monkeypatch.delenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", raising=False)
    price = tmp_path / "market_data_store/normalized/tw_price_daily/date=2026-11-10/run.jsonl"
    price.parent.mkdir(parents=True)
    line = json.dumps({"metadata": {"symbol_canonical": "2330.TWSE", "normalized_row": {"close": 100}}})
    price.write_text((line + "\n") * 1393, encoding="utf-8")
    items_path = next(p for p in files if p.endswith("items.jsonl"))
    items = [json.loads(line) for line in files[items_path].splitlines()]
    for item in items:
        item["symbols"] = symbols
    files[items_path] = b"\n".join(json.dumps(item).encode() for item in items)
    runtime.schedule_config_store.upsert_schedule(connector.connector_id, interval_seconds=60, enabled=True)
    request = {"exclusive_connector_ids": [connector.connector_id],
               "force_connector_ids": [connector.connector_id], "max_concurrency": 1}
    price_opens = []
    original_open = Path.open

    def counted_open(path, *args, **kwargs):
        if "/normalized/tw_price_daily/" in str(path):
            price_opens.append(str(path))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted_open)
    for phase in ("cold", "warm-empty", "restart-empty"):
        if phase == "restart-empty":
            runtime = create_runtime(data_dir=tmp_path)
        previous_opens = len(price_opens)
        with TestClient(create_app(runtime)) as client:
            start = time.monotonic()
            response = client.post("/api/source-ingest/run-scheduled", json=request)
            elapsed = time.monotonic() - start
        record_property(f"{phase}_handler_seconds", elapsed)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["summary"]["total_ran"] == 1
        assert body["summary"]["total_failed"] == 0, body
        receipt = body["ran"][0]["receipt"]
        expected_count = (3 if symbols else 2) if phase == "cold" else 0
        assert receipt["raw_count"] == receipt["normalized_count"] == expected_count
        # Work is independent of the number/size of historical files for these paths.
        assert len(price_opens) - previous_opens == (1 if symbols == ["2330"] and phase == "cold" else 0)
    state = runtime.connector_store.get_fetch_state(connector.connector_id)["collector_outcome"]
    assert state["no_new_data"] is True
    assert state["observed"]["health_state"] == "healthy"


def _serve_steady(paths_delay: dict[str, float]):
    import http.server
    import threading
    import time

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            delay = paths_delay[self.path]
            if delay < 0:
                time.sleep(3)  # effectively never responds within the test bound
                return
            time.sleep(delay)
            if self.path.endswith("/run-scheduled"):
                body = {
                    "summary": {
                        "total_ran": 1,
                        "total_failed": 0,
                        "total_skipped": 0,
                        "exclusive_connector_count": 1,
                    }
                }
            else:
                body = _collector_reconcile(COLLECTOR_CONNECTOR_ID)
                sha = _desired_meta()["sha256"]
                body["desired_state_sha256"] = sha
                body["pre_readback"] = {}
                body["post_readback"] = {"requirement_snapshot": {"sequence": 1, "desired_state_sha256": sha}}
                body["accepted_requirement_snapshot"] = {
                    "sequence": 1,
                    "desired_state_sha256": sha,
                    "authoritative": True,
                }
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _steady_server_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, schedule_delay: float, reconcile_delay: float
) -> dict[str, Any]:
    monkeypatch.setattr(controller_worker, "STEADY_PULL_RPC_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(controller_worker, "STEADY_RECONCILE_RPC_TIMEOUT_SECONDS", 1.5)
    server = _serve_steady(
        {
            "/api/source-ingest/run-scheduled": schedule_delay,
            "/api/source-ingest/persona-source-provisioning/reconcile": reconcile_delay,
        }
    )
    try:
        config = replace(
            _config(tmp_path, truth_level="scheduled_tick", mode=STEADY),
            api_url=f"http://127.0.0.1:{server.server_address[1]}",
            timeout_seconds=0.5,
        )
        state = _state()
        store = RecordingStateStore(config.state_path, [])
        monkeypatch.setattr(
            controller_worker, "load_desired_state", lambda **kw: (_personas(), _desired_meta())
        )
        for reader in ("read_actual_state", "read_actual_state_with_fetch_bindings"):
            monkeypatch.setattr(
                controller_worker,
                reader,
                lambda **kw: _collector_actual(sequence_no=state.sequence_no),
            )
        return run_controller_tick(config=config, state=state, store=store, writer=RecordingWriter([]))
    finally:
        server.shutdown()
        server.server_close()


def test_steady_run_scheduled_slower_than_config_timeout_but_inside_bound_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _steady_server_tick(tmp_path, monkeypatch, schedule_delay=1.0, reconcile_delay=0.0)
    assert result["status"] == "ok"


def test_steady_run_scheduled_that_never_responds_fails_within_dedicated_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    start = time.monotonic()
    with pytest.raises(Exception) as raised:
        _steady_server_tick(tmp_path, monkeypatch, schedule_delay=-1, reconcile_delay=0.0)
    elapsed = time.monotonic() - start
    # Counter that does not depend on host speed: a server that never answers can only end the tick through the
    # dedicated RPC timeout (patched to 1.5 s above), and it does end it with that timeout, not a hang or another error.
    assert isinstance(raised.value, controller_worker.ControllerTickError) and "timed out" in str(raised.value)
    wall_clock_bounds.check("controller_worker.steady_rpc_timeout_failure", elapsed, 2.9, unit="s", strict=True)


def test_steady_reconcile_slower_than_config_timeout_but_inside_bound_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _steady_server_tick(tmp_path, monkeypatch, schedule_delay=0.0, reconcile_delay=1.0)
    assert result["status"] == "ok"


def test_steady_reconcile_that_never_responds_fails_within_dedicated_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    start = time.monotonic()
    with pytest.raises(Exception) as raised:
        _steady_server_tick(tmp_path, monkeypatch, schedule_delay=0.0, reconcile_delay=-1)
    elapsed = time.monotonic() - start
    # Counter that does not depend on host speed: a server that never answers can only end the tick through the
    # dedicated RPC timeout (patched to 1.5 s above), and it does end it with that timeout, not a hang or another error.
    assert isinstance(raised.value, controller_worker.ControllerTickError) and "timed out" in str(raised.value)
    wall_clock_bounds.check("controller_worker.steady_rpc_timeout_failure", elapsed, 2.9, unit="s", strict=True)


def test_steady_timeout_env_may_raise_but_never_lower_below_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(_config(tmp_path, truth_level="scheduled_tick", mode=STEADY), timeout_seconds=1.0)
    state = _state()
    calls: list[dict[str, Any]] = []
    _patch_steady(monkeypatch, state, {}, calls)
    run_controller_tick(
        config=config, state=state, store=RecordingStateStore(config.state_path, []), writer=RecordingWriter([])
    )
    assert [c["timeout_seconds"] for c in calls] == [controller_worker.STEADY_PULL_RPC_TIMEOUT_SECONDS]


from services.source_ingestion.tests.test_scheduled_connector import (  # noqa: E402,F401
    _configure_with_records,
    _read_headers,
    client,
)


def test_controller_disconnect_keeps_execution_lock_and_terminal_receipt_without_duplicates(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real uvicorn endpoint + real controller HTTP client with a short request timeout.

    The configured fetch is held in flight past the controller's timeout, so the controller
    disconnects. Execution must stay in flight under the source execution lock (a second
    controller request cannot overlap it), finish with a terminal receipt, persist exactly one
    run/record, and a later tick must see it as already run instead of executing it again.
    """
    import socket
    import threading
    import time
    import urllib.error

    import uvicorn
    from services.source_ingestion import controller_worker

    test_client, _, module = client
    assert _configure_with_records(test_client, connector_id="conn-disconnect").status_code == 201
    assert test_client.put(
        "/api/source-ingest/connectors/conn-disconnect/schedule",
        json={"interval_seconds": 3600, "enabled": True},
    ).status_code == 200

    fetcher = module.runtime.configured_fetcher
    real_fetch = fetcher.fetch_batch
    entered, release, calls = threading.Event(), threading.Event(), []

    def gated_fetch(*args, **kwargs):
        calls.append(time.monotonic())
        entered.set()
        assert release.wait(timeout=20), "test never released the in-flight fetch"
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(fetcher, "fetch_batch", gated_fetch)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(module.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    api_url = f"http://127.0.0.1:{port}"
    token = _read_headers()["Authorization"].split(" ", 1)[1]
    try:
        with pytest.raises((TimeoutError, urllib.error.URLError, socket.timeout)):
            controller_worker.run_schedule_tick(
                api_url=api_url, max_concurrency=1, timeout_seconds=0.5, controller_token=token
            )
        assert entered.wait(timeout=5)
        lock = module.runtime.source_execution_lock
        assert not lock.acquire(blocking=False), "execution must still hold the source execution lock"

        overlap: list[object] = []

        def second_request() -> None:
            try:
                overlap.append(
                    controller_worker.run_schedule_tick(
                        api_url=api_url, max_concurrency=1, timeout_seconds=30.0, controller_token=token
                    )
                )
            except Exception as exc:  # pragma: no cover - surfaced by the assertions below
                overlap.append(exc)

        second = threading.Thread(target=second_request, daemon=True)
        second.start()
        time.sleep(0.5)
        assert len(calls) == 1 and not overlap, "a second request must wait, not overlap the fetch"

        release.set()
        second.join(timeout=20)
        assert not second.is_alive() and len(overlap) == 1 and isinstance(overlap[0], dict)
        assert overlap[0]["summary"]["total_ran"] == 0, "the later tick must not re-run the connector"
    finally:
        release.set()
        server.should_exit = True
        thread.join(timeout=10)

    assert len(calls) == 1
    runs = module.runtime.store.list_runs()
    assert len(runs) == 1 and runs[0].status.value == "completed"
    assert len(module.runtime.evidence_repository.list_source_records()) == 1
    assert len(module.runtime.store.list_frontier(status="done")) == 1
    assert module.runtime.connector_store.get_fetch_state("conn-disconnect")["attempts"] == 1
    receipt = test_client.get(f"/api/source-ingest/receipts/{runs[0].ingest_run_id}")
    assert receipt.status_code == 200 and receipt.json()["receipt"]["status"] == "completed"


def _continuing(actual: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    item = actual["connectors"][0]
    state = {
        "last_error": None,
        "collector_outcome": {"observed": {"continuation_pending": True}, "complete": False},
    }
    state.update(overrides.pop("state", {}))
    item["fetch_state"] = state
    item["freshness"]["latest_run"] = {"status": overrides.pop("run_status", "completed")}
    item["freshness"].update(overrides)
    return actual


def test_selection_continues_partial_newest_session_before_cadence() -> None:
    actual = _continuing(_collector_actual(is_due=False))
    assert controller_worker.select_collector_pull_connectors(
        actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)
    ) == [COLLECTOR_CONNECTOR_ID]


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": {"last_error": "boom"}},
        {"state": {"collector_outcome": {"observed": {}, "complete": False}}},
        {"state": {"collector_outcome": {"observed": {"continuation_pending": "yes"}}}},
        {"run_status": "failed"},
        {"status": "degraded"},
    ],
)
def test_selection_continuation_negatives_keep_finished_cadence(overrides: dict[str, Any]) -> None:
    actual = _continuing(_collector_actual(is_due=False), **overrides)
    assert controller_worker.select_collector_pull_connectors(
        actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)
    ) == []


def test_resolved_partial_pull_selected_before_86400s_cadence(tmp_path: Path) -> None:
    from services.source_ingestion.tests.test_collector_partial_bundle_resolution import (
        T86,
        _build_market,
        _write_recorded_closures,
    )

    def _daily_actual_from_pull(result: Any) -> dict[str, Any]:
        actual = _collector_actual(
            connector_id=T86,
            definition_id=T86,
            is_due=False,
        )
        item = actual["connectors"][0]
        item["schedule"]["interval_seconds"] = 86400
        item["fetch_state"] = {
            "last_error": None,
            "collector_outcome": {
                "observed": dict(result.observed),
                "complete": result.complete,
            },
        }
        item["freshness"]["status"] = "stale"
        item["freshness"]["latest_run"] = {"status": "completed"}
        item["freshness"]["last_success_at"] = "2026-12-02T06:38:09Z"
        item["freshness"]["last_failure_at"] = "2026-12-02T06:20:00Z"
        return actual

    # Case 1: resolved empty partial + capped prefix -> continuation_pending True -> selected before 86400 s cadence.
    capped_root = tmp_path / "capped"
    capped_specs = [
        ("backfill-2026-07-10", "2026-07-10", {
            "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-07-13", "2026-07-13", {
            "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 4,
        }),
    ]
    capped_adapter = _build_market(
        capped_root, T86, "tw_institutional_flow", capped_specs, cadence=86400, max_records=2
    )
    _write_recorded_closures(capped_root / "store", ["2026-07-10"])
    capped_result = capped_adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert not capped_result.complete and len(capped_result.records) == 2

    capped_actual = _daily_actual_from_pull(capped_result)
    capped_item = capped_actual["connectors"][0]
    assert controller_worker._collector_continuation_pending(capped_item, capped_item["freshness"]) is True
    assert controller_worker.select_collector_pull_connectors(
        capped_actual, _collector_reconcile(T86)
    ) == [T86]

    # Case 2: unresolved partial in the window -> no continuation -> waits for 86400 s cadence.
    unresolved_root = tmp_path / "unresolved"
    unresolved_specs = [
        ("backfill-2026-07-10", "2026-07-10", {
            "finished": "2026-11-11T09:33:18Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-07-13", "2026-07-13", {
            "finished": "2026-11-11T09:40:00Z", "status": "complete", "rows": 2,
        }),
        ("backfill-2026-07-14", "2026-07-14", {
            "finished": "2026-11-11T09:50:00Z", "status": "partial", "reason": "no_data_for_date", "rows": 0,
        }),
        ("backfill-2026-07-15", "2026-07-15", {
            "finished": "2026-11-11T10:00:00Z", "status": "complete", "rows": 2,
        }),
    ]
    unresolved_adapter = _build_market(
        unresolved_root, T86, "tw_institutional_flow", unresolved_specs, cadence=86400, max_records=10
    )
    _write_recorded_closures(unresolved_root / "store", ["2026-07-10"])
    unresolved_result = unresolved_adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert not unresolved_result.complete and len(unresolved_result.records) == 2

    unresolved_actual = _daily_actual_from_pull(unresolved_result)
    unresolved_item = unresolved_actual["connectors"][0]
    assert controller_worker._collector_continuation_pending(unresolved_item, unresolved_item["freshness"]) is False
    assert controller_worker.select_collector_pull_connectors(
        unresolved_actual, _collector_reconcile(T86)
    ) == []

    # Case 3: pull finishes complete -> no continuation -> waits for 86400 s cadence.
    done_root = tmp_path / "done"
    done_adapter = _build_market(
        done_root, T86, "tw_institutional_flow", capped_specs, cadence=86400, max_records=10
    )
    _write_recorded_closures(done_root / "store", ["2026-07-10"])
    done_result = done_adapter.pull(cursor="2026-11-11T09:33:18Z#backfill-2026-07-10|items=0")
    assert done_result.complete and len(done_result.records) == 4

    done_actual = _daily_actual_from_pull(done_result)
    done_item = done_actual["connectors"][0]
    assert controller_worker._collector_continuation_pending(done_item, done_item["freshness"]) is False
    assert controller_worker.select_collector_pull_connectors(
        done_actual, _collector_reconcile(T86)
    ) == []


def test_host_not_offered_is_excluded_even_if_due_or_continuing():
    actual = _continuing(_collector_actual(is_due=True))
    actual["connectors"][0]["collector_offering"] = {"offered": False, "reason": "missing_credential"}
    assert controller_worker.select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == []
    actual["connectors"][0]["collector_offering"] = {"offered": True, "reason": None}
    assert controller_worker.select_collector_pull_connectors(actual, _collector_reconcile(COLLECTOR_CONNECTOR_ID)) == [COLLECTOR_CONNECTOR_ID]


def _dlq_scoped_actual(pending: int) -> dict[str, Any]:
    actual = _actual_readback()
    actual["dlq_count"] = pending
    actual["pending_dlq_count"] = pending
    actual["unresolved_dlq_count"] = pending
    actual["dlq_status_counts"]["pending"] = pending
    if pending:
        actual["dlq_status_counts_by_connector"] = {
            CONNECTOR_ID: {**actual["dlq_status_counts"], "pending": pending}
        }
    return actual


def _validate_dlq_delta(actual: dict[str, Any], pre: dict[str, int] | None) -> int:
    schedule = _schedule()
    schedule["summary"]["exclusive_connector_count"] = 1
    return _validate_terminal_readback_impl(
        reconcile=_reconcile(),
        schedule=schedule,
        actual=actual,
        expected_controller_id=actual["controller_state"]["controller_id"],
        expected_sequence_no=actual["controller_state"]["sequence_no"],
        expected_deployment=actual["controller_state"]["deployment"],
        expected_exclusive_connector_ids=(CONNECTOR_ID,),
        pre_unresolved_dlq_by_connector=pre,
    )


def test_steady_dlq_gate_accepts_preexisting_entries_and_reports_them() -> None:
    from services.source_ingestion.controller_worker import scoped_unresolved_dlq_by_connector

    pre_actual = _dlq_scoped_actual(14)
    pre = scoped_unresolved_dlq_by_connector(pre_actual, (CONNECTOR_ID,))
    assert pre == {CONNECTOR_ID: 14}
    _validate_dlq_delta(_dlq_scoped_actual(14), pre)


def test_steady_dlq_gate_rejects_new_entry_over_backlog() -> None:
    with pytest.raises(ControllerTickError, match=r"1 new unresolved dead-letter"):
        _validate_dlq_delta(_dlq_scoped_actual(15), {CONNECTOR_ID: 14})


def test_bounded_mode_still_rejects_preexisting_entries() -> None:
    with pytest.raises(ControllerTickError, match="14 unresolved dead-letter"):
        _validate_dlq_delta(_dlq_scoped_actual(14), None)


def test_steady_dlq_gate_still_rejects_contradictory_scoped_counts() -> None:
    actual = _dlq_scoped_actual(14)
    actual["dlq_status_counts_by_connector"][CONNECTOR_ID]["pending"] = 3
    with pytest.raises(ControllerTickError, match="scoped dead-letter counts"):
        _validate_dlq_delta(actual, {CONNECTOR_ID: 14})


# --- COLLECTOR-PRIORITY-METADATA-REVERIFY-R2-20261122: failing TPEx history yields to due holidays/suspension ---


def _rc2_collector_item(
    connector_id: str,
    *,
    is_due: bool = True,
    last_success_at: str | None = None,
    last_failure_at: str | None = None,
    last_error: str | None = None,
    consecutive_failures: int = 0,
    run_status: str = "completed",
    continuation_pending: bool = False,
    newest_session_pending: bool | None = None,
) -> dict[str, Any]:
    actual = _collector_actual(connector_id=connector_id, definition_id=connector_id, is_due=is_due)
    item = deepcopy(actual["connectors"][0])
    item["freshness"].update(
        {
            "is_due": is_due,
            "last_success_at": last_success_at,
            "last_failure_at": last_failure_at,
            "status": "stale" if last_error else "fresh",
            "latest_run": {"ingest_run_id": f"run-{connector_id}", "status": run_status},
            "latest_receipt": {"ingest_run_id": f"run-{connector_id}", "status": run_status},
        }
    )
    item["source_health"].update(
        {
            "status": "degraded" if last_error else "ok",
            "consecutive_failures": consecutive_failures,
            "last_error": last_error,
            "last_success_at": last_success_at,
        }
    )
    item["fetch_state"] = {
        "last_error": last_error,
        "collector_outcome": {
            "complete": False,
            "no_new_data": False,
            "observed": {
                "continuation_pending": continuation_pending,
                "newest_session_pending": newest_session_pending,
                "health_state": "degraded" if last_error else "healthy",
            },
        },
    }
    return item


def test_rc2_failing_tpex_history_yields_to_due_holidays_and_suspension_and_retries_via_last_attempt() -> None:
    """Acceptance 2: reproduce the RC2 selector state from survivorship-due-and-scheduled-priority-20261122T1226Z.json."""
    tpex_id = "collector-tw-tpex-price-history"
    holidays_id = "collector-tw-trading-holidays"
    suspension_id = "collector-tw-trading-suspension"

    tpex_failing = _rc2_collector_item(
        tpex_id,
        is_due=True,
        last_success_at="2026-11-22T00:17:45Z",
        last_failure_at="2026-11-22T12:25:18Z",
        last_error=(
            "scheduled connector fetch failed for collector-tw-tpex-price-history: "
            "collector pull for collector-tw-tpex-price-history is degraded: "
            "collector_complete_boundary_unverified, cursor_lag_over_7_days"
        ),
        consecutive_failures=1,
        run_status="failed",
        continuation_pending=True,
        newest_session_pending=None,
    )
    holidays_due = _rc2_collector_item(
        holidays_id,
        is_due=True,
        last_success_at="2026-11-21T12:21:21Z",
        last_failure_at="2026-11-22T00:03:54Z",
    )
    suspension_due = _rc2_collector_item(
        suspension_id,
        is_due=True,
        last_success_at="2026-11-21T12:21:36Z",
        last_failure_at="2026-11-21T07:53:46Z",
    )

    actual = _collector_actual(connector_id=tpex_id, definition_id=tpex_id)
    actual["connectors"] = [tpex_failing, holidays_due, suspension_due]
    reconcile = _collector_reconcile(tpex_id, holidays_id, suspension_id)

    selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert selected == [tpex_id, holidays_id, suspension_id]

    # Slot 1: failing TPEx history yields to suspension (oldest last_attempt = 2026-11-21T12:21:36Z).
    batch_1 = controller_worker.limit_collector_pull_batch(
        actual, selected, limit=controller_worker.STEADY_PULLS_PER_REQUEST
    )
    assert batch_1 == [suspension_id]

    # Slot 2: after suspension succeeds at 12:26:30Z, failing TPEx history yields to holidays (last_attempt = 00:03:54Z).
    suspension_done = _rc2_collector_item(
        suspension_id, is_due=False, last_success_at="2026-11-22T12:26:30Z", last_failure_at="2026-11-21T07:53:46Z"
    )
    actual["connectors"] = [tpex_failing, holidays_due, suspension_done]
    selected_2 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert selected_2 == [tpex_id, holidays_id]
    batch_2 = controller_worker.limit_collector_pull_batch(
        actual, selected_2, limit=controller_worker.STEADY_PULLS_PER_REQUEST
    )
    assert batch_2 == [holidays_id]

    # Slot 3: after holidays succeeds at 12:27:30Z (or even if both stay due with newer attempts), TPEx history retries.
    holidays_done = _rc2_collector_item(
        holidays_id, is_due=False, last_success_at="2026-11-22T12:27:30Z", last_failure_at="2026-11-22T00:03:54Z"
    )
    actual["connectors"] = [tpex_failing, holidays_done, suspension_done]
    selected_3 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert selected_3 == [tpex_id]
    batch_3 = controller_worker.limit_collector_pull_batch(
        actual, selected_3, limit=controller_worker.STEADY_PULLS_PER_REQUEST
    )
    assert batch_3 == [tpex_id]

    # When TPEx has a genuinely pending fresh market session (not failing), it keeps priority ahead of due backlog.
    tpex_fresh_pending = _rc2_collector_item(
        tpex_id,
        is_due=True,
        last_success_at="2026-11-22T12:00:00Z",
        last_failure_at=None,
        continuation_pending=True,
        newest_session_pending=True,
    )
    actual["connectors"] = [tpex_fresh_pending, holidays_due, suspension_due]
    selected_4 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert (
        controller_worker.limit_collector_pull_batch(
            actual, selected_4, limit=controller_worker.STEADY_PULLS_PER_REQUEST
        )
        == [tpex_id]
    )


def test_steady_controller_ticks_yield_from_failing_tpex_to_holidays_and_suspension_then_retry_and_preserve_held_symbol_priority(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Acceptance 2 end-to-end regression: real steady controller ticks (1 pull slot per steady tick),
    real scheduler and CollectorBundleAdapter with independently pending holiday and suspension connectors
    and a repeatedly failing TPEx history connector."""
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.tests.test_collector_newest_session_progress import recorded_run
    from services.source_ingestion.tests.test_scheduled_connector import admission_stack as make_admission_stack

    with cb._METADATA_CACHE_LOCK:
        cb._METADATA_CACHE.clear()

    http, module, _reads, wanted, files, _transport, tick = make_admission_stack.__wrapped__(
        client, monkeypatch, tmp_path
    ) if hasattr(make_admission_stack, "__wrapped__") else make_admission_stack(client, monkeypatch, tmp_path)

    tpex_id = "collector-tw-tpex-price-history"
    holidays_id = "collector-tw-trading-holidays"
    suspension_id = "collector-tw-trading-suspension"
    enabled = {tpex_id, holidays_id, suspension_id}

    # Build a TPEx session with 4 items including held symbol 10003 at the end, plus an older backfill bundle.
    entries = [e for e in json.loads(files["bundles/index.json"])["bundles"] if e["source_id"] != tpex_id]
    latest_files, latest_entry = recorded_run(tpex_id, count=4, fetched="2026-11-21T18:16:40Z", day="2026-11-20")
    backfill_files, backfill_entry = recorded_run(
        tpex_id, count=3, fetched="2026-11-11T12:35:01Z", day="2026-10-28"
    )
    files.update(latest_files)
    files.update(backfill_files)
    entries.extend([backfill_entry, latest_entry])
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    all_sources = set(wanted) | {e["source_id"] for e in entries}
    files["status.json"] = json.dumps(
        {
            "sources": {
                s: {
                    "status": "ok",
                    "offered": s in enabled,
                    "last_run_at": now_iso,
                    "cadence_seconds": 21600,
                }
                for s in all_sources
            }
        }
    ).encode("utf-8")

    # Reconcile desired state and verify all three connectors are configured and scheduled.
    tick(controller_worker.RECONCILE_ONLY_MODE)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "10003.TPEX")

    # 1. Genuinely pending fresh market session takes priority ahead of due holidays & suspension,
    # delivers held symbol 10003.TPEX into the latest market snapshot store, and writes a completed receipt.
    res_fresh = tick(controller_worker.COLLECTOR_STEADY_PULL_MODE)
    assert res_fresh["status"] == "ok"
    assert res_fresh["schedule_summary"]["exclusive_connector_count"] == controller_worker.STEADY_PULLS_PER_REQUEST == 1
    snap_1 = module.runtime.store.read_freshness_snapshot()
    receipt_1 = snap_1["receipts"][-1]
    assert receipt_1.connector_id == tpex_id
    assert receipt_1.status == "completed"
    assert receipt_1.normalized_count == 7
    module.runtime.latest_market_snapshot_store.reload()
    snap_held = module.runtime.latest_market_snapshot_store.get("10003.TPEX")
    assert snap_held is not None
    assert snap_held.points[-1].event_time[:10] == "2026-11-20"

    # 2. Now make TPEx history due again alongside still-due holidays and suspension, and inject a repeated
    # failure in TPEx history (corrupt manifest on a newly added TPEx entry).
    bad_files, bad_entry = recorded_run(
        tpex_id, count=2, fetched="2026-11-22T06:16:26Z", day="2026-11-20", correction=True
    )
    bad_base = f"bundles/{tpex_id}/{bad_entry['date']}/{bad_entry['run_id']}"
    bad_files[f"{bad_base}/manifest.json"] = b"{corrupt-json"
    files.update(bad_files)
    entries.append(bad_entry)
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    sched = module.runtime.schedule_config_store.get_schedule(tpex_id)
    assert sched is not None
    # Force TPEx to be due so all three (TPEx, holidays, suspension) are due at the same time.
    module.runtime.FRONTIER_BACKOFF_SECONDS = 0
    orig_freshness = module.runtime._connector_freshness_summary_from_snapshot

    def due_freshness(cid: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        summary = dict(orig_freshness(cid, *args, **kwargs))
        if cid == tpex_id:
            summary["is_due"] = True
        return summary

    monkeypatch.setattr(module.runtime, "_connector_freshness_summary_from_snapshot", due_freshness)

    # First attempt on due TPEx fails with ControllerTickError (1 pull slot claimed).
    with pytest.raises(ControllerTickError, match="failed connector"):
        tick(controller_worker.COLLECTOR_STEADY_PULL_MODE)

    # Subsequent steady ticks yield the single pull slot to due holidays and suspension even though TPEx remains due!
    ran_connectors: list[str] = []
    for _ in range(2):
        res_other = tick(controller_worker.COLLECTOR_STEADY_PULL_MODE)
        assert res_other["status"] == "ok"
        assert res_other["schedule_summary"]["exclusive_connector_count"] == 1
        latest_receipt = module.runtime.store.read_freshness_snapshot()["receipts"][-1]
        assert latest_receipt.status == "completed"
        assert latest_receipt.normalized_count > 0
        ran_connectors.append(latest_receipt.connector_id)
    assert set(ran_connectors) == {holidays_id, suspension_id}

    # Even if TPEx is still failing when retried next (while holidays & suspension are now fresh/not due),
    # the scheduler retries TPEx on the next steady tick.
    with pytest.raises(ControllerTickError, match="failed connector"):
        tick(controller_worker.COLLECTOR_STEADY_PULL_MODE)

    # Once the TPEx bundle is repaired, the next steady tick retries TPEx and completes with a valid receipt.
    repaired_files, repaired_entry = recorded_run(
        tpex_id, count=2, fetched="2026-11-22T06:16:26Z", day="2026-11-20", correction=True
    )
    files.update(repaired_files)
    entries[-1] = repaired_entry
    files["bundles/index.json"] = json.dumps({"bundles": entries}).encode("utf-8")
    res_retry = tick(controller_worker.COLLECTOR_STEADY_PULL_MODE)
    assert res_retry["status"] == "ok"
    assert res_retry["schedule_summary"]["exclusive_connector_count"] == 1
    retry_receipt = module.runtime.store.read_freshness_snapshot()["receipts"][-1]
    assert retry_receipt.connector_id == tpex_id
    assert retry_receipt.status == "completed"
    assert retry_receipt.normalized_count == 1


# ---------------------------------------------------------------------------
# SOURCE-INGEST-SCHEDULER-STARTUP-CONTROLLER-TIMEOUT-20261128
# ---------------------------------------------------------------------------


def test_startup_catchup_missed_ticks_paces_after_single_immediate_tick_and_stays_below_failure_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 4 & 5: startup_missed_ticks: 4 with a slow first answer runs at most one
    immediate catch-up tick and paces the rest at normal cadence; health never reaches
    CONTROLLER_FAILURE_LIMIT (3). Uses injected clock/fakes with no wall-clock threshold.
    """
    from datetime import timedelta
    from services.source_ingestion import controller_healthcheck

    clock = [datetime(2026, 11, 28, 2, 42, 51, tzinfo=timezone.utc)]

    def fake_utc_now() -> str:
        return clock[0].replace(microsecond=0).isoformat().replace("+00:00", "Z")

    monkeypatch.setattr("services.source_ingestion.controller_state.utc_now", fake_utc_now)
    monkeypatch.setattr("services.source_ingestion.controller_worker.utc_now", fake_utc_now)

    state_path = tmp_path / "controller_state.json"
    store = ControllerStateStore(state_path)
    prior_state = controller_worker._new_state()
    prior_state.started_at = "2026-11-28T02:30:00Z"
    prior_state.heartbeat_at = "2026-11-28T02:37:51Z"
    prior_state.last_tick_at = "2026-11-28T02:37:51Z"
    prior_state.last_success_at = "2026-11-28T02:37:51Z"
    store.save(prior_state)

    config = replace(_config(tmp_path), state_path=state_path, interval_seconds=60, timeout_seconds=30.0, max_ticks=4)
    writer = RecordingWriter([])

    tick_dispatch_offsets: list[int] = []
    sleep_durations: list[int] = []
    health_evaluations: list[tuple[bool, str, int]] = []
    start_dt = clock[0]

    def fake_sleep(seconds: float) -> None:
        sec = int(seconds)
        sleep_durations.append(sec)
        clock[0] = clock[0] + timedelta(seconds=sec)

    def fake_tick(*, config: ControllerConfig, state: ControllerState, store: ControllerStateStore, writer: Any) -> dict[str, Any]:
        tick_no = len(tick_dispatch_offsets) + 1
        tick_dispatch_offsets.append(int((clock[0] - start_dt).total_seconds()))
        state.record_tick_started()
        if tick_no == 1:
            # Slow first answer on cold startup (25s simulated elapsed time on injected clock)
            clock[0] = clock[0] + timedelta(seconds=25)
            state.record_failure(
                stage="controller",
                reason="TimeoutError: simulated slow first answer during startup catch-up",
                desired_state={"sha256": "a" * 64, "persona_count": 3},
            )
            store.save(state)
            reason = controller_healthcheck.evaluate(
                state_path,
                config.interval_seconds,
                config.interval_seconds * 3,
                now=clock[0],
            )
            health_evaluations.append((reason is None, reason or "healthy", state.consecutive_controller_failures))
            raise ControllerTickError("controller", "TimeoutError: simulated slow first answer")

        clock[0] = clock[0] + timedelta(seconds=2)
        state.record_success(
            desired_state={"sha256": "a" * 64, "persona_count": 3},
            reconcile={"summary": {"satisfied": 29}, "connector_ids": ["collector-tw-cmoney-forum"]},
            schedule={"mode": config.mode, "provider_egress_attempted": True, "summary": {"total_ran": 1, "total_failed": 0}},
            actual_readback={"connector_count": 29, "unresolved_dlq_count": 0, "frontier_backlog": {"queued": 0, "running": 0, "retry": 0}},
        )
        store.save(state)
        reason = controller_healthcheck.evaluate(
            state_path,
            config.interval_seconds,
            config.interval_seconds * 3,
            now=clock[0],
        )
        health_evaluations.append((reason is None, reason or "healthy", state.consecutive_controller_failures))
        # Even when continuation_pending is True during startup catch-up (ticks < startup_missed_ticks),
        # next_tick_sleep_seconds must pace at the full 60s cadence rather than 1s back-to-back.
        return {"status": "ok", "continuation_pending": True}

    rc = controller_worker.run_controller_loop(
        config=config,
        store=store,
        writer=writer,
        tick_fn=fake_tick,
        sleep_fn=fake_sleep,
    )
    assert rc == 0
    final_state = store.load()
    assert final_state is not None
    assert final_state.startup_missed_ticks == 4
    # At most one immediate catch-up tick (tick 1 at offset 0s); ticks 2..4 wait full 60s cadence each.
    assert sleep_durations == [60, 60, 60]
    assert tick_dispatch_offsets == [0, 85, 147, 209]
    assert all(ok for ok, _reason, _streak in health_evaluations)
    assert max(streak for _ok, _reason, streak in health_evaluations) == 1 < controller_healthcheck.CONTROLLER_FAILURE_LIMIT
    # Once startup catch-up ticks (1..3 for startup_missed_ticks=4) have completed, tick >= 4 can use continuation pause.
    assert (
        controller_worker.next_tick_sleep_seconds(
            tick=4,
            startup_missed_ticks=4,
            interval_seconds=60,
            continuation_pending=True,
            last_tick_failed=False,
        )
        == controller_worker.CONTINUATION_PAUSE_SECONDS
    )


def test_cold_start_controller_stage_requests_use_pre_readyz_warmed_state_without_full_rescan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2, 3 & 5:
    - /readyz reports 503 while controller_readback_ready is False, and 200 after warm-up completes.
    - When Postgres has tenanted + legacy source_id collisions (3 rows, 2 source_ids), the first
      controller/readback counts 2 and does not scan the source records again.
    - GET /api/source-ingest/registry (single connector filter) does not invalidate the full
      _latest_record_cache_key used by GET /api/source-ingest/controller/readback.
    - stored_instrument_authority reuses daily_bars + stat-validated cache without re-opening covered
      run files.
    """
    pytest.importorskip("pyarrow")
    from fastapi.testclient import TestClient
    from scripts import backfill_daily_bars as bf
    from services.knowledge.evidence import InMemoryEvidenceRepository
    from services.source_ingestion import runtime as rt_mod
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.main import create_app
    from services.source_ingestion.pg_store import PostgresSourceEvidenceRepository
    from services.source_ingestion.security_listing import ListingState

    data_dir = tmp_path / "source-ingest"
    market_root = data_dir / "market_data_store"
    norm_day = market_root / "normalized" / "tw_price_daily" / "date=2026-11-20"
    norm_day.mkdir(parents=True, exist_ok=True)
    row_line = json.dumps(
        {
            "source_id": "2330-2026-11-20",
            "metadata": {
                "symbol_canonical": "2330.TWSE",
                "normalized_row": {
                    "symbol": "2330",
                    "symbol_canonical": "2330.TWSE",
                    "date": "2026-11-20",
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1000,
                    "market": "TWSE",
                },
            },
        }
    )
    run_file = norm_day / "ingest-0001.jsonl"
    run_file.write_text(row_line + "\n", encoding="utf-8")
    listing = ListingState(last_success_date="2026-11-27")
    listing.allowlist["2330"] = {
        "venue": "TWSE",
        "category": "x",
        "cfi": "ESVUFR",
        "is_warrant": False,
        "first_seen": "2024-01-01",
        "last_seen": "2026-11-27",
    }
    bf.backfill(market_root, listing, today="2026-11-27", apply=True)
    (market_root / "daily_bars" / "_manifest" / "date=2026-11-20.json").touch()

    pg_rows = [
        (
            1,
            {
                "source_id": "tw-official:2330:001",
                "connector_id": "tw-twse-tpex-official-market",
                "source_type": "market",
                "title": "2330",
                "content_ref": "https://example.test/1",
                "status": "normalized",
                "trace_id": "t-1",
                "created_at": "2026-11-27T06:30:00Z",
                "metadata": {"tenant_id": "default", "dataset": "tw_price_daily", "symbol": "2330.TWSE"},
            },
        ),
        (
            2,
            {
                "source_id": "tw-official:2330:001",
                "connector_id": "tw-twse-tpex-official-market",
                "source_type": "market",
                "title": "2330 legacy",
                "content_ref": "https://example.test/1",
                "status": "normalized",
                "trace_id": "t-0",
                "created_at": "2026-11-26T06:30:00Z",
                "metadata": {"tenant_id": None, "dataset": "tw_price_daily", "symbol": "2330.TWSE"},
            },
        ),
        (
            3,
            {
                "source_id": "collector:collector-tw-cmoney-forum:post-1:abc",
                "connector_id": "collector-tw-cmoney-forum",
                "source_type": "social",
                "title": "CMoney post",
                "content_ref": "https://example.test/2",
                "status": "normalized",
                "trace_id": "t-2",
                "created_at": "2026-11-27T07:00:00Z",
                "metadata": {"tenant_id": "default", "dataset": "collector_bundle_items", "symbol": "2330.TWSE"},
            },
        ),
    ]

    class FakeCollidingPgRepo(PostgresSourceEvidenceRepository):
        def __init__(self) -> None:
            self.table = '"source_ingest"."source_evidence"'
            self.schema = "source_ingest"
            self.startup_replay = True
            self.scan_calls = 0
            InMemoryEvidenceRepository.__init__(self)
            for _aid, payload in pg_rows:
                InMemoryEvidenceRepository.add_source_record(self, SourceRecord.from_dict(payload))

        def _query_rows(self, sql: str, params: tuple) -> list:
            # The last appended row stands for a source_id shared between tenants.
            latest = {payload["source_id"]: (str(aid), payload) for aid, payload in pg_rows}
            if "SUM(xmin" in sql:
                return [(len(pg_rows), 6, 6)]
            if sql.endswith("IS NULL"):
                return []
            if sql.startswith("SELECT COUNT(*) FROM (SELECT"):
                return [(len(latest),)]
            if sql.startswith("WITH RECURSIVE"):
                self.scan_calls += 1
                return [
                    (record_id, source_id, payload["connector_id"], payload["created_at"], payload["metadata"])
                    for source_id, (record_id, payload) in sorted(latest.items())
                ]
            return [(record_id, payload) for record_id, payload in latest.values() if record_id in params[0]]

    fake_repo = FakeCollidingPgRepo()
    assert len(fake_repo._source_records) == 2
    assert len(fake_repo._source_records_by_tenant) == 3

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(market_root))
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    monkeypatch.setattr(rt_mod, "build_source_evidence_repository", lambda _path: fake_repo)

    runtime = rt_mod.SourceIngestionRuntime(data_dir=data_dir)
    runtime.snapshot_universe.stop_background_sweeps()
    assert runtime.controller_readback_ready is True
    assert runtime.controller_warm_start_count == 1
    assert fake_repo.scan_calls == 1

    client = TestClient(create_app(runtime))
    assert client.get("/readyz").status_code == 200
    runtime.controller_readback_ready = False
    not_ready = client.get("/readyz")
    assert not_ready.status_code == 503
    assert not_ready.json()["dependencies"]["source_freshness"]["reason"] == "controller_readback_warming"
    runtime.controller_readback_ready = True

    rb1 = runtime._controller_readback_payload()
    assert rb1["source_record_count"] == 2
    assert fake_repo.scan_calls == 1  # unchanged table: the warmed winners answer
    cache_key_after_rb1 = runtime._latest_record_cache_key

    entries = runtime._source_connector_entries()
    runtime._source_policy_registry_payload(entries)
    assert runtime._latest_record_cache_key == cache_key_after_rb1

    # Verify stored_instrument_authority uses daily_bars + root cache without opening covered run_file
    monkeypatch.setattr(
        rt_mod,
        "_scan_run_file_symbols",
        lambda _p: (_ for _ in ()).throw(AssertionError("covered run file should not be scanned")),
    )
    auth = cb.stored_instrument_authority(market_root, market_root)
    assert auth == {"2330": ("2330.TWSE",)}


def test_warm_controller_readback_failure_preserves_not_ready_until_retry_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3 fault-injection regression:
    - An error during _warm_controller_readback in __init__ leaves controller_readback_ready=False
      and GET /readyz at 503 instead of masking the failed warm-up as ready.
    - A subsequent retry after the transient fault clears populates latest-record and DLQ caches
      and transitions GET /readyz to 200.
    """
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from services.source_ingestion import runtime as rt_mod
    from services.source_ingestion.main import create_app

    data_dir = tmp_path / "failed-warm"
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    with patch.object(
        rt_mod.SourceIngestionRuntime,
        "_grouped_freshness_snapshot",
        side_effect=OSError("transient read error"),
    ):
        instance = rt_mod.SourceIngestionRuntime(data_dir=data_dir)
    instance.snapshot_universe.stop_background_sweeps()

    assert instance.controller_readback_ready is False
    assert instance.controller_warm_start_count == 1
    assert instance._latest_record_cache_key is None
    assert instance._cached_dlq_summary_key is None
    assert instance.controller_readback_warm_error == "OSError: transient read error"

    client = TestClient(create_app(instance))
    not_ready = client.get("/readyz")
    assert not_ready.status_code == 503
    freshness_dep = not_ready.json()["dependencies"]["source_freshness"]
    assert freshness_dep["controller_readback_ready"] is False
    assert freshness_dep["reason"] == "controller_readback_warming"
    assert freshness_dep["warm_error"] == "OSError: transient read error"

    assert instance._warm_controller_readback() is True
    assert instance.controller_readback_ready is True
    assert instance.controller_warm_start_count == 2
    assert instance.controller_readback_warm_error is None
    assert instance._latest_record_cache_key is not None
    assert instance._cached_dlq_summary_key is not None

    ready = client.get("/readyz")
    assert ready.status_code == 200


def test_stored_instrument_authority_detects_existing_run_file_append_without_directory_mtime_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3 coverage revision regression:
    Appending to an existing covered normalized run file via market_data_storage._append_jsonl
    leaves the parent date directory mtime unchanged, but changes the covered input file revision
    (st_size / st_mtime_ns) and must invalidate manifest coverage so the newly appended symbol is
    returned.
    """
    import os
    from unittest.mock import patch
    from services.source_ingestion import runtime as rt_mod
    from services.source_ingestion.connectors import collector_bundle as cb
    from services.source_ingestion.market_data_storage import _append_jsonl

    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    market = tmp_path / "market"
    day = market / "normalized" / "tw_price_daily" / "date=2026-11-20"
    day.mkdir(parents=True)
    run = day / "ingest-1.jsonl"
    _append_jsonl(run, [{"metadata": {"symbol_canonical": "2330.TWSE"}}])

    manifests = market / "daily_bars" / "_manifest"
    manifests.mkdir(parents=True)
    manifest = manifests / "date=2026-11-20.json"
    manifest.write_text("{}", encoding="utf-8")
    stamp = max(day.stat().st_mtime_ns, run.stat().st_mtime_ns, manifest.stat().st_mtime_ns) + 1_000_000
    os.utime(manifest, ns=(stamp, stamp))

    with patch.object(cb, "_daily_bars_symbols", return_value=["2330.TWSE"]):
        before = rt_mod._cached_stored_instrument_authority(market)
        directory_stamp = day.stat().st_mtime_ns
        _append_jsonl(run, [{"metadata": {"symbol_canonical": "2317.TWSE"}}])
        after = rt_mod._cached_stored_instrument_authority(market)

    scanned = dict(rt_mod._scan_run_file_symbols(run))
    assert day.stat().st_mtime_ns == directory_stamp
    assert before == {"2330": ("2330.TWSE",)}
    assert "2317" in scanned and "2330" in scanned
    assert after == {"2317": ("2317.TWSE",), "2330": ("2330.TWSE",)}


def test_latest_source_record_observes_non_tail_replacement_with_unchanged_length_and_new_completed_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3 non-tail SourceRecord replacement regression:
    Replacing an existing non-tail SourceRecord via add_source_record leaves repository length
    and tail record identity unchanged; _latest_source_record_by_connector() must observe the replacement
    immediately and when
    the latest completed run advances to run-2.
    """
    from unittest.mock import patch
    from services.knowledge.evidence import InMemoryEvidenceRepository
    from services.source_ingestion import runtime as rt_mod
    from services.source_ingestion.connectors.base import SourceRecord

    data_dir = tmp_path / "non-tail-update"
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    repo = InMemoryEvidenceRepository()
    original = SourceRecord.from_dict(
        {
            "source_id": "first",
            "connector_id": "collector-tw-cmoney-forum",
            "source_type": "social",
            "title": "old",
            "content_ref": "https://example.test/first",
            "status": "normalized",
            "trace_id": "t1",
            "created_at": "2026-11-27T07:00:00Z",
            "metadata": {"source_ingest_run_id": "run-1"},
        }
    )
    tail = replace(original, source_id="tail", connector_id="other")
    repo.add_source_record(original)
    repo.add_source_record(tail)

    monkeypatch.setattr(rt_mod, "build_source_evidence_repository", lambda _path: repo)
    runtime = rt_mod.SourceIngestionRuntime(data_dir=data_dir)
    runtime.snapshot_universe.stop_background_sweeps()

    latest_run = {"collector-tw-cmoney-forum": "run-1"}
    monkeypatch.setattr(
        runtime,
        "_grouped_freshness_snapshot",
        lambda: {"latest_completed_run_id_by_connector": latest_run},
    )
    with patch.object(rt_mod, "_active_contract_symbols", return_value=set()):
        first_read = runtime._latest_source_record_by_connector()
        assert first_read["collector-tw-cmoney-forum"] is original
        assert first_read["other"] is tail

        # Non-tail replacement within the same run (unchanged length and tail identity)
        same_run_updated = replace(original, title="updated-in-run-1")
        repo.add_source_record(same_run_updated)
        assert len(repo._source_records) == 2
        assert next(reversed(repo._source_records.values())) is tail
        same_run_read = runtime._latest_source_record_by_connector()
        assert same_run_read["collector-tw-cmoney-forum"] is same_run_updated

        # Non-tail replacement with new completed run-2 (unchanged length and tail identity)
        updated = replace(original, title="updated", metadata={"source_ingest_run_id": "run-2"})
        repo.add_source_record(updated)
        latest_run["collector-tw-cmoney-forum"] = "run-2"
        second_read = runtime._latest_source_record_by_connector()
        assert second_read["collector-tw-cmoney-forum"] is updated
        assert second_read["collector-tw-cmoney-forum"].title == "updated"
        assert second_read["collector-tw-cmoney-forum"].metadata.get("source_ingest_run_id") == "run-2"






def test_recollection_backlog_yields_to_due_holidays_and_suspension_then_newest_price():
    from services.source_ingestion.controller_worker import limit_collector_pull_batch
    price = 'collector-tw-tpex-price-history'
    holiday = 'collector-tw-trading-holidays'
    suspension = 'collector-tw-trading-suspension'
    backlog = _rc2_collector_item(price, is_due=True, continuation_pending=True,
                                  newest_session_pending=False, last_success_at='2026-11-29T10:00:00Z')
    h = _rc2_collector_item(holiday, last_success_at='2026-11-28T00:00:00Z')
    s = _rc2_collector_item(suspension, last_success_at='2026-11-28T00:01:00Z')
    actual = {'connectors': [backlog, h, s]}
    selected = [price, holiday, suspension]
    assert limit_collector_pull_batch(actual, selected, limit=1) == [holiday]
    h['freshness']['last_success_at'] = '2026-11-29T10:01:00Z'
    assert limit_collector_pull_batch(actual, selected, limit=1) == [suspension]
    backlog['fetch_state']['collector_outcome']['observed']['newest_session_pending'] = True
    assert limit_collector_pull_batch(actual, selected, limit=1) == [price]


def test_regular_due_price_keeps_priority_after_previous_session_completed():
    from services.source_ingestion.controller_worker import limit_collector_pull_batch
    price = 'collector-tw-tpex-price-history'
    holiday = 'collector-tw-trading-holidays'
    p = _rc2_collector_item(price, is_due=True, continuation_pending=False,
                           newest_session_pending=False, last_success_at='2026-11-29T10:00:00Z')
    h = _rc2_collector_item(holiday, last_success_at='2026-11-28T00:00:00Z')
    assert limit_collector_pull_batch({'connectors': [p, h]}, [price, holiday], limit=1) == [price]


def test_active_universe_schedule_binds_pending_cash_symbols_through_runtime_and_reconciles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TW-OFFICIAL-PENDING-CASH-REQUEST-BINDING-20261204: active-universe/schedule -> run-scheduled -> reconcile."""
    from dataclasses import replace as dc_replace
    from fastapi.testclient import TestClient
    from services.source_ingestion import runtime as rt_mod
    from services.source_ingestion.active_universe import DEFAULT_SOURCE_UPDATE_RULES
    from services.source_ingestion.main import create_app
    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
    from services.source_ingestion.tests.test_taiwan_official_connectors import _two_venue_cash_request
    from services.source_ingestion.tests.test_tw_close_reconcile import (
        DAILY_QUOTES_URL,
        MI_INDEX_URL,
        _collector_records,
        _row,
    )

    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "2330.TWSE,2317.TWSE,0050.TWSE")
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)
    token = "test-controller-token-pending-cash-0123456789"
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("live provider fetch must not be called in offline binding test")

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_payload", forbidden_fetch)
    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_records", forbidden_fetch)

    data_dir = tmp_path / "runtime-cash-binding"
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    runtime = rt_mod.SourceIngestionRuntime(data_dir=data_dir)
    runtime.snapshot_universe.stop_background_sweeps()
    client = TestClient(create_app(runtime))
    headers = {"Authorization": f"Bearer {token}"}

    # Configure official market connector with supplied offline two-venue cash payloads (>100 TPEx rows).
    desired = ("4563.TPEX", "6488.TPEX", "8069.TPEX")
    active_paper = ("2330.TWSE", "2317.TWSE", "0050.TWSE")
    cash_req = _two_venue_cash_request(
        ("TWSE", "TPEx"),
        tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"),
        max_records=100,
    )
    from services.source_ingestion.api_models import ConfigureConnectorRequest

    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=100)
    conn_dict = adapter.connector().to_dict()
    conn_dict.pop("schema_version", None)
    fetch_cfg = {
        "mode": "provider_owned_adapter",
        "adapter": "TaiwanOfficialMarketDatasetAdapter",
        "adapter_config": {"max_records": 100},
        "request": cash_req,
        "max_records": 100,
    }
    runtime._configure_connector(ConfigureConnectorRequest(connector=conn_dict, fetch=fetch_cfg))
    runtime.schedule_config_store.upsert_schedule(
        "tw-twse-tpex-official-market",
        interval_seconds=86400,
        enabled=True,
    )

    # Seed provisional collector closes for both active Paper and monitored TPEx symbols.
    for sym in (*active_paper, *desired):
        venue = sym.rsplit(".", 1)[1]
        provisional = _collector_records(
            tmp_path,
            [
                {
                    **_row("2026-06-23", 999.0, url=MI_INDEX_URL if venue == "TWSE" else DAILY_QUOTES_URL),
                    "symbol": sym.rsplit(".", 1)[0],
                    "exchange": venue,
                }
            ],
            source_id=f"collector-tw-{'twse' if venue == 'TWSE' else 'tpex'}-price-history",
        )
        runtime.latest_market_snapshot_store.append_normalized_records(
            provisional, ingest_run_id=f"collector-{sym}", observed_at="2026-06-23T07:00:00Z"
        )

    # Enqueue exact same-session pending monitored TPEx symbols through existing active-universe/schedule.
    rule = next(
        r
        for r in DEFAULT_SOURCE_UPDATE_RULES
        if r.connector_id == "tw-twse-tpex-official-market" and r.dataset == "tw_price_daily"
    )
    rule = dc_replace(rule, max_symbols_per_run=100)
    enq_resp = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={
            "members": [
                {
                    "symbol": sym,
                    "tier": "core_universe",
                    "market": "TW",
                    "reason": "collector_close_pending_official",
                    "metadata": {"mode": "paper", "status": "active"},
                }
                for sym in desired
            ],
            "rules": [rule.to_dict()],
            "run_date": "2026-06-23",
            "default_max_symbols_per_job": 100,
            "enqueue": True,
        },
        headers=headers,
    )
    assert enq_resp.status_code == 200, enq_resp.text
    enq_body = enq_resp.json()
    assert len(enq_body["enqueued"]) == 1
    assert enq_body["enqueued"][0]["job_parameters"]["symbols"] == list(desired)

    # Run one scheduled bounded tick exclusively for tw-twse-tpex-official-market.
    run_resp = client.post(
        "/api/source-ingest/run-scheduled",
        json={
            "max_concurrency": 1,
            "force_connector_ids": ["tw-twse-tpex-official-market"],
            "exclusive_connector_ids": ["tw-twse-tpex-official-market"],
        },
        headers=headers,
    )
    assert run_resp.status_code == 200, run_resp.text
    run_body = run_resp.json()
    assert len(run_body["ran"]) == 1
    assert run_body["failed"] == []
    readback_resp = client.get(
        "/api/source-ingest/controller/readback?connector_id=tw-twse-tpex-official-market&dataset=tw_price_daily"
    )
    assert readback_resp.status_code == 200, readback_resp.text
    readback_body = readback_resp.json()
    assert readback_body["frontier_backlog"] == 0
    conn_rb = next(c for c in readback_body["connectors"] if c["connector_id"] == "tw-twse-tpex-official-market")
    assert conn_rb["latest_source_record"]["metadata"]["venue"] == "TWSE"
    assert conn_rb["latest_source_record"]["metadata"].get("calendar_evidence")

    # Verify all 3 monitored TPEx symbols reconciled (official wins) and active Paper history preserved.
    for sym in desired:
        snap = runtime.latest_market_snapshot_store.get(sym)
        assert snap is not None
        assert snap.closes[-1] == 118.5
        assert not snap.lineage.get("collector_close")
        comp = snap.to_public_dict()["close_reconciliation"]
        assert comp["compared"] == 1 and comp["agreed"] == 0 and comp["mismatched"] == 1
        assert comp["mismatches"][0]["kept"] == "official"
        assert comp["mismatches"][0]["reason_code"] == "collector_close_mismatch"
    for sym in active_paper:
        snap = runtime.latest_market_snapshot_store.get(sym)
        assert snap is not None
        assert snap.closes[-1] == 11.23
        assert len(snap.closes) == 32
        assert not snap.lineage.get("collector_close")


def test_official_cover_friday_accepted_monday_morning():
    # TW-OFFICIAL-READBACK-PUBLISHED-SESSION-COVER-20261207: Friday close is still the latest session.
    from services.source_ingestion.tests import test_tw_close_reconcile as tcr

    actual, tcw = tcr._official_stale_with_covers()
    cs = actual["controller_state"]
    actual["captured_at"] = "2026-11-30T00:30:00Z"
    controller_worker._validate_terminal_readback(
        reconcile=tcw._collector_reconcile(tcr.TWSE, tcr.TPEX, tcr.OFFICIAL), schedule=tcw._schedule(), actual=actual,
        expected_controller_id=cs["controller_id"], expected_sequence_no=cs["sequence_no"],
        expected_deployment=cs["deployment"], collector_connector_ids=(tcr.TWSE, tcr.TPEX),
        now=datetime(2026, 11, 30, 0, 30, tzinfo=timezone.utc))


def _finmind_monthly_readback(available_time: str, now: datetime) -> dict[str, Any]:
    actual = _actual_readback()
    actual["captured_at"] = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    item = actual["connectors"][0]
    cid = "tw-finmind-monthly-revenue"
    item["connector_id"] = cid
    item["connector"]["connector_id"] = cid
    item["schedule"]["connector_id"] = cid
    item["desired_state"]["dataset"] = "tw_monthly_revenue"
    item["source_health"]["source_id"] = cid
    rec = item["latest_source_record"]
    rec["connector_id"] = cid
    rec["provenance"]["available_time"] = available_time
    rec["provenance"]["dataset"] = "tw_monthly_revenue"
    return actual


@pytest.mark.parametrize(
    ("available_time", "stale"),
    [
        ("2026-12-10T10:00:00Z", False),  # early-published Nov revenue (newest closed month)
        ("2026-11-10T10:00:00Z", False),  # required Oct revenue
        ("2027-01-10T10:00:00Z", True),  # Dec revenue: month not closed yet
        ("2026-12-09T10:00:00Z", True),  # non-statutory future stamp
        ("2026-10-10T10:00:00Z", True),  # required period missing
    ],
)
def test_terminal_readback_finmind_monthly_revenue_publication_window(available_time: str, stale: bool) -> None:
    now = datetime(2026, 12, 7, 10, 50, tzinfo=timezone.utc)
    actual = _finmind_monthly_readback(available_time, now)
    reconcile = _reconcile()
    action = reconcile["results"][0]["actions"][0]
    action.update(connector_id="tw-finmind-monthly-revenue", dataset="tw_monthly_revenue")
    kwargs = dict(reconcile=reconcile, schedule=_schedule(), actual=actual, now=now)
    try:
        _validate_terminal_readback(**kwargs)
        tokens = ""
    except ControllerTickError as exc:
        tokens = str(exc)
    assert ("tw-finmind-monthly-revenue:source_data_stale" in tokens) is stale
    if not stale:
        assert tokens == ""  # fully accepted, not vacuously passing on another refusal


@pytest.mark.parametrize(
    "now,expected",
    [
        ("2027-01-01T02:00:00Z", "2026-12-31"),  # 01-01 closed
        ("2027-01-04T02:00:00Z", "2026-12-31"),  # Monday 10:00 Taipei, before close/publication
        ("2027-01-04T05:30:00Z", "2027-01-04"),  # official cash 13:30 close (SSF publishes 06:50 T+1)
        ("2027-02-10T02:00:00Z", "2027-02-01"),  # 02-02..02-10 closed
        ("2027-02-11T02:00:00Z", "2027-02-01"),
        ("2027-02-11T05:30:00Z", "2027-02-11"),
    ],
)
def test_latest_eligible_session_2027_governed_closures(now: str, expected: str) -> None:
    from services.source_ingestion.controller_worker import _latest_eligible_session

    parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
    assert _latest_eligible_session("tw-twse-tpex-official-market", parsed).isoformat() == expected
    if now.endswith("05:30:00Z"):
        # TAIFEX SSF publishes at 06:50 Taipei T+1, never at the 13:30 close.
        assert _latest_eligible_session("tw-taifex-futures-options-chip", parsed).isoformat() != expected
        published = parsed + timedelta(hours=17, minutes=20)
        assert _latest_eligible_session("tw-taifex-futures-options-chip", published).isoformat() == expected
    else:
        assert _latest_eligible_session("tw-taifex-futures-options-chip", parsed).isoformat() == expected


# --- SOURCE-INGEST-STEADY-PULL-VENUE-ALTERNATION-20261211 ---


@pytest.mark.parametrize(
    ("tpex_last_success_at", "tpex_already_continuing", "expected_twse_first_tick"),
    [
        ("2026-12-11T06:38:00Z", True, 2),
        ("2026-12-11T06:40:00Z", True, 1),
        ("2026-12-11T06:38:00Z", False, 2),
    ],
)
def test_steady_pull_alternates_twse_and_tpex_20261211_restart_shape(
    tpex_last_success_at: str,
    tpex_already_continuing: bool,
    expected_twse_first_tick: int,
) -> None:
    """Replay 2026-12-11 post-restart shape: TPEx continuing for 54 pulls and TWSE due."""
    tpex_id = "collector-tw-tpex-price-history"
    twse_id = "collector-tw-twse-price-history"
    holidays_id = "collector-tw-trading-holidays"
    suspension_id = "collector-tw-trading-suspension"

    remaining = {tpex_id: 54, twse_id: 6}
    connectors = {
        tpex_id: _rc2_collector_item(
            tpex_id,
            is_due=not tpex_already_continuing,
            last_success_at=tpex_last_success_at,
            continuation_pending=tpex_already_continuing,
            newest_session_pending=True if tpex_already_continuing else False,
        ),
        twse_id: _rc2_collector_item(
            twse_id,
            is_due=True,
            last_success_at="2026-12-11T06:39:32Z",
            continuation_pending=False,
            newest_session_pending=False,
        ),
        holidays_id: _rc2_collector_item(
            holidays_id,
            is_due=True,
            last_success_at="2026-12-10T12:00:00Z",
        ),
        suspension_id: _rc2_collector_item(
            suspension_id,
            is_due=True,
            last_success_at="2026-12-10T12:05:00Z",
        ),
    }
    reconcile = _collector_reconcile(tpex_id, twse_id, holidays_id, suspension_id)
    now = datetime(2026, 12, 11, 7, 2, 59, tzinfo=timezone.utc)
    order: list[str] = []

    for _ in range(62):
        actual = _collector_actual(connector_id=tpex_id, definition_id=tpex_id)
        actual["connectors"] = [connectors[cid] for cid in (tpex_id, twse_id, holidays_id, suspension_id)]
        selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
        batch = controller_worker.limit_collector_pull_batch(
            actual, selected, limit=controller_worker.STEADY_PULLS_PER_REQUEST
        )
        assert len(batch) == 1
        picked = batch[0]
        order.append(picked)

        now += timedelta(seconds=25)
        now_iso = now.isoformat().replace("+00:00", "Z")
        item = connectors[picked]
        item["freshness"]["last_success_at"] = now_iso
        item["freshness"]["is_due"] = False
        item["source_health"]["last_success_at"] = now_iso
        if picked in remaining:
            remaining[picked] -= 1
            still_pending = remaining[picked] > 0
            obs = item["fetch_state"]["collector_outcome"]["observed"]
            obs["continuation_pending"] = still_pending
            obs["newest_session_pending"] = still_pending

    twse_ticks = [idx + 1 for idx, cid in enumerate(order) if cid == twse_id]
    assert twse_ticks[0] == expected_twse_first_tick
    assert twse_ticks[0] <= 2

    # While both venues are draining their newest session, ticks strictly alternate.
    overlap_end = twse_ticks[-1]
    overlap = order[:overlap_end]
    assert set(overlap) == {tpex_id, twse_id}
    assert all(overlap[i] != overlap[i - 1] for i in range(1, len(overlap)))

    # After TWSE finishes, TPEx finishes its remaining pulls ahead of non-price connectors.
    assert order[overlap_end:60] == [tpex_id] * (60 - overlap_end)
    assert order[60:] == [holidays_id, suspension_id]


def test_steady_pull_due_venue_preempts_continuing_venue_on_next_tick() -> None:
    """A due venue whose newest session has not started runs no later than the next tick."""
    tpex_id = "collector-tw-tpex-price-history"
    twse_id = "collector-tw-twse-price-history"
    holidays_id = "collector-tw-trading-holidays"

    tpex = _rc2_collector_item(
        tpex_id,
        is_due=False,
        last_success_at="2026-12-11T07:10:00Z",
        continuation_pending=True,
        newest_session_pending=True,
    )
    twse = _rc2_collector_item(
        twse_id,
        is_due=True,
        last_success_at="2026-12-11T06:59:32Z",
        continuation_pending=False,
        newest_session_pending=False,
    )
    holidays = _rc2_collector_item(
        holidays_id,
        is_due=True,
        last_success_at="2026-12-10T06:00:00Z",
    )
    actual = _collector_actual(connector_id=tpex_id, definition_id=tpex_id)
    actual["connectors"] = [tpex, twse, holidays]
    reconcile = _collector_reconcile(tpex_id, twse_id, holidays_id)

    # Tick 1: TWSE became due while TPEx was continuing; TWSE runs immediately.
    selected_1 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected_1, limit=1) == [twse_id]

    # Tick 2: TWSE starts continuing; TPEx now has the older last_attempt and takes the next tick.
    twse["freshness"]["is_due"] = False
    twse["freshness"]["last_success_at"] = "2026-12-11T07:10:25Z"
    twse["fetch_state"]["collector_outcome"]["observed"].update(
        {"continuation_pending": True, "newest_session_pending": True}
    )
    selected_2 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected_2, limit=1) == [tpex_id]

    # Tick 3: TPEx advances; TWSE takes the next tick.
    tpex["freshness"]["last_success_at"] = "2026-12-11T07:10:50Z"
    selected_3 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected_3, limit=1) == [twse_id]

    # If TWSE finishes (no_new_data / complete), single continuing TPEx still runs ahead of due holidays.
    twse["freshness"]["last_success_at"] = "2026-12-11T07:11:15Z"
    twse["fetch_state"]["collector_outcome"]["observed"].update(
        {"continuation_pending": False, "newest_session_pending": False}
    )
    selected_4 = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert selected_4 == [tpex_id, holidays_id]
    assert controller_worker.limit_collector_pull_batch(actual, selected_4, limit=1) == [tpex_id]


def test_steady_pull_single_continuing_venue_failure_rotation_and_history_backlog_unchanged() -> None:
    """Acceptance 3: single continuing venue, failing rotation, and history backlog stay unchanged."""
    tpex_id = "collector-tw-tpex-price-history"
    twse_id = "collector-tw-twse-price-history"
    holidays_id = "collector-tw-trading-holidays"
    suspension_id = "collector-tw-trading-suspension"
    reconcile = _collector_reconcile(tpex_id, twse_id, holidays_id, suspension_id)

    # 1. Single continuing newest-session venue still runs ahead of due non-price connectors.
    tpex_only = _rc2_collector_item(
        tpex_id,
        is_due=False,
        last_success_at="2026-12-11T07:15:00Z",
        continuation_pending=True,
        newest_session_pending=True,
    )
    twse_idle = _rc2_collector_item(
        twse_id,
        is_due=False,
        last_success_at="2026-12-11T07:14:00Z",
        continuation_pending=False,
        newest_session_pending=False,
    )
    holidays = _rc2_collector_item(holidays_id, is_due=True, last_success_at="2026-12-10T12:00:00Z")
    suspension = _rc2_collector_item(suspension_id, is_due=True, last_success_at="2026-12-10T12:05:00Z")
    actual = _collector_actual(connector_id=tpex_id, definition_id=tpex_id)
    actual["connectors"] = [tpex_only, twse_idle, holidays, suspension]
    selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=1) == [tpex_id]

    # 2. A venue draining history backlog (newest_session_pending=False) does not displace a continuing newest close.
    twse_history = _rc2_collector_item(
        twse_id,
        is_due=True,
        last_success_at="2026-12-11T06:00:00Z",
        continuation_pending=True,
        newest_session_pending=False,
    )
    actual["connectors"] = [tpex_only, twse_history, holidays, suspension]
    selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=1) == [tpex_id]

    # 3. A failing price venue does not enter newest_pending and rotates behind older due non-price connectors.
    twse_failing = _rc2_collector_item(
        twse_id,
        is_due=True,
        last_success_at="2026-12-11T06:39:32Z",
        last_failure_at="2026-12-11T07:16:00Z",
        last_error="collector fetch timed out",
        consecutive_failures=1,
        run_status="failed",
        continuation_pending=True,
        newest_session_pending=True,
    )
    actual["connectors"] = [tpex_only, twse_failing, holidays, suspension]
    selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=1) == [tpex_id]

    # Once TPEx finishes, failing TWSE yields to older due holidays and suspension.
    tpex_done = _rc2_collector_item(
        tpex_id,
        is_due=False,
        last_success_at="2026-12-11T07:17:00Z",
        continuation_pending=False,
        newest_session_pending=False,
    )
    actual["connectors"] = [tpex_done, twse_failing, holidays, suspension]
    selected = controller_worker.select_collector_pull_connectors(actual, reconcile)
    assert controller_worker.limit_collector_pull_batch(actual, selected, limit=1) == [holidays_id]


@pytest.fixture
def agora_desired(tmp_path, monkeypatch):
    path = tmp_path / "deployment.json"
    data = json.loads(controller_worker.DEFAULT_DESIRED_STATE_PATH.read_text())
    monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_PATH", str(path))
    monkeypatch.delenv("SOURCE_INGEST_DESIRED_STATE_URL", raising=False)
    return path, data["platform_sources"][0]


def test_agora_default_snapshot_reconciles_in_independent_api_process(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    monkeypatch.delenv("SOURCE_INGEST_DESIRED_STATE_PATH", raising=False)
    monkeypatch.delenv("SOURCE_INGEST_DESIRED_STATE_URL", raising=False)
    personas, meta = controller_worker.load_desired_state()
    deployment = json.loads(controller_worker.DEFAULT_DESIRED_STATE_PATH.read_text())
    assert list(personas) == deployment["personas"] + deployment["platform_sources"]
    assert meta["requirement_count"] == sum(len(p["required_data_sources"]) for p in personas)
    assert meta["sha256"] == controller_worker._digest(list(personas))
    assert meta["sha256"] != controller_worker._digest(deployment["personas"])

    # Importing the loader here can register providers in this process only.
    # Exercise the API's actual cold-start import order without that side effect.
    script = """
import json, sys
from services.source_ingestion.main import runtime
from services.source_ingestion.api_models import PersonaSourceProvisioningRequest
request = PersonaSourceProvisioningRequest(**json.load(sys.stdin))
response = runtime.reconcile_persona_source_provisioning(request, authorization="Bearer " + runtime.controller_token)
assert response["summary"]["unsupported"] == response["summary"]["conflicts"] == 0, response["summary"]
schedule = runtime.schedule_config_store.get_schedule("agora-platform-source")
assert schedule.enabled and schedule.interval_seconds == 3600
assert response["accepted_requirement_snapshot"]["desired_state_sha256"] == request.desired_state_sha256
"""
    subprocess.run(
        [sys.executable, "-c", script], check=True, timeout=30, text=True,
        env={**os.environ, "SOURCE_INGEST_DATA_DIR": str(tmp_path), "PANTHEON_COLLECTOR_HOST": "",
             "SOURCE_INGEST_EVIDENCE_BACKEND": "jsonl", "SOURCE_MANAGEMENT_STORE_BACKEND": "jsonl"},
        input=json.dumps({"personas": personas, "authoritative_snapshot": True, "dry_run": False,
                          "desired_state_sha256": meta["sha256"]}),
    )


def test_agora_owner_only_merge_and_removal_keep_platform_separate(agora_desired, monkeypatch):
    path, platform = agora_desired
    owner = {"items": [{"persona_id": "p", "required_data_sources": [_simulation_requirement()]}]}
    monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", "http://persona/api/personas")
    monkeypatch.setattr(controller_worker, "_request_json", lambda *a, **kw: owner)
    path.write_text('{"personas":[]}')
    public, _ = controller_worker.load_desired_state()
    assert public == ({"persona_id": controller_worker.DEPLOYMENT_REQUIREMENT_HOLDER_ID,
                       "required_data_sources": [_simulation_requirement()]},)
    path.write_text(json.dumps({"platform_sources": [platform]}))
    merged, meta = controller_worker.load_desired_state()
    assert merged == (*public, platform)
    assert meta["requirement_count"] == meta["persona_count"] == 2
    owner["items"][0]["status"] = "retired"
    remaining, updated = controller_worker.load_desired_state()
    assert remaining == (platform,)
    assert updated["sha256"] != meta["sha256"]


@pytest.mark.parametrize("invalid", ["list", "item", "unknown", "holder", "cadence", "gates", "tenant", "enabled", "conflict"])
def test_agora_rejects_invalid_platform_snapshot(agora_desired, invalid):
    path, platform = agora_desired
    req = platform["required_data_sources"][0]
    sources = [platform]
    if invalid == "list":
        sources = {}
    elif invalid == "item":
        sources.append(None)
    elif invalid == "unknown":
        req["connector_candidates"] = [CONNECTOR_ID]
    elif invalid == "holder":
        platform["persona_id"] = controller_worker.DEPLOYMENT_REQUIREMENT_HOLDER_ID
    elif invalid == "cadence":
        req["cadence"] = "minutely"
    elif invalid == "gates":
        req["policy_gates"] = ["public-source-only"]
    elif invalid == "tenant":
        platform["tenant_id"] = "another-tenant"
    elif invalid == "enabled":
        platform["enabled"] = "false"
    else:
        sources.append({**platform, "enabled": False})
    path.write_text(json.dumps({"personas": [], "platform_sources": sources}))
    with pytest.raises(ControllerTickError) as error:
        controller_worker.load_desired_state()
    assert error.value.stage == "desired_state_validate"


@pytest.mark.parametrize("attempt", ["holder", "platform_sources", "dataset", "candidate"])
def test_agora_owner_cannot_request_private_adapter(agora_desired, monkeypatch, attempt):
    path, platform = agora_desired
    path.write_text(json.dumps({"platform_sources": [{**platform, "enabled": False}]}))
    req = _simulation_requirement()
    persona = {"persona_id": "p", "required_data_sources": [req]}
    owner = {"personas": [persona]}
    if attempt == "holder":
        persona["persona_id"] = platform["persona_id"]
    elif attempt == "platform_sources":
        owner["platform_sources"] = [platform]
    elif attempt == "dataset":
        req["dataset"] = "agora_platform_records"
    else:
        req["connector_candidates"].append(" agora-platform-source ")
    monkeypatch.setenv("SOURCE_INGEST_DESIRED_STATE_URL", "http://persona/api/personas")
    monkeypatch.setattr(controller_worker, "_request_json", lambda *a, **kw: owner)
    with pytest.raises(ControllerTickError) as error:
        controller_worker.load_desired_state()
    assert error.value.stage == "persona_owner_read"


@pytest.fixture
def agora_scheduler(agora_desired, tmp_path, monkeypatch):
    return _build_agora_scheduler(agora_desired, tmp_path, monkeypatch)


def _build_agora_scheduler(agora_desired, tmp_path, monkeypatch):
    import io
    from urllib.parse import urlsplit

    from fastapi.testclient import TestClient
    from services.source_ingestion.connectors import agora_owner
    from services.source_ingestion.tests.test_agora_owner_connector import (
        _build_test_owner_app, _seed_recorded_agora_rows,
    )

    path, platform = agora_desired
    path.write_text(json.dumps({"platform_sources": [platform]}))
    _, single = controller_worker.load_desired_state()
    duplicate = deepcopy(platform)
    duplicate["required_data_sources"][0]["policy_gates"].reverse()
    duplicate["required_data_sources"] *= 2
    path.write_text(json.dumps({"platform_sources": [platform, duplicate]}))
    _, deduped = controller_worker.load_desired_state()
    assert deduped["sha256"] == single["sha256"]
    assert deduped["requirement_count"] == 1

    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-alpha")
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.delenv("SEARCH_INGEST_NOTIFY_URL", raising=False)
    _, owner, client = _build_test_owner_app(tmp_path, monkeypatch)
    _seed_recorded_agora_rows(owner)
    from services.source_ingestion.main import create_app

    runtime = create_runtime(data_dir=tmp_path / "source_ingest_data")
    api = TestClient(create_app(runtime))
    requests = []

    def owner_read(request, **kwargs):
        url = urlsplit(request.full_url)
        requests.append(url.query)
        response = client.get(url.path + "?" + url.query, headers=dict(request.header_items()))
        response.raise_for_status()
        return io.BytesIO(response.content)

    def local_request(url, *, method="GET", payload=None, bearer_token=None, **kwargs):
        headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else {}
        response = api.request(method, urlsplit(url).path, json=payload, headers=headers)
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(agora_owner, "open_internal_service_url", owner_read)
    monkeypatch.setattr(controller_worker, "_request_json", local_request)
    state = _state(tenant_id="tenant-alpha")
    config = replace(_config(tmp_path), controller_token=runtime.controller_token, max_concurrency=1,
                     state_path=runtime.CONTROLLER_STATE_PATH)

    def tick(config=config):
        return run_controller_tick(config=config, state=state, store=ControllerStateStore(config.state_path),
                                   writer=RecordingWriter([]))

    return runtime, api, config, tick, requests


def test_agora_duplicate_schedule_receipt_and_disable(agora_desired, agora_scheduler):
    path, platform = agora_desired
    runtime, _, config, tick, requests = agora_scheduler
    assert tick()["status"] == "ok"
    item, = runtime._controller_readback_payload()["connectors"]
    assert item["desired_state"]["persona_id"] == platform["persona_id"]
    assert item["schedule"]["interval_seconds"] == 3600
    assert item["schedule"]["enabled"] is True
    record = item["latest_source_record"]
    receipt = item["latest_source_record_receipt"]
    assert record["source_id"] == "agora:tenant-alpha:servant_insight:ins-20261116-002"
    assert receipt["connector_id"] == record["connector_id"] == "agora-platform-source"
    assert receipt["ingest_run_id"] == record["provenance"]["source_ingest_run_id"]
    assert receipt["status"] == "completed"
    assert tick()["status"] == "ok"
    assert len(requests) == 1

    path.write_text(json.dumps({"platform_sources": [{**platform, "enabled": False}]}))
    assert tick()["status"] == "ok"
    assert runtime.schedule_config_store.get_schedule("agora-platform-source").enabled is False
    assert len(requests) == 1

    # A fresh reconcile after re-enabling reads only the cursor delta. The
    # retained fact still belongs to its first completed receipt.
    path.write_text(json.dumps({"platform_sources": [platform]}))
    config = replace(config, exclusive_connector_ids=("agora-platform-source",))
    assert tick(config)["status"] == "ok"
    assert len(requests) == 2 and "cursor=" in requests[-1]
    actual = runtime._controller_readback_payload()
    assert actual["source_record_count"] == 5
    assert actual["connectors"][0]["freshness"]["latest_receipt"]["raw_count"] == 0
    assert len(runtime.distillation_job_queue.list_all()) == 5


def test_agora_retry_uses_only_committed_watermark(agora_scheduler, tmp_path, monkeypatch):
    from services.source_ingestion import pipeline
    from services.source_ingestion.connectors import SourceEvidenceError

    runtime, _, config, tick, requests = agora_scheduler
    cid = "agora-platform-source"
    standalone_cursor = tmp_path / "standalone.json"
    monkeypatch.setenv("AGORA_PLATFORM_SOURCE_CURSOR_PATH", str(standalone_cursor))
    assert tick(replace(config, mode=RECONCILE_ONLY_MODE))["status"] == "ok"
    connector = runtime.connector_store.get_config(cid).connector

    def pull():
        return runtime.pipeline.run_job(
            connector=connector, trace_id="trace-agora-retry", trigger_type="scheduled",
            fetch_batch=runtime.pipeline.configured_fetch(cid, trace_id="trace-agora-retry", job_parameters={}),
        )

    store = ControllerStateStore(config.state_path)
    store.save(_state(tenant_id="tenant-beta"))
    with pytest.raises(SourceEvidenceError, match="tenant mismatch"):
        pull()
    assert not requests
    store.save(_state(tenant_id="tenant-alpha"))
    with pytest.raises(SourceEvidenceError, match="invalid Agora"):
        runtime.configured_fetcher.fetch_batch(cid, None, job_parameters={"cursor": "override"})
    assert not requests

    def unavailable(*args, **kwargs):
        raise OSError("evidence unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "persist_source_evidence_refs", unavailable)
        with pytest.raises(OSError, match="evidence unavailable"):
            pull()
    assert runtime.store.get_watermark(cid) is None
    assert not standalone_cursor.exists()
    result, refs, _ = pull()
    assert result.run.status.value == "completed" and len(refs["source_ids"]) == 5
    assert len(requests) == 2 and requests[0] == requests[1] and "cursor=" not in requests[1]
    committed = runtime.store.get_watermark(cid)
    assert committed.value.endswith("ins-20261116-002")
    assert committed.last_ingest_run_id == result.run.ingest_run_id
    assert not standalone_cursor.exists()


def test_agora_private_evidence_and_controller_projection(agora_scheduler, monkeypatch):
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256

    runtime, api, _, tick, _ = agora_scheduler
    assert tick()["status"] == "ok"
    readback = runtime._controller_readback_payload()
    record = readback["connectors"][0]["latest_source_record"]
    assert "metadata" not in record and "title" not in record
    assert record["provenance"]["source_ingest_run_id"]
    for private in ("trader-bob", "acct-tw-cash-02", "Bob afternoon", "raw_text", "agora_record"):
        assert private not in json.dumps(readback)

    secret = "agora-source-test-secret"
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", secret)

    def headers(actor, role="viewer"):
        token = encode_jwt_hs256({"sub": actor, "roles": [role], "tenant_id": "tenant-alpha",
                                  "exp": int(time.time()) + 600}, secret=secret)
        return {"Authorization": f"Bearer {token}"}

    operator = headers("ops", "operator")
    alice = headers("trader-alice")
    bob = headers("trader-bob")
    viewer = {**headers("unrelated"), "X-User-Id": "trader-bob", "X-Pantheon-Role": "operator"}
    for route, field, key in (
        ("source-records", "source_records", "source_id"),
        ("evidence/items", "items", "evidence_item_id"),
        ("evidence/knowledge-objects", "knowledge_objects", "knowledge_object_id"),
        ("evidence/bundles", "bundles", "evidence_bundle_id"),
    ):
        url = "/api/source-ingest/" + route
        rows = api.get(url, headers=operator).json()[field]
        assert len(rows) == (1 if field == "bundles" else 5)
        assert api.get(url, headers=viewer).json()[field] == []
        assert api.get(url, headers={**operator, "X-Tenant-Id": "tenant-beta"}).status_code == 403
        visible = api.get(url, headers=bob).json()[field]
        if field == "bundles":
            assert not visible  # One mixed-owner bundle.
            selected = rows[0]
        else:
            selected, = visible
            assert selected["source_id"] == record["source_id"]
        detail = url + "/" + selected[key]
        assert api.get(detail, headers=operator).status_code == 200
        assert api.get(detail, headers=bob).status_code == (404 if field == "bundles" else 200)
        assert api.get(detail, headers=alice).status_code == 404
        assert api.get(detail, headers=viewer).status_code == 404

    for route, field in (("source-records?connector_id=agora-platform-source&", "source_records"),
                         ("evidence/items?", "items")):
        url = "/api/source-ingest/" + route + "page_size=2"
        visible = []
        token = None
        for _ in range(3):
            page = api.get(url + (f"&page_token={token}" if token else ""), headers=bob).json()
            visible.extend(page[field])
            token = page["next_page_token"]
            if token is None:
                break
        assert [row["source_id"] for row in visible] == [record["source_id"]]


def test_agora_configuration_requires_controller_snapshot(agora_scheduler, agora_desired, monkeypatch):
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256

    runtime, api, _, _, requests = agora_scheduler
    _, platform = agora_desired
    endpoint = "/api/source-ingest/persona-source-provisioning/reconcile"
    auth = {"Authorization": f"Bearer {runtime.controller_token}"}
    assert api.post(endpoint, headers=auth, json={"persona": platform}).status_code == 400
    snapshot = {"personas": [platform], "authoritative_snapshot": True,
                "desired_state_sha256": runtime._desired_state_digest([platform])}
    assert api.post(endpoint, json=snapshot).status_code == 401
    secret = "agora-config-test-secret"
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", secret)
    token = encode_jwt_hs256({"sub": "ops", "roles": ["operator"], "tenant_id": "tenant-alpha",
                              "exp": int(time.time()) + 600}, secret=secret)
    operator = {"Authorization": f"Bearer {token}"}
    for cid, fetch in (
        (" agora-platform-source ", {"mode": "static_records", "records": []}),
        ("other", {"mode": "provider_owned_adapter", "adapter": "AgoraOwnerAdapter"}),
    ):
        connector = {"connector_id": cid, "source_type": "internal_note",
                     "provider": "test", "license_scope": "internal"}
        response = api.post("/api/source-ingest/connectors", headers=operator,
                            json={"connector": connector, "fetch": fetch})
        assert response.status_code == 400 and "deployment-only" in response.text
    assert not runtime.connector_store.list_configs()
    assert not requests


def test_agora_empty_first_poll_has_a_receipt_without_a_fact(agora_desired, tmp_path, monkeypatch):
    from services.source_ingestion.tests import test_agora_owner_connector as fixtures

    monkeypatch.setattr(fixtures, "_seed_recorded_agora_rows", lambda owner: None)
    runtime, _, _, tick, requests = _build_agora_scheduler(agora_desired, tmp_path, monkeypatch)
    assert tick()["status"] == "ok"
    item, = runtime._controller_readback_payload()["connectors"]
    assert item["latest_source_record"] is None
    assert item["freshness"]["latest_receipt"]["status"] == "completed"
    assert item["freshness"]["latest_receipt"]["raw_count"] == 0
    assert tick()["status"] == "ok"
    assert len(requests) == 1


# --- TW-SAME-DAY-TPEX-CALENDAR-COVER-20261224 ---


def _tpex_hosted_20261224_readback(
    *,
    now: datetime,
    official_last_success_at: str = "2026-12-23T23:35:06Z",
    official_calendar_evidence: dict[str, Any] | None = None,
    include_twse_cover: bool = True,
    include_tpex_cover: bool = True,
    cover_trade_date: str = "2026-12-24",
    twse_receipt_at: str = "2026-12-24T12:29:31Z",
    tpex_receipt_at: str = "2026-12-24T12:27:58Z",
    twse_receipt_present: bool = True,
    tpex_receipt_present: bool = True,
    require_freshness_within_1d: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], tuple[str, ...]]:
    """Build real TPEx 00411A readback matching the 2026-12-24T17:47:40Z hosted case."""
    from dataclasses import replace as dc_replace

    from services.source_ingestion.connectors.taiwan_official import (
        TaiwanOfficialMarketDatasetAdapter,
    )
    from services.source_ingestion.tests.test_taiwan_official_connectors import (
        TPEX_PRICE_PAYLOAD,
    )
    from services.source_ingestion.tests.test_tw_close_reconcile import (
        DAILY_QUOTES_URL,
        MI_INDEX_URL,
        TPEX,
        TWSE,
    )

    assert governed_taiwan_calendar_evidence(venue="TPEx", trade_date="2026-12-23") is None
    official_id = "tw-twse-tpex-official-market"
    adapter = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    raw_row = {
        **TPEX_PRICE_PAYLOAD[0],
        "Date": "1151223",
        "SecuritiesCompanyCode": "00411A",
        "CompanyName": "主動統一台股增長",
    }
    (normalized_rec,) = adapter.records_from_payload(
        "tw_price_daily",
        "TPEx",
        [raw_row],
        source_dataset="tpex_mainboard_daily_close_quotes",
        api_endpoint="https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
        available_time="2026-12-23T05:30:00Z",
        trace_id="trace-official-20261223",
    )
    assert normalized_rec.source_id.startswith("tw-official:tw_price_daily:TPEx:00411A:")
    assert "calendar_evidence" not in normalized_rec.metadata
    rec_meta = deepcopy(dict(normalized_rec.metadata))
    rec_meta["source_ingest_run_id"] = "run-official-20261223"
    if official_calendar_evidence is not None:
        rec_meta["calendar_evidence"] = deepcopy(official_calendar_evidence)
    normalized_rec = dc_replace(normalized_rec, metadata=rec_meta)

    runtime_shape = create_runtime.__globals__["SourceIngestionRuntime"]._source_record_readback(
        None, normalized_rec
    )
    assert runtime_shape is not None

    actual = _collector_actual(connector_id=TWSE, definition_id=TWSE)
    now_iso = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    actual["captured_at"] = now_iso
    template = deepcopy(actual["connectors"][0])
    connectors: list[dict[str, Any]] = []
    collector_ids: list[str] = []

    def _build_cover_connector(
        cid: str,
        url: str,
        receipt_at: str,
        receipt_present: bool,
        run_id: str,
    ) -> dict[str, Any]:
        item = deepcopy(template)
        digest = "d" * 64 if cid == TWSE else "e" * 64
        event_iso = f"{cover_trade_date}T06:30:00Z"
        capture_iso = f"{cover_trade_date}T12:20:00Z"
        item["connector_id"] = cid
        item["connector"]["connector_id"] = cid
        item["connector"]["metadata"]["definition_id"] = cid
        item["schedule"]["connector_id"] = cid
        item["schedule"]["interval_seconds"] = 86400
        item["source_health"]["source_id"] = cid
        item["source_health"]["last_success_at"] = receipt_at
        item["source_health"]["metadata"]["last_ingest_run_id"] = run_id
        item["freshness"].update(
            {
                "status": "fresh",
                "is_due": False,
                "staleness_seconds": max(
                    0,
                    int(
                        (
                            now
                            - datetime.fromisoformat(receipt_at.replace("Z", "+00:00"))
                        ).total_seconds()
                    ),
                ),
                "last_success_at": receipt_at,
                "last_ingest_run_id": run_id,
                "latest_run": {"ingest_run_id": run_id, "status": "completed"},
            }
        )
        rec = item["latest_source_record"]
        rec["connector_id"] = cid
        rec["status"] = "normalized"
        rec["metadata"] = {
            "trade_date": cover_trade_date,
            "collector": {
                "source_id": cid,
                "bundle_status": "complete",
                "bundle_sha256": digest,
            },
            "collector_close": {
                "provisional": True,
                "official": False,
                "collector_source_id": cid,
                "exchange_endpoint": url,
                "bundle_sha256": digest,
                "trade_date": cover_trade_date,
            },
        }
        rec["provenance"] = {
            "available_time": capture_iso,
            "event_time": event_iso,
            "collector_capture_time": capture_iso,
            "access_scope": "public",
            "license_scope": "official_reference",
            "source_ingest_run_id": run_id,
            "tenant_id": "tenant-a",
        }
        item["latest_source_record_receipt"] = (
            {
                "ingest_run_id": run_id,
                "connector_id": cid,
                "status": "completed",
                "finished_at": receipt_at,
            }
            if receipt_present
            else None
        )
        return item

    if include_twse_cover:
        twse_url = MI_INDEX_URL.replace("20260611", cover_trade_date.replace("-", ""))
        connectors.append(
            _build_cover_connector(
                TWSE,
                twse_url,
                twse_receipt_at,
                twse_receipt_present,
                f"run-twse-{cover_trade_date}",
            )
        )
        collector_ids.append(TWSE)
    if include_tpex_cover:
        tpex_url = DAILY_QUOTES_URL.replace("2026/06/11", cover_trade_date.replace("-", "/"))
        connectors.append(
            _build_cover_connector(
                TPEX,
                tpex_url,
                tpex_receipt_at,
                tpex_receipt_present,
                f"run-tpex-{cover_trade_date}",
            )
        )
        collector_ids.append(TPEX)

    official = deepcopy(template)
    official_dt = datetime.fromisoformat(official_last_success_at.replace("Z", "+00:00"))
    official["connector_id"] = official_id
    official["connector"]["connector_id"] = official_id
    official["connector"]["metadata"] = {"definition_id": official_id}
    official["schedule"]["connector_id"] = official_id
    official["schedule"]["interval_seconds"] = 86400
    official["source_health"].update(
        {
            "source_id": official_id,
            "status": "ok",
            "last_success_at": official_last_success_at,
            "metadata": {"last_ingest_run_id": "run-official-20261223"},
        }
    )
    official["freshness"].update(
        {
            "status": "stale",
            "is_due": False,
            "staleness_seconds": max(0, int((now - official_dt).total_seconds())),
            "last_success_at": official_last_success_at,
            "last_ingest_run_id": "run-official-20261223",
            "latest_run": {"ingest_run_id": "run-official-20261223", "status": "completed"},
        }
    )
    official["latest_source_record"] = runtime_shape
    official["latest_source_record_receipt"] = None
    if require_freshness_within_1d:
        official["desired_state"]["policy_gates"] = [
            *official["desired_state"]["policy_gates"],
            "require_freshness_within_1d",
        ]
        official["desired_state"]["policy_gate_results"]["require_freshness_within_1d"] = {
            "passed": True,
            "authority": "connector_auth_policy",
        }
    connectors.append(official)

    actual["connectors"] = connectors
    actual["connector_count"] = len(connectors)
    actual["source_record_count"] = len(connectors)
    reconcile = _collector_reconcile(*collector_ids, official_id)
    return actual, reconcile, tuple(collector_ids)


def _run_tpex_readback(
    actual: dict[str, Any],
    reconcile: dict[str, Any],
    collector_ids: tuple[str, ...],
    now: datetime,
) -> None:
    cs = actual["controller_state"]
    _validate_terminal_readback_impl(
        reconcile=reconcile,
        schedule=_schedule(),
        actual=actual,
        expected_controller_id=cs["controller_id"],
        expected_sequence_no=cs["sequence_no"],
        expected_deployment=cs["deployment"],
        collector_connector_ids=collector_ids,
        now=now,
    )


def test_terminal_readback_accepts_tpex_prior_session_with_verified_two_venue_cover_hosted_20261224() -> None:
    now = datetime(2026, 12, 24, 17, 47, 40, tzinfo=timezone.utc)
    actual, reconcile, collector_ids = _tpex_hosted_20261224_readback(now=now)
    official_record = next(
        c["latest_source_record"]
        for c in actual["connectors"]
        if c["connector_id"] == "tw-twse-tpex-official-market"
    )
    assert "calendar_evidence" not in official_record["metadata"]
    assert "calendar_evidence" not in official_record["provenance"]

    _run_tpex_readback(actual, reconcile, collector_ids, now)

    # TWSE calendar proof must not be written or relabelled onto the TPEx official record.
    assert "calendar_evidence" not in official_record["metadata"]
    assert "calendar_evidence" not in official_record["provenance"]

    # The same record carrying governed TWSE calendar evidence keeps its accepted result with the cover.
    twse_cal = governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-12-23")
    assert twse_cal is not None
    actual_with_cal, reconcile_with_cal, collector_ids_with_cal = _tpex_hosted_20261224_readback(
        now=now,
        official_calendar_evidence=twse_cal,
    )
    _run_tpex_readback(actual_with_cal, reconcile_with_cal, collector_ids_with_cal, now)


def test_terminal_readback_tpex_cover_across_evening_preholiday_and_holiday_afternoon() -> None:
    cal_2026 = governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-12-24")
    assert cal_2026 is not None
    assert "2026-12-25" in (cal_2026.get("holidays") or {})
    twse_cal_20261223 = governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-12-23")
    assert twse_cal_20261223 is not None

    # a. Evening of session: 2026-12-24T13:00:00Z (21:00 Taipei on Thu 2026-12-24).
    evening = datetime(2026, 12, 24, 13, 0, 0, tzinfo=timezone.utc)
    _run_tpex_readback(*_tpex_hosted_20261224_readback(now=evening), evening)

    # b. Night before holiday: 2026-12-24T17:47:40Z (01:47:40 Taipei on Fri 2026-12-25).
    preholiday = datetime(2026, 12, 24, 17, 47, 40, tzinfo=timezone.utc)
    _run_tpex_readback(*_tpex_hosted_20261224_readback(now=preholiday), preholiday)

    # c. Afternoon of weekday holiday after the session: 2026-12-25T07:00:00Z (15:00 Taipei).
    holiday_afternoon = datetime(2026, 12, 25, 7, 0, 0, tzinfo=timezone.utc)
    # Default daily policy gates (no require_freshness_within_1d): exact hosted row accepted.
    _run_tpex_readback(*_tpex_hosted_20261224_readback(now=holiday_afternoon), holiday_afternoon)

    # Under require_freshness_within_1d=True (max_source_age=86400) on holiday afternoon:
    # Official refresh <24h old -> accepted via cover + TWSE holiday calendar.
    _run_tpex_readback(
        *_tpex_hosted_20261224_readback(
            now=holiday_afternoon,
            official_last_success_at="2026-12-24T23:35:06Z",
            require_freshness_within_1d=True,
        ),
        holiday_afternoon,
    )
    # Official refresh 25h old, post-12-24-close -> accepted for both TPEx and TWSE.
    _run_tpex_readback(
        *_tpex_hosted_20261224_readback(
            now=holiday_afternoon,
            official_last_success_at="2026-12-24T06:00:00Z",
            require_freshness_within_1d=True,
        ),
        holiday_afternoon,
    )
    _run_tpex_readback(
        *_tpex_hosted_20261224_readback(
            now=holiday_afternoon,
            official_last_success_at="2026-12-24T06:00:00Z",
            official_calendar_evidence=twse_cal_20261223,
            require_freshness_within_1d=True,
        ),
        holiday_afternoon,
    )
    # Official refresh 31.4h old, pre-12-24-close -> rejected with stale_refresh for both TPEx and TWSE.
    for cal in (None, twse_cal_20261223):
        with pytest.raises(
            ControllerTickError,
            match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_stale_refresh\]",
        ):
            _run_tpex_readback(
                *_tpex_hosted_20261224_readback(
                    now=holiday_afternoon,
                    official_last_success_at="2026-12-23T23:35:06Z",
                    official_calendar_evidence=cal,
                    require_freshness_within_1d=True,
                ),
                holiday_afternoon,
            )

    # d. Next trading session afternoon (Mon 2026-12-28 15:00 Taipei) with only the 2026-12-24 cover -> rejected.
    next_session_afternoon = datetime(2026, 12, 28, 7, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ControllerTickError, match=r"tw-twse-tpex-official-market:"):
        _run_tpex_readback(
            *_tpex_hosted_20261224_readback(
                now=next_session_afternoon,
                official_last_success_at="2026-12-28T06:00:00Z",
            ),
            next_session_afternoon,
        )


def test_terminal_readback_tpex_without_valid_cover_keeps_present_refusal_reason() -> None:
    now = datetime(2026, 12, 24, 17, 47, 40, tzinfo=timezone.utc)

    # a. Without cover.
    with pytest.raises(
        ControllerTickError,
        match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_calendar_unverifiable\]",
    ):
        _run_tpex_readback(
            *_tpex_hosted_20261224_readback(
                now=now,
                include_twse_cover=False,
                include_tpex_cover=False,
            ),
            now,
        )

    # b. One-venue cover (TWSE only, TPEx only, or one venue missing receipt).
    for kwargs in (
        {"include_twse_cover": True, "include_tpex_cover": False},
        {"include_twse_cover": False, "include_tpex_cover": True},
        {"twse_receipt_present": False},
        {"tpex_receipt_present": False},
    ):
        with pytest.raises(
            ControllerTickError,
            match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_calendar_unverifiable\]",
        ):
            _run_tpex_readback(*_tpex_hosted_20261224_readback(now=now, **kwargs), now)

    # c. Cover of an older session (2026-12-23).
    with pytest.raises(
        ControllerTickError,
        match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_calendar_unverifiable\]",
    ):
        _run_tpex_readback(
            *_tpex_hosted_20261224_readback(
                now=now,
                cover_trade_date="2026-12-23",
                twse_receipt_at="2026-12-23T12:29:31Z",
                tpex_receipt_at="2026-12-23T12:27:58Z",
            ),
            now,
        )

    # d. Same record WITH TWSE calendar_evidence and without cover keeps market_input_stale.
    twse_cal = governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-12-23")
    assert twse_cal is not None
    with pytest.raises(
        ControllerTickError,
        match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_stale\]",
    ):
        _run_tpex_readback(
            *_tpex_hosted_20261224_readback(
                now=now,
                official_calendar_evidence=twse_cal,
                include_twse_cover=False,
                include_tpex_cover=False,
            ),
            now,
        )

    # e. Tampered calendar_evidence is never rescued by a valid two-venue cover.
    tampered_cal = deepcopy(twse_cal)
    tampered_cal["checksum"] = "0" * 64
    with pytest.raises(
        ControllerTickError,
        match=r"tw-twse-tpex-official-market:source_data_stale\[market_input_calendar_unverifiable\]",
    ):
        _run_tpex_readback(
            *_tpex_hosted_20261224_readback(
                now=now,
                official_calendar_evidence=tampered_cal,
            ),
            now,
        )


def test_collector_cover_calendar_evidence_bound_to_twse_close() -> None:
    twse_close = {
        "collector_source_id": "collector-tw-twse-price-history",
        "trade_date": "2026-12-24",
    }
    tpex_close = {
        "collector_source_id": "collector-tw-tpex-price-history",
        "trade_date": "2026-12-24",
    }
    assert governed_taiwan_calendar_evidence(venue="TPEx", trade_date="2026-12-24") is None

    bound = controller_worker._collector_cover_calendar_evidence(
        {"trade_date": "2026-12-24", "lineage": [twse_close, tpex_close]}
    )
    assert bound is not None
    assert bound["venue"] == "TWSE"
    assert "2026-12-25" in bound["holidays"]

    assert (
        controller_worker._collector_cover_calendar_evidence(
            {"trade_date": "2026-12-24", "lineage": [tpex_close]}
        )
        is None
    )
    assert (
        controller_worker._collector_cover_calendar_evidence(
            {
                "trade_date": "2026-12-24",
                "lineage": [{**twse_close, "trade_date": "2026-12-23"}, tpex_close],
            }
        )
        is None
    )


def test_r2_validate_terminal_readback_uses_pinned_session_clock_and_frontier_selection() -> None:
    """Codex2 R2 Finding 3: 09:19:59 selected vs 09:20:01 readback stays not_yet_published; wrong frontier fails closed."""
    reconcile = {
        "desired_state_sha256": "sha-1",
        "results": [{"actions": [{"connector_id": "tw-taifex-put-call", "dataset": "taifex_options_chip", "status": "ok"}]}],
    }
    deployment = {
        "git_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "build_time": "2026-12-25T00:00:00Z",
        "deployment_id": "dep-1",
        "runtime_instance_id": "rt-1",
        "identity_complete": True,
    }
    selected_at = datetime.fromisoformat("2026-12-25T01:19:59+00:00")
    now_dt = datetime.fromisoformat("2026-12-25T01:20:01+00:00")

    def _actual(*, freshness_status: str = "stale", captured_at: str = "2026-12-25T01:20:00Z", staleness: int = 10) -> dict[str, Any]:
        return {
            "schema_version": "source_ingest_controller_readback.v1",
            "captured_at": captured_at,
            "controller_state": {"controller_id": "c-1", "sequence_no": 1, "deployment": deployment},
            "requirement_snapshot": {"desired_state_sha256": "sha-1", "authoritative": True},
            "pending_dlq_count": 0,
            "dlq_count": 0,
            "unresolved_dlq_count": 0,
            "dlq_status_counts": {"pending": 0, "replayed": 0, "duplicate_skipped": 0, "replay_failed": 0, "schema_rejected": 0},
            "dlq_status_counts_by_connector": {},
            "frontier_backlog": 0,
            "frontier_backlog_by_connector": {},
            "connectors": [{
                "connector_id": "tw-taifex-put-call",
                "configured": True,
                "connector": {"auth_type": "none", "secret_ref_id": None},
                "schedule": {"enabled": True, "interval_seconds": 86400},
                "desired_state": {"dataset": "taifex_options_chip", "source_class": "live_pull", "policy_gates": [], "policy_gate_results": {}},
                "freshness": {
                    "status": freshness_status,
                    "staleness_seconds": staleness,
                    "source_timestamp_status": "valid",
                    "chip_publication": {"status": "provider_publication_late"},
                    "latest_run": {"status": "completed", "ingest_run_id": "run-1"},
                },
                "source_health": {
                    "status": "ok", "source_id": "tw-taifex-put-call",
                    "last_success_at": "2026-12-25T01:19:50Z",
                    "metadata": {"last_ingest_run_id": "run-1"},
                },
                "latest_source_record": {
                    "connector_id": "tw-taifex-put-call",
                    "source_id": "tw-taifex:taifex_options_chip:TXO:ALL:h1",
                    "content_ref": "tw-taifex://taifex_options_chip/TXO/2026-12-23",
                    "trace_id": "tr-1",
                    "status": "normalized",
                    "metadata": {"date": "2026-12-23", "dataset": "taifex_options_chip"},
                    "provenance": {
                        "provider": "TAIFEX", "dataset": "taifex_options_chip",
                        "available_time": "2026-12-25T01:19:50Z",
                        "api_endpoint": "https://openapi.taifex.com.tw/v1/PutCallRatio",
                        "access_scope": ["public"], "license_scope": "official_reference",
                        "schema_hash": "tw_taifex_options_chip.v1",
                        "source_ingest_run_id": "run-1",
                        "trade_date": "2026-12-23",
                    },
                },
            }],
        }

    sched_ok = {
        "summary": {"total_failed": 0, "exclusive_connector_count": 1},
        "ran": [{"connector_id": "tw-taifex-put-call", "frontier": {"frontier_id": "fr-1223", "job_parameters": {"run_date": "2026-12-23"}}, "run": {"ingest_run_id": "run-1", "status": "completed"}}],
    }
    assert controller_worker._validate_terminal_readback(
        reconcile=reconcile, schedule=sched_ok, actual=_actual(),
        expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
        expected_exclusive_connector_ids=["tw-taifex-put-call"], now=now_dt,
        session_selected_at=selected_at, expected_frontier_ids=["fr-1223"], expected_run_date="2026-12-23",
    ) == 0

    # Without pinned clock (at 09:20:01 Taipei), 2026-12-23 is provider_publication_late.
    with pytest.raises(controller_worker.ControllerTickError, match="provider_publication_late|freshness_not_accepted"):
        controller_worker._validate_terminal_readback(
            reconcile=reconcile, schedule=sched_ok, actual=_actual(),
            expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
            expected_exclusive_connector_ids=["tw-taifex-put-call"], now=now_dt,
        )

    # Stale captured_at is still rejected against real now_dt even when session_selected_at is pinned.
    with pytest.raises(controller_worker.ControllerTickError, match="stale"):
        controller_worker._validate_terminal_readback(
            reconcile=reconcile, schedule=sched_ok,
            actual=_actual(captured_at="2026-12-25T01:10:00Z"),
            expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
            expected_exclusive_connector_ids=["tw-taifex-put-call"], now=now_dt,
            session_selected_at=selected_at,
        )

    # Wrong frontier claimed / pre-schedule head mismatch both fail closed.
    with pytest.raises(controller_worker.ControllerTickError, match="outside expected"):
        controller_worker._validate_terminal_readback(
            reconcile=reconcile,
            schedule={"summary": {"total_failed": 0, "exclusive_connector_count": 1}, "ran": [{"connector_id": "tw-taifex-put-call", "frontier": {"frontier_id": "fr-1224", "job_parameters": {"run_date": "2026-12-24"}}, "run": {"ingest_run_id": "run-1", "status": "completed"}}]},
            actual=_actual(),
            expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
            expected_exclusive_connector_ids=["tw-taifex-put-call"], now=now_dt,
            session_selected_at=selected_at, expected_frontier_ids=["fr-1223"], expected_run_date="2026-12-23",
        )

    with pytest.raises(controller_worker.ControllerTickError, match="next claimable"):
        controller_worker._validate_expected_frontier_queue_head(
            frontier_items=[
                {"frontier_id": "fr-1224", "connector_id": "tw-taifex-put-call", "status": "queued", "available_at": "2026-12-24T22:49:00Z", "job_parameters": {"run_date": "2026-12-24"}},
                {"frontier_id": "fr-1223", "connector_id": "tw-taifex-put-call", "status": "queued", "available_at": "2026-12-24T22:49:30Z", "job_parameters": {"run_date": "2026-12-23"}},
            ],
            exclusive_connector_ids=["tw-taifex-put-call"],
            expected_frontier_ids=["fr-1223"],
            expected_run_date="2026-12-23",
            max_concurrency=1,
            now_dt=now_dt,
        )


def test_r3_real_runtime_provider_publication_late_and_run_id_chaining() -> None:
    """Codex2 R3 Findings 3 & 4: real runtime freshness() for all 4 TAIFEX connectors, exact run_date, and ran->readback run_id."""
    from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES
    from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness

    selected_at = datetime.fromisoformat("2026-12-25T09:19:59+08:00")
    now_dt = datetime.fromisoformat("2026-12-25T09:20:01+08:00")
    deployment = {
        "git_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "build_time": "2026-12-25T00:00:00Z",
        "deployment_id": "dep-1",
        "runtime_instance_id": "rt-1",
        "identity_complete": True,
    }
    taifex_cids = [c for c in CHIP_PUBLICATION_SCHEDULES if c.startswith("tw-taifex-")]
    assert len(taifex_cids) == 4
    for cid in taifex_cids:
        ds = CHIP_PUBLICATION_SCHEDULES[cid].dataset
        real_fresh, _ = freshness(cid, now_dt, "2026-12-23")
        assert real_fresh["status"] == "provider_publication_late", (cid, real_fresh)
        reconcile = {"desired_state_sha256": "sha-1", "results": [{"actions": [{"connector_id": cid, "dataset": ds, "status": "ok"}]}]}
        actual = {
            "schema_version": "source_ingest_controller_readback.v1",
            "captured_at": now_dt.isoformat(),
            "controller_state": {"controller_id": "c-1", "sequence_no": 1, "deployment": deployment},
            "requirement_snapshot": {"desired_state_sha256": "sha-1", "authoritative": True},
            "pending_dlq_count": 0, "dlq_count": 0, "unresolved_dlq_count": 0,
            "dlq_status_counts": {"pending": 0, "replayed": 0, "duplicate_skipped": 0, "replay_failed": 0, "schema_rejected": 0},
            "dlq_status_counts_by_connector": {}, "frontier_backlog": 0, "frontier_backlog_by_connector": {},
            "connectors": [{
                "connector_id": cid, "configured": True,
                "connector": {"auth_type": "none", "secret_ref_id": None},
                "schedule": {"enabled": True, "interval_seconds": 86400},
                "desired_state": {"dataset": ds, "source_class": "live_pull", "policy_gates": [], "policy_gate_results": {}},
                "freshness": real_fresh,
                "source_health": {"status": "ok", "source_id": cid, "last_success_at": now_dt.isoformat(), "metadata": {"last_ingest_run_id": "run-chip"}},
                "latest_source_record": {
                    "connector_id": cid, "source_id": f"tw-taifex:{ds}:X:1", "content_ref": f"tw-taifex://{ds}/1",
                    "trace_id": "tr-1", "status": "normalized",
                    "metadata": {"date": "2026-12-23", "dataset": ds},
                    "provenance": {
                        "provider": "TAIFEX", "dataset": ds, "available_time": now_dt.isoformat(),
                        "api_endpoint": "https://openapi.taifex.com.tw/v1/PutCallRatio",
                        "access_scope": ["public"], "license_scope": "official_reference",
                        "schema_hash": "tw_taifex.v1", "source_ingest_run_id": "run-chip", "trade_date": "2026-12-23",
                    },
                },
            }],
        }
        sched_ok = {
            "summary": {"total_failed": 0, "exclusive_connector_count": 1},
            "ran": [{"connector_id": cid, "frontier": {"frontier_id": "fr-1223", "job_parameters": {"run_date": "2026-12-23"}},
                     "run": {"ingest_run_id": "run-chip", "status": "completed"},
                     "receipt": {"ingest_run_id": "run-chip", "status": "completed", "typed_failure": None}}],
        }
        assert controller_worker._validate_terminal_readback(
            reconcile=reconcile, schedule=sched_ok, actual=actual,
            expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
            expected_exclusive_connector_ids=[cid], now=now_dt, session_selected_at=selected_at,
            expected_frontier_ids=["fr-1223"], expected_run_date="2026-12-23",
        ) == 0
        # Without pinned clock it still fails with provider_publication_late.
        with pytest.raises(controller_worker.ControllerTickError, match="provider_publication_late"):
            controller_worker._validate_terminal_readback(
                reconcile=reconcile, schedule=sched_ok, actual=actual,
                expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
                expected_exclusive_connector_ids=[cid], now=now_dt,
            )
        # ran.run/receipt="ran-1" while readback latest_receipt="run-chip" MUST fail closed.
        sched_wrong_run = {
            "summary": {"total_failed": 0, "exclusive_connector_count": 1},
            "ran": [{"connector_id": cid, "frontier": {"frontier_id": "fr-1223", "job_parameters": {"run_date": "2026-12-23"}},
                     "run": {"ingest_run_id": "ran-1", "status": "completed"},
                     "receipt": {"ingest_run_id": "ran-1", "status": "completed", "typed_failure": None}}],
        }
        with pytest.raises(controller_worker.ControllerTickError, match="latest_run_not_in_scheduled_ran|latest_receipt_not_in_scheduled_ran"):
            controller_worker._validate_terminal_readback(
                reconcile=reconcile, schedule=sched_wrong_run, actual=actual,
                expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
                expected_exclusive_connector_ids=[cid], now=now_dt, session_selected_at=selected_at,
                expected_frontier_ids=["fr-1223"], expected_run_date="2026-12-23",
            )
        # Multi-batch ran (ran-1 + run-chip) succeeds when readback binds run-chip.
        sched_multi = {
            "summary": {"total_failed": 0, "exclusive_connector_count": 1},
            "ran": [
                {"connector_id": cid, "frontier": {"frontier_id": "fr-1223-a", "job_parameters": {"run_date": "2026-12-23"}},
                 "run": {"ingest_run_id": "ran-1", "status": "completed"}, "receipt": {"ingest_run_id": "ran-1", "status": "completed", "typed_failure": None}},
                {"connector_id": cid, "frontier": {"frontier_id": "fr-1223-b", "job_parameters": {"run_date": "2026-12-23"}},
                 "run": {"ingest_run_id": "run-chip", "status": "completed"}, "receipt": {"ingest_run_id": "run-chip", "status": "completed", "typed_failure": None}},
            ],
        }
        assert controller_worker._validate_terminal_readback(
            reconcile=reconcile, schedule=sched_multi, actual=actual,
            expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
            expected_exclusive_connector_ids=[cid], now=now_dt, session_selected_at=selected_at,
            expected_frontier_ids=["fr-1223-a", "fr-1223-b"], expected_run_date="2026-12-23",
        ) == 0
        # Truncated/garbage run_date is rejected strictly.
        with pytest.raises(controller_worker.ControllerTickError, match="invalid expected_run_date"):
            controller_worker._validate_expected_frontier_queue_head(
                frontier_items=[], exclusive_connector_ids=[cid], expected_frontier_ids=["fr-1223"],
                expected_run_date="2026-12-24garbage", max_concurrency=1, now_dt=now_dt,
            )
        # Real failed latest_receipt / typed_failure cannot be bypassed by session_selected_at recomputation.
        bad_actual = json.loads(json.dumps(actual))
        bad_actual["connectors"][0]["freshness"]["latest_receipt"]["status"] = "failed"
        with pytest.raises(controller_worker.ControllerTickError, match="freshness_not_accepted"):
            controller_worker._validate_terminal_readback(
                reconcile=reconcile, schedule=sched_ok, actual=bad_actual,
                expected_controller_id="c-1", expected_sequence_no=1, expected_deployment=deployment,
                expected_exclusive_connector_ids=[cid], now=now_dt, session_selected_at=selected_at,
                expected_frontier_ids=["fr-1223"], expected_run_date="2026-12-23",
            )
    extracted = controller_worker._extract_ran_frontier_runs(sched_multi, [taifex_cids[-1]])
    assert [e["ingest_run_id"] for e in extracted] == ["ran-1", "run-chip"]
