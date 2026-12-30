"""API contract tests for Trade Lesson Candidates memory governance endpoints."""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import pytest
import httpx
import socket
import threading
import time
import uvicorn
import yaml
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from fastapi.testclient import TestClient
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
main = importlib.import_module("services.memory.main")
from services.knowledge import case_file as case_files
from services.persona import lesson_governance
from services.persona.consult_triggers import RISK_PERSONA_ID
from services.persona.lesson_cycle import LessonCycle, lesson_summary
from services.persona.lesson_governance import mint_memory_service_authorization, utc_now
from services.runtime_auth_inbound import encode_jwt_hs256

JWT_SECRET = "memory-lesson-test-secret"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "control-plane" / "governance"))
from approval_decision import ApprovalDecision  # noqa: E402  (same module the governance app stores)

_ALL_OWNER_URL_ENV_KEYS = (
    "PANTHEON_GOVERNANCE_APPROVAL_API_URL",
    "PANTHEON_GOVERNANCE_API_URL",
    "PANTHEON_GOVERNANCE_SERVICE_URL",
    "PANTHEON_GOVERNANCE_AUTHZ_URL",
    "PANTHEON_DEPLOYMENT_API_URL",
    "PANTHEON_DEPLOYMENT_SERVICE_URL",
    "DEPLOYMENT_API_URL",
    "DEPLOYMENT_URL",
)


class _ComposeLoader(yaml.SafeLoader):
    """Treat Compose's !override tag as its underlying YAML value."""


def _construct_compose_override(loader: _ComposeLoader, node: yaml.Node) -> object:
    if isinstance(node, MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, ScalarNode):
        return loader.construct_scalar(node)
    raise TypeError(f"unsupported !override node: {type(node).__name__}")


_ComposeLoader.add_constructor("!override", _construct_compose_override)


def _expand_compose_default(raw: object) -> str:
    """Resolve Compose `${VAR:-default}` expressions with an empty host env."""
    text = str(raw if raw is not None else "")
    pattern = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-([^{}]*)\}")
    while True:
        updated = pattern.sub(r"\1", text)
        if updated == text:
            return updated
        text = updated


def _load_native_memory_compose_env(repo_root: Path, compose_filename: str = "docker-compose.yml") -> dict[str, str]:
    """Return Memory's native rendered environment from the repo's Compose file."""
    compose = yaml.load((repo_root / compose_filename).read_text(encoding="utf-8"), Loader=_ComposeLoader)
    raw_env = compose["services"]["memory"]["environment"]
    assert isinstance(raw_env, dict), f"Expected mapping environment on memory in {compose_filename}"
    return {str(k): _expand_compose_default(v) for k, v in raw_env.items()}


def _apply_native_memory_owner_env(monkeypatch: pytest.MonkeyPatch, repo_root: Path) -> dict[str, str]:
    """Clear all owner URL env aliases and load ONLY Memory's native docker-compose.yml URLs."""
    for key in _ALL_OWNER_URL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    native_env = _load_native_memory_compose_env(repo_root, "docker-compose.yml")
    for key in _ALL_OWNER_URL_ENV_KEYS:
        if key in native_env:
            monkeypatch.setenv(key, native_env[key])
    return native_env


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    # Setup temporary store files
    candidate_store_path = tmp_path / "trade_lesson_candidates.json"
    persona_store_path = tmp_path / "persona_memory_entries.json"
    institutional_store_path = tmp_path / "institutional_memory_entries.json"

    # Use monkeypatch to redirect environment variables
    monkeypatch.setenv("PANTHEON_TRADE_LESSON_CANDIDATE_STORE", str(candidate_store_path))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(persona_store_path))
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(institutional_store_path))
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)

    # Reload store singletons for the test
    main._candidate_store.cache_clear() if hasattr(main._candidate_store, "cache_clear") else None
    main._persona_store.cache_clear() if hasattr(main._persona_store, "cache_clear") else None
    main._store.cache_clear() if hasattr(main._store, "cache_clear") else None

    token = encode_jwt_hs256({"sub": "op-alice", "roles": ["operator"], "tenant_id": "tenant-alpha", "exp": 4102444800}, secret=JWT_SECRET)
    return TestClient(main.app, headers={"Authorization": f"Bearer {token}"})


def make_valid_candidate_payload(overrides: dict | None = None) -> dict:
    base = {
        "lesson_candidate_id": str(uuid.uuid4()),
        "reflection_id": str(uuid.uuid4()),
        "trade_episode_ids": [str(uuid.uuid4())],
        "persona_id": "persona-macro",
        "scope": "strategy",
        "proposed_change": "Reduce holding period target by 2 hours",
        "confidence": 0.75,
        "review_state": "proposed",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "expiry": "2099-01-01T00:00:00Z",
        "reflection_version": "v1",
    }
    if overrides:
        base.update(overrides)
    return base


def test_api_create_and_get_lesson_candidate(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    resp = client.post("/api/memory/trade-lessons", json=payload)
    assert resp.status_code == 201
    created = resp.json()
    assert created["lesson_candidate_id"] == payload["lesson_candidate_id"]
    assert created["review_state"] == "proposed"

    resp = client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}")
    assert resp.status_code == 200
    retrieved = resp.json()
    assert retrieved["lesson_candidate_id"] == payload["lesson_candidate_id"]

    resp = client.get("/api/memory/trade-lessons")
    assert resp.status_code == 200
    listed = resp.json()["candidates"]
    assert len(listed) == 1
    assert listed[0]["lesson_candidate_id"] == payload["lesson_candidate_id"]


def test_trade_lesson_routes_require_verified_tenant_identity(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    created = client.post("/api/memory/trade-lessons", json=payload)
    assert created.status_code == 201
    assert created.json()["tenant_id"] == "tenant-alpha"

    other = encode_jwt_hs256({"sub": "foreign", "roles": ["operator"], "tenant_id": "tenant-beta", "exp": 4102444800}, secret=JWT_SECRET)
    headers = {"Authorization": f"Bearer {other}"}
    assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}", headers=headers).status_code == 404
    assert client.post(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/submit-review", headers=headers).status_code == 404
    assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}").json()["review_state"] == "proposed"

    assert client.get("/api/memory/trade-lessons", headers={"Authorization": ""}).status_code == 401


def test_api_submit_review(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=payload)

    resp = client.post(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/submit-review")
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["review_state"] == "pending_review"


def test_api_decide_gate_check_failure(client: TestClient) -> None:
    # Pattern candidate (scope=strategy) but only 1 episode -> endorsement blocked
    payload = make_valid_candidate_payload({"scope": "strategy", "trade_episode_ids": [str(uuid.uuid4())]})
    client.post("/api/memory/trade-lessons", json=payload)

    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": str(uuid.uuid4()),
        "episodes": [],
        "actor_roles": ["operator"],
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 422
    assert "Endorsement blocked by evaluation gates" in resp.json()["detail"]["message"]


def _journal_for(candidate: dict) -> None:
    """Record the candidate's supporting episodes with the journal owner; merge reads their tags there."""
    for episode_id in candidate["trade_episode_ids"]:
        JOURNAL[episode_id] = {"trade_episode_id": episode_id, "persona_id": candidate["persona_id"],
                               "tenant_id": candidate.get("tenant_id") or "tenant-alpha"}


def test_api_decide_and_merge_success(client: TestClient) -> None:
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
    ]
    payload = make_valid_candidate_payload({
        "scope": "strategy",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
    })
    JOURNAL.update({e["trade_episode_id"]: e for e in episodes})
    client.post("/api/memory/trade-lessons", json=payload)

    review = _record_review(client, payload["lesson_candidate_id"], tenant="tenant-alpha", secret=JWT_SECRET)
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": review["review_id"],
        "episodes": episodes,
        "actor_roles": ["operator"],
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200
    assert resp.json()["review_state"] == "endorsed"

    # Merge to memory
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200
    assert resp.json()["review_state"] == "merged"

    # Query persona memory entries to confirm it exists
    resp = client.get("/api/memory/retrieve", params={
        "actor_id": "op-alice",
        "actor_roles": "operator",
        "session_id": "session-123",
        "persona_id": "persona-macro",
        "scope": "persona",
    })
    assert resp.status_code == 200
    hits = resp.json()["hits"]
    assert len(hits) == 1
    assert hits[0]["entry"]["memory_id"] == f"pmem-lesson-{payload['lesson_candidate_id']}"


def test_api_rbac_authorization_failures(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=payload)

    # 1. Decide with unauthorized role in header (e.g. trainer_session) -> 403
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": str(uuid.uuid4()),
        "actor_roles": ["operator"], # Attempt spoof in body
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "trainer_session"}
    )
    assert resp.status_code == 403
    assert "does not match verified identity" in resp.json()["detail"]

    # 2. Decide without actor_roles Header (X-Actor-Roles) -> 403
    decide_payload_no_roles = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": str(uuid.uuid4()),
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload_no_roles,
        headers={"Authorization": "", "X-Actor-ID": "op-alice"} # Missing verified identity
    )
    assert resp.status_code == 401

    # 3. Merge with unauthorized role in header -> 403
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "trainer_session"}
    )
    assert resp.status_code == 403
    assert "roles do not match verified identity" in resp.json()["detail"]

    # 4. Merge without role in header -> 403
    resp = client.post(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge", headers={"Authorization": ""})
    assert resp.status_code == 401


def make_governance_decision(
    decision_id: str,
    candidate: dict,
    overrides: dict | None = None,
) -> dict:
    base = {
        "decision_id": decision_id,
        "tenant_id": candidate.get("tenant_id") or "tenant-alpha",
        "target_type": "trade_lesson_candidate",
        "target_id": candidate["lesson_candidate_id"],
        "target_version": candidate["reflection_version"],
        "persona_id": candidate["persona_id"],
        "decision": "approved",
        "decision_state": "decided",
        "actor_id": "human-reviewer-1",
        "actor_role": "governance_reviewer",
        "risk_level": "medium",
        "decided_at": utc_now(),
        "expires_at": "2099-01-01T00:00:00Z",
        "recorded_at": utc_now(),
        "authority_status": "authoritative",
        "controller_record_ref": f"governance-controller://approval-{decision_id}",
        "version": 3,
        "event_id": f"evt-{decision_id}",
        "conditions": [],
    }
    if overrides:
        base.update(overrides)
    return base


def test_api_decide_receipt_validation_sensitive(client: TestClient, monkeypatch) -> None:
    # Sensitive change: scope is 'risk'
    payload = make_valid_candidate_payload({
        "scope": "risk",
        "proposed_change": "Change leverage limit from 2x to 3x",
    })
    client.post("/api/memory/trade-lessons", json=payload)

    audit_receipt_id = str(uuid.uuid4())
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "已確認治理核准紀錄，同意於模擬盤套用此調整。",
        "audit_receipt_id": audit_receipt_id,
        "actor_roles": ["operator"],
    }

    # Case A: Mock governance approval to return None (not found / spoofed) -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: None)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "not found" in resp.json()["detail"]["message"]

    # Case B: Mock governance approval with mismatched persona_id -> 403
    mock_mismatched_decision = make_governance_decision(audit_receipt_id, payload, {"persona_id": "persona-micro"})
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_mismatched_decision)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "persona mismatch" in resp.json()["detail"]["message"]

    # Case C: Mock governance approval in rejected / pending / expired / automated_gate state -> 403
    for overrides, expected_err in (
        ({"decision": "rejected"}, "governance_approval_refused"),
        ({"decision_state": "proposed", "decision": None}, "governance_approval_pending"),
        ({"expires_at": "2000-01-01T00:00:00Z"}, "governance_approval_expired"),
        ({"actor_role": "automated_gate", "risk_level": "low"}, "governance_approval_human_required"),
        ({"tenant_id": "tenant-other"}, "governance_approval_mismatch"),
        ({"target_type": "lesson_gate_check_proposal"}, "governance_approval_mismatch"),
    ):
        bad_dec = make_governance_decision(audit_receipt_id, payload, overrides)
        monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id, dec=bad_dec: dec)
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json=decide_payload,
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 403, (overrides, resp.text)
        assert resp.json()["detail"]["error"] == expected_err

    # Case D: Placeholder gov-approval-default is rejected outright -> 403
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json={**decide_payload, "audit_receipt_id": "gov-approval-default"},
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"] == "governance_approval_invalid"

    # Case E: Valid human approved governance decision passes with zh-TW rationale -> 200
    mock_approved_decision = make_governance_decision(audit_receipt_id, payload)
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_approved_decision)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["review_state"] == "endorsed"
    assert resp.json()["governance_decision"]["decision_id"] == audit_receipt_id


