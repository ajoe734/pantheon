"""Comprehensive U10B Research and Jobs Action Receipts Test Suite.

Verifies real action execution closure for the Research/Jobs domain in Pantheon BFF
and services/research (RESEARCH-JOBS-ACTIONS-CLOSURE-CORRECTIVE-001):
1. Research orchestrator run cancel, cancellation fence, and late-completion discard
2. Research orchestrator run retry, attempt lineage, and eligibility gating
3. JobCommandAdapter real dispatch, receipts, and explicit fail-closed boundaries
4. ExperimentCommandAdapter real dispatch (cancel, retry, archive, invalidate)
5. Governance promotion and follow-up composition boundaries (GOV-PROMOTE-001, etc.)
6. Truthful allowedActions affordance projections
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff.command_adapters.base import ActionUnavailableError
from services.control_plane.bff.command_adapters.experiment_adapter import (
    ExperimentCommandAdapter,
)
from services.control_plane.bff.command_adapters.job_adapter import JobCommandAdapter
from services.control_plane.bff.jobs.projection import (
    calculate_job_allowed_actions,
    project_job,
)
from services.control_plane.bff.ports.research_commands import (
    ResearchCommandConflictError,
    ResearchCommandNotFoundError,
    ResearchCommandUnavailableError,
    ResearchCommandsPort,
    create_research_commands_port,
)
from services.research.main import app as research_app
from services.research.write_owner import ResearchWriteOwner


# =============================================================================
# In-Memory Store Test Double
# =============================================================================


class _InMemoryOwnerStore:
    """In-memory stand-in for PostgresJsonOwnerStore used for isolated tests."""

    def __init__(self) -> None:
        self._data: Dict[str, Dict[str, Any]] = {}

    def put(self, record_id: str, payload: Dict[str, Any]) -> None:
        self._data[record_id] = json.loads(json.dumps(payload))

    def get(self, record_id: str) -> Optional[Dict[str, Any]]:
        record = self._data.get(record_id)
        return json.loads(json.dumps(record)) if record else None

    def list_all(self, *, conn: Optional[Any] = None) -> List[Dict[str, Any]]:
        return [json.loads(json.dumps(v)) for v in self._data.values()]

    # Stand-in for the table/advisory locks PostgresJsonOwnerStore takes: one
    # shared reentrant lock serializes transactions across fake stores, and the
    # undo journal on the yielded conn rolls back writes made through it.
    import threading

    _TXN_LOCK = threading.RLock()

    def transaction(self):
        import contextlib

        @contextlib.contextmanager
        def _txn():
            with self._TXN_LOCK:
                conn: Dict[str, Any] = {"undo": []}
                try:
                    yield conn
                except BaseException:
                    for undo in reversed(conn["undo"]):
                        undo()
                    raise

        return _txn()

    def advisory_xact_lock(self, key: str, *, conn: Any) -> None:
        return None

    def compare_and_set(
        self,
        record_id: str,
        expected_payload: Optional[Dict[str, Any]],
        payload: Dict[str, Any],
        *,
        conn: Optional[Any] = None,
    ):
        current = self._data.get(record_id)
        if current != expected_payload:
            return False, (json.loads(json.dumps(current)) if current is not None else None)
        if conn is not None:
            conn["undo"].append(
                lambda: self._data.__setitem__(record_id, current)
                if current is not None
                else self._data.pop(record_id, None)
            )
        self._data[record_id] = json.loads(json.dumps(payload))
        return True, json.loads(json.dumps(payload))



# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def research_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Create a test client for research orchestrator service with isolated store."""
    data_dir = tmp_path / "research_orchestrator_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(data_dir))
    from services.research import main as research_main
    from services.research.store import build_research_orchestrator_store

    new_store = build_research_orchestrator_store(data_dir)
    monkeypatch.setattr(research_main, "store", new_store)

    return TestClient(research_main.app)


@pytest.fixture
def isolated_write_owner() -> ResearchWriteOwner:
    """Create a ResearchWriteOwner backed by isolated in-memory stores for testing."""
    return ResearchWriteOwner(
        tickets_store=_InMemoryOwnerStore(),
        experiments_store=_InMemoryOwnerStore(),
        notes_store=_InMemoryOwnerStore(),
    )


# =============================================================================
# 1. Research Orchestrator Run Cancel, Fence, and Late Completion
# =============================================================================


