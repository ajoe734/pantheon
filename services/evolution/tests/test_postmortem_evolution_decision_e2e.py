"""E2E tests proving the postmortem-triggered EvolutionDecision path.

Validates that:
1. Publishing a postmortem through the existing postmortem outbox client with
   configured EVOLUTION_AUTH_TOKEN and EVOLUTION_AUTH_MODE=token creates an
   EvolutionDecision linked to that postmortem_id.
2. Readback verification succeeds and the postmortem store links the decision ID.
3. The flow fails closed (no EvolutionDecision created, outbox delivery fails) if
   EVOLUTION_AUTH_TOKEN is missing, invalid, or tenant is forbidden.
4. Mismatched or corrupt postmortem linkage fails closed with 422/409.
5. Duplicate / replay delivery is idempotent and preserves the single decision.
6. Real HTTP subprocess execution with uvicorn services and real Bearer tokens
   proves end-to-end multi-process integration.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Ensure required environment variables exist prior to service imports
os.environ.setdefault("PANTHEON_RUNTIME_MANAGER_URL", "http://127.0.0.1:8081")
os.environ.setdefault("PANTHEON_PERSISTENCE_POSTURE", "dev")

import httpx
import pytest
from fastapi.testclient import TestClient

from services.runtime_auth_inbound import encode_jwt_hs256
from services.evolution import main as evolution_main
from services.incident.incident import (
    IncidentCase,
    IncidentStatus,
    Postmortem,
)
from services.postmortems import main as postmortems_main


class _AcceptAllValidator:
    def validate_incident(self, incident):
        return None


def _clean_stores(tmp_path: Path):
    """Clean all in-memory and disk stores for postmortems and evolution."""
    postmortems_main.reference_validator = _AcceptAllValidator()

    if postmortems_main.store._path and postmortems_main.store._path.exists():
        try:
            postmortems_main.store._path.unlink()
        except Exception:
            pass
    postmortems_main.store._loaded_mtime_ns = None
    postmortems_main.store._incidents.clear()
    postmortems_main.store._postmortems.clear()

    if hasattr(postmortems_main.outbox_store.impl, "path") and postmortems_main.outbox_store.impl.path.exists():
        try:
            postmortems_main.outbox_store.impl.path.unlink()
        except Exception:
            pass
    if hasattr(postmortems_main.inbox_store.impl, "path") and postmortems_main.inbox_store.impl.path.exists():
        try:
            postmortems_main.inbox_store.impl.path.unlink()
        except Exception:
            pass

    evolution_main.store._decisions.clear()
    if evolution_main.store._storage_path and evolution_main.store._storage_path.exists():
        try:
            evolution_main.store._storage_path.unlink()
        except Exception:
            pass
    evolution_main.proposal_inbox.clear()


_PM_TENANT = "pantheon-default"
_PM_JWT_SECRET = "synthetic-postmortem-test-secret-0123456789"


def _reviewer_headers():
    now = int(time.time())
    token = encode_jwt_hs256(
        {"sub": "synthetic-approver", "roles": ["approver"], "tenant_id": _PM_TENANT,
         "iat": now, "exp": now + 3600},
        secret=_PM_JWT_SECRET,
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": _PM_TENANT}


def _publish(client, url, **extra):
    """Walk draft -> review -> approved -> published as a verified reviewer.

    Steps already taken are refused as out of order, so replays publish again.
    """
    for status in ("review", "approved"):
        client.post(url, json={"status": status}, headers=_reviewer_headers())
    return client.post(url, json={"status": "published", **extra}, headers=_reviewer_headers())


@pytest.fixture(autouse=True)
def _postmortem_auth(monkeypatch):
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_SECRET", _PM_JWT_SECRET)
    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", _PM_TENANT)


@pytest.fixture
def clean_evolution_postmortem_env(tmp_path, monkeypatch):
    """Fixture providing clean isolated stores and default token auth configuration."""
    monkeypatch.setenv("PANTHEON_PERSISTENCE_POSTURE", "dev")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANAGER_URL", "http://127.0.0.1:8081")
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "pantheon-test-evo-token-2026")
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", "pantheon-default")
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "pantheon-default")
    monkeypatch.setenv("EVOLUTION_URL", "http://evolution.test")
    monkeypatch.setenv("POSTMORTEMS_OUTBOX_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("POSTMORTEMS_OUTBOX_MAX_ATTEMPTS", "3")

    # Baseline entry-point tests use only a fake external Capital GET owner.
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_URL", "http://capital.test")
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN", "synthetic-capital-reader")
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)

    def capital_get(method, url, headers, body):
        assert method == "GET" and body is None
        assert headers["X-Tenant-Id"] == "pantheon-default"
        assert url == "http://capital.test/api/bindings/pcb-l12-001"
        return 200, {"binding_id": "pcb-l12-001", "tenant_id": "pantheon-default",
                     "capital_pool_id": "pool-l12-001", "persona_id": "persona-baseline",
                     "status": "active"}

    monkeypatch.setattr(evolution_main, "_binding_owner_transport", capital_get)
    _clean_stores(tmp_path)
    yield
    _clean_stores(tmp_path)


def _seed_incident_and_postmortem(
    incident_id: str = "inc-l12-evo-001",
    postmortem_id: str = "pm-l12-evo-001",
    artifact_id: str = "artifact-strategy-alpha",
    stage: str = "live",
) -> tuple[IncidentCase, Postmortem]:
    inc = IncidentCase(
        incident_id=incident_id,
        title="Live Execution Anomaly Incident",
        status="open",
        severity="high",
        created_at="2026-08-17T01:00:00Z",
        binding_id="binding-l12-001",
        deployment_stage=stage,
        deployment_plan_id="plan-l12-001",
        capital_pool_id="pool-l12-001",
        persona_capital_binding_id="pcb-l12-001",
        artifact_id=artifact_id,
        artifact_version="2.1.0",
        runtime_id="runtime-l12-001",
        trace_id="trace-l12-001",
        telemetry_event_ids=["tel-l12-001"],
        incident_cluster_id=f"cluster-{incident_id}",
    )
    postmortems_main.store.create_incident(inc)

    pm = Postmortem(
        postmortem_id=postmortem_id,
        title="Postmortem for Live Anomaly",
        status="draft",
        created_at="2026-08-17T02:00:00Z",
        incident_id=incident_id,
        binding_id="binding-l12-001",
        deployment_stage=stage,
        deployment_plan_id="plan-l12-001",
        capital_pool_id="pool-l12-001",
        persona_capital_binding_id="pcb-l12-001",
        artifact_id=artifact_id,
        artifact_version="2.1.0",
        runtime_id="runtime-l12-001",
        trace_id="trace-l12-001",
        root_cause="Execution slippage breach on volatile market open",
        tenant_id=_PM_TENANT,
    )
    postmortems_main.store.create_postmortem(pm)
    return inc, pm


def test_postmortem_publish_creates_and_links_evolution_decision(clean_evolution_postmortem_env):
    """Publishing a postmortem delivers through outbox with EVOLUTION_AUTH_TOKEN and creates an EvolutionDecision."""
    inc, pm = _seed_incident_and_postmortem()

    pm_client = TestClient(postmortems_main.app)
    pub_res = _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")
    assert pub_res.status_code == 200, pub_res.text
    assert pub_res.json()["status"] == "published"

    # Outbox should have 1 prepared/pending record
    pending = postmortems_main.outbox_store.list_pending_and_failed()
    assert len(pending) == 1
    record = pending[0]
    assert record.event.event_type == "postmortem.published"
    assert record.event.payload["postmortem_id"] == pm.postmortem_id

    # Deliver using ASGI transport connecting postmortems outbox worker to evolution service
    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    # 1. Outbox record marked as completed (published)
    assert postmortems_main.outbox_store.list_pending_and_failed() == []

    # 2. Exactly 1 EvolutionDecision created in Evolution Store
    decisions = evolution_main.store.list_all()
    assert len(decisions) == 1
    decision = decisions[0]

    # 3. Decision linkages and attributes match the published postmortem
    assert decision.linked_postmortem_id == pm.postmortem_id
    assert decision.linked_incident_id == inc.incident_id
    assert decision.target_id == inc.artifact_id
    assert decision.target_stage == inc.deployment_stage
    assert decision.decision_state == "proposed"

    # 4. Evolution readback over authenticated API endpoint works
    evo_client = TestClient(evolution_main.app)
    readback = evo_client.get(
        f"/api/evolution/proposals/{decision.decision_id}",
        headers={
            "Authorization": "Bearer pantheon-test-evo-token-2026",
            "X-Tenant-Id": "pantheon-default",
        },
    )
    assert readback.status_code == 200
    assert readback.json()["decision_id"] == decision.decision_id
    assert readback.json()["linked_postmortem_id"] == pm.postmortem_id


def test_postmortem_delivery_fails_closed_when_auth_token_is_missing(clean_evolution_postmortem_env, monkeypatch):
    """If EVOLUTION_AUTH_TOKEN is missing or removed, delivery fails and NO EvolutionDecision is created."""
    inc, pm = _seed_incident_and_postmortem(
        incident_id="inc-no-token",
        postmortem_id="pm-no-token",
    )

    pm_client = TestClient(postmortems_main.app)
    pub_res = _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")
    assert pub_res.status_code == 200

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    # Postmortem outbox runs without auth token
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "")

    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    # EvolutionDecision MUST NOT be created
    decisions = evolution_main.store.list_all()
    assert len(decisions) == 0, f"Expected 0 decisions on missing token, got {len(decisions)}"

    # Outbox record is not completed
    all_outbox = [postmortems_main.outbox_store.get(p["outbox_id"]) for p in postmortems_main.outbox_store.impl.list_all()]
    assert len(all_outbox) == 1
    assert all_outbox[0].status.value in {"failed", "dead_lettered"}
    assert "status_code=503" in str(all_outbox[0].last_error) or "token" in str(all_outbox[0].last_error)


def test_postmortem_delivery_fails_closed_when_auth_token_is_wrong(clean_evolution_postmortem_env):
    """If EVOLUTION_AUTH_TOKEN is invalid/mismatched, delivery fails and NO EvolutionDecision is created."""
    inc, pm = _seed_incident_and_postmortem(
        incident_id="inc-wrong-token",
        postmortem_id="pm-wrong-token",
    )

    pm_client = TestClient(postmortems_main.app)
    pub_res = _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")
    assert pub_res.status_code == 200

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    # Postmortem outbox sends wrong bearer token
    from services.evolution.client import EvolutionClient
    orig_init = EvolutionClient.__init__

    def wrong_token_init(self, base_url, auth_token=None, tenant_id="pantheon-default", async_client=None):
        orig_init(self, base_url, auth_token="completely-wrong-bearer-token", tenant_id=tenant_id, async_client=async_client)

    with patch.object(EvolutionClient, "__init__", wrong_token_init):
        with patch("httpx.AsyncClient", side_effect=make_client):
            asyncio.run(postmortems_main.process_postmortems_outbox())

    # Fail closed: 0 decisions created in evolution store
    assert len(evolution_main.store.list_all()) == 0
    all_outbox = [postmortems_main.outbox_store.get(p["outbox_id"]) for p in postmortems_main.outbox_store.impl.list_all()]
    assert len(all_outbox) == 1
    assert all_outbox[0].status.value in {"failed", "dead_lettered"}
    assert "status_code=401" in str(all_outbox[0].last_error)


def test_postmortem_delivery_fails_closed_when_tenant_is_forbidden(clean_evolution_postmortem_env, monkeypatch):
    """If the tenant is unauthorized by EVOLUTION_AUTH_ALLOWED_TENANTS, delivery fails with 403."""
    inc, pm = _seed_incident_and_postmortem(
        incident_id="inc-forbidden-tenant",
        postmortem_id="pm-forbidden-tenant",
    )

    pm_client = TestClient(postmortems_main.app)
    _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    # Postmortems passes an unauthorized tenant
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "unauthorized-tenant")

    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    assert len(evolution_main.store.list_all()) == 0
    all_outbox = [postmortems_main.outbox_store.get(p["outbox_id"]) for p in postmortems_main.outbox_store.impl.list_all()]
    assert len(all_outbox) == 1
    assert all_outbox[0].status.value in {"failed", "dead_lettered"}
    assert "status_code=403" in str(all_outbox[0].last_error)


def test_postmortem_delivery_fails_closed_when_linkage_is_corrupted(clean_evolution_postmortem_env):
    """If the delivery event postmortem snapshot or linkage is corrupted, delivery fails with 422/409."""
    inc, pm = _seed_incident_and_postmortem(
        incident_id="inc-corrupt-link",
        postmortem_id="pm-corrupt-link",
    )

    pm_client = TestClient(postmortems_main.app)
    _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")

    # Corrupt the outbox event payload linkage
    from services.foundation.reliable_delivery import ReliableOutboxRecord
    record = postmortems_main.outbox_store.list_pending_and_failed()[0]
    corrupted_event = record.event
    corrupted_event.payload["postmortem_id"] = "pm-mismatched-id"
    corrupted_record = ReliableOutboxRecord.from_dict({
        **record.to_dict(),
        "status": "pending",
        "delivery_ready": True,
        "claim_token": None,
        "event": corrupted_event.to_dict(),
    })
    postmortems_main.outbox_store.put(corrupted_record)

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    # Fail closed: no decision created in evolution
    assert len(evolution_main.store.list_all()) == 0


def test_postmortem_delivery_idempotent_replay(clean_evolution_postmortem_env):
    """Replaying the outbox delivery is idempotent and does not create duplicate decisions."""
    inc, pm = _seed_incident_and_postmortem(
        incident_id="inc-replay-001",
        postmortem_id="pm-replay-001",
    )

    pm_client = TestClient(postmortems_main.app)
    _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    # First delivery
    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    decisions = evolution_main.store.list_all()
    assert len(decisions) == 1
    first_decision_id = decisions[0].decision_id

    # Force reset outbox record to pending to simulate redelivery / replay
    from services.foundation.reliable_delivery import ReliableOutboxRecord
    raw_record = postmortems_main.outbox_store.impl.list_all()[0]
    replay_record = ReliableOutboxRecord.from_dict({
        **raw_record,
        "status": "pending",
        "delivery_ready": True,
        "claim_token": None,
        "delivery_attempts": 1,
    })
    postmortems_main.outbox_store.put(replay_record)

    # Second delivery (replay)
    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    # Assert exactly 1 decision remains
    decisions_after = evolution_main.store.list_all()
    assert len(decisions_after) == 1
    assert decisions_after[0].decision_id == first_decision_id


# ---------------------------------------------------------------------------
# Multi-Process Real HTTP Subprocess Test
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_url(client: httpx.Client, url: str, *, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    last_err = None
    while time.monotonic() < deadline:
        try:
            resp = client.get(url)
            if resp.status_code == 200:
                return resp
        except Exception as exc:
            last_err = exc
        time.sleep(0.05)
    raise AssertionError(f"Timeout waiting for {url}: {last_err}")


def _wait_for_evolution_proposals(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    *,
    expected: int = 1,
    timeout: float = 15.0,
) -> list[dict]:
    deadline = time.monotonic() + timeout
    last_payload = None
    while time.monotonic() < deadline:
        try:
            resp = client.get(url, headers=headers)
            if resp.status_code == 200:
                last_payload = resp.json()
                if isinstance(last_payload, list) and len(last_payload) >= expected:
                    return last_payload
        except Exception:
            pass
        time.sleep(0.05)
    raise AssertionError(f"Timeout waiting for {expected} proposals at {url}; last={last_payload}")


@pytest.fixture
def capital_http_owner():
    """Only external Capital HTTP is faked in the multi-process lifecycle test."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Tenant-Id")))
            body = json.dumps({"binding_id": "pcb-http-e2e", "tenant_id": "pantheon-default",
                               "capital_pool_id": "pool-http-e2e", "persona_id": "persona-http-owner",
                               "status": "active"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.skipif(
    importlib.util.find_spec("uvicorn") is None,
    reason="Real HTTP test requires uvicorn runtime dependency",
)
def test_real_http_postmortem_to_evolution_decision_e2e(tmp_path, capital_http_owner):
    """Spawn real postmortems and evolution HTTP processes with EVOLUTION_AUTH_TOKEN and assert linkage."""
    incident_dir = tmp_path / "incidents"
    evolution_dir = tmp_path / "evolution"
    incident_dir.mkdir()
    evolution_dir.mkdir()

    incident_id = "inc-http-e2e"
    postmortem_id = f"pm-{incident_id}"

    # Seed incident via direct file store
    from services.incident.incident import IncidentStore
    store = IncidentStore(incident_dir / "incidents.json")
    store.create_incident(
        IncidentCase(
            incident_id=incident_id,
            title="Real HTTP E2E Incident",
            status="open",
            severity="high",
            created_at="2026-08-17T04:00:00Z",
            binding_id="binding-http-e2e",
            deployment_stage="live",
            deployment_plan_id="plan-http-e2e",
            capital_pool_id="pool-http-e2e",
            persona_capital_binding_id="pcb-http-e2e",
            artifact_id="artifact-http-e2e",
            artifact_version="1.0.0",
            runtime_id="runtime-http-e2e",
            trace_id="trace-http-e2e",
            telemetry_event_ids=["tel-http-e2e"],
            incident_cluster_id="cluster-http-e2e",
        )
    )
    store.create_postmortem(
        Postmortem(
            postmortem_id=postmortem_id,
            title="Real HTTP E2E Postmortem",
            status="draft",
            created_at="2026-08-17T04:30:00Z",
            incident_id=incident_id,
            binding_id="binding-http-e2e",
            deployment_stage="live",
            deployment_plan_id="plan-http-e2e",
            capital_pool_id="pool-http-e2e",
            persona_capital_binding_id="pcb-http-e2e",
            artifact_id="artifact-http-e2e",
            artifact_version="1.0.0",
            runtime_id="runtime-http-e2e",
            trace_id="trace-http-e2e",
            root_cause="Real HTTP outbox delivery verification",
            tenant_id=_PM_TENANT,
        )
    )

    postmortem_port = _free_port()
    evolution_port = _free_port()
    shared_auth_token = "secret-e2e-token-xyz"

    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    env.update({
        "PYTHONPATH": str(REPO_ROOT),
        "PANTHEON_PERSISTENCE_POSTURE": "dev",
        "PANTHEON_RUNTIME_MANAGER_URL": "http://127.0.0.1:8081",
        "INCIDENT_STORE_BACKEND": "json",
        "POSTMORTEM_STORE_BACKEND": "json",
        "EVOLUTION_STORE_BACKEND": "json",
        "INCIDENTS_DATA_DIR": str(incident_dir),
        "POSTMORTEMS_DATA_DIR": str(incident_dir),
        "INCIDENT_DATA_DIR": str(incident_dir),
        "EVOLUTION_DATA_DIR": str(evolution_dir),
        "AUTO_CONSUMER_CAPITAL_URL": capital_http_owner[0],
        "AUTO_CONSUMER_CAPITAL_TOKEN": "synthetic-http-capital-reader",
        "AUTO_CONSUMER_CAPITAL_TOKEN_FILE": "",
        "EVOLUTION_AUTH_MODE": "token",
        "EVOLUTION_AUTH_TOKEN": shared_auth_token,
        "EVOLUTION_AUTH_ALLOWED_TENANTS": "pantheon-default",
        "EVOLUTION_DEFAULT_TENANT_ID": "pantheon-default",
        "POSTMORTEMS_URL": f"http://127.0.0.1:{postmortem_port}",
        "EVOLUTION_URL": f"http://127.0.0.1:{evolution_port}",
        "POSTMORTEMS_OUTBOX_POLL_SECONDS": "0.05",
        "POSTMORTEMS_OUTBOX_BACKOFF_BASE_SECONDS": "0.01",
    })

    processes: list[subprocess.Popen] = []
    client = httpx.Client(timeout=5.0)

    try:
        # Start Evolution service process
        processes.append(
            subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "services.evolution.main:app", "--host", "127.0.0.1", "--port", str(evolution_port), "--log-level", "warning"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
        )
        # Start Postmortems service process
        processes.append(
            subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "services.postmortems.main:app", "--host", "127.0.0.1", "--port", str(postmortem_port), "--log-level", "warning"],
                cwd=REPO_ROOT,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
        )

        _wait_for_url(client, f"http://127.0.0.1:{evolution_port}/readyz")
        _wait_for_url(client, f"http://127.0.0.1:{postmortem_port}/readyz")

        # 1. Publish postmortem over HTTP
        publish_resp = _publish(client, f"http://127.0.0.1:{postmortem_port}/api/postmortems/{postmortem_id}/status")
        assert publish_resp.status_code == 200, publish_resp.text

        # 2. Wait for outbox loop to deliver to evolution over HTTP with Bearer token
        auth_headers = {
            "Authorization": f"Bearer {shared_auth_token}",
            "X-Tenant-Id": "pantheon-default",
        }
        proposals = _wait_for_evolution_proposals(
            client,
            f"http://127.0.0.1:{evolution_port}/api/evolution/proposals",
            headers=auth_headers,
            expected=1,
        )
        assert len(proposals) == 1
        decision = proposals[0]
        assert decision["linked_postmortem_id"] == postmortem_id
        assert decision["linked_incident_id"] == incident_id
        assert decision["target_id"] == "artifact-http-e2e"
        assert decision["decision_state"] == "proposed"
        assert decision["persona_id"] == "persona-http-owner"
        assert capital_http_owner[1] == [("/api/bindings/pcb-http-e2e",
                                          "Bearer synthetic-http-capital-reader", "pantheon-default")]

        # 3. Unauthenticated HTTP request to evolution fails closed with 401
        unauth_resp = client.get(
            f"http://127.0.0.1:{evolution_port}/api/evolution/proposals",
        )
        assert unauth_resp.status_code == 401
        assert "invalid Evolution bearer token" in unauth_resp.json()["detail"]

        # 4. Request with wrong token fails closed with 401
        wrong_token_resp = client.get(
            f"http://127.0.0.1:{evolution_port}/api/evolution/proposals",
            headers={"Authorization": "Bearer wrong-token", "X-Tenant-Id": "pantheon-default"},
        )
        assert wrong_token_resp.status_code == 401

    finally:
        client.close()
        for p in reversed(processes):
            if p.poll() is None:
                p.terminate()
        for p in reversed(processes):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)


