"""Two-meeting loop against the REAL Research write owner (MEETING-ACTION-TWO-MEETING-PROOF-20261123).

Consultation's normal dispatch/read entry points talk to the real Research HTTP routes (TestClient bridged at the
HTTP transport) backed by a real PostgresJsonOwnerStore. Requires RESEARCH_MEETING_TEST_DSN (isolated database;
CI may use its provisioned DATABASE_URL) and is skipped otherwise: a skip is NOT a pass. This is component/integration
validation on local owners, not hosted acceptance.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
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
    sole_prior = _adopted("sole-prior", original["owner"], "persona", source_refs=[citation])
    mixed_prior = _adopted("mixed-prior", original["owner"], "persona", source_refs=["facts:source", citation])
    independent = _adopted("independent-work", original["owner"], "persona", source_refs=["facts:source"])
    review = {"action_id": tid, "decision": "return", "submitted_revision": submitted["revision"],
              "acceptance_criterion": original["meeting_action"]["acceptance_criterion"],
              "evidence_refs": submitted["evidence_refs"], "reason": "Add the missing baseline measurements."}
    actions, reviews, rejected = _validate_adopted_actions(
        {"actions": [collision, independent, sole_prior, mixed_prior], "action_reviews": [review]},
        meeting, {"facts:source", citation})
    assert [a["source_action_id"] for a in actions] == ["independent-work"]
    assert reviews == [review]
    assert rejected == [
        {"index": 0, "reason": "source_action_id_is_prior_ticket_use_action_reviews"},
        {
            "index": 2,
            "reason": "prior_submission_not_source_support",
            "source_action_id": "sole-prior",
            "valid_source_refs": [],
            "prior_work_refs": [citation],
        },
        {
            "index": 3,
            "reason": "prior_submission_not_source_support",
            "source_action_id": "mixed-prior",
            "valid_source_refs": [
                {"kind": "meeting_case_item", "artifact_id": "facts:source", "meeting_id": "mtg-chair-return"}
            ],
            "prior_work_refs": [citation],
        },
    ]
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


@pytest.mark.parametrize("legacy_cursor", [False, True])
def test_w51_to_w52_resubmission_v5_and_source_ref_executability_real_owner(
        world, tmp_path, monkeypatch, legacy_cursor):
    """Real Research owner: v1->v2->v3->v4, W51 empty submitted + next page -> v5 resubmit -> W52 reviews v5."""
    from services.consultation.meetings import _close_persona_meeting, _validate_adopted_actions
    from services.consultation.store import ConsultationStore
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    monkeypatch.setattr("services.consultation.meetings._write_meeting_memory", lambda **kw: ([], None))
    t_a, t_b = sorted([create(world, assignment(index="w51-a")), create(world, assignment(index="w51-b"))],
                      key=lambda t: t["ticket_id"])
    # Preserve real evidence-note idempotency conflict protection (409 on same key with different body).
    note_v1 = note(world, t_b, key="analysis-v1", body="Revision 1 baseline evidence")
    conflict = world[1].post("/api/research/notes", headers=headers("persona-1", ("persona",)), json={
        "meeting_ticket_id": t_b["ticket_id"], "idempotency_key": "analysis-v1",
        "title": "Comparison", "body": "Conflicting body for same key", "source_refs": ["source-X"]})
    assert conflict.status_code == 409 and "Conflicting evidence note replay" in conflict.text

    # Full owner revision path: v1 submit -> v2 return -> v3 submit -> v4 return.
    t_b_v1 = advance(command(world, t_b, "submit", key="submit-v1", evidence_refs=[note_v1]))
    assert t_b_v1["revision"] == 1 and t_b_v1["action_state"] == "submitted"
    t_b_v2 = advance(command(world, t_b_v1, "return", key="return-v2", actor="consultation-svc",
                             roles=("service",), reason="Add baseline", review_source="mtg-w49"))
    assert t_b_v2["revision"] == 2 and t_b_v2["action_state"] == "returned"
    note_v3 = note(world, t_b_v2, key="analysis-v3", body="Revision 3 follow-up evidence")
    t_b_v3 = advance(command(world, t_b_v2, "submit", key="submit-v3", evidence_refs=[note_v3]))
    assert t_b_v3["revision"] == 3 and t_b_v3["action_state"] == "submitted"
    t_b_v4 = advance(command(world, t_b_v3, "return", key="return-v4", actor="consultation-svc",
                             roles=("service",), reason="Add sensitivity comparison", review_source="mtg-w50"))
    assert t_b_v4["revision"] == 4 and t_b_v4["action_state"] == "returned"

    transport, calls = _bridge(world[1])
    store = ConsultationStore(str(tmp_path / "real-w51-w52"))
    w51 = {
        "tenant_id": TENANT, "meeting_id": "mtg-w51", "meeting_series": dict(SERIES),
        "created_at": "2026-12-17T10:03:55Z", "meeting_code": "MT-1", "meeting_type": "MT-1",
        "topic": "W51", "chair_persona_id": t_a["owner"], "trace_id": "w51",
        "participants": [{"persona_id": t_a["owner"], "trading": True, "role": "chair"}],
        "rounds": [], "synthesis": {"summary": "W51", "outcome": "completed_no_proposal", "proposals": []},
    }
    r51 = mo.read_meeting_actions(w51, transport=transport)
    assert r51["status"] == "ok"
    assert [i["action_id"] for i in r51["items"]] == [t_a["ticket_id"]]
    assert r51["pages"]["outstanding"]["has_more"] is True
    assert r51["pages"]["submitted"]["returned"] == 0
    assert r51["pages"]["submitted"]["has_more"] is False
    w51.update(prior_actions=r51["items"], prior_action_evidence=r51["evidence"],
               prior_actions_source={k: v for k, v in r51.items() if k not in {"items", "evidence"}})
    _close_persona_meeting(store=store, meeting=w51, spec={"cadence": "weekly"}, memory_url="unused")

    sched51 = store.get_meeting_schedule(TENANT, t_a["owner"], "MT-1", meeting_series=SERIES)
    scan_for_w52 = copy.deepcopy(sched51.get("action_review_scan") or {})
    assert scan_for_w52.get("completed_lanes") == []
    assert scan_for_w52.get("page_tokens", {}).get("outstanding")
    if legacy_cursor:
        scan_for_w52["completed_lanes"] = ["submitted", "reviewed"]

    # Resubmit the same ticket to v5 after W51 closed.
    note_v5 = note(world, t_b_v4, key="analysis-v5", body="Revision 5 complete comparison evidence")
    t_b_v5 = advance(command(world, t_b_v4, "submit", key="submit-v5", evidence_refs=[note_v5]))
    assert t_b_v5["ticket_id"] == t_b["ticket_id"]
    assert t_b_v5["revision"] == 5 and t_b_v5["action_state"] == "submitted"

    w52 = {
        "tenant_id": TENANT, "meeting_id": "mtg-w52", "meeting_series": dict(SERIES),
        "previous_action_review_at": sched51.get("action_review_watermark"),
        "action_review_scan": scan_for_w52,
        "case_file": {
            "case_file_id": "cf-w52", "digest": "c" * 64, "tenant_id": TENANT,
            "groups": {"facts": {"items": [{"item_id": "facts:pool-w52@1", "excerpt": "Pool fact"}]}},
        },
        "participant_action_capabilities": [{
            "persona_id": t_b["owner"], "status": "allowed",
            "can_receive_persona_action": True, "allowed_deliverables": ["research_note"],
        }],
    }
    r52 = mo.read_meeting_actions(w52, transport=transport)
    assert r52["status"] == "ok" and r52["scan"]["completed_lanes"] == []
    assert [(i["action_id"], i["state"], i["revision"], i["evidence_available"]) for i in r52["items"]] == [
        (t_b["ticket_id"], "submitted", 5, True)
    ]
    ev_v5 = [e for e in r52["evidence"] if e.get("artifact_id") == note_v5["artifact_id"]]
    assert len(ev_v5) == 1 and ev_v5[0]["status"] == "ok"
    assert ev_v5[0]["content"]["body"] == "Revision 5 complete comparison evidence"
    seen_note_ids = {e.get("artifact_id") for e in r52["evidence"]}
    assert note_v1["artifact_id"] not in seen_note_ids
    assert note_v3["artifact_id"] not in seen_note_ids

    w52.update(prior_actions=r52["items"], prior_action_evidence=r52["evidence"],
               prior_actions_source={k: v for k, v in r52.items() if k not in {"items", "evidence"}})
    # Reject old revisions (1, 3) and mismatched evidence ref on rev 5.
    for bad_review in (
        {"action_id": t_b["ticket_id"], "submitted_revision": 1, "decision": "accept",
         "reason": "Old v1", "evidence_refs": t_b_v1["evidence_refs"]},
        {"action_id": t_b["ticket_id"], "submitted_revision": 3, "decision": "accept",
         "reason": "Old v3", "evidence_refs": t_b_v3["evidence_refs"]},
        {"action_id": t_b["ticket_id"], "submitted_revision": 5, "decision": "accept",
         "reason": "Wrong note for v5", "evidence_refs": [{"artifact_id": note_v3["artifact_id"]}]},
    ):
        _, bad_reviews, bad_rej = _validate_adopted_actions({"action_reviews": [bad_review]}, w52, set())
        assert not bad_reviews and len(bad_rej) == 1

    # Reject mixed facts + meeting_action:{t_b} while preserving exact facts provenance.
    mixed_action = _adopted("mixed-w52", t_b["owner"], "persona",
                            source_refs=["facts:pool-w52@1", f"meeting_action:{t_b['ticket_id']}"])
    good_review = {
        "action_id": t_b["ticket_id"], "submitted_revision": 5, "decision": "accept",
        "reason": "Verified revision 5 comparison",
        "acceptance_criterion": t_b_v5["meeting_action"]["acceptance_criterion"],
        "evidence_refs": t_b_v5["evidence_refs"],
    }
    actions, reviews, rejected = _validate_adopted_actions(
        {"actions": [mixed_action], "action_reviews": [good_review]}, w52, {"facts:pool-w52@1"},
    )
    assert actions == [] and len(reviews) == 1 and reviews[0]["submitted_revision"] == 5
    assert rejected == [{
        "index": 0,
        "reason": "prior_submission_not_source_support",
        "source_action_id": "mixed-w52",
        "valid_source_refs": [{
            "kind": "meeting_case_item",
            "artifact_id": "facts:pool-w52@1",
            "meeting_id": "mtg-w52",
            "case_file_id": "cf-w52",
            "checksum": "c" * 64,
        }],
        "prior_work_refs": [f"meeting_action:{t_b['ticket_id']}"],
    }]

    # Freeze W52, dispatch review exactly once, and confirm retry sends zero duplicate PATCH/POST.
    w52.update(action_decision_frozen=True, synthesis={"actions": actions, "action_reviews": reviews})
    ledger = tmp_path / "w52-dispatch.json"
    calls_before = len(calls)
    first_rev, = mo.review_meeting_actions(w52, transport=transport, store_path=ledger)
    assert first_rev["status"] == "recorded"
    retry_rev, = mo.review_meeting_actions(json.loads(json.dumps(w52)), transport=transport, store_path=ledger)
    assert retry_rev == first_rev
    new_calls = calls[calls_before:]
    assert [c for c in new_calls if c[0] == "PATCH"] == [("PATCH", f"{URL}/{t_b['ticket_id']}")]
    assert [c for c in new_calls if c[0] == "POST"] == []
    accepted = advance(world[1].get(f"{URL}/{t_b['ticket_id']}", headers=headers()))
    assert (accepted["ticket_id"], accepted["revision"], accepted["action_state"]) == (
        t_b["ticket_id"], 6, "accepted"
    )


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


def _load_consultation_provider():
    import sys
    adapter_dir = str(Path(__file__).resolve().parents[2] / 'openclaw-gateway-adapter')
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    import consultation_provider as cp  # type: ignore[import-not-found]
    return cp


def _formal_archived_fixture_cases(archived_search_owner):
    provenance = archived_search_owner.provenance
    bundle_by_id = {r['source_id']: r['archived_bundle'] for r in provenance['owner_receipt']['rows']}
    out = []
    for case in provenance['prior_replay']['cases']:
        mid = case['meeting']
        persona = 'persona-6507750312870d03a241' if mid == 'mtg-c7bc36c4e4522551' else 'persona-2448c7053e33ea48da47'
        fixtures = [
            {
                'item_id': 'evidence:search_excerpt:' + c['record'],
                'group': 'evidence',
                'kind': 'search_excerpt',
                'source_owner': 'search',
                'source_id': c['record'],
                'evidence_bundle_id': bundle_by_id[c['record']],
                'excerpt': f"Controlled research evidence for the deployed owner chain. run_token=archived-{idx}",
                'subject_fields': {},
                'citations': [],
            }
            for idx, c in enumerate(case['checked'])
        ]
        out.append({'meeting_id': mid, 'persona': persona, 'fixtures': fixtures})
    return out


@pytest.mark.parametrize('case_idx', [0, 1, 2], ids=['mtg-4aa14e1dff8715bf', 'mtg-b6daec0bc86b1651', 'mtg-c7bc36c4e4522551'])
@pytest.mark.parametrize('entry', ['stored_resume', 'supplied_at_open'])
def test_formal_meeting_screens_archived_search_fixtures_at_rounds_and_chair_preserving_stored_digest(
    archived_search_owner, tmp_path, case_idx, entry,
):
    """Formal execute_persona_meeting screens saved/supplied Search citations before prompts and validation."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    cp = _load_consultation_provider()
    case_spec = _formal_archived_fixture_cases(archived_search_owner)[case_idx]
    fixtures = copy.deepcopy(case_spec['fixtures'])
    ordinary = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    supplied = [*fixtures, ordinary]
    cases = {'groups': {'evidence': {'status': 'ok', 'items': supplied}}}
    directory = {case_spec['persona']: {'status': 'active', 'strategy_family': 'momentum'}}
    args = {
        'meeting_id': case_spec['meeting_id'],
        'meeting_type': 'MT-2',
        'topic': 'Momentum case research follow-up',
        'subject_ref': 'persona:' + case_spec['persona'],
        'participants': [case_spec['persona'], 'persona-risk-officer'],
        'convened_by': {'kind': 'persona', 'id': case_spec['persona']},
        'iso_week': '2026-W49',
    }
    if entry == 'supplied_at_open':
        args['case_file'] = cases

    root = tmp_path / 'meetings'
    store = ConsultationStore(str(root))
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload=args,
        persona_directory=directory,
    )
    if entry == 'stored_resume':
        case = created['case_file']
        case['groups']['evidence'] = copy.deepcopy(cases['groups']['evidence'])
        bind = {k: v for k, v in case.items() if k not in ('case_file_id', 'digest')}
        digest = hashlib.sha256(
            json.dumps(bind, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str).encode()
        ).hexdigest()
        case.update(digest=digest, case_file_id='casefile-' + digest[:24])
        created['case_file_items'] = [
            r for r in created['case_file_items'] if r.get('source_owner') != 'search'
        ] + copy.deepcopy(supplied)
        created['opening_item_ids'] = sorted(r['item_id'] for r in created['case_file_items'])
        created.update(status='in_round', round=2)
        store.put_meeting(created)
        store = ConsultationStore(str(root))

    stored_case_before = copy.deepcopy(store.get_meeting(case_spec['meeting_id'])['case_file'])
    stored_items_before = copy.deepcopy(store.get_meeting(case_spec['meeting_id'])['case_file_items'])
    before_calls = len(archived_search_owner.calls)

    observed_requests = []
    prompt_observations = []

    class _SimulatedRestart(BaseException):
        """Interrupt execution before chair synthesis completes (simulating process restart)."""

    class _FormalProvider:
        def __init__(self, *, stop_at_chair=False):
            self.stop_at_chair = stop_at_chair

        def obtain(self, *, tenant_id, request, participant_scope):
            pid = request['participant']['persona_id']
            turn = cp._validate_meeting_turn(request, pid)
            payload = cp.ConsultationContributionRequest(
                tenant_id=tenant_id,
                request_id=case_spec['meeting_id'],
                request=request,
                required_output='qualified_contribution',
            )
            prompt = cp._meeting_persona_prompt(payload, pid, turn, [])
            ev_group = request['case_file']['groups']['evidence']
            fields = ev_group['items']
            bad_bodies = [r['source_id'] for r in fixtures if r['excerpt'] in prompt or r['source_id'] in prompt]
            ok_ordinary = any(
                r.get('source_id') == ordinary['source_id'] and r.get('excerpt') == ordinary['excerpt']
                for r in fields
            )
            observed_requests.append((participant_scope, cp._fingerprint(payload), copy.deepcopy(ev_group)))
            prompt_observations.append({
                'round': turn.get('round'),
                'scope': participant_scope,
                'fixture_leaks': len(bad_bodies),
                'ordinary_body': ok_ordinary,
                'evidence_status': ev_group.get('status'),
                'evidence_unavailable': ev_group.get('unavailable'),
            })
            if participant_scope.endswith(':synthesis'):
                if self.stop_at_chair:
                    raise _SimulatedRestart('simulated_restart_before_close')
                # Chair tries one proposal citing archived bare source_id (must be rejected)
                # and one proposal citing the eligible ordinary item (must be accepted).
                proposals = [
                    {
                        'proposal_id': 'prop-ordinary-ok',
                        'kind': 'research_demand',
                        'sponsor_persona_id': case_spec['persona'],
                        'citations': [ordinary['item_id']],
                        'payload': {'summary': 'Valid ordinary business evidence follow-up'},
                    }
                ]
                if fixtures:
                    proposals.append({
                        'proposal_id': 'prop-archived-bad-alias',
                        'kind': 'research_demand',
                        'sponsor_persona_id': case_spec['persona'],
                        'citations': [fixtures[0]['source_id']],
                        'payload': {'summary': 'Must reject archived bare source_id'},
                    })
                return SimpleNamespace(
                    tenant_id=tenant_id,
                    request_id=case_spec['meeting_id'],
                    participant_type='persona',
                    participant_ref=pid,
                    summary='Chair synthesis preserving ordinary evidence only',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'claims': [{'claim': 'Ordinary citation used', 'evidence_refs': [ordinary['item_id']]}],
                        'summary_evidence_refs': [ordinary['item_id']],
                        'synthesis': {
                            'summary': 'Chair synthesis preserving ordinary evidence only',
                            'outcome': 'proposals_issued',
                            'proposals': proposals,
                        },
                    },
                    evidence=[],
                )
            # In Round 1, persona 0 tries bare source_id alias (like hosted mtg-4aa14e1dff8715bf)
            # and persona 1 tries item_id (or ordinary on reopen control); in Round 2 both cite ordinary
            # while persona 0 tries sneaking a fixture alias inside summary_evidence_refs or proposals.
            if fixtures and turn.get('round') == 1:
                bad_ref = fixtures[0]['source_id'] if pid == case_spec['persona'] else fixtures[0]['item_id']
                return SimpleNamespace(
                    summary='Attempted archived fixture citation',
                    recommendation='request_more_research',
                    confidence=0.5,
                    event_content={
                        'stance': 'request_more_research',
                        'confidence': 0.5,
                        'citations': [bad_ref],
                        'claims': [{'claim': 'Archived check', 'evidence_refs': [bad_ref]}],
                    },
                    evidence=[],
                )
            if fixtures and turn.get('round') == 2 and pid == case_spec['persona']:
                return SimpleNamespace(
                    summary='Attempted proposal/summary citation sneak',
                    recommendation='request_more_research',
                    confidence=0.6,
                    event_content={
                        'stance': 'request_more_research',
                        'confidence': 0.6,
                        'citations': [ordinary['item_id']],
                        'summary_evidence_refs': [fixtures[0]['evidence_bundle_id']],
                        'claims': [{'claim': 'Ordinary claim', 'evidence_refs': [ordinary['item_id']]}],
                        'proposals': [{'kind': 'research_demand', 'citations': [fixtures[0]['source_id']]}],
                    },
                    evidence=[],
                )
            return SimpleNamespace(
                summary='Valid ordinary position',
                recommendation='approve',
                confidence=0.75,
                event_content={
                    'stance': 'approve',
                    'confidence': 0.75,
                    'citations': [ordinary['item_id']],
                    'summary_evidence_refs': [ordinary['item_id']],
                    'claims': [{'claim': 'Valid ordinary claim', 'evidence_refs': [ordinary['item_id']]}],
                },
                evidence=[{'id': ordinary['item_id'], 'evidence_type': 'meeting_evidence', 'link': 'artifact://ok'}],
            )

    # First run simulates an interruption right at chair synthesis to prove restart + prompt idempotency
    with pytest.raises(_SimulatedRestart, match='simulated_restart_before_close'):
        meetings.execute_persona_meeting(
            store=store,
            meeting_id=case_spec['meeting_id'],
            tenant_id=TENANT,
            provider=_FormalProvider(stop_at_chair=True),
        )
    first_run_fingerprints = [(scope, fp) for scope, fp, _ in observed_requests]
    first_run_calls = len(archived_search_owner.calls) - before_calls
    expected_unique = len(fixtures) + 1
    assert first_run_calls == expected_unique

    # Restart with a fresh store instance: prompts must be byte-identical (replay fence preserved)
    observed_requests.clear()
    prompt_observations.clear()
    restarted_store = ConsultationStore(str(root))
    completed = meetings.execute_persona_meeting(
        store=restarted_store,
        meeting_id=case_spec['meeting_id'],
        tenant_id=TENANT,
        provider=_FormalProvider(stop_at_chair=False),
    )
    second_run_fingerprints = [(scope, fp) for scope, fp, _ in observed_requests]
    assert second_run_fingerprints == first_run_fingerprints
    assert len(archived_search_owner.calls) - before_calls == expected_unique * 2

    assert prompt_observations and prompt_observations[-1]['round'] == 'synthesis'
    assert all(obs['fixture_leaks'] == 0 and obs['ordinary_body'] for obs in prompt_observations)
    if fixtures:
        assert all(
            obs['evidence_status'] == 'partial'
            and {'owner': 'search', 'reason': 'test_source_forbidden'} in (obs['evidence_unavailable'] or [])
            for obs in prompt_observations
        )
    else:
        assert all(obs['evidence_status'] == 'ok' for obs in prompt_observations)

    # Zero archived IDs or aliases admitted in round positions or chair synthesis proposals
    forbidden_aliases = {
        val
        for r in fixtures
        for val in (r['item_id'], r['source_id'], r['evidence_bundle_id'])
    }
    for rnd in completed['rounds']:
        for pos in rnd.get('positions') or []:
            assert not forbidden_aliases.intersection(pos.get('citations') or [])
    prop_ids = [p['proposal_id'] for p in completed['synthesis']['proposals']]
    assert prop_ids == ['prop-ordinary-ok']
    if fixtures:
        rej_ids = [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']]
        assert 'prop-archived-bad-alias' in rej_ids

    # Original stored case_file, digest, and case_file_items remain preserved verbatim
    saved = restarted_store.get_meeting(case_spec['meeting_id'])
    assert saved['case_file'] == stored_case_before
    assert saved['case_file']['digest'] == stored_case_before['digest']
    assert saved['case_file_items'] == stored_items_before
    assert not archived_search_owner.index_path.exists() or not archived_search_owner.index_path.read_text().strip()


@pytest.mark.parametrize('late_mode', ['mixed_valid_and_fixture', 'only_ineligible_fixture'])
def test_formal_meeting_screens_late_chair_search_evidence_at_round_three_and_synthesis(
    archived_search_owner, tmp_path, late_mode,
):
    """Late chair Search evidence recorded during rounds 1-2 is screened before round 3 and synthesis."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem
    from services.source_ingestion.connectors import SourceRecord

    cp = _load_consultation_provider()
    # Add a second legitimate ordinary news source for late chair evidence
    builder = EvidenceBundleBuilder(archived_search_owner.repo)
    late_text = 'Controlled research evidence for the deployed owner chain; late chair earnings update.'
    late_src = SourceRecord(
        source_id='source-ko-ordinary-late',
        connector_id='research-desk',
        source_type='news',
        title='Late ordinary earnings update',
        content_ref='note:ordinary-late',
        status='normalized',
        metadata={'tenant_id': TENANT, 'license_scope': 'internal', 'access_scope': ['research']},
    )
    late_evi = EvidenceItem(
        evidence_item_id='evi-ko-ordinary-late',
        source_id=late_src.source_id,
        item_type='text_chunk',
        content_ref='note:ordinary-late',
        citation_label='ko-ordinary-late',
        body=late_text,
        access_scope=['research'],
        metadata={'tenant_id': TENANT},
    )
    late_bundle = builder.build_bundle(
        source_records=[late_src],
        evidence_items=[late_evi],
        summary=late_text,
        created_by='research-desk',
        evidence_bundle_id='bundle-ordinary-late',
    )
    builder.build_knowledge_object(
        knowledge_object_id='ko-ordinary-late',
        source_record=late_src,
        evidence_item=late_evi,
        evidence_bundle=late_bundle,
        title=late_src.title,
        text=late_text,
        metadata={'connector_id': 'research-desk', 'content_ref': 'note:ordinary-late'},
    )

    opening_ordinary = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    late_fixture = {**copy.deepcopy(archived_search_owner.items[0]), 'group': 'evidence', 'excerpt': 'Late archived fixture excerpt.'}
    late_ordinary = {
        'item_id': 'evidence:search_excerpt:ko-ordinary-late',
        'group': 'evidence',
        'kind': 'search_excerpt',
        'source_owner': 'search',
        'source_id': 'ko-ordinary-late',
        'evidence_bundle_id': 'bundle-ordinary-late',
        'excerpt': late_text,
        'subject_fields': {},
    }

    store = ConsultationStore(str(tmp_path / 'meetings'))
    chair_id = 'persona-alpha'
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-late-{late_mode}',
            'meeting_type': 'MT-2',
            'topic': 'Late chair search evidence check',
            'subject_ref': f'persona:{chair_id}',
            'participants': [chair_id, 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': chair_id},
            'iso_week': '2026-W49',
            'case_file': {'groups': {'evidence': {'status': 'ok', 'items': [opening_ordinary]}}},
        },
        persona_directory={chair_id: {'status': 'active', 'strategy_family': 'momentum'}},
    )
    mid = created['meeting_id']
    before_calls = len(archived_search_owner.calls)
    late_recorded = False
    rounds_seen = []

    class _LateProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            nonlocal late_recorded
            pid = request['participant']['persona_id']
            turn = cp._validate_meeting_turn(request, pid)
            payload = cp.ConsultationContributionRequest(
                tenant_id=tenant_id, request_id=mid, request=request, required_output='qualified_contribution',
            )
            prompt = cp._meeting_persona_prompt(payload, pid, turn, [])
            rnd = turn.get('round')
            rounds_seen.append((rnd, pid))
            assert late_fixture['excerpt'] not in prompt
            assert late_fixture['source_id'] not in prompt
            if rnd in (1, 2):
                assert late_text not in prompt
                if rnd == 1 and not late_recorded:
                    late_recorded = True
                    items_to_add = [late_fixture, late_ordinary] if late_mode == 'mixed_valid_and_fixture' else [late_fixture]
                    meetings.record_chair_new_evidence(
                        store=store,
                        tenant_id=TENANT,
                        meeting_id=mid,
                        chair_persona_id=chair_id,
                        evidence_items=items_to_add,
                    )
                    # Swapping evidence_bundle_id on replay must conflict
                    if late_mode == 'mixed_valid_and_fixture':
                        with pytest.raises(meetings.MeetingRefusedError) as exc_info:
                            meetings.record_chair_new_evidence(
                                store=store,
                                tenant_id=TENANT,
                                meeting_id=mid,
                                chair_persona_id=chair_id,
                                evidence_items=[{**late_ordinary, 'evidence_bundle_id': 'bundle-swapped'}],
                            )
                        assert exc_info.value.reason == 'evidence_identity_conflict'
                return SimpleNamespace(
                    summary='Opening ordinary citation',
                    recommendation='approve',
                    confidence=0.7,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.7,
                        'citations': [opening_ordinary['item_id']],
                        'claims': [{'claim': 'Opening', 'evidence_refs': [opening_ordinary['item_id']]}],
                    },
                    evidence=[],
                )
            if rnd == 3:
                assert late_mode == 'mixed_valid_and_fixture'
                assert late_text in prompt
                assert [i['item_id'] for i in turn.get('new_evidence') or []] == [late_ordinary['item_id']]
                # Persona 0 cites bare source_id of valid late ordinary Search item;
                # Persona 1 attempts to cite withheld late fixture (must be rejected).
                chosen = late_ordinary['source_id'] if pid == chair_id else late_fixture['item_id']
                return SimpleNamespace(
                    summary='Round 3 late evidence check',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.8,
                        'citations': [chosen],
                        'claims': [{'claim': 'Round 3', 'evidence_refs': [chosen]}],
                    },
                    evidence=[],
                )
            # Chair synthesis
            ev_group = request['case_file']['groups']['evidence']
            assert {'owner': 'search', 'reason': 'test_source_forbidden'} in (ev_group.get('unavailable') or [])
            if late_mode == 'mixed_valid_and_fixture':
                assert late_text in prompt
                proposals = [
                    {
                        'proposal_id': 'prop-late-ordinary',
                        'kind': 'research_demand',
                        'sponsor_persona_id': chair_id,
                        'citations': [late_ordinary['source_id']],
                        'payload': {'summary': 'Valid late Search source'},
                    },
                    {
                        'proposal_id': 'prop-late-fixture',
                        'kind': 'research_demand',
                        'sponsor_persona_id': chair_id,
                        'citations': [late_fixture['source_id']],
                        'payload': {'summary': 'Invalid late fixture'},
                    },
                ]
            else:
                proposals = [
                    {
                        'proposal_id': 'prop-late-fixture',
                        'kind': 'research_demand',
                        'sponsor_persona_id': chair_id,
                        'citations': [late_fixture['item_id']],
                        'payload': {'summary': 'Invalid late fixture'},
                    }
                ]
            return SimpleNamespace(
                tenant_id=tenant_id,
                request_id=mid,
                participant_type='persona',
                participant_ref=pid,
                summary='Chair synthesis after late evidence',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'claims': [{'claim': 'Synthesis', 'evidence_refs': [opening_ordinary['item_id']]}],
                    'summary_evidence_refs': [opening_ordinary['item_id']],
                    'synthesis': {
                        'summary': 'Chair synthesis after late evidence',
                        'outcome': 'proposals_issued',
                        'proposals': proposals,
                    },
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store, meeting_id=mid, tenant_id=TENANT, provider=_LateProvider(),
    )
    if late_mode == 'mixed_valid_and_fixture':
        assert [r['round'] for r in completed['rounds']] == [1, 2, 3]
        # Round 3 accepted chair's valid bare source_id and rejected risk officer's withheld fixture
        assert [p['persona_id'] for p in completed['rounds'][2]['positions']] == [chair_id]
        assert completed['rounds'][2]['positions'][0]['citations'] == [late_ordinary['source_id']]
        assert [p['proposal_id'] for p in completed['synthesis']['proposals']] == ['prop-late-ordinary']
        assert [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']] == ['prop-late-fixture']
        # Shared search_cache: 1 opening + 2 late = 3 total point reads (no duplicate reads of opening)
        assert len(archived_search_owner.calls) - before_calls == 3
    else:
        assert [r['round'] for r in completed['rounds']] == [1, 2]
        assert completed['evidence_outcome']['status'] == 'not_used'
        assert completed['evidence_outcome']['reason'] == 'test_source_forbidden'
        assert completed['synthesis']['proposals'] == []
        assert [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']] == ['prop-late-fixture']
        assert len(archived_search_owner.calls) - before_calls == 2


@pytest.mark.parametrize(
    'fault,expected_reason',
    [
        ('http401', 'search_source_owner_http_401'),
        ('http403', 'search_source_owner_http_403'),
        ('http503', 'search_source_owner_http_503'),
        ('unconfigured', 'search_source_owner_unconfigured'),
        ('bundle_mismatch', 'search_source_bundle_mismatch'),
        ('missing_bundle', 'search_source_identity_unavailable'),
        ('deleted', 'search_source_not_accessible'),
        ('foreign_tenant', 'meeting_source_scope_mismatch'),
        ('private_item', 'private_source_forbidden'),
    ],
)
def test_formal_meeting_handles_search_denial_outage_unconfigured_and_preserves_independent_facts(
    archived_search_owner, monkeypatch, tmp_path, fault, expected_reason,
):
    """Denied/unavailable/unconfigured/swapped Search sources fail closed without leaking secrets or breaking facts."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    ordinary = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    non_search_fact = {
        'item_id': 'facts:strategy_pool:persona-alpha@8',
        'group': 'facts',
        'kind': 'strategy_pool',
        'source_owner': 'persona',
        'source_id': 'persona-alpha@8',
        'excerpt': 'Independent pool snapshot fact survives Search denial.',
        'subject_fields': {},
    }
    # Even if the Search item carries a secondary citation naming the non-Search fact,
    # withholding the Search item must never block the legitimate non-Search fact.
    ordinary['citations'] = [non_search_fact['item_id']]

    if fault.startswith('http'):
        archived_search_owner.faults['http'] = int(fault[4:])
    elif fault == 'unconfigured':
        monkeypatch.delenv('PANTHEON_SEARCH_SERVICE_TOKEN', raising=False)
    elif fault == 'bundle_mismatch':
        ordinary['evidence_bundle_id'] = 'bundle-wrong'
    elif fault == 'missing_bundle':
        ordinary.pop('evidence_bundle_id', None)
    elif fault == 'deleted':
        ordinary['source_id'] = 'ko-deleted-upstream'
        ordinary['item_id'] = 'evidence:search_excerpt:ko-deleted-upstream'
    elif fault == 'foreign_tenant':
        ordinary['tenant_id'] = 'tenant-foreign'
    elif fault == 'private_item':
        ordinary['visibility'] = 'private'

    store = ConsultationStore(str(tmp_path / 'meetings'))
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-fault-{fault}',
            'meeting_type': 'MT-2',
            'topic': 'Fault resilience check',
            'subject_ref': 'persona:persona-alpha',
            'participants': ['persona-alpha', 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': 'persona-alpha'},
            'iso_week': '2026-W49',
            'case_file': {
                'groups': {
                    'facts': {'status': 'ok', 'items': [non_search_fact]},
                    'evidence': {'status': 'ok', 'items': [ordinary]},
                }
            },
        },
        persona_directory={'persona-alpha': {'status': 'active', 'strategy_family': 'momentum'}},
    )

    seen_evidence_groups = []

    class _FaultProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            ev_group = request['case_file']['groups']['evidence']
            fact_ids = [i['item_id'] for i in request['case_file']['groups']['facts']['items']]
            assert non_search_fact['item_id'] in fact_ids
            assert ev_group['items'] == []
            assert ev_group['status'] == 'unavailable'
            assert {'owner': 'search', 'reason': expected_reason} in ev_group['unavailable']
            serialized = json.dumps(ev_group)
            assert 'private upstream body' not in serialized
            assert 'scoped search refusal' not in serialized
            assert 'Bearer ' not in serialized
            seen_evidence_groups.append(ev_group)
            if participant_scope.endswith(':synthesis'):
                return SimpleNamespace(
                    tenant_id=tenant_id,
                    request_id=created['meeting_id'],
                    participant_type='persona',
                    participant_ref=request['participant']['persona_id'],
                    summary='Completed with independent fact only',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'claims': [{'claim': 'Fact only', 'evidence_refs': [non_search_fact['item_id']]}],
                        'summary_evidence_refs': [non_search_fact['item_id']],
                        'synthesis': {
                            'summary': 'Completed with independent fact only',
                            'outcome': 'completed_no_proposal',
                            'proposals': [],
                        },
                    },
                    evidence=[],
                )
            return SimpleNamespace(
                summary='Cited independent fact',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'stance': 'approve',
                    'confidence': 0.8,
                    'citations': [non_search_fact['item_id']],
                    'claims': [{'claim': 'Fact', 'evidence_refs': [non_search_fact['item_id']]}],
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store, meeting_id=created['meeting_id'], tenant_id=TENANT, provider=_FaultProvider(),
    )
    assert len(seen_evidence_groups) == 5  # 2 rounds x 2 participants + 1 chair
    assert completed['status'] == 'closed'
    assert all(len(r['positions']) == 2 for r in completed['rounds'])


