"""Synthetic fresh events, with recorded hosted DTO history. No hosted acceptance claim."""
import copy
import importlib.machinery
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

import pytest
from test_paper_risk_policy_binding import _renewal_overlap_payload, evidence

ROOT = Path(__file__).parent
loader = importlib.machinery.SourceFileLoader("risk_journey_probe", str(ROOT / "probes/paper-risk-journey"))
spec = importlib.util.spec_from_loader(loader.name, loader)
probe = importlib.util.module_from_spec(spec)
loader.exec_module(probe)
NOW = datetime(2026, 11, 22, 18, tzinfo=timezone.utc)
SHA, FE = "a" * 40, "b" * 40


def fixture():
    payload = evidence()
    policy = payload["/bff/capital-pools/fixture-pool"]["data"]["metadata"]["risk_policy"]
    manifest = {"bffCommit": SHA, "frontendSha": FE, "deployedAt": "2026-11-22T16:00:00Z"}
    history = json.loads((ROOT / "fixtures/paper_risk_journey_history_20261121.json").read_text())["rows"]
    rows, sources, details = [], {}, {}
    for suffix, stages in [("fill", ["trade_decision", "fill_management", "reconciliation"]),
                           ("rejected", ["trade_decision", "order_submission"])]:
        jid = "fixture-" + suffix
        events = {}
        for stage in stages:
            eid = jid + "-" + stage
            event_type = {"trade_decision": "trade_decision", "fill_management": "paper_fill_simulated",
                          "reconciliation": "reconciliation_completed", "order_submission": "order_rejection"}[stage]
            meta = {"risk_policy_id": policy["risk_policy_id"], "risk_policy_version": policy["version"],
                    "risk_policy_digest": probe.binding.risk_policy_digest(policy), "broker_order_id": "fixture-order",
                    "pre_trade_sizing": {"binding_limit": "cash", "permitted_units": 2,
                                         "fee_inclusive_required_cash": 22, "remaining_cash": 78}}
            meta["submission_sizing_evidence"] = copy.deepcopy(meta["pre_trade_sizing"])
            meta.update(submitted_to_broker=False, reject_reason="insufficient_cash", required=110, available=100, limit=100)
            if stage == "reconciliation":
                meta["reason_detail"] = [{"check": key, "status": "passed", "expected": 2,
                                          "actual": 2, "difference": 0} for key in probe.CHECKS]
            sources[eid] = {"event_id": eid, "event_type": event_type, "created_at": "2026-11-22T17:00:00Z",
                            "source_mode": "live", "tenant_id": "fixture-tenant", "deployment_stage": "paper",
                            "binding_id": "active-binding", "journey_id": jid,
                            "authority_refs": {"persona_id": "fixture-persona"}, "metadata": meta}
            events[stage] = {"event_id": eid, "occurred_at": "2026-11-22T17:00:00Z",
                             "source_mode": "live", "accepted_live": True, "binding_id": "active-binding"}
        row = {"journey_id": jid, "persona_id": "fixture-persona", "persona_is_probe": False,
               "binding_id": "active-binding", "created_at": "2026-11-22T17:00:00Z"}
        rows.append(row)
        # Recorded hosted _detail DTO: binding lives in identifiers, events at root.
        details[jid] = {k: v for k, v in row.items() if k != "binding_id"}
        details[jid].update(identifiers={"binding_id": ["active-binding"]}, stage_events=events)
    return payload, manifest, history, rows, details, sources


def run(state):
    payload, manifest, history, rows, details, sources = state
    def fetch(path):
        if path == "/bff/version":
            return {"source_commit_sha": SHA}
        parsed = urlsplit(path)
        if parsed.path == probe.BASE:
            assert parse_qs(parsed.query)["persona_id"] == ["fixture-persona"]
            return {"data": {"items": rows}, "page_info": {"total": len(rows)}}
        if parsed.path.startswith(probe.BASE + "/"):
            jid = parsed.path.rsplit("/", 1)[1]
            return {"data": (history | details)[jid]}
        return payload[path]
    return probe.check(fetch, lambda: manifest, lambda eid, tenant: sources[eid], expected=("fixture-persona",),
                       backend_sha=SHA, frontend_sha=FE, now=NOW)


def test_positive_is_explicitly_synthetic_and_requires_source_and_all_checks():
    report = run(fixture())
    assert report["passed"], report["failed"]
    assert len(report["fresh_rejections"]) == len(report["fresh_reconciled_fills"]) == 1
    assert len(report["personas"]["fixture-persona"]["fresh_decisions"]) == 2
    assert report["personas"]["fixture-persona"]["decision_evidence"][0]["pre_trade_sizing"]["permitted_units"] == 2
    assert len(report["fresh_reconciled_fills"][0]["booking_checks"]) == 6


def test_positive_through_actual_bff_detail_composer():
    from services.control_plane.bff.trade_journeys import _detail
    from services.trade_journey.materializer import JourneyProjection
    state = fixture()
    for jid, row in state[4].items():
        timeline = [{**event, "stage": stage} for stage, event in row["stage_events"].items()]
        snapshot = {"journey_id": jid, "tenant_id": "fixture-tenant", "environment": "paper",
            "status": "completed", "created_at": row["created_at"], "updated_at": row["created_at"],
            "identifiers": {"binding_id": ["active-binding"], "persona_id": ["fixture-persona"]},
            "stages": {event["stage"]: {"status": "succeeded"} for event in timeline}}
        projection = JourneyProjection(jid, "fixture-tenant", "paper", timeline, snapshot, [], [])
        state[4][jid] = _detail(projection, now=NOW)
        assert "binding_id" not in state[4][jid] and "snapshot" not in state[4][jid]
    report = run(state)
    assert report["passed"], report["failed"]


@pytest.mark.parametrize("mutation", ["no_rows", "stale", "replay", "fixture", "foreign", "policy",
                                     "missing_cash", "variance", "no_amounts", "pair", "missing_mapping"])
def test_missing_freshness_provenance_policy_or_booking_proof_cannot_pass(mutation):
    state = fixture()
    payload, manifest, history, rows, details, sources = state
    if mutation == "no_rows":
        rows.clear()
    elif mutation == "stale":
        for row in rows:
            row["created_at"] = "2026-11-21T00:00:00Z"
    elif mutation in {"replay", "fixture", "foreign", "policy"}:
        for original in sources.values():
            if mutation == "replay":
                original["source_mode"] = "replay"
            elif mutation == "fixture":
                original["metadata"]["fixture_source"] = "test"
            elif mutation == "foreign":
                original["tenant_id"] = "foreign"
            else:
                original["metadata"]["risk_policy_version"] = "stale"
    elif mutation in {"missing_cash", "variance"}:
        checks = sources["fixture-fill-reconciliation"]["metadata"]["reason_detail"]
        if mutation == "missing_cash":
            checks[:] = [item for item in checks if item["check"] != "cash_change"]
        else:
            checks[0].update(actual=3, difference=1, status="failed")
    elif mutation == "no_amounts":
        del sources["fixture-rejected-order_submission"]["metadata"]["required"]
    elif mutation == "pair":
        manifest["frontendSha"] = "c" * 40
    else:
        payload["/api/v1/approval-decisions"]["data"].clear()
    assert not run(state)["passed"]


