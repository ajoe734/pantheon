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
    URL, advance, assignment, command, create, headers, note, world,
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


def test_returned_correction_reaches_ordinary_persona_and_corrects_original_ticket(
        world, action_system, monkeypatch):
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
    propose(gateway, tid, analysis="Corrected comparison: the revision-matched baseline still requires observation.")
    packet = controller.consume_run(persona, "job-1", run(1))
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
    assert row["evidence_refs"] == []  # prior work cannot become approved source support
    prompt = gateway["prompts"][pid]
    assert reason in prompt and "consultation-svc" in prompt and "mtg-review-next" in prompt
    case = json.loads(prompt.rsplit("\n", 1)[1])
    fact = next(i for i in case["groups"]["facts"]["items"] if i["item_id"] == f"facts:meeting_action_ticket:{tid}")
    assert fact["subject_fields"]["review_decision"] == returned["review_decision"]
    assert fact["subject_fields"]["prior_submission"] == prior
    assert fact["evidence_refs"] == []
    decision, = cycle["decisions"]
    assert decision["status"] == "submitted" and decision["delivered_by"] == pid, decision
    corrected = advance(world[1].get(f"{URL}/{tid}", headers=headers(pid, ("persona",))))
    assert corrected["ticket_id"] == tid and corrected["owner"] == pid
    assert corrected["revision"] == returned["revision"] + 1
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

    def verify(p):
        def fetch_owner(path):
            if path == maf.PACKET_PATH.format(packet["packet_id"]):
                return p
            return advance(world[1].get(path.replace("/api/v1/research/", "/api/research/", 1), headers=headers()))

        scope = (TENANT, "MT-1", "pool:" + pid)
        fails, unavailable = [], []
        _, _, packets, receipts = maf._cycles(fetch_owner, [packet["packet_id"]], [corrected],
                                              scope, fails, unavailable)
        result = maf.check_return_feedback(packets, receipts, [corrected], scope, fails, unavailable)
        return result, fails, unavailable

    result, fails, unavailable = verify(public_packet)
    assert not fails and not unavailable, (fails, unavailable)
    assert result[0]["status"] == "resubmitted"
    assert result[0]["returns"][0]["resubmitted_packets"] == [packet["packet_id"]]
    stale_packet = copy.deepcopy(public_packet)
    stale_packet["persona_cycle"]["observe_bundle"]["meeting_actions"]["runnable"][0]["review_decision"]["reason"] = "stale"
    assert any(f.startswith("return_feedback_unbound:") for f in verify(stale_packet)[1])
    before = list(calls)
    assert controller.consume_run(persona, "job-1", run(1)) == packet
    assert calls == before and gateway["turns"] == 1

    # A corrected submission does not inherit the old return as a new correction.
    gateway["answer"] = {"proposals": [{"kind": "no_action", "reason": "Await independent review",
        "case_file_item_ids": [f"facts:meeting_action_result:{tid}"], "evidence_refs": []}]}
    next_packet = controller.consume_run(persona, "job-1", run(2))
    next_observe = next_packet["persona_cycle"]["observe_bundle"]["meeting_actions"]
    result, = next_observe["verified_results"]
    assert next_observe["runnable"] == [] and result["state"] == "submitted" and not result["accepted"]
    assert "review_decision" not in result and "prior_submission" not in result
    assert reason not in gateway["prompts"][pid]
    assert len([c for c in calls if c[0] == "POST"]) == len([c for c in calls if c[0] == "PATCH"]) == 1
