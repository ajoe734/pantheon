"""PAPER-TRADER-BOOK-GEN2-RISK-POLICY-REFUSED-20261129.

An owner HTTP refusal inside ensure_trader_paper_book is a typed
PersonaProvisioningCoordinationError carrying the owner's status and message;
the route answers a typed 4xx/503, never 500, and a replay resumes from the
existing generation-2 owner ids without retiring generation 1 again.
"""
from __future__ import annotations

import email.message
import io
import json
import urllib.error
from typing import Any, Dict, List

import pytest

from services.control_plane.bff.persona_provisioning_coordinator import (
    PersonaProvisioningCoordinationError,
)
from services.control_plane.bff.personas import trader_paper_book
from services.control_plane.bff.personas.trader_paper_book import (
    TRADER_PAPER_BOOK_PROVISIONED_STEP,
    trader_paper_book_generation_ids,
)
from services.control_plane.bff.tests.test_trader_paper_book_legacy_book_repair import (  # noqa: F401
    HOSTED_PERSONA,
    HOSTED_TENANT,
    MARKET_INPUT_MISSING_PAUSE,
    _ensure_hosted,
    _seed_recorded_legacy_book,
    _servant_retirement_spies,
)
from services.control_plane.bff.tests.test_trader_paper_book_provisioning import (  # noqa: F401
    _mint_bearer,
    _reload_capital_pools,
    owner_stack,
)


def _http_error(status: int, detail: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "http://capital/api/capital-pools/pool-x/status",
        status,
        "Forbidden",
        email.message.Message(),
        io.BytesIO(json.dumps({"detail": detail}).encode()),
    )


def test_refused_second_risk_policy_update_is_typed_and_replay_resumes_generation_two(
    owner_stack: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = _seed_recorded_legacy_book(
        owner_stack, monkeypatch, status="paused", session_admission=MARKET_INPUT_MISSING_PAUSE
    )
    coordinator = seeded["coordinator"]
    key = seeded["legacy"].idempotency_key
    retire_calls: List[int] = []
    orig_retire_case = coordinator.retire_case

    def _counting_retire_case(*args: Any, **kwargs: Any) -> Any:
        retire_calls.append(1)
        return orig_retire_case(*args, **kwargs)

    monkeypatch.setattr(coordinator, "retire_case", _counting_retire_case)
    servant_calls = _servant_retirement_spies(coordinator)

    orig_policy = trader_paper_book._ensure_paper_book_risk_policy
    gen2_pool = trader_paper_book_generation_ids(HOSTED_TENANT, HOSTED_PERSONA, 2).capital_pool_id
    refusals: List[int] = []

    def _refuse_once(*args: Any, **kwargs: Any) -> Any:
        ids = kwargs["ids"]
        if ids.capital_pool_id == gen2_pool and not refusals:
            refusals.append(1)
            raise _http_error(403, "Risk policy rejected: approval target_version mismatch")
        return orig_policy(*args, **kwargs)

    monkeypatch.setattr(trader_paper_book, "_ensure_paper_book_risk_policy", _refuse_once)

    with pytest.raises(PersonaProvisioningCoordinationError) as caught:
        _ensure_hosted(owner_stack, coordinator)
    err = caught.value
    assert err.reason_code == "paper_book_owner_refused"
    assert err.owner_status == 403
    assert err.owner_message == "Risk policy rejected: approval target_version mismatch"
    assert "HTTP 403" in str(err) and "target_version mismatch" in str(err)

    stuck = coordinator.store.get(HOSTED_TENANT, key)
    assert stuck.state == "provisioning"
    assert stuck.references["book_generation"]["generation"] == 2
    assert retire_calls == [1]

    book = _ensure_hosted(owner_stack, coordinator)
    gen1 = seeded["ids"]
    gen2 = trader_paper_book_generation_ids(HOSTED_TENANT, HOSTED_PERSONA, 2)
    assert book["book_generation"] == 2
    assert retire_calls == [1]
    assert servant_calls == []
    assert sorted(_reload_capital_pools(owner_stack["capital_dir"])) == sorted(
        [gen1.capital_pool_id, gen2.capital_pool_id]
    )
    active = [
        b
        for b in owner_stack["rm_service"].find_bindings_for_pool(gen2.capital_pool_id)
        if b.status not in {"retired", "revoked"}
    ]
    assert len(active) == 1 and active[0].status == "active"
    final = coordinator.store.get(HOSTED_TENANT, key)
    assert final.state == "succeeded"
    assert final.current_step == TRADER_PAPER_BOOK_PROVISIONED_STEP
    assert list(final.references["book_generations"]) == ["1"]


@pytest.mark.parametrize(
    ("owner_status", "reason_code"),
    [
        (401, "paper_book_owner_refused"),
        (403, "paper_book_owner_refused"),
        (409, "paper_book_owner_conflict"),
        (500, "paper_book_owner_unavailable"),
        (503, "paper_book_owner_unavailable"),
    ],
)
def test_every_owner_refusal_class_is_typed_in_ensure(
    owner_stack: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    owner_status: int,
    reason_code: str,
) -> None:
    def _boom(**_kw: Any) -> Any:
        raise _http_error(owner_status, "owner says no")

    monkeypatch.setattr(trader_paper_book, "_ensure_trader_paper_book_generation", _boom)
    with pytest.raises(PersonaProvisioningCoordinationError) as caught:
        _ensure_hosted(owner_stack, owner_stack["coordinator_for_tenant"](HOSTED_TENANT))
    assert caught.value.reason_code == reason_code
    assert caught.value.owner_status == owner_status
    assert caught.value.owner_message == "owner says no"


@pytest.mark.parametrize(
    ("owner_status", "expected_http"), [(403, 409), (409, 409), (401, 409), (500, 503), (503, 503)]
)
def test_ensure_route_answers_typed_error_never_500(
    owner_stack: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    owner_status: int,
    expected_http: int,
) -> None:
    def _boom(**_kw: Any) -> Any:
        raise _http_error(owner_status, "Risk policy rejected: owner detail")

    monkeypatch.setattr(trader_paper_book, "_ensure_trader_paper_book_generation", _boom)
    headers = {
        "Authorization": _mint_bearer(sub="trader-alice", tenant_id="tenant-alpha"),
        "Idempotency-Key": "idem-refused-1",
        "X-Request-Id": "req-refused-1",
        "X-Tenant-Id": "tenant-alpha",
    }
    resp = owner_stack["client"].post("/bff/agora/servant/paper-book/ensure", headers=headers, json={})
    assert resp.status_code == expected_http, resp.text
    body = resp.json()["detail"]["error"]
    assert body["code"] != "INTERNAL_ERROR"
    assert "owner detail" in body["details"]["reason"]
    assert body["details"]["precondition_failed"] == "paper_book_provisioning"
    assert body["details"]["owner_status"] == owner_status
    assert body["details"]["owner_message"] == "Risk policy rejected: owner detail"
    assert body["details"]["reason_code"].startswith("paper_book_owner_")


# --- Runtime-Manager refusals arrive through the real RuntimeManagerClient ---
# The real client turns HTTPError/URLError into RuntimeManagerClientError; the
# read, deploy and deploy-reconciliation paths must keep the owner's status and
# message instead of collapsing them into a generic conflict.

import urllib.request

RUNTIME_OWNER_URL = "http://runtime-manager.test"


def _route_runtime_owner(monkeypatch: pytest.MonkeyPatch, owner_status: Any) -> None:
    """Answer the real RuntimeManagerClient's HTTP calls with an owner refusal.

    Other owners keep the owner_stack routing; the client's own HTTPError /
    URLError conversion runs unchanged.
    """
    delegate = urllib.request.urlopen

    def _urlopen(request: Any, timeout: Any = None) -> Any:
        url = getattr(request, "full_url", str(request))
        if not url.startswith(RUNTIME_OWNER_URL):
            return delegate(request, timeout=timeout)
        if owner_status is None:
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        body = json.dumps({"error": {"code": "OWNER_REFUSAL", "message": "runtime owner detail"}})
        raise urllib.error.HTTPError(url, owner_status, "refused", email.message.Message(), io.BytesIO(body.encode()))

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)