def test_orchestrator_cancel_run_and_cancellation_fence(research_client: TestClient) -> None:
    # 1. Create a task and a run
    task_resp = research_client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Test momentum strategy", "objective": "Alpha validation", "actor_id": "researcher-1", "constraints": {"tenant_id": "tenant-dev"}},
    )
    assert task_resp.status_code == 201
    task_id = task_resp.json()["task_id"]

    run_resp = research_client.post(
        f"/api/research-orchestrator/tasks/{task_id}/runs",
        json={"adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub"},
    )
    assert run_resp.status_code == 201
    run_id = run_resp.json()["run_id"]
    assert run_resp.json()["status"] in ("dispatched", "queued")

    # 2. Cancel the run
    cancel_resp = research_client.post(
        f"/api/research-orchestrator/runs/{run_id}/cancel",
        json={"reason": "Operator halted experiment", "actor_id": "operator-1"},
    )
    assert cancel_resp.status_code == 200
    cancel_data = cancel_resp.json()
    assert cancel_data["status"] == "canceled"
    assert cancel_data["cancellation_fence"] is not None
    fence_time = cancel_data["cancellation_fence"]

    # 3. Readback confirms canceled status and cancellation_fence
    read_headers = {"Authorization": "Bearer operator-1:operator", "X-Tenant-Id": "tenant-dev"}
    status_resp = research_client.get(f"/api/research-orchestrator/runs/{run_id}", headers=read_headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "canceled"
    assert status_resp.json()["cancellation_fence"] == fence_time

    # 4. Late worker completion arriving after cancellation_fence is rejected with 409
    late_complete_resp = research_client.post(
        f"/api/research-orchestrator/runs/{run_id}/complete",
        json={
            "status": "completed",
            "metrics": {"sharpe": 1.5},
            "completed_at": "2099-12-31T23:59:59Z",  # Far in the future
        },
    )
    assert late_complete_resp.status_code == 409
    assert "fenced" in late_complete_resp.json()["detail"].lower()

    # 5. Status remains canceled (not overwritten)
    final_status = research_client.get(f"/api/research-orchestrator/runs/{run_id}", headers=read_headers).json()
    assert final_status["status"] == "canceled"


def test_orchestrator_cancel_conflict_when_already_terminal(research_client: TestClient) -> None:
    task_resp = research_client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Test terminal cancel", "objective": "Terminal cancel validation", "actor_id": "researcher-1", "constraints": {"tenant_id": "tenant-dev"}},
    )
    assert task_resp.status_code == 201
    task_id = task_resp.json()["task_id"]
    run_resp = research_client.post(
        f"/api/research-orchestrator/tasks/{task_id}/runs",
        json={"adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub"},
    )
    assert run_resp.status_code == 201
    run_id = run_resp.json()["run_id"]

    # Complete the run
    comp_resp = research_client.post(
        f"/api/research-orchestrator/runs/{run_id}/complete",
        json={"status": "completed", "metrics": {"sharpe": 1.2}},
    )
    assert comp_resp.status_code == 200

    # Canceling a completed run conflicts with 409
    c2 = research_client.post(f"/api/research-orchestrator/runs/{run_id}/cancel")
    assert c2.status_code == 409
    assert "cannot be canceled" in c2.json()["detail"]


# =============================================================================
# 2. Research Orchestrator Run Retry and Attempt Lineage
# =============================================================================


def test_orchestrator_retry_run_creates_linked_attempt_lineage(
    research_client: TestClient,
) -> None:
    task_resp = research_client.post(
        "/api/research-orchestrator/tasks",
        json={"title": "Test retry lineage", "objective": "Retry lineage validation", "actor_id": "researcher-1", "constraints": {"tenant_id": "tenant-dev"}},
    )
    assert task_resp.status_code == 201
    task_id = task_resp.json()["task_id"]
    run1_resp = research_client.post(
        f"/api/research-orchestrator/tasks/{task_id}/runs",
        json={"adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub"},
    )
    assert run1_resp.status_code == 201
    run1_id = run1_resp.json()["run_id"]

    retry_headers = {"Authorization": "Bearer operator-2:operator", "X-Tenant-Id": "tenant-dev"}

    # Active run cannot be retried (409)
    retry_active = research_client.post(
        f"/api/research-orchestrator/runs/{run1_id}/retry",
        json={"reason": "Check active run retry guard"},
        headers=retry_headers,
    )
    assert retry_active.status_code == 409
    assert "eligible terminal states" in retry_active.json()["detail"]

    # Cancel run1 so it becomes eligible
    research_client.post(f"/api/research-orchestrator/runs/{run1_id}/cancel")

    # Retry run1
    retry_resp = research_client.post(
        f"/api/research-orchestrator/runs/{run1_id}/retry",
        json={"reason": "Retry canceled run", "on_behalf_of": "operator-2", "idempotency_key": "retry-key-1"},
        headers=retry_headers,
    )
    assert retry_resp.status_code == 201
    run2_data = retry_resp.json()
    run2_id = run2_data["run_id"]

    assert run2_id != run1_id
    assert run2_data["status"] == "queued"
    assert run2_data["attempt_number"] == 2
    assert run2_data["parent_run_id"] == run1_id
    assert run2_data["root_run_id"] == run1_id
    assert run2_data["task_id"] == task_id

    # Original run1 status and evidence are preserved
    run1_readback = research_client.get(
        f"/api/research-orchestrator/runs/{run1_id}",
        headers=retry_headers,
    ).json()
    assert run1_readback["status"] == "canceled"
    assert run1_readback["attempt_number"] == 1


# =============================================================================
# 3. JobCommandAdapter Real Execution & Fail-Closed Receipts
# =============================================================================


