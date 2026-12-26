"""Persona component tests through the ordinary cron/broker entry point.

Research HTTP is a contract stub, not integrated/hosted acceptance. The real
Persona owners, packet store, adapter protocol and citation gates are exercised.
"""
import copy
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from services.research.tests.test_meeting_action_tickets import world  # noqa: F401  (owner fixture)
from fastapi.testclient import TestClient

from integrations.openclaw.persona_agent_sync import PERSONA_AGENT_TOOL_PROFILE
from services.control_plane.persona.persona_policy_resolver import (
    PersonaPolicyResolver, RoutePolicy, ToolProfile, evaluate_participant_action_capability,
)
from services.persona.test_persona_cycle_controller import system, memory_service, run
from services.persona.persona_cycle_controller import read_packets, build_case_file_prompt
from services.persona.write_owner import PersistentCapabilitySnapshotOwner, UpsertCapabilitySnapshotRequest, create_app
from services.runtime_auth_inbound import encode_jwt_hs256


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def ticket(n=1, *, owner="persona-cycle-test", assignee_kind="persona", subject_ref="pool:persona-cycle-test",
           meeting_type="MT-1", action_state="open", required_actor=None):
    tid = f"rt-action-{n:032d}"
    return {"ticket_id": tid, "action_id": tid, "tenant_id": "tenant-a", "owner": owner,
            "revision": 0, "action_state": action_state, "required_actor": required_actor or owner, "evidence_refs": [],
            "meeting_action": {"meeting_id": "meeting-origin", "meeting_type": meeting_type,
                "subject_ref": subject_ref, "source_action_id": f"action-{n}",
                "assignee_kind": assignee_kind, "deliverable": "Compare staying flat with the current momentum allocation",
                "acceptance_criterion": "Cite the observed evidence and state the limitation",
                "due_at": "2026-11-24T00:00:00Z", "source_refs": []}}


@pytest.fixture
def action_system(system, tmp_path, monkeypatch):
    controller, gateway, owner, pool = system
    cap = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "capability.json")
    cap.upsert(UpsertCapabilitySnapshotRequest(actor_id="operator", snapshot_id="cap-1",
        persona_id="persona-cycle-test", capabilities=["research_note"],
        effective_tools=PERSONA_AGENT_TOOL_PROFILE["allow"], effective_workflows=["persona_daily_cycle"],
        generated_at="2026-11-23T00:00:00Z"))
    controller.owners._action_capability_owner = cap
    state = {"tickets": {ticket()["ticket_id"]: ticket()}, "notes": {}, "artifacts": {}, "commands": {}, "calls": [],
             "meetings": {}, "patch_outage": False, "lose_submit_reply": False, "consult_outage": False,
             "notes_outage": False, "consult_status": 200, "consult_identities": [],
             "allowed_consult_actors": {"persona:persona-cycle-test"}}
    # Consultation is a different owner: exercise its actual required-tenant and
    # service-token authenticator instead of accepting Research's tenant header.
    from services.consultation.auth import authenticate, ConsultationAuthError
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", "consultation-contract-token")
    monkeypatch.setenv("CONSULTATION_OPERATOR_TOKEN", "")
    credential = tmp_path / "consultation.token"
    credential.write_text("consultation-contract-token")
    credential.chmod(0o600)

    class Research(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, payload):
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/api/consult/meetings/"):
                state["calls"].append(("GET", self.path))
                try:
                    identity = authenticate({k.lower(): v for k, v in self.headers.items()})
                except ConsultationAuthError as exc:
                    self.reply(exc.status_code, {"detail": exc.detail})
                    return
                state["consult_identities"].append(identity)
                assert identity.actor_type == "service"
                assert identity.actor_id in state["allowed_consult_actors"]
                assert identity.tenant_id == "tenant-a"
                code = 503 if state["consult_outage"] else state["consult_status"]
                self.reply(code, state["meetings"].get(self.path.rsplit("/", 1)[1], {}) if code == 200
                           else {"detail": "owner failure body must not reach the cycle"})
                return
            assert self.headers["Authorization"] == "Bearer research-contract-token"
            assert self.headers["X-Tenant-Id"] == "tenant-a"
            state["calls"].append(("GET", self.path))
            url = urlsplit(self.path)
            if url.path == "/api/research/tickets":
                query = parse_qs(url.query)
                assert query["meeting_linked"] == ["true"]
                states = query["action_state"][0].split(",")
                if states == ["open", "in_progress", "returned"]:
                    assert "owner" in query and "subject_ref" not in query
                else:
                    assert "subject_ref" in query
                rows = [copy.deepcopy(r) for r in sorted(state["tickets"].values(), key=lambda r: r["ticket_id"])
                        if r["action_state"] in states
                        and ("owner" not in query or r["owner"] == query["owner"][0])
                        and ("subject_ref" not in query or r.get("_unfiltered")
                             or r["meeting_action"].get("subject_ref") == query["subject_ref"][0])]
                anchor = bytes.fromhex(query.get("page_token", [""])[0]).decode()  # opaque owner cursor
                rows = [r for r in rows if r["ticket_id"] > anchor]
                size = int(query["page_size"][0])
                self.reply(200, {"data": rows[:size], "page_info": {
                    "next_page_token": rows[size-1]["ticket_id"].encode().hex() if len(rows) > size else None}})
            elif url.path.startswith("/api/research/notes/"):
                if state["notes_outage"]:
                    self.reply(503, {})
                    return
                note = state["notes"].get(url.path.rsplit("/", 1)[1])
                self.reply(200 if note else 404, note or {})
            elif url.path.startswith("/api/research/artifacts/"):
                art = state["artifacts"].get(url.path.rsplit("/", 1)[1])
                self.reply(200 if art else 404, art or {})
            elif url.path.startswith("/api/research/tickets/"):
                self.reply(200, state["tickets"][url.path.rsplit("/", 1)[1]])
            else:
                self.reply(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append(("POST", self.path))
            assert self.path == "/api/research/notes"
            actor = body.get("actor_id") or "persona-pool-cycle"
            clean = {k: v for k, v in body.items() if k not in {"actor_id", "tenant_id"}}
            nid = "note-action-" + digest(["tenant-a", clean["meeting_ticket_id"], actor, clean["idempotency_key"]])[:32]
            note = {"note_id": nid, **clean, "_meeting_binding": {"tenant_id": "tenant-a",
                "ticket_id": clean["meeting_ticket_id"], "actor_id": actor}, "_meeting_digest": digest(clean)}
            if nid in state["notes"] and state["notes"][nid] != note:
                self.reply(409, {})
                return
            state["notes"][nid] = note
            self.reply(200, note)

        def do_PATCH(self):
            cmd = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["patch"]
            state["calls"].append(("PATCH", self.path))
            if state["patch_outage"]:
                self.reply(503, {})
                return
            row = state["tickets"][self.path.rsplit("/", 1)[1]]
            key = cmd["idempotency_key"]
            if key in state["commands"]:
                assert state["commands"][key] == cmd
            elif cmd["expected_revision"] != row["revision"]:
                self.reply(409, {})
                return
            else:
                state["commands"][key] = cmd
                row["revision"] += 1
                if cmd["action"] == "submit":
                    row["action_state"] = "submitted"
                    row["evidence_refs"] = [{**r, "checksum": state["notes"][r["artifact_id"]]["_meeting_digest"]}
                                             for r in cmd.get("evidence_refs", [])]
                    row["required_actor"] = "consultation-svc"
                elif cmd["action"] == "provide_input":
                    assert row["action_state"] == "waiting_for_input"
                    resolved = []
                    for r in cmd.get("evidence_refs", []):
                        item = state["notes"].get(r["artifact_id"]) if r["kind"] == "research_note" else state["artifacts"].get(r["artifact_id"])
                        checksum = item["_meeting_digest"] if r["kind"] == "research_note" else item["checksum"]
                        resolved.append({"kind": r["kind"], "artifact_id": r["artifact_id"], "checksum": checksum, "tenant_id": "tenant-a"})
                    row["human_input"] = {"evidence_refs": resolved, "provided_by": row["required_actor"]}
                    row["action_state"] = "in_progress"
                    row["required_actor"] = row["owner"]
                else:
                    row["action_state"] = "waiting_for_input"
                    row["input_request"] = {"reason": cmd["reason"], "human_actor_id": cmd["human_actor_id"]}
                    row["required_actor"] = cmd["human_actor_id"]
            if state["lose_submit_reply"]:
                state["lose_submit_reply"] = False
                self.reply(503, {})  # committed write, response lost: never count it as submitted yet
            else:
                self.reply(200, row)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Research)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    controller.owners.env.update(PANTHEON_RESEARCH_API_URL=f"http://127.0.0.1:{server.server_port}",
                                 PANTHEON_RESEARCH_SERVICE_TOKEN="research-contract-token",
                                 PANTHEON_CONSULTATION_API_URL=f"http://127.0.0.1:{server.server_port}",
                                 CONSULTATION_SERVICE_TOKEN="stale-env-token",
                                 CONSULTATION_SERVICE_TOKEN_FILE=str(credential))
    controller.owners.env.pop("PANTHEON_RESEARCH_SERVICE_TOKEN_FILE", None)
    try:
        yield controller, gateway, owner, cap, state
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


def propose(gateway, tid, action="submit", **parameters):
    gateway["answer"] = {"proposals": [{"kind": "meeting_action", "reason": "Follow the assigned criterion",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{tid}"],
        "parameters": {"ticket_id": tid, "action": action, "title": "Allocation comparison",
                       "analysis": "The available book supports staying flat pending a validated signal; no new capital allocation is justified.",
                       **parameters}}]}


def returned_ticket(research, persona_id, *, reason="Compare both alternatives against the exact baseline"):
    row = ticket(action_state="returned")
    row.update(revision=2, reviewer_id="consultation-svc", review_decision={
        "decision": "return", "reason": reason, "review_source": "mtg-independent-review",
        "reviewed_by": "consultation-svc", "reviewed_at": "2026-11-25T00:00:00Z", "submission_revision": 1})
    clean = {"meeting_ticket_id": row["ticket_id"], "idempotency_key": "prior", "title": "Prior work",
             "body": "The rejected comparison still needs evidence", "source_refs": []}
    note = {**clean, "note_id": "prior-note", "_meeting_digest": digest(clean),
            "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": row["ticket_id"], "actor_id": persona_id}}
    research["notes"][note["note_id"]] = note
    row["evidence_refs"] = [{"kind": "research_note", "artifact_id": note["note_id"],
                             "checksum": note["_meeting_digest"], "tenant_id": "tenant-a"}]
    research["tickets"] = {row["ticket_id"]: row}
    return row, note


@pytest.mark.parametrize("revision", [3, 4, 20])
def test_current_return_is_not_tied_to_the_resumed_revision(action_system, revision):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, _ = returned_ticket(research, persona["persona_id"])
    review = copy.deepcopy(row["review_decision"])
    row.update(action_state="in_progress", revision=revision)
    observed = controller.owners.observe_meeting_actions(persona, {})
    current, = observed["runnable"]
    assert current["review_decision"] == review
    assert current["prior_submission"]["revision"] == 1
    assert current["prior_submission"]["evidence_refs"][0]["artifact_id"] == "prior-note"
    assert current["evidence_refs"] == [] and observed["unavailable"] == []


@pytest.mark.parametrize("decision", ["accept", "unrelated", None])
def test_unrelated_review_does_not_become_a_resumed_correction(action_system, decision):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, _ = returned_ticket(research, persona["persona_id"])
    row.update(action_state="in_progress", revision=4)
    row["review_decision"]["decision"] = decision
    current, = controller.owners.observe_meeting_actions(persona, {})["runnable"]
    assert "review_decision" not in current and "prior_submission" not in current


@pytest.mark.parametrize("fault,expected", [
    ("self", "return_feedback_self_review"), ("stale", "return_feedback_stale"),
    ("stale_missing_source", "return_feedback_stale"),
    ("revision_type", "return_feedback_stale"), ("wrong_decision", "return_feedback_invalid"),
    ("missing_reason", "return_feedback_invalid"), ("long_reason", "return_feedback_invalid"),
    ("long_reviewer", "return_feedback_invalid"), ("missing_reviewer", "return_feedback_invalid"),
    ("private", "private_source_forbidden"), ("tenant", "evidence_ticket_scope_mismatch"),
    ("ticket", "evidence_ticket_scope_mismatch"), ("checksum", "evidence_checksum_mismatch"),
    ("many_refs", "evidence_reference_budget_exceeded"),
])
def test_return_feedback_and_prior_submission_fail_closed(action_system, fault, expected):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, prior = returned_ticket(research, persona["persona_id"])
    review = row["review_decision"]
    if fault == "self":
        review["reviewed_by"] = persona["persona_id"]
    elif fault in {"stale", "stale_missing_source"}:
        review["submission_revision"] = 0
        if fault == "stale_missing_source":
            row["meeting_action"]["source_refs"] = ["facts:missing-source"]
    elif fault == "revision_type":
        review["submission_revision"] = True
    elif fault == "wrong_decision":
        review["decision"] = "accept"
    elif fault == "missing_reason":
        review.pop("reason")
    elif fault == "long_reason":
        review["reason"] = "x" * 2001
    elif fault == "long_reviewer":
        review["reviewed_by"] = "x" * 257
    elif fault == "missing_reviewer":
        review.pop("reviewed_by")
    elif fault == "private":
        prior["visibility"] = "private"
    elif fault in {"tenant", "ticket"}:
        prior["_meeting_binding"]["tenant_id" if fault == "tenant" else "ticket_id"] = "foreign"
    elif fault == "checksum":
        row["evidence_refs"][0]["checksum"] = "tampered"
    else:
        row["evidence_refs"] *= 9
    propose(gateway, row["ticket_id"])
    if fault == "stale_missing_source":
        propose(gateway, row["ticket_id"], "request_input", missing_requirement="Missing original source",
                human_actor_id="operator")
    packet = controller.consume_run(persona, "job-1", run(1))
    observed = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    runnable, = observed["runnable"]
    assert runnable["ticket_id"] == row["ticket_id"] and runnable["state"] == "returned"
    assert runnable["return_feedback_unavailable"] == expected
    assert runnable["source_unavailable"] == expected
    assert runnable.get("prior_submission", {}).get("evidence_refs", []) == []
    assert runnable["evidence_refs"] == [] and observed["verified_results"] == []
    decision, = packet["persona_cycle"]["decisions"]
    assert decision["reason"] == "approved_source_unavailable:" + expected
    assert not research["commands"] and len(research["notes"]) == 1
    assert prior["body"] not in gateway["prompts"][persona["persona_id"]]


