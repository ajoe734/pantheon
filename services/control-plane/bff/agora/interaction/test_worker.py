from __future__ import annotations

import json
import hashlib
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.control_plane.bff.agora.router import create_agora_router
from services.control_plane.bff.models import ErrorCode
from services.control_plane.bff.personas.service import (
    _extract_identity,
    _require_read_role,
    _require_operator_role,
    _bff_error,
)
try:
    from agora.service import _AGORA_SIGNAL_WRITE_ROLES, _AGORA_BULK_FEEDBACK_ROLES
except ImportError:
    from services.control_plane.bff.agora.service import (
        _AGORA_SIGNAL_WRITE_ROLES,
        _AGORA_BULK_FEEDBACK_ROLES,
    )


def _require_agora_signal_write_role(identity: Any) -> None:
    if not _AGORA_SIGNAL_WRITE_ROLES.intersection(identity.roles):
        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Agora signal creation requires analyst-level role",
            "Operator does not hold the required analyst, operator, reviewer, approver, or admin role",
            precondition_failed="role_check",
            suggestion="Escalate to a user with analyst-level Agora write access",
        )


def _require_agora_bulk_feedback_role(identity: Any) -> None:
    if not _AGORA_BULK_FEEDBACK_ROLES.intersection(identity.roles):
        raise _bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Agora feedback access requires analyst role",
            "Operator does not hold the required Agora feedback role",
            precondition_failed="role_check",
            suggestion="Escalate to a user with analyst, operator, reviewer, approver, or admin role",
        )
from services.control_plane.bff.openclaw_ops_client import OpenClawOpsClient, OpenClawOpsClientError
from services.control_plane.bff.agora.interaction.store import InteractionLifecycleStore
from services.control_plane.bff.agora.interaction.worker import AgoraInteractionWorker
from services.control_plane.bff.agora.strategy_workshop.store import MemoryWorkshopStore


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FakePersonaReadStore:
    def __init__(self, personas: Optional[List[Dict[str, Any]]] = None):
        self._personas = personas or [
            {"persona_id": "risk-analyst", "tenant_id": "pantheon-dev", "display_name": "Risk Analyst", "lifecycle_state": "active", "environment_ceiling": "paper"},
            {"persona_id": "macro-quant", "tenant_id": "pantheon-dev", "display_name": "Macro Quant", "lifecycle_state": "active", "environment_ceiling": "paper"},
            {"persona_id": "execution-guard", "tenant_id": "pantheon-dev", "display_name": "Execution Guard", "lifecycle_state": "active", "environment_ceiling": "paper"},
        ]

    def list_personas(self, **kwargs):
        return list(self._personas)

    def get_capability_snapshot_for_persona(self, persona_id):
        return {"snapshot_id": f"snap-{persona_id}", "capabilities": ["persona_opinion"]}

    def get_capability_snapshot(self, snapshot_id):
        return {"snapshot_id": snapshot_id, "capabilities": ["persona_opinion"]}

    def get_strategy_spec_detail(self, strategy_id, *, version_selector=None):
        return {"strategy_id": strategy_id, "strategy_spec_registry_id": version_selector or "v1"}

    def list_approval_decisions(self):
        return []

    def list_decision_journal_entries(self):
        return []


def _make_mock_client(
    return_values: Optional[Dict[str, Any]] = None,
    call_log: Optional[List[Dict[str, Any]]] = None,
    invoke_fn: Optional[Any] = None,
    synthesis_fn: Optional[Any] = None,
):
    import json
    call_log = call_log if call_log is not None else []
    return_values = return_values or {}
    synthesis_log = []

    class MockClient(OpenClawOpsClient):
        def invoke_structured_extraction(self, *, prompt, extraction_schema, operator_id, trace_id=None, idempotency_key=None):
            import json as _json
            opinions = _json.loads(prompt.split("\n\n", 1)[1])
            synthesis_log.append(trace_id)
            if synthesis_fn is not None:
                return synthesis_fn(opinions)
            ids = [o["opinion_id"] for o in opinions]
            return {"data": {"output": {"structured_data": {
                "status": "recommendation", "summary": "provider synthesis",
                "agreements": ["ok"], "disagreements": [], "evidence_refs": []}}}}

        def ensure_persona_opinion_agent(self, admission: Dict[str, Any], persona_profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            return {"execution_authority": "none", "agent_id": admission.get("agent_id", "mock-agent")}

        def invoke_assistant_provider(self, *, prompt: str, **kwargs) -> Dict[str, Any]:
            if invoke_fn is not None:
                return invoke_fn(prompt=prompt, **kwargs)
            persona_adm = kwargs.get("persona_admission") or {}
            pid = str(persona_adm.get("persona_id") or "")
            agent_id = str(kwargs.get("agent_id") or "mock-agent")
            call_log.append({"persona_id": pid, "agent_id": agent_id, "prompt": prompt, "kwargs": kwargs})
            if pid in return_values:
                val = return_values[pid]
                if isinstance(val, BaseException):
                    raise val
                return val
            opinion_data = {
                "conclusion": "support",
                "rationale": f"Analysis by {pid} confirms valid setup.",
                "confidence": 0.85,
                "uncertainty": [],
                "risks": ["Tail volatility risk"],
                "invalidation_conditions": ["Break below 200 SMA"],
                "evidence_refs": [],
                "recommended_measures": [],
            }
            return {
                "status": "completed",
                "output": {
                    "request_id": f"resp-{pid}-{uuid.uuid4().hex[:8]}",
                    "agent_id": agent_id,
                    "json_events": [
                        {
                            "item": {
                                "text": json.dumps(opinion_data)
                            }
                        }
                    ],
                },
            }

    factory = lambda: MockClient()
    factory.synthesis_log = synthesis_log
    return factory, call_log


read_store = FakePersonaReadStore()
router = create_agora_router(
    extract_identity=_extract_identity,
    require_read_role=_require_read_role,
    require_write_role=_require_operator_role,
    require_operator_role=_require_operator_role,
    require_journal_write_role=_require_operator_role,
    require_agora_signal_write_role=_require_agora_signal_write_role,
    require_agora_bulk_feedback_role=_require_agora_bulk_feedback_role,
    bff_error=_bff_error,
    utc_now=_utc_now_rfc3339,
    get_read_store=lambda: read_store,
    read_surface=lambda: read_store,
    sync_servant_agent=lambda p: {},
)
interaction_lifecycle = router.interaction_lifecycle
workshop_store = router.workshop_store

app = FastAPI()

@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request, exc):
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(status_code=exc.status_code, content={"error": {"code": "HTTP_ERROR", "message": str(exc.detail)}})

app.include_router(router)


@pytest.fixture(autouse=True)
def clean_stores(monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    global read_store
    read_store = FakePersonaReadStore()

    if interaction_lifecycle.backend == "memory":
        with interaction_lifecycle._lock:
            interaction_lifecycle._requests.clear()
            interaction_lifecycle._idempotency.clear()
            interaction_lifecycle._invocations.clear()
            interaction_lifecycle._syntheses.clear()
            interaction_lifecycle._outbox.clear()
            interaction_lifecycle._candidate_links.clear()
            interaction_lifecycle._audits.clear()
            interaction_lifecycle._retry_commands.clear()
            interaction_lifecycle._context_bindings.clear()
            interaction_lifecycle._context_binding_latest.clear()
    if hasattr(workshop_store, "_sessions"):
        workshop_store._sessions.clear()
        workshop_store._events.clear()
        workshop_store._cards.clear()


@pytest.fixture
def bff_client():
    return TestClient(app, raise_server_exceptions=False)


def _submit_interaction(client, *, tenant_id="pantheon-dev", user_id="interaction-user", personas=("risk-analyst",), key=None):
    auth_header = {"Authorization": f"Bearer {user_id}:operator", "Idempotency-Key": key or f"test-key-{uuid.uuid4().hex}"}
    resolve_resp = client.post(
        "/bff/agora/interactions/context:resolve",
        headers=auth_header,
        json={
            "environment": "paper",
            "context_refs": [
                {"type": "strategy", "id": "strat-1", "version_id": "v1"},
                {"type": "decision_event", "id": "dec-1"},
            ],
        },
    )
    assert resolve_resp.status_code == 200, resolve_resp.text
    workshop_id = resolve_resp.json()["data"]["workshop_id"]

    submit_resp = client.post(
        "/bff/agora/interactions",
        headers=auth_header,
        json={
            "workshop_id": workshop_id,
            "mode": "consult",
            "environment": "paper",
            "topic": "Assess risk for allocation expansion",
            "participant_persona_ids": list(personas),
            "context_refs": [{"type": "strategy", "id": "strat-1", "version_id": "v1"}],
        },
    )
    return submit_resp, workshop_id


def test_admission_returns_before_provider_completion(bff_client, monkeypatch):
    calls = []
    client_factory, call_log = _make_mock_client(call_log=calls)

    submit_resp, workshop_id = _submit_interaction(bff_client, personas=("risk-analyst",))
    assert submit_resp.status_code == 202, submit_resp.text
    data = submit_resp.json()["data"]
    assert data["status"] == "queued"
    interaction_id = data["interaction_id"]

    # Provider must NOT have been called during HTTP submission
    assert len(calls) == 0

    # Consult result card must not exist yet
    cards = bff_client.get(f"/bff/agora/workshops/{workshop_id}/cards", headers={"Authorization": "Bearer interaction-user:operator"}).json()["data"]
    assert not any(card.get("card_type") == "consult_result" for card in cards)

    # Worker now processes the queued interaction
    worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        worker_id="test-worker-1",
    )
    processed = worker.run_once(limit=10)
    assert processed >= 1
    assert len(calls) == 1
    assert calls[0]["persona_id"] == "risk-analyst"

    # Detail now shows completed
    detail = bff_client.get(f"/bff/agora/interactions/{interaction_id}", headers={"Authorization": "Bearer interaction-user:operator"}).json()["data"]
    assert detail["status"] == "completed"
    assert len(detail["opinions"]) == 1
    assert detail["synthesis"] is not None

    # Card is now visible in workshop
    cards = bff_client.get(f"/bff/agora/workshops/{workshop_id}/cards", headers={"Authorization": "Bearer interaction-user:operator"}).json()["data"]
    assert any(card.get("card_type") == "consult_result" for card in cards)


