from __future__ import annotations

import importlib.util
import sys
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from services.registry.storage import reset_store


SERVICE_DIR = Path(__file__).resolve().parents[1]
VALID_SHA256 = "sha256:" + ("a" * 64)


def _load_service_module(
    max_active_runs: str = "8",
    production_adapters_enabled: str = "false",
    offline_gate: str = "false",
    data_dir: str | None = None,
    *,
    real_search_process: bool = False,
):
    with mock.patch.dict(
        "os.environ",
        {
            "RESEARCH_ORCHESTRATOR_DATA_DIR": data_dir or tempfile.mkdtemp(),
            "RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS": max_active_runs,
            "RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS": production_adapters_enabled,
            "PANTHEON_OFFLINE_GATE_ENABLED": offline_gate,
            "RESEARCH_WORKER_GATEWAY_URL": "http://research-worker-gateway-svc:8103",
            "REGISTRY_STORE_BACKEND": "memory",
        },
    ):
        sys.modules.pop("store", None)
        sys.path.insert(0, str(SERVICE_DIR))
        try:
            spec = importlib.util.spec_from_file_location("research_orchestrator_test_main", SERVICE_DIR / "main.py")
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules["research_orchestrator_test_main"] = module
            spec.loader.exec_module(module)
            # This loader restores the environment on return. Keep its temporary
            # store and in-memory owner transports together unless the caller
            # supplies a child environment for a process integration test.
            if not real_search_process:
                module._launch_template_search = lambda request: module._run_template_search_body(
                    request, service_statm_path=None)
            return module
        finally:
            sys.modules.pop("store", None)
            try:
                sys.path.remove(str(SERVICE_DIR))
            except ValueError:
                pass


def test_research_orchestrator_lifecycle_handoff_is_idempotent() -> None:
    module = _load_service_module()
    client = TestClient(module.app)

    capabilities = client.get("/api/research-orchestrator/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["production_activation"] == "disabled"
    capability_map = {entry["adapter"]: entry for entry in capabilities.json()["capabilities"]}
    for adapter in ("openclaw", "qlib", "trl", "finrl", "rllib", "ray_tune", "wandb"):
        assert capability_map[adapter]["gate_state"] == "fail_closed"
        assert capability_map[adapter]["allowed_scope"] == "capability_metadata_read_only"

    created = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Evaluate research signal",
            "objective": "Normalize a governed research note into a registry-ready draft.",
            "source_refs": [{"type": "search_result", "id": "search-1"}],
            "constraints": {"tenant_id": "tenant-dev"},
            "idempotency_key": "task-key-1",
            "created_at": "2026-04-28T20:00:00Z",
        },
    )
    assert created.status_code == 201
    task = created.json()
    replayed_task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Different title ignored by idempotency",
            "objective": "Same task.",
            "idempotency_key": "task-key-1",
            "created_at": "2026-04-28T20:01:00Z",
        },
    )
    assert replayed_task.status_code == 201
    assert replayed_task.json()["task_id"] == task["task_id"]
    assert replayed_task.json()["title"] == "Evaluate research signal"

    run_result = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "idempotency_key": "run-key-1",
            "requested_at": "2026-04-28T20:02:00Z",
        },
    )
    assert run_result.status_code == 201
    run = run_result.json()
    assert run["status"] == "queued"
    assert run["events"][0]["sequence_number"] == 1

    replayed_run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "idempotency_key": "run-key-1",
            "requested_at": "2026-04-28T20:03:00Z",
        },
    )
    assert replayed_run.status_code == 201
    assert replayed_run.json()["run_id"] == run["run_id"]

    artifact_result = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/artifacts",
        json={
            "artifact_type": "strategy_spec",
            "artifact_family": "research_signal",
            "title": "Draft research strategy spec",
            "storage_ref": "memory://research/spec-1",
            "checksum": "sha256:test",
            "idempotency_key": "artifact-key-1",
            "created_at": "2026-04-28T20:04:00Z",
        },
    )
    assert artifact_result.status_code == 201
    artifact = artifact_result.json()
    assert artifact["artifact_state"] == "draft"
    assert artifact["deployment_stage"] == "none"
    assert artifact["producer_mode"] == "stub"
    assert artifact["artifact_origin"] == "dev_stub"
    assert artifact["checksum_status"] == "invalid"
    assert artifact["storage_status"] == "resolvable"
    assert artifact["evidence_eligible"] is False
    assert "producer_mode_not_evidence_grade" in artifact["evidence_ineligibility_reasons"]
    assert "checksum_invalid" in artifact["evidence_ineligibility_reasons"]
    assert artifact["governance"]["direct_live_influence"] is False
    assert artifact["registry_projection"]["lineage"] == [{"type": "research_run", "id": run["run_id"]}]

    replayed_artifact = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/artifacts",
        json={
            "artifact_type": "strategy_spec",
            "title": "Ignored by idempotency",
            "storage_ref": "memory://research/spec-2",
            "idempotency_key": "artifact-key-1",
        },
    )
    assert replayed_artifact.status_code == 201
    assert replayed_artifact.json()["artifact_id"] == artifact["artifact_id"]

    proposal_result = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/proposals",
        json={
            "proposal_type": "registry_candidate",
            "target_ref": {"artifact_id": artifact["artifact_id"]},
            "rationale": "Ready for registry candidate review.",
            "evidence_refs": [{"type": "artifact", "id": artifact["artifact_id"]}],
            "idempotency_key": "proposal-key-1",
            "proposed_at": "2026-04-28T20:05:00Z",
        },
    )
    assert proposal_result.status_code == 201
    proposal = proposal_result.json()
    assert proposal["status"] == "proposed"
    assert proposal["production_activation"] == "disabled"

    completed = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/complete",
        json={"completed_at": "2026-04-28T20:06:00Z"},
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"

    status = client.get(
        f"/api/research-orchestrator/runs/{run['run_id']}/status",
        headers={"Authorization": "Bearer test-reader:viewer", "X-Tenant-Id": "tenant-dev"},
    )
    assert status.status_code == 200
    payload = status.json()
    assert payload["artifact_refs"] == [{"artifact_id": artifact["artifact_id"], "artifact_type": "strategy_spec"}]
    assert payload["proposal_refs"] == [{"proposal_id": proposal["proposal_id"], "proposal_type": "registry_candidate"}]


def test_research_orchestrator_writeback_registers_completed_run_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    reset_store()
    module = _load_service_module()
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "EXP-005 writeback",
            "objective": "Register a completed experiment artifact.",
            "constraints": {"tenant_id": "tenant-dev"},
            "created_at": "2026-05-16T09:10:00Z",
        },
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "input_refs": [{"type": "dataset", "id": "dataset-exp005-v1"}],
            "parameters": {
                "strategy_id": "strat-exp005-alpha",
                "strategy_spec_version": "1.2.0",
                "dataset_version_id": "dataset-exp005-v1",
                "code_version": "git:exp005",
                "version": "1.2.1",
            },
            "requested_at": "2026-05-16T09:11:00Z",
        },
    ).json()
    artifact = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/artifacts",
        json={
            "artifact_type": "model_artifact",
            "artifact_family": "experiment_candidate",
            "title": "EXP-005 candidate model",
            "storage_ref": "object://experiments/exp005/model.pkl",
            "checksum": VALID_SHA256,
            "registry_hints": {
                "artifact_type": "model_artifact",
                "artifact_state": "candidate",
                "version": "1.2.1",
                "source_strategy_spec_id": "reg-strategy-spec-exp005",
                "source_dataset_refs": ["dataset-exp005-v1"],
            },
            "idempotency_key": "artifact-exp005",
            "created_at": "2026-05-16T09:12:00Z",
        },
    ).json()
    completed = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/complete",
        json={"completed_at": "2026-05-16T09:13:00Z"},
    )
    assert completed.status_code == 200

    candidate_result = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/registry-writeback",
        json={
            "artifact_id": artifact["artifact_id"],
            "registry_id": "reg-exp005-candidate-blocked",
            "actor_id": "exp005-test",
            "idempotency_key": "writeback-exp005-candidate",
            "created_at": "2026-05-16T09:13:30Z",
        },
    )
    assert candidate_result.status_code == 400
    candidate_detail = candidate_result.json()["detail"]
    assert candidate_detail["reason"] == "registry_writeback_not_eligible"
    assert "producer_mode_not_candidate_grade" in candidate_detail["reasons"]
    assert "missing_source_evidence_refs" in candidate_detail["reasons"]
    assert "artifact_not_evidence_eligible" in candidate_detail["reasons"]

    result = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/registry-writeback",
        json={
            "artifact_id": artifact["artifact_id"],
            "registry_id": "reg-exp005-model",
            "requested_artifact_state": "draft",
            "actor_id": "exp005-test",
            "idempotency_key": "writeback-exp005",
            "created_at": "2026-05-16T09:14:00Z",
        },
    )

    assert result.status_code == 201, result.text
    payload = result.json()
    assert payload["registry_id"] == "reg-exp005-model"
    assert payload["artifact_state"] == "draft"
    assert payload["deployment_stage"] == "none"
    assert payload["producer_run_id"] == run["run_id"]
    assert payload["lineage"]["source_run_ids"] == [run["run_id"]]
    assert payload["lineage"]["source_strategy_spec_id"] == "reg-strategy-spec-exp005"
    assert payload["lineage"]["source_dataset_refs"] == ["dataset-exp005-v1"]
    assert payload["registry_view"]["entry"]["metadata"]["registry_write_authority"] == "research_orchestrator_controlled_writeback"

    replay = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/registry-writeback",
        json={
            "artifact_id": artifact["artifact_id"],
            "registry_id": "ignored-by-idempotency",
            "requested_artifact_state": "draft",
            "actor_id": "exp005-test",
            "idempotency_key": "writeback-exp005",
        },
    )
    assert replay.status_code == 201
    assert replay.json()["registry_id"] == "reg-exp005-model"

    status = client.get(
        f"/api/research-orchestrator/runs/{run['run_id']}/status",
        headers={"Authorization": "Bearer test-reader:viewer", "X-Tenant-Id": "tenant-dev"},
    )
    assert status.status_code == 200
    assert status.json()["registry_writebacks"][0]["registry_id"] == "reg-exp005-model"
    reset_store()


def test_research_orchestrator_writeback_requires_completed_run() -> None:
    reset_store()
    module = _load_service_module()
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "EXP-005 incomplete writeback",
            "objective": "Reject writeback before completion.",
            "created_at": "2026-05-16T09:20:00Z",
        },
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "parameters": {
                "strategy_id": "strat-exp005-alpha",
                "strategy_spec_version": "1.2.0",
                "dataset_version_id": "dataset-exp005-v1",
                "code_version": "git:exp005",
                "version": "1.2.1",
            },
            "requested_at": "2026-05-16T09:21:00Z",
        },
    ).json()
    artifact = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/artifacts",
        json={
            "artifact_type": "model_artifact",
            "title": "Incomplete run artifact",
            "storage_ref": "object://experiments/exp005/incomplete.pkl",
            "checksum": "sha256:incomplete",
            "registry_hints": {"artifact_type": "model_artifact", "version": "1.2.1"},
        },
    ).json()

    result = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/registry-writeback",
        json={"artifact_id": artifact["artifact_id"]},
    )

    assert result.status_code == 409
    reset_store()


def test_research_orchestrator_blocks_production_adapters_and_bounds_dispatch() -> None:
    module = _load_service_module(max_active_runs="1")
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Bounded dispatch",
            "objective": "Verify queue bound.",
            "created_at": "2026-04-28T21:00:00Z",
        },
    ).json()

    first_run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "requested_at": "2026-04-28T21:01:00Z",
        },
    )
    assert first_run.status_code == 201
    assert first_run.json()["status"] == "queued"

    bounded = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "requested_at": "2026-04-28T21:02:00Z",
        },
    )
    assert bounded.status_code == 429

    for index, (adapter, mode) in enumerate(
        (
            ("openclaw", "stub"),
            ("qlib", "production"),
            ("trl", "paper"),
            ("rllib", "canary"),
            ("ray_tune", "stub"),
            ("wandb", "live"),
        ),
        start=3,
    ):
        rejected = client.post(
            f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
            json={
                "adapter": adapter,
                "requested_mode": mode,
                "dispatch_mode": "stub",
                "requested_at": f"2026-04-28T21:{index:02d}:00Z",
            },
        )
        assert rejected.status_code == 201
        payload = rejected.json()
        assert payload["status"] == "rejected"
        assert payload["rejection"]["reason"] == "production_adapter_disabled"
        assert payload["production_activation"] == "disabled"