def test_legacy_return_has_no_invented_reason_or_reviewer(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, _ = returned_ticket(research, persona["persona_id"])
    row.pop("review_decision")
    row["evidence_refs"] = []
    propose(gateway, row["ticket_id"])
    packet = controller.consume_run(persona, "job-1", run(1))
    observed, = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"]
    assert "review_decision" not in observed
    assert observed["return_feedback_unavailable"] == "return_feedback_missing"
    assert observed["prior_submission"] == {"status": "returned_prior_work", "evidence_refs": []}
    assert packet["persona_cycle"]["decisions"][0]["status"] == "submitted"


def test_returned_prior_work_is_not_allowed_as_analysis_support(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, prior = returned_ticket(research, persona["persona_id"])
    propose(gateway, row["ticket_id"], evidence_refs=row["evidence_refs"])
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["reason"] == "unapproved_analysis_reference"
    assert not research["commands"]
    assert prior["body"] in gateway["prompts"][persona["persona_id"]]


@pytest.mark.parametrize("fault", ["tenant", "owner", "role", "required_actor"])
def test_returned_feedback_never_crosses_assignment_scope(action_system, fault):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, _ = returned_ticket(research, persona["persona_id"])
    if fault == "tenant":
        row["tenant_id"] = "tenant-b"
    elif fault == "owner":
        row["owner"] = "other-persona"
    elif fault == "role":
        row["meeting_action"]["assignee_kind"] = "human"
    else:
        row["required_actor"] = "other-persona"
    observed = controller.owners.observe_meeting_actions(persona, {})
    assert observed["runnable"] == observed["verified_results"] == []
    assert row["review_decision"]["reason"] not in json.dumps(observed)


def test_return_feedback_budget_at_full_runnable_page(action_system):
    from pathlib import Path
    import os
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, note = returned_ticket(research, persona["persona_id"], reason="修" * 2000)
    note["body"] = "前次待修正分析" * 300
    research["tickets"] = {}
    for n in range(1, 5):
        current = copy.deepcopy(row)
        tid = ticket(n)["ticket_id"]
        current.update(ticket_id=tid, action_id=tid, evidence_refs=[])
        for i in range(8):
            prior = copy.deepcopy(note)
            nid = f"prior-note-{n}-{i}"
            prior.update(note_id=nid, meeting_ticket_id=tid)
            prior["_meeting_binding"]["ticket_id"] = tid
            research["notes"][nid] = prior
            current["evidence_refs"].append({"kind": "research_note", "artifact_id": nid,
                                              "checksum": prior["_meeting_digest"]})
        research["tickets"][tid] = current
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Review returned work",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{row['ticket_id']}"]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None
    observed = cycle["observe_bundle"]["meeting_actions"]
    assert len(observed["runnable"]) == 4 and observed["unavailable"] == []
    case, = cycle["case_files"].values()
    size = lambda obj: len(json.dumps(obj, ensure_ascii=False).encode())
    report = {"fixture": "four returns; 2000 CJK character reasons; eight 800-byte prior excerpts each",
              "meeting_envelope_bytes": size(observed),
              "meeting_case_items_bytes": size([i for i in case["groups"]["facts"]["items"]
                                                if i["kind"] == "meeting_action_ticket"]),
              "turn_input_bytes": len(gateway["prompts"][persona["persona_id"]].encode()),
              "packet_bytes": size(packet), "prior_evidence_reads": 32,
              "list_reads": sum(path.startswith("/api/research/tickets?") for _, path in research["calls"])}
    assert report["meeting_envelope_bytes"] <= 196608
    assert report["meeting_case_items_bytes"] <= 65536
    assert report["turn_input_bytes"] <= 524288 and report["list_reads"] == 3
    report["three_persona_daily_representation_bytes"] = 3 * (
        report["meeting_envelope_bytes"] + report["meeting_case_items_bytes"])
    target = os.getenv("PERSONA_RETURN_MEASUREMENT_PATH")
    if target:
        Path(target).write_text(json.dumps(report, indent=2) + "\n")


@pytest.fixture
def assigned_meeting(action_system):
    """Hosted W48 identifiers/refs; tenant, assignee and content use local aliases.

    Derived from meeting-followthrough-20261130.1uo81kGt cycle-actions.json and
    owner-read-check.json. No hosted note, private prompt or credential is copied.
    """
    controller, gateway, owner, cap, research = action_system
    tid, mid = "rt-action-2062525f1f69efb40a3dee02571203bc", "mtg-9857b34f04dac356"
    refs = ["facts:strategy_pool:persona-6507750312870d03a241@7",
            "facts:registry_entry:artifact-persona-paper-039ad01f8bcd2b4aa466",
            "facts:member_virtual_book:artifact-persona-paper-039ad01f8bcd2b4aa466",
            "evidence:search_excerpt:ko-evi-7cc5f89d925599f2-8a53b61dd533",
            "evidence:search_excerpt:ko-evi-04275e27f59d0886-15f6d52a7ec6",
            "evidence:search_excerpt:ko-evi-1217cd1c8ccc7274-94a73ebc0814"]
    row = ticket()
    row.update(ticket_id=tid, action_id=tid)
    row["meeting_action"].update(meeting_id=mid, source_refs=refs, deliverable="research_note")
    research["tickets"] = {tid: row}
    research["meetings"][mid] = {"meeting_id": mid, "tenant_id": "tenant-a",
        "case_file": {"digest": "redacted-owner-case-digest", "groups": {
            group: {"items": [{"item_id": ref, "status": "available", "source_owner": "registry",
                              "excerpt": f"Redacted public owner observation {i}; baseline remains unavailable."}
                             for i, ref in enumerate(refs) if ref.startswith(group + ":")]}
            for group in ("facts", "evidence")}}}
    return tid, mid, refs


def test_assigned_chair_strings_submit_through_consultation_identity(action_system, assigned_meeting):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid, mid, refs = assigned_meeting
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": ref} for ref in refs])
    packet = controller.consume_run(persona, "job-1", run(1))
    observed = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    resolved = observed["runnable"][0]["evidence_refs"]
    assert observed["unavailable"] == []
    assert [r["artifact_id"] for r in resolved] == refs
    assert all(r["checksum"] == "redacted-owner-case-digest" and r["excerpt"] for r in resolved)
    assert all(r["excerpt"] in gateway["prompts"][persona["persona_id"]] for r in resolved)
    assert research["calls"].count(("GET", f"/api/consult/meetings/{mid}")) == 1
    assert packet["persona_cycle"]["decisions"][0]["status"] == "submitted"
    assert research["tickets"][tid]["action_state"] == "submitted"
    assert list(research["tickets"]) == [tid]
    assert len(research["notes"]) == len(research["commands"]) == 1
    assert next(iter(research["notes"].values()))["source_refs"][:6] == [
        {"kind": "meeting_case_item", "artifact_id": ref, "checksum": "redacted-owner-case-digest",
         "meeting_id": mid} for ref in refs]
    assert not packet["act"]["live_capital_side_effects"]
    calls = list(research["calls"])
    assert controller.consume_run(persona, "job-1", run(1)) == packet
    assert research["calls"] == calls


@pytest.mark.parametrize("status", [400, 401, 403, 503])
def test_consultation_failure_is_not_human_input_and_retries_original_ticket(action_system, assigned_meeting, status):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid, mid, refs = assigned_meeting
    research["consult_status"] = status
    propose(gateway, tid, "request_input", missing_requirement="Read the meeting dossier", human_actor_id="operator")
    first = controller.consume_run(persona, "job-1", run(1))
    reason = f"approved_source_unavailable:owner_http_{status}"
    assert first["persona_cycle"]["decisions"][0]["reason"] == reason
    assert research["tickets"][tid]["action_state"] == "open"
    assert not research["commands"] and not research["notes"]
    assert "owner failure body" not in json.dumps(first)
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": refs[0]}])
    failed_submit = controller.consume_run(persona, "job-1", run(2))
    assert failed_submit["persona_cycle"]["decisions"][0]["reason"] == reason
    assert not research["commands"] and not research["notes"]
    research["consult_status"] = 200
    recovered = controller.consume_run(persona, "job-1", run(3))
    assert recovered["persona_cycle"]["decisions"][0]["status"] == "submitted"
    assert list(research["tickets"]) == [tid]
    assert len(research["commands"]) == len(research["notes"]) == 1


def test_consultation_rotated_credential_recovers_real_auth_refusal(action_system, assigned_meeting):
    from pathlib import Path
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid, mid, refs = assigned_meeting
    credential = Path(controller.owners.env["CONSULTATION_SERVICE_TOKEN_FILE"])
    credential.write_text("wrong-contract-token")
    propose(gateway, tid, "request_input", missing_requirement="Read dossier", human_actor_id="operator")
    failed = controller.consume_run(persona, "job-1", run(1))
    assert failed["persona_cycle"]["decisions"][0]["reason"] == "approved_source_unavailable:owner_http_403"
    assert not research["consult_identities"] and not research["commands"]
    credential.write_text("consultation-contract-token")
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": refs[0]}])
    recovered = controller.consume_run(persona, "job-1", run(2))
    assert recovered["persona_cycle"]["decisions"][0]["status"] == "submitted"
    assert list(research["tickets"]) == [tid]
    assert len(research["commands"]) == len(research["notes"]) == 1


@pytest.mark.parametrize("fault,reason", [
    ("tenant", "meeting_source_scope_mismatch"), ("meeting", "meeting_source_scope_mismatch"),
    ("private", "private_source_forbidden"), ("sharing", "unproven_memory_sharing_scope"),
    ("digest", "meeting_source_not_resolved"), ("excerpt", "meeting_source_content_missing"),
    ("unavailable", "meeting_source_not_resolved"),
])
def test_consultation_case_scope_and_content_still_fail_closed(action_system, assigned_meeting, fault, reason):
    controller, gateway, owner, cap, research = action_system
    tid, mid, refs = assigned_meeting
    meeting = research["meetings"][mid]
    item = meeting["case_file"]["groups"]["facts"]["items"][0]
    if fault == "tenant":
        meeting["tenant_id"] = "tenant-other"
    elif fault == "meeting":
        meeting["meeting_id"] = "mtg-other"
    elif fault == "private":
        item["memory_layer"] = "persona_private"
    elif fault == "sharing":
        item["source_owner"] = "memory"
    elif fault == "digest":
        meeting["case_file"]["digest"] = ""
    elif fault == "excerpt":
        item["excerpt"] = refs[0]
    else:
        item["status"] = "unavailable"
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": refs[0]}])
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["reason"] == "approved_source_unavailable:" + reason
    assert not research["commands"] and not research["notes"]


@pytest.mark.parametrize("fault,reason", [
    ("timeout", "consultation_owner_unavailable"), ("json", "consultation_owner_unavailable"),
    ("oversize", "owner_response_budget_exceeded"), ("credential", "RuntimeError"),
])
def test_consultation_transport_and_credential_bounds(action_system, assigned_meeting, monkeypatch, fault, reason):
    import io
    from services.consultation import client as consultation_client
    controller, gateway, owner, cap, research = action_system
    tid, mid, refs = assigned_meeting
    reads = []
    real_urlopen = consultation_client.urllib.request.urlopen

    class Response(io.BytesIO):
        def read(self, size=-1):
            reads.append(size)
            assert size == 1048577
            return super().read(size)

    def wire(request, *, timeout):
        if not urlsplit(request.full_url).path.startswith("/api/consult/meetings/"):
            return real_urlopen(request, timeout=timeout)
        assert timeout == 10
        assert request.get_header("X-pantheon-tenant-id") == "tenant-a"
        assert request.get_header("X-pantheon-service-actor") == "persona:persona-cycle-test"
        if fault == "timeout":
            raise TimeoutError("sensitive transport context")
        return Response(b"[" if fault == "json" else b" " * 1048577)

    monkeypatch.setattr(consultation_client.urllib.request, "urlopen", wire)
    if fault == "credential":
        # Configured rotating file must fail closed, rather than use env fallback.
        from pathlib import Path
        Path(controller.owners.env["CONSULTATION_SERVICE_TOKEN_FILE"]).unlink()
    propose(gateway, tid, "request_input", missing_requirement="Read the dossier", human_actor_id="operator")
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["reason"] == "approved_source_unavailable:" + reason
    assert not research["commands"] and not research["notes"]
    assert "sensitive transport context" not in json.dumps(packet)
    assert not reads if fault in {"timeout", "credential"} else reads


@pytest.mark.parametrize("size,status", [(1048576, 200), (1048577, 200), (1048577, 403)])
def test_shared_consultation_client_enforces_byte_cap_before_json_decode(monkeypatch, size, status):
    import io
    from urllib.error import HTTPError
    from services.consultation.client import ConsultationServiceClient, ConsultationClientError
    from services.consultation import client as consultation_client
    reads = []

    class Response(io.BytesIO):
        def read(self, count=-1):
            reads.append(count)
            return super().read(count)

    raw = b'{"padding":"' + b"x" * (size - len(b'{"padding":""}')) + b'"}'

    def wire(request, *, timeout):
        response = Response(raw)
        if status != 200:
            raise HTTPError(request.full_url, status, "denied", {}, response)
        return response

    monkeypatch.setattr(consultation_client.urllib.request, "urlopen", wire)
    client = ConsultationServiceClient(base_url="http://consultation.invalid", token="fixture", tenant_id="tenant-a")
    if size == 1048576:
        assert client.get_meeting("mtg-boundary", max_response_bytes=1048576)["padding"]
    else:
        with pytest.raises(ConsultationClientError) as caught:
            client.get_meeting("mtg-boundary", max_response_bytes=1048576)
        assert caught.value.status_code == (403 if status == 403 else None)
        assert caught.value.payload == ({} if status == 403 else {"reason": "owner_response_budget_exceeded"})
    assert reads == [1048577]


def test_submit_next_same_subject_citation_and_restart_concurrency(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    propose(gateway, tid)
    with ThreadPoolExecutor(max_workers=2) as executor:
        packets = list(executor.map(lambda _: controller.consume_run(persona, "job-1", run(1)), range(2)))
    assert packets[0] == packets[1]
    assert packets[0]["persona_cycle"]["failure_reason"] is None
    result = packets[0]["persona_cycle"]["decisions"][0]
    assert result["status"] == "submitted" and result["delivered_by"] == persona["persona_id"]
    assert result["run_id"] == "gw-run-1"
    assert len(research["notes"]) == len(research["commands"]) == 1
    assert not packets[0]["act"]["live_capital_side_effects"]
    note = next(iter(research["notes"].values()))
    assert "run:gw-run-1" in note["body"] and "persona:persona-cycle-test" in note["body"]
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "The verified analysis supports keeping course",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_result:{tid}"]}]}
    packet = controller.consume_run(persona, "job-1", run(2))
    assert packet["persona_cycle"]["failure_reason"] is None
    assert note["note_id"] in gateway["prompts"][persona["persona_id"]]
    assert packet["persona_cycle"]["decisions"][0]["reason"].endswith("keeping course")
    assert len(research["notes"]) == 1
    import runpy
    from pathlib import Path
    verify = runpy.run_path(str(Path(__file__).parents[2] / "docs/deployment/evidence/"
        "PERSONA-MEETING-ACTION-EXECUTION-20261123/probe.py"))["verify"]
    receipt = verify(research["tickets"][tid], note, read_packets(controller.path), persona["persona_id"], "tenant-a")
    assert receipt["status"] == "passed" and receipt["run_id"] == "gw-run-1"
    with pytest.raises(AssertionError):
        verify(research["tickets"][tid], note, {packets[0]["packet_id"]: packets[0]}, persona["persona_id"], "tenant-a")


@pytest.mark.parametrize("lost_reply", [False, True, "accepted_after_reply_loss"])
def test_uncertain_write_journal_replays_without_new_note_or_model_work(action_system, lost_reply):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    propose(gateway, ticket()["ticket_id"])
    research["patch_outage"] = not lost_reply
    research["lose_submit_reply"] = lost_reply
    first = controller.consume_run(persona, "job-1", run(1))
    assert first["persona_cycle"]["decisions"][0]["status"] == "unavailable"
    assert len(research["notes"]) == 1
    research["patch_outage"] = False
    if lost_reply == "accepted_after_reply_loss":
        research["tickets"][ticket()["ticket_id"]].update(action_state="accepted", revision=2)
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Await the review",
        "evidence_refs": [], "none_applicable_reason": "No further proposal"}]}
    second = controller.consume_run(persona, "job-1", run(2))
    assert second["persona_cycle"]["meeting_action_recovery"][0]["status"] == "submitted"
    assert len(research["notes"]) == len(research["commands"]) == 1
    assert second["persona_cycle"]["meeting_action_recovery"][0]["run_id"] == "gw-run-1"


def test_request_exact_human_input_and_resume_original_ticket(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    missing_ref = "facts:external_doc:missing-custodian-report"
    # Original ticket carries an immutable previously missing chair source_ref.
    research["tickets"][tid]["meeting_action"]["source_refs"] = [missing_ref]
    research["meetings"]["meeting-origin"] = {
        "meeting_id": "meeting-origin",
        "tenant_id": "tenant-a",
        "case_file": {"digest": "frozen-public-case", "groups": {"facts": {"items": []}}},
    }

    # Before human input, the missing chair reference blocks any submit while staying visible for request_input.
    pre_obs = controller.owners.observe_meeting_actions(persona, {})
    assert pre_obs["runnable"][0]["source_unavailable"] == "meeting_source_not_resolved"
    assert pre_obs["runnable"][0]["original_source_unavailable"] == "meeting_source_not_resolved"
    assert pre_obs["runnable"][0]["missing_sources"] == [
        {"source_ref": missing_ref, "origin": "meeting_action", "reason": "meeting_source_not_resolved"}
    ]
    assert pre_obs["runnable"][0]["evidence_refs"] == []
    assert pre_obs["unavailable"] == [
        {"lane": "runnable", "ticket_id": tid, "source_ref": missing_ref, "reason": "meeting_source_not_resolved"}
    ]

    # Step 1: Persona requests the exact missing report on the original ticket.
    propose(gateway, tid, "request_input", missing_requirement="Supply the approved dataset snapshot", human_actor_id="human-analyst")
    first = controller.consume_run(persona, "job-1", run(1))
    assert first["persona_cycle"]["decisions"][0]["status"] == "waiting_for_input"
    assert list(research["commands"].values())[0]["reason"] == "Supply the approved dataset snapshot"
    assert not research["notes"]
    assert controller.owners.observe_meeting_actions(persona, {})["runnable"] == []

    # Step 2: If no new usable input exists (empty human refs, title-only, foreign tenant/ticket, private note, or owner outage),
    # the original ticket remains pending and cannot be submitted.
    for bad_case in ("empty", "title_only", "foreign_tenant", "private_note", "owner_outage"):
        row = research["tickets"][tid]
        snapshot = copy.deepcopy(row)
        notes_backup = copy.deepcopy(research["notes"])
        artifacts_backup = copy.deepcopy(research["artifacts"])
        try:
            if bad_case == "empty":
                row.update(action_state="in_progress", required_actor=persona["persona_id"],
                           human_input={"evidence_refs": [], "provided_by": "human-analyst"})
                expected_unavail = "human_input_evidence_missing"
            elif bad_case == "title_only":
                research["artifacts"]["art-title-only"] = {
                    "artifact_id": "art-title-only", "title": "Custodian report title only",
                    "checksum": "c-title", "tenant_id": "tenant-a"}
                row.update(action_state="in_progress", required_actor=persona["persona_id"],
                           human_input={"evidence_refs": [{"kind": "research_artifact", "artifact_id": "art-title-only", "checksum": "c-title"}],
                                        "provided_by": "human-analyst"})
                expected_unavail = "evidence_content_missing"
            elif bad_case == "foreign_tenant":
                research["notes"]["foreign-note"] = {
                    "note_id": "foreign-note", "body": "Other tenant secret",
                    "_meeting_binding": {"ticket_id": tid, "tenant_id": "tenant-b", "actor_id": "human-analyst"},
                    "_meeting_digest": "c-foreign"}
                row.update(action_state="in_progress", required_actor=persona["persona_id"],
                           human_input={"evidence_refs": [{"kind": "research_note", "artifact_id": "foreign-note", "checksum": "c-foreign"}],
                                        "provided_by": "human-analyst"})
                expected_unavail = "evidence_ticket_scope_mismatch"
            elif bad_case == "private_note":
                research["notes"]["priv-note"] = {
                    "note_id": "priv-note", "body": "Private persona memory leak",
                    "memory_layer": "persona_private",
                    "_meeting_binding": {"ticket_id": tid, "tenant_id": "tenant-a", "actor_id": "human-analyst"},
                    "_meeting_digest": "c-priv"}
                row.update(action_state="in_progress", required_actor=persona["persona_id"],
                           human_input={"evidence_refs": [{"kind": "research_note", "artifact_id": "priv-note", "checksum": "c-priv"}],
                                        "provided_by": "human-analyst"})
                expected_unavail = "private_source_forbidden"
            else:
                research["notes"]["ok-note"] = {
                    "note_id": "ok-note", "body": "Valid human content during consult outage",
                    "_meeting_binding": {"ticket_id": tid, "tenant_id": "tenant-a", "actor_id": "human-analyst"},
                    "_meeting_digest": "c-ok"}
                row.update(action_state="in_progress", required_actor=persona["persona_id"],
                           human_input={"evidence_refs": [{"kind": "research_note", "artifact_id": "ok-note", "checksum": "c-ok"}],
                                        "provided_by": "human-analyst"})
                research["consult_outage"] = True
                expected_unavail = "owner_http_503"
            bad_obs = controller.owners.observe_meeting_actions(persona, {})
            assert bad_obs["runnable"][0]["source_unavailable"] == expected_unavail
            assert bad_obs["runnable"][0]["evidence_refs"] == []
            with pytest.raises(ValueError, match="approved_source_unavailable:" + expected_unavail):
                controller.owners.meeting_action_plan(
                    persona, bad_obs["runnable"][0],
                    type("P", (), {"parameters": {
                        "ticket_id": tid, "action": "submit", "title": "T", "analysis": "A",
                        "evidence_refs": [{"kind": "research_note", "artifact_id": "ok-note"}]}})(),
                    {"packet_id": "p", "persona_cycle": {"tool_use": {"run_ref": "r", "run_id": "g"}}},
                )
        finally:
            research["consult_outage"] = False
            research["notes"] = notes_backup
            research["artifacts"] = artifacts_backup
            research["tickets"][tid] = snapshot

    # Step 3: Human supplies an authorized owner-bound research note via the normal Research owner routes
    # while the original chair source_ref remains immutable and missing from the meeting case file.
    human_note = controller.owners._action_http(
        persona, "/api/research/notes", method="POST",
        body={"meeting_ticket_id": tid, "idempotency_key": "human-input-1", "actor_id": "human-analyst",
              "title": "Approved dataset snapshot", "body": "Authorized dataset snapshot findings"})
    human_nid = human_note["note_id"]
    patched = controller.owners._action_http(
        persona, f"/api/research/tickets/{tid}", method="PATCH",
        body={"patch": {"action": "provide_input", "expected_revision": 1, "idempotency_key": "provide-1",
                        "evidence_refs": [{"kind": "research_note", "artifact_id": human_nid}]}})
    assert patched["action_state"] == "in_progress" and patched["required_actor"] == persona["persona_id"]
    assert research["tickets"][tid]["meeting_action"]["source_refs"] == [missing_ref]

    # Direct observation verifies independent resolution of the human note while preserving the missing origin ref and reason.
    research["calls"].clear()
    obs_after = controller.owners.observe_meeting_actions(persona, {})
    human_note_gets = [p for m, p in research["calls"] if m == "GET" and p == f"/api/research/notes/{human_nid}"]
    assert obs_after["runnable"][0]["human_input"] is True
    assert len(human_note_gets) == 1
    assert len(obs_after["runnable"][0]["evidence_refs"]) == 1
    assert obs_after["runnable"][0]["evidence_refs"][0]["artifact_id"] == human_nid
    assert "source_unavailable" not in obs_after["runnable"][0]
    assert obs_after["runnable"][0]["original_source_unavailable"] == "meeting_source_not_resolved"
    assert obs_after["runnable"][0]["missing_sources"] == [
        {"source_ref": missing_ref, "origin": "meeting_action", "reason": "meeting_source_not_resolved"}
    ]
    assert obs_after["unavailable"] == [
        {"lane": "runnable", "ticket_id": tid, "source_ref": missing_ref, "reason": "meeting_source_not_resolved"}
    ]

    # Step 4: Same Persona resumes on its existing cycle, cites the ticket and the human replacement evidence, and submits.
    propose(gateway, tid, evidence_refs=[{"kind": "research_note", "artifact_id": human_nid}])
    resumed = controller.consume_run(persona, "job-1", run(2))
    assert resumed["persona_cycle"]["failure_reason"] is None
    assert resumed["persona_cycle"]["decisions"][0]["status"] == "submitted"
    assert research["tickets"][tid]["owner"] == persona["persona_id"]
    assert research["tickets"][tid]["action_state"] == "submitted"
    assert "Authorized dataset snapshot findings" in gateway["prompts"][persona["persona_id"]]
    case = next(iter(resumed["persona_cycle"]["case_files"].values()))
    ticket_fact = next(i for i in case["groups"]["facts"]["items"] if i["item_id"] == f"facts:meeting_action_ticket:{tid}")
    assert len(ticket_fact["evidence_refs"]) == 1 and ticket_fact["evidence_refs"][0]["artifact_id"] == human_nid
    assert ticket_fact["subject_fields"]["original_source_unavailable"] == "meeting_source_not_resolved"
    assert ticket_fact["subject_fields"]["missing_sources"] == [
        {"source_ref": missing_ref, "origin": "meeting_action", "reason": "meeting_source_not_resolved"}
    ]
    submitted_note_id = research["tickets"][tid]["evidence_refs"][0]["artifact_id"]
    assert any(isinstance(r, dict) and r.get("kind") == "research_note" and r.get("artifact_id") == human_nid
               and r.get("checksum") for r in research["notes"][submitted_note_id]["source_refs"])

    # Step 5: Next decision cycle observes the submitted result on the original ticket and cites it.
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Verified human-unblocked analysis supports keeping course",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_result:{tid}"]}]}
    later = controller.consume_run(persona, "job-1", run(3))
    assert later["persona_cycle"]["failure_reason"] is None
    assert later["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"] == [f"facts:meeting_action_result:{tid}"]