def test_formal_search_screening_respects_64_read_budget_and_sanitizes_prior_position_proposals(
    archived_search_owner,
):
    """Shared 64-read budget caps formal screening and anonymise_round_positions strips disallowed proposal citations."""
    from services.consultation import meetings

    items = [
        {
            'item_id': f'evidence:search_excerpt:ko-budget-{i}',
            'group': 'evidence',
            'kind': 'search_excerpt',
            'source_owner': 'search',
            'source_id': f'ko-budget-{i}',
            'evidence_bundle_id': f'bundle-budget-{i}',
            'excerpt': f'Budget excerpt {i}',
            'subject_fields': {},
        }
        for i in range(66)
    ]
    before = len(archived_search_owner.calls)
    screened_case, screened_items, _elig, blocked, reasons = meetings._screen_formal_case_for_prompts(
        case_file={'groups': {'evidence': {'status': 'ok', 'items': items}}},
        case_file_items=items,
        meeting={'meeting_id': 'mtg-budget', 'tenant_id': TENANT, 'chair_persona_id': 'persona-alpha'},
        tenant_id=TENANT,
        search_cache={},
        env=archived_search_owner.env,
    )
    assert len(archived_search_owner.calls) - before == 64
    assert screened_items == []
    assert screened_case['groups']['evidence']['items'] == []
    assert 'search_source_read_budget_exceeded' in reasons
    assert 'ko-budget-65' in blocked

    anon = meetings.anonymise_round_positions(
        [
            {
                'role': 'chair',
                'style': 'momentum',
                'stance': 'approve',
                'confidence': 0.8,
                'citations': ['facts:ok', 'ko-evi-04275e27f59d0886-15f6d52a7ec6'],
                'proposals': [
                    {
                        'kind': 'research_demand',
                        'sponsor_persona_id': 'persona-alpha',
                        'citations': ['facts:ok', 'ko-evi-04275e27f59d0886-15f6d52a7ec6'],
                    }
                ],
            }
        ],
        allowed_case_ids={'facts:ok'},
    )
    assert anon[0]['citations'] == ['facts:ok']
    assert anon[0]['proposals'][0]['citations'] == ['facts:ok']
    assert 'sponsor_persona_id' not in anon[0]['proposals'][0]


