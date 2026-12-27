"""Focused contract tests for the dedicated Postmortem router and service."""
from __future__ import annotations

import pytest

import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


from postmortems.router import create_postmortem_router
from postmortems.service import PostmortemService
from services.control_plane.bff.auth.policy import extract_identity, require_read_role
from services.control_plane.bff.ports.lifecycle_telemetry_governance import (
    CompositeLifecycleTelemetryGovernancePort,
    DomainIncidentPort,
    PostmortemsUnavailableError,
)
from services.runtime_auth_inbound import encode_jwt_hs256


def _real_postmortem_record(
    postmortem_id: str,
    *,
    incident_id: str = "inc-1",
    root_cause: str = "stale market snapshot",
    created_at: str = "2026-11-03T12:00:00Z",
    status: str = "draft",
) -> Dict[str, Any]:
    return {
        "postmortem_id": postmortem_id,
        "report_id": postmortem_id,
        "incident_id": incident_id,
        "title": f"Postmortem draft: BFF downstream degradation: {postmortem_id}",
        "status": status,
        "created_at": created_at,
        "binding_id": f"bind-{postmortem_id}",
        "deployment_stage": "paper",
        "deployment_plan_id": f"plan-{postmortem_id}",
        "capital_pool_id": "pool-alpha",
        "persona_capital_binding_id": f"pcb-{postmortem_id}",
        "artifact_id": f"art-{postmortem_id}",
        "artifact_version": "v1.0.0",
        "runtime_id": f"rt-{postmortem_id}",
        "trace_id": f"trace-{postmortem_id}",
        "telemetry_event_ids": [f"tel-{postmortem_id}"],
        "incident_evidence_summary": root_cause,
        "lineage_ref": f"art-{postmortem_id}@v1.0.0",
        "incident_cluster_id": None,
        "root_cause": root_cause,
        "contributing_factors": ["downstream timeout"],
        "timeline": [{"ts": created_at, "event": "Incident opened"}],
        "action_items": ["Verify owner read path"],
        "author_ids": ["system"],
    }


class _ReadStore:
    def __init__(self) -> None:
        self.postmortems: Dict[str, Dict[str, Any]] = {}
        self.incidents: Dict[str, Dict[str, Any]] = {}
        self.time_ranges: List[Optional[str]] = []
        self.detail_ids: List[str] = []

    def list_postmortems(self, time_range: Optional[str] = None) -> List[Dict[str, Any]]:
        self.time_ranges.append(time_range)
        return list(self.postmortems.values())

    def get_postmortem(self, report_id: str) -> Optional[Dict[str, Any]]:
        self.detail_ids.append(report_id)
        return self.postmortems.get(report_id)

    def get_incident(self, incident_id: str) -> Optional[Dict[str, Any]]:
        return self.incidents.get(incident_id)


def _error(status_code: int, code: Any, message: str, reason: str, **_: Any) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code.value if hasattr(code, "value") else str(code),
            "message": message,
            "reason": reason,
        },
    )


def _client(
    store: _ReadStore,
    *,
    extract_identity=lambda authorization: {"authorization": authorization},
    require_read_role=lambda identity: None,
) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_postmortem_router(
            get_read_store=lambda: store,
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            bff_error=_error,
            meta_staleness=lambda: {"served_from": "cache", "last_known_at": "2026-08-30T00:00:00Z"},
        )
    )
    return TestClient(app)


def test_router_registers_exactly_the_postmortem_decorators() -> None:
    router = create_postmortem_router()
    routes = {
        (method, route.path)
        for route in router.routes
        if hasattr(route, "methods")
        for method in route.methods
    }

    assert routes == {
        ("GET", "/api/v1/postmortems"),
        ("GET", "/api/v1/postmortems/{report_id}"),
        ("POST", "/api/v1/postmortems/{report_id}/status"),
    }


