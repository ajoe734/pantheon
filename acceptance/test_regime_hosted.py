"""Offline contract examples. No fits or hosted evidence.

Model receipts come from the real RegistryService rules over an in-memory store, approved
against a test-only decision reader. No Governance decision is created anywhere.
"""
import copy
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from acceptance import regime_hosted as probe
from services.governance.approval_authority import ApprovalEvidence
from services.persona import persona_cycle_controller as controller
from services.registry import split_api
from services.registry.models import ArtifactState, ArtifactType, RegistryEntryCreate
from services.registry.regime.evaluator import derive_record, model_set_version
from services.registry.regime.profiles import RegimeProfile
from services.registry.storage import RegistryStore

DAY, TENANT, NOW = "2026-12-02", "tenant-a", "2026-12-02T09:00:00Z"
SID, PID, JOB = "family-a", "persona-a", "job-a"
INPUT = "feature://tw_index_daily/close"


APPROVED_AT, EXPIRES_AT = "2026-12-01T10:00:00Z", "2099-01-01T00:00:00Z"


class DecisionReader:
    """Stands in for the Governance exact-ID read."""

    def __init__(self, evidence):
        self.evidence = evidence

    def get(self, decision_id):
        assert decision_id == self.evidence["decision_id"]
        return ApprovalEvidence.model_validate(self.evidence)


def decision_for(entry):
    return {
        "decision_id": "decision-a", "tenant_id": TENANT, "target_type": "registry_entry",
        "target_id": entry.registry_id, "target_version": entry.version, "candidate_digest": entry.checksum,
        "decision_state": "decided", "decision": "approved", "actor_id": "reviewer-a",
        "actor_role": "governance_reviewer", "risk_level": "medium", "decided_at": "2026-12-01T09:00:00Z",
        "recorded_at": "2026-12-01T09:00:00Z", "expires_at": EXPIRES_AT, "conditions": [],
        "controller_record_ref": "governance://decision-a", "authority_status": "authoritative",
        "version": 1, "event_id": "event-a",
    }


def register_and_approve(receipt, *, approve=True):
    """draft -> candidate -> approved through RegistryService; returns entry.to_dict()."""
    actor = {"id": "unit", "tenant": TENANT}
    registry = split_api.RegistryService(RegistryStore())
    rid = "registry-a"
    registry.register(RegistryEntryCreate(
        artifact_type=ArtifactType.MODEL_ARTIFACT, artifact_state=ArtifactState.DRAFT,
        storage_ref={"backend": "inline", "path": "inline:regime"},
        **{k: receipt[k] for k in ("strategy_id", "version", "lineage", "checksum", "evaluation_summary", "metadata")},
    ), rid, actor=actor)
    registry.advance_artifact_state(rid, ArtifactState.CANDIDATE, actor=actor, command_key="candidate")
    if approve:
        base = registry.get(rid).entry
        registry.approval_reader = DecisionReader(decision_for(base))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(split_api, "utc_now_iso", lambda: APPROVED_AT)
            registry.advance_artifact_state(
                rid, ArtifactState.APPROVED, approval_decision_id="decision-a", command_key="approved", actor=actor,
                expected_artifact_state=base.artifact_state, expected_version=base.version,
                expected_updated_at=base.updated_at)
    return registry.get(rid).entry.to_dict()


