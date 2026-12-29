"""Hosted-shape regressions and falsification; component examples are not hosted proof."""
from __future__ import annotations

import copy
import importlib.machinery
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import meeting_action_followthrough as maf

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "docs/deployment/evidence/MEETING-ACTION-PROOF-OWNER-READ-20261130/hosted-shapes.redacted.json"
M1, M2 = "mtg-9857b34f04dac356", "mtg-component-m2"
TID = "rt-action-2062525f1f69efb40a3dee02571203bc"
PID = "ooda-persona-4abbfbdd50fe623b5cf988bb25dd21529bc688e489986af7a7c1deb715fa14b0"
RPID = "ooda-component-subsequent-result"
SCOPE = ("tenant-dev", "MT-1", "pool:persona-6507750312870d03a241")
MP, TP, PP = maf.MEETING_PATH.format(M1), maf.TICKET_PATH.format(TID), maf.PACKET_PATH.format(PID)
RPP = maf.PACKET_PATH.format(RPID)
PROBE_PATH = ROOT / "acceptance/probes/meeting-action-followthrough"
loader = importlib.machinery.SourceFileLoader("meeting_owner_probe", str(PROBE_PATH))
probe = types.ModuleType(loader.name)
probe.__file__ = str(PROBE_PATH)
loader.exec_module(probe)


def hosted():
    return json.loads(FIXTURE.read_text())


def fetch(docs):
    def get(path):
        body = docs.get(path)
        if body is None or body.get("http_error"):
            raise RuntimeError("http_" + str((body or {}).get("http_error", 404)))
        return copy.deepcopy(body)
    return get


def run(docs, m2=None):
    return maf.check_chain(fetch(docs), M1, m2, expected_scope=SCOPE, packet_ids=[PID] + ([RPID] if RPP in docs else []))


def test_real_m1_checked_without_m2_and_reports_actual_open_ticket_and_rejected_cycle():
    d = hosted()["operator"]
    assert "tenant_id" not in d[MP]["data"] and "meeting_series" not in d[MP]["data"]
    assert "prior_action_evidence" not in d[MP]["data"]
    result = run(d)
    assert result["pending"] and not result["passed"] and result["m1_valid"]
    assert result["failed"] == [] and result["unavailable"] == []
    assert result["tickets"] == [{"ticket_id": TID, "state": "open", "owner": "persona-6507750312870d03a241",
                                  "assignee_kind": "persona", "revision": 0, "submitted": False, "accepted": False}]
    assert result["cycles"][0]["decision_states"] == ["rejected"]
    assert len(result["pending_observations"]) == 6
    assert result["result_use"][0]["status"] == "not_yet_observed"


@pytest.mark.parametrize("change,expected", [
    (lambda d: d[TP].update(tenant_id="other"), "ticket_wrong_tenant"),
    (lambda d: d[TP]["meeting_action"].update(subject_ref="other"), "ticket_wrong_series"),
    (lambda d: d[TP]["meeting_action"].update(meeting_id="other"), "ticket_wrong_meeting"),
    (lambda d: d[TP].update(owner="other"), "ticket_owner_mismatch"),
    (lambda d: d[MP]["data"].update(series_subject_ref="other"), "m1_series_or_identity_mismatch"),
    (lambda d: d[MP]["data"].update(case_file_items=[]), "recorded_source_unresolved"),
    (lambda d: d[MP]["data"]["actions"][0].update(source_action_id="other"), "ticket_origin_identity_mismatch"),
    (lambda d: d["/bff/me"]["data"].update(tenant_id="other"), "authenticated_operator_or_tenant_mismatch"),
    (lambda d: d["/bff/me"]["data"].update(roles=["viewer"]), "authenticated_operator_or_tenant_mismatch"),
    (lambda d: d[PP]["data"].update(tenant_id="other"), "cycle_scope_mismatch"),
])
def test_invalid_m1_fails_even_when_m2_is_absent(change, expected):
    d = hosted()["operator"]
    change(d)
    r = run(d)
    assert not r["passed"] and not r["pending"] and any(x.startswith(expected) for x in r["failed"])


def note(ticket, nid, actor):
    # Research's actual digest and detail projection, using synthetic component content.
    payload = {"id": nid, "note_id": nid, "title": "Component report", "body": "Measured component result",
               "source_refs": [], "_meeting_binding": {"tenant_id": SCOPE[0], "ticket_id": TID, "actor_id": actor}}
    checksum = maf._digest(payload)
    ticket["evidence_notes"].append({k: payload[k] for k in ("note_id", "title", "body", "source_refs")}
                                  | payload["_meeting_binding"] | {"checksum": checksum})
    return {"kind": "research_note", "artifact_id": nid, "tenant_id": SCOPE[0], "checksum": checksum}


def submission_review_chain():
    """The original counterexample: submission + M2, with no later result use."""
    d = hosted()["operator"]
    t, m1, p = d[TP], d[MP]["data"], d[PP]["data"]
    human = "human-component"
    h = note(t, "note-input", human)
    n = note(t, "note-result", "persona-pool-cycle")
    req = {"human_actor_id": human, "reason": "A specific supplement", "requested_at": "2026-11-26T09:00:00Z"}
    supplied = {"provided_by": human, "evidence_refs": [h], "provided_at": "2026-11-26T09:01:00Z"}
    decision = {"decision": "accept", "reason": "Criterion met", "review_source": M2,
                "reviewed_by": "consultation-svc", "submission_revision": 3,
                "reviewed_at": "2026-11-27T10:09:00Z"}
    t.update(action_state="accepted", revision=4, evidence_refs=[n], input_request=req,
             human_input=supplied, review_decision=decision)
    t["lifecycle_history"] += [
        {"action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 1, "input_request": req},
        {"action": "provide_input", "transitioned_by": human, "revision": 2, "human_input": supplied},
        {"action": "submit", "transitioned_by": "persona-pool-cycle", "accountable_owner": t["owner"],
         "revision": 3, "evidence_refs": [n], "idempotency_key": "component-command", "transitioned_at": "2026-11-26T09:03:00Z"},
        {"action": "accept", "transitioned_by": "consultation-svc", "revision": 4, "review_decision": decision,
         "evidence_refs": [n], "transitioned_at": decision["reviewed_at"]}]
    m2 = copy.deepcopy(m1)
    m2.update(meeting_id=M2, created_at="2026-11-27T10:00:00Z", closed_at="2026-11-27T10:10:00Z",
              actions=[], prior_actions=[{"action_id": TID, "meeting_id": M1, "owner": t["owner"],
                                         "state": "submitted",
                                         "revision": 3, "evidence_refs": [n], "evidence_available": True}],
              prior_action_reviews=[{"action_id": TID, "decision": "accept", "reason": "Criterion met"}])
    d[maf.MEETING_PATH.format(M2)] = {"data": m2}
    c = p["persona_cycle"]
    c["decisions"][0]["status"] = "submitted"
    # The public case-file projection is the normal UI read, not an invented evidence field.
    case = p["case_file_view"]["case_files"][0]
    c["decisions"][0].update(case_file_id=case["case_file_id"], case_file_digest=case["digest"])
    tool = c["tool_use"]
    c["meeting_action_attempts"] = [{"ticket_id": TID, "tenant_id": SCOPE[0], "persona_id": t["owner"],
        "packet_id": PID, "run_id": tool["run_id"], "run_ref": tool["run_ref"],
        "command": {"action": "submit", "expected_revision": 2, "idempotency_key": "component-command"},
        "result": {"status": "submitted", "ticket_id": TID, "packet_id": PID, "delivered_by": t["owner"],
                   "run_id": tool["run_id"], "run_ref": tool["run_ref"], "revision": 3,
                   "owner_state": "submitted", "evidence_refs": [n]}}]
    return d


def component_chain():
    """Complete component example using the actual safe DTO; never hosted proof."""
    d = submission_review_chain()
    t = d[TP]
    p = copy.deepcopy(d[PP]["data"])
    p.update(packet_id=RPID, created_at="2026-11-28T10:00:00Z", updated_at="2026-11-28T10:01:00Z")
    row = {"ticket_id": TID, "action_id": TID, "revision": 4, "state": "accepted",
           "review_status": "accepted", "accepted": True, "owner": t["owner"], "assignee": t["owner"],
           "assignee_kind": "persona", "meeting_id": M1, "meeting_type": SCOPE[1], "subject_ref": SCOPE[2],
           "deliverable": t["meeting_action"]["deliverable"],
           "acceptance_criterion": t["meeting_action"]["acceptance_criterion"],
           "review_decision": copy.deepcopy(t["review_decision"]), "evidence_refs": copy.deepcopy(t["evidence_refs"])}
    p["persona_cycle"].update(meeting_action_attempts=[], failure_reason=None,
        observe_bundle={"tenant_id": SCOPE[0], "persona_id": t["owner"],
                        "meeting_actions": {"status": "observed", "runnable": [], "verified_results": [row]}})
    item_id = "facts:meeting_action_result:" + TID
    # These are exactly the public projection fields, not raw subject_fields.
    case = {"case_file_id": "casefile-component-result", "digest": "component-result-digest",
            "persona_id": t["owner"], "groups": {"facts": {"items": [{
                "item_id": item_id, "kind": "meeting_action_result", "excerpt": "Component result",
                "source_id": TID, "source_owner": "research-svc", "retrieval_mode": "owner_link"}]}},
            "private_items_withheld": 0}
    p["case_file_view"] = {"status": "ok", "case_files": [case]}
    p["persona_cycle"]["decisions"] = [{"kind": "no_action", "status": "no_action",
        "case_file_id": case["case_file_id"], "case_file_digest": case["digest"],
        "cited_case_file_item_ids": [item_id]}]
    d[RPP] = {"data": p}
    return d


def test_complete_contract_example_passes_only_as_component_validation():
    r = run(component_chain(), M2)
    assert r["passed"], r
    assert r["tickets"][0]["submitter"] != r["tickets"][0]["verifier"]
    assert r["next_meeting"]["decision_answered"] == [TID]
    assert r["result_use"] == [{"ticket_id": TID, "status": "used", "observed_packets": [RPID], "used_packets": [RPID]}]


@pytest.mark.parametrize("collision", [False, True])
def test_next_meeting_compares_new_work_with_original_identity_alongside_valid_return(collision):
    d = submission_review_chain()
    m1, m2, original = d[MP]["data"], d[maf.MEETING_PATH.format(M2)]["data"], d[TP]
    m2["case_file_items"] = copy.deepcopy(m1["case_file_items"])
    # The original owner really returned its submitted revision. That alone
    # must never conceal a second ticket created from the original identity.
    original["action_state"] = "returned"
    original["review_decision"]["decision"] = "return"
    original["lifecycle_history"][-1]["action"] = "return"
    original["lifecycle_history"][-1]["review_decision"]["decision"] = "return"
    m2["prior_action_reviews"][0]["decision"] = "return"
    sources = ["independent-work"] + ([TID] if collision else [])
    m2["actions"] = []
    for source in sources:
        aid = "rt-action-" + maf._digest([SCOPE[0], M2, source])[:32]
        action = {**copy.deepcopy(m1["actions"][0]), "source_action_id": source,
                  "action_id": aid, "ticket_id": aid}
        ticket = {**copy.deepcopy(original), "ticket_id": aid, "action_id": aid,
                  "action_state": "open", "revision": 0, "lifecycle_history": [],
                  "review_decision": None, "evidence_refs": [], "evidence_notes": [],
                  "meeting_action": {**original["meeting_action"], "meeting_id": M2, "source_action_id": source}}
        d[maf.TICKET_PATH.format(aid)] = ticket
        m2["actions"].append(action)
    unavailable = []
    result, fails = maf.check_next_meeting([original], m1, m2, unavailable, fetch(d))
    assert unavailable == [] and result["decision_answered"] == [TID]
    assert result["new_work"][0]["status"] == "independent"
    if collision:
        assert len(fails) == 1 and fails[0].startswith("m2_new_action_reuses_original_ticket:")
        assert result["new_work"][1]["status"] == "original_identity_collision"
    else:
        assert fails == []
    d[maf.TICKET_PATH.format(m2["actions"][0]["action_id"])]["tenant_id"] = "foreign"
    assert any(f.startswith("ticket_wrong_tenant:") for f in
               maf.check_next_meeting([original], m1, m2, [], fetch(d))[1])


def test_original_single_packet_submission_and_m2_counterexample_stays_pending():
    r = run(submission_review_chain(), M2)
    assert r["pending"] and not r["passed"] and r["failed"] == [] and r["unavailable"] == []
    assert r["pending_observations"] == [f"subsequent_persona_decision_using_reviewed_result:{TID}"]
    assert r["result_use"][0]["status"] == "not_yet_observed"


@pytest.mark.parametrize("change", [
    lambda p: p["persona_cycle"].update(decisions=[]),
    lambda p: p["persona_cycle"]["decisions"][0].update(cited_case_file_item_ids=["facts:meeting_action_ticket:" + TID]),
    lambda p: p["persona_cycle"]["decisions"][0].update(status="rejected"),
])
def test_observed_result_without_qualifying_decision_is_distinct_and_pending(change):
    d = component_chain()
    change(d[RPP]["data"])
    r = run(d, M2)
    assert r["pending"] and r["result_use"][0]["status"] == "observed_but_not_used", r


@pytest.mark.parametrize("field,value,expected", [
    ("subject_ref", "pool:other", "result_scope_mismatch"),
    ("meeting_type", "MT-2", "result_scope_mismatch"),
    ("meeting_id", M2, "result_scope_mismatch"),
    ("owner", "other", "result_scope_mismatch"),
    ("revision", 3, "result_review_or_evidence_unbound"),
    ("review_decision", {}, "result_review_or_evidence_unbound"),
    ("evidence_refs", [], "result_review_or_evidence_unbound"),
])
def test_later_result_must_bind_original_scope_review_revision_and_evidence(field, value, expected):
    d = component_chain()
    d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0][field] = value
    r = run(d, M2)
    assert not r["passed"] and any(x.startswith(expected) for x in r["failed"]), r


@pytest.mark.parametrize("change", [
    lambda p: p["persona_cycle"]["decisions"][0].update(case_file_digest="wrong"),
    lambda p: p["persona_cycle"]["decisions"][0].update(case_file_id="wrong"),
    lambda p: p["case_file_view"]["case_files"][0]["groups"]["facts"].update(items=[]),
    lambda p: p["case_file_view"]["case_files"].insert(0, {"case_file_id": "another-case", "digest": "other",
                "persona_id": SCOPE[2].split(":", 1)[1], "groups": {}})
        or p["persona_cycle"]["decisions"][0].update(case_file_id="another-case", case_file_digest="other"),
])
def test_result_citation_must_resolve_in_its_own_case_and_digest(change):
    d = component_chain()
    change(d[RPP]["data"])
    r = run(d, M2)
    assert not r["passed"] and any(x.startswith("Persona:case_file_view.decision_") for x in r["unavailable"]), r


def test_reused_submission_packet_cannot_count_as_later_result_decision():
    d = component_chain()
    p = d[PP]["data"]
    later = d.pop(RPP)["data"]
    p.update(created_at=later["created_at"], case_file_view=later["case_file_view"])
    p["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"] = later["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"]
    # Retain the valid submission decision/case as well as the later-result citation.
    p["case_file_view"]["case_files"] += hosted()["operator"][PP]["data"]["case_file_view"]["case_files"]
    p["persona_cycle"]["decisions"] += later["persona_cycle"]["decisions"]
    r = run(d, M2)
    assert not r["passed"] and f"result_decision_not_subsequent:{TID}:{PID}" in r["failed"], r


@pytest.mark.parametrize("when", ["2026-11-27T10:08:00Z", "2026-11-27T10:09:00Z", "2026-11-27T10:10:00Z"])
def test_result_packet_must_start_after_review_and_m2_close(when):
    d = component_chain()
    d[RPP]["data"]["created_at"] = when
    assert f"result_decision_not_subsequent:{TID}:{RPID}" in run(d, M2)["failed"]


@pytest.mark.parametrize("change,expected", [
    (lambda p: p.update(tenant_id="other"), "cycle_scope_mismatch"),
    (lambda p: p["persona_cycle"]["observe_bundle"].update(tenant_id="other"), "cycle_scope_mismatch"),
    (lambda p: p["persona_cycle"]["observe_bundle"].update(persona_id="other"), "result_scope_mismatch"),
    (lambda p: p.update(persona_ids=["other"]), "result_scope_mismatch"),
    (lambda p: p["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]["evidence_refs"][0].update(checksum="other"), "result_review_or_evidence_unbound"),
])
def test_result_packet_tenant_persona_and_source_digest_cannot_be_substituted(change, expected):
    d = component_chain()
    change(d[RPP]["data"])
    r = run(d, M2)
    assert not r["passed"] and any(x.startswith(expected) for x in r["failed"]), r


def test_unreviewed_result_is_observation_and_cannot_discharge_reviewed_use():
    d = component_chain()
    row = d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]
    row.update(state="submitted", review_status="submitted", accepted=False, revision=3)
    r = run(d, M2)
    assert r["pending"] and r["result_use"][0]["status"] == "observed_unreviewed"


def test_later_timestamp_without_result_or_missing_later_packet_stays_nonzero():
    d = component_chain()
    d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"] = []
    r = run(d, M2)
    assert r["pending"] and r["result_use"][0]["status"] == "not_yet_observed"
    d[RPP] = {"http_error": 404}
    r = run(d, M2)
    assert r["verdict"] == "unavailable" and not r["passed"]
    assert f"Persona:packet:{RPID}:http_404" in r["unavailable"]


def test_missing_recorded_result_order_names_owner_and_stays_unavailable():
    d = component_chain()
    d[TP]["lifecycle_history"][-1].pop("transitioned_at")
    r = run(d, M2)
    assert not r["passed"] and f"Research/Persona/Consultation:result_event_order:{TID}:{RPID}" in r["unavailable"]


def test_failed_cycle_result_citation_does_not_count_as_use():
    d = component_chain()
    d[RPP]["data"]["persona_cycle"]["failure_reason"] = "agent_turn_unavailable"
    r = run(d, M2)
    assert r["pending"] and r["result_use"][0]["status"] == "observed_but_not_used"


@pytest.mark.parametrize("change,expected", [
    (lambda d: d[TP]["evidence_notes"][-1].update(body="changed"), "evidence_unresolved"),
    (lambda d: d[TP]["evidence_notes"][-1].update(actor_id="other"), "evidence_unresolved"),
    (lambda d: d[TP]["evidence_refs"][0].update(kind="membership_ack"), "evidence_not_owner_artifact"),
    (lambda d: d[TP]["lifecycle_history"][-1].update(transitioned_by="persona-pool-cycle"), "submitter_is_verifier"),
    (lambda d: d[TP]["review_decision"].update(submission_revision=1), "review_receipt_unbound"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"].update(series_subject_ref="other"), "m2_series_or_identity_mismatch"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"].update(tenant_id="other"), "m2_series_or_identity_mismatch"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"].update(created_at="2026-11-24T00:00:00Z"), "m2_not_after_m1"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"].update(prior_actions=[]), "missing_opportunity"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"]["prior_actions"][0].update(evidence_refs=[]), "submitted_evidence_not_presented"),
    (lambda d: d[maf.MEETING_PATH.format(M2)]["data"].update(prior_action_reviews=[], rounds=[]), "decision_neither_reviews_nor_cites"),
    (lambda d: d[TP]["lifecycle_history"][2].update(transitioned_by="other"), "human_input_actor_mismatch"),
    (lambda d: d[PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["result"].update(ticket_id="other"), "cycle_submission_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"].append("invented-id"), "cycle_submission_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["meeting_action_attempts"][0].update(run_id="other"), "cycle_submission_unbound"),
])
def test_falsification_cannot_pass(change, expected):
    d = component_chain()
    change(d)
    r = run(d, M2)
    assert not r["passed"] and any(s.startswith(expected) for s in r["failed"]), r


def test_unreadable_owner_names_field_and_owner_without_leaking_exception():
    d = component_chain()
    d[TP]["evidence_notes"] = []
    r = run(d, M2)
    assert not r["passed"] and any(x.startswith("Research:evidence_notes:") for x in r["unavailable"])
    def unavailable(path):
        raise RuntimeError("private note and credential")
    r = maf.check_chain(unavailable, M1, None, expected_scope=SCOPE)
    assert r["unavailable"] == ["BFF:authenticated_actor:read_unavailable"]
    assert "private" not in json.dumps(r)


def test_submitted_is_not_accepted_and_missing_human_resume_stays_pending():
    d = component_chain()
    d[TP].update(action_state="submitted", review_decision=None)
    d[TP]["lifecycle_history"] = [e for e in d[TP]["lifecycle_history"] if e.get("action") == "submit"]
    r = run(d, M2)
    assert not r["passed"]
    assert f"independent_acceptance:{TID}" in r["pending_observations"]
    assert "human_assignment_submission_or_request_input_resume_same_ticket" in r["pending_observations"]


def test_missing_m2_differs_from_unreadable_m2_and_incomplete_scan():
    assert run(hosted()["operator"])["verdict"] == "pending"
    assert run(hosted()["operator"], "unreadable-m2")["verdict"] == "unavailable"
    d = component_chain()
    d[maf.MEETING_PATH.format(M2)]["data"]["action_read"]["pages"]["outstanding"]["has_more"] = True
    r = run(d, M2)
    assert not r["passed"] and "Consultation:action_read.pages:incomplete" in r["unavailable"]


def test_same_meeting_and_w47_are_historical_and_legacy_fixture_shape_cannot_pass():
    assert maf.check_chain(lambda p: None, M1, M1)["failed"] == ["same_meeting_twice"]
    assert "legacy_w47_is_historical_context_not_proof" in maf.check_chain(lambda p: None, maf.LEGACY_W47_MEETING_ID, M2)["failed"]
    d = component_chain()
    d[MP]["data"].pop("series_subject_ref")
    d[MP]["data"]["meeting_series"] = dict(zip(("tenant_id", "meeting_type", "subject_ref"), SCOPE))
    assert not run(d, M2)["passed"]


def viewer_get(d):
    get = fetch(d)
    return lambda path: {"data": [], "page_info": {"next_page_token": None}} if "?" in path else get(path)


def test_operator_positive_viewer_negative_and_denial_is_not_a_ticket_failure():
    d = hosted()
    r = probe.observe(maf, fetch(d["operator"]), viewer_get(d["viewer"]), M1, None, SCOPE, [PID])
    assert r["pending"] and r["viewer_negative"]["denied_ticket_ids"] == [TID]
    assert r["failed"] == [] and r["unavailable"] == []
    d["viewer"][TP] = d["operator"][TP]
    r = probe.observe(maf, fetch(d["operator"]), viewer_get(d["viewer"]), M1, None, SCOPE, [PID])
    assert not r["pending"] and f"unrelated_viewer_read_private_ticket:{TID}" in r["failed"]


def test_normal_probe_main_uses_login_options_and_get_only_after_login(monkeypatch, capsys):
    d = hosted()
    for name in probe.REQUIRED:
        monkeypatch.setenv(name, "credential-do-not-print")
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "https://bff.example")
    for key, value in zip(("TENANT", "TYPE", "SUBJECT"), SCOPE):
        monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_" + key, value)
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_M1", M1)
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_PACKETS", PID)
    monkeypatch.delenv("ACCEPTANCE_MEETING_ACTION_M2", raising=False)
    seen = []
    def request(req):
        path = req.full_url.removeprefix("https://bff.example")
        seen.append((req.get_method(), path))
        if path == "/bff/auth/dev-login":
            body = json.loads(req.data)
            assert body["tenant_id"] == SCOPE[0] and body["roles"] in (["operator"], ["viewer"])
            assert "browser_session" not in body
            return {"access_token": body["roles"][0]}
        assert req.get_method() == "GET"
        role = req.get_header("Authorization").removeprefix("Bearer ")
        return (viewer_get(d[role]) if role == "viewer" else fetch(d[role]))(path)
    monkeypatch.setattr(probe, "_request", request)
    assert probe.main() == 77
    assert [m for m, _ in seen].count("POST") == 2
    output = capsys.readouterr().out
    assert TID in output and "credential-do-not-print" not in output and "[redacted]" not in output