def test_list_postmortems_preserves_time_range_data_and_meta_contract() -> None:
    store = _ReadStore()
    store.postmortems = {
        "pm-1": _real_postmortem_record(
            "pm-1",
            root_cause="stale market snapshot",
            created_at="2026-11-03T12:00:00Z",
        ),
        "pm-2": _real_postmortem_record(
            "pm-2",
            root_cause="broker timeout",
            created_at="2026-11-02T12:00:00Z",
        ),
    }
    auth_seen: List[Optional[str]] = []

    response = _client(
        store,
        extract_identity=lambda authorization: auth_seen.append(authorization) or {"roles": ["viewer"]},
    ).get(
        "/api/v1/postmortems?time_range=7d",
        headers={"Authorization": "Bearer test-token"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "data": list(store.postmortems.values()),
        "page_info": {
            "total": 2,
            "page_size": 50,
            "next_page_token": None,
        },
        "meta": {
            "total": 2,
            # additive key (POSTMORTEM-SKIP-INFRA-DRAFTS-20261125); None (unknown) here
            # because this store does not report the field. Row shape unchanged.
            "hidden_infrastructure_count": None,
            "staleness": {
                "served_from": "cache",
                "last_known_at": "2026-08-30T00:00:00Z",
            },
            "surfaces": {
                "postmortems": {
                    "status": "ok",
                    "source": "typed_store",
                },
            },
        },
    }
    assert store.time_ranges == ["7d"]
    assert auth_seen == ["Bearer test-token"]


def test_get_postmortem_enriches_detail_with_linked_incident_without_mutating_store() -> None:
    store = _ReadStore()
    store.postmortems["pm-1"] = _real_postmortem_record(
        "pm-1",
        incident_id="inc-1",
        root_cause="stale market snapshot",
    )
    store.incidents["inc-1"] = {"incident_id": "inc-1", "severity": "high"}

    response = _client(store).get("/api/v1/postmortems/pm-1")

    assert response.status_code == 200
    assert response.json()["data"] == {
        **store.postmortems["pm-1"],
        "linked_incident": store.incidents["inc-1"],
    }
    assert response.json()["meta"]["staleness"]["served_from"] == "cache"
    assert "linked_incident" not in store.postmortems["pm-1"]
    assert store.detail_ids == ["pm-1"]


def test_get_postmortem_returns_detail_without_missing_linked_incident() -> None:
    store = _ReadStore()
    store.postmortems["pm-1"] = _real_postmortem_record("pm-1", incident_id="inc-missing")

    response = _client(store).get("/api/v1/postmortems/pm-1")

    assert response.status_code == 200
    assert response.json()["data"] == store.postmortems["pm-1"]
    assert "linked_incident" not in response.json()["data"]


def test_get_postmortem_preserves_structured_not_found_error_contract() -> None:
    response = _client(_ReadStore()).get("/api/v1/postmortems/pm-missing")

    assert response.status_code == 404
    assert response.json()["detail"] == {
        "code": "RESOURCE_NOT_FOUND",
        "message": "Postmortem report not found",
        "reason": "Postmortem pm-missing does not exist",
    }


def test_get_postmortem_reports_unavailable_source_as_503_from_the_same_service() -> None:
    built: List[_ReadStore] = []

    def new_store() -> _ReadStore:
        store = _ReadStore()

        def unreadable(report_id: str) -> None:
            raise PostmortemsUnavailableError("read failed")

        store.get_postmortem = unreadable  # type: ignore[method-assign]
        built.append(store)
        return store

    app = FastAPI()
    app.include_router(create_postmortem_router(get_read_store=new_store, bff_error=_error))
    response = TestClient(app).get("/api/v1/postmortems/pm-1")

    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": "DEPENDENCY_UNAVAILABLE",
        "message": "Postmortems source unavailable",
        "reason": "The postmortems source could not be read, so whether this report exists is unknown",
    }
    assert len(built) == 1  # the status comes from the store that was read


def test_read_role_gate_runs_before_store_access() -> None:
    store = _ReadStore()

    def reject_read(_: Any) -> None:
        raise HTTPException(status_code=403, detail="read role required")

    response = _client(store, require_read_role=reject_read).get("/api/v1/postmortems")

    assert response.status_code == 403
    assert store.time_ranges == []


def test_service_uses_injected_canonical_store_for_list_and_detail() -> None:
    store = _ReadStore()
    store.postmortems["pm-1"] = _real_postmortem_record("pm-1", incident_id="inc-1")
    store.incidents["inc-1"] = {"incident_id": "inc-1"}
    service = PostmortemService(store)

    assert service.list_postmortems(time_range="30d") == [store.postmortems["pm-1"]]
    assert service.get_postmortem("pm-1") == {
        **store.postmortems["pm-1"],
        "linked_incident": store.incidents["inc-1"],
    }
    assert service.get_postmortem("pm-missing") is None
    assert store.time_ranges == ["30d"]