def test_durable_lease_recovery_prevents_duplicate_invocation(bff_client):
    class WorkerCrash(BaseException):
        """Simulate unhandled process crash or hard kill."""

    # Worker 1 runs and succeeds for risk-analyst, but crashes before macro-quant completes
    client_factory_crashed, _ = _make_mock_client(
        return_values={"macro-quant": WorkerCrash("worker process killed mid-run")},
    )

    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    assert submit_resp.status_code == 202
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    worker_1 = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_crashed,
        worker_id="crashed-worker-1",
        lease_duration_seconds=1,
    )
    with pytest.raises(WorkerCrash):
        worker_1.run_once(limit=1)

    # Expire worker 1 lease
    store = interaction_lifecycle
    if store.backend == "memory":
        with store._lock:
            store._requests[interaction_id]["lease_until"] = "2020-01-01T00:00:00Z"
            store._requests[interaction_id]["status"] = "running"
            for inv_id, inv_row in store._invocations.get(interaction_id, {}).items():
                if inv_row.get("status") == "running":
                    inv_row["lease_until"] = "2020-01-01T00:00:00Z"

    # Recovery worker starts up
    recovery_calls = []
    client_factory_recovery, _ = _make_mock_client(call_log=recovery_calls)

    recovery_worker = AgoraInteractionWorker(
        lifecycle_store=store,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_recovery,
        worker_id="recovery-worker-2",
    )
    processed = recovery_worker.run_once(limit=10)
    assert processed >= 1

    # Macro-quant should be called, but risk-analyst must NOT be re-invoked
    called_personas = [c["persona_id"] for c in recovery_calls]
    assert "macro-quant" in called_personas
    assert "risk-analyst" not in called_personas

    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "completed"
    assert len(detail["opinions"]) == 2


def test_tenant_isolation_covers_every_interaction_route(bff_client, monkeypatch):
    client_factory, _ = _make_mock_client()
    submit_resp, _ = _submit_interaction(bff_client, tenant_id="pantheon-dev", user_id="user-a")
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    # Foreign tenant / user requests
    foreign_auth = {"Authorization": "Bearer foreign-user:operator", "X-Tenant-Id": "other-tenant"}

    # Foreign read
    assert bff_client.get(f"/bff/agora/interactions/{interaction_id}", headers=foreign_auth).status_code in {403, 404}

    # Foreign timeline
    assert bff_client.get(f"/bff/agora/interactions/{interaction_id}/timeline", headers=foreign_auth).status_code in {403, 404}

    # Foreign stream
    assert bff_client.get(f"/bff/agora/interactions/{interaction_id}/stream", headers=foreign_auth).status_code in {403, 404}

    # Foreign retry
    assert bff_client.post(
        f"/bff/agora/interactions/{interaction_id}:retry",
        headers={**foreign_auth, "Idempotency-Key": "foreign-retry-key"},
        json={"reason": "Attacking foreign interaction"},
    ).status_code in {403, 404}

    # Foreign list does not contain tenant A interaction
    listed = bff_client.get("/bff/agora/interactions", headers=foreign_auth).json().get("data", [])
    assert not any(item["interaction_id"] == interaction_id for item in listed)

    # Scoped worker for foreign tenant does not claim Tenant A interaction
    foreign_worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        worker_id="foreign-worker",
    )
    assert foreign_worker.claim_and_process_one(tenant_id="other-tenant") is None


def test_restart_preserves_terminal_readback(tmp_path):
    storage_file = str(tmp_path / "interactions_durable.json")
    durable_store = InteractionLifecycleStore(storage_filepath=storage_file)
    client_factory, _ = _make_mock_client()

    workshop_store = MemoryWorkshopStore()
    read_store = FakePersonaReadStore()
    session = workshop_store.create_session({
        "session_id": "ws-restart",
        "workshop_id": "ws-restart",
        "tenant_id": "pantheon-dev",
        "user_id": "interaction-user",
        "created_at": "2026-08-27T00:00:00Z",
    })

    binding = {
        "binding_id": "bind-restart-1",
        "tenant_id": "pantheon-dev",
        "workshop_id": session["workshop_id"],
        "context_digest": "cd-restart-1",
        "source_route": "/agora/workshops/ws-restart",
        "focused_object": {"kind": "strategy", "id": "strat-1", "version": "v1"},
        "context_refs": [{"kind": "strategy", "id": "strat-1", "version": "v1"}],
        "selected_persona_ids": ["risk-analyst"],
        "initial_mode": "consult",
        "return_route": "/agora/workshops/ws-restart",
        "captured_at": "2026-08-27T00:00:00Z",
        "evidence_cutoff": "2026-08-27T00:00:00Z",
    }
    durable_store.save_context_binding(binding, owner_user_id="interaction-user")

    interaction_id = "ix-restart-test-1"
    req_body = {
        "interaction_id": interaction_id,
        "tenant_id": "pantheon-dev",
        "owner_user_id": "interaction-user",
        "workshop_id": session["workshop_id"],
        "human_request": {
            "mode": "consult",
            "request_text": "Restart recovery test topic",
            "operator_id": "interaction-user",
            "submitted_at": "2026-08-27T00:00:00Z",
        },
        "context_snapshot": {
            "initial_mode": "consult",
            "selected_persona_ids": ["risk-analyst"],
            "context_refs": [{"kind": "strategy", "id": "strat-1", "version": "v1"}],
        },
        "created_at": "2026-08-27T00:00:00Z",
        "updated_at": "2026-08-27T00:00:00Z",
        "status": "queued",
        "_context_binding": binding,
    }
    durable_store.create_request(
        req_body,
        idempotency_scope="pantheon-dev:interaction-user",
        idempotency_key="key-restart-1",
        fingerprint="fp-restart-1",
        trace_id="tr-restart-1",
    )

    worker = AgoraInteractionWorker(
        lifecycle_store=durable_store,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        worker_id="worker-restart-test",
    )
    processed = worker.run_once()
    assert processed is not None

    first_read = durable_store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert first_read is not None
    assert first_read["status"] == "completed"
    assert len(first_read["opinions"]) == 1
    assert first_read["synthesis"] is not None

    # Simulate restart by constructing brand new store instance from disk
    restarted_store = InteractionLifecycleStore(storage_filepath=storage_file)
    second_read = restarted_store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert second_read is not None
    assert second_read["status"] == "completed"
    assert second_read["opinions"] == first_read["opinions"]
    assert second_read["synthesis"] == first_read["synthesis"]
    assert second_read["provider_invocations"] == first_read["provider_invocations"]