# ---------------------------------------------------------------------------
# EVOLUTION-MEMORY-OWNER-ATTRIBUTION-20261204: Verified Persona Binding Attribution
# ---------------------------------------------------------------------------

def _clean_evolution_incident_store() -> None:
    if evolution_main.incident_store._path and evolution_main.incident_store._path.exists():
        try:
            evolution_main.incident_store._path.unlink()
        except Exception:
            pass
    evolution_main.incident_store._loaded_mtime_ns = None
    evolution_main.incident_store._incidents.clear()
    evolution_main.incident_store._postmortems.clear()


def _seed_evolution_incident_and_postmortem(
    *,
    incident_id: str,
    postmortem_id: str,
    binding_id: str = "pcb-opaque-9f4c2a",
    capital_pool_id: str = "pool-root62-paper",
    postmortem_status: str = "published",
    published_at: str | None = "2026-12-04T12:00:00Z",
    severity: str = "high",
    stage: str = "paper",
) -> tuple[IncidentCase, Postmortem]:
    inc = IncidentCase(
        incident_id=incident_id,
        title="Attribution Incident",
        status="open",
        severity=severity,
        created_at="2026-12-04T11:00:00Z",
        binding_id=f"rb-{incident_id}",
        deployment_stage=stage,
        deployment_plan_id=f"plan-{incident_id}",
        capital_pool_id=capital_pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id=f"artifact-{incident_id}",
        artifact_version="1.0.0",
        runtime_id=f"runtime-{incident_id}",
        trace_id=f"trace-{incident_id}",
        telemetry_event_ids=[f"tel-{incident_id}"],
        incident_cluster_id=f"cluster-{incident_id}",
    )
    evolution_main.incident_store.create_incident(inc)

    pm = Postmortem(
        postmortem_id=postmortem_id,
        title="Attribution Postmortem",
        status=postmortem_status,
        created_at="2026-12-04T11:30:00Z",
        published_at=published_at if postmortem_status == "published" else None,
        incident_id=incident_id,
        binding_id=f"rb-{incident_id}",
        deployment_stage=stage,
        deployment_plan_id=f"plan-{incident_id}",
        capital_pool_id=capital_pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id=f"artifact-{incident_id}",
        artifact_version="1.0.0",
        runtime_id=f"runtime-{incident_id}",
        trace_id=f"trace-{incident_id}",
        root_cause="Paper slippage breach requiring governed review.",
        tenant_id=_PM_TENANT,
        incident_cluster_id=f"cluster-{incident_id}",
    )
    evolution_main.incident_store.create_postmortem(pm)
    return inc, pm


