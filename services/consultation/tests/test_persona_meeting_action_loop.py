"""Two-meeting loop against the REAL Research write owner (MEETING-ACTION-TWO-MEETING-PROOF-20261123).

Consultation's normal dispatch/read entry points talk to the real Research HTTP routes (TestClient bridged at the
HTTP transport) backed by a real PostgresJsonOwnerStore. Requires RESEARCH_MEETING_TEST_DSN (isolated database;
CI may use its provisioned DATABASE_URL) and is skipped otherwise: a skip is NOT a pass. This is component/integration
validation on local owners, not hosted acceptance.
"""
from __future__ import annotations

import copy
import json
from urllib.error import HTTPError
import urllib.parse

import pytest

from services.consultation import meeting_outputs as mo
from services.research.tests.test_meeting_action_tickets import (  # noqa: F401  (world is a pytest fixture)
    URL, advance, assignment, command, create, headers, note, world, legacy_internal_request,
)
from services.persona.test_meeting_action_execution import action_system, propose  # noqa: F401
from services.persona.test_persona_cycle_controller import system, memory_service, run  # noqa: F401

TENANT = "tenant-a"
SERIES = {"meeting_type": "MT-1", "subject_ref": "pool-1"}  # tenant is the authenticated scope, not a series field


def _bridge(client):
    calls = []

    def transport(method, url, hdrs, body, **_):
        parsed = urllib.parse.urlsplit(url)
        calls.append((method, parsed.path))
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        resp = client.request(method, parsed.path, params=params or None, json=body,
                              headers={k: v for k, v in hdrs.items()})
        return resp.status_code, resp.json()

    return transport, calls


def _adopted(source, assignee, kind, **extra):
    row = {"source_action_id": source, "assignee": assignee, "assignee_kind": kind,
           "deliverable": f"Deliverable {source}", "acceptance_criterion": "Compare A and B with sources",
           "due_at": "2026-11-20T00:00:00Z", "source_refs": ["facts:source"]}
    row.update(extra)
    return row