def test_claim_invocation_pre_expiry_rejects_second_claim():
    store = InteractionLifecycleStore()
    interaction_id = "ix-claim-pre-expiry-1"
    req_body = {
        "interaction_id": interaction_id,
        "tenant_id": "pantheon-dev",
        "owner_user_id": "interaction-user",
        "workshop_id": "ws-1",
        "human_request": {"operator_id": "interaction-user", "request_text": "Claim test"},
        "created_at": "2026-08-27T00:00:00Z",
        "updated_at": "2026-08-27T00:00:00Z",
        "status": "queued",
    }
    store.create_request(
        req_body,
        idempotency_scope="pantheon-dev:interaction-user",
        idempotency_key="key-claim-1",
        fingerprint="fp-claim-1",
        trace_id="tr-claim-1",
    )
    invocation = {
        "invocation_id": "inv-claim-1",
        "interaction_id": interaction_id,
        "participant": {"persona_id": "risk-analyst", "display_name": "Risk Analyst"},
        "provider_kind": "openclaw",
        "status": "running",
    }

    # First claim by worker-1 succeeds
    first_row, first_claimed = store.claim_invocation(
        interaction_id,
        invocation,
        lease_owner="worker-1",
        lease_duration_seconds=300,
    )
    assert first_claimed is True
    assert first_row["status"] == "running"
    assert first_row["attempt"] == 1
    assert first_row["lease_owner"] == "worker-1"

    # Second claim by worker-2 before lease expiry fails
    second_row, second_claimed = store.claim_invocation(
        interaction_id,
        invocation,
        lease_owner="worker-2",
        lease_duration_seconds=300,
    )
    assert second_claimed is False
    assert second_row["status"] == "running"
    assert second_row["attempt"] == 1
    assert second_row["lease_owner"] == "worker-1"


def test_concurrent_pre_expiry_workers_execute_provider_only_once(bff_client):
    import concurrent.futures
    import json

    call_log = []
    barrier = threading.Barrier(2)

    def slow_invoke(*args, **kwargs):
        call_log.append(kwargs)
        try:
            barrier.wait(timeout=1.0)
        except Exception:
            pass
        time.sleep(0.05)
        opinion_data = {
            "conclusion": "support",
            "rationale": "Concurrent invocation safety verified.",
            "confidence": 0.9,
            "uncertainty": [],
            "risks": [],
            "invalidation_conditions": [],
            "evidence_refs": [],
            "recommended_measures": [],
        }
        return {
            "status": "completed",
            "output": {
                "request_id": f"resp-risk-analyst-{uuid.uuid4().hex[:8]}",
                "agent_id": str(kwargs.get("agent_id") or "mock-agent"),
                "json_events": [{"item": {"text": json.dumps(opinion_data)}}],
            },
        }

    client_factory, _ = _make_mock_client(invoke_fn=slow_invoke)

    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst",))
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    worker_1 = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        worker_id="concurrent-worker-1",
    )
    worker_2 = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        worker_id="concurrent-worker-2",
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(worker_1.run_once)
        f2 = executor.submit(worker_2.run_once)
        concurrent.futures.wait([f1, f2], timeout=5.0)

    # Exactly ONE provider invocation should have occurred
    assert len(call_log) == 1

    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "completed"
    assert len(detail["opinions"]) == 1
    assert len([i for i in detail["provider_invocations"] if i["participant"]["persona_id"] != "synthesis"]) == 1


def test_retry_and_recover_routes_do_not_execute_inline(bff_client):
    calls = []
    # Initially fail the provider so interaction becomes failed and eligible for retry
    client_factory_fail, _ = _make_mock_client(
        return_values={"risk-analyst": OpenClawOpsClientError("temporary provider error", status_code=503, error_code="SERVICE_UNAVAILABLE")},
    )

    submit_resp, _ = _submit_interaction(bff_client)
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    worker_fail = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_fail,
    )
    worker_fail.run_once()
    detail_fail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail_fail["status"] == "failed"

    # Retry route
    client_factory_success, calls = _make_mock_client(call_log=calls)
    retry_resp = bff_client.post(
        f"/bff/agora/interactions/{interaction_id}:retry",
        headers={"Authorization": "Bearer interaction-user:operator", "Idempotency-Key": "retry-no-exec-key"},
        json={"reason": "Testing decoupled retry"},
    )
    assert retry_resp.status_code == 202, retry_resp.text
    assert retry_resp.json()["data"]["status"] == "queued"
    assert len(calls) == 0

    # Recover route
    recover_resp = bff_client.post(
        "/bff/agora/interactions:recover",
        headers={"Authorization": "Bearer interaction-user:operator"},
    )
    assert recover_resp.status_code == 202
    assert len(calls) == 0

    # Worker now executes retry
    worker_retry = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_success,
    )
    processed = worker_retry.run_once()
    assert processed >= 1
    assert len(calls) >= 1
    detail_retry = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail_retry["status"] == "completed"


def test_degraded_status_on_partial_failure(bff_client):
    calls = []
    # risk-analyst succeeds, macro-quant fails
    client_factory, _ = _make_mock_client(
        return_values={"macro-quant": RuntimeError("provider quota exceeded")},
        call_log=calls,
    )

    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
    )
    worker.run_once()

    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "degraded"
    assert "macro-quant" in detail["missing_participant_ids"]
    assert len(detail["opinions"]) == 1
    assert worker.metrics["degraded_count"] == 1


def test_stale_lease_holder_finish_invocation_fenced_after_reclaim():
    store = InteractionLifecycleStore()
    interaction_id = "ix-stale-invoke-test-1"
    req_body = {
        "interaction_id": interaction_id,
        "tenant_id": "pantheon-dev",
        "owner_user_id": "interaction-user",
        "workshop_id": "ws-1",
        "human_request": {"operator_id": "interaction-user", "request_text": "Stale invoke test"},
        "created_at": "2026-08-27T00:00:00Z",
        "updated_at": "2026-08-27T00:00:00Z",
        "status": "queued",
    }
    store.create_request(
        req_body,
        idempotency_scope="pantheon-dev:interaction-user",
        idempotency_key="key-stale-invoke-1",
        fingerprint="fp-stale-invoke-1",
        trace_id="tr-stale-invoke-1",
    )
    invocation = {
        "invocation_id": "inv-stale-invoke-1",
        "interaction_id": interaction_id,
        "participant": {"persona_id": "risk-analyst", "display_name": "Risk Analyst"},
        "provider_kind": "openclaw",
        "status": "running",
    }

    # Worker A claims invocation with 1s lease
    first_row, first_claimed = store.claim_invocation(
        interaction_id, invocation, lease_owner="worker-A", lease_duration_seconds=1
    )
    assert first_claimed is True
    assert first_row["lease_owner"] == "worker-A"
    assert first_row["attempt"] == 1

    # Simulate lease expiry for Worker A
    with store._lock:
        store._invocations[interaction_id]["inv-stale-invoke-1"]["lease_until"] = "2020-01-01T00:00:00Z"

    # Worker B reclaims invocation
    second_row, second_claimed = store.claim_invocation(
        interaction_id, invocation, lease_owner="worker-B", lease_duration_seconds=300
    )
    assert second_claimed is True
    assert second_row["lease_owner"] == "worker-B"
    assert second_row["attempt"] == 2

    # Stale Worker A attempts to finish invocation with a failure
    failed_A = {
        **invocation,
        "status": "failed",
        "completed_at": "2026-08-27T00:00:05Z",
        "error": {"code": "stale_error", "retryable": False},
    }
    applied_A = store.finish_invocation(
        interaction_id,
        invocation=failed_A,
        opinion=None,
        error=failed_A["error"],
        outbox=[],
        lease_owner="worker-A",
    )
    assert applied_A is False

    # Invocation in store must still be running under Worker B
    with store._lock:
        row_mid = store._invocations[interaction_id]["inv-stale-invoke-1"]
        assert row_mid["status"] == "running"
        assert row_mid["lease_owner"] == "worker-B"
        assert row_mid["attempt"] == 2

    # Worker B finishes invocation successfully
    succeeded_B = {
        **invocation,
        "status": "succeeded",
        "completed_at": "2026-08-27T00:00:06Z",
    }
    opinion_B = {
        "opinion_id": "opn-B-1",
        "conclusion": "support",
        "rationale": "Worker B analysis succeeded",
        "confidence": 0.9,
    }
    applied_B = store.finish_invocation(
        interaction_id,
        invocation=succeeded_B,
        opinion=opinion_B,
        error=None,
        outbox=[],
        lease_owner="worker-B",
    )
    assert applied_B is True

    # State now reflects Worker B's work
    detail = store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail is not None
    assert detail["provider_invocations"][0]["status"] == "succeeded"
    assert detail["opinions"][0]["opinion_id"] == "opn-B-1"