def test_probe_without_m1_exits_77_without_network_or_secret_output():
    result = subprocess.run([sys.executable, "-I", str(PROBE_PATH)], env={"PATH": "/usr/bin:/bin"},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 77 and "m1_not_yet_observed" in result.stdout


def test_later_live_acceptance_cannot_discharge_m2_that_only_saw_open_work():
    d = component_chain()
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]
    m2["prior_actions"][0].update(state="open", revision=0, evidence_refs=[], evidence_available=False)
    m2.update(prior_action_reviews=[], rounds=[])
    r = run(d, M2)
    assert r["pending"] and f"m2_submitted_evidence_and_decision:{TID}" in r["pending_observations"]


def test_invented_prior_evidence_flag_does_not_replace_real_snapshot():
    d = component_chain()
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]
    m2["prior_actions"][0].update(evidence_refs=[], evidence_available=False)
    m2["prior_action_evidence"] = [{"action_id": TID, "status": "ok"}]
    assert not run(d, M2)["passed"]


def test_recorded_evidence_cannot_have_been_submitted_after_m2():
    d = component_chain()
    d[TP]["lifecycle_history"][-2]["transitioned_at"] = "2026-11-28T00:00:00Z"
    assert f"m2_snapshot_from_future:{TID}" in run(d, M2)["failed"]


def test_bounded_actions_packets_and_owner_scan_series():
    d = hosted()["operator"]
    d[MP]["data"]["actions"] *= 25
    assert "m1_duplicate_or_excess_actions" in run(d)["failed"]
    d = hosted()["operator"]
    r = maf.check_chain(fetch(d), M1, None, expected_scope=SCOPE, packet_ids=[PID] * 13)
    assert "duplicate_or_excess_packets" in r["failed"]
    d = component_chain()
    d[maf.MEETING_PATH.format(M2)]["data"]["action_read"]["pages"]["submitted"]["owner_query"]["subject_ref"] = "wrong"
    assert "m2_owner_query_wrong_series" in run(d, M2)["failed"]


def test_denied_unavailable_and_configuration_are_distinct():
    for code, verdict in [(403, "denied"), (503, "unavailable"), (404, "unavailable")]:
        d = hosted()["operator"]
        d[TP] = {"http_error": code}
        r = run(d)
        assert not r["passed"] and r["verdict"] == verdict
    r = maf.check_chain(lambda p: pytest.fail("must not fetch"), M1, None)
    assert r["unavailable"] == ["Operator:expected_tenant_type_series_required"]


def test_viewer_list_leak_same_actor_and_auth_error_cannot_prove_denial():
    d = hosted()
    negative = viewer_get(d["viewer"])
    def leak(path):
        return {"data": [{"ticket_id": TID}]} if "?" in path else negative(path)
    r = probe.observe(maf, fetch(d["operator"]), leak, M1, None, SCOPE, [])
    assert "unrelated_viewer_listed_private_tickets" in r["failed"]
    d["viewer"]["/bff/me"]["data"]["operator_id"] = d["operator"]["/bff/me"]["data"]["operator_id"]
    r = probe.observe(maf, fetch(d["operator"]), viewer_get(d["viewer"]), M1, None, SCOPE, [])
    assert "viewer_not_unrelated_same_tenant" in r["failed"]
    d = hosted()
    d["viewer"][TP] = {"http_error": 403}
    r = probe.observe(maf, fetch(d["operator"]), viewer_get(d["viewer"]), M1, None, SCOPE, [])
    assert not r["pending"] and any(s.endswith(":http_403") for s in r["unavailable"])


def test_in_progress_m2_is_pending_without_inventing_a_missing_opportunity():
    d = component_chain()
    d[maf.MEETING_PATH.format(M2)]["data"].update(status="running", prior_actions=[])
    r = run(d, M2)
    assert r["pending"] and "m2_not_closed" in r["pending_observations"] and not r["failed"]


def test_unreadable_frozen_inputs_identify_owners_without_fabricating_violations():
    d = component_chain()
    d[PP]["data"].pop("case_file_view")
    r = run(d, M2)
    assert not r["failed"] and any(s.startswith("Persona:case_file_view.case_files:") for s in r["unavailable"])
    d = component_chain()
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]
    m2["prior_actions"][0]["evidence_available"] = False
    r = run(d, M2)
    assert not r["failed"] and any(s.startswith("Consultation:prior_actions.evidence_available:") for s in r["unavailable"])
    m2["prior_actions"] = []
    m2["action_read"]["pages"]["outstanding"]["has_more"] = True
    r = run(d, M2)
    assert not r["failed"] and any(s.endswith(":scan_incomplete") for s in r["unavailable"])


def returned_chain():
    """Real public field contracts; synthetic events explicitly remain component proof."""
    d = component_chain()
    t, p = d[TP], d[PP]["data"]
    prior = copy.deepcopy(t["evidence_refs"])
    correction = note(t, "note-corrected", "persona-pool-cycle")
    review = {"decision": "return", "reason": "Add the exact baseline drawdown",
              "review_source": "mtg-return", "reviewed_by": "consultation-svc",
              "submission_revision": 3, "reviewed_at": "2026-11-26T09:04:00Z"}
    t["lifecycle_history"][-1] = {"action": "return", "transitioned_by": "consultation-svc", "revision": 4,
        "review_decision": review, "evidence_refs": prior, "transitioned_at": review["reviewed_at"]}
    t["lifecycle_history"].append({"action": "submit", "transitioned_by": "persona-pool-cycle",
        "accountable_owner": t["owner"], "revision": 5, "evidence_refs": [correction],
        "idempotency_key": "component-correction", "transitioned_at": "2026-11-26T09:06:00Z"})
    accepted = copy.deepcopy(t["review_decision"])
    accepted["submission_revision"] = 5
    t["lifecycle_history"].append({"action": "accept", "transitioned_by": "consultation-svc", "revision": 6,
        "review_decision": accepted, "evidence_refs": [correction], "transitioned_at": accepted["reviewed_at"]})
    t.update(revision=6, evidence_refs=[correction], review_decision=accepted)
    p["created_at"] = "2026-11-26T09:05:00Z"
    fact = next(i for i in p["case_file_view"]["case_files"][0]["groups"]["facts"]["items"]
                if i["item_id"] == "facts:meeting_action_ticket:" + TID)
    fact.update(source_owner="research-svc", excerpt="[returned; prior work requires correction] Component task")
    row = p["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
    row.update(action_id=TID, revision=4, state="returned", accepted=False,
        accountable_persona_id=t["owner"], assignee=t["owner"], assignee_kind="persona", review_decision=review,
        evidence_refs=[], prior_submission={"status": "returned_prior_work", "revision": 3, "evidence_refs": prior})
    plan = p["persona_cycle"]["meeting_action_attempts"][0]
    plan["command"].update(expected_revision=4, idempotency_key="component-correction")
    plan["result"].update(revision=5, evidence_refs=[correction])
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]
    m2["prior_actions"][0].update(revision=5, evidence_refs=[correction])
    later = d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]
    later.update(revision=6, review_decision=accepted, evidence_refs=[correction])
    return d


def test_return_is_conditional_and_does_not_require_a_rejection_on_accept_first():
    r = run(component_chain(), M2)
    assert r["passed"] and r["return_feedback"] == [{"ticket_id": TID, "status": "not_applicable", "returns": []}]
    r = run(returned_chain(), M2)
    assert r["passed"], r
    assert r["return_feedback"] == [{"ticket_id": TID, "status": "resubmitted", "returns": [
        {"returned_revision": 4, "status": "resubmitted", "seen_packets": [PID], "resubmitted_packets": [PID]}]}]
    # Reports are receipts only, not correction text, private notes or prompts.
    assert "Add the exact baseline" not in json.dumps(r)
    assert "Measured component result" not in json.dumps(r)


def test_real_return_without_correction_packet_is_pending_then_seen_without_receipt():
    d = returned_chain()
    d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"] = []
    r = run(d, M2)
    assert r["pending"] and r["return_feedback"][0]["status"] == "pending", r
    d = returned_chain()
    d[PP]["data"]["persona_cycle"]["meeting_action_attempts"] = []
    d[PP]["data"]["persona_cycle"]["decisions"][0]["status"] = "rejected"
    r = run(d, M2)
    assert r["pending"] and r["return_feedback"][0]["status"] == "seen", r


def test_current_return_stays_seen_and_requires_same_ticket_resubmission():
    d = returned_chain()
    t = d[TP]
    returned = t["lifecycle_history"][4]
    t.update(action_state="returned", revision=4, review_decision=returned["review_decision"],
             evidence_refs=returned["evidence_refs"], lifecycle_history=t["lifecycle_history"][:5])
    d.pop(RPP)
    cycle = d[PP]["data"]["persona_cycle"]
    cycle.update(meeting_action_attempts=[])
    cycle["decisions"][0]["status"] = "rejected"
    r = run(d)
    assert r["pending"] and not r["failed"] and not r["unavailable"], r
    assert r["return_feedback"][0]["status"] == "seen"
    assert f"independent_acceptance:{TID}" in r["pending_observations"]
    assert f"persona_return_correction:{TID}:seen" in r["pending_observations"]


@pytest.mark.parametrize("change,expected", [
    (lambda row: row["review_decision"].update(reason="substituted"), "return_feedback_unbound"),
    (lambda row: row["review_decision"].update(reviewed_by="other"), "return_feedback_unbound"),
    (lambda row: row["review_decision"].update(review_source="other"), "return_feedback_unbound"),
    (lambda row: row["review_decision"].update(submission_revision=2), "return_feedback_unbound"),
    (lambda row: row["prior_submission"].update(revision=1), "return_feedback_unbound"),
    (lambda row: row["prior_submission"]["evidence_refs"][0].update(checksum="changed"), "return_feedback_unbound"),
    (lambda row: row["prior_submission"]["evidence_refs"][0].update(tenant_id="foreign"), "return_feedback_unbound"),
    (lambda row: row["prior_submission"].update(evidence_refs=row["prior_submission"]["evidence_refs"] * 9), "return_feedback_unbound"),
    (lambda row: row.update(evidence_refs=copy.deepcopy(row["prior_submission"]["evidence_refs"])), "return_feedback_unbound"),
    (lambda row: row.update(accepted=True), "return_feedback_unbound"),
    (lambda row: row.update(accountable_persona_id="foreign"), "return_scope_mismatch"),
    (lambda row: row.update(assignee="foreign"), "return_scope_mismatch"),
    (lambda row: row.update(acceptance_criterion="different"), "return_scope_mismatch"),
])
def test_return_observe_must_match_owner_correction_and_prior_work(change, expected):
    d = returned_chain()
    # Break shared component references so the Research event remains authoritative.
    d[PP] = copy.deepcopy(d[PP])
    change(d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0])
    r = run(d, M2)
    assert not r["passed"] and any(s.startswith(expected) for s in r["failed"]), r


@pytest.mark.parametrize("change", [
    lambda p: p["persona_cycle"]["decisions"][0].update(case_file_digest="wrong"),
    lambda p: p["persona_cycle"]["decisions"][0].update(case_file_id="another"),
    lambda p: p["case_file_view"]["case_files"][0]["groups"]["facts"].update(items=[]),
    lambda p: p["case_file_view"]["case_files"][0]["groups"]["facts"]["items"][2].update(source_id="another"),
])
def test_return_must_resolve_anchor_in_the_specific_public_case_cited(change):
    d = returned_chain()
    change(d[PP]["data"])
    r = run(d, M2)
    assert not r["passed"] and any(s.startswith("Persona:case_file_view.return_") for s in r["unavailable"]), r


@pytest.mark.parametrize("change,expected", [
    (lambda d: d[TP]["lifecycle_history"][4]["review_decision"].update(reviewed_by=d[TP]["owner"]), "return_review_unbound"),
    (lambda d: d[TP]["lifecycle_history"][4]["review_decision"].update(submission_revision=2), "return_review_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["result"].update(revision=3), "return_corrected_receipt_unbound"),
    (lambda d: d[TP]["lifecycle_history"][5].update(accountable_owner="foreign"), "return_corrected_receipt_unbound"),
    (lambda d: d[PP]["data"].update(created_at="2026-11-26T09:03:00Z"), "return_packet_before_review"),
    (lambda d: d[PP]["data"].update(created_at="2026-11-26T09:07:00Z"), "return_packet_stale"),
])
def test_return_review_and_corrected_receipt_falsifications(change, expected):
    d = returned_chain()
    change(d)
    r = run(d, M2)
    assert not r["passed"] and any(s.startswith(expected) for s in r["failed"]), r


def test_legacy_return_or_withheld_prior_evidence_is_unavailable_never_invented():
    d = returned_chain()
    d[TP]["lifecycle_history"][4]["review_decision"] = None
    r = run(d, M2)
    assert not r["passed"] and f"Research:lifecycle_history.return.review_decision:{TID}" in r["unavailable"]
    d = returned_chain()
    row = d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
    row.update(return_feedback_unavailable="evidence_not_visible", prior_submission={"status": "returned_prior_work"})
    r = run(d, M2)
    assert not r["passed"] and f"Persona:observe_bundle.return_feedback:{TID}:{PID}" in r["unavailable"]


def resumed_return_chain(human=True):
    d = returned_chain()
    t, p = d[TP], d[PP]["data"]
    returned = t["lifecycle_history"][4]
    review, refs = returned["review_decision"], returned["evidence_refs"]
    intermediates = [{"action": "request_input" if human else "start", "revision": 5,
        "from_action_state": "returned", "to_action_state": "waiting_for_input" if human else "in_progress",
        "transitioned_by": "persona-pool-cycle", "accountable_owner": t["owner"],
        "transitioned_at": "2026-11-26T09:05:00Z", "review_decision": copy.deepcopy(review),
        "evidence_refs": copy.deepcopy(refs), "idempotency_key": "component-request",
        "input_request": {"human_actor_id": "human-1", "reason": "Supply the baseline"}}]
    if human:
        human_ref = note(t, "note-signed-input", "human-1")
        intermediates.append({**copy.deepcopy(intermediates[0]), "action": "provide_input", "revision": 6,
            "from_action_state": "waiting_for_input", "to_action_state": "in_progress",
            "transitioned_by": "human-1", "transitioned_at": "2026-11-26T09:05:15Z",
            "idempotency_key": "component-provide",
            "human_input": {"provided_by": "human-1", "evidence_refs": [human_ref]}})
        t["input_request"] = copy.deepcopy(intermediates[0]["input_request"])
        t["human_input"] = copy.deepcopy(intermediates[-1]["human_input"])
    added = len(intermediates)
    t["lifecycle_history"][5:5] = intermediates
    for event in t["lifecycle_history"][5 + added:]:
        event["revision"] += added
    t["revision"] += added
    t["review_decision"]["submission_revision"] += added
    p["created_at"] = "2026-11-26T09:05:30Z"
    row = p["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
    row.update(state="in_progress", revision=4 + added, human_input=human,
               evidence_refs=[copy.deepcopy(human_ref)] if human else [])
    plan = p["persona_cycle"]["meeting_action_attempts"][0]
    plan["command"]["expected_revision"] += added
    plan["result"]["revision"] += added
    d[maf.MEETING_PATH.format(M2)]["data"]["prior_actions"][0]["revision"] += added
    later = d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]
    later["revision"] += added
    # Return metadata was shared by the original synthetic helper. Reattach the
    # original immutable review explicitly, independently of the later acceptance.
    row["review_decision"] = copy.deepcopy(review)
    return d


@pytest.mark.parametrize("human", [False, True])
def test_return_correction_survives_real_public_start_and_input_shapes(human):
    r = run(resumed_return_chain(human), M2)
    assert r["passed"] and r["return_feedback"][0]["status"] == "resubmitted", r


@pytest.mark.parametrize("change,expected", [
    (lambda d: d[TP]["lifecycle_history"][5].update(revision=9), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][5].update(accountable_owner="other"), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][5]["review_decision"].update(reason="unrelated"), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][5].update(evidence_refs=[]), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][6].update(transitioned_by="other-human"), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][6].update(from_action_state="returned"), "return_transition_unbound"),
    (lambda d: d[TP]["lifecycle_history"][6]["human_input"]["evidence_refs"][0].update(tenant_id="other"), "return_transition_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0].update(evidence_refs=[]), "return_human_evidence_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["evidence_refs"][0].update(tenant_id="foreign"), "return_human_evidence_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["review_decision"].update(reason="stale"), "return_feedback_unbound"),
    (lambda d: d[PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["command"].update(expected_revision=4), "return_corrected_receipt_unbound"),
    (lambda d: d[PP]["data"].update(created_at="2026-11-26T09:05:10Z"), "return_packet_before_review"),
    (lambda d: d[PP]["data"].update(created_at="2026-11-26T09:06:30Z"), "return_packet_stale"),
])
def test_resumed_return_never_accepts_gaps_replay_stale_or_foreign_work(change, expected):
    d = resumed_return_chain()
    change(d)
    r = run(d, M2)
    assert not r["passed"] and any(s.startswith(expected) for s in r["failed"]), r


def pending_ticket(recipient="operator"):
    d = hosted()["operator"]
    t = d[TP]
    t.update(action_state="waiting_for_input", revision=1, required_actor=recipient,
             input_request={"human_actor_id": recipient, "reason": "Supply licensed observations"})
    item = {"ticket_id": TID, "owner": t["owner"], "required_actor": recipient,
            "revision": 1, "status": "waiting_for_input", "response_action": "provide_input", "can_respond": True,
            "input_request": copy.deepcopy(t["input_request"])}
    path = "/bff/management/human-inbox/meeting_action%3A" + TID
    d[path] = item
    return d, path


def test_reachable_operator_request_is_pending_and_never_a_response_or_acceptance():
    docs, _ = pending_ticket()
    result = run(docs)
    assert result["verdict"] == "pending", result
    assert result["human_recipients"] == [{"ticket_id": TID, "recipient": "operator", "revision": 1,
                                           "status": "awaiting_real_human_input"}]
    assert not result["tickets"][0]["submitted"] and not result["tickets"][0]["accepted"]
    assert "human_assignment_submission_or_request_input_resume_same_ticket" in result["pending_observations"]


@pytest.mark.parametrize("recipient", ["consultation-svc", "persona-pool-cycle", SCOPE[2][5:]])
def test_service_or_persona_human_recipient_is_a_violation_even_if_inbox_says_can_respond(recipient):
    docs, _ = pending_ticket(recipient)
    result = run(docs)
    assert result["verdict"] == "violation" and f"human_recipient_unreachable:{TID}" in result["failed"]


@pytest.mark.parametrize("change", [
    lambda i: i.update(ticket_id="another-ticket"), lambda i: i.update(required_actor="consultation-svc"),
    lambda i: i.update(revision=0), lambda i: i.update(can_respond=False),
    lambda i: i.update(input_request={"human_actor_id": "operator", "reason": "different"}),
])
def test_inbox_proof_must_bind_same_original_recipient_and_revision(change):
    docs, path = pending_ticket()
    change(docs[path])
    result = run(docs)
    assert f"human_inbox_recipient_unbound:{TID}" in result["failed"]


def test_recovered_operator_input_counts_actual_provider_not_inbox_alias():
    docs = submission_review_chain()
    t = docs[TP]
    index = next(i for i, e in enumerate(t["lifecycle_history"]) if e.get("action") == "request_input")
    request = t["lifecycle_history"][index]
    original = copy.deepcopy(request)
    original["input_request"]["human_actor_id"] = "consultation-svc"
    recovery = {"action": "recover_input_recipient", "input_request": {**request["input_request"],
        "human_actor_id": "operator"}, "recipient_recovery": {"resolution": "operator_input"}}
    t["lifecycle_history"].insert(index + 1, recovery)
    t["lifecycle_history"][index] = original
    fails, unavailable = [], []
    assert maf._human_observed(t, fails, unavailable, fetch(docs))
    assert not fails and not unavailable
    recovery["recipient_recovery"]["resolution"] = "retry_persona"
    assert not maf._human_observed(t, [], [], fetch(docs))


def _round_meeting(**over):
    base = {"meeting_id": "mtg-x", "meeting_type": SCOPE[1], "series_subject_ref": SCOPE[2],
            "tenant_id": SCOPE[0], "status": "closed", "rounds": [{"round": 1}, {"round": 2}, {"round": 3, "positions": [{"persona_id": "p1"}]}],
            "new_evidence": [{"item_id": "e1", "received_after_round": 2}],
            "evidence_cutoff": {"item_ids": ["e1"]}}
    base.update(over)
    return base