def test_job_command_adapter_orchestrator_cancel_receipt() -> None:
    fake_fence = "2026-09-16T12:00:00Z"

    def mock_http_post(url: str, payload: Dict[str, Any], headers: Any) -> Any:
        assert "/runs/rrun-test-001/cancel" in url
        return 200, {
            "id": "rrun-test-001",
            "run_id": "rrun-test-001",
            "status": "canceled",
            "cancellation_fence": fake_fence,
            "completed_at": fake_fence,
        }

    port = create_research_commands_port(base_url="http://mock-research", http_post=mock_http_post)
    adapter = JobCommandAdapter(research_commands_port=port)

    receipt = adapter.execute(
        command_id="cmd-cancel-1",
        command_type="JobAction",
        params={
            "action_id": "cancel",
            "job_id": "job-orchestrator-rrun-test-001",
            "reason": "Operator abort",
        },
    )

    assert receipt["status"] == "canceled"
    assert receipt["entity_type"] == "Job"
    assert receipt["entity_id"] == "job-orchestrator-rrun-test-001"
    assert receipt["dispatch_path"] == "research_orchestrator.cancel_run"
    assert receipt["authoritative_readback"]["cancellation_fence"] == fake_fence
    assert receipt["cancellation_fence"] == fake_fence


def test_job_command_adapter_orchestrator_retry_receipt() -> None:
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256

    now = int(time.time())
    jwt_token = encode_jwt_hs256(
        {
            "sub": "operator-test",
            "roles": ["operator"],
            "tenant_id": "tenant-dev",
            "allowed_tenants": ["tenant-dev"],
            "iat": now,
            "exp": now + 3600,
        },
        secret="job-adapter-retry-receipt-test-secret-0123",
    )

    def mock_http_post(url: str, payload: Dict[str, Any], headers: Any) -> Any:
        assert "/runs/rrun-test-001/retry" in url
        assert headers == {"Authorization": f"Bearer {jwt_token}", "X-Tenant-Id": "tenant-dev"}
        assert payload["reason"] == "Operator retry after fix"
        assert payload["on_behalf_of"] == "operator-test"
        return 201, {
            "id": "rrun-test-002",
            "run_id": "rrun-test-002",
            "status": "queued",
            "attempt_number": 2,
            "parent_run_id": "rrun-test-001",
            "root_run_id": "rrun-test-001",
        }

    port = create_research_commands_port(base_url="http://mock-research", http_post=mock_http_post)
    adapter = JobCommandAdapter(research_commands_port=port)

    receipt = adapter.execute(
        command_id="cmd-retry-1",
        command_type="JobAction",
        params={
            "action_id": "retry",
            "job_id": "job-orchestrator-rrun-test-001",
            "actor_id": "operator-test",
            "reason": "Operator retry after fix",
        },
        auth_token=jwt_token,
    )

    assert receipt["status"] == "queued"
    assert receipt["entity_type"] == "Job"
    assert receipt["dispatch_path"] == "research_orchestrator.retry_run"
    assert receipt["authoritative_readback"]["job_id"] == "job-orchestrator-rrun-test-002"
    assert receipt["authoritative_readback"]["attempt_number"] == 2
    assert receipt["authoritative_readback"]["parent_run_id"] == "rrun-test-001"
    assert receipt["previous_job_id"] == "job-orchestrator-rrun-test-001"
    assert receipt["new_job_id"] == "job-orchestrator-rrun-test-002"


