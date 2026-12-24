"""Registry model_artifact registration: draft -> candidate, under the real Registry rules."""
from __future__ import annotations

import pytest

from services.registry.split_api import RegistryConflictError, RegistryError

from services.research.regime import features as F
from services.research.regime import models as M
from services.research.regime import registration as R
from services.research.regime import validation as V
from services.research.tests.test_regime_research_route import DECISION_TIME, FakeRegistry, small_config, synthetic_observations

OBS, _, _ = synthetic_observations(1700, seed=7)


def _fit(config):
    inputs = F.build_volatility_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=config)
    model, report = V.fit_and_validate(inputs, config)
    return inputs, model, report


def test_passing_model_stays_candidate_pending_governance_approval_with_versioned_name():
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)
    assert report.passed, report.reason
    client = FakeRegistry()
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    assert [c[:2] for c in client.calls] == [("create", "draft"), ("advance", "candidate")]
    assert registered.artifact_state == "candidate" and registered.reason == R.PENDING_APPROVAL
    method, rest = registered.model_version.split("@")
    lib_version, artifact_id = rest.split("/")
    assert method == "markov_switching" and lib_version == "0.15.0"
    assert artifact_id == registered.artifact_id and artifact_id.startswith("regime-tw-volatility-short-")
    entry = client.entries[registered.registry_id]
    assert entry["artifact_type"] == "model_artifact"
    assert entry["metadata"]["scope"] == "paper" and entry["metadata"]["no_language_model"] is True
    assert entry["lineage"]["source_dataset_refs"] and entry["evaluation_summary"]["validation"]["passed"] is True
    assert entry["artifact_state"] == "candidate" and not entry.get("approver")


def test_registry_refuses_a_caller_supplied_approval():
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)
    client = FakeRegistry()
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    with pytest.raises(RegistryError, match="Caller-supplied approver is retired"):
        client.advance(registered.registry_id, {
            "target_state": "approved", "expected_artifact_state": "candidate", "approver": "regime-validation-gate",
            "approval_decision_id": "regime-validation:x", "command_key": "x:approved"})
    assert client.entries[registered.registry_id]["artifact_state"] == "candidate"


def test_failed_validation_stays_candidate():
    config = small_config(max_switches_per_year=0.1)
    inputs, model, report = _fit(config)
    assert not report.passed
    client = FakeRegistry()
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    assert registered.artifact_state == "candidate" and registered.reason.startswith("gates_failed")
    assert ("advance", "approved") not in [c[:2] for c in client.calls]


def test_less_than_minimum_training_history_stays_candidate_even_if_gates_would_pass():
    config = small_config(min_training_years=30.0)
    inputs, model, report = _fit(config)
    assert report.status == "insufficient_history"
    client = FakeRegistry()
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    assert registered.artifact_state == "candidate"
    assert registered.reason.startswith("insufficient_training_history:")
    # A forced pass flag does not make a model trained on too little history pending approval.
    report.passed = True
    client2 = FakeRegistry()
    assert R.register_regime_model(client2, model, report, input_refs=inputs.input_refs,
                                   config=config).reason.startswith("insufficient_training_history:")


def test_same_fit_gets_the_same_artifact_id_and_idempotency_key():
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)
    assert R.artifact_id_for(model) == R.artifact_id_for(type(model).from_dict(model.to_dict()))
    a, b = FakeRegistry(), FakeRegistry()
    R.register_regime_model(a, model, report, input_refs=inputs.input_refs, config=config)
    R.register_regime_model(b, model, report, input_refs=inputs.input_refs, config=config)
    assert a.calls[0][2] == b.calls[0][2] == f"regime-model:{R.artifact_id_for(model)}"


def test_identical_fit_under_another_run_reuses_the_entry_unchanged():
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)
    client = FakeRegistry()
    first = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                    source_run_id="rrun-1")
    before = client.entries
    again = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                    source_run_id="rrun-2")
    assert again == first
    assert client.entries == before and len(before) == 1
    assert before[first.registry_id]["lineage"]["source_run_ids"] == ["rrun-1"]


