"""2026-12-12 paper pool policy through the existing Evolution proposal owner."""
import io
import json
import urllib.request

import pytest

from services.evolution.tests.test_paper_operator_decision_one_step import (
    TENANT, _proposal_payload, client, evo_main,
)
from evolution_decision import PaperOperatorScopeError

PATH = "/api/evolution/proposals"
HEADERS = {"X-Pool-Publication-Authorization": "Bearer pool-test"}


@pytest.fixture
def pool_actor(monkeypatch):
    authority = {"strict_auth": True, "subject": "persona-pool-cycle", "roles": ["persona_pool_publisher"],
                 "tenant_id": TENANT, "persona_id": "paper-persona"}

    def read_history(request, timeout):
        assert request.full_url.endswith("/bff/personas/paper-persona/strategy-pool/publish-history")
        assert request.get_header("Authorization") == "Bearer pool-test"
        assert request.get_header("X-tenant-id") == TENANT
        return io.StringIO(json.dumps({"meta": {"publication_authority": authority}, "data": {}}))

    monkeypatch.setattr(urllib.request, "urlopen", read_history)
    return authority


def proposal(reason="risk_persona_requires_operator", **kwargs):
    metadata = {"reason": reason, "consultation_request_id": "consult-req-1"}
    if not reason.startswith("consultation_"):
        metadata["consultation_memo_id"] = "memo-9"
    return _proposal_payload(target_id="paper-persona", extra_metadata=metadata, **kwargs)


def human(client, did, action):
    return client.post(f"{PATH}/{did}/paper-operator-decision", json={
        "approval_action": action, "actor_id": "operator-1", "actor_role": "operator",
        "memo": "Reviewed the consultation", "tenant_id": TENANT,
    })


@pytest.mark.parametrize("kind,reason", [
    ("trial_admission", "risk_persona_requires_operator"),
    ("trial_admission", "consultation_failed"),
    ("pool_envelope_publication", "panel_conditions_require_operator"),
    ("pool_envelope_publication", "consultation_dead_lettered_retries_exhausted"),
])
@pytest.mark.parametrize("pending", [False, True])
def test_create_or_settle_once(client, pool_actor, kind, reason, pending):
    body = proposal(reason, decision_kind=kind)
    did = body["decision_id"]
    if pending:
        original = client.post(PATH, json=body).json()
        assert original["decision_state"] == "proposed"
    response = client.post(PATH, json=body, headers=HEADERS)
    assert response.status_code == (200 if pending else 201), response.text
    record = response.json()
    if pending:
        assert record["created_at"] == original["created_at"]
    assert record["decision_state"] == "approved" and record["approval_decision_id"] is None
    step, = record["review_chain"]
    assert step["decision_mode"] == "paper_auto_policy" and step["step_type"] == "approved"
    assert step["actor_id"] == "paper-pool-operator-policy-2026-12-12"
    assert step["actor_role"] == "evolution_controller"
    assert reason in step["note"] and "consult-req-1" in step["note"]
    assert ("memo-9" in step["note"]) == ("consultation_memo_id" in body["metadata"])
    assert human(client, did, "reject").status_code == 409
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 409
    assert client.get(f"{PATH}/{did}").json() == record
    assert not evo_main.dispatch_outbox.list_all(tenant_id=TENANT)
    # A settled paper flag has no execution phase and cannot block the next consultation.
    second = proposal(decision_kind="trial_admission", target_stage="paper")
    second["metadata"]["consultation_decision_id"] = "next-consult"
    assert client.post(PATH, json=second, headers=HEADERS).json()["decision_state"] == "approved"


@pytest.mark.parametrize("overrides", [
    {"target_stage": "live"}, {"target_stage": "canary"}, {"created_by_id": "another"},
    {"created_by_role": "operator"}, {"decision_kind": "harness_adoption"}, {"decision_kind": None},
    {"action_type": "retrain"}, {"paper_only": False}, {"paper_only": "true"},
    {"operator_required": False}, {"operator_required": None},
])
def test_scope_refusal_keeps_governance(client, pool_actor, overrides):
    body = proposal(**overrides)
    response = client.post(PATH, json=body, headers=HEADERS)
    assert response.status_code == 201, response.text
    assert response.json()["decision_state"] == "proposed"
    decision = evo_main.store.get(body["decision_id"])
    with pytest.raises(PaperOperatorScopeError):
        decision.apply_paper_operator_policy(actor_tenant_id=TENANT)
    assert not decision.review_chain
    decision.decision_state = "approved"
    assert any("approval_decision_id is required" in e for e in decision.validate())


@pytest.mark.parametrize("override", [{"strict_auth": False}, {"tenant_id": "other"}, {"persona_id": "other"},
                                      {"subject": "other"}, {"roles": ["operator"]}])
def test_actor_claims_do_not_replace_pool_principal(client, pool_actor, override):
    pool_actor.update(override)
    body = proposal()
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 403
    assert evo_main.store.get(body["decision_id"]) is None


@pytest.mark.parametrize("action", ["approve", "reject", "supersede", "review"])
def test_existing_disposition_is_immutable(client, pool_actor, action):
    body = proposal()
    did = body["decision_id"]
    assert client.post(PATH, json=body).status_code == 201
    if action in ("approve", "reject"):
        assert human(client, did, action).status_code == 200
    else:
        decision = evo_main.store.get(did)
        if action == "supersede":
            decision.supersede("confirmed-version")
        else:
            decision.mark_reviewed("reviewer_on_duty", "rev", "apv-1", actor_tenant_id=TENANT)
        evo_main.store.put(decision)
    before = client.get(f"{PATH}/{did}").json()
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 409
    assert client.get(f"{PATH}/{did}").json() == before


def test_replay_cannot_rebind_consultation_or_overwrite_racing_rejection(client, pool_actor, monkeypatch):
    body = proposal()
    did = body["decision_id"]
    assert client.post(PATH, json=body).status_code == 201
    rebound = {**body, "metadata": {**body["metadata"], "consultation_decision_id": "other"}}
    assert client.post(PATH, json=rebound, headers=HEADERS).status_code == 409
    real_put = evo_main.store.put

    def racing_put(decision):
        winner = evo_main.store.get(did)
        winner.decide_paper_operator("reject", "operator", "op", memo="No", actor_tenant_id=TENANT)
        real_put(winner)
        real_put(decision)

    monkeypatch.setattr(evo_main.store, "put", racing_put)
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 409
    record = client.get(f"{PATH}/{did}").json()
    assert record["decision_state"] == "rejected" and len(record["review_chain"]) == 1
    assert record["review_chain"][0]["actor_id"] == "op"


@pytest.mark.parametrize("key,value", [("actor_id", "other"), ("actor_role", "operator"),
                                       ("note", "other"), ("step_type", "rejected")])
def test_policy_marker_alone_cannot_bypass_validation(client, pool_actor, key, value):
    body = proposal()
    assert client.post(PATH, json=body, headers=HEADERS).status_code == 201
    decision = evo_main.store.get(body["decision_id"])
    assert decision.validate() == []
    setattr(decision.review_chain[0], key, value)
    assert any("invalid paper auto policy approval" in error for error in decision.validate())