@pytest.mark.parametrize("lost_reply", [None, "POST", "PATCH"])
def test_chair_original_return_collision_with_independent_work_real_owner(
        world, tmp_path, monkeypatch, lost_reply):
    """Normal schema -> adoption -> dispatch -> real Research owner readback."""
    from services.consultation.meetings import _validate_adopted_actions
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    original = create(world)
    submitted = advance(command(world, original, "submit", evidence_refs=[note(world, original)]))
    tid = original["ticket_id"]
    meeting = {"tenant_id": TENANT, "meeting_id": "mtg-chair-return", "meeting_series": dict(SERIES)}
    loaded = mo.read_meeting_actions(meeting, transport=_bridge(world[1])[0])
    meeting.update(prior_actions=loaded["items"], prior_action_evidence=loaded["evidence"],
        participant_action_capabilities=[{"persona_id": original["owner"], "status": "allowed",
            "can_receive_persona_action": True, "allowed_deliverables": ["research_note"]}])
    citation = "meeting_action:" + tid
    collision = _adopted(tid, original["owner"], "persona", source_refs=[citation])
    independent = {**collision, "source_action_id": "independent-work"}
    review = {"action_id": tid, "decision": "return", "submitted_revision": submitted["revision"],
              "acceptance_criterion": original["meeting_action"]["acceptance_criterion"],
              "evidence_refs": submitted["evidence_refs"], "reason": "Add the missing baseline measurements."}
    actions, reviews, rejected = _validate_adopted_actions(
        {"actions": [collision, independent], "action_reviews": [review]}, meeting, {citation})
    assert [a["source_action_id"] for a in actions] == ["independent-work"]
    assert reviews == [review]
    assert rejected == [{"index": 0, "reason": "source_action_id_is_prior_ticket_use_action_reviews"}]
    meeting.update(action_decision_frozen=True, synthesis={"actions": actions, "action_reviews": reviews})
    transport, calls = _bridge(world[1])
    lost = False

    def partial(method, url, hdrs, body, **kw):
        nonlocal lost
        response = transport(method, url, hdrs, body, **kw)
        if method == lost_reply and not lost:
            assert response[0] == 200, response
            lost = True
            return 200, {}  # Owner committed; caller cannot yet acknowledge it.
        return response

    ledger = tmp_path / "dispatch.json"
    mo.dispatch_meeting_actions(meeting, transport=partial, store_path=ledger)
    mo.review_meeting_actions(meeting, transport=partial, store_path=ledger)
    # Restart from the stored frozen synthesis and ledger, without a new chair turn.
    restored = json.loads(json.dumps(meeting))
    delivered, = mo.dispatch_meeting_actions(restored, transport=transport, store_path=ledger)
    recorded, = mo.review_meeting_actions(restored, transport=transport, store_path=ledger)
    before = len(calls)
    mo.dispatch_meeting_actions(restored, transport=transport, store_path=ledger)
    mo.review_meeting_actions(restored, transport=transport, store_path=ledger)
    assert len(calls) == before
    assert delivered["ticket_id"] != tid and recorded["status"] == "recorded"
    returned = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    assert returned["action_state"] == "returned" and returned["revision"] == submitted["revision"] + 1
    assert len([e for e in returned["lifecycle_history"] if e.get("action") == "return"]) == 1
    assert returned["review_decision"]["review_source"] == meeting["meeting_id"]
    observed = mo.read_meeting_actions({**meeting, "meeting_id": "mtg-next"}, transport=transport)
    assert observed["pages"]["outstanding"]["has_more"]  # existing one-ticket page cap
    scan = {**observed["scan"], "page_tokens": {
        "outstanding": observed["pages"]["outstanding"]["next_page_token"]}}
    next_page = mo.read_meeting_actions({**meeting, "meeting_id": "mtg-next", "action_review_scan": scan},
                                       transport=transport)
    assert {r["ticket_id"] for r in [*observed["items"], *next_page["items"]]} == {tid, delivered["ticket_id"]}
    assert len([c for c in calls if c[0] == "POST"]) == (2 if lost_reply == "POST" else 1)
    assert len([c for c in calls if c[0] == "PATCH"]) == (2 if lost_reply == "PATCH" else 1)