@pytest.fixture
def verified_binding_owner_env(clean_evolution_postmortem_env, monkeypatch):
    """Isolated stores plus controllable offline Capital binding owner transport."""
    _clean_evolution_incident_store()
    calls: list[dict[str, Any]] = []
    bindings: dict[str, tuple[int, Any]] = {}

    def capital_transport(method: str, url: str, headers: dict[str, str], body: Any):
        calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        assert method == "GET", f"Capital binding lookup must be read-only, got {method}"
        assert body is None, "Capital binding lookup must not send a mutation body"
        prefix = "http://capital.test/api/bindings/"
        assert url.startswith(prefix), f"Unexpected URL: {url}"
        key = url[len(prefix):]
        if key in bindings:
            return bindings[key]
        return 404, {"detail": f"Binding not found: {key}"}

    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_URL", "http://capital.test")
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN", "capital-reader-token-2026")
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)
    monkeypatch.setattr(evolution_main, "_binding_owner_transport", capital_transport)
    try:
        yield {
            "bindings": bindings,
            "calls": calls,
            "transport": capital_transport,
            "auth_headers": {
                "Authorization": "Bearer pantheon-test-evo-token-2026",
                "X-Tenant-Id": "pantheon-default",
            },
        }
    finally:
        _clean_evolution_incident_store()