class _PagedStore(_ReadStore):
    def __init__(self, hidden: int = 3) -> None:
        super().__init__()
        self.hidden = hidden
        self.calls: List[Dict[str, Any]] = []

    def list_postmortems_page(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        items = list(self.postmortems.values())
        return {"items": items, "total": len(items), "next_page_token": None,
                "hidden_infrastructure_count": 0 if kwargs.get("include_infrastructure") else self.hidden}


def test_include_infrastructure_is_passed_through_and_hidden_count_in_meta() -> None:
    store = _PagedStore()
    store.postmortems["pm-1"] = _real_postmortem_record("pm-1", incident_id="inc-1")
    client = _client(store)

    body = client.get("/api/v1/postmortems").json()
    assert body["meta"]["hidden_infrastructure_count"] == 3
    assert "include_infrastructure" not in store.calls[-1]
    assert body["data"] == [store.postmortems["pm-1"]]  # row shape unchanged

    body = client.get("/api/v1/postmortems?include_infrastructure=true").json()
    assert store.calls[-1]["include_infrastructure"] is True
    assert body["meta"]["hidden_infrastructure_count"] == 0


def test_unavailable_surface_is_not_reported_as_hidden_or_empty_ok() -> None:
    store = _PagedStore()
    store.get_surface_status = None  # type: ignore[attr-defined]
    from postmortems.service import PostmortemService as _S
    svc = _S(store)
    svc.get_surface_status = lambda: {"status": "unavailable", "source": "unavailable"}  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(create_postmortem_router(
        postmortem_service=svc, extract_identity=lambda a: {}, require_read_role=lambda i: None, bff_error=_error))
    body = TestClient(app).get("/api/v1/postmortems").json()
    assert body["meta"]["surfaces"]["postmortems"]["status"] == "unavailable"
    assert body["meta"]["hidden_infrastructure_count"] is None  # unknown, not 0


@pytest.mark.parametrize("bad", [None, "abc", -4, True, 1.5, {}])
def test_absent_or_malformed_hidden_count_is_null_not_zero(bad) -> None:
    store = _PagedStore()
    store.postmortems["pm-1"] = _real_postmortem_record("pm-1", incident_id="inc-1")
    orig = store.list_postmortems_page

    def page(**kw):
        out = orig(**kw)
        if bad is None:
            out.pop("hidden_infrastructure_count")
        else:
            out["hidden_infrastructure_count"] = bad
        return out

    store.list_postmortems_page = page  # type: ignore[method-assign]
    body = _client(store).get("/api/v1/postmortems").json()
    assert body["meta"]["hidden_infrastructure_count"] is None


# ---------------------------------------------------------------------------
# POST /api/v1/postmortems/{report_id}/status — BFF proxy into the real owner
# ---------------------------------------------------------------------------

_SECRET = "synthetic-postmortem-proxy-secret-0123456789"


def _jwt(*roles: str, tenant: str = "tenant-a", actor: str = "synthetic-operator") -> str:
    now = int(time.time())
    return encode_jwt_hs256(
        {"sub": actor, "roles": list(roles), "tenant_id": tenant, "iat": now, "exp": now + 3600},
        secret=_SECRET,
    )


def _auth(*roles: str, **kwargs: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {_jwt(*roles, **kwargs)}"}


class _OwnerReply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_: Any) -> None:
        return None


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    """BFF app whose owner transport is the real postmortems service, in process."""
    for name in ("PANTHEON_BFF_JWT_ISSUER", "PANTHEON_BFF_JWT_AUDIENCE", "PANTHEON_BFF_JWKS_URI",
                 "PANTHEON_BFF_OIDC_DISCOVERY_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", _SECRET)
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_SECRET", _SECRET)
    # The BFF read credential must never be used to authorize a change.
    monkeypatch.setenv("POSTMORTEMS_AUTH_TOKEN", _jwt("admin", actor="bff-read-service"))
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager.test")
    monkeypatch.setenv("POSTMORTEMS_DATA_DIR", str(tmp_path))

    from services.foundation.reliable_delivery import ReliableOutboxStore
    from services.incident.incident import IncidentCase, IncidentStore, Postmortem
    from services.postmortems import main as owner

    evidence = dict(
        binding_id="binding-1", deployment_stage="paper", deployment_plan_id="plan-1",
        capital_pool_id="pool-1", persona_capital_binding_id="pcb-1", artifact_id="artifact-1",
        artifact_version="1.0.0", runtime_id="runtime-1", trace_id="trace-1",
    )
    store = IncidentStore()
    store.create_incident(IncidentCase(
        incident_id="inc-1", title="Synthetic incident", status="open", severity="high",
        created_at="2026-12-26T00:00:00Z", **evidence,
    ))
    store.create_postmortem(Postmortem(
        postmortem_id="pm-1", title="Synthetic postmortem", status="draft",
        created_at="2026-12-26T00:00:00Z", incident_id="inc-1", root_cause="synthetic",
        tenant_id="tenant-a", **evidence,
    ))
    monkeypatch.setattr(owner, "store", store)
    monkeypatch.setattr(owner, "outbox_store", ReliableOutboxStore(
        backend="json", dsn=None, table_name="incident.postmortems_outbox",
        json_path=tmp_path / "outbox.json", owner_service="postmortem-svc",
    ))
    owner_client = TestClient(owner.app)
    sent: List[Any] = []

    def opener(req: Any, timeout: float) -> _OwnerReply:
        sent.append(req)
        reply = owner_client.post(
            urllib.parse.urlsplit(req.full_url).path, content=req.data, headers=dict(req.header_items())
        )
        if reply.status_code >= 400:
            raise urllib.error.HTTPError(
                req.full_url, reply.status_code, "refused", None, io.BytesIO(reply.content)
            )
        return _OwnerReply(reply.content)

    port = DomainIncidentPort(postmortems_api_url="http://postmortems.test", opener=opener)
    app = FastAPI()
    app.include_router(create_postmortem_router(
        read_surface=CompositeLifecycleTelemetryGovernancePort(incident_port=port),
        extract_identity=extract_identity,
        require_read_role=require_read_role,
    ))
    return SimpleNamespace(client=TestClient(app), store=store, sent=sent, port=port)


def _change(proxy: Any, status: str, headers: Dict[str, str], report_id: str = "pm-1"):
    return proxy.client.post(
        f"/api/v1/postmortems/{report_id}/status", json={"status": status}, headers=headers
    )


def test_status_proxy_walks_lifecycle_as_the_caller(proxy) -> None:
    assert _change(proxy, "review", _auth("operator", actor="synthetic-author")).status_code == 200
    assert _change(proxy, "approved", _auth("approver", actor="synthetic-approver")).status_code == 200
    published = _change(proxy, "published", {**_auth("approver", actor="synthetic-approver"),
                                             "X-Tenant-Id": "tenant-a"})

    assert published.status_code == 200, published.text
    data = published.json()["data"]
    assert data["status"] == "published"
    assert data["tenant_id"] == "tenant-a"
    assert [e["actor"] for e in data["timeline"]] == [
        "synthetic-author", "synthetic-approver", "synthetic-approver"
    ]
    assert {r.get_header("X-tenant-id") for r in proxy.sent} == {"tenant-a"}


@pytest.mark.parametrize(
    "headers,expected",
    [
        ({}, 401),
        ({"Authorization": "Bearer not.a.jwt"}, 401),
        (_auth("viewer"), 403),
        (_auth("reviewer"), 403),
        (_auth("runtime_writer"), 403),
        ({**_auth("operator"), "X-Tenant-Id": "tenant-b"}, 403),
    ],
)
def test_status_proxy_refuses_before_calling_owner(proxy, headers, expected) -> None:
    assert _change(proxy, "review", headers).status_code == expected
    assert proxy.sent == []
    assert proxy.store.get_postmortem("pm-1").status == "draft"


@pytest.mark.parametrize(
    "headers,status,expected",
    [
        (_auth("operator", tenant="tenant-b"), "review", 404),
        (_auth("operator"), "approved", 403),
        (_auth("approver"), "published", 409),
        (_auth("approver"), "bogus", 400),
    ],
)
def test_status_proxy_passes_owner_refusal_through(proxy, headers, status, expected) -> None:
    response = _change(proxy, status, headers)

    assert response.status_code == expected, response.text
    assert proxy.sent
    assert proxy.store.get_postmortem("pm-1").status == "draft"


_REVIEW_ROLES = ("approver", "admin", "governance_reviewer", "risk_owner", "governance_committee")


@pytest.mark.parametrize("role", ("operator", "service", *_REVIEW_ROLES))
def test_status_proxy_admits_each_lifecycle_role(proxy, role) -> None:
    submitted = _change(proxy, "review", _auth(role))
    assert submitted.status_code == 200, submitted.text

    approved = _change(proxy, "approved", _auth(role))

    assert approved.status_code == (200 if role in _REVIEW_ROLES else 403), approved.text
    assert len(proxy.sent) == 2


def test_status_proxy_owner_refuses_token_without_role_claim(proxy) -> None:
    now = int(time.time())
    token = encode_jwt_hs256(
        {"sub": "no-role", "tenant_id": "tenant-a", "iat": now, "exp": now + 3600}, secret=_SECRET
    )

    response = _change(proxy, "review", {"Authorization": f"Bearer {token}"})

    assert response.status_code == 403, response.text
    assert len(proxy.sent) == 1  # the BFF defaults a role; the owner does not
    assert proxy.store.get_postmortem("pm-1").status == "draft"
    assert proxy.store.get_postmortem("pm-1").timeline == []


def test_status_proxy_rejects_caller_supplied_actor(proxy) -> None:
    response = proxy.client.post(
        "/api/v1/postmortems/pm-1/status",
        json={"status": "review", "actor_id": "someone-else"},
        headers=_auth("operator"),
    )

    assert response.status_code == 422
    assert proxy.sent == []


def test_status_proxy_reports_unconfirmed_change_without_leaking_token(proxy) -> None:
    headers = _auth("operator")

    def broken(req: Any, timeout: float) -> Any:
        raise OSError(f"reset while sending {req.header_items()}")

    proxy.port._write_opener = broken
    response = _change(proxy, "review", headers)

    assert response.status_code == 503
    assert headers["Authorization"].split()[1] not in response.text


class _Upstream(BaseHTTPRequestHandler):
    """One loopback origin: redirects the POST, or records whatever reaches it."""

    def do_POST(self) -> None:
        self._serve()

    def do_GET(self) -> None:
        self._serve()

    def _serve(self) -> None:
        self.server.seen.append(dict(self.headers))  # type: ignore[attr-defined]
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        location = self.server.location  # type: ignore[attr-defined]
        self.send_response(self.server.code if location else 200)  # type: ignore[attr-defined]
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_: Any) -> None:
        return None


