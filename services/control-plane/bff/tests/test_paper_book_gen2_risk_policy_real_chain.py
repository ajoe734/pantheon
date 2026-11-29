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