def test_research_orchestrator_open_gate_routes_offline_adapter_to_gateway() -> None:
    module = _load_service_module(offline_gate="true")
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Offline qlib route",
            "objective": "Run qlib offline research through the gateway.",
            "constraints": {"tenant_id": "tenant-dev"},
            "created_at": "2026-04-30T06:30:00Z",
        },
    ).json()

    captured = {}

    def fake_route(adapter, task_id, run_id, objective, input_refs, parameters, actor_id, timestamp):
        captured.update(
            {
                "adapter": adapter,
                "task_id": task_id,
                "run_id": run_id,
                "objective": objective,
                "input_refs": input_refs,
                "parameters": parameters,
                "actor_id": actor_id,
                "timestamp": timestamp,
            }
        )
        return {"job_id": "wjob-20260430-010", "status": "completed"}

    with mock.patch.object(module, "_route_to_gateway", side_effect=fake_route):
        result = client.post(
            f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
            json={
                "adapter": "qlib",
                "requested_mode": "offline",
                "dispatch_mode": "offline",
                "input_refs": [{"type": "dataset", "id": "ds-001"}],
                "parameters": {"QLIB_BACKEND": "stub"},
                "actor_id": "tester",
                "requested_at": "2026-04-30T06:31:00Z",
            },
        )

    assert result.status_code == 201
    run = result.json()
    assert run["status"] == "dispatched"
    assert run["gateway_ref"] == {"gateway_job_id": "wjob-20260430-010", "gateway": "research-worker-gateway"}
    assert run["production_activation"] == "disabled"
    assert captured["objective"] == "Run qlib offline research through the gateway."
    assert captured["input_refs"] == [{"type": "dataset", "id": "ds-001"}]
    assert captured["parameters"] == {"QLIB_BACKEND": "stub"}

    status = client.get(
        f"/api/research-orchestrator/runs/{run['run_id']}/status",
        headers={"Authorization": "Bearer test-reader:viewer", "X-Tenant-Id": "tenant-dev"},
    )
    assert status.status_code == 200
    assert status.json()["gateway_ref"]["gateway_job_id"] == "wjob-20260430-010"


def test_research_orchestrator_open_gate_requires_explicit_offline_modes() -> None:
    module = _load_service_module(offline_gate="true")
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Offline mode guard",
            "objective": "Verify open gate remains offline-only.",
            "created_at": "2026-04-30T06:40:00Z",
        },
    ).json()

    cases = [
        {"requested_mode": "offline", "dispatch_mode": "not_a_mode"},
        {"requested_mode": "stub", "dispatch_mode": "offline"},
    ]
    with mock.patch.object(module, "_route_to_gateway") as route:
        for index, body in enumerate(cases, start=1):
            result = client.post(
                f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
                json={
                    "adapter": "qlib",
                    **body,
                    "requested_at": f"2026-04-30T06:4{index}:00Z",
                },
            )
            assert result.status_code == 201
            payload = result.json()
            assert payload["status"] == "rejected"
            assert payload["rejection"]["reason"] == "offline_mode_required"
            assert "gateway_ref" not in payload
        route.assert_not_called()


def test_research_orchestrator_rejects_write_paths_and_unknown_adapters() -> None:
    module = _load_service_module()
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Fail closed policy",
            "objective": "Verify write-denial policy.",
            "created_at": "2026-04-29T01:00:00Z",
        },
    ).json()

    cases = [
        ({"adapter": "stub", "parameters": {"direct_registry_write": True}}, "registry_write_disabled"),
        ({"adapter": "stub", "parameters": {"governance_stage": "approved"}}, "governance_write_disabled"),
        ({"adapter": "mystery", "requested_mode": "stub", "dispatch_mode": "stub"}, "unknown_adapter"),
    ]
    for index, (body, reason) in enumerate(cases, start=1):
        body.setdefault("requested_mode", "stub")
        body.setdefault("dispatch_mode", "stub")
        body["requested_at"] = f"2026-04-29T01:0{index}:00Z"
        result = client.post(f"/api/research-orchestrator/tasks/{task['task_id']}/runs", json=body)
        assert result.status_code == 201
        payload = result.json()
        assert payload["status"] == "rejected"
        assert payload["rejection"]["reason"] == reason


def test_research_orchestrator_dormant_dispatch_stays_fail_closed_when_legacy_env_is_enabled() -> None:
    module = _load_service_module(production_adapters_enabled="true")
    client = TestClient(module.app)
    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Legacy env fail closed",
            "objective": "Verify legacy production env does not activate dormant dispatch.",
            "created_at": "2026-04-29T01:30:00Z",
        },
    ).json()

    capabilities = client.get("/api/research-orchestrator/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["production_activation"] == "disabled"

    result = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "qlib",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "requested_at": "2026-04-29T01:31:00Z",
        },
    )
    assert result.status_code == 201
    payload = result.json()
    assert payload["status"] == "rejected"
    assert payload["rejection"]["reason"] == "production_adapter_disabled"
    assert payload["production_activation"] == "disabled"


def _make_sample_vectorbt_dataset(strategy_id: str = "strat-vbt-01") -> dict:
    from datetime import date, timedelta
    start = date(2026, 1, 1)
    records = []
    for inst, base in (("AAA", 100.0), ("BBB", 50.0)):
        for i in range(35):
            d = (start + timedelta(days=i)).isoformat()
            p = base + i * 0.5
            records.append({
                "instrument": inst,
                "date": d,
                "open": p,
                "high": p + 1.0,
                "low": p - 0.5,
                "close": p + 0.2,
                "volume": 1000.0,
            })
    return {
        "dataset_id": f"dataset:{strategy_id}",
        "strategy_id": strategy_id,
        "source_dataset_refs": [f"dataset:seed:{strategy_id}"],
        "data_frequency": "daily",
        "records": records,
    }


def _make_sample_statsmodels_dataset() -> dict:
    return {
        "price_series": {"asset_1": [100.0 + i for i in range(20)], "asset_2": [50.0 + i * 0.5 for i in range(20)]},
        "factor_series": {"factor_1": [1.0 + (i % 3) for i in range(20)]},
        "metadata": {"governed": True},
    }


def _make_sample_quantlib_dataset() -> dict:
    return {
        "dataset_id": "ds-quantlib-agora",
        "source_dataset_refs": ["ref-1"],
        "valuation_date": "2026-09-08",
        "option_specs": [
            {
                "option_id": "opt-1",
                "style": "european",
                "option_type": "call",
                "spot": 100.0,
                "strike": 100.0,
                "volatility": 0.2,
                "risk_free_rate": 0.05,
                "dividend_yield": 0.0,
                "maturity_days": 30,
            }
        ],
        "bond_specs": [
            {
                "instrument_id": "bond-1",
                "face_value": 1000.0,
                "coupon_rate": 0.05,
                "market_rate": 0.05,
                "maturity_years": 5,
            }
        ],
        "metadata": {"governed": True},
    }


def test_execute_research_stage_missing_inputs_fail_closed() -> None:
    """POST /stages/{stage_type}/execute must fail closed with 400 when required fields or inputs are missing."""
    module = _load_service_module()
    client = TestClient(module.app)

    # 1. Empty body
    res1 = client.post("/stages/prototype_backtest/execute", json={})
    assert res1.status_code == 400
    assert "Missing required execution request body" in res1.json()["detail"]

    # 2. Missing plan
    res2 = client.post(
        "/stages/prototype_backtest/execute",
        json={"stage": {"stage_id": "s1", "stage_type": "prototype_backtest"}},
    )
    assert res2.status_code == 400
    assert "Missing or invalid required execution field: 'plan'" in res2.json()["detail"]

    # 3. Missing run_id
    res3 = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest"},
            "plan": {"plan_id": "p1"},
        },
    )
    assert res3.status_code == 400
    assert "Missing required execution field: 'run_id'" in res3.json()["detail"]

    # 4. Missing correlation_id
    res4 = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest"},
            "plan": {"plan_id": "p1"},
            "run_id": "run-test-1",
        },
    )
    assert res4.status_code == 400
    assert "Missing required execution field: 'correlation_id'" in res4.json()["detail"]

    # 5. Non-allowlisted stage type
    res5 = client.post(
        "/stages/unauthorized_stage/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "unauthorized_stage"},
            "plan": {"plan_id": "p1"},
            "run_id": "run-test-1",
            "correlation_id": "corr-test-1",
        },
    )
    assert res5.status_code == 400
    assert "Unknown or non-allowlisted research stage" in res5.json()["detail"]

    # 6. Arbitrary custom_* or stage_* non-allowlisted stage types must fail closed
    res6 = client.post(
        "/stages/custom_no_execution_owner/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "custom_no_execution_owner"},
            "plan": {"plan_id": "p1"},
            "run_id": "run-test-1",
            "correlation_id": "corr-test-1",
        },
    )
    assert res6.status_code == 400
    assert "Unknown or non-allowlisted research stage" in res6.json()["detail"]

    # 7. Missing dataset for allowlisted stage
    res7 = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest"},
            "plan": {"plan_id": "p1", "strategy_id": "strat-1"},
            "run_id": "run-test-no-ds",
            "correlation_id": "corr-test-no-ds",
        },
    )
    assert res7.status_code == 400
    assert "Missing required governed dataset or input" in res7.json()["detail"]

    # 8. Unimplemented allowlisted stage fails closed with 503
    res8 = client.post(
        "/stages/alpha_training/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "alpha_training"},
            "plan": {"plan_id": "p1", "strategy_id": "strat-1"},
            "run_id": "run-test-alpha",
            "correlation_id": "corr-test-alpha",
        },
    )
    assert res8.status_code == 503
    assert "absent or not configured" in res8.json()["detail"]

    # 9. Malformed dataset fails closed with 400
    res9 = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {
                "stage_id": "s1",
                "stage_type": "prototype_backtest",
                "dataset": {"dataset_id": "ds1", "records": "not-a-list"},
            },
            "plan": {"plan_id": "p1", "strategy_id": "strat-1"},
            "run_id": "run-test-malformed",
            "correlation_id": "corr-test-malformed",
        },
    )
    assert res9.status_code == 400
    assert "Governed input validation error" in res9.json()["detail"]


def test_execute_research_stage_backend_unavailable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """POST /stages/{stage_type}/execute must fail closed with 503 when backend execution owner is marked unavailable."""
    module = _load_service_module()
    client = TestClient(module.app)

    monkeypatch.setenv("AGORA_RESEARCH_PROTOTYPE_BACKTEST_UNAVAILABLE", "1")
    res = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": _make_sample_vectorbt_dataset()},
            "plan": {"plan_id": "p1", "strategy_id": "strat-1"},
            "run_id": "run-test-unavail",
            "correlation_id": "corr-test-unavail",
        },
    )
    assert res.status_code == 503
    assert "currently unavailable" in res.json()["detail"]


def test_execute_research_stage_simulation_execution_preserves_provenance() -> None:
    """POST /stages/{stage_type}/execute with stub backend preserves simulation provenance and receipt mode."""
    module = _load_service_module()
    client = TestClient(module.app)
    run_id = "run-vbt-sim-001"
    corr_id = "corr-vbt-sim-001"
    dataset = _make_sample_vectorbt_dataset("strat-vbt-sim")
    dataset["metadata"] = {"provenance": "real", "is_real": True}  # cannot promote a stub

    res = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": dataset},
            "plan": {"plan_id": "p1", "strategy_id": "strat-vbt-sim"},
            "run_id": run_id,
            "correlation_id": corr_id,
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "succeeded"
    assert data["outcome"] == "succeeded"
    assert data["provenance"] == "simulation"
    assert data["backend_reference"] == f"research-orchestrator://stages/prototype_backtest/{run_id}"

    # Verify genuine metrics from vectorbt stub runner with simulation provenance
    metric_names = {m["metric"] for m in data["metrics"]}
    assert "mean_total_return" in metric_names
    assert "mean_sharpe_ratio" in metric_names
    assert "mean_max_drawdown" in metric_names
    assert "total_trades" in metric_names
    for m in data["metrics"]:
        assert m["provenance"] == "simulation"

    # Verify receipt integrity and mode
    receipt = data["receipt"]
    assert receipt["run_id"] == run_id
    assert receipt["correlation_id"] == corr_id
    assert receipt["mode"] == "simulation"
    assert receipt["spec_version"] == "1.0"
    assert receipt["artifact_digest"] == data["artifact_digest"]
    assert receipt["completed_at"] is not None

    # Verify artifact in store
    artifacts = module.store.list_artifacts()
    matching = [a for a in artifacts if a.get("checksum") == data["artifact_digest"]]
    assert len(matching) == 1
    art = matching[0]
    assert art["run_id"] == run_id
    assert art["stage_type"] == "prototype_backtest"
    assert art["provenance"] == "simulation"


