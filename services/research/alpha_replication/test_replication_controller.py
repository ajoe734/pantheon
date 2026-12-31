"""Controller tests for approved registry discovery and tenant binding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from services.research import governed_market_dataset as governed
from services.research.alpha_replication import replication_controller
from services.research.alpha_replication.admission import (
    ReplicationAdmissionStore,
)
from services.research.alpha_replication.controller_state import (
    ControllerState,
    ControllerStateStore,
)
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.replication_controller import (
    ReplicationControllerConfig,
    SeedLineageCounter,
    _queue_payload_from_registry_entry,
    initialize_controller_state,
    run_controller_tick,
)
from services.research.alpha_replication.revalidation_worker import (
    CARD_MARKET_READ,
    MARKET_READ_REFUSED,
    MARKET_READ_RETENTION_PENDING,
    MARKET_EVALUATION_LOCK,
    TEMPLATE_BATCH_RUNNING_REASON,
)
from services.research.experiment_orchestrator.authority import (
    ResearchAuthorityHttpClient,
)
from services.research.experiment_orchestrator.test_authority import (
    FastApiTransport,
    _load_research_service_module,
)
from services.research.alpha_replication.test_revalidation_worker import (
    FakeAuthority,
    FakeGateResponse,
    _queue_payload,
    _registry_entry,
    _tw_registry_entry,
)


class CaptureLoopWriter:
    def __init__(self) -> None:
        self.successes: list[dict] = []
        self.failures: list[dict] = []

    async def record_success(self, **payload) -> None:
        self.successes.append(payload)

    async def record_failure(self, **payload) -> None:
        self.failures.append(payload)


@pytest.mark.parametrize("changed", ["tenant", "environment", "deployment"])
def test_restart_uses_configured_scope_not_old_health_checkpoint(tmp_path, monkeypatch, changed):
    store = ControllerStateStore(tmp_path / "controller_state.json")
    previous = ControllerState(
        controller_id="old-controller", controller_name="alpha-replication-controller",
        tenant_id="default" if changed == "tenant" else "tenant-dev",
        environment="staging-live" if changed == "environment" else "dev",
        deployment={"git_sha": "old-sha" if changed == "deployment" else "current-sha"},
        total_ticks=10, desired_state={"strategy_spec_ids": ["old-scope-spec"]},
    )
    store.save(previous)
    # Neither file belongs to controller health; a restart must preserve both.
    for name in ("replication_admissions.jsonl", "alpha_replication_queue.jsonl"):
        (tmp_path / name).write_text('{"existing":"unchanged"}\n')
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.setenv("GIT_SHA", "current-sha")
    monkeypatch.setenv("PANTHEON_CONTROLLER_ID", "current-controller")
    actual = initialize_controller_state(store)
    assert (actual.tenant_id, actual.environment, actual.deployment["git_sha"]) == ("tenant-dev", "dev", "current-sha")
    assert actual.controller_id == "current-controller"
    assert actual.total_ticks == 0 and actual.desired_state == {}
    assert store.load().to_dict() == actual.to_dict()
    for name in ("replication_admissions.jsonl", "alpha_replication_queue.jsonl"):
        assert (tmp_path / name).read_text() == '{"existing":"unchanged"}\n'


def test_restart_keeps_same_deployment_checkpoint(tmp_path, monkeypatch):
    store = ControllerStateStore(tmp_path / "state.json")
    previous = ControllerState(
        controller_id="same-controller", controller_name="alpha-replication-controller",
        tenant_id="tenant-dev", environment="dev", deployment={"git_sha": "same-sha"}, total_ticks=7,
    )
    store.save(previous)
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    monkeypatch.setenv("GIT_SHA", "same-sha")
    assert initialize_controller_state(store).to_dict() == previous.to_dict()


def _state(path: Path, *, tenant_id: str = "tenant-a"):
    state = ControllerState(
        controller_id="test-controller",
        controller_name="alpha-replication-controller",
        environment="test",
        tenant_id=tenant_id,
        deployment={"git_sha": "test-sha"},
    )
    store = ControllerStateStore(path)
    store.save(state)
    return state, store


def _config(
    tmp_path: Path,
    *,
    seed_store_path: Path,
    authority: FakeAuthority,
    admission_store: ReplicationAdmissionStore | None = None,
) -> ReplicationControllerConfig:
    store = admission_store or ReplicationAdmissionStore(tmp_path)
    config = ReplicationControllerConfig(
        database_url="postgresql://test",
        registry_url="http://registry.test",
        interval_seconds=10,
        max_ticks=1,
        state_path=tmp_path / "state.json",
        data_dir=tmp_path,
        seed_store_path=seed_store_path,
        authority=authority,
        admission_store=store,
    )
    # An idle worker at the 1024 MiB cap. The real probe reads the pytest process itself: a long-lived xdist worker
    # that has loaded the backtest stack sits above the 281 MiB start line and would defer the evaluation under test.
    config.memory_probe = lambda: (100 * 1024**2, 1024 * 1024**2)
    return config


def test_registry_entry_normalization_requires_review_and_matching_tenant(
    tmp_path,
) -> None:
    payload = _queue_payload()
    entry = _registry_entry(payload)
    normalized = _queue_payload_from_registry_entry(entry, tenant_id="tenant-a")
    assert normalized == payload

    unapproved = dict(entry)
    unapproved["artifact_state"] = "candidate"
    with pytest.raises(ValueError, match="only approved"):
        _queue_payload_from_registry_entry(unapproved, tenant_id="tenant-a")

    missing_decision = dict(entry)
    missing_decision["approval_decision_id"] = None
    # Normalization preserves the missing value; queue admission is the final
    # shared guard and rejects it.
    queue = AlphaReplicationQueue(tmp_path)
    with pytest.raises(ValueError, match="approval_decision_id"):
        queue.enqueue(
            _queue_payload_from_registry_entry(
                missing_decision,
                tenant_id="tenant-a",
            )
        )

    with pytest.raises(ValueError, match="does not match controller"):
        _queue_payload_from_registry_entry(entry, tenant_id="tenant-b")


def test_controller_discovers_canonical_id_and_reads_authority_before_success(
    tmp_path,
) -> None:
    seed_path = tmp_path / "distill_seeds.jsonl"
    seed_path.write_text(
        json.dumps({"source_id": "strat-alpha"}) + "\n",
        encoding="utf-8",
    )
    authority = FakeAuthority()
    state, state_store = _state(tmp_path / "state.json")
    payload = _queue_payload()
    entry = _tw_registry_entry(payload)
    admission_store = ReplicationAdmissionStore(tmp_path)
    admission_store.create_admission(
        {
            "tenant_id": "tenant-a",
            "strategy_spec_id": payload["strategy_spec_id"],
            "strategy_id": payload["strategy_id"],
            "spec_version": payload["spec_version"],
            "checksum": payload["checksum"],
            "approval_decision_id": payload["approval_decision_id"],
            "approver": payload["approver"],
        }
    )
    config = _config(tmp_path, seed_store_path=seed_path, authority=authority, admission_store=admission_store)
    writer = CaptureLoopWriter()
    stale_local_run_path = tmp_path / "alpha_revalidation_runs.jsonl"
    stale_local_run_path.write_text('{"legacy": true}\n', encoding="utf-8")

    with mock.patch(
        "services.research.alpha_replication.replication_controller._get_approved_specs_for_strategy",
        return_value=[entry],
    ), mock.patch(
        "services.research.alpha_replication.revalidation_worker.AlphaRevalidationWorker._fetch_strategy_spec_entry",
        return_value=entry,
    ), mock.patch(
        "services.research.replication.gate.ReplicationGate.evaluate_candidate",
        return_value=FakeGateResponse(True, "replication passed"),
    ):
        result = run_controller_tick(
            config=config,
            state=state,
            store=state_store,
            writer=writer,
        )

    assert result["total_successes"] == 1
    assert result["desired_state"] == {
        "approved_spec_count": 1,
        "strategy_spec_ids": [payload["strategy_spec_id"]],
        "tenant_id": "tenant-a",
        "seed_lineage_count": 1,
    }
    assert result["reconcile"]["enqueued_new"] == 1
    assert len(result["reconcile"]["created_run_ids"]) == 1
    assert result["actual_readback"]["queue_revalidated"] == 1
    assert len(authority.tasks) == 1
    assert len(authority.runs) == 1
    task = next(iter(authority.tasks.values()))
    run = next(iter(authority.runs.values()))
    authority_task_id = f"rtask:{task.task_id}"
    authority_run_id = f"rrun:{run.run_id}"
    assert result["reconcile"]["created_authority_task_ids"] == [
        authority_task_id
    ]
    assert result["reconcile"]["created_authority_run_ids"] == [
        authority_run_id
    ]
    assert result["reconcile"]["created_run_ids"] == [authority_run_id]
    assert writer.failures == []
    assert len(writer.successes) == 1
    assert writer.successes[0]["evidence_refs"] == [
        f"alpha-replication-controller:{state.controller_id}:tick:{state.sequence_no}",
        f"research-authority://experiment-tasks/{authority_task_id}",
        f"research-authority://experiment-runs/{authority_run_id}",
    ]
    assert str(stale_local_run_path) not in writer.successes[0]["evidence_refs"]

    # Published fields must project as admissible controller truth.
    import importlib
    from datetime import datetime, timedelta, timezone

    import jsonschema

    published = writer.successes[0]
    now = datetime.now(timezone.utc)
    lease_seconds = published["lease_duration_seconds"]
    assert lease_seconds >= config.interval_seconds + 30
    row = {
        "loop_id": published["loop_id"],
        "tenant_id": state.tenant_id,
        "environment": state.environment,
        "controller_id": state.controller_id,
        "controller_name": state.controller_name,
        "deployment_sha": "test-sha",
        "desired_state_query": None,
        "actual_state_query": None,
        "desired_state": published["desired_state"],
        "downstream_actual_state": published["downstream_actual_state"],
        "last_heartbeat_at": now,
        "last_tick_at": None,
        "last_success_at": now,
        "last_failure_at": None,
        "last_failure_reason": None,
        "last_repair_at": None,
        "last_repair_reason": None,
        "backlog": published["backlog"],
        "lag": None,
        "dlq_count": None,
        "evidence_refs": published["evidence_refs"],
        "truth_level": "reconciled_live_proof",
        "lease_token": "token",
        "lease_expires_at": now + timedelta(seconds=lease_seconds),
        "payload": published["payload"],
    }
    schema = json.loads(
        (Path(__file__).resolve().parents[3] / "schemas" / "loop-controller-record.schema.json").read_text()
    )
    jsonschema.Draft7Validator(schema).validate(json.loads(json.dumps(row, default=lambda v: v.isoformat())))
    projector = importlib.import_module("services.loop-control.projector")
    projected = projector.project_controller_record_to_bff(
        row, now=now + timedelta(seconds=config.interval_seconds)
    )
    assert projected["desired_state_presence"]["authoritative"] is True
    assert projected["downstream_actual_state"]["authoritative"] is True
    assert projected["evidence_refs"]
    assert projected["controller_health"]["status"] == "healthy"

    queued = AlphaReplicationQueue(tmp_path).list_all()[0]
    assert queued["tenant_id"] == "tenant-a"
    assert queued["strategy_spec_id"] == payload["strategy_spec_id"]
    assert queued["status"] == "completed"
    assert queued["authority_task_id"] == authority_task_id
    assert queued["authority_run_ids"] == [authority_run_id]
    assert queued["experiment_task_id"] == task.task_id
    assert queued["experiment_run_ids"] == [run.run_id]


def test_controller_evidence_refs_dereference_real_fastapi_authority(
    tmp_path,
) -> None:
    service_module = _load_research_service_module()
    service_client = TestClient(service_module.app)
    authority = ResearchAuthorityHttpClient(
        "http://research-orchestrator.test",
        transport=FastApiTransport(service_client),
        auth_token="alpha-replication-worker:service",
    )
    seed_path = tmp_path / "distill_seeds.jsonl"
    seed_path.write_text(
        json.dumps({"source_id": "strat-alpha"}) + "\n",
        encoding="utf-8",
    )
    state, state_store = _state(tmp_path / "state.json")
    payload = _queue_payload()
    entry = _registry_entry(payload)
    admission_store = ReplicationAdmissionStore(tmp_path)
    admission_store.create_admission(
        {
            "tenant_id": "tenant-a",
            "strategy_spec_id": payload["strategy_spec_id"],
            "strategy_id": payload["strategy_id"],
            "spec_version": payload["spec_version"],
            "checksum": payload["checksum"],
            "approval_decision_id": payload["approval_decision_id"],
            "approver": payload["approver"],
        }
    )
    config = _config(tmp_path, seed_store_path=seed_path, authority=authority, admission_store=admission_store)
    writer = CaptureLoopWriter()

    with mock.patch(
        "services.research.alpha_replication.replication_controller._get_approved_specs_for_strategy",
        return_value=[entry],
    ), mock.patch(
        "services.research.alpha_replication.revalidation_worker.AlphaRevalidationWorker._fetch_strategy_spec_entry",
        return_value=entry,
    ), mock.patch(
        "services.research.replication.gate.ReplicationGate.evaluate_candidate",
        return_value=FakeGateResponse(True, "replication passed"),
    ):
        result = run_controller_tick(
            config=config,
            state=state,
            store=state_store,
            writer=writer,
        )

    [receipt] = result["reconcile"]["authority_receipts"]
    all_refs = writer.successes[0]["evidence_refs"]
    assert all_refs[0].startswith("alpha-replication-controller:")
    evidence_refs = all_refs[1:]
    assert evidence_refs == [
        (
            "research-authority://experiment-tasks/"
            f"{receipt['authority_task_id']}"
        ),
        (
            "research-authority://experiment-runs/"
            f"{receipt['authority_run_id']}"
        ),
    ]
    assert receipt["authority_task_id"] != receipt["experiment_task_id"]
    assert receipt["authority_run_id"] != receipt["experiment_run_id"]

    ref_routes = {
        "research-authority://experiment-tasks/": (
            "/api/research-orchestrator/tasks/",
            "task_id",
        ),
        "research-authority://experiment-runs/": (
            "/api/research-orchestrator/runs/",
            "run_id",
        ),
    }
    for evidence_ref in evidence_refs:
        prefix = next(
            candidate
            for candidate in ref_routes
            if evidence_ref.startswith(candidate)
        )
        route_prefix, identity_field = ref_routes[prefix]
        authority_id = evidence_ref.removeprefix(prefix)
        req_headers = (
            {"Authorization": "Bearer repl-reader:viewer", "X-Tenant-Id": "tenant-a"}
            if route_prefix == "/api/research-orchestrator/runs/"
            else {}
        )
        response = service_client.get(f"{route_prefix}{authority_id}", headers=req_headers)
        assert response.status_code == 200
        assert response.json()[identity_field] == authority_id

    queued = AlphaReplicationQueue(tmp_path).list_all()[0]
    assert queued["authority_task_id"] == receipt["authority_task_id"]
    assert queued["authority_run_ids"] == [receipt["authority_run_id"]]


def test_controller_duplicate_discovery_and_restart_converge_once(tmp_path) -> None:
    seed_path = tmp_path / "distill_seeds.jsonl"
    seed_path.write_text(
        json.dumps({"source_id": "strat-alpha"}) + "\n",
        encoding="utf-8",
    )
    authority = FakeAuthority()
    state, state_store = _state(tmp_path / "state.json")
    entry = _registry_entry()
    admission_store = ReplicationAdmissionStore(tmp_path)
    admission_store.create_admission(
        {
            "tenant_id": "tenant-a",
            "strategy_spec_id": entry["registry_id"],
            "strategy_id": entry["strategy_id"],
            "spec_version": entry["version"],
            "checksum": entry["checksum"],
            "approval_decision_id": entry["approval_decision_id"],
            "approver": entry["approver"],
        }
    )
    config = _config(tmp_path, seed_store_path=seed_path, authority=authority, admission_store=admission_store)

    with mock.patch(
        "services.research.alpha_replication.replication_controller._get_approved_specs_for_strategy",
        return_value=[entry],
    ), mock.patch(
        "services.research.alpha_replication.revalidation_worker.AlphaRevalidationWorker._fetch_strategy_spec_entry",
        return_value=entry,
    ), mock.patch(
        "services.research.replication.gate.ReplicationGate.evaluate_candidate",
        return_value=FakeGateResponse(True, "replication passed"),
    ):
        first = run_controller_tick(
            config=config,
            state=state,
            store=state_store,
            writer=None,
        )
        restarted_state = state_store.load()
        assert restarted_state is not None
        second = run_controller_tick(
            config=config,
            state=restarted_state,
            store=state_store,
            writer=None,
        )

    assert first["reconcile"]["enqueued_new"] == 1
    assert second["reconcile"]["enqueued_new"] == 0
    assert second["reconcile"]["processed"] == 0
    assert len(authority.tasks) == 1
    assert len(authority.runs) == 1
    assert len(AlphaReplicationQueue(tmp_path).list_all()) == 1


def test_controller_registry_failure_is_durable_and_fail_closed(tmp_path) -> None:
    seed_path = tmp_path / "distill_seeds.jsonl"
    seed_path.write_text(
        json.dumps({"source_id": "strat-alpha"}) + "\n",
        encoding="utf-8",
    )
    authority = FakeAuthority()
    state, state_store = _state(tmp_path / "state.json")
    admission_store = ReplicationAdmissionStore(tmp_path)
    admission_store.create_admission(
        {
            "tenant_id": "tenant-a",
            "strategy_spec_id": "spec-fail-001",
            "strategy_id": "strat-alpha",
            "spec_version": "1.0.0",
            "checksum": "sha256:fail",
            "approval_decision_id": "app-fail",
            "approver": "approver-fail",
        }
    )
    config = _config(tmp_path, seed_store_path=seed_path, authority=authority, admission_store=admission_store)

    with mock.patch(
        "services.research.alpha_replication.replication_controller._get_approved_specs_for_strategy",
        side_effect=RuntimeError("registry unavailable"),
    ):
        with pytest.raises(RuntimeError, match="Registry lookup failed"):
            run_controller_tick(
                config=config,
                state=state,
                store=state_store,
                writer=None,
            )

    persisted = state_store.load()
    assert persisted is not None
    assert persisted.total_failures == 1
    assert persisted.consecutive_failures == 1
    assert "registry unavailable" in str(persisted.last_failure_reason)
    assert authority.tasks == {}
    assert authority.runs == {}


def test_alpha_replication_registry_list_authorization_and_rotation(tmp_path, monkeypatch) -> None:
    from services.research.alpha_replication.replication_controller import _get_approved_specs_for_strategy
    from unittest.mock import MagicMock

    token_file = tmp_path / "alpha_token"
    token_file.write_text("token-alpha-1\n", encoding="utf-8")
    token_file.chmod(0o600)

    monkeypatch.setenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", "stale-env-token")

    captured_requests = []

    def fake_urlopen(req, timeout=5):
        captured_requests.append(req)
        resp = MagicMock()
        resp.read.return_value = b'[{"entry": {"strategy_spec_id": "spec-1"}}]'
        resp.__enter__.return_value = resp
        return resp

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    # 1. GET list request with token-alpha-1
    res1 = _get_approved_specs_for_strategy("http://registry:8087", "strat-1")
    assert res1 == [{"strategy_spec_id": "spec-1"}]
    req1 = captured_requests[-1]
    assert req1.get_method() == "GET"
    assert req1.get_header("Authorization") == "Bearer token-alpha-1"
    assert req1.full_url == "http://registry:8087/api/registry/strategies/strat-1/strategy-specs?artifact_state=approved"

    # 2. Rotate token in file: next call sees rotated token immediately
    token_file.write_text("token-alpha-2\n", encoding="utf-8")

    res2 = _get_approved_specs_for_strategy("http://registry:8087", "strat-1")
    assert res2 == [{"strategy_spec_id": "spec-1"}]
    req2 = captured_requests[-1]
    assert req2.get_header("Authorization") == "Bearer token-alpha-2"


def test_alpha_replication_registry_list_missing_blank_and_file_error(tmp_path, monkeypatch) -> None:
    from services.research.alpha_replication.replication_controller import _get_approved_specs_for_strategy
    from unittest.mock import MagicMock

    captured_requests = []

    def fake_urlopen(req, timeout=5):
        captured_requests.append(req)
        resp = MagicMock()
        resp.read.return_value = b'[]'
        resp.__enter__.return_value = resp
        return resp

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    # 1. Missing / unconfigured: preserves unauthenticated test/local behavior
    monkeypatch.delenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", raising=False)

    _get_approved_specs_for_strategy("http://registry:8087", "strat-1")
    assert captured_requests[-1].get_header("Authorization") is None

    # 2. Blank env token: no header
    monkeypatch.setenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN", "   ")
    _get_approved_specs_for_strategy("http://registry:8087", "strat-1")
    assert captured_requests[-1].get_header("Authorization") is None

    # 3. File error: raises RuntimeError and does not log credentials
    bad_token_file = tmp_path / "bad_token"
    bad_token_file.write_text("secret-token-value", encoding="utf-8")
    bad_token_file.chmod(0o644)

    monkeypatch.setenv("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN_FILE", str(bad_token_file))

    with pytest.raises(RuntimeError) as exc_info:
        _get_approved_specs_for_strategy("http://registry:8087", "strat-1")
    assert "Configured service credential unavailable" in str(exc_info.value)
    assert "secret-token-value" not in str(exc_info.value)


# --- CARD-ADMISSION-PRODUCTION-WIRING-20261115: the production entry point wires the card path ---

CARD_ENV_NAMES = (
    "PANTHEON_GOVERNANCE_URL", "RESEARCH_API_URL", "PERSONA_API_URL", "RESEARCH_GOVERNANCE_PROPOSER_ID",
    "RESEARCH_GOVERNANCE_GATE_ID", "RESEARCH_GOVERNANCE_PROPOSER_TOKEN", "RESEARCH_GOVERNANCE_GATE_TOKEN",
    "RESEARCH_REGISTRY_SERVICE_TOKEN", "ALPHA_REPLICATION_RESEARCH_SERVICE_TOKEN",
    "ALPHA_REPLICATION_PERSONA_SERVICE_TOKEN", "RESEARCH_RETRAIN_CANONICAL_DATASET_PATH",
    "RESEARCH_RETRAIN_THRESHOLD_POLICY_PATH",
)


def test_bare_config_has_no_card_collaborators_and_production_config_builds_them_per_tick(tmp_path, monkeypatch):
    """Reproduction: ReplicationControllerConfig() alone leaves the four collaborators empty
    (card_enabled false); the production entry point now fills them from the environment."""
    from services.research.alpha_replication import replication_controller as rc

    bare = ReplicationControllerConfig(data_dir=tmp_path)
    assert (bare.card_registrar, bare.card_matcher, bare.demands_provider, bare.dataset_resolver) == (None,) * 4
    assert bare.card_path_status == {"enabled": False, "reason": "card_path_not_wired"}
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path))
    for name in CARD_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + "_FILE", raising=False)
    monkeypatch.setenv("ALPHA_REPLICATION_CARD_ADMISSION_ENABLED", "1")
    config = rc.build_production_config()
    assert config.card_wiring_builder is not None
    status = rc.refresh_card_wiring(config)
    assert status["enabled"] is False and status["reason"].startswith("card_path_disabled:unconfigured:")
    assert "RESEARCH_GOVERNANCE_GATE_TOKEN" in status["reason"] and "PERSONA_API_URL" in status["missing"]
    assert config.card_registrar is None and config.dataset_resolver is None


def test_tick_publishes_the_card_path_reason_on_the_health_file_and_card_outage_never_stops_the_queue(tmp_path):
    from services.research.alpha_replication.card_production_wiring import CardWiring

    state, state_store = _state(tmp_path / "state.json")
    config = _config(tmp_path, seed_store_path=tmp_path / "none.jsonl", authority=FakeAuthority(),
                     admission_store=ReplicationAdmissionStore(tmp_path))
    config.card_wiring_builder = lambda: CardWiring(reason="card_path_disabled:unconfigured:PERSONA_API_URL",
                                                    missing=["PERSONA_API_URL"])
    result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert result["reconcile"]["card_path"] == {
        "enabled": False, "reason": "card_path_disabled:unconfigured:PERSONA_API_URL",
        "missing": ["PERSONA_API_URL"], "error": None,
        "held_drafts": 0, "held_by_missing_dataset": {}}
    assert state_store.load().reconcile["card_path"]["reason"].startswith("card_path_disabled")

    # Enabled wiring whose research owner is down: recorded on the health file, the tick still succeeds.
    def down(_tenant):
        raise RuntimeError("research owner unreachable")

    config.card_wiring_builder = lambda: CardWiring(
        registrar=mock.Mock(proposer_id="a", gate_id="b"), matcher=lambda e, d: True, demands_provider=down,
        dataset_resolver=lambda b: None)
    with mock.patch("services.research.alpha_replication.replication_controller._list_card_admission_drafts",
                    return_value=[]):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    card = result["reconcile"]["card_path"]
    assert card["enabled"] is True and card["error"].startswith("card_admission_unavailable:RuntimeError")


def test_card_switch_unset_means_no_registry_draft_request_from_the_production_entry_point(tmp_path, monkeypatch):
    """Switch default off: all other wiring present, the production tick makes no draft request."""
    from services.research.alpha_replication import replication_controller as rc
    from services.research.alpha_replication.card_production_wiring import CardWiring

    monkeypatch.delenv("ALPHA_REPLICATION_CARD_ADMISSION_ENABLED", raising=False)
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path))
    config = rc.build_production_config()
    config.seed_store_path = tmp_path / "none.jsonl"
    config.authority = FakeAuthority()
    config.card_wiring_builder = lambda: CardWiring(
        registrar=mock.Mock(proposer_id="a", gate_id="b"), matcher=lambda e, d: True,
        demands_provider=lambda t: [], dataset_resolver=lambda b: None)
    state, state_store = _state(tmp_path / "state.json")
    requested = []
    with mock.patch("urllib.request.urlopen", side_effect=lambda req, **k: requested.append(req.full_url)):
        result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert not [u for u in requested if "strategy-specs" in u]
    card = result["reconcile"]["card_path"]
    assert card["enabled"] is False and card["reason"] == "card_path_disabled"


def test_card_read_is_paged_capped_and_never_a_whole_table_list(tmp_path):
    from services.research.alpha_replication import replication_controller as rc

    config = ReplicationControllerConfig(data_dir=tmp_path, registry_url="http://registry.test")
    urls, sizes = [], []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        n = len(urls)
        body = json.dumps({"items": [{"entry": {"registry_id": f"r{n}-{i}"}} for i in range(20)],
                           "next_page_token": f"r{n}-19"}).encode()
        sizes.append(len(body))
        return mock.MagicMock(__enter__=lambda s: mock.Mock(read=lambda: body), __exit__=lambda *a: False)

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        entries = rc._list_card_admission_drafts(config, "tenant-a")
    assert len(urls) == rc.CARD_ADMISSION_MAX_PAGES_PER_TICK and len(entries) == 60
    assert all("view=card_admission_drafts" in u and "page_size=20" in u and "tenant_id=tenant-a" in u for u in urls)
    assert not any(u.endswith("artifact_state=draft") for u in urls)
    assert sum(sizes) < 100_000
    assert config.card_draft_cursor == "r3-19"  # next tick resumes where this one stopped


def _write_seed_store(path: Path, *, target_bytes: int) -> int:
    """Same-shape seed store of at least ``target_bytes``; returns the distinct source_id count."""
    filler = "x" * 900
    lines, size, n = [], 0, 0
    while size < target_bytes:
        line = json.dumps({"source_id": f"src-{n % 5000}", "seed_id": f"seed-{n}", "text": filler}) + "\n"
        lines.append(line)
        size += len(line)
        n += 1
    path.write_text("".join(lines), encoding="utf-8")
    return min(n, 5000)


def test_tick_does_not_reparse_unchanged_30mb_seed_store_and_keeps_other_fields(tmp_path) -> None:
    seed_path = tmp_path / "distill_seeds.jsonl"
    distinct = _write_seed_store(seed_path, target_bytes=30 * 1024 * 1024)
    size = seed_path.stat().st_size
    assert size >= 30 * 1024 * 1024
    config = _config(tmp_path, seed_store_path=seed_path, authority=FakeAuthority())
    state_store = ControllerStateStore(tmp_path / "state.json")
    state = ControllerState(controller_id="c", controller_name="alpha-replication-controller", tenant_id="tenant-a",
                            environment="dev", deployment={"git_sha": "t"})

    results = []
    for _ in range(3):
        results.append(run_controller_tick(config=config, state=state, store=state_store, writer=None))

    assert config.seed_lineage.bytes_parsed == size  # first tick only; ticks 2 and 3 parse nothing
    assert [r["desired_state"] for r in results] == [{
        "approved_spec_count": 0, "strategy_spec_ids": [], "tenant_id": "tenant-a",
        "seed_lineage_count": distinct,
    }] * 3

    # A grown store costs only the appended bytes.
    appended = json.dumps({"source_id": "brand-new", "seed_id": "s"}) + "\n" + json.dumps({"source_id": "src-1"}) + "\n"
    with seed_path.open("a", encoding="utf-8") as handle:
        handle.write(appended)
    result = run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert config.seed_lineage.bytes_parsed == size + len(appended.encode())
    assert result["desired_state"]["seed_lineage_count"] == distinct + 1


def test_seed_lineage_counter_handles_partial_line_replacement_missing_and_bad_json(tmp_path) -> None:
    path = tmp_path / "seeds.jsonl"
    counter = SeedLineageCounter()
    assert counter.count(path) == 0
    path.write_text('{"source_id": "a"}\n\n{"source_id": " "}\n{"other": 1}\n{"source_id": "b"}', encoding="utf-8")
    assert counter.count(path) == 2  # unterminated last line is counted
    parsed = counter.bytes_parsed
    with path.open("a", encoding="utf-8") as handle:
        handle.write('\n{"source_id": "c"}\n')
    assert counter.count(path) == 3
    # only the previously unterminated line plus the new bytes were read again
    assert counter.bytes_parsed - parsed == len('{"source_id": "b"}\n{"source_id": "c"}\n')
    # replaced (new inode) and truncated stores are recounted from the start
    replacement = tmp_path / "new.jsonl"
    replacement.write_text('{"source_id": "z"}\n', encoding="utf-8")
    replacement.replace(path)
    assert counter.count(path) == 1
    path.write_text("", encoding="utf-8")
    assert counter.count(path) == 0
    path.unlink()
    assert counter.count(path) == 0
    path.write_text('{"source_id": "a"}\nnot json\n', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        counter.count(path)


def test_tick_fails_closed_on_malformed_seed_store(tmp_path) -> None:
    seed_path = tmp_path / "seeds.jsonl"
    seed_path.write_text("not json\n", encoding="utf-8")
    config = _config(tmp_path, seed_store_path=seed_path, authority=FakeAuthority())
    state_store = ControllerStateStore(tmp_path / "state.json")
    state = ControllerState(controller_id="c", controller_name="alpha-replication-controller", tenant_id="tenant-a",
                            environment="dev", deployment={"git_sha": "t"})
    with pytest.raises(RuntimeError, match="discovery trigger store for lineage"):
        run_controller_tick(config=config, state=state, store=state_store, writer=None)


# --- market-evaluation concurrency contract (RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212) ---------------------------
# One whole-market allocation at a time in the worker: every template scheduler step and every card readiness load
# holds MARKET_EVALUATION_LOCK (card gate evaluations already did).


def _wrapped_scheduler(tmp_path, monkeypatch, boundary_builder, probe=lambda: (100 * 1024**2, 1024 * 1024**2)):
    """The real template scheduler as ``start_template_evaluation`` wraps it, without its background thread."""
    from services.research.alpha_templates import schedule

    scheduler = schedule.TemplateEvaluationScheduler(
        schedule.ScheduleConfig(data_dir=tmp_path / "template-evaluation"), registry_service_factory=lambda: None,
        research_store_factory=lambda path: None, boundary_builder=boundary_builder)
    scheduler.run_forever = lambda stop, log: None
    monkeypatch.setattr(schedule, "build_production_scheduler", lambda data_dir: scheduler)
    monkeypatch.delenv("ALPHA_TEMPLATE_EVAL_ENABLED", raising=False)
    assert replication_controller.start_template_evaluation(mock.Mock(data_dir=tmp_path, memory_probe=probe)) is not None
    return scheduler


def _readiness(resolver):
    config = mock.Mock(memory_probe=lambda: (100 * 1024**2, 1024 * 1024**2), dataset_resolver=resolver)
    return replication_controller.card_evaluation_readiness(config)


@pytest.mark.parametrize("outcome", ["refused", "failed"])
def test_template_due_check_holds_the_market_lock_and_releases_it(tmp_path, monkeypatch, outcome):
    held: list[bool] = []

    def boundary(**_kwargs):
        held.append(MARKET_EVALUATION_LOCK.locked())
        if outcome == "failed":
            raise OSError("store unreadable")
        raise governed.GovernedMarketDatasetError("daily_bars_store_missing", "none")

    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, boundary)
    if outcome == "failed":
        with pytest.raises(OSError):
            scheduler.step()
    else:
        assert scheduler.step()["action"] == "governed_data_refused"
    assert held == [True]  # the boundary read happens before any batch and used to run unlocked
    assert not MARKET_EVALUATION_LOCK.locked()


@pytest.mark.parametrize("fails", [False, True])
def test_card_readiness_holds_the_market_lock_for_the_dataset_load(fails):
    held: list[bool] = []

    def resolver(_binding):
        held.append(MARKET_EVALUATION_LOCK.locked())
        if fails:
            raise RuntimeError("store unreadable")
        return {"records": [1]}

    reason = _readiness(resolver)({}, {})
    assert (reason is not None and reason.startswith("evaluation_data_unavailable:")) if fails else reason is None
    assert held == [True] and not MARKET_EVALUATION_LOCK.locked()


def test_template_step_waits_for_a_card_load_so_at_most_one_market_read_runs(tmp_path, monkeypatch):
    loading, release, boundary_read = threading.Event(), threading.Event(), threading.Event()

    def resolver(_binding):
        loading.set()
        assert release.wait(5)
        return {"records": [1]}

    def boundary(**_kwargs):
        boundary_read.set()
        raise governed.GovernedMarketDatasetError("daily_bars_store_missing", "none")

    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, boundary)
    card = threading.Thread(target=_readiness(resolver), args=({}, {}))
    template = threading.Thread(target=scheduler.step)
    card.start()
    assert loading.wait(5)
    template.start()
    assert not boundary_read.wait(0.2)
    release.set()
    card.join(5)
    template.join(5)
    assert boundary_read.is_set() and not MARKET_EVALUATION_LOCK.locked()


def test_card_readiness_is_deferred_without_loading_while_a_template_step_runs():
    resolver = mock.Mock()
    with MARKET_EVALUATION_LOCK:
        assert _readiness(resolver)({}, {}) == TEMPLATE_BATCH_RUNNING_REASON
    resolver.assert_not_called()


def test_failed_and_successful_ticks_leave_the_market_lock_free(tmp_path):
    seed_path = tmp_path / "seeds.jsonl"
    seed_path.write_text("not json\n", encoding="utf-8")
    config = _config(tmp_path, seed_store_path=seed_path, authority=FakeAuthority())
    state_store = ControllerStateStore(tmp_path / "state.json")
    state = ControllerState(controller_id="c", controller_name="alpha-replication-controller", tenant_id="tenant-a",
                            environment="dev", deployment={"git_sha": "t"})
    with pytest.raises(RuntimeError):
        run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert not MARKET_EVALUATION_LOCK.locked()
    seed_path.write_text('{"source_id": "a"}\n', encoding="utf-8")
    assert run_controller_tick(config=config, state=state, store=state_store, writer=None)
    assert not MARKET_EVALUATION_LOCK.locked()


# --- retained memory: a memory-deferred card starts in a replaced process image ----------------------------------
# One card evaluation, dataset load or template batch leaves 360-700 MiB resident (measured, backtest stack and
# allocator arenas), above the unchanged 281 MiB start line at the 1024 MiB cap, so a long-lived image could never
# start a second card. The controller re-execs itself between ticks; everything it needs is on disk.

_OVER_MEMORY = "market_evaluation_over_memory:709439488+671088640:1073741824"


def _reset_image():
    """What a fresh process image starts with."""
    replication_controller.MARKET_WORK_DONE.clear()
    replication_controller.TEMPLATE_WAITING.clear()
    replication_controller.TEMPLATE_STEP_DONE.clear()
    MARKET_READ_REFUSED.clear()
    MARKET_READ_RETENTION_PENDING.clear()
    CARD_MARKET_READ.clear()
    os.environ.pop(replication_controller._REPLACED_FOR_REFUSED_READ_ENV, None)
    os.environ.pop(replication_controller._TEMPLATE_TURN_ENV, None)


@pytest.fixture(autouse=True)
def _no_leaked_image_state():
    _reset_image()
    yield
    _reset_image()


@pytest.fixture
def fresh_image():
    def reset():
        _reset_image()

    reset()
    yield replication_controller.MARKET_WORK_DONE
    reset()


def _tick(*, deferred=(), admissions=(), card_evaluations=0):
    return {"reconcile": {"deferred": [{"reason": r} for r in deferred], "card_evaluations": card_evaluations,
                          "card_admissions": [{"status": "deferred", "reason": r} for r in admissions]}}


def test_a_fresh_image_never_asks_to_be_replaced_for_its_own_memory_shortfall(fresh_image):
    assert not replication_controller.card_blocked_by_retained_memory(_tick(deferred=[_OVER_MEMORY]))
    assert not replication_controller.card_blocked_by_retained_memory(_tick(admissions=[_OVER_MEMORY]))
    with mock.patch.object(replication_controller.os, "execv") as execv:
        replication_controller.replace_process_image_for_card(_tick(deferred=[_OVER_MEMORY]))
    execv.assert_not_called()


@pytest.mark.parametrize("work", ["card_evaluation", "dataset_load", "template_batch"])
@pytest.mark.parametrize("where", ["queued_card", "admission"])
def test_memory_deferral_after_market_work_replaces_the_image_once_with_the_same_command(fresh_image, work, where):
    if work == "card_evaluation":
        assert not replication_controller.card_blocked_by_retained_memory(_tick(card_evaluations=1))
    elif work == "dataset_load":
        assert _readiness(lambda _b: {"records": [1]})({}, {}) is None
    else:
        fresh_image.set()  # set by the wrapped template ``_run_batch`` (covered below)
    tick = _tick(deferred=[_OVER_MEMORY]) if where == "queued_card" else _tick(admissions=[_OVER_MEMORY])
    assert replication_controller.card_blocked_by_retained_memory(tick)
    with mock.patch.object(replication_controller.os, "execv") as execv:
        replication_controller.replace_process_image_for_card(tick)
    execv.assert_called_once_with(sys.executable, sys.orig_argv)
    assert not MARKET_EVALUATION_LOCK.locked()


@pytest.mark.parametrize("reason", [TEMPLATE_BATCH_RUNNING_REASON, "evaluation_data_unavailable:x", "store_down"])
def test_only_a_memory_deferral_replaces_the_image(fresh_image, reason):
    fresh_image.set()
    with mock.patch.object(replication_controller.os, "execv") as execv:
        replication_controller.replace_process_image_for_card(_tick(deferred=[reason], admissions=[reason]))
        replication_controller.replace_process_image_for_card(_tick())
    execv.assert_not_called()


def test_the_image_is_not_replaced_while_a_template_step_holds_the_market_lock(fresh_image):
    fresh_image.set()
    with mock.patch.object(replication_controller.os, "execv") as execv, MARKET_EVALUATION_LOCK:
        replication_controller.replace_process_image_for_card(_tick(deferred=[_OVER_MEMORY]))
    execv.assert_not_called()


def test_a_failed_exec_keeps_the_controller_running_and_frees_the_lock(fresh_image, capsys):
    fresh_image.set()
    with mock.patch.object(replication_controller.os, "execv", side_effect=OSError("no exec")):
        replication_controller.replace_process_image_for_card(_tick(deferred=[_OVER_MEMORY]))
    assert "alpha_replication_process_replace_failed OSError" in capsys.readouterr().err
    assert not MARKET_EVALUATION_LOCK.locked()


def test_a_refused_or_failed_dataset_load_is_not_market_work(fresh_image):
    def down(_binding):
        raise RuntimeError("store unreadable")

    assert _readiness(down)({}, {}).startswith("evaluation_data_unavailable:")
    config = mock.Mock(memory_probe=lambda: (700 * 1024**2, 1024 * 1024**2), dataset_resolver=lambda b: {"records": [1]})
    assert replication_controller.card_evaluation_readiness(config)({}, {}).startswith("market_evaluation_over_memory:")
    assert not fresh_image.is_set() and not MARKET_READ_REFUSED.is_set()  # nothing loaded left heap behind


@pytest.mark.parametrize("retains", [True, False])
def test_a_template_batch_that_fails_after_its_read_is_remembered_only_if_the_guard_closed(
        tmp_path, monkeypatch, fresh_image, retains):
    image = {"rss": 100 * 1024**2}

    def batch(*_args):
        image["rss"] = (700 if retains else 100) * 1024**2
        raise RuntimeError("batch failed after the read")

    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, lambda **kw: None,
                                   probe=lambda: (image["rss"], 1024 * 1024**2))
    scheduler._run_batch = batch
    replication_controller.start_template_evaluation(
        mock.Mock(data_dir=tmp_path, memory_probe=lambda: (image["rss"], 1024 * 1024**2)))  # wraps the mock batch
    with pytest.raises(RuntimeError):
        scheduler._run_batch(None, None, None)
    assert MARKET_READ_REFUSED.is_set() is retains
    assert not fresh_image.is_set() and not MARKET_EVALUATION_LOCK.locked()


def test_a_finished_template_batch_is_market_work_and_a_due_check_is_not(tmp_path, monkeypatch, fresh_image):
    probe = lambda: (100 * 1024**2, 1024 * 1024**2)  # noqa: E731
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, lambda **kw: None)
    scheduler._due = mock.Mock(wraps=lambda *a, **k: (False, "not_due", None))
    scheduler._run_batch = mock.Mock(return_value={"action": "batch_evaluated"})
    replication_controller.start_template_evaluation(mock.Mock(data_dir=tmp_path, memory_probe=probe))  # wraps the two mocks
    scheduler._due(None, None)
    assert not fresh_image.is_set()
    scheduler._run_batch(None, None, None)
    assert fresh_image.is_set() and not MARKET_EVALUATION_LOCK.locked()


def test_the_image_really_is_replaced_in_place_and_resumes_from_disk(tmp_path):
    """No mock: a first image re-execs itself with the original argv; the second image (same PID) runs on."""
    script = tmp_path / "image.py"
    script.write_text(
        "import os, sys\n"
        "from services.research.alpha_replication import replication_controller as rc\n"
        "marker = os.path.join(os.path.dirname(__file__), 'state')\n"
        "if os.path.exists(marker):\n"
        "    print('second', os.getpid(), open(marker).read(), flush=True); sys.exit(0)\n"
        "open(marker, 'w').write('queue-on-disk')\n"
        "rc.MARKET_WORK_DONE.set()\n"
        "print('first', os.getpid(), flush=True)\n"
        "rc.replace_process_image_for_card({'reconcile': {'deferred': [{'reason': 'market_evaluation_over_memory:1+2:3'}]}})\n"
        "print('not replaced', flush=True); sys.exit(3)\n", encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": str(replication_controller.REPO_ROOT)})
    lines = done.stdout.splitlines()
    assert done.returncode == 0, done.stderr
    assert lines[0].startswith("first ") and lines[1] == "alpha_replication_process_replaced reason=card_memory_deferred_after_market_work"
    assert lines[2].split()[0] == "second" and lines[2].split()[1] == lines[0].split()[1]  # same PID
    assert lines[2].endswith("queue-on-disk") and "not replaced" not in done.stdout


# --- template reads and card turns: retention without an exception, and a card that ran before a template read ----

_MIB = 1024 ** 2


def _boundary_that_retains(image, mib, reads):
    def build(**_kwargs):
        reads.append(MARKET_EVALUATION_LOCK.locked())
        image["rss"] = mib * _MIB
        return SimpleNamespace(window_end="2026-12-09")

    return build


def _completed_cycle(scheduler, *, days_ago, cycle=None):
    from services.research.alpha_templates import schedule

    now = datetime(2026, 12, 12, 6, tzinfo=timezone.utc)
    scheduler._clock = lambda: now
    scheduler.save_state({"schema": schedule.SCHEMA, "cycle": cycle, "last_check": None, "last_completed": {
        "started_at": (now - timedelta(days=days_ago)).isoformat(), "window_end": "2026-12-09"}})


def _card_image(image):
    return mock.Mock(memory_probe=lambda: (image["rss"], 1024 * _MIB), dataset_resolver=lambda _b: {"records": [1]})


def test_a_due_check_that_keeps_its_read_and_finds_nothing_to_do_lets_the_next_card_start(tmp_path, monkeypatch):
    image, reads = {"rss": 100 * _MIB}, []
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, _boundary_that_retains(image, 350, reads),
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    _completed_cycle(scheduler, days_ago=30)
    assert scheduler.step()["reason"].startswith("no_new_trading_day") and reads == [True]
    assert MARKET_READ_REFUSED.is_set()
    reason = replication_controller.card_evaluation_readiness(_card_image(image))({}, {})
    assert reason.startswith("market_evaluation_over_memory:")
    with mock.patch.object(replication_controller.os, "execv") as execv:
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason]))
    execv.assert_called_once_with(sys.executable, sys.orig_argv)
    assert replication_controller._TEMPLATE_TURN_ENV not in os.environ  # the card goes first in the new image


def test_a_weekly_limit_check_reads_nothing_and_asks_for_no_replacement(tmp_path, monkeypatch):
    for card_ran, rss in ((False, 100), (True, 700)):
        _reset_image()
        image, reads = {"rss": rss * _MIB}, []
        scheduler = _wrapped_scheduler(tmp_path, monkeypatch, _boundary_that_retains(image, 350, reads),
                                       probe=lambda: (image["rss"], 1024 * _MIB))
        _completed_cycle(scheduler, days_ago=1)
        if card_ran:
            CARD_MARKET_READ.set()
        assert scheduler.step()["reason"].startswith("weekly_limit:")
        assert reads == [] and not replication_controller.TEMPLATE_WAITING.is_set()
        assert not MARKET_READ_REFUSED.is_set()


@pytest.mark.parametrize("probe_result", [
    (282 * _MIB, 1024 * _MIB),
    (None, 1024 * _MIB),
    (100 * _MIB, None),
    (None, None),
])
def test_weekly_limit_no_read_on_high_or_unreadable_rss_never_marks_refused_or_replaces(
        tmp_path, monkeypatch, probe_result):
    """A ``weekly_limit`` check reads no boundary; even on high (282 MiB) or unreadable RSS/limit it must never
    mark ``MARKET_READ_REFUSED`` or trigger ``replace_process_image_for_card`` (including after 900 s)."""
    reads: list[bool] = []
    resolver_calls = 0
    clock = {"now": 0.0}
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def counting_resolver(_binding: Any) -> dict[str, Any]:
        nonlocal resolver_calls
        resolver_calls += 1
        return {"records": [1]}

    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, _boundary_that_retains({"rss": 0}, 350, reads),
                                   probe=lambda: probe_result)
    _completed_cycle(scheduler, days_ago=1)
    config = mock.Mock(memory_probe=lambda: probe_result, dataset_resolver=counting_resolver)

    with mock.patch.object(replication_controller.os, "execv") as execv:
        for step in range(2):
            if step == 1:
                clock["now"] += replication_controller.REFUSED_READ_REPLACE_SECONDS + 100.0
            reason = replication_controller.card_evaluation_readiness(config)({}, {})
            assert reason.startswith("market_evaluation_over_memory:")
            outcome = scheduler.step()
            assert outcome["action"] == "not_due" and outcome["reason"].startswith("weekly_limit:")
            assert reads == [] and resolver_calls == 0
            assert not MARKET_READ_REFUSED.is_set()
            assert not replication_controller.MARKET_WORK_DONE.is_set()
            assert not CARD_MARKET_READ.is_set()
            assert not replication_controller.TEMPLATE_WAITING.is_set()
            replication_controller.replace_process_image_for_card(_tick(admissions=[reason]))
            replication_controller.replace_process_image_for_card(_tick(deferred=[reason]))
        execv.assert_not_called()
    assert not MARKET_EVALUATION_LOCK.locked()


@pytest.mark.parametrize("cycle", [None, {
    "cycle_id": "c1", "window_end": "2026-12-09", "done_batches": [], "batches": [{"index": 0}]}])
def test_a_template_step_does_not_read_or_evaluate_on_top_of_card_memory(tmp_path, monkeypatch, cycle):
    """A card evaluation left 700 MiB: neither the due check's boundary read nor a resumed cycle's batch may start."""
    image, reads = {"rss": 700 * _MIB}, []
    batch = mock.Mock()
    from services.research.alpha_templates import schedule

    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", batch)
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, _boundary_that_retains(image, 750, reads),
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    _completed_cycle(scheduler, days_ago=30, cycle=cycle)
    CARD_MARKET_READ.set()
    replication_controller.MARKET_WORK_DONE.set()
    outcome = scheduler.step()
    assert outcome["action"] == "governed_data_refused"
    assert outcome["reason"].startswith("market_evaluation_over_memory:")
    assert reads == [] and batch.call_count == 0 and scheduler.load_state()["cycle"] == cycle
    assert not MARKET_EVALUATION_LOCK.locked()
    with mock.patch.object(replication_controller.os, "execv") as execv:
        replication_controller.replace_process_image_for_card(_tick())  # no card is waiting: the templates are
    execv.assert_called_once_with(sys.executable, sys.orig_argv)
    assert os.environ[replication_controller._TEMPLATE_TURN_ENV] == "1"


def test_memory_the_template_itself_retains_does_not_stop_its_due_cycle(tmp_path, monkeypatch):
    image, reads = {"rss": 100 * _MIB}, []
    from services.research.alpha_templates import schedule

    batch = mock.Mock(return_value={"action": "batch_evaluated"})
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", batch)
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_start_cycle",
                        lambda self, state, boundary, now: {"done_batches": [], "batches": [{"index": 0}]})
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, _boundary_that_retains(image, 350, reads),
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    _completed_cycle(scheduler, days_ago=30)
    scheduler._boundary_builder = lambda **kw: SimpleNamespace(window_end="2026-12-10", rss=image.update(rss=350 * _MIB))
    assert scheduler.step() == {"action": "batch_evaluated"}
    assert batch.call_count == 1 and not replication_controller.TEMPLATE_WAITING.is_set()


@pytest.mark.parametrize("rss_mib,admitted", [(61, True), (281, True), (282, False)])
def test_the_reserve_is_template_searchs_cold_reserve_under_the_1024_mib_limit(rss_mib, admitted):
    """A real 60-symbol card needs more than the 448 MiB per-evaluation increment: every check of this worker
    reserves ``SEARCH_COLD_BYTES``. An idle worker (61 MiB) passes."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication.revalidation_worker import memory_refusal

    assert tds.SEARCH_COLD_BYTES == 640 * _MIB
    reason = memory_refusal(lambda: (rss_mib * _MIB, 1024 * _MIB))
    assert reason == (None if admitted else
                      f"market_evaluation_over_memory:{282 * _MIB}+{640 * _MIB}:{1024 * _MIB}")