def test_history_never_counts_as_a_fresh_fill_or_refusal():
    state = fixture()
    state[3].clear()
    report = run(state)
    assert len(report["historical"]) == 2
    assert "no_fresh_pre_broker_rejection_with_amounts" in report["failed"]
    assert "no_fresh_broker_position_cash_reconciled_fill" in report["failed"]


@pytest.mark.parametrize("mutation", ["missing_binding", "foreign_binding", "foreign_stage", "missing_stage_binding",
                                     "snapshot_only", "source_binding", "source_persona", "source_journey", "source_stale"])
def test_hosted_dto_shape_preserves_stage_and_immutable_source_identity(mutation):
    state = fixture()
    for row in state[4].values():
        if mutation == "missing_binding":
            row["identifiers"].clear()
        elif mutation == "foreign_binding":
            row["identifiers"]["binding_id"] = ["foreign"]
        elif mutation in {"foreign_stage", "missing_stage_binding"}:
            # Even membership in a multi-binding journey cannot authorize a foreign stage.
            row["identifiers"]["binding_id"].append("foreign")
            for event in row["stage_events"].values():
                event["binding_id"] = "foreign" if mutation == "foreign_stage" else None
        elif mutation == "snapshot_only":
            row["snapshot"] = {"stage_events": row.pop("stage_events")}
    for event in state[5].values():
        if mutation == "source_binding":
            event["binding_id"] = "foreign"
        elif mutation == "source_persona":
            event["authority_refs"]["persona_id"] = "foreign"
        elif mutation == "source_journey":
            event["journey_id"] = "foreign"
        elif mutation == "source_stale":
            event["created_at"] = state[1]["deployedAt"]
    report = run(state)
    assert not report["passed"]
    assert not report["fresh_reconciled_fills"] and not report["fresh_rejections"]


def test_missing_configuration_is_skip(monkeypatch, capsys):
    monkeypatch.delenv("ACCEPTANCE_FE_URL", raising=False)
    assert probe.main() == 77
    assert "skipped: missing" in capsys.readouterr().out


NO_SAMPLE = ["no_fresh_governed_decision:fixture-persona", "no_fresh_pre_broker_rejection_with_amounts",
             "no_fresh_broker_position_cash_reconciled_fill"]


def test_only_missing_samples_is_pending_exit_77():
    state = fixture()
    state[3].clear()
    report = run(state)
    assert report["failed"] == NO_SAMPLE and report["verdict"] == "pending"
    assert report["pending"] == NO_SAMPLE and report["exit_code"] == 77 and not report["passed"]


def test_any_five_no_fresh_subset_is_pending():
    for subset in ([NO_SAMPLE[0]], NO_SAMPLE[1:], [NO_SAMPLE[1]], NO_SAMPLE):
        assert probe.verdict(subset) == "pending"
    assert probe.verdict([]) == "passed"


@pytest.mark.parametrize("other", ["served_pair_mismatch", "source_read_failed:e:x", "historical_identity_mismatch:j",
                                  "served_identity_changed_during_probe", "journey_active_binding_mismatch:j",
                                  "no_fresh_governed_decision:", "no_fresh_other", "policy_mismatch"])
def test_mixed_or_foreign_findings_are_failed_even_with_no_sample_findings(other):
    assert probe.verdict([other]) == "failed"
    assert probe.verdict(NO_SAMPLE + [other]) == "failed"


def test_real_mixed_findings_exit_1():
    state = fixture()
    state[3].clear()
    state[1]["frontendSha"] = "c" * 40
    report = run(state)
    assert "served_pair_mismatch" in report["failed"] and set(NO_SAMPLE) <= set(report["failed"])
    assert report["verdict"] == "failed" and report["exit_code"] == 1 and report["pending"] == []


def test_complete_run_exits_0():
    report = run(fixture())
    assert report["verdict"] == "passed" and report["exit_code"] == 0


def test_overlapping_renewed_and_previous_approvals_pass_in_journey_probe():
    state = fixture()
    overlap = _renewal_overlap_payload()
    state[0]["/api/v1/approval-decisions"] = overlap["/api/v1/approval-decisions"]
    state[0]["/bff/capital-pools/fixture-pool"]["data"]["metadata"]["profile_mapping_approval_id"] = "apv-risk-renew-next"
    report = run(state)
    assert report["passed"] and report["verdict"] == "passed" and report["exit_code"] == 0, report["failed"]
    assert report["policy_readbacks"]["personas"]["fixture-persona"]["profile_mapping_approval"] == "apv-risk-renew-next"


def _session_pause_all(state, reason="market_input_stale"):
    """Pause the single binding in place (same binding_id) with the hosted reconciler shape."""
    from test_paper_risk_policy_binding import session_paused
    bindings = state[0]["/api/v1/runtime-bindings?deployment_mode=paper"]["data"]
    bindings[:] = [session_paused(bindings[0], reason=reason, binding_id="active-binding")]


def test_session_paused_binding_passes_policy_readbacks_and_keeps_journey_requirements():
    state = fixture()
    _session_pause_all(state)
    report = run(state)
    assert report["passed"] and report["verdict"] == "passed", report["failed"]
    row = report["policy_readbacks"]["personas"]["fixture-persona"]
    assert row["binding_status"] == "paused" and row["session_admission"]["reason_code"] == "market_input_stale"
    assert len(report["fresh_rejections"]) == len(report["fresh_reconciled_fills"]) == 1


def test_session_paused_binding_does_not_relax_fresh_sample_requirements():
    state = fixture()
    _session_pause_all(state)
    state[3].clear()
    report = run(state)
    assert report["failed"] == NO_SAMPLE and report["verdict"] == "pending"


def test_binding_paused_for_another_reason_fails_journey():
    state = fixture()
    _session_pause_all(state, reason="operator_requested_pause")
    report = run(state)
    assert "fixture-persona:binding_paused:operator_requested_pause" in report["failed"]
    assert report["verdict"] == "failed" and report["exit_code"] == 1


def test_active_plus_session_paused_is_ambiguous_in_journey():
    from test_paper_risk_policy_binding import session_paused
    state = fixture()
    bindings = state[0]["/api/v1/runtime-bindings?deployment_mode=paper"]["data"]
    bindings.append(session_paused(bindings[0]))
    report = run(state)
    assert "fixture-persona:active_tenant_binding_ambiguous" in report["failed"]
    assert report["verdict"] == "failed"