def make_registry_governance_decision(
    decision_id: str,
    *,
    registry_id: str,
    registry_version: str = "1.2.0",
    checksum: str = "sha256:" + "a" * 64,
    tenant_id: str = "tenant-alpha",
    persona_id: str | None = "persona-macro",
    capital_pool_id: str = "pool-paper-1",
    overrides: dict | None = None,
) -> dict:
    now = utc_now()
    base = {
        "decision_id": decision_id,
        "tenant_id": tenant_id,
        "target_type": "registry_entry",
        "target_id": registry_id,
        "target_version": registry_version,
        "persona_id": persona_id,
        "capital_pool_id": capital_pool_id,
        "risk_level": "medium",
        "decision_state": "decided",
        "decision": "approved",
        "actor_id": "rev-alice",
        "actor_role": "governance_reviewer",
        "decided_at": now,
        "recorded_at": now,
        "expires_at": "2099-01-01T00:00:00Z",
        "conditions": [],
        "authority_status": "authoritative",
        "controller_record_ref": f"gov-rec-{decision_id}",
        "candidate_digest": checksum,
        "version": 3,
        "event_id": f"evt-{decision_id}",
    }
    if overrides:
        base.update(overrides)
    return base


def test_api_promotion_gates(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    import socket
    import subprocess
    import threading
    import time
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
    ]
    payload = make_valid_candidate_payload({
        "scope": "strategy",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
        "target_env": "paper",
        "promotion_stage": "proposed",
    })
    _journal_for(payload)
    client.post("/api/memory/trade-lessons", json=payload)

    lesson_approval_id = f"apv-tlc-{uuid.uuid4().hex[:12]}"
    lesson_decision = make_governance_decision(
        lesson_approval_id,
        payload,
        {
            "evidence_refs": [
                {"ref_type": "evaluation_result", "ref_id": "unrelated-evaluation-only"},
            ]
        },
    )

    reg_checksum = "sha256:" + "b" * 64
    reg_approval_id = f"apv-reg-{uuid.uuid4().hex[:12]}"
    reg_approval = make_registry_governance_decision(
        reg_approval_id,
        registry_id="reg-strat-lesson-1",
        registry_version="1.2.0",
        checksum=reg_checksum,
        tenant_id="tenant-alpha",
        persona_id="persona-macro",
        capital_pool_id="pool-paper-1",
    )
    reg_other_persona_approval_id = f"apv-reg-otherp-{uuid.uuid4().hex[:8]}"
    reg_other_persona_approval = make_registry_governance_decision(
        reg_other_persona_approval_id,
        registry_id="reg-strat-otherp-1",
        registry_version="1.2.0",
        checksum=reg_checksum,
        tenant_id="tenant-alpha",
        persona_id="persona-other",
        capital_pool_id="pool-paper-1",
    )
    reg_other_tenant_approval_id = f"apv-reg-othert-{uuid.uuid4().hex[:8]}"
    reg_other_tenant_approval = make_registry_governance_decision(
        reg_other_tenant_approval_id,
        registry_id="reg-strat-othert-1",
        registry_version="1.2.0",
        checksum=reg_checksum,
        tenant_id="tenant-beta",
        persona_id="persona-macro",
        capital_pool_id="pool-paper-1",
    )

    approvals_by_id: dict[str, dict] = {
        lesson_approval_id: lesson_decision,
        reg_approval_id: dict(reg_approval),
        reg_other_persona_approval_id: dict(reg_other_persona_approval),
        reg_other_tenant_approval_id: dict(reg_other_tenant_approval),
    }
    registry_entries: dict[str, dict] = {
        "reg-strat-lesson-1": {
            "owner_tenant": "tenant-alpha",
            "registry_id": "reg-strat-lesson-1",
            "artifact_type": "model_artifact",
            "strategy_id": "strat-lesson-1",
            "version": "1.2.0",
            "artifact_state": "approved",
            "checksum": reg_checksum,
            "approval_decision_id": reg_approval_id,
            "lineage": {"source_run_ids": ["run-lesson-1"]},
            "deployment_summary": {"current_stage": "paper"},
        },
        "reg-strat-otherp-1": {
            "owner_tenant": "tenant-alpha",
            "registry_id": "reg-strat-otherp-1",
            "artifact_type": "model_artifact",
            "strategy_id": "strat-otherp-1",
            "version": "1.2.0",
            "artifact_state": "approved",
            "checksum": reg_checksum,
            "approval_decision_id": reg_other_persona_approval_id,
            "lineage": {"source_run_ids": ["run-otherp-1"]},
            "deployment_summary": {"current_stage": "paper"},
        },
        "reg-strat-othert-1": {
            "owner_tenant": "tenant-beta",
            "registry_id": "reg-strat-othert-1",
            "artifact_type": "model_artifact",
            "strategy_id": "strat-othert-1",
            "version": "1.2.0",
            "artifact_state": "approved",
            "checksum": reg_checksum,
            "approval_decision_id": reg_other_tenant_approval_id,
            "lineage": {"source_run_ids": ["run-othert-1"]},
            "deployment_summary": {"current_stage": "paper"},
        },
    }

    reg_service_token = "registry-read-token-test"
    gov_service_token = "governance-read-token-test"

    class OwnersStubHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def _write_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            if self.path.startswith("/api/registry/entries/"):
                if auth != f"Bearer {reg_service_token}":
                    self._write_json(401, {"detail": "unauthorized"})
                    return
                rid = self.path[len("/api/registry/entries/"):]
                entry = registry_entries.get(rid)
                if not entry:
                    self._write_json(404, {"detail": "not found"})
                    return
                self._write_json(200, {"entry": entry})
                return
            if self.path.startswith("/api/governance/approvals/"):
                if not auth.startswith("Bearer "):
                    self._write_json(401, {"detail": "unauthorized"})
                    return
                did = self.path[len("/api/governance/approvals/"):]
                dec = approvals_by_id.get(did)
                if not dec:
                    self._write_json(404, {"detail": "not found"})
                    return
                self._write_json(200, dec)
                return
            self._write_json(404, {"detail": "unknown route"})

    def _free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    owners_port = _free_port()
    owners_httpd = ThreadingHTTPServer(("127.0.0.1", owners_port), OwnersStubHandler)
    owners_thread = threading.Thread(target=owners_httpd.serve_forever, daemon=True)
    owners_thread.start()
    owners_base = f"http://127.0.0.1:{owners_port}"

    dep_port = _free_port()
    dep_base = f"http://127.0.0.1:{dep_port}"
    dep_dir = tmp_path / "real_deployment_owner"
    dep_dir.mkdir(parents=True, exist_ok=True)
    dep_env = dict(os.environ)
    dep_env.update({
        "CAPITAL_DATA_DIR": str(dep_dir),
        "DEPLOYMENT_DATA_DIR": str(dep_dir),
        "PANTHEON_GOVERNANCE_DATA_DIR": str(dep_dir),
        "PANTHEON_RUNTIME_BINDING_STORE_PATH": str(dep_dir / "runtime_bindings.json"),
        "PANTHEON_DEPLOYMENT_OUTBOX_LEASE_REQUIRED": "false",
        "PANTHEON_DEPLOYMENT_AUTH_MODE": "strict",
        "PANTHEON_DEPLOYMENT_JWT_SECRET": JWT_SECRET,
        "DEPLOYMENT_REGISTRY_BASE_URL": owners_base,
        "DEPLOYMENT_REGISTRY_SERVICE_TOKEN": reg_service_token,
        "DEPLOYMENT_GOVERNANCE_BASE_URL": owners_base,
        "DEPLOYMENT_GOVERNANCE_SERVICE_TOKEN": gov_service_token,
    })
    repo_root = str(Path(__file__).resolve().parents[2])
    dep_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "services.deployment.service:app", "--host", "127.0.0.1", "--port", str(dep_port)],
        cwd=repo_root,
        env=dep_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    def _create_real_plan(body: dict, *, tenant: str = "tenant-alpha") -> tuple[int, dict]:
        jwt_tok = encode_jwt_hs256(
            {"sub": "op-alice", "roles": ["operator"], "tenant_id": tenant, "exp": 4102444800},
            secret=JWT_SECRET,
        )
        req = urllib.request.Request(
            f"{dep_base}/api/deployment/plans",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {jwt_tok}",
                "X-Tenant-Id": tenant,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    try:
        deadline = time.time() + 15.0
        ready = False
        while time.time() < deadline:
            if dep_proc.poll() is not None:
                stderr_out = dep_proc.stderr.read().decode("utf-8", "replace") if dep_proc.stderr else ""
                raise AssertionError(f"Real Deployment service exited early: {stderr_out}")
            try:
                with urllib.request.urlopen(f"{dep_base}/health", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.1)
        assert ready, "Real Deployment service failed to start within 15s"

        # Apply ONLY Memory's unmodified native docker-compose.yml owner origins (zero Deployment URL env vars).
        _apply_native_memory_owner_env(monkeypatch, Path(repo_root))
        assert not any(
            k in os.environ
            for k in (
                "PANTHEON_DEPLOYMENT_API_URL",
                "PANTHEON_DEPLOYMENT_SERVICE_URL",
                "DEPLOYMENT_API_URL",
                "DEPLOYMENT_URL",
            )
        )
        assert main._governance_base_url() == "http://governance:8082"
        assert main._deployment_base_url() == "http://deployment:8095"

        # Simulate Compose default-network DNS resolution for the native service origins only.
        real_create_connection = socket.create_connection
        compose_dns = {
            ("deployment", 8095): ("127.0.0.1", dep_port),
            ("governance", 8082): ("127.0.0.1", owners_port),
        }
        routed_native_origins: list[tuple[str, int]] = []

        def _compose_network_create_connection(address, *args, **kwargs):
            host, port = address[0], int(address[1])
            mapped = compose_dns.get((host, port))
            if mapped is not None:
                routed_native_origins.append((host, port))
                return real_create_connection(mapped, *args, **kwargs)
            return real_create_connection(address, *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", _compose_network_create_connection)

        rollback_body = {
            "target_artifact_id": "reg-strat-lesson-0",
            "target_version": "1.1.0",
            "action_type": "replace",
        }
        base_meta = {
            "persona_id": "persona-macro",
            "lesson_candidate_id": payload["lesson_candidate_id"],
            "reflection_version": payload["reflection_version"],
        }

        # 0. Prove real Deployment owner rejects the trade_lesson_candidate approval ID (incompatible target_type).
        bad_code, bad_body = _create_real_plan({
            "plan_id": "plan-using-lesson-approval",
            "approval_decision_id": lesson_approval_id,
            "registry_id": "reg-strat-lesson-1",
            "capital_pool_id": "pool-paper-1",
            "sponsor_persona_id": "persona-macro",
            "current_stage": "paper",
            "target_stage": "canary",
            "rollback": rollback_body,
            "metadata": base_meta,
        })
        assert bad_code == 422, (bad_code, bad_body)

        # Create real DeploymentPlans via the real installed Deployment owner and its Registry/Governance contracts.
        for plan_req, tenant in (
            ({
                "plan_id": "plan-canary-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "schedule_window": {"start_at": utc_now(), "end_at": "2099-01-01T00:00:00Z"},
                "metadata": dict(base_meta),
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-live-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "canary",
                "target_stage": "live",
                "rollback": rollback_body,
                "schedule_window": {"start_at": utc_now(), "end_at": "2099-01-01T00:00:00Z"},
                "metadata": {**base_meta, "lesson_approval_decision_id": lesson_approval_id},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-draft-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "status": "draft",
                "rollback": rollback_body,
                "metadata": dict(base_meta),
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-wrong-ver-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": {**base_meta, "reflection_version": "v999"},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-wrong-cand-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": {**base_meta, "lesson_candidate_id": "other-cand-id"},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-unlinked-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": {"persona_id": "persona-macro"},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-wrong-lesson-apv-real",
                "approval_decision_id": reg_approval_id,
                "registry_id": "reg-strat-lesson-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": {**base_meta, "lesson_approval_decision_id": "apv-tlc-wrong"},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-wrong-persona-real",
                "approval_decision_id": reg_other_persona_approval_id,
                "registry_id": "reg-strat-otherp-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-other",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": {**base_meta, "persona_id": "persona-other"},
            }, "tenant-alpha"),
            ({
                "plan_id": "plan-other-tenant-real",
                "approval_decision_id": reg_other_tenant_approval_id,
                "registry_id": "reg-strat-othert-1",
                "capital_pool_id": "pool-paper-1",
                "sponsor_persona_id": "persona-macro",
                "current_stage": "paper",
                "target_stage": "canary",
                "rollback": rollback_body,
                "metadata": dict(base_meta),
            }, "tenant-beta"),
        ):
            code, created_plan = _create_real_plan(plan_req, tenant=tenant)
            assert code == 201, (plan_req["plan_id"], code, created_plan)
            assert created_plan["artifact_type"] == "model_artifact"
            assert created_plan["approval_decision_id"] != lesson_approval_id

        # 1. Promote to live directly from paper -> 422 (stage transition block)
        decide_live_payload = {
            "action": "endorse",
            "operator_id": "op-alice",
            "reason": "已確認部署計畫與治理核准，進入正式環境。",
            "audit_receipt_id": lesson_approval_id,
            "deployment_plan_ref": "plan-live-real",
            "actor_roles": ["operator"],
            "target_env": "live",
            "episodes": episodes,
        }
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json=decide_live_payload,
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 422
        assert "Promotion to live is blocked" in resp.json()["detail"]["message"]

        # 2. Promote to canary with unrelated evaluation_result evidence_refs and no deployment_plan_ref -> 422
        decide_canary_no_plan = {
            "action": "endorse",
            "operator_id": "op-alice",
            "reason": "Approved decision app-123 and deployment plan-456",
            "audit_receipt_id": lesson_approval_id,
            "actor_roles": ["operator"],
            "target_env": "canary",
            "episodes": episodes,
        }
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json=decide_canary_no_plan,
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "deployment_plan_required"
        assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}").json()["promotion_stage"] == "proposed"

        # 3. Nonexistent or cross-tenant plan MUST fail without mutation
        for missing_ref in ("does-not-exist", "plan-other-tenant-real"):
            resp = client.post(
                f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
                json={**decide_canary_no_plan, "deployment_plan_ref": missing_ref},
                headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
            )
            assert resp.status_code == 422, (missing_ref, resp.text)
            assert resp.json()["detail"]["error"] == "deployment_plan_not_found"
            assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}").json()["promotion_stage"] == "proposed"

        # 4. Draft or wrong-link real DeploymentPlans MUST fail without mutation
        for bad_ref in (
            "plan-draft-real",
            "plan-wrong-ver-real",
            "plan-wrong-cand-real",
            "plan-unlinked-real",
            "plan-wrong-lesson-apv-real",
            "plan-wrong-persona-real",
        ):
            resp = client.post(
                f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
                json={**decide_canary_no_plan, "deployment_plan_ref": bad_ref},
                headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
            )
            assert resp.status_code == 422, (bad_ref, resp.text)
            assert resp.json()["detail"]["error"] == "deployment_plan_invalid"
            assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}").json()["promotion_stage"] == "proposed"

        # 5. Unconfigured / explicitly disabled Deployment owner fails closed with 503 without mutation
        before_attempts = len(routed_native_origins)
        monkeypatch.setenv("PANTHEON_DEPLOYMENT_API_URL", "")
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json={**decide_canary_no_plan, "deployment_plan_ref": "plan-canary-real"},
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 503
        assert resp.json()["detail"]["error"] == "deployment_owner_unconfigured"
        assert len(routed_native_origins) == before_attempts + 1  # Governance check only; zero Deployment HTTP attempts
        # Remove override to restore unmodified native docker-compose.yml resolution (zero Deployment URL env vars).
        monkeypatch.delenv("PANTHEON_DEPLOYMENT_API_URL", raising=False)
        assert main._deployment_base_url() == "http://deployment:8095"

        # 6. Promote to canary with real DeploymentPlan + distinct registry_entry and trade_lesson_candidate approvals -> 200
        decide_canary_payload = {
            "action": "endorse",
            "operator_id": "op-alice",
            "reason": "已確認部署計畫，核准進入金絲雀階段。",
            "audit_receipt_id": lesson_approval_id,
            "deployment_plan_ref": "plan-canary-real",
            "actor_roles": ["operator"],
            "target_env": "canary",
            "episodes": episodes,
        }
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json=decide_canary_payload,
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["target_env"] == "canary"
        assert resp.json()["promotion_stage"] == "canary_approved"

        # 7. Promote to live from canary_approved with real live DeploymentPlan -> 200
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
            json=decide_live_payload,
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["target_env"] == "live"
        assert resp.json()["promotion_stage"] == "live_approved"

        # 8. Merge of live candidate re-verifies BOTH DeploymentPlan and its registry_entry Governance approval
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
            params={"deployment_plan_ref": "does-not-exist"},
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"},
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "deployment_plan_not_found"

        # Revoking the registry_entry approval behind the real DeploymentPlan blocks merge without mutating.
        approvals_by_id[reg_approval_id] = {
            **reg_approval,
            "decision_state": "revoked",
            "revoked_at": utc_now(),
        }
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
            params={"deployment_plan_ref": "plan-live-real"},
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["error"] == "deployment_plan_invalid"
        assert client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}").json()["review_state"] == "endorsed"

        # Restoring valid registry_entry approval allows merge -> 200.
        approvals_by_id[reg_approval_id] = dict(reg_approval)
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
            params={"deployment_plan_ref": "plan-live-real"},
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["review_state"] == "merged"
        assert ("deployment", 8095) in routed_native_origins
        assert ("governance", 8082) in routed_native_origins
    finally:
        dep_proc.terminate()
        try:
            dep_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            dep_proc.kill()
            dep_proc.wait(timeout=5)
        owners_httpd.shutdown()
        owners_httpd.server_close()


