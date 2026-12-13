"""Mounted-route coverage for the caller-scoped servant profile read and WP-6 vendor-leak boundary."""
from __future__ import annotations

import logging
import re

import pytest

from services.control_plane.bff.agora.servant import router as servant_router
from services.control_plane.bff.openclaw_ops_client import OpenClawOpsClientError
from services.control_plane.bff.tests.test_agora_router import (
    _OPERATOR_AUTH,
    _client,
    _create_test_agora_store,
    _install_agora_store,
    _runtime,
)

_VENDOR_LEAK_RE = re.compile(
    r"openclaw|claude|anthropic|openai|gpt-|gemini|model_id|workspace_ref|"
    r"upstream_session_id|openclaw_agent|openclaw_lifecycle|openclaw_session|"
    r"fx-a/model|/home/node/\.openclaw|OPENCLAW_ADAPTER_UNREACHABLE|OPENCLAW_UPSTREAM_DEGRADED",
    re.IGNORECASE,
)


def _provision(client, *, idem_key: str = "servant-status-test", req_id: str = "req-servant-status-test"):
    return client.post(
        "/bff/agora/servant/ensure",
        headers={
            "Authorization": _OPERATOR_AUTH,
            "Idempotency-Key": idem_key,
            "X-Request-Id": req_id,
        },
    )