def test_pagination_continues_without_hiding_unfinished_work(action_system):
    controller, gateway, owner, cap, research = action_system
    research["tickets"] = {ticket(n)["ticket_id"]: ticket(n) for n in range(1, 10)}
    persona = owner.list_json()[0]
    seen, cursor = set(), {}
    for _ in range(3):
        observed = controller.owners.observe_meeting_actions(persona, cursor)
        assert len(observed["runnable"]) <= 4
        cursor = observed["cursors"]
        seen.update(r["ticket_id"] for r in observed["runnable"])
    assert seen == set(research["tickets"])
    assert cursor["runnable"] is None
    assert len(research["calls"]) == 9  # three bounded list requests per normal tick (runnable + pool series + persona series)


@pytest.mark.parametrize("fault", ["decline", "uncited", "foreign_ticket", "no_tool_record", "timeout", "no_analysis", "unicode_record"])
def test_declined_rejected_or_unrecorded_output_never_delivers(action_system, fault):
    controller, gateway, owner, cap, research = action_system
    propose(gateway, ticket()["ticket_id"])
    p = gateway["answer"]["proposals"][0]
    if fault == "decline":
        p["parameters"]["action"] = "decline"
    elif fault == "uncited":
        p.pop("case_file_item_ids")
        p["none_applicable_reason"] = "Did not read the ticket"
    elif fault == "foreign_ticket":
        p["parameters"]["ticket_id"] = "foreign-ticket"
    elif fault == "no_tool_record":
        gateway["answer"] = None
    elif fault == "timeout":
        gateway["outage"] = True
    elif fault == "no_analysis":
        p["parameters"].pop("analysis")
    else:
        p["parameters"]["analysis"] = "研" * 2600  # 7,800 UTF-8 bytes, exceeds owner's ASCII JSON cap
    controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert not research["notes"] and not research["commands"]


def test_capability_joins_authorities_and_denies_labels_or_expired_access(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    snapshot = cap.get_for_persona(persona["persona_id"]).model_dump()
    evaluate = lambda p=persona, s=snapshot, **kw: evaluate_participant_action_capability(p, s, **kw)
    assert evaluate()["executable"]
    assert evaluate(run_purpose="panel_interpretation")["status"] == "advisory_only"
    assert not evaluate(run_purpose="consultation")["can_mutate_trading_state"]
    assert evaluate({**persona, "lifecycle_state": "consultable", "role": "chair"})["status"] == "advisory_only"
    for origin in ("private_servant", "agora_advisor"):
        assert evaluate({**persona, "metadata": {**persona["metadata"], "origin": origin}})["status"] == "advisory_only"
    assert evaluate({**persona, "consult_policy_id": "consult-panel.non-trading"})["status"] == "advisory_only"
    assert evaluate({**persona, "status": "suspended"})["status"] == "suspended"
    assert evaluate(s={**snapshot, "effective_workflows": []})["status"] == "no_workflow"
    assert evaluate(requirements={"required_data": ["foreign-private-bank"]})["status"] == "restricted_data"
    assert evaluate(s={**snapshot, "metadata": {**snapshot["metadata"], "expires_at": "2026-01-01T00:00:00Z"}})["status"] == "expired_access"
    assert evaluate(s={**snapshot, "effective_tools": ["read"]})["status"] == "downgraded_access"
    assert evaluate(owner_available=False)["status"] == "owner_unavailable"
    assert evaluate(s={**snapshot, "metadata": {}})["status"] == "downgraded_access"
    assert evaluate({**persona, "route_policy_id": "unknown"})["status"] == "no_workflow"
    resolver = PersonaPolicyResolver(tool_profiles={"tp": ToolProfile("tp", ["read"])},
        route_policies={"rp": RoutePolicy("rp", ["persona_daily_cycle"])})
    assert evaluate({**persona, "tool_profile_id": "tp", "route_policy_id": "rp"}, resolver=resolver)["status"] == "downgraded_access"


def test_capability_read_endpoint_is_tenant_scoped_and_rechecks_at_execution(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", "action-test-secret")
    client = TestClient(create_app(owner, capability_owner=cap))
    def headers(tenant):
        token = encode_jwt_hs256({"sub": "consultation-svc", "roles": ["viewer"],
            "tenant_id": tenant, "allowed_tenants": [tenant], "exp": 4102444800}, secret="action-test-secret")
        return {"Authorization": "Bearer " + token, "X-Tenant-Id": tenant}
    path = "/api/personas/persona-cycle-test/action-capability"
    assert client.get(path, headers=headers("tenant-a")).json()["executable"]
    assert client.get(path, headers=headers("tenant-b")).status_code == 404
    assert client.get(path, headers=headers("tenant-a"), params={"run_purpose": "consultation"}).json()["status"] == "advisory_only"
    propose(gateway, ticket()["ticket_id"])
    original = controller.owners.meeting_action_plan
    def suspend(*args):
        plan = original(*args)
        raw = owner._records.get("persona-cycle-test")
        owner._records.compare_and_set("persona-cycle-test", raw, {**raw, "status": "suspended"})
        return plan
    monkeypatch.setattr(controller.owners, "meeting_action_plan", suspend)
    packet = controller.consume_run(owner.list_json()[0], "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["status"] == "unavailable"
    assert not research["notes"]


def test_chair_string_citations_resolve_real_content_and_private_memory_is_refused(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    ref = "facts:registry_entry:artifact-cycle"
    research["tickets"][tid]["meeting_action"]["source_refs"] = [ref]
    item = {"item_id": ref, "source_id": "artifact-cycle", "kind": "registry_entry", "source_owner": "registry",
            "excerpt": "Owner execution bundle: momentum, 2330.TW; evaluated net-of-cost return 0.03"}
    research["meetings"]["meeting-origin"] = {"meeting_id": "meeting-origin", "tenant_id": "tenant-a",
        "case_file": {"digest": "frozen-public-case", "groups": {"facts": {"items": [item]}}}}
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": ref}])
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["status"] == "submitted"
    assert "evaluated net-of-cost return 0.03" in gateway["prompts"][persona["persona_id"]]
    item["memory_layer"] = "persona_private"
    research["tickets"][tid].update(action_state="returned", revision=2, required_actor=persona["persona_id"])
    observed = controller.owners.observe_meeting_actions(persona, {})
    # The obligation stays visible, but the private source cannot prompt a human workaround.
    assert observed["runnable"][0]["source_recovery"] == "hold"
    assert [r["source_unavailable"] for r in observed["runnable"]] == ["private_source_forbidden"]
    assert observed["runnable"][0]["evidence_refs"] == []
    assert observed["unavailable"][0]["reason"] == "private_source_forbidden"


def test_claimed_packet_restart_replays_saved_plan_without_buying_original_turn(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    propose(gateway, ticket()["ticket_id"])
    execute = controller.owners.meeting_action_execute
    def crash(*args):
        execute(*args)  # result made it to Research, then the process lost its packet update
        raise SystemExit("simulated process loss")
    monkeypatch.setattr(controller.owners, "meeting_action_execute", crash)
    with pytest.raises(SystemExit):
        controller.consume_run(persona, "job-1", run(1))
    assert next(iter(read_packets(controller.path).values()))["persona_cycle"]["phase"] == "claimed"
    assert controller.consume_run(persona, "job-1", run(1))["persona_cycle"]["failure_reason"] == "interrupted_cycle_outcome_unknown"
    monkeypatch.setattr(controller.owners, "meeting_action_execute", execute)
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Keep course",
        "evidence_refs": [], "none_applicable_reason": "Await review"}]}
    recovered = controller.consume_run(persona, "job-1", run(2))
    assert recovered["persona_cycle"]["meeting_action_recovery"][0]["status"] == "submitted"
    assert gateway["turns"] == 2
    assert len(research["notes"]) == len(research["commands"]) == 1


def test_meeting_action_budget_measurement(action_system):
    from pathlib import Path
    import os
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    research["tickets"] = {ticket(n)["ticket_id"]: ticket(n) for n in range(1, 5)}
    gateway["answer"] = {"proposals": []}
    for tid in research["tickets"]:
        propose(gateway, tid)
        gateway["answer"].setdefault("proposals", [])
    # Submit all four from the same real broker record; no extra turns/cadence.
    template = copy.deepcopy(gateway["answer"]["proposals"][0])
    gateway["answer"]["proposals"] = []
    for tid in research["tickets"]:
        p = copy.deepcopy(template)
        p["parameters"]["ticket_id"] = tid
        p["case_file_item_ids"] = [f"facts:meeting_action_ticket:{tid}"]
        gateway["answer"]["proposals"].append(p)
    controller.path = controller.path.with_suffix(".json")
    packet = controller.consume_run(persona, "job-1", run(1))
    assert all(d["status"] == "submitted" for d in packet["persona_cycle"]["decisions"])
    counts = {m: sum(method == m for method, _ in research["calls"]) for m in ("GET", "POST", "PATCH")}
    observed = packet["persona_cycle"]["observe_bundle"]
    report = {"fixture": "four assignments, one ordinary Persona turn, empty source refs",
        "owner_requests": counts, "total_owner_requests": len(research["calls"]),
        "turn_input_bytes": len(gateway["prompts"][persona["persona_id"]].encode()),
        "meeting_envelope_bytes": len(json.dumps(observed["meeting_actions"], ensure_ascii=False).encode()),
        "packet_bytes": len(json.dumps(packet, ensure_ascii=False).encode()),
        "hosted_format_store_bytes": controller.path.stat().st_size,
        "retained_packet_count": len(read_packets(controller.path)), "notes": len(research["notes"]),
        "notes_total_bytes": len(json.dumps(research["notes"], ensure_ascii=False).encode())}
    report["three_persona_example_per_trading_day"] = {
        "full_packet_bytes": 3 * report["packet_bytes"],
        "hosted_format_store_bytes": 3 * report["hosted_format_store_bytes"],
        "notes": 3 * report["notes"],
        "notes_bytes": 3 * report["notes_total_bytes"],
    }
    assert report["total_owner_requests"] == 19
    assert report["meeting_envelope_bytes"] < 196608
    target = os.getenv("PERSONA_ACTION_MEASUREMENT_PATH")
    if target:
        Path(target).write_text(json.dumps(report, indent=2) + "\n")


def test_paper_advisory_receipt_does_not_cap_daily_cycle_and_explicit_limits_win(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    explicit = cap.get_for_persona(persona["persona_id"]).model_dump()
    # Actual hosted shape: owner-verified advisory receipt, persona_opinion only, no tools/workflows.
    advisory = {**explicit, "snapshot_id": "cap-advisory-" + persona["persona_id"], "capabilities": ["persona_opinion"],
                "allowed_capabilities": ["persona_opinion"], "effective_tools": [], "effective_workflows": [],
                "generated_at": "2026-11-24T00:00:00Z",
                "metadata": {"canonical_write_authority": "persona_service", "scope": "paper_advisory"}}
    evaluate = lambda p=persona, s=advisory, **kw: evaluate_participant_action_capability(p, s, **kw)
    assert evaluate()["executable"] and evaluate()["allowed_deliverables"] == ["research_note"]
    assert not evaluate(run_purpose="consultation")["executable"]  # advisory receipt grants nothing outside daily purpose
    assert not evaluate(run_purpose="consultation")["can_mutate_trading_state"]
    assert evaluate({**persona, "status": "suspended"})["status"] == "suspended"
    assert evaluate({**persona, "metadata": {**persona["metadata"], "persona_harness": {}}})["status"] == "no_workflow"
    assert evaluate(s={**advisory, "restrictions": ["advisory_only"]})["status"] == "advisory_only"
    assert evaluate(requirements={"required_data": ["foreign-private-bank"]})["status"] == "restricted_data"
    assert evaluate(s={**advisory, "metadata": {**advisory["metadata"], "access_status": "expired"}})["status"] == "expired_access"
    assert evaluate(s={**advisory, "metadata": {**advisory["metadata"], "canonical_write_authority": "bff"}})["status"] == "downgraded_access"
    # A later advisory receipt never shadows an explicit daily denial.
    cap.upsert(UpsertCapabilitySnapshotRequest(actor_id="operator", snapshot_id="cap-denied",
        persona_id=persona["persona_id"], capabilities=["research_note"], restrictions=["no_execution"],
        effective_tools=PERSONA_AGENT_TOOL_PROFILE["allow"], effective_workflows=["persona_daily_cycle"],
        generated_at="2026-11-23T01:00:00Z"))
    cap.upsert(UpsertCapabilitySnapshotRequest(actor_id="operator", snapshot_id=advisory["snapshot_id"],
        persona_id=persona["persona_id"], capabilities=["persona_opinion"], generated_at="2026-11-24T00:00:00Z",
        metadata={"canonical_write_authority": "persona_service", "scope": "paper_advisory"}))
    assert cap.get_for_persona(persona["persona_id"], "daily_cycle").snapshot_id == "cap-denied"
    assert not controller.owners.action_capability(persona)["executable"]


def test_title_only_research_artifact_is_not_evidence(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    controller.owners._action_http = lambda *a, **k: {"data": {"artifact_id": "art-1", "title": "Document title only",
        "checksum": "abc", "tenant_id": "tenant-a"}}
    with pytest.raises(ValueError, match="evidence_content_missing"):
        controller.owners._action_evidence(persona, {"kind": "research_artifact", "artifact_id": "art-1"}, "t")


REAL_GATED_DATA_SOURCES = [
    {"dataset": "tw_price_daily", "market": "TW", "cadence": "daily", "source_class": "live_pull",
     "connector_candidates": ["tw-twse-tpex-official-market"],
     "policy_gates": ["require_connector_approved", "require_schedule_active", "require_source_health_ok", "no_live_capital"]},
    {"dataset": "tw_broker_top", "market": "TW", "cadence": "daily", "source_class": "live_pull",
     "connector_candidates": ["tw-finmind-broker-daily-report"],
     "policy_gates": ["require_connector_approved", "require_schedule_active", "require_source_health_ok", "no_live_capital"]},
]
REAL_ENROLLED_PERSONA_IDS = (
    "persona-2448c7053e33ea48da47",
    "persona-6507750312870d03a241",
    "persona-ee7112a829d38b9135ac",
)


def test_real_three_persona_gated_data_shape_executes_note_and_restricts_unavailable_feed(action_system):
    controller, gateway, owner, cap, research = action_system
    base_persona = owner.list_json()[0]
    for pid in REAL_ENROLLED_PERSONA_IDS:
        meta = copy.deepcopy(base_persona["metadata"])
        meta["persona_harness"]["versions"][0]["persona_id"] = pid
        real_persona = {
            **base_persona,
            "persona_id": pid,
            "tenant_id": "tenant-dev",
            "lifecycle_state": "paper_owner",
            "status": "active",
            "required_data_sources": copy.deepcopy(REAL_GATED_DATA_SOURCES),
            "metadata": meta,
        }
        advisory = {
            "snapshot_id": f"cap-advisory-{pid}",
            "persona_id": pid,
            "capabilities": ["persona_opinion"],
            "allowed_capabilities": ["persona_opinion"],
            "effective_tools": [],
            "effective_skills": [],
            "effective_workflows": [],
            "restrictions": [],
            "generated_at": "2026-11-23T05:45:54Z",
            "source_refs": ["governance:paper_advisory"],
            "metadata": {"canonical_write_authority": "persona_service", "scope": "paper_advisory", "accessible_data": []},
        }
        daily = evaluate_participant_action_capability(real_persona, advisory, run_purpose="daily_cycle")
        assert daily["status"] == "allowed" and daily["executable"] is True
        assert daily["can_be_assigned"] and daily["can_receive_persona_action"] and daily["can_execute_in_current_run"]
        assert not daily["can_mutate_trading_state"] and daily["allowed_deliverables"] == ["research_note"]
        assert daily["accessible_data"] == []  # never fabricate accessible_data
        consult = evaluate_participant_action_capability(real_persona, advisory, run_purpose="consultation")
        assert not consult["executable"] and not consult["can_execute_in_current_run"] and not consult["can_mutate_trading_state"]
        for ds in ("tw_price_daily", "tw_broker_top", "foreign-private-bank"):
            restricted = evaluate_participant_action_capability(
                real_persona, advisory, run_purpose="daily_cycle", requirements={"required_data": [ds]})
            assert restricted["status"] == "restricted_data" and not restricted["executable"]
            assert restricted["reason"] == "deliverable_data_not_accessible" and restricted["missing_data"] == [ds]
        market_req = evaluate_participant_action_capability(
            real_persona, advisory, run_purpose="daily_cycle", requirements={"requires_market_data": True})
        assert market_req["status"] == "restricted_data" and market_req["missing_data"] == ["tw_broker_top", "tw_price_daily"]
        with_access = {**advisory, "metadata": {**advisory["metadata"], "accessible_data": ["tw_price_daily"]}}
        allowed_feed = evaluate_participant_action_capability(
            real_persona, with_access, run_purpose="daily_cycle", requirements={"required_data": ["tw_price_daily"]})
        assert allowed_feed["status"] == "allowed" and allowed_feed["executable"] and allowed_feed["accessible_data"] == ["tw_price_daily"]
        for bad_meta in (
            {"unhealthy_data": ["tw_price_daily"]},
            {"data_health": {"tw_price_daily": "unhealthy"}},
            {"inactive_schedules": ["tw_price_daily"]},
            {"unapproved_connectors": ["tw_price_daily"]},
            {"revoked_data": ["tw_price_daily"]},
            {"failed_policy_gates": {"tw_price_daily": ["require_source_health_ok"]}},
        ):
            denied = evaluate_participant_action_capability(
                real_persona, {**advisory, "metadata": {**with_access["metadata"], **bad_meta}},
                run_purpose="daily_cycle", requirements={"required_data": ["tw_price_daily"]})
            assert denied["status"] == "restricted_data" and denied["missing_data"] == ["tw_price_daily"]
        seed_persona = {**real_persona, "required_data_sources": [
            {**REAL_GATED_DATA_SOURCES[0], "source_class": "seed_only"}]}
        assert evaluate_participant_action_capability(
            seed_persona, with_access, run_purpose="daily_cycle",
            requirements={"required_data": ["tw_price_daily"]})["status"] == "restricted_data"

    # End-to-end execution + later decision citation on the gated Persona record with accessible_data=[].
    raw_record = owner._records.get("persona-cycle-test")
    owner._records.compare_and_set("persona-cycle-test", raw_record, {
        **raw_record, "required_data_sources": copy.deepcopy(REAL_GATED_DATA_SOURCES)})
    cap._records = PersistentCapabilitySnapshotOwner.from_json_path(
        controller.path.parent / "capability-advisory-only.json")._records
    cap.upsert(UpsertCapabilitySnapshotRequest(
        actor_id="operator", snapshot_id="cap-advisory-persona-cycle-test",
        persona_id="persona-cycle-test", capabilities=["persona_opinion"],
        generated_at="2026-11-24T00:00:00Z",
        metadata={"canonical_write_authority": "persona_service", "scope": "paper_advisory", "accessible_data": []}))
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    propose(gateway, tid)
    first = controller.consume_run(persona, "job-1", run(1))
    assert first["persona_cycle"]["failure_reason"] is None
    assert first["persona_cycle"]["decisions"][0]["status"] == "submitted"
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Same-ticket note suffices to keep course",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_result:{tid}"]}]}
    second = controller.consume_run(persona, "job-1", run(2))
    assert second["persona_cycle"]["failure_reason"] is None
    assert second["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"] == [f"facts:meeting_action_result:{tid}"]
    # A ticket explicitly requiring unavailable gated market data remains blocked at execution.
    gated_ticket = ticket(2)
    gated_ticket["meeting_action"]["required_data"] = ["tw_price_daily"]
    research["tickets"][gated_ticket["ticket_id"]] = gated_ticket
    propose(gateway, gated_ticket["ticket_id"])
    third = controller.consume_run(persona, "job-1", run(3))
    assert third["persona_cycle"]["decisions"][0]["status"] == "unavailable"
    assert third["persona_cycle"]["decisions"][0]["reason"] == "deliverable_data_not_accessible"