def approved_receipt(*, approve=True):
    family = "regime-tw-volatility-short"
    checksum = "a" * 64
    artifact = f"{family}-{checksum[:16]}"
    version = f"markov_switching@0.14.4/{artifact}"
    gates = {"history": (2816, 2450), "refits": (3, 3), "switches_per_year": (5, 6),
             "label_stability": (0.95, 0.8), "expected_duration_sessions": (10, 5)}
    validation = {
        "axis": "volatility", "horizon": "short", "status": "validated", "passed": True,
        "reason": "validation_passed", "method": "markov_switching", "sessions": 2816,
        "gates": {k: {"value": v, "threshold": t, "passed": True} for k, (v, t) in gates.items()},
        "folds": [{"train_sessions": n, "test_sessions": 122} for n in (2450, 2572, 2694)],
        "protocol": {"cadence_sessions": 1, "window": "expanding", "inference": "filtered_online_only"},
    }
    return register_and_approve({
        "strategy_id": family, "version": "1.73770.99844", "checksum": checksum,
        "lineage": {"source_dataset_refs": [INPUT]},
        "evaluation_summary": {"model_version": version, "validation": validation},
        "metadata": {"regime_classifier": True, "scope": "paper", "axis": "volatility", "horizon": "short",
                     "library": "statsmodels 0.14.4", "model_family": "markov_switching", "model_version": version,
                     "market": "TW", "model_artifact_id": artifact, "validation_status": "validated",
                     "training_sessions": 2816, "training_start": "2015-01-05", "training_end": "2026-11-30",
                     "input_refs": [INPUT]},
    }, approve=approve)


def packet_for(persona, run, market, record):
    packet = controller.OodaLoopPacket(
        packet_id=controller.packet_identity(persona, JOB, run), loop_type="paper_strategy",
        status="closed", environment="paper", persona_ids=[PID], created_at=NOW, updated_at=NOW, closed_at=NOW
    ).to_dict()
    ref = "regime-state://" + record["regime_id"]
    observed = {"status": "observed", "session": DAY, "market_state": market, "regime_state_ref": ref,
                "regime_tag": record["regime_class"], "records": {SID: controller._summarize_regime_record(SID, record)}}
    packet.update(tenant_id=TENANT, producer={
        "channel": "openclaw_cron_dispatch", "workflow_id": controller.WORKFLOW_ID, "fabricated": False,
        "cron_job_id": JOB, "cron_run_at_ms": run["runAtMs"], "cron_run_status": "ok", "cron_run_id": run.get("runId")},
        persona_cycle={"phase": "terminal", "regime": observed,
                       "observe_bundle": {"cycle_subject": {"families": [SID]}, "regime": observed}})
    packet["observe"].update(source_refs=[f"cron-job://{JOB}"],
                             telemetry_refs=[f"cron-run://{JOB}/{run.get('runId') or run['runAtMs']}"])
    packet["orient"]["regime_state_ref"] = ref
    packet["decide"]["decision_rationale_ref"] = "decision"
    packet["act"]["command_receipt_refs"] = ["receipt"]
    return packet


@pytest.fixture
def capture():
    model = approved_receipt()
    meta = model["metadata"]
    version = model_set_version({("volatility", "short"): model})
    unavailable = {"available": False, "reason": "missing"}
    detail = {
        "model_registry_id": model["registry_id"], "model": meta["model_version"],
        "model_family": meta["model_family"], "model_artifact_id": meta["model_artifact_id"],
        "horizon": "short", "available": True, "state": "low", "last_switch_session": None,
        "probabilities": {"low": 0.8, "high": 0.2}, "expected_durations": {"low": 12, "high": 11},
        "sessions_in_state": 8, "transition_matrix": [[0.9, 0.1], [0.2, 0.8]], "feature_values": {},
        "as_of_session": DAY, "window_start": "2015-01-05", "input_refs": [INPUT],
    }
    scope = {"market": "TW", "session": DAY}
    link = {"revision": 1, "model_set_version": version, "model_status": "approved"}
    market = {**scope, **link, "evaluated_at": NOW, "state": "current", "input_digest": "b" * 64,
              "axes": {"volatility": {"short": detail}, "trend": {"short": unavailable},
                       "risk_appetite": {"short": unavailable}, "macro": unavailable},
              "models": {"volatility/short": {"model_version": meta["model_version"], "registry_id": "registry-a"}},
              "input_refs": [INPUT]}
    record, _ = derive_record({"strategy_id": SID}, RegimeProfile("volatility", "short", "spec_regime"), market, now=NOW)
    record["state"] = "active"
    record["metadata"]["lifecycle"].append({"state": "active", "at": NOW})
    result = {**link, "market_state_id": record["metadata"]["market_state_id"], "invalidated": [], "skipped": []}
    calls = [{"tenant_id": TENANT, "request_id": f"req-{i}", "response": {**scope, "sets": [
        {**result, "computed": i == 0, "new_regime_ids": [record["regime_id"]] if i == 0 else []}]}}
             for i in range(2)]
    persona = {"tenant_id": TENANT, "persona_id": PID, "lifecycle_state": "paper_running", "status": "active"}
    ms = int(datetime.fromisoformat(NOW.replace("Z", "+00:00")).timestamp() * 1000)
    runs = [{"runAtMs": ms - 1000, "runId": "run-a", "status": "ok", "jobId": JOB},
            {"runAtMs": ms, "status": "ok", "jobId": JOB}]
    receipts = {
        "models": [model], "market": {**scope, "market_states": [market]}, "evaluations": calls,
        "strategies": [{**scope, **link, "record": record, "market_state_state": "current", "owner_tenant": TENANT}],
        "roster": {"jobs": {PID: JOB}, "personas": [persona]},
        "runs": {JOB: {"entries": runs, "total": 2, "hasMore": False}},
        "packets": [packet_for(persona, run, market, record) for run in runs],
    }
    return json.loads(json.dumps(receipts))


