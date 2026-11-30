"""Real local HTTP owner: bounded write waits and safe ambiguous-outcome replay."""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff.auth.policy import (
    bff_error, extract_identity, require_operator_role, require_read_role,
)
from services.control_plane.bff.core.owner_reads import management_read_deadline
from services.control_plane.bff.core.app_factory import build_bff_app
from services.control_plane.bff.meetings.client import (
    MEETING_OWNER_WRITE_TIMEOUT_SECONDS, MeetingsOwnerClient, MeetingsOwnerUnavailableError,
)
from services.control_plane.bff.meetings.router import create_meetings_router
from services.runtime_auth_inbound import encode_jwt_hs256

WRITE_TIMEOUT_ENV = "PANTHEON_BFF_MEETING_OWNER_WRITE_TIMEOUT_SECONDS"


@pytest.fixture
def owner():
    state = {"delay": 0.0, "failure": None, "records": {}, "calls": [], "lock": threading.Lock()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = self.headers.get("Idempotency-Key")
            identity = (self.path, key)
            with state["lock"]:
                state["calls"].append((self.path, dict(self.headers), payload))
                previous = state["records"].get(identity)
                replayed = previous is not None
                conflict = replayed and previous[0] != payload
                if not replayed:
                    result = {"meeting_id": "mtg-original", "tenant_id": "tenant-a", "status": "closed"}
                    if self.path.endswith("/review"):
                        result["operator_review"] = {
                            "status": "reviewed", "note": payload["note"],
                            "reviewed_by": payload["reviewed_by"], "reviewed_at": "2026-11-30T17:00:00Z",
                        }
                    state["records"][identity] = (payload, result)
                result = dict(state["records"][identity][1])
                delay, failure = state["delay"], state["failure"]
            # Commit precedes the slow/lost response, just like the incident.
            time.sleep(delay)
            if failure == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            result["replayed"] = replayed
            conflict_reason = "meeting_already_reviewed" if self.path.endswith("/review") else "idempotency_conflict"
            data = json.dumps({"reason": conflict_reason} if conflict else result).encode()
            self.send_response(409 if conflict else (200 if self.path.endswith("/review") else 202))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) + (10 if failure == "truncated" else 0)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The BFF deliberately timed out; the owner still committed.

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    thread.start()
    state["url"] = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
        assert not thread.is_alive()


@pytest.fixture
def stack(owner, monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", "meeting-owner-write-test-only")
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", "")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv(WRITE_TIMEOUT_ENV, "0.5")
    app = build_bff_app()

    @app.middleware("http")
    async def active_read_deadline(request, call_next):
        token = management_read_deadline.set(time.monotonic() + 0.01)
        try:
            return await call_next(request)
        finally:
            management_read_deadline.reset(token)

    app.include_router(create_meetings_router(
        extract_identity=extract_identity, require_read_role=require_read_role,
        require_operator_role=require_operator_role, bff_error=bff_error,
        client_factory=lambda tenant, actor: MeetingsOwnerClient(
            tenant, actor, base_url=owner["url"], token="local-owner-test-token", timeout_seconds=0.01,
        ),
    ))
    token = encode_jwt_hs256({
        "sub": "operator-test", "roles": ["operator"], "tenant_id": "tenant-a", "exp": 4102444800,
    }, secret="meeting-owner-write-test-only")
    with TestClient(app) as client:
        client.headers.update({"Authorization": f"Bearer {token}", "Idempotency-Key": "caller-key-01"})
        yield client


@pytest.fixture(params=["convene", "review"])
def write_case(request):
    if request.param == "review":
        return "/bff/management/meetings/mtg-original/review", {"note": "Operator reviewed this meeting."}, 200
    return "/bff/management/meetings", {"meeting_type": "MT-1", "topic": "Operator meeting"}, 202


def test_write_outlives_active_read_deadline(stack, owner, write_case):
    path, body, status = write_case
    owner["delay"] = 0.08
    result = stack.post(path, json=body)
    assert result.status_code == status, result.text
    assert result.json()["meeting_id"] == "mtg-original"
    _, headers, payload = owner["calls"][0]
    assert headers["Idempotency-Key"] == "caller-key-01"
    assert headers["X-Pantheon-Tenant-Id"] == "tenant-a"
    assert headers["X-Pantheon-Service-Actor"] == "bff:operator-test"
    assert headers["Authorization"] == "Bearer local-owner-test-token"
    if path.endswith("/review"):
        assert payload["idempotency_key"] == "caller-key-01"


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "truncated"])
def test_unknown_write_replays_original_and_rejects_changed_body(stack, owner, write_case, monkeypatch, failure):
    path, body, status = write_case
    monkeypatch.setenv(WRITE_TIMEOUT_ENV, "0.04")
    if failure == "timeout":
        owner["delay"] = 0.12
    else:
        owner["failure"] = failure
    result = stack.post(path, json=body)
    assert result.status_code == 504, result.text
    detail = result.json()
    assert detail["reason"] == "owner_write_outcome_unknown"
    assert detail["idempotency_key"] == "caller-key-01"
    assert detail["error"]["code"] == "UPSTREAM_TIMEOUT"
    assert detail["error"]["details"]["idempotency_key"] == "caller-key-01"
    assert "same Idempotency-Key and body" in detail["error"]["message"]
    assert "original meeting or review" in detail["error"]["message"]
    owner.update(delay=0, failure=None)
    replay = stack.post(path, json=body)
    assert replay.status_code == status, replay.text
    assert replay.json()["meeting_id"] == "mtg-original"
    if path.endswith("/review"):
        original_review = owner["records"][(owner["calls"][0][0], "caller-key-01")][1]["operator_review"]
        assert original_review.items() <= replay.json()["operator_review"].items()
        assert replay.json()["replayed"] is True
    assert len(owner["records"]) == 1
    changed = dict(body)
    changed["note" if path.endswith("/review") else "topic"] = "Different body"
    conflict = stack.post(path, json=changed)
    assert conflict.status_code == 409, conflict.text
    assert ("meeting_already_reviewed" if path.endswith("/review") else "idempotency_conflict") in conflict.text
    assert {call[1]["Idempotency-Key"] for call in owner["calls"]} == {"caller-key-01"}