def test_personal_result_scope_is_not_starved_by_full_pool_page(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    rows = []
    for n in range(1, 7):
        t = ticket(n, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}", action_state="accepted")
        rows.append((t, f"note-pool-{n}"))
    personal = ticket(9, owner=pid, assignee_kind="persona", subject_ref=f"persona:{pid}",
                      meeting_type="MT-2", action_state="accepted")
    rows.append((personal, "note-personal-9"))
    research["tickets"], research["notes"] = {}, {}
    for t, nid in rows:
        digest_value = "digest-" + nid
        t["review_decision"] = {"decision": "accept", "reason": "ok", "review_source": "mtg-x"}
        t["evidence_refs"] = [{"kind": "research_note", "artifact_id": nid, "checksum": digest_value}]
        research["tickets"][t["ticket_id"]] = t
        research["notes"][nid] = {"note_id": nid, "title": nid, "body": nid,
                                  "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t["ticket_id"],
                                                       "actor_id": "persona-pool-cycle"},
                                  "_meeting_digest": digest_value}
    monkeypatch.setattr(controller.owners, "_action_evidence",
                        lambda p_, ref, *a, **k: {"kind": ref["kind"], "artifact_id": ref["artifact_id"],
                                                  "checksum": ref["checksum"], "excerpt": "x"})
    observed = controller.owners.observe_meeting_actions(persona, {})
    ids = [r["ticket_id"] for r in observed["verified_results"]]
    assert not observed["unavailable"], observed["unavailable"]
    assert len(ids) == 4 and personal["ticket_id"] in ids
    assert observed["pending_pages"]["verified_results"] is True
    assert observed["cursors"].get("verified_results")


def test_pool_topup_exhaustion_clears_pending_pages_when_personal_empty(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    research["tickets"], research["notes"] = {}, {}
    for n in range(1, 5):
        t = ticket(n, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}", action_state="accepted")
        nid = f"note-pool-{n}"
        digest_value = "digest-" + nid
        t["review_decision"] = {"decision": "accept", "reason": "ok", "review_source": "mtg-x"}
        t["evidence_refs"] = [{"kind": "research_note", "artifact_id": nid, "checksum": digest_value}]
        research["tickets"][t["ticket_id"]] = t
        research["notes"][nid] = {"note_id": nid, "title": nid, "body": nid,
                                  "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t["ticket_id"],
                                                       "actor_id": "persona-pool-cycle"},
                                  "_meeting_digest": digest_value}
    monkeypatch.setattr(controller.owners, "_action_evidence",
                        lambda p_, ref, *a, **k: {"kind": ref["kind"], "artifact_id": ref["artifact_id"],
                                                  "checksum": ref["checksum"], "excerpt": "x"})
    observed = controller.owners.observe_meeting_actions(persona, {})
    assert len(observed["verified_results"]) == 4
    assert observed["pending_pages"]["verified_results"] is False
    assert observed["cursors"].get("verified_results") is None


def test_mt1_pool_series_human_and_persona_results_reach_decide_with_zero_semantic_hits(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]

    # 1. Accepted Persona-owned MT-1 row with M's normalized pool:<chair> subject_ref.
    t_accepted = ticket(1, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}", action_state="accepted")
    t_accepted["review_decision"] = {"decision": "accept", "reason": "Verified pool analysis", "review_source": "mtg-w48"}
    n_accepted = {"note_id": "note-persona-accepted", "title": "Pool drawdown review",
                  "body": "Accepted Persona pool analysis: drawdown stayed within 1.8% budget.",
                  "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_accepted["ticket_id"], "actor_id": "persona-pool-cycle"},
                  "_meeting_digest": "digest-persona-accepted"}
    t_accepted["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-persona-accepted", "checksum": "digest-persona-accepted"}]

    # 2. Submitted (unreviewed) Persona-owned MT-1 row for the same pool.
    t_submitted = ticket(2, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}", action_state="submitted")
    n_submitted = {"note_id": "note-persona-submitted", "title": "Pending turnover check",
                   "body": "Submitted Persona analysis awaiting next chair review.",
                   "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_submitted["ticket_id"], "actor_id": "persona-pool-cycle"},
                   "_meeting_digest": "digest-persona-submitted"}
    t_submitted["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-persona-submitted", "checksum": "digest-persona-submitted"}]

    # 3. Reviewed human deliverable (owner=operator, assignee_kind=human) for the same pool:<chair>.
    t_human = ticket(3, owner="operator", assignee_kind="human", subject_ref=f"pool:{pid}",
                     action_state="accepted", required_actor="operator")
    t_human["description"] = "Only a human can obtain the signed custodian fee schedule."
    t_human["meeting_action"]["deliverable"] = "Verify custodian fee tier schedule for the pool"
    t_human["review_decision"] = {"decision": "accept", "reason": "Custodian schedule verified", "review_source": "mtg-w48"}
    n_human = {"note_id": "note-human-accepted", "title": "Custodian fee schedule",
               "body": "Human operator verified custodian fee is 4 bps; no fee tier change.",
               "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_human["ticket_id"], "actor_id": "signed-in-alice"},
               "_meeting_digest": "digest-human-accepted"}
    t_human["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-human-accepted", "checksum": "digest-human-accepted"}]

    # 4. Supported genuine historical/persona series (MT-2 persona:<id>).
    t_hist = ticket(4, owner=pid, assignee_kind="persona", subject_ref=f"persona:{pid}",
                    meeting_type="MT-2", action_state="accepted")
    n_hist = {"note_id": "note-hist-accepted", "title": "Historical MT-2 lesson",
              "body": "Genuine historical persona series note.",
              "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_hist["ticket_id"], "actor_id": "persona-pool-cycle"},
              "_meeting_digest": "digest-hist-accepted"}
    t_hist["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-hist-accepted", "checksum": "digest-hist-accepted"}]

    # 5. Unrelated pools, invalid historical series, and open human ticket (must all be suppressed).
    t_other_pool = ticket(5, owner="persona-6507750312870d03a241", assignee_kind="persona",
                          subject_ref="pool:persona-6507750312870d03a241", action_state="accepted")
    t_other_pool["_unfiltered"] = True  # even if an unfiltered response returned it, Python series check suppresses it
    t_other_pool["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-other-pool", "checksum": "digest-other"}]
    n_other = {"note_id": "note-other-pool", "title": "Foreign pool note", "body": "Unrelated pool secret",
               "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_other_pool["ticket_id"], "actor_id": "persona-pool-cycle"},
               "_meeting_digest": "digest-other"}
    t_fake_hist = ticket(6, owner=pid, assignee_kind="persona", subject_ref=f"persona:{pid}",
                         meeting_type="MT-3", action_state="accepted")
    t_fake_hist["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-hist-accepted", "checksum": "digest-hist-accepted"}]
    t_open_human = ticket(7, owner="operator", assignee_kind="human", subject_ref=f"pool:{pid}", action_state="open")

    research["tickets"] = {t["ticket_id"]: t for t in (
        t_accepted, t_submitted, t_human, t_hist, t_other_pool, t_fake_hist, t_open_human)}
    research["notes"] = {n["note_id"]: n for n in (n_accepted, n_submitted, n_human, n_hist, n_other)}

    # Force zero semantic memory/search hits in the composed case file.
    orig_case_file = controller.owners.case_file
    def zero_semantic_case_file(*args, **kwargs):
        case = orig_case_file(*args, **kwargs)
        for gname in ("similar_history", "lessons", "evidence"):
            case["groups"][gname]["items"] = []
        return case
    monkeypatch.setattr(controller.owners, "case_file", zero_semantic_case_file)

    gateway["answer"] = {"proposals": [{"kind": "no_action",
        "reason": "Keep course: accepted pool analysis and verified human custodian fee schedule show no drift",
        "evidence_refs": [],
        "case_file_item_ids": [
            f"facts:meeting_action_result:{t_accepted['ticket_id']}",
            f"facts:meeting_action_result:{t_human['ticket_id']}",
            f"facts:meeting_action_result:{t_submitted['ticket_id']}",
            f"facts:meeting_action_result:{t_hist['ticket_id']}",
        ]}]}

    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["failure_reason"] is None
    observed = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    assert observed["runnable"] == [] and observed["unavailable"] == []
    by_id = {r["ticket_id"]: r for r in observed["verified_results"]}
    assert set(by_id) == {t_accepted["ticket_id"], t_submitted["ticket_id"], t_human["ticket_id"], t_hist["ticket_id"]}
    assert by_id[t_accepted["ticket_id"]]["review_status"] == "accepted" and by_id[t_accepted["ticket_id"]]["accepted"] is True
    assert by_id[t_accepted["ticket_id"]]["accountable_persona_id"] == pid
    assert by_id[t_submitted["ticket_id"]]["review_status"] == "submitted" and by_id[t_submitted["ticket_id"]]["accepted"] is False
    assert by_id[t_human["ticket_id"]]["assignee_kind"] == "human" and by_id[t_human["ticket_id"]]["owner"] == "operator"
    assert by_id[t_human["ticket_id"]]["accountable_persona_id"] is None
    assert by_id[t_human["ticket_id"]]["review_status"] == "accepted" and by_id[t_human["ticket_id"]]["accepted"] is True

    prompt = gateway["prompts"][pid]
    assert "Human operator verified custodian fee is 4 bps" in prompt
    assert "Unrelated pool secret" not in prompt and t_other_pool["ticket_id"] not in prompt and t_fake_hist["ticket_id"] not in prompt
    case = next(iter(packet["persona_cycle"]["case_files"].values()))
    fact_items = {i["item_id"]: i for i in case["groups"]["facts"]["items"] if i["kind"] == "meeting_action_result"}
    assert fact_items[f"facts:meeting_action_result:{t_human['ticket_id']}"]["subject_fields"]["assignee_kind"] == "human"
    assert fact_items[f"facts:meeting_action_result:{t_human['ticket_id']}"]["subject_fields"]["owner"] == "operator"
    assert fact_items[f"facts:meeting_action_result:{t_human['ticket_id']}"]["subject_fields"]["accepted"] is True
    assert fact_items[f"facts:meeting_action_result:{t_submitted['ticket_id']}"]["subject_fields"]["accepted"] is False
    assert fact_items[f"facts:meeting_action_result:{t_submitted['ticket_id']}"]["subject_fields"]["review_status"] == "submitted"
    assert "[accepted; human:operator]" in fact_items[f"facts:meeting_action_result:{t_human['ticket_id']}"]["excerpt"]
    assert "[submitted; persona:" in fact_items[f"facts:meeting_action_result:{t_submitted['ticket_id']}"]["excerpt"]

    # Shared peer-Persona research on the same pool is available as evidence without treating the peer as the deciding Persona.
    t_peer = ticket(8, owner="persona-2448c7053e33ea48da47", assignee_kind="persona",
                    subject_ref=f"pool:{pid}", action_state="accepted")
    n_peer = {"note_id": "note-peer-accepted", "title": "Peer cross-check",
              "body": "Peer persona confirmed liquidity capacity on 2330.TW.",
              "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_peer["ticket_id"], "actor_id": "persona-pool-cycle"},
              "_meeting_digest": "digest-peer-accepted"}
    t_peer["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-peer-accepted", "checksum": "digest-peer-accepted"}]
    research["tickets"] = {t_peer["ticket_id"]: t_peer}
    research["notes"]["note-peer-accepted"] = n_peer
    peer_obs = controller.owners.observe_meeting_actions(persona, {})
    assert len(peer_obs["verified_results"]) == 1
    assert peer_obs["verified_results"][0]["owner"] == "persona-2448c7053e33ea48da47"
    assert peer_obs["verified_results"][0]["accountable_persona_id"] is None


def mt2_human_result(persona_id):
    row = ticket(owner="operator", assignee_kind="human", subject_ref=f"persona:{persona_id}",
                 meeting_type="MT-2", action_state="accepted")
    row.update(revision=2, required_actor=None, reviewer_id="consultation-svc",
               review_decision={"decision": "accept", "reason": "Signed report checked against the criterion",
                                "review_source": "mtg-next-mt2", "reviewed_by": "consultation-svc",
                                "submission_revision": 1})
    note = {"note_id": "human-mt2-note", "title": "Verified lesson report",
            "body": "Human MT-2 report: execution slippage stayed within 4 bps; keep the current limit.",
            "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": row["ticket_id"],
                                 "actor_id": "operator"}, "_meeting_digest": "human-mt2-digest"}
    row["evidence_refs"] = [{"kind": "research_note", "artifact_id": note["note_id"],
                             "checksum": note["_meeting_digest"]}]
    return row, note


def test_mt2_accepted_human_result_reaches_normal_decision_without_semantic_hits(action_system, monkeypatch):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    row, note = mt2_human_result(pid)
    tid = row["ticket_id"]
    research["tickets"] = {tid: row}  # No Persona-owned ticket to mask the human result.
    research["notes"] = {note["note_id"]: note}
    original = controller.owners.case_file
    def zero_semantic(*args, **kwargs):
        case = original(*args, **kwargs)
        for name in ("similar_history", "lessons", "evidence"):
            case["groups"][name]["items"] = []
        return case
    monkeypatch.setattr(controller.owners, "case_file", zero_semantic)
    item_id = f"facts:meeting_action_result:{tid}"
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Verified slippage supports keeping course",
        "evidence_refs": [], "case_file_item_ids": [item_id]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    observed = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    assert observed["unavailable"] == [] and observed["runnable"] == []
    assert len(observed["verified_results"]) == 1
    result = observed["verified_results"][0]
    assert result["owner"] == result["assignee"] == "operator"
    assert result["assignee_kind"] == "human" and result["accountable_persona_id"] is None
    assert result["reviewer_id"] == result["review_decision"]["reviewed_by"] == "consultation-svc"
    assert result["accepted"] and result["evidence_refs"][0]["excerpt"] == note["body"]
    prompt = gateway["prompts"][pid]
    assert note["body"] in prompt and item_id in prompt
    case = next(iter(packet["persona_cycle"]["case_files"].values()))
    fact = next(i for i in case["groups"]["facts"]["items"] if i["item_id"] == item_id)
    assert note["body"] in fact["excerpt"] and "[accepted; human:operator]" in fact["excerpt"]
    assert fact["subject_fields"]["reviewer_id"] == "consultation-svc"
    assert fact["subject_fields"]["review_decision"] == row["review_decision"]
    assert fact["evidence_refs"] == row["evidence_refs"]
    assert packet["persona_cycle"]["failure_reason"] is None
    assert packet["persona_cycle"]["decisions"][0]["cited_case_file_item_ids"] == [item_id]
    assert not research["commands"] and not any(m != "GET" for m, _ in research["calls"])
    queries = [parse_qs(urlsplit(p).query) for m, p in research["calls"] if p.startswith("/api/research/tickets?")]
    assert len(queries) == 3
    assert all("owner" not in q for q in queries if "subject_ref" in q)


@pytest.mark.parametrize("fault", [
    "other_persona", "unsupported_meeting", "peer_persona", "human_runnable", "submitted",
    "missing_review", "self_review", "returned_review", "missing_reviewer", "missing_review_source",
    "ticket_tenant", "note_tenant", "note_ticket", "private_note", "checksum", "title_only",
])
def test_mt2_human_result_scope_and_evidence_fail_closed(action_system, fault):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, note = mt2_human_result(persona["persona_id"])
    if fault == "other_persona":
        row["meeting_action"]["subject_ref"] = "persona:someone-else"
        row["_unfiltered"] = True  # Consumer must reject even an overbroad owner response.
    elif fault == "unsupported_meeting":
        row["meeting_action"]["meeting_type"] = "MT-3"
    elif fault == "peer_persona":
        row["owner"], row["meeting_action"]["assignee_kind"] = "persona-peer", "persona"
    elif fault == "human_runnable":
        row.update(owner=persona["persona_id"], required_actor=persona["persona_id"], action_state="open")
    elif fault == "submitted":
        row["action_state"] = "submitted"
    elif fault == "missing_review":
        row.pop("review_decision")
    elif fault == "self_review":
        row["review_decision"]["reviewed_by"] = "operator"
    elif fault == "returned_review":
        row["review_decision"]["decision"] = "return"
    elif fault == "missing_reviewer":
        row["review_decision"].pop("reviewed_by")
    elif fault == "missing_review_source":
        row["review_decision"].pop("review_source")
    elif fault == "ticket_tenant":
        row["tenant_id"] = "tenant-b"
    elif fault == "note_tenant":
        note["_meeting_binding"]["tenant_id"] = "tenant-b"
    elif fault == "note_ticket":
        note["_meeting_binding"]["ticket_id"] = "another-ticket"
    elif fault == "private_note":
        note["visibility"] = "private"
    elif fault == "checksum":
        note["_meeting_digest"] = "changed-after-review"
    elif fault == "title_only":
        note["body"] = note["title"]
    research["tickets"] = {row["ticket_id"]: row}
    research["notes"] = {note["note_id"]: note}
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "No usable result",
        "evidence_refs": [], "none_applicable_reason": "No verified same-subject evidence"}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    observed = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    assert observed["verified_results"] == [] and observed["runnable"] == []
    assert note["body"] not in gateway["prompts"][persona["persona_id"]]
    assert f"facts:meeting_action_result:{row['ticket_id']}" not in gateway["prompts"][persona["persona_id"]]
    if fault in {"other_persona", "unsupported_meeting", "peer_persona"}:
        assert not any(p.endswith("/" + note["note_id"]) for m, p in research["calls"])
    assert not research["commands"]