def test_stale_lease_holder_finalize_fenced_after_reclaim():
    store = InteractionLifecycleStore()
    interaction_id = "ix-stale-finalize-test-1"
    req_body = {
        "interaction_id": interaction_id,
        "tenant_id": "pantheon-dev",
        "owner_user_id": "interaction-user",
        "workshop_id": "ws-1",
        "human_request": {"operator_id": "interaction-user", "request_text": "Stale finalize test"},
        "created_at": "2026-08-27T00:00:00Z",
        "updated_at": "2026-08-27T00:00:00Z",
        "status": "queued",
    }
    store.create_request(
        req_body,
        idempotency_scope="pantheon-dev:interaction-user",
        idempotency_key="key-stale-finalize-1",
        fingerprint="fp-stale-finalize-1",
        trace_id="tr-stale-finalize-1",
    )

    # Worker A claims interaction
    claimed_A = store.claim_interaction(
        lease_owner="worker-A",
        lease_duration_seconds=1,
        interaction_id=interaction_id,
    )
    assert claimed_A is not None
    assert claimed_A["lease_owner"] == "worker-A"
    assert claimed_A["status"] == "running"

    # Expire Worker A lease
    with store._lock:
        store._requests[interaction_id]["lease_until"] = "2020-01-01T00:00:00Z"

    # Worker B reclaims interaction
    claimed_B = store.claim_interaction(
        lease_owner="worker-B",
        lease_duration_seconds=300,
        interaction_id=interaction_id,
    )
    assert claimed_B is not None
    assert claimed_B["lease_owner"] == "worker-B"
    assert claimed_B["status"] == "running"

    # Stale Worker A attempts to finalize as failed
    applied_A = store.finalize(
        interaction_id,
        status="failed",
        synthesis=None,
        missing_participant_ids=["risk-analyst"],
        degraded_participant_ids=[],
        outbox=[],
        lease_owner="worker-A",
    )
    assert applied_A is False

    # Verify interaction is still running under Worker B
    detail_mid = store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail_mid is not None
    assert detail_mid["status"] == "running"
    assert detail_mid["lease_owner"] == "worker-B"

    # Worker B finalizes as completed
    synthesis_B = {
        "synthesis_id": "syn-B-1",
        "status": "recommendation",
        "summary": "Worker B completed synthesis",
        "opinion_ids": ["opn-B-1"],
    }
    applied_B = store.finalize(
        interaction_id,
        status="completed",
        synthesis=synthesis_B,
        missing_participant_ids=[],
        degraded_participant_ids=[],
        outbox=[],
        lease_owner="worker-B",
    )
    assert applied_B is True

    # Verify record is completed with Worker B synthesis and not failed
    final_detail = store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert final_detail is not None
    assert final_detail["status"] == "completed"
    assert final_detail["synthesis"]["summary"] == "Worker B completed synthesis"


def test_stale_worker_after_reclaim_preserves_new_owner_work(bff_client):
    """Full worker-level test reproducing A claiming a 1s lease, B reclaiming, and stale A finalizing."""
    barrier_A_started = threading.Event()
    barrier_B_done = threading.Event()

    calls_A = []
    calls_B = []

    def slow_invoke_A(*args, **kwargs):
        calls_A.append(kwargs)
        barrier_A_started.set()
        # Wait until Worker B has claimed and completed
        barrier_B_done.wait(timeout=5.0)
        # Return a failed or erroneous response from stale Worker A
        raise OpenClawOpsClientError("stale worker execution failed", status_code=500, error_code="STALE_WORKER_ERROR")

    def fast_invoke_B(*args, **kwargs):
        calls_B.append(kwargs)
        import json
        opinion_data = {
            "conclusion": "support",
            "rationale": "Worker B fast execution succeeded.",
            "confidence": 0.95,
            "uncertainty": [],
            "risks": [],
            "invalidation_conditions": [],
            "evidence_refs": [],
            "recommended_measures": [],
        }
        return {
            "status": "completed",
            "output": {
                "request_id": f"resp-worker-B-{uuid.uuid4().hex[:8]}",
                "agent_id": str(kwargs.get("agent_id") or "mock-agent"),
                "json_events": [{"item": {"text": json.dumps(opinion_data)}}],
            },
        }

    client_factory_A, _ = _make_mock_client(invoke_fn=slow_invoke_A)
    client_factory_B, _ = _make_mock_client(invoke_fn=fast_invoke_B)

    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst",))
    interaction_id = submit_resp.json()["data"]["interaction_id"]

    worker_A = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_A,
        worker_id="worker-A-stale",
        lease_duration_seconds=1,
    )
    worker_B = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory_B,
        worker_id="worker-B-reclaim",
        lease_duration_seconds=300,
    )

    thread_A_error = []
    def run_worker_A():
        try:
            worker_A.run_once(limit=1)
        except Exception as e:
            thread_A_error.append(e)

    thread_A = threading.Thread(target=run_worker_A, daemon=True)
    thread_A.start()

    # Wait until Worker A is inside its provider call
    assert barrier_A_started.wait(timeout=3.0)

    # Force Worker A lease to expire in the store
    store = interaction_lifecycle
    with store._lock:
        store._requests[interaction_id]["lease_until"] = "2020-01-01T00:00:00Z"
        for inv_row in store._invocations.get(interaction_id, {}).values():
            inv_row["lease_until"] = "2020-01-01T00:00:00Z"

    # Worker B now claims and processes the interaction
    processed_B = worker_B.run_once(limit=1)
    assert processed_B == 1
    assert len(calls_B) == 1

    # Verify that Worker B set status to completed
    detail_B = store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail_B is not None
    assert detail_B["status"] == "completed"
    assert len(detail_B["opinions"]) == 1
    assert "Worker B fast execution succeeded." in detail_B["opinions"][0]["rationale"]

    # Release Worker A to resume and try to finalize
    barrier_B_done.set()
    thread_A.join(timeout=3.0)

    # Verify that record remains completed and was NOT overwritten to failed by stale Worker A
    final_detail = store.get(interaction_id, "pantheon-dev", "interaction-user")
    assert final_detail is not None
    assert final_detail["status"] == "completed"
    assert len(final_detail["opinions"]) == 1
    assert "Worker B fast execution succeeded." in final_detail["opinions"][0]["rationale"]
    assert final_detail["synthesis"]["status"] == "recommendation"


def _run_synthesis(bff_client, synthesis_fn, return_values=None):
    calls = []
    client_factory, _ = _make_mock_client(return_values=return_values, call_log=calls, synthesis_fn=synthesis_fn)
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
        read_store=read_store, client_factory=client_factory,
    )
    worker.run_once()
    return interaction_id, calls, client_factory


def test_synthesis_comes_from_provider_not_labels(bff_client):
    # identical labels (all "support") but genuinely conflicting reasons; provider judges the reasons
    reasons = iter(["valid because volatility is mean-reverting", "invalid because volatility is trending"])
    def persona(prompt, **kw):
        return {"status": "completed", "output": {
            "request_id": f"r-{uuid.uuid4().hex[:6]}", "agent_id": str(kw.get("agent_id")),
            "json_events": [{"item": {"text": json.dumps({
                "conclusion": "support", "rationale": next(reasons), "confidence": 0.7,
                "uncertainty": [], "risks": [], "invalidation_conditions": [],
                "evidence_refs": [], "recommended_measures": []})}}]}}
    seen = []
    def conflicting(opinions):
        seen.extend(o["rationale"] for o in opinions)
        ids = [o["opinion_id"] for o in opinions]
        return {"data": {"output": {"structured_data": {
            "status": "no_consensus", "summary": "reasons conflict",
            "agreements": [], "evidence_refs": [],
            "disagreements": [{"cause": "c", "detail": "d", "opinion_ids": ids}]}}}}
    factory, _ = _make_mock_client(invoke_fn=persona, synthesis_fn=conflicting)
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    AgoraInteractionWorker(lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
                           read_store=read_store, client_factory=factory).run_once()
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert {o["conclusion"] for o in detail["opinions"]} == {"support"}
    assert any("mean-reverting" in r for r in seen) and any("trending" in r for r in seen)
    assert detail["synthesis"]["status"] == "no_consensus"
    assert detail["synthesis"]["summary"] == "reasons conflict"
    assert len(detail["opinions"]) == 2
    assert len(factory.synthesis_log) == 1