def test_a_complete_template_cycle_is_not_stopped_by_the_larger_reserve(tmp_path, monkeypatch):
    """No card has read the market: what the template batches retain, above the 281 MiB start line, stops nothing."""
    from services.research.alpha_templates import schedule

    image, batches = {"rss": 61 * _MIB}, 18

    def run_batch(self, state, cycle, batch):
        image["rss"] = 500 * _MIB  # retained by the batch itself
        cycle["done_batches"].append(batch["index"])
        self.save_state(state)
        return {"action": "batch_evaluated"}

    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", run_batch)
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_finish",
                        lambda self, state, cycle, now: {"action": "cycle_completed"})
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, lambda **kw: None,
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    _completed_cycle(scheduler, days_ago=30, cycle={
        "cycle_id": "c1", "window_end": "2026-12-09", "done_batches": [],
        "batches": [{"index": i} for i in range(batches)]})
    state = scheduler.load_state()
    monkeypatch.setattr(scheduler, "load_state", lambda: state)
    actions = [scheduler.step()["action"] for _ in range(batches + 1)]
    assert actions == ["batch_evaluated"] * batches + ["cycle_completed"]
    assert not replication_controller.TEMPLATE_WAITING.is_set() and not MARKET_EVALUATION_LOCK.locked()


@pytest.mark.parametrize("template_turn", [False, True])
def test_the_card_gets_the_first_tick_unless_a_template_step_is_owed_a_turn(monkeypatch, template_turn):
    order: list[str] = []

    def start(_config):
        order.append("templates")
        replication_controller.TEMPLATE_STEP_DONE.set()
        return threading.Event()

    config = mock.Mock(max_ticks=2, interval_seconds=0, database_url=None)
    monkeypatch.setattr(replication_controller, "build_production_config", lambda: config)
    monkeypatch.setattr(replication_controller, "ControllerStateStore", mock.Mock())
    monkeypatch.setattr(replication_controller, "initialize_controller_state", mock.Mock())
    monkeypatch.setattr(replication_controller, "start_template_evaluation", start)
    monkeypatch.setattr(replication_controller, "run_controller_tick", lambda **kw: order.append("tick"))
    if template_turn:
        monkeypatch.setenv(replication_controller._TEMPLATE_TURN_ENV, "1")
    assert replication_controller.main() == 0
    assert order == (["templates", "tick", "tick"] if template_turn else ["tick", "templates", "tick"])
    assert replication_controller._TEMPLATE_TURN_ENV not in os.environ