def test_leftover_draft_is_advanced_and_an_approved_entry_is_left_approved():
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)

    class Interrupted(FakeRegistry):
        def advance(self, registry_id, body):
            raise ConnectionError("lost")

    client = Interrupted()
    with pytest.raises(ConnectionError):
        R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                source_run_id="rrun-1")
    client.__class__ = FakeRegistry
    resumed = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                      source_run_id="rrun-2")
    assert resumed.artifact_state == "candidate" and resumed.reason == R.PENDING_APPROVAL
    assert client.entries[resumed.registry_id]["lineage"]["source_run_ids"] == ["rrun-1"]

    stored = client.service.store.get(resumed.registry_id)
    listed = {**stored.to_dict(), "artifact_state": "approved"}
    client.list_entries = lambda strategy_id: [listed]
    writes = len(client.calls)
    again = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config,
                                    source_run_id="rrun-3")
    assert again.artifact_state == "approved" and again.reason == report.reason
    assert len(client.calls) == writes


@pytest.mark.parametrize("change", ["report", "input_refs", "scope"])
def test_same_fit_with_different_content_is_still_a_conflict(change):
    config = small_config(max_switches_per_year=40.0)
    inputs, model, report = _fit(config)
    client = FakeRegistry()
    R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config, source_run_id="rrun-1")
    before = client.entries
    refs, scope = list(inputs.input_refs), "paper"
    if change == "report":
        report.metrics = {**report.metrics, "changed": 1}
    elif change == "input_refs":
        refs.append("feature://other")
    else:
        scope = "live"
    with pytest.raises(RegistryConflictError):
        R.register_regime_model(client, model, report, input_refs=refs, config=config, market_scope=scope,
                                source_run_id="rrun-2")
    assert client.entries == before


def test_run_regime_research_registers_every_available_axis_and_reports_the_rest():
    config = small_config(max_switches_per_year=40.0, jump_penalty_grid=(30.0,), refit_sessions=200)
    no_chip, _, _ = synthetic_observations(1700, seed=7, with_chip=False)
    client = FakeRegistry()
    out = R.run_regime_research(no_chip, decision_time=DECISION_TIME, client=client, config=config,
                                horizons=("short",), source_run_id="rrun-test")
    by_axis = {r["axis"]: r for r in out["axes"]}
    assert by_axis["volatility"]["registration"]["status"] == "candidate"
    assert by_axis["trend"]["registration"]["status"] == "candidate"
    assert by_axis["risk_appetite"]["status"] == "unavailable" and "inputs_missing" in by_axis["risk_appetite"]["reason"]
    assert by_axis["macro"]["status"] == "available" and by_axis["macro"]["method"] == "rule_based"
    assert out["paper_only"] and out["no_language_model"] and out["proposals"] and out["approved"] == []
    assert all(e["lineage"]["source_run_ids"] == ["rrun-test"] for e in client.entries.values())


def test_run_regime_research_with_no_governed_data_registers_nothing():
    client = FakeRegistry()
    out = R.run_regime_research([], decision_time=DECISION_TIME, client=client, config=small_config())
    assert out["status"] == "unavailable" and client.calls == [] and out["approved"] == []
    assert all(r["status"] == "unavailable" for r in out["axes"])


HOSTED_DECISION_TIME = "2035-01-01T00:00:00Z"


def _medium_vol_fit(n_closes: int, *, seed: int = 0, config: F.RegimeConfig | None = None):
    config = config or F.RegimeConfig()
    obs, _, _ = synthetic_observations(n_closes, seed=seed, with_breadth=False, with_chip=False, with_macro=False)
    inputs = F.build_volatility_inputs(obs, decision_time=HOSTED_DECISION_TIME, horizon="medium", config=config)
    model, report = V.fit_and_validate(inputs, config)
    return inputs, model, report


