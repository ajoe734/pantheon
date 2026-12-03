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
from services.persona.test_meeting_action_execution import action_system, propose, archived_search_owner  # noqa: F401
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


@pytest.mark.parametrize('lost_reply', [False, True])
@pytest.mark.parametrize('search_sources', [False, True])
def test_return_reviewer_snapshot_correction_and_independent_readback_pg(
        world, action_system, tmp_path, monkeypatch, lost_reply, search_sources, archived_search_owner):
    """Real Research return -> ordinary broker -> durable note -> independent chair, across restart."""
    from services.persona.test_meeting_action_execution import returned_ticket, local_review_sources
    from services.research.write_owner import ResearchWriteOwner
    controller, gateway, owner, cap, research = action_system
    persona = owner.list_json()[0]
    pid = persona['persona_id']
    stub, _ = returned_ticket(research, pid)
    old, reviewing = local_review_sources(research, persona, stub)
    if search_sources:
        controller.owners.env.update(archived_search_owner.env)
        reviewing['case_file']['groups']['evidence']={'items':copy.deepcopy(archived_search_owner.items)}
    payload = assignment(owner=pid, subject='pool:'+pid)
    payload['meeting_action'].update(meeting_id=old['meeting_id'], source_refs=stub['meeting_action']['source_refs'])
    original = create(world, payload)
    submitted = advance(command(world, original, 'submit', actor=pid, evidence_refs=[note(world, original, actor=pid)]))
    tid = original['ticket_id']
    transport, owner_calls = _bridge(world[1])
    reviewing['prior_actions'] = mo.read_meeting_actions(reviewing, transport=transport)['items']
    reviewing['synthesis']['action_reviews'] = [{'action_id':tid, 'decision':'return',
        'submitted_revision':submitted['revision'], 'evidence_refs':submitted['evidence_refs'],
        'reason':'Compare the version 14 window and exact newer book snapshot.',
        'acceptance_criterion':original['meeting_action']['acceptance_criterion']}]
    assert mo.review_meeting_actions(reviewing, transport=transport, store_path=tmp_path/'return-ledger.json')[0]['status']=='recorded'
    returned = advance(world[1].get(f'{URL}/{tid}', headers=headers()))
    research['meetings'][reviewing['meeting_id']] = reviewing
    calls, lost = [], False
    def research_http(p, path, *, method='GET', body=None):
        nonlocal lost
        calls.append((method,path))
        response = world[1].request(method, path, json=body, headers=headers('persona-pool-cycle',('service',),p['tenant_id']))
        if method == 'PATCH' and lost_reply and not lost:
            assert response.status_code == 200, response.text
            lost = True
            raise HTTPError(path, 503, 'lost committed response', None, None)
        if response.status_code >= 400:
            raise HTTPError(path,response.status_code,response.text,None,None)
        return response.json()
    monkeypatch.setattr(controller.owners,'_action_http',research_http)
    current, = controller.owners.observe_meeting_actions(persona,{})['runnable']
    assert current['reviewer_sources']['status']==('partial' if search_sources else 'ok'), current
    newer = [r for r in current['evidence_refs'] if r['meeting_id']==reviewing['meeting_id']
             and ('member_virtual_book' in r['artifact_id'] or r['artifact_id'].endswith('@14'))]
    issuing = next(r for r in current['evidence_refs'] if r['artifact_id'].endswith('@8'))
    selected = [issuing,*newer]
    if search_sources:
        selected.append(next(r for r in current['evidence_refs'] if 'ko-ordinary-research' in r['artifact_id']))
        assert [r['reason'] for r in current['reviewer_sources']['unavailable']]==['test_source_forbidden']*3
    assert len(newer)==2
    propose(gateway,tid,analysis='Corrected comparison uses the observed newer snapshot, with its coverage limitation.',
            evidence_refs=[mo.source_identity(r) for r in selected])
    packet = controller.consume_run(persona,'job-1',run(1))
    plan, = packet['persona_cycle']['meeting_action_attempts']
    prompt = gateway['prompts'][pid]
    assert '@14' in prompt and reviewing['case_file']['digest'] in prompt
    assert 'prior_submission' in prompt and returned['review_decision']['reason'] in prompt
    assert packet['persona_cycle']['observe_bundle']['meeting_actions']['runnable'][0]['reviewer_sources']['status']==('partial' if search_sources else 'ok')
    assert plan['note']['source_refs'][:-1] == [mo.source_identity(r) for r in selected]
    assert plan['result']['status'] == ('unavailable' if lost_reply else 'submitted')
    # Independent owner restart uses the same PostgreSQL records, no in-process note cache.
    fresh = ResearchWriteOwner(dsn=world[2].dsn,schema=world[2].schema)
    world[0].set_write_owner(fresh)
    restored = json.loads(json.dumps(plan))
    receipt = controller.owners.meeting_action_execute(persona,restored)
    assert receipt['status']=='submitted'
    # Duplicate ordinary run is replayed without another broker turn.
    assert controller.consume_run(persona,'job-1',run(1)) == packet
    assert gateway['turns']==1
    current_owner = advance(world[1].get(f'{URL}/{tid}',headers=headers()))
    assert current_owner['revision']==returned['revision']+1 and current_owner['action_state']=='submitted'
    notes = current_owner['evidence_notes']
    assert len(notes)==1 and notes[0]['source_refs'][:-1]==[mo.source_identity(r) for r in selected]
    assert len([x for x in calls if x[0]=='POST'])==1
    assert len([x for x in current_owner['lifecycle_history'] if x.get('action')=='submit'])==2
    with fresh._notes_store._connect() as conn:
        count = conn.execute(f'SELECT count(*) FROM {fresh._notes_store.table}').fetchone()[0]
        assert count==2  # original and exactly one correction, including lost-response retry
    # The normal chair reader independently resolves each cited snapshot from its owner.
    research['allowed_consult_actors'].add('consultation-svc')
    monkeypatch.setenv('PANTHEON_CONSULTATION_API_URL',controller.owners.env['PANTHEON_CONSULTATION_API_URL'])
    monkeypatch.setenv('CONSULTATION_SERVICE_TOKEN_FILE',controller.owners.env['CONSULTATION_SERVICE_TOKEN_FILE'])
    before_source_reads=len(research['consult_identities'])
    readback = mo.read_meeting_actions({'tenant_id':TENANT,'meeting_id':'mtg-next-independent',
        'meeting_series':reviewing['meeting_series']},transport=transport)
    result = next(e for e in readback['evidence'] if e['artifact_id']==notes[0]['note_id'])
    assert result['status']=='ok' and result['source_status']=='ok',result
    independent=research['consult_identities'][before_source_reads:]
    assert len(independent)==2 and all(i.actor_id=='consultation-svc' and i.tenant_id==TENANT for i in independent)
    assert [mo.source_identity(r) for r in result['source_evidence']] == [mo.source_identity(r) for r in selected]
    assert len([r for r in result['source_evidence'] if r['meeting_id']==reviewing['meeting_id']])==(3 if search_sources else 2)
    if search_sources:
        assert result['source_evidence'][-1]['artifact_id'].endswith('ko-ordinary-research')
    # An owner note is immutable; ref digests cannot be swapped by replay.
    changed = copy.deepcopy(plan['note'])
    changed['source_refs'][1]['checksum']=old['case_file']['digest']
    conflict = world[1].post('/api/research/notes',json=changed,headers=headers('persona-pool-cycle',('service',)))
    assert conflict.status_code==409