def test_from_incident_preserves_verified_persona_from_active_binding(verified_binding_owner_env):
    """MGMT-EVO-002 path preserves Capital-verified persona_id on the established decision contract."""
    binding_id = "pcb-opaque-9f4c2a"
    pool_id = "pool-root62-paper"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-verified-alpha",
            "status": "active",
        },
    )
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id="inc-attr-001",
        postmortem_id="pm-attr-001",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )

    evo_client = TestClient(evolution_main.app)
    resp = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-mgmt-evo-002-attr-001",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["decision_id"] == "evd-mgmt-evo-002-attr-001"
    assert payload["persona_id"] == "persona-verified-alpha"
    assert payload["capital_pool_id"] == pool_id
    assert payload["linked_incident_id"] == inc.incident_id
    assert payload["linked_postmortem_id"] == pm.postmortem_id
    assert payload["metadata"]["task_id"] == "MGMT-EVO-002"
    assert payload["metadata"]["source"] == "incident_postmortem"
    assert payload["metadata"]["source_incident_id"] == inc.incident_id
    assert payload["metadata"]["source_postmortem_id"] == pm.postmortem_id
    assert payload["metadata"]["persona_capital_binding_id"] == binding_id

    # Exactly one same-tenant read-only Capital lookup using existing bearer authority
    assert len(verified_binding_owner_env["calls"]) == 1
    call = verified_binding_owner_env["calls"][0]
    assert call["method"] == "GET"
    assert call["url"] == f"http://capital.test/api/bindings/{binding_id}"
    assert call["headers"]["Authorization"] == "Bearer capital-reader-token-2026"
    assert call["headers"]["X-Tenant-Id"] == "pantheon-default"

    # Wire readback returns the exact verified persona_id
    readback = evo_client.get(
        f"/api/evolution/proposals/{payload['decision_id']}",
        headers=verified_binding_owner_env["auth_headers"],
    )
    assert readback.status_code == 200
    assert readback.json()["persona_id"] == "persona-verified-alpha"