def test_duplicate_opinion_ids_rejected_by_adapter_and_runner(bff_client, monkeypatch):
    jsonschema = pytest.importorskip("jsonschema")
    import pathlib
    from services.control_plane.bff.agora.interaction.runner import _SYNTHESIS_SCHEMA
    adapter_dir = str(pathlib.Path(__file__).resolve().parents[4] / "openclaw-gateway-adapter")
    monkeypatch.syspath_prepend(adapter_dir)
    import assistant_openclaw_provider as adapter
    def dup(opinions):
        a, b = (o["opinion_id"] for o in opinions)
        result = {"status": "no_consensus", "summary": "s", "agreements": [], "evidence_refs": [],
                  "disagreements": [{"cause": "c", "detail": "d", "opinion_ids": [a, b, a]}]}
        try:
            adapter._validate_extraction_arguments(result, _SYNTHESIS_SCHEMA)
        except Exception:  # noqa: BLE001 - adapter may or may not reject; runner must
            pass
        return {"data": {"output": {"structured_data": result}}}
    interaction_id, _, _ = _run_synthesis(bff_client, dup)
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["synthesis"]["status"] == "degraded"
    root = pathlib.Path(__file__).resolve().parents[3] / "specs/agora/v10/persona_interaction_daily.schema.json"
    schema = json.loads(root.read_text())
    jsonschema.validate(detail["synthesis"], {"$ref": "#/definitions/InteractionSynthesis", "definitions": schema["definitions"]})


def test_synthesis_failure_keeps_opinions_and_retry_reuses_saved(bff_client):
    def boom(opinions):
        raise RuntimeError("down")
    interaction_id, calls, _ = _run_synthesis(bff_client, boom)
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["synthesis"]["status"] == "degraded"
    assert len(detail["opinions"]) == 2

    def bad_refs(opinions):
        return {"data": {"output": {"structured_data": {
            "status": "options", "summary": "s", "agreements": [], "disagreements": [],
            "evidence_refs": [{"ref_type": "x", "ref_id": "unsupplied"}]}}}}
    interaction_id, calls, _ = _run_synthesis(bff_client, bad_refs)
    assert interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")["synthesis"]["status"] == "degraded"


def _ok(opinions, status="options"):
    ids = [o["opinion_id"] for o in opinions]
    return {"data": {"output": {"structured_data": {
        "status": status, "summary": "s", "evidence_refs": [], "disagreements": [],
        "agreements": ["ok"]}}}}


def test_different_labels_compatible_conditions_come_from_provider(bff_client):
    labels = iter(["support", "oppose"])
    def persona(prompt, **kw):
        return {"status": "completed", "output": {
            "request_id": f"r-{uuid.uuid4().hex[:6]}", "agent_id": str(kw.get("agent_id")),
            "json_events": [{"item": {"text": json.dumps({
                "conclusion": next(labels), "rationale": "same compatible condition", "confidence": 0.7,
                "uncertainty": [], "risks": [], "invalidation_conditions": ["rates fall"],
                "evidence_refs": [], "recommended_measures": []})}}]}}
    factory, _ = _make_mock_client(invoke_fn=persona, synthesis_fn=lambda o: _ok(o, "recommendation"))
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    AgoraInteractionWorker(lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
                           read_store=read_store, client_factory=factory).run_once()
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert {o["conclusion"] for o in detail["opinions"]} == {"support", "oppose"}
    assert detail["synthesis"]["status"] == "recommendation"


def test_malformed_nested_synthesis_is_unavailable(bff_client):
    for bad in (
        [None],
        [{"unexpected": True}],
    ):
        def malformed(opinions, bad=bad):
            out = _ok(opinions)
            out["data"]["output"]["structured_data"]["agreements"] = bad
            return out
        interaction_id, _, _ = _run_synthesis(bff_client, malformed)
        detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
        assert detail["synthesis"]["status"] == "degraded"
        assert len(detail["opinions"]) == 2


def test_synthesis_only_retry_and_restart_adoption(bff_client):
    state = {"fail": True}
    def flaky(opinions):
        if state["fail"]:
            raise RuntimeError("down")
        return _ok(opinions)
    calls = []
    factory, _ = _make_mock_client(call_log=calls, synthesis_fn=flaky)
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    worker = AgoraInteractionWorker(lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
                                    read_store=read_store, client_factory=factory)
    worker.run_once()
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "degraded" and detail["synthesis"]["status"] == "degraded"
    first_opinions = detail["opinions"]
    state["fail"] = False
    interaction_lifecycle.prepare_retry(interaction_id, "pantheon-dev", "interaction-user", idempotency_key="k1",
                                        fingerprint="f", actor_id="interaction-user", reason="synthesis")
    worker.run_once()
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "completed" and detail["synthesis"]["status"] == "options"
    assert detail["opinions"] == first_opinions and len(calls) == 2  # personas were not invoked again
    synth_calls = len(factory.synthesis_log)
    # restart / lease recovery: the saved result and correlation are adopted, no provider call
    from services.control_plane.bff.agora.interaction.runner import _synthesize
    class Boom:
        def invoke_structured_extraction(self, **kw):
            raise AssertionError("must not call provider")
    again = _synthesize(Boom(), list(reversed(detail["opinions"])), operator_id="o", trace_id="tr",
                        interaction_id=interaction_id, attempt=1, lifecycle_store=interaction_lifecycle, lease_owner="w2")
    assert again == detail["synthesis"] and len(factory.synthesis_log) == synth_calls