@pytest.mark.parametrize("commit", ["immediate", "late", "unknown"])
def test_jobs_retry_recovers_committed_attempt_after_timeout(
    research_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: str,
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from fastapi import FastAPI

    from services.control_plane.bff.auth.policy import (
        bff_error, extract_identity, require_operator_role, require_read_role,
    )
    from services.control_plane.bff.command_adapters import registry
    from services.control_plane.bff.command_adapters.router import create_command_adapters_router
    from services.control_plane.bff.command_adapters.service import CommandAdapterService
    from services.control_plane.bff.command_queue import CommandStore
    from services.control_plane.bff.jobs.router import create_jobs_router
    from services.control_plane.bff.models import CommandType, ObjectType, utc_now
    from services.control_plane.bff.research import client
    from services.control_plane.bff.tests.test_research_commands_retry_identity import (
        _configure_shared_strict_jwt, _mint_jwt,
    )

    _configure_shared_strict_jwt(monkeypatch)
    tenant = "tenant-dev"
    auth = "Bearer " + _mint_jwt(sub="operator-a", tenant_id=tenant)
    headers = {"Authorization": auth, "X-Tenant-Id": tenant}
    root = "/api/research-orchestrator"
    task = research_client.post(f"{root}/tasks", json={
        "title": "Retry readback", "objective": "Isolated retry", "constraints": {"tenant_id": tenant},
    }).json()
    task_id = task["task_id"]
    parent = research_client.post(f"{root}/tasks/{task_id}/runs", json={
        "adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub",
        "parameters": {"tenant_id": tenant},
    }).json()["run_id"]
    parent_path = f"{root}/runs/{parent}"
    assert research_client.post(f"{parent_path}/cancel").status_code == 200
    posts, pages, children = [], [], []

    def deliver_post():
        response = research_client.post(f"{parent_path}/retry", json=posts[0], headers=headers)
        assert response.status_code == 201
        children.append(response.json())

    def transport(method, url, payload=None, headers=None):
        parsed = urlsplit(url)
        assert headers == {"Authorization": auth, "X-Tenant-Id": tenant}
        if method == "POST":
            assert parsed.path == f"{parent_path}/retry"
            assert payload["idempotency_key"] == "retry-key"
            posts.append(payload)
            if commit == "immediate":
                deliver_post()
            # Shared Research transport maps a lost POST response to 503.
            return 503, {"detail": "timed out"}
        assert method == "GET" and payload is None
        response = research_client.get(url, headers=headers)
        assert response.status_code == 200
        if parsed.path == f"{root}/runs":
            query = parse_qs(parsed.query)
            assert query["task_id"] == [task_id]
            assert 0 < int(query["limit"][0]) <= 200
            pages.append(response.json())
            if commit == "late" and len(pages) == 1:
                # Finish the single pending POST after the first snapshot.
                deliver_post()
        else:
            assert parsed.path == parent_path
        return response.status_code, response.json()

    monkeypatch.setenv("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL", "http://testserver")
    monkeypatch.setattr(client, "default_http_request", transport)
    monkeypatch.setattr(registry, "_DEFAULT_ADAPTERS", [JobCommandAdapter()])

    class Reads:
        def get_job_bff(self, jid):
            return {"job_id": jid, **research_client.get(parent_path, headers=headers).json()}

    reads = Reads()
    store = CommandStore(str(tmp_path / "commands.jsonl"))
    service = CommandAdapterService(command_store=store, read_surface=reads, extract_identity=extract_identity)
    app = FastAPI()
    app.include_router(create_jobs_router(
        read_surface=reads, extract_identity=extract_identity, require_read_role=require_read_role,
        require_operator_role=require_operator_role, bff_error=bff_error, utc_now=utc_now,
        page_slice=lambda rows, token, size: (rows, None), read_surface_meta=lambda *a, **k: {},
        dataset_surface_status=lambda *a, **k: {"status": "ok"},
        raise_if_read_surface_unavailable=lambda *a, **k: None,
        reject_body_idempotency_key=lambda body: None, resolve_final_idempotency_key=lambda key: key,
        submit_job_action=lambda jid, action, key, ident, body, **ctx: service.submit_resource_action(
            ObjectType.JOB, jid, action, key, ident, body, CommandType.JOB_ACTION, **ctx
        ),
    ))
    app.include_router(create_command_adapters_router(service=service))
    bff = TestClient(app)
    path = f"/bff/jobs/job-orchestrator-{parent}/actions/retry"
    request = {"json": {"reason": "retry once"}, "headers": {**headers, "Idempotency-Key": "retry-key"}}
    accepted = bff.post(path, **request)
    assert accepted.status_code == 202
    command_id = accepted.json()["data"]["command_id"]
    lookup = bff.get(accepted.json()["data"]["tracking_url"], headers=headers)
    assert lookup.status_code == 200
    record = lookup.json()
    assert record["command_id"] == command_id
    if commit == "unknown":
        assert len(posts) == 1 and len(pages) == 3
        assert record["status"] == "failed" and record["result"] is None
        assert record["error"]["code"] == "UNCONFIRMED_COMMAND_RECEIPT"
        assert record["error"]["retryable"] is True
        return
    assert record["status"] == "executed", record["error"]
    result = record["result"]
    assert len(pages) == (2 if commit == "late" else 1)
    child, = children
    assert child["created_by"] == "operator-a"
    assert child["parent_run_id"] == parent
    assert child["idempotency_key"] == "retry-key"
    assert result["domain_receipt"] == child
    assert result["status"] == child["status"]
    assert result["new_job_id"] == f"job-orchestrator-{child['run_id']}"
    assert result["authoritative_readback"] == {
        "job_id": result["new_job_id"], "status": child["status"],
        "attempt_number": 2, "parent_run_id": parent,
    }
    replay = bff.post(path, **request)
    assert replay.status_code == 202
    assert replay.json()["data"]["command_id"] == command_id
    assert len(posts) == 1
    assert [r for r in pages[-1]["items"] if r.get("parent_run_id") == parent] == [child]


@pytest.mark.parametrize("case", [
    "caller", "tenant", "parent", "key", "task", "root", "retry_actor", "duplicate",
    "page_tenant", "parent_tenant", "missing_status", "missing_key", "denied", "expired",
    "unavailable", "progressed", "bad_id", "no_attempt",
])
def test_retry_readback_requires_one_scoped_attempt(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from services.control_plane.bff.core.owner_reads import management_read_deadline
    from services.control_plane.bff.ports import research_commands
    from services.control_plane.bff.research import client
    from services.control_plane.bff.tests.test_research_commands_retry_identity import (
        _configure_shared_strict_jwt, _mint_jwt,
    )

    _configure_shared_strict_jwt(monkeypatch)
    token = _mint_jwt(sub="caller")
    parent = {"run_id": "parent", "root_run_id": "root", "task_id": "task", "tenant_id": "tenant-dev"}
    child = {
        **parent, "run_id": "child", "parent_run_id": "parent", "created_by": "caller",
        "idempotency_key": "key", "status": "running", "attempt_number": 3,
        "retry": {"actor": "caller", "parent_run_id": "parent", "code": "run_retried"},
    }
    if case == "caller":
        child["created_by"] = child["retry"]["actor"] = "spoofed"
    elif case == "retry_actor":
        child["retry"]["actor"] = "spoofed"
    elif case in {"tenant", "task", "key", "root", "parent"}:
        field = {"key": "idempotency_key", "parent": "parent_run_id", "root": "root_run_id"}.get(case, case + "_id")
        child[field] = "another"
    elif case == "bad_id":
        child["id"] = "other"
    elif case == "no_attempt":
        child.pop("attempt_number")
    elif case == "missing_status":
        child.pop("status")
    elif case == "parent_tenant":
        parent["tenant_id"] = "another"

    page = {"tenant_id": "another" if case == "page_tenant" else "tenant-dev", "items": [child]}
    if case == "duplicate":
        page["items"].append({**child, "run_id": "duplicate"})
    if case == "progressed":
        page["items"].insert(0, {**child, "run_id": "sibling", "idempotency_key": "other-key"})
    calls = []

    def transport(method, url, payload=None, headers=None):
        calls.append(method)
        if method == "POST":
            if case == "missing_status":
                return 201, None
            raise TimeoutError("lost reply")
        assert management_read_deadline.get() is not None
        if url.endswith("/runs/parent"):
            return 200, parent
        if case == "denied":
            return 403, {"detail": "denied"}
        if case == "unavailable":
            return 503, None
        return 200, page

    monkeypatch.setattr(client, "default_http_request", transport)
    monkeypatch.setattr(research_commands, "_RETRY_READ_DELAYS", (0, 0, 0))
    adapter = JobCommandAdapter(research_commands_port=ResearchCommandsPort(base_url="http://testserver"))
    params = {
        "action_id": "retry", "job_id": "job-orchestrator-parent", "reason": "retry",
        "actor_id": "spoofed", "on_behalf_of": "spoofed",
        "idempotency_key": None if case == "missing_key" else "key",
    }
    outer = 0.0 if case == "expired" else None
    binding = management_read_deadline.set(outer)
    try:
        if case == "progressed":
            result = adapter.execute("cmd", "JobAction", params, auth_token=token)
            assert result["domain_receipt"] == child
            assert result["status"] == result["authoritative_readback"]["status"] == "running"
        else:
            with pytest.raises(ActionUnavailableError) as error:
                adapter.execute("cmd", "JobAction", params, auth_token=token)
            assert error.value.error_code == "UNCONFIRMED_COMMAND_RECEIPT"
            assert error.value.retryable and error.value.downstream_status == 503
            assert error.value.domain_receipt is None
        assert management_read_deadline.get() == outer
    finally:
        management_read_deadline.reset(binding)
    assert calls.count("POST") == 1
    assert calls.count("GET") <= 4
    if case in {"missing_key", "expired"}:
        assert calls == ["POST"]
    if case == "unavailable":
        assert calls == ["POST", "GET", "GET", "GET", "GET"]


@pytest.mark.parametrize(("status", "code"), [
    (401, "JOB_RETRY_UNAUTHORIZED"), (403, "JOB_RETRY_FORBIDDEN"),
    (404, "JOB_NOT_FOUND"), (409, "JOB_NOT_RETRYABLE"),
])
def test_retry_explicit_rejection_does_not_read_back(monkeypatch, status, code):
    from services.control_plane.bff.research import client
    from services.control_plane.bff.tests.test_research_commands_retry_identity import _mint_jwt

    calls = []

    def reject(method, url, payload=None, headers=None):
        calls.append(method)
        return status, {"detail": "owner rejection"}

    monkeypatch.setattr(client, "default_http_request", reject)
    adapter = JobCommandAdapter(research_commands_port=ResearchCommandsPort(base_url="http://testserver"))
    with pytest.raises(ActionUnavailableError) as error:
        adapter.execute("cmd", "JobAction", {
            "action_id": "retry", "job_id": "job-orchestrator-parent",
            "reason": "retry", "idempotency_key": "key",
        }, auth_token=_mint_jwt())
    assert error.value.error_code == code
    assert error.value.downstream_status == status
    assert not error.value.retryable
    assert calls == ["POST"]


def test_job_command_adapter_orchestrator_archive_fails_closed_409() -> None:
    adapter = JobCommandAdapter()
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-archive-1",
            command_type="JobAction",
            params={
                "action_id": "archive",
                "job_id": "job-orchestrator-rrun-test-001",
            },
        )
    assert excinfo.value.downstream_status == 409
    assert "retention schedule" in str(excinfo.value)


def test_job_command_adapter_orchestrator_promote_fails_closed_409() -> None:
    adapter = JobCommandAdapter()
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-promote-1",
            command_type="JobAction",
            params={
                "action_id": "promote",
                "job_id": "job-orchestrator-rrun-test-001",
            },
        )
    assert excinfo.value.downstream_status == 409
    assert "governance review" in str(excinfo.value).lower()


