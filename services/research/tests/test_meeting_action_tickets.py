"""Real Research HTTP routes + real PostgresJsonOwnerStore concurrency and scope.

Set RESEARCH_MEETING_TEST_DSN to an isolated test database. CI's explicitly
provisioned DATABASE_URL is also admitted when CI=true. Every test owns a fresh
schema and drops only that schema. No hosted credentials or writes are used.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.foundation.postgres_json_store import quote_pg_identifier
from services.research.write_owner import ResearchWriteOwner
from services.runtime_auth_inbound import encode_jwt_hs256

SECRET = "meeting-action-test-only-secret"
URL = "/api/research/tickets"


def headers(actor="consultation-svc", roles=("service",), tenant="tenant-a"):
    token = encode_jwt_hs256({"sub": actor, "roles": list(roles), "tenant_id": tenant}, secret=SECRET)
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}


def assignment(index="1", owner="persona-1", subject="pool-1"):
    return {"title": "Compare alternatives", "description": "Use the supplied sources", "owner": owner,
            "meeting_action": {"meeting_id": "mtg-week-47", "source_action_id": index,
                "meeting_type": "MT-1", "subject_ref": subject, "assignee_kind": "persona",
                "deliverable": "A saved analysis with citations", "acceptance_criterion": "Compare both alternatives",
                "due_at": "2026-11-20T00:00:00Z", "reviewer_id": "consultation-svc"}}


@pytest.fixture
def world(monkeypatch, tmp_path):
    dsn = os.getenv("RESEARCH_MEETING_TEST_DSN") or (os.getenv("DATABASE_URL") if os.getenv("CI") == "true" else None)
    if not dsn:
        pytest.skip("requires isolated RESEARCH_MEETING_TEST_DSN (CI may use its provisioned DATABASE_URL)")
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    name = "research_meeting_action_test_main"
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    schema = "meeting_action_test_" + uuid.uuid4().hex
    owner = ResearchWriteOwner(dsn=dsn, schema=schema)
    module.set_write_owner(owner)
    client = TestClient(module.app)
    try:
        yield module, client, owner
    finally:
        client.close()
        with owner._tickets_store._connect() as conn:
            conn.execute(f"DROP SCHEMA {quote_pg_identifier(schema)} CASCADE")
        sys.modules.pop(name, None)


def create(world, payload=None, **kw):
    response = world[1].post(URL, json=payload or assignment(), headers=headers(**kw))
    assert response.status_code == 200, response.text
    return response.json()


def command(world, ticket, action, *, actor="persona-1", roles=("persona",), key=None, **fields):
    patch = {"action": action, "expected_revision": ticket["revision"],
             "idempotency_key": key or f"{action}-{ticket['revision']}", **fields}
    return world[1].patch(f"{URL}/{ticket['ticket_id']}", json={"patch": patch}, headers=headers(actor, roles))


def note(world, ticket, *, actor="persona-1", roles=("persona",), key="analysis",
         body="Alternative A is supported by source X; B lacks sufficient evidence.",
         source_refs=None):
    response = world[1].post("/api/research/notes", headers=headers(actor, roles), json={
        "meeting_ticket_id": ticket["ticket_id"], "idempotency_key": key,
        "title": "Comparison", "body": body,
        "source_refs": ["source-X"] if source_refs is None else source_refs})
    assert response.status_code == 200, response.text
    return {"kind": "research_note", "artifact_id": response.json()["note_id"]}


def advance(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_adopted_action_create_is_atomic_and_conflicting_replay_is_rejected(world):
    client, owner = world[1:]
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _: client.post(URL, headers=headers(), json=assignment()), range(8)))
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["ticket_id"] for r in responses}) == 1
    ticket = responses[0].json()
    assert ticket["action_id"] == ticket["ticket_id"] and ticket["revision"] == 0
    changed = assignment(); changed["meeting_action"]["acceptance_criterion"] = "Different decision"
    assert client.post(URL, headers=headers(), json=changed).status_code == 409
    progressed = advance(command(world, ticket, "start"))
    replay = create(world)
    assert replay["revision"] == progressed["revision"] and len(replay["lifecycle_history"]) == 2
    with owner._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {owner._tickets_store.table}").fetchone()[0] == 1
    ordinary = {"title": "Overwrite", "ticket_id": ticket["ticket_id"]}
    assert client.post(URL, json=ordinary).status_code in (400, 409)


def test_required_data_round_trips_scoped_reads_and_binds_assignment_replay(world):
    client, owner = world[1:]
    payload = assignment()
    datasets = ["tw_price_daily", "tw_broker_top"]
    payload["meeting_action"]["required_data"] = datasets
    ticket = create(world, payload)
    progressed = advance(command(world, ticket, "start"))
    assert create(world, payload) == progressed
    stored = owner._tickets_store.get(ticket["ticket_id"])
    assert stored["meeting_action"]["required_data"] == datasets
    assert len(stored["lifecycle_history"]) == 2
    for actor, roles in (("persona-1", ("persona",)), ("consultation-svc", ("service",))):
        detail = advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers(actor, roles)))
        page = advance(client.get(URL, params={"meeting_linked": True, "owner": "persona-1"},
                                  headers=headers(actor, roles)))
        assert detail["meeting_action"]["required_data"] == datasets
        assert page["data"][0]["meeting_action"]["required_data"] == datasets
    for changed in (["tw_price_daily"], ["licensed_report"], []):
        replay = copy.deepcopy(payload)
        replay["meeting_action"]["required_data"] = changed
        assert client.post(URL, json=replay, headers=headers()).status_code == 409
    assert client.post(URL, json=assignment(), headers=headers()).status_code == 409
    assert client.get(f"{URL}/{ticket['ticket_id']}", headers=headers(tenant="tenant-b")).status_code == 404
    assert client.get(f"{URL}/{ticket['ticket_id']}", headers=headers("other-persona", ("persona",))).status_code == 404
    foreign_page = advance(client.get(URL, params={"meeting_linked": True}, headers=headers(tenant="tenant-b")))
    assert foreign_page["data"] == []
    assert owner._tickets_store.get(ticket["ticket_id"]) == stored


@pytest.mark.parametrize("datasets", [None, "tw_price_daily", {}, [1], [True], [[]], [""], [" "],
    ["x" * 257], ["x"] * 9, ["tw_price_daily", " tw_price_daily "], ["文" * 255 + str(i) for i in range(3)]])
def test_required_data_rejects_invalid_or_unbounded_identifiers_before_write(world, datasets):
    payload = assignment()
    payload["meeting_action"]["required_data"] = datasets
    response = world[1].post(URL, json=payload, headers=headers())
    assert response.status_code == 400, response.text
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {world[2]._tickets_store.table}").fetchone()[0] == 0


def test_required_data_omission_and_legacy_and_ordinary_tickets_stay_unchanged(world):
    legacy = create(world)
    assert "required_data" not in legacy["meeting_action"]
    assert create(world) == legacy
    stored = world[2]._tickets_store.get(legacy["ticket_id"])
    assert stored["assignment_digest"] == world[2]._action_digest({k: stored[k] for k in
        ("meeting_action", "tenant_id", "title", "description", "priority", "owner")})
    expanded = assignment()
    expanded["meeting_action"]["required_data"] = []
    assert world[1].post(URL, json=expanded, headers=headers()).status_code == 409
    explicit_empty = assignment("2")
    explicit_empty["meeting_action"]["required_data"] = []
    assert create(world, explicit_empty)["meeting_action"]["required_data"] == []
    boundary = assignment("3")
    boundary["meeting_action"]["required_data"] = [str(i) + "x" * 255 for i in range(8)]
    assert create(world, boundary)["meeting_action"]["required_data"] == boundary["meeting_action"]["required_data"]
    page = advance(world[1].get(URL, params={"meeting_linked": True}, headers=headers()))
    old_row = next(row for row in page["data"] if row["ticket_id"] == legacy["ticket_id"])
    assert "required_data" not in old_row["meeting_action"]
    ordinary = advance(world[1].post(URL, json={"title": "Ordinary evidence-only research"}))
    assert "meeting_action" not in ordinary
    assert world[2]._tickets_store.get(legacy["ticket_id"]) == stored


def test_capable_persona_submits_returned_corrected_then_reviewer_accepts(world):
    client = world[1]
    ticket = create(world)
    first = note(world, ticket)
    assert note(world, ticket) == first
    submitted = advance(command(world, ticket, "submit", evidence_refs=[first]))
    assert submitted["status"] == "in_progress" and submitted["action_state"] == "submitted"
    assert not submitted["allowedActions"]["canClose"]
    assert command(world, submitted, "accept", reason="Self review", review_source="mtg-next").status_code == 403
    assert client.patch(f"{URL}/{ticket['ticket_id']}", headers=headers(), json={"status": "closed"}).status_code == 400
    returned = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                               reason="Add source for alternative B", review_source="mtg-week-48"))
    second = note(world, returned, key="corrected", body="A and B compared with sources X and Y.")
    corrected = advance(command(world, returned, "submit", evidence_refs=[second]))
    accepted = advance(command(world, corrected, "accept", actor="consultation-svc", roles=("service",),
                                reason="Both alternatives compared against criterion", review_source="mtg-week-49"))
    assert accepted["status"] == "closed" and accepted["action_state"] == "accepted"
    assert accepted["owner"] == "persona-1" and accepted["required_actor"] is None
    assert accepted["lifecycle_history"][2]["review_decision"]["reason"] == "Add source for alternative B"
    assert accepted["lifecycle_history"][1]["evidence_refs"][0]["artifact_id"] == first["artifact_id"]
    assert accepted["evidence_refs"][0]["artifact_id"] == second["artifact_id"]
    retry = command(world, corrected, "accept", actor="consultation-svc", roles=("service",),
                    reason="Both alternatives compared against criterion", review_source="mtg-week-49")
    assert advance(retry)["revision"] == accepted["revision"]
    assert command(world, accepted, "start").status_code == 409
    assert len(advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers()))["lifecycle_history"]) == 5


def test_blocked_persona_human_evidence_resumes_original_owner_and_id(world):
    ticket = create(world)
    blocked = advance(command(world, ticket, "request_input", reason="Supply licensed report excerpt", actor="operator", roles=("operator",), human_actor_id="human-1"))
    assert blocked["required_actor"] == "human-1"
    params = {"meeting_linked": "true", "human_actionable": "true"}
    inbox = advance(world[1].get(URL, params=params, headers=headers("human-1", ("viewer",))))["data"]
    assert inbox[0]["ticket_id"] == ticket["ticket_id"] and inbox[0]["action_state"] == "waiting_for_input"
    human = note(world, blocked, actor="human-1", roles=("human",), body="Permitted excerpt with usage authorization from licensed source.")
    assert command(world, blocked, "provide_input", actor="human-2", roles=("human",), evidence_refs=[human]).status_code in (403, 404)
    assert command(world, blocked, "provide_input", actor="human-1", roles=("human",), evidence_refs=[]).status_code == 400
    resumed = advance(command(world, blocked, "provide_input", actor="human-1", roles=("human",), evidence_refs=[human]))
    assert advance(world[1].get(URL, params=params, headers=headers("human-1", ("viewer",))))["data"] == []
    assert resumed["owner"] == "persona-1" and resumed["required_actor"] == "persona-1"
    assert resumed["ticket_id"] == ticket["ticket_id"] and resumed["action_state"] == "in_progress"
    assert command(world, resumed, "submit", evidence_refs=[{"kind": "membership_ack", "artifact_id": "joined"}]).status_code == 403
    result = note(world, resumed, key="result")
    submitted = advance(command(world, resumed, "submit", actor="persona-pool-cycle", roles=("viewer",), evidence_refs=[result]))
    accepted = advance(command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                                reason="Analysis meets the criterion using permitted input", review_source="mtg-week-48"))
    assert accepted["human_input"]["provided_by"] == "human-1"
    assert accepted["lifecycle_history"][-2]["transitioned_by"] == "persona-pool-cycle"
    assert accepted["lifecycle_history"][-2]["accountable_owner"] == "persona-1"


def test_direct_human_assignment_submit_return_and_accept_uses_original_owner(world):
    client = world[1]
    payload = assignment("direct-human", owner="human-1")
    payload["meeting_action"]["assignee_kind"] = "human"
    ticket = create(world, payload)
    params = {"meeting_linked": "true", "human_actionable": "true"}

    def inbox():
        return advance(client.get(URL, params=params, headers=headers("human-1", ("viewer",))))["data"]

    assert ticket["action_state"] == "open" and ticket["required_actor"] == "human-1"
    assert inbox()[0]["ticket_id"] == ticket["ticket_id"]
    assert inbox()[0]["description"] == payload["description"]
    ordinary_page = advance(client.get(URL, params={"meeting_linked": "true"}, headers=headers("human-1", ("viewer",))))
    assert "description" not in ordinary_page["data"][0]
    started = advance(command(world, ticket, "start", actor="human-1", roles=("viewer",)))
    assert inbox()[0]["revision"] == started["revision"]
    result = note(world, started, actor="human-1", roles=("viewer",))
    submitted = advance(command(world, started, "submit", actor="human-1", roles=("viewer",), evidence_refs=[result]))
    assert submitted["action_state"] == "submitted" and inbox() == []
    assert submitted["status"] == "in_progress" and submitted["required_actor"] == "consultation-svc"
    returned = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                               reason="Compare the other alternative", review_source="mtg-week-48"))
    assert inbox()[0]["action_state"] == "returned" and inbox()[0]["revision"] == returned["revision"]
    assert returned["required_actor"] == "human-1"
    corrected = note(world, returned, actor="human-1", roles=("viewer",), key="corrected", body="Both alternatives compared.")
    resubmitted = advance(command(world, returned, "submit", actor="human-1", roles=("viewer",), evidence_refs=[corrected]))
    accepted = advance(command(world, resubmitted, "accept", actor="consultation-svc", roles=("service",),
                                reason="Both alternatives meet criterion", review_source="mtg-week-49"))
    assert inbox() == [] and accepted["action_state"] == "accepted"
    assert accepted["owner"] == "human-1" and accepted["ticket_id"] == ticket["ticket_id"]
    assert len(accepted["lifecycle_history"]) == 6


def inline_report(body="Report A and B: A has the supported risk assumptions."):
    return {"title": "Human comparison", "body": body, "source_refs": ["licensed-report:page-3"]}


def note_count(world):
    store = world[2]._notes_store
    with store._connect() as conn:
        return conn.execute(f"SELECT count(*) FROM {store.table}").fetchone()[0]


def human_assignment(world):
    payload = assignment("inline-human", owner="human-1")
    payload["meeting_action"]["assignee_kind"] = "human"
    return create(world, payload)


def test_inline_human_submission_persists_real_body_on_original_ticket(world):
    client, owner = world[1:]
    ticket = human_assignment(world)
    report = inline_report()
    submit = lambda: command(world, ticket, "submit", actor="human-1", roles=("viewer",),
                             key="human-report", evidence_note=report)
    submitted = advance(submit())
    assert submitted["ticket_id"] == ticket["ticket_id"] and submitted["action_state"] == "submitted"
    assert submitted["status"] != "closed" and submitted["revision"] == 1
    body = submitted["evidence_notes"][0]
    assert body == {**report, "note_id": submitted["evidence_refs"][0]["artifact_id"],
        "actor_id": "human-1", "tenant_id": "tenant-a", "ticket_id": ticket["ticket_id"],
        "checksum": submitted["evidence_refs"][0]["checksum"]}
    saved = owner._notes_store.get(body["note_id"])
    assert saved["body"] == report["body"] and saved["_meeting_binding"]["actor_id"] == "human-1"
    assert "evidence_notes" not in owner._tickets_store.get(ticket["ticket_id"])
    assert advance(submit()) == submitted and note_count(world) == 1
    assert advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers())) == submitted
    assert advance(client.get(f"/api/research/notes/{body['note_id']}", headers=headers()))["body"] == report["body"]
    returned = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                               reason="Include fees", review_source="mtg-week-48"))
    corrected = inline_report("After fees, alternative B has the supported net return.")
    resubmitted = advance(command(world, returned, "submit", actor="human-1", roles=("viewer",),
                                 key="human-report-corrected", evidence_note=corrected))
    assert note_count(world) == 2 and resubmitted["evidence_notes"][0]["body"] == corrected["body"]
    assert owner._notes_store.get(body["note_id"])["body"] == report["body"]
    accepted = advance(command(world, resubmitted, "accept", actor="consultation-svc", roles=("service",),
                               reason="Fee comparison satisfies criterion", review_source="mtg-week-49"))
    assert accepted["action_state"] == "accepted" and accepted["lifecycle_history"][1]["transitioned_by"] == "human-1"


def test_inline_human_input_resumes_persona_and_recovers_lost_response(world):
    client = world[1]
    blocked = advance(command(world, create(world), "request_input", reason="Supply report excerpt",
                              actor="operator", roles=("operator",), human_actor_id="human-1"))
    provide = lambda: command(world, blocked, "provide_input", actor="human-1", roles=("human",),
                              key="report-input", evidence_note=inline_report())
    resumed = advance(provide())
    assert resumed["owner"] == resumed["required_actor"] == "persona-1"
    assert resumed["action_state"] == "in_progress" and resumed["revision"] == 2
    assert resumed["human_input"]["provided_by"] == "human-1"
    assert resumed["evidence_notes"][0]["body"] == inline_report()["body"]
    assert advance(provide()) == resumed and note_count(world) == 1
    for actor, roles in (("persona-1", ("persona",)), ("consultation-svc", ("service",))):
        assert advance(client.get(f"{URL}/{blocked['ticket_id']}", headers=headers(actor, roles))) == resumed
    # Exact reply recovery does not grant the provider later read/list or write access.
    assert client.get(f"{URL}/{blocked['ticket_id']}", headers=headers("human-1", ("human",))).status_code == 404
    assert command(world, resumed, "submit", actor="human-1", roles=("human",),
                   evidence_note=inline_report()).status_code == 404
    submitted = advance(command(world, resumed, "submit", evidence_note=inline_report("Private later Persona result")))
    assert submitted["ticket_id"] == blocked["ticket_id"] and submitted["action_state"] == "submitted"
    assert advance(provide()) == resumed  # recover original response without later Persona content
    assert note_count(world) == 2
    accepted = advance(command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                               reason="Verified later private result", review_source="mtg-week-48"))
    assert advance(provide()) == resumed and note_count(world) == 2
    assert client.get(f"{URL}/{accepted['ticket_id']}", headers=headers("human-1", ("human",))).status_code == 404


def test_inline_note_denied_stale_invalid_and_conflicting_commands_do_not_write(world):
    client, owner = world[1:]
    ticket = human_assignment(world)
    report = inline_report()
    for actor, roles in (("other-human", ("human",)), ("consultation-svc", ("service",))):
        assert command(world, ticket, "submit", actor=actor, roles=roles, evidence_note=report).status_code in {403, 404}
    for fields in ({"expected_revision": 99}, {"evidence_note": None},
                   {"evidence_note": {"title": "Empty", "body": " "}},
                   {"evidence_note": {**report, "actor_id": "forged"}},
                   {"evidence_note": {**report, "body": "x" * 12001}},
                   {"evidence_note": {**report, "source_refs": ["x"] * 9}},
                   {"evidence_note": {**report, "body": "文" * 6000}},
                   {"evidence_refs": [{"kind": "research_note", "artifact_id": "missing"}]}):
        patch = {"action": "submit", "expected_revision": ticket["revision"], "idempotency_key": "report",
                 "evidence_note": report, **fields}
        response = client.patch(f"{URL}/{ticket['ticket_id']}", headers=headers("human-1", ("viewer",)), json={"patch": patch})
        assert response.status_code in {400, 403, 409}, response.text
        assert note_count(world) == 0
    forged = client.patch(f"{URL}/{ticket['ticket_id']}", headers=headers("human-1", ("viewer",)),
        json={"actor_id": "human-2", "patch": {"action": "submit", "expected_revision": 0,
            "idempotency_key": "report", "evidence_note": report}})
    assert forged.status_code == 403 and note_count(world) == 0
    foreign = client.patch(f"{URL}/{ticket['ticket_id']}", headers=headers("human-1", ("viewer",), "tenant-b"),
        json={"patch": {"action": "submit", "expected_revision": 0, "idempotency_key": "report", "evidence_note": report}})
    assert foreign.status_code == 404 and note_count(world) == 0
    submitted = advance(command(world, ticket, "submit", actor="human-1", roles=("viewer",), key="report", evidence_note=report))
    assert command(world, ticket, "submit", actor="human-1", roles=("viewer",), key="report",
                   evidence_note=inline_report("Conflicting report")).status_code == 409
    assert command(world, ticket, "submit", actor="human-1", roles=("viewer",), key="different",
                   evidence_note=report).status_code == 409
    assert note_count(world) == 1
    assert owner._tickets_store.get(ticket["ticket_id"])["revision"] == submitted["revision"]
    assert client.get(f"{URL}/{ticket['ticket_id']}", headers=headers("unrelated", ("viewer",))).status_code == 404
    assert client.get(f"/api/research/notes/{submitted['evidence_notes'][0]['note_id']}",
                      headers=headers("unrelated", ("viewer",))).status_code == 404


def test_inline_provider_requires_existing_input_permission_before_note_write(world):
    ticket = advance(command(world, create(world), "request_input", reason="Supply report", actor="operator", roles=("operator",), human_actor_id="human-1"))
    assert command(world, ticket, "provide_input", actor="human-1", roles=("viewer",),
                   evidence_note=inline_report()).status_code == 403
    assert note_count(world) == 0


def test_inline_note_and_ticket_rollback_together_and_retry_after_failure(world, monkeypatch):
    owner = world[2]
    ticket = human_assignment(world)
    original = owner._tickets_store.compare_and_set

    def fail_after_note(*args, **kwargs):
        # The actual owner note is visible inside this transaction, never committed alone.
        conn = kwargs["conn"]
        assert conn.execute(f"SELECT count(*) FROM {owner._notes_store.table}").fetchone()[0] == 1
        raise RuntimeError("simulated ticket write failure after note insert")

    monkeypatch.setattr(owner._tickets_store, "compare_and_set", fail_after_note)
    submit = lambda: command(world, ticket, "submit", actor="human-1", roles=("viewer",), key="recover", evidence_note=inline_report())
    with pytest.raises(RuntimeError, match="simulated ticket write failure"):
        submit()
    assert note_count(world) == 0 and owner._tickets_store.get(ticket["ticket_id"])["revision"] == 0
    monkeypatch.setattr(owner._tickets_store, "compare_and_set", original)
    submitted = advance(submit())
    assert submitted["revision"] == 1 and note_count(world) == 1
    assert advance(submit()) == submitted and note_count(world) == 1


def test_concurrent_inline_note_replays_commit_one_body_and_one_transition(world):
    ticket = human_assignment(world)
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: command(world, ticket, "submit", actor="human-1", roles=("viewer",),
            key="same-report", evidence_note=inline_report()), range(6)))
    results = [advance(r) for r in responses]
    assert all(r == results[0] for r in results) and note_count(world) == 1
    assert results[0]["revision"] == 1 and len(results[0]["lifecycle_history"]) == 2


def test_human_actionable_pages_push_down_filter_without_widening_visibility(world, monkeypatch):
    client, owner = world[1:]
    # These Persona rows are visible to the human reviewer but are not human
    # work. Force all of them before the actionable rows in keyset order.
    unrelated = []
    for i in range(24):
        payload = assignment(f"unrelated-{i}")
        payload["meeting_action"].update(meeting_id=f"mtg-persona-{i // 8}", reviewer_id="human-1")
        unrelated.append(create(world, payload))
    last_unrelated = max(t["ticket_id"] for t in unrelated)

    def late_assignment(kind, assignee, source):
        for i in range(10000):
            action_id = f"{source}-{i}"
            tid = "rt-action-" + owner._action_digest(["tenant-a", "mtg-human", action_id])[:32]
            if tid > last_unrelated:
                payload = assignment(action_id, owner=assignee)
                payload["meeting_action"].update(meeting_id="mtg-human", assignee_kind=kind)
                return create(world, payload)
        pytest.fail("could not place actionable fixture after unrelated rows")

    direct = [late_assignment("human", "human-1", f"direct-{i}") for i in range(3)]
    direct[1] = advance(command(world, direct[1], "start", actor="human-1", roles=("viewer",)))
    submitted = advance(command(world, direct[2], "submit", actor="human-1", roles=("viewer",),
                                evidence_refs=[note(world, direct[2], actor="human-1", roles=("viewer",))]))
    direct[2] = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                                reason="Add missing source", review_source="mtg-next"))
    waiting = advance(command(world, late_assignment("persona", "persona-1", "waiting"), "request_input",
                              reason="Supply licensed excerpt", actor="operator", roles=("operator",), human_actor_id="human-1"))
    foreign_human = late_assignment("human", "human-2", "other-human")
    foreign_waiting = advance(command(world, late_assignment("persona", "persona-1", "other-waiting"), "request_input",
                                      reason="Supply other authorization", actor="operator", roles=("operator",), human_actor_id="human-2"))
    foreign_tenant = assignment("other-tenant", owner="human-1")
    foreign_tenant["meeting_action"]["assignee_kind"] = "human"
    create(world, foreign_tenant, tenant="tenant-b")
    owner._tickets_store.put("legacy-human", {"ticket_id": "legacy-human", "owner": "human-1", "status": "open"})
    monkeypatch.setattr(owner._tickets_store, "list_all", lambda: pytest.fail("meeting pages must use bounded SQL"))

    params = {"meeting_linked": "true", "human_actionable": "true", "page_size": 2}
    expected = {t["ticket_id"] for t in [*direct, waiting]}
    seen = []
    while True:
        page = advance(client.get(URL, params=params, headers=headers("human-1", ("viewer",))))
        assert len(page["data"]) == 2
        seen.extend(t["ticket_id"] for t in page["data"])
        for ticket in page["data"]:
            assert ticket["revision"] == next(t["revision"] for t in [*direct, waiting] if t["ticket_id"] == ticket["ticket_id"])
        token = page["page_info"]["next_page_token"]
        if not token:
            break
        # The new filter, authenticated actor, and existing filters all bind
        # the cursor. A cursor cannot continue a differently scoped queue.
        for changes, auth in [({"human_actionable": "false"}, headers("human-1", ("viewer",))),
                              ({"owner": "human-1"}, headers("human-1", ("viewer",))),
                              ({}, headers("human-2", ("viewer",))),
                              ({}, headers("human-1", ("viewer",), "tenant-b"))]:
            assert client.get(URL, params={**params, "page_token": token, **changes}, headers=auth).status_code == 400
        params["page_token"] = token
    assert seen == sorted(expected) and len(seen) == len(expected)

    params.pop("page_token", None)
    params["page_size"] = 100
    all_visible = expected | {foreign_human["ticket_id"], foreign_waiting["ticket_id"]}
    for actor, roles in (("operator-1", ("operator",)), ("admin-1", ("admin",)), ("consultation-svc", ("service",))):
        rows = advance(client.get(URL, params=params, headers=headers(actor, roles)))["data"]
        assert {t["ticket_id"] for t in rows} == all_visible
    assert advance(client.get(URL, params=params, headers=headers("stranger", ("viewer",))))["data"] == []
    assert {t["ticket_id"] for t in advance(client.get(URL, params=params, headers=headers("human-2", ("viewer",))))["data"]} == {
        foreign_human["ticket_id"], foreign_waiting["ticket_id"]}
    filtered = advance(client.get(URL, params={**params, "owner": "human-1", "meeting_type": "MT-1",
        "subject_ref": "pool-1", "due_before": "2026-12-01T00:00:00Z", "action_state": "open,returned"},
        headers=headers("human-1", ("viewer",))))["data"]
    assert {t["ticket_id"] for t in filtered} == {direct[0]["ticket_id"], direct[2]["ticket_id"]}


def test_human_actionable_requires_meeting_query_auth_and_preserves_ordinary_lists(world):
    client, owner = world[1:]
    ordinary = advance(client.post(URL, json={"title": "Existing ordinary work", "owner": "human-1"}))
    assert client.get(URL, params={"human_actionable": "true"}).status_code == 400
    assert client.get(URL, params={"meeting_linked": "true", "human_actionable": "true"}).status_code == 401
    for params in ({}, {"human_actionable": "false"}):
        assert advance(client.get(URL, params=params))[0]["ticket_id"] == ordinary["ticket_id"]
    from services.research.write_owner import MeetingActionError
    with pytest.raises(MeetingActionError, match="meeting_linked=true"):
        owner.list_research_tickets(human_actionable=True)


def test_tenant_actor_role_and_legacy_boundaries(world):
    client, owner = world[1:]
    ticket = create(world); tid = ticket["ticket_id"]
    assert client.get(f"{URL}/{tid}").status_code == 401
    assert client.get(f"{URL}/{tid}", headers=headers(tenant="tenant-b")).status_code == 404
    assert client.get(f"{URL}/{tid}", headers=headers("stranger", ("viewer",))).status_code == 404
    assert client.get(f"{URL}/{tid}", headers={**headers(tenant="tenant-b"), "X-Tenant-Id": "tenant-a"}).status_code == 403
    assert client.post(URL, json={**assignment("2"), "actor_id": "forged"}, headers=headers()).status_code == 403
    assert client.post(URL, json={**assignment("2"), "tenant_id": "tenant-b"}, headers=headers()).status_code == 403
    assert client.post(URL, json=assignment("2"), headers=headers("someone", ("viewer",))).status_code == 403
    assert client.post(URL, json=assignment("2")).status_code == 401
    forged = headers(); forged["Authorization"] += "tampered"
    assert client.get(f"{URL}/{tid}", headers=forged).status_code == 401
    assert client.get(URL, params={"meeting_linked": "true"}).status_code == 401
    ordinary = advance(client.post(URL, json={"title": "Historical ordinary ticket", "owner": "alice"}))
    assert advance(client.patch(f"{URL}/{ordinary['ticket_id']}", json={"status": "closed"}))["status"] == "closed"
    owner._tickets_store.put("legacy-missing-tenant", {"ticket_id": "legacy-missing-tenant", "owner": "persona-1", "status": "open"})
    listed = advance(client.get(URL))
    assert len(listed) == 2 and tid not in {t["ticket_id"] for t in listed}
    scoped = advance(client.get(URL, params={"meeting_linked": "true"}, headers=headers()))
    assert [r["ticket_id"] for r in scoped["data"]] == [tid]
    assert advance(client.get(URL, params={"meeting_linked": "true"}, headers=headers(tenant="tenant-b")))["data"] == []


def test_evidence_rechecked_and_notes_cannot_forge_or_overwrite_scope(world):
    module, client, owner = world
    ticket = create(world)
    module.store.put_artifact({"artifact_id": "foreign", "tenant_id": "tenant-b", "checksum": "sha256:foreign"})
    module.store.put_artifact({"artifact_id": "unbound", "checksum": "sha256:unbound"})
    for artifact_id in ("foreign", "unbound", "missing"):
        assert command(world, ticket, "submit", evidence_refs=[{"kind": "research_artifact", "artifact_id": artifact_id}]).status_code == 403
    assert command(world, ticket, "submit", evidence_refs=[{"kind": "research_artifact", "artifact_id": "foreign", "verified": True}]).status_code == 400
    ref = note(world, ticket)
    assert client.post("/api/research/notes", json={"note_id": ref["artifact_id"], "body": "overwrite"}).status_code in (400, 409)
    assert client.post("/api/research/notes", json={"_meeting_binding": {"tenant_id": "tenant-a"}}).status_code == 400
    assert client.get(f"/api/research/notes/{ref['artifact_id']}").status_code == 401
    assert client.get(f"/api/research/notes/{ref['artifact_id']}", headers=headers(tenant="tenant-b")).status_code == 404
    assert advance(client.get("/api/research/notes")) == []
    submitted = advance(command(world, ticket, "submit", evidence_refs=[ref]))
    record = owner._notes_store.get(ref["artifact_id"])
    assert owner._notes_store.delete_if_matches(ref["artifact_id"], record)
    assert command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                   reason="Must resolve again", review_source="mtg-next").status_code == 403
    same = advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers()))
    assert same["revision"] == submitted["revision"] and same["action_state"] == "submitted"


def test_stale_and_simultaneous_transitions_do_not_lose_history(world):
    ticket = create(world)
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda i: command(world, ticket, "start", key=f"start-{i}"), range(6)))
    assert sum(r.status_code == 200 for r in responses) == 1
    assert {r.status_code for r in responses} <= {200, 409}
    current = advance(world[1].get(f"{URL}/{ticket['ticket_id']}", headers=headers()))
    assert current["revision"] == 1 and len(current["lifecycle_history"]) == 2
    result = note(world, current)
    submitted = advance(command(world, current, "submit", evidence_refs=[result]))
    assert command(world, current, "submit", evidence_refs=[result], key="different").status_code == 409
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
            reason="Meets criterion", review_source="mtg-48", key="same-accept"), range(6)))
    assert {r.status_code for r in responses} == {200}
    assert {r.json()["revision"] for r in responses} == {3}
    assert command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                   reason="Conflicting replay", review_source="mtg-48", key="same-accept").status_code == 409
    fresh_owner = ResearchWriteOwner(dsn=world[2].dsn, schema=world[2].schema)
    persisted = fresh_owner._tickets_store.get(ticket["ticket_id"])
    assert persisted["action_state"] == "accepted" and len(persisted["lifecycle_history"]) == 4


def test_series_filters_bounded_keyset_pages_and_overdue_across_periods(world):
    client = world[1]
    tickets = [create(world, assignment(str(i))) for i in range(5)]
    create(world, assignment("other-series", subject="pool-2"))
    create(world, assignment("other-owner", owner="persona-2"))
    create(world, assignment("other-tenant"), tenant="tenant-b")
    params = {"meeting_linked": "true", "meeting_type": "MT-1", "subject_ref": "pool-1", "owner": "persona-1",
              "due_before": "2026-12-30T00:00:00Z", "page_size": 2}
    ids = []
    while True:
        page = advance(client.get(URL, params=params, headers=headers()))
        assert len(page["data"]) <= 2
        ids.extend(r["ticket_id"] for r in page["data"])
        token = page["page_info"]["next_page_token"]
        if not token:
            break
        assert client.get(URL, params={**params, "page_token": token, "subject_ref": "other"}, headers=headers()).status_code == 400
        params["page_token"] = token
    assert set(ids) == {t["ticket_id"] for t in tickets} and len(ids) == 5
    assert client.get(URL, params={"meeting_linked": "true", "page_size": 101}, headers=headers()).status_code == 422
    assert client.get(URL, params={"meeting_linked": "true", "due_before": "bad"}, headers=headers()).status_code == 400
    assert client.get(URL, params={"subject_ref": "pool-1"}, headers=headers()).status_code == 400
    params.pop("page_token", None)
    assert advance(client.get(URL, params={**params, "subject_ref": "' OR TRUE --"}, headers=headers()))["data"] == []
    submitted = advance(command(world, tickets[0], "submit", evidence_refs=[note(world, tickets[0])]))
    # Inclusive timestamp boundary avoids losing submissions in the same timestamp unit.
    page = advance(client.get(URL, params={**params, "action_state": "submitted", "submitted_after": submitted["submitted_at"]}, headers=headers()))
    assert [r["ticket_id"] for r in page["data"]] == [submitted["ticket_id"]]
    personal = advance(client.get(URL, params={"meeting_linked": "true"}, headers=headers("persona-2", ("persona",))))
    assert len(personal["data"]) == 1 and personal["data"][0]["owner"] == "persona-2"


def test_ticket_note_and_history_byte_measurements(world):
    ticket = create(world)
    result = note(world, ticket)
    submitted = advance(command(world, ticket, "submit", evidence_refs=[result]))
    accepted = advance(command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                                reason="Comparison has citations for both alternatives", review_source="mtg-week-48"))
    owner = world[2]
    with owner._tickets_store._connect() as conn:
        row = conn.execute(f"SELECT octet_length(payload::text), octet_length((payload->'lifecycle_history')::text), jsonb_array_length(payload->'lifecycle_history') FROM {owner._tickets_store.table}").fetchone()
        note_bytes = conn.execute(f"SELECT octet_length(payload::text) FROM {owner._notes_store.table}").fetchone()[0]
    measured = {"source": "local Postgres 16 actual HTTP fixture; not hosted measurement", "tickets": 1,
                "ticket_jsonb_text_bytes": row[0], "history_bytes": row[1], "history_count": row[2],
                "notes": 1, "note_jsonb_text_bytes": note_bytes, "writes": {"ticket_insert": 1, "ticket_updates": 2, "note_insert": 1}}
    print("MEETING_ACTION_MEASURE=" + json.dumps(measured, sort_keys=True))
    assert row[0] < owner._ACTION_MAX_BYTES and row[2] == 3
    assert note_bytes < 16384


def test_owner_rejects_malformed_and_forged_commands_without_mutation(world):
    client = world[1]
    ticket = create(world)
    for fields in ({"action": {"status": "closed"}}, {"action": "submit", "evidence_refs": []},
                   {"action": "request_input", "reason": "", "human_actor_id": "operator"},
                   {"action": "start", "expected_revision": True},
                   {"action": "start", "owner": "other"}):
        response = command(world, ticket, "start", **{k: v for k, v in fields.items() if k != "action"}) if fields["action"] == "start" else client.patch(
            f"{URL}/{ticket['ticket_id']}", headers=headers("persona-1", ("persona",)),
            json={"patch": {"expected_revision": 0, "idempotency_key": "malformed", **fields}})
        assert response.status_code in (400, 409), response.text
    wrong_actor = client.patch(f"{URL}/{ticket['ticket_id']}", headers=headers("persona-1", ("persona",)),
                              json={"actor_id": "persona-2", "patch": {"action": "start", "expected_revision": 0, "idempotency_key": "forged"}})
    assert wrong_actor.status_code == 403
    assert client.post(URL, headers=headers("consultation-svc", ("viewer",)), json=assignment("view-only")).status_code == 403
    assert advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers()))["revision"] == 0


def test_different_ticket_notes_and_conflicting_note_replays_are_rejected(world):
    ticket = create(world)
    ref = note(world, ticket)
    other = create(world, assignment("other"))
    assert command(world, other, "submit", evidence_refs=[ref]).status_code == 403
    duplicate = world[1].post("/api/research/notes", headers=headers("persona-1", ("persona",)), json={
        "meeting_ticket_id": ticket["ticket_id"], "idempotency_key": "analysis", "title": "Changed", "body": "Different result"})
    assert duplicate.status_code == 409
    # Local saved outputs are resolved through the same real scoped owner used
    # by GET /api/research/artifacts, without accepting caller-provided URLs.
    world[0].store.put_artifact({"artifact_id": "saved-1", "tenant_id": "tenant-a", "checksum": "sha256:recorded"})
    submitted = advance(command(world, ticket, "submit", evidence_refs=[{"kind": "research_artifact", "artifact_id": "saved-1"}]))
    world[0].store.put_artifact({"artifact_id": "saved-1", "tenant_id": "tenant-a", "checksum": "sha256:changed"})
    assert command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                   reason="Cannot accept changed evidence", review_source="mtg-48").status_code == 409


def test_generic_experiment_link_never_mutates_meeting_obligation(world):
    client = world[1]
    ticket = create(world)
    experiment = advance(client.post("/api/research/experiments", json={"ticket_id": ticket["ticket_id"], "experiment_name": "Legacy caller"}))
    advance(client.post(f"/api/research/experiments/{experiment['experiment_id']}/cancel", json={"actor_id": "legacy"}))
    advance(client.post(f"/api/research/experiments/{experiment['experiment_id']}/retry", json={"actor_id": "legacy", "idempotency_key": "retry-1"}))
    current = advance(client.get(f"{URL}/{ticket['ticket_id']}", headers=headers()))
    assert current == ticket


def test_assignment_and_note_count_caps_preserve_existing_retries(world, monkeypatch):
    monkeypatch.setattr(world[2], "_ACTION_PER_MEETING_MAX", 2)
    one = create(world, assignment("one"))
    create(world, assignment("two"))
    assert world[1].post(URL, headers=headers(), json=assignment("three")).status_code == 409
    assert create(world, assignment("one"))["ticket_id"] == one["ticket_id"]
    monkeypatch.setattr(world[2], "_ACTION_NOTES_PER_TICKET_MAX", 1)
    first = note(world, one)
    assert note(world, one) == first
    response = world[1].post("/api/research/notes", headers=headers("persona-1", ("persona",)), json={
        "meeting_ticket_id": one["ticket_id"], "idempotency_key": "new", "title": "Extra", "body": "Extra"})
    assert response.status_code == 409
    submitted = advance(command(world, one, "submit", evidence_refs=[first]))
    assert submitted["action_state"] == "submitted"


def test_read_only_acceptance_probe_uses_real_owner_http(world):
    ticket = create(world)
    submitted = advance(command(world, ticket, "submit", evidence_refs=[note(world, ticket)]))
    accepted = advance(command(world, submitted, "accept", actor="consultation-svc", roles=("service",),
                                reason="Meets criterion", review_source="mtg-48"))
    path = Path(__file__).resolve().parents[3] / "docs/deployment/evidence/RESEARCH-MEETING-ACTION-TICKETS-20261123/probe.py"
    spec = importlib.util.spec_from_file_location("meeting_action_probe", path)
    probe = importlib.util.module_from_spec(spec); spec.loader.exec_module(probe)
    def fetch(path, query):
        return advance(world[1].get(path, params=query, headers=headers()))
    result = probe.inspect("http://testserver", "tenant-a", accepted["ticket_id"], "unused", "accepted", fetch)
    assert result["read_only"] is True and result["series_ticket_count"] == 1
    assert result["verified_note_count"] == 1
    def missing_body(path, query):
        result = fetch(path, query)
        if path.startswith(URL + "/"):
            result["evidence_notes"][0]["body"] = ""
        return result
    with pytest.raises(AssertionError):
        probe.inspect("http://testserver", "tenant-a", accepted["ticket_id"], "unused", "accepted", missing_body)
    assert advance(world[1].get(f"{URL}/{ticket['ticket_id']}", headers=headers())) == accepted


def test_ordinary_unauthenticated_patch_preserves_nested_actor_id(world):
    client = world[1]
    ordinary = advance(client.post(URL, json={"title": "Ordinary ticket", "owner": "alice"}))
    updated = advance(client.patch(f"{URL}/{ordinary['ticket_id']}",
                                   json={"patch": {"status": "in_progress", "actor_id": "quant-1"}}))
    assert updated["lifecycle_history"][-1]["transitioned_by"] == "quant-1"


def legacy_internal_request(world, *, recipient="consultation-svc", payload=None, ticket=None):
    """Isolated pre-fix row fixture, never an operational repair path.

    Same HTTP-created ticket/history as the old persona-pool-cycle command;
    replace only the unchecked recipient as the old writer used to allow.
    """
    ticket = ticket or create(world, payload)
    waiting = advance(command(world, ticket, "request_input", actor="persona-pool-cycle", roles=("service",),
        human_actor_id="operator", reason="Owner source reads returned HTTP 400; baseline needs verification"))
    row = world[2]._tickets_store.get(ticket["ticket_id"])
    row["required_actor"] = recipient
    row["input_request"]["human_actor_id"] = recipient
    row["lifecycle_history"][-1]["input_request"]["human_actor_id"] = recipient
    patch = {"action": "request_input", "expected_revision": ticket["revision"],
             "idempotency_key": f"request_input-{ticket['revision']}",
             "human_actor_id": recipient, "reason": row["input_request"]["reason"]}
    row["lifecycle_history"][-1]["command_digest"] = world[2]._action_digest(["persona-pool-cycle", patch])
    world[2]._tickets_store.put(ticket["ticket_id"], row)
    return advance(world[1].get(f"{URL}/{ticket['ticket_id']}", headers=headers()))


@pytest.mark.parametrize("actor,roles", [("persona-1", ("persona",)),
    ("persona-pool-cycle", ("viewer",)), ("persona-pool-cycle", ("service", "operator")),
    ("other-service", ("service", "operator")), ("other-service", ("service",))])
@pytest.mark.parametrize("recipient", ["consultation-svc", "persona-pool-cycle", "persona-1", "invented-human", "foreign-user"])
def test_normal_callers_cannot_select_unverified_human(world, actor, roles, recipient):
    ticket = create(world)
    before = world[2]._tickets_store.get(ticket["ticket_id"])
    denied = command(world, ticket, "request_input", actor=actor, roles=roles,
                     human_actor_id=recipient, reason="Supply licensed observations")
    assert denied.status_code == (404 if roles == ("service",) else 403), denied.text
    assert world[2]._tickets_store.get(ticket["ticket_id"]) == before


def test_operator_inbox_request_reply_and_concurrent_recovery(world):
    original = legacy_internal_request(world)
    assert original["revision"] == 1 and original["reviewer_id"] == original["required_actor"] == "consultation-svc"
    before = copy.deepcopy(world[2]._tickets_store.get(original["ticket_id"]))
    fields = {"resolution": "operator_input", "reason": "Reads recovered; licensed health window remains missing",
              "missing_requirement": "Supply the licensed timestamped health-window observations"}
    def repair(key="recover-original"):
        return command(world, original, "recover_input_recipient", actor="staffed-operator", roles=("operator",),
                       key=key, **fields)
    # Same actor/key under contention produces one transition, no extra human task.
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: repair(), range(6)))
    assert {r.status_code for r in responses} == {200}, [r.text for r in responses]
    repaired = responses[0].json()
    assert all(r.json() == repaired for r in responses)
    assert repaired["ticket_id"] == original["ticket_id"] and repaired["revision"] == 2
    assert repaired["required_actor"] == repaired["input_request"]["human_actor_id"] == "operator"
    assert repaired["input_request"]["reason"] == fields["missing_requirement"]
    assert repaired["lifecycle_history"][:2] == before["lifecycle_history"]
    for name in ("meeting_action", "reviewer_id", "owner", "evidence_refs", "human_input", "review_decision"):
        assert repaired.get(name) == original.get(name)
    assert repair("stale-new-key").status_code == 409
    params = {"meeting_linked": True, "human_actionable": True}
    inbox = advance(world[1].get(URL, params=params, headers=headers("staffed-operator", ("operator",))))
    assert [r["ticket_id"] for r in inbox["data"]] == [original["ticket_id"]]
    assert advance(world[1].get(URL, params=params, headers=headers("unrelated", ("viewer",))))["data"] == []
    resumed = advance(command(world, repaired, "provide_input", actor="staffed-operator", roles=("operator",),
        evidence_note=inline_report("Licensed observations supplied by the actual local-test operator")))
    assert resumed["ticket_id"] == original["ticket_id"] and resumed["required_actor"] == original["owner"]
    assert resumed["human_input"]["provided_by"] == "staffed-operator"
    assert advance(world[1].get(URL, params=params, headers=headers("staffed-operator", ("operator",))))["data"] == []
    assert advance(repair())["revision"] == resumed["revision"]  # exact replay never rewinds
    assert note_count(world) == 1
    with world[2]._tickets_store._connect() as conn:
        assert conn.execute(f"SELECT count(*) FROM {world[2]._tickets_store.table}").fetchone()[0] == 1


@pytest.mark.parametrize("actor,roles,tenant,status", [
    ("consultation-svc", ("service",), "tenant-a", 403),
    ("persona-pool-cycle", ("service", "operator"), "tenant-a", 403),
    ("persona-1", ("persona",), "tenant-a", 403),
    ("consultation-svc", ("reviewer",), "tenant-a", 403),
    ("unrelated", ("viewer",), "tenant-a", 404),
    ("staffed-operator", ("operator",), "tenant-b", 404),
])
def test_recovery_requires_same_tenant_human_operator(world, actor, roles, tenant, status):
    ticket = legacy_internal_request(world)
    before = world[2]._tickets_store.get(ticket["ticket_id"])
    patch = {"action": "recover_input_recipient", "expected_revision": 1, "idempotency_key": "repair",
             "resolution": "retry_persona", "reason": "Source read verified"}
    resp = world[1].patch(f"{URL}/{ticket['ticket_id']}", json={"patch": patch}, headers=headers(actor, roles, tenant))
    assert resp.status_code == status, resp.text
    assert world[2]._tickets_store.get(ticket["ticket_id"]) == before


@pytest.mark.parametrize("recipient", ["human-1", "foreign-user", "other-service"])
def test_recovery_leaves_unverified_and_named_human_history_untouched(world, recipient):
    ticket = legacy_internal_request(world, recipient=recipient)
    before = world[2]._tickets_store.get(ticket["ticket_id"])
    assert command(world, ticket, "recover_input_recipient", actor="operator", roles=("operator",),
                   resolution="retry_persona", reason="Attempted repair").status_code == 409
    assert world[2]._tickets_store.get(ticket["ticket_id"]) == before


def test_recovery_source_retry_is_not_human_evidence_or_acceptance(world):
    ticket = legacy_internal_request(world)
    def recover():
        return command(world, ticket, "recover_input_recipient", actor="operator", roles=("operator",),
            resolution="retry_persona", reason="Verified the exact three owner reads now return resolved evidence")
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: recover(), range(6)))
    repaired = advance(responses[0])
    assert all(advance(response) == repaired for response in responses)
    assert repaired["action_state"] == "in_progress" and repaired["required_actor"] == ticket["owner"]
    assert repaired["input_request"] is None
    assert repaired["human_input"] is None and repaired["review_decision"] is None
    assert repaired["evidence_refs"] == [] and repaired["reviewed_at"] is None
    assert repaired["lifecycle_history"][:2] == ticket["lifecycle_history"]
    event = repaired["lifecycle_history"][-1]
    assert event["input_request"] is None and event["transitioned_by"] == "operator"
    assert event["recipient_recovery"]["from_actor"] == ticket["input_request"]["human_actor_id"]
    assert len(repaired["lifecycle_history"]) == 3 and repaired["revision"] == 2
    assert advance(recover()) == repaired
    for actor, roles in (("operator", ("operator",)), (ticket["owner"], ("persona",))):
        auth = headers(actor, roles)
        detail = advance(world[1].get(f"{URL}/{ticket['ticket_id']}", headers=auth))
        page = advance(world[1].get(URL, params={"meeting_linked": True, "owner": ticket["owner"]}, headers=auth))
        assert detail == repaired
        assert len(page["data"]) == 1 and page["data"][0]["input_request"] is None
        assert page["data"][0]["required_actor"] == ticket["owner"]
    inbox = advance(world[1].get(URL, params={"meeting_linked": True, "human_actionable": True},
                               headers=headers("operator", ("operator",))))
    assert inbox["data"] == []
    assert world[2]._tickets_store.get(ticket["ticket_id"])["input_request"] is None
    assert note_count(world) == 0
    assert command(world, repaired, "recover_input_recipient", actor="operator", roles=("operator",),
                   resolution="retry_persona", reason="Again").status_code == 409
    submitted = advance(command(world, repaired, "submit", evidence_note=inline_report("Retried owner analysis")))
    assert submitted["input_request"] is None and submitted["human_input"] is None
    assert advance(recover()) == submitted  # Replay cannot restore the obsolete request after progress.


@pytest.mark.parametrize("resolution", ["retry_persona", "operator_input"])
def test_recovery_budget_and_capacity_preserve_original(world, resolution):
    ticket = legacy_internal_request(world)
    before = world[2]._tickets_store.get(ticket["ticket_id"])
    fields = {"resolution": resolution, "reason": "文" * (2000 if resolution == "retry_persona" else 600)}
    if resolution == "operator_input":
        fields["missing_requirement"] = "文" * 2000
    repaired = advance(command(world, ticket, "recover_input_recipient", actor="operator", roles=("operator",), **fields))
    after = world[2]._tickets_store.get(ticket["ticket_id"])
    event_bytes = len(json.dumps(after["lifecycle_history"][-1]).encode())
    growth = len(json.dumps(after).encode()) - len(json.dumps(before).encode())
    with world[2]._tickets_store._connect() as conn:
        pg_bytes = conn.execute(f"SELECT octet_length(payload::text) FROM {world[2]._tickets_store.table} WHERE record_id=%s",
                                (ticket["ticket_id"],)).fetchone()[0]
    print("RECIPIENT_BUDGET " + json.dumps({"resolution": resolution, "event_encoded_bytes": event_bytes,
        "row_growth_encoded_bytes": growth, "row_postgres_text_bytes": pg_bytes,
        "row_encoded_bytes": len(json.dumps(after).encode()), "history_entries": len(after["lifecycle_history"])}))
    assert len(after["lifecycle_history"]) == 3
    assert event_bytes < 20000 and growth < 30000 and pg_bytes < world[2]._ACTION_MAX_BYTES
    assert repaired["lifecycle_history"][:2] == ticket["lifecycle_history"]
    # At capacity, preserve the original obligation; neither recovery branch
    # creates notes, a second ticket nor a truncated audit trail.
    before["lifecycle_history"] = [copy.deepcopy(before["lifecycle_history"][0]) for _ in range(255)] + [before["lifecycle_history"][-1]]
    world[2]._tickets_store.put(ticket["ticket_id"], before)
    assert command(world, ticket, "recover_input_recipient", actor="operator", roles=("operator",),
                   key="capacity", **fields).status_code == 409
    assert world[2]._tickets_store.get(ticket["ticket_id"]) == before and note_count(world) == 0


@pytest.mark.parametrize("fields", [{}, {"resolution": "invented"}, {"resolution": "operator_input"},
    {"resolution": "retry_persona", "missing_requirement": "cannot substitute fake input"},
    {"resolution": "retry_persona", "reason": ""},
    {"resolution": "operator_input", "missing_requirement": "x" * 2001},
    {"resolution": "operator_input", "missing_requirement": "文" * 2000, "reason": "文" * 2000}])
def test_recovery_refuses_invalid_resolution_and_unbounded_commands(world, fields):
    ticket = legacy_internal_request(world)
    before = world[2]._tickets_store.get(ticket["ticket_id"])
    fields = {"reason": "Verified source read", **fields}
    response = command(world, ticket, "recover_input_recipient", actor="operator", roles=("operator",), **fields)
    assert response.status_code == 400, response.text
    assert world[2]._tickets_store.get(ticket["ticket_id"]) == before


def test_recovery_preserves_independent_return_feedback_and_prior_submission(world):
    ticket = create(world)
    submitted = advance(command(world, ticket, "submit", evidence_note=inline_report("Prior analysis")))
    returned = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
        reason="Add dated coverage and cite the exact baseline revision", review_source="mtg-next"))
    legacy = legacy_internal_request(world, ticket=returned)
    repaired = advance(command(world, legacy, "recover_input_recipient", actor="operator", roles=("operator",),
        resolution="retry_persona", reason="Verified technical source reads; retry the original correction"))
    assert repaired["review_decision"] == returned["review_decision"]
    assert repaired["evidence_refs"] == submitted["evidence_refs"]
    assert repaired["lifecycle_history"][:-1] == legacy["lifecycle_history"]
    assert repaired["owner"] == ticket["owner"] and repaired["meeting_action"] == ticket["meeting_action"]


@pytest.mark.parametrize("actor,roles", [("operator", ("human",)), ("operator", ("viewer",)),
    ("consultation-svc", ("service",)), ("other-service", ("service", "operator")),
    ("persona-pool-cycle", ("service", "operator"))])
def test_operator_inbox_alias_requires_a_real_human_operator_for_input(world, actor, roles):
    waiting = advance(command(world, create(world), "request_input", human_actor_id="operator",
                              reason="Supply licensed observations"))
    before = world[2]._tickets_store.get(waiting["ticket_id"])
    denied = command(world, waiting, "provide_input", actor=actor, roles=roles, evidence_note=inline_report())
    assert denied.status_code == 403, denied.text
    assert world[2]._tickets_store.get(waiting["ticket_id"]) == before and note_count(world) == 0


def test_meeting_note_retains_exact_equal_id_snapshot_references(world):
    ticket=create(world)
    refs=[{'kind':'meeting_case_item','artifact_id':'facts:member_book:equal-id',
        'meeting_id':mid,'case_file_id':'case-'+digest[:8],'checksum':digest}
        for mid,digest in [('mtg-origin','a'*64),('mtg-review','b'*64)]]
    payload={'meeting_ticket_id':ticket['ticket_id'],'idempotency_key':'exact-snapshots',
             'title':'Comparison','body':'Compare the two owner snapshots.','source_refs':refs}
    response=world[1].post('/api/research/notes',json=payload,headers=headers('persona-1',('persona',)))
    saved=advance(response)
    readback=advance(world[1].get('/api/research/notes/'+saved['note_id'],headers=headers('consultation-svc',('service',))))
    assert readback['source_refs']==refs and readback['_meeting_digest']==saved['_meeting_digest']
    assert advance(world[1].post('/api/research/notes',json=payload,headers=headers('persona-1',('persona',))))==saved
    swapped=copy.deepcopy(payload)
    swapped['source_refs'][1]['checksum']=refs[0]['checksum']
    assert world[1].post('/api/research/notes',json=swapped,headers=headers('persona-1',('persona',))).status_code==409


def duplicate_pair(world):
    original = create(world)
    submitted = advance(command(world, original, "submit", evidence_refs=[note(world, original)]))
    original = advance(command(world, submitted, "return", actor="consultation-svc", roles=("service",),
                               reason="Correct the original analysis", review_source="mtg-week-48"))
    payload = assignment(original["ticket_id"])
    payload["meeting_action"]["meeting_id"] = "mtg-week-48"
    duplicate = create(world, payload)
    return original, duplicate


def retire(world, original, duplicate, **fields):
    return command(world, duplicate, "retire_duplicate", actor="operator", roles=("operator",),
                   original_ticket_id=original["ticket_id"], expected_original_revision=original["revision"],
                   reason="Historical chair reissued the returned original", **fields)


def test_duplicate_retirement_is_atomic_auditable_idempotent_and_not_completion(world):
    original, duplicate = duplicate_pair(world)
    unrelated = create(world, assignment("independent"))
    store = world[2]._tickets_store
    before = {t["ticket_id"]: store.get(t["ticket_id"]) for t in (original, duplicate, unrelated)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: retire(world, original, duplicate), range(4)))
    assert {r.status_code for r in responses} == {200}
    retired = responses[0].json()
    # Lost-reply recovery of historical assignment reads must still accept
    # the real owner receipt, without changing frozen minutes or dispatching.
    from services.consultation import meeting_outputs as mo
    receipt = mo._ticket_receipt(retired, "tenant-a", ticket_id=duplicate["ticket_id"],
                                 origin=duplicate["meeting_action"])
    assert mo.action_snapshot(receipt)["state"] == "superseded"
    assert all(r.json() == retired for r in responses)
    assert retired["action_state"] == "superseded" and retired["status"] == "closed"
    assert retired["revision"] == 1 and retired["required_actor"] is None
    assert not retired["review_decision"] and not retired["submitted_at"] and not retired["reviewed_at"]
    disposition = retired["duplicate_disposition"]
    assert disposition["original_ticket_id"] == original["ticket_id"]
    assert disposition["original_revision"] == 2
    assert retired["lifecycle_history"][:-1] == duplicate["lifecycle_history"]
    assert retired["lifecycle_history"][-1]["duplicate_disposition"] == disposition
    assert store.get(original["ticket_id"]) == before[original["ticket_id"]]
    assert store.get(unrelated["ticket_id"]) == before[unrelated["ticket_id"]]
    assert store.get(duplicate["ticket_id"])["meeting_action"] == before[duplicate["ticket_id"]]["meeting_action"]
    runnable = advance(world[1].get(URL, headers=headers("persona-1", ("persona",)), params={
        "meeting_linked": "true", "action_state": "open,in_progress,returned", "owner": "persona-1"}))["data"]
    assert original["ticket_id"] in {t["ticket_id"] for t in runnable}
    assert duplicate["ticket_id"] not in {t["ticket_id"] for t in runnable}
    detail = advance(world[1].get(f"{URL}/{duplicate['ticket_id']}", headers=headers("operator", ("operator",))))
    assert detail == retired
    assert command(world, retired, "start").status_code == 409
    assert world[1].post("/api/research/notes", headers=headers("persona-1", ("persona",)), json={
        "meeting_ticket_id": duplicate["ticket_id"], "idempotency_key": "late-work",
        "title": "Late", "body": "Must not attach work to a terminal duplicate"}).status_code == 409
    assert retire(world, original, duplicate, key="different-command").status_code == 409
    assert retire(world, original, duplicate).json() == retired


@pytest.mark.parametrize("actor,roles", [("persona-1", ("persona",)), ("consultation-svc", ("service", "operator")),
                                         ("operator", ("viewer",)), ("other", ("viewer",))])
def test_duplicate_retirement_requires_human_operator_even_for_replay(world, actor, roles):
    original, duplicate = duplicate_pair(world)
    patch = {"action": "retire_duplicate", "expected_revision": 0, "idempotency_key": "retire_duplicate-0",
             "original_ticket_id": original["ticket_id"], "expected_original_revision": 2,
             "reason": "Historical chair reissued the returned original"}
    for _ in range(2):
        response = world[1].patch(f"{URL}/{duplicate['ticket_id']}", headers=headers(actor, roles), json={"patch": patch})
        assert response.status_code == 403
        advance(retire(world, original, duplicate))
    assert world[1].patch(f"{URL}/{duplicate['ticket_id']}", headers=headers("operator", ("operator",), "other-tenant"),
                          json={"patch": patch}).status_code == 404


@pytest.mark.parametrize("field,value", [
    ("owner", "persona-2"), ("tenant_id", "other-tenant"),
    ("meeting_type", "MT-2"), ("subject_ref", "independent-pool"),
    ("source_action_id", "legitimate-independent-followup"), ("meeting_id", "mtg-week-47"),
    ("assignee_kind", "human"), ("revision", 1), ("expected_original_revision", 1),
    ("expected_revision", 1), ("expected_original_revision", True), ("submitted_at", "2026-12-03T00:00:00Z"),
    ("closed_at", "2026-12-03T00:00:00Z"), ("archived_at", "2026-12-03T00:00:00Z"),
    ("required_actor", "another-actor"),
])
def test_duplicate_retirement_fails_closed_on_identity_work_or_revision_mismatch(world, field, value):
    original, duplicate = duplicate_pair(world)
    store = world[2]._tickets_store
    record = store.get(duplicate["ticket_id"])
    fields = {}
    if field.startswith("expected_"):
        fields[field] = value
    elif field in record["meeting_action"]:
        record["meeting_action"][field] = value
    else:
        record[field] = value
    store.put(duplicate["ticket_id"], record)
    before = copy.deepcopy(store.list_all())
    patch = {"action": "retire_duplicate", "expected_revision": 0, "idempotency_key": "retire",
             "original_ticket_id": original["ticket_id"], "expected_original_revision": 2, "reason": "Duplicate", **fields}
    response = world[1].patch(f"{URL}/{duplicate['ticket_id']}", headers=headers("operator", ("operator",)), json={"patch": patch})
    assert response.status_code in (404, 409), response.text
    assert store.list_all() == before


@pytest.mark.parametrize("work", ["start", "submit", "note", "original_advanced", "review_unbound"])
def test_duplicate_retirement_preserves_existing_work_and_current_original(world, work):
    original, duplicate = duplicate_pair(world)
    if work == "start":
        duplicate = advance(command(world, duplicate, "start"))
    elif work == "submit":
        duplicate = advance(command(world, duplicate, "submit", evidence_refs=[note(world, duplicate)]))
    elif work == "note":
        note(world, duplicate)
    elif work == "original_advanced":
        advance(command(world, original, "start"))
    else:
        record = world[2]._tickets_store.get(original["ticket_id"])
        record["review_decision"]["review_source"] = "unrelated-meeting"
        world[2]._tickets_store.put(original["ticket_id"], record)
    before = copy.deepcopy(world[2]._tickets_store.list_all())
    assert retire(world, original, duplicate).status_code == 409
    assert world[2]._tickets_store.list_all() == before


def test_duplicate_saved_work_and_retirement_serialize(world):
    original, duplicate = duplicate_pair(world)
    def save():
        return world[1].post("/api/research/notes", headers=headers("persona-1", ("persona",)), json={
            "meeting_ticket_id": duplicate["ticket_id"], "idempotency_key": "racing-work",
            "title": "Actual work", "body": "Must prevent retirement if acknowledged first"})
    with ThreadPoolExecutor(max_workers=2) as pool:
        write, disposition = pool.submit(save), pool.submit(retire, world, original, duplicate)
        codes = (write.result().status_code, disposition.result().status_code)
    assert codes in {(200, 409), (409, 200)}
    assert world[2]._tickets_store.get(original["ticket_id"])["revision"] == original["revision"]


def test_duplicate_budget_and_fields_changed(world, monkeypatch):
    original, duplicate = duplicate_pair(world)
    store = world[2]._tickets_store
    before = store.get(duplicate["ticket_id"])
    # Owner timestamps have second precision; force a later command time
    # instead of depending on wall-clock rollover inside this fast fixture.
    monkeypatch.setattr("services.research.write_owner._utc_now_rfc3339", lambda: "2026-12-04T00:00:00Z")
    advance(retire(world, original, duplicate))
    after = store.get(duplicate["ticket_id"])
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert changed == sorted(["action_state", "status", "revision", "updated_at", "closed_at", "required_actor",
                              "duplicate_disposition", "lifecycle_history"])
    growth = len(json.dumps(after).encode()) - len(json.dumps(before).encode())
    assert growth < 8192 and len(after["lifecycle_history"]) == 2
    with store._connect() as conn:
        pg_bytes = conn.execute(f"SELECT octet_length(payload::text) FROM {store.table} WHERE record_id = %s",
                                (duplicate["ticket_id"],)).fetchone()[0]
    print("DUPLICATE_BUDGET " + json.dumps({"changed_fields": changed, "growth_encoded_bytes": growth,
        "event_encoded_bytes": len(json.dumps(after["lifecycle_history"][-1]).encode()),
        "row_postgres_text_bytes": pg_bytes, "history_entries": len(after["lifecycle_history"])}))


def _load_maf_module():
    path = Path(__file__).resolve().parents[3] / "acceptance/meeting_action_followthrough.py"
    spec = importlib.util.spec_from_file_location("meeting_action_followthrough_research_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_multi_return_historical_evidence_receipts_and_isolation(world, monkeypatch):
    client, owner = world[1:]
    ticket = create(world)
    tid = ticket["ticket_id"]

    # v1 submit -> v2 return -> v3 submit -> v4 return -> v5 submit (pending, not accepted)
    # Use inline evidence_note with sensitive string and nested extra.body in source_refs.
    v1_srefs = ["HIST-SENSITIVE-STR-V1", {"kind": "note", "extra": {"body": "HIST-NESTED-BODY-V1"}}]
    v3_srefs = ["HIST-SENSITIVE-STR-V3", {"kind": "note", "extra": {"body": "HIST-NESTED-BODY-V3"}}]
    v5_srefs = ["CURRENT-SOURCE-REF-V5", {"kind": "note", "extra": {"body": "CURRENT-NESTED-V5"}}]
    sub1 = advance(command(world, ticket, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="cmd-submit-v1", evidence_note={
                               "title": "V1 Title",
                               "body": "PRIVATE-BODY-V1 initial draft comparison",
                               "source_refs": v1_srefs,
                           }))
    assert sub1["revision"] == 1
    ret2 = advance(command(world, sub1, "return", actor="consultation-svc", roles=("service",),
                           key="cmd-return-v2", reason="Return v2: cite baseline", review_source="mtg-review-v2"))
    assert ret2["revision"] == 2
    sub3 = advance(command(world, ret2, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="cmd-submit-v3", evidence_note={
                               "title": "V3 Title",
                               "body": "PRIVATE-BODY-V3 second draft with baseline",
                               "source_refs": v3_srefs,
                           }))
    assert sub3["revision"] == 3
    ret4 = advance(command(world, sub3, "return", actor="consultation-svc", roles=("service",),
                           key="cmd-return-v4", reason="Return v4: add sensitivity", review_source="mtg-review-v4"))
    assert ret4["revision"] == 4
    sub5 = advance(command(world, ret4, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="cmd-submit-v5", evidence_note={
                               "title": "V5 Title",
                               "body": "PRIVATE-BODY-V5 latest draft pending review",
                               "source_refs": v5_srefs,
                           }))
    n5_ref = sub5["evidence_refs"][0]
    assert sub5["revision"] == 5 and sub5["action_state"] == "submitted"

    # Count SQL queries executed against _notes_store for one detail read.
    query_count = 0
    orig_use_conn = owner._notes_store._use_conn

    class _CountingConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=None):
            nonlocal query_count
            query_count += 1
            return self._inner.execute(sql, params) if params is not None else self._inner.execute(sql)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    import contextlib

    @contextlib.contextmanager
    def counting_use_conn(conn=None):
        with orig_use_conn(conn) as inner:
            yield _CountingConn(inner)

    monkeypatch.setattr(owner._notes_store, "_use_conn", counting_use_conn)
    detail = advance(client.get(f"{URL}/{tid}", headers=headers("operator", ("operator",))))
    monkeypatch.setattr(owner._notes_store, "_use_conn", orig_use_conn)
    assert query_count == 1, f"expected single bounded notes SQL query, got {query_count}"
    owner_detail = advance(client.get(f"{URL}/{tid}", headers=headers("persona-1", ("persona",))))

    # Current evidence_notes keeps ONLY v5 with full authorized title/body/source_refs for operator & owner.
    for view in (detail, owner_detail):
        assert len(view["evidence_notes"]) == 1
        assert view["evidence_notes"][0]["note_id"] == n5_ref["artifact_id"]
        assert view["evidence_notes"][0]["title"] == "V5 Title"
        assert view["evidence_notes"][0]["body"] == "PRIVATE-BODY-V5 latest draft pending review"
        assert view["evidence_notes"][0]["source_refs"] == v5_srefs

    # historical_evidence_receipts contains v1 and v3 with metadata only (no body/title/source_refs).
    expected_receipt_keys = {
        "note_id", "revision", "action", "current", "tenant_id", "ticket_id", "actor_id",
        "checksum", "source_refs_count", "source_refs_digest", "body_present", "body_bytes",
        "digest_verified",
    }
    receipts = detail["historical_evidence_receipts"]
    assert len(receipts) == 2
    by_rev = {r["revision"]: r for r in receipts}
    assert set(by_rev) == {1, 3}
    for rev, ref, expected_body, expected_srefs in (
        (1, sub1["evidence_refs"][0], "PRIVATE-BODY-V1 initial draft comparison", v1_srefs),
        (3, sub3["evidence_refs"][0], "PRIVATE-BODY-V3 second draft with baseline", v3_srefs),
    ):
        rec = by_rev[rev]
        assert set(rec) == expected_receipt_keys
        assert rec["note_id"] == ref["artifact_id"]
        assert rec["action"] == "submit"
        assert rec["current"] is False
        assert rec["tenant_id"] == "tenant-a"
        assert rec["ticket_id"] == tid
        assert rec["actor_id"] == "persona-pool-cycle"
        assert rec["checksum"] == ref["checksum"]
        assert rec["source_refs_count"] == 2
        assert rec["source_refs_digest"] == owner._action_digest(expected_srefs)
        assert rec["body_present"] is True
        assert rec["body_bytes"] == len(expected_body.encode("utf-8"))
        assert rec["digest_verified"] is True
        assert "body" not in rec and "title" not in rec and "source_refs" not in rec
    serialized_receipts = json.dumps(receipts)
    for view in (detail, owner_detail):
        serialized_view = json.dumps(view)
        for marker in (
            "PRIVATE-BODY-V1",
            "PRIVATE-BODY-V3",
            "V1 Title",
            "V3 Title",
            "HIST-SENSITIVE-STR-V1",
            "HIST-NESTED-BODY-V1",
            "HIST-SENSITIVE-STR-V3",
            "HIST-NESTED-BODY-V3",
        ):
            assert marker not in serialized_view, f"historical marker leaked into detail: {marker}"

    # Persisted DB row and list endpoint never store or expose evidence_notes / receipts.
    raw_row = owner._tickets_store.get(tid)
    assert "evidence_notes" not in raw_row
    assert "historical_evidence_receipts" not in raw_row
    page = advance(client.get(URL, params={"meeting_linked": "true"}, headers=headers("operator", ("operator",))))
    assert len(page["data"]) == 1
    assert "evidence_notes" not in page["data"][0]
    assert "historical_evidence_receipts" not in page["data"][0]

    # Unrelated same-tenant viewer and foreign tenant cannot read detail or list.
    assert client.get(f"{URL}/{tid}", headers=headers("unrelated-viewer", ("viewer",))).status_code == 404
    assert advance(client.get(URL, params={"meeting_linked": "true"},
                              headers=headers("unrelated-viewer", ("viewer",))))["data"] == []
    assert client.get(f"{URL}/{tid}", headers=headers("operator", ("operator",), tenant="tenant-b")).status_code == 404
    assert advance(client.get(URL, params={"meeting_linked": "true"},
                              headers=headers("operator", ("operator",), tenant="tenant-b")))["data"] == []

    # Measurement output for evidence manifest.
    with owner._tickets_store._connect() as conn:
        pg_ticket_bytes = conn.execute(
            f"SELECT octet_length(payload::text) FROM {owner._tickets_store.table} WHERE record_id = %s",
            (tid,),
        ).fetchone()[0]
    print("MULTI_RETURN_MEASURE=" + json.dumps({
        "ticket_pg_bytes": pg_ticket_bytes,
        "detail_receipts_count": len(receipts),
        "detail_receipts_bytes": len(serialized_receipts.encode("utf-8")),
        "notes_sql_queries": query_count,
    }, sort_keys=True))


def test_historical_provide_input_receipts_and_lost_reply_isolation(world):
    client, owner = world[1:]
    ticket = create(world)
    tid = ticket["ticket_id"]

    # Round 1 human input
    hi1_srefs = ["HI1-SENSITIVE-STR", {"kind": "excerpt", "extra": {"body": "HI1-NESTED-BODY"}}]
    req1 = advance(command(world, ticket, "request_input", actor="operator", roles=("operator",),
                           key="req-1", reason="Supply excerpt 1", human_actor_id="human-1"))
    inp1 = note(world, req1, actor="human-1", roles=("human",), key="inp-1",
                body="HUMAN-INPUT-1 secret excerpt", source_refs=hi1_srefs)
    prov1_call = lambda: command(world, req1, "provide_input", actor="human-1", roles=("human",),
                                 key="prov-1", evidence_refs=[inp1])
    res1 = advance(prov1_call())
    assert res1["revision"] == 2
    assert res1["evidence_notes"][0]["note_id"] == inp1["artifact_id"]
    assert res1["historical_evidence_receipts"] == []

    # Round 2 human input supersedes round 1
    req2 = advance(command(world, res1, "request_input", actor="operator", roles=("operator",),
                           key="req-2", reason="Supply excerpt 2", human_actor_id="human-2"))
    inp2 = note(world, req2, actor="human-2", roles=("human",), key="inp-2", body="HUMAN-INPUT-2 newer excerpt")
    res2 = advance(command(world, req2, "provide_input", actor="human-2", roles=("human",),
                           key="prov-2", evidence_refs=[inp2]))
    assert res2["revision"] == 4
    assert [n["note_id"] for n in res2["evidence_notes"]] == [inp2["artifact_id"]]
    assert len(res2["historical_evidence_receipts"]) == 1
    h1 = res2["historical_evidence_receipts"][0]
    assert h1["note_id"] == inp1["artifact_id"] and h1["action"] == "provide_input"
    assert h1["revision"] == 2 and h1["current"] is False and h1["actor_id"] == "human-1"
    assert h1["source_refs_count"] == 2
    assert h1["source_refs_digest"] == owner._action_digest(hi1_srefs)
    assert "body" not in h1 and "title" not in h1 and "source_refs" not in h1
    res2_dump = json.dumps(res2)
    assert "HUMAN-INPUT-1" not in res2_dump
    assert "HI1-SENSITIVE-STR" not in res2_dump
    assert "HI1-NESTED-BODY" not in res2_dump

    # Persona submits later private work
    sub = advance(command(world, res2, "submit", actor="persona-1", roles=("persona",),
                          key="sub-after-inputs", evidence_note=inline_report("LATER-PERSONA-PRIVATE")))
    # human-1 replays provide_input after losing required_actor: must NOT see human-2 or Persona work
    recovered = advance(prov1_call())
    assert recovered["revision"] == 2
    assert [n["note_id"] for n in recovered["evidence_notes"]] == [inp1["artifact_id"]]
    assert recovered["historical_evidence_receipts"] == []
    dump = json.dumps(recovered)
    assert "HUMAN-INPUT-2" not in dump and "LATER-PERSONA-PRIVATE" not in dump
    assert client.get(f"{URL}/{tid}", headers=headers("human-1", ("human",))).status_code == 404


@pytest.mark.parametrize("tamper", ["delete", "body", "title", "source_refs", "digest", "tenant", "ticket"])
def test_historical_receipt_omits_missing_or_tampered_notes_without_fabrication(world, tamper):
    client, owner = world[1:]
    ticket = create(world)
    tid = ticket["ticket_id"]
    n1_ref = note(world, ticket, actor="persona-pool-cycle", roles=("service",), key="t-v1", body="Body v1")
    sub1 = advance(command(world, ticket, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="s-1", evidence_refs=[n1_ref]))
    ret2 = advance(command(world, sub1, "return", actor="consultation-svc", roles=("service",),
                           key="r-2", reason="Revise", review_source="mtg-2"))
    n3_ref = note(world, ret2, actor="persona-pool-cycle", roles=("service",), key="t-v3", body="Body v3")
    sub3 = advance(command(world, ret2, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="s-3", evidence_refs=[n3_ref]))
    ret4 = advance(command(world, sub3, "return", actor="consultation-svc", roles=("service",),
                           key="r-4", reason="Revise again", review_source="mtg-4"))
    n5_ref = note(world, ret4, actor="persona-pool-cycle", roles=("service",), key="t-v5", body="Body v5")
    advance(command(world, ret4, "submit", actor="persona-pool-cycle", roles=("service",),
                    key="s-5", evidence_refs=[n5_ref]))

    rec1 = owner._notes_store.get(n1_ref["artifact_id"])
    if tamper == "delete":
        assert owner._notes_store.delete_if_matches(n1_ref["artifact_id"], rec1)
    elif tamper == "body":
        rec1["body"] = "Tampered body"
        owner._notes_store.put(n1_ref["artifact_id"], rec1)
    elif tamper == "title":
        rec1["title"] = "Tampered title"
        owner._notes_store.put(n1_ref["artifact_id"], rec1)
    elif tamper == "source_refs":
        rec1["source_refs"] = ["tampered-source"]
        owner._notes_store.put(n1_ref["artifact_id"], rec1)
    elif tamper == "digest":
        rec1["_meeting_digest"] = "0" * 64
        owner._notes_store.put(n1_ref["artifact_id"], rec1)
    elif tamper == "tenant":
        rec1["_meeting_binding"]["tenant_id"] = "tenant-b"
        owner._notes_store.put(n1_ref["artifact_id"], rec1)
    elif tamper == "ticket":
        rec1["_meeting_binding"]["ticket_id"] = "rt-action-other"
        owner._notes_store.put(n1_ref["artifact_id"], rec1)

    detail = advance(client.get(f"{URL}/{tid}", headers=headers()))
    assert [n["note_id"] for n in detail["evidence_notes"]] == [n5_ref["artifact_id"]]
    # v1 must be omitted; v3 must remain verified.
    assert [(r["revision"], r["note_id"]) for r in detail["historical_evidence_receipts"]] == [(3, n3_ref["artifact_id"])]


def test_historical_receipt_preserves_true_note_actor_and_enforces_caps(world, monkeypatch):
    client, owner = world[1:]
    ticket = create(world)
    tid = ticket["ticket_id"]
    # persona-1 writes the note, persona-pool-cycle submits it.
    n1_ref = note(world, ticket, actor="persona-1", roles=("persona",), key="actor-v1", body="Written by persona-1")
    sub1 = advance(command(world, ticket, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="s-1", evidence_refs=[n1_ref]))
    ret2 = advance(command(world, sub1, "return", actor="consultation-svc", roles=("service",),
                           key="r-2", reason="Revise", review_source="mtg-2"))
    n3_ref = note(world, ret2, actor="persona-pool-cycle", roles=("service",), key="actor-v3", body="Written by cycle")
    sub3 = advance(command(world, ret2, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="s-3", evidence_refs=[n3_ref]))
    ret4 = advance(command(world, sub3, "return", actor="consultation-svc", roles=("service",),
                           key="r-4", reason="Revise again", review_source="mtg-4"))
    n5_ref = note(world, ret4, actor="persona-pool-cycle", roles=("service",), key="actor-v5", body="Written by cycle v5")
    advance(command(world, ret4, "submit", actor="persona-pool-cycle", roles=("service",),
                    key="s-5", evidence_refs=[n5_ref]))

    detail = advance(client.get(f"{URL}/{tid}", headers=headers()))
    by_rev = {r["revision"]: r for r in detail["historical_evidence_receipts"]}
    assert by_rev[1]["actor_id"] == "persona-1"
    assert by_rev[3]["actor_id"] == "persona-pool-cycle"

    monkeypatch.setattr(owner, "_ACTION_HISTORICAL_RECEIPTS_MAX", 1)
    capped_count = advance(client.get(f"{URL}/{tid}", headers=headers()))
    assert len(capped_count["historical_evidence_receipts"]) == 1

    monkeypatch.setattr(owner, "_ACTION_HISTORICAL_RECEIPTS_MAX", 256)
    monkeypatch.setattr(owner, "_ACTION_HISTORICAL_RECEIPTS_MAX_BYTES", 10)
    capped_bytes = advance(client.get(f"{URL}/{tid}", headers=headers()))
    assert capped_bytes["historical_evidence_receipts"] == []


def test_multi_return_end_to_end_real_http_with_followthrough_probe(world):
    maf = _load_maf_module()
    client, owner = world[1:]
    payload = assignment("e2e-multi", owner="persona-1", subject="pool:persona-1")
    payload["meeting_action"]["source_refs"] = ["facts:pool-baseline"]
    ticket = create(world, payload)
    tid = ticket["ticket_id"]

    n1_ref = note(world, ticket, actor="persona-pool-cycle", roles=("service",), key="e2e-v1",
                  body="E2E-SECRET-V1 initial submission",
                  source_refs=["E2E-SENSITIVE-STR-V1", {"kind": "note", "extra": {"body": "E2E-NESTED-BODY-V1"}}])
    sub1 = advance(command(world, ticket, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="e2e-s1", evidence_refs=[n1_ref]))
    ret2 = advance(command(world, sub1, "return", actor="consultation-svc", roles=("service",),
                           key="e2e-r2", reason="Add source B", review_source="mtg-m2a"))
    n3_ref = note(world, ret2, actor="persona-pool-cycle", roles=("service",), key="e2e-v3",
                  body="E2E-SECRET-V3 corrected submission",
                  source_refs=["E2E-SENSITIVE-STR-V3", {"kind": "note", "extra": {"body": "E2E-NESTED-BODY-V3"}}])
    sub3 = advance(command(world, ret2, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="e2e-s3", evidence_refs=[n3_ref]))
    ret4 = advance(command(world, sub3, "return", actor="consultation-svc", roles=("service",),
                           key="e2e-r4", reason="Add risk sensitivity", review_source="mtg-m2b"))
    n5_ref = note(world, ret4, actor="persona-pool-cycle", roles=("service",), key="e2e-v5",
                  body="E2E-SECRET-V5 latest submission")
    sub5 = advance(command(world, ret4, "submit", actor="persona-pool-cycle", roles=("service",),
                           key="e2e-s5", evidence_refs=[n5_ref]))

    m1 = {
        "meeting_id": "mtg-week-47",
        "meeting_type": "MT-1",
        "series_subject_ref": "pool:persona-1",
        "tenant_id": "tenant-a",
        "status": "closed",
        "closed_at": "2000-01-01T00:00:00Z",
        "case_file_items": [{"item_id": "facts:pool-baseline", "excerpt": "Baseline"}],
        "actions": [{
            "action_id": tid, "ticket_id": tid, "source_action_id": "e2e-multi",
            "assignee": "persona-1", "assignee_kind": "persona",
            "deliverable": payload["meeting_action"]["deliverable"],
            "acceptance_criterion": payload["meeting_action"]["acceptance_criterion"],
            "source_refs": ["facts:pool-baseline"],
        }],
    }
    pages_ok = {lane: {"status": "ok", "has_more": False, "next_page_token": None,
                       "owner_query": {"meeting_type": "MT-1", "subject_ref": "pool:persona-1"}}
                for lane in ("outstanding", "submitted", "reviewed")}

    def make_m2(mid, snap_rev, refs, decision_reason):
        return {
            "meeting_id": mid, "meeting_type": "MT-1", "series_subject_ref": "pool:persona-1",
            "tenant_id": "tenant-a", "status": "closed", "created_at": "2099-01-01T00:00:00Z",
            "closed_at": "2099-01-01T01:00:00Z", "actions": [], "rounds": [],
            "action_read": {"status": "ok", "pages": pages_ok, "scan": {"evidence_failed": False}},
            "prior_actions": [{
                "action_id": tid, "meeting_id": "mtg-week-47", "owner": "persona-1",
                "state": "submitted", "revision": snap_rev,
                "evidence_refs": refs, "evidence_available": True,
            }],
            "prior_action_reviews": [{"action_id": tid, "decision": "return", "reason": decision_reason}],
        }

    meetings = {
        "mtg-week-47": m1,
        "mtg-m2a": make_m2("mtg-m2a", 1, sub1["evidence_refs"], "Add source B"),
        "mtg-m2b": make_m2("mtg-m2b", 3, sub3["evidence_refs"], "Add risk sensitivity"),
    }

    def op_fetch(path):
        if path == "/bff/me":
            return {"data": {"operator_id": "op-1", "roles": ["operator"], "tenant_id": "tenant-a"}}
        if path.startswith("/bff/management/meetings/"):
            mid = path.rsplit("/", 1)[-1]
            return {"data": meetings[mid]}
        if path.startswith("/api/v1/research/"):
            resp = client.get(path.replace("/api/v1/research/", "/api/research/", 1), headers=headers("op-1", ("operator",)))
            if resp.status_code != 200:
                raise RuntimeError(f"http_{resp.status_code}")
            return resp.json()
        raise RuntimeError("http_404")

    def viewer_fetch(path):
        if path == "/bff/me":
            return {"data": {"operator_id": "viewer-1", "roles": ["viewer"], "tenant_id": "tenant-a"}}
        if path.startswith("/api/v1/research/"):
            resp = client.get(path.replace("/api/v1/research/", "/api/research/", 1), headers=headers("viewer-1", ("viewer",)))
            if resp.status_code != 200:
                raise RuntimeError(f"http_{resp.status_code}")
            return resp.json()
        raise RuntimeError("http_404")

    scope = ("tenant-a", "MT-1", "pool:persona-1")
    for mid, expected_rev, expected_nid in (
        ("mtg-m2a", 1, n1_ref["artifact_id"]),
        ("mtg-m2b", 3, n3_ref["artifact_id"]),
    ):
        report = maf.check_chain(op_fetch, "mtg-week-47", mid, expected_scope=scope, packet_ids=[])
        report = maf.check_viewer_negative(viewer_fetch, report, scope)
        assert report["failed"] == [], (mid, report)
        assert report["unavailable"] == [], (mid, report)
        assert report["verdict"] == "pending" and not report["passed"]
        assert report["tickets"][0]["state"] == "submitted"
        assert report["tickets"][0]["accepted"] is False
        assert report["tickets"][0]["revision"] == sub5["revision"]
        assert report["next_meeting"]["reviewed_revisions"] == [{
            "ticket_id": tid,
            "snapshot_revision": expected_rev,
            "submission_revision": expected_rev,
            "scope": "historical",
            "proof_scope": "historical_owner_receipt_metadata_only",
            "verified_artifact_ids": [expected_nid],
        }]
        assert report["viewer_negative"]["denied_ticket_ids"] == [tid]
        out_text = json.dumps(report)
        assert "E2E-SECRET-V1" not in out_text
        assert "E2E-SECRET-V3" not in out_text
        assert "E2E-SECRET-V5" not in out_text
        assert "E2E-SENSITIVE-STR-V1" not in out_text
        assert "E2E-NESTED-BODY-V1" not in out_text
        assert "E2E-SENSITIVE-STR-V3" not in out_text
        assert "E2E-NESTED-BODY-V3" not in out_text