def test_human_replacement_prioritizes_bounds_requires_citation_and_never_bypasses_denied_dataset(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    avail_ref = "facts:registry_entry:avail-item"
    missing_ref = "facts:external_doc:missing-item"
    extra_origin_refs = [f"facts:registry_entry:extra-{i}" for i in range(6)]
    items = [
        {"item_id": avail_ref, "source_id": "avail-item", "kind": "registry_entry",
         "source_owner": "registry", "excerpt": "Available origin benchmark return 0.02"}
    ] + [
        {"item_id": r, "source_id": f"extra-{i}", "kind": "registry_entry",
         "source_owner": "registry", "excerpt": f"Extra origin fact {i}"}
        for i, r in enumerate(extra_origin_refs)
    ]
    research["meetings"]["meeting-origin"] = {
        "meeting_id": "meeting-origin", "tenant_id": "tenant-a",
        "case_file": {"digest": "frozen-public-case", "groups": {"facts": {"items": items}}},
    }
    row = research["tickets"][tid]
    row["meeting_action"]["source_refs"] = [missing_ref, avail_ref] + extra_origin_refs  # 8 origin refs total
    human_refs = []
    for i in range(3):
        nid = f"human-note-{i}"
        research["notes"][nid] = {
            "note_id": nid, "body": f"Authorized human replacement part {i}",
            "_meeting_binding": {"ticket_id": tid, "tenant_id": "tenant-a", "actor_id": "human-analyst"},
            "_meeting_digest": f"digest-human-{i}",
        }
        human_refs.append({"kind": "research_note", "artifact_id": nid, "checksum": f"digest-human-{i}"})
    row.update(action_state="in_progress", required_actor=persona["persona_id"], revision=2,
               human_input={"evidence_refs": human_refs, "provided_by": "human-analyst"})

    obs = controller.owners.observe_meeting_actions(persona, {})
    t_obs = obs["runnable"][0]
    # 3 human refs + 8 origin refs are bounded to 8 total resolved/checked items, with human refs prioritized first.
    assert [r["artifact_id"] for r in t_obs["evidence_refs"][:3]] == ["human-note-0", "human-note-1", "human-note-2"]
    assert len(t_obs["evidence_refs"]) == 7  # 3 human + 4 available origin (1 of the 5 checked origin slots was missing_ref)
    assert t_obs["original_source_unavailable"] == "meeting_source_not_resolved"
    assert t_obs["missing_sources"] == [
        {"source_ref": missing_ref, "origin": "meeting_action", "reason": "meeting_source_not_resolved"}
    ]

    # Citing only the available origin ref without citing the human replacement for the missing origin ref is refused.
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": avail_ref}])
    refused = controller.consume_run(persona, "job-1", run(1))
    assert refused["persona_cycle"]["decisions"][0]["status"] == "rejected"
    assert refused["persona_cycle"]["decisions"][0]["reason"] == "approved_source_unavailable:meeting_source_not_resolved"

    # Citing the human replacement still cannot bypass a real denied dataset gate at execution.
    raw_record = owner._records.get("persona-cycle-test")
    owner._records.compare_and_set("persona-cycle-test", raw_record, {
        **raw_record, "required_data_sources": copy.deepcopy(REAL_GATED_DATA_SOURCES)})
    cap.upsert(UpsertCapabilitySnapshotRequest(
        actor_id="operator", snapshot_id="cap-advisory-persona-cycle-test",
        persona_id="persona-cycle-test", capabilities=["persona_opinion"],
        generated_at="2026-11-24T00:00:00Z",
        metadata={"canonical_write_authority": "persona_service", "scope": "paper_advisory", "accessible_data": []}))
    row["meeting_action"]["required_data"] = ["tw_price_daily"]
    propose(gateway, tid, evidence_refs=[{"kind": "research_note", "artifact_id": "human-note-0"}])
    denied = controller.consume_run(owner.list_json()[0], "job-1", run(2))
    assert denied["persona_cycle"]["decisions"][0]["status"] == "unavailable"
    assert denied["persona_cycle"]["decisions"][0]["reason"] == "deliverable_data_not_accessible"


@pytest.mark.parametrize("model_recipient", [None, "consultation-svc", "persona-pool-cycle", "persona-cycle-test",
                                            "invented-human", "foreign-user", "operator"])
def test_model_recipient_never_selects_the_required_human(action_system, model_recipient):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    tid = ticket()["ticket_id"]
    propose(gateway, tid, "request_input", missing_requirement="Supply the licensed timestamped excerpt",
            human_actor_id=model_recipient)
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["status"] == "waiting_for_input"
    cmd, = research["commands"].values()
    assert cmd["human_actor_id"] == "operator"
    assert research["tickets"][tid]["required_actor"] == "operator"
    before = list(research["calls"])
    assert controller.consume_run(persona, "job-1", run(1)) == packet
    assert research["calls"] == before


def test_request_receipt_must_bind_trusted_recipient(action_system, monkeypatch):
    controller, gateway, owner, cap, _ = action_system
    persona = owner.list_json()[0]
    original_http = controller.owners._action_http
    def misaddressed_receipt(p, path, *, method="GET", body=None):
        payload = original_http(p, path, method=method, body=body)
        if method == "PATCH":
            payload = copy.deepcopy(payload)
            payload["input_request"]["human_actor_id"] = "consultation-svc"
        return payload
    monkeypatch.setattr(controller.owners, "_action_http", misaddressed_receipt)
    propose(gateway, ticket()["ticket_id"], "request_input", missing_requirement="Supply the licensed dated excerpt")
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["status"] == "unavailable"


def test_owner_retirement_preserves_natural_original_correction_and_independent_work(world):
    """Real Research HTTP/Postgres + ordinary Persona reads; no read-side duplicate classifier."""
    from urllib.error import HTTPError
    from services.persona.persona_cycle_controller import CycleOwners
    from services.consultation.meeting_outputs import action_snapshot
    import services.research.tests.test_meeting_action_tickets as rt

    person, review_meeting = "persona-1", "mtg-original-correction-review"
    target = {"persona_id": person, "tenant_id": "tenant-a", "lifecycle_state": "paper_owner"}
    subject = "pool:" + person
    original = rt.create(world, rt.assignment("original", owner=person, subject=subject))
    oid = original["ticket_id"]
    n1 = rt.note(world, original, actor=person, key="original-analysis")
    submitted = rt.advance(rt.command(world, original, "submit", actor=person, evidence_refs=[n1]))
    returned = rt.advance(rt.command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                                     reason="Reconcile the observations", review_source=review_meeting))
    payload = rt.assignment(oid, owner=person, subject=subject)
    payload["meeting_action"]["meeting_id"] = review_meeting
    duplicate = rt.create(world, payload)
    did = duplicate["ticket_id"]
    # A legitimate second assignment can cite the same original; the reader must
    # not independently suppress it even after the actual duplicate is retired.
    payload["meeting_action"]["meeting_id"] = "mtg-independent-followup"
    independent = rt.create(world, payload)
    iid = independent["ticket_id"]
    frozen_receipt = action_snapshot(duplicate)
    before = copy.deepcopy(world[2]._tickets_store.get(oid))

    def read():
        ports = CycleOwners(None, None)
        paths = []

        def http(persona, path, *, method="GET", body=None):
            assert method == "GET"
            paths.append(path)
            response = world[1].get(path, headers=rt.headers("persona-pool-cycle", ("service",), persona["tenant_id"]))
            if response.status_code >= 400:
                raise HTTPError(path, response.status_code, "isolated owner response", None, None)
            return response.json()
        ports._action_http = http
        observed = ports.observe_meeting_actions(target, {})
        assert "superseded_duplicates" not in observed
        assert not any(path.startswith("/api/research/tickets/") for path in paths)
        return observed

    # Until the owner changes it, the historical duplicate is still open work.
    first = {r["ticket_id"]: r for r in read()["runnable"]}
    assert set(first) == {oid, did, iid}
    assert first[oid]["state"] == "returned" and first[did]["state"] == "open"
    retired = rt.advance(rt.retire(world, returned, duplicate))
    assert action_snapshot(retired)["overdue"] is False
    assert frozen_receipt["state"] == "open" and frozen_receipt["overdue"] is True
    assert world[2]._tickets_store.get(oid) == before
    for _ in range(2):
        assert rt.advance(rt.retire(world, returned, duplicate)) == retired
        rows = {r["ticket_id"]: r for r in read()["runnable"]}
        assert set(rows) == {oid, iid}
        assert rows[oid]["review_decision"]["reason"] == returned["review_decision"]["reason"]
        assert rows[oid]["prior_submission"]["evidence_refs"][0]["artifact_id"] == n1["artifact_id"]
    corrected = rt.note(world, returned, actor=person, key="corrected", body="Reconciled revision-matched evidence.")
    resubmitted = rt.advance(rt.command(world, returned, "submit", actor=person, evidence_refs=[corrected]))
    assert [r["ticket_id"] for r in read()["runnable"]] == [iid]
    rt.advance(rt.command(world, resubmitted, "accept", actor="consultation-svc", roles=("service",),
                          reason="Satisfies the original criterion", review_source="mtg-next-review"))
    assert [r["ticket_id"] for r in read()["runnable"]] == [iid]
    assert world[2]._tickets_store.get(did)["lifecycle_history"] == retired["lifecycle_history"]


def hosted_return_sources():
    """GET-only public owner projection; the live work is never mutated by these tests."""
    from pathlib import Path
    return json.loads((Path(__file__).resolve().parents[2] / 'docs/deployment/evidence/'
        'PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203/hosted-public-sources.json').read_text())


@pytest.fixture
def archived_search_owner(monkeypatch, tmp_path):
    """Real installed Search service, evidence repository and strict JWT auth; local HTTP bridge.

    Historical provenance comes from the three original GET receipts. The
    ordinary positive is independently built as an ordinary business ``news``
    record with ``access_scope=['research']`` (not literal ``public``) and
    comparable natural-language text: content phrases confer neither test
    status nor permission. Consultation needs no direct Source token.
    """
    from io import BytesIO
    from pathlib import Path
    from types import SimpleNamespace
    from services.consultation import meeting_outputs as mo
    from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, InMemoryEvidenceRepository
    from services.search.filters import is_test_origin_record
    from services.search.main import create_app as create_search_app
    from services.source_ingestion.connectors import SourceRecord
    import time
    provenance = json.loads((Path(__file__).resolve().parents[2] / 'docs/deployment/evidence/'
        'PERSONA-MEETING-ACTION-RETURN-SOURCES-20261203/archived-search-provenance.json').read_text())
    repo = InMemoryEvidenceRepository()
    builder = EvidenceBundleBuilder(repo)
    items = []
    text = 'Controlled research evidence for the deployed owner chain; compare the observed coverage.'
    for row in [*provenance['owner_receipt']['rows'], {'source_id':'ko-ordinary-research',
            'archived_bundle':'bundle-ordinary', 'connector_id':'research-desk',
            'content_ref':'note:ordinary-research', 'source_type':'news'}]:
        sid = row['source_id']
        stype = row.get('source_type', 'internal_note')
        source = SourceRecord(source_id='source-'+sid, connector_id=row['connector_id'],
            source_type=stype, title='Coverage research', content_ref=row['content_ref'],
            status='normalized', metadata={'tenant_id':'tenant-a','license_scope':'internal','access_scope':['research']})
        evidence = EvidenceItem(evidence_item_id='evi-'+sid, source_id=source.source_id,
            item_type='text_chunk', content_ref=row['content_ref'], citation_label=sid, body=text,
            access_scope=['research'], metadata={'tenant_id':'tenant-a'})
        bundle = builder.build_bundle(source_records=[source], evidence_items=[evidence],
            summary=text, created_by='research-desk', evidence_bundle_id=row['archived_bundle'])
        ko = builder.build_knowledge_object(knowledge_object_id=sid, source_record=source,
            evidence_item=evidence, evidence_bundle=bundle, title=source.title, text=text,
            metadata={'connector_id':row['connector_id'],'content_ref':row['content_ref']})
        assert is_test_origin_record(ko, evidence, bundle) == (sid != 'ko-ordinary-research')
        items.append({'item_id':'evidence:search_excerpt:'+sid, 'kind':'search_excerpt',
            'source_owner':'search','source_id':sid,'evidence_bundle_id':ko.evidence_bundle_id,
            'excerpt':text,'subject_fields':{}})
    secret = 'isolated-search-owner-secret-0123456789'
    monkeypatch.setenv('PANTHEON_SEARCH_AUTH_MODE', 'strict')
    monkeypatch.setenv('PANTHEON_SEARCH_JWT_SECRET', secret)
    monkeypatch.setenv('PANTHEON_SEARCH_BACKEND', 'jsonl')
    monkeypatch.delenv('PANTHEON_SOURCE_INGEST_API_URL', raising=False)
    monkeypatch.delenv('PANTHEON_SOURCE_INGEST_SERVICE_TOKEN', raising=False)
    token = encode_jwt_hs256({'sub':'persona_cycle_controller','service':'persona_cycle_controller',
        'roles':['researcher','persona_session'],'tenant_id':'tenant-a','allowed_tenants':['tenant-a'],
        'access_scopes':['operator','research','public'],'exp':int(time.time())+600},secret=secret)

    class _NoRankBackend:
        def search(self, *args, **kwargs):
            raise AssertionError('exact citation read must not run ranked search')
        def record_query(self, *args, **kwargs):
            raise AssertionError('exact citation read must not log ranked search queries')
        def check_health(self):
            return {'status':'ok','backend':'point_read_test'}

    index_path = tmp_path / 'search-snapshots.jsonl'
    app = create_search_app(
        index_store_path=index_path,
        evidence_store_path=tmp_path / 'unused-evidence.jsonl',
        materialize_store_path=tmp_path / 'materialize.jsonl',
        pipeline_store_path=tmp_path / 'pipeline.jsonl',
        retrieval_backend=_NoRankBackend(),
        evidence_repository=repo,
    )
    client = TestClient(app)
    calls, faults = [], {}
    original = mo.urllib.request.urlopen
    def post(request, **kwargs):
        if not request.full_url.startswith('http://search-owner.invalid/'):
            return original(request, **kwargs)
        path = urlsplit(request.full_url).path
        if path == '/api/search/v2/query':
            # Normal daily case-file search query is separate from archived citation resolution.
            return BytesIO(b'{"retrieval_mode":"hybrid","results":[]}')
        assert request.method == 'POST' and 0 < kwargs['timeout'] <= 10
        assert path == '/api/search/v2/citations/resolve'
        calls.append(request)
        if faults.get('http'):
            from urllib.error import HTTPError
            raise HTTPError(request.full_url,faults['http'],'private upstream body',None,None)
        response = client.post(path,content=request.data,headers=dict(request.header_items()))
        if response.status_code != 200:
            from urllib.error import HTTPError
            raise HTTPError(request.full_url,response.status_code,'scoped search refusal',None,None)
        return BytesIO(response.content)
    monkeypatch.setattr(mo.urllib.request,'urlopen',post)
    env = {'PANTHEON_SEARCH_API_URL':'http://search-owner.invalid',
        'PERSONA_SEARCH_SERVICE_TOKEN':token,'PANTHEON_SEARCH_SERVICE_TOKEN':token}
    for k,v in env.items():
        monkeypatch.setenv(k,v)
    return SimpleNamespace(env=env,items=items,calls=calls,faults=faults,repo=repo,
        client=client,token=token,secret=secret,index_path=index_path,provenance=provenance)


def test_archived_search_sources_checked_in_ordinary_observe_and_submission(action_system, archived_search_owner):
    controller,gateway,owner,cap,research=action_system
    persona=owner.list_json()[0]
    raw,_=returned_ticket(research,persona['persona_id'])
    old,new=local_review_sources(research,persona,raw)
    source=archived_search_owner
    controller.owners.env.update(source.env)
    # Same three upstream identities used by both historical November 30 cases.
    for meeting in (old,new):
        meeting['case_file']['groups']['evidence']={'items':copy.deepcopy(source.items)}
    before=copy.deepcopy(research['meetings'])
    observed,=controller.owners.observe_meeting_actions(persona,{})['runnable']
    review=observed['reviewer_sources']
    assert review['status']=='partial'
    assert [r['reason'] for r in review['unavailable']]==['test_source_forbidden']*3
    assert len(source.calls)==4  # shared cache across original and reviewing cases
    assert not source.index_path.exists() or not source.index_path.read_text().strip()
    assert research['meetings']==before
    from types import SimpleNamespace
    # Six attempts across the two snapshots cannot reintroduce the three
    # provenance-confirmed origins by supplying the exact meeting/digest.
    for meeting in (old,new):
        for item in source.items[:3]:
            proposal=SimpleNamespace(parameters={'action':'submit','title':'Correction','analysis':'Cited analysis',
                'evidence_refs':[{'kind':'meeting_case_item','artifact_id':item['item_id'],
                    'checksum':meeting['case_file']['digest'],'meeting_id':meeting['meeting_id'],
                    'case_file_id':meeting['case_file']['case_file_id']}]})
            with pytest.raises(ValueError,match='unapproved_analysis_reference'):
                controller.owners.meeting_action_plan(persona,observed,proposal,
                    {'packet_id':'isolated-no-write','persona_cycle':{'tool_use':{'run_ref':'run','run_id':'run'}}})
    chosen=next(r for r in observed['evidence_refs'] if 'ko-ordinary-research' in r['artifact_id']
                and r.get('meeting_id')==new['meeting_id'])
    propose(gateway,raw['ticket_id'],analysis='Independent ordinary Source evidence supports the correction.',
        evidence_refs=[{k:v for k,v in chosen.items() if k!='excerpt'}])
    packet=controller.consume_run(persona,'job-1',run(1))
    plan,=packet['persona_cycle']['meeting_action_attempts']
    assert plan['result']['status']=='submitted',plan
    assert plan['note']['source_refs'][0]['artifact_id']==chosen['artifact_id']
    assert not any('ko-evi-' in r.get('artifact_id','') for r in plan['note']['source_refs'] if isinstance(r,dict))


@pytest.mark.parametrize('fault,expected', [('http401','search_source_owner_http_401'),
    ('http403','search_source_owner_http_403'),('http404','search_source_owner_http_404'),
    ('http503','search_source_owner_http_503'),('deleted','search_source_not_accessible'),
    ('foreign_tenant','search_source_not_accessible'),('private_persona','search_source_not_accessible'),
    ('private_workspace','search_source_not_accessible'),('item_test_marker','test_source_forbidden'),
    ('bundle_test_marker','test_source_forbidden'),('bundle','search_source_bundle_mismatch'),
    ('unconfigured','search_source_owner_unconfigured')])
def test_archived_search_owner_failure_preserves_independent_sources(action_system, archived_search_owner, fault, expected):
    from services.knowledge.evidence import EvidenceBundle, EvidenceItem, KnowledgeObject
    from services.source_ingestion.connectors import SourceRecord
    controller,gateway,owner,cap,research=action_system
    persona=owner.list_json()[0]
    raw,_=returned_ticket(research,persona['persona_id'])
    old,new=local_review_sources(research,persona,raw)
    source=archived_search_owner
    controller.owners.env.update(source.env)
    item=copy.deepcopy(source.items[-1])
    if fault.startswith('http'): source.faults['http']=int(fault[4:])
    elif fault=='deleted': item['source_id']='ko-deleted-upstream'
    elif fault=='foreign_tenant':
        src=SourceRecord(source_id='src-foreign',connector_id='desk',source_type='news',title='Foreign',
            content_ref='note:foreign',status='normalized',metadata={'tenant_id':'tenant-b','license_scope':'internal','access_scope':['research']})
        evi=EvidenceItem(evidence_item_id='evi-foreign',source_id=src.source_id,item_type='text_chunk',
            content_ref='note:foreign',citation_label='f',body='Foreign body',access_scope=['research'],metadata={'tenant_id':'tenant-b'})
        bun=EvidenceBundle(evidence_bundle_id='bundle-foreign',source_ids=[src.source_id],evidence_item_ids=[evi.evidence_item_id],
            summary='s',citation_refs=['f'],confidence=0.9,license_scope='internal',access_scope=['research'],created_by='desk',metadata={'tenant_id':'tenant-b'})
        ko=KnowledgeObject(knowledge_object_id='ko-foreign',source_id=src.source_id,evidence_item_id=evi.evidence_item_id,
            evidence_bundle_id=bun.evidence_bundle_id,title='Foreign',text='Foreign body',source_type='news',
            license_scope='internal',access_scope=['research'],metadata={'tenant_id':'tenant-b'})
        source.repo.add_source_record(src); source.repo.add_evidence_item(evi); source.repo.add_bundle(bun); source.repo.add_knowledge_object(ko)
        item.update(source_id='ko-foreign',evidence_bundle_id='bundle-foreign')
    elif fault in {'private_persona','private_workspace'}:
        ko=source.repo.get_knowledge_object(item['source_id'],tenant_id='tenant-a')
        scoped=KnowledgeObject(**{**ko.to_dict(),'persona_scope':(persona['persona_id'],) if fault=='private_persona' else (),
            'workspace_scope':('tenant-a',) if fault=='private_workspace' else ()})
        source.repo.add_knowledge_object(scoped)
    elif fault=='item_test_marker':
        evi=source.repo.get_evidence_item('evi-ko-ordinary-research',tenant_id='tenant-a')
        source.repo.add_evidence_item(EvidenceItem(**{**evi.to_dict(),'content_ref':'urn:pantheon:l12-e2e:item-only'}))
    elif fault=='bundle_test_marker':
        bun=source.repo.get_bundle('bundle-ordinary',tenant_id='tenant-a')
        source.repo.add_bundle(EvidenceBundle(**{**bun.to_dict(),'metadata':{**bun.metadata,'connector_id':'conn-l12-e2e-bundle-only'}}))
    elif fault=='bundle': item['evidence_bundle_id']='swapped'
    elif fault=='unconfigured':
        controller.owners.env['PERSONA_SEARCH_SERVICE_TOKEN']=''
        controller.owners.env['PANTHEON_SEARCH_SERVICE_TOKEN']=''
    for m in (old,new): m['case_file']['groups']['evidence']={'items':[item]}
    observed,=controller.owners.observe_meeting_actions(persona,{})['runnable']
    review=observed['reviewer_sources']
    assert review['status']=='partial' and len([r for r in observed['evidence_refs']
        if r.get('meeting_id')==new['meeting_id']])==3
    assert review['unavailable']==[{'source_ref':item['item_id'],'reason':expected}]
    assert len(source.calls)==(0 if fault=='unconfigured' else 1)


@pytest.mark.parametrize('budget', ['count','deadline','bytes'])
def test_archived_search_source_bounds(archived_search_owner, monkeypatch, budget):
    from services.consultation import meeting_outputs as mo
    from io import BytesIO
    import time
    source=archived_search_owner
    item=source.items[-1]
    cache={}
    if budget=='count':
        cache={('search_source','tenant-a',str(i),'bundle'):ValueError('unavailable') for i in range(64)}
    elif budget=='deadline':
        cache={('search_deadline','tenant-a'):time.monotonic()-1}
    else:
        monkeypatch.setattr(mo.urllib.request,'urlopen',lambda *a,**k:BytesIO(b'x'*65537))
    expected='search_source_response_budget_exceeded' if budget=='bytes' else 'search_source_read_budget_exceeded'
    with pytest.raises(ValueError,match=expected):
        mo._archived_search_source(item,'tenant-a',cache,source.env,persona_reader=True)
    assert not source.calls


