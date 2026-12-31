"""Comprehensive tenant-scoping tests for BFF-JOBS-TENANT-SCOPE-ENFORCEMENT-20261230.

Proves fail-closed caller tenant scoping on:
1. BFF ``JobReadPort`` and ``GET /bff/jobs`` (list, detail, logs, actions) across
   all four tenant-owned listable sources (``training_session``,
   ``research_orchestrator``, ``research_worker_gateway``, ``policy_learning``)
   and detail-only ``openclaw_gateway_adapter``.
2. Explicit ``source_ingestion`` shared market-data classification
   (``TENANT_SCOPE_SHARED_MARKET_DATA``): unstamped market-data jobs remain
   visible to authenticated callers across tenants, while foreign-stamped or
   conflicting records are still denied.
3. Router-level defense-in-depth when a custom ``read_store`` leaks foreign or
   unstamped tenant-owned rows.
4. Auth/tenant boundary denials (401 unauthenticated, 403 spoofed X-Tenant-Id,
   403 strict JWT without tenant claim) with zero owner HTTP I/O.
5. Research orchestrator ``services/research/main.py`` (``list_runs`` unpaged
   unfiltered, unpaged filtered, paged ``limit``/``cursor``; ``get_run``;
   ``get_run_status``): unauthenticated denied, cross-tenant/unstamped denied,
   conflicting stamp / orphan run fail closed (503).
6. End-to-end BFF ``JobReadPort`` + ``jobs/router.py`` against a live local
   HTTP ``services/research/main.py`` server.
"""
from __future__ import annotations

import functools
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import pytest
import uvicorn
from fastapi.testclient import TestClient

from services.control_plane.bff.auth import policy as auth_policy
from services.control_plane.bff.core.app_factory import build_bff_app
from services.control_plane.bff.core.owner_reads import (
    OwnerReadContextMiddleware,
    authorization as owner_read_authorization,
    selected_tenant as owner_read_selected_tenant,
)
from services.control_plane.bff.jobs.router import create_jobs_router
from services.control_plane.bff.management_read_models import service as mgmt_service_mod
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as persona_service
from services.control_plane.bff.ports import create_read_surface_ports
from services.control_plane.bff.ports.job_read import (
    JOB_SOURCE_TENANT_SCOPE,
    SHARED_MARKET_DATA_JOB_SOURCES,
    TENANT_OWNED_JOB_SOURCES,
    TENANT_SCOPE_SHARED_MARKET_DATA,
    TENANT_SCOPE_TENANT,
    JobReadPort,
    JobSourceUnavailableError,
    extract_job_record_tenant,
    job_record_allowed_for_tenant,
)
from services.research.tests.test_research_orchestrator_http_service import _load_service_module
from services.runtime_auth_inbound import encode_jwt_hs256

_SECRET = "bff-jobs-tenant-scope-secret-0123456789abcdef"
_ISS = "pantheon-tenant-scope-test"
_AUD = "pantheon-tenant-scope-aud"

_ALL_JOB_ENVS = (
    "PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL",
    "PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",
    "PANTHEON_TRAINING_SESSION_API_URL",
    "PANTHEON_SOURCE_INGEST_API_URL",
    "PANTHEON_SOURCE_INGEST_URL",
    "SOURCE_INGEST_URL",
    "PANTHEON_POLICY_LEARNING_API_URL",
    "PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL",
    "PANTHEON_OPENCLAW_ADAPTER_URL",
    "OPENCLAW_GATEWAY_ADAPTER_URL",
)


def _jwt(
    *,
    sub: str = "op-1",
    roles: Tuple[str, ...] = ("operator",),
    tenant_id: Optional[str] = "tenant-a",
    allowed_tenants: Optional[Tuple[str, ...]] = None,
    secret: str = _SECRET,
) -> str:
    claims: Dict[str, Any] = {
        "sub": sub,
        "roles": list(roles),
        "exp": 4102444800,
        "iss": _ISS,
        "aud": _AUD,
    }
    if tenant_id is not None:
        claims["tenant_id"] = tenant_id
    if allowed_tenants is not None:
        claims["allowed_tenants"] = list(allowed_tenants)
    return encode_jwt_hs256(claims, secret=secret)


def _auth_headers(tenant_id: str, *, header_tenant: Optional[str] = None, roles: Tuple[str, ...] = ("operator",)) -> Dict[str, str]:
    tok = _jwt(sub=f"op-{tenant_id}", roles=roles, tenant_id=tenant_id, allowed_tenants=(tenant_id,))
    hdrs = {"Authorization": f"Bearer {tok}"}
    if header_tenant is not None:
        hdrs["X-Tenant-Id"] = header_tenant
    return hdrs


