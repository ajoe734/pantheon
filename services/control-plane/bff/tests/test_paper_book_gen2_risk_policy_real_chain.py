"""PAPER-TRADER-BOOK-GEN2-RISK-POLICY-REFUSED-20261129 (repro + regression)."""
from __future__ import annotations

import pytest

from services.control_plane.bff.personas import service
from services.control_plane.bff.personas.trader_paper_book import (
    _ensure_paper_book_risk_policy,
    trader_paper_book_generation_ids,
)

from .test_paper_risk_policy_gate_real_chain import (  # noqa: F401
    PERSONA,
    TENANT,
    world,
)


def _make_gen2_pool(world, generation=2, currency="USD", budget=100000.0):
    coordinator = service._chain_paper_capital_coordinator(TENANT)
    ids = trader_paper_book_generation_ids(TENANT, PERSONA, generation)
    receipt = coordinator.ensure_chain_paper_capital(
        tenant_id=TENANT,
        persona_id=PERSONA,
        capital_pool_id=ids.capital_pool_id,
        binding_id=ids.persona_capital_binding_id,
        requested_by="operator-1",
        currency=currency,
        name="trader paper pool",
        budget=budget,
        mandate="user_private_agora_servant_paper_book",
        labels={"task_id": "PAPER-TRADER-BOOK-PROVISION-20261127", "paper_only": True},
    )
    return coordinator, ids, receipt


def test_gen2_two_step_risk_policy_against_real_capital(world):
    coordinator, ids, receipt = _make_gen2_pool(world)
    pool, resolution = _ensure_paper_book_risk_policy(
        coordinator,
        tenant_id=TENANT,
        persona_id=PERSONA,
        ids=ids,
        requested_by="operator-1",
        capital_pool=receipt["capital_pool"],
        persona_record={"persona_id": PERSONA, "id": PERSONA, "risk_level": "low"},
        persona_write_owner=None,
        env=None,
    )
    assert pool["metadata"]["risk_policy"]
    assert resolution["resolved"] is True


def _apply(coordinator, ids, receipt):
    return _ensure_paper_book_risk_policy(
        coordinator, tenant_id=TENANT, persona_id=PERSONA, ids=ids, requested_by="operator-1",
        capital_pool=receipt["capital_pool"],
        persona_record={"persona_id": PERSONA, "id": PERSONA, "risk_level": "low"},
        persona_write_owner=None, env=None)


def test_gen2_after_gen1_retired(world):
    c1, ids1, r1 = _make_gen2_pool(world, 1)
    _apply(c1, ids1, r1)
    c1.retire_chain_paper_capital(
        tenant_id=TENANT, persona_id=PERSONA, capital_pool_id=ids1.capital_pool_id,
        binding_id=ids1.persona_capital_binding_id)
    c2, ids2, r2 = _make_gen2_pool(world, 2)
    pool, resolution = _apply(c2, ids2, r2)
    assert resolution["resolved"] is True


def test_gen2_twd_hosted_shape(world):
    c, ids, r = _make_gen2_pool(world, 2, "TWD", 10_000_000.0)
    pool, resolution = _apply(c, ids, r)
    assert resolution["resolved"] is True


def _hosted_draft(monkeypatch):
    from services.control_plane.bff.persona_provisioning_coordinator import DraftResult, PersonaProvisioningCoordinator
    from .test_paper_risk_policy_gate_real_chain import DRAFT

    policy = {**DRAFT, "max_sector_exposure": 0.3, "liquidity_constraints": {"max_order_pct_adv": 0.05}}
    monkeypatch.setattr(PersonaProvisioningCoordinator, "_drafter", lambda self: lambda inputs: DraftResult(
        True, policy=dict(policy), provenance={"source": "risk_officer_draft", "agent_id": "risk-officer",
                                               "input_digest": "hosted-gen2-sector-liquidity"}))
    return policy


def _repair_gen2(coordinator, ids):
    return coordinator.repair_paper_pool_risk_policy(
        tenant_id=TENANT, persona_id=PERSONA, capital_pool_id=ids.capital_pool_id,
        requested_by="operator-1", requested_profile="low", diagnose_capital_refusal=True)


def _prepare_hosted_draft(world, monkeypatch):
    import sys
    from .test_paper_risk_policy_gate_real_chain import _proposals

    monkeypatch.setattr(sys.modules[__name__], "PERSONA", "agora-servant-799a3ce8c021b91cbb54")
    policy = _hosted_draft(monkeypatch)
    c, ids, receipt = _make_gen2_pool(world, 2, "TWD", 10_000_000.0)
    first = _repair_gen2(c, ids)
    assert first["owner_decision_request"]["paper_gate_status"] == "decided_approved_by_automated_gate"
    approval = next(p for p in _proposals(world) if p["target_id"] == ids.capital_pool_id)
    pool = c._owner_get("capital", f"/api/capital-pools/{ids.capital_pool_id}")
    assert not pool["metadata"].get("profile_mapping_approval_id")
    return c, ids, receipt, policy, approval