@pytest.mark.parametrize('source_fault', [None,401,403,503,'unconfigured'])
def test_independent_archived_search_readback_rechecks_owner(action_system, archived_search_owner, monkeypatch, source_fault):
    from services.persona.test_meeting_action_execution import returned_ticket, local_review_sources
    controller,gateway,owner,cap,research=action_system
    persona=owner.list_json()[0]
    raw,_=returned_ticket(research,persona['persona_id'])
    old,new=local_review_sources(research,persona,raw)
    source=archived_search_owner
    new['case_file']['groups']['evidence']={'items':copy.deepcopy(source.items)}
    refs=[{'kind':'meeting_case_item','artifact_id':i['item_id'],'checksum':new['case_file']['digest'],
           'meeting_id':new['meeting_id'],'case_file_id':new['case_file']['case_file_id']} for i in source.items]
    fact=next(i for g in new['case_file']['groups'].values() for i in g['items'] if i['item_id'].endswith('@14'))
    refs.append(mo.source_identity(mo.public_meeting_source(new,fact['item_id'],TENANT)))
    saved={'note_id':'historical-note','_meeting_digest':'note-digest','source_refs':refs}
    raw['lifecycle_history']=[{'action':'return','revision':2,'review_decision':raw['review_decision'],
        'evidence_refs':copy.deepcopy(raw['evidence_refs'])},{'action':'submit','revision':3,
        'evidence_refs':[{'artifact_id':saved['note_id'],'checksum':saved['_meeting_digest']}]}]
    monkeypatch.setattr(mo,'_source_meeting',lambda mid,tenant,cache:research['meetings'][mid])
    if isinstance(source_fault,int): source.faults['http']=source_fault
    if source_fault=='unconfigured': monkeypatch.delenv('PANTHEON_SEARCH_SERVICE_TOKEN')
    cache={}
    results=mo._note_meeting_sources(saved,raw,TENANT,cache)
    assert [r['status'] for r in results[:3]]==['unavailable']*3
    if source_fault is None:
        assert all('test_source_forbidden' in r['source_reasons'] for r in results[:3])
        assert results[3]['status']=='ok'
    else:
        reason='search_source_owner_unconfigured' if source_fault=='unconfigured' else f'search_source_owner_http_{source_fault}'
        assert all(reason in r['source_reasons'] for r in results[:4])
    assert results[-1]['status']=='ok'  # independent @14 fact survives
    count=len(source.calls)
    assert mo._note_meeting_sources(saved,raw,TENANT,cache)==results
    assert len(source.calls)==count==(0 if source_fault=='unconfigured' else 4)
    assert not source.index_path.exists() or not source.index_path.read_text().strip()


