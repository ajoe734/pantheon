"""BFF Postmortems owner reads carry the Postmortems service credential and tenant.

EVOLUTION-RESEARCH-OWNER-TOTALS-20261222-DEV-2. A loopback HTTP owner records the
headers that really arrive and applies the read contract of PR #9144
(services/postmortems/main.py ``read_tenant``): bearer required, X-Tenant-Id
required, and the tenant must be one the bearer claims.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import threading
from typing import Any, Dict, List, Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware
from services.control_plane.bff.ports.lifecycle_telemetry_governance import DomainIncidentPort
from services.control_plane.bff.postmortems.router import create_postmortem_router

TOKEN = "postmortems-reader-credential"
ROW = {"postmortem_id": "pm-1", "incident_id": "inc-1", "title": "t", "status": "published",
       "created_at": "2026-12-01T00:00:00Z", "tenant_id": "tenant-a"}
OTHER_CREDENTIALS = ("EVOLUTION_AUTH_TOKEN", "PANTHEON_CAPITAL_AUTH_TOKEN", "PANTHEON_MEMORY_AUTH_TOKEN",
                     "PANTHEON_RUNTIME_MANAGER_TOKEN", "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN")


class Owner:
    """Loopback Postmortems owner. ``anonymous_ok`` is its legacy_anonymous mode."""

    def __init__(self) -> None:
        self.token = TOKEN
        self.anonymous_ok = False
        self.forced_status: Optional[int] = None  # answer every read with this status
        self.requests: List[Dict[str, Optional[str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                auth, tenant = self.headers.get("Authorization"), self.headers.get("X-Tenant-Id")
                outer.requests.append({"path": self.path, "authorization": auth, "tenant": tenant})
                if auth is None:
                    status = 200 if outer.anonymous_ok else 401
                elif auth != f"Bearer {outer.token}":
                    status = 401
                elif not tenant:
                    status = 400
                else:
                    status = 200 if tenant == ROW["tenant_id"] else 403
                if outer.forced_status is not None:
                    status = outer.forced_status
                body: Any = {"detail": f"refused {auth}"}  # an upstream body that echoes the credential
                if status == 200:
                    body = ROW if self.path.startswith("/api/postmortems/") else {
                        "items": [ROW], "total": 1, "page_size": 50, "next_page_token": None}
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch):
    for name in ("POSTMORTEMS_AUTH_TOKEN", "POSTMORTEMS_AUTH_TOKEN_FILE", "PANTHEON_BFF_TENANT_ID",
                 "PANTHEON_BFF_DEFAULT_TENANT_ID", "PANTHEON_TENANT_ID"):
        monkeypatch.delenv(name, raising=False)
    for name in OTHER_CREDENTIALS:
        monkeypatch.setenv(name, "credential-of-another-service")
    srv = Owner()
    yield srv
    srv.httpd.shutdown()
    srv.httpd.server_close()


def _configure(monkeypatch: pytest.MonkeyPatch, *, token: str = TOKEN, tenant: str = "tenant-a") -> None:
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", token)
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", tenant)


def _client(port: DomainIncidentPort) -> TestClient:
    app = FastAPI()
    app.include_router(create_postmortem_router(read_surface=port))
    app.add_middleware(OwnerReadContextMiddleware)
    return TestClient(app)


def test_list_and_detail_send_service_credential_and_configured_tenant(owner, monkeypatch) -> None:
    _configure(monkeypatch)
    port = DomainIncidentPort(postmortems_api_url=owner.url)

    assert port.list_postmortems_page(page_size=50)["total"] == 1
    assert port.get_postmortem("pm-1")["postmortem_id"] == "pm-1"
    assert port.get_postmortem_by_incident("inc-1")["postmortem_id"] == "pm-1"

    assert [r["path"].split("?")[0] for r in owner.requests] == [
        "/api/postmortems", "/api/postmortems/pm-1", "/api/postmortems"]
    assert {(r["authorization"], r["tenant"]) for r in owner.requests} == {(f"Bearer {TOKEN}", "tenant-a")}
    assert port.dataset_source("postmortems") == "service_client"


def test_callers_own_credential_and_tenant_header_are_never_forwarded(owner, monkeypatch) -> None:
    _configure(monkeypatch)
    client = _client(DomainIncidentPort(postmortems_api_url=owner.url))
    caller = {"Authorization": "Bearer someone:viewer", "X-Tenant-Id": "tenant-b"}

    assert client.get("/api/v1/postmortems", headers=caller).status_code == 200
    assert client.get("/api/v1/postmortems/pm-1", headers=caller).status_code == 200
    assert {(r["authorization"], r["tenant"]) for r in owner.requests} == {(f"Bearer {TOKEN}", "tenant-a")}


@pytest.mark.parametrize("variable", ["PANTHEON_BFF_DEFAULT_TENANT_ID", "PANTHEON_TENANT_ID"])
def test_tenant_falls_back_through_the_existing_bff_settings(owner, monkeypatch, variable) -> None:
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv(variable, "tenant-a")
    port = DomainIncidentPort(postmortems_api_url=owner.url)
    assert port.get_postmortem("pm-1") is not None
    assert owner.requests[-1]["tenant"] == "tenant-a"


@pytest.mark.parametrize("token", [None, "", "   "])
def test_without_credential_the_read_stays_anonymous(owner, monkeypatch, token) -> None:
    owner.anonymous_ok = True
    monkeypatch.setenv("PANTHEON_BFF_TENANT_ID", "tenant-a")
    if token is not None:
        monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", token)
    port = DomainIncidentPort(postmortems_api_url=owner.url)

    assert port.list_postmortems_page()["total"] == 1
    assert port.get_postmortem("pm-1")["postmortem_id"] == "pm-1"
    assert [(r["authorization"], r["tenant"]) for r in owner.requests] == [(None, None)] * 2


@pytest.mark.parametrize("token,tenant,status", [
    (None, "tenant-a", 401),
    ("rejected-credential", "tenant-a", 401),
    (TOKEN, "tenant-b", 403),  # tenant the credential does not claim
])
def test_owner_refusal_marks_the_source_unavailable(owner, monkeypatch, caplog, token, tenant, status) -> None:
    caplog.set_level(logging.DEBUG)
    if token is not None:
        _configure(monkeypatch, token=token, tenant=tenant)
    port = DomainIncidentPort(postmortems_api_url=owner.url)

    with pytest.raises(Exception) as refused:
        port._postmortems_http_json("/api/postmortems")
    assert refused.value.code == status
    if token is not None:
        assert token not in str(refused.value)
        assert (owner.requests[-1]["authorization"], owner.requests[-1]["tenant"]) == (f"Bearer {token}", tenant)

    port._last_postmortems_error = False
    assert port.get_postmortem("pm-1") is None
    assert port.dataset_source("postmortems") == "unavailable"

    port._last_postmortems_error = False
    response = _client(port).get("/api/v1/postmortems")
    assert response.json()["meta"]["surfaces"]["postmortems"]["status"] == "unavailable"
    if token is not None:
        assert token not in response.text and token not in caplog.text


@pytest.mark.parametrize("bad", ["secret-part\r\nX-Evil: 1", "secret-part two", "secret-part\u00e9"])
def test_malformed_credential_fails_closed_without_being_echoed(owner, monkeypatch, bad) -> None:
    _configure(monkeypatch, token=bad)
    port = DomainIncidentPort(postmortems_api_url=owner.url)
    with pytest.raises(RuntimeError) as err:
        port._postmortems_http_json("/api/postmortems")
    assert "secret-part" not in str(err.value)
    assert port.dataset_source("postmortems") == "unavailable"
    assert owner.requests == []


def test_credential_file_is_read_per_request_and_fails_closed_when_missing(owner, monkeypatch, tmp_path) -> None:
    _configure(monkeypatch, token="stale-environment-credential")
    path = tmp_path / "token"
    path.write_text("first")
    path.chmod(0o600)
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN_FILE", str(path))
    port = DomainIncidentPort(postmortems_api_url=owner.url)
    for value in ("first", "rotated"):
        path.write_text(value)
        owner.token = value
        assert port.get_postmortem("pm-1") is not None
        assert owner.requests[-1]["authorization"] == f"Bearer {value}"

    path.unlink()
    sent = len(owner.requests)
    assert port.get_postmortem("pm-1") is None
    assert port.dataset_source("postmortems") == "unavailable"
    assert len(owner.requests) == sent


UNAVAILABLE = {
    "code": "DEPENDENCY_UNAVAILABLE",
    "message": "Postmortems source unavailable",
    "reason": "The postmortems source could not be read, so whether this report exists is unknown",
}
NOT_FOUND = {
    "code": "RESOURCE_NOT_FOUND",
    "message": "Postmortem report not found",
    "reason": "Postmortem pm-1 does not exist",
}


def _assert_detail(client: TestClient, status: int, detail: Dict[str, str]) -> str:
    response = client.get("/api/v1/postmortems/pm-1")
    assert (response.status_code, response.json()) == (status, {"detail": detail})
    return response.text


@pytest.mark.parametrize("token,tenant,forced", [
    (None, "tenant-a", None),  # 401, no credential
    ("rejected-credential", "tenant-a", None),  # 401, wrong credential
    (TOKEN, "tenant-b", None),  # 403, tenant the credential does not claim
    (TOKEN, "tenant-a", 500),
    (TOKEN, "tenant-a", 503),
])
def test_detail_answers_503_when_the_owner_refuses_or_fails(owner, monkeypatch, caplog, token, tenant, forced) -> None:
    caplog.set_level(logging.DEBUG)
    if token is not None:
        _configure(monkeypatch, token=token, tenant=tenant)
    owner.forced_status = forced

    text = _assert_detail(_client(DomainIncidentPort(postmortems_api_url=owner.url)), 503, UNAVAILABLE)

    assert len(owner.requests) == 1
    if token is not None:
        assert owner.requests[0]["authorization"] == f"Bearer {token}"
        assert token not in text and token not in caplog.text


def test_detail_answers_503_when_the_owner_cannot_be_reached(owner, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _configure(monkeypatch)
    closed = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    url = f"http://127.0.0.1:{closed.server_port}"
    closed.server_close()

    text = _assert_detail(_client(DomainIncidentPort(postmortems_api_url=url)), 503, UNAVAILABLE)
    assert TOKEN not in text and TOKEN not in caplog.text


def test_detail_keeps_404_when_the_owner_says_not_found(owner, monkeypatch) -> None:
    _configure(monkeypatch)
    owner.forced_status = 404
    _assert_detail(_client(DomainIncidentPort(postmortems_api_url=owner.url)), 404, NOT_FOUND)


def test_detail_does_not_reuse_an_earlier_failure(owner, monkeypatch) -> None:
    _configure(monkeypatch)
    client = _client(DomainIncidentPort(postmortems_api_url=owner.url))

    owner.forced_status = 503
    _assert_detail(client, 503, UNAVAILABLE)
    owner.forced_status = None
    recovered = client.get("/api/v1/postmortems/pm-1")
    assert recovered.status_code == 200
    assert recovered.json()["data"]["postmortem_id"] == "pm-1"

    owner.forced_status = 503
    _assert_detail(client, 503, UNAVAILABLE)
    owner.forced_status = 404
    _assert_detail(client, 404, NOT_FOUND)