@pytest.mark.parametrize("due", [False, True])
def test_a_template_turn_ends_after_a_finished_step_not_between_the_due_check_and_its_batch(tmp_path, monkeypatch, due):
    from services.research.alpha_templates import schedule

    batch_done_state: list[bool] = []
    boundary = SimpleNamespace(
        window_start="2025-01-01",
        window_end="2026-12-10" if due else "2026-12-09",
        snapshot_id="gmd-2026-12-10-aaaaaaaaaaaa",
        trade_days=500,
        liquidity={"2330.TW": 1.0},
    )

    def run_batch(self, state, cycle, batch):
        batch_done_state.append(replication_controller.TEMPLATE_STEP_DONE.is_set())
        return {"action": "batch_evaluated"}

    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", run_batch)
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_templates",
                        lambda self: [{"template_id": "t1", "scope": "time_series"}])
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, lambda **kw: boundary)
    _completed_cycle(scheduler, days_ago=30)
    outcome = scheduler.step()
    assert replication_controller.TEMPLATE_STEP_DONE.is_set()
    if due:
        assert outcome == {"action": "batch_evaluated"}
        assert batch_done_state == [False]  # still False between _due and _run_batch
    else:
        assert outcome["action"] == "not_due"
        assert batch_done_state == []


def test_template_step_signals_done_on_early_exits_and_failures_through_real_scheduler(tmp_path, monkeypatch):
    """Real wrapped scheduler.step() must signal TEMPLATE_STEP_DONE on early exits (due=True with _templates
    raising or returning []) and resumed no-batch completion, without entering _run_batch."""
    from services.research.alpha_templates import schedule

    boundary = SimpleNamespace(
        window_start="2025-01-01", window_end="2026-12-10",
        snapshot_id="gmd-2026-12-10-aaaaaaaaaaaa", trade_days=500, liquidity={"2330.TW": 1.0},
    )
    run_batch_mock = mock.Mock(return_value={"action": "batch_evaluated"})
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", run_batch_mock)

    # 1. due=True and _templates raises ("Registry unavailable")
    scheduler = _wrapped_scheduler(tmp_path / "c1", monkeypatch, lambda **kw: boundary)
    _completed_cycle(scheduler, days_ago=30)
    monkeypatch.setattr(scheduler, "_templates", mock.Mock(side_effect=RuntimeError("Registry unavailable")))
    with pytest.raises(RuntimeError, match="Registry unavailable"):
        scheduler.step()
    assert replication_controller.TEMPLATE_STEP_DONE.is_set()
    assert run_batch_mock.call_count == 0 and not MARKET_EVALUATION_LOCK.locked()

    # 2. due=True and _templates returns [] -> cycle_completed with no _run_batch
    scheduler = _wrapped_scheduler(tmp_path / "c2", monkeypatch, lambda **kw: boundary)
    _completed_cycle(scheduler, days_ago=30)
    monkeypatch.setattr(scheduler, "_templates", lambda: [])
    assert scheduler.step()["action"] == "cycle_completed"
    assert replication_controller.TEMPLATE_STEP_DONE.is_set()
    assert run_batch_mock.call_count == 0 and not MARKET_EVALUATION_LOCK.locked()

    # 3. Resumed cycle with all batches done -> _finish -> cycle_completed
    scheduler = _wrapped_scheduler(tmp_path / "c3", monkeypatch, lambda **kw: boundary)
    _completed_cycle(scheduler, days_ago=30, cycle={
        "cycle_id": "c-done", "status": "running", "started_at": "2026-12-01T00:00:00Z",
        "window_end": "2026-12-09", "governed_snapshot_id": "gmd-2026-12-09-0000",
        "batches": [{"index": 0}], "done_batches": [0],
        "evaluated_count": 0, "symbols": ["2330.TW"], "skipped_cross_sectional": {},
    })
    assert scheduler.step()["action"] == "cycle_completed"
    assert replication_controller.TEMPLATE_STEP_DONE.is_set()
    assert run_batch_mock.call_count == 0 and not MARKET_EVALUATION_LOCK.locked()

    # 4. load_state fails before _due/_run_batch
    scheduler = _wrapped_scheduler(tmp_path / "c4", monkeypatch, lambda **kw: boundary)
    monkeypatch.setattr(scheduler, "load_state", mock.Mock(side_effect=ValueError("corrupt state")))
    with pytest.raises(ValueError, match="corrupt state"):
        scheduler.step()
    assert replication_controller.TEMPLATE_STEP_DONE.is_set() and not MARKET_EVALUATION_LOCK.locked()