@pytest.mark.parametrize("typed", [False, True])
def test_original_on_next_owner_page_cannot_be_reissued(world, tmp_path, monkeypatch, typed):
    """Actual one-ticket page, schema/adoption and old frozen dispatch controls."""
    import jsonschema
    from services.consultation.meetings import _validate_adopted_actions
    # This schema is also exercised by the ordinary adapter tests.
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'openclaw-gateway-adapter'))
    from consultation_provider import _meeting_event_content_schema
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    originals = sorted([create(world, assignment(index="page-a")),
                        create(world, assignment(index="page-b"))], key=lambda t: t["ticket_id"])
    submitted = [advance(command(world, t, "submit", evidence_refs=[note(world, t)])) for t in originals]
    transport, calls = _bridge(world[1])
    meeting = {"tenant_id": TENANT, "meeting_id": "mtg-paged-source", "meeting_series": dict(SERIES)}
    loaded = mo.read_meeting_actions(meeting, transport=transport)
    visible, hidden = submitted
    assert [t['ticket_id'] for t in loaded['items']] == [visible['ticket_id']]
    assert loaded['pages']['submitted']['has_more']
    meeting.update(prior_actions=loaded['items'], prior_actions_source=loaded,
        prior_action_evidence=loaded['evidence'],
        participant_action_capabilities=[{"persona_id": visible['owner'], "status": "allowed",
            "can_receive_persona_action": True, "allowed_deliverables": ["research_note"]}])
    source = ('meeting_action:' if typed else '') + hidden['ticket_id']
    collision = _adopted(source, hidden['owner'], 'persona')
    independent = _adopted('independent-work', hidden['owner'], 'persona')
    def review(t):
        return {"action_id": t['ticket_id'], "decision": "return", "submitted_revision": t['revision'],
                "acceptance_criterion": t['meeting_action']['acceptance_criterion'],
                "evidence_refs": t['evidence_refs'], "reason": "Supply the missing baseline comparison"}
    raw = {'summary': 'Review evidence on the loaded page', 'outcome': 'actions_adopted', 'proposals': [],
           'actions': [collision, independent], 'action_reviews': [review(visible), review(hidden)]}
    event = {'claims': [{'claim': 'Compare evidence', 'evidence_refs': ['facts:source']}],
             'summary_evidence_refs': ['facts:source'], 'synthesis': raw}
    jsonschema.validate(event, _meeting_event_content_schema({'round': 'synthesis'}))
    before = len(calls)
    actions, reviews, rejected = _validate_adopted_actions(raw, meeting, {'facts:source'})
    assert len(calls) == before
    assert [a['source_action_id'] for a in actions] == ['independent-work']
    assert reviews == [review(visible)]  # No invented/readless return for the hidden original.
    reason = 'source_action_id_is_unresolved_research_ticket_reference'
    assert rejected[0] == {'index': 0, 'reason': reason}
    assert any(r.get('action_id') == hidden['ticket_id'] for r in rejected)
    # Replay an old frozen action list; only the validated, read review is valid.
    meeting.update(action_decision_frozen=True,
        synthesis={'actions': [collision, *actions], 'action_reviews': reviews})
    ledger = tmp_path / 'dispatch.json'
    refused, issued = mo.dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)
    assert refused['state'] == 'rejected' and refused['rejection_reason'] == reason
    assert issued['ticket_id'] not in {t['ticket_id'] for t in originals}
    assert mo.review_meeting_actions(meeting, transport=transport, store_path=ledger)[0]['status'] == 'recorded'
    restored = json.loads(json.dumps(meeting))
    before_retry = len(calls)
    mo.dispatch_meeting_actions(restored, transport=transport, store_path=ledger)
    mo.review_meeting_actions(restored, transport=transport, store_path=ledger)
    assert len(calls) == before_retry
    # Continuation reads the hidden ticket and its evidence; only now may it be returned.
    next_meeting = {**meeting, 'meeting_id': 'mtg-next-page', 'action_review_scan': {
        **loaded['scan'], 'page_tokens': {'submitted': loaded['pages']['submitted']['next_page_token']}}}
    page = mo.read_meeting_actions(next_meeting, transport=transport)
    assert hidden['ticket_id'] in {t['ticket_id'] for t in page['items']}
    next_meeting.update(prior_actions=page['items'], prior_action_evidence=page['evidence'])
    _, reviews, rejected = _validate_adopted_actions({'action_reviews': [review(hidden)]}, next_meeting, set())
    assert reviews == [review(hidden)] and not rejected
    next_meeting['synthesis'] = {'actions': [], 'action_reviews': reviews}
    mo.review_meeting_actions(next_meeting, transport=transport, store_path=ledger)
    mo.review_meeting_actions(next_meeting, transport=transport, store_path=ledger)
    for original in originals:
        returned = advance(world[1].get(f"{URL}/{original['ticket_id']}", headers=headers()))
        assert returned['action_state'] == 'returned' and returned['revision'] == 2
        assert len([e for e in returned['lifecycle_history'] if e.get('action') == 'return']) == 1
    assert len([c for c in calls if c[0] == 'POST']) == 1
    assert len([c for c in calls if c[0] == 'PATCH']) == 2
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f'SELECT count(*) FROM {world[2]._tickets_store.table}').fetchone()[0] == 3


