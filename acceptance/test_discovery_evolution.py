"""Isolated owner-shaped receipts. Nothing here is a hosted observation."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from acceptance import discovery_evolution as probe
from services.control_plane.bff.persona_pool_publisher import PersonaPoolPublisher
from services.evolution import auto_consumer as auto
from services.evolution.auto_consumer_runtime import PoolOwner
from services.evolution.dispatch_outbox import build_execution_approval_body, immutable_decision_fingerprint
from services.evolution.pool_evolution_scheduler import proposal
from services.execution.lean_runtime.member_virtual_book import FILL_CONVENTION
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.research.alpha_replication.evolution_search import judge_child_out_of_sample

TENANT = "tenant-A"
PERSONA = "persona-A"
WHO = dict(tenant_id=TENANT, persona_id=PERSONA)
JOINED = "2026-01-01T00:00:00Z"


def at(second):
    return f"2026-01-09T10:00:{second:02d}Z"


def registry(artifact, bt, **summary_fields):
    """Synthetic shape consumed by the production approved-baseline resolver."""
    checksum = strategy_artifact_checksum(artifact)
    summary = dict(backtest_run_id=bt, out_of_sample_sharpe_ratio=2.0, max_drawdown=0.1,
                   round_trips=8, fill_convention=FILL_CONVENTION, **summary_fields)
    metrics = dict(backtest_run_id=bt, out_of_sample_sharpe_ratio=2.0, out_of_sample_max_drawdown=0.1)
    details = dict(metrics, status="passed", checks={"oos_sharpe_exceeds_deflated_threshold": True},
                   failed_checks=[], deflated_sharpe_threshold=1.0)
    binding = dict(metrics, producer_verified=True, status="completed", artifact_checksum=checksum,
                   out_of_sample_round_trips=8, evaluation_digest="sha256:synthetic", gate_verdict=dict(admission_status="admitted", family_id="strategy"))
    proof = dict(admission_status="admitted", backtest_run_id=bt, evaluation_summary=summary,
                 owner_verified_binding=binding, replication_results=[
                     dict(criterion_id="real_backtest_validation", passed=True, details=details)])
    return dict(registry_id=artifact["artifact_id"], owner_tenant=TENANT, checksum=checksum,
                artifact_state="approved", version=artifact["version"], approval_decision_id="baseline",
                metadata=dict(WHO, strategy_artifact=artifact), evaluation_summary=summary,
                replication_success=True, replication_proof=proof, producer_run_id=bt)


def pool_and_publication(member, version, previous=None):
    pool = dict(WHO, schema_version="persona_strategy_pool.v1", pool_version=version, members=[member],
                created_by="pool-worker", created_at=at(7 if previous else 0), previous_digest=previous and previous["digest"],
                change_reason=member.get("removal_reason") or "initial", decision=None)
    pool["digest"] = probe.canonical_digest(pool)
    pins = [] if previous else [dict(member, virtual_only=False, version="1.0.0")]
    pub = dict(pool_version=version, pool_digest=probe.canonical_digest(pool), members=pins,
               deployment_plan_id=f"plan-{version}", approval_decision_id=f"publish-{version}",
               status="published", envelope_artifact_id=f"env-{version}", envelope_version=f"1.{version}.0",
               published_at=at(8 if previous else 1), previous=dict(artifact_id="env-1", version="1.1.0"))
    return pool, pub


def sample(action="retrain", passed=False):
    retire = action == "retire"
    kind = "factor_rule_v1" if action == "mutate" else "close_to_close_momentum"
    artifact = dict(artifact_id="parent", strategy_id="strategy", version="1.0.0", strategy_logic=dict(kind=kind),
                    parameters=dict(bar_frequency="1d", symbols=["2330.TW"], order_quantity=10),
                    lineage=dict(source_strategy_spec_id="spec", source_run_ids=["demand"]))
    source = dict(demand_ref="demand", template_id="template", family_id="family", persona_id=PERSONA)
    entry = registry(artifact, "original-bt", **source)
    entry["metadata"].update(source, execution_context="paper")
    member = dict(artifact_ref="parent", checksum=entry["checksum"], joined_at=JOINED,
                  stage="active", baseline_ref="baseline", demand_ref="demand", risk_weight=1.0)
    pool, pub = pool_and_publication(member, 1)
    history = dict(WHO, published={"1": pub})
    files = {"parent.json": {"entry": entry}, "pool.json": pool, "history.json": {"data": history}}
    body = proposal(pool, member, entry, action, "decay" if retire else "week:2026-2")
    did = body["decision_id"]
    if retire:
        windows = [dict(WHO, artifact_id="parent", as_of=f"2026-01-0{i}", sharpe_ratio=0.2,
                        max_drawdown=0.15) for i in (6, 7, 8)]
        decay = auto.evaluate_paper_decay(baseline_sharpe=2.0, baseline_max_drawdown=0.1, paper_windows=windows)
        body["metadata"].update(auto.build_retire_proposal(**WHO, decision_id=did, artifact_id="parent",
                                                          artifact_version="1.0.0", verdict=decay)["metadata"])
        files["windows.jsonl"] = windows
    d = dict(body, decision_state="proposed", created_at=at(2), threshold_snapshots=[])
    scope = dict(WHO, artifact_id="parent", stage="paper", strategy_kind=kind, pool_member=member, pool_version=1)
    gate = auto.evaluate_gate(d, SimpleNamespace(resolve=lambda _: scope))
    assert gate.eligible
    approval = auto.expected_binding_id(d)
    note = dict(gate.evidence(), at=at(3), decision_digest=auto.decision_digest(d), approval_decision_id=approval)
    events = [dict(event="pool_evolution_proposed", proposal=body), dict(event="auto_gate_approved", **note)]
    d.update(approval_decision_id=approval, decision_state="approved", review_chain=[
        dict(step_type=step, actor_role="automated_gate", actor_id="evolution-auto-consumer",
             note=json.dumps(note, sort_keys=True), timestamp=at(i)) for i, step in enumerate(("reviewed", "approved"), 4)])
    files.update({"events.jsonl": events, "decision.json": d})
    if retire:
        removed = dict(member, stage="removed", risk_weight=0, removed_at=at(6), removal_reason="evolution:" + did)
        files["removed.json"], after = pool_and_publication(removed, 2, pool)
        history["published"]["2"] = after
        receipt = dict(after, previous_envelope_id="env-1", persona_id=PERSONA, already_removed=False,
                       idempotent_replay=False, removed="parent")
        del receipt["previous"], receipt["published_at"]
        events.append(dict(event="pool_member_removed", decision_id=did, tenant_id=TENANT, at=at(9),
                           governance_decision_id=approval, receipt=receipt))
    else:
        research(files, d, artifact, passed)
    # GETs and ledger lines are independent, even if their source values coincide.
    return {name: deepcopy(value) for name, value in files.items()}


def research(files, d, artifact, passed):
    did, action = d["decision_id"], d["action_type"]
    grant = build_execution_approval_body(d, content_digest=immutable_decision_fingerprint(d))
    subject = grant.pop("subject")
    grant.update(expires_at="2026-01-12T10:00:00Z", decision="approved", decision_state="decided", metadata=dict(subject=subject, approvals=[dict(actor_id="gate", actor_role="automated_gate")]), decided_at=at(3),
                 actor_role="automated_gate", actor_id="gate")
    files["approval.json"] = grant
    d.update(decision_state="executed", execution_result=dict(plane="research", status="succeeded",
                                                              executed_at=at(10), execution_ref_id="run"))
    d["review_chain"].append(dict(actor_role="evolution_controller", actor_id=probe.WORKER,
                                  step_type="executed", timestamp=at(10)))
    params = dict(tenant_id=TENANT, decision_id=did, action_type=action, work_item_id="task",
                  target_artifact_id="parent", target_version="1.0.0", pool_member=d["metadata"]["pool_member"])
    run = dict(run_id="run", task_id="task", tenant_id=TENANT, created_by=probe.WORKER, status="completed",
               adapter="evolution_oos_gate" if action == "mutate" else "training_session_evaluation",
               parameters=params, parent_run_id=None, input_refs=[{"type": "strategy_artifact", "id": "parent"}],
               created_at=at(6), completed_at=at(9), registry_writebacks=[], outcome="no_candidate",
               events=[dict(event_type="run_queued", actor=probe.WORKER, run_id="run", emitted_at=at(6), sequence_number=1),
                       dict(event_type="run_completed", actor="research-orchestrator", run_id="run",
                            emitted_at=at(9), sequence_number=2)])
    child = dict(artifact, artifact_id="child", version="1.1.0",
                 lineage=dict(parent_registry_ids=["parent"], source_run_ids=[did]))
    details = dict(backtest_run_id="new-bt", out_of_sample_sharpe_ratio=2.0 if passed else 0.1,
                   deflated_sharpe_threshold=1.0, failed_checks=[] if passed else ["oos_sharpe_exceeds_deflated_threshold"])
    result = SimpleNamespace(criterion_id="real_backtest_validation", details=details)
    counts = iter([0, 1])
    gate = SimpleNamespace(get_family_trial_count=lambda _: next(counts),
                           evaluate_candidate=lambda _: SimpleNamespace(passed=passed, results=[result]))
    verdict = judge_child_out_of_sample(child, gate=gate, family_id="strategy", request_factory=lambda c: c)
    if action == "mutate":
        children = [dict(index=0, built=True, verdict=verdict, registered=passed, version="1.1.0")]
        children.extend(dict(index=i, built=False, error="version_allocation_conflict") for i in range(1, 50))
        run.update(parent_artifact_checksum=d["metadata"]["pool_member"]["checksum"],
                   evolution_result=dict(decision_id=did, family_id="strategy", children=children,
                                         passed=["child"] if passed else []))
    else:
        run["out_of_sample_gate"] = verdict
    if passed:
        run.update(outcome="candidate_created", candidate_artifact_id="child",
                   registry_writebacks=[dict(registry_id="child", artifact_state="candidate", created_at=at(8))])
        files["child-0.json"] = {"entry": registry(child, "new-bt", decision_id=did, out_of_sample_gate=verdict)}
    files["backtest-0.json"] = dict(tenant_id=TENANT, decision_id=did, backtest_run_id="new-bt",
                                    status="completed", artifact_checksum=strategy_artifact_checksum(child),
                                    evaluation_digest="sha256:synthetic",
                                    gate_verdict=dict(admission_status="admitted", family_id="strategy") if passed else None)
    files["run.json"] = run


def export(root, files):
    root.mkdir(exist_ok=True)
    for name, data in files.items():
        raw = "".join(json.dumps(row) + "\n" for row in data) if name.endswith(".jsonl") else json.dumps(data)
        (root / name).write_text(raw, encoding="utf-8")
    return root


@pytest.mark.parametrize("action", ["retrain", "mutate"])
@pytest.mark.parametrize("passed", [True, False])
def test_independent_receipts_and_real_oos_shape(tmp_path, capsys, action, passed):
    child = export(tmp_path / "child", sample(action, passed))
    retire = export(tmp_path / "retire", sample("retire"))
    args = ["--tenant", TENANT, "--persona", PERSONA, "--child", str(child), "--retirement", str(retire), "--pool-writer", "pool-worker"]
    assert probe.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["child_oos"]["gate_passed"] == int(passed)
    assert report["retirement"]["removed"] == "parent"
    (child / "run.json").unlink()
    assert probe.main(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["child_oos"]["status"] == "pending" and report["retirement"]["status"] == "passed"


@pytest.mark.parametrize("path,bad", [
    ("decision.json/created_by_id", "operator"),
    ("decision.json/review_chain/0/actor_id", "operator"),
    ("decision.json/review_chain/1/decision_mode", "paper_operator_decision_without_governance_approval"),
    ("decision.json/review_chain/2/actor_id", "operator"),
    ("decision.json/review_chain/1/timestamp", at(0)),
    ("decision.json/target_version", "1.0.1"),
    ("decision.json/metadata/pool_member/pool_version", 2),
    ("decision.json/approval_decision_id", "manual"),
    ("decision.json/execution_result/execution_ref_id", "other-run"),
    ("events.jsonl/0/proposal/tenant_id", "other"),
    ("events.jsonl/1/scope/pool_member/joined_at", at(0)),
    ("history.json/data/published/1/pool_digest", "wrong"),
    ("history.json/data/published/1/members", []),
    ("history.json/data/published/1/status", "dispatched"),
    ("pool.json/members/0/checksum", "different"),
    ("parent.json/entry/owner_tenant", "foreign"),
    ("parent.json/entry/metadata/demand_ref", "other"),
    ("parent.json/entry/metadata/persona_id", "other"),
    ("approval.json/actor_role", "operator"),
    ("approval.json/expires_at", at(5)),
    ("approval.json/metadata/subject/proposal_content_digest", "other"),
    ("approval.json/metadata/approvals/0/actor_role", "operator"),
    ("run.json/parameters/pool_member/checksum", "different"),
    ("run.json/parameters/pool_member/joined_at", at(0)),
    ("run.json/parameters/pool_member/pool_version", 3),
    ("run.json/parameters/target_version", "1.1.0"),
    ("run.json/created_by", "operator"),
    ("run.json/events/1/actor", "operator"),
    ("run.json/created_at", at(0)),
    ("run.json/tenant_id", "foreign"),
    ("run.json/out_of_sample_gate", None),
    ("run.json/out_of_sample_gate/parent_registry_ids", ["other"]),
    ("run.json/out_of_sample_gate/window", "in_sample"),
    ("run.json/out_of_sample_gate/passed", 1),
    ("run.json/out_of_sample_gate/trial_count_after", 0),
    ("run.json/out_of_sample_gate/out_of_sample_sharpe_ratio", None),
    ("run.json/out_of_sample_gate/child_artifact_id", "parent"),
    ("run.json/out_of_sample_gate/backtest_run_id", ""),
    ("child-0.json/entry/metadata/strategy_artifact/lineage/parent_registry_ids", ["other"]),
    ("child-0.json/entry/evaluation_summary/decision_id", "other"),
    ("child-0.json/entry/replication_success", False),
    ("backtest-0.json/decision_id", "unrelated"),
    ("backtest-0.json/artifact_checksum", "unrelated"),
    ("run.json/truncated", True),
])
def test_child_rejects_splices_and_missing_evidence(tmp_path, path, bad):
    files = sample(passed=True)
    change(files, path, bad)
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False)["status"] == "pending"


def change(files, path, bad):
    parts = path.split("/")
    row = files
    for key in parts[:-1]:
        row = row[int(key) if isinstance(row, list) else key]
    row[parts[-1]] = bad


@pytest.mark.parametrize("path,bad", [
    ("windows.jsonl/1/artifact_id", "other"),
    ("windows.jsonl/1/persona_id", "other"),
    ("windows.jsonl/1/tenant_id", "foreign"),
    ("windows.jsonl/1/as_of", "2026-01-06"),
    ("windows.jsonl/0/as_of", "2025-12-01"),
    ("windows.jsonl/2/as_of", "2026-01-12"),
    ("windows.jsonl/1/sharpe_ratio", 3.0),
    ("windows.jsonl/2/max_drawdown", float("nan")),
    ("decision.json/metadata/decay/windows", 4),
    ("decision.json/metadata/decay_reasons", []),
    ("decision.json/review_chain/1/actor_role", "operator"),
    ("decision.json/decision_state", "reviewed"),
    ("events.jsonl/2/receipt/already_removed", 1),
    ("events.jsonl/2/receipt/persona_id", "other"),
    ("events.jsonl/2/receipt/previous_envelope_id", "other"),
    ("events.jsonl/2/receipt/removed", "sibling"),
    ("events.jsonl/2/receipt/pool_version", 3),
    ("events.jsonl/2/receipt/status", "retired"),
    ("events.jsonl/2/governance_decision_id", "other"),
    ("events.jsonl/2/at", at(3)),
    ("history.json/data/published/2/previous/artifact_id", "different"),
    ("removed.json/members/0/stage", "active"),
    ("removed.json/members/0/removal_reason", "evolution:different-decision"),
    ("removed.json/members/0/joined_at", at(0)),
    ("removed.json/members/0/removed_at", at(1)),
    ("removed.json/previous_digest", "other"),
    ("removed.json/created_by", "operator"),
])
def test_retirement_needs_same_decayed_member_and_publication(tmp_path, path, bad):
    files = sample("retire")
    change(files, path, bad)
    if path.startswith("removed.json/"):
        # Even a consistently re-digested but unrelated version must not count.
        pool = files["removed.json"]
        del pool["digest"]
        pool["digest"] = probe.canonical_digest(pool)
        digest = probe.canonical_digest(pool)
        files["history.json"]["data"]["published"]["2"]["pool_digest"] = digest
        files["events.jsonl"][2]["receipt"]["pool_digest"] = digest
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, True, pool_writer="pool-worker")["status"] == "pending"


@pytest.fixture
def retried_retirement():
    """Run the real consumer and PoolOwner against isolated owner transports."""
    files = sample("retire")
    files["events.jsonl"].pop()
    current = files["pool.json"]
    publisher = PersonaPoolPublisher(coordinator=None, pool_store=None)
    decision = files["decision.json"]
    sink = auto.ListEvidenceSink()
    dispatched = False

    def transport(method, url, headers, body):
        nonlocal current, dispatched
        if method == "GET":
            if url.endswith("/strategy-pool"):
                return 200, current
            if url.endswith("/strategy-artifacts/parent"):
                return 200, files["parent.json"]
            assert url.endswith("/" + PERSONA)
            return 200, dict(WHO, lifecycle_state="paper_owner")
        if url.endswith("/versions"):
            assert body["expected_version"] == current["pool_version"] == 1
            member = body["members"][0]
            current, pending = pool_and_publication(member, 2, current)
            current.update(created_at=member["removed_at"], change_reason=body["change_reason"])
            del current["digest"]
            current["digest"] = probe.canonical_digest(current)
            pending.update(status="dispatched", published_at=current["created_at"],
                           pool_digest=probe.canonical_digest(current))
            publisher._save(TENANT, PERSONA, lambda h: h["published"].update({"2": pending}))
            return 200, current
        assert url.endswith("/publish") and body == {"pool_version": 2, "stage": "paper"}
        if not dispatched:
            dispatched = True
            return 200, {"data": {"status": "dispatched"}}
        pending = publisher.history(TENANT, PERSONA)["published"]["2"]
        return 200, {"data": publisher._confirm_dispatched(TENANT, PERSONA, pending)}

    env = {"EVOLUTION_SCHEDULER_TENANT_ID": TENANT}
    for name in ("BFF", "PERSONA", "REGISTRY"):
        env[f"AUTO_CONSUMER_{name}_URL"] = "https://isolated.invalid"
        env[f"AUTO_CONSUMER_{name}_TOKEN"] = "fixture"
    owner = PoolOwner(env, transport)
    queue = SimpleNamespace(list_by_state=lambda state: [decision] if state == "approved" else [])
    consumer = auto.AutoConsumer(decisions=queue, scope=owner, pool_actions=owner, evidence=sink)
    assert "publication is not confirmed" in consumer.tick().errors[decision["decision_id"]]
    assert not sink.entries
    assert not consumer.tick().errors
    event, = sink.entries
    assert event["receipt"]["already_removed"] is True
    assert {"persona_id", "previous_envelope_id"}.isdisjoint(event["receipt"])
    files["events.jsonl"].append(event)
    files["removed.json"] = current
    files["history.json"]["data"]["published"].update(publisher.history(TENANT, PERSONA)["published"])
    return files


def test_retirement_confirmed_after_dispatch(tmp_path, retried_retirement):
    files = retried_retirement
    result = probe.evaluate(export(tmp_path, files), TENANT, PERSONA, True, pool_writer="pool-worker")
    assert result["status"] == "passed", result
    assert result["published_version"] == 2


@pytest.mark.parametrize("field", ["previous", "published_at", "already_removed", "idempotent_replay"])
def test_partial_confirmation_is_pending(tmp_path, retried_retirement, field):
    del retried_retirement["events.jsonl"][2]["receipt"][field]
    root = export(tmp_path, retried_retirement)
    assert probe.evaluate(root, TENANT, PERSONA, True, pool_writer="pool-worker")["status"] == "pending"


def test_mixed_confirmation_cannot_hide_conflicting_previous(tmp_path, retried_retirement):
    receipt = retried_retirement["events.jsonl"][2]["receipt"]
    receipt.update(persona_id=PERSONA, previous_envelope_id="env-1")
    receipt["previous"]["artifact_id"] = "wrong"
    root = export(tmp_path, retried_retirement)
    assert probe.evaluate(root, TENANT, PERSONA, True, pool_writer="pool-worker")["status"] == "pending"


@pytest.mark.parametrize("path,bad", [
    ("events.jsonl/2/receipt/already_removed", False),
    ("events.jsonl/2/receipt/idempotent_replay", False),
    ("events.jsonl/2/receipt/persona_id", "foreign"),
    ("events.jsonl/2/receipt/previous_envelope_id", "wrong"),
    ("events.jsonl/2/receipt/previous", None),
    ("events.jsonl/2/receipt/previous/version", "wrong"),
    ("events.jsonl/2/receipt/published_at", at(0)),
    ("events.jsonl/2/receipt/deployment_plan_id", "other"),
    ("events.jsonl/2/receipt/approval_decision_id", "other"),
    ("events.jsonl/2/receipt/pool_version", 3),
    ("events.jsonl/2/receipt/pool_digest", "other"),
    ("events.jsonl/2/receipt/removed", "sibling"),
    ("events.jsonl/2/decision_id", "unrelated"),
    ("events.jsonl/2/tenant_id", "foreign"),
    ("events.jsonl/2/governance_decision_id", "unrelated"),
    ("history.json/data/persona_id", "other"),
    ("history.json/data/published/2/status", "dispatched"),
    ("history.json/data/published/2/previous/version", "wrong"),
])
def test_dispatch_confirmation_requires_same_publication(tmp_path, retried_retirement, path, bad):
    change(retried_retirement, path, bad)
    root = export(tmp_path, retried_retirement)
    assert probe.evaluate(root, TENANT, PERSONA, True, pool_writer="pool-worker")["status"] == "pending"


def test_first_removal_cannot_be_replaced_by_later_replays(tmp_path):
    files = sample("retire")
    first = files["events.jsonl"][2]
    replay = deepcopy(first)
    replay["receipt"].update(already_removed=True, idempotent_replay=True)
    replay["at"] = at(10)
    files["events.jsonl"].append(replay)

    def status():
        return probe.evaluate(export(tmp_path, files), TENANT, PERSONA, True, pool_writer="pool-worker")["status"]

    assert status() == "passed"
    replay["receipt"]["already_removed"] = False
    assert status() == "pending"
    replay["receipt"]["already_removed"] = True
    replay["at"] = at(8)
    assert status() == "pending"
    replay["at"] = at(10)
    first["receipt"]["pool_version"] = 3
    assert status() == "pending"


@pytest.mark.parametrize("replay", [True, False])
def test_first_success_can_be_a_full_publish_after_retry(tmp_path, replay):
    files = sample("retire")
    files["events.jsonl"][2]["receipt"].update(already_removed=True, idempotent_replay=replay)
    root = export(tmp_path, files)
    assert probe.evaluate(root, TENANT, PERSONA, True, pool_writer="pool-worker")["status"] == "passed"


@pytest.mark.parametrize("problem", ["short", "no_built", "no_verdict", "version", "wrong_parent", "missing_write"])
def test_mutation_requires_complete_search(tmp_path, problem):
    files = sample("mutate", True)
    result = files["run.json"]["evolution_result"]
    rows = result["children"]
    if problem == "short":
        rows.pop()
    elif problem == "no_built":
        rows[0] = dict(index=0, built=False, error="invalid")
    elif problem == "no_verdict":
        del rows[0]["verdict"]
    elif problem == "version":
        rows[0]["version"] = "1.4.0"
    elif problem == "wrong_parent":
        rows[0]["verdict"]["parent_registry_ids"] = ["other"]
    else:
        files["run.json"]["registry_writebacks"] = []
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False)["status"] == "pending"


def test_empty_and_only_old_binding_are_pending(tmp_path, capsys):
    args = ["--tenant", TENANT, "--persona", PERSONA]
    assert probe.main(args) == 1
    assert json.loads(capsys.readouterr().out)["child_oos"]["status"] == "pending"
    files = sample("retire")
    files["events.jsonl"][-1] = {"binding_id": "old", "status": "retired"}
    assert probe.main(args + ["--retirement", str(export(tmp_path, files))]) == 1
    assert json.loads(capsys.readouterr().out)["retirement"]["status"] == "pending"


def test_truncated_jsonl_and_no_receipt_leak(tmp_path, capsys):
    export(tmp_path, sample("retire"))
    with (tmp_path / "events.jsonl").open("a") as handle:
        handle.write('{"note":"private-note"')
    assert probe.main(["--tenant", TENANT, "--persona", PERSONA, "--retirement", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "private-note" not in output
    assert json.loads(output)["retirement"]["status"] == "pending"


def test_rejected_child_needs_its_own_completed_backtest_and_reason(tmp_path):
    files = sample()
    files["backtest-0.json"]["decision_id"] = "another"
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False)["status"] == "pending"
    files = sample()
    files["run.json"]["out_of_sample_gate"]["failed_checks"] = []
    assert probe.evaluate(export(tmp_path, files), TENANT, PERSONA, False)["status"] == "pending"


def test_removal_needs_independent_writer_identity(tmp_path):
    export(tmp_path, sample("retire"))
    assert probe.evaluate(tmp_path, TENANT, PERSONA, True)["reason"] == "missing_automatic_pool_writer_identity"


def test_incomplete_ledger_cannot_confirm_retirement(tmp_path):
    files = sample("retire")
    files["windows.jsonl"].pop()
    result = probe.evaluate(export(tmp_path, files), TENANT, PERSONA, True, pool_writer="pool-worker")
    assert result == {"status": "pending", "reason": "decay_unproven"}
