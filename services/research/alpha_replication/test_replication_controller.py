"""Controller tests for approved registry discovery and tenant binding."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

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
    return ReplicationControllerConfig(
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
        response = service_client.get(f"{route_prefix}{authority_id}")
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