@pytest.mark.parametrize("committed", [False, True])
def test_older_writer_collision_lost_receipt_resolves_read_only(world, tmp_path, monkeypatch, committed):
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    original = create(world)
    submitted = advance(command(world, original, "submit", evidence_refs=[note(world, original)]))
    tid = original["ticket_id"]
    transport, calls = _bridge(world[1])
    meeting = {"tenant_id": TENANT, "meeting_id": "mtg-old-writer", "meeting_series": dict(SERIES),
               "synthesis": {"actions": [_adopted(tid, original["owner"], "persona")]}}
    ledger = tmp_path / "dispatch.json"
    def old_attempt(method, url, hdrs, body):
        assert method == "POST"
        if committed:
            assert transport(method, url, hdrs, body)[0] == 200
        return 503, {}  # frozen request exists, but no acknowledged receipt
    with monkeypatch.context() as old_writer:
        old_writer.setattr(mo, "action_source_identity_error", lambda *_: None)
        assert mo.dispatch_meeting_actions(meeting, transport=old_attempt, store_path=ledger)[0]["dispatch_error"]
    meeting["prior_actions"] = [mo.action_snapshot(submitted)]
    meeting["synthesis"]["action_reviews"] = [{"action_id": tid, "decision": "return",
        "submitted_revision": submitted["revision"], "reason": "Supply the missing baseline measurements",
        "acceptance_criterion": original["meeting_action"]["acceptance_criterion"],
        "evidence_refs": submitted["evidence_refs"]}]
    before = len([c for c in calls if c[0] == "POST"])
    restored = json.loads(json.dumps(meeting))
    # A denied reconciliation read cannot be labelled rejected or delivered.
    def denied(method, *args):
        assert method == "GET"
        return 403, {}
    pending, = mo.dispatch_meeting_actions(restored, transport=denied, store_path=ledger)
    assert pending["state"] == "dispatch_pending" and pending["dispatch_error"]
    result, = mo.dispatch_meeting_actions(restored, transport=transport, store_path=ledger)
    review, = mo.review_meeting_actions(restored, transport=transport, store_path=ledger)
    assert review["status"] == "recorded"
    assert len([c for c in calls if c[0] == "POST"]) == before
    if committed:
        duplicate = advance(world[1].get(f"{URL}/{result['ticket_id']}", headers=headers()))
        assert duplicate["action_state"] == result["state"] == "open"
        assert duplicate["revision"] == 0 and duplicate["meeting_action"]["source_action_id"] == tid
        before_retry = len(calls)
        assert mo.dispatch_meeting_actions(restored, transport=transport, store_path=ledger) == [result]
        assert len(calls) == before_retry
    else:
        assert result["state"] == "rejected" and not result.get("ticket_id")
    returned = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    assert returned["action_state"] == "returned" and returned["revision"] == submitted["revision"] + 1