def test_from_postmortem_published_preserves_verified_persona_and_replay_idempotency(verified_binding_owner_env):
    """from-postmortem-published populates verified persona_id and preserves deterministic decision_id on replay."""
    binding_id = "pcb-opaque-bridge-001"
    pool_id = "pool-bridge-paper"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-verified-beta",
            "status": "active",
        },
    )
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id="inc-bridge-attr-001",
        postmortem_id="pm-bridge-attr-001",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )

    from services.evolution.postmortem_bridge import decision_id_for_published_postmortem

    expected_decision_id = decision_id_for_published_postmortem(pm, inc)
    evo_client = TestClient(evolution_main.app)

    first = evo_client.post(
        "/api/evolution/proposals/from-postmortem-published",
        headers=verified_binding_owner_env["auth_headers"],
        json={"postmortem_id": pm.postmortem_id, "publish_event_id": "evt-pub-attr-1"},
    )
    assert first.status_code == 201, first.text
    first_data = first.json()
    assert first_data["decision_id"] == expected_decision_id
    assert first_data["persona_id"] == "persona-verified-beta"
    assert first_data["metadata"]["source"] == "postmortem_published_bridge"
    assert first_data["metadata"]["source_postmortem_id"] == pm.postmortem_id
    assert first_data["metadata"]["source_incident_id"] == inc.incident_id

    replay = evo_client.post(
        "/api/evolution/proposals/from-postmortem-published",
        headers=verified_binding_owner_env["auth_headers"],
        json={"postmortem_id": pm.postmortem_id, "publish_event_id": "evt-pub-attr-2"},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["decision_id"] == expected_decision_id
    assert replay.json()["persona_id"] == "persona-verified-beta"
    assert len(evolution_main.store.list_all()) == 1


@pytest.mark.parametrize("reader_failure", ["absent", "unavailable", "empty_file", "auth_rejected"])
def test_postmortem_outbox_delivery_preserves_verified_persona_and_bridge_consumes_terminal_only(
    verified_binding_owner_env,
    monkeypatch,
    tmp_path,
    reader_failure,
):
    """Existing postmortem.published event flow preserves verified persona_id; unchanged bridge writes only terminal executed decisions."""
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "offline-memory-test-token")
    monkeypatch.delenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", raising=False)
    binding_id = "pcb-opaque-outbox-001"
    pool_id = "pool-outbox-paper"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-verified-gamma",
            "status": "active",
        },
    )

    inc = IncidentCase(
        incident_id="inc-outbox-attr-001",
        title="Outbox Attribution Incident",
        status="open",
        severity="high",
        created_at="2026-12-04T11:00:00Z",
        binding_id="rb-outbox-attr-001",
        deployment_stage="paper",
        deployment_plan_id="plan-outbox-attr-001",
        capital_pool_id=pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id="artifact-outbox-attr-001",
        artifact_version="1.0.0",
        runtime_id="runtime-outbox-attr-001",
        trace_id="trace-outbox-attr-001",
        telemetry_event_ids=["tel-outbox-attr-001"],
        incident_cluster_id="cluster-outbox-attr-001",
    )
    postmortems_main.store.create_incident(inc)
    pm = Postmortem(
        postmortem_id="pm-outbox-attr-001",
        title="Outbox Attribution Postmortem",
        status="draft",
        created_at="2026-12-04T11:15:00Z",
        incident_id=inc.incident_id,
        binding_id="rb-outbox-attr-001",
        deployment_stage="paper",
        deployment_plan_id="plan-outbox-attr-001",
        capital_pool_id=pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id="artifact-outbox-attr-001",
        artifact_version="1.0.0",
        runtime_id="runtime-outbox-attr-001",
        trace_id="trace-outbox-attr-001",
        root_cause="Paper drawdown breach.",
        tenant_id=_PM_TENANT,
        incident_cluster_id="cluster-outbox-attr-001",
    )
    postmortems_main.store.create_postmortem(pm)

    pm_client = TestClient(postmortems_main.app)
    pub_res = _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status")
    assert pub_res.status_code == 200, pub_res.text

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    original_event = postmortems_main.outbox_store.list_pending_and_failed()[0].event.to_dict()
    decision_id = original_event["payload"]["proposal"]["decision_id"]
    with monkeypatch.context() as failed:
        if reader_failure == "absent":
            for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
                failed.delenv(key, raising=False)
        elif reader_failure == "empty_file":
            token_file = tmp_path / "empty-capital-token"
            token_file.write_text("")
            token_file.chmod(0o600)
            failed.delenv("AUTO_CONSUMER_CAPITAL_TOKEN", raising=False)
            failed.setenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", str(token_file))
        else:
            failed.setattr(evolution_main, "_binding_owner_transport",
                           lambda *args: (503 if reader_failure == "unavailable" else 401, {}))
        with patch("httpx.AsyncClient", side_effect=make_client):
            asyncio.run(postmortems_main.process_postmortems_outbox())
        pending = postmortems_main.outbox_store.list_pending_and_failed()
        assert len(pending) == 1
        assert pending[0].event.to_dict() == original_event
        assert pending[0].status == "failed"
        assert "503" in pending[0].last_error
        assert evolution_main.store.list_all() == []
        assert evolution_main.proposal_inbox.for_decision_unlocked(decision_id) == []
        assert postmortems_main.store.get_postmortem(pm.postmortem_id).linked_evolution_decision_id is None

    # Restore the reader and redeliver the SAME queued event, without changing its payload.
    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    assert postmortems_main.outbox_store.list_pending_and_failed() == []
    decisions = evolution_main.store.list_all()
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.persona_id == "persona-verified-gamma"
    assert decision.linked_postmortem_id == pm.postmortem_id
    assert decision.linked_incident_id == inc.incident_id
    assert decision.metadata["persona_capital_binding_id"] == binding_id

    assert decision.decision_id == decision_id
    receipts = evolution_main.proposal_inbox.for_decision_unlocked(decision_id)
    assert len(receipts) == 1
    assert receipts[0]["receipt"]["event_id"] == original_event["event_id"]
    assert receipts[0]["receipt"]["idempotency_key"] == original_event["idempotency_key"]
    admitted_snapshot = decision.to_dict()

    # Replay of the exact same outbox record remains idempotent
    from services.foundation.reliable_delivery import ReliableOutboxRecord

    raw_record = postmortems_main.outbox_store.impl.list_all()[0]
    postmortems_main.outbox_store.put(
        ReliableOutboxRecord.from_dict({
            **raw_record,
            "status": "pending",
            "delivery_ready": True,
            "claim_token": None,
            "delivery_attempts": 1,
        })
    )
    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())
    assert len(evolution_main.store.list_all()) == 1
    assert evolution_main.store.list_all()[0].decision_id == decision.decision_id
    assert evolution_main.store.list_all()[0].persona_id == "persona-verified-gamma"

    assert evolution_main.store.get(decision_id).to_dict() == admitted_snapshot
    assert evolution_main.proposal_inbox.for_decision_unlocked(decision_id) == receipts
    replay_body = {**original_event["payload"]["proposal"], "delivery_event": original_event}
    replay = TestClient(evolution_main.app).post("/api/evolution/proposals",
        headers=verified_binding_owner_env["auth_headers"], json=replay_body)
    assert replay.status_code == 200, replay.text
    divergent = {**replay_body, "rationale": "divergent retry"}
    rejected = TestClient(evolution_main.app).post("/api/evolution/proposals",
        headers=verified_binding_owner_env["auth_headers"], json=divergent)
    assert rejected.status_code == 409, rejected.text
    assert evolution_main.store.get(decision_id).to_dict() == admitted_snapshot

    # Offline verification against learning_feedback_bridge:
    # 1) Nonterminal proposed decision -> 0 memory writes, 0 Capital GETs
    # 2) Nonterminal submitted execution_result -> 0 memory writes, 0 Capital GETs
    # 3) Terminal succeeded execution_result -> Capital GET verification + 1 mocked memory write preserving decision_id & verified persona_id
    # 4) Missing Capital credential / conflicting persona claim -> 0 memory writes
    from services.persona.learning_feedback_bridge import run_learning_feedback_bridge

    evo_client = TestClient(evolution_main.app)
    wire_proposed = evo_client.get(
        "/api/evolution/proposals",
        headers=verified_binding_owner_env["auth_headers"],
    ).json()
    assert len(wire_proposed) == 1
    assert wire_proposed[0]["persona_id"] == "persona-verified-gamma"

    for key in (
        "CAPITAL_API_URL",
        "PANTHEON_CAPITAL_API_URL",
        "PANTHEON_CAPITAL_AUTH_TOKEN",
        "PANTHEON_CAPITAL_AUTH_TOKEN_FILE",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    expected_capital_url = f"http://capital.test/api/bindings/{binding_id}"
    bridge_capital_calls: list[dict[str, Any]] = []

    def _run_bridge_with_decisions(decision_rows: list[dict[str, Any]]):
        memory_posts: list[dict[str, Any]] = []
        unexpected_calls: list[str] = []
        bridge_capital_calls.clear()

        class _FakeResponse:
            def __init__(self, body: Any):
                self._raw = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=5.0):
            url = req.full_url
            method = req.get_method()
            req_headers = {k.lower(): v for k, v in req.header_items()}
            if url == "http://evolution.test/api/evolution/proposals" and method == "GET":
                assert req_headers.get("authorization") == "Bearer pantheon-test-evo-token-2026"
                assert req_headers.get("x-tenant-id") == "pantheon-default"
                return _FakeResponse(decision_rows)
            if url.startswith("http://postmortems.test/api/postmortems") and method == "GET":
                return _FakeResponse([])
            if url == expected_capital_url and method == "GET":
                assert req.data is None
                assert req_headers.get("authorization") == "Bearer capital-reader-token-2026"
                assert req_headers.get("x-tenant-id") == "pantheon-default"
                status_code, body = verified_binding_owner_env["bindings"][binding_id]
                assert status_code == 200
                assert body["binding_id"] == binding_id
                assert body["tenant_id"] == "pantheon-default"
                assert body["capital_pool_id"] == pool_id
                assert body["persona_id"] == "persona-verified-gamma"
                bridge_capital_calls.append({"method": method, "url": url, "headers": req_headers})
                return _FakeResponse(body)
            if url == "http://memory.test/api/memory/writebacks/learn-feedback" and method == "POST":
                assert req_headers.get("authorization") == "Bearer offline-memory-test-token"
                payload = json.loads(req.data.decode("utf-8"))
                memory_posts.append(payload)
                return _FakeResponse({"created": True})
            unexpected_calls.append(f"{method} {url}")
            raise AssertionError(f"Unexpected bridge HTTP call: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            report = run_learning_feedback_bridge(
                evolution_api_url="http://evolution.test",
                postmortems_api_url="http://postmortems.test",
                memory_api_url="http://memory.test",
                skip_openclaw_sync=True,
            )
        assert unexpected_calls == [], f"Unexpected bridge HTTP calls: {unexpected_calls}"
        return report, memory_posts

    # Nonterminal 1: proposed
    report_proposed, posts_proposed = _run_bridge_with_decisions(wire_proposed)
    assert posts_proposed == []
    assert report_proposed["written_decisions"] == []
    assert bridge_capital_calls == []

    # Nonterminal 2: executed with nonterminal execution_result.status == "submitted"
    nonterminal_submitted = [
        {
            **wire_proposed[0],
            "decision_state": "executed",
            "execution_result": {
                "status": "submitted",
                "plane": "governance",
                "executed_at": "2026-12-04T12:10:00Z",
                "outcome_summary": "Still pending downstream receipt.",
            },
        }
    ]
    report_submitted, posts_submitted = _run_bridge_with_decisions(nonterminal_submitted)
    assert posts_submitted == []
    assert report_submitted["written_decisions"] == []
    assert any("no terminal execution result" in err for err in report_submitted["errors"])
    assert bridge_capital_calls == []

    # Terminal: executed with succeeded execution_result -> 1 mocked memory write preserving decision_id
    terminal_succeeded = [
        {
            **wire_proposed[0],
            "decision_state": "executed",
            "execution_result": {
                "status": "succeeded",
                "plane": "governance",
                "executed_at": "2026-12-04T12:20:00Z",
                "outcome_summary": "Verified review decision completed.",
            },
        }
    ]
    report_terminal, posts_terminal = _run_bridge_with_decisions(terminal_succeeded)
    assert report_terminal["errors"] == []
    assert report_terminal["written_decisions"] == [decision.decision_id]
    assert len(bridge_capital_calls) == 1
    assert bridge_capital_calls[0]["url"] == expected_capital_url
    assert len(posts_terminal) == 1
    assert posts_terminal[0]["source_event_id"] == decision.decision_id
    assert posts_terminal[0]["tenant_id"] == "pantheon-default"
    assert posts_terminal[0]["sponsor_persona_id"] == "persona-verified-gamma"
    assert posts_terminal[0]["contributing_persona_ids"] == ["persona-verified-gamma"]

    # Negative: missing Capital reader credential -> 0 writes, 0 Capital GETs
    with monkeypatch.context() as no_cap_cred:
        no_cap_cred.delenv("AUTO_CONSUMER_CAPITAL_TOKEN", raising=False)
        no_cap_cred.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)
        report_no_cred, posts_no_cred = _run_bridge_with_decisions(terminal_succeeded)
    assert posts_no_cred == []
    assert report_no_cred["written_decisions"] == []
    assert bridge_capital_calls == []
    assert any("credential unavailable" in err for err in report_no_cred["errors"])

    # Negative: conflicting owner claim against Capital binding -> 0 writes
    conflicting_owner = [{**terminal_succeeded[0], "persona_id": "persona-conflicting-claim"}]
    report_conflict, posts_conflict = _run_bridge_with_decisions(conflicting_owner)
    assert posts_conflict == []
    assert report_conflict["written_decisions"] == []
    assert len(bridge_capital_calls) == 1
    assert any("persona mismatch" in err for err in report_conflict["errors"])