@pytest.mark.parametrize(
    'sample,expected_public,expected_delivered,expected_search_calls',
    [
        ('ordinary_search', 'eligible', True, 1),
        ('search_with_only_source_id', 'meeting_source_content_missing', False, 0),
        ('search_with_only_item_id', 'meeting_source_content_missing', False, 0),
        ('search_with_blank_excerpt', 'meeting_source_content_missing', False, 0),
        ('research_note', 'eligible', True, 0),
        ('research_note_with_bundle', 'eligible', True, 0),
        ('legacy_search_source_kind', 'eligible', True, 1),
        ('legacy_search_kind_default_owner', 'eligible', True, 1),
        ('legacy_search_item_prefix_default_owner', 'eligible', True, 1),
        ('legacy_search_fixture_source_kind', 'test_source_forbidden', False, 1),
        ('ambiguous_duplicate_id', 'meeting_source_not_resolved', False, 0),
    ],
)
def test_formal_and_public_meeting_reader_share_one_consolidated_source_policy(
    archived_search_owner,
    tmp_path,
    sample,
    expected_public,
    expected_delivered,
    expected_search_calls,
):
    """Formal opening/late screening and public_meeting_source agree on content, owner, aliases, and ambiguity."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    ordinary = copy.deepcopy(archived_search_owner.items[-1])
    fixture = copy.deepcopy(archived_search_owner.items[0])
    note_body = 'The estimated momentum signal and its universe-matched comparison use the same period.'

    if sample == 'ordinary_search':
        ev_items = [{**ordinary, 'group': 'evidence'}]
    elif sample == 'search_with_only_source_id':
        ev_items = [{**ordinary, 'group': 'evidence', 'excerpt': ordinary['source_id']}]
    elif sample == 'search_with_only_item_id':
        ev_items = [{**ordinary, 'group': 'evidence', 'excerpt': ordinary['item_id']}]
    elif sample == 'search_with_blank_excerpt':
        ev_items = [{**ordinary, 'group': 'evidence', 'excerpt': '   '}]
    elif sample == 'research_note':
        ev_items = [{
            'group': 'evidence',
            'kind': 'research_note',
            'source_owner': 'research',
            'source_id': 'note-momentum-baseline-comparison',
            'item_id': 'evidence:research_note:note-momentum-baseline-comparison',
            'excerpt': note_body,
            'subject_fields': {},
        }]
    elif sample == 'research_note_with_bundle':
        ev_items = [{
            'group': 'evidence',
            'kind': 'research_note',
            'source_owner': 'research',
            'source_id': 'note-momentum-baseline-comparison',
            'item_id': 'evidence:research_note:note-momentum-baseline-comparison',
            'excerpt': note_body,
            'evidence_bundle_id': ordinary['evidence_bundle_id'],
            'subject_fields': {},
        }]
    elif sample == 'legacy_search_source_kind':
        ev_items = [{
            'group': 'evidence',
            'kind': 'evidence_ref',
            'source_kind': 'search_excerpt',
            'source_owner': 'consultation',
            'source_id': ordinary['source_id'],
            'item_id': 'evidence:legacy_ref:ordinary-1',
            'evidence_bundle_id': ordinary['evidence_bundle_id'],
            'excerpt': ordinary['excerpt'],
            'subject_fields': {},
        }]
    elif sample == 'legacy_search_kind_default_owner':
        ev_items = [{
            'group': 'evidence',
            'kind': 'search_excerpt',
            'source_owner': 'consultation',
            'source_id': ordinary['source_id'],
            'item_id': 'evidence:legacy_kind:ordinary-2',
            'evidence_bundle_id': ordinary['evidence_bundle_id'],
            'excerpt': ordinary['excerpt'],
            'subject_fields': {},
        }]
    elif sample == 'legacy_search_item_prefix_default_owner':
        ev_items = [{
            'group': 'evidence',
            'kind': 'evidence_ref',
            'source_owner': 'consultation',
            'source_id': ordinary['source_id'],
            'item_id': ordinary['item_id'],
            'evidence_bundle_id': ordinary['evidence_bundle_id'],
            'excerpt': ordinary['excerpt'],
            'subject_fields': {},
        }]
    elif sample == 'legacy_search_fixture_source_kind':
        ev_items = [{
            'group': 'evidence',
            'kind': 'evidence_ref',
            'source_kind': 'search_excerpt',
            'source_owner': 'consultation',
            'source_id': fixture['source_id'],
            'item_id': 'evidence:legacy_ref:fixture-1',
            'evidence_bundle_id': fixture['evidence_bundle_id'],
            'excerpt': fixture['excerpt'],
            'subject_fields': {},
        }]
    elif sample == 'ambiguous_duplicate_id':
        ev_items = [
            {**ordinary, 'group': 'evidence'},
            {**ordinary, 'group': 'evidence', 'excerpt': 'Second conflicting excerpt under same item_id.'},
        ]
    else:
        raise AssertionError(sample)

    target = ev_items[0]
    store = ConsultationStore(str(tmp_path / 'meetings'))
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-parity-{sample}',
            'meeting_type': 'MT-2',
            'topic': 'Single consolidated public source policy check',
            'subject_ref': 'persona:persona-alpha',
            'participants': ['persona-alpha', 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': 'persona-alpha'},
            'iso_week': '2026-W49',
            'case_file': {'groups': {'evidence': {'status': 'ok', 'items': copy.deepcopy(ev_items)}}},
        },
        persona_directory={'persona-alpha': {'status': 'active', 'strategy_family': 'momentum'}},
    )
    stored = store.get_meeting(created['meeting_id'])
    if sample == 'ambiguous_duplicate_id':
        # convene_persona_meeting deduplicates within a supplied group; simulate a stored
        # legacy/corrupted case_file containing two conflicting entries with the same item_id.
        stored['case_file']['groups']['evidence']['items'] = copy.deepcopy(ev_items)
        store.put_meeting(stored)
        stored = store.get_meeting(created['meeting_id'])
    original_digest = stored['case_file']['digest']

    try:
        resolved = mo.public_meeting_source(stored, target['item_id'], TENANT, env=archived_search_owner.env)
        public_outcome = 'eligible' if resolved['artifact_id'] == target['item_id'] else 'wrong_item'
    except ValueError as exc:
        public_outcome = str(exc)
    assert public_outcome == expected_public

    before_formal_calls = len(archived_search_owner.calls)
    observed_turns = []

    class _ParityProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            ev_grp = request['case_file']['groups']['evidence']
            visible = any(
                row.get('item_id') == target['item_id'] and row.get('excerpt') == target['excerpt']
                for row in (ev_grp.get('items') or [])
            )
            observed_turns.append({
                'scope': participant_scope,
                'delivered': visible,
                'unavailable': ev_grp.get('unavailable') or [],
            })
            fact_id = request['case_file']['groups']['facts']['items'][0]['item_id']
            chosen = [target['item_id']] if visible else [fact_id]
            if participant_scope.endswith(':synthesis'):
                return SimpleNamespace(
                    tenant_id=tenant_id,
                    request_id=created['meeting_id'],
                    participant_type='persona',
                    participant_ref=request['participant']['persona_id'],
                    summary='Parity synthesis',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'claims': [{'claim': 'Synthesis check', 'evidence_refs': chosen}],
                        'summary_evidence_refs': chosen,
                        'synthesis': {
                            'summary': 'Parity synthesis',
                            'outcome': 'completed_no_proposal',
                            'proposals': [],
                        },
                    },
                    evidence=[],
                )
            return SimpleNamespace(
                summary='Parity round position',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'stance': 'approve',
                    'confidence': 0.8,
                    'citations': chosen,
                    'claims': [{'claim': 'Round check', 'evidence_refs': chosen}],
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store,
        meeting_id=created['meeting_id'],
        tenant_id=TENANT,
        provider=_ParityProvider(),
    )
    assert completed['status'] == 'closed'
    assert completed['case_file']['digest'] == original_digest
    assert len(observed_turns) == 5
    assert all(turn['delivered'] is expected_delivered for turn in observed_turns)
    if not expected_delivered:
        assert all(
            any(u.get('reason') == expected_public for u in turn['unavailable'])
            for turn in observed_turns
        )
    cited_count = sum(
        target['item_id'] in (pos.get('citations') or [])
        for rec in completed['rounds']
        for pos in rec['positions']
    )
    assert cited_count == (4 if expected_delivered else 0)
    assert len(archived_search_owner.calls) - before_formal_calls == expected_search_calls


@pytest.mark.parametrize('late_sample', ['search_with_only_id', 'research_note_with_bundle'])
def test_formal_late_chair_evidence_reuses_consolidated_public_source_policy(
    archived_search_owner,
    tmp_path,
    late_sample,
):
    """Late chair evidence applies the same content and explicit-owner rules as opening and public_meeting_source."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    ordinary = copy.deepcopy(archived_search_owner.items[-1])
    if late_sample == 'search_with_only_id':
        late_item = {**ordinary, 'excerpt': ordinary['source_id']}
        expected_round3 = False
    else:
        late_item = {
            'item_id': 'evidence:research_note:note-late-benchmark',
            'kind': 'research_note',
            'source_owner': 'research',
            'source_id': 'note-late-benchmark',
            'excerpt': 'Late persisted Research note carrying its analysed bundle id.',
            'evidence_bundle_id': ordinary['evidence_bundle_id'],
            'subject_fields': {},
        }
        expected_round3 = True

    store = ConsultationStore(str(tmp_path / 'meetings'))
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-late-parity-{late_sample}',
            'meeting_type': 'MT-2',
            'topic': 'Late chair parity check',
            'subject_ref': 'persona:persona-alpha',
            'participants': ['persona-alpha', 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': 'persona-alpha'},
            'iso_week': '2026-W49',
        },
        persona_directory={'persona-alpha': {'status': 'active', 'strategy_family': 'momentum'}},
    )
    mid = created['meeting_id']
    posted = []
    seen_rounds = []
    before_calls = len(archived_search_owner.calls)

    class _LateParityProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            rnd = request['meeting']['round']
            ev_items = request['case_file']['groups']['evidence'].get('items') or []
            visible = any(row.get('item_id') == late_item['item_id'] for row in ev_items)
            seen_rounds.append((rnd, visible))
            if rnd == 2 and not posted:
                meetings.record_chair_new_evidence(
                    store=store,
                    tenant_id=TENANT,
                    meeting_id=mid,
                    chair_persona_id='persona-alpha',
                    evidence_items=[late_item],
                )
                posted.append(True)
            fact_id = request['case_file']['groups']['facts']['items'][0]['item_id']
            chosen = [late_item['item_id']] if visible else [fact_id]
            if participant_scope.endswith(':synthesis'):
                return SimpleNamespace(
                    tenant_id=tenant_id,
                    request_id=mid,
                    participant_type='persona',
                    participant_ref=request['participant']['persona_id'],
                    summary='Late parity synthesis',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'claims': [{'claim': 'Synthesis', 'evidence_refs': chosen}],
                        'summary_evidence_refs': chosen,
                        'synthesis': {
                            'summary': 'Late parity synthesis',
                            'outcome': 'completed_no_proposal',
                            'proposals': [],
                        },
                    },
                    evidence=[],
                )
            return SimpleNamespace(
                summary='Late parity position',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'stance': 'approve',
                    'confidence': 0.8,
                    'citations': chosen,
                    'claims': [{'claim': 'Round', 'evidence_refs': chosen}],
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store,
        meeting_id=mid,
        tenant_id=TENANT,
        provider=_LateParityProvider(),
    )
    assert completed['status'] == 'closed'
    assert len(archived_search_owner.calls) - before_calls == 0
    if expected_round3:
        assert [r['round'] for r in completed['rounds']] == [1, 2, 3]
        assert any(rnd == 3 and vis for rnd, vis in seen_rounds)
        assert seen_rounds[-1] == ('synthesis', True)
        assert mo.public_meeting_source(completed, late_item['item_id'], TENANT)['artifact_id'] == late_item['item_id']
    else:
        assert [r['round'] for r in completed['rounds']] == [1, 2]
        assert all(not vis for _, vis in seen_rounds)
        assert (completed.get('evidence_outcome') or {}).get('reason') == 'meeting_source_content_missing'
        with pytest.raises(ValueError, match='^meeting_source_content_missing$'):
            mo.public_meeting_source(completed, late_item['item_id'], TENANT)