def _in_round(meeting):
    return maf.check_in_round_evidence(fetch({"/bff/management/meetings/mtg-x": meeting}), "mtg-x", expected_scope=SCOPE)


def test_in_round_return_used_by_round_three_passes_and_never_outputs_body():
    r = _in_round(_round_meeting())
    assert r["passed"] and r["in_round_item_ids"] == ["e1"]


@pytest.mark.parametrize("meeting,verdict", [
    (_round_meeting(new_evidence=[{"item_id": "e1"}]), "pending"),  # preloaded cannot attest
    (_round_meeting(new_evidence=[]), "pending"),
    (_round_meeting(status="running"), "pending"),
    (_round_meeting(rounds=[{"round": 1}, {"round": 2}]), "violation"),
    (_round_meeting(evidence_outcome={"status": "not_used"}), "violation"),
    (_round_meeting(evidence_cutoff={"item_ids": []}), "violation"),
])
def test_in_round_return_falsification_and_pending(meeting, verdict):
    assert _in_round(meeting)["verdict"] == verdict


def _bff_meeting(**over):
    """Operator projection: no new_evidence/evidence_cutoff/evidence_outcome, only case_file_items."""
    over.setdefault("case_file_items", [{"item_id": "base"}, {"item_id": "e1", "received_after_round": 1}])
    m = _round_meeting(**over)
    for k in ("new_evidence", "evidence_cutoff"):
        m.pop(k)
    return m


def test_in_round_return_passes_on_operator_bff_projection():
    r = _in_round(_bff_meeting())
    assert r["passed"] and r["in_round_item_ids"] == ["e1"]


@pytest.mark.parametrize("meeting,verdict", [
    (_bff_meeting(case_file_items=[{"item_id": "base"}]), "pending"),  # preloaded-only
    (_bff_meeting(case_file_items=[{"item_id": "other"}]), "pending"),  # unrelated item
    (_bff_meeting(rounds=[{"round": 1}, {"round": 2}, {"round": 3, "positions": []}]), "violation"),
])
def test_in_round_return_bff_projection_negatives(meeting, verdict):
    assert _in_round(meeting)["verdict"] == verdict


def test_in_round_check_without_meeting_is_pending_and_unreadable_is_unavailable():
    assert maf.check_in_round_evidence(fetch({}), None, expected_scope=SCOPE)["verdict"] == "pending"
    assert maf.check_in_round_evidence(fetch({}), "mtg-x", expected_scope=SCOPE)["verdict"] == "unavailable"


def _named(meeting, **ticket):
    ticket.setdefault("ticket_id", "rt-req")
    return maf.check_in_round_evidence(fetch({"/bff/management/meetings/mtg-x": meeting}), "mtg-x",
                                       expected_scope=SCOPE, expected_ticket=ticket)


def _named_meeting(items, cited, **over):
    positions = [{"persona_id": "p1", "citations": cited}]
    return _round_meeting(new_evidence=items, evidence_cutoff={"item_ids": [i["item_id"] for i in items]},
                          rounds=[{"round": 1}, {"round": 2}, {"round": 3, "positions": positions}], **over)


REQ = {"item_id": "research:req", "ticket_id": "rt-req", "revision": 1, "checksum": "c1", "received_after_round": 1}
OTHER = {"item_id": "research:other", "ticket_id": "rt-other", "revision": 1, "checksum": "c2", "received_after_round": 1}


def test_named_ticket_return_used_only_when_that_ticket_reaches_round_three():
    r = _named(_named_meeting([REQ], ["research:req"]), revision=1, checksum="c1")
    assert r["passed"] and r["named_ticket"]["status"] == "used"
    assert r["named_ticket"]["cited_item_ids"] == ["research:req"]


def test_named_ticket_other_only_return_is_generic_pass_but_named_pending():
    r = _named(_named_meeting([OTHER], ["research:other"]))
    assert r["generic_verdict"] == "passed" and r["verdict"] == "pending" and not r["named_ticket"]["passed"]


def test_named_ticket_both_arrived_but_chair_reviewed_other_is_violation():
    r = _named(_named_meeting([REQ, OTHER], ["research:other"]))
    assert r["generic_verdict"] == "passed" and r["verdict"] == "violation"
    assert r["named_ticket"]["status"] == "not_used"


def test_named_ticket_no_return_pending_and_version_or_checksum_mismatch_fails():
    assert _named(_round_meeting(new_evidence=[]))["verdict"] == "pending"
    for bad in ({"revision": 2}, {"checksum": "other"}):
        r = _named(_named_meeting([REQ], ["research:req"]), **bad)
        assert r["verdict"] == "violation" and "named_ticket_version_or_checksum_mismatch" in r["failed"]


def test_named_ticket_replayed_item_counts_once_and_unspecified_ticket_unavailable():
    r = _named(_named_meeting([REQ, dict(REQ)], ["research:req"]))
    assert r["named_ticket"]["status"] == "used"
    assert r["named_ticket"]["item_ids"] == ["research:req"]
    assert r["named_ticket"]["cited_item_ids"] == ["research:req"]
    assert r["in_round_item_ids"] == ["research:req"]
    assert _named(_named_meeting([REQ], ["research:req"]), ticket_id="")["verdict"] == "unavailable"


def test_named_ticket_missing_revision_or_checksum_fails_closed_and_probe_reports_bad_rev(monkeypatch, capsys):
    missing_rev = {k: v for k, v in REQ.items() if k != "revision"}
    missing_chk = {k: v for k, v in REQ.items() if k != "checksum"}
    r_rev = _named(_named_meeting([missing_rev], ["research:req"]), revision=1)
    assert r_rev["verdict"] == "violation" and "named_ticket_version_or_checksum_mismatch" in r_rev["failed"]
    r_chk = _named(_named_meeting([missing_chk], ["research:req"]), checksum="c1")
    assert r_chk["verdict"] == "violation" and "named_ticket_version_or_checksum_mismatch" in r_chk["failed"]
    assert _named(_named_meeting([REQ], ["research:req"]), revision="not-an-int")["verdict"] == "unavailable"

    import importlib.machinery
    import importlib.util
    from pathlib import Path
    probe_path = Path(__file__).resolve().parent / "probes" / "meeting-action-followthrough"
    loader = importlib.machinery.SourceFileLoader("maf_probe_mod", str(probe_path))
    spec = importlib.util.spec_from_loader("maf_probe_mod", loader)
    probe_mod = importlib.util.module_from_spec(spec)
    loader.exec_module(probe_mod)
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_M1", "mtg-1")
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://127.0.0.1:8080")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "v")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "s")
    monkeypatch.setenv("ACCEPTANCE_OPERATOR_CLIENT_ID", "o")
    monkeypatch.setenv("ACCEPTANCE_OPERATOR_CLIENT_SECRET", "s")
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_TENANT", SCOPE[0])
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_TYPE", SCOPE[1])
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_SUBJECT", SCOPE[2])
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_INROUND", "mtg-in")
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_INROUND_TICKET", "rt-req")
    monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_INROUND_REVISION", "abc")
    monkeypatch.setattr(probe_mod, "_request", lambda req: {"access_token": "tok"})
    monkeypatch.setattr(probe_mod, "observe", lambda *a, **k: {"passed": True, "pending": False, "failed": [], "unavailable": []})
    rc = probe_mod.main()
    out = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert "Operator:invalid_expected_ticket_revision" in out["in_round_evidence"]["unavailable"]
    assert not any("BFF:" in u for u in out["in_round_evidence"]["unavailable"])


@pytest.mark.parametrize("arrived", [True, False, 1.0, 2.0, "1", 0, 3, -1, None, [1]])
def test_in_round_abnormal_round_stamp_never_counts(arrived):
    item = {**REQ, "received_after_round": arrived}
    for r in (_named(_named_meeting([item], ["research:req"])),
              _in_round(_bff_meeting(case_file_items=[item]))):
        assert r["verdict"] == "pending" and r["in_round_item_ids"] == []
        assert r.get("named_ticket", {}).get("status") != "used"


@pytest.mark.parametrize("arrived", [1, 2])
def test_named_ticket_integer_round_one_or_two_still_passes(arrived):
    r = _named(_named_meeting([{**REQ, "received_after_round": arrived}], ["research:req"]))
    assert r["passed"] and r["named_ticket"]["status"] == "used"


@pytest.mark.parametrize("identity", [{}, {"item_id": None}, {"item_id": ""}, {"item_id": "  "}, {"item_id": 7}])
def test_in_round_item_without_identity_cannot_pass_through_citation(identity):
    item = {**{k: v for k, v in REQ.items() if k != "item_id"}, **identity}
    cited = str(identity.get("item_id"))
    meeting = _named_meeting([REQ], [cited, "research:req"])
    meeting.update(new_evidence=[item], evidence_cutoff={"item_ids": [cited]})
    for r in (_named(meeting), _in_round(_bff_meeting(case_file_items=[item]))):
        assert r["verdict"] == "violation" and r["failed"] == ["in_round_item_identity_missing"]
        assert r["in_round_item_ids"] == []
        assert r.get("named_ticket", {}).get("status") != "used"


@pytest.mark.parametrize("change", [
    {"ticket_id": "rt-other"}, {"revision": 2}, {"revision": True}, {"revision": 1.0}, {"checksum": "c9"},
    {"artifact_id": "a2"}, {"source_id": "s2"}, {"excerpt": "PRIVATE-BODY"},
])
@pytest.mark.parametrize("where", ["replay", "reversed", "case_file", "preloaded"])
def test_same_item_id_with_conflicting_version_never_proves_named_use(change, where):
    other = {**REQ, **change}
    if where == "preloaded":
        other.pop("received_after_round")
    if where in {"replay", "reversed"}:
        meeting = _named_meeting([REQ, other] if where == "replay" else [other, REQ], ["research:req"])
    else:
        meeting = _named_meeting([REQ], ["research:req"], case_file_items=[other])
    r = _named(meeting, revision=1, checksum="c1")
    assert r["verdict"] == "violation" and r["failed"] == ["in_round_item_identity_conflict"]
    assert not r["passed"] and not r["named_ticket"]["passed"]
    assert "PRIVATE-BODY" not in json.dumps(r)


def test_exact_replay_and_case_file_copy_stay_legal_and_distinct_tickets_keep_their_own_ids():
    later = {**REQ, "received_after_round": 2, "recorded_at": "2026-12-03T00:00:00Z"}
    r = _named(_named_meeting([REQ, later], ["research:req"], case_file_items=[dict(REQ), {"item_id": "base"}]),
               revision=1, checksum="c1")
    assert r["passed"] and r["in_round_item_ids"] == ["research:req"]
    r = _named(_named_meeting([REQ, OTHER], ["research:req", "research:other"]))
    assert r["passed"] and r["named_ticket"]["cited_item_ids"] == ["research:req"]


def test_formal_probe_rejects_conflicting_versions_without_printing_bodies(monkeypatch, capsys):
    items = [{**REQ, "excerpt": "PRIVATE-BODY-A"}, {**REQ, "excerpt": "PRIVATE-BODY-B", "checksum": "c9"}]
    meeting = _bff_meeting(case_file_items=items)
    for key, value in {"M1": "mtg-1", "TENANT": SCOPE[0], "TYPE": SCOPE[1], "SUBJECT": SCOPE[2],
                       "INROUND": "mtg-x", "INROUND_TICKET": "rt-req"}.items():
        monkeypatch.setenv("ACCEPTANCE_MEETING_ACTION_" + key, value)
    for role in ("VIEWER", "OPERATOR"):
        monkeypatch.setenv(f"ACCEPTANCE_{role}_CLIENT_ID", "id")
        monkeypatch.setenv(f"ACCEPTANCE_{role}_CLIENT_SECRET", "secret")
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", "http://127.0.0.1:8080")
    monkeypatch.setattr(probe, "_request",
                        lambda req: {"access_token": "tok"} if req.get_method() == "POST" else {"data": meeting})
    monkeypatch.setattr(probe, "observe",
                        lambda *a, **k: {"passed": True, "pending": False, "failed": [], "unavailable": []})
    assert probe.main() == 1
    out = capsys.readouterr().out
    assert "in_round_evidence:in_round_item_identity_conflict" in json.loads(out)["failed"]
    assert "PRIVATE-BODY" not in out


ALIAS = {**{k: v for k, v in REQ.items() if k not in ("item_id", "received_after_round")}, "id": "research:req"}


def _replayed(first, second):
    """The same two versions as a new_evidence replay and as a preloaded `id`-only case file item."""
    alias = {**{k: v for k, v in second.items() if k not in ("item_id", "received_after_round")},
             "id": second["item_id"]}
    return (_named_meeting([first, second], ["research:req"], chair_persona_id="chair"),
            _named_meeting([first], ["research:req"], case_file_items=[alias], chair_persona_id="chair"))


@pytest.mark.parametrize("first,second", [
    ({"claim": "a"}, {"claim": "b"}),
    ({"claim": "a"}, {"excerpt": "a"}),
    ({"excerpt": "a", "claim": "b"}, {"excerpt": "a", "claim": "c"}),
    ({}, {"source_id": "research:req"}),
    ({}, {"excerpt": "research:req"}),
    ({}, {"kind": "chair_new_evidence", "source_owner": "chair", "subject_fields": {}, "checksum": "c1"}),
    ({}, {"kind": "other"}),
    ({}, {"source_owner": "someone-else"}),
    ({}, {"subject_fields": {"k": "v"}}),
    ({"source_ref": None}, {"source_ref": ""}),
    ({"claim": "a"}, {"claim": "a", "recorded_at": "later"}),
])
def test_identity_verdict_matches_consultation_owner_body(first, second):
    from services.consultation.meetings import _evidence_body

    first, second = {**REQ, **first}, {**REQ, **second}
    same = _evidence_body(first, "chair") == _evidence_body(second, "chair")
    for meeting in _replayed(first, second):
        r = _named(meeting, revision=1, checksum="c1")
        assert r["passed"] is same
        assert r["failed"] == ([] if same else ["in_round_item_identity_conflict"])


def test_preloaded_id_alias_conflicts_but_never_proves_in_round_use():
    other = {**ALIAS, "ticket_id": "rt-other", "revision": 2, "checksum": "c2"}
    r = _named(_named_meeting([REQ], ["research:req"], case_file_items=[other]))
    assert r["failed"] == ["in_round_item_identity_conflict"] and r["named_ticket"]["status"] != "used"
    stamped = {**ALIAS, "received_after_round": 1}
    meeting = _named_meeting([REQ], ["research:req"])
    meeting["new_evidence"] = [stamped]
    r = _named(meeting)
    assert r["failed"] == ["in_round_item_identity_missing"] and r["named_ticket"]["status"] != "used"


def return_source_chain():
    data = returned_chain()
    row = data[PP]['data']['persona_cycle']['observe_bundle']['meeting_actions']['runnable'][0]
    ref = {'kind':'meeting_case_item','artifact_id':'facts:pool@14','checksum':'review-case-digest',
           'meeting_id':row['review_decision']['review_source'],'case_file_id':'case-review'}
    row['evidence_refs']=[ref]
    row['reviewer_sources']={'status':'ok','meeting_id':ref['meeting_id'],'checksum':ref['checksum'],
        'case_file_id':ref['case_file_id'],'submission_revision':row['review_decision']['submission_revision']}
    return data, ref


def test_return_source_availability_never_counts_as_natural_resubmission():
    d, ref = return_source_chain()
    r = run(d,M2)
    assert r['passed'] and r['return_feedback'][0]['status']=='resubmitted'
    assert r['return_sources'][0]['status']=='accessible_in_observe'
    assert r['return_sources'][0]['resubmitted_packets']==[]
    # Legacy resubmission stays a valid event with unknown source accessibility.
    legacy = run(returned_chain(),M2)
    assert legacy['passed'] and legacy['return_sources'][0]['status']=='legacy_unrecorded'


def test_return_source_natural_note_requires_exact_owner_readback():
    d, ref = return_source_chain()
    p = d[PP]['data']
    plan = p['persona_cycle']['meeting_action_attempts'][0]
    t = d[TP]
    saved = next(n for n in t['evidence_notes'] if n['note_id']=='note-corrected')
    saved.update(title='Corrected snapshot comparison',body='Use exact reviewing evidence.',source_refs=[ref])
    plan['note']={k:saved[k] for k in ('title','body','source_refs')}
    # Recompute the ordinary Research digest with the same writer's fields.
    payload = {'note_id':saved['note_id'],'id':saved['note_id'],
        **plan['note'],'_meeting_binding':{k:saved[k] for k in ('tenant_id','ticket_id','actor_id')}}
    previous = saved['checksum']
    saved['checksum']=maf._digest(payload)
    def replace_refs(value):
        if isinstance(value,dict):
            if value.get('artifact_id')==saved['note_id'] and value.get('checksum')==previous:
                value['checksum']=saved['checksum']
            for child in value.values(): replace_refs(child)
        elif isinstance(value,list):
            for child in value: replace_refs(child)
    replace_refs(d)
    r=run(d,M2)
    assert r['passed'],r
    assert r['return_sources'][0]['status']=='resubmitted_with_review_sources'
    plan['note']['source_refs']=[{**ref,'checksum':'swapped'}]
    r=run(d,M2)
    assert any(f.startswith('return_source_note_unbound:') for f in r['failed'])


def test_return_source_snapshot_mismatch_fails_and_explicit_unavailability_stays_visible():
    d,ref=return_source_chain()
    row=d[PP]['data']['persona_cycle']['observe_bundle']['meeting_actions']['runnable'][0]
    row['reviewer_sources']['checksum']='swapped'
    assert any(f.startswith('return_source_snapshot_unbound:') for f in run(d,M2)['failed'])
    row['reviewer_sources'].update(status='unavailable',reason='owner_http_503')
    row['evidence_refs']=[]
    r=run(d,M2)
    assert r['passed'] and r['return_sources'][0]['status']=='unavailable_in_observe'


def retired_duplicate_chain():
    d = submission_review_chain()
    m1, m2, original = d[MP]["data"], d[maf.MEETING_PATH.format(M2)]["data"], d[TP]
    original["action_state"] = "returned"
    original["review_decision"]["decision"] = "return"
    original["lifecycle_history"][-1].update(action="return", review_decision=copy.deepcopy(original["review_decision"]))
    m2["prior_action_reviews"][0]["decision"] = "return"
    m2["case_file_items"] = copy.deepcopy(m1["case_file_items"])
    aid = "rt-action-" + maf._digest([SCOPE[0], M2, TID])[:32]
    action = {**copy.deepcopy(m1["actions"][0]), "source_action_id": TID, "action_id": aid, "ticket_id": aid}
    disposition = {"original_ticket_id": TID, "original_revision": 4, "original_meeting_id": M1,
                   "duplicate_meeting_id": M2, "reason": "Historical duplicate of returned work",
                   "recorded_by": "operator", "recorded_at": "2026-12-03T12:00:00Z"}
    t = {**copy.deepcopy(original), "ticket_id": aid, "action_id": aid, "action_state": "superseded",
         "status": "closed", "revision": 1, "required_actor": None, "closed_at": disposition["recorded_at"],
         "submitted_at": None, "reviewed_at": None, "review_decision": None, "human_input": None,
         "input_request": None, "evidence_refs": [], "evidence_notes": [], "linked_artifacts": [], "linked_experiments": [],
         "duplicate_disposition": disposition,
         "meeting_action": {**original["meeting_action"], "meeting_id": M2, "source_action_id": TID},
         "lifecycle_history": [{"from_status": None, "to_status": "open"}, {
             "action": "retire_duplicate", "from_action_state": "open", "to_action_state": "superseded",
             "to_status": "closed", "revision": 1, "transitioned_by": "operator",
             "transitioned_at": disposition["recorded_at"], "idempotency_key": "disposition", "command_digest": "owner-digest",
             "duplicate_disposition": copy.deepcopy(disposition)}]}
    d[maf.TICKET_PATH.format(aid)] = t
    m2["actions"] = [action]
    return d, original, t


def test_terminal_duplicate_disposition_preserves_historical_minutes_and_original_obligation():
    d, original, duplicate = retired_duplicate_chain()
    m1, m2 = d[MP]["data"], d[maf.MEETING_PATH.format(M2)]["data"]
    before = copy.deepcopy((m2, original))
    result, fails = maf.check_next_meeting([original], m1, m2, [], fetch(d))
    assert fails == []
    assert result["new_work"][0]["status"] == "retired_duplicate"
    assert (m2, original) == before
    assert original["action_state"] == "returned" and not maf._retired_duplicate(original, [duplicate], M2)
    assert duplicate["review_decision"] is None and duplicate["evidence_refs"] == []


@pytest.mark.parametrize("change", [
    lambda t: t.update(action_state="open", status="open"),
    lambda t: t.update(status="in_progress"),
    lambda t: t.update(required_actor="persona-1"),
    lambda t: t.update(revision=2),
    lambda t: t.update(tenant_id="foreign"),
    lambda t: t.update(owner="another-persona"),
    lambda t: t.update(submitted_at="2026-12-03T10:00:00Z"),
    lambda t: t.update(evidence_refs=[{"kind": "research_note", "artifact_id": "work"}]),
    lambda t: t.update(duplicate_disposition={}),
    lambda t: t["duplicate_disposition"].update(original_ticket_id="another-original"),
    lambda t: t["duplicate_disposition"].update(original_revision=True),
    lambda t: t["duplicate_disposition"].update(original_revision=3),
    lambda t: t["duplicate_disposition"].update(duplicate_meeting_id="another-meeting"),
    lambda t: t["duplicate_disposition"].update(original_meeting_id="another-meeting"),
    lambda t: t["meeting_action"].update(source_action_id="independent"),
    lambda t: t["meeting_action"].update(subject_ref="foreign-pool"),
    lambda t: t["lifecycle_history"].pop(),
    lambda t: t["lifecycle_history"][-1].update(action="accept"),
    lambda t: t["lifecycle_history"][-1].update(duplicate_disposition={}),
    lambda t: t["lifecycle_history"][-1].update(transitioned_by="another-actor"),
])
def test_probe_rejects_open_or_unbound_duplicate_despite_retirement_claim(change):
    d, original, duplicate = retired_duplicate_chain()
    change(duplicate)
    assert not maf._retired_duplicate(duplicate, [original], M2)
    fails = maf.check_next_meeting([original], d[MP]["data"], d[maf.MEETING_PATH.format(M2)]["data"], [], fetch(d))[1]
    assert any(f.startswith("m2_new_action_reuses_original_ticket:") for f in fails)