@contextmanager
def _origin(location: str = "", code: int = 200):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    server.seen, server.location, server.code = [], location, code  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("code", (301, 302, 303, 307, 308))
def test_status_write_never_follows_a_redirect_with_the_caller_credential(monkeypatch, code) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with _origin() as (other, other_url), _origin(f"{other_url}/elsewhere", code) as (owner, url):
        port = DomainIncidentPort(postmortems_api_url=url)

        with pytest.raises(PostmortemsUnavailableError):
            port.update_postmortem_status("pm-1", "review", auth_token="synthetic", tenant_id="tenant-a")

        assert len(owner.seen) == 1
        assert other.seen == []


_CONFIRMED = {"postmortem_id": "pm-1", "tenant_id": "tenant-a", "status": "review"}


@pytest.mark.parametrize(
    "reply",
    [
        {},
        [],
        *({k: v for k, v in _CONFIRMED.items() if k != missing} for missing in _CONFIRMED),
        {**_CONFIRMED, "postmortem_id": "pm-2"},
        {**_CONFIRMED, "tenant_id": "tenant-b"},
        {**_CONFIRMED, "status": "draft"},
    ],
)
def test_status_proxy_refuses_an_unconfirmed_owner_reply(proxy, reply) -> None:
    if isinstance(reply, dict) and reply:
        reply = {**reply, "root_cause": "must-not-leak"}
    proxy.port._write_opener = lambda req, timeout: _OwnerReply(json.dumps(reply).encode())

    response = _change(proxy, "review", _auth("operator"))

    assert response.status_code == 503, response.text
    assert "must-not-leak" not in response.text
    assert "pm-2" not in response.text and "tenant-b" not in response.text