@pytest.mark.parametrize(
    ("job_id", "task_ref"),
    [
        ("job-worker-wjob-123", "GW-STOP-FENCE-001"),
        ("job-trainer-pvjob-123", "TS-CANCEL-001"),
        ("job-ingest-ingest-123", "SI-CANCEL-001"),
        ("job-policy-plj-123", "PL-CANCEL-001"),
    ],
)
def test_job_sources_fail_closed_citing_unresolved_tasks(job_id: str, task_ref: str) -> None:
    adapter = JobCommandAdapter()
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-fail-1",
            command_type="JobAction",
            params={"action_id": "cancel", "job_id": job_id},
        )
    assert excinfo.value.downstream_status == 503
    assert task_ref in str(excinfo.value)


def test_job_openclaw_permanently_read_only() -> None:
    adapter = JobCommandAdapter()
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-claw-1",
            command_type="JobAction",
            params={"action_id": "cancel", "job_id": "job-openclaw-wf-123"},
        )
    assert excinfo.value.downstream_status == 400
    assert "read-only" in str(excinfo.value)


# =============================================================================
# 4. ExperimentCommandAdapter Real Execution & Receipts
# =============================================================================


def test_experiment_adapter_cancel_receipt(isolated_write_owner: ResearchWriteOwner) -> None:
    created = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Alpha backtest",
        strategy_selector={"strategy_id": "s1"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    exp_id = created["experiment_id"]

    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: isolated_write_owner)
    receipt = adapter.execute(
        command_id="cmd-exp-cancel-1",
        command_type="ExperimentAction",
        params={"action_id": "cancel", "experiment_id": exp_id},
    )

    assert receipt["status"] == "canceled"
    assert receipt["entity_type"] == "Experiment"
    assert receipt["entity_id"] == exp_id
    assert receipt["dispatch_path"] == "research_write_owner.cancel_research_experiment"
    assert receipt["authoritative_readback"]["cancellation_fence"] is not None