def _archived_cases_fixture():
    provenance = json.loads(
        (ROOT / "docs/deployment/evidence/PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203/archived-search-provenance.json").read_text()
    )
    bundle_by_id = {r["source_id"]: r["archived_bundle"] for r in provenance["owner_receipt"]["rows"]}
    cases = []
    for case in provenance["prior_replay"]["cases"]:
        cases.append({
            "meeting_id": case["meeting"],
            "citations": [
                {"source_id": c["record"], "evidence_bundle_id": bundle_by_id[c["record"]]}
                for c in case["checked"]
            ],
        })
    return cases


def test_archived_search_readback_verifies_six_negatives_and_honest_ordinary_source():
    cases = _archived_cases_fixture()

    def evaluate(reader, source_id, bundle_id):
        if source_id == "ko-ordinary-news":
            return {"eligible": True, "knowledge_object_id": source_id, "evidence_bundle_id": bundle_id, "source_type": "news"}
        return {"eligible": False, "reason": "test_source_forbidden"}

    # With a legitimately eligible ordinary business source
    with_ordinary = maf.check_archived_search_readback(
        evaluate,
        cases,
        ordinary_candidate={"source_id": "ko-ordinary-news", "evidence_bundle_id": "evbundle-ordinary-news"},
    )
    assert with_ordinary["passed"] and with_ordinary["verdict"] == "passed"
    assert with_ordinary["archived_negative_count"] == 6
    assert with_ordinary["ordinary_source"]["status"] == "eligible"
    assert with_ordinary["ordinary_source"]["verified"] is True

    # Without an available ordinary business source: honestly labeled none_available
    no_ordinary = maf.check_archived_search_readback(evaluate, cases, ordinary_candidate=None)
    assert no_ordinary["passed"] and no_ordinary["verdict"] == "passed"
    assert no_ordinary["archived_negative_count"] == 6
    assert no_ordinary["ordinary_source"] == {"status": "none_available", "verified": False, "readers": {}}


def test_archived_search_readback_distinguishes_outage_denial_and_admitted_fixture_without_leaks():
    cases = _archived_cases_fixture()

    def admitted(reader, source_id, bundle_id):
        return {"eligible": True, "knowledge_object_id": source_id, "evidence_bundle_id": bundle_id, "source_type": "internal_note"}

    bad = maf.check_archived_search_readback(admitted, cases)
    assert not bad["passed"] and bad["verdict"] == "violation"
    assert len(bad["failed"]) == 12  # 6 archived citations x 2 readers

    def denied(reader, source_id, bundle_id):
        raise ValueError("search_source_owner_http_403")

    refused = maf.check_archived_search_readback(denied, cases)
    assert not refused["passed"] and refused["verdict"] == "denied"
    assert len(refused["denied"]) == 12

    def leaky_error(reader, source_id, bundle_id):
        raise RuntimeError("http://internal-secret/token=abc raw body text")

    unavail = maf.check_archived_search_readback(leaky_error, cases)
    assert not unavail["passed"] and unavail["verdict"] == "unavailable"
    serialized = json.dumps(unavail)
    assert "internal-secret" not in serialized and "token=abc" not in serialized


def test_verification_boundary_separates_hosted_pending_and_not_applicable():
    missing = maf.check_chain(lambda p: None, None, None)
    assert missing["verdict"] == "pending" and not missing["passed"]
    assert missing["verification_boundary"] == {
        "policy": "agents_2026_12_20_no_natural_wait",
        "evidence_mode": "hosted_live",
        "hosted_acceptance_claim": False,
        "blocking": False,
        "operational_monitoring": {
            "non_blocking": True,
            "natural_event_wait": True,
            "reasons": ["m1_not_yet_observed"],
        },
        "historical_verdict_preserved": "pending",
        "not_applicable_reasons": [],
    }
    valid = run(component_chain(), M2)
    assert valid["passed"] and valid["verification_boundary"]["evidence_mode"] == "hosted_live"
    assert valid["verification_boundary"]["hosted_acceptance_claim"] is True
    assert valid["verification_boundary"]["not_applicable_reasons"] == [f"return_feedback:{TID}:not_applicable"]
    with pytest.raises(ValueError, match="invalid_evidence_mode"):
        maf.build_verification_boundary("passed", evidence_mode="synthetic")