def test_two_meeting_loop_real_owner_idempotent_and_series_scoped(world, tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    transport, calls = _bridge(world[1])
    ledger = tmp_path / "dispatch.json"
    m1 = {"tenant_id": TENANT, "meeting_id": "mtg-m1", "meeting_series": dict(SERIES),
          "meeting_type": SERIES["meeting_type"], "series_subject_ref": SERIES["subject_ref"],
          "case_file_items": [{"item_id": "facts:source", "kind": "strategy_pool",
                               "status": "resolved", "excerpt": "Frozen pool alternatives A and B"}],
          "synthesis": {"actions": [_adopted("p1", "persona-1", "persona"),
                                    _adopted("h1", "operator", "human", human_requirement="Supply licensed excerpt")]}}
    first = mo.dispatch_meeting_actions(m1, transport=transport, store_path=ledger)
    assert all(a.get("ticket_id") and not a.get("dispatch_error") for a in first), first
    posts = len([c for c in calls if c[0] == "POST"])
    # Restart (fresh process state, same ledger/owner): no duplicate dispatch, same canonical ids.
    again = mo.dispatch_meeting_actions(copy.deepcopy(m1), transport=transport, store_path=ledger)
    assert [a["ticket_id"] for a in again] == [a["ticket_id"] for a in first]
    assert len([c for c in calls if c[0] == "POST"]) == posts
    pid, hid = first[0]["ticket_id"], first[1]["ticket_id"]

    # Persona executes and submits owner evidence; the human item stays outstanding.
    ticket = advance(world[1].get(f"{URL}/{pid}", headers=headers()))
    submitted = advance(command(world, ticket, "submit", evidence_refs=[note(world, ticket)]))
    assert submitted["action_state"] == "submitted"

    # Next same-series meeting: zero semantic memory is consulted; work comes from the owner by stable series.
    m2 = {"tenant_id": TENANT, "meeting_id": "mtg-m2", "meeting_series": dict(SERIES)}
    read = mo.read_meeting_actions(m2, transport=transport)
    by_id = {i["action_id"]: i for i in read["items"]}
    assert set(by_id) == {pid, hid} and by_id[pid]["state"] == "submitted" and by_id[hid]["state"] in {"open", "waiting_for_input"}
    assert all(i["meeting_id"] == "mtg-m1" for i in by_id.values())
    ok = [e for e in read["evidence"] if e["action_id"] == pid]
    assert ok and ok[0]["status"] == "ok" and ok[0]["content"]["body"]

    # Another series / tenant never sees M1's work.
    other = mo.read_meeting_actions({**m2, "meeting_series": {**SERIES, "subject_ref": "pool-2"}}, transport=transport)
    assert other["items"] == []
    foreign = mo.read_meeting_actions({**m2, "tenant_id": "tenant-b", "meeting_series": dict(SERIES)},
                                      transport=transport)
    assert all(i["action_id"] not in {pid, hid} for i in foreign["items"])

    # The same-series read agrees with the acceptance proof's ticket checks.
    from acceptance import meeting_action_followthrough as maf

    def fetch_owner(path):
        return advance(world[1].get(path.replace("/api/v1/research/", "/api/research/", 1), headers=headers()))

    unavailable = []
    summary, fails = maf.check_ticket(first[0], fetch_owner(maf.TICKET_PATH.format(pid)), m1,
                                      (TENANT, SERIES["meeting_type"], SERIES["subject_ref"]),
                                      fetch_owner, unavailable)
    assert not fails and summary["state"] == "submitted" and summary["submitter"]
    assert unavailable == []


@pytest.mark.parametrize("resume", ["direct", "start", "human"])
def test_returned_correction_reaches_ordinary_persona_and_corrects_original_ticket(
        world, action_system, monkeypatch, resume):
    """Real Research list/return/note/submit; real cycle and broker-record gates."""
    controller, gateway, owner, cap, _ = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    original = create(world, assignment(owner=pid, subject="pool:" + pid))
    first_ref = note(world, original, actor=pid, body="Prior comparison lacks baseline drawdown evidence.")
    submitted = advance(command(world, original, "submit", actor=pid, evidence_refs=[first_ref]))
    reason = "Add revision-matched drawdown evidence for the exact baseline."
    returned = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                               reason=reason, review_source="mtg-review-next"))
    calls = []

    def research_http(p, path, *, method="GET", body=None):
        calls.append((method, path))
        response = world[1].request(method, path, json=body,
                                    headers=headers("persona-pool-cycle", ("service",), p["tenant_id"]))
        if response.status_code >= 400:
            raise HTTPError(path, response.status_code, response.text, None, None)
        return response.json()

    monkeypatch.setattr(controller.owners, "_action_http", research_http)
    tid = original["ticket_id"]
    preceding_packets = []
    resumed = returned
    if resume == "start":
        resumed = advance(command(world, returned, "start", actor=pid))
    elif resume == "human":
        propose(gateway, tid, "request_input", human_actor_id="human-1",
                missing_requirement="Supply the signed revision-specific baseline observations")
        requested_packet = controller.consume_run(persona, "job-1", run(1))
        assert reason in gateway["prompts"][pid]
        request_decision, = requested_packet["persona_cycle"]["decisions"]
        assert request_decision["status"] == "waiting_for_input", request_decision
        waiting = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
        assert waiting["revision"] == returned["revision"] + 1
        resumed = advance(command(world, waiting, "provide_input", actor="human-1", roles=("operator",),
            evidence_note={"title": "Signed baseline", "body": "The exact baseline drawdown is 0.12.",
                           "source_refs": []}))
        assert resumed["required_actor"] == pid and resumed["review_decision"] == returned["review_decision"]
        preceding_packets.append(requested_packet)
    cycle_number = 2 if resume == "human" else 1
    propose(gateway, tid, analysis="Corrected comparison: the revision-matched baseline still requires observation.",
            evidence_refs=(resumed.get("human_input") or {}).get("evidence_refs", []))
    packet = controller.consume_run(persona, "job-1", run(cycle_number))
    cycle = packet["persona_cycle"]
    observed = cycle["observe_bundle"]["meeting_actions"]
    assert observed["unavailable"] == []
    row, = observed["runnable"]
    assert row["ticket_id"] == row["action_id"] == tid
    assert row["owner"] == row["accountable_persona_id"] == pid
    assert row["acceptance_criterion"] == original["meeting_action"]["acceptance_criterion"]
    assert row["review_decision"] == returned["review_decision"]
    assert row["review_decision"]["submission_revision"] == submitted["revision"]
    assert not row["accepted"] and observed["verified_results"] == []
    prior = row["prior_submission"]
    assert prior["status"] == "returned_prior_work" and prior["revision"] == submitted["revision"]
    assert prior["evidence_refs"][0]["artifact_id"] == first_ref["artifact_id"]
    assert prior["evidence_refs"][0]["checksum"] == submitted["evidence_refs"][0]["checksum"]
    assert "lacks baseline" in prior["evidence_refs"][0]["excerpt"]
    if resume == "human":
        assert row["human_input"] and row["state"] == "in_progress"
        assert row["evidence_refs"][0]["artifact_id"] == resumed["human_input"]["evidence_refs"][0]["artifact_id"]
        assert "0.12" in row["evidence_refs"][0]["excerpt"]
    else:
        assert row["evidence_refs"] == []  # prior work cannot become approved source support
    prompt = gateway["prompts"][pid]
    assert reason in prompt and "consultation-svc" in prompt and "mtg-review-next" in prompt
    case = json.loads(prompt.rsplit("\n", 1)[1])
    fact = next(i for i in case["groups"]["facts"]["items"] if i["item_id"] == f"facts:meeting_action_ticket:{tid}")
    assert fact["subject_fields"]["review_decision"] == returned["review_decision"]
    assert fact["subject_fields"]["prior_submission"] == prior
    assert {r["artifact_id"] for r in fact["evidence_refs"]} == {r["artifact_id"] for r in row["evidence_refs"]}
    decision, = cycle["decisions"]
    assert decision["status"] == "submitted" and decision["delivered_by"] == pid, decision
    corrected = advance(world[1].get(f"{URL}/{tid}", headers=headers(pid, ("persona",))))
    assert corrected["ticket_id"] == tid and corrected["owner"] == pid
    assert corrected["revision"] == resumed["revision"] + 1
    assert corrected["action_state"] == "submitted"
    assert corrected["evidence_refs"][0]["artifact_id"] != first_ref["artifact_id"]
    assert corrected["lifecycle_history"][-1]["accountable_owner"] == pid
    import importlib
    from acceptance import meeting_action_followthrough as maf
    project_packet = importlib.import_module("services.control-plane.bff.agora.committee.owner").project_packet
    # Exactly the normal BFF projection: no raw cases or protected fact fields.
    public_packet = copy.deepcopy(packet)
    public_packet["case_file_view"] = project_packet(packet)
    public_packet["persona_cycle"].pop("case_files")
    public_preceding = {}
    for previous in preceding_packets:
        public = copy.deepcopy(previous)
        public["case_file_view"] = project_packet(previous)
        public["persona_cycle"].pop("case_files")
        public_preceding[public["packet_id"]] = public

    def verify(p):
        def fetch_owner(path):
            if path == maf.PACKET_PATH.format(packet["packet_id"]):
                return p
            for previous_id, previous in public_preceding.items():
                if path == maf.PACKET_PATH.format(previous_id):
                    return previous
            return advance(world[1].get(path.replace("/api/v1/research/", "/api/research/", 1), headers=headers()))

        scope = (TENANT, "MT-1", "pool:" + pid)
        fails, unavailable = [], []
        _, _, packets, receipts = maf._cycles(fetch_owner, [packet["packet_id"], *public_preceding], [corrected],
                                              scope, fails, unavailable)
        result = maf.check_return_feedback(packets, receipts, [corrected], scope, fails, unavailable)
        return result, fails, unavailable

    result, fails, unavailable = verify(public_packet)
    assert not fails and not unavailable, (fails, unavailable)
    assert result[0]["status"] == "resubmitted"
    assert result[0]["returns"][0]["resubmitted_packets"] == [packet["packet_id"]]
    if resume == "human":
        assert set(result[0]["returns"][0]["seen_packets"]) == {packet["packet_id"], *public_preceding}
        # Earlier request cycle may provide the correction proof independently
        # of the final cycle's receipt. The final row still binds _cycles.
        receipt_only = copy.deepcopy(public_packet)
        final_row = receipt_only["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]
        final_row.pop("review_decision")
        final_row.pop("prior_submission")
        # No correction claim in this receipt packet: the preceding request
        # packet supplies that proof, while its real resumed revision binds
        # the final same-ticket command through the actual owner transitions.
        split, split_fails, split_unavailable = verify(receipt_only)
        assert not split_fails and not split_unavailable, (split_fails, split_unavailable)
        assert split[0]["status"] == "resubmitted"
        request_id = requested_packet["packet_id"]
        public_preceding[request_id]["persona_cycle"]["meeting_action_attempts"][0]["command"]["human_actor_id"] = "other-human"
        assert any(f.startswith("return_request_receipt_unbound:") for f in verify(receipt_only)[1])
        public_preceding[request_id]["persona_cycle"]["meeting_action_attempts"][0]["command"]["human_actor_id"] = "operator"
        public_preceding[request_id]["persona_cycle"]["decisions"][0]["status"] = "rejected"
        assert any(f.startswith("return_request_receipt_unbound:") for f in verify(receipt_only)[1])
        public_preceding[request_id]["persona_cycle"]["decisions"][0]["status"] = "waiting_for_input"
        final_row["revision"] = returned["revision"]
        assert any(f.startswith("return_corrected_receipt_unbound:") for f in verify(receipt_only)[1])
    stale_packet = copy.deepcopy(public_packet)
    stale_packet["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["review_decision"]["reason"] = "stale"
    assert any(f.startswith("return_feedback_unbound:") for f in verify(stale_packet)[1])
    before = list(calls)
    assert controller.consume_run(persona, "job-1", run(cycle_number)) == packet
    assert calls == before and gateway["turns"] == cycle_number

    # A corrected submission does not inherit the old return as a new correction.
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Await independent review",
        "case_file_item_ids": [f"facts:meeting_action_result:{tid}"], "evidence_refs": []}]}
    next_packet = controller.consume_run(persona, "job-1", run(cycle_number + 1))
    next_observe = next_packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    result, = next_observe["verified_results"]
    assert next_observe["runnable"] == [] and result["state"] == "submitted" and not result["accepted"]
    assert "review_decision" not in result and "prior_submission" not in result
    assert reason not in gateway["prompts"][pid]
    assert len([c for c in calls if c[0] == "POST"]) == 1
    assert len([c for c in calls if c[0] == "PATCH"]) == cycle_number