def test_medium_volatility_728_rows_records_3640_sessions_and_consistent_metadata():
    config = F.RegimeConfig()
    inputs, model, report = _medium_vol_fit(3641, seed=0, config=config)
    assert inputs.cadence_sessions == 5 and len(inputs.frame) == 728
    assert model is not None and model.train_sessions == 3640
    assert model.to_dict()["train_sessions"] == 3640
    assert report.passed and report.gates["history"] == {"value": 3640.0, "threshold": 2450.0, "passed": True}

    client = FakeRegistry()
    registered = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=config)
    assert registered.artifact_state == "candidate" and registered.reason == R.PENDING_APPROVAL
    assert [c[:2] for c in client.calls] == [("create", "draft"), ("advance", "candidate")]
    entry = client.entries[registered.registry_id]
    assert entry["metadata"]["training_sessions"] == 3640
    assert entry["metadata"]["model"]["train_sessions"] == 3640
    reloaded = M.model_from_dict(entry["metadata"]["model"])
    assert reloaded.train_sessions == 3640 and reloaded.fingerprint() == model.fingerprint()


def test_medium_volatility_history_threshold_is_checked_separately_from_validation_and_scope():
    strict = F.RegimeConfig(max_switches_per_year=0.1)
    inputs, model, report = _medium_vol_fit(3641, seed=0, config=strict)
    assert model is not None and model.train_sessions == 3640
    assert report.gates["history"]["passed"] is True and not report.passed

    client = FakeRegistry()
    failed_reg = R.register_regime_model(client, model, report, input_refs=inputs.input_refs, config=strict)
    assert failed_reg.artifact_state == "candidate" and failed_reg.reason.startswith("gates_failed:")
    assert ("advance", "approved") not in [c[:2] for c in client.calls]

    # Non-paper scope is never reported as pending a paper approval.
    config = F.RegimeConfig()
    inputs_ok, model_ok, report_ok = _medium_vol_fit(3641, seed=0, config=config)
    assert report_ok.passed
    live_client = FakeRegistry()
    live_reg = R.register_regime_model(live_client, model_ok, report_ok, input_refs=inputs_ok.input_refs,
                                       config=config, market_scope="live")
    assert live_reg.artifact_state == "candidate" and live_reg.reason == report_ok.reason
    assert ("advance", "approved") not in [c[:2] for c in live_client.calls]


def test_medium_volatility_489_vs_490_rows_history_boundary():
    config = F.RegimeConfig()

    # 489 five-session rows = 2,445 sessions < 2,450 minimum training sessions.
    inputs_489, model_489, report_489 = _medium_vol_fit(2446, seed=0, config=config)
    assert len(inputs_489.frame) == 489 and model_489 is not None and model_489.train_sessions == 2445
    assert report_489.status == "insufficient_history" and not report_489.passed
    c489 = FakeRegistry()
    reg_489 = R.register_regime_model(c489, model_489, report_489, input_refs=inputs_489.input_refs, config=config)
    assert reg_489.artifact_state == "candidate" and reg_489.reason == "insufficient_training_history:2445<2450"
    report_489.passed = True
    c489_forced = FakeRegistry()
    reg_489_forced = R.register_regime_model(c489_forced, model_489, report_489,
                                             input_refs=inputs_489.input_refs, config=config)
    assert reg_489_forced.artifact_state == "candidate"
    assert reg_489_forced.reason == "insufficient_training_history:2445<2450"

    # 490 five-session rows = 2,450 sessions == min_training_sessions, yet walk-forward still needs OOS refit rows.
    inputs_490, model_490, report_490 = _medium_vol_fit(2451, seed=0, config=config)
    assert len(inputs_490.frame) == 490 and model_490 is not None and model_490.train_sessions == 2450
    assert report_490.status == "insufficient_history" and not report_490.passed
    c490 = FakeRegistry()
    reg_490 = R.register_regime_model(c490, model_490, report_490, input_refs=inputs_490.input_refs, config=config)
    assert reg_490.artifact_state == "candidate" and reg_490.reason == "history_short:490<515"

    # When validation passes separately, 490 five-session rows satisfies the 2,450-session training history gate.
    passing_report = V.ValidationReport("volatility", "medium", "validated", True, "validation_passed",
                                        method=model_490.method, sessions=490)
    c490_pass = FakeRegistry()
    reg_490_pass = R.register_regime_model(c490_pass, model_490, passing_report,
                                           input_refs=inputs_490.input_refs, config=config)
    assert reg_490_pass.artifact_state == "candidate" and reg_490_pass.reason == R.PENDING_APPROVAL
    assert c490_pass.entries[reg_490_pass.registry_id]["metadata"]["training_sessions"] == 2450

    # Non-paper scope is not pending a paper approval at the 490-row boundary either.
    c490_live = FakeRegistry()
    assert R.register_regime_model(c490_live, model_490, passing_report, input_refs=inputs_490.input_refs,
                                   config=config, market_scope="live").artifact_state == "candidate"


