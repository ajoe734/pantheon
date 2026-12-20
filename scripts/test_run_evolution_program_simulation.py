from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from scripts import run_evolution_program_simulation as simulation
from scripts.run_evolution_program_simulation import (
    REPO_ROOT,
    SHARED_POLICY_PATH,
    SimulationConfig,
    SimulationRefusalError,
    run_simulation,
    validate_simulation_config,
)


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"allow_broker_orders": True}, "broker_capital_refused"),
        ({"allow_capital_writes": True}, "broker_capital_refused"),
        ({"allow_shared_policy_mutation": True}, "shared_policy_mutation_refused"),
        ({"tenant_id": "default"}, "non_synthetic_tenant_refused"),
        ({"tenant_id": "tenant-dev"}, "non_synthetic_tenant_refused"),
        ({"tenant_id": "production"}, "non_synthetic_tenant_refused"),
        ({"tenant_id": "regular-tenant-20261107"}, "non_synthetic_tenant_refused"),
        ({"data_scope": "natural"}, "non_synthetic_data_scope_refused"),
        ({"data_scope": "production"}, "non_synthetic_data_scope_refused"),
        ({"deployment_stage": "live"}, "non_paper_stage_refused"),
        ({"deployment_stage": "canary"}, "non_paper_stage_refused"),
        ({"execution_mode": "live"}, "non_paper_mode_refused"),
        (
            {"target_url": "https://pantheon-dev-bff.example.com"},
            "non_local_target_refused",
        ),
        ({"target_url": "http://10.128.0.5:8088"}, "non_local_target_refused"),
        (
            {"work_dir": Path("/tmp/pantheon/evolution")},
            "shared_state_path_refused",
        ),
        (
            {"work_dir": REPO_ROOT / "services" / "evolution"},
            "shared_state_path_refused",
        ),
    ],
)
def test_simulation_refusal_guards_fail_closed(
    kwargs: dict, expected_code: str
) -> None:
    config = SimulationConfig(**kwargs)
    with pytest.raises(SimulationRefusalError, match=expected_code):
        validate_simulation_config(config)
    with pytest.raises(SimulationRefusalError, match=expected_code):
        run_simulation(config)


def test_capital_reader_only_serves_the_bound_tenant_and_binding() -> None:
    app = simulation._build_capital_owner_app(
        token="test", tenant_id="tenant-sim", pcb_id="pcb-sim",
        pool_id="pool-sim", persona_id="persona-sim",
    )
    headers = {"Authorization": "Bearer test", "X-Tenant-Id": "tenant-sim"}
    with TestClient(app) as client:
        path = "/api/bindings/pcb-sim"
        assert client.get(path, headers=headers).json()["persona_id"] == "persona-sim"
        assert client.get(path).status_code == 401
        assert client.get(path, headers={**headers, "X-Tenant-Id": "other"}).status_code == 403
        assert client.get("/api/bindings/other", headers=headers).status_code == 404
        assert client.post(path, headers=headers).status_code == 405


def test_missing_binding_stops_before_qualification(tmp_path, monkeypatch) -> None:
    build = simulation._build_capital_owner_app

    def missing_binding(**kwargs):
        return build(**{**kwargs, "pcb_id": "other-synthetic-binding"})

    monkeypatch.setattr(simulation, "_build_capital_owner_app", missing_binding)
    with pytest.raises(RuntimeError, match="Expected one qualification decision, got 0.*skipped_incidents"):
        run_simulation(SimulationConfig(work_dir=tmp_path))
    assert not list(tmp_path.iterdir())


@pytest.fixture(scope="module")
def better_retrain(tmp_path_factory):
    """Keep snapshots across simulation cleanup, sharing one real backtest with the negative cases."""
    from services.research.alpha_replication import evolution_search
    from services.research.alpha_replication.shared_stores import SharedReplicationGate

    judged, requests, runs, families = [], [], [], []
    judge = evolution_search.judge_child_out_of_sample
    evaluate = SharedReplicationGate.evaluate_candidate
    http = simulation._http_json

    def observe_judge(child, **kwargs):
        judged.append(copy.deepcopy(child))
        return judge(child, **kwargs)

    def observe_gate(self, request):
        requests.append(copy.deepcopy(request))
        return evaluate(self, request)

    def observe_readback(method, url, **kwargs):
        status, data = http(method, url, **kwargs)
        path = urlsplit(url).path
        if method == "GET" and status == 200:
            if path.startswith("/api/research-orchestrator/runs/"):
                runs.append(copy.deepcopy(data))
            if path.endswith("/strategy-artifacts") and "/registry/strategies/" in path:
                families.append(copy.deepcopy(data))
        return status, data

    tmp_path = tmp_path_factory.mktemp("better-retrain")
    policy_digest_before = hashlib.sha256(SHARED_POLICY_PATH.read_bytes()).hexdigest()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(evolution_search, "judge_child_out_of_sample", observe_judge)
        patch.setattr(SharedReplicationGate, "evaluate_candidate", observe_gate)
        patch.setattr(simulation, "_http_json", observe_readback)
        report = run_simulation(
            SimulationConfig(work_dir=tmp_path, target_url="http://127.0.0.1:0", retrain_variant="better")
        )
    assert hashlib.sha256(SHARED_POLICY_PATH.read_bytes()).hexdigest() == policy_digest_before
    assert len(judged) == len(requests) == len(runs) == len(families) == 1
    entries = {view["entry"]["registry_id"]: view["entry"] for view in families[0]}
    return report, judged[0], requests[0], runs[0], entries


