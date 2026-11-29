"""Paused books stay readable; absence and upstream failure remain distinct."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.agora.servant.router import _stable_servant_persona_id
from services.control_plane.bff.agora.trading_room.router import create_trading_room_router
from services.control_plane.bff.agora.trading_room.store import make_trading_room_store
from services.control_plane.bff.auth.policy import bff_error, extract_identity, require_read_role
from services.control_plane.bff.models import utc_now
from services.control_plane.bff.persona_provisioning_coordinator import PersonaProvisioningCoordinationError
from services.control_plane.bff.personas.trader_paper_book import (
    _validate_runtime_binding_readback,
    read_trader_paper_book,
    trader_paper_book_ids,
    trader_paper_runtime_id,
)
from services.control_plane.bff.tests.test_trader_paper_book_provisioning import (
    TENANT_ID, _mint_bearer, owner_stack,  # noqa: F401
)
from services.runtime_manager.runtime_binding import RuntimeBinding

USER = "trader-paused-readback"
PERSONA = _stable_servant_persona_id(tenant_id=TENANT_ID, agora_user_id=USER)
# Recorded owner admission receipt (2026-11-28); test owner ids are isolated.
PAUSE = {
    "reason_code": "market_input_missing",
    "source_snapshot_id": None,
    "source_event_time": None,
    "observed_at": "2026-11-28T10:46:00Z",
    "max_age_seconds": 86400,
    "pause_command_ref": "cmd-stale-pause-recorded",
    "resume_snapshot_id": None,
    "resumed_at": None,
}
ROUTES = ("/bff/agora/servant/paper-book", "/bff/agora/trading-room/paper-book")


@pytest.fixture
def book_stack(owner_stack, monkeypatch):
    ids = trader_paper_book_ids(TENANT_ID, PERSONA)
    coordinator = owner_stack["coordinator_for_tenant"](TENANT_ID)
    coordinator.ensure_chain_paper_capital(
        tenant_id=TENANT_ID, persona_id=PERSONA, capital_pool_id=ids.capital_pool_id,
        binding_id=ids.persona_capital_binding_id, requested_by=USER, currency="TWD",
        name="paused readback", budget=10_000_000.0,
        mandate="user_private_agora_servant_paper_book", labels={"paper_only": True},
    )
    binding = RuntimeBinding(
        binding_id="rb-paused-readback", runtime_id=trader_paper_runtime_id(ids),
        capital_pool_id=ids.capital_pool_id, plan_id=ids.deployment_plan_id,
        artifact_id=ids.strategy_artifact_id, artifact_version=ids.version,
        deployment_mode="paper", execution_mode="paper", status="paused",
        effective_at="2026-11-27T09:42:01Z",
        persona_capital_binding_id=ids.persona_capital_binding_id,
        metadata={"tenant_id": TENANT_ID, "persona_id": PERSONA,
                  "session_admission": deepcopy(PAUSE), "paper_only": True},
    )
    owner_stack["rm_service"]._store.create(binding)
    runtime = owner_stack["rm_client"]
    list_spy = Mock(wraps=runtime.list_by_pool)
    monkeypatch.setattr(runtime, "list_by_pool", list_spy)
    for mutation in ("transition", "deploy", "replace"):
        monkeypatch.setattr(runtime, mutation, Mock(side_effect=AssertionError("read mutated runtime")))
    reader = lambda tenant_id, persona_id, **kw: read_trader_paper_book(
        tenant_id, persona_id, coordinator=coordinator, runtime_client=runtime, **kw
    )
    monkeypatch.setattr(
        "services.control_plane.bff.personas.service._chain_paper_capital_coordinator",
        lambda tenant_id: coordinator,
    )
    store = make_trading_room_store()
    app = FastAPI()
    app.include_router(create_trading_room_router(
        extract_identity=extract_identity, require_read_role=require_read_role,
        bff_error=bff_error, utc_now=utc_now, trading_room_store=store,
        decision_lock_owner=SimpleNamespace(), paper_book_reader=reader,
        paper_book_order_client=SimpleNamespace(list_paper_orders=lambda **kw: {"orders": []}),
        binding_telemetry_client=SimpleNamespace(get_binding_telemetry=lambda **kw: {}),
    ))
    owner_stack["capital_calls"].clear()
    return {**owner_stack, "trading_client": TestClient(app), "reader": reader,
            "binding": binding.to_dict(), "ids": ids, "list_spy": list_spy, "coordinator": coordinator,
            "headers": {"Authorization": _mint_bearer(sub=USER, tenant_id=TENANT_ID)}}


@pytest.mark.parametrize("status", ["active", "pending_pause", "paused", "draining"])
def test_both_routes_read_owner_state_without_writes_or_extra_reads(book_stack, monkeypatch, status):
    stack = book_stack
    binding = deepcopy(stack["binding"])
    binding["status"] = status
    if status == "active":
        binding["metadata"].pop("session_admission")
    elif status == "draining":
        binding["metadata"].pop("session_admission")
        binding["metadata"]["exclusion_reason"] = "operator_draining"
    stack["list_spy"].side_effect = lambda pool: [deepcopy(binding)]
    before = stack["rm_service"].get_binding(binding["binding_id"]).to_dict()
    for client, route in zip((stack["client"], stack["trading_client"]), ROUTES):
        stack["capital_calls"].clear()
        stack["list_spy"].reset_mock()
        response = client.get(route, headers=stack["headers"])
        assert response.status_code == 200, response.text
        payload = response.json()["data"]
        book = payload["paper_book"] if "paper_book" in payload else payload
        assert book["runtime_binding_status"] == status
        assert book["runtime_binding_reason_code"] == (
            None if status == "active" else "operator_draining" if status == "draining" else "market_input_missing"
        )
        if route == ROUTES[1]:
            assert book["starting_capital"] == 10_000_000
            assert book["currency"] == "TWD"
        else:
            assert book["runtime_binding"]["metadata"] == binding["metadata"]
        assert len(stack["capital_calls"]) == 2
        assert all(method == "GET" for method, *_ in stack["capital_calls"])
        stack["list_spy"].assert_called_once_with(stack["ids"].capital_pool_id)
        assert stack["rm_service"].get_binding(binding["binding_id"]).to_dict() == before


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("capital_pool_id", "foreign", "runtime_binding_pool_mismatch"),
    ("persona_capital_binding_id", "foreign", "runtime_binding_capital_binding_mismatch"),
    ("deployment_mode", "live", "non_paper_runtime_binding"),
    ("execution_mode", "canary", "non_paper_runtime_binding"),
    ("tenant_id", "foreign", "runtime_binding_tenant_mismatch"),
    ("persona_id", "foreign", "runtime_binding_persona_mismatch"),
    ("sponsor_persona_id", "foreign", "runtime_binding_persona_mismatch"),
])
def test_paused_read_preserves_all_identity_and_paper_checks(book_stack, field, value, reason):
    stack = book_stack
    binding = deepcopy(stack["binding"])
    target = binding["metadata"] if field in {"tenant_id", "persona_id", "sponsor_persona_id"} else binding
    target[field] = value
    stack["list_spy"].side_effect = lambda pool: [binding]
    with pytest.raises(PersonaProvisioningCoordinationError) as error:
        stack["reader"](TENANT_ID, PERSONA)
    assert error.value.reason_code == reason
    for client, route in zip((stack["client"], stack["trading_client"]), ROUTES):
        response = client.get(route, headers=stack["headers"])
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error"]["details"]["reason_code"] == reason


@pytest.mark.parametrize("status", ["paused", "draining", "pending_pause"])
def test_ensure_default_validator_still_requires_active(book_stack, status):
    binding = {**book_stack["binding"], "status": status}
    ids = book_stack["ids"]
    with pytest.raises(PersonaProvisioningCoordinationError, match="expected 'active'"):
        _validate_runtime_binding_readback(
            binding, tenant_id=TENANT_ID, persona_id=PERSONA,
            capital_pool_id=ids.capital_pool_id, persona_capital_binding_id=ids.persona_capital_binding_id,
        )


@pytest.mark.parametrize(("owner", "error", "reason"), [
    ("capital", OSError("capital read timeout"), "capital_owner_unavailable"),
    ("runtime", RuntimeError("runtime-manager transport failed"), "runtime_manager_unavailable"),
    ("runtime", PersonaProvisioningCoordinationError("owner failure", reason_code="owner_record_unreadable"), "owner_record_unreadable"),
])
def test_both_routes_keep_owner_failures_typed_and_non_404(book_stack, monkeypatch, owner, error, reason):
    stack = book_stack
    if owner == "capital":
        coordinator = stack["coordinator"]
        monkeypatch.setattr(coordinator.transport, "get", Mock(side_effect=error))
    else:
        stack["list_spy"].side_effect = error
    for client, route in zip((stack["client"], stack["trading_client"]), ROUTES):
        response = client.get(route, headers=stack["headers"])
        assert response.status_code == 409, response.text
        details = response.json()["detail"]["error"]["details"]
        assert details["reason"] == reason
        assert details["reason_code"] == reason


def test_only_absence_is_not_found_and_foreign_ids_stay_private(book_stack):
    stack = book_stack
    other_headers = {"Authorization": _mint_bearer(sub="trader-no-book", tenant_id=TENANT_ID)}
    for client, route in zip((stack["client"], stack["trading_client"]), ROUTES):
        response = client.get(route, headers=other_headers)
        assert response.status_code == 404, response.text
        assert response.json()["detail"]["error"]["details"]["reason"] == "paper_book_not_found"
    for key in ("user_id", "tenant_id", "servant_persona_id", "capital_pool_id", "runtime_binding_id", "runtime_id"):
        response = stack["trading_client"].get(ROUTES[1], params={key: "foreign"}, headers=stack["headers"])
        assert response.status_code == 404, (key, response.text)
        assert response.json()["detail"]["error"]["details"]["reason"] == "paper_book_not_found"


@pytest.mark.parametrize(("error", "status", "reason"), [
    (RuntimeError("reader unavailable"), 503, "paper_book_readback_unavailable"),
    (OSError("reader timed out"), 503, "paper_book_readback_unavailable"),
    (KeyError("corrupt owner receipt"), 503, "paper_book_readback_unavailable"),
    (PersonaProvisioningCoordinationError("bad owner record", reason_code="owner_read_failed"), 409, "owner_read_failed"),
])
def test_injected_reader_failures_are_typed_on_both_routes(owner_stack, error, status, reason):
    from services.control_plane.bff.agora.servant.router import create_servant_router

    def failing_reader(*args, **kwargs):
        raise error

    app = FastAPI()
    common = dict(extract_identity=extract_identity, require_read_role=require_read_role,
                  bff_error=bff_error, utc_now=utc_now)
    app.include_router(create_servant_router(
        **common, require_write_role=lambda identity: None,
        get_read_store=lambda: owner_stack["persona_owner"], read_paper_book=failing_reader,
    ))
    app.include_router(create_trading_room_router(
        **common, trading_room_store=make_trading_room_store(), paper_book_reader=failing_reader,
    ))
    with TestClient(app) as client:
        for route in ROUTES:
            response = client.get(route, headers={"Authorization": _mint_bearer(sub=USER)})
            assert response.status_code == status, response.text
            assert response.json()["detail"]["error"]["details"]["reason_code"] == reason


def test_malformed_reader_result_is_not_mistaken_for_absence():
    from services.control_plane.bff.agora.trading_room.paper_book_readback import build_trader_paper_book_readback

    with pytest.raises(PersonaProvisioningCoordinationError) as error:
        build_trader_paper_book_readback(
            tenant_id=TENANT_ID, user_id=USER, store=SimpleNamespace(),
            decision_lock_owner=None, paper_book_reader=lambda *args, **kwargs: [],
        )
    assert error.value.reason_code == "paper_book_readback_invalid"