def test_daily_volatility_preserves_session_count_and_reports_short_or_failed_reason():
    default_config = F.RegimeConfig()
    inputs_short = F.build_volatility_inputs(OBS, decision_time=DECISION_TIME, horizon="short", config=default_config)
    model_short, report_short = V.fit_and_validate(inputs_short, default_config)
    assert inputs_short.cadence_sessions == 1 and len(inputs_short.frame) == 1699
    assert model_short is not None and model_short.train_sessions == 1699
    assert report_short.status == "insufficient_history" and not report_short.passed

    c1 = FakeRegistry()
    reg_short = R.register_regime_model(c1, model_short, report_short, input_refs=inputs_short.input_refs,
                                        config=default_config)
    assert reg_short.artifact_state == "candidate" and reg_short.reason == "insufficient_training_history:1699<2450"
    report_short.passed = True
    assert R.register_regime_model(FakeRegistry(), model_short, report_short, input_refs=inputs_short.input_refs,
                                   config=default_config).artifact_state == "candidate"

    # Daily series meeting >= 2,450 sessions still stays candidate if walk-forward validation fails.
    obs_long, _, _ = synthetic_observations(2600, seed=0, with_breadth=False, with_chip=False, with_macro=False)
    strict = F.RegimeConfig(max_switches_per_year=0.1)
    inputs_long = F.build_volatility_inputs(obs_long, decision_time=HOSTED_DECISION_TIME, horizon="short", config=strict)
    model_long, report_long = V.fit_and_validate(inputs_long, strict)
    assert model_long is not None and model_long.train_sessions == 2599
    assert report_long.gates["history"]["passed"] is True and not report_long.passed
    reg_failed = R.register_regime_model(FakeRegistry(), model_long, report_long,
                                         input_refs=inputs_long.input_refs, config=strict)
    assert reg_failed.artifact_state == "candidate" and reg_failed.reason.startswith("gates_failed:")


def _entry_content(entry: dict) -> dict:
    keys = (
        "artifact_type", "strategy_id", "version", "artifact_state", "checksum",
        "storage_ref", "evaluation_summary", "lineage", "metadata", "producer_run_id",
        "owner_tenant",
    )
    return {k: entry.get(k) for k in keys}


def _strip_registry_ids(out: dict) -> dict:
    axes = []
    for a in out["axes"]:
        item = dict(a)
        if "registration" in item and "registry_id" in item["registration"]:
            reg = dict(item["registration"])
            assert reg.pop("registry_id")
            item["registration"] = reg
        axes.append(item)
    return {**out, "axes": axes}


