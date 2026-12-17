"""Isolated owner-shaped readbacks built by the production compilers. Not a hosted observation."""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from acceptance import discovery_paper_lineage as probe
from acceptance.test_discovery_evolution import PERSONA, TENANT, export, pool_and_publication, registry
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
from services.control_plane.bff.persona_provisioning_coordinator import deterministic_provisioning_ids
from services.control_plane.bff.tests import test_persona_pool_publish_route as publish_route
from services.control_plane.bff.tests.test_persona_pool_publish_route import world  # noqa: F401  (fixture)
from services.control_plane.persona.persona_strategy_pool import PoolMember, canonical_digest
from services.research.tests import test_candidate_registration as registration
from services.research.tests.test_candidate_registration import recorded_screen_contribution  # noqa: F401  (fixture)
from services.registry.alpha_template import (
    alpha_template_definition_checksum, alpha_template_registry_id,
    build_alpha_template_registry_payload, ensure_builtin_alpha_templates,
    load_library_templates, record_alpha_template_evaluation)
from services.registry.models import Lineage
from services.registry.portfolio_envelope import build_portfolio_envelope
from services.registry.promotion.gate import real_backtest_verdict_digest
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.research.replication.gate import ReplicationGate
from services.research.replication.gate_config import GateConfig
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research.template_demand_search import compile_template
from services.runtime_manager.runtime_binding import RuntimeBinding
from services.source_ingestion.connectors.base import SourceRecord

DATASET = dict(dataset_id="governed-tw-bars", source_dataset_refs=["governed-tw-bars:v1"], symbols=["2330.TW"])
GATE_CHECKS = (
    "sharpe_values_finite", "oos_sharpe_positive_after_costs", "oos_sharpe_exceeds_deflated_threshold",
    "oos_sharpe_beats_buy_and_hold", "oos_max_drawdown_within_mandate", "oos_minimum_round_trips_met",
    "walk_forward_consistent_across_folds")
IDS = deterministic_provisioning_ids(ProvisioningRecord(
    tenant_id=TENANT, idempotency_key="pool-publish", request_hash="", normalized_name="",
    persona_id=PERSONA, request_payload={}))
ENVELOPE_ID = f"artifact-persona-pool-{IDS.token}-v1"


def template_entry(template_id):
    template = next(t for t in load_library_templates() if t["template_id"] == template_id)
    registry_id, payload = build_alpha_template_registry_payload(template)
    return dict(
        registry_id=registry_id,
        owner_tenant="__builtin__",
        artifact_type=payload.artifact_type.value,
        strategy_id=payload.strategy_id,
        version=payload.version,
        artifact_state=payload.artifact_state.value,
        lineage=Lineage.from_dict(None).__dict__ | payload.lineage.to_dict(),
        storage_ref=payload.storage_ref.to_dict(),
        checksum=payload.checksum,
        evaluation_summary=deepcopy(payload.evaluation_summary),
        metadata=deepcopy(payload.metadata),
    )


def compiled(template, demand="demand", tenant=TENANT):
    return compile_template(template["metadata"]["alpha_template"], universe=["2330.TW"],
                            demand=dict(tenant_id=tenant, demand_id=demand),
                            source_ref="registry:" + template["registry_id"], dataset=DATASET)


def source_record(source_id="src-1", tenant=TENANT):
    return SourceRecord(source_id=source_id, connector_id="connector", source_type="paper", title="title",
                        content_ref="ref", metadata={"tenant_id": tenant}).to_dict()


def approval(entry, *, at="2026-01-01T00:00:00Z", expires_at="2026-01-02T00:00:00Z", **scope):
    """The decided decision Registry stores on an entry it advanced to approved."""
    meta = entry["metadata"]
    scope = scope or dict(persona_id=meta["persona_id"], proposal_id=meta["demand_ref"])
    decision_id = entry["approval_decision_id"]
    return dict(approved_at=at, approval_evidence=dict(
        **scope, decision_id=decision_id, tenant_id=entry["owner_tenant"], target_type="registry_entry",
        target_id=entry["registry_id"], target_version=entry["version"], candidate_digest=entry["checksum"],
        decision_state="decided", decision="approved", actor_id="automated-replication-gate",
        actor_role="automated_gate", risk_level="low", decided_at=at,
        recorded_at=at, expires_at=expires_at, conditions=[],
        controller_record_ref="governance-controller://" + decision_id, authority_status="authoritative",
        version=3, event_id="evt-" + decision_id))


def chain(artifact, origin, *, template_id, demand="demand", backtest="bt-1",
          family="family", stage="active", member_weight=1.0, weight=1.0, virtual_only=False):
    """The six readbacks of one strategy, admitted, published and bound to the persona paper pool."""
    admitted = dict(demand_ref=demand, template_id=template_id, family_id=family)
    entry = registry(artifact, backtest, persona_id=PERSONA, **admitted)
    entry["metadata"].update(admitted, execution_context="paper", capital_scale_pct=0.0)
    entry.update(approval(entry))
    ref = entry["registry_id"]
    # The envelope fields the registry owner derives for a StrategyArtifact registration.
    entry.update(artifact_type="execution_bundle", strategy_id=artifact["strategy_id"],
                 # As GET /api/registry/entries spells it: every lineage field, unset ones null.
                 lineage=Lineage.from_dict(None).__dict__ | deepcopy(artifact["lineage"]),
                 storage_ref=dict(backend="inline", path="$.entry.metadata.strategy_artifact"))
    # The verdict the gate binds to its own validation details.
    proof = entry["replication_proof"]
    details = proof["replication_results"][0]["details"]
    summary = entry["evaluation_summary"]
    # The gate needs at least 20 out-of-sample round trips on daily bars.
    for holder in (summary, proof["evaluation_summary"], proof["owner_verified_binding"]):
        holder["round_trips" if "round_trips" in holder else "out_of_sample_round_trips"] = 30
    sharpe = summary["out_of_sample_sharpe_ratio"]
    details.update(out_of_sample_round_trips=30, in_sample_sharpe_ratio=sharpe, buy_and_hold_sharpe_ratio=0.1,
                   tw_0050_sharpe_ratio=0.1, walk_forward_fold_sharpes=[0.5, 0.6, 0.7],
                   walk_forward_fold_returns=[0.01, 0.02, 0.03], max_fold_profit_share=0.03 / sum([0.01, 0.02, 0.03]),
                   transaction_costs=dict(commission_rate=0.001425, equity_transaction_tax_rate=0.003,
                                          etf_transaction_tax_rate=0.001, applied_on_every_fill=True,
                                          citations=dict(broker_commission="statute")),
                   checks=dict.fromkeys(GATE_CHECKS, True), family_total_trial_count=1,
                   artifact_ref=f"vectorbt://backtest-runs/{backtest}",
                   history_check=dict(sufficient=True, calendar_days=900, trading_days=600))
    policy = dict(family_id=family, trial_count=1, mandate_max_drawdown=0.25)
    deflation = GateConfig().compute_deflated_sharpe_threshold(policy["trial_count"])
    details.update({key: deflation[key] for key in (
        "base_sharpe_threshold", "sharpe_haircut", "deflated_sharpe_threshold")})
    details.update(out_of_sample_total_return=0.1, frequency_trial_count=1,
                   deflated_sharpe_ratio=sharpe - deflation["sharpe_haircut"])
    details.update(policy, fill_convention=entry["evaluation_summary"]["fill_convention"])
    verdict = proof["owner_verified_binding"]["gate_verdict"]
    verdict.update(policy, verdict_digest=real_backtest_verdict_digest(details))
    proof["replication_status"] = "passed"
    proof["owner_verified_binding"]["evaluation_digest"] = "sha256:" + "0" * 64
    proof["replication_results"].append(dict(criterion_id="mechanism_stage", passed=True,
                                             details=dict(mechanism_status="mechanism_untested")))
    gate = GateConfig()
    proof["replication_results"] += [dict(criterion_id=c.criterion_id, passed=True) for c in gate.get_all_criteria()
                                     if c.criterion_id != "real_backtest_validation"]
    proof["metadata"] = dict(backtest_summary=deepcopy(details))
    return publication_of(entry, artifact, origin, stage=stage, member_weight=member_weight, weight=weight,
                          virtual_only=virtual_only)


def load_proof(binding, tenant, envelope_entry, plan):
    """The fields of runtime-manager's authority report that the publish-route fake leaves out."""
    evidence = envelope_entry["approval_evidence"]
    binding["metadata"]["authoritative_loader_attestation"].update(
        tenant_id=tenant,
        artifact_checksum=strategy_artifact_checksum(envelope_entry["metadata"]["strategy_artifact"]),
        approval_actor_id=str(evidence["actor_id"]).strip(),
        approval_decision_sha256=probe.approval_decision_digest(evidence),
        registry_deployment_stage="none",
        allowed_deployment_scope="paper", persona_capital_binding_status="active", single_runtime_enforced=True,
        verified_at=binding["effective_at"],
        **{"deployment_plan_" + key: deepcopy(plan[key])
           for key in ("transition_type", "runtime_action", "scale", "rollback")})


def envelope_approved(ids, entry, *, at="2026-01-09T10:00:00Z", expires_at="2026-01-10T10:00:00Z"):
    artifact = entry["metadata"]["strategy_artifact"]
    entry.update(lineage=Lineage.from_dict(artifact["lineage"]).__dict__,
                 storage_ref=dict(backend="inline", path="$.entry.metadata.strategy_artifact"))
    return entry | approval(entry, at=at, expires_at=expires_at,
                            persona_id=entry["metadata"]["persona_id"], capital_pool_id=ids.capital_pool_id,
                            proposal_id=f"persona-pool-publish-pool-{ids.token}-v1")


def publication_of(entry, artifact, origin, *, stage="active", member_weight=1.0, weight=1.0, virtual_only=False):
    """The pool, envelope and running binding of an admitted member entry, in its tenant and persona."""
    ref, tenant, persona = entry["registry_id"], entry["owner_tenant"], entry["metadata"]["persona_id"]
    ids = deterministic_provisioning_ids(ProvisioningRecord(
        tenant_id=tenant, idempotency_key="pool-publish", request_hash="", normalized_name="",
        persona_id=persona, request_payload={}))
    envelope_id = f"artifact-persona-pool-{ids.token}-v1"
    member = dict(artifact_ref=ref, checksum=entry["checksum"], joined_at="2026-01-01T00:00:00Z",
                  stage=stage, baseline_ref=entry["approval_decision_id"],
                  demand_ref=entry["metadata"]["demand_ref"], risk_weight=member_weight)
    pool, published = pool_and_publication(member, 1)
    approved_dt = datetime.fromisoformat(entry["approved_at"].replace("Z", "+00:00")).astimezone(timezone.utc).replace(
        microsecond=0)
    envelope_at, envelope_expires = "2026-01-09T10:00:00Z", "2026-01-10T10:00:00Z"
    if approved_dt > datetime(2026, 1, 9, 10, 0, 0, tzinfo=timezone.utc):
        pool_at = _iso_utc(approved_dt)
        pool["created_at"] = published["published_at"] = pool_at
        envelope_at = pool_at
        envelope_expires = _iso_utc(approved_dt + timedelta(days=1))
    pool.update(tenant_id=tenant, persona_id=persona)
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    published["pool_digest"] = canonical_digest(pool)
    published["members"][0].update(version=entry["version"], risk_weight=weight, virtual_only=virtual_only)
    # The publisher's own plan and approval for this pool version, not the bootstrap ones.
    plan_id, approval_id = (f"{kind}-persona-pool-{ids.token}-v1" for kind in ("plan", "apv"))
    published.update(deployment_plan_id=plan_id, approval_decision_id=approval_id,
                     envelope_artifact_id=envelope_id, previous=dict(artifact_id="env-0", version="1.0.0"))
    envelope = build_portfolio_envelope(
        artifact_id=envelope_id, strategy_id=ids.strategy_id, version="1.1.0", parent_envelope_id="env-0",
        pool_snapshot=dict(pool_version=1, pool_digest=published["pool_digest"]),
        members=[dict(member_id=ref, artifact=deepcopy(artifact), risk_weight=weight, virtual_only=virtual_only,
                      joined_at=member["joined_at"])])
    binding = RuntimeBinding(
        binding_id="binding-1", runtime_id="rt-1", status="active", artifact_id=envelope_id, artifact_version="1.1.0",
        capital_pool_id=ids.capital_pool_id, deployment_mode="paper", effective_at=published["published_at"],
        plan_id=plan_id, persona_capital_binding_id=ids.persona_capital_binding_id,
        metadata=dict(tenant_id=tenant, persona_id=persona, strategy_id=ids.strategy_id, execution_context="paper",
                      pool_version=1, persona_capital_binding_id=ids.persona_capital_binding_id,
                      strategy_artifact_id=envelope_id,
                      replacement_kind="forward", replacement_parent_binding_id="binding-0")).to_dict()
    # The publication replaces the paper binding that ran the previous envelope.
    replaced = dict(binding, binding_id="binding-0", plan_id="plan-0", status="retired", artifact_id="env-0",
                    artifact_version="1.0.0", metadata={}, effective_at="2026-01-01T00:00:00Z",
                    retired_at=published["published_at"])
    # The load proof runtime-manager stamps on a paper binding it admitted.
    binding["metadata"]["authoritative_loader_attestation"] = publish_route._authority_report(
        dict(plan_id=plan_id, target_stage="paper", current_stage="paper", binding_id="binding-0",
             artifact_id=envelope_id, artifact_version="1.1.0", strategy_id=ids.strategy_id,
             approval_decision_id=approval_id, capital_pool_id=ids.capital_pool_id),
        persona, ids.persona_capital_binding_id)
    envelope_entry_dict = envelope_approved(ids, dict(
        registry_id=envelope_id, owner_tenant=tenant, artifact_state="approved", version="1.1.0",
        strategy_id=ids.strategy_id, artifact_type="execution_bundle", approval_decision_id=approval_id,
        producer_run_id=f"persona-pool-publish-pool-{ids.token}-v1", rollback_target="env-0",
        checksum=strategy_artifact_checksum(envelope),
        evaluation_summary=dict(admission="persona_pool_envelope", risk_level="low", execution_context="paper",
                                capital_scale_pct=0.0, pool_version=1),
        metadata=dict(
            strategy_artifact=envelope, tenant_id=tenant, persona_id=persona, execution_context="paper",
            capital_scale_pct=0.0, capital_pool_id=ids.capital_pool_id,
            persona_capital_binding_id=ids.persona_capital_binding_id, pool_version=1,
            pool_digest=published["pool_digest"], previous_envelope_id="env-0",
            previous_envelope_version="1.0.0", rollback_target_registry_id="env-0")),
        at=envelope_at, expires_at=envelope_expires)
    load_proof(binding, tenant, envelope_entry_dict, dict(
        transition_type="replace", runtime_action="replace_binding",
        scale=dict(capital_scale_pct=0.0, gross_scale_pct=100.0),
        rollback=dict(target_artifact_id="env-0", target_version="1.0.0", action_type="pause_then_replace")))
    return deepcopy({
        "member.json": {"entry": entry, "deployment_stage": "none"},
        "origin.json": origin,
        "pool.json": pool,
        "history.json": {"data": dict(
            tenant_id=tenant, persona_id=persona, published={"1": published},
            current_envelope=dict(pool_version=1, artifact_id=envelope_id, version="1.1.0", plan_id=plan_id))},
        "envelope.json": {"deployment_stage": "none", "entry": envelope_entry_dict},
        "bindings.json": {"data": [binding, replaced],
                          "meta": {"surfaces": {"runtime_binding_list": {"status": "ok"}}}},
    })


def template_chain(template_id="qlib_alpha158:KMID", demand="demand", backtest="bt-1", *,
                   tenant=TENANT, **publication):
    template = template_entry(template_id)
    source = template["metadata"]["alpha_template"]
    artifact = compiled(template, demand) if tenant == TENANT else compiled(template, demand, tenant)
    files = chain(artifact, {"entry": template}, template_id=template_id,
                  demand=demand, backtest=backtest,
                  family=f"template:{source['origin']['library']}:{source['family']}", **publication)
    entry = files["member.json"]["entry"]
    # What the template gate records about the run it judged.
    entry["replication_proof"].update(candidate_id=entry["registry_id"])
    entry["replication_proof"]["metadata"]["source_task_id"] = demand
    return files