@pytest.mark.parametrize("resolution", ["retry_persona", "operator_input"])
def test_legacy_revision_one_recovery_returns_same_work_to_normal_persona_cycle(
        world, action_system, monkeypatch, resolution):
    controller, gateway, owner, cap, _ = action_system
    persona = owner.list_json()[0]
    pid = persona["persona_id"]
    original = legacy_internal_request(world, payload=assignment(owner=pid, subject="pool:" + pid))
    tid = original["ticket_id"]
    fields = {"resolution": resolution, "reason": "Operator verified internal reads and checked the exact evidence gap"}
    if resolution == "operator_input":
        fields["missing_requirement"] = "Supply the licensed signed baseline observations"
    repaired = advance(command(world, original, "recover_input_recipient", actor="staffed-operator", roles=("operator",), **fields))
    if resolution == "operator_input":
        assert repaired["action_state"] == "waiting_for_input"
        repaired = advance(command(world, repaired, "provide_input", actor="staffed-operator", roles=("operator",),
            evidence_note={"title": "Signed local baseline", "body": "Licensed drawdown observations: 0.12"}))
    def research_http(p, path, *, method="GET", body=None):
        response = world[1].request(method, path, json=body,
            headers=headers("persona-pool-cycle", ("service",), p["tenant_id"]))
        if response.status_code >= 400:
            raise HTTPError(path, response.status_code, response.text, None, None)
        return response.json()
    monkeypatch.setattr(controller.owners, "_action_http", research_http)
    propose(gateway, tid, analysis="Baseline observations compared; all unsupported metrics remain unavailable.",
            evidence_refs=(repaired.get("human_input") or {}).get("evidence_refs", []))
    packet = controller.consume_run(persona, "job-1", run(1))
    assert packet["persona_cycle"]["decisions"][0]["status"] == "submitted"
    row, = packet["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"]
    assert row["ticket_id"] == tid and row["revision"] == repaired["revision"]
    submitted = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    assert submitted["ticket_id"] == tid and submitted["owner"] == pid
    assert submitted["lifecycle_history"][:2] == original["lifecycle_history"]
    assert submitted["action_state"] == "submitted" and submitted["required_actor"] == "consultation-svc"
    assert submitted["review_decision"] is None  # recovery and execution never claim review
    if resolution == "retry_persona":
        assert submitted["human_input"] is None
    else:
        assert submitted["human_input"]["provided_by"] == "staffed-operator"
    params = {"meeting_linked": True, "human_actionable": True}
    assert advance(world[1].get(URL, params=params, headers=headers("staffed-operator", ("operator",))))["data"] == []