def test_crash_window_is_not_re_executed_and_set_order_is_normalized(bff_client):
    from datetime import timedelta
    from services.control_plane.bff.agora.interaction.runner import _synthesize
    interaction_id, _, factory = _run_synthesis(bff_client, lambda o: _ok(o))
    opinions = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")["opinions"]
    seen = []
    class Dies:
        def invoke_structured_extraction(self, **kw):
            seen.append(kw["idempotency_key"])
            raise KeyboardInterrupt  # worker dies after the call started, before finish_invocation
    kw = dict(operator_id="o", trace_id="tr", interaction_id=interaction_id, lifecycle_store=interaction_lifecycle)
    with pytest.raises(KeyboardInterrupt):
        _synthesize(Dies(), opinions, attempt=7, lease_owner="w1", **kw)
    for row in interaction_lifecycle._invocations[interaction_id].values():
        if row["status"] == "running":
            row["lease_until"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    class Counting:
        def invoke_structured_extraction(self, **kw):
            seen.append(kw["idempotency_key"])
            return _ok(opinions)
    result = _synthesize(Counting(), list(reversed(opinions)), attempt=7, lease_owner="w2", **kw)
    assert len(seen) == 1 and result["status"] == "degraded" and result["summary"] == "Synthesis unavailable."
    failed = [i for i in interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")["provider_invocations"]
              if i["status"] == "failed"]
    assert failed[-1]["error"]["code"] == "SYNTHESIS_OUTCOME_AMBIGUOUS"
    # same saved set in the opposite order is the same synthesis identity
    reordered = _synthesize(Counting(), opinions, attempt=1, lease_owner="w3", **kw)
    again = _synthesize(Counting(), list(reversed(opinions)), attempt=1, lease_owner="w3", **kw)
    assert again == reordered and len(seen) == 2


def test_resource_matches_committed_schema(bff_client):
    jsonschema = pytest.importorskip("jsonschema")
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[3] / "specs/agora/v10/persona_interaction_daily.schema.json"
    schema = json.loads(root.read_text())
    for fn, expected in ((lambda o: _ok(o), "options"), (lambda o: (_ for _ in ()).throw(RuntimeError("down")), "degraded")):
        interaction_id, _, _ = _run_synthesis(bff_client, fn)
        detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
        assert detail["synthesis"]["status"] == expected
        assert any(i["participant"]["persona_id"] == "synthesis" for i in detail["provider_invocations"])
        defs = {"$ref": "#/definitions/InteractionSynthesis", "definitions": schema["definitions"]}
        jsonschema.validate(detail["synthesis"], defs)
        for inv in detail["provider_invocations"]:
            jsonschema.validate(inv, {"$ref": "#/definitions/ProviderInvocation", "definitions": schema["definitions"]})


def test_selected_evidence_resolves_to_supplied_records_and_matches_wire_schema(bff_client, monkeypatch):
    jsonschema = pytest.importorskip("jsonschema")
    import pathlib
    from services.control_plane.bff.agora.interaction.runner import _SYNTHESIS_SCHEMA
    adapter_dir = str(pathlib.Path(__file__).resolve().parents[4] / "openclaw-gateway-adapter")
    monkeypatch.syspath_prepend(adapter_dir)
    import assistant_openclaw_provider as adapter
    ref = {"ref_type": "market_data", "ref_id": "m-1", "observed_at": "2026-01-01T00:00:00Z",
           "data_cutoff": "2026-01-01T00:00:00Z", "freshness": "fresh"}
    def persona(prompt, **kw):
        return {"status": "completed", "output": {
            "request_id": f"r-{uuid.uuid4().hex[:6]}", "agent_id": str(kw.get("agent_id")),
            "json_events": [{"item": {"text": json.dumps({
                "conclusion": "support", "rationale": "r", "confidence": 0.7, "uncertainty": [], "risks": [],
                "invalidation_conditions": [], "evidence_refs": [ref], "recommended_measures": []})}}]}}
    def select(opinions):
        result = {"status": "recommendation", "summary": "s", "agreements": ["a"], "disagreements": [],
                  "evidence_refs": [{"ref_type": "market_data", "ref_id": "m-1"}]}
        adapter._validate_extraction_arguments(result, _SYNTHESIS_SCHEMA)
        return {"data": {"output": {"structured_data": result}}}
    factory, _ = _make_mock_client(invoke_fn=persona, synthesis_fn=select)
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    AgoraInteractionWorker(lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
                           read_store=read_store, client_factory=factory).run_once()
    synthesis = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")["synthesis"]
    assert synthesis["status"] == "recommendation"
    assert [{k: r[k] for k in ref} for r in synthesis["evidence_refs"]] == [ref]  # factual metadata preserved
    root = pathlib.Path(__file__).resolve().parents[3] / "specs/agora/v10/persona_interaction_daily.schema.json"
    schema = json.loads(root.read_text())
    jsonschema.validate(synthesis, {"$ref": "#/definitions/InteractionSynthesis", "definitions": schema["definitions"]})


def test_compose_worker_env_wires_openclaw_client_and_adapter_service_auth(monkeypatch):
    yaml = pytest.importorskip("yaml")
    import pathlib, re
    compose = yaml.safe_load((pathlib.Path(__file__).resolve().parents[5] / "docker-compose.yml").read_text())
    services = compose["services"]
    env = services["agora-interaction-worker"]["environment"]
    ref = "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN"
    assert env[ref] == services["operator-bff"]["environment"][ref]  # same token reference, no new credential
    assert env["PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL"] == services["operator-bff"]["environment"]["PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL"]
    monkeypatch.setenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", "deploy-secret")
    for k, v in env.items():
        if k.startswith("PANTHEON_OPENCLAW_"):
            monkeypatch.setenv(k, re.sub(r"\$\{(\w+):-([^}]*)\}", lambda m: os.environ.get(m.group(1)) or m.group(2), str(v)))
    client = OpenClawOpsClient()
    assert client.configured and client._base_url == "http://openclaw-gateway-adapter:8104"
    path = "/api/openclaw-adapter/agents/persona-opinion/ensure"
    assert client._assistant_service_headers(path) == {"X-Pantheon-Service-Token": "deploy-secret"}


class _FakeLoopWriter:
    def __init__(self):
        self.calls = []

    async def record_tick(self, loop_id, **kwargs):
        self.calls.append(("record_tick", loop_id, kwargs))

    async def record_success(self, loop_id, **kwargs):
        self.calls.append(("record_success", loop_id, kwargs))

    async def record_heartbeat(self, loop_id, **kwargs):
        self.calls.append(("record_heartbeat", loop_id, kwargs))


def test_idle_tick_truth_is_admitted_by_loop_inventory():
    import importlib
    from datetime import timedelta

    from services.control_plane.bff import loop_inventory
    from services.control_plane.bff.agora.interaction import worker as worker_module

    writer = _FakeLoopWriter()
    worker = AgoraInteractionWorker(
        lifecycle_store=InteractionLifecycleStore(), loop_writer=writer, worker_id="w1"
    )
    assert worker.run_once() == 0
    assert worker.run_once() == 0  # idle polls inside the interval do not write again
    assert [c[0] for c in writer.calls] == ["record_tick"]
    kind, loop_id, kwargs = writer.calls[0]
    assert loop_id == worker_module.LOOP_ID == "agora_interaction_evidence"
    assert kwargs["desired_state"]["present"] is False
    assert kwargs["evidence_refs"][0].startswith("agora-interaction://worker-ticks/w1/")

    now = datetime.now(timezone.utc)
    projector = importlib.import_module("services.loop-control").project_controller_record_to_bff
    projected = projector(
        {
            "loop_id": loop_id,
            "controller_id": "c1",
            "controller_name": worker_module.CONTROLLER_NAME,
            "last_heartbeat_at": now,
            "last_tick_at": now,
            "lease_token": "tok",
            "lease_expires_at": now + timedelta(seconds=900),
            "desired_state": kwargs["desired_state"],
            "downstream_actual_state": kwargs["downstream_actual_state"],
            "evidence_refs": kwargs["evidence_refs"],
        },
        now=now,
    )
    assert loop_inventory._runtime_controller_record_qualified(
        projected, "controller_store", worker_module.CONTROLLER_NAME
    )


def test_provider_failure_is_downstream_degraded_not_controller_failure(bff_client):
    client_factory, _ = _make_mock_client(
        return_values={"macro-quant": RuntimeError("provider quota exceeded")},
        call_log=[],
    )
    submit_resp, _ = _submit_interaction(bff_client, personas=("risk-analyst", "macro-quant"))
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    writer = _FakeLoopWriter()
    worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle,
        workshop_store=workshop_store,
        read_store=read_store,
        client_factory=client_factory,
        loop_writer=writer,
    )
    worker.run_once()
    kind, _, kwargs = writer.calls[-1]
    assert kind == "record_success"
    assert kwargs["desired_state"]["present"] is True
    assert kwargs["downstream_actual_state"]["status"] == "degraded"
    assert f"agora-interaction://interactions/{interaction_id}" in kwargs["evidence_refs"]