def test_six_archived_citations_rejected_across_chair_and_ordinary_readers_while_ordinary_source_passes(
    archived_search_owner,
):
    """Replay the six retained Nov-30 citations (3 Qinghe + 3 Chengchuan, 0 reopen) across both readers."""
    provenance = archived_search_owner.provenance
    bundle_by_id = {r['source_id']: r['archived_bundle'] for r in provenance['owner_receipt']['rows']}
    ordinary = copy.deepcopy(archived_search_owner.items[-1])
    meetings = []
    total_archived = 0
    for case in provenance['prior_replay']['cases']:
        items = [
            {
                'item_id': 'evidence:search_excerpt:' + c['record'],
                'kind': 'search_excerpt',
                'source_owner': 'search',
                'source_id': c['record'],
                'evidence_bundle_id': bundle_by_id[c['record']],
                'excerpt': 'Frozen archived excerpt text from meeting minutes.',
                'subject_fields': {},
            }
            for c in case['checked']
        ]
        total_archived += len(items)
        meetings.append({
            'meeting_id': case['meeting'],
            'tenant_id': TENANT,
            'case_file': {
                'case_file_id': 'cf-' + case['meeting'],
                'digest': case['checked'][0]['case_checksum'] if case['checked'] else 'empty-reopen-digest',
                'subject': {'tenant_id': TENANT, 'persona_id': 'persona-1'},
                'groups': {'evidence': {'items': [*items, copy.deepcopy(ordinary)]}},
            },
        })
    assert total_archived == 6
    before = copy.deepcopy(meetings)
    for persona_reader in (False, True):
        cache = {}
        rejected = 0
        for m in meetings:
            for item in m['case_file']['groups']['evidence']['items']:
                if item['source_id'] == ordinary['source_id']:
                    resolved = mo.public_meeting_source(
                        m, item['item_id'], TENANT, source_cache=cache,
                        env=archived_search_owner.env, persona_reader=persona_reader,
                    )
                    assert resolved['artifact_id'] == ordinary['item_id']
                else:
                    with pytest.raises(ValueError, match='^test_source_forbidden$'):
                        mo.public_meeting_source(
                            m, item['item_id'], TENANT, source_cache=cache,
                            env=archived_search_owner.env, persona_reader=persona_reader,
                        )
                    rejected += 1
        assert rejected == 6
    assert meetings == before  # immutable history stays unchanged
    assert not archived_search_owner.index_path.exists() or not archived_search_owner.index_path.read_text().strip()