@pytest.mark.parametrize('mode', ['supplied_at_open', 'stored_resume'])
def test_formal_secondary_references_cannot_reauthorize_denied_source_opening_and_stored_resume(
    archived_search_owner,
    tmp_path,
    mode,
):
    """Eligible items carrying secondary cited_refs/citations to a denied source never re-authorize or expose it."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore

    cp = _load_consultation_provider()
    denied = {
        **copy.deepcopy(archived_search_owner.items[0]),
        'group': 'evidence',
        'excerpt': 'Denied archived fixture excerpt body.',
    }
    eligible = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    independent_fact = {
        'item_id': 'facts:strategy_pool:persona-alpha@8',
        'group': 'facts',
        'kind': 'strategy_pool',
        'source_owner': 'persona',
        'source_id': 'persona-alpha@8',
        'excerpt': 'Independent pool fact survives even when cited by a denied Search item.',
        'subject_fields': {},
    }
    # Eligible item carries secondary refs pointing to the separately denied Search fixture
    # (string IDs + mapping refs) alongside a legitimate independent primary fact.
    eligible['cited_refs'] = [denied['item_id'], denied['source_id'], independent_fact['item_id']]
    eligible['citations'] = [
        denied['item_id'],
        {'artifact_id': denied['item_id']},
        {'evidence_bundle_id': denied['evidence_bundle_id']},
        independent_fact['item_id'],
    ]
    # Denied item's secondary refs naming independent primary items must not block those items.
    denied['citations'] = [independent_fact['item_id'], eligible['item_id']]

    store = ConsultationStore(str(tmp_path / 'meetings'))
    chair_id = 'persona-alpha'
    case_payload = {
        'groups': {
            'facts': {'status': 'ok', 'items': [copy.deepcopy(independent_fact)]},
            'evidence': {'status': 'ok', 'items': [copy.deepcopy(denied), copy.deepcopy(eligible)]},
        }
    }
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-sec-alias-{mode}',
            'meeting_type': 'MT-2',
            'topic': 'Secondary alias cannot reauthorize denied source',
            'subject_ref': f'persona:{chair_id}',
            'participants': [chair_id, 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': chair_id},
            'iso_week': '2026-W49',
            **({'case_file': case_payload} if mode == 'supplied_at_open' else {}),
        },
        persona_directory={chair_id: {'status': 'active', 'strategy_family': 'momentum'}},
    )
    mid = created['meeting_id']
    if mode == 'stored_resume':
        stored = store.get_meeting(mid)
        stored['case_file']['groups']['facts']['items'] = [copy.deepcopy(independent_fact)]
        stored['case_file']['groups']['evidence']['status'] = 'ok'
        stored['case_file']['groups']['evidence']['items'] = [copy.deepcopy(denied), copy.deepcopy(eligible)]
        stored['case_file']['items'] = [
            copy.deepcopy(independent_fact),
            copy.deepcopy(denied),
            copy.deepcopy(eligible),
        ]
        stored['case_file_items'] = [
            copy.deepcopy(independent_fact),
            copy.deepcopy(denied),
            copy.deepcopy(eligible),
        ]
        store.put_meeting(stored)

    stored_before = store.get_meeting(mid)
    original_digest = stored_before['case_file']['digest']
    with pytest.raises(ValueError, match='^test_source_forbidden$'):
        mo.public_meeting_source(stored_before, denied['item_id'], TENANT, env=archived_search_owner.env)
    assert (
        mo.public_meeting_source(stored_before, eligible['item_id'], TENANT, env=archived_search_owner.env)[
            'artifact_id'
        ]
        == eligible['item_id']
    )

    prompts_checked = 0

    class _SecondaryAliasProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            nonlocal prompts_checked
            pid = request['participant']['persona_id']
            turn = cp._validate_meeting_turn(request, pid)
            payload = cp.ConsultationContributionRequest(
                tenant_id=tenant_id,
                request_id=mid,
                request=request,
                required_output='qualified_contribution',
            )
            prompt = cp._meeting_persona_prompt(payload, pid, turn, [])
            prompts_checked += 1

            # Denied source and all its primary aliases must never leak into any prompt.
            assert denied['item_id'] not in prompt
            assert denied['source_id'] not in prompt
            assert denied['evidence_bundle_id'] not in prompt
            assert denied['excerpt'] not in prompt
            # Legitimate independent primary items remain visible and their non-blocked refs survive.
            assert eligible['item_id'] in prompt
            assert eligible['excerpt'] in prompt
            assert independent_fact['item_id'] in prompt
            ev_items = request['case_file']['groups']['evidence']['items']
            assert [i['item_id'] for i in ev_items] == [eligible['item_id']]
            assert ev_items[0]['cited_refs'] == [independent_fact['item_id']]
            assert ev_items[0]['citations'] == [independent_fact['item_id']]

            if participant_scope.endswith(':synthesis'):
                return SimpleNamespace(
                    tenant_id=tenant_id,
                    request_id=mid,
                    participant_type='persona',
                    participant_ref=pid,
                    summary='Synthesis after secondary alias stripping',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'claims': [{'claim': 'Valid only', 'evidence_refs': [eligible['item_id']]}],
                        'summary_evidence_refs': [eligible['item_id']],
                        'synthesis': {
                            'summary': 'Synthesis after secondary alias stripping',
                            'outcome': 'proposals_issued',
                            'proposals': [
                                {
                                    'proposal_id': 'prop-denied-item-id',
                                    'kind': 'research_demand',
                                    'sponsor_persona_id': chair_id,
                                    'citations': [denied['item_id']],
                                    'payload': {'summary': 'Must be rejected'},
                                },
                                {
                                    'proposal_id': 'prop-denied-source-id',
                                    'kind': 'research_demand',
                                    'sponsor_persona_id': chair_id,
                                    'citations': [denied['source_id']],
                                    'payload': {'summary': 'Must be rejected'},
                                },
                                {
                                    'proposal_id': 'prop-valid-primary',
                                    'kind': 'research_demand',
                                    'sponsor_persona_id': chair_id,
                                    'citations': [eligible['item_id'], independent_fact['item_id']],
                                    'payload': {'summary': 'Legitimate primary citations'},
                                },
                            ],
                        },
                    },
                    evidence=[],
                )

            rnd = turn['round']
            if pid == chair_id:
                bad_ref = denied['item_id'] if rnd == 1 else denied['source_id']
                return SimpleNamespace(
                    summary='Attempting denied secondary citation',
                    recommendation='approve',
                    confidence=0.7,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.7,
                        'citations': [bad_ref],
                        'claims': [{'claim': 'Denied claim', 'evidence_refs': [bad_ref]}],
                    },
                    evidence=[],
                )
            return SimpleNamespace(
                summary='Valid primary citations',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'stance': 'approve',
                    'confidence': 0.8,
                    'citations': [eligible['item_id'], independent_fact['item_id']],
                    'claims': [{'claim': 'Valid claim', 'evidence_refs': [eligible['item_id']]}],
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store,
        meeting_id=mid,
        tenant_id=TENANT,
        provider=_SecondaryAliasProvider(),
    )
    assert completed['status'] == 'closed'
    assert completed['synthesis']['outcome'] == 'proposals_issued'
    assert prompts_checked == 5
    assert completed['case_file']['digest'] == original_digest
    # Every attempt to cite the denied source across Rounds 1-2 is rejected.
    assert len(completed['rejected_positions']) == 2
    assert all(
        denied['item_id'] not in (pos.get('citations') or [])
        and denied['source_id'] not in (pos.get('citations') or [])
        for rec in completed['rounds']
        for pos in rec['positions']
    )
    assert all(len(rec['positions']) == 1 for rec in completed['rounds'])
    assert [p['proposal_id'] for p in completed['synthesis']['proposals']] == ['prop-valid-primary']
    assert [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']] == [
        'prop-denied-item-id',
        'prop-denied-source-id',
    ]
    # Stored historical record remains unmutated.
    stored_ev_items = completed['case_file']['groups']['evidence']['items']
    stored_elig = next(i for i in stored_ev_items if i['item_id'] == eligible['item_id'])
    assert denied['item_id'] in stored_elig['cited_refs']


@pytest.mark.parametrize(
    'late_case',
    [
        'late_eligible_refs_opening_denied',
        'late_eligible_refs_late_denied',
        'opening_eligible_refs_late_denied_only',
    ],
)
def test_formal_secondary_references_cannot_reauthorize_denied_source_late_chair(
    archived_search_owner,
    tmp_path,
    late_case,
):
    """Late chair evidence cannot re-authorize denied opening/late sources via secondary refs or leak them to prompts."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem
    from services.source_ingestion.connectors import SourceRecord

    cp = _load_consultation_provider()
    builder = EvidenceBundleBuilder(archived_search_owner.repo)
    late_text = 'Legitimate late research note update for secondary-alias regression.'
    late_src = SourceRecord(
        source_id='source-ko-ordinary-late-alias',
        connector_id='research-desk',
        source_type='news',
        title='Late ordinary earnings update (alias test)',
        content_ref='note:ordinary-late-alias',
        status='normalized',
        metadata={'tenant_id': TENANT, 'license_scope': 'internal', 'access_scope': ['research']},
    )
    late_evi = EvidenceItem(
        evidence_item_id='evi-ko-ordinary-late-alias',
        source_id=late_src.source_id,
        item_type='text_chunk',
        content_ref='note:ordinary-late-alias',
        citation_label='ko-ordinary-late-alias',
        body=late_text,
        access_scope=['research'],
        metadata={'tenant_id': TENANT},
    )
    late_bundle = builder.build_bundle(
        source_records=[late_src],
        evidence_items=[late_evi],
        summary=late_text,
        created_by='research-desk',
        evidence_bundle_id='bundle-ordinary-late-alias',
    )
    builder.build_knowledge_object(
        knowledge_object_id='ko-ordinary-late-alias',
        source_record=late_src,
        evidence_item=late_evi,
        evidence_bundle=late_bundle,
        title=late_src.title,
        text=late_text,
        metadata={'connector_id': 'research-desk', 'content_ref': 'note:ordinary-late-alias'},
    )

    denied = {
        **copy.deepcopy(archived_search_owner.items[0]),
        'group': 'evidence',
        'excerpt': 'Denied archived late fixture excerpt body.',
    }
    opening_eligible = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    independent_fact = {
        'item_id': 'facts:strategy_pool:persona-alpha@8',
        'group': 'facts',
        'kind': 'strategy_pool',
        'source_owner': 'persona',
        'source_id': 'persona-alpha@8',
        'excerpt': 'Independent opening fact preserved across late chair screening.',
        'subject_fields': {},
    }
    late_eligible = {
        'item_id': 'evidence:search_excerpt:ko-ordinary-late-alias',
        'group': 'evidence',
        'kind': 'search_excerpt',
        'source_owner': 'search',
        'source_id': 'ko-ordinary-late-alias',
        'evidence_bundle_id': 'bundle-ordinary-late-alias',
        'excerpt': late_text,
        'cited_refs': [denied['item_id'], denied['source_id'], independent_fact['item_id']],
        'citations': [denied['item_id'], {'evidence_bundle_id': denied['evidence_bundle_id']}],
        'subject_fields': {},
    }

    if late_case == 'late_eligible_refs_opening_denied':
        opening_eligible['cited_refs'] = [denied['item_id'], independent_fact['item_id']]
        opening_ev = [copy.deepcopy(denied), copy.deepcopy(opening_eligible)]
        initial_new_evidence = [copy.deepcopy(late_eligible)]
    elif late_case == 'late_eligible_refs_late_denied':
        denied['citations'] = [independent_fact['item_id'], late_eligible['item_id']]
        opening_ev = [copy.deepcopy(opening_eligible)]
        initial_new_evidence = [copy.deepcopy(denied), copy.deepcopy(late_eligible)]
    else:
        opening_eligible['cited_refs'] = [denied['item_id'], independent_fact['item_id']]
        opening_ev = [copy.deepcopy(opening_eligible)]
        initial_new_evidence = []

    store = ConsultationStore(str(tmp_path / 'meetings'))
    chair_id = 'persona-alpha'
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-late-sec-alias-{late_case}',
            'meeting_type': 'MT-2',
            'topic': 'Late chair secondary alias screening check',
            'subject_ref': f'persona:{chair_id}',
            'participants': [chair_id, 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': chair_id},
            'iso_week': '2026-W49',
            'case_file': {
                'groups': {
                    'facts': {'status': 'ok', 'items': [copy.deepcopy(independent_fact)]},
                    'evidence': {'status': 'ok', 'items': opening_ev},
                }
            },
            **({'new_evidence': initial_new_evidence} if initial_new_evidence else {}),
        },
        persona_directory={chair_id: {'status': 'active', 'strategy_family': 'momentum'}},
    )
    mid = created['meeting_id']
    posted_late_only = False
    r3_and_synth_prompts = 0

    class _LateAliasProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            nonlocal posted_late_only, r3_and_synth_prompts
            pid = request['participant']['persona_id']
            turn = cp._validate_meeting_turn(request, pid)
            payload = cp.ConsultationContributionRequest(
                tenant_id=tenant_id,
                request_id=mid,
                request=request,
                required_output='qualified_contribution',
            )
            prompt = cp._meeting_persona_prompt(payload, pid, turn, [])
            rnd = turn.get('round')

            if late_case == 'opening_eligible_refs_late_denied_only' and rnd == 2 and not posted_late_only:
                posted_late_only = True
                meetings.record_chair_new_evidence(
                    store=store,
                    tenant_id=TENANT,
                    meeting_id=mid,
                    chair_persona_id=chair_id,
                    evidence_items=[denied],
                )

            if rnd in (1, 2):
                if late_case == 'late_eligible_refs_opening_denied':
                    assert denied['item_id'] not in prompt
                    assert denied['source_id'] not in prompt
                    assert denied['evidence_bundle_id'] not in prompt
                return SimpleNamespace(
                    summary='Opening valid citation',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.8,
                        'citations': [opening_eligible['item_id'], independent_fact['item_id']],
                        'claims': [{'claim': 'Opening', 'evidence_refs': [opening_eligible['item_id']]}],
                    },
                    evidence=[],
                )

            r3_and_synth_prompts += 1
            # In Round 3 and Chair Synthesis, denied IDs must never appear anywhere in prompt,
            # neither in case_file nor in meeting.new_evidence.
            assert denied['item_id'] not in prompt
            assert denied['source_id'] not in prompt
            assert denied['evidence_bundle_id'] not in prompt
            assert denied['excerpt'] not in prompt
            assert independent_fact['item_id'] in prompt

            if rnd == 3:
                assert late_case != 'opening_eligible_refs_late_denied_only'
                assert late_eligible['item_id'] in prompt
                r3_ne = turn.get('new_evidence') or []
                assert [i['item_id'] for i in r3_ne] == [late_eligible['item_id']]
                assert r3_ne[0]['cited_refs'] == [independent_fact['item_id']]
                assert r3_ne[0]['citations'] == []
                chosen = [denied['item_id']] if pid == chair_id else [late_eligible['item_id'], independent_fact['item_id']]
                return SimpleNamespace(
                    summary='Round 3 late alias test',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.8,
                        'citations': chosen,
                        'claims': [{'claim': 'Round 3', 'evidence_refs': chosen}],
                    },
                    evidence=[],
                )

            # Chair synthesis
            valid_cite = (
                opening_eligible['item_id']
                if late_case == 'opening_eligible_refs_late_denied_only'
                else late_eligible['source_id']
            )
            return SimpleNamespace(
                tenant_id=tenant_id,
                request_id=mid,
                participant_type='persona',
                participant_ref=pid,
                summary='Late chair secondary alias synthesis',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'claims': [{'claim': 'Synth', 'evidence_refs': [valid_cite]}],
                    'summary_evidence_refs': [valid_cite],
                    'synthesis': {
                        'summary': 'Late chair secondary alias synthesis',
                        'outcome': 'proposals_issued',
                        'proposals': [
                            {
                                'proposal_id': 'prop-denied',
                                'kind': 'research_demand',
                                'sponsor_persona_id': chair_id,
                                'citations': [denied['item_id']],
                                'payload': {'summary': 'Denied late ref'},
                            },
                            {
                                'proposal_id': 'prop-valid',
                                'kind': 'research_demand',
                                'sponsor_persona_id': chair_id,
                                'citations': [valid_cite, independent_fact['item_id']],
                                'payload': {'summary': 'Valid primary ref'},
                            },
                        ],
                    },
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store,
        meeting_id=mid,
        tenant_id=TENANT,
        provider=_LateAliasProvider(),
    )
    assert completed['status'] == 'closed'
    assert completed['synthesis']['outcome'] == 'proposals_issued'
    assert [p['proposal_id'] for p in completed['synthesis']['proposals']] == ['prop-valid']
    assert [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']] == ['prop-denied']
    if late_case == 'opening_eligible_refs_late_denied_only':
        assert [r['round'] for r in completed['rounds']] == [1, 2]
        assert r3_and_synth_prompts == 1
        assert (completed.get('evidence_outcome') or {}).get('status') == 'not_used'
        assert (completed.get('evidence_outcome') or {}).get('reason') == 'test_source_forbidden'
    else:
        assert [r['round'] for r in completed['rounds']] == [1, 2, 3]
        assert r3_and_synth_prompts == 3
        assert [p['persona_id'] for p in completed['rounds'][2]['positions']] == ['persona-risk-officer']
        assert len(completed['rejected_positions']) == 1
        assert completed['rejected_positions'][0]['round'] == 3


def test_formal_transient_round_projection_filters_citations_claims_proposals_without_mutating_history():
    """Transient round-position projection strips blocked structured refs while preserving immutable history and legit refs."""
    from services.consultation import meetings

    denied_item_id = 'evidence:search_excerpt:ko-evi-04275e27f59d0886-15f6d52a7ec6'
    denied_source_id = 'ko-evi-04275e27f59d0886-15f6d52a7ec6'
    denied_bundle_id = 'bundle-denied-1'
    legit_id = 'facts:strategy_pool:persona-alpha@8'
    blocked = {denied_item_id, denied_source_id, denied_bundle_id}

    raw_rounds = [
        {
            'round': 1,
            'positions': [
                {
                    'label': 'role:chair|style:momentum#1',
                    'persona_id': 'persona-alpha',
                    'role': 'chair',
                    'style': 'momentum',
                    'stance': 'approve',
                    'confidence': 0.8,
                    'citations': [denied_item_id, legit_id],
                    'summary_evidence_refs': [denied_source_id, legit_id],
                    'accepted': [denied_item_id, 'baseline_case_facts'],
                    'disputed': [denied_source_id, 'valuation_risk'],
                    'claims': [
                        {'claim': 'Denied-only claim', 'evidence_refs': [denied_item_id]},
                        {'claim': 'Mixed claim', 'evidence_refs': [denied_source_id, legit_id]},
                        {'claim': 'Legit claim', 'evidence_refs': [legit_id]},
                    ],
                    'proposals': [
                        {
                            'proposal_id': 'prop-denied-only',
                            'kind': 'research_demand',
                            'sponsor_persona_id': 'persona-alpha',
                            'citations': [denied_item_id],
                            'target_id': denied_source_id,
                            'payload': {'citations': [denied_item_id], 'source_id': denied_source_id},
                        },
                        {
                            'proposal_id': 'prop-target-only-denied',
                            'kind': 'research_demand',
                            'sponsor_persona_id': 'persona-alpha',
                            'target_id': denied_bundle_id,
                            'payload': {'summary': 'Target was denied'},
                        },
                        {
                            'proposal_id': 'prop-mixed',
                            'kind': 'research_demand',
                            'sponsor_persona_id': 'persona-alpha',
                            'citations': [denied_item_id, legit_id],
                            'target_id': denied_source_id,
                            'payload': {
                                'summary': 'Keep valid half',
                                'citations': [denied_source_id, legit_id],
                                'evidence_bundle_id': denied_bundle_id,
                            },
                        },
                        {
                            'proposal_id': 'prop-legit',
                            'kind': 'research_demand',
                            'sponsor_persona_id': 'persona-alpha',
                            'citations': [legit_id],
                            'payload': {'summary': 'Independent legit'},
                        },
                    ],
                },
                {
                    'label': 'role:risk_reviewer|style:cautious#2',
                    'persona_id': 'persona-risk-officer',
                    'role': 'risk_reviewer',
                    'style': 'cautious',
                    'stance': 'caution',
                    'confidence': 0.6,
                    'citations': [denied_item_id],
                    'proposals': [],
                },
            ],
        }
    ]
    snapshot = copy.deepcopy(raw_rounds)

    projected = meetings._filter_rounds_for_prompt(raw_rounds, blocked)
    assert raw_rounds == snapshot  # immutable history preserved

    pos0 = projected[0]['positions'][0]
    assert pos0['citations'] == [legit_id]
    assert pos0['summary_evidence_refs'] == [legit_id]
    assert pos0['accepted'] == ['baseline_case_facts']
    assert pos0['disputed'] == ['valuation_risk']
    assert [c['claim'] for c in pos0['claims']] == ['Mixed claim', 'Legit claim']
    assert pos0['claims'][0]['evidence_refs'] == [legit_id]
    assert [p['proposal_id'] for p in pos0['proposals']] == ['prop-mixed', 'prop-legit']
    assert pos0['proposals'][0]['citations'] == [legit_id]
    assert 'target_id' not in pos0['proposals'][0]
    assert pos0['proposals'][0]['payload'] == {'summary': 'Keep valid half', 'citations': [legit_id]}
    assert projected[0]['positions'][1]['citations'] == []

    # anonymise_round_positions drops all-blocked citations without fabricating a default citation,
    # strips blocked proposals/fields, and preserves private-preread fallback when not blocked.
    anon = meetings.anonymise_round_positions(
        [
            raw_rounds[0]['positions'][0],
            raw_rounds[0]['positions'][1],
            {
                'role': 'red_team',
                'style': 'skeptic',
                'stance': 'challenge',
                'confidence': 0.5,
                'citations': ['preread:persona-red:1'],
                'proposals': [],
            },
        ],
        allowed_case_ids={legit_id},
        blocked_aliases=blocked,
    )
    assert raw_rounds == snapshot
    assert anon[0]['citations'] == [legit_id]
    assert [p['proposal_id'] for p in anon[0]['proposals']] == ['prop-mixed', 'prop-legit']
    assert 'sponsor_persona_id' not in anon[0]['proposals'][0]
    assert 'target_id' not in anon[0]['proposals'][0]
    assert anon[1]['citations'] == []
    assert anon[2]['citations'] == [legit_id]


@pytest.mark.parametrize(
    'scenario',
    [
        'skipped_r3_late_denied_prior_positions',
        'mixed_late_evidence_prior_positions',
    ],
)
def test_formal_late_denied_prior_round_positions_do_not_reenter_later_prompts(
    archived_search_owner,
    tmp_path,
    scenario,
):
    """Late-denied source aliases cited in accepted R1/R2 positions never re-enter R3 or chair prompts."""
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.consultation.store import ConsultationStore
    from services.consultation.workflow_state import WorkflowStateStore
    from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem
    from services.source_ingestion.connectors import SourceRecord

    cp = _load_consultation_provider()
    builder = EvidenceBundleBuilder(archived_search_owner.repo)
    late_text = 'Legitimate late research update for prior-position filtering regression.'
    late_src = SourceRecord(
        source_id='source-ko-ordinary-late-prior-pos',
        connector_id='research-desk',
        source_type='news',
        title='Late ordinary update (prior position filter)',
        content_ref='note:ordinary-late-prior-pos',
        status='normalized',
        metadata={'tenant_id': TENANT, 'license_scope': 'internal', 'access_scope': ['research']},
    )
    late_evi = EvidenceItem(
        evidence_item_id='evi-ko-ordinary-late-prior-pos',
        source_id=late_src.source_id,
        item_type='text_chunk',
        content_ref='note:ordinary-late-prior-pos',
        citation_label='ko-ordinary-late-prior-pos',
        body=late_text,
        access_scope=['research'],
        metadata={'tenant_id': TENANT},
    )
    late_bundle = builder.build_bundle(
        source_records=[late_src],
        evidence_items=[late_evi],
        summary=late_text,
        created_by='research-desk',
        evidence_bundle_id='bundle-ordinary-late-prior-pos',
    )
    builder.build_knowledge_object(
        knowledge_object_id='ko-ordinary-late-prior-pos',
        source_record=late_src,
        evidence_item=late_evi,
        evidence_bundle=late_bundle,
        title=late_src.title,
        text=late_text,
        metadata={'connector_id': 'research-desk', 'content_ref': 'note:ordinary-late-prior-pos'},
    )

    denied = {
        **copy.deepcopy(archived_search_owner.items[0]),
        'group': 'evidence',
        'excerpt': 'Denied archived late fixture excerpt body for prior-position regression.',
    }
    opening_eligible = {**copy.deepcopy(archived_search_owner.items[-1]), 'group': 'evidence'}
    independent_fact = {
        'item_id': 'facts:strategy_pool:persona-alpha@8',
        'group': 'facts',
        'kind': 'strategy_pool',
        'source_owner': 'persona',
        'source_id': 'persona-alpha@8',
        'excerpt': 'Independent opening fact preserved across late denial.',
        'subject_fields': {},
    }
    late_eligible = {
        'item_id': 'evidence:search_excerpt:ko-ordinary-late-prior-pos',
        'group': 'evidence',
        'kind': 'search_excerpt',
        'source_owner': 'search',
        'source_id': 'ko-ordinary-late-prior-pos',
        'evidence_bundle_id': 'bundle-ordinary-late-prior-pos',
        'excerpt': late_text,
        'cited_refs': [denied['item_id'], denied['source_id'], independent_fact['item_id']],
        'citations': [denied['item_id'], {'evidence_bundle_id': denied['evidence_bundle_id']}],
        'subject_fields': {},
    }
    denied['citations'] = [independent_fact['item_id'], late_eligible['item_id']]
    opening_eligible['cited_refs'] = [denied['item_id'], independent_fact['item_id']]

    store = ConsultationStore(str(tmp_path / 'meetings'))
    chair_id = 'persona-alpha'
    created, _ = meetings.convene_persona_meeting(
        store=store,
        workflow_state=WorkflowStateStore(tmp_path / 'wf.sqlite'),
        tenant_id=TENANT,
        payload={
            'meeting_id': f'mtg-late-prior-pos-{scenario}',
            'meeting_type': 'MT-2',
            'topic': 'Late denial prior-position projection regression',
            'subject_ref': f'persona:{chair_id}',
            'participants': [chair_id, 'persona-risk-officer'],
            'convened_by': {'kind': 'persona', 'id': chair_id},
            'iso_week': '2026-W49',
            'case_file': {
                'groups': {
                    'facts': {'status': 'ok', 'items': [copy.deepcopy(independent_fact)]},
                    'evidence': {'status': 'ok', 'items': [copy.deepcopy(opening_eligible)]},
                }
            },
        },
        persona_directory={chair_id: {'status': 'active', 'strategy_family': 'momentum'}},
    )
    mid = created['meeting_id']
    original_digest = created['case_file']['digest']
    posted_late = False
    post_denial_prompts = 0

    class _LatePriorPositionProvider:
        def obtain(self, *, tenant_id, request, participant_scope):
            nonlocal posted_late, post_denial_prompts
            pid = request['participant']['persona_id']
            turn = cp._validate_meeting_turn(request, pid)
            payload = cp.ConsultationContributionRequest(
                tenant_id=tenant_id,
                request_id=mid,
                request=request,
                required_output='qualified_contribution',
            )
            prompt = cp._meeting_persona_prompt(payload, pid, turn, [])
            rnd = turn.get('round')

            if rnd == 2 and not posted_late:
                posted_late = True
                late_batch = (
                    [denied]
                    if scenario == 'skipped_r3_late_denied_prior_positions'
                    else [denied, late_eligible]
                )
                meetings.record_chair_new_evidence(
                    store=store,
                    tenant_id=TENANT,
                    meeting_id=mid,
                    chair_persona_id=chair_id,
                    evidence_items=late_batch,
                )

            if rnd in (1, 2):
                # Cite the unscreened secondary alias during R1/R2 before late chair screening runs.
                if scenario == 'mixed_late_evidence_prior_positions' and pid == chair_id:
                    round_cits = [denied['item_id']]
                    round_props = [
                        {
                            'proposal_id': f'prop-r{rnd}-denied-only',
                            'kind': 'research_demand',
                            'sponsor_persona_id': chair_id,
                            'citations': [denied['item_id']],
                            'target_id': denied['source_id'],
                            'payload': {'citations': [denied['item_id']], 'source_id': denied['source_id']},
                        }
                    ]
                else:
                    round_cits = [denied['item_id'], independent_fact['item_id']]
                    round_props = [
                        {
                            'proposal_id': f'prop-r{rnd}-denied-only',
                            'kind': 'research_demand',
                            'sponsor_persona_id': chair_id,
                            'citations': [denied['item_id']],
                            'target_id': denied['source_id'],
                            'payload': {'citations': [denied['item_id']]},
                        },
                        {
                            'proposal_id': f'prop-r{rnd}-mixed',
                            'kind': 'research_demand',
                            'sponsor_persona_id': chair_id,
                            'citations': [denied['item_id'], independent_fact['item_id']],
                            'target_id': denied['source_id'],
                            'payload': {
                                'summary': 'Keep valid ref',
                                'citations': [denied['item_id'], independent_fact['item_id']],
                            },
                        },
                        {
                            'proposal_id': f'prop-r{rnd}-legit',
                            'kind': 'research_demand',
                            'sponsor_persona_id': chair_id,
                            'citations': [independent_fact['item_id']],
                            'payload': {'summary': 'Independent legit'},
                        },
                    ]
                return SimpleNamespace(
                    summary='Round position before late denial',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.8,
                        'citations': round_cits,
                        'claims': [{'claim': 'Opening claim', 'evidence_refs': round_cits}],
                        'proposals': round_props,
                    },
                    evidence=[],
                )

            post_denial_prompts += 1
            # After authoritative late denial, denied aliases/body must never appear in R3 or Chair prompts.
            assert denied['item_id'] not in prompt
            assert denied['source_id'] not in prompt
            assert denied['evidence_bundle_id'] not in prompt
            assert denied['excerpt'] not in prompt
            assert independent_fact['item_id'] in prompt
            assert opening_eligible['item_id'] in prompt

            if rnd == 3:
                assert scenario == 'mixed_late_evidence_prior_positions'
                assert late_eligible['item_id'] in prompt
                prior_r2 = turn.get('prior_round_positions') or []
                assert len(prior_r2) == 2
                assert prior_r2[0]['citations'] == []
                assert prior_r2[0]['proposals'] == []
                assert prior_r2[1]['citations'] == [independent_fact['item_id']]
                assert [p['proposal_id'] for p in prior_r2[1]['proposals']] == [
                    'prop-r2-mixed',
                    'prop-r2-legit',
                ]
                assert prior_r2[1]['proposals'][0]['citations'] == [independent_fact['item_id']]
                chosen = (
                    [denied['item_id']]
                    if pid == chair_id
                    else [late_eligible['item_id'], independent_fact['item_id']]
                )
                return SimpleNamespace(
                    summary='Round 3 position',
                    recommendation='approve',
                    confidence=0.8,
                    event_content={
                        'stance': 'approve',
                        'confidence': 0.8,
                        'citations': chosen,
                        'claims': [{'claim': 'Round 3 claim', 'evidence_refs': chosen}],
                    },
                    evidence=[],
                )

            # Chair Synthesis: verify transient meeting.rounds projection has no denied citations/proposals.
            synth_rounds = turn.get('rounds') or []
            if scenario == 'skipped_r3_late_denied_prior_positions':
                assert [r['round'] for r in synth_rounds] == [1, 2]
                for rec in synth_rounds:
                    for pos in rec['positions']:
                        assert pos['citations'] == [independent_fact['item_id']]
                        assert [p['proposal_id'] for p in pos['proposals']] == [
                            f"prop-r{rec['round']}-mixed",
                            f"prop-r{rec['round']}-legit",
                        ]
                        assert pos['proposals'][0]['citations'] == [independent_fact['item_id']]
                        assert 'target_id' not in pos['proposals'][0]
                valid_cite = opening_eligible['item_id']
            else:
                assert [r['round'] for r in synth_rounds] == [1, 2, 3]
                assert late_eligible['item_id'] in prompt
                for rec in synth_rounds[:2]:
                    assert rec['positions'][0]['citations'] == []
                    assert rec['positions'][0]['proposals'] == []
                    assert rec['positions'][1]['citations'] == [independent_fact['item_id']]
                    assert [p['proposal_id'] for p in rec['positions'][1]['proposals']] == [
                        f"prop-r{rec['round']}-mixed",
                        f"prop-r{rec['round']}-legit",
                    ]
                assert synth_rounds[2]['positions'][0]['citations'] == [
                    late_eligible['item_id'],
                    independent_fact['item_id'],
                ]
                valid_cite = late_eligible['source_id']

            return SimpleNamespace(
                tenant_id=tenant_id,
                request_id=mid,
                participant_type='persona',
                participant_ref=pid,
                summary='Post-denial synthesis',
                recommendation='approve',
                confidence=0.8,
                event_content={
                    'claims': [{'claim': 'Synth', 'evidence_refs': [valid_cite]}],
                    'summary_evidence_refs': [valid_cite],
                    'synthesis': {
                        'summary': 'Post-denial synthesis',
                        'outcome': 'proposals_issued',
                        'proposals': [
                            {
                                'proposal_id': 'prop-denied',
                                'kind': 'research_demand',
                                'sponsor_persona_id': chair_id,
                                'citations': [denied['item_id']],
                                'payload': {'summary': 'Denied late ref'},
                            },
                            {
                                'proposal_id': 'prop-valid',
                                'kind': 'research_demand',
                                'sponsor_persona_id': chair_id,
                                'citations': [valid_cite, independent_fact['item_id']],
                                'payload': {'summary': 'Valid primary ref'},
                            },
                        ],
                    },
                },
                evidence=[],
            )

    completed = meetings.execute_persona_meeting(
        store=store,
        meeting_id=mid,
        tenant_id=TENANT,
        provider=_LatePriorPositionProvider(),
    )
    assert completed['status'] == 'closed'
    assert completed['synthesis']['outcome'] == 'proposals_issued'
    assert [p['proposal_id'] for p in completed['synthesis']['proposals']] == ['prop-valid']
    assert [p['proposal_id'] for p in completed['synthesis']['rejected_proposals']] == ['prop-denied']
    assert completed['case_file']['digest'] == original_digest
    # Immutable stored case_file and R1/R2 history remain intact.
    stored_ev = completed['case_file']['groups']['evidence']['items']
    assert denied['item_id'] in stored_ev[0]['cited_refs']
    stored_r12_denied_cits = [
        c
        for rec in completed['rounds'][:2]
        for pos in rec['positions']
        for c in pos.get('citations', [])
        if c == denied['item_id']
    ]
    assert len(stored_r12_denied_cits) == 4
    assert any(
        p.get('proposal_id') == 'prop-r1-denied-only'
        for p in completed['rounds'][0]['positions'][0].get('proposals', [])
    )
    if scenario == 'skipped_r3_late_denied_prior_positions':
        assert [r['round'] for r in completed['rounds']] == [1, 2]
        assert post_denial_prompts == 1
        assert (completed.get('evidence_outcome') or {}).get('status') == 'not_used'
        assert (completed.get('evidence_outcome') or {}).get('reason') == 'test_source_forbidden'
    else:
        assert [r['round'] for r in completed['rounds']] == [1, 2, 3]
        assert post_denial_prompts == 3
        assert [p['persona_id'] for p in completed['rounds'][2]['positions']] == ['persona-risk-officer']
        assert len(completed['rejected_positions']) == 1
        assert completed['rejected_positions'][0]['round'] == 3