def card_chain():
    rule = template_chain()["member.json"]["entry"]["metadata"]["strategy_artifact"]
    artifact = build_card_strategy_artifact(
        dict(rule, rule_fingerprint="rule-1"), strategy_id="card-strategy", dataset_binding=DATASET,
        source_ids=["src-1"])
    files = chain(artifact, {"source_record": source_record()}, template_id=artifact["artifact_id"],
                  family=artifact["strategy_id"], backtest="bt-erun-alpha-1")
    files["member.json"]["entry"]["replication_proof"]["candidate_id"] = "erun-alpha-1"
    return files


def run(tmp_path, files):
    return probe.evaluate(export(tmp_path / "snapshot", files), TENANT, PERSONA)


def statuses(report):
    return {name: segment["status"] for name, segment in report["segments"].items()}


@pytest.mark.parametrize("build,kind", [(template_chain, "alpha_template"), (card_chain, "source_record")])
def test_one_strategy_complete_chain_passes(tmp_path, capsys, build, kind):
    root = export(tmp_path / "snapshot", build())
    assert probe.main(["--snapshot", str(root), "--tenant", TENANT, "--persona", PERSONA]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] and set(statuses(report).values()) == {"passed"}
    assert report["segments"]["origin"]["kind"] == kind
    assert report["segments"]["paper_runtime"]["runtime_id"] == "rt-1"


def test_oos_without_running_plus_running_without_origin_is_rejected(tmp_path):
    """The stitched case: strategy A has the origin and OOS proof, strategy B is the one running."""
    a = template_chain()
    b = template_chain("qlib_alpha158:KLEN", demand="demand-b", backtest="bt-2")
    running = {name: b[name] for name in ("pool.json", "history.json", "envelope.json", "bindings.json")}
    stitched_a = run(tmp_path, {**a, **running})
    assert not stitched_a["passed"]
    assert statuses(stitched_a)["oos_admission"] == "passed"
    assert stitched_a["segments"]["pool_publication"]["reason"] == "not_a_live_pool_member"
    stitched_b = run(tmp_path, {**b, "origin.json": a["origin.json"]})
    assert not stitched_b["passed"]
    assert statuses(stitched_b)["paper_runtime"] == "passed"
    assert stitched_b["segments"]["origin"]["reason"] == "template_not_cited"


@pytest.mark.parametrize("path,value,segment", [
    ("origin.json/entry/metadata/alpha_template/expression", {"const": 1}, "origin"),
    ("origin.json/entry/metadata/alpha_template/template_id", "other", "origin"),
    ("origin.json/entry/owner_tenant", "foreign", "origin"),
    ("member.json/entry/replication_success", False, "oos_admission"),
    ("member.json/entry/artifact_state", "candidate", "oos_admission"),
    ("member.json/entry/evaluation_summary/out_of_sample_sharpe_ratio", None, "oos_admission"),
    ("member.json/entry/evaluation_summary/round_trips", 0, "oos_admission"),
    ("member.json/entry/replication_proof/owner_verified_binding/artifact_checksum", "other", "oos_admission"),
    ("member.json/entry/version", "2.0.0", "pool_publication"),
    ("member.json/entry/replication_proof/candidate_id", "other", "oos_admission"),
    ("member.json/entry/replication_proof/metadata/source_task_id", "other", "oos_admission"),
    ("envelope.json/entry/approval_decision_id", "other", "pool_publication"),
    ("bindings.json/data/0/plan_id", "another-plan", "paper_runtime"),
    ("bindings.json/data/0/plan_id", "", "paper_runtime"),
    ("bindings.json/data/0/binding_id", "", "paper_runtime"),
    ("bindings.json/data/0/effective_at", "", "paper_runtime"),
    ("bindings.json/data/0/strategy_id", "other", "paper_runtime"),
    ("bindings.json/data/0/metadata/strategy_id", "other", "paper_runtime"),
    ("member.json/entry/evaluation_summary/persona_id", "other", "oos_admission"),
    ("member.json/entry/evaluation_summary/demand_ref", "other", "oos_admission"),
    ("member.json/entry/evaluation_summary/template_id", "other", "oos_admission"),
    ("member.json/entry/evaluation_summary/family_id", "other", "oos_admission"),
    ("origin.json/entry/owner_tenant", None, "origin"),
    ("origin.json/entry/checksum", "other", "origin"),
    ("envelope.json/entry/version", "9.9.9", "pool_publication"),
    ("pool.json/members/0/risk_weight", 0.5, "pool_publication"),
    ("pool.json/members/0/baseline_ref", "other", "pool_publication"),
    ("history.json/data/published/1/status", "dispatched", "pool_publication"),
    ("history.json/data/published/1/members/0/virtual_only", True, "pool_publication"),
    ("history.json/data/published/1/members/0/version", "9.9.9", "pool_publication"),
    ("envelope.json/entry/checksum", "other", "pool_publication"),
    ("envelope.json/entry/metadata/strategy_artifact/strategy_logic/members", [], "pool_publication"),
    ("bindings.json/data", [], "paper_runtime"),
    ("bindings.json/data/0/status", "paused", "paper_runtime"),
    ("bindings.json/data/0/deployment_mode", "live", "paper_runtime"),
    ("bindings.json/data/0/artifact_version", "1.0.0", "paper_runtime"),
    ("bindings.json/data/0/capital_pool_id", "another-persona-pool", "paper_runtime"),
    ("bindings.json/data/0/persona_capital_binding_id", "another-persona-binding", "paper_runtime"),
    ("bindings.json/data/0/execution_mode", "live", "paper_runtime"),
    ("bindings.json/data/0/persona_id", "other", "paper_runtime"),
    ("bindings.json/data/0/tenant_id", "foreign", "paper_runtime"),
    ("bindings.json/data/0/metadata/persona_id", "other", "paper_runtime"),
    ("bindings.json/data/0/metadata/sponsor_persona_id", "other", "paper_runtime"),
    ("bindings.json/data/0/metadata/tenant_id", "foreign", "paper_runtime"),
    ("bindings.json/meta/surfaces/runtime_binding_list/status", "degraded", "paper_runtime"),
])
def test_each_segment_mismatch_is_rejected(tmp_path, path, value, segment):
    files = template_chain()
    node, keys = files, path.split("/")
    for key in keys[:-1]:
        node = node[int(key)] if isinstance(node, list) else node[key]
    node[int(keys[-1]) if isinstance(node, list) else keys[-1]] = value
    report = run(tmp_path, files)
    assert not report["passed"] and statuses(report)[segment] == "missing"


@pytest.mark.parametrize("key,value", [("execution_context", "live"), ("persona_id", "other"),
                                       ("tenant_id", "other")])
def test_member_outside_scope_or_paper_fails_every_segment(tmp_path, key, value):
    files = template_chain()
    files["member.json"]["entry"]["metadata"][key] = value
    report = run(tmp_path, files)
    assert not report["passed"] and set(statuses(report).values()) == {"missing"}


