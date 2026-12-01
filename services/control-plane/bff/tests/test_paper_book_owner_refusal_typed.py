"""Diagnostic-only Capital status refusals through the authenticated ensure entry.

Local isolated owners only; no hosted replay or generation-2 repair claims.
"""
from __future__ import annotations

import io
import json
from typing import Any
import urllib.error
import urllib.request

import pytest

from services.control_plane.bff.personas import service as personas_service
from services.control_plane.bff.tests.test_trader_paper_book_provisioning import (
    _mint_bearer,
    owner_stack,  # noqa: F401 - isolated authenticated Capital + BFF fixture
)

SENSITIVE = "SECRET_SENTINEL token=private https://owner.invalid/internal?credential=private"


def _post_ensure(stack: dict[str, Any], **body: Any) -> Any:
    return stack["client"].post(
        "/bff/agora/servant/paper-book/ensure",
        headers={"Authorization": _mint_bearer(), "X-Tenant-Id": "tenant-alpha"},
        json=body,
    )


def _at_status_patch(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[Any]:
    delegate = personas_service.urllib_request.urlopen
    calls: list[Any] = []

    def urlopen(request: Any, timeout: Any = None) -> Any:
        payload = json.loads(request.data) if request.data else {}
        if request.get_method() == "PATCH" and request.full_url.endswith("/status") and "risk_policy" in payload.get("metadata", {}):
            calls.append((request, payload))
            return handler(request, payload, delegate, timeout)
        return delegate(request, timeout=timeout)

    monkeypatch.setattr(personas_service.urllib_request, "urlopen", urlopen)
    return calls


def _details(response: Any, status: int = 409) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error = response.json()["detail"]["error"]
    assert error["code"] == ("UPSTREAM_ERROR" if status == 503 else "PRECONDITION_FAILED")
    details = error["details"]
    assert details["precondition_failed"] == "paper_book_provisioning"
    assert details["owner"] == "capital"
    assert "http://" not in response.text and "https://" not in response.text
    assert "SECRET_SENTINEL" not in response.text
    return details


def test_real_capital_guard_refusal_is_public_safe_through_bff(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fault a local candidate; real Capital auth + guard generate the 403.

    This does not reproduce the unknown hosted incident. The caller's real
    owner token and the existing PATCH path still go through Capital unchanged.
    """
    def missing_policy(request: Any, payload: Any, delegate: Any, timeout: Any) -> Any:
        payload["metadata"].update(
            risk_policy=None, requested_risk_profile=None,
            require_approved_profile_mapping=False,
        )
        forwarded = urllib.request.Request(
            request.full_url, data=json.dumps(payload).encode(),
            headers=dict(request.header_items()), method="PATCH",
        )
        return delegate(forwarded, timeout=timeout)

    calls = _at_status_patch(monkeypatch, missing_policy)
    response = _post_ensure(owner_stack)
    details = _details(response)
    assert details["reason_code"] == "paper_book_owner_refused"
    assert details["owner_status"] == 403
    assert details["owner_rule"] == "risk_policy_missing"
    assert "rule=risk_policy_missing" in details["owner_message"]
    assert len(calls) == 1
    assert owner_stack["capital_calls"][-1][3] == 403


@pytest.mark.parametrize("raw", [
    json.dumps({"detail": SENSITIVE}).encode(),
    json.dumps({"detail": {"message": SENSITIVE, "reason_code": "risk_policy_missing"}}).encode(),
    json.dumps({"message": SENSITIVE}).encode(),
    json.dumps({"detail": "Risk policy rejected: " + SENSITIVE + " (risk_policy_missing)"}).encode(),
    json.dumps({"detail": "Risk policy rejected: " + SENSITIVE + " (risk_policy_invented)"}).encode(),
    b"<html>SECRET_SENTINEL</html>", b"\xff", b"",
    b"[" * 2000,
    json.dumps({"detail": SENSITIVE * 200}).encode(),
])
def test_sensitive_unknown_malformed_and_oversized_bodies_do_not_leak(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch, raw: bytes,
) -> None:
    def refuse(request: Any, _payload: Any, _delegate: Any, _timeout: Any) -> Any:
        raise urllib.error.HTTPError(
            "https://SECRET_SENTINEL.invalid/?credential=private", 403,
            SENSITIVE, {}, io.BytesIO(raw),
        )

    calls = _at_status_patch(monkeypatch, refuse)
    response = _post_ensure(owner_stack)
    details = _details(response)
    assert len(calls) == 1
    assert details["owner_status"] == 403
    assert details["owner_rule"] == ("risk_policy_missing" if b" (risk_policy_missing)" in raw else "unknown")
    assert "credential" not in response.text and "token=" not in response.text


@pytest.mark.parametrize(("status", "http", "code"), [
    (401, 409, "paper_book_owner_refused"),
    (409, 409, "paper_book_owner_conflict"),
    (422, 409, "paper_book_owner_rejected"),
    (500, 503, "paper_book_owner_unavailable"),
    (503, 503, "paper_book_owner_unavailable"),
])
def test_other_capital_status_errors_are_sanitized(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    status: int, http: int, code: str,
) -> None:
    def refuse(request: Any, _payload: Any, _delegate: Any, _timeout: Any) -> Any:
        raise urllib.error.HTTPError(request.full_url, status, SENSITIVE, {}, io.BytesIO(SENSITIVE.encode()))

    _at_status_patch(monkeypatch, refuse)
    details = _details(_post_ensure(owner_stack), http)
    assert (details["owner_status"], details["reason_code"], details["owner_rule"]) == (status, code, "unknown")


@pytest.mark.parametrize("owner", ["governance", "registry"])
def test_other_owner_http_errors_are_not_labelled_capital(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    transport = owner_stack["authority_transport"]

    original_get = transport.get

    def refuse(request_owner: str, path: str) -> Any:
        if request_owner == owner:
            raise urllib.error.HTTPError(f"http://{owner}/internal", 403, SENSITIVE, {}, io.BytesIO(SENSITIVE.encode()))
        return original_get(request_owner, path)

    monkeypatch.setattr(transport, "get", refuse)
    # General owner typing now covers Registry too; it must not inherit the
    # Capital-specific diagnostic identity.
    if owner == "registry":
        response = _post_ensure(owner_stack)
        assert response.status_code == 409
        details = response.json()["detail"]["error"]["details"]
        assert details["reason_code"] == "paper_book_owner_refused"
        assert details["owner_status"] == 403
        assert details.get("owner") != "capital"
    else:
        response = _post_ensure(owner_stack)
        assert response.status_code == 409, response.text[:500]
        details = response.json()["detail"]["error"]["details"]
        assert details["owner_status"] == 403
        assert details["owner"] == "governance"


def test_unrelated_status_patch_exception_is_not_a_refusal_or_success(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any) -> Any:
        raise RuntimeError("implementation fault")

    _at_status_patch(monkeypatch, broken)
    with pytest.raises(RuntimeError, match="implementation fault"):
        _post_ensure(owner_stack)


def test_paper_stage_guard_rejects_before_owner_status_patch(
    owner_stack: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _at_status_patch(monkeypatch, lambda *_args: pytest.fail("owner PATCH must not run"))
    response = _post_ensure(owner_stack, target_stage="live")
    assert response.status_code == 409
    assert "owner_status" not in response.text
    assert not calls