def write_capture(root, capture):
    for name, value in capture.items():
        (root / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")


def check(root, capture):
    write_capture(root, capture)
    return probe.evaluate(root, tenant=TENANT, session=DAY)


def test_native_chain_is_read_only(tmp_path, capture, capsys):
    write_capture(tmp_path, capture)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert probe.main([str(tmp_path), "--tenant", TENANT, "--session", DAY]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["verdict"] == "passed"
    assert report["counts"] == {"models": 1, "market_states": 1, "evaluations": 2, "strategies": 1,
                                "session_runs": 2, "packets": 2, "checked_packets": 2, "enrolled_references": 2}
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


def test_cli_without_training_dependencies(tmp_path, capture):
    write_capture(tmp_path, capture)
    script = """
import runpy, sys
sys.modules.update(dict.fromkeys(("numpy", "pandas", "services.research.regime")))
runpy.run_module("acceptance.regime_hosted", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), "--tenant", TENANT, "--session", DAY],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["counts"]["checked_packets"] == 2


@pytest.mark.parametrize("path,value", [
    ("models.0.version", ""), ("models.0.approval_decision_id", None), ("models.0.artifact_state", "candidate"),
    ("models.0.approver", "other"), ("models.0.approval_decision_id", "other"),
    ("models.0.approver", None), ("models.0.approval_decision_id", None), ("models.0.approval_evidence", None),
    ("models.0.approval_evidence", {}), ("models.0.owner_tenant", "tenant-b"), ("models.0.approved_at", None),
    ("models.0.approval_evidence.decision_id", "other"), ("models.0.approval_evidence.actor_id", "other"),
    ("models.0.approval_evidence.tenant_id", "tenant-b"), ("models.0.approval_evidence.target_type", "strategy_spec"),
    ("models.0.approval_evidence.target_id", "registry-b"), ("models.0.approval_evidence.target_version", "1.0.0"),
    ("models.0.approval_evidence.candidate_digest", "c" * 64), ("models.0.approval_evidence.candidate_digest", None),
    ("models.0.approval_evidence.decision_state", "proposed"), ("models.0.approval_evidence.decision", "rejected"),
    ("models.0.approval_evidence.revoked_at", APPROVED_AT),
    ("models.0.approval_evidence.superseded_by", "decision-b"),
    ("models.0.approval_evidence.conditions", ["paper only after review"]),
    ("models.0.approval_evidence.authority_status", "advisory"),
    ("models.0.approval_evidence.expires_at", APPROVED_AT), ("models.0.approval_evidence.expires_at", None),
    ("models.0.evaluation_summary.validation.protocol.cadence_sessions", 5),
    ("models.0.metadata.scope", "live"), ("models.0.metadata.model_version", "unregistered"),
    ("models.0.evaluation_summary.validation.passed", False),
    ("models.0.evaluation_summary.validation.gates.history.value", 20),
    ("models.0.evaluation_summary.validation.gates.refits.passed", False),
    ("models.0.lineage.source_dataset_refs", []), ("models.0.approved_at", "2026-12-03T00:00:00Z"),
    ("market.market_states.0.model_status", "candidate"), ("market.market_states.0.state", "invalidated"),
    ("market.market_states.0.models.volatility/short.registry_id", "another"),
    ("market.market_states.0.session", "2026-12-01"), ("market.market_states.0.model_set_version", "fake"),
    ("evaluations.1.request_id", "req-0"), ("evaluations.0.tenant_id", "tenant-b"),
    ("evaluations.0.response.session", "2026-12-01"), ("evaluations.1.response.sets.0.computed", True),
    ("evaluations.1.response.sets.0.revision", 2), ("evaluations.1.response.sets.0.market_state_id", "other"),
    ("evaluations.1.response.sets.0.new_regime_ids", ["extra"]), ("evaluations.1.response.sets", []),
    ("strategies.0.owner_tenant", "tenant-b"), ("strategies.0.session", "2026-12-01"),
    ("strategies.0.record.state", "superseded"), ("strategies.0.record.confidence", 1.2),
    ("strategies.0.record.regime_class", "made_up"), ("strategies.0.record.strategy_id", "family-b"),
    ("strategies.0.record.metadata.market_state_id", "wrong"), ("strategies.0.record.model_ref.model_version", ""),
    ("roster.personas.0.lifecycle_state", "draft"), ("roster.personas.0.tenant_id", "tenant-b"),
    ("roster.personas.0.is_probe", True), ("runs.job-a.hasMore", True), ("runs.job-a.total", 3),
    ("runs.job-a.entries.0.runAtMs", 1790000000000), ("packets.1.tenant_id", "tenant-b"),
    ("packets.1.packet_id", "ooda-fake"), ("packets.1.persona_ids", ["persona-b"]),
    ("packets.1.producer.fabricated", True), ("packets.1.producer.cron_job_id", "job-b"),
    ("packets.1.producer.workflow_id", "manual"), ("packets.1.producer.cron_run_status", "error"),
    ("packets.1.orient.regime_state_ref", "regime-state://fake"), ("packets.1.act.live_capital_side_effects", True),
    ("packets.1.orient.unrecognized", True), ("packets.1.extra", 1),
    ("packets.1.persona_cycle.regime.session", "2026-12-01"),
    ("packets.1.persona_cycle.regime.market_state.revision", 2),
    ("packets.1.persona_cycle.observe_bundle.cycle_subject.families", ["family-b"]),
])
def test_rejects_conflicting_receipts(tmp_path, capture, path, value):
    *keys, last = path.split(".")
    node = capture
    for k in keys:
        node = node[int(k)] if isinstance(node, list) else node[k]
    node[last] = value
    report = check(tmp_path, capture)
    assert report["exit_code"] == 1 and report["reasons"]
    if path.startswith("packets.1."):
        assert report["counts"]["checked_packets"] == 1


def test_registry_exports_the_approval_fields_the_check_reads():
    entry = approved_receipt()
    assert entry["artifact_state"] == "approved" and entry["owner_tenant"] == TENANT
    assert entry["approval_decision_id"] == "decision-a" and entry["approver"] == "reviewer-a"
    assert entry["approved_at"] == APPROVED_AT
    evidence = entry["approval_evidence"]
    assert evidence == ApprovalEvidence.model_validate(decision_for(split_api.RegistryEntry.from_dict(entry))).model_dump()


def test_accepts_the_entry_research_registers_once_registry_approves_it():
    """Real fit and registration; a five-session cadence separates report rows from market sessions."""
    pytest.importorskip("statsmodels")
    from services.research.regime import features as F, registration as R, validation as V
    from services.research.tests.test_regime_research_route import FakeRegistry, synthetic_observations

    config = F.RegimeConfig()
    observations, _, _ = synthetic_observations(3641, seed=0, with_breadth=False, with_chip=False, with_macro=False)
    inputs = F.build_volatility_inputs(observations, decision_time="2035-01-01T00:00:00Z", horizon="medium",
                                       config=config)
    model, report = V.fit_and_validate(inputs, config)
    client = FakeRegistry()
    client.ACTOR = {"id": "unit", "tenant": TENANT}
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    base = client.service.get(registered.registry_id).entry
    client.service.approval_reader = DecisionReader(decision_for(base))
    client.service.advance_artifact_state(
        registered.registry_id, ArtifactState.APPROVED, approval_decision_id="decision-a", command_key="approved",
        actor=client.ACTOR, expected_artifact_state=base.artifact_state, expected_version=base.version,
        expected_updated_at=base.updated_at)
    entry = json.loads(json.dumps(client.entries[registered.registry_id]))
    assert entry["metadata"]["training_sessions"] == 5 * entry["evaluation_summary"]["validation"]["sessions"]
    assert probe.check_models([entry], TENANT, "2035-01-02") == {("volatility", "medium"): entry}


@pytest.mark.parametrize("field,reason", [
    ("evaluation_summary", "models.validation_report_missing"),
    ("approved_at", "models.paper_approval_missing"),
])
def test_absent_model_evidence_is_named(tmp_path, capture, field, reason):
    del capture["models"][0][field]
    assert check(tmp_path, capture)["reasons"] == [reason]


def test_expiry_is_judged_at_approval_time_not_capture_time(tmp_path, capture):
    capture["models"][0]["approval_evidence"]["expires_at"] = "2026-12-01T10:00:01Z"  # long past today
    assert check(tmp_path, capture)["exit_code"] == 0


def test_candidate_model_does_not_pass(tmp_path, capture):
    capture["models"] = [approved_receipt(approve=False)]
    assert check(tmp_path, capture)["reasons"] == ["models.paper_approval_missing"]


def test_retired_self_filled_gate_approval_does_not_pass(tmp_path, capture):
    model = capture["models"][0]
    model.update(approver="regime-validation-gate", approval_evidence=None,
                 approval_decision_id=f"regime-validation:{model['metadata']['model_artifact_id']}")
    assert check(tmp_path, capture)["reasons"] == ["models.paper_approval_missing"]


@pytest.mark.parametrize("name", probe.FILES)
def test_missing_or_empty(tmp_path, capture, name):
    del capture[name]
    assert check(tmp_path, capture)["missing"] == [name + ".json"]
    capture[name] = {} if name in ("market", "runs", "roster") else []
    assert check(tmp_path, capture)["verdict"] == "unproven"


@pytest.mark.parametrize("name", ["market", "models", "packets", "strategies", "evaluations"])
def test_duplicate(tmp_path, capture, name):
    rows = capture["market"]["market_states"] if name == "market" else capture[name]
    rows.append(copy.deepcopy(rows[0]))
    assert check(tmp_path, capture)["exit_code"] == 1


def test_omitted_packet(tmp_path, capture):
    capture["packets"].pop()
    report = check(tmp_path, capture)
    assert report["counts"]["packets"] == 1 and report["counts"]["session_runs"] == 2
    assert report["reasons"] == ["packets.incomplete_packet_set"]


@pytest.mark.parametrize("target", ["missing", "market"])
def test_even_consistent_copies_must_resolve_to_strategy(tmp_path, capture, target):
    packet = capture["packets"][1]
    market_id = capture["strategies"][0]["record"]["metadata"]["market_state_id"]
    ref = "regime-state://" + (market_id if target == "market" else "fake")
    packet["orient"]["regime_state_ref"] = ref
    cycle = packet["persona_cycle"]
    for obs in (cycle["regime"], cycle["observe_bundle"]["regime"]):
        obs["regime_state_ref"] = ref
    assert check(tmp_path, capture)["reasons"] == ["packets[1].dangling_or_inactive_ref"]


def test_no_reference_is_counted_but_cannot_witness_success(tmp_path, capture):
    for index, packet in enumerate(capture["packets"]):
        packet["orient"]["regime_state_ref"] = None
        packet["orient"]["evidence_bundle_refs"] = ["other"]
        cycle = packet["persona_cycle"]
        cycle["regime"] = cycle["observe_bundle"]["regime"] = {
            "status": "unavailable", "session": DAY, "regime_state_ref": None, "records": {}}
        report = check(tmp_path, capture)
        assert report["counts"]["checked_packets"] == 2
        assert report["counts"]["enrolled_references"] == 1 - index
        assert report["exit_code"] == index


@pytest.mark.parametrize("raw", ['{"x": 1, "x": 2}', '{"x": NaN}', '["private-data"'])
def test_bad_json_is_redacted(tmp_path, capture, raw):
    write_capture(tmp_path, capture)
    (tmp_path / "models.json").write_text(raw, encoding="utf-8")
    report = probe.evaluate(tmp_path, tenant=TENANT, session=DAY)
    assert report["exit_code"] == 1 and "private-data" not in str(report)


def test_cached_first_call_and_unserved_candidate(tmp_path, capture):
    for call in capture["evaluations"]:
        sets = call["response"]["sets"]
        sets[0].update(computed=False, new_regime_ids=[])
        sets.append({"model_status": "candidate", "model_set_version": "set-other"})
    assert check(tmp_path, capture)["exit_code"] == 0


def test_strategy_must_have_been_active(tmp_path, capture):
    capture["strategies"][0]["record"]["state"] = "validated"
    assert check(tmp_path, capture)["reasons"] == ["packets[0].dangling_or_inactive_ref"]


def test_mutating_all_packet_copies_cannot_override_store(tmp_path, capture):
    cycle = capture["packets"][1]["persona_cycle"]
    for observed in (cycle["regime"], cycle["observe_bundle"]["regime"]):
        observed["records"][SID]["confidence"] = 0.5
    assert check(tmp_path, capture)["reasons"] == ["packets[1].packet_record_conflict"]


def test_consultable_only_is_not_an_enrolled_trader(tmp_path, capture):
    capture["roster"]["personas"][0]["lifecycle_state"] = "consultable"
    assert check(tmp_path, capture)["reasons"] == ["packets.no_enrolled_reference"]


def test_taipei_session_crosses_utc_midnight(tmp_path, capture):
    ms = int(datetime.fromisoformat("2026-12-01T16:30:00+00:00").timestamp() * 1000)
    capture["runs"][JOB]["entries"][0]["runAtMs"] = ms
    capture["packets"][0]["producer"]["cron_run_at_ms"] = ms
    assert check(tmp_path, capture)["exit_code"] == 0


def test_model_version_tracks_registry_fingerprint(tmp_path, capture):
    capture["models"][0]["version"] = "1.2.3"
    assert check(tmp_path, capture)["reasons"] == ["models.model_version_invalid"]


def test_governance_folds_must_cover_history(tmp_path, capture):
    capture["models"][0]["evaluation_summary"]["validation"]["folds"][0]["test_sessions"] = 1
    assert check(tmp_path, capture)["reasons"] == ["models.walk_forward_gap"]


@pytest.mark.parametrize("gate,relaxed", [
    ("history", 2449), ("refits", 2), ("label_stability", 0.79),
    ("expected_duration_sessions", 4), ("switches_per_year", 7),
])
def test_receipt_cannot_relax_governance_limits(tmp_path, capture, gate, relaxed):
    capture["models"][0]["evaluation_summary"]["validation"]["gates"][gate]["threshold"] = relaxed
    assert check(tmp_path, capture)["reasons"] == ["models.validation_gate_failed"]
