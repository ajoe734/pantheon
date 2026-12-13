"""Owner & governance tests for one-step paper-only operator decisions (2026-12-11).

Covers:
- POST /api/evolution/proposals/{decision_id}/paper-operator-decision
- approve and reject from proposed and from reviewed
- pool_envelope_publication and trial_admission in-scope records
- review_chain actor_id, actor_role, memo, and paper-operator marker without inventing approval_decision_id
- GET /api/evolution/proposals/{id} and persona pool_publish_port.read_operator_decision readback
- 409 on second decision (approved, rejected, canceled, concurrent CAS)
- 403 on every out-of-scope dimension and unauthorized role / cross-tenant
- 422 on empty memo / invalid action / empty actor_id
- governance EvolutionDecision validation invariants and zero extra outbox writers
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

_TMP_DIR = tempfile.mkdtemp(prefix="evo_paper_op_one_step_")
os.environ.setdefault("EVOLUTION_DATA_DIR", _TMP_DIR)
os.environ.setdefault("INCIDENT_DATA_DIR", _TMP_DIR)

_CP_GOV = str(Path(__file__).resolve().parents[2] / "control-plane" / "governance")
if _CP_GOV not in sys.path:
    sys.path.insert(0, _CP_GOV)

from services.evolution import main as evo_main  # noqa: E402
from evolution_decision import (  # noqa: E402
    EvolutionActorRole,
    EvolutionDecision,
    EvolutionDecisionError,
    EvolutionDecisionState,
    ExecutionPlane,
    ExecutionResult,
    ExecutionStatus,
    PAPER_OPERATOR_DECISION_MARKER,
    ReviewStep,
    ReviewStepType,
    validate_evolution_decision,
)
from services.persona.pool_publish_port import (  # noqa: E402
    OPERATOR_APPROVED,
    OPERATOR_CLOSED,
    operator_decision_from_record,
    read_operator_decision,
)


TENANT = "tenant-dev"
PERSONA_ID = "persona-qinghe-001"
CONSULT_ID = "envelope-publication-consult-001"
SERVICE_TOKEN = "test-evo-paper-op-token"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", f"{TENANT},tenant-other")
    local_store = evo_main.EvolutionDecisionStore(storage_path=str(tmp_path / "decisions.json"))
    local_inbox = evo_main._EvolutionProposalInbox(tmp_path / "inbox.json")
    local_outbox = evo_main.EvolutionDispatchOutbox(
        evo_main.build_dispatch_outbox_store(data_dir=str(tmp_path))
    )
    monkeypatch.setattr(evo_main, "store", local_store)
    monkeypatch.setattr(evo_main, "proposal_inbox", local_inbox)
    monkeypatch.setattr(evo_main, "dispatch_outbox", local_outbox)
    tc = TestClient(evo_main.app)
    tc.headers.update({"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": TENANT})
    return tc


def _proposal_payload(
    *,
    decision_id: str | None = None,
    decision_kind: str | None = "pool_envelope_publication",
    paper_only: Any = True,
    operator_required: Any = True,
    action_type: str = "flag_for_review",
    created_by_id: str = "persona-svc",
    created_by_role: str = "evolution_controller",
    target_stage: str | None = None,
    target_type: str = "persona",
    target_id: str | None = None,
    extra_metadata: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    did = decision_id or f"pool-publication-op-{uuid.uuid4().hex[:16]}"
    tid = target_id or f"{PERSONA_ID}-{uuid.uuid4().hex[:6]}"
    metadata: Dict[str, Any] = {
        "consultation_decision_id": CONSULT_ID,
        "reason": "risk_panel_abstained",
    }
    if operator_required is not None:
        metadata["operator_required"] = operator_required
    if paper_only is not None:
        metadata["paper_only"] = paper_only
    if decision_kind is not None:
        metadata["decision_kind"] = decision_kind
    if extra_metadata:
        metadata.update(extra_metadata)
    body: Dict[str, Any] = {
        "decision_id": did,
        "tenant_id": TENANT,
        "target_type": target_type,
        "target_id": tid,
        "target_version": "4",
        "action_type": action_type,
        "created_by_id": created_by_id,
        "created_by_role": created_by_role,
        "persona_id": tid if target_type == "persona" else PERSONA_ID,
        "rationale": "Paper operator decision requires review.",
        "evidence_refs": [
            {
                "ref_type": "service_handoff",
                "ref_id": "consult-req-1",
                "storage_ref": {"owner": "consultation-svc", "kind": "envelope_publication_consultation"},
            }
        ],
        "metadata": metadata,
    }
    if target_stage is not None:
        body["target_stage"] = target_stage
    return body


def _propose(client: TestClient, **kwargs: Any) -> Dict[str, Any]:
    body = _proposal_payload(**kwargs)
    resp = client.post("/api/evolution/proposals", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize("decision_kind", ["pool_envelope_publication", "trial_admission"])
@pytest.mark.parametrize("actor_role", ["operator", "approver"])
def test_owner_approve_from_proposed_records_single_step_and_readback(
    client: TestClient, decision_kind: str, actor_role: str
):
    candidate = {"artifact_ref": "strat://alpha/v2", "checksum": "sha256:" + "b" * 64}
    extra = {"candidate": candidate} if decision_kind == "trial_admission" else None
    proposed = _propose(client, decision_kind=decision_kind, extra_metadata=extra)
    did = proposed["decision_id"]
    memo = f"Operator approves paper {decision_kind} after inspecting risk memo"

    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "approve",
            "actor_id": "chloe-ops",
            "actor_role": actor_role,
            "memo": memo,
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 200, resp.text
    decided = resp.json()
    assert decided["decision_state"] == "approved"
    assert decided["approval_decision_id"] is None
    assert len(decided["review_chain"]) == 1
    step = decided["review_chain"][0]
    assert step["step_type"] == "approved"
    assert step["actor_id"] == "chloe-ops"
    assert step["actor_role"] == actor_role
    assert step["note"] == memo
    assert step["decision_mode"] == PAPER_OPERATOR_DECISION_MARKER

    # No dispatch outbox side-writer created (runtime budget: only one review_chain step).
    assert evo_main.dispatch_outbox.list_all(tenant_id=TENANT) == []

    # Readback via GET /api/evolution/proposals/{id} and persona pool_publish_port.read_operator_decision.
    fetched = client.get(f"/api/evolution/proposals/{did}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["decision_state"] == "approved"
    assert fetched.json()["approval_decision_id"] is None

    def _call(method, service, path, persona):
        assert method == "GET" and service == "evolution"
        r = client.get(path)
        assert r.status_code == 200, r.text
        return r.json()

    persona = {"tenant_id": TENANT, "persona_id": proposed["persona_id"]}
    readback = read_operator_decision(
        _call,
        lambda exc: False,
        persona,
        did,
        CONSULT_ID,
        candidate=candidate if decision_kind == "trial_admission" else None,
    )
    assert readback is not None
    assert readback["decision_state"] == "approved"
    assert readback["decision_state"] in OPERATOR_APPROVED
    assert readback["actor_id"] == "chloe-ops"
    assert readback["note"] == memo
    assert readback["approval_decision_id"] is None


@pytest.mark.parametrize("decision_kind", ["pool_envelope_publication", "trial_admission"])
def test_owner_reject_from_proposed_returns_rejected_readback(client: TestClient, decision_kind: str):
    proposed = _propose(client, decision_kind=decision_kind)
    did = proposed["decision_id"]
    memo = "Reject paper publication until drawdown stabilizes"

    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "reject",
            "actor_id": "chloe-ops",
            "actor_role": "operator",
            "memo": memo,
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 200, resp.text
    decided = resp.json()
    assert decided["decision_state"] == "rejected"
    assert decided["approval_decision_id"] is None
    assert len(decided["review_chain"]) == 1
    step = decided["review_chain"][0]
    assert step["step_type"] == "rejected"
    assert step["actor_id"] == "chloe-ops"
    assert step["actor_role"] == "operator"
    assert step["note"] == memo
    assert step["decision_mode"] == PAPER_OPERATOR_DECISION_MARKER

    fetched = client.get(f"/api/evolution/proposals/{did}").json()
    readback = operator_decision_from_record(
        fetched,
        decision_id=did,
        tenant_id=TENANT,
        persona_id=proposed["persona_id"],
        consultation_decision_id=CONSULT_ID,
    )
    assert readback["decision_state"] == "rejected"
    assert readback["decision_state"] in OPERATOR_CLOSED
    assert readback["actor_id"] == "chloe-ops"
    assert readback["note"] == memo
    assert readback["approval_decision_id"] is None


@pytest.mark.parametrize("action,expected_state", [("approve", "approved"), ("reject", "rejected")])
def test_owner_decide_from_reviewed_preserves_chain_and_transitions(
    client: TestClient, action: str, expected_state: str
):
    proposed = _propose(client, decision_kind="pool_envelope_publication")
    did = proposed["decision_id"]
    rev = client.post(
        f"/api/evolution/proposals/{did}/review",
        json={
            "actor_role": "reviewer_on_duty",
            "actor_id": "rev-1",
            "approval_decision_id": "apv-existing-1",
            "note": "Initial review complete",
            "tenant_id": TENANT,
        },
    )
    assert rev.status_code == 200, rev.text
    assert rev.json()["decision_state"] == "reviewed"

    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": action,
            "actor_id": "chloe-ops",
            "actor_role": "approver",
            "memo": f"One-step {action} from reviewed",
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["decision_state"] == expected_state
    assert body["approval_decision_id"] == "apv-existing-1"
    assert len(body["review_chain"]) == 2
    assert body["review_chain"][0]["step_type"] == "reviewed"
    assert body["review_chain"][1]["step_type"] == expected_state
    assert body["review_chain"][1]["decision_mode"] == PAPER_OPERATOR_DECISION_MARKER
    assert body["review_chain"][1]["actor_id"] == "chloe-ops"
    assert body["review_chain"][1]["actor_role"] == "approver"


@pytest.mark.parametrize("first_action", ["approve", "reject"])
@pytest.mark.parametrize("second_action", ["approve", "reject"])
def test_owner_second_decision_returns_409(client: TestClient, first_action: str, second_action: str):
    proposed = _propose(client)
    did = proposed["decision_id"]
    first = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": first_action,
            "actor_id": "op-1",
            "actor_role": "operator",
            "memo": "First decision memo",
            "tenant_id": TENANT,
        },
    )
    assert first.status_code == 200, first.text

    second = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": second_action,
            "actor_id": "op-2",
            "actor_role": "approver",
            "memo": "Second attempt should conflict",
            "tenant_id": TENANT,
        },
    )
    assert second.status_code == 409, second.text
    after = client.get(f"/api/evolution/proposals/{did}").json()
    assert after["decision_state"] == first.json()["decision_state"]
    assert len(after["review_chain"]) == 1


def test_owner_canceled_decision_returns_409(client: TestClient):
    proposed = _propose(client)
    did = proposed["decision_id"]
    cancel = client.post(
        f"/api/evolution/proposals/{did}/cancel",
        json={"actor_role": "operator", "actor_id": "op-1", "note": "Canceled", "tenant_id": TENANT},
    )
    assert cancel.status_code == 200, cancel.text
    again = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "approve",
            "actor_id": "op-1",
            "actor_role": "operator",
            "memo": "Should conflict on canceled",
            "tenant_id": TENANT,
        },
    )
    assert again.status_code == 409, again.text


def test_owner_concurrent_cas_collision_returns_409(client: TestClient, monkeypatch):
    proposed = _propose(client)
    did = proposed["decision_id"]
    real_put = evo_main.store.put
    raced = {"done": False}

    def racing_put(decision):
        if not raced["done"]:
            raced["done"] = True
            winner = evo_main.store.get(did)
            assert winner is not None
            winner.decide_paper_operator(
                "reject", actor_role="operator", actor_id="winner-op", memo="Winner rejected first",
                actor_tenant_id=TENANT,
            )
            real_put(winner)
        return real_put(decision)

    monkeypatch.setattr(evo_main.store, "put", racing_put)
    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "approve",
            "actor_id": "loser-op",
            "actor_role": "operator",
            "memo": "Loser approve",
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 409, resp.text
    assert client.get(f"/api/evolution/proposals/{did}").json()["decision_state"] == "rejected"


@pytest.mark.parametrize(
    "overrides",
    [
        {"paper_only": False},
        {"paper_only": None},
        {"paper_only": "true"},
        {"operator_required": False},
        {"operator_required": None},
        {"decision_kind": "harness_adoption"},
        {"decision_kind": None},
        {"created_by_id": "evolution-controller"},
        {"created_by_role": "operator"},
        {"action_type": "retrain"},
        {"action_type": "freeze", "target_stage": "paper"},
        {"action_type": "freeze", "target_stage": "live"},
        {"target_stage": "live"},
        {"target_stage": "canary"},
    ],
)
def test_owner_out_of_scope_record_returns_403(client: TestClient, overrides: Dict[str, Any]):
    proposed = _propose(client, **overrides)
    did = proposed["decision_id"]
    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "approve",
            "actor_id": "chloe-ops",
            "actor_role": "operator",
            "memo": "Attempt on out-of-scope record",
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 403, f"expected 403 for {overrides}, got {resp.status_code}: {resp.text}"
    assert client.get(f"/api/evolution/proposals/{did}").json()["decision_state"] == "proposed"


@pytest.mark.parametrize("bad_role", ["viewer", "reviewer", "risk_owner", "governance_committee", "evolution_controller"])
def test_owner_disallowed_actor_role_returns_403(client: TestClient, bad_role: str):
    proposed = _propose(client)
    did = proposed["decision_id"]
    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={
            "approval_action": "approve",
            "actor_id": "actor-1",
            "actor_role": bad_role,
            "memo": "Role not permitted for paper operator decision",
            "tenant_id": TENANT,
        },
    )
    assert resp.status_code == 403, resp.text
    assert client.get(f"/api/evolution/proposals/{did}").json()["decision_state"] == "proposed"


def test_owner_cross_tenant_returns_403(client: TestClient):
    proposed = _propose(client)
    did = proposed["decision_id"]
    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        headers={"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": "tenant-other"},
        json={
            "approval_action": "approve",
            "actor_id": "chloe-ops",
            "actor_role": "operator",
            "memo": "Cross-tenant attempt",
            "tenant_id": "tenant-other",
        },
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.parametrize(
    "bad_body",
    [
        {"approval_action": "approve", "actor_id": "op-1", "actor_role": "operator", "memo": "   "},
        {"approval_action": "approve", "actor_id": "", "actor_role": "operator", "memo": "Valid memo"},
        {"approval_action": "cancel", "actor_id": "op-1", "actor_role": "operator", "memo": "Valid memo"},
    ],
)
def test_owner_invalid_inputs_return_422(client: TestClient, bad_body: Dict[str, Any]):
    proposed = _propose(client)
    did = proposed["decision_id"]
    resp = client.post(
        f"/api/evolution/proposals/{did}/paper-operator-decision",
        json={**bad_body, "tenant_id": TENANT},
    )
    assert resp.status_code == 422, resp.text
    assert client.get(f"/api/evolution/proposals/{did}").json()["decision_state"] == "proposed"


def test_governance_validation_blocks_execute_without_governance_approval_and_out_of_scope_marker():
    decision = EvolutionDecision.from_dict(
        {
            **_proposal_payload(decision_kind="pool_envelope_publication"),
            "decision_state": "proposed",
            "risk_level": "low",
            "created_at": "2026-12-11T10:00:00Z",
        }
    )
    decision.decide_paper_operator(
        "approve",
        actor_role="operator",
        actor_id="chloe-ops",
        memo="Approved paper pool publish",
        actor_tenant_id=TENANT,
    )
    reloaded = EvolutionDecision.from_dict(decision.to_dict())
    assert validate_evolution_decision(reloaded) == []

    # Execution still requires real governance approval & reviewed step.
    reloaded.execute(
        EvolutionActorRole.EVOLUTION_CONTROLLER,
        "ctrl",
        ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            plane=ExecutionPlane.GOVERNANCE,
            executed_at="2026-12-11T10:05:00Z",
            execution_ref_id="ref-1",
        ),
        cooldown_ends_at="2026-12-12T10:05:00Z",
        observation_window_ends_at="2026-12-12T10:05:00Z",
        actor_tenant_id=TENANT,
    )
    errors = validate_evolution_decision(reloaded)
    assert any("approval_decision_id is required" in err for err in errors)
    assert any("reviewed step" in err for err in errors)

    # An out-of-scope decision carrying the paper-operator marker fails validation.
    out_of_scope = EvolutionDecision.from_dict(
        {
            **_proposal_payload(paper_only=False),
            "decision_state": "approved",
            "risk_level": "low",
            "created_at": "2026-12-11T10:00:00Z",
        }
    )
    out_of_scope.review_chain.append(
        ReviewStep(
            step_type=ReviewStepType.APPROVED,
            actor_role="operator",
            actor_id="chloe-ops",
            timestamp="2026-12-11T10:01:00Z",
            note="Should not validate",
            decision_mode=PAPER_OPERATOR_DECISION_MARKER,
        )
    )
    out_errors = validate_evolution_decision(out_of_scope)
    assert any("only allowed for in-scope paper operator decisions" in err for err in out_errors)
