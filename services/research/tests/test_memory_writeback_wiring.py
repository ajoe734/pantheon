"""Exercise deployed writer entry points; substitute only outbound HTTP transport."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import threading
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from services.capital import main as capital
from services.evolution import main as evolution_main
from services.memory import main as memory
from services.memory.learn_feedback_writeback import plan_attribution_reconciliation
from services.governance import main as governance
from services.memory.test_main import JWT_SECRET, _make_jwt, _persona_auth_payload
from services.persona import learning_feedback_bridge as bridge_mod
from services.persona.learning_feedback_bridge import run_learning_feedback_bridge
from services.research import main as research
from services.research.memory_writeback_worker import MemoryWritebackWorker
from services.research.research_memory_outbox import (
    ResearchMemoryOutboxStore, get_outbox_store, reset_outbox_store,
)
from services.research.store import build_research_orchestrator_store
from services.research.tests.test_reviewed_memory_writeback import _setup_completed_run_and_artifact


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.delenv("PANTHEON_MEMORY_AUTHZ_MODE", raising=False)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_AUTHZ_URL", "http://governance:8082")
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institutional.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona.json"))
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", _make_jwt(roles=["memory-writer"]))
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "test-evolution-service-credential")
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-alpha")
    monkeypatch.setenv("CAPITAL_AUTH_DISABLED", "false")
    monkeypatch.setenv("CAPITAL_AUTH_MODE", "strict")
    monkeypatch.setenv("CAPITAL_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("CAPITAL_ALLOWED_READER_SERVICES", "control-plane-bff,runtime-manager")
    monkeypatch.setenv("CAPITAL_API_URL", "http://capital:8092")
    monkeypatch.setenv("PANTHEON_CAPITAL_AUTH_TOKEN", _make_jwt(sub="runtime-manager", roles=["capital-reader"]))
    for key in (
        "PANTHEON_CAPITAL_AUTH_TOKEN_FILE",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN",
        "DEPLOYMENT_CAPITAL_SERVICE_TOKEN_FILE",
        "AUTO_CONSUMER_CAPITAL_TOKEN",
        "AUTO_CONSUMER_CAPITAL_TOKEN_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    capital_dir = tmp_path / "capital"
    capital_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(capital, "binding_store", capital.PersonaCapitalBindingStore(path=capital_dir / "bindings.json"))
    monkeypatch.setattr(research, "store", build_research_orchestrator_store(tmp_path / "research"))
    reset_outbox_store()
    mc, gc, rc, cc = TestClient(memory.app), TestClient(governance.app), TestClient(research.app), TestClient(capital.app)
    requests = []

    def seed_binding(
        binding_id: str,
        *,
        persona_id: str,
        capital_pool_id: str,
        tenant_id: str = "tenant-alpha",
        status: str = "active",
    ) -> None:
        binding = capital.PersonaCapitalBinding(
            binding_id=binding_id,
            persona_id=persona_id,
            capital_pool_id=capital_pool_id,
            role="paper_owner",
            allowed_deployment_scope="paper",
            status=status,
            created_at="2026-11-08T18:00:00Z",
            metadata={"tenant_id": tenant_id},
        )
        capital.binding_store.create(binding)

    source = {"decisions": [], "postmortems": [], "lose_response": False, "seed_binding": seed_binding}

    def http(request, timeout=10):
        requests.append(request)
        url = request.full_url
        if url.startswith("http://evolution:8093"):
            assert request.get_header("Authorization") == "Bearer test-evolution-service-credential"
            assert request.get_header("X-tenant-id") == "tenant-alpha"
            return io.BytesIO(json.dumps(source["decisions"]).encode())
        if url.startswith("http://postmortems:8091"):
            return io.BytesIO(json.dumps(source["postmortems"]).encode())
        if url.startswith("http://capital:8092"):
            path = url[len("http://capital:8092"):]
            response = cc.get(path, headers=dict(request.header_items()))
            if response.status_code >= 400:
                raise urllib.error.HTTPError(url, response.status_code, response.text, {}, io.BytesIO(response.content))
            return io.BytesIO(response.content)
        data = json.loads(request.data)
        if url.startswith("http://governance:8082"):
            response = gc.post("/api/governance/authz/check", json=data)
        else:
            assert url == "http://memory:8086/api/memory/writebacks/learn-feedback"
            assert request.get_header("Authorization").startswith("Bearer ey")
            response = mc.post("/api/memory/writebacks/learn-feedback", json=data, headers=dict(request.header_items()))
        if response.status_code >= 400:
            raise urllib.error.HTTPError(url, response.status_code, response.text, {}, io.BytesIO(response.content))
        if source["lose_response"]:
            source["lose_response"] = False
            raise TimeoutError("Memory committed; response lost")
        return io.BytesIO(response.content)

    monkeypatch.setattr(urllib.request, "urlopen", http)
    yield mc, rc, requests, source
    reset_outbox_store()


def test_learning_worker_real_http_entry_replay_and_failure(runtime):
    _, _, requests, source = runtime
    source["seed_binding"](
        "pcb-persona-alpha-paper",
        persona_id="persona-alpha",
        capital_pool_id="pool-alpha",
        tenant_id="tenant-alpha",
    )
    source["decisions"] = [{
        "decision_id": "evo-1", "decision_state": "executed", "persona_id": "persona-alpha",
        "tenant_id": "tenant-alpha", "execution_result": {"status": "succeeded", "outcome_summary": "Paper mutation verified"},
    }]
    source["postmortems"] = [{
        "postmortem_id": "pm-1", "status": "published", "tenant_id": "tenant-alpha",
        "capital_pool_id": "pool-alpha",
        "persona_capital_binding_id": "pcb-persona-alpha-paper", "root_cause": "Observed paper slippage",
    }]
    source["lose_response"] = True
    first = run_learning_feedback_bridge(evolution_api_url="http://evolution:8093", postmortems_api_url="http://postmortems:8091", capital_api_url="http://capital:8092", memory_api_url="http://memory:8086", skip_openclaw_sync=True)
    assert first["errors"]
    second = run_learning_feedback_bridge(evolution_api_url="http://evolution:8093", postmortems_api_url="http://postmortems:8091", capital_api_url="http://capital:8092", memory_api_url="http://memory:8086", skip_openclaw_sync=True)
    assert second["errors"] == []
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 2
    assert {e.source_event_id for e in memory._persona_store().list()} == {"evo-1", "pm-1"}
    assert len([r for r in requests if r.get_method() == "POST"]) == 4


def test_postmortem_bridge_resolves_real_binding_owner_never_strips_pcb(runtime, monkeypatch, tmp_path):
    """Exact-source regression for pm-inc-drift-81c0a1940304 / pcb-persona-paper-a81b4fd15944698341aa.

    Drives real run_learning_feedback_bridge, real Capital GET /api/bindings/{id},
    real Memory learn-feedback/retrieve, and real Governance authz with only
    urllib.request.urlopen substituted.
    """
    mc, _, requests, source = runtime
    assert not hasattr(bridge_mod, "parse_persona_id_from_pcb")

    # Match hosted tenant-dev credentials: least-privilege memory writer (evolution-svc/incident-svc)
    # and rotating read-only capital reader file (sub=runtime-manager, roles=[capital-reader]).
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-dev")
    monkeypatch.setenv(
        "PANTHEON_MEMORY_AUTH_TOKEN",
        _make_jwt(
            sub="pantheon-dev-learning-feedback-bridge-memory-writer",
            roles=["evolution-svc", "incident-svc"],
            tenant_id="tenant-dev",
        ),
    )
    monkeypatch.delenv("PANTHEON_CAPITAL_AUTH_TOKEN", raising=False)
    cap_token_file = tmp_path / "DEPLOYMENT_CAPITAL_SERVICE_TOKEN"
    cap_token_file.write_text(
        _make_jwt(sub="runtime-manager", roles=["capital-reader"], tenant_id="tenant-dev"),
        encoding="utf-8",
    )
    cap_token_file.chmod(0o600)
    monkeypatch.setenv("PANTHEON_CAPITAL_AUTH_TOKEN_FILE", str(cap_token_file))

    source["seed_binding"](
        "pcb-persona-paper-a81b4fd15944698341aa",
        persona_id="persona-ee7112a829d38b9135ac",
        capital_pool_id="pool-persona-paper-a81b4fd15944698341aa",
        tenant_id="tenant-dev",
        status="active",
    )
    # Historical incident postmortems on suspended/revoked bindings still belong to their real Persona owner.
    source["seed_binding"](
        "pcb-persona-paper-historical-retired",
        persona_id="persona-real-historical-owner",
        capital_pool_id="pool-persona-paper-historical",
        tenant_id="tenant-dev",
        status="suspended",
    )
    # Real 23-key postmortem shape carries no persona_id and no tenant_id.
    source["postmortems"] = [
        {
            "postmortem_id": "pm-inc-drift-81c0a1940304",
            "incident_id": "inc-drift-81c0a1940304",
            "status": "published",
            "runtime_id": "rt-3b65a843",
            "binding_id": "rb-3516fc86e6f84649a499fc89f3c562b3",
            "capital_pool_id": "pool-persona-paper-a81b4fd15944698341aa",
            "persona_capital_binding_id": "pcb-persona-paper-a81b4fd15944698341aa",
            "root_cause": "Observed drift during paper runtime session.",
        },
        {
            "postmortem_id": "pm-inc-historical-suspended",
            "incident_id": "inc-historical-suspended",
            "status": "published",
            "runtime_id": "rt-historical",
            "capital_pool_id": "pool-persona-paper-historical",
            "persona_capital_binding_id": "pcb-persona-paper-historical-retired",
            "root_cause": "Historical postmortem published after binding suspension.",
        },
    ]

    # Bypass evolution tenant-alpha header assertion in fixture by pointing evolution at empty response via tenant-dev.
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-dev")
    orig_urlopen = urllib.request.urlopen

    def tenant_dev_http(req, timeout=10):
        if req.full_url.startswith("http://evolution:8093"):
            assert req.get_header("X-tenant-id") == "tenant-dev"
            return io.BytesIO(b"[]")
        return orig_urlopen(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", tenant_dev_http)

    source["lose_response"] = True
    first = run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093",
        postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092",
        memory_api_url="http://memory:8086",
        skip_openclaw_sync=True,
    )
    assert len(first["errors"]) == 1
    assert "pm-inc-drift-81c0a1940304" in first["errors"][0]

    # Retry tick must replay idempotently with zero duplicates and zero errors.
    second = run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093",
        postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092",
        memory_api_url="http://memory:8086",
        skip_openclaw_sync=True,
    )
    assert second["errors"] == []
    assert second["processed_postmortems"] == 2
    assert second["written_postmortems"] == []

    persona_entries = {e.source_event_id: e for e in memory._persona_store().list()}
    inst_entries = {e.source_event_id: e for e in memory._store().list()}
    assert set(persona_entries) == {"pm-inc-drift-81c0a1940304", "pm-inc-historical-suspended"}
    assert set(inst_entries) == {"pm-inc-drift-81c0a1940304", "pm-inc-historical-suspended"}

    drift_p = persona_entries["pm-inc-drift-81c0a1940304"]
    drift_i = inst_entries["pm-inc-drift-81c0a1940304"]
    assert drift_p.persona_id == "persona-ee7112a829d38b9135ac"
    assert drift_p.persona_id != "persona-paper-a81b4fd15944698341aa"
    assert drift_p.tenant_id == "tenant-dev"
    assert drift_p.write_authority == "incident-svc"
    assert drift_i.tenant_id == "tenant-dev"
    assert drift_i.write_authority == "incident-svc"
    assert drift_i.contributing_persona_ids == ["persona-ee7112a829d38b9135ac"]
    assert persona_entries["pm-inc-historical-suspended"].persona_id == "persona-real-historical-owner"

    # Authorized operator retrieval finds the entry under the real Persona owner, never the stripped PCB string.
    op_headers = {"Authorization": f"Bearer {_make_jwt(tenant_id='tenant-dev')}"}
    real_resp = mc.get(
        "/api/memory/retrieve",
        params={
            "scope": "persona",
            "persona_id": "persona-ee7112a829d38b9135ac",
            "query": "",
            "actor_id": "memory-operator-1",
            "actor_roles": "operator",
            "session_id": "op-dev-1",
        },
        headers=op_headers,
    )
    assert real_resp.status_code == 200, real_resp.text
    assert real_resp.json()["count"] == 1
    assert real_resp.json()["hits"][0]["entry"]["source_event_id"] == "pm-inc-drift-81c0a1940304"

    fake_resp = mc.get(
        "/api/memory/retrieve",
        params={
            "scope": "persona",
            "persona_id": "persona-paper-a81b4fd15944698341aa",
            "query": "",
            "actor_id": "memory-operator-1",
            "actor_roles": "operator",
            "session_id": "op-dev-2",
        },
        headers=op_headers,
    )
    assert fake_resp.status_code == 200, fake_resp.text
    assert fake_resp.json()["count"] == 0


def test_postmortem_bridge_fails_closed_without_stripping_pcb(runtime, monkeypatch, tmp_path):
    """Missing credentials, unsafe token files, missing/cross-tenant/mismatched bindings all fail closed."""
    _, _, requests, source = runtime

    # Seed bindings for negative tests
    source["seed_binding"](
        "pcb-persona-other-tenant-paper",
        persona_id="persona-beta-real",
        capital_pool_id="pool-beta",
        tenant_id="tenant-beta",
    )
    source["seed_binding"](
        "pcb-persona-pool-check-paper",
        persona_id="persona-alpha-real",
        capital_pool_id="pool-real",
        tenant_id="tenant-alpha",
    )

    # 1. Missing Capital credential -> fails closed before calling Capital or Memory.
    monkeypatch.delenv("PANTHEON_CAPITAL_AUTH_TOKEN", raising=False)
    source["postmortems"] = [{
        "postmortem_id": "pm-no-cred",
        "status": "published",
        "tenant_id": "tenant-alpha",
        "capital_pool_id": "pool-real",
        "persona_capital_binding_id": "pcb-persona-pool-check-paper",
        "root_cause": "Missing credential must fail closed.",
    }]
    r_no_cred = run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093",
        postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092",
        memory_api_url="http://memory:8086",
        skip_openclaw_sync=True,
    )
    assert len(r_no_cred["errors"]) == 1
    assert "credential unavailable" in r_no_cred["errors"][0]
    assert not any(r.full_url.startswith("http://capital:8092") for r in requests)
    assert memory._persona_store().list() == []

    # 2. World-readable token file -> fails closed even if env token is present.
    unsafe_file = tmp_path / "unsafe-capital-token"
    unsafe_file.write_text(_make_jwt(sub="runtime-manager", roles=["capital-reader"]), encoding="utf-8")
    unsafe_file.chmod(0o644)
    monkeypatch.setenv("PANTHEON_CAPITAL_AUTH_TOKEN", _make_jwt(sub="runtime-manager", roles=["capital-reader"]))
    monkeypatch.setenv("PANTHEON_CAPITAL_AUTH_TOKEN_FILE", str(unsafe_file))
    r_unsafe = run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093",
        postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092",
        memory_api_url="http://memory:8086",
        skip_openclaw_sync=True,
    )
    assert len(r_unsafe["errors"]) == 1
    assert "credential unavailable" in r_unsafe["errors"][0]
    assert memory._persona_store().list() == []
    monkeypatch.delenv("PANTHEON_CAPITAL_AUTH_TOKEN_FILE", raising=False)

    # 3. Unknown binding (404), cross-tenant binding (404), pool mismatch, and claimed persona mismatch.
    source["postmortems"] = [
        {
            "postmortem_id": "pm-unknown-pcb",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-real",
            "persona_capital_binding_id": "pcb-persona-unknown-paper",
            "root_cause": "Unknown binding must not strip pcb-.",
        },
        {
            "postmortem_id": "pm-cross-tenant",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-beta",
            "persona_capital_binding_id": "pcb-persona-other-tenant-paper",
            "root_cause": "Cross-tenant binding must fail closed.",
        },
        {
            "postmortem_id": "pm-pool-mismatch",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-wrong",
            "persona_capital_binding_id": "pcb-persona-pool-check-paper",
            "root_cause": "Pool mismatch must fail closed.",
        },
        {
            "postmortem_id": "pm-persona-mismatch",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-real",
            "persona_capital_binding_id": "pcb-persona-pool-check-paper",
            "persona_id": "persona-wrong-claim",
            "root_cause": "Conflicting persona claim must fail closed.",
        },
    ]
    r_neg = run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093",
        postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092",
        memory_api_url="http://memory:8086",
        skip_openclaw_sync=True,
    )
    assert len(r_neg["errors"]) == 4
    assert r_neg["processed_postmortems"] == 0
    assert r_neg["written_postmortems"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []


@pytest.mark.parametrize("event,authority", [
    ("pool_outcome", "persona-svc"), ("harness_experience", "persona-svc"),
    ("consultation_closed", "consultation-svc"),
])
def test_new_writer_http_whitelist_and_replay(runtime, event, authority):
    mc, _, _, _ = runtime
    payload = {"source_event_type": event, "source_event_id": "event-1", "write_authority": authority,
               "sponsor_persona_id": "persona-alpha", "summary": "Observed paper outcome", "evidence_refs": ["evidence:1"],
               "cue": "paper observation", "lesson": "retain controls", "outcome": "no_effect"}
    headers = {"Authorization": f"Bearer {_make_jwt(roles=[authority])}"}
    first = mc.post("/api/memory/writebacks/learn-feedback", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    assert mc.post("/api/memory/writebacks/learn-feedback", json=payload, headers=headers).status_code == 200
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 1
    assert memory._persona_store().list()[0].tenant_id == "tenant-alpha"
    assert memory._persona_store().list()[0].content["structured_payload"]["outcome"] == "no_effect"
    payload["write_authority"] = "search-svc"
    assert mc.post("/api/memory/writebacks/learn-feedback", json=payload, headers=headers).status_code == 403
    payload["write_authority"] = authority
    wrong_role = {"Authorization": f"Bearer {_make_jwt(roles=['research-svc'])}"}
    assert mc.post("/api/memory/writebacks/learn-feedback", json=payload, headers=wrong_role).status_code == 403
    payload["tenant_id"] = "tenant-beta"
    assert mc.post("/api/memory/writebacks/learn-feedback", json=payload, headers=headers).status_code == 403


def test_research_http_entry_attribution_retry_restart_and_no_duplicates(runtime):
    _, rc, _, source = runtime
    run_id, artifact_id = _setup_completed_run_and_artifact(rc)
    task = research.store.get_task(research.store.get_run(run_id)["task_id"])
    task["constraints"] = {"research_demand": {"persona_id": "persona-alpha"}}
    research.store.put_task(task)
    path = f"/api/research-orchestrator/runs/{run_id}/memory-writeback"
    wrong = rc.post(path, json={"artifact_id": artifact_id, "sponsor_persona_id": "persona-other"})
    assert wrong.status_code == 400
    source["lose_response"] = True
    result = rc.post(path, json={"artifact_id": artifact_id}).json()
    assert result["status"] == "failed", result
    assert "response lost" in result["last_error"]
    assert result["sponsor_persona_id"] == "persona-alpha"
    # Reopen the durable queue after restart, then use the production HTTP worker.
    restarted = ResearchMemoryOutboxStore(get_outbox_store().data_dir)
    worker = MemoryWritebackWorker(outbox_store=restarted)
    assert worker.drain()["delivered"] == 1
    assert worker.retry(result["outbox_id"])["status"] == "delivered"
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 1
    assert memory._persona_store().list()[0].persona_id == "persona-alpha"
    assert restarted.get_record(result["outbox_id"]).receipt["created"] is False


def test_retrieval_uses_existing_strict_jwt_and_real_governance(runtime):
    mc, _, _, _ = runtime
    operator = {"Authorization": f"Bearer {_make_jwt()}"}
    for visibility in ["persona_private", "persona_and_committee"]:
        entry = _persona_auth_payload(relevance_scope=visibility, tenant_id="tenant-alpha")
        response = mc.post("/api/memory/persona-entries", json=entry, headers=operator)
        assert response.status_code == 201, response.text
    response = mc.get("/api/memory/retrieve", params={"scope": "persona", "persona_id": "persona-alpha", "query": "", "actor_id": "memory-operator-1", "actor_roles": "operator", "session_id": "op-1"}, headers=operator)
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 2
    committee = {"Authorization": f"Bearer {_make_jwt(sub='committee-1', roles=['consultation_session'])}"}
    params = {"scope": "persona", "persona_id": "persona-alpha", "session_persona_id": "persona-alpha", "session_id": "consult-1", "query": "", "actor_id": "committee-1", "actor_roles": "consultation_session"}
    response = mc.get("/api/memory/retrieve", params=params, headers=committee)
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 1
    assert response.json()["hits"][0]["entry"]["relevance_scope"] == "persona_and_committee"
    params["session_persona_id"] = "persona-other"
    assert mc.get("/api/memory/retrieve", params=params, headers=committee).status_code == 403


def test_compose_activates_both_workers():
    compose = yaml.safe_load((Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text())
    bridge = compose["services"]["learning-feedback-bridge"]
    assert "--poll" in bridge["command"]
    assert bridge["environment"]["MEMORY_API_URL"] == "http://memory:8086"
    assert bridge["environment"]["CAPITAL_API_URL"] == "http://capital:8092"
    assert bridge["environment"]["PANTHEON_CAPITAL_AUTH_TOKEN_FILE"].endswith(
        "/run/pantheon-capital-read/DEPLOYMENT_CAPITAL_SERVICE_TOKEN}"
    )
    assert "dev-paper-capital-reader-tokens:/run/pantheon-capital-read:ro" in bridge["volumes"]
    assert bridge["depends_on"]["capital"]["condition"] == "service_healthy"
    research_env = compose["services"]["research-orchestrator-svc"]["environment"]
    assert research_env["RESEARCH_MEMORY_WORKER_ENABLED"] == "true"
    assert research_env["MEMORY_SVC_URL"] == "http://memory:8086"
    assert "PANTHEON_MEMORY_AUTH_TOKEN" in research_env


def test_research_startup_drains_queue_and_shutdown_collects_task(runtime, monkeypatch):
    _, rc, _, _ = runtime
    run_id, artifact_id = _setup_completed_run_and_artifact(rc)
    path = f"/api/research-orchestrator/runs/{run_id}/memory-writeback"
    response = rc.post(path, json={"artifact_id": artifact_id, "auto_deliver": False})
    assert response.status_code == 201, response.text
    delivered = threading.Event()
    http = urllib.request.urlopen

    def observe(request, timeout=10):
        result = http(request, timeout=timeout)
        if request.full_url.endswith("/writebacks/learn-feedback"):
            delivered.set()
        return result

    monkeypatch.setattr(urllib.request, "urlopen", observe)
    monkeypatch.setenv("RESEARCH_MEMORY_WORKER_ENABLED", "true")
    with TestClient(research.app):
        assert delivered.wait(timeout=5), "startup worker did not deliver the queued finding"
    assert research.app.state.memory_writeback_task.done()
    assert len(memory._persona_store().list()) == 1


def test_missing_credential_stays_queued_then_rotated_file_retries(runtime, monkeypatch, tmp_path):
    _, rc, requests, _ = runtime
    run_id, artifact_id = _setup_completed_run_and_artifact(rc)
    monkeypatch.delenv("PANTHEON_MEMORY_AUTH_TOKEN")
    response = rc.post(f"/api/research-orchestrator/runs/{run_id}/memory-writeback", json={"artifact_id": artifact_id})
    record = response.json()
    assert record["status"] == "failed"
    assert "PANTHEON_MEMORY_AUTH_TOKEN" in record["last_error"]
    assert requests == []
    token_file = tmp_path / "existing-principal"
    token_file.write_text(_make_jwt(roles=["memory-writer"]))
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", str(token_file))
    assert MemoryWritebackWorker().drain()["delivered"] == 1
    assert len(memory._persona_store().list()) == 1


def test_missing_attribution_is_refused_without_outbox_record(runtime):
    _, rc, _, _ = runtime
    run_id, artifact_id = _setup_completed_run_and_artifact(rc)
    task = research.store.get_task(research.store.get_run(run_id)["task_id"])
    task["constraints"] = {}
    research.store.put_task(task)
    response = rc.post(f"/api/research-orchestrator/runs/{run_id}/memory-writeback", json={"artifact_id": artifact_id})
    assert response.status_code == 400, response.text
    assert "attribution" in response.text
    assert get_outbox_store().list_records() == []


def test_replay_repairs_partial_pair_through_http(runtime):
    mc, _, _, _ = runtime
    headers = {"Authorization": f"Bearer {_make_jwt(roles=['persona-svc'])}"}
    payload = {"source_event_type": "pool_outcome", "source_event_id": "partial-1", "write_authority": "persona-svc",
               "sponsor_persona_id": "persona-alpha", "summary": "Observed paper removal", "evidence_refs": ["event:remove"]}
    path = "/api/memory/writebacks/learn-feedback"
    first = mc.post(path, json=payload, headers=headers)
    assert first.status_code == 201, first.text
    # Model a crash between the two durable stores, retaining the institutional half.
    memory._persona_store_path().unlink()
    replay = mc.post(path, json=payload, headers=headers)
    assert replay.status_code == 201, replay.text
    assert replay.json()["persona_memory_ids"] == first.json()["persona_memory_ids"]
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 1


def test_replay_cannot_rebind_tenant_or_persona(runtime):
    mc, _, _, _ = runtime
    payload = {"source_event_type": "pool_outcome", "source_event_id": "owned-event",
               "write_authority": "persona-svc", "sponsor_persona_id": "persona-alpha",
               "summary": "Observed removal", "evidence_refs": ["event:remove"]}
    path = "/api/memory/writebacks/learn-feedback"
    headers = {"Authorization": f"Bearer {_make_jwt(roles=['persona-svc'])}"}
    assert mc.post(path, json=payload, headers=headers).status_code == 201
    other_tenant = {"Authorization": f"Bearer {_make_jwt(tenant_id='tenant-beta', roles=['persona-svc'])}"}
    assert mc.post(path, json=payload, headers=other_tenant).status_code == 403
    payload["sponsor_persona_id"] = "persona-other"
    refused = mc.post(path, json=payload, headers=headers)
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "learn_feedback_attribution_conflict"
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 1


def test_learning_bridge_records_missing_results_and_attribution(runtime):
    _, _, _, source = runtime
    source["decisions"] = [
        {"decision_id": "submitted", "decision_state": "executed", "persona_id": "persona-alpha",
         "execution_result": {"status": "submitted", "outcome_summary": "Dispatch accepted"}},
        {"decision_id": "no-owner", "decision_state": "executed",
         "execution_result": {"status": "succeeded", "outcome_summary": "Terminal owner receipt"}},
    ]
    report = run_learning_feedback_bridge(evolution_api_url="http://evolution:8093", postmortems_api_url="http://postmortems:8091", memory_api_url="http://memory:8086", skip_openclaw_sync=True)
    assert len(report["errors"]) == 2
    assert report["processed_decisions"] == 0
    assert memory._persona_store().list() == []


@pytest.mark.parametrize("passed", [True, False])
def test_gate_completion_entry_queues_attributed_finding_and_delivers(runtime, passed):
    _, rc, _, _ = runtime
    task = rc.post("/api/research-orchestrator/tasks", json={
        "title": "Owned demand", "objective": "Evaluate a demand-owned finding",
        "constraints": {"pool_member": {"persona_id": "persona-pool-owner"}},
    })
    assert task.status_code == 201, task.text
    run = rc.post(f"/api/research-orchestrator/tasks/{task.json()['task_id']}/runs", json={
        "parameters": {"record_type": "ExperimentRun", "experiment_run": {
            "tenant_id": "tenant-alpha", "strategy_id": "strategy-owned",
            "dataset_version_id": "dataset:owned", "metadata": {
                "replication_gate": {"passed": passed},
                "backtest_summary": {"backtest_run_id": "backtest-owned"},
            },
        }},
    })
    assert run.status_code == 201, run.text
    run_id = run.json()["run_id"]
    for _ in range(2):
        response = rc.post(f"/api/research-orchestrator/runs/{run_id}/complete", json={
            "summary": "Completed gate evaluation with measured outcome",
        })
        assert response.status_code == 200, response.text
    records = get_outbox_store().list_records()
    if not passed:
        assert records == []
        assert "gate has not passed" in response.json()["memory_writeback_error"]
        return
    assert len(records) == 1
    assert records[0].sponsor_persona_id == "persona-pool-owner"
    assert MemoryWritebackWorker().drain()["delivered"] == 1
    assert MemoryWritebackWorker().drain()["total_processed"] == 0
    assert len(memory._store().list()) == len(memory._persona_store().list()) == 1
    assert memory._persona_store().list()[0].persona_id == "persona-pool-owner"


def _historical_conflict(mc, source):
    """Receipts attributed to the old pcb-stripped ID; Capital names the real owner."""
    source["seed_binding"]("pcb-persona-paper-legacy", persona_id="persona-owner", capital_pool_id="pool-alpha")
    source["postmortems"] = [{
        "postmortem_id": "pm-legacy", "status": "published", "tenant_id": "tenant-alpha",
        "capital_pool_id": "pool-alpha", "persona_capital_binding_id": "pcb-persona-paper-legacy",
        "root_cause": "Observed drift",
    }]
    source["decisions"] = [{
        "decision_id": "evo-legacy", "decision_state": "executed", "tenant_id": "tenant-alpha",
        "persona_capital_binding_id": "pcb-persona-paper-legacy", "capital_pool_id": "pool-alpha",
        "execution_result": {"status": "succeeded", "outcome_summary": "Paper mutation verified"},
    }]
    for event, authority, event_id in (
        ("postmortem_published", "incident-svc", "pm-legacy"),
        ("evolution_decision_approved", "evolution-svc", "evo-legacy"),
    ):
        response = mc.post("/api/memory/writebacks/learn-feedback", headers={
            "Authorization": f"Bearer {_make_jwt(roles=['memory-writer'])}",
        }, json={
            "source_event_type": event, "source_event_id": event_id, "write_authority": authority,
            "sponsor_persona_id": "persona-paper-legacy", "contributing_persona_ids": ["persona-paper-legacy"],
            "tenant_id": "tenant-alpha", "summary": "Legacy receipt", "evidence_refs": ["event:legacy"],
        })
        assert response.status_code == 201, response.text


def _store_bytes():
    return memory._persona_store_path().read_bytes(), memory._store_path().read_bytes()


def _tick(held):
    return run_learning_feedback_bridge(
        evolution_api_url="http://evolution:8093", postmortems_api_url="http://postmortems:8091",
        capital_api_url="http://capital:8092", memory_api_url="http://memory:8086",
        skip_openclaw_sync=True, held_conflicts=held,
    )


def _memory_posts(requests):
    return [r for r in requests if r.full_url.startswith("http://memory:8086")]


def test_historical_attribution_conflict_is_held_not_reposted(runtime, monkeypatch):
    mc, _, requests, source = runtime
    _historical_conflict(mc, source)
    before = _store_bytes()
    clock = [1000.0]
    monkeypatch.setattr(bridge_mod.time, "monotonic", lambda: clock[0])
    held = {}

    for _ in range(3):
        report = _tick(held)
        assert {p["source_event_id"] for p in report["pending_conflicts"]} == {"pm-legacy", "evo-legacy"}
        assert all("separately authorized" in p["reason"] for p in report["pending_conflicts"])
        assert len(report["errors"]) == 2
        assert report["processed_postmortems"] == report["processed_decisions"] == 0
        assert report["written_postmortems"] == report["written_decisions"] == []
    assert len(_memory_posts(requests)) == 2
    assert _store_bytes() == before

    # Changed source evidence earns exactly one new attempt.
    source["postmortems"][0]["root_cause"] = "Observed drift, revised"
    _tick(held)
    _tick(held)
    assert len(_memory_posts(requests)) == 3

    # An unchanged conflict is rechecked only after the bounded interval.
    clock[0] += bridge_mod.CONFLICT_RECHECK_SECONDS
    _tick(held)
    _tick(held)
    assert len(_memory_posts(requests)) == 5
    assert _store_bytes() == before

    # Model a separately authorized repair in the test store: the next recheck delivers once.
    memory._persona_store_path().unlink()
    memory._store_path().unlink()
    clock[0] += bridge_mod.CONFLICT_RECHECK_SECONDS
    repaired = _tick(held)
    assert repaired["written_postmortems"] == ["pm-legacy"]
    assert repaired["written_decisions"] == ["evo-legacy"]
    assert repaired["pending_conflicts"] == [] and held == {}
    assert {e.persona_id for e in memory._persona_store().list()} == {"persona-owner"}
    after = _store_bytes()
    assert _tick(held)["errors"] == []
    assert _store_bytes() == after


def test_held_conflict_is_forgotten_only_when_source_drops_it(runtime):
    mc, _, _, source = runtime
    _historical_conflict(mc, source)
    held = {}
    _tick(held)
    assert len(held) == 2
    source["postmortems"] = None  # unreadable listing is not proof the record is gone
    assert any("Postmortem source unavailable" in e for e in _tick(held)["errors"])
    assert len(held) == 2
    source["postmortems"] = []
    _tick(held)
    assert [key[2] for key in held] == ["evo-legacy"]


def test_daemon_keeps_conflict_hold_across_ticks(runtime, monkeypatch):
    mc, _, requests, source = runtime
    _historical_conflict(mc, source)
    for name, url in (("EVOLUTION_API_URL", "http://evolution:8093"),
                      ("POSTMORTEMS_API_URL", "http://postmortems:8091"),
                      ("MEMORY_API_URL", "http://memory:8086")):
        monkeypatch.setenv(name, url)
    monkeypatch.setattr("sys.argv", ["bridge", "--poll", "30", "--skip-openclaw-sync"])
    sleeps = []

    class Stop(BaseException):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise Stop

    monkeypatch.setattr(bridge_mod.time, "sleep", sleep)
    with pytest.raises(Stop):
        bridge_mod.main()
    assert sleeps == [30, 30, 30]
    assert len(_memory_posts(requests)) == 2


@pytest.mark.parametrize("surviving_half", ["persona", "institutional"])
def test_partial_legacy_pair_still_refuses_reassignment(runtime, surviving_half):
    mc, _, _, source = runtime
    _historical_conflict(mc, source)
    (memory._store_path() if surviving_half == "persona" else memory._persona_store_path()).unlink()
    report = _tick({})
    assert len(report["pending_conflicts"]) == 2
    persona_ids = {e.persona_id for e in memory._persona_store().list()}
    persona_ids |= {p for e in memory._store().list() for p in e.contributing_persona_ids}
    assert persona_ids == {"persona-paper-legacy"}


def test_attribution_reconciliation_plan_is_read_only(runtime):
    mc, _, _, source = runtime
    _historical_conflict(mc, source)
    before = _store_bytes()
    payload = {
        "source_event_type": "postmortem_published", "source_event_id": "pm-legacy",
        "write_authority": "incident-svc", "sponsor_persona_id": "persona-owner",
        "contributing_persona_ids": ["persona-owner"], "tenant_id": "tenant-alpha",
        "summary": "Published postmortem: Observed drift", "evidence_refs": ["event:pm-legacy"],
    }

    def plan(**changes):
        return plan_attribution_reconciliation(
            {**payload, **changes},
            persona_store=memory._persona_store(), institutional_store=memory._store(),
        )

    result = plan()
    assert result["dry_run"] and result["repair_candidate"] and result["blockers"] == []
    assert {r["store"] for r in result["receipts"]} == {"persona", "institutional"}
    assert all(r["persona_ids"] == ["persona-paper-legacy"] and len(r["sha256"]) == 64 for r in result["receipts"])
    for tenant in ("tenant-beta", None):
        with pytest.raises(PermissionError) as refused:
            plan(tenant_id=tenant)
        assert "persona-paper-legacy" not in str(refused.value)
    assert not plan(source_event_id="pm-absent")["repair_candidate"]
    matching = plan(sponsor_persona_id="persona-paper-legacy", contributing_persona_ids=["persona-paper-legacy"])
    assert not matching["attribution_conflict"] and not matching["repair_candidate"]
    shared = plan(contributing_persona_ids=["persona-owner", "persona-second"])
    assert shared["attribution_conflict"] and not shared["repair_candidate"]
    assert _store_bytes() == before


def _writeback(mc, event_id, authority, event, sponsor, contributors, tenant="tenant-alpha"):
    claims = {"roles": ["memory-writer"]} if tenant else {"roles": ["memory-writer"], "tenant_id": None}
    return mc.post("/api/memory/writebacks/learn-feedback", headers={
        "Authorization": f"Bearer {_make_jwt(**claims)}",
    }, json={
        "source_event_type": event, "source_event_id": event_id, "write_authority": authority,
        "sponsor_persona_id": sponsor, "contributing_persona_ids": contributors,
        "tenant_id": tenant, "summary": "Observed", "evidence_refs": ["event:attribution"],
    })


_ORIGINAL_WRITERS = [
    ("postmortem_published", "incident-svc"),
    ("evolution_decision_approved", "evolution-svc"),
]


@pytest.mark.parametrize("event,authority", _ORIGINAL_WRITERS)
@pytest.mark.parametrize("surviving_half", ["persona", "institutional"])
def test_surviving_half_pins_sponsor_and_contributors(runtime, event, authority, surviving_half):
    mc = runtime[0]
    assert _writeback(mc, "src-pin", authority, event, "persona-a", ["persona-a"]).status_code == 201
    (memory._store_path() if surviving_half == "persona" else memory._persona_store_path()).unlink()
    survivor = memory._persona_store_path() if surviving_half == "persona" else memory._store_path()
    before = survivor.read_bytes()

    for sponsor, contributors in (
        ("persona-b", ["persona-b", "persona-a"]),
        ("persona-a", ["persona-a", "persona-b"]),
    ):
        refused = _writeback(mc, "src-pin", authority, event, sponsor, contributors)
        assert refused.status_code == 409, refused.text
        assert survivor.read_bytes() == before
    assert len(memory._persona_store().list()) + len(memory._store().list()) == 1

    recovered = _writeback(mc, "src-pin", authority, event, "persona-a", ["persona-a"])
    assert recovered.status_code == 201 and recovered.json()["created"]
    assert len(memory._persona_store().list()) == len(memory._store().list()) == 1


def test_reconciliation_plan_compares_sponsor_and_contributor_roles(runtime):
    mc = runtime[0]
    event, authority = _ORIGINAL_WRITERS[0]
    assert _writeback(mc, "pm-roles", authority, event, "persona-s", ["persona-a"]).status_code == 201
    replay = _writeback(mc, "pm-roles", authority, event, "persona-s", ["persona-a"])
    assert replay.status_code == 200 and not replay.json()["created"]
    plan = plan_attribution_reconciliation(
        {
            "source_event_type": event, "source_event_id": "pm-roles", "write_authority": authority,
            "sponsor_persona_id": "persona-s", "contributing_persona_ids": ["persona-a"],
            "tenant_id": "tenant-alpha", "summary": "Observed", "evidence_refs": ["event:attribution"],
        },
        persona_store=memory._persona_store(), institutional_store=memory._store(),
    )
    assert not plan["attribution_conflict"] and not plan["repair_candidate"]


def test_one_source_outage_does_not_retain_the_other_sources_dropped_holds(runtime, monkeypatch):
    mc, _, _, source = runtime
    clock = [1000.0]
    monkeypatch.setattr(bridge_mod.time, "monotonic", lambda: clock[0])
    held = {}
    source["decisions"] = None  # Evolution listing is unreadable for the whole run

    for index in range(10):
        pm_id = f"pm-rotating-{index}"
        assert _writeback(mc, pm_id, "incident-svc", "postmortem_published", "persona-old", ["persona-old"]).status_code == 201
        source["postmortems"] = [{
            "postmortem_id": pm_id, "status": "published", "tenant_id": "tenant-alpha",
            "persona_id": "persona-owner", "root_cause": "Observed drift",
        }]
        report = _tick(held)
        assert any("Evolution source unavailable" in e for e in report["errors"])
        assert [p["source_event_id"] for p in report["pending_conflicts"]] == [pm_id]
        assert [key[2] for key in held] == [pm_id]

    # The same source id listed by another tenant does not keep this tenant's hold.
    source["postmortems"][0]["tenant_id"] = "tenant-beta"
    _tick(held)
    assert ("tenant-alpha", "postmortem_published", "pm-rotating-9") not in held

    # A hold whose own source stays down is dropped once it can no longer suppress.
    held[("tenant-alpha", "evolution_decision_approved", "evo-stale")] = ("digest", clock[0])
    _tick(held)
    assert ("tenant-alpha", "evolution_decision_approved", "evo-stale") in held
    clock[0] += bridge_mod.CONFLICT_RECHECK_SECONDS
    source["postmortems"] = []
    _tick(held)
    assert held == {}


def _dump_decision_response(decision: evolution_main.EvolutionDecision) -> dict:
    resp = evolution_main._decision_to_response(decision)
    return resp.model_dump() if hasattr(resp, "model_dump") else resp.dict()


def _make_executed_freeze_decision(
    *,
    decision_id: str,
    tenant_id: str = "tenant-alpha",
    persona_id: str | None = None,
    capital_pool_id: str | None = "pool-alpha-1",
    linked_incident_id: str | None = "inc-freeze-1",
    linked_postmortem_id: str | None = "pm-freeze-1",
    exec_status: str = "succeeded",
    outcome_summary: str = "Freeze applied to candidate artifact",
    metadata: dict | None = None,
) -> evolution_main.EvolutionDecision:
    return evolution_main.EvolutionDecision(
        decision_id=decision_id,
        tenant_id=tenant_id,
        target_type="candidate_artifact",
        target_id="artifact-freeze-1",
        target_version="1.0.0",
        action_type="freeze",
        decision_state="executed",
        risk_level="high",
        created_at="2026-10-26T10:00:00Z",
        created_by_role="incident_postmortem_bridge",
        created_by_id="postmortem-bridge",
        rationale="Freeze after paper drawdown breach",
        persona_id=persona_id,
        capital_pool_id=capital_pool_id,
        linked_incident_id=linked_incident_id,
        linked_postmortem_id=linked_postmortem_id,
        execution_result=evolution_main.ExecutionResult(
            status=exec_status,
            plane="research",
            executed_at="2026-10-26T10:05:00Z",
            execution_ref_id=f"exec-{decision_id}",
            outcome_summary=outcome_summary,
        ),
        metadata=metadata,
    )


def test_executed_evolution_decision_response_metadata_binding_resolves_and_replays_idempotently(runtime):
    mc, _, _, source = runtime
    source["seed_binding"](
        "pcb-opaque-freeze-active",
        persona_id="persona-owner-alpha-1",
        capital_pool_id="pool-alpha-1",
        tenant_id="tenant-alpha",
        status="active",
    )
    source["seed_binding"](
        "pcb-persona-paper-a81b4fd15944698341aa",
        persona_id="persona-ee7112a829d38b9135ac",
        capital_pool_id="pool-alpha-2",
        tenant_id="tenant-alpha",
        status="suspended",
    )
    source["seed_binding"](
        "pcb-opaque-freeze-claimed",
        persona_id="persona-owner-alpha-3",
        capital_pool_id="pool-alpha-3",
        tenant_id="tenant-alpha",
        status="active",
    )

    decisions = [
        _make_executed_freeze_decision(
            decision_id="evd-freeze-meta-1",
            capital_pool_id="pool-alpha-1",
            linked_incident_id="inc-freeze-1",
            linked_postmortem_id="pm-freeze-1",
            exec_status="succeeded",
            metadata={
                "persona_capital_binding_id": "pcb-opaque-freeze-active",
                "binding_id": "rb-runtime-ignored-1",
                "source": "incident_postmortem",
            },
        ),
        _make_executed_freeze_decision(
            decision_id="evd-freeze-meta-2",
            capital_pool_id="pool-alpha-2",
            linked_incident_id="inc-freeze-2",
            linked_postmortem_id=None,
            exec_status="failed",
            outcome_summary="Freeze target already retired",
            metadata={
                "persona_capital_binding_id": "pcb-persona-paper-a81b4fd15944698341aa",
                "binding_id": "rb-runtime-ignored-2",
                "source": "incident_postmortem",
            },
        ),
        _make_executed_freeze_decision(
            decision_id="evd-freeze-meta-3",
            capital_pool_id="pool-alpha-3",
            linked_incident_id="inc-freeze-3",
            linked_postmortem_id=None,
            exec_status="noop",
            outcome_summary="Freeze noop",
            metadata={
                "persona_capital_binding_id": "pcb-opaque-freeze-claimed",
                "persona_id": "persona-owner-alpha-3",
                "binding_id": "rb-runtime-ignored-3",
            },
        ),
    ]
    rows = [_dump_decision_response(dec) for dec in decisions]
    for row in rows:
        assert "persona_capital_binding_id" not in row
        assert row["persona_id"] is None
        assert row["metadata"]["persona_capital_binding_id"]
    source["decisions"] = rows

    source["lose_response"] = True
    first = _tick({})
    assert len(first["errors"]) == 1
    assert "evd-freeze-meta-1" in first["errors"][0]
    assert first["processed_decisions"] == 2
    assert first["written_decisions"] == ["evd-freeze-meta-2", "evd-freeze-meta-3"]

    second = _tick({})
    assert second["errors"] == []
    assert second["processed_decisions"] == 3
    assert second["written_decisions"] == []

    third = _tick({})
    assert third["errors"] == []
    assert third["processed_decisions"] == 3
    assert third["written_decisions"] == []

    persona_entries = {e.source_event_id: e for e in memory._persona_store().list()}
    inst_entries = {e.source_event_id: e for e in memory._store().list()}
    assert set(persona_entries) == {"evd-freeze-meta-1", "evd-freeze-meta-2", "evd-freeze-meta-3"}
    assert set(inst_entries) == {"evd-freeze-meta-1", "evd-freeze-meta-2", "evd-freeze-meta-3"}
    assert len(memory._persona_store().list()) == 3
    assert len(memory._store().list()) == 3

    expected_owners = {
        "evd-freeze-meta-1": "persona-owner-alpha-1",
        "evd-freeze-meta-2": "persona-ee7112a829d38b9135ac",
        "evd-freeze-meta-3": "persona-owner-alpha-3",
    }
    for decision_id, expected_owner in expected_owners.items():
        p_entry = persona_entries[decision_id]
        i_entry = inst_entries[decision_id]
        assert p_entry.persona_id == expected_owner
        assert p_entry.write_authority == "evolution-svc"
        assert p_entry.tenant_id == "tenant-alpha"
        assert i_entry.write_authority == "evolution-svc"
        assert i_entry.tenant_id == "tenant-alpha"
        assert i_entry.contributing_persona_ids == [expected_owner]
    assert persona_entries["evd-freeze-meta-2"].persona_id != "persona-paper-a81b4fd15944698341aa"

    op_headers = {"Authorization": f"Bearer {_make_jwt(tenant_id='tenant-alpha')}"}
    real_resp = mc.get(
        "/api/memory/retrieve",
        params={
            "scope": "persona",
            "persona_id": "persona-ee7112a829d38b9135ac",
            "query": "",
            "actor_id": "memory-operator-1",
            "actor_roles": "operator",
            "session_id": "op-alpha-1",
        },
        headers=op_headers,
    )
    assert real_resp.status_code == 200, real_resp.text
    assert real_resp.json()["count"] == 1
    assert real_resp.json()["hits"][0]["entry"]["source_event_id"] == "evd-freeze-meta-2"

    stripped_resp = mc.get(
        "/api/memory/retrieve",
        params={
            "scope": "persona",
            "persona_id": "persona-paper-a81b4fd15944698341aa",
            "query": "",
            "actor_id": "memory-operator-1",
            "actor_roles": "operator",
            "session_id": "op-alpha-2",
        },
        headers=op_headers,
    )
    assert stripped_resp.status_code == 200, stripped_resp.text
    assert stripped_resp.json()["count"] == 0


def test_executed_evolution_decision_metadata_binding_rejects_malformed_conflicting_and_unverified(
    runtime, monkeypatch
):
    _, _, requests, source = runtime
    source["seed_binding"](
        "pcb-valid-alpha",
        persona_id="persona-real-alpha",
        capital_pool_id="pool-real",
        tenant_id="tenant-alpha",
    )
    source["seed_binding"](
        "pcb-other-tenant",
        persona_id="persona-beta",
        capital_pool_id="pool-beta",
        tenant_id="tenant-beta",
    )

    base_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-neg-base",
            capital_pool_id="pool-real",
            metadata={"persona_capital_binding_id": "pcb-valid-alpha"},
        )
    )

    def _row(decision_id: str, **overrides) -> dict:
        row = {**base_row, "decision_id": decision_id}
        row.update(overrides)
        return row

    negative_cases = [
        _row("evd-missing-attr", metadata={}),
        _row("evd-meta-only-persona", metadata={"persona_id": "persona-real-alpha"}),
        _row("evd-missing-pool", capital_pool_id=None),
        _row("evd-malformed-meta-str", metadata="bad"),
        _row("evd-malformed-meta-list", metadata=["pcb-valid-alpha"]),
        _row("evd-malformed-pcb-int", metadata={"persona_capital_binding_id": 123}),
        _row("evd-malformed-pcb-space", metadata={"persona_capital_binding_id": "pcb invalid"}),
        _row(
            "evd-conflict-pcb",
            persona_capital_binding_id="pcb-valid-alpha",
            metadata={"persona_capital_binding_id": "pcb-other"},
        ),
        _row(
            "evd-conflict-pool",
            capital_pool_id="pool-real",
            metadata={"persona_capital_binding_id": "pcb-valid-alpha", "capital_pool_id": "pool-other"},
        ),
        _row(
            "evd-conflict-persona",
            persona_id="persona-real-alpha",
            metadata={"persona_capital_binding_id": "pcb-valid-alpha", "persona_id": "persona-other"},
        ),
        _row(
            "evd-conflict-tenant",
            tenant_id="tenant-alpha",
            metadata={"persona_capital_binding_id": "pcb-valid-alpha", "tenant_id": "tenant-beta"},
        ),
        _row("evd-cross-tenant-decision", tenant_id="tenant-beta"),
        _row(
            "evd-cross-tenant-binding",
            capital_pool_id="pool-beta",
            metadata={"persona_capital_binding_id": "pcb-other-tenant"},
        ),
        _row("evd-pool-mismatch", capital_pool_id="pool-wrong"),
        _row(
            "evd-persona-mismatch",
            metadata={"persona_capital_binding_id": "pcb-valid-alpha", "persona_id": "persona-wrong"},
        ),
        _row(
            "evd-unknown-pcb",
            metadata={"persona_capital_binding_id": "pcb-persona-alpha-paper"},
        ),
    ]
    source["decisions"] = negative_cases
    neg_report = _tick({})
    assert len(neg_report["errors"]) == len(negative_cases)
    assert neg_report["processed_decisions"] == 0
    assert neg_report["written_decisions"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    # Missing tenant_id (both top-level and EVOLUTION_DEFAULT_TENANT_ID empty), including metadata.tenant_id alone.
    orig_urlopen = urllib.request.urlopen
    with monkeypatch.context() as no_tenant:
        no_tenant.setenv("EVOLUTION_DEFAULT_TENANT_ID", "")

        def no_tenant_http(req, timeout=10):
            if req.full_url.startswith("http://evolution:8093"):
                return io.BytesIO(json.dumps(source["decisions"]).encode())
            return orig_urlopen(req, timeout=timeout)

        no_tenant.setattr(urllib.request, "urlopen", no_tenant_http)
        source["decisions"] = [
            _row("evd-no-tenant-1", tenant_id=""),
            _row(
                "evd-no-tenant-2",
                tenant_id="",
                metadata={"persona_capital_binding_id": "pcb-valid-alpha", "tenant_id": "tenant-alpha"},
            ),
        ]
        no_tenant_report = _tick({})
        assert len(no_tenant_report["errors"]) == 2
        assert no_tenant_report["processed_decisions"] == 0
        assert memory._persona_store().list() == []

    # Transient Capital HTTP 503 fails closed with retryable error, then succeeds on recovery.
    source["decisions"] = [_row("evd-retry-503")]
    with monkeypatch.context() as cap_outage:
        def outage_http(req, timeout=10):
            if req.full_url.startswith("http://capital:8092"):
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"{}"))
            return orig_urlopen(req, timeout=timeout)

        cap_outage.setattr(urllib.request, "urlopen", outage_http)
        outage_report = _tick({})
        assert len(outage_report["errors"]) == 1
        assert "503" in outage_report["errors"][0]
        assert outage_report["processed_decisions"] == 0
        assert memory._persona_store().list() == []

    # Missing Capital credential fails closed with 0 Capital HTTP calls for that tick.
    with monkeypatch.context() as no_cred:
        no_cred.delenv("PANTHEON_CAPITAL_AUTH_TOKEN", raising=False)
        cap_calls_before = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
        no_cred_report = _tick({})
        assert len(no_cred_report["errors"]) == 1
        assert "credential unavailable" in no_cred_report["errors"][0]
        assert sum(1 for r in requests if r.full_url.startswith("http://capital:8092")) == cap_calls_before
        assert memory._persona_store().list() == []

    # Once Capital recovers, the exact same decision delivers once into each store.
    recovered = _tick({})
    assert recovered["errors"] == []
    assert recovered["written_decisions"] == ["evd-retry-503"]
    assert len(memory._persona_store().list()) == 1
    assert len(memory._store().list()) == 1
    assert memory._persona_store().list()[0].persona_id == "persona-real-alpha"


def test_executed_evolution_decision_metadata_binding_preserves_409_attribution_conflict_protection(
    runtime, monkeypatch
):
    mc, _, requests, source = runtime
    source["seed_binding"](
        "pcb-persona-paper-legacy",
        persona_id="persona-owner",
        capital_pool_id="pool-alpha",
        tenant_id="tenant-alpha",
    )
    source["seed_binding"](
        "pcb-top-legacy",
        persona_id="persona-top-owner",
        capital_pool_id="pool-alpha",
        tenant_id="tenant-alpha",
    )
    seed_resp = mc.post(
        "/api/memory/writebacks/learn-feedback",
        headers={"Authorization": f"Bearer {_make_jwt(roles=['memory-writer'])}"},
        json={
            "source_event_type": "evolution_decision_approved",
            "source_event_id": "evd-meta-conflict",
            "write_authority": "evolution-svc",
            "sponsor_persona_id": "persona-paper-legacy",
            "contributing_persona_ids": ["persona-paper-legacy"],
            "tenant_id": "tenant-alpha",
            "summary": "Legacy evolution receipt",
            "evidence_refs": ["event:evd-meta-conflict"],
        },
    )
    assert seed_resp.status_code == 201, seed_resp.text
    before = _store_bytes()

    conflict_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-meta-conflict",
            capital_pool_id="pool-alpha",
            metadata={"persona_capital_binding_id": "pcb-persona-paper-legacy"},
        )
    )
    assert "persona_capital_binding_id" not in conflict_row
    assert conflict_row["persona_id"] is None

    clock = [2000.0]
    monkeypatch.setattr(bridge_mod.time, "monotonic", lambda: clock[0])
    held = {}
    source["decisions"] = [conflict_row]

    for _ in range(2):
        report = _tick(held)
        assert [p["source_event_id"] for p in report["pending_conflicts"]] == ["evd-meta-conflict"]
        assert len(report["errors"]) == 1
        assert report["processed_decisions"] == 0
        assert report["written_decisions"] == []
    assert len(_memory_posts(requests)) == 1
    assert _store_bytes() == before

    # Top-level legacy persona_capital_binding_id remains compatible without weakening the 409 hold.
    top_legacy_row = {
        **_dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-top-legacy",
                capital_pool_id="pool-alpha",
                metadata={},
            )
        ),
        "persona_capital_binding_id": "pcb-top-legacy",
    }
    source["decisions"] = [conflict_row, top_legacy_row]
    mixed_report = _tick(held)
    assert mixed_report["written_decisions"] == ["evd-top-legacy"]
    assert mixed_report["processed_decisions"] == 1
    assert [p["source_event_id"] for p in mixed_report["pending_conflicts"]] == ["evd-meta-conflict"]
    persona_entries = {e.source_event_id: e for e in memory._persona_store().list()}
    assert persona_entries["evd-top-legacy"].persona_id == "persona-top-owner"
    assert persona_entries["evd-meta-conflict"].persona_id == "persona-paper-legacy"


def test_mixed_top_persona_and_metadata_binding_verifies_capital_and_retries_cleanly(runtime):
    mc, _, requests, source = runtime
    source["seed_binding"](
        "pcb-local",
        persona_id="persona-real",
        capital_pool_id="pool-real",
        tenant_id="tenant-alpha",
    )
    source["seed_binding"](
        "pcb-other-tenant",
        persona_id="persona-beta",
        capital_pool_id="pool-beta",
        tenant_id="tenant-beta",
    )
    source["seed_binding"](
        "pcb-persona-paper-legacy",
        persona_id="persona-owner",
        capital_pool_id="pool-alpha",
        tenant_id="tenant-alpha",
    )

    # Exact repro: top-level persona_id conflicts with Capital owner of metadata.persona_capital_binding_id.
    held = {}
    repro_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-mixed-repro",
            tenant_id="tenant-alpha",
            persona_id="persona-other",
            capital_pool_id="pool-real",
            metadata={"persona_capital_binding_id": "pcb-local"},
        )
    )
    source["decisions"] = [repro_row]
    cap_before = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    repro_report = _tick(held)
    cap_after = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    assert cap_after == cap_before + 1
    assert len(repro_report["errors"]) == 1
    assert "persona mismatch" in repro_report["errors"][0]
    assert repro_report["pending_conflicts"] == []
    assert repro_report["processed_decisions"] == 0
    assert repro_report["written_decisions"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    # Mixed top-level persona_id + metadata binding with unknown binding, wrong pool, missing pool, or cross-tenant.
    mixed_negatives = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-mixed-unknown-pcb",
                tenant_id="tenant-alpha",
                persona_id="persona-real",
                capital_pool_id="pool-real",
                metadata={"persona_capital_binding_id": "pcb-unknown"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-mixed-wrong-pool",
                tenant_id="tenant-alpha",
                persona_id="persona-real",
                capital_pool_id="pool-wrong",
                metadata={"persona_capital_binding_id": "pcb-local"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-mixed-missing-pool",
                tenant_id="tenant-alpha",
                persona_id="persona-real",
                capital_pool_id=None,
                metadata={"persona_capital_binding_id": "pcb-local"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-mixed-cross-tenant",
                tenant_id="tenant-alpha",
                persona_id="persona-beta",
                capital_pool_id="pool-beta",
                metadata={"persona_capital_binding_id": "pcb-other-tenant"},
            )
        ),
    ]
    source["decisions"] = mixed_negatives
    neg_report = _tick(held)
    assert len(neg_report["errors"]) == len(mixed_negatives)
    assert neg_report["pending_conflicts"] == []
    assert neg_report["processed_decisions"] == 0
    assert neg_report["written_decisions"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    # Correcting the same source decision to persona-real succeeds and replays idempotently.
    corrected_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-mixed-repro",
            tenant_id="tenant-alpha",
            persona_id="persona-real",
            capital_pool_id="pool-real",
            metadata={"persona_capital_binding_id": "pcb-local"},
        )
    )
    source["decisions"] = [corrected_row]
    ok_report = _tick(held)
    assert ok_report["errors"] == []
    assert ok_report["pending_conflicts"] == []
    assert ok_report["processed_decisions"] == 1
    assert ok_report["written_decisions"] == ["evd-mixed-repro"]
    replay_report = _tick(held)
    assert replay_report["errors"] == []
    assert replay_report["processed_decisions"] == 1
    assert replay_report["written_decisions"] == []
    assert len(memory._persona_store().list()) == 1
    assert len(memory._store().list()) == 1
    assert memory._persona_store().list()[0].persona_id == "persona-real"
    assert memory._store().list()[0].contributing_persona_ids == ["persona-real"]

    # Legacy top-level persona_id with NO binding anywhere keeps direct path (0 Capital GETs).
    legacy_direct_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-legacy-direct",
            tenant_id="tenant-alpha",
            persona_id="persona-legacy-direct",
            capital_pool_id=None,
            metadata={},
        )
    )
    source["decisions"] = [legacy_direct_row]
    cap_before_legacy = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    legacy_report = _tick(held)
    cap_after_legacy = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    assert cap_after_legacy == cap_before_legacy
    assert legacy_report["errors"] == []
    assert legacy_report["written_decisions"] == ["evd-legacy-direct"]

    # Preserves #8875 409 conflict hold when both top-level persona_id and metadata binding exist.
    assert _writeback(
        mc, "evd-mixed-conflict", "evolution-svc", "evolution_decision_approved",
        "persona-paper-legacy", ["persona-paper-legacy"],
    ).status_code == 201
    mixed_conflict_row = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="evd-mixed-conflict",
            tenant_id="tenant-alpha",
            persona_id="persona-owner",
            capital_pool_id="pool-alpha",
            metadata={"persona_capital_binding_id": "pcb-persona-paper-legacy"},
        )
    )
    source["decisions"] = [mixed_conflict_row]
    conflict_report = _tick(held)
    assert [p["source_event_id"] for p in conflict_report["pending_conflicts"]] == ["evd-mixed-conflict"]
    assert len(conflict_report["errors"]) == 1
    assert conflict_report["processed_decisions"] == 0
    assert {
        e.source_event_id: e.persona_id for e in memory._persona_store().list()
    }["evd-mixed-conflict"] == "persona-paper-legacy"


def test_malformed_control_chars_whitespace_and_non_object_pool_member_fail_closed(runtime):
    _, _, requests, source = runtime
    source["seed_binding"](
        "pcb-valid-alpha",
        persona_id="persona-real-alpha",
        capital_pool_id="pool-real",
        tenant_id="tenant-alpha",
    )

    decision_negatives = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pcb-newline",
                capital_pool_id="pool-real",
                metadata={"persona_capital_binding_id": "pcb-valid-alpha\n"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pcb-tab",
                capital_pool_id="pool-real",
                metadata={"persona_capital_binding_id": "\tpcb-valid-alpha"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pcb-space",
                capital_pool_id="pool-real",
                metadata={"persona_capital_binding_id": "pcb-valid-alpha "},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-persona-newline",
                persona_id="persona-real-alpha\n",
                capital_pool_id="pool-real",
                metadata={"persona_capital_binding_id": "pcb-valid-alpha"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pool-newline",
                capital_pool_id="pool-real\n",
                metadata={"persona_capital_binding_id": "pcb-valid-alpha"},
            )
        ),
        {
            **_dump_decision_response(
                _make_executed_freeze_decision(
                    decision_id="evd-tenant-newline",
                    capital_pool_id="pool-real",
                    metadata={"persona_capital_binding_id": "pcb-valid-alpha"},
                )
            ),
            "tenant_id": "tenant-alpha\n",
        },
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-meta-tenant-newline",
                capital_pool_id="pool-real",
                metadata={
                    "persona_capital_binding_id": "pcb-valid-alpha",
                    "tenant_id": "tenant-alpha\n",
                },
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pool-member-list",
                capital_pool_id="pool-real",
                metadata={
                    "persona_capital_binding_id": "pcb-valid-alpha",
                    "pool_member": ["persona-real-alpha"],
                },
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pool-member-str",
                capital_pool_id="pool-real",
                metadata={
                    "persona_capital_binding_id": "pcb-valid-alpha",
                    "pool_member": "persona-real-alpha",
                },
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-pool-member-int",
                capital_pool_id="pool-real",
                metadata={
                    "persona_capital_binding_id": "pcb-valid-alpha",
                    "pool_member": 123,
                },
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="evd-legacy-pool-member-list",
                persona_id="persona-legacy",
                capital_pool_id=None,
                metadata={"pool_member": ["persona-legacy"]},
            )
        ),
    ]
    postmortem_negatives = [
        {
            "postmortem_id": "pm-pcb-newline",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-real",
            "persona_capital_binding_id": "pcb-valid-alpha\n",
            "root_cause": "Trailing newline in binding must fail closed.",
        },
        {
            "postmortem_id": "pm-pcb-space",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-real",
            "persona_capital_binding_id": "pcb-valid-alpha ",
            "root_cause": "Trailing space in binding must fail closed.",
        },
        {
            "postmortem_id": "pm-persona-newline",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-real-alpha\n",
            "root_cause": "Control char in postmortem persona_id must fail closed.",
        },
    ]

    source["decisions"] = decision_negatives
    source["postmortems"] = postmortem_negatives
    report = _tick({})
    assert len(report["errors"]) == len(decision_negatives) + len(postmortem_negatives)
    assert report["processed_decisions"] == 0
    assert report["processed_postmortems"] == 0
    assert report["written_decisions"] == []
    assert report["written_postmortems"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []
    assert not any(r.full_url.startswith("http://capital:8092") for r in requests)


def test_capital_binding_whitespace_identifiers_fail_closed_and_corrected_retry_writes_once(
    runtime, monkeypatch
):
    _, _, _, source = runtime
    source["seed_binding"](
        "pcb-other",
        persona_id="owner-other",
        capital_pool_id="pool-A ",
        tenant_id="tenant-alpha",
    )
    source["seed_binding"](
        "pcb-correct",
        persona_id="owner-correct",
        capital_pool_id="pool-A",
        tenant_id="tenant-alpha",
    )

    held = {}
    dec_pool = _dump_decision_response(
        _make_executed_freeze_decision(
            decision_id="dec-pool",
            tenant_id="tenant-alpha",
            capital_pool_id="pool-A",
            metadata={"persona_capital_binding_id": "pcb-other"},
        )
    )
    source["decisions"] = [dec_pool]
    repro_report = _tick(held)
    assert len(repro_report["errors"]) == 1
    assert "dec-pool" in repro_report["errors"][0]
    assert "capital_pool_id" in repro_report["errors"][0]
    assert "whitespace" in repro_report["errors"][0]
    assert repro_report["pending_conflicts"] == []
    assert repro_report["processed_decisions"] == 0
    assert repro_report["written_decisions"] == []
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    cache = {}
    with pytest.raises(bridge_mod.BindingOwnerResolutionError, match="whitespace"):
        bridge_mod.resolve_persona_owner_for_binding(
            "pcb-other",
            capital_api_url="http://capital:8092",
            tenant_id="tenant-alpha",
            capital_pool_id="pool-A",
            cache=cache,
        )
    assert cache == {}

    # Simulated Capital responses with padded binding_id, tenant_id, or persona_id fail before caching.
    simulated_rows = {
        "pcb-padded-binding": {
            "binding_id": "pcb-padded-binding ",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-A",
            "persona_id": "owner-other",
        },
        "pcb-padded-tenant": {
            "binding_id": "pcb-padded-tenant",
            "tenant_id": "tenant-alpha ",
            "capital_pool_id": "pool-A",
            "persona_id": "owner-other",
        },
        "pcb-padded-persona": {
            "binding_id": "pcb-padded-persona",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-A",
            "persona_id": "owner-other ",
        },
    }
    orig_urlopen = urllib.request.urlopen
    with monkeypatch.context() as padded_cap:
        def padded_http(req, timeout=10):
            prefix = "http://capital:8092/api/bindings/"
            if req.full_url.startswith(prefix):
                bid = req.full_url[len(prefix):]
                if bid in simulated_rows:
                    return io.BytesIO(json.dumps(simulated_rows[bid]).encode("utf-8"))
            return orig_urlopen(req, timeout=timeout)

        padded_cap.setattr(urllib.request, "urlopen", padded_http)
        source["decisions"] = [
            _dump_decision_response(
                _make_executed_freeze_decision(
                    decision_id=f"dec-{bid}",
                    tenant_id="tenant-alpha",
                    capital_pool_id="pool-A",
                    metadata={"persona_capital_binding_id": bid},
                )
            )
            for bid in simulated_rows
        ]
        sim_report = _tick(held)
        assert len(sim_report["errors"]) == len(simulated_rows)
        assert all("whitespace" in err for err in sim_report["errors"])
        assert sim_report["pending_conflicts"] == []
        assert sim_report["processed_decisions"] == 0
        assert sim_report["written_decisions"] == []
        assert memory._persona_store().list() == []
        assert memory._store().list() == []

        sim_cache = {}
        with pytest.raises(bridge_mod.BindingOwnerResolutionError, match="whitespace"):
            bridge_mod.resolve_persona_owner_for_binding(
                "pcb-padded-binding",
                capital_api_url="http://capital:8092",
                tenant_id="tenant-alpha",
                capital_pool_id="pool-A",
                cache=sim_cache,
            )
        assert sim_cache == {}

    # Input decision/postmortem leading or trailing whitespace is rejected with zero writes.
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-input-pool-space",
                tenant_id="tenant-alpha",
                capital_pool_id="pool-A ",
                metadata={"persona_capital_binding_id": "pcb-correct"},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-input-persona-space",
                tenant_id="tenant-alpha",
                persona_id="owner-correct ",
                capital_pool_id="pool-A",
                metadata={"persona_capital_binding_id": "pcb-correct"},
            )
        ),
        {
            **_dump_decision_response(
                _make_executed_freeze_decision(
                    decision_id="dec-input-tenant-space",
                    tenant_id="tenant-alpha",
                    capital_pool_id="pool-A",
                    metadata={"persona_capital_binding_id": "pcb-correct"},
                )
            ),
            "tenant_id": "tenant-alpha ",
        },
    ]
    source["postmortems"] = [
        {
            "postmortem_id": "pm-input-pool-space",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "capital_pool_id": "pool-A ",
            "persona_capital_binding_id": "pcb-correct",
            "root_cause": "Trailing space in pool id must fail closed.",
        }
    ]
    input_report = _tick(held)
    assert len(input_report["errors"]) == 4
    assert all("whitespace" in err for err in input_report["errors"])
    assert input_report["processed_decisions"] == 0
    assert input_report["processed_postmortems"] == 0
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    # Correcting the same dec-pool source to pcb-correct delivers once into each store without 409.
    source["postmortems"] = []
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-pool",
                tenant_id="tenant-alpha",
                capital_pool_id="pool-A",
                metadata={"persona_capital_binding_id": "pcb-correct"},
            )
        )
    ]
    ok_report = _tick(held)
    assert ok_report["errors"] == []
    assert ok_report["pending_conflicts"] == []
    assert ok_report["processed_decisions"] == 1
    assert ok_report["written_decisions"] == ["dec-pool"]
    replay_report = _tick(held)
    assert replay_report["errors"] == []
    assert replay_report["written_decisions"] == []
    assert len(memory._persona_store().list()) == 1
    assert len(memory._store().list()) == 1
    assert memory._persona_store().list()[0].source_event_id == "dec-pool"
    assert memory._persona_store().list()[0].persona_id == "owner-correct"
    assert memory._store().list()[0].source_event_id == "dec-pool"
    assert memory._store().list()[0].contributing_persona_ids == ["owner-correct"]


def test_explicit_empty_binding_id_fails_closed_while_legacy_absent_and_409_preserved(runtime):
    mc, _, requests, source = runtime
    source["seed_binding"](
        "pcb-good",
        persona_id="persona-real",
        capital_pool_id="pool-good",
        tenant_id="tenant-alpha",
    )
    source["seed_binding"](
        "pcb-persona-paper-legacy",
        persona_id="persona-owner",
        capital_pool_id="pool-alpha",
        tenant_id="tenant-alpha",
    )

    held = {}
    cap_before = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-retry",
                tenant_id="tenant-alpha",
                persona_id="persona-other",
                capital_pool_id="pool-good",
                metadata={"persona_capital_binding_id": ""},
            )
        ),
        {
            **_dump_decision_response(
                _make_executed_freeze_decision(
                    decision_id="dec-top-empty-pcb",
                    tenant_id="tenant-alpha",
                    persona_id="persona-other",
                    capital_pool_id="pool-good",
                    metadata={},
                )
            ),
            "persona_capital_binding_id": "",
        },
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-meta-whitespace-pcb",
                tenant_id="tenant-alpha",
                persona_id="persona-other",
                capital_pool_id="pool-good",
                metadata={"persona_capital_binding_id": "   "},
            )
        ),
    ]
    source["postmortems"] = [
        {
            "postmortem_id": "pm-empty-pcb",
            "status": "published",
            "tenant_id": "tenant-alpha",
            "persona_id": "persona-other",
            "capital_pool_id": "pool-good",
            "persona_capital_binding_id": "",
            "root_cause": "Explicit empty binding must fail closed.",
        }
    ]
    neg_report = _tick(held)
    cap_after = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    assert cap_after == cap_before
    assert len(neg_report["errors"]) == 4
    assert any("dec-retry" in err and "empty" in err for err in neg_report["errors"])
    assert any("dec-top-empty-pcb" in err and "empty" in err for err in neg_report["errors"])
    assert any("dec-meta-whitespace-pcb" in err and "whitespace" in err for err in neg_report["errors"])
    assert any("pm-empty-pcb" in err and "empty" in err for err in neg_report["errors"])
    assert neg_report["pending_conflicts"] == []
    assert neg_report["processed_decisions"] == 0
    assert neg_report["processed_postmortems"] == 0
    assert memory._persona_store().list() == []
    assert memory._store().list() == []

    # Correcting the same source dec-retry to pcb-good / persona-real delivers once without 409.
    source["postmortems"] = []
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-retry",
                tenant_id="tenant-alpha",
                persona_id="persona-real",
                capital_pool_id="pool-good",
                metadata={"persona_capital_binding_id": "pcb-good"},
            )
        )
    ]
    ok_report = _tick(held)
    assert ok_report["errors"] == []
    assert ok_report["pending_conflicts"] == []
    assert ok_report["processed_decisions"] == 1
    assert ok_report["written_decisions"] == ["dec-retry"]
    replay_report = _tick(held)
    assert replay_report["errors"] == []
    assert replay_report["written_decisions"] == []
    assert len(memory._persona_store().list()) == 1
    assert len(memory._store().list()) == 1
    assert memory._persona_store().list()[0].source_event_id == "dec-retry"
    assert memory._persona_store().list()[0].persona_id == "persona-real"
    assert memory._store().list()[0].contributing_persona_ids == ["persona-real"]

    # Legitimate legacy unprovided binding (absent key or explicit None) keeps direct path (0 Capital GETs).
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-legacy-absent",
                tenant_id="tenant-alpha",
                persona_id="persona-legacy-1",
                capital_pool_id=None,
                metadata={},
            )
        ),
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-legacy-none",
                tenant_id="tenant-alpha",
                persona_id="persona-legacy-2",
                capital_pool_id=None,
                metadata={"persona_capital_binding_id": None},
            )
        ),
    ]
    cap_before_legacy = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    legacy_report = _tick(held)
    cap_after_legacy = sum(1 for r in requests if r.full_url.startswith("http://capital:8092"))
    assert cap_after_legacy == cap_before_legacy
    assert legacy_report["errors"] == []
    assert legacy_report["written_decisions"] == ["dec-legacy-absent", "dec-legacy-none"]
    assert len(memory._persona_store().list()) == 3
    assert len(memory._store().list()) == 3

    # #8875 409 attribution conflict protection remains intact.
    assert _writeback(
        mc, "dec-409-keep", "evolution-svc", "evolution_decision_approved",
        "persona-paper-legacy", ["persona-paper-legacy"],
    ).status_code == 201
    source["decisions"] = [
        _dump_decision_response(
            _make_executed_freeze_decision(
                decision_id="dec-409-keep",
                tenant_id="tenant-alpha",
                capital_pool_id="pool-alpha",
                metadata={"persona_capital_binding_id": "pcb-persona-paper-legacy"},
            )
        )
    ]
    conflict_report = _tick(held)
    assert [p["source_event_id"] for p in conflict_report["pending_conflicts"]] == ["dec-409-keep"]
    assert len(conflict_report["errors"]) == 1
    assert conflict_report["processed_decisions"] == 0
    assert {
        e.source_event_id: e.persona_id for e in memory._persona_store().list()
    }["dec-409-keep"] == "persona-paper-legacy"
    assert {
        e.source_event_id: e.contributing_persona_ids for e in memory._store().list()
    }["dec-409-keep"] == ["persona-paper-legacy"]