def test_template_turn_wait_refreshes_health_file_and_wakes_on_failed_real_scheduler_step(tmp_path, monkeypatch):
    """During a template-turn wait after exec, controller_state.json stays fresh inside the compose 240 s
    health window, and a failed real scheduler step wakes main() immediately instead of waiting 300 s / 3600 s."""
    state_path = tmp_path / "controller_state.json"
    store = ControllerStateStore(state_path)
    state = ControllerState(controller_id="c", controller_name="alpha-replication-controller",
                            tenant_id="tenant-a", environment="dev", deployment={"git_sha": "t"})
    store.save(state)
    stale_time = 1_000_000.0
    os.utime(state_path, (stale_time, stale_time))

    clock = [0.0]
    wait_timeouts: list[float] = []
    save_times: list[float] = []
    real_save = store.save

    def spying_save(s: ControllerState) -> None:
        save_times.append(clock[0])
        real_save(s)

    def fake_wait(timeout: float | None = None) -> bool:
        assert timeout is not None
        wait_timeouts.append(timeout)
        clock[0] += timeout
        return False

    monkeypatch.setattr(store, "save", spying_save)
    monkeypatch.setattr(replication_controller, "TEMPLATE_TURN_WAIT_SECONDS", 300)
    config = mock.Mock(evaluation_heartbeat_seconds=60.0)
    with (
        mock.patch.object(replication_controller.time, "monotonic", lambda: clock[0]),
        mock.patch.object(replication_controller.TEMPLATE_STEP_DONE, "wait", side_effect=fake_wait),
    ):
        assert replication_controller._wait_for_template_turn(config, state, store) is False
    assert save_times == [0.0, 60.0, 120.0, 180.0, 240.0, 300.0]
    assert wait_timeouts == [60.0, 60.0, 60.0, 60.0, 60.0]
    assert state_path.stat().st_mtime > stale_time

    # End-to-end main() with real scheduler thread (check_seconds=3600), due=True, _templates raising:
    from services.research.alpha_templates import schedule

    boundary = SimpleNamespace(
        window_start="2025-01-01", window_end="2026-12-10",
        snapshot_id="gmd-2026-12-10-aaaaaaaaaaaa", trade_days=500, liquidity={"2330.TW": 1.0},
    )
    real_scheduler = schedule.TemplateEvaluationScheduler(
        schedule.ScheduleConfig(data_dir=tmp_path / "tpl", check_seconds=3600),
        registry_service_factory=lambda: None,
        research_store_factory=lambda path: None,
        boundary_builder=lambda **kw: boundary,
    )
    _completed_cycle(real_scheduler, days_ago=30)
    monkeypatch.setattr(real_scheduler, "_templates", mock.Mock(side_effect=RuntimeError("Registry unavailable")))
    monkeypatch.setattr(schedule, "build_production_scheduler", lambda data_dir: real_scheduler)
    monkeypatch.delenv("ALPHA_TEMPLATE_EVAL_ENABLED", raising=False)
    monkeypatch.setattr(replication_controller, "TEMPLATE_TURN_WAIT_SECONDS", 300)

    captured_stop: list[threading.Event] = []
    real_start = replication_controller.start_template_evaluation

    def capture_start(cfg: Any) -> Any:
        stop = real_start(cfg)
        if stop is not None:
            captured_stop.append(stop)
        return stop

    tick_calls: list[int] = []
    main_cfg = ReplicationControllerConfig(
        database_url="", registry_url="http://registry.invalid", interval_seconds=0, max_ticks=1,
        data_dir=tmp_path / "data", state_path=tmp_path / "main_state.json",
        seed_store_path=tmp_path / "seeds.jsonl", authority=FakeAuthority(),
        admission_store=ReplicationAdmissionStore(tmp_path / "data"),
    )
    main_cfg.database_url = None
    main_cfg.memory_probe = lambda: (100 * _MIB, 1024 * _MIB)
    monkeypatch.setattr(replication_controller, "build_production_config", lambda: main_cfg)
    monkeypatch.setattr(replication_controller, "start_template_evaluation", capture_start)
    monkeypatch.setattr(replication_controller, "run_controller_tick", lambda **kw: tick_calls.append(1) or {})
    monkeypatch.setenv(replication_controller._TEMPLATE_TURN_ENV, "1")

    wait_results: list[bool] = []
    real_wait = replication_controller._wait_for_template_turn

    def spying_wait_for_turn(cfg: Any, st: Any, str_store: Any) -> bool:
        woke = real_wait(cfg, st, str_store)
        wait_results.append(woke)
        return woke

    monkeypatch.setattr(replication_controller, "_wait_for_template_turn", spying_wait_for_turn)
    result: list[int] = []
    errors: list[BaseException] = []

    def run_main() -> None:
        try:
            result.append(replication_controller.main())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=run_main, daemon=True)
    t.start()
    try:
        t.join(timeout=10.0)
    finally:
        for ev in captured_stop:
            ev.set()
        if t.is_alive():
            t.join(timeout=2.0)
    assert not t.is_alive()
    assert errors == []
    assert result == [0]
    assert wait_results == [True]
    assert tick_calls == [1]
    assert replication_controller.TEMPLATE_STEP_DONE.is_set()