@pytest.mark.parametrize('fault', [None,'swap','ambiguous','legacy','issuer_down','private','test','other_meeting','later_review'])
def test_consumer_resolves_only_the_submitted_notes_own_snapshots(monkeypatch,fault):
    from services.persona.test_meeting_action_execution import hosted_return_sources
    fixture=hosted_return_sources()
    ticket=copy.deepcopy(fixture['ticket'])
    old,new=copy.deepcopy(fixture['meetings'])
    tenant=ticket['tenant_id']
    source_items=[i for g in new['case_file']['groups'].values() for i in g['items']]
    newer=next(i for i in source_items if i['item_id'].endswith('@14'))
    book=next(i for i in source_items if 'member_virtual_book' in i['item_id'])
    ref=mo.source_identity(mo.public_meeting_source(new,newer['item_id'],tenant))
    note={'note_id':'local-correction','_meeting_digest':'local-correction-digest','source_refs':[ref]}
    ticket['lifecycle_history']=[{'action':'return','revision':2,'review_decision':ticket['review_decision'],
        'evidence_refs':copy.deepcopy(ticket['evidence_refs'])}, {'action':'submit','revision':3,
        'evidence_refs':[{'kind':'research_note','artifact_id':note['note_id'],'checksum':note['_meeting_digest']}]}]
    expected='ok'
    if fault=='swap': ref['checksum']=old['case_file']['digest'];expected='unavailable'
    elif fault=='ambiguous': note['source_refs']=[{'kind':'meeting_case_item','artifact_id':book['item_id']}];expected='unavailable'
    elif fault=='legacy': note['source_refs']=[{'kind':'meeting_case_item','artifact_id':next(i['item_id'] for g in old['case_file']['groups'].values() for i in g['items'] if i['item_id'].endswith('@8'))}]
    elif fault in {'private','test'}:
        newer['visibility' if fault=='private' else 'is_test']='private' if fault=='private' else True
        expected='unavailable'
    elif fault=='other_meeting': ref['meeting_id']='model-selected-foreign-meeting';expected='unavailable'
    elif fault=='later_review':
        ticket['review_decision']={'decision':'accept','review_source':'later-independent-meeting'}
        ticket['lifecycle_history'].append({'action':'accept','revision':4,'review_decision':ticket['review_decision']})
    reads=[]
    def reader(mid,tenant_id,cache):
        reads.append(mid)
        assert mid in {old['meeting_id'],new['meeting_id']} and tenant_id==tenant
        if fault=='issuer_down' and mid==old['meeting_id']: raise ValueError('owner_http_503')
        return old if mid==old['meeting_id'] else new
    monkeypatch.setattr(mo,'_source_meeting',reader)
    result,=mo._note_meeting_sources(note,ticket,tenant,{})
    assert result['status']==expected,result
    if fault=='ambiguous': assert result['reason']=='ambiguous_analysis_reference'
    if expected=='ok':
        assert result['meeting_id']==(old['meeting_id'] if fault=='legacy' else new['meeting_id'])
        assert result['checksum']==(old['case_file']['digest'] if fault=='legacy' else new['case_file']['digest'])
    assert len(reads)==2


def test_independent_source_reader_bounds_and_caches_failed_meeting_reads(monkeypatch):
    from services.consultation.client import ConsultationServiceClient
    calls=[]
    def unavailable(self,mid,**kw):
        calls.append(mid)
        assert kw['max_response_bytes']==1048576
        raise ValueError('owner_http_503')
    monkeypatch.setattr(ConsultationServiceClient,'get_meeting',unavailable)
    cache={}
    for n in range(8):
        for retry in range(2):
            with pytest.raises(ValueError,match='owner_http_503'):
                mo._source_meeting(f'mtg-{n}',TENANT,cache)
    with pytest.raises(ValueError,match='source_meeting_read_budget_exceeded'):
        mo._source_meeting('mtg-over-budget',TENANT,cache)
    assert len(calls)==8


@pytest.mark.parametrize('fault',['outage','owner','series'])
def test_note_source_ticket_failure_is_explicit_and_read_once_for_all_notes(monkeypatch,fault):
    refs=[{'kind':'research_note','artifact_id':f'local-note-{i}','checksum':f'digest-{i}'} for i in range(2)]
    raw={'tenant_id':TENANT,'ticket_id':'local-ticket','action_id':'local-ticket','owner':'persona-1',
         'revision':3,'action_state':'submitted','meeting_action':assignment()['meeting_action'],'evidence_refs':refs}
    detail_reads=[]
    def request(method,path,tenant,*args,**kwargs):
        assert method=='GET' and tenant==TENANT
        parsed=urllib.parse.urlsplit(path)
        if parsed.path==URL:
            states=urllib.parse.parse_qs(parsed.query)['action_state'][0]
            return {'data':[raw] if states=='submitted' else [],'page_info':{}}
        if parsed.path==URL+'/local-ticket':
            detail_reads.append(path)
            if fault=='outage':
                raise mo.MeetingOutputRoutingError('research_owner_http_503',status_code=503)
            detail=copy.deepcopy(raw)
            if fault=='owner': detail['owner']='unrelated-owner'
            else: detail['meeting_action']['subject_ref']='unrelated-series'
            return detail
        ref=next(r for r in refs if path.endswith('/'+r['artifact_id']))
        return {'note_id':ref['artifact_id'],'title':'Independent note','body':'Read note content remains available.',
                'source_refs':[{'kind':'meeting_case_item','artifact_id':'facts:pool@14'}],
                '_meeting_digest':ref['checksum'],'_meeting_binding':{'tenant_id':TENANT,'ticket_id':'local-ticket'}}
    monkeypatch.setattr(mo,'_action_request',request)
    observed=mo.read_meeting_actions({'tenant_id':TENANT,'meeting_id':'next-meeting','meeting_series':SERIES})
    assert len(detail_reads)==1 and len(observed['evidence'])==2
    expected={'outage':'research_owner_http_503','owner':'evidence_owner_mismatch',
              'series':'research_owner_missing_or_invalid_ticket_receipt'}[fault]
    assert all(r['source_status']=='unavailable' and r['reason']==expected
               and r['content']['body'] for r in observed['evidence'])