def test_connection_refused_is_unavailable(stack, owner, write_case):
    path, body, _ = write_case
    # Reserve an unlistened port until the request ends; avoid port-reuse races.
    with socket.socket() as refused:
        refused.bind(("127.0.0.1", 0))
        owner["url"] = f"http://127.0.0.1:{refused.getsockname()[1]}"
        result = stack.post(path, json=body)
    assert result.status_code == 503
    assert "consultation_owner_unavailable" in result.text
    assert owner["records"] == {}


def test_unconfigured_owner_is_unavailable(stack, owner, write_case, monkeypatch):
    path, body, _ = write_case
    monkeypatch.delenv("PANTHEON_CONSULTATION_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_CONSULTATION_SERVICE_URL", raising=False)
    owner["url"] = ""
    result = stack.post(path, json=body)
    assert result.status_code == 503
    assert "consultation_owner_unconfigured" in result.text
    assert owner["records"] == {}


def test_legacy_review_without_key_still_uses_write_budget(stack, owner):
    del stack.headers["Idempotency-Key"]
    owner["delay"] = 0.08
    response = stack.post("/bff/management/meetings/mtg-original/review", json={"note": "Reviewed"})
    assert response.status_code == 200, response.text
    assert "Idempotency-Key" not in owner["calls"][0][1]


def test_read_deadline_remains_enforced(owner):
    token = management_read_deadline.set(time.monotonic() - 1)
    try:
        client = MeetingsOwnerClient("tenant-a", "operator-test", base_url=owner["url"])
        with pytest.raises(MeetingsOwnerUnavailableError, match="read_timeout"):
            client.list_meetings()
    finally:
        management_read_deadline.reset(token)


@pytest.mark.parametrize("setting", [None, "", "invalid", "0", "-1", "nan", "inf", "0.25"])
def test_write_timeout_configuration_is_finite_and_independent(owner, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv(WRITE_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(WRITE_TIMEOUT_ENV, setting)
    token = management_read_deadline.set(time.monotonic() - 1)
    try:
        client = MeetingsOwnerClient("tenant-a", "operator-test", base_url=owner["url"], timeout_seconds=0.01)
        assert client.write_timeout_seconds == (0.25 if setting == "0.25" else MEETING_OWNER_WRITE_TIMEOUT_SECONDS)
        assert MEETING_OWNER_WRITE_TIMEOUT_SECONDS >= 30
    finally:
        management_read_deadline.reset(token)