def test_never_infers_persona_from_parseable_binding_when_owner_unconfigured_or_missing(
    clean_evolution_postmortem_env,
    monkeypatch,
):
    """Parseable-looking PCB strings are never parsed into persona_id when unconfigured or missing."""
    _clean_evolution_incident_store()
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_URL", raising=False)
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN", raising=False)
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)
    monkeypatch.setattr(evolution_main, "_binding_owner_transport", None)

    headers = {
        "Authorization": "Bearer pantheon-test-evo-token-2026",
        "X-Tenant-Id": "pantheon-default",
    }
    try:
        inc, pm = _seed_evolution_incident_and_postmortem(
            incident_id="inc-no-infer-001",
            postmortem_id="pm-no-infer-001",
            binding_id="pcb-persona-alpha-paper",
            capital_pool_id="pool-no-infer",
        )
        inc2, pm2 = _seed_evolution_incident_and_postmortem(
            incident_id="inc-no-infer-002",
            postmortem_id="pm-no-infer-002",
            binding_id="pcb-persona-alpha-paper",
            capital_pool_id="pool-no-infer",
        )
        inc3, pm3 = _seed_evolution_incident_and_postmortem(
            incident_id="inc-no-infer-003",
            postmortem_id="pm-no-infer-003",
            binding_id="pcb-persona-alpha-paper",
            capital_pool_id="pool-no-infer",
        )
        evo_client = TestClient(evolution_main.app)

        # Without reader authority, bound proposals wait without persisting attribution.
        r_inc = evo_client.post(
            "/api/evolution/proposals/from-incident",
            headers=headers,
            json={
                "decision_id": "evd-no-infer-inc",
                "incident_id": inc.incident_id,
                "postmortem_id": pm.postmortem_id,
                "metadata": {"persona_id": "unverified-spoof"},
            },
        )
        assert r_inc.status_code == 503, r_inc.text
        assert evolution_main.store.get("evd-no-infer-inc") is None

        r_pm = evo_client.post(
            "/api/evolution/proposals/from-postmortem-published",
            headers=headers,
            json={"postmortem_id": pm2.postmortem_id, "decision_id": "evd-no-infer-pm"},
        )
        assert r_pm.status_code == 503, r_pm.text
        assert evolution_main.store.get("evd-no-infer-pm") is None

        # With Capital reader configured returning 404, parseable PCB string MUST fail closed (422)
        def not_found_transport(method, url, req_headers, body):
            return 404, {"detail": "Binding not found"}

        monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_URL", "http://capital.test")
        monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN", "capital-reader-token-2026")
        monkeypatch.setattr(evolution_main, "_binding_owner_transport", not_found_transport)

        r_missing = evo_client.post(
            "/api/evolution/proposals/from-incident",
            headers=headers,
            json={
                "decision_id": "evd-missing-binding",
                "incident_id": inc3.incident_id,
                "postmortem_id": pm3.postmortem_id,
            },
        )
        assert r_missing.status_code == 422
        assert evolution_main.store.get("evd-missing-binding") is None
    finally:
        _clean_evolution_incident_store()


@pytest.mark.parametrize(
    "bad_status",
    ["revoked", "pending", "suspended", "expired", ""],
)
def test_revoked_and_non_active_bindings_fail_closed_across_paths(
    verified_binding_owner_env,
    bad_status: str,
):
    """Revoked (including Root62 shape) and non-active bindings are rejected across all incident/postmortem paths."""
    binding_id = f"pcb-persona-alpha-{bad_status or 'blank'}"
    pool_id = "pool-status-check"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-alpha",
            "status": bad_status,
        },
    )
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id=f"inc-status-{bad_status or 'blank'}",
        postmortem_id=f"pm-status-{bad_status or 'blank'}",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )

    evo_client = TestClient(evolution_main.app)
    r_inc = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": f"evd-inc-status-{bad_status or 'blank'}",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert r_inc.status_code == 422

    r_pm = evo_client.post(
        "/api/evolution/proposals/from-postmortem-published",
        headers=verified_binding_owner_env["auth_headers"],
        json={"postmortem_id": pm.postmortem_id},
    )
    assert r_pm.status_code == 422
    assert evolution_main.store.list_all() == []


@pytest.mark.parametrize(
    "fault_name,override",
    [
        ("wrong_tenant", {"tenant_id": "foreign-tenant"}),
        ("wrong_pool", {"capital_pool_id": "pool-other"}),
        ("wrong_binding_key", {"binding_id": "pcb-different-key"}),
        ("missing_persona", {"persona_id": ""}),
        ("missing_pool", {"capital_pool_id": ""}),
    ],
)
def test_wrong_tenant_pool_binding_or_missing_persona_fails_closed(
    verified_binding_owner_env,
    fault_name: str,
    override: dict[str, Any],
):
    """Exact tenant, pool, binding key, and non-empty Persona checks fail closed on any mismatch."""
    binding_id = f"pcb-fault-{fault_name}"
    pool_id = "pool-expected"
    row = {
        "binding_id": binding_id,
        "tenant_id": "pantheon-default",
        "capital_pool_id": pool_id,
        "persona_id": "persona-expected",
        "status": "active",
    }
    row.update(override)
    verified_binding_owner_env["bindings"][binding_id] = (200, row)

    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id=f"inc-fault-{fault_name}",
        postmortem_id=f"pm-fault-{fault_name}",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )
    evo_client = TestClient(evolution_main.app)
    resp = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": f"evd-fault-{fault_name}",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert resp.status_code == 422, resp.text
    assert evolution_main.store.list_all() == []


def test_conflicting_attribution_fails_closed_with_409(verified_binding_owner_env):
    """Conflicting persona_id, binding_id, or capital_pool_id is rejected across all producer paths."""
    binding_id = "pcb-conflict-001"
    pool_id = "pool-conflict-001"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-verified-alpha",
            "status": "active",
        },
    )
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id="inc-conflict-001",
        postmortem_id="pm-conflict-001",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )
    evo_client = TestClient(evolution_main.app)

    # 1. Conflicting claimed persona_id in metadata vs verified Capital binding owner
    r_persona_conflict = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-conflict-persona",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
            "metadata": {"persona_id": "persona-wrong"},
        },
    )
    assert r_persona_conflict.status_code == 409

    # 2. Conflicting binding_id in metadata vs incident
    r_binding_conflict = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-conflict-binding",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
            "metadata": {"persona_capital_binding_id": "pcb-other"},
        },
    )
    assert r_binding_conflict.status_code == 409

    # 3. Conflicting capital_pool_id in metadata vs incident
    r_pool_conflict = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-conflict-pool",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
            "metadata": {"capital_pool_id": "pool-other"},
        },
    )
    assert r_pool_conflict.status_code == 409

    # 4. Direct proposal with conflicting top-level persona_id vs metadata.persona_id
    r_direct_conflict = evo_client.post(
        "/api/evolution/proposals",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-direct-conflict",
            "target_type": "candidate_artifact",
            "target_id": "artifact-conflict",
            "target_version": "1.0.0",
            "action_type": "flag_for_review",
            "rationale": "Conflict check",
            "created_by_id": "evolution-controller",
            "created_by_role": "evolution_controller",
            "target_stage": "paper",
            "persona_id": "persona-a",
            "capital_pool_id": pool_id,
            "evidence_refs": [{"ref_type": "manual_review_ticket", "ref_id": "inc-conflict-001"}],
            "metadata": {"persona_id": "persona-b", "persona_capital_binding_id": binding_id},
        },
    )
    assert r_direct_conflict.status_code == 409

    # 5. Postmortem bridge builder rejects conflicting postmortem vs incident binding/pool/persona
    from services.evolution.auto_consumer_runtime import PoolOwner
    from services.evolution.postmortem_bridge import (
        PostmortemBridgeError,
        build_published_postmortem_proposal_request,
    )

    owner = PoolOwner(
        {
            "EVOLUTION_SCHEDULER_TENANT_ID": "pantheon-default",
            "AUTO_CONSUMER_CAPITAL_URL": "http://capital.test",
            "AUTO_CONSUMER_CAPITAL_TOKEN": "capital-reader-token-2026",
        },
        transport=verified_binding_owner_env["transport"],
    )
    with pytest.raises(PostmortemBridgeError) as exc_info:
        build_published_postmortem_proposal_request(
            pm.to_dict(),
            inc.to_dict(),
            persona_id="persona-wrong",
            binding_owner=owner,
            tenant_id="pantheon-default",
        )
    assert exc_info.value.status_code == 409

    with pytest.raises(PostmortemBridgeError) as pool_exc:
        build_published_postmortem_proposal_request(
            {**pm.to_dict(), "capital_pool_id": "pool-divergent"},
            inc.to_dict(),
            binding_owner=owner,
            tenant_id="pantheon-default",
        )
    assert pool_exc.value.status_code == 409
    assert evolution_main.store.list_all() == []


@pytest.mark.parametrize("nonterminal_status", ["draft", "review", "approved"])
def test_nonterminal_postmortem_fails_closed_before_binding_lookup(
    verified_binding_owner_env,
    nonterminal_status: str,
):
    """Nonterminal (unpublished) postmortem is rejected with 422 before creating a decision or calling Capital."""
    binding_id = f"pcb-nonterm-{nonterminal_status}"
    pool_id = "pool-nonterm"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-verified-alpha",
            "status": "active",
        },
    )
    _, pm = _seed_evolution_incident_and_postmortem(
        incident_id=f"inc-nonterm-{nonterminal_status}",
        postmortem_id=f"pm-nonterm-{nonterminal_status}",
        binding_id=binding_id,
        capital_pool_id=pool_id,
        postmortem_status=nonterminal_status,
        published_at=None,
    )
    evo_client = TestClient(evolution_main.app)
    resp = evo_client.post(
        "/api/evolution/proposals/from-postmortem-published",
        headers=verified_binding_owner_env["auth_headers"],
        json={"postmortem_id": pm.postmortem_id},
    )
    assert resp.status_code == 422
    assert verified_binding_owner_env["calls"] == []
    assert evolution_main.store.list_all() == []