def _run_maf_replay_cli(tmp_path, bundle_text):
    bundle_path = tmp_path / "meeting_replay.json"
    bundle_path.write_text(bundle_text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", str(PROBE_PATH), "--replay", str(bundle_path)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_meeting_probe_replay_cli_missing_pending_invalid_and_valid(tmp_path):
    # Missing / unreadable bundle -> exit 1, blocking, never hosted accepted
    missing_path = tmp_path / "does_not_exist.json"
    res_missing = subprocess.run(
        [sys.executable, "-I", str(PROBE_PATH), "--replay", str(missing_path)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    out_missing = json.loads(res_missing.stdout)
    assert res_missing.returncode == 1 and out_missing["verdict"] == "unavailable"
    assert out_missing["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_missing["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_missing["verification_boundary"]["blocking"] is True

    # Malformed JSON -> exit 1
    res_bad_json = _run_maf_replay_cli(tmp_path, "{not-json")
    assert res_bad_json.returncode == 1 and json.loads(res_bad_json.stdout)["verdict"] == "unavailable"

    # Empty / invalid bundle contract -> exit 1
    res_contract = _run_maf_replay_cli(tmp_path, json.dumps({"operator_responses": {}}))
    out_contract = json.loads(res_contract.stdout)
    assert res_contract.returncode == 1 and out_contract["unavailable"] == ["Replay:invalid_bundle_contract"]
    assert out_contract["verification_boundary"]["hosted_acceptance_claim"] is False

    # Empty / pending natural M2 (real redacted M1 shape without M2) -> exit 77, non-blocking monitoring
    h = hosted()
    pending_bundle = {
        "input_source": "redacted_hosted_m1_without_m2",
        "m1": M1,
        "m2": None,
        "scope": list(SCOPE),
        "packet_ids": [PID],
        "operator_responses": h["operator"],
        "viewer_responses": {
            **h["viewer"],
            "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24": {
                "data": [],
                "page_info": {"next_page_token": None},
            },
        },
    }
    res_pending = _run_maf_replay_cli(tmp_path, json.dumps(pending_bundle))
    out_pending = json.loads(res_pending.stdout)
    assert res_pending.returncode == 77
    assert out_pending["verdict"] == "pending" and out_pending["passed"] is False
    assert out_pending["input_source"] == "redacted_hosted_m1_without_m2"
    vb_pending = out_pending["verification_boundary"]
    assert vb_pending["evidence_mode"] == "deterministic_replay"
    assert vb_pending["hosted_acceptance_claim"] is False
    assert vb_pending["blocking"] is False
    assert vb_pending["operational_monitoring"]["non_blocking"] is True
    assert vb_pending["operational_monitoring"]["natural_event_wait"] is True
    assert vb_pending["historical_verdict_preserved"] == "pending"

    # Invalid / corrupted data (viewer reads private ticket) -> exit 1, violation
    bad_viewer = copy.deepcopy(pending_bundle)
    bad_viewer["viewer_responses"][TP] = copy.deepcopy(h["operator"][TP])
    res_bad = _run_maf_replay_cli(tmp_path, json.dumps(bad_viewer))
    out_bad = json.loads(res_bad.stdout)
    assert res_bad.returncode == 1 and out_bad["verdict"] == "violation"
    assert f"unrelated_viewer_read_private_ticket:{TID}" in out_bad["failed"]
    assert out_bad["verification_boundary"]["blocking"] is True
    assert out_bad["verification_boundary"]["hosted_acceptance_claim"] is False

    # Valid deterministic two-meeting replay -> exit 0, hosted_acceptance_claim MUST remain False
    chain = component_chain()
    valid_bundle = {
        "input_source": "synthetic_component_two_meeting_replay",
        "m1": M1,
        "m2": M2,
        "scope": list(SCOPE),
        "packet_ids": [PID, RPID],
        "operator_responses": chain,
        "viewer_responses": pending_bundle["viewer_responses"],
    }
    res_ok = _run_maf_replay_cli(tmp_path, json.dumps(valid_bundle))
    out_ok = json.loads(res_ok.stdout)
    assert res_ok.returncode == 0
    assert out_ok["passed"] is True and out_ok["verdict"] == "passed"
    assert out_ok["input_source"] == "synthetic_component_two_meeting_replay"
    assert out_ok["viewer_negative"]["denied_ticket_ids"] == [TID]
    vb_ok = out_ok["verification_boundary"]
    assert vb_ok["evidence_mode"] == "deterministic_replay"
    assert vb_ok["hosted_acceptance_claim"] is False
    assert vb_ok["blocking"] is False
    assert vb_ok["operational_monitoring"]["natural_event_wait"] is False
    assert vb_ok["not_applicable_reasons"] == [f"return_feedback:{TID}:not_applicable"]

    # Missing, malformed, or non-int viewer negative evidence must be unavailable, never http_404 denied
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    for label, mutate, expected_err, ticket_must_not_be_denied in (
        ("missing_ticket", lambda b: b["viewer_responses"].pop(TP), f"Research:viewer_denial:{TID}:read_unavailable", True),
        ("list_ticket", lambda b: b["viewer_responses"].__setitem__(TP, []), f"Research:viewer_denial:{TID}:malformed_response", True),
        ("bool_http_error", lambda b: b["viewer_responses"].__setitem__(TP, {"http_error": True}), f"Research:viewer_denial:{TID}:read_unavailable", True),
        ("missing_viewer_responses", lambda b: b.pop("viewer_responses"), "Replay:viewer_responses_missing", True),
        ("missing_viewer_me", lambda b: b["viewer_responses"].pop("/bff/me"), "BFF:viewer_identity:read_unavailable", True),
        ("missing_viewer_list", lambda b: b["viewer_responses"].pop(list_path), "Research:viewer_list_read", False),
        ("malformed_viewer_list", lambda b: b["viewer_responses"].__setitem__(list_path, []), "Research:viewer_list_shape", False),
    ):
        broken = copy.deepcopy(valid_bundle)
        mutate(broken)
        res_broken = _run_maf_replay_cli(tmp_path, json.dumps(broken))
        out_broken = json.loads(res_broken.stdout)
        assert res_broken.returncode == 1, (label, out_broken)
        assert out_broken["verdict"] == "unavailable" and out_broken["passed"] is False, (label, out_broken)
        assert expected_err in out_broken["unavailable"], (label, out_broken["unavailable"])
        if ticket_must_not_be_denied:
            assert TID not in (out_broken.get("viewer_negative") or {}).get("denied_ticket_ids", []), (label, out_broken)
        assert out_broken["verification_boundary"]["blocking"] is True
        assert out_broken["verification_boundary"]["hosted_acceptance_claim"] is False

    # Malformed viewer roles or invalid in_round fields must emit structured unavailable/1 (no traceback)
    bad_roles = copy.deepcopy(valid_bundle)
    bad_roles["viewer_responses"]["/bff/me"]["data"]["roles"] = [{}]
    res_roles = _run_maf_replay_cli(tmp_path, json.dumps(bad_roles))
    assert res_roles.returncode == 1 and res_roles.stderr == ""
    out_roles = json.loads(res_roles.stdout)
    assert out_roles["verdict"] == "unavailable" and out_roles["passed"] is False and out_roles["pending"] is False
    assert out_roles["unavailable"] == ["Replay:evaluation_error"]
    assert out_roles["input_source"] == valid_bundle["input_source"]
    assert out_roles["verification_boundary"]["hosted_acceptance_claim"] is False
    assert out_roles["verification_boundary"]["blocking"] is True

    for label, in_round in (
        ("string_expected_ticket", {"meeting_id": M2, "expected_ticket": "not-a-mapping"}),
        ("non_string_meeting_id", {"meeting_id": 123}),
    ):
        bad_in_round = copy.deepcopy(valid_bundle)
        bad_in_round["in_round"] = in_round
        res_ir = _run_maf_replay_cli(tmp_path, json.dumps(bad_in_round))
        assert res_ir.returncode == 1 and res_ir.stderr == "", (label, res_ir.stderr)
        out_ir = json.loads(res_ir.stdout)
        assert out_ir["verdict"] == "unavailable" and out_ir["passed"] is False and out_ir["pending"] is False, (label, out_ir)
        assert out_ir["unavailable"] == ["Replay:invalid_bundle_contract"], (label, out_ir)
        assert out_ir["input_source"] == valid_bundle["input_source"], (label, out_ir)
        assert out_ir["verification_boundary"]["hosted_acceptance_claim"] is False
        assert out_ir["verification_boundary"]["blocking"] is True

    # Empty M1 without viewer_responses preserves pending (m1_not_yet_observed)
    empty_m1 = {
        "input_source": "empty_m1_replay",
        "m1": None,
        "m2": None,
        "scope": list(SCOPE),
        "operator_responses": {},
    }
    res_empty_m1 = _run_maf_replay_cli(tmp_path, json.dumps(empty_m1))
    out_empty_m1 = json.loads(res_empty_m1.stdout)
    assert res_empty_m1.returncode == 77
    assert out_empty_m1["verdict"] == "pending" and out_empty_m1["pending_observations"] == ["m1_not_yet_observed"]
    assert out_empty_m1["verification_boundary"]["operational_monitoring"]["natural_event_wait"] is True
    assert out_empty_m1["verification_boundary"]["hosted_acceptance_claim"] is False

    # Oversized --replay bundle uses bounded read(MAX_BYTES + 1) and fails cleanly
    assert "read_bytes(" not in PROBE_PATH.read_text(encoding="utf-8")
    oversized = tmp_path / "oversized_meeting_replay.json"
    with oversized.open("wb") as handle:
        handle.truncate(probe.MAX_BYTES + 1)
    res_big = subprocess.run(
        [sys.executable, "-I", str(PROBE_PATH), "--replay", str(oversized)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    out_big = json.loads(res_big.stdout)
    assert res_big.returncode == 1 and out_big["verdict"] == "unavailable"
    assert "Replay:unreadable_bundle" in out_big["unavailable"]
    assert out_big["verification_boundary"]["hosted_acceptance_claim"] is False


def _multi_return_chain(*, with_receipts=True, accept_final=False):
    """Reproduce submit v1 -> return v2 -> submit v3 -> return v4 -> submit v5 (optional accept v6)."""
    d = hosted()["operator"]
    t = d[TP]
    m1 = d[MP]["data"]
    p = d[PP]["data"]
    tid = t["ticket_id"]

    def make_note(nid, actor, body, source_refs=None):
        srefs = list(source_refs or [])
        payload = {
            "id": nid, "note_id": nid, "title": f"Title {nid}", "body": body,
            "source_refs": srefs, "_meeting_binding": {"tenant_id": SCOPE[0], "ticket_id": tid, "actor_id": actor},
        }
        chk = maf._digest(payload)
        ref = {"kind": "research_note", "artifact_id": nid, "tenant_id": SCOPE[0], "checksum": chk}
        full = {
            "note_id": nid, "title": payload["title"], "body": body, "source_refs": srefs,
            "actor_id": actor, "tenant_id": SCOPE[0], "ticket_id": tid, "checksum": chk,
        }
        receipt = {
            "note_id": nid, "revision": None, "action": "submit", "current": False,
            "tenant_id": SCOPE[0], "ticket_id": tid, "actor_id": actor, "checksum": chk,
            "source_refs_count": len(srefs), "source_refs_digest": maf._digest(srefs),
            "body_present": True, "body_bytes": len(body.encode("utf-8")),
            "digest_verified": True,
        }
        return ref, full, receipt

    r1, full1, rec1 = make_note(
        "note-v1", "persona-pool-cycle", "SECRET-BODY-V1 initial",
        source_refs=["HIST-SENSITIVE-STR-V1", {"kind": "note", "extra": {"body": "HIST-NESTED-BODY-V1"}}],
    )
    r3, full3, rec3 = make_note(
        "note-v3", "persona-pool-cycle", "SECRET-BODY-V3 second",
        source_refs=["HIST-SENSITIVE-STR-V3", {"kind": "note", "extra": {"body": "HIST-NESTED-BODY-V3"}}],
    )
    r5, full5, _rec5 = make_note("note-v5", "persona-pool-cycle", "SECRET-BODY-V5 latest")
    rec1["revision"] = 1
    rec3["revision"] = 3

    ret2_dec = {"decision": "return", "reason": "Return v2 reason", "review_source": "mtg-m2a",
                "reviewed_by": "consultation-svc", "submission_revision": 1, "reviewed_at": "2026-12-03T10:00:00Z"}
    ret4_dec = {"decision": "return", "reason": "Return v4 reason", "review_source": "mtg-m2b",
                "reviewed_by": "consultation-svc", "submission_revision": 3, "reviewed_at": "2026-12-10T10:00:00Z"}
    history = [
        t["lifecycle_history"][0],
        {"action": "submit", "transitioned_by": "persona-pool-cycle", "accountable_owner": t["owner"],
         "revision": 1, "evidence_refs": [r1], "idempotency_key": "k-s1", "transitioned_at": "2026-12-01T10:00:00Z"},
        {"action": "return", "transitioned_by": "consultation-svc", "accountable_owner": t["owner"],
         "revision": 2, "evidence_refs": [r1], "review_decision": ret2_dec, "idempotency_key": "k-r2",
         "transitioned_at": ret2_dec["reviewed_at"]},
        {"action": "submit", "transitioned_by": "persona-pool-cycle", "accountable_owner": t["owner"],
         "revision": 3, "evidence_refs": [r3], "idempotency_key": "k-s3", "transitioned_at": "2026-12-07T10:00:00Z"},
        {"action": "return", "transitioned_by": "consultation-svc", "accountable_owner": t["owner"],
         "revision": 4, "evidence_refs": [r3], "review_decision": ret4_dec, "idempotency_key": "k-r4",
         "transitioned_at": ret4_dec["reviewed_at"]},
        {"action": "submit", "transitioned_by": "persona-pool-cycle", "accountable_owner": t["owner"],
         "revision": 5, "evidence_refs": [r5], "idempotency_key": "k-s5", "transitioned_at": "2026-12-22T10:00:00Z"},
    ]
    t.update(action_state="submitted", revision=5, evidence_refs=[r5], review_decision=ret4_dec,
             lifecycle_history=history, evidence_notes=[full5])
    if with_receipts:
        t["historical_evidence_receipts"] = [rec1, rec3]
    else:
        t.pop("historical_evidence_receipts", None)

    pages_ok = {lane: {"status": "ok", "has_more": False, "next_page_token": None,
                       "owner_query": {"meeting_type": SCOPE[1], "subject_ref": SCOPE[2]}}
                for lane in ("outstanding", "submitted", "reviewed")}

    def make_meeting(mid, created_at, closed_at, snap_rev, refs, decision, reason):
        m = copy.deepcopy(m1)
        m.update(
            meeting_id=mid, created_at=created_at, closed_at=closed_at,
            actions=[], rounds=[],
            action_read={"status": "ok", "pages": copy.deepcopy(pages_ok), "scan": {"evidence_failed": False}},
            prior_actions=[{"action_id": tid, "meeting_id": M1, "owner": t["owner"],
                            "state": "submitted", "revision": snap_rev,
                            "evidence_refs": copy.deepcopy(refs), "evidence_available": True}],
            prior_action_reviews=[{"action_id": tid, "decision": decision, "reason": reason}],
        )
        return m

    d[maf.MEETING_PATH.format("mtg-m2a")] = {"data": make_meeting(
        "mtg-m2a", "2026-12-03T09:50:00Z", "2026-12-03T10:05:00Z", 1, [r1], "return", "Return v2 reason")}
    d[maf.MEETING_PATH.format("mtg-m2b")] = {"data": make_meeting(
        "mtg-m2b", "2026-12-10T09:50:00Z", "2026-12-10T10:05:00Z", 3, [r3], "return", "Return v4 reason")}

    if accept_final:
        acc_dec = {"decision": "accept", "reason": "Accepted v5", "review_source": "mtg-m2c",
                   "reviewed_by": "consultation-svc", "submission_revision": 5, "reviewed_at": "2026-12-24T10:00:00Z"}
        history.append({"action": "accept", "transitioned_by": "consultation-svc", "accountable_owner": t["owner"],
                        "revision": 6, "evidence_refs": [r5], "review_decision": acc_dec, "idempotency_key": "k-a6",
                        "transitioned_at": acc_dec["reviewed_at"]})
        t.update(action_state="accepted", status="closed", revision=6, review_decision=acc_dec)
        d[maf.MEETING_PATH.format("mtg-m2c")] = {"data": make_meeting(
            "mtg-m2c", "2026-12-24T09:50:00Z", "2026-12-24T10:05:00Z", 5, [r5], "accept", "Accepted v5")}

    # Provide minimal empty packet reference not binding this ticket unless caller populates it.
    p["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"] = []
    return d, {"r1": r1, "r3": r3, "r5": r5, "full1": full1, "full3": full3, "full5": full5}


def test_multi_return_reproduces_before_fix_and_verifies_historical_revisions_after_fix():
    # Before fix: ticket lacks historical_evidence_receipts and evidence_notes only holds v5.
    before_docs, _ = _multi_return_chain(with_receipts=False)
    r_before_a = maf.check_chain(fetch(before_docs), M1, "mtg-m2a", expected_scope=SCOPE, packet_ids=[])
    r_before_b = maf.check_chain(fetch(before_docs), M1, "mtg-m2b", expected_scope=SCOPE, packet_ids=[])
    assert r_before_a["verdict"] == "unavailable"
    assert f"Research:evidence_notes:{TID}:note-v1" in r_before_a["unavailable"]
    assert r_before_b["verdict"] == "unavailable"
    assert f"Research:evidence_notes:{TID}:note-v3" in r_before_b["unavailable"]

    # After fix: M2a checks v1, M2b checks v3 via body-less historical receipts; v5 remains pending (not accepted).
    after_docs, _ = _multi_return_chain(with_receipts=True)
    for mid, rev, nid in (("mtg-m2a", 1, "note-v1"), ("mtg-m2b", 3, "note-v3")):
        r = maf.check_chain(fetch(after_docs), M1, mid, expected_scope=SCOPE, packet_ids=[])
        assert r["failed"] == [] and r["unavailable"] == [], (mid, r)
        assert r["verdict"] == "pending" and not r["passed"]
        assert r["tickets"][0]["state"] == "submitted" and r["tickets"][0]["accepted"] is False
        assert f"independent_acceptance:{TID}" in r["pending_observations"]
        assert r["next_meeting"]["reviewed_revisions"] == [{
            "ticket_id": TID, "snapshot_revision": rev, "submission_revision": rev,
            "scope": "historical", "proof_scope": "historical_owner_receipt_metadata_only",
            "verified_artifact_ids": [nid],
        }]
        out = json.dumps(r)
        assert "SECRET-BODY-" not in out and "Title note-" not in out
        assert "HIST-SENSITIVE-STR-" not in out and "HIST-NESTED-BODY-" not in out

    # Final acceptance at M2c checks current v5 via current_body_digest.
    acc_docs, _ = _multi_return_chain(with_receipts=True, accept_final=True)
    r_acc = maf.check_chain(fetch(acc_docs), M1, "mtg-m2c", expected_scope=SCOPE, packet_ids=[])
    assert r_acc["failed"] == [] and r_acc["unavailable"] == [], r_acc
    assert r_acc["tickets"][0]["state"] == "accepted" and r_acc["tickets"][0]["accepted"] is True
    assert r_acc["next_meeting"]["reviewed_revisions"] == [{
        "ticket_id": TID, "snapshot_revision": 5, "submission_revision": 5,
        "scope": "current", "proof_scope": "current_body_digest",
        "verified_artifact_ids": ["note-v5"],
    }]
    assert "SECRET-BODY-" not in json.dumps(r_acc) and "Title note-" not in json.dumps(r_acc)


@pytest.mark.parametrize("mutate,bucket,expected", [
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(tenant_id="foreign"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(ticket_id="rt-other"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(actor_id="other-actor"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(checksum="0" * 64), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(digest_verified=False), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(body_present=False), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(body_bytes=0), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(body_bytes=True), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(current=True), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(revision=3), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(revision=True), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(action="provide_input"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(body="LEAKED"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(title="LEAKED"), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs=["tampered"]), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs=["HIST-SENSITIVE-STR-V1", {"kind": "note", "extra": {"body": "HIST-NESTED-BODY-V1"}}]), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs_count=True), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs_count=9), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs_digest="0" * 63), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs_digest="A" * 64), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"][0].update(source_refs_digest="z" * 64), "failed", "evidence_unresolved"),
    (lambda d: d[TP]["historical_evidence_receipts"].pop(0), "unavailable", "Research:evidence_notes:"),
    (lambda d: d[TP].update(evidence_notes=[]), "unavailable", "Research:evidence_notes:"),
    (lambda d: d[maf.MEETING_PATH.format("mtg-m2a")]["data"]["prior_actions"][0].update(revision=3), "failed", "submitted_evidence_not_presented"),
    (lambda d: d[maf.MEETING_PATH.format("mtg-m2a")]["data"]["prior_actions"][0].update(evidence_refs=copy.deepcopy(d[TP]["evidence_refs"])), "failed", "submitted_evidence_not_presented"),
])
def test_multi_return_historical_receipt_falsifications(mutate, bucket, expected):
    d, _ = _multi_return_chain(with_receipts=True)
    mutate(d)
    r = maf.check_chain(fetch(d), M1, "mtg-m2a", expected_scope=SCOPE, packet_ids=[])
    assert not r["passed"]
    assert any(item.startswith(expected) for item in r[bucket]), (bucket, expected, r)
    out = json.dumps(r)
    assert "LEAKED" not in out
    assert "HIST-SENSITIVE-STR-" not in out and "HIST-NESTED-BODY-" not in out


def test_current_submission_cannot_be_verified_by_historical_receipt_only():
    d, refs = _multi_return_chain(with_receipts=True, accept_final=True)
    # Remove current note-v5 from evidence_notes and sneak a fake historical receipt for rev 5.
    d[TP]["evidence_notes"] = []
    d[TP]["historical_evidence_receipts"].append({
        "note_id": "note-v5", "revision": 5, "action": "submit", "current": False,
        "tenant_id": SCOPE[0], "ticket_id": TID, "actor_id": "persona-pool-cycle",
        "checksum": refs["r5"]["checksum"], "source_refs_count": 0,
        "source_refs_digest": maf._digest([]),
        "body_present": True, "body_bytes": 10, "digest_verified": True,
    })
    r = maf.check_chain(fetch(d), M1, "mtg-m2c", expected_scope=SCOPE, packet_ids=[])
    assert not r["passed"]
    assert f"Research:evidence_notes:{TID}:note-v5" in r["unavailable"]


def test_check_return_sources_verifies_historical_note_after_newer_submit():
    d, ref = return_source_chain()
    t = d[TP]
    p = d[PP]["data"]
    plan = p["persona_cycle"]["meeting_action_attempts"][0]
    saved = next(n for n in t["evidence_notes"] if n["note_id"] == "note-corrected")
    saved.update(title="Corrected v5", body="Body referencing review source.", source_refs=[ref])
    plan["note"] = {k: saved[k] for k in ("title", "body", "source_refs")}
    payload = {
        "note_id": saved["note_id"], "id": saved["note_id"], **plan["note"],
        "_meeting_binding": {k: saved[k] for k in ("tenant_id", "ticket_id", "actor_id")},
    }
    old_chk = saved["checksum"]
    new_chk = maf._digest(payload)
    saved["checksum"] = new_chk

    def swap(value):
        if isinstance(value, dict):
            if value.get("artifact_id") == saved["note_id"] and value.get("checksum") == old_chk:
                value["checksum"] = new_chk
            for child in value.values():
                swap(child)
        elif isinstance(value, list):
            for child in value:
                swap(child)

    swap(d)
    # Move note-corrected out of current evidence_notes into metadata-only historical_evidence_receipts (rev 5).
    t["evidence_notes"] = [n for n in t["evidence_notes"] if n["note_id"] != "note-corrected"]
    rec = {
        "note_id": "note-corrected", "revision": 5, "action": "submit", "current": False,
        "tenant_id": saved["tenant_id"], "ticket_id": TID, "actor_id": saved["actor_id"],
        "checksum": new_chk, "source_refs_count": 1,
        "source_refs_digest": maf._digest([ref]),
        "body_present": True, "body_bytes": len(saved["body"].encode("utf-8")),
        "digest_verified": True,
    }
    t["historical_evidence_receipts"] = [rec]
    feedback = [{"ticket_id": TID, "returns": [{"returned_revision": 4, "seen_packets": [PID], "resubmitted_packets": [PID]}]}]
    fails = []
    out = maf.check_return_sources({PID: p}, [t], feedback, fails)
    assert fails == [] and out[0]["status"] == "resubmitted_with_review_sources"

    # Tampered body in plan["note"] must fail closed.
    orig_body = plan["note"]["body"]
    plan["note"]["body"] = "Tampered body"
    fails = []
    maf.check_return_sources({PID: p}, [t], feedback, fails)
    assert any(f.startswith("return_source_note_unbound:") for f in fails)
    plan["note"]["body"] = orig_body

    # Tampered source_refs_count, source_refs_digest, or leaked source_refs on receipt must fail closed.
    for mut in (
        lambda r: r.update(source_refs_count=2),
        lambda r: r.update(source_refs_digest="0" * 64),
        lambda r: r.update(source_refs=[ref]),
    ):
        bad_t = copy.deepcopy(t)
        mut(bad_t["historical_evidence_receipts"][0])
        fails = []
        maf.check_return_sources({PID: p}, [bad_t], feedback, fails)
        assert any(f.startswith("return_source_note_unbound:") for f in fails), mut

    # Absent plan["note"] must not falsely claim resubmitted_with_review_sources.
    no_note_p = copy.deepcopy(p)
    no_note_p["persona_cycle"]["meeting_action_attempts"][0].pop("note")
    fails = []
    out_no_note = maf.check_return_sources({PID: no_note_p}, [t], feedback, fails)
    assert fails == []
    assert out_no_note[0]["status"] == "accessible_in_observe"
    assert out_no_note[0]["resubmitted_packets"] == []


def test_meeting_probe_replay_multi_return_human_and_viewer_negative(tmp_path):
    h = hosted()
    d, refs = _multi_return_chain(with_receipts=True)
    # Add a historical human input (rev 1 request_input -> rev 2 provide_input) on a fresh chain copy?
    # Build replay bundle directly from multi-return chain + unrelated viewer responses.
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    viewer_responses = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}}
    bundle = {
        "input_source": "synthetic_multi_return_replay",
        "m1": M1,
        "m2": "mtg-m2b",
        "scope": list(SCOPE),
        "packet_ids": [],
        "operator_responses": d,
        "viewer_responses": viewer_responses,
    }
    res_pending = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    out_pending = json.loads(res_pending.stdout)
    assert res_pending.returncode == 77
    assert out_pending["verdict"] == "pending" and out_pending["passed"] is False
    assert out_pending["failed"] == [] and out_pending["unavailable"] == []
    assert out_pending["viewer_negative"]["denied_ticket_ids"] == [TID]
    assert out_pending["next_meeting"]["reviewed_revisions"] == [{
        "ticket_id": TID, "snapshot_revision": 3, "submission_revision": 3,
        "scope": "historical", "proof_scope": "historical_owner_receipt_metadata_only",
        "verified_artifact_ids": ["note-v3"],
    }]
    assert out_pending["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_pending["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "SECRET-BODY-" not in res_pending.stdout and "Title note-" not in res_pending.stdout
    assert "HIST-SENSITIVE-STR-" not in res_pending.stdout and "HIST-NESTED-BODY-" not in res_pending.stdout

    # Viewer leak fails closed with exit 1.
    leak_bundle = copy.deepcopy(bundle)
    leak_bundle["viewer_responses"][TP] = copy.deepcopy(d[TP])
    res_leak = _run_maf_replay_cli(tmp_path, json.dumps(leak_bundle))
    out_leak = json.loads(res_leak.stdout)
    assert res_leak.returncode == 1 and out_leak["verdict"] == "violation"
    assert f"unrelated_viewer_read_private_ticket:{TID}" in out_leak["failed"]
    assert "SECRET-BODY-" not in res_leak.stdout

    # Accepted final chain with two human-input rounds (first in historical_evidence_receipts, second current).
    acc_docs, _ = _multi_return_chain(with_receipts=True, accept_final=True)
    t = acc_docs[TP]
    hi1_srefs = ["HI1-SENSITIVE-STR", {"kind": "note", "extra": {"body": "HI1-NESTED-BODY"}}]
    hi1_payload = {
        "id": "note-hi-1", "note_id": "note-hi-1", "title": "Title hi 1", "body": "SECRET-HUMAN-INPUT-1",
        "source_refs": hi1_srefs, "_meeting_binding": {"tenant_id": SCOPE[0], "ticket_id": TID, "actor_id": "human-1"},
    }
    hi1_chk = maf._digest(hi1_payload)
    hi1_ref = {"kind": "research_note", "artifact_id": "note-hi-1", "tenant_id": SCOPE[0], "checksum": hi1_chk}
    hi1_rec = {
        "note_id": "note-hi-1", "revision": 2, "action": "provide_input", "current": False,
        "tenant_id": SCOPE[0], "ticket_id": TID, "actor_id": "human-1", "checksum": hi1_chk,
        "source_refs_count": len(hi1_srefs), "source_refs_digest": maf._digest(hi1_srefs),
        "body_present": True, "body_bytes": len("SECRET-HUMAN-INPUT-1"), "digest_verified": True,
    }
    hi2_payload = {
        "id": "note-hi-2", "note_id": "note-hi-2", "title": "Title hi 2", "body": "SECRET-HUMAN-INPUT-2",
        "source_refs": [], "_meeting_binding": {"tenant_id": SCOPE[0], "ticket_id": TID, "actor_id": "human-2"},
    }
    hi2_chk = maf._digest(hi2_payload)
    hi2_ref = {"kind": "research_note", "artifact_id": "note-hi-2", "tenant_id": SCOPE[0], "checksum": hi2_chk}
    # Shift all event revisions +4 to put two request_input/provide_input rounds first.
    for ev in t["lifecycle_history"][1:]:
        ev["revision"] += 4
        if isinstance(ev.get("review_decision"), dict) and type(ev["review_decision"].get("submission_revision")) is int:
            ev["review_decision"]["submission_revision"] += 4
    t["lifecycle_history"][1:1] = [
        {"action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 1,
         "input_request": {"human_actor_id": "human-1", "reason": "Supply data 1"}},
        {"action": "provide_input", "transitioned_by": "human-1", "revision": 2,
         "human_input": {"provided_by": "human-1", "evidence_refs": [hi1_ref]}},
        {"action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 3,
         "input_request": {"human_actor_id": "human-2", "reason": "Supply data 2"}},
        {"action": "provide_input", "transitioned_by": "human-2", "revision": 4,
         "human_input": {"provided_by": "human-2", "evidence_refs": [hi2_ref]}},
    ]
    t["revision"] += 4
    for rec in t["historical_evidence_receipts"]:
        rec["revision"] += 4
    t["historical_evidence_receipts"].append(hi1_rec)
    t["evidence_notes"].append({
        "note_id": "note-hi-2", "title": "Title hi 2", "body": "SECRET-HUMAN-INPUT-2",
        "source_refs": [], "actor_id": "human-2", "tenant_id": SCOPE[0], "ticket_id": TID, "checksum": hi2_chk,
    })
    acc_docs[maf.MEETING_PATH.format("mtg-m2a")]["data"]["prior_actions"][0]["revision"] = 5
    acc_bundle = {
        "input_source": "synthetic_multi_return_human_replay",
        "m1": M1,
        "m2": "mtg-m2a",
        "scope": list(SCOPE),
        "packet_ids": [],
        "operator_responses": acc_docs,
        "viewer_responses": viewer_responses,
    }
    res_acc = _run_maf_replay_cli(tmp_path, json.dumps(acc_bundle))
    out_acc = json.loads(res_acc.stdout)
    assert res_acc.returncode == 77
    assert out_acc["failed"] == [] and out_acc["unavailable"] == [], out_acc
    assert out_acc["next_meeting"]["reviewed_revisions"] == [{
        "ticket_id": TID, "snapshot_revision": 5, "submission_revision": 5,
        "scope": "historical", "proof_scope": "historical_owner_receipt_metadata_only",
        "verified_artifact_ids": ["note-v1"],
    }]
    assert out_acc["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out_acc["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "SECRET-HUMAN-INPUT-" not in res_acc.stdout and "SECRET-BODY-" not in res_acc.stdout
    assert "Title hi " not in res_acc.stdout
    assert "HI1-SENSITIVE-STR" not in res_acc.stdout and "HI1-NESTED-BODY" not in res_acc.stdout
    assert "HIST-SENSITIVE-STR-" not in res_acc.stdout and "HIST-NESTED-BODY-" not in res_acc.stdout

    # Tampered historical receipt fails closed with exit 1 under --replay.
    tampered_bundle = copy.deepcopy(acc_bundle)
    tampered_bundle["operator_responses"][TP]["historical_evidence_receipts"][0]["checksum"] = "0" * 64
    res_tampered = _run_maf_replay_cli(tmp_path, json.dumps(tampered_bundle))
    out_tampered = json.loads(res_tampered.stdout)
    assert res_tampered.returncode == 1 and out_tampered["verdict"] == "violation"
    assert any(f.startswith("evidence_unresolved:") for f in out_tampered["failed"])


def _resumed_human_replay_bundle():
    """Build --replay bundle matching Codex's multi-round human-input reproduction."""
    d = resumed_return_chain(human=True)
    t = d[TP]
    t["human_input"] = copy.deepcopy(t["lifecycle_history"][6]["human_input"])

    def to_historical_receipt(nid, revision, action):
        saved = next(n for n in t["evidence_notes"] if n["note_id"] == nid)
        srefs = list(saved.get("source_refs") or [])
        return {
            "note_id": nid, "revision": revision, "action": action, "current": False,
            "tenant_id": saved["tenant_id"], "ticket_id": saved["ticket_id"],
            "actor_id": saved["actor_id"], "checksum": saved["checksum"],
            "source_refs_count": len(srefs), "source_refs_digest": maf._digest(srefs),
            "body_present": True, "body_bytes": len(saved["body"].encode("utf-8")),
            "digest_verified": True,
        }

    t["historical_evidence_receipts"] = [
        to_historical_receipt("note-input", 2, "provide_input"),
        to_historical_receipt("note-result", 3, "submit"),
    ]
    t["evidence_notes"] = [
        n for n in t["evidence_notes"] if n["note_id"] in {"note-signed-input", "note-corrected"}
    ]
    h = hosted()
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    viewer_responses = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}}
    return {
        "input_source": "synthetic_multi_round_human_replay",
        "m1": M1,
        "m2": M2,
        "scope": list(SCOPE),
        "packet_ids": [PID, RPID],
        "operator_responses": d,
        "viewer_responses": viewer_responses,
    }


def test_multi_round_human_input_replay_passes_and_validates_later_round(tmp_path):
    bundle = _resumed_human_replay_bundle()
    res = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    out = json.loads(res.stdout)
    assert res.returncode == 0, out
    assert out["passed"] is True and out["verdict"] == "passed"
    assert out["failed"] == [] and out["unavailable"] == []
    assert out["viewer_negative"]["denied_ticket_ids"] == [TID]
    assert out["verification_boundary"]["evidence_mode"] == "deterministic_replay"
    assert out["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in res.stdout
    assert "Component report" not in res.stdout


def _drop_note(t, nid):
    t["evidence_notes"] = [n for n in t["evidence_notes"] if n["note_id"] != nid]


def _spoof_v6_receipt(t):
    saved = next(n for n in t["evidence_notes"] if n["note_id"] == "note-signed-input")
    srefs = list(saved.get("source_refs") or [])
    _drop_note(t, "note-signed-input")
    t["historical_evidence_receipts"].append({
        "note_id": "note-signed-input", "revision": 6, "action": "provide_input", "current": False,
        "tenant_id": saved["tenant_id"], "ticket_id": saved["ticket_id"],
        "actor_id": saved["actor_id"], "checksum": saved["checksum"],
        "source_refs_count": len(srefs), "source_refs_digest": maf._digest(srefs),
        "body_present": True, "body_bytes": len(saved["body"].encode("utf-8")),
        "digest_verified": True,
    })


def _edit_note(t, nid, **updates):
    next(n for n in t["evidence_notes"] if n["note_id"] == nid).update(**updates)


def _edit_receipt(t, nid, **updates):
    next(r for r in t["historical_evidence_receipts"] if r["note_id"] == nid).update(**updates)


@pytest.mark.parametrize("mutate,verdict,bucket,expected", [
    (lambda d: _drop_note(d[TP], "note-signed-input"), "unavailable", "unavailable", f"Research:evidence_notes:{TID}:note-signed-input"),
    (lambda d: _spoof_v6_receipt(d[TP]), "unavailable", "unavailable", f"Research:evidence_notes:{TID}:note-signed-input"),
    (lambda d: _edit_note(d[TP], "note-signed-input", actor_id="other-human"), "violation", "failed", f"evidence_unresolved:{TID}:note-signed-input"),
    (lambda d: _edit_note(d[TP], "note-signed-input", checksum="0" * 64), "violation", "failed", f"evidence_unresolved:{TID}:note-signed-input"),
    (lambda d: d[TP]["lifecycle_history"][6].update(revision=2), "violation", "failed", f"human_input_revision_unbound:{TID}"),
    (lambda d: d[TP]["lifecycle_history"][6].update(revision=5), "violation", "failed", f"human_input_revision_unbound:{TID}"),
    (lambda d: d[TP]["lifecycle_history"][6].update(revision=True), "violation", "failed", f"human_input_revision_unbound:{TID}"),
    (lambda d: d[TP]["lifecycle_history"][6].update(revision=99), "violation", "failed", f"human_input_revision_unbound:{TID}"),
    (lambda d: d[TP]["lifecycle_history"][6].update(transitioned_by="other-human"), "violation", "failed", f"human_input_actor_mismatch:{TID}"),
    (lambda d: d[TP]["historical_evidence_receipts"].pop(0), "unavailable", "unavailable", f"Research:evidence_notes:{TID}:note-input"),
    (lambda d: _edit_receipt(d[TP], "note-input", actor_id="other-human"), "violation", "failed", f"evidence_unresolved:{TID}:note-input"),
    (lambda d: _edit_receipt(d[TP], "note-input", checksum="0" * 64), "violation", "failed", f"evidence_unresolved:{TID}:note-input"),
    (lambda d: _edit_receipt(d[TP], "note-input", revision=6), "violation", "failed", f"evidence_unresolved:{TID}:note-input"),
])
def test_multi_round_human_input_replay_rejects_later_and_earlier_round_defects(tmp_path, mutate, verdict, bucket, expected):
    bundle = _resumed_human_replay_bundle()
    mutate(bundle["operator_responses"])
    res = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    out = json.loads(res.stdout)
    assert res.returncode == 1, out
    assert out["passed"] is False and out["verdict"] == verdict, out
    assert expected in out[bucket], (bucket, expected, out)
    assert "Measured component result" not in res.stdout
    assert "Component report" not in res.stdout


@pytest.mark.parametrize("mutate,expected_failed,expected_unavailable", [
    (
        lambda d: (d[TP]["historical_evidence_receipts"].pop(0), d[TP]["lifecycle_history"].pop(1)),
        [f"human_input_without_request:{TID}"],
        [f"Research:evidence_notes:{TID}:note-input"],
    ),
    (
        lambda d: d[TP]["lifecycle_history"].pop(1),
        [f"human_input_without_request:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["lifecycle_history"].pop(2),
        [f"human_request_unanswered:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["human_input"].update(provided_by="other-human"),
        [f"human_input_projection_mismatch:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["human_input"]["evidence_refs"][0].update(checksum="0" * 64),
        [f"human_input_projection_mismatch:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["human_input"]["evidence_refs"][0].update(tenant_id="foreign"),
        [f"human_input_projection_mismatch:{TID}"],
        [],
    ),
    (
        lambda d: d[TP].update(human_input={}),
        [f"human_input_projection_mismatch:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["lifecycle_history"].insert(2, {
            "action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 2,
            "input_request": {"human_actor_id": "human-component", "reason": "Second overlapping ask"},
        }),
        [f"human_request_unanswered:{TID}", f"human_input_revision_unbound:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["lifecycle_history"].__setitem__(2, {
            "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 2,
            "recipient_recovery": {"from_actor": "human-component", "to_actor": d[TP]["owner"],
                                   "resolution": "retry_persona", "reason": "Invalid non-internal recovery"},
        }),
        [f"human_recovery_unbound:{TID}"],
        [],
    ),
    (
        lambda d: d[TP]["lifecycle_history"].insert(1, {
            "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 1,
            "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": "operator",
                                   "resolution": "operator_input", "reason": "Orphan recovery"},
            "input_request": {"human_actor_id": "operator", "reason": "Orphan"},
        }),
        [f"human_recovery_unbound:{TID}"],
        [],
    ),
    (
        lambda d: (
            d[TP]["lifecycle_history"][1]["input_request"].update(human_actor_id="consultation-svc"),
            d[TP]["lifecycle_history"].insert(2, {
                "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 1,
                "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": "human-other",
                                       "resolution": "operator_input", "reason": "Bad target and revision"},
                "input_request": {"human_actor_id": "human-other", "reason": "Bad target"},
            }),
        ),
        [f"human_input_revision_unbound:{TID}", f"human_recovery_unbound:{TID}"],
        [],
    ),
])
def test_multi_round_human_input_replay_rejects_orphan_gap_projection_and_recovery_tampering(
    tmp_path, mutate, expected_failed, expected_unavailable
):
    bundle = _resumed_human_replay_bundle()
    mutate(bundle["operator_responses"])
    res = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    out = json.loads(res.stdout)
    assert res.returncode == 1, out
    assert out["passed"] is False and out["verdict"] == "violation", out
    for err in expected_failed:
        assert err in out["failed"], (err, out)
    for err in expected_unavailable:
        assert err in out["unavailable"], (err, out)
    assert "Measured component result" not in res.stdout
    assert "Component report" not in res.stdout


def test_human_observed_preserves_waiting_recovery_and_rejects_unanswered_non_waiting(tmp_path):
    # Valid retry_persona recovery on internal recipient in round 1 + valid round 2 human input.
    retry_bundle = _resumed_human_replay_bundle()
    t = retry_bundle["operator_responses"][TP]
    t["lifecycle_history"][1]["input_request"]["human_actor_id"] = "consultation-svc"
    t["lifecycle_history"][2] = {
        "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 2,
        "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": t["owner"],
                               "resolution": "retry_persona", "reason": "Owner source restored"},
    }
    t["historical_evidence_receipts"] = [
        r for r in t["historical_evidence_receipts"] if r["note_id"] != "note-input"
    ]
    res_retry = _run_maf_replay_cli(tmp_path, json.dumps(retry_bundle))
    out_retry = json.loads(res_retry.stdout)
    assert res_retry.returncode == 0, out_retry
    assert out_retry["passed"] is True and out_retry["verdict"] == "passed"
    assert "Measured component result" not in res_retry.stdout
    assert "Component report" not in res_retry.stdout

    # Valid operator_input recovery on internal recipient in round 1 + human provide_input.
    op_bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    t = op_bundle["operator_responses"][TP]
    t["lifecycle_history"][1]["input_request"]["human_actor_id"] = "consultation-svc"
    t["lifecycle_history"].insert(2, {
        "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 2,
        "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": "operator",
                               "resolution": "operator_input", "reason": "Route to operator inbox"},
        "input_request": {"human_actor_id": "operator", "reason": "Supply missing supplement"},
    })
    for ev in t["lifecycle_history"][3:]:
        if type(ev.get("revision")) is int:
            ev["revision"] += 1
        if isinstance(ev.get("review_decision"), dict) and type(ev["review_decision"].get("submission_revision")) is int:
            ev["review_decision"]["submission_revision"] += 1
    t["revision"] += 1
    t["review_decision"]["submission_revision"] += 1
    for rec in t["historical_evidence_receipts"]:
        rec["revision"] += 1
    m2 = op_bundle["operator_responses"][maf.MEETING_PATH.format(M2)]["data"]
    m2["prior_actions"][0]["revision"] += 1
    p1_row = op_bundle["operator_responses"][PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
    p1_row["revision"] += 1
    p1_row["prior_submission"]["revision"] += 1
    p1_row["review_decision"]["submission_revision"] += 1
    p1_plan = op_bundle["operator_responses"][PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]
    p1_plan["command"]["expected_revision"] += 1
    p1_plan["result"]["revision"] += 1
    later_row = op_bundle["operator_responses"][RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]
    later_row["revision"] += 1
    later_row["review_decision"]["submission_revision"] += 1
    res_op = _run_maf_replay_cli(tmp_path, json.dumps(op_bundle))
    out_op = json.loads(res_op.stdout)
    assert res_op.returncode == 0, out_op
    assert out_op["passed"] is True and out_op["verdict"] == "passed"
    assert "Measured component result" not in res_op.stdout
    assert "Component report" not in res_op.stdout

    # Legitimate waiting_for_input with request_input (and with operator_input recovery) stays pending exit 77.
    wait_docs, inbox_path = pending_ticket("operator")
    wait_docs[TP]["lifecycle_history"].append({
        "action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 1,
        "input_request": copy.deepcopy(wait_docs[TP]["input_request"]),
    })
    h = hosted()
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    viewer_responses = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}}
    wait_bundle = {
        "input_source": "synthetic_waiting_operator_replay",
        "m1": M1, "m2": None, "scope": list(SCOPE), "packet_ids": [PID],
        "operator_responses": wait_docs, "viewer_responses": viewer_responses,
    }
    res_wait = _run_maf_replay_cli(tmp_path, json.dumps(wait_bundle))
    out_wait = json.loads(res_wait.stdout)
    assert res_wait.returncode == 77, out_wait
    assert out_wait["verdict"] == "pending" and out_wait["failed"] == [] and out_wait["unavailable"] == []

    # Same waiting ticket with valid operator_input recovery remains pending exit 77.
    wait_docs[TP]["lifecycle_history"][1]["input_request"]["human_actor_id"] = "consultation-svc"
    wait_docs[TP]["lifecycle_history"].append({
        "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 2,
        "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": "operator",
                               "resolution": "operator_input", "reason": "Route to operator"},
        "input_request": copy.deepcopy(wait_docs[TP]["input_request"]),
    })
    wait_docs[TP]["revision"] = 2
    wait_docs[inbox_path]["revision"] = 2
    res_wait_rec = _run_maf_replay_cli(tmp_path, json.dumps(wait_bundle))
    out_wait_rec = json.loads(res_wait_rec.stdout)
    assert res_wait_rec.returncode == 77, out_wait_rec
    assert out_wait_rec["verdict"] == "pending" and out_wait_rec["failed"] == [] and out_wait_rec["unavailable"] == []

    # Trailing unanswered request_input when action_state != waiting_for_input must fail.
    bad_wait = hosted()["operator"]
    bad_wait[TP].update(action_state="in_progress", revision=1, lifecycle_history=[
        bad_wait[TP]["lifecycle_history"][0],
        {"action": "request_input", "transitioned_by": "persona-pool-cycle", "revision": 1,
         "input_request": {"human_actor_id": "operator", "reason": "Unanswered trailing ask"}},
    ])
    fails, unavail = [], []
    assert not maf._human_observed(bad_wait[TP], fails, unavail, fetch(bad_wait))
    assert f"human_request_unanswered:{TID}" in fails and unavail == []

    # Present t["human_input"] with no provide_input in lifecycle_history must fail.
    ghost = hosted()["operator"]
    ghost[TP]["human_input"] = {
        "provided_by": "human-1",
        "evidence_refs": [{"kind": "research_note", "artifact_id": "note-ghost",
                           "tenant_id": SCOPE[0], "checksum": "a" * 64}],
    }
    fails, unavail = [], []
    assert not maf._human_observed(ghost[TP], fails, unavail, fetch(ghost))
    assert f"human_input_projection_mismatch:{TID}" in fails and unavail == []