def test_experiment_adapter_retry_receipt_and_lineage(
    isolated_write_owner: ResearchWriteOwner,
) -> None:
    created = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Beta backtest",
        strategy_selector={"strategy_id": "s2"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    exp_id = created["experiment_id"]

    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: isolated_write_owner)

    # Active experiment cannot be retried (409)
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-exp-retry-active",
            command_type="ExperimentAction",
            params={"action_id": "retry", "experiment_id": exp_id},
        )
    assert excinfo.value.downstream_status == 409
    assert excinfo.value.error_code == "EXPERIMENT_NOT_RETRYABLE"

    # Cancel first
    isolated_write_owner.cancel_research_experiment(exp_id)

    # Now retry
    receipt = adapter.execute(
        command_id="cmd-exp-retry-1",
        command_type="ExperimentAction",
        params={"action_id": "retry", "experiment_id": exp_id, "actor_id": "tester"},
    )
    assert receipt["status"] == "queued"
    assert receipt["entity_type"] == "Experiment"
    assert receipt["previous_experiment_id"] == exp_id
    new_id = receipt["new_experiment_id"]
    assert new_id != exp_id
    assert receipt["authoritative_readback"]["attempt_number"] == 2
    assert receipt["authoritative_readback"]["parent_experiment_id"] == exp_id


def test_experiment_adapter_archive_receipt(isolated_write_owner: ResearchWriteOwner) -> None:
    created = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Gamma backtest",
        strategy_selector={"strategy_id": "s3"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    exp_id = created["experiment_id"]
    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: isolated_write_owner)

    # Queued experiment cannot be archived (409)
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-exp-arc-queued",
            command_type="ExperimentAction",
            params={"action_id": "archive", "experiment_id": exp_id},
        )
    assert excinfo.value.downstream_status == 409

    # Cancel it so it reaches a terminal state
    isolated_write_owner.cancel_research_experiment(exp_id)

    # Archive succeeds
    receipt = adapter.execute(
        command_id="cmd-exp-arc-1",
        command_type="ExperimentAction",
        params={"action_id": "archive", "experiment_id": exp_id},
    )
    assert receipt["status"] == "archived"
    assert receipt["authoritative_readback"]["is_archived"] is True
    assert receipt["authoritative_readback"]["archived_at"] is not None

    # Verify listing excludes archived by default
    active_list = isolated_write_owner.list_research_experiments()
    assert not any(e["experiment_id"] == exp_id for e in active_list)

    # Verify listing includes archived when requested
    all_list = isolated_write_owner.list_research_experiments(include_archived=True)
    assert any(e["experiment_id"] == exp_id for e in all_list)


def test_experiment_adapter_invalidate_receipt(isolated_write_owner: ResearchWriteOwner) -> None:
    created = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Delta backtest",
        strategy_selector={"strategy_id": "s4"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    exp_id = created["experiment_id"]
    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: isolated_write_owner)

    receipt = adapter.execute(
        command_id="cmd-exp-inval-1",
        command_type="ExperimentAction",
        params={
            "action_id": "invalidate",
            "experiment_id": exp_id,
            "reason": "Bad data split",
        },
    )
    assert receipt["status"] == "invalidated"
    assert receipt["authoritative_readback"]["status"] == "invalidated"
    assert receipt["authoritative_readback"]["invalidated_reason"] == "Bad data split"


def test_experiment_adapter_promote_fails_closed_409(
    isolated_write_owner: ResearchWriteOwner,
) -> None:
    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: isolated_write_owner)
    with pytest.raises(ActionUnavailableError) as excinfo:
        adapter.execute(
            command_id="cmd-exp-prom-1",
            command_type="ExperimentAction",
            params={"action_id": "promote", "experiment_id": "exp-test-001"},
        )
    assert excinfo.value.downstream_status == 409
    assert "GOV-PROMOTE-001" in str(excinfo.value)


# =============================================================================
# 5. Truthful allowedActions Affordances Projections
# =============================================================================