@pytest.mark.parametrize("simulation_input", [False, True])
def test_execute_research_stage_real_execution_with_authentic_owner(monkeypatch: pytest.MonkeyPatch, simulation_input: bool) -> None:
    """Unit contract: explicitly mocked real backend results carry real mode."""
    from services.research.vectorbt.adapter.vectorbt_adapter import BacktestRunResult

    module = _load_service_module()
    client = TestClient(module.app)
    run_id = "run-vbt-real-001"
    corr_id = "corr-vbt-real-001"
    dataset = _make_sample_vectorbt_dataset("strat-vbt-real")
    if simulation_input:
        dataset["metadata"] = {"provenance": "simulation", "is_real": False}
    expected_mode = "simulation" if simulation_input else "real"

    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    real_run_result = BacktestRunResult(
        backend="vectorbt_portfolio",
        run_id="vbt-real-exec-001",
        per_instrument_metrics={
            "AAA": {"total_return": 0.15, "sharpe_ratio": 1.6, "max_drawdown": 0.04, "trade_count": 8, "num_bars": 35, "final_portfolio_value": 115000.0},
            "BBB": {"total_return": 0.10, "sharpe_ratio": 1.2, "max_drawdown": 0.03, "trade_count": 6, "num_bars": 35, "final_portfolio_value": 110000.0},
        },
        aggregate_metrics={
            "num_instruments": 2,
            "mean_total_return": 0.125,
            "mean_sharpe_ratio": 1.4,
            "mean_max_drawdown": 0.035,
            "total_trades": 14,
        },
        notes=("genuine real execution test",),
    )
    monkeypatch.setattr(
        "services.research.vectorbt.adapter.vectorbt_adapter.VectorbtBackend.run",
        lambda self, prepared, config: real_run_result,
    )

    res = client.post(
        "/stages/prototype_backtest/execute",
        json={
            "stage": {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": dataset},
            "plan": {"plan_id": "p1", "strategy_id": "strat-vbt-real"},
            "run_id": run_id,
            "correlation_id": corr_id,
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "succeeded"
    assert data["outcome"] == "succeeded"
    assert data["provenance"] == expected_mode
    assert data["backend_reference"] == f"research-orchestrator://stages/prototype_backtest/{run_id}"

    # Verify metrics have provenance='real'
    for m in data["metrics"]:
        assert m["provenance"] == expected_mode

    receipt = data["receipt"]
    assert receipt["run_id"] == run_id
    assert receipt["mode"] == expected_mode
    assert receipt["artifact_digest"] == data["artifact_digest"]

    # Verify artifact in store has provenance='real'
    matching = [a for a in module.store.list_artifacts() if a.get("checksum") == data["artifact_digest"]]
    assert len(matching) == 1
    assert matching[0]["provenance"] == expected_mode
    reloaded = module.ResearchOrchestratorStore(module.store.data_dir)
    assert reloaded.get_artifact(data["artifact_id"])["provenance"] == expected_mode


def test_requested_real_backend_missing_dependency_never_uses_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    monkeypatch.setitem(sys.modules, "vectorbt", None)
    with mock.patch("services.research.vectorbt.adapter.vectorbt_adapter.StubVectorbtBackend.run") as stub:
        response = TestClient(module.app).post("/stages/prototype_backtest/execute", json={
            "stage": {"stage_id": "s1", "dataset": _make_sample_vectorbt_dataset()},
            "plan": {"plan_id": "p-unit"}, "run_id": "unit-missing-real", "correlation_id": "unit-missing-real",
        })
    assert response.status_code == 400
    assert "backend unavailable" in response.json()["detail"]
    stub.assert_not_called()
    assert module.store.list_artifacts() == []


@pytest.mark.parametrize("missing", ["bars", "source_refs"])
def test_list_dataset_is_never_replaced_with_synthetic_prices_or_lineage(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "stub")
    dataset = _make_sample_vectorbt_dataset()
    stage = {"stage_id": "s1", "dataset": dataset["records"][:1] if missing == "bars" else dataset["records"]}
    if missing != "source_refs":
        stage["source_dataset_refs"] = ["simulation://unit/exact-input"]
    response = TestClient(module.app).post("/stages/prototype_backtest/execute", json={
        "stage": stage, "plan": {"plan_id": "p-unit"},
        "run_id": "unit-no-padding-" + missing, "correlation_id": "unit-no-padding",
    })
    assert response.status_code == 400
    assert module.store.list_artifacts() == []


@pytest.mark.parametrize("simulation_input", [False, True])
def test_execute_research_stage_econometric_validation_provenance(monkeypatch: pytest.MonkeyPatch, simulation_input: bool) -> None:
    """POST /stages/econometric_validation/execute respects backend mode for simulation vs real provenance."""
    module = _load_service_module()
    client = TestClient(module.app)
    dataset = _make_sample_statsmodels_dataset()

    # 1. Default stub mode -> simulation provenance
    res_stub = client.post(
        "/stages/econometric_validation/execute",
        json={
            "stage": {"stage_id": "s-ev-1", "stage_type": "econometric_validation", "dataset": dataset},
            "plan": {"plan_id": "p-ev-1", "strategy_id": "strat-ev"},
            "run_id": "run-ev-sim",
            "correlation_id": "corr-ev-sim",
        },
    )
    assert res_stub.status_code == 200, res_stub.text
    data_stub = res_stub.json()
    assert data_stub["provenance"] == "simulation"
    assert data_stub["receipt"]["mode"] == "simulation"
    for m in data_stub["metrics"]:
        assert m["provenance"] == "simulation"

    # 2. Real mode -> real provenance
    monkeypatch.setenv("PANTHEON_STATSMODELS_BACKEND", "real")
    if simulation_input:
        dataset["metadata"]["is_real"] = False
    expected_mode = "simulation" if simulation_input else "real"
    monkeypatch.setattr(
        "services.research.statsmodels.adapter.statsmodels_adapter.StatsmodelsBackend.run_cointegration",
        lambda self, ds: {"test": "engle_granger", "cointegrated": True, "p_value": 0.015, "stub": False},
    )
    monkeypatch.setattr(
        "services.research.statsmodels.adapter.statsmodels_adapter.StatsmodelsBackend.run_var_vecm",
        lambda self, ds: {"model": "VAR", "lag_order": 2, "aic": -1500.0, "stub": False},
    )

    res_real = client.post(
        "/stages/econometric_validation/execute",
        json={
            "stage": {"stage_id": "s-ev-2", "stage_type": "econometric_validation", "dataset": dataset},
            "plan": {"plan_id": "p-ev-2", "strategy_id": "strat-ev"},
            "run_id": "run-ev-real",
            "correlation_id": "corr-ev-real",
        },
    )
    assert res_real.status_code == 200, res_real.text
    data_real = res_real.json()
    assert data_real["provenance"] == expected_mode
    assert data_real["receipt"]["mode"] == expected_mode
    for m in data_real["metrics"]:
        assert m["provenance"] == expected_mode


@pytest.mark.parametrize("simulation_input", [False, True])
def test_execute_research_stage_derivatives_pricing_risk_provenance(monkeypatch: pytest.MonkeyPatch, simulation_input: bool) -> None:
    """POST /stages/derivatives_pricing_risk/execute respects backend mode for simulation vs real provenance."""
    module = _load_service_module()
    client = TestClient(module.app)
    snapshot = _make_sample_quantlib_dataset()

    # 1. Default stub mode -> simulation provenance
    res_stub = client.post(
        "/stages/derivatives_pricing_risk/execute",
        json={
            "stage": {"stage_id": "s-ql-1", "stage_type": "derivatives_pricing_risk", "dataset": snapshot},
            "plan": {"plan_id": "p-ql-1", "strategy_id": "strat-ql"},
            "run_id": "run-ql-sim",
            "correlation_id": "corr-ql-sim",
        },
    )
    assert res_stub.status_code == 200, res_stub.text
    data_stub = res_stub.json()
    assert data_stub["provenance"] == "simulation"
    assert data_stub["receipt"]["mode"] == "simulation"
    for m in data_stub["metrics"]:
        assert m["provenance"] == "simulation"

    # 2. Real mode -> real provenance
    monkeypatch.setenv("PANTHEON_QUANTLIB_BACKEND", "real")
    if simulation_input:
        snapshot["provenance"] = "simulation"
    expected_mode = "simulation" if simulation_input else "real"
    monkeypatch.setattr(
        "services.research.quantlib.adapter.quantlib_adapter.QuantLibBackend.price_options",
        lambda self, snap: {"opt-1": {"npv": 3.14, "delta": 0.52, "model": "black_scholes_real", "stub": False}},
    )
    monkeypatch.setattr(
        "services.research.quantlib.adapter.quantlib_adapter.QuantLibBackend.analyze_fixed_income",
        lambda self, snap: {"bond-1": {"clean_price": 1002.5, "duration": 4.5, "stub": False}},
    )

    res_real = client.post(
        "/stages/derivatives_pricing_risk/execute",
        json={
            "stage": {"stage_id": "s-ql-2", "stage_type": "derivatives_pricing_risk", "dataset": snapshot},
            "plan": {"plan_id": "p-ql-2", "strategy_id": "strat-ql"},
            "run_id": "run-ql-real",
            "correlation_id": "corr-ql-real",
        },
    )
    assert res_real.status_code == 200, res_real.text
    data_real = res_real.json()
    assert data_real["provenance"] == expected_mode
    assert data_real["receipt"]["mode"] == expected_mode
    for m in data_real["metrics"]:
        assert m["provenance"] == expected_mode


def test_execute_research_stage_durable_idempotency_replay() -> None:
    """POST /stages/{stage_type}/execute returns cached result on replay with same idempotency key."""
    module = _load_service_module()
    client = TestClient(module.app)
    run_id = "run-idemp-001"
    corr_id = "corr-idemp-001"
    dataset = _make_sample_vectorbt_dataset("strat-idemp")
    body = {
        "stage": {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": dataset},
        "plan": {"plan_id": "p1", "strategy_id": "strat-idemp"},
        "run_id": run_id,
        "correlation_id": corr_id,
        "downstream_key": "idemp-key-unique-42",
    }

    res1 = client.post("/stages/prototype_backtest/execute", json=body)
    assert res1.status_code == 200, res1.text
    data1 = res1.json()

    # Replay with identical body/key
    res2 = client.post("/stages/prototype_backtest/execute", json=body)
    assert res2.status_code == 200, res2.text
    data2 = res2.json()

    assert data1["receipt"]["receipt_id"] == data2["receipt"]["receipt_id"]
    assert data1["artifact_digest"] == data2["artifact_digest"]
    assert data1["receipt"]["completed_at"] == data2["receipt"]["completed_at"]


# --- Saved canonical model authority consumed by the real backtest ------------

# --- Persona/model fixture (mirrors a real provisioning readback) ---
import copy as _fx_copy
import json as _fx_json

from services.registry.strategy_artifact import strategy_artifact_checksum as _fx_checksum

_FX_PERSONA_ID = "persona-132519698e6199e80326"
_FX_TENANT_ID = "tenant-dev"
_FX_ARTIFACT_ID = "artifact-persona-paper-aa060d53ff712cbba704"
_FX_STRATEGY_ID = "strategy-persona-aa060d53ff712cbba704"


def _fx_momentum_artifact(
    *, lookback: int = 2, threshold: float = 0.0, symbols: tuple[str, ...] = ("2330.TW",)
) -> dict[str, Any]:
    return {
        "artifact_id": _FX_ARTIFACT_ID,
        "strategy_id": _FX_STRATEGY_ID,
        "version": "1.0.0",
        "artifact_schema_version": "1.0",
        "lineage": {
            "source_run_ids": ["persona-provisioning-forward-artifact-aa060d53ff712cbba704"],
            "parent_registry_ids": ["artifact-persona-paper-baseline-aa060d53ff712cbba704"],
            "source_strategy_spec_id": "reg-strategy-spec-persona-aa060d53ff712cbba704",
        },
        "algorithm_ref": {
            "path": "services/registry/strategy_artifact.py",
            "commit": "1cfaf933fbcc119605a455ebea483d54d2521ebb",
            "engine": "lean",
            "entrypoint": "services.registry.strategy_artifact:evaluate_strategy_action",
            "repository": "ajoe734/pantheon",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
            "signal_schema_version": "1.0",
        },
        "strategy_logic": {
            "kind": "close_to_close_momentum",
            "positive_action": "BUY",
            "non_positive_action": "SELL",
            "lookback_parameter": "lookback_bars",
            "threshold_parameter": "momentum_threshold",
        },
        "parameters": {
            "market": "TW",
            "symbols": list(symbols),
            "data_source": "source-ingest:paper/persona-bootstrap",
            "bar_frequency": "1d",
            "lookback_bars": lookback,
            "quantity_type": "SHARES",
            "order_quantity": 1,
            "momentum_threshold": threshold,
            "zero_momentum_action": "SELL",
        },
        "provenance_refs": ["task:LOOP-PROD-PER-001"],
        "mutation_surface": {
            "controls": [
                {"parameter_key": "lookback_bars", "value_type": "integer", "current_value": lookback,
                 "allowed_range": {"min": 2, "max": 60}, "step": 1},
                {"parameter_key": "momentum_threshold", "value_type": "number", "current_value": threshold,
                 "allowed_range": {"min": 0.0, "max": 0.05}, "step": 0.001},
            ],
            "immutable_parameters": [
                "symbols", "bar_frequency", "data_source", "order_quantity",
                "quantity_type", "zero_momentum_action", "market",
            ],
        },
    }


def _fx_runtime_binding(artifact: dict[str, Any] | None = None, *, tenant_id: str = _FX_TENANT_ID) -> dict[str, Any]:
    artifact = _fx_copy.deepcopy(artifact or _fx_momentum_artifact())
    payload = _fx_json.dumps(artifact, sort_keys=True, separators=(",", ":"))
    checksum = _fx_checksum(artifact)
    metadata = {
        "version": artifact["version"],
        "checksum": checksum,
        "registry_id": artifact["artifact_id"],
        "strategy_id": artifact["strategy_id"],
        "artifact_type": "execution_bundle",
        "artifact_state": "approved",
        "runtime_action": "deploy_new_binding",
        "promotion_state": "paper",
        "deployment_stage": "paper",
        "created_at": "2026-10-15T19:19:47Z",
        "approved_at": "2026-10-15T19:19:48Z",
        "lineage": _fx_copy.deepcopy(artifact["lineage"]),
        "rollback": {
            "action_type": "pause_then_replace",
            "target_version": "0.0.1",
            "target_registry_id": "artifact-persona-paper-baseline-aa060d53ff712cbba704",
        },
        "capital_pool_id": "pool-persona-paper-aa060d53ff712cbba704",
        "gross_scale_pct": 100.0,
        "capital_scale_pct": 0.0,
        "deployment_plan_id": "plan-persona-paper-aa060d53ff712cbba704",
        "sponsor_persona_id": _FX_PERSONA_ID,
        "approval_decision_id": "apv-persona-paper-artifact-aa060d53ff712cbba704",
    }
    base = f"openclaw/registry/{artifact['strategy_id']}/{artifact['version']}"
    return {
        "status": "active",
        "binding_id": "rb-ece1ab6cfcdc4c518c40874a97a58a66",
        "runtime_id": "rt-a47d6729",
        "artifact_id": artifact["artifact_id"],
        "artifact_version": artifact["version"],
        "execution_mode": "paper",
        "metadata": {
            "tenant_id": tenant_id,
            "persona_id": _FX_PERSONA_ID,
            "strategy_id": artifact["strategy_id"],
            "artifact_checksum": checksum,
            "object_store": {f"{base}/artifact.bin": payload, f"{base}/metadata.json": metadata},
        },
    }


def _fx_persona_with_model(artifact: dict[str, Any] | None = None, *, tenant_id: str = _FX_TENANT_ID) -> dict[str, Any]:
    return {
        "persona_id": _FX_PERSONA_ID,
        "tenant_id": tenant_id,
        "metadata": {
            "tenant_id": tenant_id,
            "provisioning_authoritative_readback": {"runtime_binding": _fx_runtime_binding(artifact, tenant_id=tenant_id)},
        },
    }


def _saved_model() -> dict:
    """The model the BFF freezes into a saved plan from the owner Persona."""
    artifact = _fx_momentum_artifact()
    return {
        "persona_id": _FX_PERSONA_ID, "tenant_id": _FX_TENANT_ID,
        "artifact_id": artifact["artifact_id"], "strategy_id": artifact["strategy_id"],
        "artifact_version": artifact["version"], "artifact_checksum": _fx_checksum(artifact),
        "strategy_artifact_checksum": _fx_checksum(artifact), "execution_mode": "paper",
        "strategy_kind": "close_to_close_momentum", "symbols": list(artifact["parameters"]["symbols"]),
        "bar_frequency": "1d", "strategy_spec_registry_id": artifact["lineage"]["source_strategy_spec_id"],
        "strategy_artifact": artifact,
    }


def _model_run(module, *, params=None, with_model=True, run_id="run-model-001"):
    authority = _saved_model()
    plan = {
        "plan_id": "plan-model-1",
        "strategy_id": authority["strategy_id"],
        "stages": [{"stage_id": "s1", "stage_type": "prototype_backtest", "parameters": params or {}}],
    }
    if with_model:
        plan["model_authority"] = authority
    module.store.put_run({
        "run_id": run_id, "status": "queued", "stage_id": "s1", "stage_type": "prototype_backtest",
        "parameters": {"plan": plan, "stage": plan["stages"][0]},
    })
    return authority, plan


def _tw_dataset() -> dict:
    from datetime import date, timedelta

    start = date(2024, 1, 1)
    series = [100.0, 101.0, 100.5, 102.0, 101.0, 103.0, 102.0, 104.0] * 5
    records = [
        {"instrument": symbol, "date": (start + timedelta(days=i)).isoformat(),
         "open": c + off, "high": c + off, "low": c + off, "close": c + off, "volume": 1000.0}
        for symbol, off in (("2330.TWSE", 0.0), ("2317.TWSE", 10.0))
        for i, c in enumerate(series)
    ]
    return {"dataset_id": "dataset:tw-model", "strategy_id": "strategy-persona-aa060d53ff712cbba704",
            "source_dataset_refs": ["dataset:seed:tw"], "data_frequency": "daily", "records": records}


def _execute_model_run(module, plan, *, run_id="run-model-001", params=None):
    stage = {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": _tw_dataset()}
    if params is not None:
        stage["parameters"] = params
    return TestClient(module.app).post("/stages/prototype_backtest/execute", json={
        "stage": stage, "plan": {k: v for k, v in plan.items() if k != "model_authority"},
        "run_id": run_id, "correlation_id": f"corr-{run_id}",
    })


@pytest.mark.skipif(
    not all(importlib.util.find_spec(m) for m in ("vectorbt", "pandas", "numpy")), reason="real vectorbt is not installed"
)
def test_saved_model_is_evaluated_by_real_backend_with_derived_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.research.vectorbt.adapter import vectorbt_adapter

    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    authority, plan = _model_run(module, params={"lookback_bars": 5, "momentum_threshold": 0.01})
    seen = {}
    real_workflow = vectorbt_adapter.run_vectorbt_workflow

    def spy(dataset, *, backend=None, config=None):
        result = real_workflow(dataset, backend=backend, config=config)
        seen.update(config=config, result=result)
        return result

    monkeypatch.setattr(vectorbt_adapter, "run_vectorbt_workflow", spy)
    response = _execute_model_run(module, plan, params={"lookback_bars": 5, "momentum_threshold": 0.01})
    assert response.status_code == 200, response.text
    assert response.json()["provenance"] == "real"

    candidate = seen["config"].strategy_artifact
    assert candidate["parameters"]["lookback_bars"] == 5 and candidate["parameters"]["momentum_threshold"] == 0.01
    result = seen["result"]
    assert result.backtest_result.backend == "vectorbt_portfolio"
    assert list(result.backtest_result.per_instrument_metrics) == ["2330.TWSE"]
    provenance = result.artifact_bundle["model_authority"]
    assert provenance["base_artifact_checksum"] == authority["strategy_artifact_checksum"]
    assert provenance["evaluated_artifact_checksum"] != provenance["base_artifact_checksum"]
    assert provenance["derived_candidate"] is True
    assert result.registry_entry["metadata"]["strategy"] == "close_to_close_momentum"


@pytest.mark.skipif(
    not all(importlib.util.find_spec(m) for m in ("vectorbt", "pandas", "numpy")), reason="real vectorbt is not installed"
)
def test_saved_model_without_parameter_overrides_runs_the_base_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.research.vectorbt.adapter import vectorbt_adapter

    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    authority, plan = _model_run(module)
    seen = {}
    real_workflow = vectorbt_adapter.run_vectorbt_workflow
    monkeypatch.setattr(
        vectorbt_adapter, "run_vectorbt_workflow",
        lambda dataset, *, backend=None, config=None: seen.setdefault("r", real_workflow(dataset, backend=backend, config=config)),
    )
    response = _execute_model_run(module, plan)
    assert response.status_code == 200, response.text
    provenance = seen["r"].artifact_bundle["model_authority"]
    assert provenance["derived_candidate"] is False
    assert provenance["evaluated_artifact_checksum"] == authority["strategy_artifact_checksum"]


@pytest.mark.parametrize(
    "params,expected",
    [({"order_quantity": 9}, "immutable"), ({"short_window": 5, "long_window": 20}, "not parameters")],
)
def test_saved_model_rejects_ungoverned_or_sma_parameters(monkeypatch: pytest.MonkeyPatch, params, expected) -> None:
    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    _authority, plan = _model_run(module, params=params)
    with mock.patch("services.research.vectorbt.adapter.vectorbt_adapter.VectorbtBackend.run") as run:
        response = _execute_model_run(module, plan, params=params)
    assert response.status_code == 400, response.text
    assert expected in response.json()["detail"]
    run.assert_not_called()


def test_caller_cannot_supply_model_authority_outside_the_saved_run(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    _model_run(module, with_model=False)
    stage = {"stage_id": "s1", "stage_type": "prototype_backtest", "dataset": _tw_dataset()}
    response = TestClient(module.app).post("/stages/prototype_backtest/execute", json={
        "stage": stage,
        "plan": {"plan_id": "plan-model-1", "model_authority": _saved_model()},
        "run_id": "run-model-001", "correlation_id": "corr-caller",
    })
    assert response.status_code == 400, response.text
    assert "saved research run" in response.json()["detail"]


def test_saved_model_is_never_run_by_the_stub_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_service_module()
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "stub")
    _authority, plan = _model_run(module)
    response = _execute_model_run(module, plan)
    assert response.status_code == 400, response.text
    assert "canonical strategy artifact" in response.json()["detail"]


def _canceled_run(client: TestClient, key: str, title: str = "t", parameters: dict | None = None) -> dict:
    task = client.post("/api/research-orchestrator/tasks", json={"title": title, "objective": "o"}).json()
    params = parameters if parameters is not None else {
        "stage": {"stage_id": "s1", "stage_type": "prototype_backtest"},
        "plan": {"plan_id": f"plan-{title}", "stages": [{"stage_id": "s1"}]},
    }
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "idempotency_key": key,
            "adapter": "vectorbt",
            "parameters": params,
        },
    ).json()
    client.post(f"/api/research-orchestrator/runs/{run['run_id']}/cancel", json={})
    return run


def test_run_retry_idempotency_is_scoped_to_parent_and_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_service_module()
    client = TestClient(module.app)

    # Bounded local spies at existing dispatch entry points
    stage_dispatch_spy = mock.MagicMock()
    retrain_dispatch_spy = mock.MagicMock()
    monkeypatch.setattr(module, "_progress_plan_stages", stage_dispatch_spy)
    monkeypatch.setattr(module, "_trigger_retrain_execution", retrain_dispatch_spy)

    # Parent A is stage-backed; Parent B is retrain-backed
    parent_a = _canceled_run(client, "dispatch-a", "A")
    parent_b = _canceled_run(
        client,
        "raw-shared",
        "B",
        parameters={"decision_id": "dec-1", "target_artifact_id": "art-1", "work_item_id": "wi-1"},
    )
    url = lambda r: f"/api/research-orchestrator/runs/{r['run_id']}/retry"

    # Reset spies after setup so they only record retry operations
    stage_dispatch_spy.reset_mock()
    retrain_dispatch_spy.reset_mock()

    # Initial persisted task generation is 1
    assert client.get(f"/api/research-orchestrator/tasks/{parent_a['task_id']}").json()["generation"] == 1

    # 1. raw key already used by an unrelated run's initial dispatch must not be returned
    alice_headers = {"Authorization": "Bearer alice:operator", "X-Tenant-Id": "tenant-dev"}
    bob_headers = {"Authorization": "Bearer bob:operator", "X-Tenant-Id": "tenant-dev"}
    first = client.post(
        url(parent_a),
        json={"idempotency_key": "raw-shared", "reason": "Retry A after fix"},
        headers=alice_headers,
    ).json()
    assert first["run_id"] != parent_b["run_id"]
    assert first["parent_run_id"] == parent_a["run_id"]
    assert first["attempt_number"] == 2
    assert stage_dispatch_spy.call_count == 1
    assert retrain_dispatch_spy.call_count == 0

    # 2. retry key colliding with another parent's retry key (parent_b retrain dispatch)
    other = client.post(
        url(parent_b),
        json={"idempotency_key": "raw-shared", "reason": "Retry B after fix"},
        headers=alice_headers,
    ).json()
    assert other["run_id"] != first["run_id"]
    assert other["parent_run_id"] == parent_b["run_id"]
    assert other["attempt_number"] == 2
    assert stage_dispatch_spy.call_count == 1
    assert retrain_dispatch_spy.call_count == 1

    # 3. different actor on same parent is a distinct retry
    other_actor = client.post(
        url(parent_a),
        json={"idempotency_key": "raw-shared", "reason": "Bob retry A"},
        headers=bob_headers,
    ).json()
    assert other_actor["run_id"] not in {first["run_id"], other["run_id"]}
    assert other_actor["parent_run_id"] == parent_a["run_id"]
    assert other_actor["attempt_number"] == 2
    assert stage_dispatch_spy.call_count == 2
    assert retrain_dispatch_spy.call_count == 1

    # 4. exact same-scope replay returns the original child without side effects
    task_a_before = client.get(f"/api/research-orchestrator/tasks/{parent_a['task_id']}").json()
    gen = task_a_before["generation"]
    assert isinstance(gen, int) and gen == 3  # advanced for alice (1->2) and bob (2->3)
    events_count = len(module.store.get_run(parent_a["run_id"])["events"])
    runs_count = len(module.store.list_runs())

    replay = client.post(
        url(parent_a),
        json={"idempotency_key": "raw-shared", "reason": "Retry A after fix"},
        headers=alice_headers,
    ).json()
    assert replay["run_id"] == first["run_id"]
    assert replay["attempt_number"] == first["attempt_number"] == 2
    assert len(module.store.list_runs()) == runs_count
    assert len(module.store.get_run(parent_a["run_id"])["events"]) == events_count
    assert module.store.get_task(parent_a["task_id"])["generation"] == gen
    # No duplicate dispatch on replay
    assert stage_dispatch_spy.call_count == 2
    assert retrain_dispatch_spy.call_count == 1

    # 5. persisted readback/reload and replay against that loaded owner from disk persistence
    reloaded_module = _load_service_module(data_dir=module.DATA_DIR)
    reloaded_stage_spy = mock.MagicMock()
    reloaded_retrain_spy = mock.MagicMock()
    monkeypatch.setattr(reloaded_module, "_progress_plan_stages", reloaded_stage_spy)
    monkeypatch.setattr(reloaded_module, "_trigger_retrain_execution", reloaded_retrain_spy)
    reloaded_client = TestClient(reloaded_module.app)

    # Replay retry against the loaded owner
    reloaded_replay = reloaded_client.post(
        url(parent_a),
        json={"idempotency_key": "raw-shared", "reason": "Retry A after fix"},
        headers=alice_headers,
    ).json()
    assert reloaded_replay["run_id"] == first["run_id"]
    assert reloaded_replay["attempt_number"] == 2
    # Zero duplicate dispatches against reloaded owner
    assert reloaded_stage_spy.call_count == 0
    assert reloaded_retrain_spy.call_count == 0

    # Invariants in persisted reloaded store
    assert reloaded_module.store.get_run(first["run_id"])["run_id"] == first["run_id"]
    alice_children = [
        r for r in reloaded_module.store.list_runs()
        if r.get("parent_run_id") == parent_a["run_id"] and r.get("created_by") == "alice"
    ]
    assert len(alice_children) == 1
    assert alice_children[0]["attempt_number"] == 2
    assert len(reloaded_module.store.get_run(parent_a["run_id"])["events"]) == events_count
    persisted_task = reloaded_module.store.get_task(parent_a["task_id"])
    assert persisted_task["generation"] == gen
    assert isinstance(persisted_task["generation"], int)


def test_run_retry_overlapping_same_scope_requests_create_one_child(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    module = _load_service_module()
    client = TestClient(module.app)

    # Bounded local spy at stage dispatch entry
    dispatch_spy = mock.MagicMock()
    monkeypatch.setattr(module, "_progress_plan_stages", dispatch_spy)

    parent = _canceled_run(client, "d")
    dispatch_spy.reset_mock()

    parent_task_init = client.get(f"/api/research-orchestrator/tasks/{parent['task_id']}").json()
    assert parent_task_init["generation"] == 1

    url = f"/api/research-orchestrator/runs/{parent['run_id']}/retry"
    alice_headers = {"Authorization": "Bearer alice:operator", "X-Tenant-Id": "tenant-dev"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(
                lambda _: client.post(
                    url,
                    json={"idempotency_key": "k", "reason": "Concurrent operator retry"},
                    headers=alice_headers,
                ).json(),
                range(6),
            )
        )

    # Invariant: exactly one child run ID returned across all concurrent responses
    child_ids = {r["run_id"] for r in results}
    assert len(child_ids) == 1
    child_id = next(iter(child_ids))

    # Invariant: child attempt invariant is preserved
    assert all(r["attempt_number"] == 2 for r in results)

    # Invariant: exactly one child in disk store with attempt #2
    children = [r for r in module.store.list_runs() if r.get("parent_run_id") == parent["run_id"]]
    assert len(children) == 1
    assert children[0]["run_id"] == child_id
    assert children[0]["attempt_number"] == 2

    # Invariant: exactly one retry event on parent run
    retried_events = [e for e in module.store.get_run(parent["run_id"])["events"] if e["event_type"] == "run_retried"]
    assert len(retried_events) == 1

    # Invariant: persisted generation field is incremented to 2 and is strictly an int
    persisted_task = module.store.get_task(parent["task_id"])
    assert persisted_task["generation"] == 2
    assert isinstance(persisted_task["generation"], int)
    task_res = client.get(f"/api/research-orchestrator/tasks/{parent['task_id']}").json()
    assert task_res["generation"] == 2

    # Invariant: exactly one dispatch across all 6 overlapping concurrent requests
    assert dispatch_spy.call_count == 1

    # Invariant across reload replay: replay against loaded owner produces no duplicate child/attempt/event/generation/dispatch
    reloaded_module = _load_service_module(data_dir=module.DATA_DIR)
    reloaded_dispatch_spy = mock.MagicMock()
    monkeypatch.setattr(reloaded_module, "_progress_plan_stages", reloaded_dispatch_spy)
    reloaded_client = TestClient(reloaded_module.app)

    reloaded_res = reloaded_client.post(
        url,
        json={"idempotency_key": "k", "reason": "Concurrent operator retry"},
        headers=alice_headers,
    ).json()
    assert reloaded_res["run_id"] == child_id
    assert reloaded_res["attempt_number"] == 2
    assert reloaded_dispatch_spy.call_count == 0
    assert reloaded_module.store.get_task(parent["task_id"])["generation"] == 2
    assert len([r for r in reloaded_module.store.list_runs() if r.get("parent_run_id") == parent["run_id"]]) == 1


def test_retrain_executor_has_no_hardcoded_persona() -> None:
    import inspect

    module = _load_service_module()
    for function in (module._trigger_retrain_execution, module._execute_retrain):
        assert "persona-tw-equity" not in inspect.getsource(function)


@pytest.mark.parametrize("action_type", ["freeze", "rollback", "promote"])
def test_retry_applies_the_same_retrain_action_gate_as_run_creation(
    monkeypatch: pytest.MonkeyPatch, action_type: str
) -> None:
    module = _load_service_module()
    client = TestClient(module.app)
    spy = mock.MagicMock()
    monkeypatch.setattr(module, "_trigger_retrain_execution", spy)
    parameters = {
        "decision_id": "dec-gate", "target_artifact_id": "art-gate", "work_item_id": "wi-gate",
        "action_type": action_type,
    }
    # Run creation: a non-retrain decision never starts the retrain executor.
    parent = _canceled_run(client, "gate-parent", "G", parameters=parameters)
    assert spy.call_count == 0
    # Retry: the second caller of the executor applies the same gate.
    gate_headers = {"Authorization": "Bearer operator-gate:operator", "X-Tenant-Id": "tenant-dev"}
    retried = client.post(
        f"/api/research-orchestrator/runs/{parent['run_id']}/retry",
        json={"idempotency_key": "gate-retry", "reason": "Gate test retry"},
        headers=gate_headers,
    )
    assert retried.status_code == 201, retried.text
    assert spy.call_count == 0
    assert retried.json()["status"] == "queued"

    # A retrain decision (explicit or default action type) does start it, from both callers.
    retrain = dict(parameters, action_type="retrain")
    parent2 = _canceled_run(client, "gate-parent-2", "H", parameters=retrain)
    assert spy.call_count == 1
    retried2 = client.post(
        f"/api/research-orchestrator/runs/{parent2['run_id']}/retry",
        json={"idempotency_key": "gate-retry-2", "reason": "Gate test retrain retry"},
        headers=gate_headers,
    )
    assert retried2.status_code == 201, retried2.text
    assert spy.call_count == 2


def test_cancel_run_stores_typed_cancellation_field_and_event() -> None:
    module = _load_service_module()
    client = TestClient(module.app)

    task = client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Cancel run typed reason", "objective": "template search", "constraints": {"tenant_id": "tenant-dev"}},
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "idempotency_key": "cancel-typed-1",
            "adapter": "stub",
            "parameters": {"action_type": "template_search", "demand_id": "rd-cancel-1"},
        },
    ).json()

    reason = "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills"
    canceled_at = "2026-12-03T18:26:25Z"
    resp = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/cancel",
        json={"reason": reason, "actor_id": "operator", "canceled_at": canceled_at},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "canceled"
    assert body["cancellation_fence"] == canceled_at
    assert body["completed_at"] == canceled_at
    assert body["cancellation"] == {
        "code": "run_canceled",
        "reason": reason,
        "actor": "operator",
        "canceled_at": canceled_at,
    }
    cancel_events = [e for e in body["events"] if e["event_type"] == "run_canceled"]
    assert len(cancel_events) == 1
    assert cancel_events[0]["summary"] == reason
    assert cancel_events[0]["actor"] == "operator"

    # Persisted on research_runs.json and exposed on /runs/{id}/status.
    persisted = module.store.get_run(run["run_id"])
    assert persisted is not None
    assert persisted["cancellation"] == body["cancellation"]
    status_resp = client.get(
        f"/api/research-orchestrator/runs/{run['run_id']}/status",
        headers={"Authorization": "Bearer test-reader:viewer", "X-Tenant-Id": "tenant-dev"},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["cancellation"] == body["cancellation"]

    # Repeat cancel is idempotent and does not duplicate events or mutate cancellation.
    again = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/cancel",
        json={"reason": "different reason", "actor_id": "other"},
    )
    assert again.status_code == 200
    assert again.json()["cancellation"] == body["cancellation"]
    assert len([e for e in again.json()["events"] if e["event_type"] == "run_canceled"]) == 1


def test_cancel_task_writes_typed_cancellation_field_and_event_on_active_runs() -> None:
    module = _load_service_module()
    client = TestClient(module.app)

    task_id = "rtask-cancel-typed"
    module.store.put_task({"task_id": task_id, "id": task_id, "status": "running", "tenant_id": "tenant-dev"})
    module.store.put_run(
        {
            "run_id": "rrun-active-queued",
            "id": "rrun-active-queued",
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "queued",
            "adapter": "stub",
            "parameters": {"action_type": "template_search", "demand_id": "rd-task-cancel"},
            "events": [],
        }
    )
    module.store.put_run(
        {
            "run_id": "rrun-active-running",
            "id": "rrun-active-running",
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "running",
            "adapter": "stub",
            "parameters": {"action_type": "template_search", "demand_id": "rd-task-cancel"},
            "events": [],
        }
    )
    module.store.put_run(
        {
            "run_id": "rrun-already-completed",
            "id": "rrun-already-completed",
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "completed",
            "adapter": "stub",
            "parameters": {"action_type": "template_search", "demand_id": "rd-task-cancel"},
            "events": [],
        }
    )

    reason = "Operator canceled parent task due to memory spike"
    canceled_at = "2026-12-03T19:00:00Z"
    resp = client.post(
        f"/api/research-orchestrator/tasks/{task_id}/cancel",
        json={"reason": reason, "actor_id": "ops-lead", "canceled_at": canceled_at},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "canceled"

    for rid in ("rrun-active-queued", "rrun-active-running"):
        run = module.store.get_run(rid)
        assert run is not None
        assert run["status"] == "canceled"
        assert run["cancellation_fence"] == canceled_at
        assert run["completed_at"] == canceled_at
        assert run["cancellation"] == {
            "code": "run_canceled",
            "reason": reason,
            "actor": "ops-lead",
            "canceled_at": canceled_at,
        }
        cancel_events = [e for e in run["events"] if e["event_type"] == "run_canceled"]
        assert len(cancel_events) == 1
        assert cancel_events[0]["summary"] == reason
        assert cancel_events[0]["actor"] == "ops-lead"

    completed = module.store.get_run("rrun-already-completed")
    assert completed is not None
    assert completed["status"] == "completed"
    assert "cancellation" not in completed
    assert completed["events"] == []


@pytest.mark.parametrize("initial_status", ["queued", "running"])
def test_startup_recovery_writes_typed_cancellation_field_naming_startup_recovery(
    initial_status: str,
) -> None:
    module = _load_service_module()
    stage = {"stage_id": "s1", "stage_type": "prototype_backtest", "dependencies": []}

    # Case 1: fenced run recovered on startup.
    task_fenced = f"rtask-fenced-{initial_status}"
    plan_fenced = {"plan_id": f"plan-{task_fenced}", "task_id": task_fenced, "stages": [stage]}
    module.store.put_task({"task_id": task_fenced, "id": task_fenced, "status": "running"})
    module.store.put_run(
        {
            "run_id": f"rrun-fenced-{initial_status}",
            "id": f"rrun-fenced-{initial_status}",
            "task_id": task_fenced,
            "stage_id": "s1",
            "status": initial_status,
            "cancellation_fence": "2026-12-03T18:00:00Z",
            "adapter": "prototype_backtest",
            "parameters": {"stage": stage, "plan": plan_fenced},
            "events": [],
        }
    )

    # Case 2: active run persisted while task was running, then parent task became canceled/fenced before crash.
    task_canceled = f"rtask-parent-canceled-{initial_status}"
    plan_canceled = {"plan_id": f"plan-{task_canceled}", "task_id": task_canceled, "stages": [stage]}
    module.store.put_task({"task_id": task_canceled, "id": task_canceled, "status": "running"})
    module.store.put_run(
        {
            "run_id": f"rrun-parent-canceled-{initial_status}",
            "id": f"rrun-parent-canceled-{initial_status}",
            "task_id": task_canceled,
            "stage_id": "s1",
            "status": initial_status,
            "adapter": "prototype_backtest",
            "parameters": {"stage": stage, "plan": plan_canceled},
            "events": [],
        }
    )
    module.store.put_task(
        {
            "task_id": task_canceled,
            "id": task_canceled,
            "status": "canceled",
            "cancellation_fence": "2026-12-03T18:05:00Z",
        }
    )

    module.resume_queued_plan_stages()

    fenced = module.store.get_run(f"rrun-fenced-{initial_status}")
    assert fenced is not None
    assert fenced["status"] == "canceled"
    assert fenced["cancellation_fence"] == "2026-12-03T18:00:00Z"
    assert fenced["completed_at"]
    assert fenced["cancellation"]["code"] == "run_canceled"
    assert "startup recovery" in fenced["cancellation"]["reason"].lower()
    assert fenced["cancellation"]["actor"] == "startup_recovery"
    assert any(e["event_type"] == "run_canceled" for e in fenced["events"])

    parent_canceled = module.store.get_run(f"rrun-parent-canceled-{initial_status}")
    assert parent_canceled is not None
    assert parent_canceled["status"] == "canceled"
    assert parent_canceled["cancellation_fence"]
    assert parent_canceled["completed_at"]
    assert parent_canceled["cancellation"]["code"] == "run_canceled"
    assert "startup recovery" in parent_canceled["cancellation"]["reason"].lower()
    assert parent_canceled["cancellation"]["actor"] == "startup_recovery"
    assert any(e["event_type"] == "run_canceled" for e in parent_canceled["events"])


def test_stale_worker_put_run_preserves_cancellation_provenance_and_events() -> None:
    module = _load_service_module()
    client = TestClient(module.app)

    # 1. Real run cancel HTTP route -> stale pre-cancel snapshot put_run (including stale failure/search fields).
    task_id = "rtask-stale-run-cancel"
    module.store.put_task({"task_id": task_id, "id": task_id, "status": "running", "tenant_id": "tenant-dev"})
    module.store.put_run(
        {
            "run_id": "rrun-stale-run-cancel",
            "id": "rrun-stale-run-cancel",
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "running",
            "adapter": "template_demand_gate",
            "parameters": {"action_type": "template_search", "demand_id": "rd-stale-1"},
            "events": [
                {
                    "event_id": "revt-stale-001",
                    "event_type": "run_queued",
                    "summary": "Queued",
                    "actor": "scheduler",
                    "run_id": "rrun-stale-run-cancel",
                    "emitted_at": "2026-12-03T18:20:00Z",
                    "sequence_number": 1,
                }
            ],
        }
    )
    stale_run_snapshot = module.store.get_run("rrun-stale-run-cancel")
    assert stale_run_snapshot is not None

    reason = "Stop this Dev paper attempt after two confirmed 3 GiB Research memory kills"
    canceled_at = "2026-12-03T18:26:25Z"
    resp = client.post(
        "/api/research-orchestrator/runs/rrun-stale-run-cancel/cancel",
        json={"reason": reason, "actor_id": "operator", "canceled_at": canceled_at},
    )
    assert resp.status_code == 200, resp.text

    stale_run_snapshot["status"] = "running"
    stale_run_snapshot["updated_at"] = "2026-12-03T18:26:26Z"
    fenced = module.store.put_run(stale_run_snapshot)
    assert fenced["status"] == "canceled"
    assert fenced["cancellation_fence"] == canceled_at
    assert fenced["completed_at"] == canceled_at
    assert fenced["cancellation"] == {
        "code": "run_canceled",
        "reason": reason,
        "actor": "operator",
        "canceled_at": canceled_at,
    }
    assert any(e["event_type"] == "run_canceled" and e["summary"] == reason for e in fenced["events"])

    # A stale failure/result snapshot cannot inject rejection/template_search over the canceled run.
    stale_late_result = dict(stale_run_snapshot)
    stale_late_result["status"] = "failed"
    stale_late_result["rejection"] = {"detail": "stale_worker_error"}
    stale_late_result["template_search"] = {"reason": "stale_search_reason"}
    fenced_late = module.store.put_run(stale_late_result)
    assert fenced_late["status"] == "canceled"
    assert fenced_late["cancellation"]["reason"] == reason
    assert "rejection" not in fenced_late
    assert "template_search" not in fenced_late

    # 2. Real task cancel HTTP route -> stale pre-cancel snapshot put_run.
    task2_id = "rtask-stale-task-cancel"
    module.store.put_task({"task_id": task2_id, "id": task2_id, "status": "running", "tenant_id": "tenant-dev"})
    module.store.put_run(
        {
            "run_id": "rrun-stale-task-cancel",
            "id": "rrun-stale-task-cancel",
            "task_id": task2_id,
            "tenant_id": "tenant-dev",
            "status": "running",
            "adapter": "template_demand_gate",
            "parameters": {"action_type": "template_search", "demand_id": "rd-stale-2"},
            "events": [],
        }
    )
    stale_task_run = module.store.get_run("rrun-stale-task-cancel")
    assert stale_task_run is not None

    task_reason = "Operator canceled parent task during in-flight template search"
    task_canceled_at = "2026-12-03T18:30:00Z"
    task_resp = client.post(
        f"/api/research-orchestrator/tasks/{task2_id}/cancel",
        json={"reason": task_reason, "actor_id": "ops-lead", "canceled_at": task_canceled_at},
    )
    assert task_resp.status_code == 200, task_resp.text

    stale_task_run["status"] = "running"
    stale_task_run["updated_at"] = "2026-12-03T18:30:01Z"
    fenced_task_run = module.store.put_run(stale_task_run)
    assert fenced_task_run["status"] == "canceled"
    assert fenced_task_run["cancellation_fence"] == task_canceled_at
    assert fenced_task_run["completed_at"] == task_canceled_at
    assert fenced_task_run["cancellation"] == {
        "code": "run_canceled",
        "reason": task_reason,
        "actor": "ops-lead",
        "canceled_at": task_canceled_at,
    }
    assert any(e["event_type"] == "run_canceled" and e["summary"] == task_reason for e in fenced_task_run["events"])

    # 3. Legacy event-only canceled run (no cancellation dict) -> stale put_run still preserves run_canceled event.
    module.store.put_run(
        {
            "run_id": "rrun-legacy-stale",
            "id": "rrun-legacy-stale",
            "task_id": "rtask-legacy-stale",
            "status": "canceled",
            "cancellation_fence": "2026-12-03T18:26:25Z",
            "completed_at": "2026-12-03T18:26:25Z",
            "events": [
                {
                    "event_id": "revt-legacy-cancel",
                    "event_type": "run_canceled",
                    "summary": reason,
                    "actor": "operator",
                    "run_id": "rrun-legacy-stale",
                    "emitted_at": "2026-12-03T18:26:25Z",
                    "sequence_number": 2,
                }
            ],
        }
    )
    fenced_legacy = module.store.put_run(
        {
            "run_id": "rrun-legacy-stale",
            "id": "rrun-legacy-stale",
            "task_id": "rtask-legacy-stale",
            "status": "running",
            "events": [],
        }
    )
    assert fenced_legacy["status"] == "canceled"
    assert any(e["event_type"] == "run_canceled" and e["summary"] == reason for e in fenced_legacy["events"])


def test_execute_template_search_cancel_in_read_put_window_preserves_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_service_module()
    demand = module.research_demand_store.open(
        "tenant-dev",
        {
            "persona_id": "persona-a",
            "mandate": "TW equity",
            "missing_datasets": [],
            "tried_families": [],
            "short_measure": "effective_bets",
            "pool_version": 0,
        },
    )
    task_id = "rtask-ts-window"
    run_id = "rrun-ts-window"
    params = {
        "action_type": "template_search",
        "tenant_id": "tenant-dev",
        "persona_id": "persona-a",
        "demand_id": demand["demand_id"],
    }
    module.store.put_task({"task_id": task_id, "id": task_id, "status": "running", "tenant_id": "tenant-dev"})
    module.store.put_run(
        {
            "run_id": run_id,
            "id": run_id,
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "queued",
            "created_at": "2026-12-03T18:20:00Z",
            "adapter": "template_demand_gate",
            "parameters": params,
            "events": [],
        }
    )

    context_called = []
    monkeypatch.setattr(module, "_launch_template_search", lambda request: context_called.append(True))

    real_put_run = module.store.put_run
    fired = []
    cancel_reason = "Operator canceled inside template_search read/put window"
    canceled_at = "2026-12-03T18:26:25Z"

    def interleaved_put_run(record: Dict[str, Any]) -> Dict[str, Any]:
        if record.get("run_id") == run_id and record.get("status") == "running" and not fired:
            fired.append(True)
            module.cancel_run(
                run_id,
                module.CancelRunBody(reason=cancel_reason, actor_id="operator", canceled_at=canceled_at),
            )
        return real_put_run(record)

    monkeypatch.setattr(module.store, "put_run", interleaved_put_run)
    module._execute_template_search(run_id, params)

    assert fired == [True]
    assert context_called == []
    persisted = module.store.get_run(run_id)
    assert persisted is not None
    assert persisted["status"] == "canceled"
    assert persisted["cancellation_fence"] == canceled_at
    assert persisted["completed_at"] == canceled_at
    assert persisted["cancellation"] == {
        "code": "run_canceled",
        "reason": cancel_reason,
        "actor": "operator",
        "canceled_at": canceled_at,
    }
    assert any(e["event_type"] == "run_canceled" and e["summary"] == cancel_reason for e in persisted["events"])


def test_cancel_task_stale_worker_put_run_race_finalizes_event_completed_at_and_claim() -> None:
    module = _load_service_module()
    store = module.store
    task_id = "rtask-cancel-put-run-race"
    run_id = "rrun-cancel-put-run-race"
    prior_run_id = "rrun-prior-canceled-sibling"
    completed_run_id = "rrun-completed-sibling"

    store.put_task({"task_id": task_id, "id": task_id, "status": "running", "tenant_id": "tenant-dev"})
    store.put_run(
        {
            "run_id": run_id,
            "id": run_id,
            "task_id": task_id,
            "stage_id": "s1",
            "tenant_id": "tenant-dev",
            "status": "running",
            "adapter": "template_demand_gate",
            "parameters": {"action_type": "template_search", "demand_id": "rd-race-1"},
            "events": [
                {
                    "event_id": "revt-race-start",
                    "event_type": "run_started",
                    "summary": "Started",
                    "actor": "worker",
                    "run_id": run_id,
                    "emitted_at": "2026-12-03T23:55:00Z",
                    "sequence_number": 1,
                }
            ],
        }
    )
    prior_event = {
        "event_id": "revt-prior-cancel",
        "event_type": "run_canceled",
        "summary": "Earlier run cancel",
        "actor": "ops-prior",
        "run_id": prior_run_id,
        "emitted_at": "2026-12-03T23:00:00Z",
        "sequence_number": 1,
    }
    store.put_run(
        {
            "run_id": prior_run_id,
            "id": prior_run_id,
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "canceled",
            "cancellation_fence": "2026-12-03T23:00:00Z",
            "completed_at": "2026-12-03T23:00:00Z",
            "cancellation": {
                "code": "run_canceled",
                "reason": "Earlier run cancel",
                "actor": "ops-prior",
                "canceled_at": "2026-12-03T23:00:00Z",
            },
            "events": [prior_event],
        }
    )
    store.append_event(prior_event)
    store.put_run(
        {
            "run_id": completed_run_id,
            "id": completed_run_id,
            "task_id": task_id,
            "tenant_id": "tenant-dev",
            "status": "completed",
            "completed_at": "2026-12-03T22:00:00Z",
            "events": [],
        }
    )
    claim_key = f"agora-stage-claim:{run_id}:s1"
    exec_path = store.data_dir / "stage_executions.json"
    store._put_record(
        exec_path,
        claim_key,
        {
            "status": "in_progress",
            "claim_token": "worker-race",
            "claimed_at": "2026-12-03T23:55:00Z",
            "run_id": run_id,
            "stage_id": "s1",
        },
    )

    stale = store.get_run(run_id)
    assert stale is not None
    parent_persisted = threading.Event()
    worker_done = threading.Event()
    errors: list[str] = []

    def stale_worker() -> None:
        try:
            assert parent_persisted.wait(5), "timed out waiting for parent task cancellation"
            stale["updated_at"] = "2026-12-04T00:00:01Z"
            store.put_run(stale)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(str(exc))
        finally:
            worker_done.set()

    real_put_task = store.put_task
    interleaved = []

    def interleave_parent_cancel(task: dict) -> dict:
        result = real_put_task(task)
        if task.get("status") == "canceled" and not interleaved:
            interleaved.append(True)
            parent_persisted.set()
            assert worker_done.wait(5), "timed out waiting for interleaved stale put_run"
        return result

    canceled_at = "2026-12-04T00:00:00Z"
    reason = "Operator canceled task during concurrent stale worker write"
    thread = threading.Thread(target=stale_worker)
    thread.start()
    try:
        with mock.patch.object(store, "put_task", interleave_parent_cancel):
            canceled_task = module.cancel_task(
                task_id,
                module.CancelRunBody(reason=reason, actor_id="operator", canceled_at=canceled_at),
            )
    finally:
        parent_persisted.set()
        thread.join(5)

    assert not thread.is_alive()
    assert not errors, errors
    assert interleaved == [True]
    assert canceled_task["status"] == "canceled"
    assert canceled_task["cancellation_fence"] == canceled_at

    persisted = store.get_run(run_id)
    assert persisted is not None
    assert persisted["status"] == "canceled"
    assert persisted["cancellation_fence"] == canceled_at
    assert persisted["completed_at"] == canceled_at
    assert persisted["cancellation"] == {
        "code": "run_canceled",
        "reason": reason,
        "actor": "operator",
        "canceled_at": canceled_at,
    }
    assert any(e["event_type"] == "run_started" for e in persisted["events"])
    embedded_cancel_events = [e for e in persisted["events"] if e["event_type"] == "run_canceled"]
    assert len(embedded_cancel_events) == 1
    assert embedded_cancel_events[0]["summary"] == reason
    assert embedded_cancel_events[0]["actor"] == "operator"

    stored_cancel_events = [e for e in store.list_events(run_id) if e["event_type"] == "run_canceled"]
    assert len(stored_cancel_events) == 1
    assert stored_cancel_events[0]["event_id"] == embedded_cancel_events[0]["event_id"]
    assert stored_cancel_events[0]["summary"] == reason
    assert stored_cancel_events[0]["actor"] == "operator"

    claim = store._get_record(exec_path, claim_key)
    assert claim is not None
    assert claim["status"] == "canceled"
    assert claim["updated_at"] == canceled_at

    # Prior canceled and completed siblings remain untouched.
    prior = store.get_run(prior_run_id)
    assert prior is not None
    assert prior["cancellation"]["reason"] == "Earlier run cancel"
    assert prior["completed_at"] == "2026-12-03T23:00:00Z"
    assert len([e for e in prior["events"] if e["event_type"] == "run_canceled"]) == 1
    assert len([e for e in store.list_events(prior_run_id) if e["event_type"] == "run_canceled"]) == 1

    completed = store.get_run(completed_run_id)
    assert completed is not None
    assert completed["status"] == "completed"
    assert "cancellation" not in completed
    assert completed["events"] == []

    # Repeat cancel_task is idempotent: no duplicate run_canceled events or metadata overwrite.
    repeat_task = module.cancel_task(
        task_id,
        module.CancelRunBody(reason="Repeat cancel", actor_id="other", canceled_at="2026-12-04T00:05:00Z"),
    )
    assert repeat_task["cancellation_fence"] == canceled_at
    assert repeat_task["cancellation"]["reason"] == reason
    persisted_after_repeat = store.get_run(run_id)
    assert persisted_after_repeat is not None
    assert persisted_after_repeat["cancellation"] == persisted["cancellation"]
    assert persisted_after_repeat["completed_at"] == canceled_at
    assert len([e for e in persisted_after_repeat["events"] if e["event_type"] == "run_canceled"]) == 1
    assert len([e for e in store.list_events(run_id) if e["event_type"] == "run_canceled"]) == 1


def _strict_retry_jwt(
    *,
    secret: str,
    sub: str,
    roles: list[str],
    tenant_id: str = "tenant-dev",
    issuer: str = "pantheon-test-issuer",
    audience: str = "pantheon-test-audience",
) -> str:
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256

    now = int(time.time())
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles,
            "tenant_id": tenant_id,
            "allowed_tenants": [tenant_id],
            "iss": issuer,
            "aud": audience,
            "iat": now,
            "exp": now + 3600,
        },
        secret=secret,
    )


def test_retry_run_requires_verified_bearer_and_denies_viewer_and_cross_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "retry-strict-auth-test-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")

    module = _load_service_module()
    client = TestClient(module.app)

    task = client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Auth retry test",
            "objective": "template search",
            "constraints": {"tenant_id": "tenant-dev"},
        },
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={"adapter": "stub", "parameters": {"action_type": "template_search", "demand_id": "rd-auth-1"}},
    ).json()
    assert client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/cancel",
        json={"reason": "Operator stop", "actor_id": "operator-a"},
    ).status_code == 200

    url = f"/api/research-orchestrator/runs/{run['run_id']}/retry"
    body = {"reason": "Attempt unauthorized retry", "actor_id": "Human/Ops"}

    # 1. Anonymous caller -> 401
    assert client.post(url, json=body).status_code == 401

    # 2. Structured token rejected in strict mode -> 401
    assert client.post(
        url,
        json=body,
        headers={"Authorization": "Bearer Human/Ops:operator", "X-Tenant-Id": "tenant-dev"},
    ).status_code == 401

    # 3. Bad JWT signature -> 401
    bad_jwt = _strict_retry_jwt(secret="wrong-secret-012345678901234567890123", sub="spoof", roles=["operator"])
    assert client.post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {bad_jwt}", "X-Tenant-Id": "tenant-dev"},
    ).status_code == 401

    # 4. Viewer-role JWT (such as persona-pool-cycle's read-only token) -> 403
    viewer_jwt = _strict_retry_jwt(secret=secret, sub="persona-pool-cycle", roles=["viewer"], tenant_id="tenant-dev")
    assert client.post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {viewer_jwt}", "X-Tenant-Id": "tenant-dev"},
    ).status_code == 403

    # 5. Cross-tenant operator JWT -> 403
    other_tenant_jwt = _strict_retry_jwt(secret=secret, sub="operator-other", roles=["operator"], tenant_id="tenant-b")
    assert client.post(
        url,
        json=body,
        headers={"Authorization": f"Bearer {other_tenant_jwt}", "X-Tenant-Id": "tenant-b"},
    ).status_code == 403

    # Parent run and canceled task remain untouched by all denied attempts.
    assert len(module.store.list_runs()) == 1
    assert module.store.get_task(task["task_id"])["status"] == "canceled"
    assert module.store.get_task(task["task_id"]).get("cancellation_fence") is not None