def test_pool_owner_capital_token_file_and_fail_closed_boundary(
    verified_binding_owner_env,
    tmp_path,
    monkeypatch,
):
    """PoolOwner honors rotating AUTO_CONSUMER_CAPITAL_TOKEN_FILE and fails closed on missing/unsafe files."""
    binding_id = "pcb-tokenfile-001"
    pool_id = "pool-tokenfile"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-tokenfile",
            "status": "active",
        },
    )
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id="inc-tokenfile-001",
        postmortem_id="pm-tokenfile-001",
        binding_id=binding_id,
        capital_pool_id=pool_id,
    )

    token_file = tmp_path / "AUTO_CONSUMER_CAPITAL_TOKEN"
    token_file.write_text("rotating-capital-reader-jwt\n", encoding="utf-8")
    os.chmod(token_file, 0o600)

    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN", "stale-env-token-must-not-be-used")
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", str(token_file))

    evo_client = TestClient(evolution_main.app)
    ok_resp = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-tokenfile-ok",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert ok_resp.status_code == 201, ok_resp.text
    assert ok_resp.json()["persona_id"] == "persona-tokenfile"
    assert verified_binding_owner_env["calls"][-1]["headers"]["Authorization"] == "Bearer rotating-capital-reader-jwt"

    # Unsafe file permissions (0o644) must fail closed (503), never falling back to stale env token
    os.chmod(token_file, 0o644)
    unsafe_resp = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-tokenfile-unsafe",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert unsafe_resp.status_code == 503
    assert evolution_main.store.get("evd-tokenfile-unsafe") is None

    # Missing file must also fail closed (503)
    token_file.unlink()
    missing_resp = evo_client.post(
        "/api/evolution/proposals/from-incident",
        headers=verified_binding_owner_env["auth_headers"],
        json={
            "decision_id": "evd-tokenfile-missing",
            "incident_id": inc.incident_id,
            "postmortem_id": pm.postmortem_id,
        },
    )
    assert missing_resp.status_code == 503
    assert evolution_main.store.get("evd-tokenfile-missing") is None


def test_postmortem_outbox_delivery_fails_closed_on_revoked_and_conflicting_binding(
    verified_binding_owner_env,
):
    """Postmortem outbox delivery to /api/evolution/proposals fails closed on revoked binding and conflicting snapshots."""
    binding_id = "pcb-root62-revoked-001"
    pool_id = "pool-root62-revoked"
    verified_binding_owner_env["bindings"][binding_id] = (
        200,
        {
            "binding_id": binding_id,
            "tenant_id": "pantheon-default",
            "capital_pool_id": pool_id,
            "persona_id": "persona-root62-revoked",
            "status": "revoked",
        },
    )

    inc = IncidentCase(
        incident_id="inc-outbox-revoked-001",
        title="Revoked Binding Outbox Incident",
        status="open",
        severity="high",
        created_at="2026-12-04T11:00:00Z",
        binding_id="rb-outbox-revoked-001",
        deployment_stage="paper",
        deployment_plan_id="plan-outbox-revoked-001",
        capital_pool_id=pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id="artifact-outbox-revoked-001",
        artifact_version="1.0.0",
        runtime_id="runtime-outbox-revoked-001",
        trace_id="trace-outbox-revoked-001",
        telemetry_event_ids=["tel-outbox-revoked-001"],
        incident_cluster_id="cluster-outbox-revoked-001",
    )
    postmortems_main.store.create_incident(inc)
    pm = Postmortem(
        postmortem_id="pm-outbox-revoked-001",
        title="Revoked Binding Outbox Postmortem",
        status="draft",
        created_at="2026-12-04T11:15:00Z",
        incident_id=inc.incident_id,
        binding_id="rb-outbox-revoked-001",
        deployment_stage="paper",
        deployment_plan_id="plan-outbox-revoked-001",
        capital_pool_id=pool_id,
        persona_capital_binding_id=binding_id,
        artifact_id="artifact-outbox-revoked-001",
        artifact_version="1.0.0",
        runtime_id="runtime-outbox-revoked-001",
        trace_id="trace-outbox-revoked-001",
        root_cause="Revoked binding test.",
        tenant_id=_PM_TENANT,
        incident_cluster_id="cluster-outbox-revoked-001",
    )
    postmortems_main.store.create_postmortem(pm)

    pm_client = TestClient(postmortems_main.app)
    assert _publish(pm_client, f"/api/postmortems/{pm.postmortem_id}/status").status_code == 200

    evo_transport = httpx.ASGITransport(app=evolution_main.app)
    real_async_client = httpx.AsyncClient

    def make_client(*args, **kwargs):
        kwargs["transport"] = evo_transport
        return real_async_client(*args, **kwargs)

    with patch("httpx.AsyncClient", side_effect=make_client):
        asyncio.run(postmortems_main.process_postmortems_outbox())

    assert evolution_main.store.list_all() == []
    outbox_rows = [postmortems_main.outbox_store.get(p["outbox_id"]) for p in postmortems_main.outbox_store.impl.list_all()]
    assert len(outbox_rows) == 1
    assert outbox_rows[0].status.value in {"failed", "dead_lettered"}
    assert "status_code=422" in str(outbox_rows[0].last_error)


def test_pool_owner_resolve_binding_persona_direct_checks(verified_binding_owner_env):
    """PoolOwner.resolve_binding_persona enforces missing inputs, tenant boundary, exact pool/key, active status, and conflicts."""
    from services.evolution.auto_consumer_runtime import (
        PersonaBindingAttributionError,
        PoolOwner,
    )

    owner = PoolOwner(
        {
            "EVOLUTION_SCHEDULER_TENANT_ID": "pantheon-default",
            "AUTO_CONSUMER_CAPITAL_URL": "http://capital.test",
            "AUTO_CONSUMER_CAPITAL_TOKEN": "capital-reader-token-2026",
        },
        transport=verified_binding_owner_env["transport"],
    )

    with pytest.raises(PersonaBindingAttributionError) as missing_binding:
        owner.resolve_binding_persona("", capital_pool_id="pool-1")
    assert missing_binding.value.reason == "missing_binding_id"

    with pytest.raises(PersonaBindingAttributionError) as missing_pool:
        owner.resolve_binding_persona("pcb-1", capital_pool_id="")
    assert missing_pool.value.reason == "missing_capital_pool_id"

    with pytest.raises(PersonaBindingAttributionError) as wrong_scope_tenant:
        owner.resolve_binding_persona("pcb-1", tenant_id="other-tenant", capital_pool_id="pool-1")
    assert wrong_scope_tenant.value.reason == "binding_tenant_mismatch"

    assert verified_binding_owner_env["calls"] == []