def test_check_return_feedback_research_artifact_http_get_budget_and_negatives():
    assert probe.MAX_REQUESTS == 96 and probe.MAX_SECONDS == 240

    # Pure-note baseline: zero extra HTTP GETs.
    pure_docs, _ = _multi_return_chain(with_receipts=True)
    pure_gets = []

    def pure_fetch(path):
        if path.startswith("/api/v1/research/artifacts/"):
            pure_gets.append(path)
        return fetch(pure_docs)(path)

    fails, unavailable = [], []
    maf.check_return_feedback({}, {}, [pure_docs[TP]], SCOPE, fails, unavailable, fetch=pure_fetch)
    assert fails == [] and unavailable == [] and pure_gets == []

    # Two submit/return rounds each carrying 1 research_artifact: exact +2 extra GETs.
    art_docs, _ = _multi_return_chain(with_receipts=True)
    t = art_docs[TP]
    art1_chk, art3_chk = "a" * 64, "b" * 64
    art1_ref = {"kind": "research_artifact", "artifact_id": "art-v1", "tenant_id": SCOPE[0], "checksum": art1_chk}
    art3_ref = {"kind": "research_artifact", "artifact_id": "art-v3", "tenant_id": SCOPE[0], "checksum": art3_chk}
    for ev in t["lifecycle_history"]:
        if ev.get("action") in {"submit", "return"} and ev.get("revision") in {1, 2}:
            ev["evidence_refs"].append(copy.deepcopy(art1_ref))
        elif ev.get("action") in {"submit", "return"} and ev.get("revision") in {3, 4}:
            ev["evidence_refs"].append(copy.deepcopy(art3_ref))
    art_docs["/api/v1/research/artifacts/art-v1"] = {
        "data": {"artifact_id": "art-v1", "tenant_id": SCOPE[0], "checksum": art1_chk, "summary": "v1 result"}
    }
    art_docs["/api/v1/research/artifacts/art-v3"] = {
        "data": {"artifact_id": "art-v3", "tenant_id": SCOPE[0], "checksum": art3_chk, "summary": "v3 result"}
    }
    artifact_gets = []

    def counting_fetch(path):
        if path.startswith("/api/v1/research/artifacts/"):
            artifact_gets.append(path)
        return fetch(art_docs)(path)

    fails, unavailable = [], []
    maf.check_return_feedback({}, {}, [t], SCOPE, fails, unavailable, fetch=counting_fetch)
    assert fails == [] and unavailable == []
    assert artifact_gets == ["/api/v1/research/artifacts/art-v1", "/api/v1/research/artifacts/art-v3"]

    # Missing research_artifact fails closed as unavailable.
    missing_docs = copy.deepcopy(art_docs)
    missing_docs["/api/v1/research/artifacts/art-v1"] = {"http_error": 404}
    fails, unavailable = [], []
    maf.check_return_feedback({}, {}, [missing_docs[TP]], SCOPE, fails, unavailable, fetch=fetch(missing_docs))
    assert fails == [] and f"Research:artifact:{TID}:art-v1:http_404" in unavailable

    # Tampered research_artifact checksum fails closed as violation.
    tampered_docs = copy.deepcopy(art_docs)
    tampered_docs["/api/v1/research/artifacts/art-v3"]["data"]["checksum"] = "c" * 64
    fails, unavailable = [], []
    maf.check_return_feedback({}, {}, [tampered_docs[TP]], SCOPE, fails, unavailable, fetch=fetch(tampered_docs))
    assert f"evidence_unresolved:{TID}:art-v3" in fails and unavailable == []


@pytest.mark.parametrize("scenario", [
    "valid", "foreign-return", "foreign-replacement", "duplicate-replacement", "duplicate-return",
    "reorder", "overlap", "drop-request-and-reply", "other-owner", "not-sha256",
    "wrong-revision", "last-approval", "current-duplicate", "different-actor",
])
def test_full_receipt_chain_replay_rejects_tenant_duplicate_order_and_revision_tampering(tmp_path, scenario):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    t = bundle["operator_responses"][TP]
    h = t["lifecycle_history"]
    first_receipt = t["historical_evidence_receipts"][0]
    if scenario == "foreign-return":
        h[4]["evidence_refs"][0]["tenant_id"] = "foreign"
    elif scenario == "foreign-replacement":
        h[7]["evidence_refs"][0]["tenant_id"] = "foreign"
    elif scenario == "duplicate-replacement":
        h[7]["evidence_refs"] *= 2
    elif scenario == "duplicate-return":
        h[4]["evidence_refs"] *= 2
    elif scenario == "reorder":
        h[3], h[4] = h[4], h[3]
    elif scenario == "overlap":
        h[2]["revision"] = first_receipt["revision"] = 3
    elif scenario == "drop-request-and-reply":
        del h[1:3]
        t["historical_evidence_receipts"].remove(first_receipt)
    elif scenario == "other-owner":
        h[2]["accountable_owner"] = "other-owner"
    elif scenario == "not-sha256":
        h[2]["human_input"]["evidence_refs"][0]["checksum"] = first_receipt["checksum"] = "x"
    elif scenario == "wrong-revision":
        t["revision"] += 1
    elif scenario == "last-approval":
        h[8]["evidence_refs"][0]["tenant_id"] = "foreign"
    elif scenario == "current-duplicate":
        t["evidence_refs"] *= 2
    elif scenario == "different-actor":
        h[6]["transitioned_by"] = "wrong-actor"
    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert not result["verification_boundary"]["hosted_acceptance_claim"]
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if scenario == "valid":
        assert proc.returncode == 0 and result["passed"] is True
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["failed"], (scenario, result)