def test_gen2_hosted_sector_liquidity_draft_two_step_with_real_authority(world, monkeypatch):
    c, ids, receipt, policy, approval = _prepare_hosted_draft(world, monkeypatch)
    second = _repair_gen2(c, ids)
    assert second["repaired"] and second["after_resolution"]["resolved"]
    pool = c._owner_get("capital", f"/api/capital-pools/{ids.capital_pool_id}")
    assert pool["metadata"]["profile_mapping_approval_id"] == approval["decision_id"]
    assert pool["metadata"]["risk_policy"]["max_sector_exposure"] == policy["max_sector_exposure"]
    assert pool["metadata"]["risk_policy"]["liquidity_constraints"] == policy["liquidity_constraints"]


def test_expired_unapplied_gen2_draft_is_reproposed_then_applied(world, monkeypatch):
    from services.governance import main as gov_main
    from .test_paper_risk_policy_gate_real_chain import _proposals

    c, ids, receipt, policy, approval = _prepare_hosted_draft(world, monkeypatch)
    old_id = approval["decision_id"]
    # Owner persistence contains the hosted failure shape: approved, expired,
    # and never bound to the pool because the activating PATCH failed.
    gov_main.store.rows[old_id]["expires_at"] = "2026-11-30T09:46:07Z"
    renewal = _repair_gen2(c, ids)
    req = renewal["owner_decision_request"]
    new_id = req["governance_proposal_id"]
    assert new_id == c._renewal_decision_id(old_id) != old_id
    assert req["paper_gate_status"] == "decided_approved_by_automated_gate"
    approved = [p for p in _proposals(world) if p["target_id"] == ids.capital_pool_id]
    assert len(approved) == 2
    fresh = next(p for p in approved if p["decision_id"] == new_id)
    assert fresh["metadata"]["subject"]["renewal_of"] == old_id
    assert fresh["metadata"]["subject"]["risk_officer_draft"]["policy"] == policy
    assert gov_main.store.rows[old_id]["expires_at"] == "2026-11-30T09:46:07Z"
    pool, resolution = _apply(c, ids, receipt)
    assert resolution["resolved"]
    assert pool["metadata"]["profile_mapping_approval_id"] == new_id
    assert _repair_gen2(c, ids)["idempotent_noop"]
    assert len([p for p in _proposals(world) if p["target_id"] == ids.capital_pool_id]) == 2


@pytest.mark.parametrize("invalid", [{"revoked_at": "2026-11-30T00:00:00Z"},
                                     {"superseded_by": "other-decision"},
                                     {"decision": "rejected"}])
def test_expiry_never_renews_non_authoritative_approval(world, monkeypatch, invalid):
    from services.governance import main as gov_main
    from .test_paper_risk_policy_gate_real_chain import _proposals

    c, ids, receipt, policy, approval = _prepare_hosted_draft(world, monkeypatch)
    old_id = approval["decision_id"]
    gov_main.store.rows[old_id].update(expires_at="2026-11-30T09:46:07Z", **invalid)
    result = _repair_gen2(c, ids)
    assert not result["after_resolution"]["resolved"]
    assert len([p for p in _proposals(world) if p["target_id"] == ids.capital_pool_id]) == 1
    assert gov_main.store.get(c._renewal_decision_id(old_id)) is None


@pytest.mark.parametrize("suffix", ["/review", "/decide"])
@pytest.mark.parametrize("status", [401, 403, 409, 500, 503])
def test_real_governance_gate_refusal_keeps_owner_status(world, monkeypatch, suffix, status):
    from services.control_plane.bff.persona_provisioning_coordinator import PersonaProvisioningCoordinationError

    _hosted_draft(monkeypatch)
    c, ids, receipt = _make_gen2_pool(world, 2, "TWD", 10_000_000.0)
    world.faults[suffix] = (status, "governance owner detail")
    with pytest.raises(PersonaProvisioningCoordinationError) as caught:
        _apply(c, ids, receipt)
    assert caught.value.owner_status == status
    assert caught.value.owner_message == "governance owner detail"
    assert caught.value.owner == "governance"
    assert caught.value.reason_code == ("paper_book_owner_unavailable" if status >= 500 else
                                       "paper_book_owner_conflict" if status == 409 else "paper_book_owner_refused")


def test_expired_draft_renewal_reuses_pending_proposal_after_gate_refusal(world, monkeypatch):
    from services.governance import main as gov_main
    from .test_paper_risk_policy_gate_real_chain import _proposals

    c, ids, receipt, policy, approval = _prepare_hosted_draft(world, monkeypatch)
    old_id = approval["decision_id"]
    gov_main.store.rows[old_id]["expires_at"] = "2026-11-30T09:46:07Z"
    world.faults["/review"] = (403, "gate refused renewal")
    refused = _repair_gen2(c, ids)["owner_decision_request"]
    assert refused["paper_gate_status"] == "gate_refused:403"
    renewal_id = c._renewal_decision_id(old_id)
    assert refused["governance_proposal_id"] == renewal_id
    world.faults.clear()
    retry = _repair_gen2(c, ids)["owner_decision_request"]
    assert retry["governance_proposal_id"] == renewal_id
    assert retry["governance_proposal_status"] == "reused_existing_pending_proposal"
    assert retry["paper_gate_status"] == "decided_approved_by_automated_gate"
    assert _repair_gen2(c, ids)["after_resolution"]["resolved"]
    assert len([p for p in _proposals(world) if p["target_id"] == ids.capital_pool_id]) == 2
