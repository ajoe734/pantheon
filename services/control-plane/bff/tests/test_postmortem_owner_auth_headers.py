"""BFF Postmortems owner reads carry the Postmortems service credential and tenant.

EVOLUTION-RESEARCH-OWNER-TOTALS-20261222-DEV-2. A loopback HTTP owner records the
headers that really arrive and applies the read contract of PR #9144
(services/postmortems/main.py ``read_tenant``): bearer required, X-Tenant-Id
required, and the tenant must be one the bearer claims.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import contextlib
import io
import json
import logging
import sys
import threading
from types import SimpleNamespace
import urllib.error
from typing import Any, Dict, List, Optional

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from services.control_plane.bff.agora.service import AgoraService
from services.control_plane.bff.bootstrap.dependencies import AppDependencies
from services.control_plane.bff.core.app_factory import compose_bff_app
from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware
from services.control_plane.bff.evolution.router import create_evolution_router
from services.control_plane.bff.governance.service import GovernanceService
from services.control_plane.bff.incidents.service import IncidentService
from services.control_plane.bff.management_read_models.router import (
    create_management_read_models_router,
    get_postmortem_detail_read_model,
)
from services.control_plane.bff.ports.lifecycle_telemetry_governance import (
    DomainIncidentPort,
    PostmortemsUnavailableError,
)
from services.control_plane.bff.postmortems.router import create_postmortem_router
from services.control_plane.bff.tests.bff_compose_stand_ins import resolve_with_stand_ins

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

    for read in (lambda: port.get_postmortem("pm-1"), port.list_postmortems_page):
        with pytest.raises(PostmortemsUnavailableError) as failed:
            read()
        # The upstream error echoes the credential, so it is not chained.
        assert failed.value.__cause__ is None and failed.value.__suppress_context__
        assert token is None or token not in str(failed.value)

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
    with pytest.raises(PostmortemsUnavailableError) as failed:
        port.get_postmortem("pm-1")
    assert "secret-part" not in str(failed.value)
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
    with pytest.raises(PostmortemsUnavailableError):
        port.get_postmortem("pm-1")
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


# EVOLUTION-RESEARCH-OWNER-TOTALS-20261222-DEV-5: each read reports its own outcome.

def _scripted_port(answers: Dict[str, int], **kwargs: Any) -> DomainIncidentPort:
    """Port whose owner answers by record id (``list`` for the list read)."""

    def opener(req: Any, timeout: float) -> io.BytesIO:
        path = req.full_url.split("/api/postmortems", 1)[1]
        key = "list" if path.startswith("?") else path.lstrip("/")
        status = answers[key]
        if status != 200:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, None)
        row = dict(ROW, postmortem_id=key)
        return io.BytesIO(json.dumps({"items": [ROW], "total": 1} if key == "list" else row).encode())

    return DomainIncidentPort(postmortems_api_url="http://owner", opener=opener, **kwargs)


def _read_b_before_returning(port: DomainIncidentPort, method: str) -> None:
    """Complete read B after read A has its owner answer and before A is served."""
    read_a, read_b = getattr(port, method), port.get_postmortem

    def interleaved(*args: Any, **kwargs: Any) -> Any:
        try:
            return read_a(*args, **kwargs)
        finally:
            setattr(port, method, read_a)
            with contextlib.suppress(PostmortemsUnavailableError):
                read_b("b")

    setattr(port, method, interleaved)


@pytest.mark.parametrize("a,b", [(404, 503), (503, 200), (503, 404)])
def test_concurrent_detail_read_does_not_change_this_reads_outcome(a: int, b: int) -> None:
    port = _scripted_port({"a": a, "b": b})
    _read_b_before_returning(port, "get_postmortem")
    assert _client(port).get("/api/v1/postmortems/a").status_code == a


@pytest.mark.parametrize("a,b,status", [(503, 200, "unavailable"), (503, 404, "unavailable"), (200, 503, "ok")])
def test_concurrent_read_does_not_change_this_list_outcome(a: int, b: int, status: str) -> None:
    port = _scripted_port({"list": a, "b": b})
    _read_b_before_returning(port, "list_postmortems_page")

    body = _client(port).get("/api/v1/postmortems").json()

    assert body["meta"]["surfaces"]["postmortems"]["status"] == status
    assert [row["postmortem_id"] for row in body["data"]] == (["pm-1"] if a == 200 else [])


def test_blank_report_id_is_not_affected_by_an_earlier_failure() -> None:
    client = _client(_scripted_port({"a": 503}))
    assert client.get("/api/v1/postmortems/a").status_code == 503
    assert client.get("/api/v1/postmortems/%20").status_code == 404


def test_agora_list_marks_a_failed_read_unavailable() -> None:
    result = AgoraService(get_read_store=lambda: _scripted_port({"list": 503})).list_postmortems()
    assert result["data"] == []
    assert result["meta"]["surfaces"]["postmortems"]["status"] == "unavailable"


def _management_client(port: DomainIncidentPort) -> TestClient:
    app = FastAPI()
    app.include_router(create_management_read_models_router(
        read_surface=port, extract_identity=lambda auth: {}, require_read_role=lambda identity: None))
    return TestClient(app)


def test_management_list_and_detail_mark_a_failed_read_unavailable() -> None:
    client = _management_client(_scripted_port({"list": 503}))
    listed = client.get("/bff/management/postmortems")
    assert listed.status_code == 200
    assert listed.json()["meta"]["surfaces"]["postmortems"]["status"] == "unavailable"
    detail = client.get("/bff/management/postmortems/a")
    assert detail.status_code == 200, detail.text  # this read model reports outages in meta
    assert detail.json()["data"] is None
    assert detail.json()["meta"]["status"] == "unavailable"


def test_management_detail_direct_read_failure_is_not_reported_as_missing() -> None:
    result = get_postmortem_detail_read_model(postmortem_id="a", store=_scripted_port({"list": 200, "a": 503}))
    assert result == {"source": "unavailable", "item": None}


def test_composed_app_management_reader_marks_a_failed_read_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    # The reader prefers a loaded composition root's store; this app is built without one.
    for name in ("services.control_plane.bff.main", "main"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    closed = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_API_URL", f"http://127.0.0.1:{closed.server_port}")
    closed.server_close()
    app = compose_bff_app(app_deps=AppDependencies.create_default(), dependency_resolver=resolve_with_stand_ins)
    response = TestClient(app).get(
        "/bff/management/postmortems", headers={"Authorization": "Bearer op:viewer"})

    assert response.status_code == 200, response.text
    assert response.json()["meta"]["surfaces"]["postmortems"]["status"] == "unavailable"


@pytest.mark.parametrize("status", [503, 200])
def test_incident_review_surface_follows_this_postmortem_read(status: int) -> None:
    port = _scripted_port({"list": status}, incidents={"inc-1": {"incident_id": "inc-1", "id": "inc-1"}})

    result = IncidentService(read_surface=port).get_post_incident_review("inc-1")

    surface = result["meta"]["surfaces"]["postmortem"]
    assert surface["status"] == ("ok" if status == 200 else "unavailable")


def test_mutation_review_with_unreadable_postmortem_is_unavailable() -> None:
    port = _scripted_port({"a": 503})
    decision = {"decision_id": "d-1", "decision_state": "proposed", "linked_postmortem_id": "a"}

    projection = GovernanceService(port).mutation_review_projection(
        "d-1", identity=SimpleNamespace(roles={"admin"}), decision=decision)

    assert projection is not None
    assert projection["allowedActions"]["canReviewMutation"] is False


@pytest.mark.parametrize("status", [503, 200])
def test_evolution_journal_surface_follows_this_postmortem_read(status: int) -> None:
    port = _scripted_port({"list": status})

    def surface_status(dataset: str, *, snapshot_at: str, **kwargs: Any) -> Dict[str, Any]:
        source = kwargs.get("source") or port.dataset_source(dataset)
        return {"status": "unavailable" if source == "unavailable" else "ok", "source": source}

    app = FastAPI()
    app.include_router(create_evolution_router(
        read_surface=port, extract_identity=lambda auth: SimpleNamespace(
            operator_id="viewer", roles={"viewer"}, claims={"tenant_id": "tenant-a"}),
        require_read_role=lambda identity: None, dataset_surface_status=surface_status))
    response = TestClient(app).get("/bff/management/evolution-journal")

    assert response.status_code == 200, response.text
    body = response.json()
    surfaces = (body.get("meta") or body["data"]["meta"])["surfaces"]
    assert surfaces["postmortems"]["status"] == ("ok" if status == 200 else "unavailable")