def test_retry_run_requires_non_empty_reason_422(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "retry-reason-validation-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")

    module = _load_service_module()
    client = TestClient(module.app)

    task = client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Reason required", "objective": "template search", "tenant_id": "tenant-dev"},
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={"adapter": "stub"},
    ).json()
    assert client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/cancel",
        json={"reason": "Stop", "actor_id": "operator-a"},
    ).status_code == 200

    op_jwt = _strict_retry_jwt(secret=secret, sub="operator-a", roles=["operator"], tenant_id="tenant-dev")
    headers = {"Authorization": f"Bearer {op_jwt}", "X-Tenant-Id": "tenant-dev"}
    url = f"/api/research-orchestrator/runs/{run['run_id']}/retry"

    assert client.post(url, headers=headers).status_code == 422
    assert client.post(url, json={}, headers=headers).status_code == 422
    assert client.post(url, json={"reason": ""}, headers=headers).status_code == 422
    assert client.post(url, json={"reason": "   "}, headers=headers).status_code == 422
    assert len(module.store.list_runs()) == 1


def test_retry_run_records_verified_actor_on_behalf_of_typed_retry_events_and_fence_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "retry-typed-audit-secret-01234567890123"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")

    module = _load_service_module()
    monkeypatch.setattr(module, "_trigger_retrain_execution", lambda *_a, **_k: None)
    client = TestClient(module.app)

    task = client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Typed retry record", "objective": "template search", "constraints": {"tenant_id": "tenant-dev"}},
    ).json()
    run = client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={
            "adapter": "stub",
            "parameters": {"action_type": "template_search", "demand_id": "rd-796e24e24bf2055d3c42"},
        },
    ).json()
    cancel_ts = "2026-12-03T18:26:25Z"
    assert client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/cancel",
        json={"reason": "Stop after 3 GiB OOM", "actor_id": "operator-a", "canceled_at": cancel_ts},
    ).status_code == 200

    # Caller sends spoofed actor_id="Human/Ops" without on_behalf_of: verified principal wins.
    op_jwt = _strict_retry_jwt(secret=secret, sub="verified-operator-1", roles=["operator"], tenant_id="tenant-dev")
    retry_ts = "2026-12-04T12:00:00Z"
    retry_reason = "Operator approved retry after survivorship cold-read bound landed"
    resp = client.post(
        f"/api/research-orchestrator/runs/{run['run_id']}/retry",
        json={
            "actor_id": "Human/Ops",
            "reason": retry_reason,
            "requested_at": retry_ts,
            "idempotency_key": "retry-audit-1",
        },
        headers={"Authorization": f"Bearer {op_jwt}", "X-Tenant-Id": "tenant-dev"},
    )
    assert resp.status_code == 201, resp.text
    new_run = resp.json()

    assert new_run["created_by"] == "verified-operator-1"
    assert new_run["retry"] == {
        "code": "run_retried",
        "reason": retry_reason,
        "actor": "verified-operator-1",
        "on_behalf_of": None,
        "parent_run_id": run["run_id"],
        "retried_at": retry_ts,
    }

    queued_events = [e for e in new_run["events"] if e["event_type"] == "run_queued"]
    assert len(queued_events) == 1
    assert queued_events[0]["actor"] == "verified-operator-1"
    assert queued_events[0]["reason"] == retry_reason
    assert retry_reason in queued_events[0]["summary"]

    parent_after = module.store.get_run(run["run_id"])
    assert parent_after is not None
    retried_events = [e for e in parent_after["events"] if e["event_type"] == "run_retried"]
    assert len(retried_events) == 1
    assert retried_events[0]["actor"] == "verified-operator-1"
    assert retried_events[0]["reason"] == retry_reason
    assert retry_reason in retried_events[0]["summary"]

    # Task cancellation_fence cleared and audited with who cleared it and why.
    task_after = module.store.get_task(task["task_id"])
    assert task_after is not None
    assert task_after["status"] == "running"
    assert "cancellation_fence" not in task_after
    assert "cancellation" not in task_after
    cleared = task_after["cancellation_fence_cleared"]
    assert cleared["cleared_at"] == retry_ts
    assert cleared["cleared_by"] == "verified-operator-1"
    assert cleared["actor"] == "verified-operator-1"
    assert cleared["on_behalf_of"] is None
    assert cleared["reason"] == retry_reason
    assert cleared["previous_cancellation_fence"] == cancel_ts
    assert cleared["parent_run_id"] == run["run_id"]
    assert cleared["retry_run_id"] == new_run["run_id"]

    # Status route exposes the typed retry record too.
    status_resp = client.get(
        f"/api/research-orchestrator/runs/{new_run['run_id']}/status",
        headers={"Authorization": f"Bearer {op_jwt}", "X-Tenant-Id": "tenant-dev"},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["retry"] == new_run["retry"]

    # Service principal forwarding on_behalf_of records both verified principal and on_behalf_of.
    assert client.post(
        f"/api/research-orchestrator/runs/{new_run['run_id']}/cancel",
        json={"reason": "Second halt", "actor_id": "operator-b", "canceled_at": "2026-12-04T12:05:00Z"},
    ).status_code == 200
    svc_jwt = _strict_retry_jwt(secret=secret, sub="control-plane-bff", roles=["service"], tenant_id="tenant-dev")
    resp2 = client.post(
        f"/api/research-orchestrator/runs/{new_run['run_id']}/retry",
        json={
            "actor_id": "spoofed-ignored",
            "on_behalf_of": "signed-in-operator-b",
            "reason": "BFF forwarded retry for signed-in operator",
            "requested_at": "2026-12-04T12:10:00Z",
        },
        headers={"Authorization": f"Bearer {svc_jwt}", "X-Tenant-Id": "tenant-dev"},
    )
    assert resp2.status_code == 201, resp2.text
    run3 = resp2.json()
    assert run3["created_by"] == "control-plane-bff"
    assert run3["retry"]["actor"] == "control-plane-bff"
    assert run3["retry"]["on_behalf_of"] == "signed-in-operator-b"
    assert run3["retry"]["reason"] == "BFF forwarded retry for signed-in operator"
    task_after_2 = module.store.get_task(task["task_id"])
    assert task_after_2["cancellation_fence_cleared"]["actor"] == "control-plane-bff"
    assert task_after_2["cancellation_fence_cleared"]["on_behalf_of"] == "signed-in-operator-b"


def test_tenant_scoped_task_and_run_reads_carry_independent_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "scoped-read-auth-test-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")
    module = _load_service_module()
    client = TestClient(module.app)

    def make(title: str, tenant: str | None) -> dict:
        constraints = {"tenant_id": tenant} if tenant else {}
        task = client.post("/api/research-orchestrator/tasks", json={
            "title": title, "objective": "template search", "constraints": constraints,
        }).json()
        run = client.post(f"/api/research-orchestrator/tasks/{task['task_id']}/runs", json={
            "adapter": "stub", "parameters": {"action_type": "template_search", "demand_id": "rd-" + title},
        }).json()
        return {"task": task["task_id"], "run": run["run_id"]}

    a1, a2, b1, legacy = make("a1", "tenant-a"), make("a2", "tenant-a"), make("b1", "tenant-b"), make("old", None)

    def headers(tenant: str, roles=("viewer",)) -> dict:
        token = _strict_retry_jwt(secret=secret, sub="reader", roles=list(roles), tenant_id=tenant)
        return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}

    tasks = client.get("/api/research-orchestrator/tasks", headers=headers("tenant-a"))
    assert tasks.status_code == 200
    assert {t["task_id"] for t in tasks.json()} == {a1["task"], a2["task"]}
    assert tasks.headers["X-Total-Count"] == "2"
    assert tasks.headers["X-Export-Total-Count"] == "4"
    assert tasks.headers["X-Excluded-Unscoped-Count"] == "1"

    runs = client.get("/api/research-orchestrator/runs", headers=headers("tenant-b"))
    assert runs.status_code == 200
    assert [r["run_id"] for r in runs.json()] == [b1["run"]]
    assert runs.headers["X-Total-Count"] == "1"
    assert runs.headers["X-Export-Total-Count"] == "4"

    # Another tenant cannot read tenant-a rows by claiming its header.
    token_b = _strict_retry_jwt(secret=secret, sub="reader", roles=["viewer"], tenant_id="tenant-b")
    spoof = client.get("/api/research-orchestrator/tasks",
                       headers={"Authorization": f"Bearer {token_b}", "X-Tenant-Id": "tenant-a"})
    assert spoof.status_code == 403
    assert client.get("/api/research-orchestrator/tasks", headers={"Authorization": "Bearer bad.token.x",
                                                                   "X-Tenant-Id": "tenant-a"}).status_code == 401
    assert legacy["run"] not in {r["run_id"] for r in runs.json()}
    # A verified read with task_id/status keeps the tenant scope and the totals.
    filtered = client.get("/api/research-orchestrator/runs", params={"task_id": a1["task"]},
                          headers=headers("tenant-a"))
    assert [r["run_id"] for r in filtered.json()] == [a1["run"]]
    assert filtered.headers["X-Total-Count"] == "2" and filtered.headers["X-Export-Total-Count"] == "4"
    other = client.get("/api/research-orchestrator/runs", params={"task_id": b1["task"]},
                       headers=headers("tenant-a"))
    assert other.json() == []

    # Totals, ownership and matches come from one store snapshot, so a concurrent write cannot split them.
    reads, list_runs = [], module.store.list_runs
    with monkeypatch.context() as patch:
        patch.setattr(module.store, "list_runs", lambda: reads.append(1) or list_runs())
        assert client.get("/api/research-orchestrator/runs", params={"task_id": a1["task"]},
                          headers=headers("tenant-a")).status_code == 200
    assert len(reads) == 1

    # An orphan run (its parent task removed) has no knowable owner: the read fails, never shrinks.
    import json
    module.store.tasks_path.write_text(json.dumps({
        k: v for k, v in module.store.task_snapshot().items() if k != a1["task"]}))
    for params in ({}, {"task_id": b1["task"]}, {"status": "completed"}):
        orphaned = client.get("/api/research-orchestrator/runs", params=params, headers=headers("tenant-b"))
        assert orphaned.status_code >= 500, (params, orphaned.status_code)