def test_chair_subject_is_first_dispatch_ticket_title_and_replays_frozen(world, tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    transport, calls = _bridge(world[1])
    ledger = tmp_path / "dispatch.json"
    subject = "重新檢視清河的集中度限制"
    with_subject = {**_adopted("s1", "persona-1", "persona"), "subject": subject}
    legacy = _adopted("s2", "persona-1", "persona")
    meeting = {"tenant_id": TENANT, "meeting_id": "mtg-subject", "meeting_series": dict(SERIES),
               "meeting_type": SERIES["meeting_type"], "series_subject_ref": SERIES["subject_ref"],
               "case_file_items": [{"item_id": "facts:source", "kind": "strategy_pool",
                                    "status": "resolved", "excerpt": "Frozen pool alternatives A and B"}],
               "synthesis": {"actions": [with_subject, legacy]}}
    first = mo.dispatch_meeting_actions(meeting, transport=transport, store_path=ledger)
    assert all(a.get("ticket_id") and not a.get("dispatch_error") for a in first), first
    titles = {a["source_action_id"]: world[1].get(f"{URL}/{a['ticket_id']}", headers=headers()) for a in first}
    t1, t2 = (advance(titles[k]) for k in ("s1", "s2"))
    assert t1["title"] == subject
    assert t1["meeting_action"]["deliverable"] == with_subject["deliverable"]
    assert t1["meeting_action"]["acceptance_criterion"] == with_subject["acceptance_criterion"]
    assert t2["title"] == legacy["deliverable"][:256]
    posts = len([c for c in calls if c[0] == "POST"])
    again = mo.dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=ledger)
    assert [a["ticket_id"] for a in again] == [a["ticket_id"] for a in first]
    assert len([c for c in calls if c[0] == "POST"]) == posts


def test_chair_subject_validation_is_bounded_and_optional():
    from services.consultation import meetings as meetings_mod
    meeting = {"tenant_id": TENANT, "meeting_series": dict(SERIES)}
    base = {**_adopted("v1", "operator", "human", human_requirement="Supply excerpt")}
    for raw, expected in (("  Specific\n subject ", "Specific subject"), ("x" * 121, None), ("   ", None), (7, None)):
        actions, _r, _x = meetings_mod._validate_adopted_actions(
            {"actions": [{**base, "subject": raw}]}, meeting, set(base["source_refs"]))
        assert len(actions) == 1 and actions[0].get("subject") == expected