def test_archived_search_source_cache_binds_persona_and_reader_principal(archived_search_owner):
    """Shared cache must isolate authorization by effective persona, reader mode, and principal."""
    from services.consultation import meeting_outputs as mo
    import time
    source = archived_search_owner
    ordinary = copy.deepcopy(source.items[-1])
    token_allowed = encode_jwt_hs256(
        {
            'sub': 'consultation-svc',
            'service': 'consultation-svc',
            'roles': ['researcher', 'persona_session'],
            'tenant_id': 'tenant-a',
            'allowed_tenants': ['tenant-a'],
            'access_scopes': ['operator', 'research', 'public'],
            'allowed_personas': ['persona-allowed'],
            'exp': int(time.time()) + 600,
        },
        secret=source.secret,
    )
    token_narrow = encode_jwt_hs256(
        {
            'sub': 'persona_cycle_controller',
            'service': 'persona_cycle_controller',
            'roles': ['researcher', 'persona_session'],
            'tenant_id': 'tenant-a',
            'allowed_tenants': ['tenant-a'],
            'access_scopes': ['public'],
            'allowed_personas': ['persona-allowed'],
            'exp': int(time.time()) + 600,
        },
        secret=source.secret,
    )

    def _meeting(mid: str, persona_id: str) -> dict:
        return {
            'meeting_id': mid,
            'tenant_id': 'tenant-a',
            'case_file': {
                'case_file_id': 'cf-' + mid,
                'digest': 'digest-' + mid,
                'subject': {'tenant_id': 'tenant-a', 'persona_id': persona_id},
                'groups': {'evidence': {'items': [copy.deepcopy(ordinary)]}},
            },
        }

    mtg_allowed = _meeting('mtg-allowed', 'persona-allowed')
    mtg_denied = _meeting('mtg-denied', 'persona-denied')
    env_scoped = {
        'PANTHEON_SEARCH_API_URL': source.env['PANTHEON_SEARCH_API_URL'],
        'PANTHEON_SEARCH_SERVICE_TOKEN': token_allowed,
        'PERSONA_SEARCH_SERVICE_TOKEN': token_allowed,
    }

    # 1. Mixed-subject reuse: allowed persona populates cache, same persona hits cache,
    #    denied persona on the SAME cache and citation must still be rejected (403).
    cache = {}
    resolved = mo.public_meeting_source(
        mtg_allowed, ordinary['item_id'], 'tenant-a',
        source_cache=cache, env=env_scoped, persona_reader=False,
    )
    assert resolved['artifact_id'] == ordinary['item_id']
    assert len(source.calls) == 1
    # Identical persona/reader/principal hits cache without another HTTP call.
    resolved_again = mo.public_meeting_source(
        mtg_allowed, ordinary['item_id'], 'tenant-a',
        source_cache=cache, env=env_scoped, persona_reader=False,
    )
    assert resolved_again == resolved
    assert len(source.calls) == 1
    # Denied persona with the same citation and shared cache must NOT inherit approval.
    with pytest.raises(ValueError, match='^search_source_owner_http_403$'):
        mo.public_meeting_source(
            mtg_denied, ordinary['item_id'], 'tenant-a',
            source_cache=cache, env=env_scoped, persona_reader=False,
        )
    assert len(source.calls) == 2

    # 2. Mixed-reader reuse: chair (persona_reader=False) allowed vs persona reader
    #    (persona_reader=True) narrower token sharing the same cache.
    env_mixed = {
        'PANTHEON_SEARCH_API_URL': source.env['PANTHEON_SEARCH_API_URL'],
        'PANTHEON_SEARCH_SERVICE_TOKEN': token_allowed,
        'PERSONA_SEARCH_SERVICE_TOKEN': token_narrow,
    }
    cache_mixed = {}
    resolved_chair = mo.public_meeting_source(
        mtg_allowed, ordinary['item_id'], 'tenant-a',
        source_cache=cache_mixed, env=env_mixed, persona_reader=False,
    )
    assert resolved_chair['artifact_id'] == ordinary['item_id']
    with pytest.raises(ValueError, match='^search_source_owner_http_403$'):
        mo.public_meeting_source(
            mtg_allowed, ordinary['item_id'], 'tenant-a',
            source_cache=cache_mixed, env=env_mixed, persona_reader=True,
        )

    # 3. Changed principal credentials (same reader flag & persona) cannot reuse cached approval.
    env_unconfigured = {
        'PANTHEON_SEARCH_API_URL': source.env['PANTHEON_SEARCH_API_URL'],
        'PANTHEON_SEARCH_SERVICE_TOKEN': '',
    }
    with pytest.raises(ValueError, match='^search_source_owner_unconfigured$'):
        mo.public_meeting_source(
            mtg_allowed, ordinary['item_id'], 'tenant-a',
            source_cache=cache_mixed, env=env_unconfigured, persona_reader=False,
        )

    # Raw bearer tokens must never be stored in cache keys.
    for key in (*cache.keys(), *cache_mixed.keys()):
        assert token_allowed not in str(key)
        assert token_narrow not in str(key)

    # 4. Shared 64-entry count cap still applies across mixed personas/readers.
    capped_cache = {('search_source', 'tenant-a', str(i), 'bundle', 'p', False, 'fp'): {'eligible': True} for i in range(63)}
    calls_before = len(source.calls)
    mo.public_meeting_source(
        mtg_allowed, ordinary['item_id'], 'tenant-a',
        source_cache=capped_cache, env=env_scoped, persona_reader=False,
    )
    assert len(source.calls) == calls_before + 1
    with pytest.raises(ValueError, match='^search_source_read_budget_exceeded$'):
        mo.public_meeting_source(
            mtg_denied, ordinary['item_id'], 'tenant-a',
            source_cache=capped_cache, env=env_scoped, persona_reader=False,
        )
    assert len(source.calls) == calls_before + 1


def local_review_sources(research, persona, row):
    """Same public snapshots with isolated test tenant/ticket bindings for execution tests."""
    fixture = hosted_return_sources()
    old, new = copy.deepcopy(fixture['meetings'])
    for m in (old, new):
        m.update(tenant_id=persona['tenant_id'])
        m['meeting_series']['subject_ref'] = 'pool:' + persona['persona_id']
        m['case_file']['subject'].update(tenant_id=persona['tenant_id'], persona_id=persona['persona_id'])
    row['meeting_action'].update(meeting_id=old['meeting_id'], meeting_type='MT-1',
        subject_ref='pool:' + persona['persona_id'], source_refs=fixture['ticket']['meeting_action']['source_refs'])
    row['review_decision'].update(review_source=new['meeting_id'])
    row['reviewer_id'] = 'consultation-svc'
    snapshot = {**copy.deepcopy(row), **{'state':'submitted', 'revision':row['review_decision']['submission_revision'],
        'meeting_id':old['meeting_id'], 'evidence_available':True, 'assignee':persona['persona_id'],
        'assignee_kind':'persona', 'acceptance_criterion':row['meeting_action']['acceptance_criterion']}}
    new['prior_actions'] = [snapshot]
    new['synthesis']['action_reviews'] = [{'action_id':row['ticket_id'], 'decision':'return',
        'submitted_revision':snapshot['revision'], 'evidence_refs':copy.deepcopy(row['evidence_refs']),
        'reason':row['review_decision']['reason'], 'acceptance_criterion':snapshot['acceptance_criterion']}]
    research['meetings'].update({m['meeting_id']:m for m in (old, new)})
    return old, new


def test_real_qinghe_v8_v14_and_equal_id_snapshots_are_actionable(monkeypatch):
    from types import SimpleNamespace
    from services.persona.persona_cycle_controller import CycleOwners
    from services.consultation.client import ConsultationServiceClient
    fixture = hosted_return_sources()
    raw = fixture['ticket']
    persona = {'persona_id':raw['owner'], 'tenant_id':raw['tenant_id'], 'lifecycle_state':'paper_running'}
    ports = CycleOwners(None, None, env={'PANTHEON_CONSULTATION_API_URL':'http://local-only',
                                       'CONSULTATION_SERVICE_TOKEN':'test-only'})
    meetings = {m['meeting_id']:m for m in fixture['meetings']}
    reads = []
    def get_meeting(self, mid, **kw):
        assert kw['max_response_bytes'] == 1048576
        reads.append(mid)
        return copy.deepcopy(meetings[mid])
    monkeypatch.setattr(ConsultationServiceClient, 'get_meeting', get_meeting)
    def http(p, path):
        if path.startswith('/api/research/tickets?'):
            return {'data':[raw] if 'owner=' in path else [], 'page_info':{}}
        return next(n for n in fixture['prior_notes'] if path.endswith('/'+n['note_id']))
    monkeypatch.setattr(ports, '_action_http', http)
    current, = ports.observe_meeting_actions(persona, {})['runnable']
    assert current['reviewer_sources']['status'] == 'ok'
    assert current['prior_submission']['evidence_refs'][0]['checksum'] == raw['evidence_refs'][0]['checksum']
    refs = current['evidence_refs']
    old_pool = next(r for r in refs if r['artifact_id'].endswith('@8'))
    new_pool = next(r for r in refs if r['artifact_id'].endswith('@14'))
    books = [r for r in refs if 'member_virtual_book' in r['artifact_id']]
    assert len(books) == 2 and books[0]['artifact_id'] == books[1]['artifact_id']
    assert books[0]['checksum'] != books[1]['checksum']
    packet = {'packet_id':'local-proof-only', 'persona_cycle':{'tool_use':{'run_ref':'run-local','run_id':'local'}}}
    def plan(selected):
        return ports.meeting_action_plan(persona, current, SimpleNamespace(parameters={
            'action':'submit','title':'Corrected note','analysis':'Compare exact snapshots.',
            'evidence_refs':selected}), packet)
    stored = plan([old_pool,new_pool,*books])['note']['source_refs']
    for given, saved in zip([old_pool,new_pool,*books], stored):
        assert all(saved[k] == given[k] for k in ('artifact_id','checksum','meeting_id','case_file_id'))
    assert len(reads) == 2 and len(set(reads)) == 2
    assert plan([{'kind':'meeting_case_item','artifact_id':old_pool['artifact_id']}])
    with pytest.raises(ValueError, match='ambiguous_analysis_reference'):
        plan([{'kind':'meeting_case_item','artifact_id':books[0]['artifact_id']}])
    for bad in ({**new_pool, 'checksum':old_pool['checksum']},
                {**books[0], 'meeting_id':books[1]['meeting_id']},
                {**new_pool, 'case_file_id':'different-case'},
                current['prior_submission']['evidence_refs'][0]):
        with pytest.raises(ValueError, match='unapproved_analysis_reference'):
            plan([bad])


@pytest.mark.parametrize('fault,expected', [
    ('tenant','review_source_scope_mismatch'), ('series','review_source_scope_mismatch'),
    ('identity','meeting_source_scope_mismatch'), ('open','review_source_scope_mismatch'),
    ('owner','review_source_return_unbound'), ('ticket','review_source_return_unbound'),
    ('revision','review_source_return_unbound'), ('evidence','review_source_return_unbound'),
    ('accept','review_source_return_unbound'), ('text','review_source_return_unbound'),
    ('private','private_source_forbidden'), ('test','test_source_forbidden'),
    ('missing','meeting_source_content_missing'), ('unavailable','meeting_source_not_resolved'),
])
def test_reviewer_sources_are_scoped_and_do_not_hide_independent_issuing_evidence(action_system, fault, expected):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    row, _ = returned_ticket(research, persona['persona_id'])
    old, new = local_review_sources(research, persona, row)
    if fault == 'tenant': new['tenant_id']='foreign'
    elif fault == 'series': new['meeting_series']['subject_ref']='pool:other'
    elif fault == 'identity': new['meeting_id']='other-meeting'
    elif fault == 'open': new['status']='convened'
    elif fault in {'owner','ticket','revision'}:
        new['prior_actions'][0][{'owner':'owner','ticket':'action_id','revision':'revision'}[fault]]='wrong'
    elif fault == 'evidence': new['prior_actions'][0]['evidence_refs']=[]
    elif fault == 'accept': new['synthesis']['action_reviews'][0]['decision']='accept'
    elif fault == 'text': new['synthesis']['action_reviews']=[]
    else:
        item = new['case_file']['groups']['facts']['items'][0]
        if fault == 'private': item['visibility']='private'
        elif fault == 'test': item['is_test']=True
        elif fault == 'missing': item['excerpt']=''
        else: item['status']='unavailable'
    current, = controller.owners.observe_meeting_actions(persona, {})['runnable']
    sources = current['reviewer_sources']
    reasons = [sources.get('reason')] + [i['reason'] for i in sources['unavailable']]
    # A cross-tenant response fails at the ordinary scoped reader before the join.
    if fault == 'tenant': expected='meeting_source_scope_mismatch'
    assert expected in reasons
    assert any(r['meeting_id']==old['meeting_id'] for r in current['evidence_refs'])
    assert all(r['artifact_id'] != 'prior-note' for r in current['evidence_refs'])
    if fault in {'private','test','missing','unavailable'}:
        assert sources['status']=='partial' and any(r['artifact_id'].endswith('@14') for r in current['evidence_refs'])


def test_return_source_full_page_preserves_existing_byte_and_owner_read_budgets(action_system, tmp_path):
    from services.persona.persona_cycle_controller import MEETING_ACTION_CASE_BYTES, MEETING_ACTION_ENVELOPE_BYTES
    controller,gateway,owner,cap,research=action_system
    persona=owner.list_json()[0]
    template,prior=returned_ticket(research,persona['persona_id'],reason='修'*2000)
    research['tickets']={}
    for n in range(1,5):
        row=copy.deepcopy(template)
        tid=ticket(n)['ticket_id']
        row.update(ticket_id=tid,action_id=tid,evidence_refs=[])
        for i in range(8):
            saved=copy.deepcopy(prior)
            saved.update(note_id=f'prior-{n}-{i}',body='前'*266)
            saved['_meeting_binding']['ticket_id']=tid
            research['notes'][saved['note_id']]=saved
            row['evidence_refs'].append({'kind':'research_note','artifact_id':saved['note_id'],
                'checksum':saved['_meeting_digest'],'tenant_id':'tenant-a'})
        old,new=local_review_sources(research,persona,row)
        # Four distinct pairs attain the read ceiling, not just the cache best case.
        for m in (old,new):
            m['meeting_id']+=f'-{n}'
            m['case_file']['groups']={'facts':{'items':[{'item_id':f'facts:source:{i}',
                'source_owner':'registry','excerpt':'證'*266} for i in range(8)]}}
            research['meetings'][m['meeting_id']]=m
        row['meeting_action'].update(meeting_id=old['meeting_id'],source_refs=[f'facts:source:{i}' for i in range(8)])
        row['review_decision']['review_source']=new['meeting_id']
        new['prior_actions'][0]['meeting_id']=old['meeting_id']
        research['tickets'][tid]=row
    gateway['answer']={'proposals':[{'kind':'no_action','reason':'Review available corrections',
        'evidence_refs':[],'case_file_item_ids':[f"facts:meeting_action_ticket:{template['ticket_id']}"]}]}
    packet=controller.consume_run(persona,'job-1',run(1))
    cycle=packet['persona_cycle']
    if cycle['failure_reason']:
        from services.persona import persona_cycle_controller as cc
        obs=cycle['observe_bundle']
        case=next(iter(cycle['case_files'].values()))
        projected=cc._project_case_file_for_prompt(case,obs)
        base=cc._bound_action_source_excerpts(cc._bound_prior_submission_excerpts(obs,0),0)
        detail={'min_prompt':len(cc._render_case_file_prompt(persona,base,projected).encode()),
                'compact_prompt':len(cc._render_case_file_prompt(persona,cc._compact_action_snapshot_fields(base),projected).encode()),
                'min_observe':len(json.dumps(base,ensure_ascii=False).encode()),
                'projected_case':len(json.dumps(projected,ensure_ascii=False).encode())}
        assert not cycle['failure_reason'],(cycle['failure_reason'],detail)
    assert cycle['failure_reason'] is None,cycle['failure_reason']
    actions=cycle['observe_bundle']['meeting_actions']
    assert len(actions['runnable'])==4 and all(len(r['evidence_refs'])==16 for r in actions['runnable'])
    assert all(r['reviewer_sources']['status']=='ok' for r in actions['runnable'])
    assert len([p for method,p in research['calls'] if '/api/consult/meetings/' in p])==8
    size=lambda value:len(json.dumps(value,ensure_ascii=False).encode())
    case=next(iter(cycle['case_files'].values()))
    measurement={'fixture':'4 returned tickets x (8 issuing + 8 reviewer + 8 prior) refs; 2000 CJK reason',
        'observe_bytes':size(actions),'case_bytes':size(case),'prompt_bytes':len(gateway['prompts'][persona['persona_id']].encode()),
        'consultation_reads':8}
    assert measurement['observe_bytes']<=MEETING_ACTION_ENVELOPE_BYTES
    facts=[i for i in case['groups']['facts']['items'] if i.get('kind')=='meeting_action_ticket']
    assert size(facts)<=MEETING_ACTION_CASE_BYTES
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    assert measurement['prompt_bytes']<=TURN_INPUT_BYTES_BUDGET
    import os
    if os.environ.get('RETURN_SOURCE_BUDGET_REPORT'):
        from pathlib import Path
        Path(os.environ['RETURN_SOURCE_BUDGET_REPORT']).write_text(json.dumps(measurement,indent=2)+'\n')


def test_unavailable_issuing_item_keeps_independent_sources_and_requires_citing_replacement(action_system):
    from types import SimpleNamespace
    controller,gateway,owner,cap,research=action_system
    persona=owner.list_json()[0]
    row,_=returned_ticket(research,persona['persona_id'])
    old,new=local_review_sources(research,persona,row)
    row['meeting_action']['source_refs'].insert(0,'facts:missing-original')
    current,=controller.owners.observe_meeting_actions(persona,{})['runnable']
    assert not current.get('source_unavailable')
    assert current['original_source_unavailable']=='meeting_source_not_resolved'
    issuing=next(r for r in current['evidence_refs'] if r['meeting_id']==old['meeting_id'])
    reviewer=next(r for r in current['evidence_refs'] if r['meeting_id']==new['meeting_id'])
    packet={'packet_id':'local-only','persona_cycle':{'tool_use':{'run_id':'local','run_ref':'local'}}}
    def plan(refs):
        return controller.owners.meeting_action_plan(persona,current,SimpleNamespace(parameters={
            'action':'submit','title':'Corrected','analysis':'Use verified independent evidence.',
            'evidence_refs':refs}),packet)
    assert plan([reviewer])
    with pytest.raises(ValueError,match='approved_source_unavailable:meeting_source_not_resolved'):
        plan([issuing])