def _journey_replay_bundle(state):
    payload, manifest, history, rows, details, sources = state
    responses = dict(payload)
    responses["/bff/version"] = {"source_commit_sha": SHA}
    responses[
        probe.BASE + "?tenant_id=fixture-tenant&environment=paper&persona_id=fixture-persona&page_size=50"
    ] = {"data": {"items": rows}, "page_info": {"total": len(rows)}}
    for jid, body in (history | details).items():
        responses[probe.BASE + "/" + jid + "?tenant_id=fixture-tenant&environment=paper"] = {"data": body}
    for jid, body in history.items():
        responses[probe.BASE + "/" + jid + "?tenant_id=tenant-dev&environment=paper"] = {"data": body}
    return {
        "input_source": "synthetic_l06_journey_replay",
        "now": NOW.isoformat(),
        "backend_sha": SHA,
        "frontend_sha": FE,
        "expected": ["fixture-persona"],
        "manifest": manifest,
        "responses": responses,
        "sources": sources,
    }


def test_journey_verification_boundary_hosted_pending_and_failed(monkeypatch):
    # check() returns raw observations without premature hosted acceptance claims.
    state = fixture()
    state[3].clear()
    pending = run(state)
    assert pending["verdict"] == "pending" and pending["exit_code"] == 77 and not pending["passed"]
    assert "verification_boundary" not in pending

    bad = fixture()
    bad[1]["frontendSha"] = "c" * 40
    failed = run(bad)
    assert failed["verdict"] == "failed" and failed["exit_code"] == 1
    assert "verification_boundary" not in failed

    # probe.main() attaches verification_boundary on the final hosted CLI report only.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(probe, "datetime", Clock)
    for key, value in {
        "ACCEPTANCE_FE_URL": "https://fe.invalid",
        "ACCEPTANCE_BACKEND_SHA": SHA,
        "ACCEPTANCE_FRONTEND_SHA": FE,
    }.items():
        monkeypatch.setenv(key, value)

    def run_cli(case_state, expected_sha=FE):
        payload, manifest, history, rows, details, sources = case_state
        monkeypatch.setenv("ACCEPTANCE_FRONTEND_SHA", expected_sha)
        captured = {}

        def fetch(path):
            parsed = urlsplit(path)
            if path == "/bff/version":
                return {"source_commit_sha": SHA}
            if parsed.path == probe.BASE:
                return {"data": {"items": rows}}
            if parsed.path.startswith(probe.BASE + "/"):
                return {"data": (history | details)[parsed.path.rsplit("/", 1)[1]]}
            return payload[path]

        def fake_main(runner):
            captured["report"] = runner(
                fetch,
                ("fixture-persona",),
                None,
                lambda: manifest,
                lambda _kind, eid, _tenant: sources[eid],
            )
            return 0 if captured["report"]["passed"] else 1

        monkeypatch.setattr(probe.binding, "main", fake_main)
        rc = probe.main([])
        return rc, captured["report"]

    rc_ok, out_ok = run_cli(fixture())
    assert rc_ok == 0 and out_ok["verdict"] == "passed"
    assert out_ok["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is True
    assert out_ok["verification_boundary"]["blocking"] is False

    pend_state = fixture()
    pend_state[3].clear()
    rc_pend, out_pend = run_cli(pend_state)
    assert rc_pend == 77 and out_pend["verdict"] == "pending"
    assert out_pend["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_pend["verification_boundary"]["blocking"] is False
    assert out_pend["verification_boundary"]["operational_monitoring"] == {
        "non_blocking": True,
        "natural_event_wait": True,
        "reasons": NO_SAMPLE,
    }

    fail_state = fixture()
    fail_state[1]["frontendSha"] = "c" * 40
    rc_fail, out_fail = run_cli(fail_state)
    assert rc_fail == 1 and out_fail["verdict"] == "failed"
    assert out_fail["verification_boundary"]["blocking"] is True
    assert out_fail["verification_boundary"]["hosted_acceptance_claim"] is False


def test_journey_day_does_not_inherit_hosted_acceptance_claim():
    from datetime import timedelta
    import test_paper_risk_journey_day as rjd

    # Day pending (scan list read fails on call 2)
    s_pend = fixture()
    rjd.decorate(s_pend)
    out_pend = rjd.run(s_pend, rjd.at("2026-11-22T18:00:00"), list_fails_on=2)
    assert out_pend["verdict"] == "pending" and "verification_boundary" not in out_pend

    # Day failed after 7 calendar days with unreadable list
    s_late = fixture()
    rjd.decorate(s_late)
    out_late = rjd.run(s_late, rjd.CUTOFF + timedelta(days=7), list_fails_on=2)
    assert out_late["verdict"] == "failed" and "verification_boundary" not in out_late

    # Day failed immediately on budget_unavailable
    s_budget = fixture()
    rjd.decorate(s_budget, reason_code="candidates_unavailable", detail="budget_unavailable: gross_limit")
    out_budget = rjd.run(s_budget, rjd.at("2026-11-22T18:00:00"))
    assert out_budget["verdict"] == "failed" and "verification_boundary" not in out_budget


def test_journey_replay_cli_missing_empty_invalid_and_valid(tmp_path):
    import subprocess
    import sys

    probe_path = ROOT / "probes/paper-risk-journey"

    def cli(path):
        return subprocess.run(
            [sys.executable, "-I", str(probe_path), "--replay", str(path)],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=15,
        )

    # Missing file -> exit 1
    res_missing = cli(tmp_path / "missing.json")
    out_missing = json.loads(res_missing.stdout)
    assert res_missing.returncode == 1 and out_missing["verdict"] == "failed"
    assert out_missing["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_missing["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_missing["verification_boundary"]["blocking"] is True

    # Malformed bundle -> exit 1
    bad_path = tmp_path / "bad.json"
    bad_path.write_text("{not-json", encoding="utf-8")
    assert cli(bad_path).returncode == 1

    # Missing required contract field -> exit 1
    incomplete = tmp_path / "incomplete.json"
    incomplete.write_text(json.dumps({"input_source": "incomplete"}), encoding="utf-8")
    res_inc = cli(incomplete)
    assert res_inc.returncode == 1 and json.loads(res_inc.stdout)["failed"][0].startswith("replay_bundle_invalid:")

    # Empty fresh rows (historical only) -> exit 77, non-blocking monitoring, never passed
    empty_state = fixture()
    empty_state[3].clear()
    empty_path = tmp_path / "empty.json"
    empty_path.write_text(json.dumps(_journey_replay_bundle(empty_state)), encoding="utf-8")
    res_empty = cli(empty_path)
    out_empty = json.loads(res_empty.stdout)
    assert res_empty.returncode == 77 and out_empty["verdict"] == "pending" and out_empty["passed"] is False
    assert out_empty["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_empty["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_empty["verification_boundary"]["blocking"] is False
    assert out_empty["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is True

    # Invalid data:
    # - replay source_mode / served_pair_mismatch -> exit 1 (failed, blocking)
    # - reconciliation variance / missing refusal amounts -> rejected as qualifying samples,
    #   preserving original pending (exit 77, passed=False, never hosted accepted)
    for mutation, expected_rc, expected_verdict, expected_blocking in (
        ("replay", 1, "failed", True),
        ("pair", 1, "failed", True),
        ("variance", 77, "pending", False),
        ("no_amounts", 77, "pending", False),
    ):
        bad_state = fixture()
        if mutation == "replay":
            for ev in bad_state[5].values():
                ev["source_mode"] = "replay"
        elif mutation == "pair":
            bad_state[1]["frontendSha"] = "c" * 40
        elif mutation == "variance":
            bad_state[5]["fixture-fill-reconciliation"]["metadata"]["reason_detail"][0].update(
                actual=3, difference=1, status="failed"
            )
        else:
            del bad_state[5]["fixture-rejected-order_submission"]["metadata"]["required"]
        mut_path = tmp_path / f"bad_{mutation}.json"
        mut_path.write_text(json.dumps(_journey_replay_bundle(bad_state)), encoding="utf-8")
        res_mut = cli(mut_path)
        out_mut = json.loads(res_mut.stdout)
        assert res_mut.returncode == expected_rc and out_mut["verdict"] == expected_verdict, (mutation, out_mut)
        assert out_mut["passed"] is False
        assert out_mut["verification_boundary"]["blocking"] is expected_blocking
        assert out_mut["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid deterministic L06 replay -> exit 0, hosted_acceptance_claim MUST stay False
    valid_path = tmp_path / "valid.json"
    valid_path.write_text(json.dumps(_journey_replay_bundle(fixture())), encoding="utf-8")
    res_ok = cli(valid_path)
    out_ok = json.loads(res_ok.stdout)
    assert res_ok.returncode == 0 and out_ok["passed"] is True and out_ok["verdict"] == "passed"
    assert out_ok["input_source"] == "synthetic_l06_journey_replay"
    assert out_ok["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_ok["verification_boundary"]["blocking"] is False
    assert out_ok["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is False

    # Valid contract with empty responses -> exit 1, evaluation_error, preserving input_source
    empty_resp_bundle = _journey_replay_bundle(fixture())
    empty_resp_bundle["responses"] = {}
    empty_resp_path = tmp_path / "empty_responses.json"
    empty_resp_path.write_text(json.dumps(empty_resp_bundle), encoding="utf-8")
    res_empty_resp = cli(empty_resp_path)
    out_empty_resp = json.loads(res_empty_resp.stdout)
    assert res_empty_resp.returncode == 1
    assert out_empty_resp["verdict"] == "failed" and out_empty_resp["passed"] is False
    assert out_empty_resp["failed"] == ["replay_bundle_invalid:evaluation_error"]
    assert out_empty_resp["input_source"] == "synthetic_l06_journey_replay"
    assert out_empty_resp["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_empty_resp["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_empty_resp["verification_boundary"]["blocking"] is True

    # Oversized --replay bundle uses bounded read(MAX_BYTES + 1) and fails cleanly
    assert "read_bytes(" not in probe_path.read_text(encoding="utf-8")
    oversized = tmp_path / "oversized_journey.json"
    with oversized.open("wb") as handle:
        handle.truncate(probe.binding.MAX_BYTES + 1)
    res_big = cli(oversized)
    out_big = json.loads(res_big.stdout)
    assert res_big.returncode == 1 and out_big["failed"] == ["replay_bundle_invalid:unreadable"]
    assert out_big["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_big["verification_boundary"]["blocking"] is True


def test_corporate_action_probe_replay_cli_missing_pending_invalid_and_valid(tmp_path):
    import subprocess
    import sys
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm,
        paper_account_identity,
        paper_account_state_filename,
    )
    from services.source_ingestion.corporate_action_reader import (
        DATASET,
        action_id,
        persist_verified_actions,
    )

    ca_probe_path = ROOT / "probes/paper-corporate-action-quantity"

    # No args + empty env -> exit 77, unverifiable, zero network calls
    res_unavail = subprocess.run(
        [sys.executable, "-I", str(ca_probe_path)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    out_unavail = json.loads(res_unavail.stdout)
    assert res_unavail.returncode == 77
    assert out_unavail["status"] == "unverifiable"
    assert out_unavail["code"] == "paper_corporate_action_read_only_inputs_unavailable"
    assert out_unavail["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_unavail["verification_boundary"]["not_applicable_reasons"] == [
        "paper_corporate_action_read_only_inputs_unavailable"
    ]
    assert out_unavail["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is False
    assert out_unavail["verification_boundary"]["operational_monitoring"]["data_source_unavailable"] is True

    ca_root = tmp_path / "market_data_store"
    state_root = tmp_path / "ledgers"
    state_root.mkdir(parents=True, exist_ok=True)
    persona_id = "persona-2448c7053e33ea48da47"
    binding = {
        "binding_id": "rb-ca-replay",
        "runtime_binding_id": "rb-ca-replay",
        "runtime_id": "rt-ca-replay",
        "capital_pool_id": "pool-ca-replay",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "deployment_stage": "paper",
        "status": "active",
        "persona_id": persona_id,
        "metadata": {"tenant_id": "default", "persona_id": persona_id},
    }
    identity = paper_account_identity(binding)
    ledger_path = state_root / paper_account_state_filename(binding)
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
    algo._paper_account = identity
    algo._binding_lineage = [binding["binding_id"]]
    algo.BindPerformanceBinding(binding["binding_id"])
    algo._commit_fill(
        "0050.TW",
        next_quantity=1000.0,
        next_cash=1_000_000.0 - 188_650.0,
        execution_price=188.65,
        price_as_of="2025-06-10T01:05:00Z",
        filled_at="2025-06-10T01:05:00Z",
    )
    algo._ledger_started_at = "2025-06-10T01:00:00Z"
    algo._first_fill_at = "2025-06-10T01:05:00Z"
    algo._last_fill_at = "2025-06-10T01:05:00Z"
    algo._persist_state()

    fill_ev = {
        "event_id": "f-ca-replay-1",
        "event_type": "paper_fill_simulated",
        "created_at": "2025-06-10T01:05:00Z",
        "tenant_id": "default",
        "runtime_id": binding["runtime_id"],
        "capital_pool_id": binding["capital_pool_id"],
        "binding_id": binding["binding_id"],
        "runtime_binding_id": binding["binding_id"],
        "deployment_stage": "paper",
        "metrics": {
            "fill_quantity": 1000.0,
            "fill_price": 188.65,
            "action": "BUY",
            "submitted_to_broker": False,
        },
        "metadata": {
            "symbol": "0050.TW",
            "kind": "cash_share",
            "ledger_committed": True,
            "ledger_fill_count": 1,
            "fee": 0.0,
            "tax": 0.0,
            "paper_account": identity,
        },
    }
    snapshot = {
        "bindings": [binding],
        "histories": {
            binding["runtime_id"]: {
                "complete": True,
                "initial_cash": 1_000_000.0,
                "events": [fill_ev],
            }
        },
        "parked_decisions": {
            binding["binding_id"]: [
                {
                    "decision_id": "dec-ca-split-1",
                    "pending": {
                        "symbol": "0050.TW",
                        "plan": {"decision_day": "2025-06-10", "target_day": "2025-06-18"},
                        "decision_out": {"action": "BUY", "quantity": 1000},
                    },
                    "settled": {
                        "status": "released",
                        "original_quantity": 1000,
                        "converted_quantity": 4000,
                    },
                }
            ]
        },
    }
    snapshot_path = tmp_path / "ca_snapshot.json"
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    split_0050 = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "0050", "split", "2025-06-18"),
        "venue": "TWSE",
        "symbol": "0050",
        "action_type": "split",
        "effective_date": "2025-06-18",
        "previous_close": 188.65,
        "reference_price": 47.16,
        "quantity_factor": 4.0,
        "price_factor": 47.16 / 188.65,
        "capital_return": None,
        "cash_dividend": None,
        "halt_start": "2025-06-11",
        "resume_date": "2025-06-18",
        "adjustment_eligible": True,
        "available_time": "2025-06-10T10:00:00Z",
    }
    persist_verified_actions(ca_root, [split_0050])

    def ca_cli(*extra):
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(ca_probe_path),
                "--state-root",
                str(state_root),
                "--corporate-action-root",
                str(ca_root),
                *extra,
            ],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=25,
        )

    # Reject --persona-ids without --snapshot
    res_flag = ca_cli("--runtime-manager-url", "https://rm.invalid", "--telemetry-url", "https://tel.invalid",
                      "--persona-ids", persona_id)
    assert res_flag.returncode == 2

    # Invalid JSON snapshot -> exit 1
    bad_snap = tmp_path / "bad_snap.json"
    bad_snap.write_text("{bad", encoding="utf-8")
    res_bad_snap = ca_cli("--snapshot", str(bad_snap), "--as-of", "2025-06-18")
    out_bad_snap = json.loads(res_bad_snap.stdout)
    assert res_bad_snap.returncode == 1 and out_bad_snap["status"] == "failed"
    assert out_bad_snap["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_bad_snap["verification_boundary"]["hosted_acceptance_claim"] is False

    # Empty / before ex-date -> exit 77, non-blocking natural event wait
    res_pre = ca_cli("--snapshot", str(snapshot_path), "--as-of", "2025-06-10")
    out_pre = json.loads(res_pre.stdout)
    assert res_pre.returncode == 77
    assert out_pre["status"] == "pending"
    assert out_pre["code"] == "no_held_or_parked_corporate_action_event_yet"
    assert out_pre["input_source"] == "offline_snapshot_replay"
    assert out_pre["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is True
    assert out_pre["verification_boundary"]["operational_monitoring"]["data_source_unavailable"] is False
    assert out_pre["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_pre["verification_boundary"]["blocking"] is False

    # Missing or unreadable SQLite corporate-action store stays pending/77 with
    # natural_event_wait=False and data_source_unavailable=True (never treated as no-event wait)
    missing_ca_root = tmp_path / "missing_ca_store"
    missing_ca_root.mkdir(parents=True, exist_ok=True)
    corrupt_ca_root = tmp_path / "corrupt_ca_store"
    corrupt_db = corrupt_ca_root / "normalized" / "tw_corporate_action" / "actions.sqlite3"
    corrupt_db.parent.mkdir(parents=True, exist_ok=True)
    corrupt_db.write_bytes(b"not-a-sqlite-db")
    for label, store_root in (("missing_store", missing_ca_root), ("corrupt_sqlite", corrupt_ca_root)):
        res_store = subprocess.run(
            [
                sys.executable,
                "-I",
                str(ca_probe_path),
                "--state-root",
                str(state_root),
                "--corporate-action-root",
                str(store_root),
                "--snapshot",
                str(snapshot_path),
                "--as-of",
                "2025-06-18",
            ],
            env={"PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=25,
        )
        out_store = json.loads(res_store.stdout)
        assert res_store.returncode == 77, (label, out_store)
        assert out_store["status"] == "pending"
        assert out_store["code"] == "corporate_action_store_unavailable"
        assert out_store["input_source"] == "offline_snapshot_replay"
        assert out_store["verification_boundary"]["historical_verdict_preserved"] == "pending"
        assert out_store["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out_store["verification_boundary"]["blocking"] is False
        assert out_store["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is False
        assert out_store["verification_boundary"]["operational_monitoring"]["data_source_unavailable"] is True
        assert out_store["verification_boundary"]["not_applicable_reasons"] == ["corporate_action_store_unavailable"]

    # On ex-date before adjustment -> exit 1 (mismatch detected)
    res_mismatch = ca_cli("--snapshot", str(snapshot_path), "--as-of", "2025-06-18")
    out_mismatch = json.loads(res_mismatch.stdout)
    assert res_mismatch.returncode == 1 and out_mismatch["status"] == "failed"
    assert out_mismatch["verification_boundary"]["blocking"] is True
    assert out_mismatch["verification_boundary"]["hosted_acceptance_claim"] is False

    # Apply split and re-verify offline snapshot -> exit 0, hosted_acceptance_claim MUST stay False
    algo.ApplyCorporateAction(split_0050, as_of_session="2025-06-18", applied_at="2025-06-18T01:00:00Z")
    res_ok = ca_cli("--snapshot", str(snapshot_path), "--as-of", "2025-06-18", "--persona-ids", persona_id)
    out_ok = json.loads(res_ok.stdout)
    assert res_ok.returncode == 0, out_ok
    assert out_ok["status"] == "passed"
    assert out_ok["input_source"] == "offline_snapshot_replay"
    assert out_ok["accounts"][0]["applied_corporate_action_ids"] == [split_0050["action_id"]]
    assert out_ok["parked_decisions"][0]["converted_quantity"] == 4000.0
    assert out_ok["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_ok["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_ok["verification_boundary"]["blocking"] is False


def test_corporate_action_probe_requires_pinned_valid_as_of_for_deterministic_replay(
    tmp_path, monkeypatch, capsys
):
    """Regression: --snapshot deterministic replay must pin & validate cutoff date (no wall-clock drift)."""
    from datetime import datetime as real_datetime, timezone as real_tz
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm,
        paper_account_identity,
        paper_account_state_filename,
    )
    from services.source_ingestion.corporate_action_reader import (
        DATASET,
        action_id,
        persist_verified_actions,
    )

    ca_probe_path = ROOT / "probes/paper-corporate-action-quantity"
    loader = SourceFileLoader("paper_ca_probe_asof_regression", str(ca_probe_path))
    spec = spec_from_loader(loader.name, loader)
    ca_mod = module_from_spec(spec)
    loader.exec_module(ca_mod)

    ca_root = tmp_path / "market_data_store"
    state_root = tmp_path / "ledgers"
    state_root.mkdir(parents=True, exist_ok=True)
    persona_id = "persona-2448c7053e33ea48da47"
    binding = {
        "binding_id": "rb-ca-pin",
        "runtime_binding_id": "rb-ca-pin",
        "runtime_id": "rt-ca-pin",
        "capital_pool_id": "pool-ca-pin",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "deployment_stage": "paper",
        "status": "active",
        "persona_id": persona_id,
        "metadata": {"tenant_id": "default", "persona_id": persona_id},
    }
    identity = paper_account_identity(binding)
    ledger_path = state_root / paper_account_state_filename(binding)
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
    algo._paper_account = identity
    algo._binding_lineage = [binding["binding_id"]]
    algo.BindPerformanceBinding(binding["binding_id"])
    algo._commit_fill(
        "0050.TW",
        next_quantity=1000.0,
        next_cash=1_000_000.0 - 188_650.0,
        execution_price=188.65,
        price_as_of="2025-06-10T01:05:00Z",
        filled_at="2025-06-10T01:05:00Z",
    )
    algo._ledger_started_at = "2025-06-10T01:00:00Z"
    algo._first_fill_at = "2025-06-10T01:05:00Z"
    algo._last_fill_at = "2025-06-10T01:05:00Z"
    algo._persist_state()

    split_0050 = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "0050", "split", "2025-06-18"),
        "venue": "TWSE",
        "symbol": "0050",
        "action_type": "split",
        "effective_date": "2025-06-18",
        "previous_close": 188.65,
        "reference_price": 47.16,
        "quantity_factor": 4.0,
        "price_factor": 47.16 / 188.65,
        "capital_return": None,
        "cash_dividend": None,
        "halt_start": "2025-06-11",
        "resume_date": "2025-06-18",
        "adjustment_eligible": True,
        "available_time": "2025-06-10T10:00:00Z",
    }
    persist_verified_actions(ca_root, [split_0050])
    algo.ApplyCorporateAction(split_0050, as_of_session="2025-06-18", applied_at="2025-06-18T01:00:00Z")

    snapshot = {
        "bindings": [binding],
        "histories": {
            binding["runtime_id"]: {
                "complete": True,
                "initial_cash": 1_000_000.0,
                "events": [{
                    "event_id": "f-ca-pin-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2025-06-10T01:05:00Z",
                    "tenant_id": "default",
                    "runtime_id": binding["runtime_id"],
                    "capital_pool_id": binding["capital_pool_id"],
                    "binding_id": binding["binding_id"],
                    "runtime_binding_id": binding["binding_id"],
                    "deployment_stage": "paper",
                    "metrics": {
                        "fill_quantity": 1000.0,
                        "fill_price": 188.65,
                        "action": "BUY",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "0050.TW",
                        "kind": "cash_share",
                        "ledger_committed": True,
                        "ledger_fill_count": 1,
                        "fee": 0.0,
                        "tax": 0.0,
                        "paper_account": identity,
                    },
                }],
            }
        },
        "parked_decisions": {
            binding["binding_id"]: [{
                "decision_id": "dec-ca-pin-1",
                "pending": {
                    "symbol": "0050.TW",
                    "plan": {"decision_day": "2025-06-10", "target_day": "2025-06-18"},
                    "decision_out": {"action": "BUY", "quantity": 1000},
                },
                "settled": {
                    "status": "released",
                    "original_quantity": 1000,
                    "converted_quantity": 4000,
                },
            }]
        },
    }
    unpinned_path = tmp_path / "ca_unpinned.json"
    unpinned_path.write_text(json.dumps(snapshot), encoding="utf-8")

    pinned_snapshot = dict(snapshot, as_of_session="2025-06-18")
    pinned_path = tmp_path / "ca_pinned.json"
    pinned_path.write_text(json.dumps(pinned_snapshot), encoding="utf-8")

    clock = {"now": real_datetime(2026, 12, 21, 0, 0, 0, tzinfo=real_tz.utc)}

    class _FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"] if tz is None else clock["now"].astimezone(tz)

    monkeypatch.setattr(ca_mod, "datetime", _FakeDatetime)

    def call_main(*extra):
        rc = ca_mod.main([
            "--state-root", str(state_root),
            "--corporate-action-root", str(ca_root),
            *extra,
        ])
        out = json.loads(capsys.readouterr().out)
        return rc, out

    # Unpinned --snapshot (no --as-of, no snapshot.as_of_session) must fail closed on BOTH clocks
    # and never claim deterministic_replay.
    for fake_now in (
        real_datetime(2026, 12, 21, 0, 0, 0, tzinfo=real_tz.utc),
        real_datetime(2027, 9, 1, 0, 0, 0, tzinfo=real_tz.utc),
    ):
        clock["now"] = fake_now
        rc, out = call_main("--snapshot", str(unpinned_path))
        assert rc == 1, (fake_now, out)
        assert out["status"] == "failed"
        assert out["code"] == "paper_corporate_action_probe_as_of_required"
        assert out["input_source"] == "offline_snapshot_replay"
        assert out["verification_boundary"]["evidence_mode"] == "unpinned_snapshot"
        assert out["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out["verification_boundary"]["blocking"] is True

    # Invalid --as-of values and invalid snapshot.as_of_session must fail closed.
    for bad_as_of in ("2025-6-18", "2025-06-99", "not-a-date", "2025-06-18extra"):
        rc, out = call_main("--snapshot", str(unpinned_path), "--as-of", bad_as_of)
        assert rc == 1, (bad_as_of, out)
        assert out["status"] == "failed"
        assert out["code"] == "paper_corporate_action_probe_invalid_as_of"
        assert out["input_source"] == "offline_snapshot_replay"
        assert out["verification_boundary"]["evidence_mode"] == "unpinned_snapshot"
        assert out["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out["verification_boundary"]["blocking"] is True

        bad_snap_path = tmp_path / "ca_bad_asof.json"
        bad_snap_path.write_text(json.dumps(dict(snapshot, as_of_session=bad_as_of)), encoding="utf-8")
        rc_s, out_s = call_main("--snapshot", str(bad_snap_path))
        assert rc_s == 1, (bad_as_of, out_s)
        assert out_s["status"] == "failed"
        assert out_s["code"] == "paper_corporate_action_probe_invalid_as_of"
        assert out_s["input_source"] == "offline_snapshot_replay"
        assert out_s["verification_boundary"]["evidence_mode"] == "unpinned_snapshot"
        assert out_s["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out_s["verification_boundary"]["blocking"] is True

    # Explicit --as-of 2025-06-18 and snapshot-pinned as_of_session=2025-06-18 are clock-invariant.
    for fake_now in (
        real_datetime(2026, 12, 21, 0, 0, 0, tzinfo=real_tz.utc),
        real_datetime(2027, 9, 1, 0, 0, 0, tzinfo=real_tz.utc),
    ):
        clock["now"] = fake_now
        rc_cli, out_cli = call_main("--snapshot", str(unpinned_path), "--as-of", "2025-06-18")
        assert rc_cli == 0, (fake_now, out_cli)
        assert out_cli["status"] == "passed"
        assert out_cli["as_of_session"] == "2025-06-18"
        assert out_cli["verification_boundary"]["evidence_mode"] == "deterministic_replay"
        assert out_cli["verification_boundary"]["hosted_acceptance_claim"] is False

        rc_snap, out_snap = call_main("--snapshot", str(pinned_path))
        assert rc_snap == 0, (fake_now, out_snap)
        assert out_snap["status"] == "passed"
        assert out_snap["as_of_session"] == "2025-06-18"
        assert out_snap["verification_boundary"]["evidence_mode"] == "deterministic_replay"
        assert out_snap["verification_boundary"]["hosted_acceptance_claim"] is False

    # Direct audit(..., evidence_mode="deterministic_replay") without cutoff also fails closed.
    rc_direct, out_direct = ca_mod.audit(
        snapshot, state_root, ca_root, evidence_mode="deterministic_replay"
    )
    assert rc_direct == 1
    assert out_direct["status"] == "failed"
    assert out_direct["code"] == "paper_corporate_action_probe_as_of_required"
    assert out_direct["verification_boundary"]["evidence_mode"] == "unpinned_snapshot"
    assert out_direct["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_direct["verification_boundary"]["blocking"] is True

    # Hosted mode keeps existing wall-clock behavior when --as-of is omitted.
    monkeypatch.setattr(ca_mod, "_owner_snapshot", lambda *a, **kw: snapshot)
    clock["now"] = real_datetime(2026, 12, 21, 0, 0, 0, tzinfo=real_tz.utc)
    rc_h1, out_h1 = call_main("--runtime-manager-url", "https://rm.invalid", "--telemetry-url", "https://tel.invalid")
    assert rc_h1 == 0 and out_h1["status"] == "passed"
    assert out_h1["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert out_h1["verification_boundary"]["hosted_acceptance_claim"] is True

    clock["now"] = real_datetime(2027, 9, 1, 0, 0, 0, tzinfo=real_tz.utc)
    rc_h2, out_h2 = call_main("--runtime-manager-url", "https://rm.invalid", "--telemetry-url", "https://tel.invalid")
    assert rc_h2 == 77 and out_h2["status"] == "pending"
    assert out_h2["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert out_h2["verification_boundary"]["hosted_acceptance_claim"] is False


@pytest.fixture
def corporate_action_inputs(tmp_path, monkeypatch):
    from datetime import datetime as real_datetime, timezone as real_tz
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    import services.execution.lean_runtime.paper_runtime as paper_runtime_mod
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm,
        paper_account_identity,
        paper_account_state_filename,
    )
    from services.source_ingestion.corporate_action_reader import (
        DATASET,
        action_id,
        persist_verified_actions,
    )

    ca_probe_path = ROOT / "probes/paper-corporate-action-quantity"
    loader = SourceFileLoader("paper_ca_probe_blank_snapshot_regression", str(ca_probe_path))
    spec = spec_from_loader(loader.name, loader)
    ca_mod = module_from_spec(spec)
    loader.exec_module(ca_mod)

    ca_root = tmp_path / "market_data_store"
    state_root = tmp_path / "ledgers"
    state_root.mkdir(parents=True, exist_ok=True)
    persona_id = "persona-2448c7053e33ea48da47"
    binding = {
        "binding_id": "rb-ca-blank",
        "runtime_binding_id": "rb-ca-blank",
        "runtime_id": "rt-ca-blank",
        "capital_pool_id": "pool-ca-blank",
        "tenant_id": "default",
        "deployment_mode": "paper",
        "deployment_stage": "paper",
        "status": "active",
        "persona_id": persona_id,
        "metadata": {"tenant_id": "default", "persona_id": persona_id},
    }
    identity = paper_account_identity(binding)
    ledger_path = state_root / paper_account_state_filename(binding)
    algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
    algo._paper_account = identity
    algo._binding_lineage = [binding["binding_id"]]
    algo.BindPerformanceBinding(binding["binding_id"])
    algo._commit_fill(
        "0050.TW",
        next_quantity=1000.0,
        next_cash=1_000_000.0 - 188_650.0,
        execution_price=188.65,
        price_as_of="2025-06-10T01:05:00Z",
        filled_at="2025-06-10T01:05:00Z",
    )
    algo._ledger_started_at = "2025-06-10T01:00:00Z"
    algo._first_fill_at = "2025-06-10T01:05:00Z"
    algo._last_fill_at = "2025-06-10T01:05:00Z"
    algo._persist_state()

    split_0050 = {
        "dataset": DATASET,
        "action_id": action_id("TWSE", "0050", "split", "2025-06-18"),
        "venue": "TWSE",
        "symbol": "0050",
        "action_type": "split",
        "effective_date": "2025-06-18",
        "previous_close": 188.65,
        "reference_price": 47.16,
        "quantity_factor": 4.0,
        "price_factor": 47.16 / 188.65,
        "capital_return": None,
        "cash_dividend": None,
        "halt_start": "2025-06-11",
        "resume_date": "2025-06-18",
        "adjustment_eligible": True,
        "available_time": "2025-06-10T10:00:00Z",
    }
    persist_verified_actions(ca_root, [split_0050])
    algo.ApplyCorporateAction(split_0050, as_of_session="2025-06-18", applied_at="2025-06-18T01:00:00Z")

    snapshot = {
        "bindings": [binding],
        "histories": {
            binding["runtime_id"]: {
                "complete": True,
                "initial_cash": 1_000_000.0,
                "events": [{
                    "event_id": "f-ca-blank-1",
                    "event_type": "paper_fill_simulated",
                    "created_at": "2025-06-10T01:05:00Z",
                    "tenant_id": "default",
                    "runtime_id": binding["runtime_id"],
                    "capital_pool_id": binding["capital_pool_id"],
                    "binding_id": binding["binding_id"],
                    "runtime_binding_id": binding["binding_id"],
                    "deployment_stage": "paper",
                    "metrics": {
                        "fill_quantity": 1000.0,
                        "fill_price": 188.65,
                        "action": "BUY",
                        "submitted_to_broker": False,
                    },
                    "metadata": {
                        "symbol": "0050.TW",
                        "kind": "cash_share",
                        "ledger_committed": True,
                        "ledger_fill_count": 1,
                        "fee": 0.0,
                        "tax": 0.0,
                        "paper_account": identity,
                    },
                }],
            }
        },
        "parked_decisions": {},
    }
    snapshot_path = tmp_path / "ca_valid.json"
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    fixed_now = real_datetime(2026, 12, 21, 0, 0, 0, tzinfo=real_tz.utc)

    class _FakeDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(ca_mod, "datetime", _FakeDatetime)
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "https://rm.invalid")
    monkeypatch.setenv("PANTHEON_TELEMETRY_URL", "https://tel.invalid")
    monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_ROOT", str(state_root))
    monkeypatch.delenv("SIGNAL_STORE_URL", raising=False)
    monkeypatch.setattr(paper_runtime_mod, "resolve_corporate_action_store_root", lambda: ca_root)
    return ca_mod, ca_root, snapshot_path, snapshot


def test_corporate_action_probe_rejects_explicit_blank_snapshot_under_populated_env(
    corporate_action_inputs, monkeypatch, capsys
):
    """Regression: explicit blank --snapshot must fail closed before any owner reads."""
    ca_mod, ca_root, snapshot_path, _ = corporate_action_inputs

    def _forbid_http(*_args, **_kwargs):
        raise AssertionError("unexpected real HTTP")

    monkeypatch.setattr(ca_mod.urllib.request, "urlopen", _forbid_http)

    owner_reads = []

    def _forbid_owner_json(url, _token, _tenant):
        owner_reads.append(url)
        raise AssertionError(f"unexpected owner URL: {url}")

    monkeypatch.setattr(ca_mod, "_owner_json", _forbid_owner_json)

    def call_main(argv):
        rc = ca_mod.main(argv)
        out = json.loads(capsys.readouterr().out)
        return rc, out

    blank_forms = (
        ("--snapshot", ""),
        ("--snapshot=",),
        ("--snapshot", "   "),
        ("--snapshot=   ",),
    )
    for with_cutoff in (False, True):
        cutoff_args = ["--as-of", "2025-06-18"] if with_cutoff else []
        expected_mode = "deterministic_replay" if with_cutoff else "unpinned_snapshot"
        for blank_args in blank_forms:
            owner_reads.clear()
            rc, out = call_main(["--corporate-action-root", str(ca_root), *blank_args, *cutoff_args])
            assert rc == 1, (blank_args, with_cutoff, out)
            assert owner_reads == [], (blank_args, with_cutoff, owner_reads)
            assert out["status"] == "failed"
            assert out["code"] == "paper_corporate_action_probe_invalid_snapshot"
            assert out["input_source"] == "offline_snapshot_replay"
            assert out["verification_boundary"]["evidence_mode"] == expected_mode
            assert out["verification_boundary"]["hosted_acceptance_claim"] is False
            assert out["verification_boundary"]["blocking"] is True

    # Conflicting --snapshot "" with --flag=val owner URL fails with exit 2 and zero reads.
    owner_reads.clear()
    with pytest.raises(SystemExit) as exc_info:
        ca_mod.main([
            "--corporate-action-root", str(ca_root),
            "--snapshot", "",
            "--runtime-manager-url=https://rm.invalid",
        ])
    assert exc_info.value.code == 2
    assert owner_reads == []
    capsys.readouterr()

    # Valid --snapshot under the same populated env makes zero owner reads and stays non-hosted.
    owner_reads.clear()
    rc_valid, out_valid = call_main([
        "--corporate-action-root", str(ca_root),
        "--snapshot", str(snapshot_path),
        "--as-of", "2025-06-18",
    ])
    assert rc_valid == 0, out_valid
    assert owner_reads == []
    assert out_valid["status"] == "passed"
    assert out_valid["input_source"] == "offline_snapshot_replay"
    assert out_valid["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_valid["verification_boundary"]["hosted_acceptance_claim"] is False


def test_corporate_action_probe_with_strict_runtime_manager(corporate_action_inputs, monkeypatch, capsys):
    from test_paper_ledger_published_positions import strict_owner_reads

    ca_mod, ca_root, _, snapshot = corporate_action_inputs
    binding = snapshot["bindings"][0]
    history_url = (f"https://tel.invalid/api/telemetry/paper-accounts/{binding['runtime_id']}"
                   f"/history?binding_id={binding['binding_id']}")
    owner_reads = strict_owner_reads(
        monkeypatch, binding["tenant_id"], snapshot["bindings"], history_url,
        snapshot["histories"][binding["runtime_id"]],
    )
    expected_reads = ["https://rm.invalid/api/runtime-bindings", history_url]

    def call_main(argv):
        rc = ca_mod.main(argv)
        return rc, json.loads(capsys.readouterr().out)

    # Omitted --snapshot preserves hosted_live behavior with flags.
    rc_hosted_flags, out_hosted_flags = call_main(["--corporate-action-root", str(ca_root)])
    assert rc_hosted_flags == 0, out_hosted_flags
    assert owner_reads == expected_reads
    assert out_hosted_flags["status"] == "passed"
    assert "input_source" not in out_hosted_flags
    assert out_hosted_flags["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert out_hosted_flags["verification_boundary"]["hosted_acceptance_claim"] is True

    # Omitted --snapshot preserves hosted_live no-flag path (argv=[]).
    owner_reads.clear()
    rc_hosted_noflag, out_hosted_noflag = call_main([])
    assert rc_hosted_noflag == 0, out_hosted_noflag
    assert owner_reads == expected_reads
    assert out_hosted_noflag["status"] == "passed"
    assert "input_source" not in out_hosted_noflag
    assert out_hosted_noflag["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert out_hosted_noflag["verification_boundary"]["hosted_acceptance_claim"] is True

    owner_reads.clear()
    monkeypatch.delenv("PANTHEON_RUNTIME_JWT_SECRET")
    rc, out = call_main([])
    assert rc == 1 and out["code"] == "paper_corporate_action_probe_audit_failed"
    assert owner_reads == []