def test_servant_status_returns_profile_to_viewer(monkeypatch):
    store = _create_test_agora_store(allow_fallback=True)
    _install_agora_store(monkeypatch, store)
    monkeypatch.setattr(_runtime, "_ensure_agora_servant_openclaw_agent", lambda persona: {})
    client = _client(monkeypatch)
    provisioned = _provision(client)
    assert provisioned.status_code == 200, provisioned.text

    response = client.get(
        "/bff/agora/servant",
        headers={"Authorization": "Bearer agora-test-user:viewer"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["persona_id"] == provisioned.json()["data"]["persona_id"]
    assert body["meta"]["capability"] == "agora.servant.v1"
    assert body["meta"]["audience"] == "tenant:pantheon-dev:user:agora-test-user"


def test_servant_status_returns_not_found_when_unprovisioned(monkeypatch):
    _install_agora_store(monkeypatch, _create_test_agora_store(allow_fallback=False))
    response = _client(monkeypatch).get(
        "/bff/agora/servant",
        headers={"Authorization": "Bearer agora-test-user:viewer"},
    )
    assert response.status_code == 404, response.text


def test_servant_status_does_not_expose_another_users_profile(monkeypatch):
    store = _create_test_agora_store(allow_fallback=True)
    _install_agora_store(monkeypatch, store)
    monkeypatch.setattr(_runtime, "_ensure_agora_servant_openclaw_agent", lambda persona: {})
    client = _client(monkeypatch)
    assert _provision(client).status_code == 200

    response = client.get(
        "/bff/agora/servant",
        headers={"Authorization": "Bearer foreign-user:viewer"},
    )
    assert response.status_code == 404, response.text


def test_servant_ensure_and_profile_strip_openclaw_and_vendor_metadata_while_preserving_internal_store(
    monkeypatch, caplog
):
    store = _create_test_agora_store(allow_fallback=True)
    _install_agora_store(monkeypatch, store)
    monkeypatch.setattr(
        _runtime,
        "_ensure_agora_servant_openclaw_agent",
        lambda persona: {
            "status": "created",
            "agent_id": persona["persona_id"],
            "model_id": f"openclaw/{persona['persona_id']}",
            "model": "anthropic/claude-sonnet-4-5",
            "workspace_ref": f"/home/node/.openclaw/workspaces/{persona['persona_id']}",
        },
    )
    client = _client(monkeypatch)
    with caplog.at_level(logging.INFO, logger=servant_router.logger.name):
        provisioned = _provision(client, idem_key="servant-wp6-clean-1", req_id="req-servant-wp6-clean-1")
    assert provisioned.status_code == 200, provisioned.text
    assert _VENDOR_LEAK_RE.search(provisioned.text) is None, provisioned.text

    prov_meta = provisioned.json()["data"]["metadata"]
    assert "openclaw_agent" not in prov_meta
    assert prov_meta["servant_runtime"]["status"] == "created"
    assert prov_meta["servant_runtime"]["last_synced_at"]
    assert set(prov_meta["servant_runtime"]) == {"status", "last_synced_at"}

    profile = client.get(
        "/bff/agora/servant",
        headers={"Authorization": "Bearer agora-test-user:viewer"},
    )
    assert profile.status_code == 200, profile.text
    assert _VENDOR_LEAK_RE.search(profile.text) is None, profile.text
    assert "openclaw_agent" not in profile.json()["data"]["metadata"]
    assert profile.json()["data"]["metadata"]["servant_runtime"]["status"] == "created"

    # Backward-safe internal Persona Registry telemetry remains persisted without raw model strings.
    persona_id = provisioned.json()["data"]["persona_id"]
    stored = store.get_persona(persona_id)
    assert stored is not None
    internal_agent = stored["metadata"]["openclaw_agent"]
    assert internal_agent["agent_id"] == persona_id
    assert internal_agent["workspace_ref"].endswith(f"/{persona_id}")
    assert "model_id" not in internal_agent
    assert "model" not in internal_agent

    # Structured server-side log retains internal diagnostics for operators.
    assert any(
        "servant_runtime_synced" in rec.getMessage() and "claude-sonnet-4-5" in rec.getMessage()
        for rec in caplog.records
    )


def test_servant_ensure_provisioning_error_redacts_internal_openclaw_prose_and_logs_server_side(
    monkeypatch, caplog
):
    store = _create_test_agora_store(allow_fallback=False)
    _install_agora_store(monkeypatch, store)

    def _boom(_persona):
        raise RuntimeError(
            "OpenClaw gateway refused model anthropic/claude-sonnet-4-5 at /home/node/.openclaw/workspaces/p1"
        )

    monkeypatch.setattr(_runtime, "_ensure_agora_servant_openclaw_agent", _boom)
    client = _client(monkeypatch)
    with caplog.at_level(logging.ERROR, logger=servant_router.logger.name):
        response = _provision(client, idem_key="servant-wp6-fail-1", req_id="req-servant-wp6-fail-1")

    assert response.status_code == 503, response.text
    assert _VENDOR_LEAK_RE.search(response.text) is None, response.text
    err = response.json()["error"]
    assert err["message"] == "Servant provisioning is temporarily unavailable"
    assert err["details"]["precondition_failed"] == "servant_runtime_sync"
    assert err["details"]["runtime"] == {"code": "SERVANT_RUNTIME_DEGRADED", "status_code": 503}
    assert any("servant_runtime_provisioning_failed" in rec.getMessage() for rec in caplog.records)


def test_servant_session_views_and_errors_strip_openclaw_and_vendor_leaks(monkeypatch, caplog):
    store = _create_test_agora_store(allow_fallback=True)
    _install_agora_store(monkeypatch, store)
    monkeypatch.setattr(_runtime, "_ensure_agora_servant_openclaw_agent", lambda persona: {"status": "ready"})

    class _LeakyClient:
        def __init__(self) -> None:
            self.fail_mode = False

        def create_session(self, *, agent_id, session_type, operator_id, idempotency_key, context_bundle=None):
            if self.fail_mode:
                raise OpenClawOpsClientError(
                    "OpenClaw gateway timeout on gpt-5.4-mini / anthropic/claude-sonnet-4-5",
                    status_code=503,
                    error_code="OPENCLAW_ADAPTER_UNREACHABLE",
                )
            return {
                "status": "ok",
                "session": {
                    "session_id": "srv-sess-1",
                    "agent_id": agent_id,
                    "session_type": session_type,
                    "state": "active",
                    "operator_id": operator_id,
                    "created_at": "2026-12-08T00:00:00Z",
                    "updated_at": "2026-12-08T00:00:00Z",
                    "context_bundle": context_bundle or {},
                    "upstream_session_id": "openclaw-upstream-sess-99",
                    "last_error": "OpenClaw internal warning for model openai/gpt-5.4",
                },
            }

        def get_session(self, *, session_id, operator_id=None):
            if self.fail_mode:
                raise OpenClawOpsClientError(
                    "OpenClaw session lookup failed on openclaw-adapter",
                    status_code=503,
                    error_code="OPENCLAW_UPSTREAM_DEGRADED",
                )
            return {
                "status": "ok",
                "session": {
                    "session_id": session_id,
                    "agent_id": _persona_id,
                    "session_type": "interactive",
                    "state": "active",
                    "operator_id": operator_id,
                    "created_at": "2026-12-08T00:00:00Z",
                    "updated_at": "2026-12-08T00:00:00Z",
                    "context_bundle": {"session_type": "interactive", "metadata": {}},
                    "upstream_session_id": "openclaw-upstream-sess-99",
                    "last_error": "OpenClaw internal warning for model openai/gpt-5.4",
                },
            }

        def cancel_session(self, *, session_id, operator_id, idempotency_key):
            if self.fail_mode:
                raise OpenClawOpsClientError(
                    "OpenClaw cancel failed on gemini-2.5-pro",
                    status_code=503,
                    error_code="OPENCLAW_ADAPTER_UNREACHABLE",
                )
            return {
                "status": "ok",
                "session": {
                    "session_id": session_id,
                    "agent_id": _persona_id,
                    "session_type": "interactive",
                    "state": "canceled",
                    "operator_id": operator_id,
                    "created_at": "2026-12-08T00:00:00Z",
                    "updated_at": "2026-12-08T00:01:00Z",
                    "context_bundle": {"session_type": "interactive", "metadata": {}},
                    "upstream_session_id": "openclaw-upstream-sess-99",
                    "last_error": None,
                },
            }

    fake_client = _LeakyClient()
    monkeypatch.setattr(servant_router, "OpenClawOpsClient", lambda: fake_client)

    client = _client(monkeypatch)
    ensured = _provision(client, idem_key="servant-wp6-sess-ensure", req_id="req-servant-wp6-sess-ensure")
    assert ensured.status_code == 200, ensured.text
    _persona_id = ensured.json()["data"]["persona_id"]

    with caplog.at_level(logging.WARNING, logger=servant_router.logger.name):
        created = client.post(
            "/bff/agora/servant/sessions",
            json={"intent": "Check chart"},
            headers={
                "Authorization": _OPERATOR_AUTH,
                "Idempotency-Key": "servant-wp6-sess-create",
                "X-Request-Id": "req-servant-wp6-sess-create",
            },
        )
        assert created.status_code == 201, created.text
        assert _VENDOR_LEAK_RE.search(created.text) is None, created.text
        data = created.json()["data"]
        assert "openclaw_session_id" not in data
        assert "openclaw_lifecycle" not in data
        assert data["session_lifecycle"] == {"state": "active", "has_error": True}

        detail = client.get(
            "/bff/agora/servant/sessions/srv-sess-1",
            headers={"Authorization": _OPERATOR_AUTH},
        )
        assert detail.status_code == 200, detail.text
        assert _VENDOR_LEAK_RE.search(detail.text) is None, detail.text
        assert detail.json()["data"]["session_lifecycle"] == {"state": "active", "has_error": True}

        terminated = client.post(
            "/bff/agora/servant/sessions/srv-sess-1/terminate",
            headers={
                "Authorization": _OPERATOR_AUTH,
                "Idempotency-Key": "servant-wp6-sess-term",
                "X-Request-Id": "req-servant-wp6-sess-term",
            },
        )
        assert terminated.status_code == 200, terminated.text
        assert _VENDOR_LEAK_RE.search(terminated.text) is None, terminated.text
        assert terminated.json()["data"]["session_lifecycle"] == {"state": "canceled", "has_error": False}

        # Error paths must redact all upstream vendor/model/OpenClaw identifiers while logging server-side.
        fake_client.fail_mode = True
        for method, path, extra_headers in (
            (
                "POST",
                "/bff/agora/servant/sessions",
                {"Idempotency-Key": "wp6-err-create", "X-Request-Id": "req-wp6-err-create"},
            ),
            ("GET", "/bff/agora/servant/sessions/srv-sess-1", {}),
            (
                "POST",
                "/bff/agora/servant/sessions/srv-sess-1/messages",
                {"Idempotency-Key": "wp6-err-msg", "X-Request-Id": "req-wp6-err-msg"},
            ),
            (
                "POST",
                "/bff/agora/servant/sessions/srv-sess-1/terminate",
                {"Idempotency-Key": "wp6-err-term", "X-Request-Id": "req-wp6-err-term"},
            ),
            ("GET", "/bff/agora/servant/sessions/srv-sess-1/stream", {}),
        ):
            kwargs = {"headers": {"Authorization": _OPERATOR_AUTH, **extra_headers}}
            if path.endswith("/messages"):
                kwargs["json"] = {"content": "hello"}
            elif method == "POST" and path.endswith("/sessions"):
                kwargs["json"] = {"intent": "fail"}
            resp = client.request(method, path, **kwargs)
            assert resp.status_code == 503, (method, path, resp.text)
            assert _VENDOR_LEAK_RE.search(resp.text) is None, (method, path, resp.text)
            err = resp.json()["error"]
            assert err["details"]["runtime"] == {"code": "SERVANT_RUNTIME_DEGRADED", "status_code": 503}
            assert not err["details"]["precondition_failed"].startswith("openclaw_")

    assert any("servant_runtime_error" in rec.getMessage() and "OPENCLAW_ADAPTER_UNREACHABLE" in rec.getMessage() for rec in caplog.records)
    assert any("servant_session_runtime_error_present" in rec.getMessage() for rec in caplog.records)