def test_job_allowed_actions_truthfulness() -> None:
    # Orchestrator runs: active -> canCancel=True, canRetry=False
    active_affordances = calculate_job_allowed_actions("research_orchestrator", "running")
    assert active_affordances["canCancel"] is True
    assert active_affordances["canRetry"] is False
    assert active_affordances["canArchive"] is False
    assert active_affordances["canPromote"] is False

    # Orchestrator runs: failed/canceled -> canCancel=False, canRetry=True
    failed_affordances = calculate_job_allowed_actions("research_orchestrator", "failed")
    assert failed_affordances["canCancel"] is False
    assert failed_affordances["canRetry"] is True

    canceled_affordances = calculate_job_allowed_actions("research_orchestrator", "canceled")
    assert canceled_affordances["canCancel"] is False
    assert canceled_affordances["canRetry"] is True

    # Orchestrator runs: completed -> canCancel=False, canRetry=False
    completed_affordances = calculate_job_allowed_actions("research_orchestrator", "completed")
    assert completed_affordances["canCancel"] is False
    assert completed_affordances["canRetry"] is False

    # All other sources fail closed with all False
    for other_src in (
        "research_worker_gateway",
        "training_session",
        "source_ingestion",
        "policy_learning",
        "openclaw_gateway_adapter",
    ):
        for test_st in ("running", "failed", "completed", "canceled"):
            aff = calculate_job_allowed_actions(other_src, test_st)
            assert not any(aff.values()), f"Expected all False for {other_src} in {test_st}"