def test_prepare_and_submit_matches_register_regime_model():
    import json

    cases = [
        ("pending", small_config(max_switches_per_year=40.0), "paper", False),
        ("failed_gate", small_config(max_switches_per_year=0.1), "paper", False),
        ("short_history", small_config(min_training_years=30.0), "paper", False),
        ("live_scope", small_config(max_switches_per_year=40.0), "live", False),
        ("forced_short_history", small_config(min_training_years=30.0), "paper", True),
    ]
    for label, config, scope, force_passed in cases:
        inputs, model, report = _fit(config)
        if force_passed:
            report.passed = True
        direct_client = FakeRegistry()
        direct = R.register_regime_model(
            direct_client, model, report, input_refs=inputs.input_refs, config=config,
            source_run_id="rrun-1", market_scope=scope,
        )
        prepared = R.prepare_regime_model_payload(
            model, report, input_refs=inputs.input_refs, config=config,
            source_run_id="rrun-1", market_scope=scope,
        )
        round_tripped = json.loads(json.dumps(prepared))
        split_client = FakeRegistry()
        split = R.submit_prepared_regime_model(split_client, round_tripped)
        assert split.registry_id and direct.registry_id, label
        assert (split.axis, split.horizon, split.model_version, split.artifact_id,
                split.artifact_state, split.reason) == (
               direct.axis, direct.horizon, direct.model_version, direct.artifact_id,
               direct.artifact_state, direct.reason), label
        assert split_client.calls == direct_client.calls, label
        assert [_entry_content(e) for e in split_client.entries.values()] == [
            _entry_content(e) for e in direct_client.entries.values()
        ], label

        # Idempotent reuse on a second run preserves the first entry unchanged.
        before = split_client.entries
        prepared_again = R.prepare_regime_model_payload(
            model, report, input_refs=inputs.input_refs, config=config,
            source_run_id="rrun-2", market_scope=scope,
        )
        reused = R.submit_prepared_regime_model(split_client, json.loads(json.dumps(prepared_again)))
        assert reused == split, label
        assert split_client.entries == before, label


def test_fit_and_prepare_then_complete_matches_run_regime_research():
    import json

    config = small_config(max_switches_per_year=40.0, jump_penalty_grid=(30.0,), refit_sessions=200)
    no_chip, _, _ = synthetic_observations(1700, seed=7, with_chip=False)

    direct_client = FakeRegistry()
    direct_out = R.run_regime_research(
        no_chip, decision_time=DECISION_TIME, client=direct_client, config=config,
        horizons=("short",), source_run_id="rrun-split",
    )
    summary, prepared = R.fit_and_prepare_regime_research(
        no_chip, decision_time=DECISION_TIME, config=config,
        horizons=("short",), source_run_id="rrun-split",
    )
    summary_rt = json.loads(json.dumps(summary))
    prepared_rt = json.loads(json.dumps(prepared))
    split_client = FakeRegistry()
    split_out = R.complete_regime_research_registrations(summary_rt, prepared_rt, client=split_client)
    assert _strip_registry_ids(split_out) == _strip_registry_ids(direct_out)
    assert split_client.calls == direct_client.calls
    assert sorted(_entry_content(e)["strategy_id"] for e in split_client.entries.values()) == sorted(
        _entry_content(e)["strategy_id"] for e in direct_client.entries.values()
    )
    by_sid_split = {e["strategy_id"]: _entry_content(e) for e in split_client.entries.values()}
    by_sid_direct = {e["strategy_id"]: _entry_content(e) for e in direct_client.entries.values()}
    assert by_sid_split == by_sid_direct

    unrequested_direct = R.run_regime_research(
        no_chip, decision_time=DECISION_TIME, client=None, config=config,
        horizons=("short",), source_run_id="rrun-split",
    )
    unrequested_split = R.complete_regime_research_registrations(summary_rt, prepared_rt, client=None)
    assert unrequested_split == unrequested_direct


def test_registration_and_fit_process_import_no_training_libraries():
    import subprocess
    import sys

    code = (
        "import json, sys\n"
        "import services.research.regime.registration\n"
        "import services.research.regime.fit_process\n"
        "forbidden = {\n"
        "    'numpy', 'pandas', 'scipy', 'statsmodels', 'sklearn', 'ruptures',\n"
        "    'pantheon_vendor_jumpmodels', 'vectorbt',\n"
        "    'services.research.regime.features', 'services.research.regime.models',\n"
        "    'services.research.regime.validation',\n"
        "}\n"
        "found = sorted(m for m in sys.modules if m in forbidden or m.split('.')[0] in forbidden)\n"
        "print(json.dumps(found))\n"
    )
    proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == "[]", proc.stdout