def test_verified_run_reads_use_run_stamp_for_legacy_unstamped_parent_hosted_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "legacy-parent-owner-test-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")
    module = _load_service_module()
    client = TestClient(module.app)

    # Real hosted row shape: unstamped legacy parent with environment only.
    module.store.put_task({
        "task_id": "rtask-20261016-003",
        "title": "Legacy research task",
        "objective": "Hosted shape legacy task without tenant stamp",
        "constraints": {"environment": "research"},
        "created_at": "2026-10-16T01:00:00Z",
    })
    module.store.put_run({
        "run_id": "rrun-20261016-006",
        "task_id": "rtask-20261016-003",
        "adapter": "vectorbt",
        "status": "completed",
        "tenant_id": "tenant-dev",
        "parameters": {"tenant_id": "tenant-dev", "strategy_id": "strat-legacy-006"},
        "created_at": "2026-10-16T01:06:00Z",
    })
    module.store.put_run({
        "run_id": "rrun-20261016-007",
        "task_id": "rtask-20261016-003",
        "adapter": "evidence_synthesis",
        "status": "failed",
        "tenant_id": "tenant-dev",
        "parameters": {"tenant_id": "tenant-dev", "stage": "evidence_synthesis"},
        "created_at": "2026-10-16T01:07:00Z",
    })
    # Unstamped run under unstamped parent: returned to no tenant, kept in export total.
    module.store.put_run({
        "run_id": "rrun-20261016-008",
        "task_id": "rtask-20261016-003",
        "adapter": "stub",
        "status": "completed",
        "parameters": {},
        "created_at": "2026-10-16T01:08:00Z",
    })
    # Stamped tenant-dev parent with unstamped run: follows parent tenant-dev.
    module.store.put_task({
        "task_id": "rtask-20261224-001",
        "title": "Stamped dev parent",
        "objective": "Verify unstamped run inherits parent stamp",
        "constraints": {"tenant_id": "tenant-dev", "environment": "research"},
        "created_at": "2026-12-24T01:00:00Z",
    })
    module.store.put_run({
        "run_id": "rrun-20261224-001",
        "task_id": "rtask-20261224-001",
        "adapter": "stub",
        "status": "completed",
        "parameters": {},
        "created_at": "2026-12-24T01:01:00Z",
    })
    # Stamped tenant-other parent with stamped tenant-other run.
    module.store.put_task({
        "task_id": "rtask-20261224-002",
        "title": "Stamped other parent",
        "objective": "Verify cross-tenant isolation",
        "constraints": {"tenant_id": "tenant-other", "environment": "research"},
        "created_at": "2026-12-24T01:02:00Z",
    })
    module.store.put_run({
        "run_id": "rrun-20261224-002",
        "task_id": "rtask-20261224-002",
        "adapter": "stub",
        "status": "completed",
        "tenant_id": "tenant-other",
        "parameters": {"tenant_id": "tenant-other"},
        "created_at": "2026-12-24T01:03:00Z",
    })

    tasks_before = module.store.tasks_path.read_text(encoding="utf-8")
    runs_before = module.store.runs_path.read_text(encoding="utf-8")

    def headers(tenant: str) -> dict[str, str]:
        token = _strict_retry_jwt(secret=secret, sub="reader", roles=["viewer"], tenant_id=tenant)
        return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}

    # Unpaged reads.
    dev_all = client.get("/api/research-orchestrator/runs", headers=headers("tenant-dev"))
    assert dev_all.status_code == 200, dev_all.text
    dev_ids = [r["run_id"] for r in dev_all.json()]
    assert len(dev_ids) == 3
    assert set(dev_ids) == {"rrun-20261016-006", "rrun-20261016-007", "rrun-20261224-001"}
    assert dev_all.headers["X-Total-Count"] == "3"
    assert dev_all.headers["X-Export-Total-Count"] == "5"

    other_all = client.get("/api/research-orchestrator/runs", headers=headers("tenant-other"))
    assert other_all.status_code == 200, other_all.text
    assert [r["run_id"] for r in other_all.json()] == ["rrun-20261224-002"]
    assert other_all.headers["X-Total-Count"] == "1"
    assert other_all.headers["X-Export-Total-Count"] == "5"

    # Filtered by task_id.
    dev_task = client.get(
        "/api/research-orchestrator/runs",
        params={"task_id": "rtask-20261016-003"},
        headers=headers("tenant-dev"),
    )
    assert dev_task.status_code == 200, dev_task.text
    assert {r["run_id"] for r in dev_task.json()} == {"rrun-20261016-006", "rrun-20261016-007"}
    assert dev_task.headers["X-Total-Count"] == "3"
    assert dev_task.headers["X-Export-Total-Count"] == "5"

    other_task = client.get(
        "/api/research-orchestrator/runs",
        params={"task_id": "rtask-20261016-003"},
        headers=headers("tenant-other"),
    )
    assert other_task.status_code == 200, other_task.text
    assert other_task.json() == []
    assert other_task.headers["X-Total-Count"] == "1"
    assert other_task.headers["X-Export-Total-Count"] == "5"

    # Filtered by status.
    dev_completed = client.get(
        "/api/research-orchestrator/runs",
        params={"status": "completed"},
        headers=headers("tenant-dev"),
    )
    assert dev_completed.status_code == 200, dev_completed.text
    assert {r["run_id"] for r in dev_completed.json()} == {"rrun-20261016-006", "rrun-20261224-001"}
    assert dev_completed.headers["X-Total-Count"] == "3"
    assert dev_completed.headers["X-Export-Total-Count"] == "5"

    dev_failed = client.get(
        "/api/research-orchestrator/runs",
        params={"status": "failed"},
        headers=headers("tenant-dev"),
    )
    assert dev_failed.status_code == 200, dev_failed.text
    assert {r["run_id"] for r in dev_failed.json()} == {"rrun-20261016-007"}
    assert dev_failed.headers["X-Total-Count"] == "3"
    assert dev_failed.headers["X-Export-Total-Count"] == "5"

    other_failed = client.get(
        "/api/research-orchestrator/runs",
        params={"status": "failed"},
        headers=headers("tenant-other"),
    )
    assert other_failed.status_code == 200, other_failed.text
    assert other_failed.json() == []
    assert other_failed.headers["X-Total-Count"] == "1"
    assert other_failed.headers["X-Export-Total-Count"] == "5"

    # Filtered by both task_id and status.
    dev_both = client.get(
        "/api/research-orchestrator/runs",
        params={"task_id": "rtask-20261016-003", "status": "completed"},
        headers=headers("tenant-dev"),
    )
    assert dev_both.status_code == 200, dev_both.text
    assert {r["run_id"] for r in dev_both.json()} == {"rrun-20261016-006"}
    assert dev_both.headers["X-Total-Count"] == "3"
    assert dev_both.headers["X-Export-Total-Count"] == "5"

    # Unauthenticated read is now rejected (fail closed).
    anon = client.get("/api/research-orchestrator/runs")
    assert anon.status_code in (401, 403), anon.text
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-006"
    ).status_code in (401, 403)
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-006/status"
    ).status_code in (401, 403)
    # Cross-tenant detail and status reads return 404 (non-disclosure).
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-006",
        headers=headers("tenant-other"),
    ).status_code == 404
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-006/status",
        headers=headers("tenant-other"),
    ).status_code == 404
    # Unstamped run under unstamped parent is not disclosed to any tenant.
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-008",
        headers=headers("tenant-dev"),
    ).status_code == 404
    # Own-tenant detail read succeeds (minimal legacy fixture omits /status mode fields).
    assert client.get(
        "/api/research-orchestrator/runs/rrun-20261016-006",
        headers=headers("tenant-dev"),
    ).status_code == 200

    # No stored record is rewritten.
    assert module.store.tasks_path.read_text(encoding="utf-8") == tasks_before
    assert module.store.runs_path.read_text(encoding="utf-8") == runs_before