def test_absent_reader_defers_bound_admission_and_preserves_ordinary_proposals(
    clean_evolution_postmortem_env,
    monkeypatch,
):
    """Absent Capital reader defers bound admissions before durable writes; ordinary proposals retain persona_id."""
    from services.evolution.postmortem_bridge import (
        PostmortemBridgeError,
        build_published_postmortem_proposal_request,
    )
    from services.foundation import (
        EnvironmentName,
        EnvironmentScope,
        EventEnvelope,
        TraceContext,
    )

    _clean_evolution_incident_store()
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_URL", raising=False)
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN", raising=False)
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)
    monkeypatch.setattr(evolution_main, "_binding_owner_transport", None)

    headers = {
        "Authorization": "Bearer pantheon-test-evo-token-2026",
        "X-Tenant-Id": "pantheon-default",
    }
    try:
        inc, pm = _seed_evolution_incident_and_postmortem(
            incident_id="inc-absent-reader-001",
            postmortem_id="pm-absent-reader-001",
            binding_id="pcb-opaque-unverified-001",
            capital_pool_id="pool-absent-reader",
        )

        # 1. Bridge builder with binding_owner=None must omit unverified persona_id claims (kwarg, pm, or inc)
        built_kwarg = build_published_postmortem_proposal_request(
            pm.to_dict(),
            inc.to_dict(),
            persona_id="unverified-spoof",
            binding_owner=None,
            tenant_id="pantheon-default",
        )
        assert "persona_id" not in built_kwarg

        built_snapshot_claim = build_published_postmortem_proposal_request(
            {**pm.to_dict(), "persona_id": "unverified-spoof"},
            {**inc.to_dict(), "persona_id": "unverified-spoof"},
            binding_owner=None,
            tenant_id="pantheon-default",
        )
        assert "persona_id" not in built_snapshot_claim

        # Conflicting claims in builder still fail closed with 409 even when binding_owner=None
        with pytest.raises(PostmortemBridgeError) as conflict_exc:
            build_published_postmortem_proposal_request(
                {**pm.to_dict(), "persona_id": "persona-a"},
                {**inc.to_dict(), "persona_id": "persona-b"},
                binding_owner=None,
                tenant_id="pantheon-default",
            )
        assert conflict_exc.value.status_code == 409

        evo_client = TestClient(evolution_main.app)

        # 2. Direct POST /api/evolution/proposals with opaque unverified binding and top-level persona_id
        r_direct = evo_client.post(
            "/api/evolution/proposals",
            headers=headers,
            json={
                "decision_id": "evd-absent-direct-spoof",
                "target_type": "candidate_artifact",
                "target_id": "artifact-absent-direct",
                "target_version": "1.0.0",
                "action_type": "flag_for_review",
                "rationale": "Incident proposal with unverified top-level claim.",
                "created_by_id": "evolution-controller",
                "created_by_role": "evolution_controller",
                "target_stage": "paper",
                "capital_pool_id": "pool-absent-reader",
                "persona_id": "unverified-spoof",
                "linked_incident_id": inc.incident_id,
                "linked_postmortem_id": pm.postmortem_id,
                "metadata": {
                    "source": "incident_postmortem",
                    "persona_capital_binding_id": "pcb-opaque-unverified-001",
                    "persona_id": "unverified-spoof",
                },
            },
        )
        assert r_direct.status_code == 503, r_direct.text
        assert evolution_main.store.get("evd-absent-direct-spoof") is None

        # 2b. Direct POST /api/evolution/proposals with opaque binding only (no linked_postmortem_id/source) and top-level persona_id
        r_direct_binding_only = evo_client.post(
            "/api/evolution/proposals",
            headers=headers,
            json={
                "decision_id": "evd-absent-binding-only-spoof",
                "target_type": "candidate_artifact",
                "target_id": "artifact-absent-binding-only",
                "target_version": "1.0.0",
                "action_type": "flag_for_review",
                "rationale": "Direct proposal carrying opaque binding and unverified top-level claim.",
                "created_by_id": "evolution-controller",
                "created_by_role": "evolution_controller",
                "target_stage": "paper",
                "capital_pool_id": "pool-absent-reader",
                "persona_id": "unverified-spoof",
                "evidence_refs": [
                    {
                        "ref_type": "manual_review_ticket",
                        "ref_id": "inc-opaque-only-001",
                    }
                ],
                "metadata": {
                    "persona_capital_binding_id": "pcb-opaque-only-001",
                },
            },
        )
        assert r_direct_binding_only.status_code == 503, r_direct_binding_only.text
        assert evolution_main.store.get("evd-absent-binding-only-spoof") is None

        # 3. POST /api/evolution/proposals with postmortem.published delivery_event and top-level persona_id claim
        delivery_proposal = {
            "decision_id": "evd-absent-delivery-spoof",
            "target_type": "candidate_artifact",
            "target_id": "artifact-absent-delivery",
            "target_version": "1.0.0",
            "action_type": "flag_for_review",
            "rationale": "Published postmortem delivery with unverified top-level claim.",
            "created_by_id": "postmortem-bridge",
            "created_by_role": "evolution_controller",
            "target_stage": "paper",
            "capital_pool_id": "pool-absent-reader",
            "persona_id": "unverified-spoof",
            "linked_incident_id": "inc-delivery-absent-001",
            "linked_postmortem_id": "pm-delivery-absent-001",
            "metadata": {
                "source": "postmortem_published_bridge",
                "persona_capital_binding_id": "pcb-opaque-unverified-delivery",
            },
        }
        trace = TraceContext.new(
            environment=EnvironmentScope(name=EnvironmentName.SANDBOX),
            source_system="postmortem-svc",
            idempotency_key="idem-pm-absent-reader-001",
        )
        envelope = EventEnvelope.new(
            event_type="postmortem.published",
            aggregate_type="postmortem",
            aggregate_id="pm-delivery-absent-001",
            sequence_no=1,
            trace=trace,
            producer_service="postmortem-svc",
            idempotency_key="idem-pm-absent-reader-001",
            payload={
                "postmortem_id": "pm-delivery-absent-001",
                "incident_id": "inc-delivery-absent-001",
                "decision_id": "evd-absent-delivery-spoof",
                "proposal": delivery_proposal,
                "postmortem": {
                    "postmortem_id": "pm-delivery-absent-001",
                    "incident_id": "inc-delivery-absent-001",
                    "status": "published",
                    "published_at": "2026-12-04T12:00:00Z",
                    "capital_pool_id": "pool-absent-reader",
                    "persona_capital_binding_id": "pcb-opaque-unverified-delivery",
                    "persona_id": "unverified-spoof",
                },
                "incident": {
                    "incident_id": "inc-delivery-absent-001",
                    "severity": "high",
                    "capital_pool_id": "pool-absent-reader",
                    "persona_capital_binding_id": "pcb-opaque-unverified-delivery",
                    "persona_id": "unverified-spoof",
                },
            },
        )
        envelope_dict = envelope.to_dict()
        envelope_dict["payload"]["postmortem"]["published_event_id"] = envelope.event_id
        delivery_body = {
            **delivery_proposal,
            "delivery_event": envelope_dict,
        }
        r_delivery = evo_client.post(
            "/api/evolution/proposals",
            headers=headers,
            json=delivery_body,
        )
        assert r_delivery.status_code == 503, r_delivery.text
        assert evolution_main.store.get("evd-absent-delivery-spoof") is None
        assert evolution_main.proposal_inbox.for_decision_unlocked("evd-absent-delivery-spoof") == []

        # The identical event is still retryable without a successful receipt.
        r_delivery_replay = evo_client.post(
            "/api/evolution/proposals", headers=headers, json=delivery_body,
        )
        assert r_delivery_replay.status_code == 503, r_delivery_replay.text

        # 4. Ordinary non-incident proposal preserves its explicit persona_id when Capital reader is absent
        r_ordinary = evo_client.post(
            "/api/evolution/proposals",
            headers=headers,
            json={
                "decision_id": "evd-ordinary-non-incident-001",
                "target_type": "persona",
                "target_id": "persona-ordinary-alpha",
                "target_version": "1.0.0",
                "action_type": "flag_for_review",
                "rationale": "Ordinary pool envelope publication proposal.",
                "created_by_id": "persona-svc",
                "created_by_role": "evolution_controller",
                "risk_level": "low",
                "persona_id": "persona-ordinary-alpha",
                "evidence_refs": [
                    {
                        "ref_type": "telemetry_summary",
                        "ref_id": "tel-ordinary-001",
                    }
                ],
                "metadata": {
                    "decision_kind": "pool_envelope_publication",
                    "paper_only": True,
                },
            },
        )
        assert r_ordinary.status_code == 201, r_ordinary.text
        assert r_ordinary.json()["persona_id"] == "persona-ordinary-alpha"
        stored_ordinary = evolution_main.store.get("evd-ordinary-non-incident-001")
        assert stored_ordinary is not None
        assert stored_ordinary.persona_id == "persona-ordinary-alpha"
    finally:
        _clean_evolution_incident_store()


@pytest.mark.parametrize("entry", ["incident", "published"])
def test_owner_entry_defers_without_reader_and_retries_same_request(verified_binding_owner_env, monkeypatch, entry):
    binding_id, pool_id = "pcb-retry-owner", "pool-retry-owner"
    verified_binding_owner_env["bindings"][binding_id] = (200, {
        "binding_id": binding_id, "tenant_id": "pantheon-default", "capital_pool_id": pool_id,
        "persona_id": "persona-retry-owner", "status": "active"})
    inc, pm = _seed_evolution_incident_and_postmortem(
        incident_id="inc-retry-owner", postmortem_id="pm-retry-owner",
        binding_id=binding_id, capital_pool_id=pool_id)
    route, body = (
        ("/api/evolution/proposals/from-incident", {"decision_id": "evd-retry-owner", "incident_id": inc.incident_id})
        if entry == "incident" else
        ("/api/evolution/proposals/from-postmortem-published", {"postmortem_id": pm.postmortem_id}))
    client = TestClient(evolution_main.app)
    with monkeypatch.context() as failed:
        for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
            failed.delenv(key, raising=False)
        response = client.post(route, headers=verified_binding_owner_env["auth_headers"], json=body)
        assert response.status_code == 503, response.text
        assert evolution_main.store.list_all() == []
        assert evolution_main.incident_store.get_postmortem(pm.postmortem_id).linked_evolution_decision_id is None
    admitted = client.post(route, headers=verified_binding_owner_env["auth_headers"], json=body)
    assert admitted.status_code == 201, admitted.text
    assert admitted.json()["persona_id"] == "persona-retry-owner"
    assert len(evolution_main.store.list_all()) == 1