def test_wait_deadline_is_capped_and_unchanged_poll_is_noop_write() -> None:
    from datetime import datetime, timedelta, timezone

    from services.consultation import meetings as m

    far = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    resolved = datetime.fromisoformat(m._resolve_wait_deadline({"deadline_at": far}).replace("Z", "+00:00"))
    assert resolved <= datetime.now(timezone.utc) + timedelta(seconds=m.MAX_WAIT_DEADLINE_SECONDS + 5)
    near = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    kept = datetime.fromisoformat(m._resolve_wait_deadline({"deadline_at": near}).replace("Z", "+00:00"))
    assert abs((kept - datetime.fromisoformat(near)).total_seconds()) < 1


def test_waiting_poll_ignores_unrelated_chair_evidence_and_returns_stored_record() -> None:
    from unittest import mock
    from datetime import datetime, timedelta, timezone

    from services.consultation import meetings as m

    deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    stored = {
        "meeting_id": "mtg-wait", "tenant_id": "t1", "status": "waiting_for_evidence",
        "meeting_type": "persona_meeting", "meeting_code": "persona_meeting", "topic": "x",
        "chair_persona_id": "chair", "participants": [],
        "new_evidence": [{"item_id": "earlier-chair-evidence"}],
        "wait_state": {"status": "waiting", "ticket_id": "tk-1", "deadline_at": deadline, "resumed_once": False},
    }

    class Store:
        puts = 0

        def get_meeting(self, _mid):
            import copy
            return copy.deepcopy(stored)

        def put_meeting(self, _meeting):
            Store.puts += 1

    with mock.patch.object(m, "resolve_meeting_type_spec", return_value={"meeting_type": "persona_meeting"}), \
         mock.patch.object(m, "load_meeting_catalogue", return_value={}), \
         mock.patch("services.consultation.meeting_outputs.read_same_meeting_waited_ticket",
                    return_value={"status": "pending"}):
        result = m.execute_persona_meeting(store=Store(), meeting_id="mtg-wait", tenant_id="t1", provider=object())
    assert result == stored
    assert result["wait_state"]["status"] == "waiting"
    assert Store.puts == 0


def test_http_proxy_detects_unchanged_wait_poll_so_executor_skips_sync(monkeypatch):
    from services.consultation import workflow_executor as we

    detail = {"meeting_id": "mtg-wait", "status": "waiting_for_evidence",
              "execution_state": {"attempt_count": 1, "updated_at": "t1"}}
    monkeypatch.setattr(we, "_api_get", lambda *_a, **_k: copy.deepcopy(detail))
    proxy = we._HttpMeetingStoreProxy(object(), "mtg-wait", "trace")  # type: ignore[arg-type]
    meeting = proxy.get_meeting("mtg-wait")
    assert proxy.unchanged_since_load(meeting)  # volatile execution_state alone never forces a /sync
    meeting["status"] = "round_2"
    assert not proxy.unchanged_since_load(meeting)


def test_round2_wait_assignment_requires_real_visible_source_refs_and_never_invents():
    """The formal Round-2 prompt now asks for source_refs; the owner validator requires them."""
    from services.consultation import meetings as meetings_mod
    meeting = {"tenant_id": TENANT, "meeting_series": dict(SERIES),
               "participant_action_capabilities": [{
                   "persona_id": "persona-1", "status": "allowed", "can_receive_persona_action": True,
                   "allowed_deliverables": ["research_note"]}]}
    base = _adopted("wait-r2-x", "persona-1", "persona")
    visible = {"facts:gap-evidence"}
    spec = {k: v for k, v in base.items() if k != "source_refs"}
    ok, _r, rej = meetings_mod._validate_adopted_actions(
        {"actions": [{**spec, "source_refs": ["facts:gap-evidence"]}]}, meeting, visible)
    assert len(ok) == 1 and not rej
    # Omitted refs (the pre-fix prompt shape) and invented refs are both refused.
    for refs in (None, [], ["facts:invented"]):
        item = dict(spec) if refs is None else {**spec, "source_refs": refs}
        ok, _r, rej = meetings_mod._validate_adopted_actions({"actions": [item]}, meeting, visible)
        assert not ok and rej[0]["reason"] == "invalid_action_source_refs"