def _assert_retrain_content(evaluated, registered):
    # Both IDs are verified separately. Never strip lineage, parameters or nested identity fields.
    def content(artifact):
        return {key: value for key, value in artifact.items() if key != "artifact_id"}

    left, right = content(evaluated), content(registered)
    assert left == right
    # Python considers 2 and 2.0 equal, but the artifact checksum distinguishes their JSON types.
    assert json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _verify_readback(run, judged, entry, request):
    from services.research.alpha_replication.evolution_search import verify_retrain_candidate
    from services.research.replication.gate import BacktestRunStore

    verify_retrain_candidate(
        entry, judged=judged, registry_id=run["candidate_artifact_id"], tenant_id=run["parameters"]["tenant_id"],
        verdict=run["out_of_sample_gate"], child_context={}, persona_id=run["persona_id"],
        evaluation_digest=BacktestRunStore.evaluation_digest(request.backtest_evaluation),
    )


def test_non_pool_retrain_binds_the_gate_input_to_registry_readback(better_retrain):
    from services.registry.strategy_artifact import strategy_artifact_checksum

    report, judged, request, run, entries = better_retrain
    result = report["research_execution"]
    decision = report["qualification"]["decision_id"]
    assert decision == result["decision_readback"]["decision_id"] == run["parameters"]["decision_id"]
    assert decision == request.source_task_id == request.metadata["decision_id"]
    assert run["run_id"] == result["run_id"]
    assert request.metadata["tenant_id"] == run["parameters"]["tenant_id"] == simulation.DEFAULT_SYNTHETIC_TENANT
    assert not run["parameters"].get("pool_member")
    parent_id = run["parameters"]["target_artifact_id"]
    assert parent_id == simulation.DEFAULT_SYNTHETIC_ARTIFACT_ID
    parent = entries[parent_id]["metadata"]["strategy_artifact"]
    assert parent["version"] == run["parameters"]["target_version"] == "1.0.0"

    # #8908 preserved two different SHA-256 inputs. Each ID belongs to its own envelope.
    def child_id(source):
        return f"{parent_id}-retrain-{hashlib.sha256(source.encode()).hexdigest()[:10]}"

    oos_id = child_id(f"{decision}|retrain")
    registry_id = child_id(decision)
    gate = result["out_of_sample_gate"]
    assert gate["child_artifact_id"] == judged["artifact_id"] == oos_id
    assert request.candidate_id == f"{decision}:{oos_id}"
    assert request.research_handoff["strategy_artifact"] == judged
    evaluation = request.backtest_evaluation
    assert evaluation["backtest_run_id"] == gate["backtest_run_id"] == f"bt-{decision}-{oos_id}"
    identity = evaluation["strategy_artifact"]
    assert identity["checksum"] == request.metadata["strategy_artifact_checksum"] == strategy_artifact_checksum(judged)
    for key in ("artifact_id", "strategy_id", "version", "parameters"):
        assert identity[key] == judged[key]

    assert result["candidate_artifact_id"] == run["candidate_artifact_id"] == registry_id
    assert [row["registry_id"] for row in run["registry_writebacks"]] == [registry_id]
    entry = entries[registry_id]
    registered = entry["metadata"]["strategy_artifact"]
    assert registered["artifact_id"] == entry["registry_id"] == registry_id
    assert entry["checksum"] == strategy_artifact_checksum(registered)
    assert entry["checksum"] != identity["checksum"]
    _assert_retrain_content(judged, registered)
    _verify_readback(run, judged, entry, request)

    assert entry["version"] == judged["version"] == result["candidate_artifact_version"] == "1.1.0"
    assert entry["strategy_id"] == judged["strategy_id"] == gate["family_id"] == parent["strategy_id"]
    assert judged["strategy_logic"] == parent["strategy_logic"]
    assert judged["algorithm_ref"] == parent["algorithm_ref"]
    updates = run["parameter_updates"]
    assert updates == result["search"]["best"]["parameter_updates"] == {"lookback_bars": 2}
    assert parent["parameters"]["lookback_bars"] == 3
    assert judged["parameters"] == {**parent["parameters"], **updates}
    controls = judged["mutation_surface"]["controls"]
    assert {c["parameter_key"]: c["current_value"] for c in controls} == updates
    assert run["session_id"] == result["session_id"]
    assert run["candidate_proof_ref"] == f"trainer-eval-proof:{run['session_id']}:{run['candidate_eval_id']}"
    assert entry["producer_run_id"] == run["candidate_proof_ref"]
    assert gate["parent_registry_ids"] == [parent_id]
    assert entry["lineage"] == judged["lineage"] == {
        **parent["lineage"],
        "parent_registry_ids": [parent_id],
        "source_run_ids": [decision, run["session_id"], run["candidate_proof_ref"]],
    }