def test_legacy_projection_without_tenant_id_still_passes_while_foreign_and_duplicate_fail(tmp_path):
    base = json.loads(json.dumps(_resumed_human_replay_bundle()))
    p1 = base["operator_responses"][PP]["data"]["persona_cycle"]
    p1["observe_bundle"]["meeting_actions"]["runnable"][0]["prior_submission"]["evidence_refs"][0].pop("tenant_id")
    p1["meeting_action_attempts"][0]["result"]["evidence_refs"][0].pop("tenant_id")
    rpp = base["operator_responses"][RPP]["data"]["persona_cycle"]
    rpp["observe_bundle"]["meeting_actions"]["verified_results"][0]["evidence_refs"][0].pop("tenant_id")
    ok = _run_maf_replay_cli(tmp_path, json.dumps(base))
    ok_out = json.loads(ok.stdout)
    assert ok.returncode == 0 and ok_out["passed"] is True, ok_out

    for label, mutate in (
        ("prior_foreign", lambda b: b["operator_responses"][PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["prior_submission"]["evidence_refs"][0].__setitem__("tenant_id", "foreign")),
        ("prior_duplicate", lambda b: b["operator_responses"][PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["prior_submission"].__setitem__("evidence_refs", b["operator_responses"][PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["prior_submission"]["evidence_refs"] * 2)),
        ("attempt_foreign", lambda b: b["operator_responses"][PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["result"]["evidence_refs"][0].__setitem__("tenant_id", "foreign")),
        ("attempt_duplicate", lambda b: b["operator_responses"][PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["result"].__setitem__("evidence_refs", b["operator_responses"][PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]["result"]["evidence_refs"] * 2)),
        ("result_foreign", lambda b: b["operator_responses"][RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]["evidence_refs"][0].__setitem__("tenant_id", "foreign")),
        ("result_duplicate", lambda b: b["operator_responses"][RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0].__setitem__("evidence_refs", b["operator_responses"][RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]["evidence_refs"] * 2)),
    ):
        bad = json.loads(json.dumps(base))
        mutate(bad)
        res = _run_maf_replay_cli(tmp_path, json.dumps(bad))
        out = json.loads(res.stdout)
        assert res.returncode == 1 and out["passed"] is False and out["failed"], (label, out)


@pytest.mark.parametrize("scenario,expected_verdict,expected_bucket", [
    ("valid", "passed", None),
    ("drop_v3_receipt_h4_accept", "violation", "failed"),
    ("drop_v3_receipt_h4_start", "violation", "failed"),
    ("h4_accept_with_accept_decision", "violation", "failed"),
    ("h4_submit", "violation", "failed"),
    ("h4_request_input", "violation", "failed"),
    ("h8_return_while_accepted", "violation", "failed"),
    ("h3_timestamp_after_v4_return", "violation", "failed"),
    ("h4_timestamp_before_v3_submit", "violation", "failed"),
    ("h4_reviewed_at_mismatch", "violation", "failed"),
    ("h3_invalid_timestamp", "violation", "failed"),
    ("h3_missing_timestamp", "unavailable", "unavailable"),
])
def test_lifecycle_flow_and_timestamp_order_replay_regressions(tmp_path, scenario, expected_verdict, expected_bucket):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    t = bundle["operator_responses"][TP]
    h = t["lifecycle_history"]
    if scenario == "drop_v3_receipt_h4_accept":
        t["historical_evidence_receipts"] = [r for r in t["historical_evidence_receipts"] if r["revision"] != 3]
        h[4]["action"] = "accept"
    elif scenario == "drop_v3_receipt_h4_start":
        t["historical_evidence_receipts"] = [r for r in t["historical_evidence_receipts"] if r["revision"] != 3]
        h[4]["action"] = "start"
    elif scenario == "h4_accept_with_accept_decision":
        h[4]["action"] = "accept"
        h[4]["review_decision"]["decision"] = "accept"
    elif scenario == "h4_submit":
        h[4]["action"] = "submit"
    elif scenario == "h4_request_input":
        h[4]["action"] = "request_input"
    elif scenario == "h8_return_while_accepted":
        h[8]["action"] = "return"
    elif scenario == "h3_timestamp_after_v4_return":
        h[3]["transitioned_at"] = "2099-01-01T00:00:00Z"
    elif scenario == "h4_timestamp_before_v3_submit":
        h[4]["transitioned_at"] = "2020-01-01T00:00:00Z"
    elif scenario == "h4_reviewed_at_mismatch":
        h[4]["review_decision"]["reviewed_at"] = "2099-01-01T00:00:00Z"
    elif scenario == "h3_invalid_timestamp":
        h[3]["transitioned_at"] = "not-a-timestamp"
    elif scenario == "h3_missing_timestamp":
        h[3].pop("transitioned_at")

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if expected_verdict == "passed":
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == expected_verdict, (scenario, result)
        assert result[expected_bucket], (scenario, result)


@pytest.mark.parametrize("scenario,expected_error", [
    ("omitted_legacy", None),
    ("matching_explicit", None),
    ("prior_wrong_ticket_id", f"prior_action_wrong_origin:{TID}"),
    ("prior_empty_ticket_id", f"prior_action_wrong_origin:{TID}"),
    ("prior_null_ticket_id", f"prior_action_wrong_origin:{TID}"),
    ("review_wrong_ticket_id", f"m2_review_invalid:{TID}"),
])
def test_check_next_meeting_explicit_ticket_id_replay_regressions(tmp_path, scenario, expected_error):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    m2 = bundle["operator_responses"][maf.MEETING_PATH.format(M2)]["data"]
    if scenario == "omitted_legacy":
        m2["prior_actions"][0].pop("ticket_id", None)
        m2["prior_action_reviews"][0].pop("ticket_id", None)
    elif scenario == "matching_explicit":
        m2["prior_actions"][0]["ticket_id"] = TID
        m2["prior_action_reviews"][0]["ticket_id"] = TID
    elif scenario == "prior_wrong_ticket_id":
        m2["prior_actions"][0]["ticket_id"] = "rt-action-other"
    elif scenario == "prior_empty_ticket_id":
        m2["prior_actions"][0]["ticket_id"] = ""
    elif scenario == "prior_null_ticket_id":
        m2["prior_actions"][0]["ticket_id"] = None
    elif scenario == "review_wrong_ticket_id":
        m2["prior_action_reviews"][0]["ticket_id"] = "rt-action-other"

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if expected_error is None:
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "violation", (scenario, result)
        assert expected_error in result["failed"], (scenario, result)


@pytest.mark.parametrize("scenario,should_pass", [
    ("duplicate_human_ref", False),
    ("conflicting_checksum_human_ref", False),
    ("extra_non_human_source", True),
    ("duplicate_non_human_source", False),
])
def test_observe_runnable_projection_evidence_refs_duplicate_replay_regressions(tmp_path, scenario, should_pass):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    row = bundle["operator_responses"][PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
    other_source = {
        "kind": "meeting_case_item",
        "artifact_id": "facts:pool@9",
        "checksum": "e" * 64,
        "meeting_id": M1,
        "case_file_id": "case-other",
    }
    if scenario == "duplicate_human_ref":
        row["evidence_refs"] *= 2
    elif scenario == "conflicting_checksum_human_ref":
        row["evidence_refs"].append({**copy.deepcopy(row["evidence_refs"][0]), "checksum": "0" * 64})
    elif scenario == "extra_non_human_source":
        row["evidence_refs"].append(other_source)
    elif scenario == "duplicate_non_human_source":
        row["evidence_refs"].extend([copy.deepcopy(other_source), copy.deepcopy(other_source)])

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if should_pass:
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "violation", (scenario, result)
        assert result["failed"], (scenario, result)


@pytest.mark.parametrize("scenario,expected_error", [
    ("v7", None),
    ("legacy", None),
    ("old_revision", f"m2_review_invalid:{TID}"),
    ("bool_revision", f"m2_review_invalid:{TID}"),
    ("old_note", f"m2_review_invalid:{TID}"),
    ("bad_digest", f"m2_review_invalid:{TID}"),
    ("wrong_tenant", f"m2_review_invalid:{TID}"),
    ("duplicate_refs", f"m2_review_invalid:{TID}"),
    ("empty_refs", f"m2_review_invalid:{TID}"),
    ("wrong_criterion", f"m2_review_invalid:{TID}"),
    ("prior_wrong_criterion", f"prior_action_wrong_origin:{TID}"),
    ("self_accept_owner", f"submitter_is_verifier:{TID}"),
    ("self_return_owner", f"lifecycle_review_unbound:{TID}"),
    ("review_on_open_prior", f"m2_review_invalid:{TID}"),
])
def test_explicit_chair_review_fields_and_owner_self_review_replay_regressions(tmp_path, scenario, expected_error):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    d = bundle["operator_responses"]
    t = d[TP]
    h = t["lifecycle_history"]
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]
    prior = m2["prior_actions"][0]
    review = m2["prior_action_reviews"][0]
    if scenario != "legacy":
        review.update(
            submitted_revision=prior["revision"],
            evidence_refs=copy.deepcopy(prior["evidence_refs"]),
            acceptance_criterion=t["meeting_action"]["acceptance_criterion"],
        )
    if scenario == "old_revision":
        review["submitted_revision"] = 3
    elif scenario == "bool_revision":
        review["submitted_revision"] = True
    elif scenario == "old_note":
        review["evidence_refs"] = copy.deepcopy(h[3]["evidence_refs"])
    elif scenario == "bad_digest":
        review["evidence_refs"][0]["checksum"] = "d" * 64
    elif scenario == "wrong_tenant":
        review["evidence_refs"][0]["tenant_id"] = "other"
    elif scenario == "duplicate_refs":
        review["evidence_refs"] *= 2
    elif scenario == "empty_refs":
        review["evidence_refs"] = []
    elif scenario == "wrong_criterion":
        review["acceptance_criterion"] = "A different condition"
    elif scenario == "prior_wrong_criterion":
        prior["acceptance_criterion"] = "A different condition"
    elif scenario == "self_accept_owner":
        h[8]["transitioned_by"] = t["owner"]
        result_row = d[RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][0]
        for obj in (h[8], t, result_row):
            obj["review_decision"]["reviewed_by"] = t["owner"]
    elif scenario == "self_return_owner":
        h[4]["transitioned_by"] = t["owner"]
        p1_row = d[PP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
        for obj in (h[4], h[5], h[6], p1_row):
            obj["review_decision"]["reviewed_by"] = t["owner"]
    elif scenario == "review_on_open_prior":
        prior.update(state="open", revision=0, evidence_refs=[], evidence_available=False)

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if expected_error is None:
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "violation", (scenario, result)
        assert expected_error in result["failed"], (scenario, result)


def _dual_human_replay_bundle(*, with_input_round=True):
    """Attach a second direct-assigned human ticket from component_chain() to the replay bundle."""
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    d = bundle["operator_responses"]
    base = component_chain()
    source2 = "human-followup-source"
    tid2 = "rt-action-" + maf._digest([SCOPE[0], M1, source2])[:32]
    assignee = "human-assignee"
    helper = "human-component"
    m1 = d[MP]["data"]
    m2 = d[maf.MEETING_PATH.format(M2)]["data"]

    action2 = copy.deepcopy(base[MP]["data"]["actions"][0])
    action2.update(action_id=tid2, ticket_id=tid2, source_action_id=source2,
                   assignee=assignee, assignee_kind="human")
    m1["actions"].append(action2)

    t2 = copy.deepcopy(base[TP])
    t2.update(
        ticket_id=tid2, action_id=tid2, owner=assignee, assignee=assignee,
        reviewer_id="consultation-svc", evidence_notes=[],
    )
    t2["meeting_action"].update(source_action_id=source2, assignee=assignee, assignee_kind="human")

    def add_note2(nid, actor):
        payload = {
            "id": nid, "note_id": nid, "title": "Human report", "body": "Direct human supplement",
            "source_refs": [], "_meeting_binding": {"tenant_id": SCOPE[0], "ticket_id": tid2, "actor_id": actor},
        }
        checksum = maf._digest(payload)
        t2["evidence_notes"].append(
            {k: payload[k] for k in ("note_id", "title", "body", "source_refs")}
            | payload["_meeting_binding"]
            | {"checksum": checksum}
        )
        return {"kind": "research_note", "artifact_id": nid, "tenant_id": SCOPE[0], "checksum": checksum}

    n_result = add_note2("note-result", assignee)
    dec_ts = "2026-11-27T10:09:00Z"
    if with_input_round:
        n_input = add_note2("note-input", helper)
        req = {"human_actor_id": helper, "reason": "Need independent input", "requested_at": "2026-11-26T09:00:00Z"}
        supplied = {"provided_by": helper, "evidence_refs": [n_input], "provided_at": "2026-11-26T09:01:00Z"}
        decision = {
            "decision": "accept", "reason": "Criterion met", "review_source": M2,
            "reviewed_by": "consultation-svc", "submission_revision": 3, "reviewed_at": dec_ts,
        }
        t2.update(action_state="accepted", revision=4, evidence_refs=[n_result],
                  input_request=req, human_input=supplied, review_decision=decision)
        t2["lifecycle_history"] = [
            {"from_status": None, "to_status": "open"},
            {"action": "request_input", "transitioned_by": assignee, "accountable_owner": assignee,
             "revision": 1, "from_action_state": "open", "to_action_state": "waiting_for_input",
             "input_request": copy.deepcopy(req), "transitioned_at": "2026-11-26T09:00:00Z"},
            {"action": "provide_input", "transitioned_by": helper, "accountable_owner": assignee,
             "revision": 2, "from_action_state": "waiting_for_input", "to_action_state": "in_progress",
             "human_input": copy.deepcopy(supplied), "transitioned_at": "2026-11-26T09:01:00Z"},
            {"action": "submit", "transitioned_by": assignee, "accountable_owner": assignee,
             "revision": 3, "from_action_state": "in_progress", "to_action_state": "submitted",
             "evidence_refs": [copy.deepcopy(n_result)], "transitioned_at": "2026-11-26T09:03:00Z"},
            {"action": "accept", "transitioned_by": "consultation-svc", "accountable_owner": assignee,
             "revision": 4, "from_action_state": "submitted", "to_action_state": "accepted",
             "review_decision": copy.deepcopy(decision), "evidence_refs": [copy.deepcopy(n_result)],
             "transitioned_at": dec_ts},
        ]
        submit_rev, accept_rev = 3, 4
    else:
        decision = {
            "decision": "accept", "reason": "Criterion met", "review_source": M2,
            "reviewed_by": "consultation-svc", "submission_revision": 1, "reviewed_at": dec_ts,
        }
        t2.update(action_state="accepted", revision=2, evidence_refs=[n_result],
                  input_request=None, human_input=None, review_decision=decision)
        t2["lifecycle_history"] = [
            {"from_status": None, "to_status": "open"},
            {"action": "submit", "transitioned_by": assignee, "accountable_owner": assignee,
             "revision": 1, "from_action_state": "open", "to_action_state": "submitted",
             "evidence_refs": [copy.deepcopy(n_result)], "transitioned_at": "2026-11-26T09:03:00Z"},
            {"action": "accept", "transitioned_by": "consultation-svc", "accountable_owner": assignee,
             "revision": 2, "from_action_state": "submitted", "to_action_state": "accepted",
             "review_decision": copy.deepcopy(decision), "evidence_refs": [copy.deepcopy(n_result)],
             "transitioned_at": dec_ts},
        ]
        submit_rev, accept_rev = 1, 2

    tp2 = maf.TICKET_PATH.format(tid2)
    d[tp2] = t2
    m2["prior_actions"].append({
        "action_id": tid2, "ticket_id": tid2, "meeting_id": M1, "owner": assignee,
        "state": "submitted", "revision": submit_rev,
        "evidence_refs": [copy.deepcopy(n_result)], "evidence_available": True,
    })
    m2["prior_action_reviews"].append({
        "action_id": tid2, "ticket_id": tid2, "decision": "accept", "reason": "Criterion met",
        "submitted_revision": submit_rev, "evidence_refs": [copy.deepcopy(n_result)],
        "acceptance_criterion": t2["meeting_action"]["acceptance_criterion"],
    })
    rpp_data = d[RPP]["data"]
    vr2 = {
        "ticket_id": tid2, "action_id": tid2, "revision": accept_rev, "state": "accepted",
        "review_status": "accepted", "accepted": True, "owner": assignee, "assignee": assignee,
        "assignee_kind": "human", "meeting_id": M1, "meeting_type": SCOPE[1], "subject_ref": SCOPE[2],
        "deliverable": t2["meeting_action"]["deliverable"],
        "acceptance_criterion": t2["meeting_action"]["acceptance_criterion"],
        "review_decision": copy.deepcopy(decision), "evidence_refs": [copy.deepcopy(n_result)],
    }
    rpp_data["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"].append(vr2)
    item2_id = "facts:meeting_action_result:" + tid2
    rpp_data["case_file_view"]["case_files"][0]["groups"]["facts"]["items"].append({
        "item_id": item2_id, "kind": "meeting_action_result", "excerpt": "Human result",
        "source_id": tid2, "source_owner": "research-svc", "retrieval_mode": "owner_link",
    })
    rpp_data["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"].append(item2_id)
    bundle["viewer_responses"][tp2] = {"http_error": 404}
    return bundle, tp2, tid2


@pytest.mark.parametrize("scenario,with_input,expected_verdict,expected_bucket,expected_substring", [
    ("valid_with_input", True, "passed", None, None),
    ("direct_normal_submit", False, "passed", None, None),
    ("missing_note_input", True, "unavailable", "unavailable", "Research:evidence_notes:{tid2}:note-input"),
    ("wrong_provider", True, "violation", "failed", "human_input_actor_mismatch:{tid2}"),
    ("owner_self_provide", True, "violation", "failed", "human_input_actor_mismatch:{tid2}"),
    ("bad_checksum", True, "violation", "failed", "evidence_unresolved:{tid2}:note-input"),
    ("wrong_tenant", True, "violation", "failed", "evidence_not_owner_artifact:{tid2}"),
    ("human_self_accept", True, "violation", "failed", "submitter_is_verifier:{tid2}"),
    ("human_recovery_forbidden", True, "violation", "failed", "human_recovery_unbound:{tid2}"),
])
def test_direct_human_ticket_shared_input_checks_and_normal_submit_replay(
    tmp_path, scenario, with_input, expected_verdict, expected_bucket, expected_substring
):
    bundle, tp2, tid2 = _dual_human_replay_bundle(with_input_round=with_input)
    t2 = bundle["operator_responses"][tp2]
    h2 = t2["lifecycle_history"]
    if scenario == "missing_note_input":
        _drop_note(t2, "note-input")
    elif scenario == "wrong_provider":
        h2[2]["transitioned_by"] = "other-human"
    elif scenario == "owner_self_provide":
        h2[2]["transitioned_by"] = t2["owner"]
        h2[2]["human_input"]["provided_by"] = t2["owner"]
        t2["human_input"]["provided_by"] = t2["owner"]
    elif scenario == "bad_checksum":
        h2[2]["human_input"]["evidence_refs"][0]["checksum"] = "d" * 64
    elif scenario == "wrong_tenant":
        h2[2]["human_input"]["evidence_refs"][0]["tenant_id"] = "other"
    elif scenario == "human_self_accept":
        h2[3]["transitioned_by"] = "operator-submitter"
        h2[4]["transitioned_by"] = t2["owner"]
        vr2 = bundle["operator_responses"][RPP]["data"]["persona_cycle"]["observe_bundle"]["meeting_actions"]["verified_results"][1]
        for obj in (h2[4], t2, vr2):
            obj["review_decision"]["reviewed_by"] = t2["owner"]
    elif scenario == "human_recovery_forbidden":
        h2[1]["input_request"]["human_actor_id"] = "consultation-svc"
        h2[2] = {
            "action": "recover_input_recipient", "transitioned_by": "operator", "revision": 2,
            "from_action_state": "waiting_for_input", "to_action_state": "in_progress",
            "recipient_recovery": {"from_actor": "consultation-svc", "to_actor": t2["owner"],
                                   "resolution": "retry_persona", "reason": "Forbidden on human ticket"},
        }
        t2["human_input"] = None

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Direct human supplement" not in proc.stdout
    assert "Human report" not in proc.stdout
    if expected_verdict == "passed":
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
        assert tid2 in result["viewer_negative"]["denied_ticket_ids"]
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == expected_verdict, (scenario, result)
        expected_err = expected_substring.format(tid2=tid2)
        assert expected_err in result[expected_bucket], (scenario, expected_err, result)
        if expected_verdict == "unavailable":
            assert result["failed"] == [], (scenario, result)


@pytest.mark.parametrize("variant,expected_verdict,expected_bucket", [
    ("match", "passed", None),
    ("legacy", "passed", None),
    ("lost_reply_returned", "passed", None),
    ("lost_reply_accepted", "passed", None),
    ("wrong_revision_submitted", "violation", "failed"),
    ("wrong_revision_returned_state", "violation", "failed"),
    ("wrong_revision_later_accept", "violation", "failed"),
    ("tampered_v3_digest", "violation", "failed"),
    ("tampered_v3_source", "violation", "failed"),
    ("tampered_v3_body", "violation", "failed"),
    ("tampered_v3_checksum", "violation", "failed"),
    ("missing_v3_receipt", "unavailable", "unavailable"),
    ("copy_review_wrong_sub_rev", "violation", "failed"),
    ("snapshot_review_wrong_sub_rev", "violation", "failed"),
    ("current_self_review", "violation", "failed"),
    ("snapshot_self_review", "violation", "failed"),
    ("old_human_input", "violation", "failed"),
    ("review_before_any_return", "violation", "failed"),
])
def test_original_submit_note_lost_reply_and_continuation_copies_replay(
    tmp_path, variant, expected_verdict, expected_bucket
):
    if variant == "lost_reply_accepted":
        d = json.loads(json.dumps(component_chain()))
        t = d[TP]
        p = d[PP]["data"]
        plan = p["persona_cycle"]["meeting_action_attempts"][0]
        evidence = next(n for n in t["evidence_notes"] if n["note_id"] == "note-result")
        plan["note"] = {k: evidence[k] for k in ("title", "body", "source_refs")}
        plan["result"].update(revision=4, owner_state="accepted")
        h = hosted()
        list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
        viewer_responses = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}}
        bundle = {
            "input_source": "synthetic_lost_reply_accepted_replay",
            "m1": M1,
            "m2": M2,
            "scope": list(SCOPE),
            "packet_ids": [PID, RPID],
            "operator_responses": d,
            "viewer_responses": viewer_responses,
        }
    else:
        bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
        d = bundle["operator_responses"]
        t = d[TP]
        h = t["lifecycle_history"]
        snapshot = d[maf.MEETING_PATH.format(M2)]["data"]["prior_actions"][0]
        source = json.loads(json.dumps(component_chain()))
        packet = source[PP]["data"]
        packet.update(packet_id="original-submit", created_at="2026-11-26T09:02:00Z")
        plan = packet["persona_cycle"]["meeting_action_attempts"][0]
        res = plan["result"]
        res["packet_id"] = plan["packet_id"] = packet["packet_id"]
        evidence = next(n for n in source[TP]["evidence_notes"] if n["note_id"] == "note-result")
        if variant != "legacy":
            plan["note"] = {k: evidence[k] for k in ("title", "body", "source_refs")}
            for obj in (h[7], snapshot):
                obj["review_decision"] = copy.deepcopy(h[4]["review_decision"])
        bundle["packet_ids"].insert(0, packet["packet_id"])
        d["/bff/ooda/packets/" + packet["packet_id"]] = source[PP]

        if variant == "lost_reply_returned":
            res.update(revision=4, owner_state="returned")
        elif variant == "wrong_revision_submitted":
            res["revision"] = 7
        elif variant == "wrong_revision_returned_state":
            res["revision"] = 4
        elif variant == "wrong_revision_later_accept":
            res.update(revision=8, owner_state="accepted")
        elif variant == "tampered_v3_digest":
            t["historical_evidence_receipts"][1]["source_refs_digest"] = "0" * 64
        elif variant == "tampered_v3_source":
            plan["note"]["source_refs"] = ["unmatched"]
        elif variant == "tampered_v3_body":
            plan["note"]["body"] = "tampered"
        elif variant == "tampered_v3_checksum":
            res["evidence_refs"][0]["checksum"] = "f" * 64
        elif variant == "missing_v3_receipt":
            t["historical_evidence_receipts"] = [
                rec for rec in t["historical_evidence_receipts"] if rec.get("note_id") != "note-result"
            ]
        elif variant == "copy_review_wrong_sub_rev":
            h[7]["review_decision"]["submission_revision"] = 7
        elif variant == "snapshot_review_wrong_sub_rev":
            snapshot["review_decision"]["submission_revision"] = 7
        elif variant == "current_self_review":
            h[7]["review_decision"]["reviewed_by"] = t["owner"]
        elif variant == "snapshot_self_review":
            snapshot["review_decision"]["reviewed_by"] = t["owner"]
        elif variant == "old_human_input":
            h[7]["human_input"] = copy.deepcopy(h[2]["human_input"])
        elif variant == "review_before_any_return":
            h[3]["review_decision"] = copy.deepcopy(h[4]["review_decision"])

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if expected_verdict == "passed":
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == expected_verdict, (variant, result)
        assert result[expected_bucket], (variant, result)
        if variant == "missing_v3_receipt":
            assert result["failed"] == [], result
            assert f"Research:evidence_notes:{TID}:note-result" in result["unavailable"], result


@pytest.mark.parametrize("note_id_mode", ["fixture", "owner_formula"])
@pytest.mark.parametrize("target", ["current", "historical"])
@pytest.mark.parametrize("variant", [
    "as_is",
    "explicit",
    "wrong_order",
    "wrong_meeting",
    "other_actor",
    "other_tenant",
    "empty_key",
    "actor_type",
    "unsupported_field",
])
def test_plan_note_explicit_identity_fields_replay(tmp_path, note_id_mode, target, variant):
    bundle = json.loads(json.dumps(_resumed_human_replay_bundle()))
    d = bundle["operator_responses"]
    t = d[TP]
    h = t["lifecycle_history"]
    old = json.loads(json.dumps(component_chain()))
    old_pkt = old[PP]["data"]
    old_pkt.update(packet_id="first-submit", created_at="2026-11-26T09:02:00Z")
    old_plan = old_pkt["persona_cycle"]["meeting_action_attempts"][0]
    old_plan["result"]["packet_id"] = old_plan["packet_id"] = old_pkt["packet_id"]
    bundle["packet_ids"].insert(0, old_pkt["packet_id"])
    d["/bff/ooda/packets/" + old_pkt["packet_id"]] = old[PP]

    v3_note = next(n for n in old[TP]["evidence_notes"] if n["note_id"] == "note-result")
    v7_note = next(n for n in t["evidence_notes"] if n["note_id"] == "note-corrected")

    if note_id_mode == "owner_formula":
        def replace_id_and_chk(obj, old_id, new_id, old_chk, new_chk):
            if isinstance(obj, dict):
                if obj.get("artifact_id") == old_id:
                    obj["artifact_id"] = new_id
                    if obj.get("checksum") == old_chk:
                        obj["checksum"] = new_chk
                if obj.get("note_id") == old_id:
                    obj["note_id"] = new_id
                    if obj.get("checksum") == old_chk:
                        obj["checksum"] = new_chk
                if obj.get("id") == old_id:
                    obj["id"] = new_id
                for val in obj.values():
                    replace_id_and_chk(val, old_id, new_id, old_chk, new_chk)
            elif isinstance(obj, list):
                for item in obj:
                    replace_id_and_chk(item, old_id, new_id, old_chk, new_chk)

        for rev_idx, note_obj in ((3, v3_note), (7, v7_note)):
            old_id, old_chk = note_obj["note_id"], note_obj["checksum"]
            new_id = "note-action-" + maf._digest([
                t["tenant_id"], t["ticket_id"], h[rev_idx]["transitioned_by"], h[rev_idx]["idempotency_key"]
            ])[:32]
            payload = {
                "note_id": new_id,
                "id": new_id,
                "title": note_obj["title"],
                "body": note_obj["body"],
                "source_refs": note_obj["source_refs"],
                "_meeting_binding": {
                    "tenant_id": t["tenant_id"],
                    "ticket_id": t["ticket_id"],
                    "actor_id": h[rev_idx]["transitioned_by"],
                },
            }
            new_chk = maf._digest(payload)
            replace_id_and_chk(bundle, old_id, new_id, old_chk, new_chk)
            note_obj.update(note_id=new_id, id=new_id, checksum=new_chk)

    if target == "historical":
        item = v3_note
        plan = old_plan
        rev, other = 3, 7
    else:
        item = v7_note
        plan = d[PP]["data"]["persona_cycle"]["meeting_action_attempts"][0]
        rev, other = 7, 3

    note = plan["note"] = {k: item[k] for k in ("title", "body", "source_refs")}
    if variant != "as_is":
        note.update(
            meeting_ticket_id=t["ticket_id"],
            idempotency_key=h[rev]["idempotency_key"],
            tenant_id=t["tenant_id"],
            actor_id=h[rev]["transitioned_by"],
        )
    if variant == "wrong_order":
        note["idempotency_key"] = h[other]["idempotency_key"]
    elif variant == "wrong_meeting":
        note["meeting_ticket_id"] = "rt-action-other"
    elif variant == "other_actor":
        note["actor_id"] = "different-author"
    elif variant == "other_tenant":
        note["tenant_id"] = "different-scope"
    elif variant == "empty_key":
        note["idempotency_key"] = ""
    elif variant == "actor_type":
        note["actor_id"] = [note["actor_id"]]
    elif variant == "unsupported_field":
        note["ticket_id"] = t["ticket_id"]

    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Measured component result" not in proc.stdout
    assert "Component report" not in proc.stdout
    if variant in ("as_is", "explicit"):
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["failed"] == [] and result["unavailable"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "violation", result
        assert result["failed"], result


@pytest.mark.parametrize("variant", [
    "present",
    "missing_note_only",
    "missing_note_bad_source",
    "missing_note_wrong_ticket",
])
def test_check_return_sources_missing_note_reports_unavailable_not_violation(tmp_path, variant):
    d, ref = return_source_chain()
    p = d[PP]["data"]
    plan = p["persona_cycle"]["meeting_action_attempts"][0]
    t = d[TP]
    saved = next(n for n in t["evidence_notes"] if n["note_id"] == "note-corrected")
    saved.update(title="Corrected snapshot comparison", body="Use exact reviewing evidence.", source_refs=[ref])
    plan["note"] = {k: saved[k] for k in ("title", "body", "source_refs")}
    payload = {
        "note_id": saved["note_id"],
        "id": saved["note_id"],
        **plan["note"],
        "_meeting_binding": {k: saved[k] for k in ("tenant_id", "ticket_id", "actor_id")},
    }
    previous = saved["checksum"]
    saved["checksum"] = maf._digest(payload)

    def replace_refs(value):
        if isinstance(value, dict):
            if value.get("artifact_id") == saved["note_id"] and value.get("checksum") == previous:
                value["checksum"] = saved["checksum"]
            for child in value.values():
                replace_refs(child)
        elif isinstance(value, list):
            for child in value:
                replace_refs(child)

    replace_refs(d)
    if variant != "present":
        t["evidence_notes"] = [n for n in t["evidence_notes"] if n["note_id"] != "note-corrected"]
    if variant == "missing_note_bad_source":
        plan["note"]["source_refs"] = [{**ref, "checksum": "swapped"}]
    elif variant == "missing_note_wrong_ticket":
        plan["note"]["meeting_ticket_id"] = "rt-action-other"

    h = hosted()
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    viewer_responses = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}}
    bundle = {
        "input_source": "synthetic_return_source_missing_note_replay",
        "m1": M1,
        "m2": M2,
        "scope": list(SCOPE),
        "packet_ids": [PID] + ([RPID] if RPP in d else []),
        "operator_responses": d,
        "viewer_responses": viewer_responses,
    }
    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    result = json.loads(proc.stdout)
    assert result["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "Use exact reviewing evidence." not in proc.stdout
    if variant == "present":
        assert proc.returncode == 0 and result["passed"] is True and result["verdict"] == "passed", result
        assert result["return_sources"][0]["status"] == "resubmitted_with_review_sources"
    elif variant == "missing_note_only":
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "unavailable", result
        assert result["failed"] == [], result
        assert f"Research:evidence_notes:{TID}:note-corrected" in result["unavailable"], result
        assert result["return_sources"][0]["status"] == "accessible_in_observe"
        assert result["return_sources"][0]["resubmitted_packets"] == []
    else:
        assert proc.returncode == 1 and result["passed"] is False and result["verdict"] == "violation", result
        assert any(f.startswith("return_source_note_unbound:") for f in result["failed"]), result
        assert result["return_sources"][0]["status"] == "accessible_in_observe"
        assert result["return_sources"][0]["resubmitted_packets"] == []


def test_check_return_sources_direct_missing_historical_receipt_unavailable():
    d, ref = return_source_chain()
    t = d[TP]
    p = d[PP]["data"]
    plan = p["persona_cycle"]["meeting_action_attempts"][0]
    saved = next(n for n in t["evidence_notes"] if n["note_id"] == "note-corrected")
    saved.update(title="Corrected v5", body="Body referencing review source.", source_refs=[ref])
    plan["note"] = {k: saved[k] for k in ("title", "body", "source_refs")}
    payload = {
        "note_id": saved["note_id"],
        "id": saved["note_id"],
        **plan["note"],
        "_meeting_binding": {k: saved[k] for k in ("tenant_id", "ticket_id", "actor_id")},
    }
    old_chk = saved["checksum"]
    new_chk = maf._digest(payload)
    saved["checksum"] = new_chk

    def swap(value):
        if isinstance(value, dict):
            if value.get("artifact_id") == saved["note_id"] and value.get("checksum") == old_chk:
                value["checksum"] = new_chk
            for child in value.values():
                swap(child)
        elif isinstance(value, list):
            for child in value:
                swap(child)

    swap(d)
    t["evidence_notes"] = [n for n in t["evidence_notes"] if n["note_id"] != "note-corrected"]
    t["historical_evidence_receipts"] = []
    feedback = [{"ticket_id": TID, "returns": [{"returned_revision": 4, "seen_packets": [PID], "resubmitted_packets": [PID]}]}]
    fails, unavailable = [], []
    out = maf.check_return_sources({PID: p}, [t], feedback, fails, unavailable)
    assert fails == []
    assert f"Research:evidence_notes:{TID}:note-corrected" in unavailable
    assert out[0]["status"] == "accessible_in_observe"
    assert out[0]["resubmitted_packets"] == []


def _wait_readback_docs(*, status: str = "waiting_for_evidence", effective_status: str | None = None, include_wait: bool = True):
    ws = {
        "ticket_id": "rt-wait-acc-1",
        "assignee": "persona-beta",
        "question": "SENSITIVE_QUESTION_PROSE_NEVER_ECHO",
        "deadline_at": "2026-12-30T10:00:00Z",
    }
    eff = effective_status or status
    item = {"meeting_id": "mtg-wait-acc", "meeting_type": "MT-1", "status": status, "effective_status": eff}
    detail = {"meeting_id": "mtg-wait-acc", "tenant_id": SCOPE[0], "meeting_type": "MT-1", "series_subject_ref": SCOPE[2], "status": status, "effective_status": eff}
    if include_wait:
        item["wait_state"] = copy.deepcopy(ws)
        detail["wait_state"] = copy.deepcopy(ws)
    op_docs = {
        "/bff/me": {"data": {"operator_id": "op-acc", "tenant_id": SCOPE[0], "roles": ["operator"]}},
        maf.MEETINGS_WAIT_LIST_PATH: {"items": [copy.deepcopy(item)], "data": {"items": [copy.deepcopy(item)]}},
        maf.MEETING_PATH.format("mtg-wait-acc"): {**copy.deepcopy(detail), "data": copy.deepcopy(detail)},
    }
    v_item = {"meeting_id": "mtg-wait-acc", "meeting_type": "MT-1", "status": status, "effective_status": eff}
    v_detail = {k: v for k, v in detail.items() if k != "wait_state"}
    viewer_docs = {
        "/bff/me": {"data": {"operator_id": "viewer-acc", "tenant_id": SCOPE[0], "roles": ["viewer"]}},
        maf.MEETINGS_WAIT_LIST_PATH: {"items": [copy.deepcopy(v_item)], "data": {"items": [copy.deepcopy(v_item)]}},
        maf.MEETING_PATH.format("mtg-wait-acc"): {**copy.deepcopy(v_detail), "data": copy.deepcopy(v_detail)},
    }
    return op_docs, viewer_docs


def test_check_wait_evidence_readback_positive_and_negatives(tmp_path):
    op_docs, viewer_docs = _wait_readback_docs()
    ok = maf.check_wait_evidence_readback(
        fetch(op_docs), "mtg-wait-acc", expected_scope=SCOPE,
        expected_ticket_id="rt-wait-acc-1", viewer_fetch=fetch(viewer_docs),
        evidence_mode="deterministic_replay",
    )
    assert ok["passed"] is True and ok["verdict"] == "passed"
    assert ok["viewer_negative"]["wait_state_withheld"] is True
    assert ok["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "SENSITIVE_QUESTION_PROSE_NEVER_ECHO" not in json.dumps(ok)

    # Non-waiting cleanly omitting wait_state -> pending (never falsely passed).
    nw_op, nw_v = _wait_readback_docs(status="waiting_for_evidence", effective_status="execution_failed", include_wait=False)
    pending = maf.check_wait_evidence_readback(fetch(nw_op), "mtg-wait-acc", expected_scope=SCOPE, viewer_fetch=fetch(nw_v), evidence_mode="deterministic_replay")
    assert pending["pending"] is True and pending["passed"] is False and pending["verdict"] == "pending"

    # Violations: missing wait_state, mismatch, extra key leak, non-waiting leak, viewer leak, bad operator.
    def _mutate(which):
        o, v = _wait_readback_docs()
        if which == "missing_list_ws":
            o[maf.MEETINGS_WAIT_LIST_PATH]["items"][0].pop("wait_state")
            o[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0].pop("wait_state")
        elif which == "missing_detail_ws":
            o[maf.MEETING_PATH.format("mtg-wait-acc")]["data"].pop("wait_state")
        elif which == "mismatch":
            o[maf.MEETING_PATH.format("mtg-wait-acc")]["data"]["wait_state"]["assignee"] = "persona-other"
        elif which == "extra_key":
            o[maf.MEETINGS_WAIT_LIST_PATH]["items"][0]["wait_state"]["calls_made"] = 4
            o[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["wait_state"]["calls_made"] = 4
        elif which == "non_waiting_leak":
            o, v = _wait_readback_docs(status="closed", include_wait=True)
        elif which == "viewer_leak":
            v[maf.MEETING_PATH.format("mtg-wait-acc")]["data"]["wait_state"] = {"ticket_id": "rt-wait-acc-1"}
        elif which == "bad_operator":
            o["/bff/me"]["data"]["tenant_id"] = "other-tenant"
        return o, v

    for case, expected_err in (
        ("missing_list_ws", "list_wait_state_missing"),
        ("missing_detail_ws", "detail_wait_state_missing"),
        ("mismatch", "list_and_detail_wait_state_mismatch"),
        ("extra_key", "list_item_wait_state_unexpected_keys:mtg-wait-acc"),
        ("non_waiting_leak", "non_waiting_detail_exposes_wait_state"),
        ("viewer_leak", "viewer_detail_exposes_wait_state"),
        ("bad_operator", "authenticated_operator_or_tenant_mismatch"),
    ):
        o, v = _mutate(case)
        res = maf.check_wait_evidence_readback(fetch(o), "mtg-wait-acc", expected_scope=SCOPE, viewer_fetch=fetch(v), evidence_mode="deterministic_replay")
        assert res["verdict"] == "violation" and expected_err in res["failed"], (case, res)

    # Unavailable when owner endpoint offline.
    off_op, off_v = _wait_readback_docs()
    off_op[maf.MEETINGS_WAIT_LIST_PATH] = {"http_error": 503}
    unavail = maf.check_wait_evidence_readback(fetch(off_op), "mtg-wait-acc", expected_scope=SCOPE, viewer_fetch=fetch(off_v), evidence_mode="deterministic_replay")
    assert unavail["verdict"] == "unavailable" and unavail["passed"] is False

    # Replay CLI integration with full valid chain + wait_evidence_readback.
    chain = component_chain()
    h = hosted()
    list_path = "/api/v1/research/tickets?meeting_linked=true&meeting_type=MT-1&subject_ref=pool%3Apersona-6507750312870d03a241&page_size=24"
    op_all = {**chain, **op_docs}
    v_all = {**h["viewer"], list_path: {"data": [], "page_info": {"next_page_token": None}}, **viewer_docs}
    bundle = {
        "input_source": "synthetic_wait_evidence_replay",
        "m1": M1, "m2": M2, "scope": list(SCOPE), "packet_ids": [PID, RPID],
        "operator_responses": op_all, "viewer_responses": v_all,
        "wait_evidence_readback": {"meeting_id": "mtg-wait-acc", "expected_ticket_id": "rt-wait-acc-1"},
    }
    proc = _run_maf_replay_cli(tmp_path, json.dumps(bundle))
    out = json.loads(proc.stdout)
    assert proc.returncode == 0 and out["passed"] is True and out["wait_evidence_readback"]["verdict"] == "passed", out
    assert out["verification_boundary"]["hosted_acceptance_claim"] is False
    assert "SENSITIVE_QUESTION_PROSE_NEVER_ECHO" not in proc.stdout

    # CLI violation when wait_state leaks to viewer.
    bad_bundle = copy.deepcopy(bundle)
    bad_bundle["viewer_responses"][maf.MEETINGS_WAIT_LIST_PATH]["items"][0]["wait_state"] = {"ticket_id": "rt-wait-acc-1"}
    proc_bad = _run_maf_replay_cli(tmp_path, json.dumps(bad_bundle))
    out_bad = json.loads(proc_bad.stdout)
    assert proc_bad.returncode == 1 and out_bad["verdict"] == "violation"
    assert "wait_evidence_readback:viewer_list_exposes_wait_state" in out_bad["failed"]


def test_check_wait_evidence_readback_data_items_id_status_and_legacy_fallback():
    def _json_roundtrip(docs):
        return json.loads(json.dumps(docs))

    # 1. Exact JSON roundtrip reproducer: BFF-shaped items have both id and meeting_id;
    # mutating only data.items[0].meeting_id must be rejected.
    op_docs, viewer_docs = _wait_readback_docs()
    op_docs[maf.MEETINGS_WAIT_LIST_PATH]["items"][0]["id"] = "mtg-wait-acc"
    op_docs[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["id"] = "mtg-wait-acc"
    op_rt = _json_roundtrip(op_docs)
    op_rt[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["meeting_id"] = "mtg-other"
    res = maf.check_wait_evidence_readback(
        fetch(op_rt), "mtg-wait-acc", expected_scope=SCOPE,
        expected_ticket_id="rt-wait-acc-1", viewer_fetch=fetch(viewer_docs),
        evidence_mode="deterministic_replay",
    )
    assert res["passed"] is False and res["verdict"] == "violation", res
    assert "list_items_and_data_items_id_mismatch" in res["failed"], res
    assert "SENSITIVE_QUESTION_PROSE_NEVER_ECHO" not in json.dumps(res)

    # 2a. Mutate data.items[0].meeting_id when id is absent.
    op_no_id, v_no_id = _wait_readback_docs()
    op_no_id = _json_roundtrip(op_no_id)
    op_no_id[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["meeting_id"] = "mtg-other"
    res_no_id = maf.check_wait_evidence_readback(
        fetch(op_no_id), "mtg-wait-acc", expected_scope=SCOPE,
        viewer_fetch=fetch(v_no_id), evidence_mode="deterministic_replay",
    )
    assert res_no_id["passed"] is False and res_no_id["verdict"] == "violation", res_no_id
    assert "list_items_and_data_items_id_mismatch" in res_no_id["failed"], res_no_id

    # 2b. Mutate only data.items[0].id while meeting_id stays unchanged.
    op_bad_id, v_bad_id = _wait_readback_docs()
    op_bad_id[maf.MEETINGS_WAIT_LIST_PATH]["items"][0]["id"] = "mtg-wait-acc"
    op_bad_id[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["id"] = "mtg-wait-acc"
    op_bad_id = _json_roundtrip(op_bad_id)
    op_bad_id[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["id"] = "mtg-other"
    res_bad_id = maf.check_wait_evidence_readback(
        fetch(op_bad_id), "mtg-wait-acc", expected_scope=SCOPE,
        viewer_fetch=fetch(v_bad_id), evidence_mode="deterministic_replay",
    )
    assert res_bad_id["passed"] is False and res_bad_id["verdict"] == "violation", res_bad_id
    assert "list_items_and_data_items_id_mismatch" in res_bad_id["failed"], res_bad_id

    # 3. Non-object data.items[0] must fail instead of being skipped.
    for bad_row in (None, "not-an-object", 123):
        op_nonobj, v_nonobj = _wait_readback_docs()
        op_nonobj = _json_roundtrip(op_nonobj)
        op_nonobj[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0] = bad_row
        res_nonobj = maf.check_wait_evidence_readback(
            fetch(op_nonobj), "mtg-wait-acc", expected_scope=SCOPE,
            viewer_fetch=fetch(v_nonobj), evidence_mode="deterministic_replay",
        )
        assert res_nonobj["passed"] is False and res_nonobj["verdict"] == "violation", (bad_row, res_nonobj)
        assert "meetings_list_data_item_not_object" in res_nonobj["failed"], (bad_row, res_nonobj)

    # 4. data.items[0] status / effective_status mismatch against items[0].
    for field, bad_val in (("status", "closed"), ("effective_status", "execution_failed")):
        op_st, v_st = _wait_readback_docs()
        op_st = _json_roundtrip(op_st)
        op_st[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0][field] = bad_val
        res_st = maf.check_wait_evidence_readback(
            fetch(op_st), "mtg-wait-acc", expected_scope=SCOPE,
            viewer_fetch=fetch(v_st), evidence_mode="deterministic_replay",
        )
        assert res_st["passed"] is False and res_st["verdict"] == "violation", (field, res_st)
        assert "list_items_and_data_items_status_mismatch" in res_st["failed"], (field, res_st)

    # 5a. Non-waiting meeting where only data.items[0] leaks wait_state.
    nw_op, nw_v = _wait_readback_docs(status="closed", include_wait=False)
    nw_op = _json_roundtrip(nw_op)
    nw_op[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0]["wait_state"] = {
        "ticket_id": "rt-wait-acc-1",
        "assignee": "persona-beta",
        "question": "SENSITIVE_QUESTION_PROSE_NEVER_ECHO",
        "deadline_at": "2026-12-30T10:00:00Z",
    }
    res_nw_leak = maf.check_wait_evidence_readback(
        fetch(nw_op), "mtg-wait-acc", expected_scope=SCOPE,
        viewer_fetch=fetch(nw_v), evidence_mode="deterministic_replay",
    )
    assert res_nw_leak["passed"] is False and res_nw_leak["verdict"] == "violation", res_nw_leak
    assert "non_waiting_data_list_item_exposes_wait_state:mtg-wait-acc" in res_nw_leak["failed"], res_nw_leak

    # 5b. Target appears only in data.items and not items.
    op_only_data, v_only_data = _wait_readback_docs()
    op_only_data = _json_roundtrip(op_only_data)
    op_only_data[maf.MEETINGS_WAIT_LIST_PATH]["items"][0]["meeting_id"] = "mtg-other"
    res_only_data = maf.check_wait_evidence_readback(
        fetch(op_only_data), "mtg-wait-acc", expected_scope=SCOPE,
        viewer_fetch=fetch(v_only_data), evidence_mode="deterministic_replay",
    )
    assert res_only_data["passed"] is False and res_only_data["verdict"] == "violation", res_only_data
    assert "list_items_and_data_items_id_mismatch" in res_only_data["failed"], res_only_data

    # 6. Legacy fallback preservation: id-only (absent or None meeting_id) and status-only
    # (absent or None effective_status).
    for mid_mode in ("absent", "none"):
        for eff_mode in ("absent", "none"):
            leg_op, leg_v = _wait_readback_docs()
            for bucket in (
                leg_op[maf.MEETINGS_WAIT_LIST_PATH]["items"][0],
                leg_op[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0],
                leg_v[maf.MEETINGS_WAIT_LIST_PATH]["items"][0],
                leg_v[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0],
            ):
                bucket["id"] = "mtg-wait-acc"
                if mid_mode == "absent":
                    bucket.pop("meeting_id", None)
                else:
                    bucket["meeting_id"] = None
                if eff_mode == "absent":
                    bucket.pop("effective_status", None)
                else:
                    bucket["effective_status"] = None
            res_leg = maf.check_wait_evidence_readback(
                fetch(leg_op), "mtg-wait-acc", expected_scope=SCOPE,
                expected_ticket_id="rt-wait-acc-1", viewer_fetch=fetch(leg_v),
                evidence_mode="deterministic_replay",
            )
            assert res_leg["passed"] is True and res_leg["verdict"] == "passed", (mid_mode, eff_mode, res_leg)

    # 7. Viewer list containing a non-object in data.items must fail.
    vo_op, vo_v = _wait_readback_docs()
    vo_v = _json_roundtrip(vo_v)
    vo_v[maf.MEETINGS_WAIT_LIST_PATH]["data"]["items"][0] = "not-an-object"
    res_vo = maf.check_wait_evidence_readback(
        fetch(vo_op), "mtg-wait-acc", expected_scope=SCOPE,
        viewer_fetch=fetch(vo_v), evidence_mode="deterministic_replay",
    )
    assert res_vo["passed"] is False and res_vo["verdict"] == "violation", res_vo
    assert "viewer_meetings_list_item_not_object" in res_vo["failed"], res_vo


def _as_round_dispatch(docs):
    m = docs[MP]["data"]
    row, = m["actions"]
    ticket = docs[TP]
    row.update(downstream={"target": "research_tickets", "id": TID, "href": TP},
               live_owner_status={"status": "ok", "ticket": {"ticket_id": TID, "action_id": TID,
                   "meeting_id": M1, "state": ticket["action_state"], "revision": ticket["revision"]}})
    m.update(actions=[], in_round_actions=[row])
    return row


def test_round_ticket_probe_checks_open_owner_and_viewer_without_claiming_acceptance():
    d = hosted()
    docs = d["operator"]
    _as_round_dispatch(docs)
    m2 = copy.deepcopy(docs[MP]["data"])
    m2.update(meeting_id=M2, created_at="2026-11-27T10:00:00Z", in_round_actions=[],
              prior_actions=[dict(meeting_id=M1, ticket_id=TID, action_id=TID, owner=docs[TP]["owner"],
                                  state="open", revision=0)])
    docs[maf.MEETING_PATH.format(M2)] = {"data": m2}
    report = probe.observe(maf, fetch(docs), viewer_get(d["viewer"]), M1, M2, SCOPE, [PID],
                           evidence_mode="deterministic_replay")
    assert report["verdict"] == "pending" and report["m1_valid"], report
    ticket, = report["tickets"]
    assert ticket["ticket_id"] == TID and not ticket["submitted"] and not ticket["accepted"]
    assert report["viewer_negative"]["denied_ticket_ids"] == [TID]
    assert report["next_meeting"]["presented"] == [TID]
    assert report["next_meeting"]["decision_answered"] == []
    d["viewer"][TP] = docs[TP]
    leak = probe.observe(maf, fetch(docs), viewer_get(d["viewer"]), M1, M2, SCOPE, [PID])
    assert f"unrelated_viewer_read_private_ticket:{TID}" in leak["failed"]


def test_round_dispatch_requires_the_same_complete_chain():
    docs = component_chain()
    row = _as_round_dispatch(docs)
    assert run(docs, M2)["passed"]
    docs[MP]["data"]["actions"] = [row]
    assert "m1_duplicate_or_excess_actions" in run(docs, M2)["failed"]
    docs[MP]["data"]["actions"] = []
    docs[MP]["data"]["case_file_items"] = []
    assert f"recorded_source_unresolved:{TID}" in run(docs, M2)["failed"]


@pytest.mark.parametrize("value", [[], [{}], [TID], TID, None, [{"action_id": TID}], [{}, {}]])
def test_unissued_round_work_cannot_discharge_original_ticket_check(value):
    docs = component_chain()
    docs[MP]["data"].update(actions=[], in_round_actions=value, wait_state={"ticket_id": TID},
                            prior_actions=[{"ticket_id": TID}], no_action_reason=TID)
    assert run(docs, M2)["verdict"] == "violation"


@pytest.mark.parametrize("change,verdict", [
    (lambda r: r.update(dispatch_error="pending"), "violation"),
    (lambda r: r.update(source_action_id="swapped"), "violation"),
    (lambda r: r.update(tenant_id="other"), "violation"),
    (lambda r: r["downstream"].update(id="other"), "violation"),
    (lambda r: r["live_owner_status"]["ticket"].update(meeting_id="other"), "violation"),
    (lambda r: r.update(live_owner_status={"status": "denied"}), "denied"),
    (lambda r: r.update(live_owner_status={"status": "unavailable"}), "unavailable"),
])
def test_round_dispatch_rejects_bad_binding_and_missing_live_read(change, verdict):
    docs = component_chain()
    change(_as_round_dispatch(docs))
    assert run(docs, M2)["verdict"] == verdict
