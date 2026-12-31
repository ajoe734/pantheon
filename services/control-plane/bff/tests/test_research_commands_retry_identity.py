"""Focused tests for BFF retry_run credential, reason, and error propagation.

Verifies Acceptance #2, #3, #4, #5 of RESEARCH-TASK-REASON-AND-RETRY-IDENTITY-20261204:
- ``ResearchCommandsPort.retry_run`` sends the existing caller's Authorization
  Bearer credential, verified X-Tenant-Id, non-empty reason, and optional
  on_behalf_of operator id (no new secret minted or rotated).
- Missing reason or missing credential fails closed before HTTP dispatch.
- 401 and 403 responses from Research surface as errors, never as success.
- ``JobCommandAdapter`` and ``POST /bff/jobs/{job_id}/actions/retry`` forward
  the signed-in operator's credential and reason end-to-end to the real
  Research orchestrator service under strict JWT auth.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.control_plane.bff.auth.policy import (
    bff_error,
    extract_identity,
    require_operator_role,
    require_read_role,
)
from services.control_plane.bff.command_adapters import registry
from services.control_plane.bff.command_adapters.base import ActionUnavailableError
from services.control_plane.bff.command_adapters.job_adapter import JobCommandAdapter
from services.control_plane.bff.command_adapters.service import CommandAdapterService
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.core.owner_reads import (
    authorization as owner_authorization,
    selected_tenant as owner_selected_tenant,
)
from services.control_plane.bff.jobs.router import create_jobs_router
from services.control_plane.bff.models import CommandType, ObjectType, utc_now
from services.control_plane.bff.ports.research_commands import (
    ResearchCommandAuthError,
    ResearchCommandError,
    ResearchCommandsPort,
    create_research_commands_port,
)
from services.runtime_auth_inbound import encode_jwt_hs256

_SHARED_SECRET = "shared-bff-and-research-jwt-secret-0123456789"
_WRONG_SECRET = "wrong-jwt-secret-must-be-rejected-0123456789"
_ISSUER = "pantheon-dev-control-plane"
_AUDIENCE = "pantheon-dev-owners"


def _configure_shared_strict_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", _SHARED_SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", _ISSUER)
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("PANTHEON_BFF_MFA_REQUIRED", "false")
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", _SHARED_SECRET)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_ISSUER", _ISSUER)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_AUDIENCE", _AUDIENCE)


def _mint_jwt(
    *,
    sub: str = "pantheon-dev-operator",
    roles: Tuple[str, ...] = ("operator",),
    tenant_id: str = "tenant-dev",
    secret: str = _SHARED_SECRET,
) -> str:
    now = int(time.time())
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": list(roles),
            "tenant_id": tenant_id,
            "allowed_tenants": [tenant_id],
            "iss": _ISSUER,
            "aud": _AUDIENCE,
            "iat": now,
            "exp": now + 3600,
        },
        secret=secret,
    )


def test_retry_run_sends_authorization_tenant_reason_and_on_behalf_of() -> None:
    token = _mint_jwt(sub="operator-alice", tenant_id="tenant-dev")
    captured: List[Tuple[str, Dict[str, Any], Optional[Dict[str, str]]]] = []

    def mock_http_post(
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]],
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        captured.append((url, payload, headers))
        return 201, {
            "run_id": "rrun-002",
            "status": "queued",
            "attempt_number": 2,
            "parent_run_id": "rrun-001",
            "root_run_id": "rrun-001",
        }

    port = create_research_commands_port(base_url="http://research:8101", http_post=mock_http_post)
    result = port.retry_run(
        "rrun-001",
        reason="Retry after bounded cold-read deploy",
        on_behalf_of="operator-alice",
        auth_token=token,
        idempotency_key="retry-key-1",
    )
    assert result["run_id"] == "rrun-002"
    assert len(captured) == 1
    url, payload, headers = captured[0]
    assert url == "http://research:8101/api/research-orchestrator/runs/rrun-001/retry"
    assert headers == {
        "Authorization": f"Bearer {token}",
        "X-Tenant-Id": "tenant-dev",
    }
    assert payload["reason"] == "Retry after bounded cold-read deploy"
    assert payload["on_behalf_of"] == "operator-alice"
    assert payload["idempotency_key"] == "retry-key-1"
    assert "actor_id" not in payload


def test_retry_run_reads_existing_request_context_credential() -> None:
    token = _mint_jwt(sub="operator-ctx", tenant_id="tenant-dev")
    seen_headers: List[Optional[Dict[str, str]]] = []

    def mock_http_post(
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]],
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        seen_headers.append(headers)
        return 201, {"run_id": "rrun-003", "status": "queued"}

    port = ResearchCommandsPort(base_url="http://research:8101", http_post=mock_http_post)
    auth_tok = owner_authorization.set(f"Bearer {token}")
    tenant_tok = owner_selected_tenant.set("tenant-dev")
    try:
        port.retry_run("rrun-001", reason="Retry from active request context")
    finally:
        owner_selected_tenant.reset(tenant_tok)
        owner_authorization.reset(auth_tok)

    assert seen_headers == [{"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}]


def test_retry_run_fails_closed_without_reason_or_credential() -> None:
    called = []

    def should_not_call(url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]]):
        called.append((url, payload, headers))
        return 201, {}

    port = ResearchCommandsPort(base_url="http://research:8101", http_post=should_not_call)
    token = _mint_jwt()

    with pytest.raises(ResearchCommandError) as missing_reason:
        port.retry_run("rrun-001", reason="   ", auth_token=token)
    assert missing_reason.value.status_code == 422

    with pytest.raises(ResearchCommandAuthError) as missing_auth:
        port.retry_run("rrun-001", reason="Valid reason")
    assert missing_auth.value.status_code == 401
    assert called == []


@pytest.mark.parametrize("status_code", [401, 403])
def test_retry_run_and_job_adapter_surface_401_403_as_errors(status_code: int) -> None:
    token = _mint_jwt()

    def reject_post(
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]],
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        return status_code, {"detail": f"denied with {status_code}"}

    port = create_research_commands_port(base_url="http://research:8101", http_post=reject_post)
    with pytest.raises(ResearchCommandAuthError) as port_exc:
        port.retry_run("rrun-001", reason="Operator retry", auth_token=token)
    assert port_exc.value.status_code == status_code
    assert f"denied with {status_code}" in port_exc.value.message

    adapter = JobCommandAdapter(research_commands_port=port)
    with pytest.raises(ActionUnavailableError) as adapter_exc:
        adapter.execute(
            command_id="cmd-retry-auth-fail",
            command_type="JobAction",
            params={
                "action_id": "retry",
                "job_id": "job-orchestrator-rrun-001",
                "actor_id": "operator-a",
                "reason": "Operator retry",
            },
            auth_token=token,
        )
    assert adapter_exc.value.downstream_status == status_code
    assert adapter_exc.value.retryable is False


def test_bff_jobs_retry_route_end_to_end_with_real_strict_research_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_shared_strict_jwt(monkeypatch)
    from services.research import main as research_main
    from services.research.store import build_research_orchestrator_store

    data_dir = tmp_path / "research_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(data_dir))
    new_store = build_research_orchestrator_store(data_dir)
    monkeypatch.setattr(research_main, "store", new_store)
    research_client = TestClient(research_main.app)

    task = research_client.post(
        "/api/research-orchestrator/tasks",
        json={
            "title": "Template search retry e2e",
            "objective": "Verify BFF -> Research retry identity",
            "actor_id": "research-orchestrator",
            "constraints": {"tenant_id": "tenant-dev"},
        },
    ).json()
    run1 = research_client.post(
        f"/api/research-orchestrator/tasks/{task['task_id']}/runs",
        json={"adapter": "stub", "requested_mode": "stub", "dispatch_mode": "stub"},
    ).json()
    cancel_resp = research_client.post(
        f"/api/research-orchestrator/runs/{run1['run_id']}/cancel",
        json={"reason": "Initial halt", "actor_id": "operator-halt"},
    )
    assert cancel_resp.status_code == 200
    job_id = f"job-orchestrator-{run1['run_id']}"

    forwarded_calls: List[Tuple[str, Dict[str, Any], Optional[Dict[str, str]]]] = []

    def real_research_post(
        url: str,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]],
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        forwarded_calls.append((url, payload, headers))
        resp = research_client.post(urlsplit(url).path, json=payload, headers=headers or {})
        return resp.status_code, resp.json()

    adapter = JobCommandAdapter(
        research_commands_port=ResearchCommandsPort(
            base_url="http://isolated-research",
            http_post=real_research_post,
        )
    )
    monkeypatch.setattr(registry, "_DEFAULT_ADAPTERS", [adapter])

    class Reads:
        def get_job_bff(self, jid: str) -> Optional[Dict[str, Any]]:
            read_jwt = _mint_jwt(sub="op-reader", roles=("operator",), tenant_id="tenant-dev")
            resp = research_client.get(
                "/api/research-orchestrator/runs/" + jid.removeprefix("job-orchestrator-"),
                headers={"Authorization": f"Bearer {read_jwt}", "X-Tenant-Id": "tenant-dev"},
            )
            return {"job_id": jid, **resp.json()} if resp.status_code == 200 else None

    reads = Reads()
    cmd_store = CommandStore(str(tmp_path / "commands.jsonl"))
    service = CommandAdapterService(command_store=cmd_store, read_surface=reads, extract_identity=extract_identity)
    app = FastAPI()
    app.include_router(
        create_jobs_router(
            read_surface=reads,
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            require_operator_role=require_operator_role,
            bff_error=bff_error,
            utc_now=utc_now,
            page_slice=lambda rows, token, size: (rows, None),
            read_surface_meta=lambda *a, **k: {},
            dataset_surface_status=lambda *a, **k: {"status": "ok"},
            raise_if_read_surface_unavailable=lambda *a, **k: None,
            reject_body_idempotency_key=lambda body: None,
            resolve_final_idempotency_key=lambda key: key or "auto-key",
            submit_job_action=lambda jid, action, key, ident, body, **ctx: service.submit_resource_action(
                ObjectType.JOB, jid, action, key, ident, body, CommandType.JOB_ACTION, **ctx
            ),
        )
    )
    bff_client = TestClient(app)

    operator_jwt = _mint_jwt(sub="pantheon-dev-operator", roles=("operator",), tenant_id="tenant-dev")
    path = f"/bff/jobs/{job_id}/actions/retry"

    # 1. Missing reason -> 422 before admission.
    no_reason = bff_client.post(
        path,
        json={},
        headers={"Authorization": f"Bearer {operator_jwt}", "Idempotency-Key": "retry-no-reason"},
    )
    assert no_reason.status_code == 422
    assert forwarded_calls == []

    # 1b. Claimed cross-tenant tenant_id in body -> 403 TENANT_MISMATCH before admission.
    wrong_tenant = bff_client.post(
        path,
        json={"reason": "Retry with spoofed tenant", "tenant_id": "tenant-spoofed"},
        headers={
            "Authorization": f"Bearer {operator_jwt}",
            "X-Tenant-Id": "tenant-dev",
            "Idempotency-Key": "retry-wrong-tenant",
        },
    )
    assert wrong_tenant.status_code == 403, wrong_tenant.text
    assert forwarded_calls == []

    # 2. Valid signed-in operator credential + reason -> 202 and executed in strict Research.
    #    Caller-supplied actor_id and on_behalf_of in the request body must not override
    #    the signed-in operator identity.
    ok_resp = bff_client.post(
        path,
        json={
            "reason": "Operator approved retry after OOM fix",
            "actor_id": "spoofed-actor",
            "on_behalf_of": "spoofed-operator",
        },
        headers={
            "Authorization": f"Bearer {operator_jwt}",
            "X-Tenant-Id": "tenant-dev",
            "Idempotency-Key": "retry-ok-1",
        },
    )
    assert ok_resp.status_code == 202, ok_resp.text
    cmd_record = cmd_store.get_command_by_idempotency_key("retry-ok-1", operator_id="pantheon-dev-operator")
    assert cmd_record is not None
    assert cmd_record["status"] == "executed", cmd_record
    assert cmd_record["params"]["on_behalf_of"] == "pantheon-dev-operator"
    assert cmd_record["params"]["tenant_id"] == "tenant-dev"
    assert len(forwarded_calls) == 1
    _, sent_payload, sent_headers = forwarded_calls[0]
    assert sent_headers == {
        "Authorization": f"Bearer {operator_jwt}",
        "X-Tenant-Id": "tenant-dev",
    }
    assert sent_payload["reason"] == "Operator approved retry after OOM fix"
    assert sent_payload["on_behalf_of"] == "pantheon-dev-operator"

    new_run_id = cmd_record["result"]["domain_receipt"]["run_id"]
    persisted_new = research_main.store.get_run(new_run_id)
    assert persisted_new is not None
    assert persisted_new["retry"]["code"] == "run_retried"
    assert persisted_new["retry"]["actor"] == "pantheon-dev-operator"
    assert persisted_new["retry"]["on_behalf_of"] == "pantheon-dev-operator"
    assert persisted_new["retry"]["reason"] == "Operator approved retry after OOM fix"
    assert persisted_new["retry"]["parent_run_id"] == run1["run_id"]

    persisted_task = research_main.store.get_task(task["task_id"])
    assert persisted_task is not None
    assert "cancellation_fence" not in persisted_task
    assert persisted_task["cancellation_fence_cleared"]["actor"] == "pantheon-dev-operator"
    assert persisted_task["cancellation_fence_cleared"]["reason"] == "Operator approved retry after OOM fix"

    # 3. If Research rejects the bearer token (401/403) on retry, the command fails and is never marked executed.
    #    Keep the preflight job lookup from the verified read above so this exercises command-time 401 rejection
    #    (strict Research now also rejects unauthenticated/wrong-secret GET /runs/{id} reads).
    cached_job = reads.get_job_bff(job_id)
    assert cached_job is not None
    monkeypatch.setattr(reads, "get_job_bff", lambda jid: cached_job if jid == job_id else None)
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", _WRONG_SECRET)
    fail_resp = bff_client.post(
        path,
        json={"reason": "Retry when research rejects secret"},
        headers={
            "Authorization": f"Bearer {operator_jwt}",
            "X-Tenant-Id": "tenant-dev",
            "Idempotency-Key": "retry-auth-reject",
        },
    )
    assert fail_resp.status_code == 202
    failed_record = cmd_store.get_command_by_idempotency_key("retry-auth-reject", operator_id="pantheon-dev-operator")
    assert failed_record is not None
    assert failed_record["status"] == "failed", failed_record
    assert failed_record["error"]["downstream_status"] == 401