@pytest.mark.parametrize(
    ("case_name", "task_id", "bad_run"),
    [
        (
            "row_vs_parameters_conflict_under_unstamped_parent",
            "rtask-20261016-003",
            {
                "run_id": "rrun-bad-params-conflict",
                "task_id": "rtask-20261016-003",
                "adapter": "vectorbt",
                "status": "completed",
                "tenant_id": "tenant-dev",
                "parameters": {"tenant_id": "tenant-other"},
            },
        ),
        (
            "row_vs_metadata_conflict_under_unstamped_parent",
            "rtask-20261016-003",
            {
                "run_id": "rrun-bad-meta-conflict",
                "task_id": "rtask-20261016-003",
                "adapter": "evidence_synthesis",
                "status": "completed",
                "tenant_id": "tenant-dev",
                "parameters": {},
                "metadata": {"tenantId": "tenant-other"},
            },
        ),
        (
            "run_disagrees_with_stamped_parent",
            "rtask-20261224-001",
            {
                "run_id": "rrun-bad-parent-mismatch",
                "task_id": "rtask-20261224-001",
                "adapter": "stub",
                "status": "completed",
                "tenant_id": "tenant-other",
                "parameters": {"tenant_id": "tenant-other"},
            },
        ),
        (
            "missing_parent_task",
            "rtask-missing-parent",
            {
                "run_id": "rrun-bad-missing-parent",
                "task_id": "rtask-missing-parent",
                "adapter": "vectorbt",
                "status": "completed",
                "tenant_id": "tenant-dev",
                "parameters": {"tenant_id": "tenant-dev"},
            },
        ),
    ],
)
def test_verified_run_reads_fail_closed_on_missing_parent_or_conflicting_stamps(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    task_id: str,
    bad_run: dict,
) -> None:
    secret = "legacy-parent-failclosed-secret-0123456789"
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", "pantheon-test-issuer")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", "pantheon-test-audience")
    module = _load_service_module()
    client = TestClient(module.app)

    module.store.put_task({
        "task_id": "rtask-20261016-003",
        "title": "Legacy unstamped parent",
        "objective": "Hosted shape without tenant",
        "constraints": {"environment": "research"},
    })
    module.store.put_task({
        "task_id": "rtask-20261224-001",
        "title": "Stamped dev parent",
        "objective": "Conflict check",
        "constraints": {"tenant_id": "tenant-dev", "environment": "research"},
    })
    module.store.put_run(bad_run)

    token = _strict_retry_jwt(secret=secret, sub="reader", roles=["viewer"], tenant_id="tenant-dev")
    headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}

    for params in ({}, {"task_id": task_id}, {"status": "completed"}):
        resp = client.get("/api/research-orchestrator/runs", params=params, headers=headers)
        assert resp.status_code == 503, (case_name, params, resp.status_code, resp.text)
        assert resp.json() == {"detail": "Incomplete research source read"}, (case_name, params, resp.json())
