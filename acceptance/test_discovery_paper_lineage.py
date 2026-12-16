"""Isolated owner-shaped readbacks built by the production compilers. Not a hosted observation."""
import json
from copy import deepcopy

import pytest

from acceptance import discovery_paper_lineage as probe
from acceptance.test_discovery_evolution import PERSONA, TENANT, export, pool_and_publication, registry
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
from services.control_plane.bff.persona_provisioning_coordinator import deterministic_provisioning_ids
from services.registry.alpha_template import build_alpha_template_registry_payload, load_library_templates
from services.registry.portfolio_envelope import build_portfolio_envelope
from services.registry.strategy_artifact import strategy_artifact_checksum
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research.template_demand_search import compile_template

DATASET = dict(dataset_id="governed-tw-bars", source_dataset_refs=["governed-tw-bars:v1"], symbols=["2330.TW"])
PERSONA_POOL = deterministic_provisioning_ids(ProvisioningRecord(
    tenant_id=TENANT, idempotency_key="pool-publish", request_hash="", normalized_name="",
    persona_id=PERSONA, request_payload={})).capital_pool_id


def template_entry(template_id):
    template = next(t for t in load_library_templates() if t["template_id"] == template_id)
    registry_id, payload = build_alpha_template_registry_payload(template)
    return dict(registry_id=registry_id, owner_tenant="__builtin__", metadata=deepcopy(payload.metadata))


def compiled(template, demand="demand"):
    return compile_template(template["metadata"]["alpha_template"], universe=["2330.TW"],
                            demand=dict(tenant_id=TENANT, demand_id=demand),
                            source_ref="registry:" + template["registry_id"], dataset=DATASET)


def chain(artifact, origin, *, template_id, demand="demand", backtest="bt-1"):
    """The six readbacks of one strategy, admitted, published and bound to the persona paper pool."""
    entry = registry(artifact, backtest, demand_ref=demand, template_id=template_id)
    entry["metadata"].update(execution_context="paper", demand_ref=demand, template_id=template_id)
    ref = entry["registry_id"]
    member = dict(artifact_ref=ref, checksum=entry["checksum"], joined_at="2026-01-01T00:00:00Z",
                  stage="active", baseline_ref="baseline", demand_ref=demand, risk_weight=1.0)
    pool, published = pool_and_publication(member, 1)
    published["members"][0]["version"] = entry["version"]
    envelope = build_portfolio_envelope(
        artifact_id="env-1", strategy_id="persona-strategy", version="1.1.0", parent_envelope_id="env-0",
        pool_snapshot=dict(pool_version=1, pool_digest=published["pool_digest"]),
        members=[dict(member_id=ref, artifact=deepcopy(artifact), risk_weight=1.0, virtual_only=False)])
    binding = dict(runtime_id="rt-1", status="active", artifact_id="env-1", artifact_version="1.1.0",
                   capital_pool_id=PERSONA_POOL, deployment_mode="paper", metadata={"tenant_id": TENANT})
    return deepcopy({
        "member.json": {"entry": entry},
        "origin.json": origin,
        "pool.json": pool,
        "history.json": {"data": dict(tenant_id=TENANT, persona_id=PERSONA, published={"1": published})},
        "envelope.json": {"entry": dict(registry_id="env-1", owner_tenant=TENANT, artifact_state="approved",
                                        checksum=strategy_artifact_checksum(envelope),
                                        metadata=dict(strategy_artifact=envelope))},
        "bindings.json": {"data": [binding],
                          "meta": {"surfaces": {"runtime_binding_list": {"status": "ok"}}}},
    })


def template_chain(template_id="qlib_alpha158:KMID", demand="demand", backtest="bt-1"):
    template = template_entry(template_id)
    return chain(compiled(template, demand), {"entry": template}, template_id=template_id,
                 demand=demand, backtest=backtest)


def card_chain():
    rule = template_chain()["member.json"]["entry"]["metadata"]["strategy_artifact"]
    artifact = build_card_strategy_artifact(
        dict(rule, rule_fingerprint="rule-1"), strategy_id="card-strategy", dataset_binding=DATASET,
        source_ids=["src-1"])
    return chain(artifact, {"source_record": {"source_id": "src-1"}}, template_id=artifact["artifact_id"])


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
    files["origin.json"] = {"source_record": {"source_id": "src-other"}}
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