def test_return_source_full_page_distinct_reasons_selection_and_immutable_refusal(action_system):
    from types import SimpleNamespace
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    from services.consultation.meeting_outputs import source_identity
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    orig_mandate = persona["mandate"]
    distinct_reasons = [
        f"甲{'一二三四'[n - 1]}修正理由：" + ("甲乙丙丁"[n - 1] * 1993)
        for n in range(1, 5)
    ]
    assert len(set(distinct_reasons)) == 4
    assert all(len(r) == 2000 and len(r.encode("utf-8")) == 6000 for r in distinct_reasons)

    template, prior = returned_ticket(research, pid, reason=distinct_reasons[0])
    research["tickets"] = {}
    distinct_prior_digests = set()
    for n, reason in enumerate(distinct_reasons, 1):
        row = copy.deepcopy(template)
        tid = ticket(n)["ticket_id"]
        row.update(ticket_id=tid, action_id=tid, evidence_refs=[])
        row["review_decision"]["reason"] = reason
        for i in range(8):
            clean = {
                "meeting_ticket_id": tid,
                "idempotency_key": f"prior-{n}-{i}",
                "title": f"Prior work {n}-{i}",
                "body": f"前{n}-{i}：" + ("前" * 260),
                "source_refs": [],
            }
            note_digest = digest(clean)
            distinct_prior_digests.add(note_digest)
            saved = {
                **clean,
                "note_id": f"prior-{n}-{i}",
                "_meeting_digest": note_digest,
                "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": tid, "actor_id": pid},
            }
            research["notes"][saved["note_id"]] = saved
            row["evidence_refs"].append({
                "kind": "research_note",
                "artifact_id": saved["note_id"],
                "checksum": note_digest,
                "tenant_id": "tenant-a",
            })
        old, new = local_review_sources(research, persona, row)
        for m in (old, new):
            m["meeting_id"] += f"-{n}"
            m["case_file"]["groups"] = {"facts": {"items": [
                {"item_id": f"facts:source:{i}", "source_owner": "registry",
                 "excerpt": f"證{n}-{i}：" + ("證" * 260)}
                for i in range(8)
            ]}}
            research["meetings"][m["meeting_id"]] = m
        row["meeting_action"].update(meeting_id=old["meeting_id"], source_refs=[f"facts:source:{i}" for i in range(8)])
        row["review_decision"]["review_source"] = new["meeting_id"]
        new["prior_actions"][0]["meeting_id"] = old["meeting_id"]
        research["tickets"][tid] = row
    assert len(distinct_prior_digests) == 32
    owner_tickets_before = copy.deepcopy(research["tickets"])

    first_tid = ticket(1)["ticket_id"]
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Review all four distinct returned tickets",
        "evidence_refs": [], "case_file_item_ids": [f"facts:meeting_action_ticket:{first_tid}"]}]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None, cycle["failure_reason"]
    assert len([p for _, p in research["calls"] if "/api/consult/meetings/" in p]) == 8

    prompt = gateway["prompts"][pid]
    assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    assert orig_mandate in prompt
    prompt_observe = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_runnable = prompt_observe["meeting_actions"]["runnable"]
    persisted_runnable = cycle["observe_bundle"]["meeting_actions"]["runnable"]
    assert len(prompt_runnable) == 4 and len(persisted_runnable) == 4
    assert [r["review_decision"]["reason"] for r in prompt_runnable] == distinct_reasons
    assert research["tickets"] == owner_tickets_before

    # Persisted observe bundle and allowlist stay uncompacted and intact; compacted prompt expands losslessly.
    for orig_row, sent_row in zip(persisted_runnable, prompt_runnable):
        assert "source_snapshots" not in orig_row
        assert len(orig_row["evidence_refs"]) == 16
        assert all(len(r["excerpt"].encode("utf-8")) > 200 for r in orig_row["evidence_refs"])
        snaps = sent_row["source_snapshots"]
        assert len(snaps) == 2
        expanded = [
            {**snaps[r["snapshot"]], "artifact_id": r["artifact_id"]}
            if "snapshot" in r else source_identity(r)
            for r in sent_row["evidence_refs"]
        ]
        assert expanded == [source_identity(r) for r in orig_row["evidence_refs"]]
        assert len(sent_row["prior_submission"]["evidence_refs"]) == 8
        assert [r["checksum"] for r in sent_row["prior_submission"]["evidence_refs"]] == [
            r["checksum"] for r in orig_row["prior_submission"]["evidence_refs"]
        ]

    # Exact scoped reference selection using expanded prompt snapshot refs against unchanged stored allowlist.
    target_orig = persisted_runnable[0]
    target_sent = prompt_runnable[0]
    snaps = target_sent["source_snapshots"]
    same_id_refs = [
        {**snaps[r["snapshot"]], "artifact_id": r["artifact_id"]}
        for r in target_sent["evidence_refs"]
        if r["artifact_id"] == "facts:source:0"
    ]
    assert len(same_id_refs) == 2
    assert same_id_refs[0]["meeting_id"] != same_id_refs[1]["meeting_id"]
    assert same_id_refs[0]["checksum"] != same_id_refs[1]["checksum"]
    reviewer_ref = next(r for r in same_id_refs if r["meeting_id"] == target_orig["reviewer_sources"]["meeting_id"])
    plan_packet = {"packet_id": packet["packet_id"], "persona_cycle": {"tool_use": cycle["tool_use"]}}

    plan = controller.owners.meeting_action_plan(
        persona, target_orig,
        SimpleNamespace(parameters={
            "action": "submit", "title": "Corrected using reviewer snapshot",
            "analysis": "Selected the verified reviewer snapshot directly from source_snapshots.",
            "evidence_refs": [reviewer_ref],
        }),
        plan_packet,
    )
    assert plan["note"]["source_refs"][0] == reviewer_ref
    assert plan["note"]["source_refs"][-1] == f"persona:{pid};packet:{packet['packet_id']};run:{cycle['tool_use']['run_id']}"

    with pytest.raises(ValueError, match="^ambiguous_analysis_reference$"):
        controller.owners.meeting_action_plan(
            persona, target_orig,
            SimpleNamespace(parameters={
                "action": "submit", "title": "Ambiguous",
                "analysis": "Bare artifact_id without snapshot checksum.",
                "evidence_refs": [{"kind": "meeting_case_item", "artifact_id": "facts:source:0"}],
            }),
            plan_packet,
        )
    with pytest.raises(ValueError, match="^unapproved_analysis_reference$"):
        controller.owners.meeting_action_plan(
            persona, target_orig,
            SimpleNamespace(parameters={
                "action": "submit", "title": "Prior work",
                "analysis": "Must never select prior_submission as support.",
                "evidence_refs": [target_orig["prior_submission"]["evidence_refs"][0]],
            }),
            plan_packet,
        )

    # Safe fail-closed refusal when immutable inputs actually cannot fit under 65536 bytes.
    turns_before = gateway["turns"]
    oversize_persona = {**persona, "mandate": "原" * 3000}
    refused = controller.consume_run(oversize_persona, "job-1", run(2))
    assert refused["persona_cycle"]["failure_reason"] == "turn_input_budget_exceeded"
    assert refused["persona_cycle"]["turn_input_bytes"] > TURN_INPUT_BYTES_BUDGET
    assert gateway["turns"] == turns_before
    assert oversize_persona["mandate"] == "原" * 3000
    assert research["tickets"] == owner_tickets_before


def test_live_telemetry_returned_and_verified_shapes_end_to_end_cycle_and_oversize_refusal(action_system, monkeypatch):
    from types import SimpleNamespace
    from integrations.openclaw.persona_ooda_runtime import TURN_INPUT_BYTES_BUDGET
    from services.consultation.meeting_outputs import source_identity
    from services.persona import persona_cycle_controller as cc
    from services.persona.test_persona_cycle_controller import _safe_live_telemetry_bundle

    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    row, prior = returned_ticket(research, pid, reason="修正理由：請核對實際高水位與基線快照。" + ("修" * 180))
    old, new = local_review_sources(research, persona, row)
    for m in (old, new):
        m["case_file"]["groups"] = {"facts": {"items": [
            {"item_id": f"facts:source:{i}", "source_owner": "registry", "excerpt": f"來源{i}：" + ("證" * 130)}
            for i in range(4)
        ]}}
        research["meetings"][m["meeting_id"]] = m
    row["meeting_action"]["source_refs"] = [f"facts:source:{i}" for i in range(4)]
    research["tickets"] = {row["ticket_id"]: row}

    # Add a submitted verified_result ticket alongside the returned runnable ticket (live Qinghe-like shape).
    vr_tid = ticket(2)["ticket_id"]
    vr_note = copy.deepcopy(prior)
    vr_note.update(note_id="prior-vr-note-2", body="已交診斷備忘錄：" + ("診" * 250))
    vr_note["_meeting_binding"] = {"tenant_id": "tenant-a", "ticket_id": vr_tid, "actor_id": pid}
    research["notes"][vr_note["note_id"]] = vr_note
    vr_row = copy.deepcopy(row)
    vr_row.update(
        ticket_id=vr_tid,
        action_id=vr_tid,
        action_state="submitted",
        revision=1,
        review_decision=None,
        evidence_refs=[{
            "kind": "research_note",
            "artifact_id": vr_note["note_id"],
            "checksum": vr_note["_meeting_digest"],
            "tenant_id": "tenant-a",
        }],
    )
    vr_row["meeting_action"]["acceptance_criterion"] = "Verify baseline key and pool health. " + ("v" * 520)
    vr_row["meeting_action"]["deliverable"] = "Read-only research note " + ("d" * 340)
    research["tickets"][vr_tid] = vr_row

    # Add two more submitted verified_results so raw prompt comfortably exceeds 65,536 bytes even on small test harness.
    for extra_n in (3, 4):
        extra_tid = ticket(extra_n)["ticket_id"]
        extra_note = copy.deepcopy(vr_note)
        extra_note.update(note_id=f"prior-vr-note-{extra_n}")
        extra_note["_meeting_binding"] = {"tenant_id": "tenant-a", "ticket_id": extra_tid, "actor_id": pid}
        research["notes"][extra_note["note_id"]] = extra_note
        extra_row = copy.deepcopy(vr_row)
        extra_row.update(
            ticket_id=extra_tid,
            action_id=extra_tid,
            evidence_refs=[{
                "kind": "research_note",
                "artifact_id": extra_note["note_id"],
                "checksum": extra_note["_meeting_digest"],
                "tenant_id": "tenant-a",
            }],
        )
        research["tickets"][extra_tid] = extra_row

    live_obs, _ = _safe_live_telemetry_bundle(pid, "artifact-live-paper-01", obs_count=12)
    orig_observe = controller.owners.observe
    def live_shaped_observe(p, *, since=None):
        bundle = orig_observe(p, since=since)
        bundle["telemetry"] = copy.deepcopy(live_obs["telemetry"])
        bundle["books"] = copy.deepcopy(live_obs["books"])
        bundle["observations"] = copy.deepcopy(live_obs["observations"])
        bundle["pool_exposures"] = copy.deepcopy(live_obs["pool_exposures"])
        bundle["pool"] = copy.deepcopy(live_obs["pool"])
        return bundle
    monkeypatch.setattr(controller.owners, "observe", live_shaped_observe)

    owner_tickets_before = copy.deepcopy(research["tickets"])
    gateway["answer"] = {"proposals": [{
        "kind": "no_action",
        "reason": "Inspect returned and submitted actions under live telemetry shape",
        "evidence_refs": [],
        "case_file_item_ids": [
            f"facts:meeting_action_ticket:{row['ticket_id']}",
            f"facts:meeting_action_result:{vr_tid}",
        ],
    }]}
    packet = controller.consume_run(persona, "job-1", run(1))
    cycle = packet["persona_cycle"]
    assert cycle["failure_reason"] is None, cycle["failure_reason"]
    prompt = gateway["prompts"][pid]
    assert len(prompt.encode("utf-8")) <= TURN_INPUT_BYTES_BUDGET
    assert research["tickets"] == owner_tickets_before

    # Raw unprojected prompt on this exact bundle exceeds 65,536 bytes; stored packet stays unprojected.
    persisted_obs = cycle["observe_bundle"]
    persisted_case = next(iter(cycle["case_files"].values()))
    assert len(cc._render_case_file_prompt(persona, persisted_obs, persisted_case).encode("utf-8")) > TURN_INPUT_BYTES_BUDGET
    assert "observe_ref" not in persisted_obs["telemetry"][0]["member_virtual_books"][0]

    prompt_obs = json.loads(prompt.split("Observe:\n", 1)[1].split("\nCaseFile", 1)[0])
    prompt_case = json.loads(prompt.rsplit("\n", 1)[1])
    assert prompt_obs["telemetry"][0]["member_virtual_books"][0]["observe_ref"] == "Observe.books[artifact-live-paper-01]"
    assert prompt_obs["telemetry"][0]["member_virtual_books"][0]["basis"] == "gross_virtual_mark"
    assert prompt_obs["books"]["artifact-live-paper-01"]["basis"] == "net_of_costs_after_tw_fee_and_tax"
    assert cc.case_file_item_ids(prompt_case) == cc.case_file_item_ids(persisted_case)
    vr_item = next(i for i in prompt_case["groups"]["facts"]["items"] if i["item_id"] == f"facts:meeting_action_result:{vr_tid}")
    assert vr_item["subject_fields"] == {
        "observe_ref": f"Observe.meeting_actions.verified_results[ticket_id={vr_tid}]",
        "awaiting_chair_review": True,
    }

    # Exact scoped snapshot selection against unchanged stored allowlist still works.
    target_orig = persisted_obs["meeting_actions"]["runnable"][0]
    target_sent = prompt_obs["meeting_actions"]["runnable"][0]
    snaps = target_sent.get("source_snapshots") or {}
    expanded = [
        {**snaps[r["snapshot"]], "artifact_id": r["artifact_id"]} if "snapshot" in r else source_identity(r)
        for r in target_sent["evidence_refs"]
    ]
    assert expanded == [source_identity(r) for r in target_orig["evidence_refs"]]
    reviewer_ref = next(r for r in expanded if r.get("meeting_id") == target_orig["reviewer_sources"]["meeting_id"])
    plan = controller.owners.meeting_action_plan(
        persona, target_orig,
        SimpleNamespace(parameters={
            "action": "submit", "title": "Corrected live-shape submission",
            "analysis": "Grounded in verified reviewer snapshot.",
            "evidence_refs": [reviewer_ref],
        }),
        {"packet_id": packet["packet_id"], "persona_cycle": {"tool_use": cycle["tool_use"]}},
    )
    assert plan["note"]["source_refs"][0] == reviewer_ref

    # Hard overage refusal when immutable mandate exceeds remaining headroom.
    turns_before = gateway["turns"]
    refused = controller.consume_run({**persona, "mandate": "原" * 6000}, "job-1", run(2))
    assert refused["persona_cycle"]["failure_reason"] == "turn_input_budget_exceeded"
    assert refused["persona_cycle"]["turn_input_bytes"] > TURN_INPUT_BYTES_BUDGET
    assert gateway["turns"] == turns_before


def test_long_research_note_preserves_2161_bytes_and_marks_truncation_with_continuation(action_system):
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    # 1) 2,161-byte diagnostic note (like Chengchuan 11/24 note) fits in full without silent 800-byte cut.
    tail_marker = "TAIL: 5 observations vs 20 trading days; matching evaluation not found."
    body_2161 = ("A" * (2161 - len(tail_marker.encode("utf-8")))) + tail_marker
    assert len(body_2161.encode("utf-8")) == 2161
    t_mid = ticket(51, owner=pid, assignee_kind="persona", subject_ref=f"persona:{pid}",
                   meeting_type="MT-2", action_state="submitted")
    t_mid["revision"] = 1
    t_mid["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-2161", "checksum": "chk-2161"}]
    research["tickets"][t_mid["ticket_id"]] = t_mid
    research["notes"]["note-2161"] = {
        "note_id": "note-2161", "title": "Diagnostic", "body": body_2161,
        "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_mid["ticket_id"], "actor_id": "persona-pool-cycle"},
        "_meeting_digest": "chk-2161",
    }
    ev_2161 = controller.owners._action_evidence(persona, t_mid["evidence_refs"][0], t_mid["ticket_id"],
                                                 allow_chair_string=False)
    assert ev_2161["excerpt"] == body_2161
    assert tail_marker in ev_2161["excerpt"]
    assert "excerpt_truncated" not in ev_2161

    # 2) > 4,096-byte note marks excerpt_truncated + byte offsets + continuation_hint and supports segment readback.
    end_marker = "END_MARKER_VERIFIED_CONTINUATION"
    body_long = ("診" * 1600) + end_marker  # 4800 + 32 = 4832 UTF-8 bytes
    t_long = ticket(52, owner=pid, assignee_kind="persona", subject_ref=f"persona:{pid}",
                    meeting_type="MT-2", action_state="submitted")
    t_long["revision"] = 2
    t_long["evidence_refs"] = [{"kind": "research_note", "artifact_id": "note-long", "checksum": "chk-long"}]
    research["tickets"][t_long["ticket_id"]] = t_long
    research["notes"]["note-long"] = {
        "note_id": "note-long", "title": "Long diagnostic", "body": body_long,
        "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t_long["ticket_id"], "actor_id": "persona-pool-cycle"},
        "_meeting_digest": "chk-long",
    }
    first_slice = controller.owners._action_evidence(persona, t_long["evidence_refs"][0], t_long["ticket_id"],
                                                     allow_chair_string=False)
    assert first_slice["excerpt_truncated"] is True
    assert first_slice["excerpt_original_bytes"] == len(body_long.encode("utf-8"))
    assert first_slice["excerpt_offset_bytes"] == 0
    assert first_slice["excerpt_kept_bytes"] == len(first_slice["excerpt"].encode("utf-8"))
    hint = first_slice["continuation_hint"]
    assert hint["ticket_id"] == t_long["ticket_id"] and hint["checksum"] == "chk-long"
    assert hint["next_offset_bytes"] == first_slice["excerpt_kept_bytes"]
    assert hint["remaining_bytes"] == len(body_long.encode("utf-8")) - hint["next_offset_bytes"]

    # The prompt projection's source anchor resolves to the same shipped owner
    # read, including the original revision/checksum, never a synthetic endpoint.
    from services.persona.persona_cycle_controller import _action_case_file, _project_case_file_for_prompt
    action_row = {"ticket_id": t_long["ticket_id"], "revision": 2, "state": "returned",
                  "deliverable": "Read the attached diagnostic note",
                  "reviewer_sources": {"meeting_id": "review-meeting"}, "evidence_refs": [first_slice]}
    original_observe = {"meeting_actions": {"runnable": [action_row]}}
    original_case = _action_case_file({"groups": {"facts": {"items": []}}, "budgets": {}}, original_observe)
    projected_case = _project_case_file_for_prompt(original_case, original_observe)
    projected_item = projected_case["groups"]["facts"]["items"][0]
    assert projected_item["subject_fields"]["ticket_id"] == t_long["ticket_id"]
    assert projected_item["subject_fields"]["revision"] == 2
    assert projected_item["evidence_refs"] == [
        {k: first_slice[k] for k in ("kind", "artifact_id", "checksum")}]
    source_row = original_observe["meeting_actions"]["runnable"][0]
    assert source_row == action_row

    # Named continuation segment readback retrieves the exact remainder and verifies revision + checksum.
    tail_slice = controller.owners.read_action_evidence_segment(
        persona, source_row["ticket_id"], source_row["evidence_refs"][0],
        expected_revision=source_row["revision"], offset_bytes=hint["next_offset_bytes"],
    )
    assert end_marker in tail_slice["excerpt"]
    assert first_slice["excerpt"] + tail_slice["excerpt"] == body_long
    assert tail_slice["continuation_hint"]["remaining_bytes"] == 0
    with pytest.raises(ValueError, match="ticket_revision_mismatch"):
        controller.owners.read_action_evidence_segment(
            persona, t_long["ticket_id"], t_long["evidence_refs"][0],
            expected_revision=1, offset_bytes=hint["next_offset_bytes"],
        )

    # Unbound same-tenant research_artifact or unattached research_note MUST be rejected fail-closed.
    research["artifacts"]["art-unbound-same-tenant"] = {
        "artifact_id": "art-unbound-same-tenant",
        "tenant_id": "tenant-a",
        "title": "Unbound Artifact",
        "summary": "Sensitive same-tenant artifact not attached to t_long.",
        "checksum": "chk-unbound",
    }
    with pytest.raises(ValueError, match="evidence_not_attached_to_ticket"):
        controller.owners.read_action_evidence_segment(
            persona,
            t_long["ticket_id"],
            {"kind": "research_artifact", "artifact_id": "art-unbound-same-tenant", "checksum": "chk-unbound"},
            expected_revision=2,
            offset_bytes=0,
        )
    with pytest.raises(ValueError, match="evidence_not_attached_to_ticket"):
        controller.owners.read_action_evidence_segment(
            persona,
            t_long["ticket_id"],
            {"kind": "research_note", "artifact_id": "note-2161", "checksum": "chk-2161"},
            expected_revision=2,
            offset_bytes=0,
        )