def test_memory_native_compose_resolves_deployment_and_governance_owner_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memory resolves trusted Deployment owner origin under the unmodified native docker-compose.yml env."""
    repo_root = Path(__file__).resolve().parents[2]
    compose = yaml.load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"), Loader=_ComposeLoader)
    memory_svc = compose["services"]["memory"]
    raw_env = memory_svc["environment"]

    assert raw_env["PANTHEON_GOVERNANCE_AUTHZ_URL"] == "${PANTHEON_GOVERNANCE_AUTHZ_URL:-http://governance:8082}"
    assert raw_env["PANTHEON_MEMORY_AUTH_MODE"] == "strict"
    assert "PANTHEON_MEMORY_AUTHZ_MODE" not in raw_env
    assert "default" in (memory_svc.get("networks") or [])
    assert compose["services"]["governance"]["environment"]["PORT"] == "8082"
    assert compose["services"]["deployment"]["environment"]["PORT"] == "8095"

    rendered_env = _load_native_memory_compose_env(repo_root, "docker-compose.yml")
    assert rendered_env["PANTHEON_GOVERNANCE_AUTHZ_URL"] == "http://governance:8082"

    if shutil.which("docker"):
        proc = subprocess.run(
            ["docker", "compose", "--profile", "root", "--env-file", "/dev/null", "-f", "docker-compose.yml", "config", "--format", "json"],
            cwd=repo_root,
            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0:
            rendered_doc = json.loads(proc.stdout)
            dc_env = rendered_doc["services"]["memory"]["environment"]
            assert dc_env["PANTHEON_GOVERNANCE_AUTHZ_URL"] == "http://governance:8082"
            rendered_env = {str(k): str(v) for k, v in dc_env.items() if v is not None}

    # 1. Exact native docker-compose.yml Memory environment (zero Deployment URL env vars).
    for key in _ALL_OWNER_URL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key in _ALL_OWNER_URL_ENV_KEYS:
        if key in rendered_env:
            monkeypatch.setenv(key, rendered_env[key])

    assert not any(
        k in os.environ
        for k in (
            "PANTHEON_DEPLOYMENT_API_URL",
            "PANTHEON_DEPLOYMENT_SERVICE_URL",
            "DEPLOYMENT_API_URL",
            "DEPLOYMENT_URL",
        )
    )
    assert main._governance_base_url() == "http://governance:8082"
    assert main._deployment_base_url() == "http://deployment:8095"

    # 2. Authz path suffix on PANTHEON_GOVERNANCE_AUTHZ_URL still resolves canonical compose sibling.
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://governance:8082/api/governance/authz/check")
    assert main._governance_base_url() == "http://governance:8082"
    assert main._deployment_base_url() == "http://deployment:8095"

    # 3. Explicit empty Deployment alias disables fallback and fails closed.
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_API_URL", "")
    assert main._deployment_base_url() == ""
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_API_URL", raising=False)

    # 4. Explicit non-empty override always takes precedence.
    monkeypatch.setenv("PANTHEON_DEPLOYMENT_API_URL", "https://dep.internal:8095/")
    assert main._deployment_base_url() == "https://dep.internal:8095"
    monkeypatch.delenv("PANTHEON_DEPLOYMENT_API_URL", raising=False)

    # 5. Non-compose Governance origin or completely unconfigured env never guesses a Deployment host.
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://127.0.0.1:18082")
    assert main._deployment_base_url() == ""
    monkeypatch.delenv("PANTHEON_GOVERNANCE_AUTHZ_URL", raising=False)
    assert main._deployment_base_url() == ""


def test_api_promotion_stage_bypass_repro(client: TestClient, monkeypatch) -> None:
    # Repro/Regression test for API-level promotion_stage bypass attempt
    episodes = [
        {"trade_episode_id": "ep1", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
        {"trade_episode_id": "ep2", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bear_market"},
        {"trade_episode_id": "ep3", "persona_id": "persona-macro", "tenant_id": "tenant-alpha", "regime": "bull_market"},
    ]
    payload = make_valid_candidate_payload({
        "scope": "strategy",
        "trade_episode_ids": ["ep1", "ep2", "ep3"],
        "target_env": "paper",
        "promotion_stage": "proposed",
    })
    client.post("/api/memory/trade-lessons", json=payload)

    audit_receipt_id = str(uuid.uuid4())
    mock_approved_decision = make_governance_decision(audit_receipt_id, payload)
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_approved_decision)

    # 1. Attempt to endorse target_env=paper with promotion_stage=canary_approved via API -> should return 422
    decide_bypass_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Bypass attempt step 1",
        "audit_receipt_id": audit_receipt_id,
        "deployment_plan_ref": "plan-456",
        "actor_roles": ["operator"],
        "target_env": "paper",
        "promotion_stage": "canary_approved",
        "episodes": episodes,
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_bypass_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 422
    assert "Invalid promotion_stage" in resp.json()["detail"]["message"]

    # 2. Verify that the candidate is still "proposed" stage
    resp = client.get(f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}")
    assert resp.status_code == 200
    assert resp.json()["target_env"] == "paper"
    assert resp.json()["promotion_stage"] == "proposed"

    # 3. Attempt to endorse directly to live bypassing canary stage -> should return 422
    decide_live_bypass_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Bypass attempt step 2",
        "audit_receipt_id": audit_receipt_id,
        "deployment_plan_ref": "plan-456",
        "actor_roles": ["operator"],
        "target_env": "live",
        "promotion_stage": "live_approved",
        "episodes": episodes,
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_live_bypass_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 422
    assert "Promotion to live is blocked" in resp.json()["detail"]["message"]


def test_api_create_candidate_fail_closed_canary_live(client: TestClient) -> None:
    # 1. Reject target_env="canary" via API -> 422
    payload_canary = make_valid_candidate_payload({"target_env": "canary"})
    resp = client.post("/api/memory/trade-lessons", json=payload_canary)
    assert resp.status_code == 422
    assert "Cannot create candidate with target_env 'canary'" in resp.json()["detail"]["message"]

    # 2. Reject target_env="live" via API -> 422
    payload_live = make_valid_candidate_payload({"target_env": "live"})
    resp = client.post("/api/memory/trade-lessons", json=payload_live)
    assert resp.status_code == 422
    assert "Cannot create candidate with target_env 'live'" in resp.json()["detail"]["message"]

    # 3. Reject promotion_stage="canary_approved" via API -> 422
    payload_stage = make_valid_candidate_payload({"promotion_stage": "canary_approved"})
    resp = client.post("/api/memory/trade-lessons", json=payload_stage)
    assert resp.status_code == 422
    assert "Cannot create candidate with promotion_stage 'canary_approved'" in resp.json()["detail"]["message"]


def test_api_spoofed_role_negative(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=payload)

    # Attempt to spoof role via body but passing non-authorized roles in headers -> 403
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": str(uuid.uuid4()),
        "actor_roles": ["operator"], # Spoofing role in JSON body
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "trainer_session"} # Headers are authoritative!
    )
    assert resp.status_code == 403


def test_api_authz_dependency_unavailable_negative(client: TestClient, monkeypatch) -> None:
    payload = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=payload)

    # Set authz mode to remote, but do not provide a URL or mock failure to simulate dependency unavailable
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "remote")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "") # Empty -> unconfigured

    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "Approved",
        "audit_receipt_id": str(uuid.uuid4()),
    }
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "Governance authz unconfigured" in resp.json()["detail"]["message"]

    # Now provide a URL but simulate a connection failure
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://invalid-governance-service-url")
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "Governance authz service unavailable" in resp.json()["detail"]["message"]


def test_api_merge_revalidate_receipt_sensitive(client: TestClient, monkeypatch) -> None:
    # Sensitive change: scope is 'risk'
    payload = make_valid_candidate_payload({
        "scope": "risk",
        "proposed_change": "Change leverage limit from 2x to 3x",
    })
    _journal_for(payload)
    client.post("/api/memory/trade-lessons", json=payload)

    audit_receipt_id = str(uuid.uuid4())
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "已確認治理核准，準備合併。",
        "audit_receipt_id": audit_receipt_id,
        "actor_roles": ["operator"],
    }

    # Endorse first with valid mocked approval
    mock_approved_decision = make_governance_decision(audit_receipt_id, payload)
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_approved_decision)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200, resp.text

    # Case A: At merge, mock decision to be None (revoked or not found) -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: None)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "not found at merge" in resp.json()["detail"]["message"]

    # Case B: At merge, mock decision is not approved (rejected / revoked / expired) -> 403
    for overrides, expected_err in (
        ({"decision": "rejected"}, "governance_approval_refused"),
        ({"decision_state": "revoked", "revoked_at": utc_now()}, "governance_approval_refused"),
        ({"expires_at": "2000-01-01T00:00:00Z"}, "governance_approval_expired"),
    ):
        bad_dec = make_governance_decision(audit_receipt_id, payload, overrides)
        monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id, dec=bad_dec: dec)
        resp = client.post(
            f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
            headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["error"] == expected_err

    # Case C: At merge, mock decision matches approved -> 200
    _record_review(client, payload["lesson_candidate_id"], tenant="tenant-alpha", secret=JWT_SECRET)
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_approved_decision)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200
    assert resp.json()["review_state"] == "merged"


def test_api_decide_and_merge_target_validation_negative(client: TestClient, monkeypatch) -> None:
    # Create a candidate
    payload = make_valid_candidate_payload({
        "scope": "risk",
        "proposed_change": "Change leverage limit from 2x to 3x",
    })
    client.post("/api/memory/trade-lessons", json=payload)

    audit_receipt_id = str(uuid.uuid4())
    decide_payload = {
        "action": "endorse",
        "operator_id": "op-alice",
        "reason": "已確認治理核准紀錄。",
        "audit_receipt_id": audit_receipt_id,
        "actor_roles": ["operator"],
    }

    # Case A: Missing target_id at decide -> 403
    mock_missing_target_id = make_governance_decision(audit_receipt_id, payload)
    mock_missing_target_id.pop("target_id")
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_missing_target_id)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_id is missing or empty" in resp.json()["detail"]["message"]

    # Case B: Mismatched target_id at decide -> 403
    mock_wrong_target_id = make_governance_decision(audit_receipt_id, payload, {"target_id": "wrong-id"})
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_wrong_target_id)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_id mismatch" in resp.json()["detail"]["message"]

    # Case C: Missing target_version at decide -> 403
    mock_missing_target_version = make_governance_decision(audit_receipt_id, payload)
    mock_missing_target_version.pop("target_version")
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_missing_target_version)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_version is missing or empty" in resp.json()["detail"]["message"]

    # Case D: Mismatched target_version at decide -> 403
    mock_wrong_target_version = make_governance_decision(audit_receipt_id, payload, {"target_version": "v999"})
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_wrong_target_version)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_version mismatch" in resp.json()["detail"]["message"]

    # Endorse it with correct mock to test merge negative cases
    mock_approved_decision = make_governance_decision(audit_receipt_id, payload)
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_approved_decision)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/decide",
        json=decide_payload,
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 200, resp.text

    # Case E: Missing target_id at merge -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_missing_target_id)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_id is missing or empty at merge" in resp.json()["detail"]["message"]

    # Case F: Mismatched target_id at merge -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_wrong_target_id)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_id mismatch" in resp.json()["detail"]["message"]

    # Case G: Missing target_version at merge -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_missing_target_version)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_version is missing or empty at merge" in resp.json()["detail"]["message"]

    # Case H: Mismatched target_version at merge -> 403
    monkeypatch.setattr(main, "_fetch_governance_approval", lambda d_id: mock_wrong_target_version)
    resp = client.post(
        f"/api/memory/trade-lessons/{payload['lesson_candidate_id']}/merge",
        headers={"X-Actor-ID": "op-alice", "X-Actor-Roles": "operator"}
    )
    assert resp.status_code == 403
    assert "target_version mismatch" in resp.json()["detail"]["message"]


def test_governance_base_url_reuses_authz_origin(monkeypatch) -> None:
    for key in (
        "PANTHEON_GOVERNANCE_APPROVAL_API_URL",
        "PANTHEON_GOVERNANCE_API_URL",
        "PANTHEON_GOVERNANCE_SERVICE_URL",
        "PANTHEON_GOVERNANCE_AUTHZ_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    assert main._governance_base_url() == ""
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://governance:8082/")
    assert main._governance_base_url() == "http://governance:8082"
    assert main._governance_authz_url() == "http://governance:8082/api/governance/authz/check"
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://governance:8082/api/governance/authz/check")
    assert main._governance_base_url() == "http://governance:8082"
    assert main._governance_authz_url() == "http://governance:8082/api/governance/authz/check"


def test_content_bound_lesson_replay_and_conflict(client: TestClient) -> None:
    payload = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=payload)
    cid = payload["lesson_candidate_id"]

    # 1. Submit review with idempotency key
    sub_headers = {"Idempotency-Key": "idemp-sub-bound"}
    r1 = client.post(f"/api/memory/trade-lessons/{cid}/submit-review", headers=sub_headers, json={"reason": "reason-a"})
    assert r1.status_code == 200
    assert r1.json()["review_state"] == "pending_review"

    # Replay same key + same reason -> 200 idempotent replay
    r2 = client.post(f"/api/memory/trade-lessons/{cid}/submit-review", headers=sub_headers, json={"reason": "reason-a"})
    assert r2.status_code == 200
    assert r2.json().get("meta", {}).get("idempotent_replay") is True

    # Replay same key + different reason -> 409 conflict
    r3 = client.post(f"/api/memory/trade-lessons/{cid}/submit-review", headers=sub_headers, json={"reason": "reason-b"})
    assert r3.status_code == 409

    # 2. Decide with idempotency key
    dec_headers = {"Idempotency-Key": "idemp-dec-bound"}
    d_body = {
        "action": "reject", "operator_id": "op-alice", "reason": "insufficient evidence",
        "audit_receipt_id": "aud-123", "actor_roles": ["operator"], "target_env": "paper",
    }
    r4 = client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=dec_headers, json=d_body)
    assert r4.status_code == 200
    assert r4.json()["review_state"] == "rejected"

    # Replay same key + same payload -> 200 idempotent replay
    r5 = client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=dec_headers, json=d_body)
    assert r5.status_code == 200
    assert r5.json().get("meta", {}).get("idempotent_replay") is True

    # Replay same key + changed target_env -> 409 conflict (reproduced Codex2 finding 3)
    d_body_conflict = dict(d_body, target_env="live", promotion_stage="live_approved")
    r6 = client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=dec_headers, json=d_body_conflict)
    assert r6.status_code == 409

    # Replay same key + changed episodes -> 409 conflict
    d_body_ep = dict(d_body, episodes=[{"trade_episode_id": "ep-diff"}])
    r7 = client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=dec_headers, json=d_body_ep)
    assert r7.status_code == 409

    # Verify no standalone idempotency file was created (Finding 4)
    cand_path = main._candidate_store_path()
    assert not (cand_path.parent / "trade_lesson_idempotency.json").exists()


def test_lesson_competing_writers_and_crash_restart(client: TestClient) -> None:
    from concurrent.futures import ThreadPoolExecutor
    p1 = make_valid_candidate_payload()
    p2 = make_valid_candidate_payload()
    client.post("/api/memory/trade-lessons", json=p1)
    client.post("/api/memory/trade-lessons", json=p2)

    def _decide(payload_and_key):
        p, key = payload_and_key
        cid = p["lesson_candidate_id"]
        return client.post(
            f"/api/memory/trade-lessons/{cid}/decide",
            headers={"Idempotency-Key": key},
            json={"action": "reject", "operator_id": "op-alice", "reason": "reject", "audit_receipt_id": "aud", "actor_roles": ["operator"]},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_decide, [(p1, "comp-key-1"), (p2, "comp-key-2")]))

    assert all(r.status_code == 200 for r in results)

    # Crash-restart: load fresh store from disk
    from services.persona.lesson_governance import TradeLessonCandidateStore
    fresh_store = TradeLessonCandidateStore(main._candidate_store_path())
    assert fresh_store.get(p1["lesson_candidate_id"])["review_state"] == "rejected"
    assert fresh_store.get(p2["lesson_candidate_id"])["review_state"] == "rejected"
    # Replay check in fresh store
    _, replayed = fresh_store.transition_with_idempotency(p1["lesson_candidate_id"], lambda c: c, idempotency_key="comp-key-1", content={"candidate_id": p1["lesson_candidate_id"], "action": "decide", "tenant_id": "tenant-alpha", "actor_id": "op-alice", "decision": "reject", "reason": "reject", "audit_receipt_id": "aud", "target_env": None, "promotion_stage": None, "episodes": None})
    assert replayed is True


# --- Reflection -> registered candidate -> paper endorsement -> merged memory (real entry points) ---

import contextlib
import io
import urllib.error

from services.persona import test_trade_reflection_owner as _reflection_tests
from services.persona.lesson_governance import MemoryLessonRegistrar

EP_A, EP_B, EP_C = (str(uuid.uuid4()) for _ in range(3))

# The trade journal owner as seen by memory: only this table is ever consulted, never the caller's payload.
JOURNAL: dict = {}
_REAL_READ_JOURNAL_EPISODE = main._read_journal_episode


@pytest.fixture(autouse=True)
def _journal(monkeypatch):
    JOURNAL.clear()

    def read(episode_id: str, tenant_id: str):
        row = JOURNAL.get(episode_id)
        return dict(row) if row and row.get("tenant_id") == tenant_id else None

    monkeypatch.setattr(main, "_read_journal_episode", read)
    yield
    JOURNAL.clear()


class _LessonProvider:
    name = "mock-openclaw"
    model = "mock-model-v1"

    def __init__(self, lessons: list[dict]) -> None:
        self.lessons = lessons

    def reflect(self, *, facts: dict, trigger: str) -> dict:
        return {
            "expected_vs_actual": {"thesis": "supported", "entry_quality": "good"}, "attribution": "process",
            "counterfactuals": [{"alternative_action": "wait", "estimated_impact": "higher", "assumptions": "same"}],
            "lesson_candidates": self.lessons, "mistakes": [], "what_worked": [], "unknowns": [], "followups": [],
        }


def _bridge(memory_client: TestClient):
    @contextlib.contextmanager
    def _open(request, timeout=None):
        path = request.full_url.split("://", 1)[1].split("/", 1)[1]
        response = memory_client.post("/" + path, content=request.data, headers=dict(request.header_items()))
        if response.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, response.status_code, "err", {}, io.BytesIO(response.content))
        yield response
    return _open


def _run_reflection(monkeypatch, tmp_path, client: TestClient, lessons: list[dict], episode_id: str = EP_A):
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", _reflection_tests.JWT_SECRET)
    telemetry = {episode_id: {"trade_episode_id": episode_id, "persona_id": "p-alpha", "tenant_id": "tenant-1", "status": "closed", "realized_pnl": 1.0}}
    JOURNAL.update(telemetry)
    _unused, _owner, _ = _reflection_tests._setup_app(str(tmp_path), monkeypatch, provider=_LessonProvider(lessons), telemetry_data=telemetry)
    # rebuild the persona app with the real registrar wired to the memory app
    from services.persona.write_owner import create_app
    persona_client = TestClient(create_app(
        owner=_owner, reflection_provider=_LessonProvider(lessons), telemetry_fetcher=lambda e, t, a: telemetry.get(e),
        lesson_registrar=MemoryLessonRegistrar("http://memory.test", urlopen_fn=_bridge(client)),
    ))
    headers = {**_reflection_tests._auth_header("tenant-1"), "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
    response = persona_client.post(f"/api/personas/p-alpha/trade-reflections/{episode_id}:retry", json={"reason": "register"}, headers=headers)
    assert response.status_code == 202, response.text
    return response.json()["data"]


def _memory_auth(client: TestClient) -> dict:
    token = encode_jwt_hs256({"sub": "test-operator", "roles": ["operator", "admin", "persona.admin"], "tenant_id": "tenant-1", "exp": 4102444800}, secret=_reflection_tests.JWT_SECRET)
    return {"Authorization": f"Bearer {token}"}


def _risk_auth(roles=("operator", "risk"), actor="p-risk", tenant="tenant-1", secret=_reflection_tests.JWT_SECRET) -> dict:
    token = encode_jwt_hs256({"sub": actor, "roles": list(roles), "tenant_id": tenant, "exp": 4102444800}, secret=secret)
    return {"Authorization": f"Bearer {token}"}


def _record_review(client, cid, verdict="approve", **kw) -> dict:
    resp = client.post(f"/api/memory/trade-lessons/{cid}/risk-review", json={"verdict": verdict}, headers=_risk_auth(**kw))
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_reflection_to_registered_candidate_to_endorsement_to_merged_memory(client, tmp_path, monkeypatch):
    data = _run_reflection(monkeypatch, tmp_path, client, [{"scope": "execution", "proposed_change": "enter on pullbacks", "confidence": 0.8}])
    assert data["lesson_registration"]["status"] == "registered" and len(data["lesson_registration"]["registered"]) == 1
    auth = _memory_auth(client)
    candidates = client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"]
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["review_state"] == "proposed" and cand["trade_episode_ids"] == [EP_A] and cand["expiry"] and cand["persona_id"] == "p-alpha"

    cid = cand["lesson_candidate_id"]
    # self review, non-risk reviewer refused at record time; fabricated / rejecting reviews refused at endorse time
    assert client.post(f"/api/memory/trade-lessons/{cid}/risk-review", json={"verdict": "approve"}, headers=_risk_auth(actor="p-alpha")).status_code == 403
    assert client.post(f"/api/memory/trade-lessons/{cid}/risk-review", json={"verdict": "approve"}, headers=_risk_auth(roles=("operator",))).status_code == 403
    for bad in ({"review_id": str(uuid.uuid4())}, {"review_id": ""}):
        assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": bad}, headers=auth).status_code == 422
    # supporting episodes are never accepted from the caller
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": {"review_id": "x"}, "episodes": []}, headers=auth).status_code == 422
    review = _record_review(client, cid)
    done = client.post(f"/api/memory/trade-lessons/{cand['lesson_candidate_id']}/paper-endorse", json={"risk_review": review}, headers=auth)
    assert done.status_code == 200, done.text
    assert done.json()["review_state"] == "merged" and review["review_id"] in done.json()["receipt"]["reason"]
    entry = main._persona_store().get(f"pmem-lesson-{cand['lesson_candidate_id']}")
    assert entry is not None and entry.persona_id == "p-alpha" and entry.memory_type == "strategy_lesson"

    # re-running registration for the same reflection never registers twice
    registrar = MemoryLessonRegistrar("http://memory.test", urlopen_fn=_bridge(client))
    again = registrar.register([{**cand}], _memory_auth(client)["Authorization"])
    assert again["already_registered"] == [cand["lesson_candidate_id"]]


def test_sensitive_lesson_stays_pending_human_endorsement(client, tmp_path, monkeypatch):
    _run_reflection(monkeypatch, tmp_path, client, [{"scope": "risk", "proposed_change": "raise position limit", "confidence": 0.9}])
    auth = _memory_auth(client)
    cand = client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"][0]
    review = _record_review(client, cand["lesson_candidate_id"])
    assert client.post(f"/api/memory/trade-lessons/{cand['lesson_candidate_id']}/paper-endorse", json={"risk_review": review}, headers=auth).status_code == 422
    assert client.get(f"/api/memory/trade-lessons/{cand['lesson_candidate_id']}", headers=auth).json()["review_state"] == "proposed"


def test_expired_and_quarantined_never_merge(client, tmp_path, monkeypatch):
    _run_reflection(monkeypatch, tmp_path, client, [{"scope": "execution", "proposed_change": "tighten entries", "confidence": 0.6}, {"scope": "execution", "proposed_change": "wider entries", "confidence": 0.6}])
    auth = _memory_auth(client)
    first, second = client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"]
    review_first, review_second = _record_review(client, first["lesson_candidate_id"]), _record_review(client, second["lesson_candidate_id"])
    # quarantine one
    client.post(f"/api/memory/trade-lessons/{first['lesson_candidate_id']}/decide", headers=auth, json={"action": "quarantine", "operator_id": "test-operator", "reason": "suspect", "audit_receipt_id": str(uuid.uuid4())})
    assert client.post(f"/api/memory/trade-lessons/{first['lesson_candidate_id']}/paper-endorse", json={"risk_review": review_first}, headers=auth).status_code == 422
    # expire the other in the store
    store = main._candidate_store()
    expired = {**store.get(second["lesson_candidate_id"]), "expiry": "2000-01-01T00:00:00Z"}
    store.update(expired)
    assert client.post(f"/api/memory/trade-lessons/{second['lesson_candidate_id']}/paper-endorse", json={"risk_review": review_second}, headers=auth).status_code == 422
    assert client.post(f"/api/memory/trade-lessons/{second['lesson_candidate_id']}/merge", headers=auth).status_code == 422


def test_risk_review_is_bound_to_candidate_and_tenant(client, tmp_path, monkeypatch):
    _run_reflection(monkeypatch, tmp_path, client, [{"scope": "execution", "proposed_change": "a", "confidence": 0.6}, {"scope": "execution", "proposed_change": "b", "confidence": 0.6}])
    auth = _memory_auth(client)
    first, second = client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"]
    review = _record_review(client, first["lesson_candidate_id"])
    # a receipt for another candidate cannot endorse this one
    assert client.post(f"/api/memory/trade-lessons/{second['lesson_candidate_id']}/paper-endorse", json={"risk_review": review}, headers=auth).status_code == 422
    # stale receipt: candidate version moved on
    store = main._candidate_store()
    store.update({**store.get(first["lesson_candidate_id"]), "reflection_version": "v9"})
    assert client.post(f"/api/memory/trade-lessons/{first['lesson_candidate_id']}/paper-endorse", json={"risk_review": review}, headers=auth).status_code == 422


def test_pattern_gate_ignores_unrelated_episodes(client):
    ids = [str(uuid.uuid4()) for _ in range(3)]
    payload = make_valid_candidate_payload({"scope": "strategy", "trade_episode_ids": ids, "tenant_id": "tenant-alpha"})
    assert client.post("/api/memory/trade-lessons", json=payload).status_code == 201
    cid = payload["lesson_candidate_id"]
    token = encode_jwt_hs256({"sub": "p-risk", "roles": ["operator", "risk"], "tenant_id": "tenant-alpha", "exp": 4102444800}, secret=JWT_SECRET)
    review = client.post(f"/api/memory/trade-lessons/{cid}/risk-review", json={"verdict": "approve"}, headers={"Authorization": f"Bearer {token}"}).json()
    ep = lambda i, tenant, persona, regime: {"trade_episode_id": i, "tenant_id": tenant, "persona_id": persona, "regime": regime}
    JOURNAL.update({i: e for i, e in zip(ids, (ep(ids[0], "tenant-alpha", payload["persona_id"], "bull"), ep(ids[1], "tenant-alpha", "other", "bear"), ep(ids[2], "tenant-alpha", payload["persona_id"], "bull")))})
    # a journal episode of another persona is refused outright (never counted)
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}).status_code == 422
    # all one regime: the cross-regime gate refuses
    JOURNAL[ids[1]] = ep(ids[1], "tenant-alpha", payload["persona_id"], "bull")
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}).status_code == 422
    JOURNAL[ids[1]] = ep(ids[1], "tenant-alpha", payload["persona_id"], "bear")
    done = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review})
    assert done.status_code == 200 and done.json()["review_state"] == "merged"


@pytest.mark.parametrize("scope", ["strategy", "regime", "pattern"])
def test_padded_pattern_scope_cannot_bypass_sample_and_regime_gates(client, tmp_path, monkeypatch, scope):
    lessons = [{"scope": padded, "proposed_change": f"prefer pullbacks {n}", "confidence": 0.7} for n, padded in enumerate((f" {scope} ", f"  {scope.upper()}\t"))]
    # 1. New reflections reject padded/uppercase scopes before anything is registered in Memory.
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", _reflection_tests.JWT_SECRET)
    telemetry = {EP_A: {"trade_episode_id": EP_A, "persona_id": "p-alpha", "tenant_id": "tenant-1", "status": "closed", "realized_pnl": 1.0}}
    JOURNAL.update(telemetry)
    _, owner, _ = _reflection_tests._setup_app(str(tmp_path), monkeypatch, provider=_LessonProvider(lessons), telemetry_data=telemetry)
    from services.persona.write_owner import create_app
    persona_client = TestClient(create_app(
        owner=owner, reflection_provider=_LessonProvider(lessons), telemetry_fetcher=lambda e, t, a: telemetry.get(e),
        lesson_registrar=MemoryLessonRegistrar("http://memory.test", urlopen_fn=_bridge(client)),
    ))
    auth = _memory_auth(client)
    rejected = persona_client.post(
        f"/api/personas/p-alpha/trade-reflections/{EP_A}:retry",
        json={"reason": "reject padded scope"},
        headers={**_reflection_tests._auth_header("tenant-1"), "Idempotency-Key": f"k-{uuid.uuid4().hex}"},
    )
    assert rejected.status_code == 503, rejected.text
    assert client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"] == []

    # 2. Posting padded/uppercase scopes directly to Memory still cannot bypass sample and cross-regime gates.
    for n, lesson in enumerate(lessons):
        payload = make_valid_candidate_payload({
            "persona_id": "p-alpha",
            "tenant_id": "tenant-1",
            "trade_episode_ids": [EP_A],
            "scope": lesson["scope"],
            "proposed_change": lesson["proposed_change"],
            "confidence": lesson["confidence"],
        })
        created = client.post("/api/memory/trade-lessons", json=payload, headers=auth)
        assert created.status_code == 201, created.text
        cid = payload["lesson_candidate_id"]
        review = _record_review(client, cid)
        resp = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=auth)
        assert resp.status_code == 422, (n, resp.text)
        assert client.get(f"/api/memory/trade-lessons/{cid}", headers=auth).json()["review_state"] != "merged"
        assert main._persona_store().get(f"pmem-lesson-{cid}") is None


def test_reflection_to_candidate_to_govern_execution_vs_sizing(client, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services.persona.consult_triggers import RISK_PERSONA_ID
    from services.persona.lesson_cycle import LessonCycle

    clean_change = "enter on pullbacks after opening spread normalizes"
    sizing_change = "reduce entry sizing when opening spread widens"
    _run_reflection(
        monkeypatch,
        tmp_path,
        client,
        [
            {"scope": "execution", "proposed_change": clean_change, "confidence": 0.8},
            {"scope": "execution", "proposed_change": sizing_change, "confidence": 0.8},
        ],
    )
    auth = _memory_auth(client)
    candidates = client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"]
    assert len(candidates) == 2
    by_change = {c["proposed_change"]: c for c in candidates}
    clean_id = by_change[clean_change]["lesson_candidate_id"]
    sizing_id = by_change[sizing_change]["lesson_candidate_id"]

    asked = []

    def risk_turn(persona_id, prompt):
        asked.append((persona_id, prompt))
        return SimpleNamespace(
            status="completed",
            persona_id=persona_id,
            decision=json.dumps({"verdict": "approve", "reason": "no control weakened"}),
        )

    def memory_http(method, url, headers, body):
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        if method == "GET":
            resp = client.get(path, headers=headers)
        else:
            resp = client.post(path, headers=headers, json=body)
        return resp.status_code, resp.json()

    monkeypatch.setenv("PERSONA_JWT_SECRET", _reflection_tests.JWT_SECRET)
    governed = LessonCycle(
        turn_runner=risk_turn,
        memory_url="http://memory.test",
        http=memory_http,
        env={"PERSONA_JWT_SECRET": _reflection_tests.JWT_SECRET, "PANTHEON_MEMORY_API_URL": "http://memory.test"},
    ).govern({"persona_id": "p-alpha", "tenant_id": "tenant-1"})
    results = {r["lesson_candidate_id"]: r for r in governed["results"]}

    assert [p for p, _ in asked] == [RISK_PERSONA_ID]
    assert clean_id in asked[0][1]
    assert sizing_id not in asked[0][1]

    assert results[clean_id]["status"] == "merged"
    assert client.get(f"/api/memory/trade-lessons/{clean_id}", headers=auth).json()["review_state"] == "merged"
    assert main._persona_store().get(f"pmem-lesson-{clean_id}") is not None

    assert results[sizing_id]["status"] == "skipped"
    assert results[sizing_id]["reason"] == "human_endorsement_required"
    assert client.get(f"/api/memory/trade-lessons/{sizing_id}", headers=auth).json()["review_state"] == "proposed"
    assert main._persona_store().get(f"pmem-lesson-{sizing_id}") is None


def test_legacy_free_text_candidates_load_unchanged_and_cannot_paper_endorse(client, monkeypatch):
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", _reflection_tests.JWT_SECRET)
    JOURNAL[EP_A] = {
        "trade_episode_id": EP_A,
        "persona_id": "p-alpha",
        "tenant_id": "tenant-1",
        "status": "closed",
        "realized_pnl": 1.0,
    }
    legacy_scopes = (
        "Paper-trade performance attribution",
        "Scheduled paper-trade review",
        "Runtime reconciliation",
        "Paper-trade evidence",
        "pre-trade governance",
        "position sizing",
        "post-trade telemetry",
        "exit attribution",
        "scheduled_pattern/exit auditability",
    )
    auth = _memory_auth(client)
    created_ids = {}
    for scope in legacy_scopes:
        payload = make_valid_candidate_payload({
            "persona_id": "p-alpha",
            "tenant_id": "tenant-1",
            "trade_episode_ids": [EP_A],
            "scope": scope,
            "proposed_change": "legacy candidate note",
        })
        resp = client.post("/api/memory/trade-lessons", json=payload, headers=auth)
        assert resp.status_code == 201, resp.text
        created_ids[payload["lesson_candidate_id"]] = scope

    listed = {c["lesson_candidate_id"]: c for c in client.get("/api/memory/trade-lessons", headers=auth).json()["candidates"]}
    for cid, scope in created_ids.items():
        assert listed[cid]["scope"] == scope
        assert listed[cid]["review_state"] == "proposed"
        review = _record_review(client, cid)
        refused = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=auth)
        assert refused.status_code == 422
        assert "human endorsement" in refused.text
        assert client.get(f"/api/memory/trade-lessons/{cid}", headers=auth).json()["review_state"] == "proposed"
        assert main._persona_store().get(f"pmem-lesson-{cid}") is None


def test_scheduled_pattern_service_credential_registers_via_real_entry_points(client, tmp_path, monkeypatch):
    """Scheduled path authenticates with the opaque persona service token; registrar mints a tenant-bound JWT for memory."""
    from services.persona.lesson_governance import MemoryLessonRegistrar
    from services.persona.test_trade_reflection_owner import JWT_SECRET, MockReflectionProvider, _auth_header, _setup_app
    from services.persona.write_owner import create_app

    _, owner, _ = _setup_app(str(tmp_path), monkeypatch)
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PERSONA_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", "persona-svc-token")
    rows = [dict(trade_episode_id=f"ep-{i}", persona_id="p-alpha", tenant_id="tenant-1", status="closed") for i in range(3)]
    persona = TestClient(create_app(owner=owner, reflection_provider=MockReflectionProvider(), pattern_episode_lister=lambda p, t: rows,
                                    lesson_registrar=MemoryLessonRegistrar("http://memory.test", urlopen_fn=_bridge(client))))
    path = "/api/personas/p-alpha/trade-reflections:pattern-review"
    service = persona.post(path, json={"tenant_id": "tenant-1"}, headers={"Authorization": "Bearer persona-svc-token"})
    assert service.status_code == 200, service.text
    listed = client.get("/api/memory/trade-lessons", headers=_auth_header()).json()
    assert listed["count"] >= 1 and all(c["tenant_id"] == "tenant-1" for c in listed["candidates"])
    jwt = persona.post(path, json={"tenant_id": "tenant-1"}, headers=_auth_header())
    assert jwt.status_code == 200, jwt.text


def test_registrar_service_path_fails_closed_without_secret(monkeypatch):
    from services.persona.lesson_governance import MemoryLessonRegistrar

    monkeypatch.delenv("PERSONA_JWT_SECRET", raising=False)
    monkeypatch.delenv("PANTHEON_BFF_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        MemoryLessonRegistrar("http://memory.test", urlopen_fn=lambda *a, **k: None).register(
            [{"lesson_candidate_id": "x", "tenant_id": "t"}], "Bearer opaque")


# --- paper endorsement callers (TRADE-LESSON-LOOP-CALLERS-20261115) ---------------------------

def _persona_svc_auth(tenant="tenant-1") -> dict:
    token = encode_jwt_hs256({"sub": "persona-service", "roles": ["persona-svc"], "tenant_id": tenant, "exp": 4102444800}, secret=_reflection_tests.JWT_SECRET)
    return {"Authorization": f"Bearer {token}"}


def _journal_candidate(client, monkeypatch, tmp_path, lessons=None):
    _run_reflection(monkeypatch, tmp_path, client, lessons or [{"scope": "execution", "proposed_change": "enter on pullbacks", "confidence": 0.8}])
    return client.get("/api/memory/trade-lessons", headers=_memory_auth(client)).json()["candidates"][0]


def test_persona_service_endorses_paper_lessons_on_a_recorded_risk_review_without_operator_roles(client, tmp_path, monkeypatch):
    cand = _journal_candidate(client, monkeypatch, tmp_path)
    cid, svc = cand["lesson_candidate_id"], _persona_svc_auth()
    assert client.get("/api/memory/trade-lessons", headers=svc).json()["count"] == 1  # lists its own tenant's candidates
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": {"review_id": str(uuid.uuid4())}}, headers=svc).status_code == 422
    # the service principal cannot use the other governance routes
    assert client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=svc, json={"action": "endorse", "operator_id": "persona-service", "reason": "x", "audit_receipt_id": str(uuid.uuid4())}).status_code == 403
    review = _record_review(client, cid)
    done = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=svc)
    assert done.status_code == 200 and done.json()["review_state"] == "merged"
    entry = main._persona_store().get(f"pmem-lesson-{cid}")
    assert {"strategy_lesson", "execution", "p-alpha"} <= set(entry.content["tags"])


def test_merged_lesson_carries_the_journal_family_and_underlying_tags(client, tmp_path, monkeypatch):
    cand = _journal_candidate(client, monkeypatch, tmp_path)
    JOURNAL[EP_A] = {**JOURNAL[EP_A], "strategy_id": "Trend", "instrument_id": "2330.TW"}
    cid = cand["lesson_candidate_id"]
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": _record_review(client, cid)}, headers=_persona_svc_auth()).status_code == 200
    tags = main._persona_store().get(f"pmem-lesson-{cid}").content["tags"]
    assert "family:trend" in tags and "underlying:2330" in tags


def test_risk_persona_rejection_is_the_terminal_paper_decision(client, tmp_path, monkeypatch):
    cand = _journal_candidate(client, monkeypatch, tmp_path)
    cid = cand["lesson_candidate_id"]
    rejected = _record_review(client, cid, verdict="reject")
    stored = client.get(f"/api/memory/trade-lessons/{cid}", headers=_memory_auth(client)).json()
    assert stored["review_state"] == "rejected" and rejected["review_id"] in stored["receipt"]["reason"]
    again = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": rejected}, headers=_persona_svc_auth())
    assert again.status_code == 422 and main._persona_store().get(f"pmem-lesson-{cid}") is None


def test_supporting_episodes_come_only_from_the_journal_owner_and_fail_closed(client, tmp_path, monkeypatch):
    cand = _journal_candidate(client, monkeypatch, tmp_path)
    cid, svc = cand["lesson_candidate_id"], _persona_svc_auth()
    review = _record_review(client, cid)
    # a caller-supplied episode list is refused outright
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review, "episodes": [JOURNAL[EP_A]]}, headers=svc).status_code == 422
    # journal has no such episode
    saved = JOURNAL.pop(EP_A)
    missing = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=svc)
    assert missing.status_code == 422 and missing.json()["detail"]["error"] == "supporting_episode_not_found"
    # another persona's episode never supports this lesson
    JOURNAL[EP_A] = {**saved, "persona_id": "p-other"}
    assert client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=svc).json()["detail"]["error"] == "supporting_episode_foreign"
    # journal owner unreachable / unconfigured: 503 with the reason, candidate untouched
    def down(episode_id, tenant_id):
        raise RuntimeError("trade journal owner is not configured")
    monkeypatch.setattr(main, "_read_journal_episode", down)
    unavailable = client.post(f"/api/memory/trade-lessons/{cid}/paper-endorse", json={"risk_review": review}, headers=svc)
    assert unavailable.status_code == 503 and unavailable.json()["detail"]["error"] == "supporting_episodes_unavailable"
    assert client.get(f"/api/memory/trade-lessons/{cid}", headers=_memory_auth(client)).json()["review_state"] == "proposed"


def test_journal_reader_calls_the_owner_with_the_service_credential(monkeypatch):
    seen = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"trade_episode_id": "e1"}).encode()

    def fake(request, timeout=None):
        seen.update(url=request.full_url, auth=request.get_header("Authorization"), tenant=request.get_header("X-tenant-id"))
        return Response()

    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://telemetry.test/")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "svc-token")
    monkeypatch.setattr(main.urllib.request, "urlopen", fake)
    assert _REAL_READ_JOURNAL_EPISODE("e1", "tenant-1") == {"trade_episode_id": "e1"}
    assert seen == {"url": "http://telemetry.test/api/telemetry/trade-episodes/e1", "auth": "Bearer svc-token", "tenant": "tenant-1"}
    monkeypatch.delenv("PANTHEON_TELEMETRY_SERVICE_TOKEN")
    with pytest.raises(RuntimeError, match="not configured"):
        _REAL_READ_JOURNAL_EPISODE("e1", "tenant-1")


# -- human-endorsed lessons are merged by the daily cycle (LESSON-HUMAN-ENDORSED-MERGE-20261224) --------------
# Real rows of 2026-12-24 (id, persona, free-text scope, expiry); real Memory and Governance apps over HTTP,
# the real LessonCycle and case-file composer. The journal owner is the JOURNAL table above.
_ROW_PERSONA_A, _ROW_PERSONA_B = "persona-2448c7053e33ea48da47", "persona-ee7112a829d38b9135ac"
_ROWS = (
    ("9fdb7fd8-48a9-494f-a08d-76258a72d24a", _ROW_PERSONA_A, "Paper-trade evidence", "2027-01-06T23:49:00Z"),
    ("5652100a-3df7-4aaa-ad19-cf11608db40a", _ROW_PERSONA_A, "Runtime reconciliation", "2027-01-06T23:49:00Z"),
    ("44f6a369-42e9-48c9-87b4-d2860c33f344", _ROW_PERSONA_B, "Scheduled paper-trade review", "2027-01-16T23:41:00Z"),
    ("55c2155b-0d20-454f-a95c-20533d42c795", _ROW_PERSONA_B, "Paper-trade performance attribution",
     "2027-01-16T23:41:00Z"),
)
_ROW_TENANT = "tenant-dev"
_ROW_NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)


@contextlib.contextmanager
def _served(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        pytest.fail("test server did not start")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def rows(client, tmp_path, monkeypatch):
    from services.governance import main as governance

    # The rows expire in January 2027: pin the expiry clock to the day they were endorsed.
    monkeypatch.setattr(lesson_governance, "is_expired",
                        lambda c, now=None, _real=lesson_governance.is_expired: _real(c, now or _ROW_NOW))
    for name, value in {"PERSONA_JWT_SECRET": JWT_SECRET, "PERSONA_JWT_ISSUER": "test-issuer",
                        "PERSONA_JWT_AUDIENCE": "test-owners", "PANTHEON_GOVERNANCE_JWT_SECRET": JWT_SECRET,
                        "PANTHEON_GOVERNANCE_JWT_ISSUER": "test-issuer",
                        "PANTHEON_GOVERNANCE_JWT_AUDIENCE": "test-owners"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(governance, "store",
                        governance.build_approval_decision_store(str(tmp_path / "approvals.json")))
    operator = {"Authorization": "Bearer " + encode_jwt_hs256(
        {"sub": "op-alice", "roles": ["operator"], "tenant_id": _ROW_TENANT, "exp": 4102444800,
         "iss": "test-issuer", "aud": "test-owners"}, secret=JWT_SECRET)}
    with _served(governance.app) as governance_url, _served(main.app) as memory_url:
        monkeypatch.setenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL", governance_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)

        def approve(candidate, decision_id, **over):
            record = make_governance_decision(decision_id, candidate, over)
            governance.store.put(ApprovalDecision.from_dict({"created_at": record["decided_at"], **record}))

        def endorse(row=_ROWS[0], *, reviewed=True, **over):
            cid, persona, scope, expiry = row
            candidate = make_valid_candidate_payload({
                "lesson_candidate_id": cid, "persona_id": persona, "tenant_id": _ROW_TENANT, "scope": scope,
                "expiry": expiry, "target_env": "paper", "proposed_change": "Record the fill evidence before review",
                "trade_episode_ids": [f"{cid}-e1", f"{cid}-e2"], **over})
            assert client.post("/api/memory/trade-lessons", json=candidate, headers=operator).status_code == 201
            for episode_id in candidate["trade_episode_ids"]:
                JOURNAL[episode_id] = {"trade_episode_id": episode_id, "persona_id": persona,
                                       "tenant_id": _ROW_TENANT, "strategy_id": "trend", "instrument_id": "2330.TW"}
            approval_id = f"apr-{cid}"
            approve(candidate, approval_id)
            response = client.post(f"/api/memory/trade-lessons/{cid}/decide", headers=operator, json={
                "action": "endorse", "operator_id": "op-alice", "reason": "reviewed",
                "approval_decision_id": approval_id})
            assert response.status_code == 200 and response.json()["review_state"] == "endorsed", response.text
            if reviewed:
                _record_review(client, cid, tenant=_ROW_TENANT, secret=JWT_SECRET)
            return candidate

        def govern(persona=_ROW_PERSONA_A, *, turn_runner=None):
            def unexpected_turn(*args):
                pytest.fail("unexpected risk turn")

            cycle = LessonCycle(turn_runner=turn_runner or unexpected_turn, memory_url=memory_url, now=lambda: _ROW_NOW)
            return cycle.govern({"persona_id": persona, "tenant_id": _ROW_TENANT})

        yield SimpleNamespace(endorse=endorse, approve=approve, govern=govern, memory_url=memory_url)


def _state(candidate_id: str) -> str:
    return main._candidate_store().get(candidate_id)["review_state"]


def _entry(candidate_id: str):
    return main._persona_store().get(f"pmem-lesson-{candidate_id}")


def test_previously_endorsed_real_rows_are_merged_with_journal_tags_and_found_by_the_case_file(rows):
    for row in _ROWS:
        rows.endorse(row)
    for persona in (_ROW_PERSONA_A, _ROW_PERSONA_B):
        summary = lesson_summary({"lesson_governance": rows.govern(persona)})
        assert summary["endorsed_merged"] == 2 and summary["endorsed_waiting"] == 0, summary
        assert rows.govern(persona)["results"] == []  # second pass: nothing left, no second entry
    for cid, persona, _scope, _expiry in _ROWS:
        assert _state(cid) == "merged"
        assert {"family:trend", "underlying:2330"} <= set(_entry(cid).content["tags"])
    assert len(main._persona_store().list(persona_id=_ROW_PERSONA_A)) == 2

    roles = ("researcher", "persona_session")
    token = encode_jwt_hs256({"sub": "cycle", "roles": list(roles), "tenant_id": _ROW_TENANT, "exp": 4102444800},
                             secret=JWT_SECRET)
    case = case_files.compose_case_file(
        case_files.Subject(decision_type="weight_change", persona_id=_ROW_PERSONA_A, tenant_id=_ROW_TENANT,
                           strategy_family="trend", underlyings=("2330",), member_artifact_refs=("reg",)),
        case_files.Caller(actor_id="cycle", actor_roles=roles, session_id="s", persona_id=_ROW_PERSONA_A),
        case_files.Owners(memory=case_files.OwnerEndpoint(rows.memory_url, token)))
    assert {i["source_id"] for i in case["groups"]["lessons"]["items"]} == {
        f"pmem-lesson-{_ROWS[0][0]}", f"pmem-lesson-{_ROWS[1][0]}"}


@pytest.mark.parametrize("change,reason", [
    (None, "governance_approval_missing"),
    ({"decision_state": "revoked", "revoked_at": "2026-12-24T09:00:00Z"}, "governance_approval_refused"),
    ({"decision": "rejected"}, "governance_approval_refused"),
    ({"expires_at": "2000-01-01T00:00:00Z"}, "governance_approval_expired"),
    ({"persona_id": _ROW_PERSONA_B}, "governance_approval_mismatch"),
    ({"tenant_id": "tenant-other"}, "governance_approval_missing"),
])
def test_cycle_merge_reverifies_the_stored_approval(rows, monkeypatch, tmp_path, change, reason):
    from services.governance import main as governance

    candidate = rows.endorse()
    cid = candidate["lesson_candidate_id"]
    if change is None:
        monkeypatch.setattr(governance, "store",
                            governance.build_approval_decision_store(str(tmp_path / "empty.json")))
    else:
        rows.approve(candidate, f"apr-{cid}", **change)
    result = rows.govern()["results"][0]
    assert result["status"] == "merge_waiting" and reason in result["reason"], result
    assert _state(cid) == "endorsed" and _entry(cid) is None


def test_unreachable_journal_keeps_the_lesson_endorsed_until_the_next_cycle(rows, monkeypatch):
    cid = rows.endorse()["lesson_candidate_id"]
    reader = main._read_journal_episode

    def down(*_args):
        raise RuntimeError("trade journal owner is not configured")

    monkeypatch.setattr(main, "_read_journal_episode", down)
    result = rows.govern()["results"][0]
    assert result["status"] == "merge_waiting" and "supporting_episodes_unavailable" in result["reason"]
    assert _state(cid) == "endorsed" and _entry(cid) is None
    monkeypatch.setattr(main, "_read_journal_episode", reader)
    assert rows.govern()["results"][0]["status"] == "merged"


def test_crash_after_the_memory_write_recovers_without_a_second_entry(rows, monkeypatch):
    cid = rows.endorse()["lesson_candidate_id"]
    real_update = lesson_governance.TradeLessonCandidateStore.update

    def crash(self, candidate):
        raise OSError("process stopped")

    monkeypatch.setattr(lesson_governance.TradeLessonCandidateStore, "update", crash)
    assert rows.govern()["results"][0]["status"] == "merge_waiting"
    written = _entry(cid)
    assert _state(cid) == "endorsed" and written is not None
    monkeypatch.setattr(lesson_governance.TradeLessonCandidateStore, "update", real_update)
    assert rows.govern()["results"][0]["status"] == "merged"
    assert _state(cid) == "merged" and len(main._persona_store().list(persona_id=_ROW_PERSONA_A)) == 1
    assert _entry(cid).written_at == written.written_at


@pytest.mark.parametrize("over,reason,refusal", [
    ({"expiry": "2026-12-01T00:00:00Z"}, "candidate_expired", "Cannot merge expired"),
    ({"target_env": "canary", "promotion_stage": "canary_approved"}, "not_paper_target", "lesson_governance_role"),
    ({"target_env": "live", "promotion_stage": "live_approved"}, "not_paper_target", "lesson_governance_role"),
])
def test_expired_canary_and_live_lessons_are_not_merged(rows, over, reason, refusal):
    cid = rows.endorse()["lesson_candidate_id"]
    store = main._candidate_store()
    store.update({**store.get(cid), **over})
    result = rows.govern()["results"][0]
    assert result["status"] == "merge_waiting" and result["reason"] == reason
    # the route itself refuses the service identity too
    auth = mint_memory_service_authorization(_ROW_TENANT, roles=("persona-svc", "approval_reader"), service="t")
    response = httpx.post(f"{rows.memory_url}/api/memory/trade-lessons/{cid}/merge", headers={"Authorization": auth})
    assert response.status_code in {403, 422} and refusal in response.text, response.text
    assert _state(cid) == "endorsed" and _entry(cid) is None


def test_cycle_identity_reads_approvals_only_with_the_read_role_and_cannot_decide(rows):
    cid = rows.endorse()["lesson_candidate_id"]

    def post(path, roles, **kw):
        auth = mint_memory_service_authorization(_ROW_TENANT, roles=roles, service="t")
        return httpx.post(f"{rows.memory_url}/api/memory/trade-lessons/{cid}/{path}",
                          headers={"Authorization": auth}, **kw)

    without = post("merge", ("persona-svc",))
    assert without.status_code == 403 and "governance_authorization_denied" in without.text
    decide = post("decide", ("persona-svc", "approval_reader"),
                  json={"action": "reject", "operator_id": "persona-service", "reason": "x"})
    assert decide.status_code == 403 and _state(cid) == "endorsed"


def _four_endorsements(rows, *, reviewed):
    originals = {}
    for index in range(4):
        cid = f"fixture-lesson-{index}"
        rows.endorse((cid, "fixture-trader", "legacy paper observation", "2099-01-01T00:00:00Z"),
                     reviewed=reviewed)
        originals[cid] = main._candidate_store().get(cid)
    return originals


@pytest.mark.parametrize("scenario", ["journal_down", "risk_unavailable", "valid"])
def test_four_existing_human_endorsements(rows, monkeypatch, scenario):
    """No new decisions when evidence or the independent risk persona is unavailable."""
    originals = _four_endorsements(rows, reviewed=scenario == "valid")

    if scenario == "journal_down":
        def down(*_args):
            raise RuntimeError("journal unavailable")
        monkeypatch.setattr(main, "_read_journal_episode", down)

    turn = (lambda *_: SimpleNamespace(status="failed")) if scenario == "risk_unavailable" else None
    results = rows.govern("fixture-trader", turn_runner=turn)["results"]
    assert {r["lesson_candidate_id"] for r in results} == set(originals)
    if scenario != "valid":
        if scenario == "journal_down":
            assert all(r["status"] == "merge_waiting" and "http_503:supporting_episodes_unavailable" in r["reason"]
                       for r in results), results
        else:
            assert all(r["status"] == "risk_review_unavailable" and r["reason"] == "risk_persona_turn_failed"
                       for r in results), results
        for cid, original in originals.items():
            assert main._candidate_store().get(cid) == original
            assert _entry(cid) is None
        return
    assert all(r["status"] == "merged" for r in results), results
    assert rows.govern("fixture-trader")["results"] == []
    assert len(main._persona_store().list(persona_id="fixture-trader")) == 4
    for cid, original in originals.items():
        assert _state(cid) == "merged"
        assert _entry(cid).content["structured_payload"]["receipt"] == original["receipt"]


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_missing_risk_review_on_human_endorsements_is_recorded_once_across_cycles(rows, tmp_path, verdict):
    originals = _four_endorsements(rows, reviewed=False)
    approvals = (tmp_path / "approvals.json").read_bytes()
    turns = []

    def risk_turn(persona_id, prompt):
        turns.append(persona_id)
        return SimpleNamespace(status="completed", persona_id=persona_id,
                               decision=json.dumps({"verdict": verdict, "reason": "fixture assessment"}))

    results = rows.govern("fixture-trader", turn_runner=risk_turn)["results"]
    assert turns == [RISK_PERSONA_ID] * 4
    assert {r["lesson_candidate_id"] for r in results} == set(originals)
    review_file = tmp_path / "trade_lesson_risk_reviews.json"
    recorded = review_file.read_bytes()
    reviews = json.loads(recorded)
    assert len(reviews) == 4
    for result in results:
        cid = result["lesson_candidate_id"]
        original = originals[cid]
        review = reviews[result["review_id"]]
        assert review["verdict"] == verdict and review["reviewer_role"] == "risk"
        assert review["reviewer_persona_id"] == RISK_PERSONA_ID
        assert all(review[key] == original[key] for key in ("tenant_id", "lesson_candidate_id", "reflection_version"))
        assert result["step"] == "merge"
        if verdict == "approve":
            assert result["status"] == _state(cid) == "merged"
            assert main._candidate_store().get(cid)["receipt"] == original["receipt"]
            assert _entry(cid).content["structured_payload"]["receipt"] == original["receipt"]
        else:
            assert result["status"] == "rejected"
            assert main._candidate_store().get(cid) == original and _entry(cid) is None

    replay = rows.govern("fixture-trader")["results"]  # fails on any additional turn
    if verdict == "approve":
        assert replay == [] and len(main._persona_store().list(persona_id="fixture-trader")) == 4
    else:
        assert len(replay) == 4
        assert all(r["status"] == "merge_waiting" and "risk_review_invalid" in r["reason"] for r in replay)
        assert all(main._candidate_store().get(cid) == original and _entry(cid) is None
                   for cid, original in originals.items())
    assert review_file.read_bytes() == recorded
    assert (tmp_path / "approvals.json").read_bytes() == approvals


@pytest.mark.parametrize("profile", ["core", "root"])
def test_compose_journal_replays_endorsed_lessons_once(rows, monkeypatch, tmp_path, profile):
    """Use the dev defaults for both services, including strict Telemetry authorization."""
    from werkzeug.serving import make_server
    from services.telemetry import main as telemetry

    rendered = subprocess.run(
        ["docker", "compose", "--env-file", "/dev/null", "--profile", profile,
         "-f", "docker-compose.yml", "config", "--format", "json"],
        cwd=Path(__file__).resolve().parents[2],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "PANTHEON_TENANT_ID": _ROW_TENANT},
        capture_output=True, text=True, check=True, timeout=30,
    )
    services = json.loads(rendered.stdout)["services"]
    memory = services["memory"]["environment"]
    owner = services["telemetry"]["environment"]
    token = "PANTHEON_TELEMETRY_SERVICE_TOKEN"
    url = "PANTHEON_TELEMETRY_API_URL"
    # Both apps share os.environ in this test. Check the independent renders before applying either.
    assert memory[token] and memory[token] == owner[token]
    assert memory[url] == f"http://telemetry:{owner['PORT']}"
    assert owner["PANTHEON_TELEMETRY_AUTH_MODE"] == "strict"
    monkeypatch.delenv("PANTHEON_TELEMETRY_SERVICE_URL", raising=False)
    monkeypatch.setenv(token, memory[token])
    for key in ("PANTHEON_TELEMETRY_AUTH_MODE", "PANTHEON_TELEMETRY_SERVICE_TENANTS"):
        monkeypatch.setenv(key, owner[key])
    monkeypatch.setattr(main, "_read_journal_episode", _REAL_READ_JOURNAL_EPISODE)
    reads = []

    def projection(episode_id, *, tenant_id, **kwargs):
        reads.append((episode_id, tenant_id))
        return JOURNAL[episode_id]

    backend = SimpleNamespace(get_trade_episode_projection=projection)
    monkeypatch.setattr(telemetry, "_get_service", lambda: backend)
    originals = _four_endorsements(rows, reviewed=True)

    def stores():
        return {p.name: p.read_bytes() for p in tmp_path.glob("*.json")}

    with make_server("127.0.0.1", 0, telemetry.app) as server:
        monkeypatch.setenv(url, f"http://127.0.0.1:{server.server_port}")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            before = stores()
            with monkeypatch.context() as denied:
                denied.setenv("PANTHEON_TELEMETRY_SERVICE_TENANTS", "another-tenant")
                waiting = rows.govern("fixture-trader")["results"]
            assert len(waiting) == 4 and all(r["status"] == "merge_waiting" and
                                            "http_503:supporting_episodes_unavailable" in r["reason"] for r in waiting)
            assert not reads and stores() == before

            merged = rows.govern("fixture-trader")["results"]
            assert len(merged) == 4 and all(r["status"] == "merged" for r in merged), merged
            after = stores()
            assert after.get("institutional_memory_entries.json") == before.get("institutional_memory_entries.json")
            assert rows.govern("fixture-trader")["results"] == []
            assert stores() == after
            assert sorted(reads) == sorted((episode, _ROW_TENANT) for episode in JOURNAL)
        finally:
            server.shutdown()
            thread.join(timeout=10)

    assert len(main._persona_store().list(persona_id="fixture-trader")) == 4
    for cid, original in originals.items():
        assert _state(cid) == "merged"
        assert _entry(cid).content["structured_payload"]["receipt"] == original["receipt"]


def test_new_candidate_cannot_supply_an_endorsement(client):
    candidate = make_valid_candidate_payload({
        "review_state": "endorsed", "receipt": {"action": "endorse", "operator_id": "op-alice",
        "decided_at": utc_now(), "reason": "asserted", "audit_receipt_id": "asserted"},
    })
    for state in ("endorsed", "merged", "proposed"):
        response = client.post("/api/memory/trade-lessons", json={**candidate, "review_state": state})
        assert response.status_code == 422
    assert main._candidate_store().get(candidate["lesson_candidate_id"]) is None


def test_merge_rejects_foreign_token_wrong_decision_and_newer_risk_rejection(rows, client, monkeypatch):
    candidate = rows.endorse()
    cid = candidate["lesson_candidate_id"]
    original = main._candidate_store().get(cid)
    path = f"/api/memory/trade-lessons/{cid}/merge"
    assert client.post(path).status_code == 404  # tenant-alpha cannot act on tenant-dev
    assert rows.govern("other-trader")["results"] == []

    with monkeypatch.context() as patch:
        wrong = make_governance_decision("unrelated-approval", candidate)
        patch.setattr(main, "_fetch_governance_approval", lambda decision_id: wrong)
        result, = rows.govern()["results"]
        assert "governance_approval_mismatch" in result["reason"]
    _record_review(client, cid, verdict="reject", tenant=_ROW_TENANT, secret=JWT_SECRET)
    result, = rows.govern()["results"]
    assert "risk_review_invalid" in result["reason"]
    assert main._candidate_store().get(cid) == original
    assert _entry(cid) is None


def test_partial_merge_rechecks_risk_before_adoption(rows, client, monkeypatch):
    cid = rows.endorse()["lesson_candidate_id"]
    original = main._candidate_store().get(cid)

    def interrupted(*args):
        raise OSError("interrupted candidate update")

    with monkeypatch.context() as patch:
        patch.setattr(lesson_governance.TradeLessonCandidateStore, "update", interrupted)
        assert rows.govern()["results"][0]["status"] == "merge_waiting"
    first = _entry(cid)
    assert first is not None
    _record_review(client, cid, verdict="reject", tenant=_ROW_TENANT, secret=JWT_SECRET)
    assert "risk_review_invalid" in rows.govern()["results"][0]["reason"]
    assert main._candidate_store().get(cid) == original
    assert _entry(cid) == first


def test_plain_paper_merge_rechecks_owner_episodes_and_receipt_then_replays(client, monkeypatch):
    candidate = make_valid_candidate_payload({"trade_episode_ids": ["a", "b", "c"]})
    cid = candidate["lesson_candidate_id"]
    path = f"/api/memory/trade-lessons/{cid}"
    assert client.post("/api/memory/trade-lessons", json=candidate).status_code == 201
    review = _record_review(client, cid, tenant="tenant-alpha", secret=JWT_SECRET)
    episodes = [{"trade_episode_id": eid, "tenant_id": "tenant-alpha", "persona_id": candidate["persona_id"],
                 "regime": "bull" if eid == "a" else "bear"} for eid in candidate["trade_episode_ids"]]
    response = client.post(path + "/decide", json={
        "action": "endorse", "operator_id": "op-alice", "reason": "approved", "episodes": episodes,
        "audit_receipt_id": review["review_id"],
    })
    assert response.status_code == 200
    original = response.json()
    JOURNAL.update({e["trade_episode_id"]: e for e in episodes})
    for bad in (None, {"trade_episode_id": "other"}, {"persona_id": "other"}, {"tenant_id": "other"},
                {"regime": "bear"}):
        JOURNAL["a"] = {**episodes[0], **bad} if bad else None
        refused = client.post(path + "/merge", json={"episodes": episodes, "risk_review": review})
        assert refused.status_code == 422
        assert main._candidate_store().get(cid) == original and _entry(cid) is None
    JOURNAL["a"] = episodes[0]
    first = client.post(path + "/merge")
    assert first.status_code == 200 and first.json()["review_state"] == "merged"
    assert first.json()["receipt"] == original["receipt"]
    written = _entry(cid)

    def unexpected_write(*args):
        pytest.fail("a replay must not write either store")

    monkeypatch.setattr(main.PersonaMemoryStore, "create", unexpected_write)
    monkeypatch.setattr(main.TradeLessonCandidateStore, "update", unexpected_write)
    assert client.post(path + "/merge").json() == first.json()
    assert _entry(cid) == written
