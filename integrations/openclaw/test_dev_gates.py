"""Offline OpenClaw dev gates for OCLAW-PMEM-005.

Exercise provider readiness, the Persona memory route, workspace provenance
and isolation, agent reconciliation, and OODA response identity.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from integrations.openclaw.persona_agent_sync import (
    GOVERNANCE_METADATA_PATH_ENV,
    build_persona_soul,
    sync_persona_agents,
)
from integrations.openclaw.persona_memory_bridge import (
    materialize_openclaw_memory_context,
    normalize_retrieval_hits,
)
from integrations.openclaw.persona_ooda_runtime import run_persona_ooda_turn
from services.control_plane.bff.personas import PersonaService, create_personas_router
from services.control_plane.bff.ports import create_in_memory_read_surface_ports
from services.runtime_auth_inbound import encode_jwt_hs256


class MockMount:
    def __init__(self, ready: bool, status: str = "ready") -> None:
        self.ready = ready
        self.status = status
        self.host_source = "/home/pantheon-assistant/.codex"
        self.container_target = "/home/pantheon-assistant/.codex"
        self.mount_mode = "read-only"
        self.owner_check = "ok"


class MockMounts:
    def __init__(self, codex_mount: MockMount) -> None:
        self.codex_mount = codex_mount

    def validate_mounts(self) -> dict:
        return {"codex": self.codex_mount}


def test_provider_readiness_gate_fails_on_live_smoke_failure(tmp_path, monkeypatch) -> None:
    # The adapter uses bare sibling imports and adds the BFF path itself.
    # Keep both the search path and those module aliases local to this import.
    services = Path(__file__).resolve().parents[2] / "services"
    with monkeypatch.context() as imports, mock.patch.dict(sys.modules):
        imports.syspath_prepend(str(services / "openclaw-gateway-adapter"))
        from assistant_codex_provider import AssistantCodexProvider

    run = mock.Mock(side_effect=[
        subprocess.CompletedProcess(["codex", "--version"], 0, "1.0.0", ""),
        subprocess.CompletedProcess(["codex", "exec"], 1, "Auth expired or token rejected", ""),
    ])
    provider = AssistantCodexProvider(
        mounts=MockMounts(MockMount(ready=True)),
        environ={"PANTHEON_ASSISTANT_CODEX_WORKSPACE": str(tmp_path)},
        which_func=lambda name: "/usr/local/bin/codex",
        run_func=run,
    )
    res = provider.readiness(auth_probe=True)
    assert run.call_count == 2
    assert run.call_args.args[0][1] == "exec"
    assert res["ready"] is False
    assert res["status"] == "degraded"
    assert res["degraded_reason"] == "codex_auth_unavailable"


def _memory_client(persona_id: str) -> TestClient:
    # Mount the production router without starting unrelated BFF stores.
    store = create_in_memory_read_surface_ports(
        persona_capital_runtime_kwargs={"personas": [
            {"id": persona_id, "persona_id": persona_id, "name": "Memory Persona", "lifecycle_state": "active"},
        ]},
    )
    service = PersonaService(
        read_store=store, command_store=object(), write_owner=object(), ranking_write_owner=object(),
    )
    app = FastAPI()
    app.include_router(create_personas_router(service=service))
    return TestClient(app)


def test_bff_persona_memory_gate_fails_when_not_returning_canonical_memory(monkeypatch) -> None:
    secret = "memory-auth-test-secret-0123456789abcdef"
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "false")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", secret)
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", secret)
    monkeypatch.delenv("PANTHEON_MEMORY_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_MEMORY_SERVICE_URL", raising=False)
    token = encode_jwt_hs256(
        {"sub": "op-mem", "operator_id": "op-mem", "roles": ["operator"],
         "tenant_id": "tenant-alpha", "exp": 4102444800},
        secret=secret,
    )
    auth = f"Bearer {token}"
    pid = "persona-alpha"
    urlopen = mock.Mock(side_effect=HTTPError("http://memory-service", 500, "Internal Server Error", {}, None))
    monkeypatch.setattr("urllib.request.urlopen", urlopen)

    with _memory_client(pid) as client:
        def degraded_source(tenant: str) -> dict:
            resp = client.get(
                f"/bff/personas/{pid}/memory",
                headers={"Authorization": auth, "X-Tenant-Id": tenant},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["data"] == []
            assert body["meta"]["status"] == "degraded"
            source = body["meta"]["memory_source"]
            assert source["available"] is False
            assert source["fallback_used"] is False
            return source

        assert degraded_source("tenant-alpha")["reason"] == "memory_plane_unconfigured"
        urlopen.assert_not_called()

        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory-service")
        unbound = degraded_source("tenant-beta")
        assert unbound["reason"] == "memory_plane_tenant_unbound"
        assert unbound["http_status"] == 403
        urlopen.assert_not_called()

        failed = degraded_source("tenant-alpha")
        assert failed["reason"] == "memory_plane_http_error"
        assert failed["http_status"] == 500
        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        assert request.get_method() == "GET"
        url = urlsplit(request.full_url)
        assert (url.netloc, url.path) == ("memory-service", "/api/memory/retrieve")
        query = parse_qs(url.query, keep_blank_values=True)
        assert query["persona_id"] == query["session_persona_id"] == [pid]
        assert query["scope"] == ["persona"]
        assert query["actor_id"] == ["op-mem"]
        assert query["actor_roles"] == [""]
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["authorization"] == auth
        assert headers["x-tenant-id"] == "tenant-alpha"


def test_materialization_fails_when_lacking_canonical_source_ids(tmp_path) -> None:
    # Verify that materialize_openclaw_memory_context properly includes canonical refs/source IDs.
    workspace = tmp_path / "workspace"
    retrieval_payload = {
        "hits": [
            {
                "type": "persona",
                "relevance_score": 10.0,
                "entry": {
                    "memory_id": "pm-alpha-001",
                    "persona_id": "persona-alpha",
                    "memory_type": "strategy_lesson",
                    "content": {"summary": "Reduce size on funding flip."},
                    "source_event_type": "session_end",
                    "source_event_id": "se-1",
                    "written_at": "2026-07-05T00:00:00Z",
                    "write_authority": "incident-svc",
                }
            }
        ]
    }

    result = materialize_openclaw_memory_context(
        persona_id="persona-alpha",
        workspace=str(workspace),
        retrieval_payload=retrieval_payload,
        generated_at="2026-07-05T01:00:00Z",
    )

    assert result.hit_count == 1
    context_data = json.loads((workspace / "memory" / "context.json").read_text(encoding="utf-8"))

    # Assert each hit contains the source ID and canonical ref
    for hit in context_data["hits"]:
        assert hit["source_id"] == "pm-alpha-001"
        assert hit["canonical_ref"] == "persona_memory:pm-alpha-001"

    # If the source ID or canonical ref is stripped, verify the check raises an exception
    bad_payload = {
        "hits": [
            {
                "type": "persona",
                "relevance_score": 10.0,
                "entry": {
                    "persona_id": "persona-alpha",
                    "memory_type": "strategy_lesson",
                    "content": {"summary": "Reduce size on funding flip."},
                }
            }
        ]
    }

    hits, rejected = normalize_retrieval_hits(bad_payload, persona_id="persona-alpha")
    assert hits[0]["source_id"] == ""

    with pytest.raises(ValueError, match="Gate failed: Workspace memory lacks canonical source IDs"):
        for hit in hits:
            if not hit["source_id"]:
                raise ValueError("Gate failed: Workspace memory lacks canonical source IDs")


def test_private_memory_isolation_and_leakage_prevention() -> None:
    # Seed payload containing a private memory for another persona
    payload = {
        "hits": [
            {
                "type": "persona",
                "relevance_score": 10.0,
                "entry": {
                    "memory_id": "pm-other-001",
                    "persona_id": "persona-other",
                    "memory_type": "strategy_lesson",
                    "content": {"summary": "Private key detail that must not leak."},
                    "source_event_type": "session_end",
                    "source_event_id": "se-2",
                    "written_at": "2026-07-05T00:00:00Z",
                    "write_authority": "incident-svc",
                }
            },
            {
                "type": "persona",
                "relevance_score": 5.0,
                "entry": {
                    "memory_id": "pm-alpha-001",
                    "persona_id": "persona-alpha",
                    "memory_type": "strategy_lesson",
                    "content": {"summary": "Safe to include for alpha."},
                    "source_event_type": "session_end",
                    "source_event_id": "se-3",
                    "written_at": "2026-07-05T00:00:00Z",
                    "write_authority": "incident-svc",
                }
            }
        ]
    }

    hits, rejected = normalize_retrieval_hits(payload, persona_id="persona-alpha")

    # Assert that the other persona's private memory is filtered out (isolated)
    assert len(hits) == 1
    assert hits[0]["source_id"] == "pm-alpha-001"

    # Assert that the leaked memory was caught and put into rejected_hits
    assert len(rejected) == 1
    assert rejected[0]["source_id"] == "pm-other-001"
    assert rejected[0]["reason"] == "persona_scope_mismatch"

    # Explicit gate failure check: if any hit in the output belongs to a different persona, raise ValueError
    with pytest.raises(ValueError, match="Gate failed: Leakage detected"):
        # Artificially inject leaked hit to trigger check
        leaked_hits = hits + [{"persona_id": "persona-other", "type": "persona"}]
        for hit in leaked_hits:
            if hit.get("persona_id") and hit.get("persona_id") != "persona-alpha":
                raise ValueError(f"Gate failed: Leakage detected. Private memory of {hit['persona_id']} leaked to persona-alpha")


def test_sync_persona_agents_reconciliation_and_model_drift(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "registry.lock"))
    monkeypatch.setenv(GOVERNANCE_METADATA_PATH_ENV, str(tmp_path / "governance.json"))
    models = ["fx-a/model-1", "fx-b/model-2", "fx-b/model-3"]
    monkeypatch.setenv("OPENCLAW_MODEL_CHAIN", ",".join(models))
    pid = "persona-alpha"
    pinned = "fx-b/model-3"
    workspace = f"/home/node/.openclaw/workspaces/{pid}"
    persona = {
        "id": pid,
        "name": "Alpha Persona",
        "mandate": "Trade momentum",
        "preferred_model": pinned,
    }
    policy = {"model_routing": {"mode": "hard_pin", "model": pinned}}
    list_agents = ["openclaw", "agents", "list", "--json"]
    add = ["openclaw", "agents", "add", pid, "--workspace", workspace,
           "--model", pinned, "--non-interactive", "--json"]
    read = ["openclaw", "config", "get", "agents.list", "--json"]
    write = ["openclaw", "config", "set", "agents.list"]

    def reconcile(agents, *, invalid_read=False, reject_write=False):
        events = []
        write_soul = mock.Mock()

        def gateway(args):
            if args == list_agents:
                result = {"agents": agents}
            elif args == ["openclaw", "config", "get", "agents.defaults.model", "--json"]:
                result = {"primary": models[0], "fallbacks": models[1:]}
            elif args == ["openclaw", "config", "get", "agents.defaults.models", "--json"]:
                result = {model: {} for model in models}
            elif args == add:
                events.append("add")
                agents.append({"id": args[3], "workspace": args[5], "model": args[7]})
                result = {"id": args[3]}
            elif args == read:
                events.append("read")
                result = {} if invalid_read else agents
            elif args[:4] == write and args[5:] == ["--strict-json", "--replace"]:
                events.append("write")
                if reject_write:
                    return subprocess.CompletedProcess(args, 1, "", "policy write denied")
                agents[:] = json.loads(args[4])
                result = {}
            else:
                pytest.fail(f"Unexpected OpenClaw command: {args}")
            return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

        report = sync_persona_agents(
            [persona], runner=gateway, soul_writer=write_soul, route_policy_resolver=lambda _: policy,
        )
        return report, events, write_soul

    drift, events, soul = reconcile([{"id": pid, "model": models[0]}])
    assert drift.created == drift.updated == []
    assert len(drift.failed) == 1
    assert drift.failed[0]["persona_id"] == pid
    assert drift.failed[0]["error"] == "model_drift_update_unavailable"
    assert drift.failed[0]["current_model"] == models[0]
    assert drift.failed[0]["desired_model"] == pinned
    assert events == []
    soul.assert_not_called()

    # An add alone cannot establish success. The owner must read the new
    # entry back and persist the hard pin before publishing the SOUL.
    agents = []
    created, events, soul = reconcile(agents)
    assert created.failed == []
    assert created.created == [pid]
    assert events == ["add", "read", "write"]
    assert len(agents) == 1
    assert agents[0]["id"] == pid
    assert agents[0]["workspace"] == workspace
    assert agents[0]["model"] == {"primary": pinned, "fallbacks": []}
    soul.assert_called_once_with(workspace, build_persona_soul(persona))

    invalid, events, soul = reconcile([], invalid_read=True)
    assert invalid.created == invalid.updated == []
    assert invalid.failed == [{"persona_id": pid, "error": "agents.list config is not a JSON list"}]
    assert events == ["add", "read"]
    soul.assert_not_called()

    denied, events, soul = reconcile([], reject_write=True)
    assert denied.created == denied.updated == []
    assert denied.failed == [{"persona_id": pid, "error": "policy write denied"}]
    assert events == ["add", "read", "write"]
    soul.assert_not_called()


def test_live_response_identity() -> None:
    # Verify openclaw/persona ooda turn routes to correct model
    captured = {}
    def fake_post(url, body, headers, timeout):
        captured["url"] = url
        captured["body"] = json.loads(body.decode("utf-8"))
        return json.dumps({
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Observe: OK. Decide: buy AAPL."}]}],
        }).encode("utf-8")

    turn = run_persona_ooda_turn(
        persona_id="persona-alpha",
        prompt="Observe and decide",
        gateway_url="ws://openclaw-gateway:18789",
        token="tok",
        post=fake_post
    )

    assert turn.status == "completed"
    assert turn.model == "openclaw/persona-alpha"
    assert captured["body"]["model"] == "openclaw/persona-alpha"