def test_uncited_source_record_and_non_factor_rule(tmp_path):
    files = card_chain()
    files["origin.json"] = {"source_record": source_record("src-other")}
    assert run(tmp_path, files)["segments"]["origin"]["reason"] == "source_record_not_cited"
    files = template_chain()
    files["member.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["kind"] = "momentum"
    assert not run(tmp_path, files)["passed"]


def test_missing_readback_is_reported_per_segment(tmp_path):
    files = template_chain()
    del files["bindings.json"]
    report = run(tmp_path, files)
    assert statuses(report) == dict(factor_rule="passed", origin="passed", oos_admission="passed",
                                    pool_publication="passed", paper_runtime="missing")
    assert report["segments"]["paper_runtime"]["reason"] == "missing_bindings.json"


def test_foreign_tenant_source_record_is_rejected(tmp_path):
    files = card_chain()
    files["origin.json"] = {"source_record": source_record(tenant="foreign")}
    assert run(tmp_path, files)["segments"]["origin"]["reason"] == "mismatch_tenant_id"


def test_template_constants_resolve_from_the_template_not_the_member(tmp_path):
    files = template_chain("qlib_alpha158:ROC5")
    assert run(tmp_path, files)["passed"]
    entry = files["origin.json"]["entry"]
    template = entry["metadata"]["alpha_template"]
    assert template["parameters"]["d"] == 5
    template["parameters"]["d"] = 6
    entry["checksum"] = alpha_template_definition_checksum(template)
    assert run(tmp_path, files)["segments"]["origin"]["reason"] == "rule_differs_from_template"


@pytest.mark.parametrize("key,value", [("risk_weight", 0), ("risk_weight", 0.5), ("version", "9.9.9")])
def test_rechecksummed_envelope_member_must_match_the_publication(tmp_path, key, value):
    files = template_chain()
    entry = files["envelope.json"]["entry"]
    envelope = entry["metadata"]["strategy_artifact"]
    envelope["strategy_logic"]["members"][0][key] = value
    entry["checksum"] = strategy_artifact_checksum(envelope)
    assert statuses(run(tmp_path, files))["pool_publication"] == "missing"


def test_trial_capped_weight_passes_and_must_match_policy_cap(tmp_path):
    assert run(tmp_path, template_chain(stage="trial", member_weight=0.5, weight=0.1))["passed"]
    assert run(tmp_path, template_chain(stage="trial", member_weight=0.05, weight=0.05))["passed"]
    for bad_weight in (0.4, 0.05):
        rejected = run(tmp_path, template_chain(stage="trial", member_weight=0.5, weight=bad_weight))
        assert rejected["segments"]["pool_publication"]["reason"] == "publication_weight"
    virtual = run(tmp_path, template_chain(stage="trial", member_weight=0.0, weight=0, virtual_only=True))
    assert virtual["segments"]["pool_publication"]["reason"] == "no_paper_risk_weight"


def test_retired_binding_is_ignored_but_two_live_bindings_are_not(tmp_path):
    files = template_chain()
    rows = files["bindings.json"]["data"]
    assert rows[1]["status"] == "retired" and run(tmp_path, files)["passed"]
    rows[1]["status"] = "paused"
    assert run(tmp_path, files)["segments"]["paper_runtime"]["reason"] == "ambiguous_running_binding"


def test_member_published_under_another_artifact_identity_is_rejected(tmp_path):
    """KMID's embedded artifact and backtest renamed to KLEN's ID in the member, pool and envelope."""
    files = template_chain()
    other = template_chain("qlib_alpha158:KLEN")["member.json"]["entry"]["registry_id"]
    files["member.json"]["entry"]["registry_id"] = other
    pool, history = files["pool.json"], files["history.json"]["data"]["published"]["1"]
    pool["members"][0]["artifact_ref"] = history["members"][0]["artifact_ref"] = other
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    history["pool_digest"] = canonical_digest(pool)
    entry = files["envelope.json"]["entry"]
    envelope = entry["metadata"]["strategy_artifact"]
    envelope["strategy_logic"]["members"][0]["member_id"] = other
    envelope["parameters"]["pool_digest"] = entry["metadata"]["pool_digest"] = history["pool_digest"]
    entry["checksum"] = strategy_artifact_checksum(envelope)
    report = run(tmp_path, files)
    assert not report["passed"] and set(statuses(report).values()) == {"missing"}


@pytest.mark.parametrize("key,value", [
    ("persona_id", "other"), ("tenant_id", "other"), ("execution_context", "live"), ("capital_scale_pct", 1.0),
    ("capital_pool_id", "other"), ("persona_capital_binding_id", "other"), ("pool_version", 99),
    ("pool_digest", "other"), ("previous_envelope_id", "other"), ("previous_envelope_version", "9.9.9"),
    ("rollback_target_registry_id", "other"),
])
def test_envelope_publication_scope_must_match(tmp_path, key, value):
    files = template_chain()
    files["envelope.json"]["entry"]["metadata"][key] = value
    report = run(tmp_path, files)
    assert report["segments"]["pool_publication"]["reason"] == "mismatch_" + key


@pytest.mark.parametrize("key,value", [("strategy_id", "other"), ("artifact_type", "strategy_spec")])
def test_envelope_entry_identity_must_match(tmp_path, key, value):
    files = template_chain()
    files["envelope.json"]["entry"][key] = value
    assert run(tmp_path, files)["segments"]["pool_publication"]["reason"] == "mismatch_" + key


@pytest.mark.parametrize("target,key,value,reason", [
    ("verdict", "admission_status", "rejected", "mismatch_admission_status"),
    ("verdict", "verdict_digest", "sha256:other", "mismatch_verdict_digest"),
    ("details", "out_of_sample_round_trips", 0, "mismatch_out_of_sample_round_trips"),
])
def test_contradictory_admission_record_is_rejected(tmp_path, target, key, value, reason):
    files = template_chain()
    proof = files["member.json"]["entry"]["replication_proof"]
    verdict = proof["owner_verified_binding"]["gate_verdict"]
    details = proof["replication_results"][0]["details"]
    {"verdict": verdict, "details": details}[target][key] = value
    if target == "details":
        # Even a verdict re-digested over the edited details cannot contradict the admitted trade count.
        verdict["verdict_digest"] = real_backtest_verdict_digest(details)
    assert run(tmp_path, files)["segments"]["oos_admission"]["reason"] == reason


def publisher_files(world, *, stage="active", risk_weight=1.0, policy=False,
                    compiled_tenant=publish_route.TENANT):
    """The envelope, history and binding written by the production publisher and coordinator."""
    source = template_chain(tenant=compiled_tenant)
    member = source["member.json"]["entry"]
    meta = member["metadata"]
    member["owner_tenant"] = meta["tenant_id"] = publish_route.TENANT
    meta["persona_id"] = member["evaluation_summary"]["persona_id"] = publish_route.PERSONA
    ref = member["registry_id"]
    member.update(approval(member))
    world.entries[ref] = member
    world.transport.objects[("registry", f"/api/registry/strategy-artifacts/{ref}")] = {
        "entry": deepcopy(member), "deployment_stage": "none"}
    pooled = PoolMember(artifact_ref=ref, checksum=member["checksum"], stage=stage, risk_weight=risk_weight,
                        baseline_ref=member["approval_decision_id"], joined_at="2026-07-15T00:00:00Z")
    world.append([pooled], 0, policy=policy)
    world.publisher.publish(tenant_id=publish_route.TENANT, persona_id=publish_route.PERSONA, requested_by="test")
    history = world.publisher.history(publish_route.TENANT, publish_route.PERSONA)
    published = history["published"]["1"]
    envelope_id = published["envelope_artifact_id"]
    bindings = list(world.runtime.bindings.values())
    for binding in bindings:
        # The fake runtime owner omits the activation time a real RuntimeBinding always carries.
        binding["effective_at"] = published["published_at"]
        # Nor does it stamp the time cutover retired the replaced binding.
        if binding["status"] == "retired":
            binding["retired_at"] = published["published_at"]
    envelope_entry_ = world.transport.objects[("registry", f"/api/registry/strategy-artifacts/{envelope_id}")]["entry"]
    plan_path = f"/api/deployment/plans/{published['deployment_plan_id']}"
    # The fake plan store keeps the derived transition and action; the posted body carries scale and rollback.
    posted, = (call[3] for call in world.transport.calls
               if call[0] == "POST" and call[2] == "/api/deployment/plans" and call[3]["plan_id"] ==
               published["deployment_plan_id"])
    plan = {**world.transport.objects[("deployment", plan_path)], **{k: posted[k] for k in ("scale", "rollback")}}
    for binding in bindings:
        if binding["status"] == "active":
            load_proof(binding, publish_route.TENANT, envelope_entry_, plan)
    files = {
        "member.json": {"entry": member, "deployment_stage": "none"},
        "origin.json": source["origin.json"],
        "pool.json": world.pool.current(publish_route.PERSONA, publish_route.TENANT),
        "history.json": {"data": history},
        # The fake registry returns the entry alone; the real view always derives a deployment stage.
        "envelope.json": {"entry": envelope_entry_, "deployment_stage": "none"},
        "bindings.json": {"data": bindings,
                          "meta": {"surfaces": {"runtime_binding_list": {"status": "ok"}}}},
    }
    return deepcopy(files), pooled


def rehash_envelope(files):
    """Recompute envelope checksum, approval candidate_digest and loader artifact/approval digests."""
    entry = files["envelope.json"]["entry"]
    envelope = entry["metadata"]["strategy_artifact"]
    checksum = strategy_artifact_checksum(envelope)
    entry["checksum"] = checksum
    entry["approval_evidence"]["candidate_digest"] = checksum
    approval_actor = str(entry["approval_evidence"]["actor_id"]).strip()
    approval_sha256 = probe.approval_decision_digest(entry["approval_evidence"])
    for binding in files["bindings.json"]["data"]:
        if binding.get("status") == "active":
            binding["metadata"]["authoritative_loader_attestation"].update(
                artifact_checksum=checksum,
                approval_actor_id=approval_actor,
                approval_decision_sha256=approval_sha256,
            )


def evaluate_world(tmp_path, files):
    return probe.evaluate(export(tmp_path, files), publish_route.TENANT, publish_route.PERSONA)


def test_real_publisher_output_passes_every_segment(world, tmp_path):
    files, _ = publisher_files(world)
    report = evaluate_world(tmp_path / "snapshot", files)
    assert report["passed"], {k: v.get("reason") for k, v in report["segments"].items() if "reason" in v}


def test_real_publisher_trial_uses_policy_cap_and_rejects_rehashed_over_cap(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    pin = files["history.json"]["data"]["published"]["1"]["members"][0]
    pinned = files["envelope.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["members"][0]
    assert pin["risk_weight"] == pinned["risk_weight"] == 0.1
    assert pin["virtual_only"] is pinned["virtual_only"] is False
    report = evaluate_world(tmp_path / "valid-trial", files)
    assert report["passed"], {k: v.get("reason") for k, v in report["segments"].items() if "reason" in v}

    both_over = deepcopy(files)
    both_over["history.json"]["data"]["published"]["1"]["members"][0]["risk_weight"] = 0.4
    both_over["envelope.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["members"][0][
        "risk_weight"] = 0.4
    rehash_envelope(both_over)
    rejected_both = evaluate_world(tmp_path / "both-over-cap", both_over)
    assert not rejected_both["passed"]
    assert rejected_both["segments"]["pool_publication"]["reason"] == "publication_weight"
    assert statuses(rejected_both)["paper_runtime"] == "passed"

    env_only_over = deepcopy(files)
    env_only_over["envelope.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["members"][0][
        "risk_weight"] = 0.4
    rehash_envelope(env_only_over)
    rejected_env = evaluate_world(tmp_path / "env-over-cap", env_only_over)
    assert not rejected_env["passed"]
    assert rejected_env["segments"]["pool_publication"]["reason"] == "publication_weight"
    assert statuses(rejected_env)["paper_runtime"] == "passed"


def test_real_publisher_zero_weight_trial_is_rejected_even_if_virtual_flag_forged(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.0, policy=True)
    report = evaluate_world(tmp_path / "zero-trial", files)
    assert not report["passed"]
    assert report["segments"]["pool_publication"]["reason"] == "no_paper_risk_weight"

    forged = deepcopy(files)
    forged["history.json"]["data"]["published"]["1"]["members"][0]["virtual_only"] = False
    forged["envelope.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["members"][0][
        "virtual_only"] = False
    rehash_envelope(forged)
    rejected = evaluate_world(tmp_path / "forged-virtual", forged)
    assert not rejected["passed"]
    assert rejected["segments"]["pool_publication"]["reason"] == "mismatch_virtual_only"
    assert statuses(rejected)["paper_runtime"] == "passed"


@pytest.mark.parametrize("bad_joined_at", ["2999-01-01T00:00:00Z", "2026-01-01T00:00:00Z", None])
def test_real_publisher_rejects_rehashed_envelope_member_joined_at_drift(world, tmp_path, bad_joined_at):
    files, _ = publisher_files(world)
    pinned = files["envelope.json"]["entry"]["metadata"]["strategy_artifact"]["strategy_logic"]["members"][0]
    if bad_joined_at is None:
        pinned.pop("joined_at")
    else:
        pinned["joined_at"] = bad_joined_at
    rehash_envelope(files)
    report = evaluate_world(tmp_path / "drift-joined", files)
    assert not report["passed"]
    assert report["segments"]["pool_publication"]["reason"] == "mismatch_joined_at"
    assert statuses(report)["paper_runtime"] == "passed"


@pytest.mark.parametrize("bad_joined_at,reason", [
    ("2999-01-01T00:00:00Z", "invalid_time"),
    ("2026-01-01T00:00:00", "invalid_time"),
    ("soon", "unreadable:ValueError"),
    ("2026-01-10T00:00:00Z", "joined_after_pool_created"),
])
def test_consistent_invalid_joined_at_across_pool_history_and_envelope_is_rejected(tmp_path, bad_joined_at, reason):
    files = template_chain()
    pool = files["pool.json"]
    history = files["history.json"]["data"]["published"]["1"]
    pool["members"][0]["joined_at"] = history["members"][0]["joined_at"] = bad_joined_at
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    history["pool_digest"] = canonical_digest(pool)
    entry = files["envelope.json"]["entry"]
    envelope = entry["metadata"]["strategy_artifact"]
    envelope["parameters"]["pool_digest"] = entry["metadata"]["pool_digest"] = history["pool_digest"]
    envelope["strategy_logic"]["members"][0]["joined_at"] = bad_joined_at
    rehash_envelope(files)
    report = run(tmp_path, files)
    assert not report["passed"]
    assert report["segments"]["pool_publication"]["reason"] == reason


def test_superseded_publication_cannot_be_reported_as_running(world, tmp_path):
    """v1 readbacks kept, the sole member removed and v2 published; only the history is re-read."""
    files, pooled = publisher_files(world)
    removed = PoolMember(artifact_ref=pooled.artifact_ref, checksum=pooled.checksum, stage="removed", risk_weight=0.0,
                         baseline_ref=pooled.baseline_ref, joined_at=pooled.joined_at,
                         removed_at="2026-07-16T00:00:00Z", removal_reason="retired")
    world.append([removed], 1)
    world.publisher.publish(tenant_id=publish_route.TENANT, persona_id=publish_route.PERSONA, requested_by="test")
    history = world.publisher.history(publish_route.TENANT, publish_route.PERSONA)
    assert history["current_envelope"]["pool_version"] == 2
    report = evaluate_world(tmp_path / "snapshot", {**files, "history.json": {"data": deepcopy(history)}})
    assert not report["passed"]
    for name in ("pool_publication", "paper_runtime"):
        assert report["segments"][name]["reason"] == "mismatch_pool_version"


@pytest.mark.parametrize("key,value", [("pool_version", 2), ("artifact_id", "other"), ("version", "9.9.9"),
                                       ("plan_id", "other")])
def test_current_envelope_must_be_the_judged_publication(tmp_path, key, value):
    files = template_chain()
    files["history.json"]["data"]["current_envelope"][key] = value
    report = run(tmp_path, files)
    assert report["segments"]["pool_publication"]["reason"] == "mismatch_" + key
    assert report["segments"]["paper_runtime"]["reason"] == "mismatch_" + key


@pytest.mark.parametrize("key,value", [
    ("strategy_id", "other"), ("artifact_type", "strategy_spec"), ("lineage", {"source_run_ids": ["other"]}),
    ("storage_ref", {"backend": "inline", "path": "$.entry.metadata.draft"}),
])
def test_member_registry_entry_must_be_its_own_strategy_artifact(tmp_path, key, value):
    files = template_chain()
    files["member.json"]["entry"][key] = value
    report = run(tmp_path, files)
    assert not report["passed"] and report["member"]["reason"] == "mismatch_" + key


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("fault,reason", [
    ("replication_failed", "mismatch_replication_status"),
    ("required_failed", "required_criterion_not_passed"),
    ("required_missing", "required_criterion_not_passed"),
    ("optional_failed", "optional_criteria_below_threshold"),
    ("verdict_family", "mismatch_family_id"),
    ("verdict_trials", "mismatch_trial_count"),
    ("details_fill", "mismatch_fill_convention"),
    ("loose_mandate", "looser_than_gate_policy"),
])
def test_admission_must_meet_the_gate_and_agree_with_itself(tmp_path, build, fault, reason):
    files = build()
    proof = files["member.json"]["entry"]["replication_proof"]
    verdict = proof["owner_verified_binding"]["gate_verdict"]
    results = {r["criterion_id"]: r for r in proof["replication_results"]}
    details = results["real_backtest_validation"]["details"]
    if fault == "replication_failed":
        proof["replication_status"] = "failed"
    elif fault == "required_failed":
        results["schema_validity"]["passed"] = False
    elif fault == "required_missing":
        proof["replication_results"].remove(results["schema_validity"])
    elif fault == "optional_failed":
        results["confidence_score"]["passed"] = False
    elif fault == "verdict_family":
        verdict["family_id"] = "other"
    elif fault == "verdict_trials":
        verdict["trial_count"] = 2
    elif fault == "details_fill":
        details["fill_convention"] = "other"
    else:
        details["mandate_max_drawdown"] = verdict["mandate_max_drawdown"] = 0.9
    # The summarised run stays consistent, so each fault is the only contradiction.
    proof["metadata"]["backtest_summary"] = deepcopy(details)
    verdict["verdict_digest"] = real_backtest_verdict_digest(details)
    assert run(tmp_path, files)["segments"]["oos_admission"]["reason"] == reason


@pytest.mark.parametrize("change", [
    {"connector_id": None}, {"title": None}, {"content_ref": None}, {"source_type": "other"},
    {"status": "rejected"}, {"status": "other"},
])
def test_source_record_must_be_complete_and_not_rejected(tmp_path, change):
    files = card_chain()
    record = files["origin.json"]["source_record"]
    for key, value in change.items():
        if value is None:
            del record[key]
        else:
            record[key] = value
    assert statuses(run(tmp_path, files))["origin"] == "missing"


@pytest.mark.parametrize("key,value", [
    *[(key, ...) for key in ("status", "created_at", "trace_id")],
    *[(key, None) for key in ("content_ref", "title", "connector_id")],
    ("created_at", "soon"), ("created_at", "2999-01-01T00:00:00Z"), ("unknown_field", "x"),
])
def test_source_record_is_judged_as_stored_not_as_coerced(tmp_path, key, value):
    files = card_chain()
    record = files["origin.json"]["source_record"]
    if value is ...:
        del record[key]
    else:
        record[key] = value
    report = run(tmp_path, files)
    assert not report["passed"] and report["segments"]["origin"]["status"] == "missing"


@pytest.mark.parametrize("build", [template_chain, card_chain])
def test_defined_sharpe_instrument_counts_pass(tmp_path, build):
    files = build()
    counted = {"defined": 1, "excluded": {"no_trading_activity": 1}}
    sharpe_counts({"in_sample": counted, "out_of_sample": counted, "walk_forward_folds": {"fold_1": counted}})(files)
    assert run(tmp_path, files)["passed"]


def rewrite_admission(files, change):
    """Change the recorded evidence consistently: summary, proof, binding, details and verdict digest."""
    entry = files["member.json"]["entry"]
    proof = entry["replication_proof"]
    binding = proof["owner_verified_binding"]
    details = proof["replication_results"][0]["details"]
    change(entry["evaluation_summary"], binding, details)
    proof["evaluation_summary"] = {k: v for k, v in entry["evaluation_summary"].items()
                                   if k in proof["evaluation_summary"]}
    proof["metadata"]["backtest_summary"] = deepcopy(details)
    binding["gate_verdict"]["verdict_digest"] = real_backtest_verdict_digest(details)


def one_round_trip(summary, binding, details):
    summary["round_trips"] = binding["out_of_sample_round_trips"] = details["out_of_sample_round_trips"] = 1


def losing_sharpe(summary, binding, details):
    for holder in (summary, binding, details):
        holder["out_of_sample_sharpe_ratio"] = -5.0
    details["deflated_sharpe_ratio"] = -5.0 - details["sharpe_haircut"]


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("change,reason", [
    (one_round_trip, "gate_threshold_not_met:oos_minimum_round_trips_met"),
    (losing_sharpe, "gate_threshold_not_met:oos_sharpe_positive_after_costs,"
                    "oos_sharpe_exceeds_deflated_threshold,oos_sharpe_beats_buy_and_hold"),
    (lambda s, b, d: d.update(checks={"placeholder": True}), "gate_checks_incomplete"),
    (lambda s, b, d: d["checks"].pop("sharpe_values_finite"), "gate_checks_incomplete"),
    (lambda s, b, d: d.update(walk_forward_fold_sharpes=[0.5, 0.6]),
     "gate_threshold_not_met:walk_forward_consistent_across_folds"),
    (lambda s, b, d: d.update(walk_forward_fold_returns=[0.5, -0.1, -0.1]),
     "gate_threshold_not_met:walk_forward_consistent_across_folds"),
    (lambda s, b, d: d["history_check"].update(trading_days=479), "insufficient_history"),
])
def test_self_consistent_admission_below_the_gate_is_rejected(tmp_path, build, change, reason):
    files = build()
    rewrite_admission(files, change)
    assert run(tmp_path, files)["segments"]["oos_admission"]["reason"] == reason


def test_verdict_family_must_be_the_registered_family(tmp_path):
    files = template_chain()

    def other_family(summary, binding, details):
        details["family_id"] = binding["gate_verdict"]["family_id"] = "other"

    rewrite_admission(files, other_family)
    assert run(tmp_path, files)["segments"]["oos_admission"]["reason"] == "mismatch_family_id"


def test_summarised_backtest_must_be_the_judged_one(tmp_path):
    files = template_chain()
    files["member.json"]["entry"]["replication_proof"]["metadata"]["backtest_summary"]["backtest_run_id"] = "bt-9"
    assert run(tmp_path, files)["segments"]["oos_admission"]["reason"] == "mismatch_backtest_summary"


@pytest.mark.parametrize("field,value,holders", [
    ("deployment_plan_id", "plan-persona-{}-v2", ("published", "current", "binding")),
    ("approval_decision_id", "apv-persona-{}-v2", ("published", "envelope")),
])
def test_publication_identities_belong_to_the_pool_version(tmp_path, field, value, holders):
    """v1 readbacks whose plan or approval is consistently replaced by another version's."""
    files = template_chain()
    other = value.format(f"pool-{IDS.token}")
    history = files["history.json"]["data"]
    history["published"]["1"][field] = other
    if "current" in holders:
        history["current_envelope"]["plan_id"] = files["bindings.json"]["data"][0]["plan_id"] = other
    if "envelope" in holders:
        files["envelope.json"]["entry"][field] = other
    report = run(tmp_path, files)
    assert report["segments"]["pool_publication"]["reason"] == "mismatch_" + field
    assert report["segments"]["paper_runtime"]["reason"] == "mismatch_" + field


@pytest.mark.parametrize("key,value", [("admission", "other"), ("execution_context", "live"),
                                       ("capital_scale_pct", 1.0), ("pool_version", 2)])
def test_envelope_must_be_registered_for_this_paper_publication(tmp_path, key, value):
    files = template_chain()
    files["envelope.json"]["entry"]["evaluation_summary"][key] = value
    assert run(tmp_path, files)["segments"]["pool_publication"]["reason"] == "mismatch_" + key


def member_entry(files):
    return files["member.json"]["entry"]


def envelope_entry(files):
    return files["envelope.json"]["entry"]


def decision(entry_of, **change):
    return lambda files: entry_of(files)["approval_evidence"].update(change)


def recorded(change):
    """Edit the judged details, then re-summarise and re-digest so only the edit is contradictory."""
    def apply(files):
        proof = member_entry(files)["replication_proof"]
        details = next(r for r in proof["replication_results"]
                       if r["criterion_id"] == "real_backtest_validation")["details"]
        change(details)
        proof["metadata"]["backtest_summary"] = deepcopy(details)
        proof["owner_verified_binding"]["gate_verdict"]["verdict_digest"] = real_backtest_verdict_digest(details)
    return apply


def sharpe_counts(windows):
    return recorded(lambda d: d.update(sharpe_instruments=deepcopy(windows)))


def binding(**change):
    return lambda files: files["bindings.json"]["data"][0].update(change)


def borrowed_approval(files):
    envelope_entry(files)["approval_evidence"] = deepcopy(member_entry(files)["approval_evidence"])


def proof_of(files):
    return member_entry(files)["replication_proof"]


def mechanism(*, passed=None, status=None, stated=None):
    """Edit the mechanism stage, its details, or only the copies the proof states elsewhere."""
    def apply(files):
        proof = proof_of(files)
        stage = next(r for r in proof["replication_results"] if r["criterion_id"] == "mechanism_stage")
        if passed is not None:
            stage["passed"] = passed
        if status:
            stage["details"]["mechanism_status"] = status
        if stated:
            proof["metadata"].update(mechanism_status=stated, mechanism=dict(mechanism_status=stated))
    return apply


def drop_mechanism(files):
    results = proof_of(files)["replication_results"]
    results[:] = [r for r in results if r["criterion_id"] != "mechanism_stage"]


def outer(**change):
    return lambda files: envelope_entry(files).update(change)


def other_family(files):
    """Every record of the family says another one, re-digested, while the origin stays."""
    entry = member_entry(files)
    for holder in (entry["metadata"], entry["evaluation_summary"], proof_of(files)["evaluation_summary"],
                   proof_of(files)["owner_verified_binding"]["gate_verdict"]):
        holder["family_id"] = "template:other:other"
    recorded(lambda d: d.update(family_id="template:other:other"))(files)


def attested(**change):
    return lambda f: f["bindings.json"]["data"][0]["metadata"]["authoritative_loader_attestation"].update(change)


def bound(**change):
    return lambda f: f["bindings.json"]["data"][0]["metadata"].update(change)


def replaced(**change):
    return lambda f: f["bindings.json"]["data"][1].update(change)


def member_checksum(files):
    attested(artifact_checksum=member_entry(files)["checksum"])(files)


def control_checksum(artifact, boundary):
    return strategy_artifact_checksum(ReplicationGate._whole_boundary_control_artifact(artifact, list(boundary)))


def screen(gap=1.0, **change):
    """A recorded screen comparison of the judged run, with the control ``gap`` Sharpe below the screened run."""
    def edit(d, artifact):
        boundary = change.get("boundary_symbols", ["2317.TW", "2330.TW"])
        sharpe, total, run = (d[key] for key in ("out_of_sample_sharpe_ratio", "out_of_sample_total_return",
                                                 "backtest_run_id"))
        d["screen_contribution"] = dict(
            status="contributes", screened_backtest_run_id=run, control_backtest_run_id=run + "-entry-only",
            required_sharpe_improvement=GateConfig().min_screen_oos_sharpe_improvement, screened_oos_sharpe=sharpe,
            screened_oos_total_return=total, control_oos_sharpe=sharpe - gap, control_oos_total_return=total,
            comparison_metric="oos_sharpe", oos_improvement=sharpe - (sharpe - gap),
            oos_sharpe_improvement=sharpe - (sharpe - gap), boundary_symbols=boundary,
            control_artifact_checksum=control_checksum(artifact, boundary))
        d["screen_contribution"].update(change)
    return lambda f: recorded(lambda d: edit(d, member_entry(f)["metadata"]["strategy_artifact"]))(f)


def stages(name, **change):
    return lambda files: files[name].update(change)


def plan_scale(**change):
    return attested(deployment_plan_scale=dict(capital_scale_pct=0.0, gross_scale_pct=100.0) | change)


def plan_rollback(**change):
    return lambda f: f["bindings.json"]["data"][0]["metadata"]["authoritative_loader_attestation"][
        "deployment_plan_rollback"].update(change)


def _parent_effective_after_retired(files):
    parent = files["bindings.json"]["data"][1]
    ret_dt = datetime.fromisoformat(parent["retired_at"].replace("Z", "+00:00")).astimezone(timezone.utc).replace(
        microsecond=0)
    if ret_dt + timedelta(seconds=1) <= datetime.now(timezone.utc):
        parent["effective_at"] = _iso_utc(ret_dt + timedelta(seconds=1))
    else:
        parent["effective_at"] = _iso_utc(ret_dt)
        parent["retired_at"] = _iso_utc(ret_dt - timedelta(seconds=1))


def _verified_after_effective(files):
    active = files["bindings.json"]["data"][0]
    eff_dt = datetime.fromisoformat(active["effective_at"].replace("Z", "+00:00")).astimezone(timezone.utc).replace(
        microsecond=0)
    if eff_dt + timedelta(seconds=1) <= datetime.now(timezone.utc):
        attested(verified_at=_iso_utc(eff_dt + timedelta(seconds=1)))(files)
    else:
        active["effective_at"] = _iso_utc(eff_dt - timedelta(seconds=1))


def _duplicate_active_binding(prepend):
    def apply(files):
        rows = files["bindings.json"]["data"]
        dup = deepcopy(rows[0])
        dup["status"] = "retired"
        dup["retired_at"] = rows[1]["retired_at"]
        rows.insert(0, dup) if prepend else rows.append(dup)
    return apply


def _duplicate_parent_binding(prepend):
    def apply(files):
        rows = files["bindings.json"]["data"]
        dup = deepcopy(rows[1])
        dup["artifact_version"] = "9.9.9"
        rows.insert(0, dup) if prepend else rows.append(dup)
    return apply


FOLDS = "gate_threshold_not_met:walk_forward_consistent_across_folds"
CONTRADICTIONS = [
    *[("oos_admission", "mismatch_" + key, decision(member_entry, **{key: "other"}))
      for key in ("decision_id", "tenant_id", "target_id", "target_version", "candidate_digest")],
    *[("pool_publication", "mismatch_" + key, decision(envelope_entry, **{key: "other"}))
      for key in ("decision_id", "tenant_id", "target_id", "target_version", "candidate_digest")],
    ("oos_admission", "approval_not_valid", decision(member_entry, decision="rejected")),
    ("pool_publication", "approval_not_valid", decision(envelope_entry, decision="rejected")),
    ("oos_admission", "approval_not_valid", decision(member_entry, expires_at="2000-01-01T00:00:00Z")),
    ("pool_publication", "mismatch_decision_id", borrowed_approval),
    ("member", "mismatch_capital_scale_pct",
     lambda f: member_entry(f)["metadata"].update(capital_scale_pct=10)),
    ("oos_admission", "transaction_costs_not_applied",
     recorded(lambda d: d["transaction_costs"].update(applied_on_every_fill=False))),
    ("oos_admission", "transaction_costs_not_applied",
     recorded(lambda d: d["transaction_costs"].update(commission_rate=0.0))),
    ("oos_admission", "fold_count_mismatch",
     recorded(lambda d: d.update(walk_forward_fold_returns=d["walk_forward_fold_returns"][:2]))),
    ("oos_admission", "mismatch_max_fold_profit_share",
     recorded(lambda d: d.update(max_fold_profit_share=0.1))),
    ("oos_admission", FOLDS, recorded(lambda d: d.update(walk_forward_fold_returns=[1, 1e-20, 0]))),
    ("oos_admission", FOLDS, recorded(lambda d: d.update(
        walk_forward_fold_returns=[1, 1e-20, 0], max_fold_profit_share=1.0))),
    ("paper_runtime", "invalid_time", binding(effective_at="2999-01-01T00:00:00Z")),
    ("paper_runtime", "invalid_time", binding(effective_at="2026-01-01T00:00:00")),
    ("paper_runtime", "unreadable:ValueError", binding(effective_at="soon")),
    ("paper_runtime", "binding_retired", binding(retired_at="2026-01-02T00:00:00Z")),
    ("paper_runtime", "binding_retired", binding(retired_at="soon")),
    *[("paper_runtime", "rollback_binding", binding(**{key: value})) for key, value in (
        ("rollback_parent", "other-binding"), ("rollback_action_type", "pause_then_replace"))],
    ("paper_runtime", "rollback_binding", binding(rollback_parent="other-binding", rollback_action_type="pause_then_replace")),
    ("paper_runtime", "invalid_time", replaced(effective_at="2999-01-01T00:00:00Z")),
    ("paper_runtime", "retired_before_effective", _parent_effective_after_retired),
    ("paper_runtime", "mismatch_strategy_artifact_id", bound(strategy_artifact_id="env-0")),
    ("paper_runtime", "mismatch_execution_context", replaced(metadata={"execution_context": "live"})),
    ("paper_runtime", "mismatch_persona_capital_binding_id", replaced(metadata={"persona_capital_binding_id": "other"})),
    ("paper_runtime", "mismatch_strategy_artifact_id",
     lambda f: f["bindings.json"]["data"][1]["metadata"].update(
         strategy_artifact_id=f["envelope.json"]["entry"]["registry_id"])),
    ("paper_runtime", "effective_before_verification", binding(effective_at="2020-01-01T00:00:00Z")),
    ("paper_runtime", "invalid_time", attested(verified_at="2999-01-01T00:00:00Z")),
    ("paper_runtime", "invalid_time", attested(verified_at="2026-01-09T10:00:01")),
    ("paper_runtime", "unreadable:KeyError",
     lambda f: f["bindings.json"]["data"][0]["metadata"]["authoritative_loader_attestation"].pop("verified_at")),
    ("paper_runtime", "verified_before_pool_created", attested(verified_at="2026-01-09T09:59:59Z")),
    ("paper_runtime", "effective_before_verification", _verified_after_effective),
    *[("oos_admission", "no_defined_sharpe_instrument", sharpe_counts(window)) for window in (
        {"out_of_sample": {"defined": 0, "excluded": {"no_trading_activity": 1}}},
        {"in_sample": {"defined": 0, "excluded": {"zero_return_variance": 1}}},
        {"walk_forward_folds": {"fold_1": {"defined": 0, "excluded": {"no_trading_activity": 1}}}},
        {"out_of_sample": {"defined": 0, "excluded": {"no_trading_activity": 1}}, "walk_forward_folds": {"out_of_sample": {"defined": 1}}})],
    *[("oos_admission", "mismatch_" + key, decision(member_entry, **{key: "other"}))
      for key in ("persona_id", "proposal_id")],
    *[("pool_publication", "mismatch_" + key, decision(envelope_entry, **{key: "other"}))
      for key in ("persona_id", "capital_pool_id", "proposal_id")],
    ("oos_admission", "invalid_time", decision(member_entry, decided_at="2999-01-01T00:00:00Z")),
    ("pool_publication", "invalid_time", decision(envelope_entry, decided_at="2999-01-01T00:00:00Z")),
    ("oos_admission", "decided_after_approval",
     lambda f: member_entry(f).update(approved_at="2025-12-31T00:00:00Z")),
    ("oos_admission", "mechanism_veto", mechanism(passed=False, status="contradicted", stated="contradicted")),
    ("oos_admission", "mechanism_veto", mechanism(passed=False)),
    ("oos_admission", "mechanism_veto", mechanism(status="contradicted")),
    ("oos_admission", "mechanism_veto", drop_mechanism),
    ("oos_admission", "mismatch_mechanism_status", mechanism(stated="contradicted")),
    *[("oos_admission", "invalid_evaluation_digest",
       lambda f, v=v: proof_of(f)["owner_verified_binding"].update(evaluation_digest=v))
      for v in ("sha256:", "sha256:other", "sha256:" + "0" * 63)],
    ("pool_publication", "mismatch_lineage", outer(lineage={"parent_registry_ids": ["wrong"]})),
    ("pool_publication", "mismatch_storage_ref", outer(storage_ref={"backend": "inline", "path": "$.other"})),
    *[("oos_admission", "mismatch_" + key, lambda f, k=key, v=value: proof_of(f)["metadata"].update({k: v}))
      for key, value in (("passed_all_required", False), ("optional_pass_rate", 0.0))],
    *[("oos_admission", "mismatch_" + key, recorded(lambda d, k=key, v=value: d.update({k: v})))
      for key, value in (("deflated_sharpe_threshold", 10.0), ("family_total_trial_count", 1000))],
    ("oos_admission", "mismatch_status",
     recorded(lambda d: d.update(screen_contribution={"status": "screen_dropped"}))),
    ("oos_admission", "mismatch_screened_backtest_run_id", screen(screened_backtest_run_id="bt-other")),
    ("oos_admission", "mismatch_oos_improvement", screen(oos_improvement=-5)),
    ("oos_admission", "screen_adds_nothing", screen(gap=0.0)),
    ("oos_admission", "mismatch_comparison_metric", screen(comparison_metric="oos_total_return")),
    ("oos_admission", "not_daily_backtest", recorded(lambda d: d.update(trial_frequency="1m"))),
    ("oos_admission", "not_daily_backtest", recorded(lambda d: d.update(intraday={}))),
    ("oos_admission", "undefined_sharpe_recorded",
     recorded(lambda d: d.update(undefined_sharpe={"out_of_sample": "zero_variance"}))),
    ("oos_admission", "unverified_registry_baseline", recorded(lambda d: d.update(status="failed"))),
    ("oos_admission", "unverified_registry_baseline", recorded(lambda d: d.update(failed_checks=["x"]))),
    ("member", "not_paper_deployment_stage", stages("member.json", deployment_stage="live")),
    ("member", "not_paper_deployment_stage", stages("member.json", deployment_stage=None)),
    ("member", "not_paper_deployment_stage", lambda f: member_entry(f).update(deployment_summary=dict(current_stage="live"))),
    ("pool_publication", "not_paper_deployment_stage", stages("envelope.json", deployment_stage="canary")),
    ("pool_publication", "not_paper_deployment_stage", stages("envelope.json", deployment_stage="live")),
    ("paper_runtime", "not_paper_deployment_stage", attested(registry_deployment_stage="live")),
    ("paper_runtime", "mismatch_deployment_plan_runtime_action", attested(deployment_plan_runtime_action="deploy")),
    ("paper_runtime", "mismatch_deployment_plan_transition_type", attested(deployment_plan_transition_type="activate")),
    ("paper_runtime", "mismatch_capital_scale_pct", plan_scale(capital_scale_pct=10)),
    ("paper_runtime", "capital_ramp_scheduled", plan_scale(ramp_schedule=["10"])),
    ("paper_runtime", "mismatch_target_version", plan_rollback(target_version="9.9.9")),
    ("paper_runtime", "mismatch_target_artifact_id", plan_rollback(target_artifact_id="other")),
    ("paper_runtime", "mismatch_allowed_deployment_scope", attested(allowed_deployment_scope="none")),
    ("paper_runtime", "mismatch_allowed_deployment_scope", attested(allowed_deployment_scope="live")),
    ("paper_runtime", "mismatch_persona_capital_binding_status", attested(persona_capital_binding_status="inactive")),
    ("paper_runtime", "mismatch_status", replaced(status="failed")),
    ("paper_runtime", "unreadable:KeyError", lambda f: f["bindings.json"]["data"][1].pop("retired_at")),
    ("paper_runtime", "foreign_binding", replaced(metadata={"tenant_id": "other"})),
    ("paper_runtime", "foreign_binding", replaced(tenant_id="other")),
    *[("oos_admission", "backtest_run_ref_mismatch", recorded(lambda d, v=v: d.update(artifact_ref=v)))
      for v in ("vectorbt://backtest-runs/bt-other",
                dict(artifact_type="backtest_run", uri="backtest://bt-other", run_id="bt-other"))],
    ("paper_runtime", "mismatch_tenant_id", attested(tenant_id="other")),
    ("paper_runtime", "mismatch_artifact_checksum", member_checksum),
    ("paper_runtime", "mismatch_deployment_plan_current_stage", attested(deployment_plan_current_stage="live")),
    ("paper_runtime", "mismatch_pool_version", bound(pool_version=10)),
    ("paper_runtime", "mismatch_execution_context", bound(execution_context="live")),
    ("paper_runtime", "load_attestation_mismatch", bound(replacement_parent_binding_id="other")),
    ("paper_runtime", "load_attestation_mismatch", bound(replacement_kind="rollback")),
    *[("paper_runtime", "replaced_binding_unverified", replaced(**{key: "other"}))
      for key in ("binding_id", "runtime_id", "capital_pool_id", "persona_capital_binding_id", "deployment_mode")],
    *[("paper_runtime", reason, attested(approval_authorization_scope=scope)) for reason, scope in (
        ("approval_scope_mismatch", dict(environment="dev", allowed_target_stages=["live"], max_capital_scale_pct=0)),
        ("approval_scope_mismatch", dict(environment="dev", allowed_target_stages=["paper"], max_capital_scale_pct=0)))],
    ("paper_runtime", "unreadable:RuntimeBindingError", replaced(execution_mode="live")),
    ("paper_runtime", "invalid_runtime_binding", replaced(plan_id="")),
    *[("oos_admission", "screen_boundary_invalid", screen(boundary_symbols=v))
      for v in ([], ["2330.TW", "2317.TW"], ["2330.TW", "2330.TW"])],
    ("oos_admission", "mismatch_control_artifact_checksum", screen(control_artifact_checksum="sha256:other")),
    ("paper_runtime", "mismatch_artifact_id", replaced(artifact_id="other")),
    ("paper_runtime", "mismatch_artifact_version", replaced(artifact_version="9.0.0")),
    ("origin", "mismatch_family_id", other_family),
    ("oos_admission", "unreadable:KeyError", recorded(lambda d: d.pop("out_of_sample_total_return"))),
    ("oos_admission", "invalid_trial_count", recorded(lambda d: d.update(frequency_trial_count=2))),
    ("oos_admission", "mismatch_deflated_sharpe_ratio", recorded(lambda d: d.update(deflated_sharpe_ratio=-10))),
    ("paper_runtime", "mismatch_approval_actor_id", attested(approval_actor_id="other-actor")),
    ("paper_runtime", "mismatch_approval_actor_id",
     lambda f: f["bindings.json"]["data"][0]["metadata"]["authoritative_loader_attestation"].pop("approval_actor_id")),
    ("paper_runtime", "mismatch_approval_decision_sha256",
     lambda f: attested(approval_decision_sha256=probe.approval_decision_digest(
         envelope_entry(f)["approval_evidence"] | {"target_id": "other-envelope", "target_version": "9.9.9"}))(f)),
    ("paper_runtime", "invalid_plan_status", attested(plan_status="executed")),
    ("paper_runtime", "parent_retired_before_replacement", replaced(retired_at="2026-01-09T10:00:00Z")),
    ("paper_runtime", "invalid_time", replaced(retired_at="2999-01-01T00:00:00Z")),
    ("paper_runtime", "duplicate_binding_id", _duplicate_active_binding(False)),
    ("paper_runtime", "duplicate_binding_id", _duplicate_active_binding(True)),
    ("paper_runtime", "duplicate_binding_id", _duplicate_parent_binding(True)),
    ("paper_runtime", "duplicate_binding_id", _duplicate_parent_binding(False)),
    ("pool_publication", "mismatch_producer_run_id",
     lambda f: outer(producer_run_id=envelope_entry(f)["producer_run_id"].replace("-v1", "-v2"))(f)),
    ("pool_publication", "mismatch_producer_run_id", lambda f: envelope_entry(f).pop("producer_run_id")),
    ("pool_publication", "mismatch_rollback_target", outer(rollback_target="different-envelope")),
    ("pool_publication", "mismatch_rollback_target", lambda f: envelope_entry(f).pop("rollback_target")),
]


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("segment,reason,change", CONTRADICTIONS)
def test_contradictory_approval_cost_fold_or_runtime_record_is_rejected(tmp_path, build, segment, reason, change):
    files = build()
    change(files)
    report = run(tmp_path, files)
    found = report["member"] if segment == "member" else report["segments"][segment]
    assert not report["passed"] and found["reason"] == reason


def test_unedited_registry_http_response_is_admitted(tmp_path, monkeypatch):
    """The real gate, registrar and Registry service; the member file is the GET response as returned."""
    environments = []
    build = registration.OwnerEnvironment.__init__

    def capture(env, *args):
        build(env, *args)
        environments.append(env)

    monkeypatch.setattr(registration.OwnerEnvironment, "__init__", capture)
    evaluation = registration._governed_passing_evaluation_for_artifact

    def aligned(*args, **kwargs):
        # The shared helper renames the recorded run but keeps the recorded native ref.
        renamed = evaluation(*args, **kwargs)
        return renamed | {"artifact_ref": "vectorbt://backtest-runs/" + renamed["backtest_run_id"]}

    monkeypatch.setattr(registration, "_governed_passing_evaluation_for_artifact", aligned)
    registration.test_passing_template_attempt_registers_bundle_approves_baseline_and_records_replication_entry(
        tmp_path, monkeypatch)
    env, = environments
    ensure_builtin_alpha_templates(registration.get_registry_service())
    template_resp = env.registry_client.get(
        "/api/registry/entries/" + alpha_template_registry_id("qlib_alpha158:KMID"),
        headers=env.registry_headers(registration.TENANT),
    )
    assert template_resp.status_code == 200, template_resp.text
    template = template_resp.json()
    demand, = env.research.research_demand_store.list(registration.TENANT)
    attempt, = demand["discovery"]["template_search"]["attempts"].values()
    response = env.registry_client.get("/api/registry/entries/" + attempt["registry_id"],
                                       headers=env.registry_headers(registration.TENANT))
    assert response.status_code == 200, response.text
    assert response.json()["entry"]["lineage"]["parent_registry_ids"] is None
    root = export(tmp_path / "snapshot", {"member.json": response.json(), "origin.json": template})
    report = probe.evaluate(root, registration.TENANT, "persona-alpha")
    assert statuses(report) == dict(factor_rule="passed", origin="passed", oos_admission="passed",
                                    pool_publication="missing", paper_runtime="missing"), report
    member = response.json()["entry"]
    files = publication_of(member, member["metadata"]["strategy_artifact"], template)

    def evaluate_copy(name, change):
        edited = deepcopy(files)
        change(edited)
        return probe.evaluate(export(tmp_path / name, edited), registration.TENANT, "persona-alpha")

    report = evaluate_copy("complete", lambda f: None)
    assert report["passed"], report
    for index, (segment, reason, change) in enumerate(CONTRADICTIONS):
        report = evaluate_copy(f"contradiction-{index}", change)
        assert not report["passed"], (index, report)
        found = report["member"] if segment == "member" else report["segments"][segment]
        assert found["reason"] == reason, (index, report)
    changed = response.json()
    changed["entry"]["lineage"]["parent_registry_ids"] = ["other"]
    report = probe.evaluate(export(tmp_path / "other", {"member.json": changed}),
                            registration.TENANT, "persona-alpha")
    assert report["member"]["reason"] == "mismatch_lineage"


@pytest.mark.parametrize("field,value", [
    ("target_stage", "live"), ("artifact_version", "9.0.0"), ("status", "failed"),
    ("approval_decision_id", "other"), ("sponsor_persona_id", "other"), (None, None),
])
def test_published_binding_needs_its_own_load_attestation(world, tmp_path, field, value):
    files, _ = publisher_files(world)
    metadata = next(b for b in files["bindings.json"]["data"] if b["status"] == "active")["metadata"]
    if field:
        metadata["authoritative_loader_attestation"][field] = value
    else:
        del metadata["authoritative_loader_attestation"]
    report = evaluate_world(tmp_path / "snapshot", files)
    assert not report["passed"]
    assert report["segments"]["paper_runtime"]["reason"] == "load_attestation_mismatch"
    assert statuses(report)["pool_publication"] == "passed"


def test_stage_outside_the_pool_member_contract_is_rejected(tmp_path):
    report = run(tmp_path, template_chain(stage="suspended"))
    assert not report["passed"]
    assert report["segments"]["pool_publication"]["reason"] == "unreadable:ValidationError"


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("comparison", [screen(), screen(
    control_oos_sharpe=None, comparison_metric="oos_total_return", oos_sharpe_improvement=None,
    oos_improvement=0.1, screened_oos_total_return=0.1, control_oos_total_return=0.0)])
def test_contributing_screen_and_matching_gate_summary_pass(tmp_path, build, comparison):
    files = build()
    comparison(files)
    proof_of(files)["metadata"].update(passed_all_required=True, optional_pass_rate=1.0)
    assert run(tmp_path, files)["passed"]


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("default,entry_only,passed", [(True, False, True), (False, True, True), (False, False, False)])
def test_screen_without_a_comparison_needs_the_gate_exemption(tmp_path, monkeypatch, build, default, entry_only, passed):
    monkeypatch.setattr(probe.ReplicationGate, "_is_unmodified_default_screen", staticmethod(lambda a: default))
    monkeypatch.setattr(probe.ReplicationGate, "_is_registered_entry_only", staticmethod(lambda a: entry_only))
    report = run(tmp_path, build())
    assert report["passed"] is passed
    assert passed or report["segments"]["oos_admission"]["reason"] == "screen_not_compared"


@pytest.mark.parametrize("build", [template_chain, card_chain])
@pytest.mark.parametrize("change,passed", [
    ({}, True), ({"environment": "prod"}, False), ({"allowed_target_stages": ["live"]}, False),
])
def test_loader_and_envelope_approval_scope_must_admit_dev_paper(tmp_path, build, change, passed):
    """Both records state the same scope, so only the scope itself can be refused."""
    files = build()
    scope = dict(environment="dev", allowed_target_stages=["paper"], max_capital_scale_pct=0) | change
    decision(envelope_entry, authorization_scope=scope)(files)
    attested(
        approval_authorization_scope=scope,
        approval_decision_sha256=probe.approval_decision_digest(envelope_entry(files)["approval_evidence"]),
    )(files)
    report = run(tmp_path, files)
    assert report["passed"] is passed
    assert passed or report["segments"]["paper_runtime"]["reason"] == "approval_scope_not_dev_paper"


def test_scoped_envelope_decision_needs_the_loader_scope(tmp_path):
    files = template_chain()
    decision(envelope_entry, authorization_scope=dict(
        environment="dev", allowed_target_stages=["paper"], max_capital_scale_pct=0))(files)
    assert run(tmp_path, files)["segments"]["paper_runtime"]["reason"] == "approval_scope_mismatch"


@pytest.mark.parametrize("build", [template_chain, card_chain])
def test_card_and_template_gate_candidate_must_be_the_judged_run(tmp_path, build):
    files = build()
    proof_of(files)["candidate_id"] = "erun-alpha-2"
    reason = run(tmp_path, files)["segments"]["oos_admission"]["reason"]
    assert reason in ("mismatch_backtest_run_id", "mismatch_candidate_id")


def test_formal_card_registration_keeps_its_run_identity(tmp_path, monkeypatch):
    """The real card path (stored text to registered candidate): GET unedited, then another run's id."""
    from services.research.tests import test_hypothesis_card_gate_candidate as card

    environments = []
    build = registration.OwnerEnvironment.__init__
    monkeypatch.setattr(registration.OwnerEnvironment, "__init__",
                        lambda env, *args: (build(env, *args), environments.append(env))[0])
    # The shared helper renames the recorded run but keeps the recorded native ref.
    evaluation = card._governed_passing_evaluation_for_artifact
    monkeypatch.setattr(card, "_governed_passing_evaluation_for_artifact", lambda *a, **k: (
        lambda ev: ev | {"artifact_ref": "vectorbt://backtest-runs/" + ev["backtest_run_id"]})(evaluation(*a, **k)))
    (tmp_path / "card").mkdir()
    registered = []
    register = card.register_card_pass
    monkeypatch.setattr(card, "register_card_pass", lambda **kw: registered.append(register(**kw)) or registered[-1])
    card.test_stored_text_to_registered_candidate_end_to_end(tmp_path / "card", monkeypatch)
    env, = environments
    entry = env.registry_client.get("/api/registry/entries/" + registered[0]["registry_id"],
                                    headers=env.registry_headers(card.TENANT)).json()
    member = entry["entry"]
    artifact = member["metadata"]["strategy_artifact"]
    assert artifact["lineage"]["source_strategy_spec_id"] == artifact["strategy_id"]
    cited, = (r for r in artifact["provenance_refs"] if r.startswith("source:"))
    origin = {"source_record": source_record(cited.split(":", 1)[1], card.TENANT)}
    files = publication_of(member, artifact, origin) | {"member.json": entry}

    def verdict(name, change):
        edited = deepcopy(files)
        change(edited)
        return probe.evaluate(export(tmp_path / name, edited), card.TENANT, "persona-alpha")

    assert verdict("formal", lambda f: None)["passed"]
    assert verdict("formal-missing-status", lambda f: f["origin.json"]["source_record"].pop("status"))[
        "segments"]["origin"]["reason"] == "source_record_schema_invalid"
    assert verdict("formal-null-ref", lambda f: f["origin.json"]["source_record"].update(content_ref=None))[
        "segments"]["origin"]["reason"] == "source_record_schema_invalid"
    assert verdict("formal-zero-sharpe", sharpe_counts({"out_of_sample": {"defined": 0, "excluded": {"no_trading_activity": 1}}}))[
        "segments"]["oos_admission"]["reason"] == "no_defined_sharpe_instrument"
    assert verdict("formal-rollback", binding(rollback_parent="other-binding", rollback_action_type="pause_then_replace"))[
        "segments"]["paper_runtime"]["reason"] == "rollback_binding"
    assert verdict("formal-future-effective", replaced(effective_at="2999-01-01T00:00:00Z"))[
        "segments"]["paper_runtime"]["reason"] == "invalid_time"
    other = lambda f: proof_of(f).update(candidate_id="erun-alpha-other")  # noqa: E731
    assert verdict("other", other)["segments"]["oos_admission"]["reason"] == "mismatch_backtest_run_id"


def _binding_by_status(files, status):
    return next(b for b in files["bindings.json"]["data"] if b["status"] == status)


def _iso_utc(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_real_publisher_rejects_active_and_retired_binding_metadata_drift(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    assert evaluate_world(tmp_path / "valid", files)["passed"]
    previous_id = files["history.json"]["data"]["published"]["1"]["previous"]["artifact_id"]
    envelope_id = files["envelope.json"]["entry"]["registry_id"]

    active_drift = deepcopy(files)
    _binding_by_status(active_drift, "active")["metadata"]["strategy_artifact_id"] = previous_id
    r_active = evaluate_world(tmp_path / "active-strategy-artifact", active_drift)
    assert not r_active["passed"]
    assert r_active["segments"]["paper_runtime"]["reason"] == "mismatch_strategy_artifact_id"

    for key, value, reason in (
        ("execution_context", "live", "mismatch_execution_context"),
        ("persona_capital_binding_id", "other", "mismatch_persona_capital_binding_id"),
        ("strategy_artifact_id", envelope_id, "mismatch_strategy_artifact_id"),
    ):
        parent_drift = deepcopy(files)
        _binding_by_status(parent_drift, "retired")["metadata"][key] = value
        report = evaluate_world(tmp_path / f"parent-{key}", parent_drift)
        assert not report["passed"]
        assert report["segments"]["paper_runtime"]["reason"] == reason

    compact_parent = deepcopy(files)
    _binding_by_status(compact_parent, "retired")["metadata"] = {}
    assert evaluate_world(tmp_path / "compact-parent", compact_parent)["passed"]


def test_real_publisher_enforces_pool_verify_effective_order_and_second_precision(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    assert evaluate_world(tmp_path / "valid", files)["passed"]

    early_effective = deepcopy(files)
    _binding_by_status(early_effective, "active")["effective_at"] = "2020-01-01T00:00:00Z"
    r_early = evaluate_world(tmp_path / "early-effective", early_effective)
    assert not r_early["passed"]
    assert r_early["segments"]["paper_runtime"]["reason"] == "effective_before_verification"

    future_verified = deepcopy(files)
    _binding_by_status(future_verified, "active")["metadata"]["authoritative_loader_attestation"][
        "verified_at"] = "2999-01-01T00:00:00Z"
    r_future = evaluate_world(tmp_path / "future-verified", future_verified)
    assert not r_future["passed"]
    assert r_future["segments"]["paper_runtime"]["reason"] == "invalid_time"

    before_pool = deepcopy(files)
    active = _binding_by_status(before_pool, "active")
    active["effective_at"] = "2020-01-01T00:00:00Z"
    active["metadata"]["authoritative_loader_attestation"]["verified_at"] = "2020-01-01T00:00:00Z"
    r_pool = evaluate_world(tmp_path / "before-pool", before_pool)
    assert not r_pool["passed"]
    assert r_pool["segments"]["paper_runtime"]["reason"] == "verified_before_pool_created"

    # RuntimeBinding uses second-precision utc_now() (microsecond=0), while deploy_authority and pool
    # preserve microseconds within the same second.
    second_precision = deepcopy(files)
    base = datetime.fromisoformat(second_precision["envelope.json"]["entry"]["approved_at"].replace("Z", "+00:00"))
    base = base.replace(microsecond=0) - timedelta(seconds=30)
    pool = second_precision["pool.json"]
    pool["created_at"] = (base + timedelta(microseconds=800000)).isoformat()
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    pub = second_precision["history.json"]["data"]["published"]["1"]
    pub["pool_digest"] = canonical_digest(pool)
    pub["published_at"] = (base + timedelta(microseconds=990000)).isoformat()
    env_entry = second_precision["envelope.json"]["entry"]
    env_entry["approved_at"] = _iso_utc(base)
    env_entry["approval_evidence"].update(decided_at=_iso_utc(base), recorded_at=_iso_utc(base),
                                           expires_at=_iso_utc(base + timedelta(hours=1)))
    env_entry["metadata"]["pool_digest"] = pub["pool_digest"]
    env_entry["metadata"]["strategy_artifact"]["parameters"]["pool_digest"] = pub["pool_digest"]
    rehash_envelope(second_precision)
    active_sp = _binding_by_status(second_precision, "active")
    active_sp["effective_at"] = _iso_utc(base)
    active_sp["metadata"]["authoritative_loader_attestation"]["verified_at"] = _iso_utc(
        base + timedelta(microseconds=950000))
    retired_sp = _binding_by_status(second_precision, "retired")
    retired_sp["effective_at"] = _iso_utc(base - timedelta(seconds=10))
    retired_sp["retired_at"] = _iso_utc(base)
    assert evaluate_world(tmp_path / "second-precision", second_precision)["passed"]

    verified_after_effective = deepcopy(second_precision)
    _binding_by_status(verified_after_effective, "active")["metadata"]["authoritative_loader_attestation"][
        "verified_at"] = _iso_utc(base + timedelta(seconds=1))
    r_after = evaluate_world(tmp_path / "verified-after-effective", verified_after_effective)
    assert not r_after["passed"]
    assert r_after["segments"]["paper_runtime"]["reason"] == "effective_before_verification"


def test_real_publisher_revalidates_envelope_approval_at_loader_verified_at(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    env_entry = files["envelope.json"]["entry"]
    approved_at = datetime.fromisoformat(env_entry["approved_at"].replace("Z", "+00:00")).replace(microsecond=0) - timedelta(
        seconds=60)
    load_t = approved_at + timedelta(seconds=10)

    pool = files["pool.json"]
    pool["created_at"] = _iso_utc(approved_at)
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    pub = files["history.json"]["data"]["published"]["1"]
    pub["pool_digest"] = canonical_digest(pool)
    pub["published_at"] = _iso_utc(load_t)
    env_entry["approved_at"] = _iso_utc(approved_at)
    env_entry["approval_evidence"].update(decided_at=_iso_utc(approved_at), recorded_at=_iso_utc(approved_at))
    env_entry["metadata"]["pool_digest"] = pub["pool_digest"]
    env_entry["metadata"]["strategy_artifact"]["parameters"]["pool_digest"] = pub["pool_digest"]
    rehash_envelope(files)
    active = _binding_by_status(files, "active")
    active["effective_at"] = _iso_utc(load_t)
    active["metadata"]["authoritative_loader_attestation"]["verified_at"] = _iso_utc(load_t)
    retired = _binding_by_status(files, "retired")
    retired["effective_at"] = _iso_utc(approved_at)
    retired["retired_at"] = _iso_utc(load_t)

    # Valid at approved_at and at load time T, even though already expired before wall-clock now.
    valid_at_load = deepcopy(files)
    valid_at_load["envelope.json"]["entry"]["approval_evidence"]["expires_at"] = _iso_utc(load_t + timedelta(seconds=5))
    rehash_envelope(valid_at_load)
    assert evaluate_world(tmp_path / "valid-at-load", valid_at_load)["passed"]

    # Valid at approved_at, expired 1s before load time T.
    expired_before_load = deepcopy(files)
    expired_before_load["envelope.json"]["entry"]["approval_evidence"]["expires_at"] = _iso_utc(
        load_t - timedelta(seconds=1))
    rehash_envelope(expired_before_load)
    r_expired = evaluate_world(tmp_path / "expired-before-load", expired_before_load)
    assert not r_expired["passed"]
    assert statuses(r_expired)["pool_publication"] == "passed"
    assert r_expired["segments"]["paper_runtime"]["reason"] == "approval_not_valid"

    # Sub-second expiry before loader verified_at is also rejected (require_valid uses exact now).
    subsecond_expired = deepcopy(files)
    _binding_by_status(subsecond_expired, "active")["metadata"]["authoritative_loader_attestation"][
        "verified_at"] = _iso_utc(load_t + timedelta(microseconds=500000))
    subsecond_expired["envelope.json"]["entry"]["approval_evidence"]["expires_at"] = _iso_utc(
        load_t + timedelta(microseconds=100000))
    rehash_envelope(subsecond_expired)
    r_sub = evaluate_world(tmp_path / "subsecond-expired", subsecond_expired)
    assert not r_sub["passed"]
    assert r_sub["segments"]["paper_runtime"]["reason"] == "approval_not_valid"

    verified_before_approval = deepcopy(valid_at_load)
    verified_before_approval["envelope.json"]["entry"]["approved_at"] = _iso_utc(load_t + timedelta(seconds=5))
    verified_before_approval["envelope.json"]["entry"]["approval_evidence"]["decided_at"] = _iso_utc(
        load_t + timedelta(seconds=5))
    rehash_envelope(verified_before_approval)
    r_before = evaluate_world(tmp_path / "verified-before-approval", verified_before_approval)
    assert not r_before["passed"]
    assert r_before["segments"]["paper_runtime"]["reason"] == "verified_before_approval"


def test_real_publisher_checks_loader_approval_digest_and_actor(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    _binding_by_status(files, "retired")["effective_at"] = "2026-01-01T00:00:00Z"
    assert evaluate_world(tmp_path / "baseline", files)["passed"]

    other_actor = deepcopy(files)
    _binding_by_status(other_actor, "active")["metadata"]["authoritative_loader_attestation"][
        "approval_actor_id"] = "other-actor"
    r_actor = evaluate_world(tmp_path / "other-actor", other_actor)
    assert not r_actor["passed"]
    assert r_actor["segments"]["paper_runtime"]["reason"] == "mismatch_approval_actor_id"

    other_digest = deepcopy(files)
    other_evidence = deepcopy(other_digest["envelope.json"]["entry"]["approval_evidence"])
    other_evidence["target_id"] = "other-envelope"
    other_evidence["target_version"] = "9.9.9"
    _binding_by_status(other_digest, "active")["metadata"]["authoritative_loader_attestation"][
        "approval_decision_sha256"] = probe.approval_decision_digest(other_evidence)
    r_digest = evaluate_world(tmp_path / "other-digest", other_digest)
    assert not r_digest["passed"]
    assert r_digest["segments"]["paper_runtime"]["reason"] == "mismatch_approval_decision_sha256"

    # Explicit null authorization_scope produces the same canonical digest as omitting it.
    explicit_null_scope = deepcopy(files)
    explicit_null_scope["envelope.json"]["entry"]["approval_evidence"]["authorization_scope"] = None
    assert evaluate_world(tmp_path / "null-scope", explicit_null_scope)["passed"]

    # Non-null authorization_scope must remain hash-covered (omitting it fails).
    scoped = deepcopy(files)
    scope = dict(environment="dev", allowed_target_stages=["paper"], max_capital_scale_pct=0)
    scoped["envelope.json"]["entry"]["approval_evidence"]["authorization_scope"] = scope
    scoped_att = _binding_by_status(scoped, "active")["metadata"]["authoritative_loader_attestation"]
    scoped_att["approval_authorization_scope"] = scope
    scoped_att["approval_decision_sha256"] = probe.approval_decision_digest(
        scoped["envelope.json"]["entry"]["approval_evidence"])
    assert evaluate_world(tmp_path / "scoped-covered", scoped)["passed"]

    unscoped_digest = deepcopy(scoped)
    unscoped_ev = deepcopy(unscoped_digest["envelope.json"]["entry"]["approval_evidence"])
    unscoped_ev.pop("authorization_scope", None)
    _binding_by_status(unscoped_digest, "active")["metadata"]["authoritative_loader_attestation"][
        "approval_decision_sha256"] = probe.approval_decision_digest(unscoped_ev)
    r_scoped = evaluate_world(tmp_path / "scoped-uncovered", unscoped_digest)
    assert not r_scoped["passed"]
    assert r_scoped["segments"]["paper_runtime"]["reason"] == "mismatch_approval_decision_sha256"


def test_real_publisher_checks_forward_plan_status_and_cutover_retirement_order(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    _binding_by_status(files, "retired")["effective_at"] = "2026-01-01T00:00:00Z"
    assert evaluate_world(tmp_path / "baseline", files)["passed"]

    executing = deepcopy(files)
    _binding_by_status(executing, "active")["metadata"]["authoritative_loader_attestation"][
        "plan_status"] = "executing"
    assert evaluate_world(tmp_path / "executing", executing)["passed"]

    executed = deepcopy(files)
    _binding_by_status(executed, "active")["metadata"]["authoritative_loader_attestation"][
        "plan_status"] = "executed"
    r_executed = evaluate_world(tmp_path / "executed", executed)
    assert not r_executed["passed"]
    assert r_executed["segments"]["paper_runtime"]["reason"] == "invalid_plan_status"

    # Parent retired before replacement effective_at (e.g. 2026-02-01 vs active effective_at).
    early_retired = deepcopy(files)
    _binding_by_status(early_retired, "retired")["retired_at"] = "2026-02-01T00:00:00Z"
    r_early = evaluate_world(tmp_path / "early-retired-2026-02-01", early_retired)
    assert not r_early["passed"]
    assert r_early["segments"]["paper_runtime"]["reason"] == "parent_retired_before_replacement"

    active_dt = datetime.fromisoformat(
        _binding_by_status(files, "active")["effective_at"].replace("Z", "+00:00")
    ).replace(microsecond=0)
    one_sec_early = deepcopy(files)
    _binding_by_status(one_sec_early, "retired")["retired_at"] = _iso_utc(active_dt - timedelta(seconds=1))
    r_one_sec = evaluate_world(tmp_path / "retired-one-sec-early", one_sec_early)
    assert not r_one_sec["passed"]
    assert r_one_sec["segments"]["paper_runtime"]["reason"] == "parent_retired_before_replacement"

    # Same-second retirement (including sub-second difference within the same second) passes.
    same_second = deepcopy(files)
    _binding_by_status(same_second, "active")["effective_at"] = _iso_utc(active_dt)
    _binding_by_status(same_second, "retired")["retired_at"] = _iso_utc(active_dt)
    assert evaluate_world(tmp_path / "same-second-retired", same_second)["passed"]

    # Later retirement and sub-second same-second retirement (shifted past now so +800ms is never in the future).
    base = active_dt - timedelta(seconds=15)
    shifted = deepcopy(files)
    pool = shifted["pool.json"]
    pool["created_at"] = _iso_utc(base)
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    pub = shifted["history.json"]["data"]["published"]["1"]
    pub["pool_digest"] = canonical_digest(pool)
    pub["published_at"] = _iso_utc(base + timedelta(seconds=10))
    env_entry = shifted["envelope.json"]["entry"]
    env_entry["approved_at"] = _iso_utc(base)
    env_entry["approval_evidence"].update(decided_at=_iso_utc(base), recorded_at=_iso_utc(base))
    env_entry["metadata"]["pool_digest"] = pub["pool_digest"]
    env_entry["metadata"]["strategy_artifact"]["parameters"]["pool_digest"] = pub["pool_digest"]
    rehash_envelope(shifted)
    active_shifted = _binding_by_status(shifted, "active")
    active_shifted["effective_at"] = _iso_utc(base + timedelta(seconds=5))
    active_shifted["metadata"]["authoritative_loader_attestation"]["verified_at"] = _iso_utc(
        base + timedelta(seconds=5))
    _binding_by_status(shifted, "retired")["retired_at"] = _iso_utc(base + timedelta(seconds=10))
    assert evaluate_world(tmp_path / "later-retired", shifted)["passed"]

    same_second_sub = deepcopy(shifted)
    sub_sec = base + timedelta(seconds=5)
    _binding_by_status(same_second_sub, "active")["effective_at"] = (
        sub_sec + timedelta(microseconds=800000)).isoformat()
    _binding_by_status(same_second_sub, "retired")["retired_at"] = (
        sub_sec + timedelta(microseconds=200000)).isoformat()
    assert evaluate_world(tmp_path / "same-second-sub", same_second_sub)["passed"]


def test_real_publisher_rejects_duplicate_active_or_parent_binding_ids_in_either_order(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    assert evaluate_world(tmp_path / "baseline", files)["passed"]

    extra_distinct = deepcopy(files)
    unrelated = deepcopy(_binding_by_status(extra_distinct, "retired"))
    unrelated["binding_id"] = "binding-unrelated"
    extra_distinct["bindings.json"]["data"].append(unrelated)
    assert evaluate_world(tmp_path / "extra-distinct", extra_distinct)["passed"]

    for name, prepend in (("active-dup-append", False), ("active-dup-prepend", True)):
        edited = deepcopy(files)
        active = _binding_by_status(edited, "active")
        dup = deepcopy(active)
        dup["status"] = "retired"
        dup["retired_at"] = _binding_by_status(edited, "retired")["retired_at"]
        rows = edited["bindings.json"]["data"]
        rows.insert(0, dup) if prepend else rows.append(dup)
        report = evaluate_world(tmp_path / name, edited)
        assert not report["passed"]
        assert report["segments"]["paper_runtime"]["reason"] == "duplicate_binding_id"

    for name, prepend in (("parent-dup-prepend", True), ("parent-dup-append", False)):
        edited = deepcopy(files)
        dup = deepcopy(_binding_by_status(edited, "retired"))
        dup["artifact_version"] = "9.9.9"
        rows = edited["bindings.json"]["data"]
        rows.insert(0, dup) if prepend else rows.append(dup)
        report = evaluate_world(tmp_path / name, edited)
        assert not report["passed"]
        assert report["segments"]["paper_runtime"]["reason"] == "duplicate_binding_id"


def test_real_publisher_checks_member_approved_before_pool_created(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    env_entry = files["envelope.json"]["entry"]
    base = datetime.fromisoformat(env_entry["approved_at"].replace("Z", "+00:00")).replace(
        microsecond=0) - timedelta(seconds=10)
    pool = files["pool.json"]
    pool["created_at"] = _iso_utc(base)
    pool["digest"] = canonical_digest({k: v for k, v in pool.items() if k != "digest"})
    pub = files["history.json"]["data"]["published"]["1"]
    pub["pool_digest"] = canonical_digest(pool)
    pub["published_at"] = _iso_utc(base)
    env_entry["approved_at"] = _iso_utc(base)
    env_entry["approval_evidence"].update(decided_at=_iso_utc(base), recorded_at=_iso_utc(base))
    env_entry["metadata"]["pool_digest"] = pub["pool_digest"]
    env_entry["metadata"]["strategy_artifact"]["parameters"]["pool_digest"] = pub["pool_digest"]
    rehash_envelope(files)
    active = _binding_by_status(files, "active")
    active["effective_at"] = _iso_utc(base)
    active["metadata"]["authoritative_loader_attestation"]["verified_at"] = _iso_utc(base)
    retired = _binding_by_status(files, "retired")
    retired["effective_at"] = _iso_utc(base - timedelta(seconds=10))
    retired["retired_at"] = _iso_utc(base)
    assert evaluate_world(tmp_path / "baseline", files)["passed"]

    for name, offset in (("two-seconds-late", 2), ("one-second-late", 1)):
        edited = deepcopy(files)
        member = edited["member.json"]["entry"]
        later = base + timedelta(seconds=offset)
        member.update(approval(member, at=_iso_utc(later), expires_at=_iso_utc(later + timedelta(hours=1))))
        report = evaluate_world(tmp_path / name, edited)
        assert not report["passed"]
        assert statuses(report)["oos_admission"] == "passed"
        assert report["segments"]["pool_publication"]["reason"] == "member_approved_after_pool_created"

    # Second-precision positive: pool created at T+200ms and member approved at T+800ms (same second).
    same_sec = deepcopy(files)
    same_sec["pool.json"]["created_at"] = (base + timedelta(microseconds=200000)).isoformat()
    same_sec["pool.json"]["digest"] = canonical_digest({k: v for k, v in same_sec["pool.json"].items() if k != "digest"})
    pub_sp = same_sec["history.json"]["data"]["published"]["1"]
    pub_sp["pool_digest"] = canonical_digest(same_sec["pool.json"])
    env_sp = same_sec["envelope.json"]["entry"]
    env_sp["metadata"]["pool_digest"] = pub_sp["pool_digest"]
    env_sp["metadata"]["strategy_artifact"]["parameters"]["pool_digest"] = pub_sp["pool_digest"]
    rehash_envelope(same_sec)
    same_sec_at = (base + timedelta(microseconds=800000)).isoformat()
    same_sec["member.json"]["entry"].update(
        approval(same_sec["member.json"]["entry"], at=same_sec_at, expires_at=_iso_utc(base + timedelta(hours=1))))
    assert evaluate_world(tmp_path / "same-second", same_sec)["passed"]

    # Member approval valid at approved_at (and pool entry) stays valid after its expiry passes.
    expired_later = deepcopy(files)
    member_exp = expired_later["member.json"]["entry"]
    member_exp.update(approval(member_exp, at=_iso_utc(base - timedelta(seconds=10)),
                               expires_at=_iso_utc(base - timedelta(seconds=5))))
    assert evaluate_world(tmp_path / "expired-after-approval", expired_later)["passed"]


@pytest.mark.parametrize("build", [template_chain, card_chain])
def test_synthetic_member_approved_after_pool_created_is_rejected(tmp_path, build):
    files = build()
    member = files["member.json"]["entry"]
    member.update(approval(member, at="2026-01-09T10:00:01Z", expires_at="2026-01-10T10:00:01Z"))
    report = run(tmp_path, files)
    assert not report["passed"]
    assert statuses(report)["oos_admission"] == "passed"
    assert report["segments"]["pool_publication"]["reason"] == "member_approved_after_pool_created"


def test_real_publisher_checks_envelope_producer_run_id_and_rollback_target(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    assert evaluate_world(tmp_path / "baseline", files)["passed"]

    bad_run_id = deepcopy(files)
    bad_run_id["envelope.json"]["entry"]["producer_run_id"] = (
        bad_run_id["envelope.json"]["entry"]["producer_run_id"].replace("-v1", "-v2"))
    r_run = evaluate_world(tmp_path / "bad-producer-run-id", bad_run_id)
    assert not r_run["passed"]
    assert r_run["segments"]["pool_publication"]["reason"] == "mismatch_producer_run_id"

    missing_run_id = deepcopy(files)
    missing_run_id["envelope.json"]["entry"].pop("producer_run_id")
    r_missing_run = evaluate_world(tmp_path / "missing-producer-run-id", missing_run_id)
    assert not r_missing_run["passed"]
    assert r_missing_run["segments"]["pool_publication"]["reason"] == "mismatch_producer_run_id"

    bad_rollback = deepcopy(files)
    bad_rollback["envelope.json"]["entry"]["rollback_target"] = "different-envelope"
    r_rb = evaluate_world(tmp_path / "bad-rollback-target", bad_rollback)
    assert not r_rb["passed"]
    assert r_rb["segments"]["pool_publication"]["reason"] == "mismatch_rollback_target"

    missing_rollback = deepcopy(files)
    missing_rollback["envelope.json"]["entry"].pop("rollback_target")
    r_missing_rb = evaluate_world(tmp_path / "missing-rollback-target", missing_rollback)
    assert not r_missing_rb["passed"]
    assert r_missing_rb["segments"]["pool_publication"]["reason"] == "mismatch_rollback_target"


def test_real_publisher_template_strategy_id_matches_target_tenant(world, tmp_path):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    member = files["member.json"]["entry"]
    expected = probe.template_strategy_id(publish_route.TENANT, "qlib_alpha158:KMID")
    assert expected == "template-83168c9bf18fe83e1c95"
    assert member["strategy_id"] == member["metadata"]["strategy_artifact"]["strategy_id"] == expected
    report = evaluate_world(tmp_path / "same-tenant", files)
    assert report["passed"], report


@pytest.mark.parametrize("foreign_tenant,expected_strategy_id", [
    ("unrelated-tenant", "template-4c8db01964325be4dfb5"),
    (TENANT, "template-1db62cdacc7eeb77131b"),
])
def test_real_publisher_rejects_cross_tenant_compiled_template_strategy_id(
    world, tmp_path, foreign_tenant, expected_strategy_id
):
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True, compiled_tenant=foreign_tenant)
    member = files["member.json"]["entry"]
    assert member["strategy_id"] == member["metadata"]["strategy_artifact"]["strategy_id"] == expected_strategy_id
    report = evaluate_world(tmp_path / "cross-tenant", files)
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_strategy_id"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(report)[seg] == "passed"


def test_template_origin_requires_tenant_and_template_derived_strategy_id_while_preserving_card(tmp_path):
    template = template_entry("qlib_alpha158:KMID")
    source = template["metadata"]["alpha_template"]
    family = f"template:{source['origin']['library']}:{source['family']}"

    def build_and_eval(name, artifact):
        files = chain(artifact, {"entry": template}, template_id="qlib_alpha158:KMID",
                      demand="demand", backtest="bt-1", family=family)
        entry = files["member.json"]["entry"]
        entry["replication_proof"].update(candidate_id=entry["registry_id"])
        entry["replication_proof"]["metadata"]["source_task_id"] = "demand"
        return probe.evaluate(export(tmp_path / name, files), TENANT, PERSONA)

    cross_tenant = build_and_eval("cross-tenant", compiled(template, "demand", "unrelated-tenant"))
    assert not cross_tenant["passed"]
    assert cross_tenant["segments"]["origin"] == {"status": "missing", "reason": "mismatch_strategy_id"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(cross_tenant)[seg] == "passed"

    wrong_tpl = compiled(template, "demand")
    wrong_tpl["strategy_id"] = probe.template_strategy_id(TENANT, "qlib_alpha158:KLEN")
    wrong_tpl_report = build_and_eval("wrong-template", wrong_tpl)
    assert not wrong_tpl_report["passed"]
    assert wrong_tpl_report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_strategy_id"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(wrong_tpl_report)[seg] == "passed"

    missing_demand_ref = compiled(template, "demand")
    missing_demand_ref["provenance_refs"] = [r for r in missing_demand_ref["provenance_refs"]
                                           if not r.startswith("research-demand:")]
    unbound = build_and_eval("missing-demand-ref", missing_demand_ref)
    assert not unbound["passed"]
    assert unbound["segments"]["origin"] == {"status": "missing", "reason": "unbound_discovery_demand"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(unbound)[seg] == "passed"

    card = card_chain()
    assert card["member.json"]["entry"]["strategy_id"] == "card-strategy"
    card_report = probe.evaluate(export(tmp_path / "card", card), TENANT, PERSONA)
    assert card_report["passed"], card_report


@pytest.mark.parametrize("case,reason", [
    ("positive", None),
    ("klen_spec", "mismatch_source_strategy_spec_id"),
    ("hardcoded_klen_spec", "mismatch_source_strategy_spec_id"),
    ("missing_spec", "mismatch_source_strategy_spec_id"),
    ("klen_artifact_id", "mismatch_source_strategy_spec_id"),
])
def test_real_publisher_checks_template_source_strategy_spec_id(world, tmp_path, monkeypatch, case, reason):
    klen_id = compiled(template_entry("qlib_alpha158:KLEN"), "demand", publish_route.TENANT)["artifact_id"]
    real_compiled = compiled

    def tampered_compiled(template, demand="demand", tenant=TENANT):
        artifact = real_compiled(template, demand, tenant)
        if case == "klen_spec":
            artifact["lineage"]["source_strategy_spec_id"] = klen_id
        elif case == "hardcoded_klen_spec":
            artifact["lineage"]["source_strategy_spec_id"] = "template-demand-0716e29e1715699221df3750"
        elif case == "missing_spec":
            artifact["lineage"].pop("source_strategy_spec_id")
        elif case == "klen_artifact_id":
            artifact["artifact_id"] = klen_id
        return artifact

    monkeypatch.setitem(globals(), "compiled", tampered_compiled)
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    report = evaluate_world(tmp_path / case, files)
    if reason is None:
        assert report["passed"], report
        member = files["member.json"]["entry"]
        assert member["lineage"]["source_strategy_spec_id"] == member["registry_id"]
        return
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": reason}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(report)[seg] == "passed"


@pytest.mark.parametrize("tamper", [
    "positive",
    "reversed_direction",
    "lt_entry_only",
    "lt_exit_only",
    "nonzero_zero_threshold",
    "non_null_short_when",
    "non_null_max_holding_bars",
    "altered_strength",
])
def test_real_publisher_checks_template_trading_boundary(world, tmp_path, monkeypatch, tamper):
    real_compiled = compiled

    def tampered_compiled(template, demand="demand", tenant=TENANT):
        artifact = real_compiled(template, demand, tenant)
        logic = artifact["strategy_logic"]
        if tamper == "reversed_direction":
            logic["entry"]["long_when"]["op"] = "lt"
            logic["exit"]["flat_when"]["args"][0]["op"] = "lt"
        elif tamper == "lt_entry_only":
            logic["entry"]["long_when"]["op"] = "lt"
        elif tamper == "lt_exit_only":
            logic["exit"]["flat_when"]["args"][0]["op"] = "lt"
        elif tamper == "nonzero_zero_threshold":
            artifact["parameters"]["demand_zero"] = 0.5
            for ctrl in artifact["mutation_surface"]["controls"]:
                if ctrl["parameter_key"] == "demand_zero":
                    ctrl["current_value"] = 0.5
                    ctrl["allowed_range"] = {"min": 0.5, "max": 0.5}
        elif tamper == "non_null_short_when":
            logic["entry"]["short_when"] = {"op": "lt", "args": [{"ref": "signal"}, {"const_param": "demand_zero"}]}
        elif tamper == "non_null_max_holding_bars":
            artifact["parameters"]["max_hold"] = 5
            artifact["mutation_surface"]["controls"].append({
                "parameter_key": "max_hold",
                "value_type": "integer",
                "current_value": 5,
                "allowed_range": {"min": 5, "max": 5},
                "step": 1,
            })
            logic["exit"]["max_holding_bars"] = {"const_param": "max_hold"}
        elif tamper == "altered_strength":
            logic["strength"] = {"op": "clip01", "args": [{"ref": "signal"}]}
        return artifact

    monkeypatch.setitem(globals(), "compiled", tampered_compiled)
    files, _ = publisher_files(world, stage="trial", risk_weight=0.5, policy=True)
    report = evaluate_world(tmp_path / tamper, files)
    if tamper == "positive":
        assert report["passed"], report
        return
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": "rule_differs_from_template"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(report)[seg] == "passed"


def test_template_resolved_rejects_bool_zero_threshold():
    with pytest.raises(probe.Pending, match="invalid_metric"):
        probe.resolved({"const_param": "demand_zero"}, {"demand_zero": False})


def test_card_origin_checks_source_strategy_spec_id_and_preserves_custom_rules(tmp_path):
    base_rule = template_chain()["member.json"]["entry"]["metadata"]["strategy_artifact"]

    def eval_card(name, *, source_strategy_spec_id=..., custom_rule=False):
        rule = deepcopy(base_rule)
        if custom_rule:
            rule["strategy_logic"]["entry"]["long_when"]["op"] = "lt"
            rule["strategy_logic"]["exit"]["flat_when"]["args"][0]["op"] = "lt"
            rule["strategy_logic"]["exit"]["max_holding_bars"] = {"const_param": "max_hold"}
            rule["parameters"]["max_hold"] = 5
            rule["mutation_surface"]["controls"].append({
                "parameter_key": "max_hold",
                "value_type": "integer",
                "current_value": 5,
                "allowed_range": {"min": 5, "max": 5},
                "step": 1,
            })
            rule["parameters"]["demand_zero"] = 0.25
            for ctrl in rule["mutation_surface"]["controls"]:
                if ctrl["parameter_key"] == "demand_zero":
                    ctrl["current_value"] = 0.25
                    ctrl["allowed_range"] = {"min": 0.25, "max": 0.25}
        artifact = build_card_strategy_artifact(
            dict(rule, rule_fingerprint="rule-1"), strategy_id="card-strategy",
            dataset_binding=DATASET, source_ids=["src-1"])
        if source_strategy_spec_id is None:
            artifact["lineage"].pop("source_strategy_spec_id")
        elif source_strategy_spec_id is not ...:
            artifact["lineage"]["source_strategy_spec_id"] = source_strategy_spec_id
        files = chain(artifact, {"source_record": source_record()}, template_id=artifact["artifact_id"],
                      family=artifact["strategy_id"], backtest="bt-erun-alpha-1")
        files["member.json"]["entry"]["replication_proof"]["candidate_id"] = "erun-alpha-1"
        return probe.evaluate(export(tmp_path / name, files), TENANT, PERSONA)

    assert eval_card("custom-positive", custom_rule=True)["passed"]
    for name, bad_spec in (("other-spec", "other-strategy"), ("missing-spec", None)):
        rejected = eval_card(name, source_strategy_spec_id=bad_spec)
        assert not rejected["passed"]
        assert rejected["segments"]["origin"] == {"status": "missing", "reason": "mismatch_source_strategy_spec_id"}
        for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
            assert statuses(rejected)[seg] == "passed"


@pytest.mark.parametrize("mode,expected_reason", [
    ("positive", None),
    ("wrong_spec", "mismatch_source_strategy_spec_id"),
    ("reversed_rules", "rule_differs_from_template"),
])
def test_unedited_registry_registration_rejects_tampered_spec_and_reversed_rules(
    tmp_path, monkeypatch, mode, expected_reason
):
    """Real local registration + unedited Registry GET + publication_of rejects wrong spec and reversed rules."""
    from services.research import template_demand_search as search_module

    env = registration.OwnerEnvironment(tmp_path, monkeypatch)
    dataset = registration._recorded_dataset()
    ensure_builtin_alpha_templates(registration.get_registry_service())
    template_resp = env.registry_client.get(
        "/api/registry/entries/" + alpha_template_registry_id("qlib_alpha158:KMID"),
        headers=env.registry_headers(registration.TENANT),
    )
    assert template_resp.status_code == 200, template_resp.text
    template_view = template_resp.json()
    tpl_views = [template_view]
    template = template_view["entry"]["metadata"]["alpha_template"]
    demand = env.research.research_demand_store.open(registration.TENANT, {
        "persona_id": "persona-alpha", "mandate": "TW equity", "missing_datasets": [],
        "tried_families": [], "short_measure": "effective_bets", "pool_version": 0,
    })
    klen_view = registration._template_entries("qlib_alpha158:KLEN")[0]
    klen_id = search_module.compile_template(
        klen_view["entry"]["metadata"]["alpha_template"], universe=["2330"], demand=demand,
        source_ref="registry:" + klen_view["entry"]["registry_id"], dataset=dataset,
    )["artifact_id"]

    real_compile = search_module.compile_template

    def patched_compile(*args, **kwargs):
        artifact = real_compile(*args, **kwargs)
        if mode == "wrong_spec":
            artifact["lineage"]["source_strategy_spec_id"] = klen_id
        elif mode == "reversed_rules":
            artifact["strategy_logic"]["entry"]["long_when"]["op"] = "lt"
            artifact["strategy_logic"]["exit"]["flat_when"]["args"][0]["op"] = "lt"
        return artifact

    monkeypatch.setattr(search_module, "compile_template", patched_compile)
    compiled_artifact = search_module.compile_template(
        template, universe=["2330"], demand=demand,
        source_ref="registry:" + template_view["entry"]["registry_id"], dataset=dataset,
    )
    passing_eval = registration._governed_passing_evaluation_for_artifact(compiled_artifact, dataset)
    passing_eval["artifact_ref"] = "vectorbt://backtest-runs/" + passing_eval["backtest_run_id"]

    bt_store = registration.SharedBacktestRunStore(env.data_dir / "backtest_runs.json")
    raw_gate = registration.SharedReplicationGate(
        trial_counter_path=tmp_path / "trials.json", backtest_run_store=bt_store)

    class _PreRecordedGate:
        def __init__(self, inner):
            self._inner = inner
            self.backtest_run_store = inner.backtest_run_store

        def get_family_trial_count(self, family):
            return self._inner.get_family_trial_count(family)

        def get_family_total_trial_count(self, family):
            return self._inner.get_family_total_trial_count(family)

        def record_family_trial(self, family):
            return self._inner.record_family_trial(family)

        def evaluate_candidate(self, request):
            self.backtest_run_store.record(passing_eval)
            request.backtest_evaluation = deepcopy(passing_eval)
            return self._inner.evaluate_candidate(request)

    registrar = registration.TemplateCandidateRegistrar(
        data_dir=env.data_dir, owner_call=env.owner_call,
        admission_store=env.research.alpha_replication_admission_store,
        queue_store=env.research.alpha_replication_queue, backtest_run_store=bt_store)
    search = registration.TemplateDemandSearch(
        store=env.research.research_demand_store, gate=_PreRecordedGate(raw_gate),
        context_loader=lambda _d: {"dataset": dataset, "universe": ["2330"], "templates": tpl_views},
        lock_path=env.data_dir / "template_search.lock", registrar=registrar, run_budget=1)
    updated = search.run(demand)
    receipt = updated["discovery"]["template_search"]["attempts"][compiled_artifact["artifact_id"]]
    assert receipt["status"] == "admitted"
    reg = receipt["registration"]
    assert reg["status"] == "approved"
    if mode == "wrong_spec":
        assert reg["source_strategy_spec_id"] != compiled_artifact["artifact_id"]
    else:
        assert reg["source_strategy_spec_id"] == compiled_artifact["artifact_id"]

    response = env.registry_client.get(
        "/api/registry/entries/" + receipt["registry_id"],
        headers=env.registry_headers(registration.TENANT),
    )
    assert response.status_code == 200, response.text
    member = response.json()["entry"]
    files = publication_of(member, member["metadata"]["strategy_artifact"], template_view) | {
        "member.json": response.json(),
    }
    report = probe.evaluate(export(tmp_path / "snapshot", files), registration.TENANT, "persona-alpha")
    if expected_reason is None:
        assert report["passed"], report
        return
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": expected_reason}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(report)[seg] == "passed"


def test_formal_card_registration_rejects_borrowed_artifact_id(tmp_path, monkeypatch):
    """Real card distillation -> gate -> registration -> unedited GET rejects a borrowed card-rule artifact_id."""
    from services.research.strategy_spec import conversion
    from services.research.tests import test_hypothesis_card_gate_candidate as card

    environments = []
    build = registration.OwnerEnvironment.__init__
    monkeypatch.setattr(registration.OwnerEnvironment, "__init__",
                        lambda env, *args: (build(env, *args), environments.append(env))[0])
    evaluation = card._governed_passing_evaluation_for_artifact
    monkeypatch.setattr(card, "_governed_passing_evaluation_for_artifact", lambda *a, **k: (
        lambda ev: ev | {"artifact_ref": "vectorbt://backtest-runs/" + ev["backtest_run_id"]})(evaluation(*a, **k)))
    real_build_card = conversion.build_card_strategy_artifact
    observed = {}

    def borrowed_id_build(*args, **kwargs):
        real_artifact = real_build_card(*args, **kwargs)
        borrowed_artifact = real_build_card(*args, **dict(kwargs, strategy_id="other-strategy"))
        observed["real_id"] = real_artifact["artifact_id"]
        observed["borrowed_id"] = borrowed_artifact["artifact_id"]
        return dict(real_artifact, artifact_id=borrowed_artifact["artifact_id"])

    monkeypatch.setattr(conversion, "build_card_strategy_artifact", borrowed_id_build)
    (tmp_path / "card").mkdir()
    registered = []
    register = card.register_card_pass
    monkeypatch.setattr(card, "register_card_pass", lambda **kw: registered.append(register(**kw)) or registered[-1])
    card.test_stored_text_to_registered_candidate_end_to_end(tmp_path / "card", monkeypatch)
    assert observed == {
        "real_id": "card-rule-988c4cd90fb29b19090352c5",
        "borrowed_id": "card-rule-4b019a2c1d42e614b9e83718",
    }
    env, = environments
    entry = env.registry_client.get("/api/registry/entries/" + registered[0]["registry_id"],
                                    headers=env.registry_headers(card.TENANT)).json()
    member = entry["entry"]
    artifact = member["metadata"]["strategy_artifact"]
    assert artifact["artifact_id"] == "card-rule-4b019a2c1d42e614b9e83718"
    cited, = (r for r in artifact["provenance_refs"] if r.startswith("source:"))
    origin = {"source_record": source_record(cited.split(":", 1)[1], card.TENANT)}
    files = publication_of(member, artifact, origin) | {"member.json": entry}
    report = probe.evaluate(export(tmp_path / "borrowed-card", files), card.TENANT, "persona-alpha")
    assert not report["passed"]
    assert report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_artifact_id"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(report)[seg] == "passed"


def test_card_origin_verifies_compiler_derived_card_rule_id(tmp_path):
    """Card origin verifies card-rule ID from (strategy_id, logic, parameters, data_source) and preserves custom cards."""
    kmid_rule = template_chain("qlib_alpha158:KMID")["member.json"]["entry"]["metadata"]["strategy_artifact"]
    klen_rule = template_chain("qlib_alpha158:KLEN")["member.json"]["entry"]["metadata"]["strategy_artifact"]
    kmid_card = build_card_strategy_artifact(
        dict(kmid_rule, rule_fingerprint="rule-kmid"), strategy_id="card-strategy",
        dataset_binding=DATASET, source_ids=["src-1"])
    klen_card = build_card_strategy_artifact(
        dict(klen_rule, rule_fingerprint="rule-klen"), strategy_id="card-strategy",
        dataset_binding=DATASET, source_ids=["src-1"])
    borrowed_card = build_card_strategy_artifact(
        dict(kmid_rule, rule_fingerprint="rule-kmid"), strategy_id="other-strategy",
        dataset_binding=DATASET, source_ids=["src-1"])

    def eval_artifact(name, artifact):
        files = chain(artifact, {"source_record": source_record()}, template_id=artifact["artifact_id"],
                      family=artifact["strategy_id"], backtest="bt-erun-alpha-1")
        files["member.json"]["entry"]["replication_proof"]["candidate_id"] = "erun-alpha-1"
        return probe.evaluate(export(tmp_path / name, files), TENANT, PERSONA)

    no_data_source = deepcopy(kmid_card)
    no_data_source["parameters"].pop("data_source")
    no_data_source["mutation_surface"]["immutable_parameters"] = [
        k for k in no_data_source["mutation_surface"]["immutable_parameters"] if k != "data_source"
    ]

    # KLEN card registered under KMID's card-rule ID fails origin while passing every other segment.
    klen_under_kmid = deepcopy(klen_card)
    klen_under_kmid["artifact_id"] = kmid_card["artifact_id"]
    for name, bad_artifact, expected_reason in (
        ("klen-under-kmid-id", klen_under_kmid, "mismatch_artifact_id"),
        ("borrowed-strategy-id", dict(kmid_card, artifact_id=borrowed_card["artifact_id"]), "mismatch_artifact_id"),
        ("tampered-data-source", dict(kmid_card, parameters=dict(kmid_card["parameters"], data_source="other-ds")),
         "mismatch_artifact_id"),
        ("tampered-order-qty", dict(kmid_card, parameters=dict(kmid_card["parameters"], order_quantity=20)),
         "mismatch_artifact_id"),
        ("missing-data-source", no_data_source, "missing_identifier"),
    ):
        report = eval_artifact(name, bad_artifact)
        assert not report["passed"]
        assert report["segments"]["origin"] == {"status": "missing", "reason": expected_reason}
        for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
            assert statuses(report)[seg] == "passed"

    tampered_logic = deepcopy(kmid_card)
    tampered_logic["strategy_logic"]["entry"]["long_when"]["op"] = "lt"
    logic_report = eval_artifact("tampered-logic", tampered_logic)
    assert not logic_report["passed"]
    assert logic_report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_artifact_id"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(logic_report)[seg] == "passed"

    custom_rule = deepcopy(kmid_rule)
    custom_rule["strategy_logic"]["entry"]["long_when"]["op"] = "lt"
    custom_rule["strategy_logic"]["exit"]["flat_when"]["args"][0]["op"] = "lt"
    custom_rule["strategy_logic"]["exit"]["max_holding_bars"] = {"const_param": "max_hold"}
    custom_rule["parameters"]["max_hold"] = 5
    custom_rule["mutation_surface"]["controls"].append({
        "parameter_key": "max_hold",
        "value_type": "integer",
        "current_value": 5,
        "allowed_range": {"min": 5, "max": 5},
        "step": 1,
    })
    custom_rule["parameters"]["demand_zero"] = 0.25
    for ctrl in custom_rule["mutation_surface"]["controls"]:
        if ctrl["parameter_key"] == "demand_zero":
            ctrl["current_value"] = 0.25
            ctrl["allowed_range"] = {"min": 0.25, "max": 0.25}
    custom_card = build_card_strategy_artifact(
        dict(custom_rule, rule_fingerprint="rule-custom"), strategy_id="card-strategy",
        dataset_binding=DATASET, source_ids=["src-1"])
    assert eval_artifact("custom-positive", custom_card)["passed"]


def test_alpha_template_origin_checks_outer_entry_fields_and_allows_evaluated_template(tmp_path, monkeypatch):
    """Alpha-template origin checks outer strategy_id, lineage, storage_ref and summary; evaluated templates pass."""
    from fastapi.testclient import TestClient
    from services.registry.service import RegistryService, app as registry_app
    from services.registry.storage import get_store, reset_store

    def eval_case(name, files):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
        return run(tmp_path / name, files)

    baseline = template_chain("qlib_alpha158:KMID")
    assert eval_case("baseline", baseline)["passed"]

    # Evaluated built-in template fetched through real Registry HTTP GET passes with extra summary metrics.
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    reset_store()
    try:
        svc = RegistryService(get_store())
        ensure_builtin_alpha_templates(svc)
        record_alpha_template_evaluation(
            svc, "qlib_alpha158:KMID",
            evaluation_ref="eval-run-1",
            evaluation_summary={"pooled_ic": 0.05, "hit_rate": 0.55},
            duplicate_of=None,
            status="evaluated",
        )
        with TestClient(registry_app, headers={"Authorization": "Bearer test-operator:operator"}) as client:
            resp = client.get("/api/registry/entries/" + alpha_template_registry_id("qlib_alpha158:KMID"))
            assert resp.status_code == 200, resp.text
            evaluated_origin = resp.json()
    finally:
        reset_store()
    evaluated_files = deepcopy(baseline) | {"origin.json": evaluated_origin}
    assert eval_case("evaluated-positive", evaluated_files)["passed"]

    klen_entry = template_entry("qlib_alpha158:KLEN")

    def eval_origin_edit(name, change):
        edited = deepcopy(baseline)
        change(edited["origin.json"]["entry"])
        return eval_case(name, edited)

    cases = [
        ("klen-strategy-id", lambda e: e.update(strategy_id=klen_entry["strategy_id"]), "mismatch_strategy_id"),
        ("klen-lineage", lambda e: e.update(lineage=deepcopy(klen_entry["lineage"])), "mismatch_lineage"),
        ("extra-lineage-parent", lambda e: e["lineage"].update(parent_registry_ids=["other"]), "mismatch_lineage"),
        ("klen-summary", lambda e: e.update(evaluation_summary=deepcopy(klen_entry["evaluation_summary"])),
         "mismatch_template_id"),
        ("summary-family", lambda e: e["evaluation_summary"].update(family="other"), "mismatch_family"),
        ("summary-scope", lambda e: e["evaluation_summary"].update(scope="cross_sectional"), "mismatch_scope"),
        ("summary-status", lambda e: e["evaluation_summary"].update(status="retired"), "mismatch_status"),
        ("summary-origin", lambda e: e["evaluation_summary"].update(origin={"library": "qlib_alpha158", "ref": "KLEN"}),
         "mismatch_origin"),
        ("summary-licence", lambda e: e["evaluation_summary"].update(licence="proprietary"), "mismatch_licence"),
        ("summary-evaluation-ref", lambda e: e["evaluation_summary"].update(evaluation_ref="eval-other"),
         "mismatch_evaluation_ref"),
        ("spurious-duplicate-of", lambda e: e["evaluation_summary"].update(duplicate_of="qlib_alpha158:KLEN"),
         "mismatch_duplicate_of"),
        ("storage-ref", lambda e: e.update(storage_ref={"backend": "inline", "path": "$.entry.metadata.other"}),
         "mismatch_storage_ref"),
        ("missing-strategy-id", lambda e: e.pop("strategy_id"), "mismatch_strategy_id"),
        ("missing-lineage", lambda e: e.pop("lineage"), "unreadable:KeyError"),
        ("missing-storage-ref", lambda e: e.pop("storage_ref"), "mismatch_storage_ref"),
        ("missing-summary", lambda e: e.pop("evaluation_summary"), "unreadable:KeyError"),
    ]
    for name, change, reason in cases:
        report = eval_origin_edit(name, change)
        assert not report["passed"], (name, report)
        assert report["segments"]["origin"] == {"status": "missing", "reason": reason}, (name, report)
        for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
            assert statuses(report)[seg] == "passed", (name, seg, report)

    # When duplicate_of is present on the template itself, evaluation_summary.duplicate_of must match it.
    dup_files = deepcopy(evaluated_files)
    dup_tpl = dup_files["origin.json"]["entry"]["metadata"]["alpha_template"]
    dup_tpl["duplicate_of"] = "qlib_alpha158:KLEN"
    dup_files["origin.json"]["entry"]["evaluation_summary"]["duplicate_of"] = "qlib_alpha158:KLEN"
    assert eval_case("dup-match-positive", dup_files)["passed"]

    dup_mismatch = deepcopy(dup_files)
    dup_mismatch["origin.json"]["entry"]["evaluation_summary"]["duplicate_of"] = "qlib_alpha158:OTHER"
    dup_report = eval_case("dup-mismatch", dup_mismatch)
    assert not dup_report["passed"]
    assert dup_report["segments"]["origin"] == {"status": "missing", "reason": "mismatch_duplicate_of"}
    for seg in ("factor_rule", "oos_admission", "pool_publication", "paper_runtime"):
        assert statuses(dup_report)[seg] == "passed"