def _http_runtime_client(owner_stack: Dict[str, Any]) -> Any:
    return type(owner_stack["rm_client"])(base_url=RUNTIME_OWNER_URL, bearer_token="rm-test-token", timeout_seconds=5)


def _post_ensure(owner_stack: Dict[str, Any], key: str) -> Any:
    headers = {
        "Authorization": _mint_bearer(sub="trader-alice", tenant_id="tenant-alpha"),
        "Idempotency-Key": key,
        "X-Request-Id": key,
        "X-Tenant-Id": "tenant-alpha",
    }
    return owner_stack["client"].post("/bff/agora/servant/paper-book/ensure", headers=headers, json={})


@pytest.mark.parametrize("path", ["read", "deploy", "reconcile_read"])
@pytest.mark.parametrize(
    ("owner_status", "expected_http", "reason_code"),
    [
        (403, 409, "paper_book_owner_refused"),
        (409, 409, "paper_book_owner_conflict"),
        (503, 503, "paper_book_owner_unavailable"),
        (None, 503, "paper_book_owner_unavailable"),  # transport unavailable
    ],
)
def test_runtime_manager_client_refusal_keeps_owner_status_through_route(
    owner_stack: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    owner_status: Any,
    expected_http: int,
    reason_code: str,
) -> None:
    rm_client = owner_stack["rm_client"]
    local_list = rm_client.list_by_pool
    _route_runtime_owner(monkeypatch, owner_status)
    refusing = _http_runtime_client(owner_stack)
    if path == "read":
        monkeypatch.setattr(rm_client, "list_by_pool", refusing.list_by_pool)
    else:
        monkeypatch.setattr(rm_client, "deploy", refusing.deploy)
        if path == "reconcile_read":
            calls: List[int] = []

            def _list_then_refuse(pool_id: str) -> Any:
                calls.append(1)
                return local_list(pool_id) if len(calls) == 1 else refusing.list_by_pool(pool_id)

            monkeypatch.setattr(rm_client, "list_by_pool", _list_then_refuse)
    resp = _post_ensure(owner_stack, f"idem-rm-{path}-{owner_status}")

    assert resp.status_code == expected_http, resp.text
    body = resp.json()["detail"]["error"]
    assert body["code"] != "INTERNAL_ERROR"
    details = body["details"]
    assert details["reason_code"] == reason_code
    assert details["owner_status"] == (owner_status or 503)
    if owner_status:
        assert details["owner_message"] == "runtime owner detail"
    else:
        assert "runtime-manager unavailable" in details["owner_message"]