def test_experiment_allowed_actions_truthfulness(isolated_write_owner: ResearchWriteOwner) -> None:
    # Create queued experiment
    exp = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Affordance check",
        strategy_selector={"strategy_id": "s5"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    exp_id = exp["experiment_id"]

    # In queued state: canCancel=True, canInvalidate=False, canRetry=False, canArchive=False
    aff = exp["allowedActions"]
    assert aff["canCancel"] is True
    assert aff["canInvalidate"] is False
    assert aff["canRetry"] is False
    assert aff["canArchive"] is False

    # After cancellation: canCancel=False, canInvalidate=False, canRetry=True, canArchive=True
    canceled = isolated_write_owner.cancel_research_experiment(exp_id)
    assert canceled is not None
    aff_canc = canceled["allowedActions"]
    assert aff_canc["canCancel"] is False
    assert aff_canc["canInvalidate"] is False
    assert aff_canc["canRetry"] is True
    assert aff_canc["canArchive"] is True

    # After archive: canArchive=False
    archived = isolated_write_owner.archive_research_experiment(exp_id)
    assert archived is not None
    assert archived["allowedActions"]["canArchive"] is False

    # In completed state: canInvalidate=True, canArchive=True, canCancel=False, canRetry=False
    exp_completed = isolated_write_owner.create_research_experiment(
        ticket_id="ticket-001",
        experiment_name="Completed check",
        strategy_selector={"strategy_id": "s6"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
    )
    c_id = exp_completed["experiment_id"]
    record = isolated_write_owner._experiments_store.get(c_id)
    assert record is not None
    record["status"] = "completed"
    isolated_write_owner._experiments_store.put(c_id, record)
    c_detail = isolated_write_owner.get_research_experiment(c_id)
    assert c_detail is not None
    assert c_detail["allowedActions"]["canInvalidate"] is True
    assert c_detail["allowedActions"]["canArchive"] is True
    assert c_detail["allowedActions"]["canCancel"] is False
    assert c_detail["allowedActions"]["canRetry"] is False


# =============================================================================
# 5. Keyed experiment retry owner idempotency (in-memory fake store logic only;
#    no real database, process restart, or hosted evidence)
# =============================================================================


def _retry_owner_stores():
    stores = {name: _InMemoryOwnerStore() for name in ("tickets_store", "experiments_store", "notes_store")}
    stores["tickets_store"].put(
        "ticket-retry", {"ticket_id": "ticket-retry", "status": "open", "linked_experiments": []}
    )
    return stores


def _canceled_parent(owner: ResearchWriteOwner, name: str = "retry parent") -> str:
    created = owner.create_research_experiment(
        ticket_id="ticket-retry",
        experiment_name=name,
        strategy_selector={"strategy_id": "s1"},
        parameter_set={},
        run_config={"stage": "backtest"},
        launch_context={},
        queued_at="2026-10-13T01:00:00Z",
    )
    owner.cancel_research_experiment(created["experiment_id"], completed_at="2026-10-13T01:01:00Z")
    return created["experiment_id"]


def _retry_params(parent: str, key: Optional[str], actor: str = "tester") -> Dict[str, Any]:
    params = {"action_id": "retry", "experiment_id": parent, "actor_id": actor, "requested_at": "2026-10-13T01:02:00Z"}
    if key is not None:
        params["idempotency_key"] = key
    return params


def test_keyed_retry_replay_returns_existing_attempt_across_owner_instances() -> None:
    stores = _retry_owner_stores()
    owner = ResearchWriteOwner(**stores)
    parent = _canceled_parent(owner)
    adapter = ExperimentCommandAdapter(research_write_owner_factory=lambda: owner)
    first = adapter.execute(command_id="c1", command_type="ExperimentAction", params=_retry_params(parent, "k1"))
    second = adapter.execute(command_id="c1", command_type="ExperimentAction", params=_retry_params(parent, "k1"))
    recreated = ExperimentCommandAdapter(research_write_owner_factory=lambda: ResearchWriteOwner(**stores))
    third = recreated.execute(command_id="c1", command_type="ExperimentAction", params=_retry_params(parent, "k1"))

    assert first["new_experiment_id"] == second["new_experiment_id"] == third["new_experiment_id"]
    assert third["authoritative_readback"]["attempt_number"] == 2
    assert third["authoritative_readback"]["parent_experiment_id"] == parent
    assert len(stores["experiments_store"].list_all()) == 2
    assert stores["tickets_store"].get("ticket-retry")["linked_experiments"] == [
        parent,
        first["new_experiment_id"],
    ]


def test_keyed_retry_replay_does_not_reset_progressed_attempt() -> None:
    stores = _retry_owner_stores()
    owner = ResearchWriteOwner(**stores)
    parent = _canceled_parent(owner)
    first = owner.retry_research_experiment(parent, actor_id="tester", idempotency_key="k1")
    record = stores["experiments_store"].get(first["experiment_id"])
    record.update({"status": "running", "started_at": "2026-10-13T01:05:00Z", "progress": {"percent": 40, "phase": "x", "message": None}})
    stores["experiments_store"].put(first["experiment_id"], record)

    replay = ResearchWriteOwner(**stores).retry_research_experiment(
        parent, actor_id="tester", requested_at="2026-10-13T02:00:00Z", idempotency_key="k1"
    )
    assert replay["experiment_id"] == first["experiment_id"]
    assert replay["status"] == "running"
    assert replay["progress"]["percent"] == 40
    assert stores["experiments_store"].get(first["experiment_id"]) == record
    assert len(stores["experiments_store"].list_all()) == 2


def test_keyed_retry_distinct_key_actor_parent_and_absent_key_stay_separate() -> None:
    stores = _retry_owner_stores()
    owner = ResearchWriteOwner(**stores)
    parent_a = _canceled_parent(owner, "parent a")
    parent_b = _canceled_parent(owner, "parent b")
    ids = {
        owner.retry_research_experiment(parent_a, actor_id="tester", idempotency_key="k1")["experiment_id"],
        owner.retry_research_experiment(parent_a, actor_id="tester", idempotency_key="k2")["experiment_id"],
        owner.retry_research_experiment(parent_a, actor_id="other", idempotency_key="k1")["experiment_id"],
        owner.retry_research_experiment(parent_b, actor_id="tester", idempotency_key="k1")["experiment_id"],
    }
    assert len(ids) == 4
    no_key_1 = owner.retry_research_experiment(parent_a, actor_id="tester")
    no_key_2 = owner.retry_research_experiment(parent_a, actor_id="tester")
    blank_1 = owner.retry_research_experiment(parent_a, actor_id="tester", idempotency_key="  ")
    assert len({no_key_1["experiment_id"], no_key_2["experiment_id"], blank_1["experiment_id"]} | ids) == 7
    links = stores["tickets_store"].get("ticket-retry")["linked_experiments"]
    assert len(links) == len(set(links)) == 2 + 7


def test_keyed_retry_replay_still_rejects_ineligible_and_missing_parents() -> None:
    stores = _retry_owner_stores()
    owner = ResearchWriteOwner(**stores)
    active = owner.create_research_experiment(
        ticket_id="ticket-retry", experiment_name="active", strategy_selector={}, parameter_set={},
        run_config={}, launch_context={}, queued_at="2026-10-13T01:00:00Z",
    )["experiment_id"]
    assert owner.retry_research_experiment(active, actor_id="tester", idempotency_key="k1") is None
    assert owner.retry_research_experiment("exp-missing", actor_id="tester", idempotency_key="k1") is None
    assert len(stores["experiments_store"].list_all()) == 1


def test_keyed_retry_concurrent_replays_create_one_attempt_and_keep_all_links() -> None:
    import threading

    stores = _retry_owner_stores()
    parent = _canceled_parent(ResearchWriteOwner(**stores))
    barrier = threading.Barrier(8)
    results: List[Any] = []
    errors: List[BaseException] = []

    def worker(index: int) -> None:
        try:
            owner = ResearchWriteOwner(**stores)
            barrier.wait()
            # Four racers share one key; four use distinct keys on the same ticket.
            key = "shared" if index < 4 else f"distinct-{index}"
            results.append((key, owner.retry_research_experiment(parent, actor_id="tester", idempotency_key=key)))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert len(results) == 8
    shared_ids = {r["experiment_id"] for key, r in results if key == "shared"}
    assert len(shared_ids) == 1
    all_ids = {r["experiment_id"] for _, r in results}
    assert len(all_ids) == 5
    links = stores["tickets_store"].get("ticket-retry")["linked_experiments"]
    assert sorted(links) == sorted([parent, *all_ids])
    assert len(stores["experiments_store"].list_all()) == 1 + 5


def test_keyed_retry_failure_leaves_neither_attempt_nor_link_and_can_be_retried() -> None:
    stores = _retry_owner_stores()
    owner = ResearchWriteOwner(**stores)
    parent = _canceled_parent(owner)
    tickets = stores["tickets_store"]
    real_cas = tickets.compare_and_set

    def failing_cas(*args: Any, **kwargs: Any):
        raise RuntimeError("ticket link write failed")

    tickets.compare_and_set = failing_cas  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        owner.retry_research_experiment(parent, actor_id="tester", idempotency_key="k1")
    assert len(stores["experiments_store"].list_all()) == 1
    assert tickets.get("ticket-retry")["linked_experiments"] == [parent]

    tickets.compare_and_set = real_cas  # type: ignore[method-assign]
    recovered = owner.retry_research_experiment(parent, actor_id="tester", idempotency_key="k1")
    assert recovered["attempt_number"] == 2
    assert tickets.get("ticket-retry")["linked_experiments"] == [parent, recovered["experiment_id"]]