@pytest.mark.parametrize(("path", "replacement"), [
    (("lineage", "source_run_ids", 0), "other-decision"),
    (("lineage", "source_run_ids", 1), "other-session"),
    (("lineage", "source_run_ids", 2), "other-proof"),
    (("lineage", "parent_registry_ids", 0), "other-parent"),
    (("lineage", "source_strategy_spec_id"), "other-spec"),
    (("version",), "1.2.0"),
    (("strategy_logic", "positive_action"), "SELL"),
    (("parameters", "lookback_bars"), 3),
    (("parameters", "lookback_bars"), 2.0),
    (("mutation_surface", "controls", 0, "current_value"), 3),
])
def test_retrain_content_rejects_mismatch_with_unchanged_ids(better_retrain, path, replacement):
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.alpha_replication.evolution_search import EvolutionSearchError

    report, judged, request, run, entries = better_retrain
    entry = copy.deepcopy(entries[report["research_execution"]["candidate_artifact_id"]])
    changed = entry["metadata"]["strategy_artifact"]
    _assert_retrain_content(judged, changed)
    field = changed
    for key in path[:-1]:
        field = field[key]
    field[path[-1]] = replacement
    with pytest.raises(AssertionError):
        _assert_retrain_content(judged, changed)
    # Even a self-consistent envelope for another revision must fail the runtime check.
    entry.update(checksum=strategy_artifact_checksum(changed), version=changed["version"], lineage=changed["lineage"])
    with pytest.raises(EvolutionSearchError, match="candidate_registry_mismatch"):
        _verify_readback(run, judged, entry, request)