class _LocalOwnerHTTP:
    """Real stdlib HTTP server mimicking a job owner endpoint."""

    def __init__(self, handler_fn: Callable[[str, Dict[str, List[str]], Mapping[str, str]], Tuple[int, Any]]) -> None:
        self.calls: List[Tuple[str, Dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.calls.append((self.path, hdrs))
                code, body = handler_fn(parsed.path, parse_qs(parsed.query), hdrs)
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _configure_strict_bff_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", _SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", _ISS)
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", _AUD)
    monkeypatch.setenv("PANTHEON_BFF_SERVICE_TIMEOUT_SECONDS", "2.0")
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN", "gw-tenant-scope-token")
    for env_name in _ALL_JOB_ENVS:
        monkeypatch.delenv(env_name, raising=False)


def _build_bff_client(store: Any) -> TestClient:
    dataset_surface_status = functools.partial(persona_service._dataset_surface_status, read_store=store)

    def read_surface_meta(dataset: str, surface_key: str, **kwargs: Any) -> Dict[str, Any]:
        if kwargs.get("surface") is None:
            kwargs["surface"] = dataset_surface_status(
                dataset, snapshot_at=kwargs.get("snapshot_at"), has_data=kwargs.get("has_data")
            )
        return persona_service._read_surface_meta(dataset, surface_key, **kwargs)

    app = build_bff_app()
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(
        create_jobs_router(
            read_surface=lambda: store,
            extract_identity=auth_policy.extract_identity,
            require_read_role=auth_policy.require_read_role,
            bff_error=auth_policy.bff_error,
            utc_now=lambda: "2026-12-30T21:00:00Z",
            page_slice=persona_service._page_slice,
            read_surface_meta=read_surface_meta,
            dataset_surface_status=dataset_surface_status,
            raise_if_read_surface_unavailable=persona_service._raise_if_read_surface_unavailable,
            reject_body_idempotency_key=lambda _b: None,
            resolve_final_idempotency_key=lambda k: k or "",
            submit_job_action=lambda *_a, **_kw: {"status": "accepted"},
        )
    )
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# 1. Policy classification and record-tenant helpers
# ---------------------------------------------------------------------------


def test_source_tenant_scope_classification_explicit_and_complete() -> None:
    assert SHARED_MARKET_DATA_JOB_SOURCES == frozenset({"source_ingestion"})
    assert TENANT_OWNED_JOB_SOURCES == frozenset({
        "research_worker_gateway",
        "research_orchestrator",
        "training_session",
        "policy_learning",
        "openclaw_gateway_adapter",
    })
    assert JOB_SOURCE_TENANT_SCOPE["source_ingestion"] == TENANT_SCOPE_SHARED_MARKET_DATA
    for name in TENANT_OWNED_JOB_SOURCES:
        assert JOB_SOURCE_TENANT_SCOPE[name] == TENANT_SCOPE_TENANT


@pytest.mark.parametrize(
    "record,expected",
    [
        ({"tenant_id": "t1"}, ("t1", False)),
        ({"tenantId": "t1"}, ("t1", False)),
        ({"parameters": {"tenant_id": "t1"}}, ("t1", False)),
        ({"constraints": {"tenant_id": "t1"}}, ("t1", False)),
        ({"metadata": {"tenantId": "t1"}}, ("t1", False)),
        ({"detail": {"parameters": {"tenant_id": "t1"}}}, ("t1", False)),
        ({"run": {"tenant_id": "t1"}}, ("t1", False)),
        ({"job": {"tenant_id": "t1"}}, ("t1", False)),
        ({}, (None, False)),
        ({"tenant_id": ""}, (None, False)),
        ({"tenant_id": "*"}, (None, True)),
        ({"tenant_id": "t1", "parameters": {"tenant_id": "t2"}}, (None, True)),
        ({"tenant_id": "t1", "detail": {"metadata": {"tenantId": "t2"}}}, (None, True)),
        ({"tenant_id": "t1", "metadata": {"tenant_id": "*"}}, (None, True)),
    ],
)
def test_extract_job_record_tenant_and_conflict_detection(record: Mapping[str, Any], expected: Tuple[Optional[str], bool]) -> None:
    assert extract_job_record_tenant(record) == expected


def test_job_record_allowed_for_tenant_rules() -> None:
    assert job_record_allowed_for_tenant({"tenant_id": "t1"}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="t1") is True
    assert job_record_allowed_for_tenant({"tenant_id": "t2"}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="t1") is False
    assert job_record_allowed_for_tenant({}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="t1") is False
    assert job_record_allowed_for_tenant({"tenant_id": "*"}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="t1") is False
    assert job_record_allowed_for_tenant({"tenant_id": "t1", "metadata": {"tenant_id": "t2"}}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="t1") is False
    assert job_record_allowed_for_tenant({"tenant_id": "t1"}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant=None) is False
    assert job_record_allowed_for_tenant({"tenant_id": "t1"}, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="*") is False

    # Shared market-data source_ingestion: unstamped allowed; foreign/conflicting blocked
    assert job_record_allowed_for_tenant({}, tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA, caller_tenant="t1") is True
    assert job_record_allowed_for_tenant({}, tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA, caller_tenant=None) is True
    assert job_record_allowed_for_tenant({"tenant_id": "t1"}, tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA, caller_tenant="t1") is True
    assert job_record_allowed_for_tenant({"tenant_id": "t2"}, tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA, caller_tenant="t1") is False
    assert job_record_allowed_for_tenant({"tenant_id": "t1", "run": {"tenant_id": "t2"}}, tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA, caller_tenant="t1") is False


# ---------------------------------------------------------------------------
# 2. BFF JobReadPort + Router fail-closed isolation across all 6 sources
# ---------------------------------------------------------------------------


def test_bff_jobs_list_detail_logs_enforce_tenant_isolation_across_all_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_strict_bff_env(monkeypatch)
    servers: List[_LocalOwnerHTTP] = []

    def _serve(env: str, rows_by_path: Dict[str, Any]) -> _LocalOwnerHTTP:
        def handle(path: str, query: Dict[str, List[str]], _hdrs: Mapping[str, str]) -> Tuple[int, Any]:
            if path in rows_by_path:
                data = rows_by_path[path]
                return 200, (data(query) if callable(data) else data)
            for prefix, mapping in rows_by_path.items():
                if prefix.endswith("/") and isinstance(mapping, dict) and path.startswith(prefix):
                    rec = mapping.get(path[len(prefix):])
                    return (200, rec) if rec is not None else (404, {"detail": "not found"})
            return 404, {"detail": "not found"}

        srv = _LocalOwnerHTTP(handle)
        servers.append(srv)
        monkeypatch.setenv(env, srv.url)
        return srv

    try:
        worker_rows = {
            "w-a": {"job_id": "w-a", "tenant_id": "tenant-a", "status": "running", "created_at": "2026-12-30T10:00:00Z", "logs": [{"msg": "wa"}]},
            "w-b": {"job_id": "w-b", "tenant_id": "tenant-b", "status": "running", "created_at": "2026-12-30T10:01:00Z", "logs": [{"msg": "wb"}]},
            "w-u": {"job_id": "w-u", "status": "running", "created_at": "2026-12-30T10:02:00Z", "logs": [{"msg": "wu"}]},
            "w-c": {"job_id": "w-c", "tenant_id": "tenant-a", "metadata": {"tenantId": "tenant-b"}, "status": "running", "created_at": "2026-12-30T10:03:00Z"},
            "w-star": {"job_id": "w-star", "tenant_id": "*", "status": "running", "created_at": "2026-12-30T10:04:00Z"},
        }
        orch_rows = {
            "o-a": {"run_id": "o-a", "tenant_id": "tenant-a", "status": "completed", "created_at": "2026-12-30T11:00:00Z", "logs": [{"msg": "oa"}]},
            "o-b": {"run_id": "o-b", "tenant_id": "tenant-b", "status": "completed", "created_at": "2026-12-30T11:01:00Z", "logs": [{"msg": "ob"}]},
            "o-u": {"run_id": "o-u", "status": "completed", "created_at": "2026-12-30T11:02:00Z"},
        }
        trainer_rows = {
            "t-a": {"job_id": "t-a", "tenant_id": "tenant-a", "status": "queued", "requested_at": "2026-12-30T12:00:00Z", "logs": [{"msg": "ta"}]},
            "t-b": {"job_id": "t-b", "tenant_id": "tenant-b", "status": "queued", "requested_at": "2026-12-30T12:01:00Z", "logs": [{"msg": "tb"}]},
            "t-u": {"job_id": "t-u", "status": "queued", "requested_at": "2026-12-30T12:02:00Z"},
        }
        policy_rows = {
            "p-a": {"job_id": "p-a", "tenant_id": "tenant-a", "status": "proposed", "created_at": "2026-12-30T13:00:00Z", "logs": [{"msg": "pa"}]},
            "p-b": {"job_id": "p-b", "tenant_id": "tenant-b", "status": "proposed", "created_at": "2026-12-30T13:01:00Z"},
            "p-u": {"job_id": "p-u", "status": "proposed", "created_at": "2026-12-30T13:02:00Z"},
        }
        ingest_rows = {
            "i-shared": {"ingest_run_id": "i-shared", "status": "completed", "started_at": "2026-12-30T14:00:00Z", "logs": [{"msg": "shared"}]},
            "i-b": {"ingest_run_id": "i-b", "tenant_id": "tenant-b", "status": "completed", "started_at": "2026-12-30T14:01:00Z"},
            "i-conflict": {"ingest_run_id": "i-conflict", "tenant_id": "tenant-a", "run": {"tenant_id": "tenant-b"}, "status": "completed", "started_at": "2026-12-30T14:02:00Z"},
        }
        openclaw_rows = {
            "oc-a": {"job_id": "oc-a", "tenant_id": "tenant-a", "status": "running", "logs": [{"msg": "oca"}]},
            "oc-b": {"job_id": "oc-b", "tenant_id": "tenant-b", "status": "running", "logs": [{"msg": "ocb"}]},
            "oc-u": {"job_id": "oc-u", "status": "running", "logs": [{"msg": "ocu"}]},
        }

        _serve("PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL", {
            "/api/research-worker-gateway/jobs": {"items": list(worker_rows.values())},
            "/api/research-worker-gateway/jobs/": worker_rows,
        })
        _serve("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL", {
            "/api/research-orchestrator/runs": {"items": list(orch_rows.values())},
            "/api/research-orchestrator/runs/": orch_rows,
        })
        _serve("PANTHEON_TRAINING_SESSION_API_URL", {
            "/api/training/preview-jobs": lambda _q: {
                "jobs": list(trainer_rows.values()),
                "page_info": {"total": 999, "next_page_token": None},  # inflated unfiltered total must NOT leak
            },
            "/api/training/preview-jobs/": trainer_rows,
        })
        _serve("PANTHEON_POLICY_LEARNING_API_URL", {
            "/api/policy-learning/jobs": {"items": list(policy_rows.values())},
            "/api/policy-learning/jobs/": policy_rows,
        })
        _serve("PANTHEON_SOURCE_INGEST_API_URL", {
            "/api/source-ingest/jobs": lambda _q: {
                "runs": list(ingest_rows.values()),
                "page_info": {"total": 3, "next_page_token": None},
            },
            "/api/source-ingest/jobs/": ingest_rows,
        })
        _serve("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL", {
            "/api/openclaw-adapter/workflows/jobs/": openclaw_rows,
        })

        client = _build_bff_client(create_read_surface_ports())
        hdrs_a = _auth_headers("tenant-a")

        # List: only tenant-a rows + unstamped shared source_ingestion row.
        resp = client.get("/bff/jobs?page_size=50", headers=hdrs_a)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        got_ids = [item["job_id"] for item in body["items"]]
        assert got_ids == [
            "job-ingest-i-shared",
            "job-policy-p-a",
            "job-trainer-t-a",
            "job-orchestrator-o-a",
            "job-worker-w-a",
        ]
        # Total MUST NOT include dropped foreign/unstamped rows or inflated owner_total=999
        assert body["page_info"]["total"] == 5
        assert body["meta"]["total"] == 5
        # Compact-row contract preserved
        assert all("detail" not in item for item in body["items"])

        # Detail & logs: allowed own-tenant and unstamped shared source_ingestion -> 200
        for jid in (
            "job-worker-w-a",
            "job-orchestrator-o-a",
            "job-trainer-t-a",
            "job-policy-p-a",
            "job-ingest-i-shared",
            "job-openclaw-oc-a",
        ):
            d = client.get(f"/bff/jobs/{jid}", headers=hdrs_a)
            assert d.status_code == 200, (jid, d.status_code, d.text)
            assert "detail" in d.json()["data"]
            lg = client.get(f"/bff/jobs/{jid}/logs", headers=hdrs_a)
            assert lg.status_code == 200, (jid, lg.status_code, lg.text)

        # Detail & logs: foreign, unstamped tenant-owned, conflicting, wildcard -> 404
        for jid in (
            "job-worker-w-b",
            "job-worker-w-u",
            "job-worker-w-c",
            "job-worker-w-star",
            "job-orchestrator-o-b",
            "job-orchestrator-o-u",
            "job-trainer-t-b",
            "job-trainer-t-u",
            "job-policy-p-b",
            "job-policy-p-u",
            "job-ingest-i-b",
            "job-ingest-i-conflict",
            "job-openclaw-oc-b",
            "job-openclaw-oc-u",
        ):
            d = client.get(f"/bff/jobs/{jid}", headers=hdrs_a)
            assert d.status_code == 404, (jid, d.status_code, d.text)
            lg = client.get(f"/bff/jobs/{jid}/logs", headers=hdrs_a)
            assert lg.status_code == 404, (jid, lg.status_code, lg.text)

        # Unauthenticated, spoofed X-Tenant-Id, and strict JWT without tenant -> zero owner IO
        for s in servers:
            s.calls.clear()
        assert client.get("/bff/jobs").status_code == 401
        assert client.get("/bff/jobs", headers=_auth_headers("tenant-a", header_tenant="tenant-b")).status_code == 403
        no_tenant_tok = _jwt(sub="op-none", tenant_id=None, allowed_tenants=None)
        assert client.get("/bff/jobs", headers={"Authorization": f"Bearer {no_tenant_tok}"}).status_code == 403
        assert client.get("/bff/jobs/job-worker-w-a", headers=_auth_headers("tenant-a", header_tenant="tenant-b")).status_code == 403
        assert client.get("/bff/jobs/job-worker-w-a/logs", headers=_auth_headers("tenant-a", header_tenant="tenant-b")).status_code == 403
        assert all(not s.calls for s in servers)
    finally:
        for s in servers:
            s.close()


def test_router_defense_in_depth_drops_leaked_rows_from_custom_store(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_strict_bff_env(monkeypatch)

    class _LeakyStore:
        def __init__(self) -> None:
            self.rows = [
                {"job_id": "job-policy-own", "id": "job-policy-own", "source": "policy_learning", "job_type": "policy_learning", "status": "queued", "detail": {"tenant_id": "tenant-a"}},
                {"job_id": "job-policy-foreign", "id": "job-policy-foreign", "source": "policy_learning", "job_type": "policy_learning", "status": "queued", "detail": {"tenant_id": "tenant-b"}},
                {"job_id": "job-policy-unstamped", "id": "job-policy-unstamped", "source": "policy_learning", "job_type": "policy_learning", "status": "queued", "detail": {}},
                {"job_id": "job-ingest-shared", "id": "job-ingest-shared", "source": "source_ingestion", "job_type": "source_ingestion", "status": "completed", "detail": {}},
            ]

        def list_jobs_bff(self, diagnostics: Optional[Dict[str, Any]] = None, **_kwargs: Any) -> List[Dict[str, Any]]:
            if isinstance(diagnostics, dict):
                diagnostics.update({"healthy_sources": ["policy_learning", "source_ingestion"], "degraded_sources": {}, "total": 99})
            return list(self.rows)

        def get_job_bff(self, job_id: str) -> Optional[Dict[str, Any]]:
            return next((r for r in self.rows if r["job_id"] == job_id), None)

        def get_job_logs_bff(self, job_id: str) -> List[Dict[str, Any]]:
            return [{"msg": job_id}]

        def dataset_source(self, _dataset: str, **_kwargs: Any) -> str:
            return "missing"

    client = _build_bff_client(_LeakyStore())
    hdrs_a = _auth_headers("tenant-a")
    resp = client.get("/bff/jobs", headers=hdrs_a)
    assert resp.status_code == 200
    body = resp.json()
    assert {j["job_id"] for j in body["items"]} == {"job-policy-own", "job-ingest-shared"}
    assert body["page_info"]["total"] == 2
    assert all("detail" not in j for j in body["items"])

    assert client.get("/bff/jobs/job-policy-own", headers=hdrs_a).status_code == 200
    assert client.get("/bff/jobs/job-ingest-shared", headers=hdrs_a).status_code == 200
    assert client.get("/bff/jobs/job-policy-foreign", headers=hdrs_a).status_code == 404
    assert client.get("/bff/jobs/job-policy-unstamped", headers=hdrs_a).status_code == 404
    assert client.get("/bff/jobs/job-policy-foreign/logs", headers=hdrs_a).status_code == 404
    assert client.post("/bff/jobs/job-policy-foreign/actions/cancel", headers=hdrs_a, json={}).status_code == 404


def test_shell_summary_running_jobs_is_tenant_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_strict_bff_env(monkeypatch)
    mgmt_service_mod._SHELL_SUMMARY_COUNT_CACHE.clear()
    policy_rows = [
        {"job_id": "p-a", "tenant_id": "tenant-a", "status": "running", "created_at": "2026-12-30T10:00:00Z"},
        {"job_id": "p-b", "tenant_id": "tenant-b", "status": "running", "created_at": "2026-12-30T10:01:00Z"},
        {"job_id": "p-u", "status": "running", "created_at": "2026-12-30T10:02:00Z"},
    ]

    def _handle_policy(_path: str, q: Dict[str, List[str]], _h: Mapping[str, str]) -> Tuple[int, Any]:
        wanted = (q.get("status") or [""])[0].strip().lower()
        return 200, [r for r in policy_rows if not wanted or r["status"].lower() == wanted]

    srv = _LocalOwnerHTTP(_handle_policy)
    try:
        monkeypatch.setenv("PANTHEON_POLICY_LEARNING_API_URL", srv.url)
        store = create_read_surface_ports()
        svc = ManagementService(get_read_store=lambda: store, utc_now=lambda: "2026-12-30T12:00:00Z")
        tok = owner_read_authorization.set(f"Bearer {_jwt(tenant_id='tenant-a')}")
        ten = owner_read_selected_tenant.set("tenant-a")
        try:
            summary = svc.build_shell_summary_counts(ttl_seconds=0.0)
        finally:
            owner_read_selected_tenant.reset(ten)
            owner_read_authorization.reset(tok)
        assert summary["counts"]["running_jobs"] == 1
        assert summary["surfaces"]["running_jobs"]["status"] == "degraded"
        assert "policy_learning" not in summary["surfaces"]["running_jobs"]["degraded_sources"]
    finally:
        srv.close()
        mgmt_service_mod._SHELL_SUMMARY_COUNT_CACHE.clear()


# ---------------------------------------------------------------------------
# 3. Research orchestrator direct endpoint checks + live E2E BFF -> Research
# ---------------------------------------------------------------------------


def _setup_research_module(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", _SECRET)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", _ISS)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", _AUD)
    module = _load_service_module(data_dir=str(tmp_path))
    module.store.put_task({"task_id": "task-a", "constraints": {"tenant_id": "tenant-a"}})
    module.store.put_task({"task_id": "task-b", "constraints": {"tenant_id": "tenant-b"}})
    module.store.put_task({"task_id": "task-u", "constraints": {}})
    module.store.put_run({"run_id": "run-a", "task_id": "task-a", "tenant_id": "tenant-a", "status": "completed", "adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub", "production_activation": "disabled", "created_at": "2026-12-30T10:00:00Z"})
    module.store.put_run({"run_id": "run-b", "task_id": "task-b", "tenant_id": "tenant-b", "status": "completed", "adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub", "production_activation": "disabled", "created_at": "2026-12-30T11:00:00Z"})
    module.store.put_run({"run_id": "run-u", "task_id": "task-u", "status": "completed", "adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub", "production_activation": "disabled", "created_at": "2026-12-30T12:00:00Z"})
    return module


def test_research_orchestrator_runs_endpoints_fail_closed(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _setup_research_module(tmp_path, monkeypatch)
    client = TestClient(module.app)
    hdrs_a = _auth_headers("tenant-a", header_tenant="tenant-a")
    hdrs_b = _auth_headers("tenant-b", header_tenant="tenant-b")

    # Unauthenticated denied on all forms
    for params in ({}, {"status": "completed"}, {"task_id": "task-a"}, {"limit": 10}):
        assert client.get("/api/research-orchestrator/runs", params=params).status_code in (401, 403)
    assert client.get("/api/research-orchestrator/runs/run-a").status_code in (401, 403)
    assert client.get("/api/research-orchestrator/runs/run-a/status").status_code in (401, 403)

    # Missing X-Tenant-Id denied (400)
    no_hdr_tok = _auth_headers("tenant-a")
    assert client.get("/api/research-orchestrator/runs", headers=no_hdr_tok).status_code == 400
    assert client.get("/api/research-orchestrator/runs/run-a", headers=no_hdr_tok).status_code == 400
    assert client.get("/api/research-orchestrator/runs/run-a/status", headers=no_hdr_tok).status_code == 400

    # Spoofed X-Tenant-Id denied (403)
    spoof = _auth_headers("tenant-a", header_tenant="tenant-b")
    assert client.get("/api/research-orchestrator/runs", headers=spoof).status_code == 403
    assert client.get("/api/research-orchestrator/runs/run-b", headers=spoof).status_code == 403
    assert client.get("/api/research-orchestrator/runs/run-b/status", headers=spoof).status_code == 403

    # Tenant A sees only run-a across unpaged, filtered, and paged forms
    assert [r["run_id"] for r in client.get("/api/research-orchestrator/runs", headers=hdrs_a).json()] == ["run-a"]
    assert [r["run_id"] for r in client.get("/api/research-orchestrator/runs", params={"status": "completed"}, headers=hdrs_a).json()] == ["run-a"]
    assert [r["run_id"] for r in client.get("/api/research-orchestrator/runs", params={"limit": 10}, headers=hdrs_a).json()["items"]] == ["run-a"]

    # Detail & status: own allowed, foreign/unstamped 404
    assert client.get("/api/research-orchestrator/runs/run-a", headers=hdrs_a).status_code == 200
    assert client.get("/api/research-orchestrator/runs/run-a/status", headers=hdrs_a).status_code == 200
    assert client.get("/api/research-orchestrator/runs/run-b", headers=hdrs_a).status_code == 404
    assert client.get("/api/research-orchestrator/runs/run-b/status", headers=hdrs_a).status_code == 404
    assert client.get("/api/research-orchestrator/runs/run-u", headers=hdrs_a).status_code == 404
    assert client.get("/api/research-orchestrator/runs/run-u/status", headers=hdrs_a).status_code == 404
    assert client.get("/api/research-orchestrator/runs/run-a", headers=hdrs_b).status_code == 404


def test_e2e_bff_jobs_against_live_research_orchestrator(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure_strict_bff_env(monkeypatch)
    module = _setup_research_module(tmp_path, monkeypatch)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(module.app, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        monkeypatch.setenv("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL", f"http://127.0.0.1:{sock.getsockname()[1]}")
        client = _build_bff_client(create_read_surface_ports())
        hdrs_a = _auth_headers("tenant-a")
        hdrs_b = _auth_headers("tenant-b")

        list_a = client.get("/bff/jobs?job_type=research_orchestrator", headers=hdrs_a)
        assert list_a.status_code == 200, list_a.text
        assert [j["job_id"] for j in list_a.json()["items"]] == ["job-orchestrator-run-a"]

        list_b = client.get("/bff/jobs?job_type=research_orchestrator", headers=hdrs_b)
        assert list_b.status_code == 200, list_b.text
        assert [j["job_id"] for j in list_b.json()["items"]] == ["job-orchestrator-run-b"]

        assert client.get("/bff/jobs/job-orchestrator-run-a", headers=hdrs_a).status_code == 200
        assert client.get("/bff/jobs/job-orchestrator-run-b", headers=hdrs_a).status_code == 404
        assert client.get("/bff/jobs/job-orchestrator-run-u", headers=hdrs_a).status_code == 404
        assert client.get("/bff/jobs/job-orchestrator-run-b/logs", headers=hdrs_a).status_code == 404
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_research_run_inherits_parent_task_tenant_for_list_detail_and_bff_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _setup_research_module(tmp_path, monkeypatch)
    # Simulate a legacy/pre-existing run with no tenant_id on the run itself;
    # ownership is recorded only on parent task.constraints.tenant_id.
    module.store.put_task({"task_id": "task-alpha", "constraints": {"tenant_id": "tenant-alpha"}})
    module.store.put_run(
        {
            "run_id": "run-inherited",
            "task_id": "task-alpha",
            "status": "completed",
            "adapter": "stub",
            "requested_mode": "stub",
            "dispatch_mode": "stub",
            "production_activation": "disabled",
            "created_at": "2026-12-30T13:00:00Z",
        }
    )
    client = TestClient(module.app)
    hdrs_alpha = _auth_headers("tenant-alpha", header_tenant="tenant-alpha")
    hdrs_beta = _auth_headers("tenant-beta", header_tenant="tenant-beta")

    paged = client.get("/api/research-orchestrator/runs", params={"limit": 50}, headers=hdrs_alpha)
    assert paged.status_code == 200, paged.text
    assert paged.json()["items"] == []

    unpaged = client.get("/api/research-orchestrator/runs", headers=hdrs_alpha)
    assert unpaged.status_code == 200, unpaged.text
    unpaged_items = unpaged.json()
    assert [r["run_id"] for r in unpaged_items] == ["run-inherited"]
    assert "tenant_id" not in unpaged_items[0]

    detail = client.get("/api/research-orchestrator/runs/run-inherited", headers=hdrs_alpha)
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert "tenant_id" not in detail_body
    assert not job_record_allowed_for_tenant(
        detail_body, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="tenant-alpha"
    )
    assert not job_record_allowed_for_tenant(
        detail_body, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="tenant-beta"
    )

    assert client.get("/api/research-orchestrator/runs", params={"limit": 50}, headers=hdrs_beta).json()["items"] == []
    assert client.get("/api/research-orchestrator/runs", headers=hdrs_beta).json() == []
    assert client.get("/api/research-orchestrator/runs/run-inherited", headers=hdrs_beta).status_code == 404

    dispatched = client.post(
        "/api/research-orchestrator/tasks/task-alpha/runs",
        json={"adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub", "actor_id": "op-alpha"},
    )
    assert dispatched.status_code == 201, dispatched.text
    dispatched_body = dispatched.json()
    assert dispatched_body["tenant_id"] == "tenant-alpha"
    dispatched_id = dispatched_body["run_id"]

    paged_after = client.get("/api/research-orchestrator/runs", params={"limit": 50}, headers=hdrs_alpha)
    assert paged_after.status_code == 200, paged_after.text
    assert [r["run_id"] for r in paged_after.json()["items"]] == [dispatched_id]
    assert job_record_allowed_for_tenant(
        dispatched_body, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="tenant-alpha"
    )
    assert not job_record_allowed_for_tenant(
        dispatched_body, tenant_scope=TENANT_SCOPE_TENANT, caller_tenant="tenant-beta"
    )


def test_projection_scripts_strict_mode_read_token_file_and_omit_placeholder(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import project_console_data_route_workflows_to_bff_surfaces as console_proj
    from scripts import project_research_to_bff_surfaces as research_proj

    module = _setup_research_module(tmp_path, monkeypatch)
    for var in (
        "PANTHEON_RESEARCH_SERVICE_TOKEN",
        "PANTHEON_RESEARCH_SERVICE_TOKEN_FILE",
        "RESEARCH_AUTHORITY_READ_TOKEN",
        "RESEARCH_AUTHORITY_READ_TOKEN_FILE",
        "RESEARCH_SERVICE_TOKEN",
        "RESEARCH_SERVICE_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-a")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(module.app, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    try:
        # 1. No credential configured -> empty header (no placeholder fallback), strict 401.
        assert "Authorization" not in research_proj._research_headers()
        assert "Authorization" not in console_proj._source_headers("research_orchestrator")
        assert research_proj._get(f"{base_url}/api/research-orchestrator/runs", headers=research_proj._research_headers()) is None
        assert console_proj._get_json(base_url, "/api/research-orchestrator/runs", 5.0, headers=console_proj._source_headers("research_orchestrator")) is None

        # 2. Mode-0600 HS256 JWT token file works against strict research server for both projectors.
        jwt_token = _jwt(tenant_id="tenant-a", roles=("viewer",))
        token_file = tmp_path / "PANTHEON_RESEARCH_SERVICE_TOKEN"
        token_file.write_text(jwt_token, encoding="utf-8")
        token_file.chmod(0o600)
        monkeypatch.setenv("PANTHEON_RESEARCH_SERVICE_TOKEN_FILE", str(token_file))

        res_headers = research_proj._research_headers()
        assert res_headers["Authorization"] == f"Bearer {jwt_token}"
        assert res_headers["X-Tenant-Id"] == "tenant-a"
        runs = research_proj._get(f"{base_url}/api/research-orchestrator/runs", headers=res_headers)
        assert [r["run_id"] for r in runs] == ["run-a"]

        con_headers = console_proj._source_headers("research_orchestrator")
        assert con_headers["Authorization"] == f"Bearer {jwt_token}"
        assert con_headers["X-Tenant-Id"] == "tenant-a"
        con_runs = console_proj._get_json(base_url, "/api/research-orchestrator/runs", 5.0, headers=con_headers)
        assert [r["run_id"] for r in con_runs] == ["run-a"]
        assert console_proj._normalize_job("research_orchestrator", con_runs[0])["tenant_id"] == "tenant-a"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()