def test_timed_out_survivorship_read_excludes_template_and_card_reads_until_safe_and_recovers(tmp_path, monkeypatch):
    """A timed-out survivorship daemon still holds ``_SURVIVORSHIP_READ_SLOT`` after ``card_evaluation_readiness``
    returns and unlocks ``MARKET_EVALUATION_LOCK``. While in flight, competing template boundary/batch steps and
    card readiness loads must be excluded without unbounded waits (``weekly_limit`` still runs with 0 reads), and
    delayed RSS retention after the daemon exits must promote to ``MARKET_READ_REFUSED`` so throttled replacement
    recovers on the unchanged 90% / 640 MiB / 1024 MiB guard."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication import card_production_wiring as wiring
    from services.research.alpha_replication.revalidation_worker import (
        SURVIVORSHIP_READ_IN_FLIGHT_REASON,
        survivorship_read_in_flight,
    )
    from services.research.alpha_templates import schedule

    assert tds.SURVIVORSHIP_READ_TIMEOUT_SECONDS == 90.0
    image: dict[str, Any] = {"rss": 100 * _MIB, "delayed_rss": 350 * _MIB, "replaced": 0, "clock": 0.0}
    loader_calls = 0
    boundary_calls = 0
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stub_settled_dataset(**_kwargs: Any) -> dict[str, Any]:
        nonlocal loader_calls
        loader_calls += 1
        return {
            "dataset_id": "gmd-2026-12-09-bbbbbbbbbbbb",
            "records": [{
                "date": "2026-12-09",
                "instrument": "2330.TW",
                "close": 100.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "volume": 1000.0,
                "available_time": "2026-12-09T06:00:00Z",
            }],
        }

    def blocked_attest(_root: Any, sessions: list[str], **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        release.wait(5)
        image["rss"] = image["delayed_rss"]
        try:
            return {
                "schema_version": "survivorship_attestation.v1",
                "store": "daily_bars",
                "evidence_digest": "digest-1",
                "includes_delisted": True,
                "includes_suspended": True,
                "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
                "delisted": {"attested": True, "reasons": [], "gaps": []},
                "suspended": {"attested": True, "reasons": [], "gaps": []},
            }
        finally:
            finished.set()

    real_market_from_dataset = tds.market_from_dataset

    def short_timeout_market_from_dataset(dataset: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["timeout_seconds"] = 0.1
        return real_market_from_dataset(dataset, **kwargs)

    monkeypatch.setattr(governed, "load_settled_market_dataset", stub_settled_dataset)
    monkeypatch.setattr(tds, "attest_daily_bars_window", blocked_attest)
    monkeypatch.setattr(tds, "_corporate_action_halts",
                        lambda *a, **k: {"schema_version": "corporate_action_halts.v1", "status": "known", "windows": []})
    monkeypatch.setattr(tds, "market_from_dataset", short_timeout_market_from_dataset)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: image["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        image.update(rss=100 * _MIB, replaced=image["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", image["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        replication_controller.TEMPLATE_WAITING.clear()
        replication_controller.TEMPLATE_STEP_DONE.clear()
        MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver({governed.STORE_ROOT_ENV: str(tmp_path / "store")})
    use_healthy = {"enabled": False}

    def switched_resolver(binding: Any) -> dict[str, Any]:
        if use_healthy["enabled"]:
            return {"records": [1]}
        return real_resolver(binding)

    def counting_boundary(**_kwargs: Any) -> Any:
        nonlocal boundary_calls
        boundary_calls += 1
        return SimpleNamespace(window_end="2026-12-09")

    batch_mock = mock.Mock(return_value={"action": "batch_evaluated"})
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", batch_mock)
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, counting_boundary,
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    config = SimpleNamespace(memory_probe=lambda: (image["rss"], 1024 * _MIB), dataset_resolver=switched_resolver)
    readiness = replication_controller.card_evaluation_readiness(config)

    try:
        # 1. Tick 1 readiness times out at 0.1s while daemon still holds _SURVIVORSHIP_READ_SLOT.
        reason1 = readiness({}, {})
        assert reason1.startswith("evaluation_data_unavailable:GovernedMarketDatasetError:")
        assert "survivorship_read_timeout" in reason1
        assert entered.is_set()
        assert survivorship_read_in_flight()
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        # 2. While daemon is blocked: due check, resumed batch, and 2nd card readiness are excluded with 0 work;
        #    weekly_limit still runs with 0 boundary reads and no TEMPLATE_WAITING.
        _completed_cycle(scheduler, days_ago=30)
        due_outcome = scheduler.step()
        assert due_outcome["action"] == "governed_data_refused"
        assert SURVIVORSHIP_READ_IN_FLIGHT_REASON in due_outcome["reason"]
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        resumed_cycle = {"cycle_id": "c1", "window_end": "2026-12-09", "done_batches": [], "batches": [{"index": 0}]}
        _completed_cycle(scheduler, days_ago=30, cycle=resumed_cycle)
        replication_controller.TEMPLATE_STEP_DONE.clear()
        batch_outcome = scheduler.step()
        assert batch_outcome["action"] == "governed_data_refused"
        assert SURVIVORSHIP_READ_IN_FLIGHT_REASON in batch_outcome["reason"]
        assert batch_mock.call_count == 0
        assert scheduler.load_state()["cycle"] == resumed_cycle
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        _completed_cycle(scheduler, days_ago=1)
        weekly_outcome = scheduler.step()
        assert weekly_outcome["action"] == "not_due" and weekly_outcome["reason"].startswith("weekly_limit:")
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert not MARKET_READ_REFUSED.is_set()

        assert readiness({}, {}) == SURVIVORSHIP_READ_IN_FLIGHT_REASON
        assert loader_calls == 1
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason1]))
        assert image["replaced"] == 0

        # 3. Release daemon -> delayed RSS becomes 350 MiB, slot releases. Switch resolver to healthy.
        release.set()
        assert finished.wait(5)
        for _ in range(200):
            if not survivorship_read_in_flight():
                break
            time.sleep(0.01)
        else:
            pytest.fail("survivorship read slot remained held")
        use_healthy["enabled"] = True

        # 4. Next readiness detects 350 MiB > 281.6 MiB, promotes MARKET_READ_RETENTION_PENDING -> MARKET_READ_REFUSED.
        reason2 = readiness({}, {})
        assert reason2 == f"market_evaluation_over_memory:{350 * _MIB}+{640 * _MIB}:{1024 * _MIB}"
        assert MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()

        # 5. Image replacement recovers (sets refused-read throttle marker), and fresh image at 100 MiB succeeds.
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason2]))
        assert image["replaced"] == 1
        assert os.environ.get(replication_controller._REPLACED_FOR_REFUSED_READ_ENV) == "1"
        assert readiness({}, {}) is None
    finally:
        release.set()
        if entered.is_set():
            finished.wait(5)
            for _ in range(200):
                if not survivorship_read_in_flight():
                    break
                time.sleep(0.01)


def test_timed_out_corporate_action_read_excludes_template_and_card_reads_until_safe_and_recovers(tmp_path, monkeypatch):
    """A timed-out ``discovery-corporate-action-read`` (or ``price-adjustment-ca-read``) daemon leaves
    ``_SURVIVORSHIP_READ_SLOT`` free after ``card_evaluation_readiness`` returns and releases ``MARKET_EVALUATION_LOCK``.
    While alive, template boundary/batch steps and card readiness loads are excluded with 0 work (``weekly_limit``
    still runs with 0 reads), and delayed 350 MiB retention after exit promotes to ``MARKET_READ_REFUSED``."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication import card_production_wiring as wiring
    from services.research.alpha_replication.revalidation_worker import (
        CORPORATE_ACTION_READ_IN_FLIGHT_REASON,
        check_market_memory_or_in_flight,
        corporate_action_read_in_flight,
        survivorship_read_in_flight,
    )
    from services.research.alpha_templates import schedule

    assert tds.CORPORATE_ACTION_READ_TIMEOUT_SECONDS == 10.0
    image: dict[str, Any] = {"rss": 100 * _MIB, "delayed_rss": 350 * _MIB, "replaced": 0, "clock": 0.0}
    loader_calls = 0
    boundary_calls = 0
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stub_settled_dataset(**_kwargs: Any) -> dict[str, Any]:
        nonlocal loader_calls
        loader_calls += 1
        return {
            "dataset_id": "gmd-2026-12-09-bbbbbbbbbbbb",
            "records": [{
                "date": "2026-12-09",
                "instrument": "2330.TW",
                "close": 100.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "volume": 1000.0,
                "available_time": "2026-12-09T06:00:00Z",
            }],
        }

    def unattested_fast(_root: Any, sessions: list[str], **_kwargs: Any) -> dict[str, Any]:
        return {
            "schema_version": "survivorship_attestation.v1",
            "store": "daily_bars",
            "evidence_digest": "digest-ca-ctrl",
            "includes_delisted": False,
            "includes_suspended": False,
            "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
            "delisted": {"attested": False, "reasons": ["unattested"], "gaps": []},
            "suspended": {"attested": False, "reasons": ["unattested"], "gaps": []},
        }

    def blocked_read_ca(_root: Any, _symbols: Any, _start: str, _end: str, **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        try:
            release.wait(5)
            image["rss"] = image["delayed_rss"]
            return {"actions": [], "halt_windows": []}
        finally:
            finished.set()

    monkeypatch.setattr(governed, "load_settled_market_dataset", stub_settled_dataset)
    monkeypatch.setattr(tds, "attest_daily_bars_window", unattested_fast)
    monkeypatch.setattr(tds._corporate_action_halts, "__defaults__", (0.05,))
    monkeypatch.setattr("services.source_ingestion.corporate_action_reader.read_corporate_actions", blocked_read_ca)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: image["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        image.update(rss=100 * _MIB, replaced=image["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", image["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        replication_controller.TEMPLATE_WAITING.clear()
        replication_controller.TEMPLATE_STEP_DONE.clear()
        MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver({governed.STORE_ROOT_ENV: str(tmp_path / "store")})
    use_healthy = {"enabled": False}

    def switched_resolver(binding: Any) -> dict[str, Any]:
        if use_healthy["enabled"]:
            return {"records": [1]}
        return real_resolver(binding)

    def counting_boundary(**_kwargs: Any) -> Any:
        nonlocal boundary_calls
        boundary_calls += 1
        return SimpleNamespace(window_end="2026-12-09")

    batch_mock = mock.Mock(return_value={"action": "batch_evaluated"})
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", batch_mock)
    scheduler = _wrapped_scheduler(tmp_path, monkeypatch, counting_boundary,
                                   probe=lambda: (image["rss"], 1024 * _MIB))
    config = SimpleNamespace(memory_probe=lambda: (image["rss"], 1024 * _MIB), dataset_resolver=switched_resolver)
    readiness = replication_controller.card_evaluation_readiness(config)

    try:
        # 1. Tick 1 readiness fails attestation while discovery-corporate-action-read stays blocked.
        reason1 = readiness({}, {})
        assert reason1.startswith("evaluation_data_unavailable:GovernedMarketDatasetError:")
        assert entered.is_set()
        assert corporate_action_read_in_flight()
        assert not survivorship_read_in_flight()
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        # 2. While daemon is alive: due check, resumed batch, and 2nd card readiness are excluded with 0 work;
        #    weekly_limit still runs with 0 boundary reads and no TEMPLATE_WAITING.
        _completed_cycle(scheduler, days_ago=30)
        due_outcome = scheduler.step()
        assert due_outcome["action"] == "governed_data_refused"
        assert CORPORATE_ACTION_READ_IN_FLIGHT_REASON in due_outcome["reason"]
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        resumed_cycle = {"cycle_id": "c1", "window_end": "2026-12-09", "done_batches": [], "batches": [{"index": 0}]}
        _completed_cycle(scheduler, days_ago=30, cycle=resumed_cycle)
        replication_controller.TEMPLATE_STEP_DONE.clear()
        batch_outcome = scheduler.step()
        assert batch_outcome["action"] == "governed_data_refused"
        assert CORPORATE_ACTION_READ_IN_FLIGHT_REASON in batch_outcome["reason"]
        assert batch_mock.call_count == 0
        assert scheduler.load_state()["cycle"] == resumed_cycle
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        _completed_cycle(scheduler, days_ago=1)
        weekly_outcome = scheduler.step()
        assert weekly_outcome["action"] == "not_due" and weekly_outcome["reason"].startswith("weekly_limit:")
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert not MARKET_READ_REFUSED.is_set()

        assert readiness({}, {}) == CORPORATE_ACTION_READ_IN_FLIGHT_REASON
        assert loader_calls == 1
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason1]))
        assert image["replaced"] == 0

        # 3. Release daemon -> delayed RSS becomes 350 MiB, thread exits. Switch resolver to healthy.
        release.set()
        assert finished.wait(5)
        for _ in range(200):
            if not corporate_action_read_in_flight():
                break
            time.sleep(0.01)
        else:
            pytest.fail("corporate-action reader thread remained alive")
        use_healthy["enabled"] = True

        # 4. Next readiness detects 350 MiB > 281.6 MiB, promotes MARKET_READ_RETENTION_PENDING -> MARKET_READ_REFUSED.
        reason2 = readiness({}, {})
        assert reason2 == f"market_evaluation_over_memory:{350 * _MIB}+{640 * _MIB}:{1024 * _MIB}"
        assert MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()

        # 5. Image replacement recovers and fresh 100 MiB readiness passes.
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason2]))
        assert image["replaced"] == 1
        assert os.environ.get(replication_controller._REPLACED_FOR_REFUSED_READ_ENV) == "1"
        assert readiness({}, {}) is None

        # 6. Also covers price_adjustment.read_corporate_actions_for_window thread name.
        pa_entered = threading.Event()
        pa_release = threading.Event()

        def hold_pa() -> None:
            pa_entered.set()
            pa_release.wait(5)

        pa_thread = threading.Thread(target=hold_pa, name="price-adjustment-ca-read", daemon=True)
        pa_thread.start()
        try:
            assert pa_entered.wait(5)
            assert corporate_action_read_in_flight()
            assert check_market_memory_or_in_flight(lambda: (100 * _MIB, 1024 * _MIB)) == (
                CORPORATE_ACTION_READ_IN_FLIGHT_REASON
            )
        finally:
            pa_release.set()
            pa_thread.join(timeout=5)
        assert not corporate_action_read_in_flight()
    finally:
        release.set()
        if entered.is_set():
            finished.wait(5)
            for _ in range(200):
                if not corporate_action_read_in_flight():
                    break
                time.sleep(0.01)