def test_observe_meeting_actions_batch_reads_failed_chair_reviews_into_observe_and_case_file(action_system, monkeypatch, tmp_path):
    from services.consultation.client import ConsultationServiceClient
    from services.consultation.store import ConsultationStore
    from services.persona.persona_cycle_controller import _action_case_file, _project_case_file_for_prompt

    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    t_failed = ticket(61, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}",
                      meeting_type="MT-1", action_state="submitted")
    t_failed["revision"] = 1
    t_first = ticket(62, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}",
                     meeting_type="MT-1", action_state="submitted")
    t_first["revision"] = 1
    t_acc = ticket(63, owner=pid, assignee_kind="persona", subject_ref=f"pool:{pid}",
                   meeting_type="MT-1", action_state="accepted")
    t_acc["revision"] = 1
    t_acc["review_decision"] = {"decision": "accept", "reason": "ok", "review_source": "mtg-acc"}
    research["tickets"], research["notes"] = {}, {}
    for t in (t_failed, t_first, t_acc):
        nid = "note-" + t["ticket_id"]
        t["evidence_refs"] = [{"kind": "research_note", "artifact_id": nid, "checksum": "chk-" + nid}]
        research["tickets"][t["ticket_id"]] = t
        research["notes"][nid] = {
            "note_id": nid, "title": nid, "body": "Concrete diagnostic evidence for " + nid,
            "_meeting_binding": {"tenant_id": "tenant-a", "ticket_id": t["ticket_id"], "actor_id": "persona-pool-cycle"},
            "_meeting_digest": "chk-" + nid,
        }

    # Back lookup with a REAL ConsultationStore so the exact production schema
    # (reviewing_meeting_id, reviewing_meeting_href, reviewed_at, and NO meeting_type/subject_ref)
    # is exercised end-to-end.
    real_consult_store = ConsultationStore(tmp_path / "consult_store")
    real_consult_store.put_meeting({
        "meeting_id": "mtg-59471efd53feb455",
        "tenant_id": persona["tenant_id"],
        "status": "closed",
        "closed_at": "2026-12-02T10:15:00Z",
        "created_at": "2026-12-02T10:10:00Z",
        "meeting_series": {"meeting_type": "MT-1", "subject_ref": f"pool:{pid}"},
        "prior_actions": [{
            "action_id": t_failed["ticket_id"],
            "ticket_id": t_failed["ticket_id"],
            "meeting_id": t_failed["meeting_action"]["meeting_id"],
            "tenant_id": persona["tenant_id"],
            "meeting_type": "MT-1",
            "subject_ref": f"pool:{pid}",
            "state": "submitted",
            "revision": 1,
        }],
        "synthesis": {
            "action_reviews": [],
            "rejected_actions": [{
                "action_id": t_failed["ticket_id"],
                "reason": "invalid_review_criterion_or_evidence",
                "detail": "criterion_changed",
            }],
        },
    })

    calls = []

    def real_store_lookup(self, items, **kw):
        calls.append(list(items))
        matches = real_consult_store.lookup_failed_chair_reviews(
            tenant_id=persona["tenant_id"],
            queries=items,
        )
        # Verify real ConsultationStore output omits meeting_type and subject_ref.
        assert matches and "meeting_type" not in matches[0] and "subject_ref" not in matches[0]
        return {
            "status": "ok",
            "checked_count": len(items),
            "items": matches,
        }

    controller.owners.env["PANTHEON_CONSULTATION_API_URL"] = "http://consult.test"
    controller.owners.env["CONSULTATION_SERVICE_TOKEN"] = "consult-tok"
    monkeypatch.setattr(ConsultationServiceClient, "lookup_failed_chair_reviews", real_store_lookup)

    observed = controller.owners.observe_meeting_actions(persona, {})
    assert len(calls) == 1
    assert {q["action_id"] for q in calls[0]} == {t_failed["ticket_id"], t_first["ticket_id"]}
    assert t_acc["ticket_id"] not in {q["action_id"] for q in calls[0]}
    assert observed["chair_review_readback"]["status"] == "ok"
    assert observed["chair_review_readback"]["matched_count"] == 1
    by_id = {r["ticket_id"]: r for r in observed["verified_results"]}
    failed_ref = by_id[t_failed["ticket_id"]]["last_failed_chair_review"]
    assert failed_ref["detail"] == "criterion_changed"
    assert failed_ref["reviewing_meeting_id"] == "mtg-59471efd53feb455"
    assert failed_ref["reviewing_meeting_href"] == f"/management/meetings/mtg-59471efd53feb455?action={t_failed['ticket_id']}"
    assert failed_ref["reviewed_at"] == "2026-12-02T10:15:00Z"
    assert "last_failed_chair_review" not in by_id[t_first["ticket_id"]]
    assert "last_failed_chair_review" not in by_id[t_acc["ticket_id"]]

    # CaseFile includes all real ConsultationStore fields and prompt projection compacts via observe_ref.
    base_case = {"groups": {"facts": {"status": "empty", "items": [], "truncated": False, "unavailable": []}}, "budgets": {}}
    observe_bundle = {"meeting_actions": observed}
    case = _action_case_file(base_case, observe_bundle)
    cf_item = next(i for i in case["groups"]["facts"]["items"] if i["source_id"] == t_failed["ticket_id"])
    cf_failed = cf_item["subject_fields"]["last_failed_chair_review"]
    assert cf_failed["detail"] == "criterion_changed"
    assert cf_failed["reviewing_meeting_id"] == "mtg-59471efd53feb455"
    assert cf_failed["reviewing_meeting_href"] == f"/management/meetings/mtg-59471efd53feb455?action={t_failed['ticket_id']}"
    assert cf_failed["reviewed_at"] == "2026-12-02T10:15:00Z"
    assert "prior_chair_review_failed:criterion_changed@mtg-59471efd53feb455" in cf_item["excerpt"]
    projected = _project_case_file_for_prompt(case, observe_bundle)
    proj_item = next(i for i in projected["groups"]["facts"]["items"] if i["source_id"] == t_failed["ticket_id"])
    assert proj_item["subject_fields"]["observe_ref"] == (
        f"Observe.meeting_actions.verified_results[ticket_id={t_failed['ticket_id']}]"
    )

    # Consultation outage stays fail-soft: Research results and notes remain intact.
    monkeypatch.setattr(ConsultationServiceClient, "lookup_failed_chair_reviews",
                        lambda self, items, **kw: (_ for _ in ()).throw(RuntimeError("consult_down")))
    degraded = controller.owners.observe_meeting_actions(persona, {})
    assert not degraded["unavailable"]
    assert degraded["chair_review_readback"]["status"] == "unavailable"
    assert len(degraded["verified_results"]) == 3


@pytest.mark.parametrize("count,position", [(1, 1), (2, 1), (3, 3), (2, 0)])
def test_prior_link_keeps_independent_issued_snapshots(action_system, assigned_meeting, count, position):
    from types import SimpleNamespace
    from services.consultation.meeting_outputs import source_identity

    controller, gateway, owner, _, research = action_system
    persona = owner.list_json()[0]
    tid, mid, refs = assigned_meeting
    case = research["meetings"][mid]["case_file"]
    case["case_file_id"] = "case-original"
    prior = "meeting_action:rt-action-" + "a" * 32
    case["groups"]["facts"]["items"].append(
        {"item_id": prior, "kind": "meeting_action_result", "excerpt": "Ineligible prior body"})
    raw = research["tickets"][tid]
    origins = raw["meeting_action"]["source_refs"] = refs[:count]
    origins.insert(position, prior)
    current, = controller.owners.observe_meeting_actions(persona, {})["runnable"]
    assert current["source_recovery"] == "cite_or_request" and not current.get("source_unavailable")
    assert [r["artifact_id"] for r in current["evidence_refs"]] == refs[:count]
    assert current["missing_sources"] == [{"source_ref": None, "source_index": position,
        "origin": "meeting_action", "reason": "prior_submission_not_source_support"}]
    exact = source_identity(current["evidence_refs"][0])
    packet = {"packet_id": "test", "persona_cycle": {"tool_use": {"run_id": "r", "run_ref": "r"}}}
    for field in ("meeting_id", "case_file_id", "checksum"):
        partial = {k: v for k, v in exact.items() if k != field}
        for citations in ([], [partial], [exact, partial], [dict(exact, **{field: "other"})]):
            proposal = SimpleNamespace(parameters={"action": "submit", "title": "Baseline",
                "analysis": "Compare the supplied snapshots.", "evidence_refs": citations})
            with pytest.raises(ValueError, match="approved_source_unavailable|unapproved_analysis_reference|analysis_must_link"):
                controller.owners.meeting_action_plan(persona, current, proposal, packet)
    propose(gateway, tid, evidence_refs=[exact, dict(exact, artifact_id=prior)])
    failed = controller.consume_run(persona, "job-1", run(1))
    assert failed["persona_cycle"]["decisions"][0]["status"] == "rejected"
    assert raw["action_state"] == "open" and not research["commands"] and not research["notes"]
    prompt = gateway["prompts"][persona["persona_id"]]
    assert "Ineligible prior body" not in prompt and "cite_or_request" in prompt
    assert all(r["excerpt"] in prompt for r in current["evidence_refs"])
    propose(gateway, tid, evidence_refs=[exact])
    submitted = controller.consume_run(persona, "job-1", run(2))
    plan, = submitted["persona_cycle"]["meeting_action_attempts"]
    assert plan["result"]["status"] == raw["action_state"] == "submitted"
    assert plan["note"]["source_refs"][:-1] == [exact]
    assert plan["missing_sources"] == current["missing_sources"]
    assert plan["original_source_unavailable"] == "prior_submission_not_source_support"


def test_mixed_prior_gap_precedence_and_operator_request(action_system, assigned_meeting):
    from itertools import permutations

    controller, gateway, owner, _, research = action_system
    persona = owner.list_json()[0]
    tid, mid, refs = assigned_meeting
    prior, missing, test = "meeting_action:older", "facts:missing", "facts:test"
    research["meetings"][mid]["case_file"]["groups"]["facts"]["items"].extend([
        {"item_id": prior, "kind": "meeting_action_ticket", "excerpt": "Earlier work"},
        {"item_id": test, "is_test": True, "excerpt": "Excluded data"},
    ])
    action = research["tickets"][tid]["meeting_action"]
    for gaps, reason, recovery in (
        ([prior, missing], "meeting_source_not_resolved", "request_input"),
        ([prior, missing, test], "test_source_forbidden", "hold"),
    ):
        for order in permutations(gaps):
            action["source_refs"] = [refs[0], *order]
            row, = controller.owners.observe_meeting_actions(persona, {})["runnable"]
            assert row["source_unavailable"] == row["original_source_unavailable"] == reason
            assert row["source_recovery"] == recovery and not row["evidence_refs"]
    action["source_refs"] = [prior, refs[0]]
    requirement = "Provide the missing dated baseline for comparison."
    propose(gateway, tid, "request_input", missing_requirement=requirement)
    packet = controller.consume_run(persona, "job-1", run(1))
    plan, = packet["persona_cycle"]["meeting_action_attempts"]
    assert plan["result"]["status"] == "waiting_for_input" and not research["notes"]
    assert plan["command"]["human_actor_id"] == "operator" and plan["command"]["reason"] == requirement
    assert plan["original_source_unavailable"] == "prior_submission_not_source_support"


def test_original_return_with_forbidden_search_requires_exact_reviewer(action_system, archived_search_owner):
    from services.consultation.meeting_outputs import source_identity

    controller, gateway, owner, _, research = action_system
    persona = owner.list_json()[0]
    raw, _ = returned_ticket(research, persona["persona_id"])
    old, new = local_review_sources(research, persona, raw)
    tid = raw["ticket_id"]
    controller.owners.env.update(archived_search_owner.env)
    denied = [dict(item, excerpt="Forbidden test payload") for item in archived_search_owner.items[:3]]
    old["case_file"]["groups"]["evidence"] = {"items": denied}
    raw["meeting_action"]["source_refs"].extend(item["item_id"] for item in denied)
    original = copy.deepcopy(raw)
    current, = controller.owners.observe_meeting_actions(persona, {})["runnable"]
    issued = [source_identity(r) for r in current["evidence_refs"] if r["meeting_id"] == old["meeting_id"]]
    assert len(issued) == 3
    assert [r["reason"] for r in current["missing_sources"]] == ["test_source_forbidden"] * 3
    reviewer = source_identity(next(r for r in current["evidence_refs"] if r["artifact_id"].endswith("@14")))
    assert reviewer["meeting_id"] == new["meeting_id"]
    propose(gateway, tid, "request_input", missing_requirement="Supply a baseline.")
    request = controller.consume_run(persona, "job-1", run(1))
    assert request["persona_cycle"]["decisions"][0]["status"] == "rejected"
    for n, refs in enumerate((
        [], issued, raw["evidence_refs"], [{"kind": "meeting_case_item", "artifact_id": denied[0]["item_id"]}],
        [dict(reviewer, checksum=old["case_file"]["digest"])],
        [dict(reviewer, case_file_id="wrong")], [dict(reviewer, meeting_id=old["meeting_id"])],
        [{"kind": reviewer["kind"], "artifact_id": reviewer["artifact_id"]}],
    ), 2):
        propose(gateway, tid, evidence_refs=refs)
        rejected = controller.consume_run(persona, "job-1", run(n))
        assert rejected["persona_cycle"]["decisions"][0]["status"] == "rejected"
    assert raw == original and not research["commands"] and len(research["notes"]) == 1
    propose(gateway, tid, evidence_refs=[reviewer])
    packet = controller.consume_run(persona, "job-1", run(n + 1))
    decision, = packet["persona_cycle"]["decisions"]
    assert decision["status"] == "submitted", decision
    plan, = packet["persona_cycle"]["meeting_action_attempts"]
    assert plan["command"]["expected_revision"] == 2 and raw["revision"] == 3
    assert plan["original_source_unavailable"] == "test_source_forbidden"
    assert plan["note"]["source_refs"][:-1] == [reviewer]
    assert current["source_recovery"] == "cite_replacement"
    assert "Forbidden test payload" not in json.dumps(packet)
    assert "parameters.evidence_refs" in gateway["prompts"][persona["persona_id"]]
    assert controller.owners.meeting_action_execute(persona, plan)["status"] == "submitted"
    assert len(research["commands"]) == 1 and len(research["notes"]) == 2


def test_original_prior_action_operator_reply_pg(world, action_system, monkeypatch):
    from urllib.error import HTTPError
    from services.research.tests.test_meeting_action_tickets import (
        URL, advance, assignment, command, create, headers,
    )

    controller, gateway, owner, _, research = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    prior = "meeting_action:rt-action-outdated"
    payload = assignment(owner=pid, subject="pool:" + pid)
    payload["meeting_action"]["source_refs"] = [prior]
    original = create(world, payload)
    tid = original["ticket_id"]
    mid = original["meeting_action"]["meeting_id"]
    research["meetings"][mid] = {
        "meeting_id": mid, "tenant_id": persona["tenant_id"],
        "case_file": {"digest": "origin", "groups": {"facts": {"items": [
            {"item_id": prior, "kind": "meeting_action_result", "excerpt": "Ineligible prior body"}
        ]}}},
    }

    def research_http(p, path, *, method="GET", body=None):
        response = world[1].request(method, path, json=body,
                                    headers=headers("persona-pool-cycle", ("service",), p["tenant_id"]))
        if response.status_code >= 400:
            raise HTTPError(path, response.status_code, "owner failure", None, None)
        return response.json()

    monkeypatch.setattr(controller.owners, "_action_http", research_http)
    propose(gateway, tid)
    for n in (1, 2):
        packet = controller.consume_run(persona, "job-1", run(n))
        assert packet["persona_cycle"]["decisions"][0]["reason"] == (
            "approved_source_unavailable:prior_submission_not_source_support")
    missing = "Supply a dated, authorized drawdown sample for the baseline comparison."
    propose(gateway, tid, "request_input", missing_requirement=missing, human_actor_id="invented")
    request = controller.consume_run(persona, "job-1", run(3))
    decision, = request["persona_cycle"]["decisions"]
    assert decision["status"] == "waiting_for_input", decision
    prompt = gateway["prompts"][pid]
    assert "source_recovery" in prompt and "request_input" in prompt and "Ineligible prior body" not in prompt
    plan, = request["persona_cycle"]["meeting_action_attempts"]
    assert controller.owners.meeting_action_execute(persona, plan)["status"] == "waiting_for_input"
    waiting = advance(world[1].get(f"{URL}/{tid}", headers=headers("staff", ("operator",))))
    assert waiting["required_actor"] == "operator" and waiting["input_request"]["reason"] == missing
    assert waiting["revision"] == 1 and not waiting["evidence_refs"]
    assert controller.owners.observe_meeting_actions(persona, {})["runnable"] == []
    reply = {"title": "Baseline", "body": "Dated desk observation of drawdown was 0.08."}
    assert command(world, waiting, "provide_input", actor=pid, evidence_note=reply).status_code == 403
    resumed = advance(command(world, waiting, "provide_input", actor="staff", roles=("operator",),
                              evidence_note=reply))
    assert resumed["required_actor"] == pid and resumed["revision"] == 2
    stale = controller.owners.meeting_action_execute(persona, plan)
    assert stale["status"] == "rejected" and stale["reason"] == "stale_execution_revision"
    refs = resumed["human_input"]["evidence_refs"]
    propose(gateway, tid, evidence_refs=[{"kind": "meeting_case_item", "artifact_id": prior}])
    refused = controller.consume_run(persona, "job-1", run(4))
    assert refused["persona_cycle"]["decisions"][0]["status"] == "rejected"
    propose(gateway, tid, evidence_refs=refs)
    corrected = controller.consume_run(persona, "job-1", run(5))
    plan, = corrected["persona_cycle"]["meeting_action_attempts"]
    assert plan["original_source_unavailable"] == "prior_submission_not_source_support"
    assert plan["result"]["status"] == "submitted" and reply["body"] in gateway["prompts"][pid]
    assert controller.owners.meeting_action_execute(persona, plan)["status"] == "submitted"
    final = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    assert final["meeting_action"] == original["meeting_action"] and final["owner"] == pid
    assert final["required_actor"] == "consultation-svc" and final["revision"] == 3
    assert [e["action"] for e in final["lifecycle_history"][1:]] == ["request_input", "provide_input", "submit"]
    assert plan["note"]["source_refs"][0]["checksum"] == refs[0]["checksum"]


def test_original_gap_cannot_mask_hard_denials_or_invalid_review(action_system, archived_search_owner):
    from types import SimpleNamespace

    controller, _, owner, _, research = action_system
    ports = controller.owners
    persona = owner.list_json()[0]
    raw, _ = returned_ticket(research, persona["persona_id"])
    old, review = local_review_sources(research, persona, raw)
    ports.env.update(archived_search_owner.env)
    forbidden = dict(archived_search_owner.items[0], excerpt="Never expose test content")
    other = dict(archived_search_owner.items[-1], excerpt="Never expose failed owner content")
    old["case_file"]["groups"]["evidence"] = {"items": [forbidden, other]}
    raw["meeting_action"]["source_refs"] = [forbidden["item_id"]]
    packet = {"packet_id": "test", "persona_cycle": {"tool_use": {"run_id": "r", "run_ref": "r"}}}

    def check_hold():
        observed = ports.observe_meeting_actions(persona, {})
        row, = observed["runnable"]
        assert row["source_recovery"] == "hold" and not row["evidence_refs"]
        assert "Never expose" not in json.dumps(observed)
        for action in ("submit", "request_input"):
            proposal = SimpleNamespace(parameters={"action": action, "missing_requirement": "Supply baseline.",
                                                   "analysis": "Correction", "title": "Baseline"})
            with pytest.raises(ValueError, match="approved_source_unavailable"):
                ports.meeting_action_plan(persona, row, proposal, packet)

    snapshot, = review["prior_actions"]
    snapshot["revision"] += 1
    check_hold()
    snapshot["revision"] -= 1
    raw["meeting_action"]["source_refs"].append(other["item_id"])
    for code in (401, 403, 404, 503):
        archived_search_owner.faults["http"] = code
        check_hold()
    archived_search_owner.faults.clear()
    other["visibility"] = "private"
    check_hold()
    other.pop("visibility")
    other["tenant_id"] = "foreign"
    check_hold()
    other.pop("tenant_id")
    other["status"] = "denied"
    check_hold()
    assert not research["commands"]


def test_prior_ticket_gap_rejects_unverified_human_evidence(action_system):
    from types import SimpleNamespace

    controller, _, owner, _, research = action_system
    persona = owner.list_json()[0]
    raw, = research["tickets"].values()
    tid = raw["ticket_id"]
    prior = "meeting_action:older"
    raw["meeting_action"]["source_refs"] = [prior]
    research["meetings"]["meeting-origin"] = {
        "meeting_id": "meeting-origin", "tenant_id": "tenant-a",
        "case_file": {"digest": "original", "groups": {"facts": {"items": [
            {"item_id": prior, "kind": "meeting_action_ticket", "excerpt": "Previous action"}
        ]}}},
    }
    nid = "human-note"
    note = {"id": nid, "note_id": nid, "title": "Evidence", "body": "Unverified replacement body",
            "source_refs": [], "_meeting_binding": {"ticket_id": tid, "tenant_id": "tenant-a", "actor_id": "staff"}}
    ref = {"kind": "research_note", "artifact_id": nid, "tenant_id": "tenant-a", "checksum": digest(note)}
    raw.update(action_state="in_progress", revision=2, input_request={"human_actor_id": "operator"},
               human_input={"provided_by": "staff", "provided_at": "2026-12-25T12:00:00Z", "evidence_refs": [ref]})
    packet = {"packet_id": "test", "persona_cycle": {"tool_use": {"run_id": "r", "run_ref": "r"}}}
    for changes in (
        {"is_test": True}, {"metadata": {"test_only": True}}, {"visibility_scope": "private"},
        {"tenant_id": "other"}, {"note_id": "wrong"}, {"body": "Changed without updating digest"},
        {"_meeting_binding": {**note["_meeting_binding"], "actor_id": "someone-else"}},
        {"_meeting_binding": {**note["_meeting_binding"], "ticket_id": "foreign"}},
        {"source_refs": [prior]},
    ):
        saved = {**note, **changes}
        ref["checksum"] = digest(note if "body" in changes else saved)
        research["notes"][nid] = {**saved, "_meeting_digest": ref["checksum"]}
        observed = controller.owners.observe_meeting_actions(persona, {})
        row, = observed["runnable"]
        assert row["source_recovery"] == "hold" and not row["evidence_refs"]
        assert saved["body"] not in json.dumps(observed)
        for action in ("request_input", "submit"):
            proposal = SimpleNamespace(parameters={"action": action, "missing_requirement": "Supply baseline.",
                                                   "analysis": "Correction", "title": "Baseline", "evidence_refs": [ref]})
            with pytest.raises(ValueError, match="approved_source_unavailable"):
                controller.owners.meeting_action_plan(persona, row, proposal, packet)