def test_run_evolution_program_simulation_candidate_created_end_to_end(better_retrain) -> None:
    report, *_ = better_retrain

    assert report["task_id"] == "EVOLUTION-ISOLATED-STIMULUS-20261107"
    assert len(report["source_sha"]) == 40
    assert report["evidence_level"] == "local_integration_simulation"
    assert report["natural_market_qualification_proven"] is False
    assert report["synthetic_provenance"]["synthetic"] is True
    assert report["synthetic_provenance"]["data_scope"] == "synthetic"
    assert len(report["synthetic_provenance"]["mark_event_ids"]) == 3
    assert len(report["synthetic_provenance"]["drift_evaluation_ids"]) == 3

    policy_diff = report["policy_diff"]
    assert policy_diff["shared_policy_unchanged"] is True
    assert policy_diff["shared_policy_before"]["allow_test_scope"] is False
    assert policy_diff["shared_policy_after"]["allow_test_scope"] is False
    refusal = policy_diff["shared_policy_refusal_on_synthetic_target"]
    assert refusal["qualified"] is False
    assert refusal["first_failing_criterion"] == "real_target"
    assert refusal["real_target_criterion"]["result"] == "failed"
    assert "synthetic" in refusal["real_target_criterion"]["reason"]

    qual = report["qualification"]
    assert qual["evaluated"] == 1
    assert qual["qualified"] == 1
    assert qual["drafted"] == 1
    assert qual["action_type"] == "retrain"
    assert qual["metric_name"] == "rolling_drawdown_multiple"
    assert qual["all_six_criteria_passed"] is True
    criteria_by_name = {c["criterion"]: c for c in qual["criteria"]}
    assert set(criteria_by_name) == {
        "real_threshold_signal",
        "real_target",
        "persistent_breach",
        "fresh_evidence",
        "executable_action",
        "no_open_duplicate",
    }
    assert criteria_by_name["persistent_breach"]["observed"]["distinct_breach_days"] == 3
    assert len(criteria_by_name["persistent_breach"]["observed"]["mark_dates"]) == 3

    pre_stop = report["pre_approval_stop"]
    assert pre_stop["stopped_before_dispatch"] is True
    assert pre_stop["program_origin"] == "auto_qualified"
    assert pre_stop["program_status"] == "under_review"
    assert pre_stop["decision_state"] == "proposed"
    assert pre_stop["outbox_record_count"] == 0
    assert pre_stop["research_run_count"] == 0

    neg = report["negative_governance_proofs"]
    assert neg["missing_approval_refusal"]["http_status"] in (409, 422)
    assert neg["mismatched_binding_refusal"]["http_status"] in (409, 422)
    assert neg["already_decided_rejected_refusal"]["http_status"] in (409, 422)
    assert neg["pending_approval_refusal"]["http_status"] in (409, 422)
    assert neg["proposer_self_decide_refusal"]["http_status"] in (403, 409, 422)
    assert neg["work_started_during_invalid_or_pending_attempts"] is False

    gov = report["governance_approval"]
    assert gov["decision_state"] == "decided"
    assert gov["decision"] == "approved"
    assert gov["owner_user_id"] != gov["actor_id"]
    assert gov["audit_event_count"] >= 3
    assert gov["program_status_after_approval"] == "active"
    assert gov["decision_state_after_approval"] == "approved"
    assert gov["outbox_status_after_approval"] == "pending"

    res = report["research_execution"]
    assert res["task_status"] == "completed"
    assert res["run_status"] == "completed"
    assert res["executor"] == "services.research.main._execute_retrain"
    assert res["adapter"] == "training_session_evaluation"
    assert res["outcome"] == "candidate_created", res
    assert res["candidate_source_strategy_spec_id"] == simulation.SPEC_ID
    search = res["search"]
    assert search["window"] == "in_sample"
    assert search["best"]["score"] > search["baseline_score"]
    gate = res["out_of_sample_gate"]
    assert gate["window"] == "out_of_sample" and gate["passed"] is True
    assert gate["trial_count_after"] > gate["trial_count_before"] == search["trials_counted"]
    assert gate["out_of_sample_sharpe_ratio"] > gate["deflated_sharpe_threshold"]
    assert res["candidate_artifact_id"] is not None
    assert res["registered_child_ids"] == [res["candidate_artifact_id"]]
    assert res["candidate_artifact_version"] == "1.1.0"
    assert res["candidate_artifact_state"] == "candidate"
    assert res["runtime_binding_changed"] is False
    assert res["capital_records_created"] == 0
    assert res["broker_orders_created"] == 0
    assert res["session_id"] is not None
    assert res["baseline_job_id"] is not None
    assert res["candidate_job_id"] is not None
    assert res["decision_readback"]["decision_state"] == "executed"
    assert res["decision_readback"]["execution_result_status"] == "succeeded"
    assert res["decision_readback"]["execution_result_run_id"] == res["run_id"]
    assert res["outbox_readback"]["status"] == "published"
    assert res["program_readback"]["research_run_ids"] == [res["run_id"]]
    assert res["program_readback"]["runs_endpoint_total"] == 1

    idem = report["idempotency"]
    assert idem["repeat_daily_sweep_created_decisions"] == 0
    assert idem["total_decisions"] == 1
    assert idem["total_programs"] == 1
    assert idem["repeat_approve_program_http_status"] == 200
    assert idem["repeat_approve_program_same_revision"] is True
    assert idem["repeat_dispatch_poll_claimed"] == 0
    assert idem["total_research_tasks"] == 1
    assert idem["total_research_runs"] == 1

    cleanup = report["cleanup"]
    assert cleanup["cleaned"] is True
    assert cleanup["exists_after_cleanup"] is False


def test_run_evolution_program_simulation_no_candidate_variant(
    tmp_path: Path,
) -> None:
    report = run_simulation(
        SimulationConfig(
            work_dir=tmp_path,
            retrain_variant="worse",
        )
    )
    res = report["research_execution"]
    assert res["task_status"] == "completed"
    assert res["run_status"] == "completed"
    assert res["outcome"] == "no_candidate"
    assert res["outcome_reason"] == "search_found_no_in_sample_improvement"
    assert res["search"]["trials_counted"] > 0
    assert res["search"]["best"] is None
    assert res["out_of_sample_gate"] is None
    assert report["idempotency"]["total_research_runs"] == 1
    assert res["candidate_artifact_id"] is None
    assert res["registered_child_ids"] == []
    assert res["decision_readback"]["decision_state"] == "executed"
    assert res["outbox_readback"]["status"] == "published"
    assert report["cleanup"]["cleaned"] is True