def test_failed_daily_bars_read_excludes_template_and_card_reads_until_siblings_finish_and_recovers(
    tmp_path, monkeypatch
):
    """A partial failure in ``DailyBarsReader`` during ``card_evaluation_readiness`` leaves up to 3 sibling
    threads blocked after ``MARKET_EVALUATION_LOCK`` releases. While alive, template due/batch steps and card
    readiness loads are excluded with 0 work (``weekly_limit`` still runs with 0 reads), delayed 350 MiB
    retention promotes to ``MARKET_READ_REFUSED`` for throttled replacement, and 100 MiB controls proceed."""
    import pyarrow.parquet as pq
    from services.research import governed_market_dataset as governed
    from services.research.alpha_replication import card_production_wiring as wiring
    from services.research.alpha_replication.revalidation_worker import (
        DAILY_BARS_READ_IN_FLIGHT_REASON,
        daily_bars_read_in_flight,
    )
    from services.research.alpha_templates import schedule
    from services.research.tests.test_governed_market_dataset import build_store

    store_dir = tmp_path / "store"
    ds = build_store(store_dir, days=25)
    small_policy = governed.MarketPolicy(
        window_days=25, min_history_days=10, liquidity_days=5,
        min_liquidity_observations=3, min_median_traded_value=1_000_000.0,
    )
    monkeypatch.setattr(governed, "settled_market_policy", lambda: small_policy)

    image: dict[str, Any] = {
        "rss": 100 * _MIB,
        "delayed_rss": 350 * _MIB,
        "replaced": 0,
        "clock": 0.0,
        "armed": True,
        "blocked": 0,
    }
    loader_calls = 0
    boundary_calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4)
    entered = threading.Event()
    release = threading.Event()
    listing_targets = tuple(ds[:4])
    fail_day = listing_targets[0]

    orig_read_table = pq.read_table

    def guarded_read_table(path, *args, **kwargs):
        with lock:
            armed = image["armed"]
        if armed and any(d in str(path) for d in listing_targets):
            barrier.wait(5)
            if fail_day in str(path):
                raise OSError("simulated controller listing failure")
            with lock:
                image["blocked"] += 1
            entered.set()
            release.wait(5)
        return orig_read_table(path, *args, **kwargs)

    monkeypatch.setattr(pq, "read_table", guarded_read_table)

    real_load = governed.load_settled_market_dataset

    def counting_load(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal loader_calls
        loader_calls += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(governed, "load_settled_market_dataset", counting_load)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: image["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        image.update(rss=100 * _MIB, replaced=image["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", image["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        replication_controller.TEMPLATE_WAITING.clear()
        replication_controller.TEMPLATE_STEP_DONE.clear()
        MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver(
        {governed.STORE_ROOT_ENV: str(store_dir)},
        now=lambda: datetime(2026, 11, 25, 6, 0, tzinfo=timezone.utc),
    )
    use_healthy = {"enabled": False}

    def switched_resolver(binding: Any) -> dict[str, Any]:
        if use_healthy["enabled"]:
            return {"records": [1]}
        return real_resolver(binding)

    def counting_boundary(**_kwargs: Any) -> Any:
        nonlocal boundary_calls
        boundary_calls += 1
        return SimpleNamespace(window_end="2026-11-24")

    batch_mock = mock.Mock(return_value={"action": "batch_evaluated"})
    monkeypatch.setattr(schedule.TemplateEvaluationScheduler, "_run_batch", batch_mock)
    scheduler = _wrapped_scheduler(
        tmp_path, monkeypatch, counting_boundary, probe=lambda: (image["rss"], 1024 * _MIB)
    )
    config = SimpleNamespace(memory_probe=lambda: (image["rss"], 1024 * _MIB), dataset_resolver=switched_resolver)
    readiness = replication_controller.card_evaluation_readiness(config)

    def wait_siblings_exit() -> None:
        for _ in range(200):
            if not daily_bars_read_in_flight():
                return
            time.sleep(0.01)
        pytest.fail("daily-bars reader threads remained alive")

    try:
        # 1. Tick 1 readiness fails in DailyBarsReader while 3 siblings stay blocked.
        reason1 = readiness({}, {})
        assert reason1.startswith("evaluation_data_unavailable:OSError:")
        assert entered.is_set() and image["blocked"] == 3
        assert daily_bars_read_in_flight()
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        # 2. While siblings are blocked: due check, resumed batch, and 2nd card readiness are excluded with 0 work;
        #    weekly_limit still runs with 0 boundary reads and no TEMPLATE_WAITING.
        _completed_cycle(scheduler, days_ago=30)
        due_outcome = scheduler.step()
        assert due_outcome["action"] == "governed_data_refused"
        assert DAILY_BARS_READ_IN_FLIGHT_REASON in due_outcome["reason"]
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        resumed_cycle = {"cycle_id": "c1", "window_end": "2026-11-24", "done_batches": [], "batches": [{"index": 0}]}
        _completed_cycle(scheduler, days_ago=30, cycle=resumed_cycle)
        replication_controller.TEMPLATE_STEP_DONE.clear()
        batch_outcome = scheduler.step()
        assert batch_outcome["action"] == "governed_data_refused"
        assert DAILY_BARS_READ_IN_FLIGHT_REASON in batch_outcome["reason"]
        assert batch_mock.call_count == 0
        assert scheduler.load_state()["cycle"] == resumed_cycle
        assert replication_controller.TEMPLATE_STEP_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()

        _completed_cycle(scheduler, days_ago=1)
        weekly_outcome = scheduler.step()
        assert weekly_outcome["action"] == "not_due" and weekly_outcome["reason"].startswith("weekly_limit:")
        assert boundary_calls == 0
        assert not replication_controller.TEMPLATE_WAITING.is_set()
        assert not MARKET_READ_REFUSED.is_set()

        assert readiness({}, {}) == DAILY_BARS_READ_IN_FLIGHT_REASON
        assert loader_calls == 1
        replication_controller.replace_process_image_for_card(_tick(admissions=[reason1]))
        assert image["replaced"] == 0

        # 3. Release siblings with 350 MiB delayed RSS -> promotes to MARKET_READ_REFUSED and recovers via execv.
        image["armed"] = False
        image["rss"] = image["delayed_rss"]
        release.set()
        wait_siblings_exit()
        use_healthy["enabled"] = True

        reason2 = readiness({}, {})
        assert reason2 == f"market_evaluation_over_memory:{350 * _MIB}+{640 * _MIB}:{1024 * _MIB}"
        assert MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()

        replication_controller.replace_process_image_for_card(_tick(admissions=[reason2]))
        assert image["replaced"] == 1
        assert os.environ.get(replication_controller._REPLACED_FOR_REFUSED_READ_ENV) == "1"
        assert readiness({}, {}) is None

        # 4. Low-RSS 100 MiB control clears pending and passes readiness immediately with 0 execv.
        exec_again()
        os.environ.pop(replication_controller._REPLACED_FOR_REFUSED_READ_ENV, None)
        image.update(rss=100 * _MIB, replaced=0, blocked=0, armed=True)
        barrier.reset()
        entered.clear()
        release.clear()
        use_healthy["enabled"] = False

        reason3 = readiness({}, {})
        assert reason3.startswith("evaluation_data_unavailable:OSError:")
        assert daily_bars_read_in_flight()
        image["armed"] = False
        release.set()
        wait_siblings_exit()
        use_healthy["enabled"] = True

        assert readiness({}, {}) is None
        assert image["replaced"] == 0
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not MARKET_READ_REFUSED.is_set()
    finally:
        image["armed"] = False
        release.set()
        wait_siblings_exit()