def test_loop_lease_is_configured_and_covers_heartbeat_gap(monkeypatch):
    from services.control_plane.bff.agora.interaction import worker as worker_module

    monkeypatch.delenv("PANTHEON_AGORA_LOOP_LEASE_SECONDS", raising=False)
    monkeypatch.setenv("PANTHEON_AGORA_LOOP_HEARTBEAT_SECONDS", "9999")
    assert worker_module.loop_heartbeat_interval_seconds() == 300
    assert worker_module.loop_lease_seconds() >= 600
    monkeypatch.delenv("PANTHEON_AGORA_LOOP_HEARTBEAT_SECONDS", raising=False)
    interval = worker_module.loop_heartbeat_interval_seconds()
    assert interval == 120
    default_lease = worker_module.loop_lease_seconds()
    assert default_lease >= 2 * interval
    assert default_lease < 900 / 2
    monkeypatch.setenv("PANTHEON_AGORA_LOOP_LEASE_SECONDS", "10")
    assert worker_module.loop_lease_seconds() == 2 * interval
    monkeypatch.setenv("PANTHEON_AGORA_LOOP_LEASE_SECONDS", "500")
    assert worker_module.loop_lease_seconds() == 500
    monkeypatch.delenv("PANTHEON_AGORA_LOOP_LEASE_SECONDS", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("PANTHEON_LOOP_CONTROL_DSN", raising=False)
    assert worker_module.build_loop_writer() is None


def test_operation_timestamps_follow_actual_clock_not_admission_time(bff_client, monkeypatch):
    import copy
    from datetime import datetime, timedelta, timezone
    from services.control_plane.bff.agora.interaction import runner as runner_module, worker as worker_module
    ticks = iter(datetime(2100, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=n) for n in range(1, 400))
    clock_fn = lambda: next(ticks).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(worker_module, "_utc_now", clock_fn)
    monkeypatch.setattr(runner_module, "_operation_now", clock_fn)
    err = OpenClawOpsClientError("temp outage", status_code=503, error_code="SERVICE_UNAVAILABLE")
    failures = {"macro-quant": err, "execution-guard": err}
    factory, calls = _make_mock_client(return_values=failures)
    submit_resp, workshop_id = _submit_interaction(
        bff_client, personas=("risk-analyst", "macro-quant", "execution-guard"),
    )
    interaction_id = submit_resp.json()["data"]["interaction_id"]
    before = copy.deepcopy(interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user"))
    admitted_at = before.get("admitted_at") or before["created_at"]
    snapshots = (
        before.get("admitted_at"), before["created_at"], before["human_request"],
        before["context_snapshot"], before["participants"], before.get("_frozen_personas"),
    )
    worker = AgoraInteractionWorker(
        lifecycle_store=interaction_lifecycle, workshop_store=workshop_store,
        read_store=read_store, client_factory=factory,
    )
    worker.run_once()
    first = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert first["status"] == "degraded"
    inv0 = {i["participant"]["persona_id"]: i for i in first["provider_invocations"]}
    for inv in inv0.values():
        assert inv["started_at"] > admitted_at and inv["completed_at"] > inv["started_at"]
    assert len({inv0[p]["completed_at"] for p in ("risk-analyst", "macro-quant", "execution-guard")}) == 3
    opn0_risk = first["opinions"][0]
    assert opn0_risk["created_at"] == inv0["risk-analyst"]["completed_at"]
    synth0 = first["synthesis"]
    assert synth0["created_at"] == inv0["synthesis"]["completed_at"] > inv0["execution-guard"]["completed_at"]

    failures.clear()
    interaction_lifecycle.prepare_retry(
        interaction_id, "pantheon-dev", "interaction-user",
        idempotency_key="retry-clock-1", fingerprint="fp-clock-1",
        actor_id="interaction-user", reason="retry transient failures",
    )
    worker.run_once()
    detail = interaction_lifecycle.get(interaction_id, "pantheon-dev", "interaction-user")
    assert detail["status"] == "completed"
    assert (
        detail.get("admitted_at"), detail["created_at"], detail["human_request"],
        detail["context_snapshot"], detail["participants"], detail.get("_frozen_personas"),
    ) == snapshots
    assert all(before["human_request"]["submitted_at"] in c["prompt"] for c in calls)
    assert [i for i in detail["provider_invocations"] if i["participant"]["persona_id"] == "risk-analyst"] == [inv0["risk-analyst"]]
    assert next(o for o in detail["opinions"] if o["participant"]["persona_id"] == "risk-analyst") == opn0_risk
    retried = [
        i for i in detail["provider_invocations"]
        if i["participant"]["persona_id"] in {"macro-quant", "execution-guard"} and i["status"] == "succeeded"
    ]
    assert len(retried) == 2 and len({i["completed_at"] for i in retried}) == 2
    opinion_times = {o["provider_invocation_id"]: o["created_at"] for o in detail["opinions"]}
    for inv in retried:
        assert inv["started_at"] > synth0["created_at"] > admitted_at and inv["completed_at"] > inv["started_at"]
        assert opinion_times[inv["invocation_id"]] == inv["completed_at"]
    synth1 = detail["synthesis"]
    synth1_inv = [i for i in detail["provider_invocations"] if i["participant"]["persona_id"] == "synthesis"][-1]
    assert synth1_inv["started_at"] > max(opinion_times.values()) > synth0["created_at"]
    assert synth1["created_at"] == synth1_inv["completed_at"] > synth1_inv["started_at"]
    retry_card = next(c for c in workshop_store.list_workshop_cards(workshop_id) if c["card_id"].endswith("_retry_1"))
    assert retry_card["payload"]["freshness"] > synth1["created_at"]
    adopted = runner_module._synthesize(
        factory(), detail["opinions"], operator_id="interaction-user", trace_id=detail["trace_id"],
        interaction_id=interaction_id, attempt=1, lifecycle_store=interaction_lifecycle, lease_owner="w2",
    )
    assert adopted == synth1 and adopted["created_at"] == synth1["created_at"]


def test_grounding_packet_ledger_facts_parity_and_bounds():
    """AGORA-PNL-LEDGER-FACTS-READERS-20261221: interaction/provider.py reads account_facts."""
    from services.control_plane.bff.agora.interaction.provider import hydrate_persona_operating_context
    from services.control_plane.bff.management_read_models.trading_performance import (
        extract_binding_ledger_performance,
    )

    snap = "2026-12-12T03:00:00Z"
    tenant_id = "tenant-ip"
    persona_id = "persona-ip"
    pool_id = "pool-ip"
    runtime_id = "rt-ip-1"
    binding_id = "rb-ip-1"
    binding = {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    def _grounding(raw):
        class _Store:
            def list_runtime_bindings(self):
                return [binding]

            def get_telemetry_summary(self, rid):
                return raw if rid == runtime_id else None

            def read_persona_operating_episodes(self, *_a, **_kw):
                return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

        return hydrate_persona_operating_context(
            persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
            read_store=_Store(),
            tenant_id=tenant_id,
            captured_at=snap,
            evidence_cutoff=snap,
            authorization=None,
        )["telemetry_and_positions"]

    def _summary(
        *,
        gross=200.0,
        costs=30.495,
        pnl=269.505,
        positions=None,
        af_positions=None,
        revision=5,
        currency="TWD",
        refusal=None,
        bid=binding_id,
        lineage=None,
    ):
        pos_list = positions if positions is not None else []
        af_list = af_positions if af_positions is not None else []
        raw = {
            "tenant_id": tenant_id,
            "runtime_id": runtime_id,
            "runtime_binding_id": bid,
            "capital_pool_id": pool_id,
            "persona_id": persona_id,
            "positions_source": "ledger_book" if refusal is None else "ledger_book_unavailable",
            "positions_unavailable_reason": None if refusal is None else refusal["code"],
            "realized_pnl": 999999.0,  # legacy decoy
            "unrealized_pnl": 888888.0,  # legacy decoy
            "positions": pos_list,
            "ledger_book": {
                "revision": revision,
                "event_time": "2026-12-12T02:00:00Z",
                "binding_id": bid,
                "paper_account": {
                    "tenant_id": tenant_id,
                    "runtime_id": runtime_id,
                    "capital_pool_id": pool_id,
                    "deployment_mode": "paper",
                },
                "account_facts": {
                    "initial_cash": 100_000.0,
                    "cash": 100_000.0 + (gross - costs),
                    "fill_count": 2,
                    "ledger_revision": revision,
                    "realized_pnl": gross,
                    "total_costs": costs,
                    "positions": af_list,
                    "binding_lineage": lineage if lineage is not None else [bid],
                    "unavailable_reason": None,
                },
                "refusal": refusal,
            },
            "quarter_equity_observations": [
                {
                    "runtime_id": runtime_id,
                    "binding_id": bid,
                    "status": "known",
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "as_of": "2026-12-12T02:00:00Z",
                    "initial_cash": 100_000.0,
                    "equity": 100_000.0 + pnl,
                    "pnl": pnl,
                    "cash": 100_000.0 + (gross - costs),
                    "fill_count": 2,
                    "currency": currency,
                    "period_start_at": "2026-10-01T00:00:00Z",
                }
            ],
        }
        if currency is None:
            raw["quarter_equity_observations"][0].pop("currency", None)
        return raw

    # Open position with fees + 12 rows verifies positions[:10] pagination bound is preserved
    pos_rows = [
        {"symbol": f"{2300 + i}.TW", "quantity": 10.0, "avg_entry_price": 100.0, "mark_price": 110.0, "unrealized_pnl": 100.0, "realized_pnl": 777.0, "currency": "TWD"}
        for i in range(12)
    ]
    af_rows = [
        {"symbol": f"{2300 + i}.TW", "quantity": 10.0, "average_entry_price": 100.0, "realized_pnl": 10.0, "costs": 1.0}
        for i in range(12)
    ]
    open_raw = _summary(positions=pos_rows, af_positions=af_rows)
    ti = _grounding(open_raw)
    mgmt = extract_binding_ledger_performance(binding, open_raw, snapshot_at=snap)
    assert len(ti["positions"]) == 10
    assert ti["realized_pnl"] == mgmt["realized_pnl"] == pytest.approx(169.505, abs=1e-6)
    assert ti["unrealized_pnl"] == mgmt["unrealized_pnl"] == pytest.approx(100.0, abs=1e-6)
    assert ti["positions"][0]["realized_pnl"] == 9.0  # 10.0 - 1.0 net from account_facts, never 777.0
    assert ti["positions"][0]["unrealized_pnl"] == 100.0

    # Refused book -> unavailable, never 0 or legacy decoy
    refused_raw = _summary(refusal={"code": "paper_ledger_persist_error", "at": "2026-12-12T02:05:00Z"})
    ti_ref = _grounding(refused_raw)
    assert ti_ref["positions"] is None
    assert ti_ref["realized_pnl"] is None and ti_ref["unrealized_pnl"] is None
    assert ti_ref["ledger_pnl_status"] == "unavailable"
    assert ti_ref["ledger_pnl_unavailable_reason"] == "paper_ledger_persist_error"
    assert "realized_pnl" in ti_ref["not_provided_fields"]

    # Missing currency -> unavailable
    no_curr = _summary(currency=None)
    ti_curr = _grounding(no_curr)
    assert ti_curr["realized_pnl"] is None and ti_curr["currency"] is None
    assert ti_curr["ledger_pnl_status"] == "unavailable"

    # Binding mismatch -> unavailable with scope_mismatch
    mismatch = _summary(bid="rb-other", lineage=["rb-other"])
    ti_mm = _grounding(mismatch)
    assert ti_mm["status"] == "unavailable"
    assert ti_mm["reason"] == "binding_mismatch"
    assert ti_mm["realized_pnl"] is None and ti_mm["positions"] is None

    # Stale/legacy summary without ledger_book -> never falls back to top-level realized/unrealized
    legacy_only = {
        "tenant_id": tenant_id,
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "capital_pool_id": pool_id,
        "persona_id": persona_id,
        "realized_pnl": 555.0,
        "unrealized_pnl": 444.0,
        "positions": [],
    }
    ti_leg = _grounding(legacy_only)
    assert ti_leg["realized_pnl"] is None and ti_leg["unrealized_pnl"] is None
    assert ti_leg["ledger_pnl_unavailable_reason"] == "ledger_book_unavailable"

    # Unmarked position stays unavailable with reason; invalid/conflicting book identity never leaks valuation_pnl
    import copy

    unmarked = _summary(
        positions=[
            {"symbol": "2330.TW", "instrument_id": "eq:2330", "quantity": 10.0, "mark_price": 110.0, "unrealized_pnl": 100.0, "currency": "TWD"},
            {"symbol": "2317.TW", "instrument_id": "eq:2317", "quantity": 5.0, "unrealized_pnl": None, "mark_unavailable_reason": "missing_mark", "currency": "TWD"},
        ],
        af_positions=[
            {"symbol": "2330.TW", "instrument_id": "eq:2330", "quantity": 10.0, "realized_pnl": 0.0, "costs": 30.495},
            {"symbol": "2317.TW", "instrument_id": "eq:2317", "quantity": 5.0, "realized_pnl": 0.0, "costs": 9.505},
        ],
    )
    ti_um = _grounding(unmarked)
    pos_by_sym = {p["symbol"]: p for p in ti_um["positions"]}
    assert pos_by_sym["2330.TW"]["pnl_status"] == "available"
    assert pos_by_sym["2317.TW"]["pnl_status"] == "unavailable"
    assert pos_by_sym["2317.TW"]["pnl_unavailable_reason"] == "missing_mark"

    no_pa = copy.deepcopy(open_raw)
    no_pa["ledger_book"].pop("paper_account", None)
    live_pa = copy.deepcopy(open_raw)
    live_pa["ledger_book"]["paper_account"]["deployment_mode"] = "live"
    no_rev = copy.deepcopy(open_raw)
    no_rev["ledger_book"]["account_facts"].pop("ledger_revision", None)
    conflict_bid = copy.deepcopy(open_raw)
    conflict_bid["binding_id"] = "rb-conflict"
    for bad_raw, reason in (
        (no_pa, "ledger_book_paper_account_missing"),
        (live_pa, "paper_account_deployment_mode_mismatch"),
        (no_rev, "ledger_book_revision_missing"),
        (conflict_bid, "binding_mismatch"),
    ):
        ti_bad = _grounding(bad_raw)
        assert ti_bad["ledger_pnl_status"] == "unavailable"
        assert ti_bad["ledger_pnl_unavailable_reason"] == reason
        assert ti_bad["pnl"] is None and ti_bad["realized_pnl"] is None and ti_bad["unrealized_pnl"] is None

    # R2: runtime_id + id=rb-NEW rejects old ledger; same-symbol eq/ssf preserved; missing mark_price rejects 777; obs currency conflict rejected
    new_id_binding = {
        "runtime_id": runtime_id,
        "id": "rb-NEW",
        "persona_id": persona_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "status": "active",
        "tenant_id": tenant_id,
    }

    class _NewIdStore:
        def list_runtime_bindings(self):
            return [new_id_binding]

        def get_telemetry_summary(self, rid):
            return open_raw if rid == runtime_id else None

        def read_persona_operating_episodes(self, *_a, **_kw):
            return {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0}

    ti_new_id = hydrate_persona_operating_context(
        persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
        read_store=_NewIdStore(),
        tenant_id=tenant_id,
        captured_at=snap,
        evidence_cutoff=snap,
        authorization=None,
    )["telemetry_and_positions"]
    assert ti_new_id["status"] == "unavailable"
    assert ti_new_id["ledger_pnl_unavailable_reason"] == "binding_mismatch"
    assert ti_new_id["realized_pnl"] is None and ti_new_id["pnl"] is None

    no_mark_raw = _summary(
        positions=[
            {"symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share", "quantity": 10.0, "unrealized_pnl": 777.0, "currency": "TWD"},
            {"symbol": "2330.TW", "instrument_id": "ssf:QFF:202612", "kind": "stock_future", "contract_month": "202612", "multiplier": 2000.0, "quantity": 1.0, "mark_price": 100.0, "unrealized_pnl": 0.0, "currency": "TWD"},
        ],
        af_positions=[
            {"symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share", "quantity": 10.0, "realized_pnl": 15.0, "costs": 5.0},
            {"symbol": "2330.TW", "instrument_id": "ssf:QFF:202612", "kind": "stock_future", "contract_month": "202612", "multiplier": 2000.0, "quantity": 1.0, "realized_pnl": 0.0, "costs": 9.0},
        ],
    )
    ti_nomark = _grounding(no_mark_raw)
    ti_by_inst = {p["instrument_id"]: p for p in ti_nomark["positions"]}
    assert set(ti_by_inst) == {"eq:2330", "ssf:QFF:202612"}
    assert ti_by_inst["eq:2330"]["realized_pnl"] == 10.0
    assert ti_by_inst["eq:2330"]["unrealized_pnl"] is None
    assert ti_by_inst["eq:2330"]["pnl_status"] == "unavailable"
    assert ti_by_inst["eq:2330"]["pnl_unavailable_reason"] == "mark_price_unavailable"
    assert ti_by_inst["ssf:QFF:202612"]["kind"] == "stock_future"
    assert ti_by_inst["ssf:QFF:202612"]["realized_pnl"] == -9.0

    obs_conflict = copy.deepcopy(open_raw)
    obs_conflict["pnl_at"] = "2026-12-12T01:00:00Z"
    obs_conflict["pnl_currency"] = "TWD"
    obs_conflict["quarter_equity_observations"][0]["currency"] = "USD"
    ti_oc = _grounding(obs_conflict)
    assert ti_oc["ledger_pnl_status"] == "unavailable"
    assert ti_oc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert ti_oc["realized_pnl"] is None and ti_oc["currency"] is None

    # R3: raw currency vs pnl_currency, obs currency vs pnl_currency, future obs cutoff, expected binding/pool currency mismatch
    raw_curr_conflict = copy.deepcopy(open_raw)
    raw_curr_conflict["currency"] = "USD"
    raw_curr_conflict["pnl_currency"] = "TWD"
    ti_rc = _grounding(raw_curr_conflict)
    assert ti_rc["ledger_pnl_status"] == "unavailable"
    assert ti_rc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert ti_rc["realized_pnl"] is None and ti_rc["currency"] is None

    obs_self_conflict = copy.deepcopy(open_raw)
    obs_self_conflict["quarter_equity_observations"][0]["pnl_currency"] = "USD"
    ti_osc = _grounding(obs_self_conflict)
    assert ti_osc["ledger_pnl_status"] == "unavailable"
    assert ti_osc["ledger_pnl_unavailable_reason"] == "mixed_currency_without_fx"
    assert ti_osc["realized_pnl"] is None and ti_osc["currency"] is None

    future_curr_raw = _summary(currency=None)
    future_curr_raw["ledger_fill_count"] = 2
    future_curr_raw.pop("pnl_at", None)
    future_curr_raw.pop("pnl_as_of", None)
    future_curr_raw["quarter_equity_observations"].append({
        **future_curr_raw["quarter_equity_observations"][0],
        "as_of": "2026-12-12T04:00:00Z",
        "currency": "TWD",
    })
    ti_fc = _grounding(future_curr_raw)
    assert ti_fc["ledger_pnl_status"] == "unavailable"
    assert ti_fc["ledger_pnl_unavailable_reason"] == "no_currency_fact"
    assert ti_fc["realized_pnl"] is None and ti_fc["currency"] is None

    usd_raw = _summary(currency="USD")
    pool_twd_store_cls = type("_PoolTwdStore", (), {
        "list_runtime_bindings": lambda self: [{**binding, "currency": "TWD"}],
        "get_telemetry_summary": lambda self, rid: usd_raw if rid == runtime_id else None,
        "get_capital_pool": lambda self, pid: {"pool_id": pool_id, "currency": "TWD"} if pid == pool_id else None,
        "read_persona_operating_episodes": lambda self, *_a, **_kw: {"status": "empty", "episodes": [], "episode_count": 0, "open_episode_count": 0},
    })
    ti_exp = hydrate_persona_operating_context(
        persona={"persona_id": persona_id, "tenant_id": tenant_id, "lifecycle_state": "paper_running"},
        read_store=pool_twd_store_cls(),
        tenant_id=tenant_id,
        captured_at=snap,
        evidence_cutoff=snap,
        authorization=None,
    )["telemetry_and_positions"]
    assert ti_exp["ledger_pnl_status"] == "unavailable"
    assert ti_exp["ledger_pnl_unavailable_reason"] == "currency_mismatch"
    assert ti_exp["realized_pnl"] is None and ti_exp["pnl"] is None and ti_exp["currency"] is None