def test_evidence_omitted_reviewed_ticket_preserves_watermark_real_owner(world, tmp_path, monkeypatch):
    """Real PG16 Research owner: long prose omits prose before refs; genuine missing/oversized holds watermark."""
    from datetime import datetime, timedelta, timezone
    from services.consultation.meetings import _close_persona_meeting
    from services.consultation.store import ConsultationStore

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    monkeypatch.setattr("services.consultation.meetings._write_meeting_memory", lambda **kw: ([], None))
    transport, _calls = _bridge(world[1])

    def _run_series(
        *,
        series_name: str,
        reason: str,
        add_second_page_accepted: bool = False,
        criterion: str | None = None,
        notes_count: int = 1,
    ):
        series = {"meeting_type": "MT-1", "subject_ref": series_name}

        def _assign(index: str, *, override_criterion: str | None = None) -> dict:
            payload = assignment(index=index, subject=series_name)
            payload["meeting_action"]["meeting_id"] = f"mtg-origin-{series_name}"
            if override_criterion is not None:
                payload["meeting_action"]["acceptance_criterion"] = override_criterion
            return payload

        def _submit_and_accept(ticket: dict, tag: str, accept_reason: str, count: int):
            refs = [
                note(
                    world,
                    ticket,
                    key=f"{series_name}-note-{tag}-{i}",
                    body="Baseline note body for watermark test",
                )
                for i in range(count)
            ]
            sub = advance(command(world, ticket, "submit", key=f"{series_name}-sub-{tag}", evidence_refs=refs))
            done = advance(command(
                world, sub, "accept", actor="consultation-svc", roles=("service",),
                key=f"{series_name}-acc-cmd-{tag}", reason=accept_reason, review_source=f"mtg-prev-{tag}",
            ))
            return refs, sub, done

        open_1 = create(world, _assign(f"{series_name}-open-1"))
        create(world, _assign(f"{series_name}-open-2"))
        note_ids_by_tag: dict[str, list[str]] = {}
        accepted_records: dict[str, dict] = {}
        sub_records: dict[str, dict] = {}
        if add_second_page_accepted:
            create(world, _assign(f"{series_name}-open-3"))
            acc_1, acc_2 = sorted(
                [
                    create(world, _assign(f"{series_name}-acc-1", override_criterion=criterion)),
                    create(world, _assign(f"{series_name}-acc-2")),
                ],
                key=lambda t: t["ticket_id"],
            )
            refs_1, sub_1, done_1 = _submit_and_accept(acc_1, "1", reason, notes_count)
            refs_2, sub_2, done_2 = _submit_and_accept(acc_2, "2", "驗" * 8, 1)
            note_ids_by_tag["1"] = [r["artifact_id"] for r in refs_1]
            note_ids_by_tag["2"] = [r["artifact_id"] for r in refs_2]
            accepted_records["1"], accepted_records["2"] = done_1, done_2
            sub_records["1"], sub_records["2"] = sub_1, sub_2
            updated_dt = max(
                datetime.fromisoformat(done_1["updated_at"].replace("Z", "+00:00")),
                datetime.fromisoformat(done_2["updated_at"].replace("Z", "+00:00")),
            )
        else:
            acc_1 = create(world, _assign(f"{series_name}-acc-1", override_criterion=criterion))
            refs_1, sub_1, done_1 = _submit_and_accept(acc_1, "1", reason, notes_count)
            note_ids_by_tag["1"] = [r["artifact_id"] for r in refs_1]
            accepted_records["1"] = done_1
            sub_records["1"] = sub_1
            updated_dt = datetime.fromisoformat(done_1["updated_at"].replace("Z", "+00:00"))

        old_wm = (updated_dt - timedelta(days=7)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        scan_start = (updated_dt + timedelta(days=1)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        store = ConsultationStore(str(tmp_path / f"wm-{series_name}"))
        store.put_meeting_schedule({
            "tenant_id": TENANT, "persona_id": open_1["owner"], "meeting_type": "MT-1",
            "meeting_series": series, "action_review_watermark": old_wm, "action_review_scan": {},
        })

        def run_meeting(mid: str, scan_in: dict, wm_in: str | None):
            m = {
                "tenant_id": TENANT, "meeting_id": mid, "meeting_code": "MT-1",
                "meeting_type": "MT-1", "meeting_series": series,
                "topic": f"WM {series_name}", "chair_persona_id": open_1["owner"],
                "trace_id": mid,
                "participants": [{"persona_id": open_1["owner"], "trading": True, "role": "chair"}],
                "rounds": [], "usage": {"calls": 0},
                "synthesis": {"summary": "S", "outcome": "completed_no_proposal", "proposals": []},
                "previous_action_review_at": wm_in,
                "action_review_scan": scan_in,
            }
            read = mo.read_meeting_actions(m, transport=transport)
            m.update(
                prior_actions=read["items"],
                prior_action_evidence=read["evidence"],
                prior_actions_source={k: v for k, v in read.items() if k not in {"items", "evidence"}},
            )
            _close_persona_meeting(store=store, meeting=m, spec={"cadence": "weekly"}, memory_url="unused")
            sched = store.get_meeting_schedule(TENANT, open_1["owner"], "MT-1", meeting_series=series)
            return read, sched

        r1, s1 = run_meeting(f"mtg-{series_name}-1", {"started_at": scan_start}, old_wm)
        return r1, s1, old_wm, scan_start, run_meeting, accepted_records, sub_records, note_ids_by_tag

    # 1. Immutable accepted ticket with 1400-char CJK accept reason: omits only reason, preserves full refs,
    #    reads the note, advances watermark on meeting 1, and returns 0 reviewed on meetings 2-4.
    long_reason = "驗" * 1400
    r1, s1, old_wm, scan_start, run_once, acc_recs, sub_recs, note_ids = _run_series(
        series_name="pool-prose-accepted", reason=long_reason, add_second_page_accepted=False,
    )
    done_1 = acc_recs["1"]
    sub_1 = sub_recs["1"]
    n1_id = note_ids["1"][0]
    assert r1["pages"]["outstanding"]["has_more"] is True
    assert r1["pages"]["reviewed"]["returned"] == 1
    rev_item = next(i for i in r1["items"] if i["state"] == "accepted")
    assert rev_item.get("evidence_omitted") is not True
    assert rev_item["evidence_available"] is True
    assert rev_item["evidence_refs"] == done_1["evidence_refs"]
    assert rev_item["revision"] == done_1["revision"]
    assert rev_item["acceptance_criterion"] == done_1["meeting_action"]["acceptance_criterion"]
    assert "reason" not in rev_item["review_decision"]
    assert rev_item["review_decision"]["reason_omitted"] is True
    assert rev_item["review_decision"]["decision"] == "accept"
    assert rev_item["review_decision"]["submission_revision"] == sub_1["revision"]
    assert len(json.dumps(rev_item, ensure_ascii=True).encode()) <= mo.ACTION_SNAPSHOT_MAX_BYTES
    assert len(r1["evidence"]) == 1
    assert r1["evidence"][0]["status"] == "ok"
    assert r1["evidence"][0]["artifact_id"] == n1_id
    assert r1["evidence"][0]["content"]["body"] == "Baseline note body for watermark test"
    assert s1["action_review_watermark"] == scan_start
    assert s1["action_review_scan"]["page_tokens"]["outstanding"]
    # Direct Research owner readback confirms immutable original still holds 1400-char reason.
    live_status, live_ticket = transport(
        "GET", f"{URL}/{done_1['ticket_id']}",
        headers(actor="consultation-svc", roles=("service",)), None,
    )
    assert live_status == 200
    assert live_ticket["review_decision"]["reason"] == long_reason
    assert live_ticket["revision"] == done_1["revision"]
    assert live_ticket["meeting_action"]["acceptance_criterion"] == done_1["meeting_action"]["acceptance_criterion"]
    # Meetings 2-4 must not livelock.
    cur_scan = s1["action_review_scan"]
    cur_wm = s1["action_review_watermark"]
    base_scan_dt = datetime.fromisoformat(scan_start.replace("Z", "+00:00"))
    for idx in (2, 3, 4):
        next_start = (base_scan_dt + timedelta(hours=idx)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        rn, sn = run_once(f"mtg-pool-prose-accepted-{idx}", {**cur_scan, "started_at": next_start}, cur_wm)
        assert rn["pages"]["reviewed"]["returned"] == 0
        assert sn["action_review_watermark"] == next_start
        cur_scan = sn["action_review_scan"]
        cur_wm = sn["action_review_watermark"]

    # 2. Genuine missing evidence multi-page sticky failure: page 1 note returns HTTP 404, page 2 succeeds.
    missing_setup_series = "pool-missing-multi"
    # Pre-create using a custom wrapper after ticket creation so creation/accept succeed first.
    m_series = {"meeting_type": "MT-1", "subject_ref": missing_setup_series}

    def _m_assign(index: str) -> dict:
        payload = assignment(index=index, subject=missing_setup_series)
        payload["meeting_action"]["meeting_id"] = f"mtg-origin-{missing_setup_series}"
        return payload

    m_open_1 = create(world, _m_assign(f"{missing_setup_series}-open-1"))
    create(world, _m_assign(f"{missing_setup_series}-open-2"))
    create(world, _m_assign(f"{missing_setup_series}-open-3"))
    m_acc_1, m_acc_2 = sorted(
        [
            create(world, _m_assign(f"{missing_setup_series}-acc-1")),
            create(world, _m_assign(f"{missing_setup_series}-acc-2")),
        ],
        key=lambda t: t["ticket_id"],
    )
    mn1 = note(world, m_acc_1, key=f"{missing_setup_series}-note-1", body="Page 1 accepted note")
    msub_1 = advance(command(world, m_acc_1, "submit", key=f"{missing_setup_series}-sub-1", evidence_refs=[mn1]))
    mdone_1 = advance(command(
        world, msub_1, "accept", actor="consultation-svc", roles=("service",),
        key=f"{missing_setup_series}-acc-cmd-1", reason="驗" * 8, review_source="mtg-prev-1",
    ))
    mn2 = note(world, m_acc_2, key=f"{missing_setup_series}-note-2", body="Page 2 accepted note")
    msub_2 = advance(command(world, m_acc_2, "submit", key=f"{missing_setup_series}-sub-2", evidence_refs=[mn2]))
    mdone_2 = advance(command(
        world, msub_2, "accept", actor="consultation-svc", roles=("service",),
        key=f"{missing_setup_series}-acc-cmd-2", reason="驗" * 8, review_source="mtg-prev-2",
    ))
    m_updated = max(
        datetime.fromisoformat(mdone_1["updated_at"].replace("Z", "+00:00")),
        datetime.fromisoformat(mdone_2["updated_at"].replace("Z", "+00:00")),
    )
    mold_wm = (m_updated - timedelta(days=7)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    mstart = (m_updated + timedelta(days=1)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    mstore = ConsultationStore(str(tmp_path / f"wm-{missing_setup_series}"))
    mstore.put_meeting_schedule({
        "tenant_id": TENANT, "persona_id": m_open_1["owner"], "meeting_type": "MT-1",
        "meeting_series": m_series, "action_review_watermark": mold_wm, "action_review_scan": {},
    })

    def mrun_once(mid: str, scan_in: dict, wm_in: str | None, *, simulate_missing: bool):
        def _t(method, url, hdrs, body, **kw):
            if simulate_missing and method == "GET" and urllib.parse.urlsplit(url).path == f"/api/research/notes/{mn1['artifact_id']}":
                return 404, {"detail": "simulated missing note"}
            return transport(method, url, hdrs, body, **kw)

        m = {
            "tenant_id": TENANT, "meeting_id": mid, "meeting_code": "MT-1",
            "meeting_type": "MT-1", "meeting_series": m_series,
            "topic": f"WM {missing_setup_series}", "chair_persona_id": m_open_1["owner"],
            "trace_id": mid,
            "participants": [{"persona_id": m_open_1["owner"], "trading": True, "role": "chair"}],
            "rounds": [], "usage": {"calls": 0},
            "synthesis": {"summary": "S", "outcome": "completed_no_proposal", "proposals": []},
            "previous_action_review_at": wm_in,
            "action_review_scan": scan_in,
        }
        read = mo.read_meeting_actions(m, transport=_t)
        m.update(
            prior_actions=read["items"],
            prior_action_evidence=read["evidence"],
            prior_actions_source={k: v for k, v in read.items() if k not in {"items", "evidence"}},
        )
        _close_persona_meeting(store=mstore, meeting=m, spec={"cadence": "weekly"}, memory_url="unused")
        return read, mstore.get_meeting_schedule(TENANT, m_open_1["owner"], "MT-1", meeting_series=m_series)

    mr1, ms1 = mrun_once("mtg-pool-missing-multi-1", {"started_at": mstart}, mold_wm, simulate_missing=True)
    assert mr1["pages"]["outstanding"]["has_more"] is True
    assert mr1["pages"]["reviewed"]["has_more"] is True
    mrev1 = next(i for i in mr1["items"] if i["state"] == "accepted")
    assert mrev1["evidence_available"] is False
    assert mr1["evidence"][0]["status"] == "unavailable"
    assert ms1["action_review_watermark"] == mold_wm
    assert ms1["action_review_scan"]["evidence_failed"] is True
    assert ms1["action_review_scan"]["page_tokens"]["reviewed"]
    mout_tok = ms1["action_review_scan"]["page_tokens"]["outstanding"]
    mr2, ms2 = mrun_once("mtg-pool-missing-multi-2", ms1["action_review_scan"], ms1["action_review_watermark"], simulate_missing=True)
    assert mr2["pages"]["outstanding"]["has_more"] is True
    mout_tok_2 = mr2["pages"]["outstanding"]["next_page_token"]
    assert mout_tok_2 and mout_tok_2 != mout_tok
    assert mr2["pages"]["reviewed"]["has_more"] is False
    assert mr2["pages"]["reviewed"]["returned"] == 1
    mrev2 = next(i for i in mr2["items"] if i["state"] == "accepted")
    assert mrev2["evidence_available"] is True
    assert mr2["evidence"][0]["status"] == "ok"
    assert ms2["action_review_watermark"] == mold_wm
    assert ms2["action_review_scan"]["evidence_failed"] is False
    assert ms2["action_review_scan"]["started_at"] is None
    assert ms2["action_review_scan"]["page_tokens"] == {"outstanding": mout_tok_2}
    # Restore note readability and verify clean 2-meeting pass advances watermark.
    mrec_start = (m_updated + timedelta(days=2)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    mrec1, mrs1 = mrun_once(
        "mtg-pool-missing-multi-rec-1",
        {**ms2["action_review_scan"], "started_at": mrec_start},
        ms2["action_review_watermark"],
        simulate_missing=False,
    )
    assert mrec1["pages"]["reviewed"]["has_more"] is True
    assert next(i for i in mrec1["items"] if i["state"] == "accepted")["evidence_available"] is True
    assert mrs1["action_review_watermark"] == mold_wm
    mrec2, mrs2 = mrun_once(
        "mtg-pool-missing-multi-rec-2",
        mrs1["action_review_scan"],
        mrs1["action_review_watermark"],
        simulate_missing=False,
    )
    assert mrec2["pages"]["reviewed"]["has_more"] is False
    assert next(i for i in mrec2["items"] if i["state"] == "accepted")["evidence_available"] is True
    assert mrs2["action_review_watermark"] == mrec_start

    # 3. Genuine still-over-8192-B ticket: long acceptance_criterion + 8 notes falls back to evidence_omitted=True.
    or1, os1, oold_wm, _ostart, _orun_once, oacc_recs, _osub_recs, _onote_ids = _run_series(
        series_name="pool-omit-criterion",
        reason="驗" * 8,
        add_second_page_accepted=False,
        criterion="條" * 1100,
        notes_count=8,
    )
    assert or1["pages"]["outstanding"]["has_more"] is True
    assert or1["pages"]["reviewed"]["returned"] == 1
    orev = next(i for i in or1["items"] if i["state"] == "accepted")
    assert orev["evidence_omitted"] is True
    assert orev["evidence_refs"] == []
    assert orev["evidence_available"] is False
    assert or1["evidence"] == []
    assert orev["acceptance_criterion"] == "條" * 1100
    assert len(json.dumps(orev, ensure_ascii=True).encode()) <= mo.ACTION_SNAPSHOT_MAX_BYTES
    assert os1["action_review_watermark"] == oold_wm
    assert os1["action_review_scan"]["page_tokens"]["outstanding"]
    assert oacc_recs["1"]["meeting_action"]["acceptance_criterion"] == "條" * 1100

    # 4. Clean 8-char control: keeps full reason & evidence_refs, reads 1 note, and advances watermark cleanly.
    cr1, cs1, _cold_wm, cstart, _crun_once, _cacc_recs, _csub_recs, _cnote_ids = _run_series(
        series_name="pool-omit-clean", reason="驗" * 8, add_second_page_accepted=False,
    )
    assert cr1["pages"]["outstanding"]["has_more"] is True
    assert cr1["pages"]["reviewed"]["returned"] == 1
    crev = next(i for i in cr1["items"] if i["state"] == "accepted")
    assert crev.get("evidence_omitted") is not True
    assert "reason_omitted" not in crev["review_decision"]
    assert crev["review_decision"]["reason"] == "驗" * 8
    assert crev["evidence_available"] is True
    assert len(cr1["evidence"]) == 1
    assert cs1["action_review_watermark"] == cstart


@pytest.mark.parametrize(
    "lane,named,chars",
    [
        ("submitted", False, 8),
        ("submitted", False, 1280),
        ("submitted", True, 1280),
        ("reviewed", False, 1280),
        ("outstanding", False, 1280),
    ],
)
def test_projection_overflow_never_starves_following_ticket_real_owner(
    world, tmp_path, monkeypatch, lane, named, chars
):
    """AC2 PG16 regression: oversized first ticket in any lane or named_original never starves second ticket."""
    from services.consultation.meetings import _close_persona_meeting, _restore_action_review_state
    from services.consultation.store import ConsultationStore

    monkeypatch.setattr("services.consultation.meetings._write_meeting_memory", lambda **kw: ([], None))
    transport, calls = _bridge(world[1])
    store = ConsultationStore(str(tmp_path / f"consult-{lane}-{named}-{chars}"))
    tickets = []
    for n, index in enumerate(sorted(["a", "b"], key=lambda i: world[2]._action_digest([TENANT, "mtg-week-47", i]))):
        p = assignment(index=index)
        p["description"] = p["meeting_action"]["acceptance_criterion"] = "核" * (chars if not n else 8)
        p["title"] = p["meeting_action"]["deliverable"]
        p["meeting_action"]["source_refs"] = ["facts:source"]
        t = create(world, p)
        if lane != "outstanding":
            ref = note(world, t, key=f"note-{index}", body="Series measurement with sources")
            t = advance(command(world, t, "submit", key=f"submit-{index}", evidence_refs=[ref]))
            if lane == "reviewed":
                t = advance(command(
                    world, t, "accept", key=f"accept-{index}",
                    actor="consultation-svc", roles=("service",),
                    reason="Both alternatives measured", review_source="mtg-last",
                ))
        tickets.append(t)
    first, second = tickets
    assert first["ticket_id"] < second["ticket_id"]
    prev = "2026-11-01T00:00:00Z"
    store.put_meeting_schedule({
        "tenant_id": TENANT, "persona_id": first["owner"], "meeting_type": "MT-1",
        "meeting_series": SERIES, "action_review_watermark": prev, "action_review_scan": {},
    })
    seen: list[list[str]] = []
    for j in range(4):
        mid = f"mtg-overflow-reading-{j}"
        m = {
            "tenant_id": TENANT, "meeting_id": mid, "meeting_code": "MT-1",
            "meeting_type": "MT-1", "meeting_series": SERIES,
            "topic": "monthly outcomes", "chair_persona_id": first["owner"],
            "trace_id": mid, "participants": [{"persona_id": first["owner"], "trading": True, "role": "chair"}],
            "rounds": [], "usage": {"calls": 0},
            "synthesis": {"summary": "Findings", "outcome": "completed_no_proposal", "proposals": []},
        }
        if named:
            m.update(continue_ticket_id=first["ticket_id"], submission_revision=first["revision"])
        _restore_action_review_state(store, m)
        view = mo.read_meeting_actions(m, transport=transport)
        assert set(view["pages"]) == {"outstanding", "submitted", "reviewed"}
        for item in view["items"]:
            assert len(json.dumps(item, ensure_ascii=True).encode()) <= mo.ACTION_SNAPSHOT_MAX_BYTES
        if named:
            named_receipt = view["named_original"]
            assert named_receipt["ticket_id"] == first["ticket_id"]
            assert named_receipt["status"] == "unavailable"
            assert named_receipt["reason"] == "research_ticket_projection_exceeds_budget"
            assert not any(i.get("named_original") for i in view["items"])
        if chars == 1280 and j in (0, 2):
            assert view["status"] != "ok"
            assert view["pages"][lane]["status"] == "degraded"
            assert view["pages"][lane]["reason"] == "research_ticket_projection_exceeds_budget"
            assert view["pages"][lane]["unread_tickets"] == [{
                "ticket_id": first["ticket_id"],
                "state": first["action_state"],
                "revision": first["revision"],
                "reason": "research_ticket_projection_exceeds_budget",
            }]
        visible = [i for i in view["items"] if lane == "outstanding" or i.get("evidence_available")]
        seen.append([i["ticket_id"] for i in visible])
        m.update(
            prior_actions=view["items"],
            prior_action_evidence=view["evidence"],
            prior_actions_source={k: v for k, v in view.items() if k not in ("items", "evidence")},
        )
        _close_persona_meeting(store=store, meeting=m, spec={"cadence": "weekly"}, memory_url="unused")
        saved = store.get_meeting_schedule(TENANT, first["owner"], "MT-1", meeting_series=SERIES)
        if lane == "reviewed" and chars == 1280:
            assert saved["action_review_watermark"] == prev
    assert second["ticket_id"] in seen[1] and second["ticket_id"] in seen[3]
    if chars == 8:
        assert first["ticket_id"] in seen[0] and first["ticket_id"] in seen[2]
    assert all(method == "GET" for method, _path in calls)


@pytest.mark.parametrize("chars", [8, 1280, 1600, 2000])
def test_waited_ticket_overflow_returns_unavailable_real_owner(world, monkeypatch, chars):
    """AC2 PG16 regression: read_same_meeting_waited_ticket returns unavailable on >8192 B projection."""
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    tr, _calls = _bridge(world[1])
    p = assignment(index="wait-ovf")
    p["meeting_action"]["acceptance_criterion"] = "核" * chars
    t = create(world, p)
    m = {"tenant_id": TENANT, "meeting_series": SERIES, "meeting_id": t["meeting_action"]["meeting_id"]}
    tid = t["ticket_id"]
    for r in range(1, 6):
        if r % 2:
            f = note(world, t, key=f"wn-{r}")
            t = advance(command(world, t, "submit", key=f"ws-{r}", evidence_refs=[f]))
        else:
            t = advance(command(
                world, t, "return", key=f"wr-{r}", actor="consultation-svc", roles=("service",),
                review_source=f"mtg-old-{r}", reason="Compare independent data",
            ))
    assert mo.read_same_meeting_waited_ticket(m, tid, expected_revision=3, transport=tr)["reason"] == "waited_ticket_revision_mismatch"
    got = mo.read_same_meeting_waited_ticket(m, tid, expected_revision=5, transport=tr)
    assert got["ticket_id"] == tid and got["revision"] == 5
    if chars == 8:
        assert got["status"] == "ok"
        assert got["snapshot"]["evidence_available"] is True and len(got["evidence_records"]) == 1
    else:
        assert got["status"] == "unavailable"
        assert got["reason"] == "research_ticket_projection_exceeds_budget"
        assert "snapshot" not in got and "evidence_records" not in got and "evidence_items" not in got


@pytest.mark.parametrize("chars", [8, 1280])
@pytest.mark.parametrize("owner,kind", [("persona-1", "persona"), ("operator", "human")])
@pytest.mark.parametrize("lost", [False, True])
def test_large_valid_receipts_and_lost_reply_reconstruct_real_owner(
    world, tmp_path, monkeypatch, chars, owner, kind, lost
):
    """AC2 PG16 regression: verified receipts build bounded downstream without projecting the whole ticket."""
    from services.consultation.meetings import _validate_adopted_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    meeting = {
        "tenant_id": TENANT,
        "meeting_id": "mtg-receipt-pg",
        "meeting_series": dict(SERIES),
        "participant_action_capabilities": [{
            "persona_id": owner, "status": "allowed",
            "can_receive_persona_action": True, "allowed_deliverables": ["research_note"],
        }],
    }
    raw = _adopted("baseline-study", owner, kind, acceptance_criterion="核" * chars)
    if kind == "human":
        raw["human_requirement"] = "Please verify findings with the independent operator."
    actions, _reviews, errors = _validate_adopted_actions({"actions": [raw]}, meeting, {"facts:source"})
    assert len(actions) == 1 and not errors, errors
    meeting.update(synthesis={"actions": actions}, action_decision_frozen=True)
    db = tmp_path / "receipts.json"
    real, requests = _bridge(world[1])
    issued: list[str] = []

    def transport(method, *args, **kwargs):
        code, resp = real(method, *args, **kwargs)
        if method == "POST":
            assert code == 200
            issued.append(resp["ticket_id"])
            if lost:
                raise TimeoutError("simulated lost reply after commit")
        return code, resp

    def send():
        return mo.dispatch_meeting_actions(copy.deepcopy(meeting), transport=transport, store_path=db)[0]

    first = send()
    if lost:
        assert first["state"] == "dispatch_pending" and len(issued) == 1
        meeting["prior_actions"] = [{"action_id": raw["source_action_id"]}]
    second = send()
    third = send()
    assert len(issued) == 1 and not second.get("dispatch_error") and second.get("ticket_id") == issued[0]
    assert [m for m, _p in requests] == (["POST", "GET"] if lost else ["POST"])
    assert second["downstream"] == third["downstream"]
    assert second["downstream"]["id"] == issued[0] and second["downstream"]["target"] == "research_tickets"
    persisted = advance(world[1].get(f"{URL}/{issued[0]}", headers=headers()))
    assert persisted["meeting_action"]["acceptance_criterion"] == raw["acceptance_criterion"]
    assert persisted["revision"] == 0 and persisted["owner"] == owner
    if kind == "human":
        assert persisted["description"] == raw["human_requirement"]
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {world[2]._tickets_store.table}").fetchone()[0] == 1


@pytest.mark.parametrize("kind", ["persona", "human"])
def test_excessive_16kib_assignment_rejected_before_adoption_real_owner(world, tmp_path, monkeypatch, kind):
    """AC2 PG16 regression: >16 KiB assignment is rejected before adoption; compliant sibling dispatches once."""
    from services.consultation.meetings import _validate_adopted_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    tr, _calls = _bridge(world[1])
    cap = {"persona_id": "persona-1", "status": "allowed",
           "can_receive_persona_action": True, "allowed_deliverables": ["research_note"]}
    m = {"tenant_id": TENANT, "meeting_series": dict(SERIES), "meeting_id": "mtg-bulk-check",
         "participant_action_capabilities": [cap]}
    act = _adopted("followup", "operator" if kind == "human" else "persona-1", kind, acceptance_criterion="核" * 1600)
    if kind == "human":
        act["human_requirement"] = "需" * 1600
    other = _adopted("next-ok", "persona-1", "persona")
    actions, _reviews, rejections = _validate_adopted_actions({"actions": [act, other]}, m, {"facts:source"})
    assert len(actions) == 1 and actions[0]["source_action_id"] == "next-ok"
    assert rejections == [{"index": 0, "reason": "assignment_exceeds_budget", "source_action_id": "followup"}]
    m["synthesis"] = {"actions": actions}
    posted: list[tuple[int, int]] = []

    def transport(method, url, hdrs, body, **kw):
        status, res = tr(method, url, hdrs, body, **kw)
        if method == "POST":
            posted.append((len(json.dumps({**body, "tenant_id": TENANT}).encode()), status))
        return status, res

    for _ in range(2):
        got = mo.dispatch_meeting_actions(copy.deepcopy(m), transport=transport, store_path=tmp_path / "transfer.json")
        assert len(got) == 1 and got[0]["state"] == "open" and not got[0].get("dispatch_error")
    assert len(posted) == 1 and posted[0][0] <= 16384 and posted[0][1] < 300
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {world[2]._tickets_store.table}").fetchone()[0] == 1


@pytest.mark.parametrize("char", ["Z", " ", "\t", "\u3000"], ids=["control", "space", "tab", "ideographic"])
@pytest.mark.parametrize("target", [16383, 16384, 16385])
def test_assignment_16kib_cutoff_normalization_and_legacy_lost_reply_real_owner(
    world, monkeypatch, tmp_path, char, target
):
    """AC2 PG16 regression: normalized 16 KiB sizing matches Research and replays legacy lost-reply ledgers."""
    from services.consultation.meetings import _validate_adopted_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    payload = "A" * 255 + char + "deliver"
    more = target - 16384 - (len(json.dumps(char)) - 3) - int(not char.isspace())
    desc = "需" * 900 + "x" * (760 + more)
    act = _adopted(
        "followup", "operator", "human",
        deliverable=payload, acceptance_criterion="核" * 1550, human_requirement=desc,
    )
    m = {"tenant_id": TENANT, "meeting_id": "mtg-boundary", "meeting_series": dict(SERIES), "synthesis": {"actions": [act]}}
    body = mo.build_meeting_action_ticket_body(act, m)
    tr, calls = _bridge(world[1])
    key = f"meeting-action:{TENANT}:mtg-boundary:followup"
    ledger = tmp_path / "legacy-before.json"
    mo._DispatchLedger(ledger).put(key, {"request": copy.deepcopy(body)})
    history: list[tuple[int, str | None]] = []

    def dropped(method, url, hdrs, req_body, **kw):
        assert method == "POST"
        code, resp = tr(method, url, hdrs, req_body, **kw)
        history.append((code, resp.get("ticket_id")))
        raise TimeoutError("reply not received")

    with pytest.raises(TimeoutError):
        mo._action_request("POST", "/api/research/tickets", TENANT, body, transport=dropped, key=key)
    assert len(history) == 1
    code, tid = history[0]
    assert code == (200 if target <= 16384 else 400)
    assert mo._DispatchLedger(ledger).get(key)["request"] == body

    actions, _reviews, rejects = _validate_adopted_actions(m["synthesis"], m, {"facts:source"})
    retry = mo.dispatch_meeting_actions(copy.deepcopy(m), transport=tr, store_path=ledger)[0]
    again = mo.dispatch_meeting_actions(copy.deepcopy(m), transport=tr, store_path=ledger)[0]
    assert retry == again
    assert mo._DispatchLedger(ledger).get(key)["request"] == body
    if code == 200:
        assert tid and retry.get("ticket_id") == tid and retry.get("state") == "open"
        assert retry.get("dispatch_error") is None
        assert len(actions) == 1 and not rejects
        now = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
        assert now["description"] == desc
        assert now["meeting_action"]["deliverable"] == payload
        assert now["meeting_action"]["acceptance_criterion"] == act["acceptance_criterion"]
        assert len([c for c in calls if c[0] == "POST"]) == 2
    else:
        assert not actions and rejects[0]["reason"] == "assignment_exceeds_budget" and not tid
        assert retry.get("state") == "rejected"
        assert retry.get("rejection_reason") == "assignment_exceeds_budget"
        assert retry.get("dispatch_error") is None
        assert "ticket_id" not in retry
        assert len([c for c in calls if c[0] == "POST"]) == 1
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {world[2]._tickets_store.table}").fetchone()[0] == int(code == 200)


@pytest.mark.parametrize("letters,tail", [
    (8, 0), (1192, 4), (1192, 5), (1192, 6), (1196, 4), (1196, 5), (1196, 6), (1201, 3),
])
def test_projected_snapshot_final_flags_and_403_boundary_real_owner(
    world, monkeypatch, tmp_path, letters, tail
):
    """AC2 PG16 regression: final named/evidence_available flags stay <=8192 B without over-reserving."""
    from services.consultation.meetings import _validate_adopted_actions

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    tr, _hits = _bridge(world[1])
    cap = {
        "persona_id": "persona-1", "status": "allowed",
        "can_receive_persona_action": True, "allowed_deliverables": ["research_note"],
    }
    m = {"tenant_id": TENANT, "meeting_id": "mtg-bound", "meeting_series": dict(SERIES),
         "participant_action_capabilities": [cap]}
    criterion = "核" * letters + "x" * tail
    raw = _adopted("followup", "persona-1", "persona", deliverable="A" * 200, acceptance_criterion=criterion)
    actions, _, rejected = _validate_adopted_actions({"actions": [raw]}, m, {"facts:source"})
    assert len(actions) == 1 and not rejected
    m["synthesis"] = {"actions": actions}
    tid = mo.dispatch_meeting_actions(m, store_path=tmp_path / "dispatch.json", transport=tr)[0]["ticket_id"]
    t = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    proof = note(world, t)
    result = advance(command(world, t, "submit", evidence_refs=[proof]))
    assert result["revision"] == 1

    def deny_note(method, url, *args, **kw):
        return (403, {}) if "/notes/" in url else tr(method, url, *args, **kw)

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=True).encode())

    for denied in (False, True):
        transport = deny_note if denied else tr
        lanes: dict[str, dict[str, Any]] = {}
        for named in (False, True):
            next_m = {"tenant_id": TENANT, "meeting_id": "mtg-next", "meeting_series": dict(SERIES)}
            if named:
                next_m.update(continue_ticket_id=tid, submission_revision=1)
            view = mo.read_meeting_actions(next_m, transport=transport)
            assert len(view["items"]) == 1
            lanes["named" if named else "plain"] = view["items"][0]
        wait = mo.read_same_meeting_waited_ticket(m, tid, expected_revision=1, transport=transport)
        if wait["status"] == "ok":
            assert not denied and (letters, tail) <= (1196, 5)
            lanes["wait"] = wait["snapshot"]
        else:
            assert "snapshot" not in wait
            if denied:
                assert wait["reason"] != ""
            else:
                assert (letters, tail) >= (1196, 6)
                assert wait["reason"] == "research_ticket_projection_exceeds_budget"
        for mode, o in lanes.items():
            assert o["ticket_id"] == tid and o["revision"] == 1 and o["acceptance_criterion"] == criterion
            assert (mode == "named") == bool(o.get("named_original"))
            assert _size(o) <= mo.ACTION_SNAPSHOT_MAX_BYTES, (denied, mode, _size(o))
            if denied:
                assert o.get("evidence_available") is False
                if (letters, tail) <= ((1192, 4) if mode == "named" else (1196, 4)):
                    assert o["evidence_refs"] and o.get("evidence_omitted") is not True
                else:
                    assert o.get("evidence_omitted") is True and o["evidence_refs"] == []
            else:
                limit = (1192, 5) if mode == "named" else (1196, 5)
                if (letters, tail) <= limit:
                    assert o.get("evidence_available") is True and o["evidence_refs"]
                    if (letters, tail) == limit:
                        assert _size(o) == mo.ACTION_SNAPSHOT_MAX_BYTES
                else:
                    assert o.get("evidence_omitted") is True and o["evidence_refs"] == []
                    assert o.get("evidence_available") is False


@pytest.mark.parametrize("mode", ["short_reason", "long_reason"])
def test_shared_action_context_budget_nested_source_evidence_real_owner(
    world, monkeypatch, tmp_path, mode
):
    """AC2 PG16 regression: real 524288 B cap with 3 lanes x 8 notes x 8 nested source_evidence entries."""
    from services.consultation.meetings import _close_persona_meeting, _validate_adopted_actions
    from services.consultation.store import ConsultationStore

    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    monkeypatch.setattr("services.consultation.meetings._write_meeting_memory", lambda **kw: ([], None))
    case_items = [
        {
            "item_id": "evidence:" + ("核" * 72) + str(i),
            "kind": "chair_new_evidence",
            "excerpt": ("觀測結果" * 90) + str(i),
        }
        for i in range(8)
    ]
    source_meeting = {
        "meeting_id": "mtg-week-47",
        "tenant_id": TENANT,
        "status": "closed",
        "meeting_series": dict(SERIES),
        "case_file": {
            "case_file_id": "cf-" + ("4" * 30),
            "digest": "d" * 64,
            "tenant_id": TENANT,
            "groups": {"evidence": {"items": case_items}},
        },
    }
    source_refs = [
        mo.source_identity(mo.public_meeting_source(source_meeting, it["item_id"], TENANT))
        for it in case_items
    ]
    monkeypatch.setattr(mo, "_source_meeting", lambda mid, tenant, cache: source_meeting)

    created = []
    for idx in range(4):
        body = assignment(index=f"budget-{idx}")
        body["meeting_action"]["source_refs"] = [it["item_id"] for it in case_items]
        created.append(create(world, body))
    tickets = sorted(created, key=lambda t: t["ticket_id"])
    t_open, t_ret, t_sub, t_acc = tickets

    tr, calls = _bridge(world[1])
    store = ConsultationStore(str(tmp_path / f"shared-budget-{mode}"))
    old_wm = "2026-12-10T00:00:00Z"
    store.put_meeting_schedule({
        "tenant_id": TENANT, "persona_id": "persona-1", "meeting_type": "MT-1",
        "meeting_series": dict(SERIES), "action_review_watermark": old_wm, "action_review_scan": {},
    })
    w51 = {
        "tenant_id": TENANT, "meeting_id": "mtg-w51-budget", "meeting_series": dict(SERIES),
        "meeting_code": "MT-1", "meeting_type": "MT-1", "topic": "W51",
        "chair_persona_id": "persona-1", "trace_id": "tr-w51",
        "participants": [{"persona_id": "persona-1", "trading": True}],
        "rounds": [], "synthesis": {"summary": "S", "outcome": "completed_no_proposal", "proposals": []},
    }
    r51 = mo.read_meeting_actions(w51, transport=tr)
    assert r51["status"] == "ok" and r51["pages"]["outstanding"]["has_more"] is True
    out_tok = r51["pages"]["outstanding"]["next_page_token"]
    assert isinstance(out_tok, str) and out_tok
    w51.update(
        prior_actions=r51["items"],
        prior_action_evidence=r51["evidence"],
        prior_actions_source={k: v for k, v in r51.items() if k not in {"items", "evidence"}},
    )
    _close_persona_meeting(store=store, meeting=w51, spec={"cadence": "weekly"}, memory_url="unused")

    def _submit_eight_notes(ticket: dict, tag: str) -> dict:
        refs = []
        for j in range(8):
            resp = world[1].post(
                "/api/research/notes",
                headers=headers("persona-1", ("persona",)),
                json={
                    "meeting_ticket_id": ticket["ticket_id"],
                    "idempotency_key": f"note-{tag}-{j}",
                    "title": f"Note {tag}-{j}",
                    "body": f"Verified observation {tag}-{j}",
                    "source_refs": copy.deepcopy(source_refs),
                },
            )
            assert resp.status_code == 200, resp.text
            refs.append({"kind": "research_note", "artifact_id": resp.json()["note_id"]})
        return advance(command(world, ticket, "submit", key=f"submit-{tag}", evidence_refs=refs))

    reason = "Review outcome" if mode == "short_reason" else ("驗" * 1400)
    t_ret_s = _submit_eight_notes(t_ret, "ret")
    advance(command(world, t_ret_s, "return", key="return-ret", actor="consultation-svc",
                    roles=("service",), reason=reason, review_source="mtg-w51-rev"))
    t_sub_s = _submit_eight_notes(t_sub, "sub")
    t_acc_s = _submit_eight_notes(t_acc, "acc")
    advance(command(world, t_acc_s, "accept", key="accept-acc", actor="consultation-svc",
                    roles=("service",), reason=reason, review_source="mtg-w51-rev"))

    scan_w52 = {
        "started_at": "2026-12-26T00:00:00Z",
        "page_tokens": {"outstanding": out_tok},
        "completed_lanes": ["submitted", "reviewed"] if mode == "short_reason" else [],
        "evidence_failed": False,
    }
    w52 = {
        "tenant_id": TENANT, "meeting_id": "mtg-w52-budget", "meeting_series": dict(SERIES),
        "previous_action_review_at": old_wm, "action_review_scan": scan_w52,
        "meeting_code": "MT-1", "meeting_type": "MT-1", "topic": "W52",
        "chair_persona_id": "persona-1", "trace_id": "tr-w52",
        "participants": [{"persona_id": "persona-1", "trading": True}],
        "rounds": [], "synthesis": {"summary": "S", "outcome": "completed_no_proposal", "proposals": []},
    }
    calls_before = len(calls)
    r52 = mo.read_meeting_actions(w52, transport=tr)
    gets_w52 = len(calls) - calls_before
    total_bytes = len(json.dumps(r52, ensure_ascii=True).encode())

    assert gets_w52 <= 30, gets_w52
    assert total_bytes <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES, total_bytes
    assert r52["status"] == "degraded"
    by_id = {i["ticket_id"]: i for i in r52["items"]}
    assert set(by_id) == {t_ret["ticket_id"], t_sub["ticket_id"], t_acc["ticket_id"]}
    for item in by_id.values():
        assert len(json.dumps(item, ensure_ascii=True).encode()) <= mo.ACTION_SNAPSHOT_MAX_BYTES
    assert t_open["ticket_id"] not in by_id

    sub_item = by_id[t_sub["ticket_id"]]
    assert sub_item["evidence_available"] is True
    sub_ev = [e for e in r52["evidence"] if e["action_id"] == t_sub["ticket_id"]]
    assert len(sub_ev) == 8 and all(
        e["status"] == "ok" and e["source_status"] == "ok" and len(e["source_evidence"]) == 8 and "content" in e
        for e in sub_ev
    )

    acc_item = by_id[t_acc["ticket_id"]]
    assert acc_item["evidence_available"] is False
    acc_ev = [e for e in r52["evidence"] if e["action_id"] == t_acc["ticket_id"]]
    assert len(acc_ev) == 8 and all(
        e["status"] == "unavailable"
        and e["source_status"] == "unavailable"
        and e["reason"] == "shared_action_context_byte_budget"
        and "content" not in e
        and "source_evidence" not in e
        for e in acc_ev
    )

    if mode == "long_reason":
        assert (by_id[t_ret["ticket_id"]].get("review_decision") or {}).get("reason_omitted") is True
        assert (acc_item.get("review_decision") or {}).get("reason_omitted") is True

    # Chair can still validate and accept the preserved submitted ticket.
    w52.update(
        prior_actions=r52["items"],
        prior_action_evidence=r52["evidence"],
        prior_actions_source={k: v for k, v in r52.items() if k not in {"items", "evidence"}},
    )
    chair_review = {
        "action_id": t_sub["ticket_id"],
        "submitted_revision": t_sub_s["revision"],
        "decision": "accept",
        "acceptance_criterion": t_sub_s["meeting_action"]["acceptance_criterion"],
        "evidence_refs": t_sub_s["evidence_refs"],
        "reason": "All 8 verified notes satisfy the criterion.",
    }
    _, reviews, rejected = _validate_adopted_actions({"actions": [], "action_reviews": [chair_review]}, w52, set())
    assert len(reviews) == 1 and not rejected

    _close_persona_meeting(store=store, meeting=w52, spec={"cadence": "weekly"}, memory_url="unused")
    sched52 = store.get_meeting_schedule(TENANT, "persona-1", "MT-1", meeting_series=SERIES)
    assert sched52["action_review_watermark"] == old_wm
    assert sched52["action_review_scan"] == {}
    assert r52["pages"]["reviewed"]["has_more"] is False


@pytest.mark.parametrize("target_bytes", [524287, 524288, 524289, 524294])
def test_shared_action_context_budget_status_bytes_exact_boundary_real_owner(
    world, monkeypatch, target_bytes
):
    """AC2 PG16 regression: real 524288 B cap accounts for 'ok'->'degraded' (+6 B) across exact boundaries."""
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "meeting-action-test-only-secret")
    case_items = [
        {
            "item_id": "evidence:" + ("核" * 72) + str(i),
            "kind": "chair_new_evidence",
            "excerpt": ("觀測結果" * 90) + str(i),
        }
        for i in range(8)
    ]
    source_meeting = {
        "meeting_id": "mtg-week-47",
        "tenant_id": TENANT,
        "status": "closed",
        "meeting_series": dict(SERIES),
        "case_file": {
            "case_file_id": "cf-" + ("4" * 30),
            "digest": "d" * 64,
            "tenant_id": TENANT,
            "groups": {"evidence": {"items": case_items}},
        },
    }
    source_refs = [
        mo.source_identity(mo.public_meeting_source(source_meeting, it["item_id"], TENANT))
        for it in case_items
    ]
    monkeypatch.setattr(mo, "_source_meeting", lambda mid, tenant, cache: source_meeting)

    def _run_series(subject_ref: str, extra: int) -> dict:
        ser = {"meeting_type": "MT-1", "subject_ref": subject_ref}
        tr, _calls = _bridge(world[1])
        created = []
        for idx in range(4):
            body = assignment(index=f"sb-{subject_ref}-{idx}")
            body["meeting_action"]["subject_ref"] = subject_ref
            body["meeting_action"]["source_refs"] = [it["item_id"] for it in case_items]
            created.append(create(world, body))
        tickets = sorted(created, key=lambda t: t["ticket_id"])
        prev = mo.read_meeting_actions(
            {"tenant_id": TENANT, "meeting_id": "mtg-w51", "meeting_series": ser},
            transport=tr,
        )
        cursor = prev["pages"]["outstanding"]["next_page_token"]
        assert cursor
        for n_ticket, t in enumerate(tickets[1:]):
            notes = []
            for i in range(8):
                pad = "a" * (extra // 16 + int(n_ticket * 8 + i < extra % 16))
                resp = world[1].post(
                    "/api/research/notes",
                    headers=headers("persona-1", ("persona",)),
                    json={
                        "meeting_ticket_id": t["ticket_id"],
                        "idempotency_key": f"sb-{subject_ref}-{n_ticket}-{i}",
                        "title": "Measured",
                        "body": f"Compare alternatives {n_ticket}-{i} under independent scenarios.{pad}",
                        "source_refs": copy.deepcopy(source_refs),
                    },
                )
                assert resp.status_code == 200, resp.text
                notes.append({"kind": "research_note", "artifact_id": resp.json()["note_id"]})
            sub = advance(command(world, t, "submit", key=f"sub-{subject_ref}-{n_ticket}", evidence_refs=notes))
            action = {0: "return", 1: None, 2: "accept"}[n_ticket]
            if action:
                advance(command(
                    world, sub, action, actor="consultation-svc", roles=("service",),
                    key=f"rev-{subject_ref}-{n_ticket}", review_source="mtg-judge", reason="Review outcome",
                ))
        return mo.read_meeting_actions(
            {
                "tenant_id": TENANT,
                "meeting_id": "mtg-w52",
                "meeting_series": ser,
                "action_review_scan": {
                    "started_at": prev["scan"]["started_at"],
                    "page_tokens": {"outstanding": cursor},
                    "completed_lanes": ["submitted", "reviewed"],
                },
            },
            transport=tr,
        )

    base = _run_series("pool:p1", 0)
    assert base["status"] == "degraded"
    base_sz = len(json.dumps(base, ensure_ascii=True).encode())
    # subject_ref length stays identical ("pool:p1" vs "pool:p2") so byte delta equals extra exactly.
    extra = target_bytes - base_sz
    got = _run_series("pool:p2", extra)
    sz = len(json.dumps(got, ensure_ascii=True).encode())
    assert sz <= mo._SHARED_ACTION_CONTEXT_BUDGET_BYTES, (target_bytes, sz)
    assert got["status"] == "degraded"
    by_state = {i["state"]: i for i in got["items"]}
    assert set(by_state) == {"returned", "submitted", "accepted"}
    assert by_state["accepted"]["evidence_available"] is False
    assert by_state["submitted"]["evidence_available"] is True
    sub_ev = [r for r in got["evidence"] if r["action_id"] == by_state["submitted"]["ticket_id"]]
    assert len(sub_ev) == 8 and all(r["status"] == "ok" and r.get("content") for r in sub_ev)
    ret_ev = [r for r in got["evidence"] if r["action_id"] == by_state["returned"]["ticket_id"]]
    if target_bytes <= 524288:
        assert sz == target_bytes
        assert by_state["returned"]["evidence_available"] is True
        assert len(ret_ev) == 8 and all(r["status"] == "ok" and r.get("content") for r in ret_ev)
    else:
        assert by_state["returned"]["evidence_available"] is False
        assert all(r["status"] == "unavailable" and r["reason"] == "shared_action_context_byte_budget" for r in ret_ev)


@pytest.mark.parametrize("kind,owner", [("persona", "persona-1"), ("human", "operator")])
def test_closed_round_original_joins_next_meeting_without_redispatch(world, tmp_path, monkeypatch, kind, owner):
    from types import SimpleNamespace
    from services.consultation import meetings
    from services.control_plane.bff.meetings.client import shape_meeting_detail
    from acceptance.meeting_action_followthrough import check_ticket

    transport, calls = _bridge(world[1])
    dispatch = mo.dispatch_meeting_actions
    monkeypatch.setattr(mo, "_active_transport", lambda given: given or transport)
    monkeypatch.setattr(mo, "dispatch_meeting_actions", lambda meeting: dispatch(
        meeting, transport=transport, store_path=tmp_path / "dispatch.json"))
    mid = "mtg-round-issuer"
    m = dict(meeting_id=mid, tenant_id=TENANT, meeting_series=SERIES, meeting_type="MT-1",
             participant_action_capabilities=[dict(persona_id="persona-1", status="allowed",
                 can_receive_persona_action=True, allowed_deliverables=["research_note"])],
             case_file_items=[{"item_id": "facts:source", "excerpt": "Two alternatives"}])
    spec = _adopted("compare", owner, kind)
    if kind == "human":
        spec["human_requirement"] = "Supply licensed data"
    wait = meetings._build_in_round_wait_state(
        meeting=m, chair_decision={"decision": "wait_for_evidence", "wait_for": spec},
        allowed_case_ids={"facts:source"}, calls_made=4, max_calls=12)
    assert wait and wait["ticket_id"]
    tid = wait["ticket_id"]
    wait.update(status="timed_out", resumed_once=True)
    m.update(status="closed", closed_at=meetings.utc_now(), wait_state=wait, actions=[],
             synthesis={"actions": [], "no_action_reason": "No further assignments."})
    original = copy.deepcopy(m)
    ticket = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    prior = mo.read_meeting_actions(dict(tenant_id=TENANT, meeting_series=SERIES, meeting_id="mtg-next"))
    assert [a["ticket_id"] for a in prior["items"]] == [tid]
    assert sum(method == "POST" for method, _ in calls) == 1
    calls.clear()
    view = meetings.get_meeting_detail_view(SimpleNamespace(get_meeting=lambda _: m), tenant_id=TENANT, meeting_id=mid)
    result = shape_meeting_detail(view, is_operator=True, caller_user_id="op", snapshot_at=meetings.utc_now(),
                                  tenant_id=TENANT)
    assert calls == [("GET", f"{URL}/{tid}")] and m == original
    row, = result["in_round_actions"]
    assert row["live_owner_status"]["ticket"]["revision"] == ticket["revision"] == 0
    unavailable = []
    summary, errors = check_ticket(row, ticket, result, (TENANT, "MT-1", SERIES["subject_ref"]), None, unavailable)
    assert not errors and not unavailable
    assert not summary["submitted"] and not summary["accepted"]


@pytest.fixture
def round_stack(tmp_path, monkeypatch, request):
    # Let pytest collect the other module with its own isolated adapter imports.
    from services.consultation.tests import test_persona_meetings as cases

    monkeypatch.setattr(cases, "TENANT", TENANT)
    yield from cases.stack.__wrapped__(tmp_path, monkeypatch, request)


def test_new_round_ticket_returned_before_close_preserves_executor_snapshot(world, monkeypatch, round_stack):
    from dataclasses import replace
    from services.consultation import workflow_executor
    from services.consultation.tests import test_persona_meetings as cases

    ctx = round_stack
    transport, calls = _bridge(world[1])
    send = mo._action_request

    def research(*args, **kwargs):
        kwargs["transport"] = transport
        return send(*args, **kwargs)

    monkeypatch.setattr(mo, "_action_request", research)
    obtain = cases.HttpContributionProvider.obtain

    def ask_human(self, *, request, **kwargs):
        reply = obtain(self, request=request, **kwargs)
        meeting = request.get("meeting") or {}
        if (meeting.get("round") != 2 or meeting.get("phase") == "synthesis"
                or request["participant"]["persona_id"] != "persona-alpha"):
            return reply
        wait = _adopted("compare", "operator", "human", source_refs=["facts:mt1:base"],
                        human_requirement="Supply licensed data", wait_seconds=600)
        decision = dict(decision="wait_for_evidence", reason="Need a comparison", wait_for=wait)
        return replace(reply, event_content=dict(reply.event_content or {}, chair_decision=decision))

    monkeypatch.setattr(cases.HttpContributionProvider, "obtain", ask_human)
    app = cases.consultation_main
    mid = cases._open_chair_timing_meeting(ctx, new_evidence=[])
    assert cases._tick(ctx)["waiting"] == 1
    tid = app.store.get_meeting(mid)["wait_state"]["ticket_id"]
    original = advance(world[1].get(f"{URL}/{tid}", headers=headers()))
    submitted = advance(command(world, original, "submit", actor="staff", roles=("operator",),
                                evidence_note={"title": "Comparison", "body": "A had two samples, B had one."}))
    assert submitted["revision"] == 1 and app.workflow_state.wake_waiting(tenant_id=TENANT, request_id=mid)
    assert cases._tick(ctx)["completed"] == 1
    stored = copy.deepcopy(app.store.get_meeting(mid))
    assert stored["status"] == "closed" and stored["wait_state"]["status"] == "resumed"
    snapshot, = stored["prior_actions"]
    assert (snapshot["meeting_id"], snapshot["ticket_id"], snapshot["revision"]) == (mid, tid, 1)
    assert calls.count(("POST", URL)) == 1
    calls.clear()
    detail = ctx["client"].get_meeting(mid)
    assert calls == [("GET", f"{URL}/{tid}")]
    assert not detail["actions"] and not detail["prior_actions"] and not detail["synthesis"]["actions"]
    row, = detail["in_round_actions"]
    assert row["ticket_id"] == tid and row["state"] == "open"
    assert row["live_owner_status"]["ticket"]["state"] == "submitted"
    assert app.store.get_meeting(mid) == stored
    # Replay the executor's HTTP load/sync after close. The submitted revision
    # is still needed to retry a chair review and must survive the round trip.
    proxy = workflow_executor._HttpMeetingStoreProxy(ctx["cfg"], mid, "retry")
    retry = proxy.get_meeting(mid)
    assert retry["prior_actions"] == [snapshot]
    proxy.put_meeting(retry)
    after = app.store.get_meeting(mid)
    for key in ("prior_actions", "in_round_actions", "synthesis"):
        assert after[key] == stored[key]
    page = mo.read_meeting_actions(dict(tenant_id=TENANT, meeting_id="mtg-next", meeting_series=stored["meeting_series"]))
    prior, = page["items"]
    assert (prior["ticket_id"], prior["state"], prior["revision"]) == (tid, "submitted", 1)
    assert all(method == "GET" for method, _ in calls)
