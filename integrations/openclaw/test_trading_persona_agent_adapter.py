"""Adapter route: a trading persona gets its own agent, SOUL, tool profile, memory.

Faked: the `openclaw` CLI runner (agent registry) and the Memory Plane HTTP read.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ADAPTER_DIR = Path(__file__).resolve().parents[2] / "services" / "openclaw-gateway-adapter"
ROOT = Path(__file__).resolve().parents[2]
for entry in (str(ROOT), str(ADAPTER_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import main as adapter_main  # noqa: E402
from integrations.openclaw import persona_agent_sync as sync  # noqa: E402
from services.persona.harness import HarnessVersion, digest  # noqa: E402

SURFACE = {
    "identity_inputs": ["Paper research persona."],
    "guardrails": {"allowed_tools": ["research.read"], "forbidden_solo_actions": ["trial_admission"]},
    "consult_policy": [{"action": "trial_admission", "required_roles": ["risk_persona"]}],
    "tool_guidance": {"research.read": "Read governed research."},
    "skills": [],
    "workflow": {"cadence_seconds": 3600, "steps": ["observe", "orient", "propose"]},
    "cycle_thresholds": {"minimum_evidence_count": 3, "minimum_confidence": 0.8},
    "memory_retrieval_policy": {"scopes": ["own_private"], "max_items": 10, "minimum_confidence": 0.8},
}
HEADERS = {"X-Pantheon-Service-Token": "adapter-secret", "Idempotency-Key": "k-1", "X-Request-Id": "r-1"}


def _persona(pid: str, *, harness: bool = True) -> dict:
    persona = {"persona_id": pid, "name": "青禾", "mandate": "TW equity momentum",
               "strategy_family": "momentum", "lifecycle_state": "paper_owner", "metadata": {}}
    if harness:
        version = HarnessVersion(
            persona_id=pid, version=1, parent_version=None, patch_id=None,
            created_at="2026-11-12T00:00:00Z", created_by="owner",
            content_digest=digest(SURFACE), surface=SURFACE,
        ).model_dump(mode="json")
        persona["metadata"]["persona_harness"] = {"active_version": 1, "versions": [version]}
    return persona


class FakeCli:
    def __init__(self):
        self.agents: list[dict] = []
        self.calls: list[list[str]] = []
        self.top_level_tool_search = None

    def __call__(self, args):
        self.calls.append(list(args))
        out = ""
        if args[:3] == ["openclaw", "agents", "list"]:
            out = json.dumps([{"id": a["id"]} for a in self.agents])
        elif args[:3] == ["openclaw", "agents", "add"]:
            self.agents.append({"id": args[3]})
        elif args[:4] == ["openclaw", "config", "get", "tools.toolSearch"]:
            out = json.dumps(self.top_level_tool_search)
        elif args[:3] == ["openclaw", "config", "get"]:
            out = json.dumps(self.agents)
        elif args[:4] == ["openclaw", "config", "set", "tools.toolSearch"]:
            self.top_level_tool_search = json.loads(args[4])
        elif args[:3] == ["openclaw", "config", "set"]:
            self.agents = json.loads(args[4])
        return subprocess.CompletedProcess(args, 0, out, "")


class _Memory:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.payload


def _hit(pid, memory_id, summary):
    return {"type": "persona", "relevance_score": 0.9,
            "entry": {"memory_id": memory_id, "persona_id": pid, "memory_type": "episodic",
                      "content": {"summary": summary}, "written_at": "2026-11-12T00:00:00Z"}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = (tmp_path / "workspaces").resolve()
    cli = FakeCli()

    def soul_writer(workspace, soul):
        Path(workspace).mkdir(parents=True, exist_ok=True)
        (Path(workspace) / "SOUL.md").write_text(soul, encoding="utf-8")

    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory.test")
    with patch.multiple(adapter_main, _OPENCLAW_AGENT_WORKSPACE_ROOT=root,
                        _OPENCLAW_AGENT_IDEMPOTENCY_DB=tmp_path / "state" / "agents.sqlite3",
                        _ASSISTANT_SERVICE_TOKEN="adapter-secret", _ASSISTANT_SERVICE_AUTH_REQUIRED=True,
                        _gateway_state_agent_runner=cli, _gateway_state_soul_writer=soul_writer):
        yield root, cli, TestClient(adapter_main.app)


def _post(client, root, persona):
    return client.post(
        "/api/openclaw-adapter/agents/persona/ensure", headers=HEADERS,
        json={"persona": persona, "workspace_ref": str(root / persona["persona_id"])},
    )


def test_trading_persona_agent_soul_tools_and_private_memory(env):
    root, cli, client = env
    memory = {"hits": [_hit("persona-a", "mem-own", "own lesson"),
                       _hit("persona-b", "mem-other", "OTHER PRIVATE SECRET")]}
    with patch("integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
               return_value=_Memory(memory)):
        response = _post(client, root, _persona("persona-a"))

    assert response.status_code == 201, response.text
    agent = response.json()["agent"]
    assert agent["agent_id"] == "persona-a" and agent["memory"] == {"status": "materialized"}
    workspace = root / "persona-a"
    soul = (workspace / "SOUL.md").read_text(encoding="utf-8")
    assert "Version: **1**" in soul and "observe" in soul          # active harness rendered
    assert "stage a memory candidate" in soul and "update MEMORY.md" not in soul
    memory_md = (workspace / "MEMORY.md").read_text(encoding="utf-8")
    assert "persona_memory:mem-own" in memory_md                      # source memory id
    assert "OTHER PRIVATE SECRET" not in memory_md and "mem-other" not in memory_md
    # Tool profile persisted into agents.list: read-only + proposal submission only.
    tools = next(a for a in cli.agents if a["id"] == "persona-a")["tools"]
    assert tools["allow"] == [
        "read",
        "persona_proposal_submit",
        "persona_memory_recall",
        "persona_mental_model_read",
        "persona_capability_snapshot",
    ]
    assert tools["exec"]["security"] == "deny"
    assert not any(m in t for t in tools["allow"] for m in ("order", "broker", "capital", "lifecycle"))


def test_missing_harness_is_explicit_not_synthesized_and_memory_failure_degrades(env):
    root, cli, client = env
    with patch("integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
               side_effect=OSError("memory down")):
        response = _post(client, root, _persona("persona-a", harness=False))
    assert response.status_code == 201
    agent = response.json()["agent"]
    assert agent["memory"]["status"] == "degraded" and "memory down" in agent["memory"]["reason"]
    soul = (root / "persona-a" / "SOUL.md").read_text(encoding="utf-8")
    assert "harness_not_initialized" in soul and "Version:" not in soul


def test_rejects_reserved_ids_and_foreign_workspace(env):
    root, _, client = env
    for pid in ("main", "agora-servant-" + "0" * 20, "persona-opinion-x"):
        assert _post(client, root, _persona(pid)).status_code == 422
    foreign = client.post(
        "/api/openclaw-adapter/agents/persona/ensure", headers=HEADERS,
        json={"persona": _persona("persona-a"), "workspace_ref": str(root / "persona-b")},
    )
    assert foreign.status_code == 422


def test_route_requires_service_token(env):
    root, _, client = env
    headers = {k: v for k, v in HEADERS.items() if k != "X-Pantheon-Service-Token"}
    response = client.post("/api/openclaw-adapter/agents/persona/ensure", headers=headers,
                           json={"persona": _persona("persona-a"), "workspace_ref": str(root / "persona-a")})
    assert response.status_code in (401, 403)


def test_on_request_memory_refresh_before_a_cycle_turn_is_private_and_bound(env):
    root, cli, client = env
    (root / "persona-a").mkdir(parents=True)
    cli.agents.append({"id": "persona-a", **adapter_main.persona_agent_runtime_policy()})
    memory = {"hits": [_hit("persona-a", "mem-new", "fresh lesson"), _hit("persona-b", "mem-x", "LEAK")]}
    with patch("integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
               return_value=_Memory(memory)):
        ok = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS,
                         json={"persona_id": "persona-a", "workspace_ref": str(root / "persona-a")})
        foreign = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS,
                              json={"persona_id": "persona-a", "workspace_ref": str(root / "persona-b")})
    assert ok.status_code == 200 and ok.json()["memory"]["hit_count"] == 1
    text = (root / "persona-a" / "MEMORY.md").read_text(encoding="utf-8")
    assert "persona_memory:mem-new" in text and "LEAK" not in text
    assert foreign.status_code == 400


def _ensure_over_http(root, pid):
    response = _post(TestClient(adapter_main.app), root, _persona(pid))
    assert response.status_code == 201, response.text
    agent = response.json()["agent"]
    assert agent["agent_id"] == pid
    assert agent["workspace_ref"] == str(root / pid)
    assert agent["memory"] == {"status": "materialized"}


def _assert_contended_sync(env, monkeypatch, first):
    root, cli, _ = env
    lock_path = root.parent / "registry.lock"
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(lock_path))
    monkeypatch.setenv("PANTHEON_OPENCLAW_GOVERNANCE_METADATA_PATH", str(root.parent / "metadata.json"))
    snapshot = threading.Event()
    resume = threading.Event()
    events = []
    guard = 30

    # HTTP re-enters the registry lock inside sync_persona_agents. Only a
    # different thread can fail a nonblocking acquire on the real RLock.
    lock = sync._registry_thread_lock

    class ObservedLock:
        def __enter__(self):
            if lock.acquire(blocking=False):
                return
            # A separate open must conflict with the first writer's flock too.
            with lock_path.open("rb") as probe, pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            events.append("blocked")
            resume.set()
            if not lock.acquire(timeout=guard):
                raise TimeoutError("registry lock never released")
            events.append("acquired")

        def __exit__(self, *_):
            lock.release()

    def runner(args):
        proc = cli(args)
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            # Ignore the HTTP preflight lookup. Pause after agents add, with
            # the unmodified snapshot that will be written back by this sync.
            rows = json.loads(proc.stdout)
            if not snapshot.is_set() and rows == [{"id": "persona-a"}]:
                events.append("snapshot-a")
                snapshot.set()
                assert resume.wait(guard), "second sync stalled"
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            events.append("write-" + cli.agents[-1]["id"])
        return proc

    def observe_flock(fd, operation):
        # Both outermost calls must actually lock the same filesystem object.
        assert os.path.samestat(os.fstat(fd), lock_path.stat())
        fcntl.flock(fd, operation)
        events.append({fcntl.LOCK_EX: "locked", fcntl.LOCK_UN: "released"}[operation])

    observed_fcntl = SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_UN=fcntl.LOCK_UN, flock=observe_flock)
    with (
        patch.object(sync, "_registry_thread_lock", ObservedLock()),
        patch.object(sync, "fcntl", observed_fcntl),
        patch.object(sync, "_default_runner", runner),
        patch.object(adapter_main, "_gateway_state_agent_runner", runner),
        patch("integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
              side_effect=lambda *a, **kw: _Memory({"hits": []})),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        a = pool.submit(first)
        # A bypass or early failure must also unblock the peer. Only the
        # recorded lock and write order below can establish contention.
        a.add_done_callback(lambda _: snapshot.set())
        try:
            assert snapshot.wait(guard), "first sync never read agents.list"
            b = pool.submit(_ensure_over_http, root, "persona-b")
            b.add_done_callback(lambda _: resume.set())
            a.result(timeout=guard)
            b.result(timeout=guard)
        finally:
            resume.set()

    assert events == [
        "locked", "snapshot-a", "blocked", "write-persona-a", "released",
        "acquired", "locked", "write-persona-b", "released",
    ]
    assert sorted(agent["id"] for agent in cli.agents) == ["persona-a", "persona-b"]
    for pid in ("persona-a", "persona-b"):
        profile = sync.readback_agent_tool_profile(cli, pid)
        assert profile["agent_id"] == pid
        assert profile["tools"]["allow"] == [
            "read",
            "persona_proposal_submit",
            "persona_memory_recall",
            "persona_mental_model_read",
            "persona_capability_snapshot",
        ]
        assert profile["tools"]["exec"]["security"] == "deny"


def test_concurrent_persona_syncs_do_not_lose_each_others_tool_policy(env, monkeypatch):
    _assert_contended_sync(env, monkeypatch, lambda: _ensure_over_http(env[0], "persona-a"))


def test_standalone_cli_reconcile_and_http_ensure_share_one_registry_lock(env, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "cli_sync", ROOT / "scripts" / "openclaw-sync-persona-agents.py")
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    def reconcile():
        persona = {**_persona("persona-a"), "workspace_ref": str(env[0] / "persona-a")}
        report = cli_mod.reconcile([persona])
        assert report["failed"] == []
        assert report["created"] == ["persona-a"]
        assert report["memory_materialized"] == ["persona-a"]

    _assert_contended_sync(env, monkeypatch, reconcile)


def test_servant_ensure_initializes_fresh_nested_ledger_dir_and_replays(env, tmp_path):
    """The shared registry lock must not replace creating the idempotency DB parent."""
    root, cli, client = env
    nested = tmp_path / "fresh" / "nested" / "ledger" / "agents.sqlite3"
    pid = "agora-servant-0123456789abcdefabcd"
    payload = {
        "persona_registry_ref": f"persona:{pid}",
        "workspace_ref": str(root / pid),
        "capability_snapshot": {"allowed_capabilities": ["persona_opinion"],
                                "persona_class": "agora_servant"},
    }
    agent = {"status": "created", "agent_id": pid, "workspace_ref": payload["workspace_ref"]}
    assert not nested.parent.exists()
    with patch.object(adapter_main, "_OPENCLAW_AGENT_IDEMPOTENCY_DB", nested), patch.object(
        adapter_main, "ensure_agora_servant_agent", return_value=agent
    ) as ensure:
        first = client.post("/api/openclaw-adapter/agents/ensure", headers=HEADERS, json=payload)
        replay = client.post("/api/openclaw-adapter/agents/ensure", headers=HEADERS, json=payload)

    assert first.status_code == 201, first.text
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    assert nested.exists()
    ensure.assert_called_once()


def test_research_readonly_ensure_requires_owner_verification_and_denies_memory_materialization(env):
    """research_readonly ensure verifies real Persona owner, stamps least-privilege profile, skips memory, and blocks materialize."""
    from persona_tool_broker import CapabilityCallError

    root, cli, client = env
    ro_persona = {
        "persona_id": "persona-ro-pilot",
        "name": "Pilot RO",
        "mandate": "Read-only capability snapshot pilot",
        "lifecycle_state": "research_only",
        "status": "active",
        "tenant_id": "pantheon-dev",
        "metadata": {
            "research_readonly_enabled": True,
            "execution_authority": "none",
        },
    }

    # 1. Ordinary ensure refuses a research_readonly_enabled persona (fail closed).
    ord_resp = client.post(
        "/api/openclaw-adapter/agents/persona/ensure",
        headers=HEADERS,
        json={"persona": ro_persona, "workspace_ref": str(root / "persona-ro-pilot")},
    )
    assert ord_resp.status_code == 422

    # 2. research_readonly ensure refuses non-opted-in or paper_owner persona.
    bad_paper = {**ro_persona, "lifecycle_state": "paper_owner"}
    assert client.post(
        "/api/openclaw-adapter/agents/persona/ensure",
        headers=HEADERS,
        json={"persona": bad_paper, "workspace_ref": str(root / "persona-ro-pilot"), "profile_scope": "research_readonly"},
    ).status_code == 422

    # 3. research_readonly ensure fails closed when Persona owner denies (404 / advisory_only) or is unavailable.
    def _owner_deny(*_a, **_kw):
        raise CapabilityCallError(404, "persona_http_404")

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_deny):
        denied = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
                "snapshot_id": "cap-ro-v1",
            },
        )
    assert denied.status_code == 400
    assert denied.json()["error_code"] == "AGENT_SYNC_POLICY_DENIED"
    assert not cli.agents

    def _owner_down(*_a, **_kw):
        raise CapabilityCallError(503, "persona_owner_unreachable")

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_down):
        down = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
            },
        )
    assert down.status_code == 503
    assert not cli.agents

    # 3b. Owner payload widening effective_tools with native `read` is refused fail-closed.
    def _owner_with_read(pid, *, tenant_id, run_purpose, snapshot_id=None):
        return {
            "persona_id": pid,
            "status": "allowed",
            "executable": True,
            "run_purpose": "research_readonly",
            "can_mutate_trading_state": False,
            "can_be_assigned": False,
            "can_receive_persona_action": False,
            "snapshot_id": snapshot_id or "cap-ro-v1",
            "effective_tools": ["persona_capability_snapshot", "read"],
            "profile_revision": "persona-research-readonly-profile-v1:owner",
        }

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_with_read):
        read_denied = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
                "snapshot_id": "cap-ro-v1",
            },
        )
    assert read_denied.status_code == 400
    assert read_denied.json()["error_code"] == "AGENT_SYNC_POLICY_DENIED"
    assert not cli.agents

    # 3c. Revoked current authority refuses ensure even when caller supplies a historical snapshot_id;
    #     owner_unavailable payload fails closed 503.
    def _owner_revoked_current(pid, *, tenant_id, run_purpose, snapshot_id=None):
        return {
            "persona_id": pid,
            "status": "downgraded_access",
            "reason": "capability_access_revoked",
            "access_status": "revoked",
            "executable": False,
            "run_purpose": "research_readonly",
            "snapshot_id": snapshot_id or "cap-ro-v1",
            "current_snapshot_id": "cap-ro-revoked",
            "effective_tools": [],
        }

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_revoked_current):
        rev_denied = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
                "snapshot_id": "cap-ro-v1",
            },
        )
    assert rev_denied.status_code == 400
    assert rev_denied.json()["error_code"] == "AGENT_SYNC_POLICY_DENIED"
    assert "capability_access_revoked" in rev_denied.json()["message"]
    assert not cli.agents

    def _owner_unavailable_body(pid, *, tenant_id, run_purpose, snapshot_id=None):
        return {
            "persona_id": pid,
            "status": "owner_unavailable",
            "reason": "capability_owner_unavailable",
            "executable": False,
            "run_purpose": "research_readonly",
            "effective_tools": [],
        }

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_unavailable_body):
        unavail_body = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
                "snapshot_id": "cap-ro-v1",
            },
        )
    assert unavail_body.status_code == 503
    assert not cli.agents

    # 4. Owner-verified research_readonly ensure stamps snapshot-only profile and performs ZERO memory materialization.
    def _owner_ok(pid, *, tenant_id, run_purpose, snapshot_id=None):
        assert pid == "persona-ro-pilot"
        assert tenant_id == "pantheon-dev"
        assert run_purpose == "research_readonly"
        return {
            "persona_id": pid,
            "status": "allowed",
            "executable": True,
            "run_purpose": "research_readonly",
            "can_mutate_trading_state": False,
            "can_be_assigned": False,
            "can_receive_persona_action": False,
            "snapshot_id": snapshot_id or "cap-ro-v1",
            "effective_tools": ["persona_capability_snapshot"],
            "profile_revision": "persona-research-readonly-profile-v1:owner",
        }

    with patch.object(adapter_main._PERSONA_TOOL_BROKER, "_capability_get", side_effect=_owner_ok), patch(
        "integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
        side_effect=AssertionError("memory must never be fetched for research_readonly ensure"),
    ):
        ok = client.post(
            "/api/openclaw-adapter/agents/persona/ensure",
            headers=HEADERS,
            json={
                "persona": ro_persona,
                "workspace_ref": str(root / "persona-ro-pilot"),
                "profile_scope": "research_readonly",
                "snapshot_id": "cap-ro-v1",
            },
        )
    assert ok.status_code == 201, ok.text
    agent = ok.json()["agent"]
    assert agent["profile_scope"] == "research_readonly"
    assert agent["snapshot_id"] == "cap-ro-v1"
    assert agent["memory"] == {"status": "disabled_for_research_readonly"}
    assert agent["tool_profile"]["allow"] == ["persona_capability_snapshot"]
    assert {"read", "persona_proposal_submit", "persona_memory_recall", "persona_mental_model_read", "exec", "write"} <= set(
        agent["tool_profile"]["deny"]
    )
    assert not (root / "persona-ro-pilot" / "MEMORY.md").exists()
    soul = (root / "persona-ro-pilot" / "SOUL.md").read_text(encoding="utf-8")
    assert "research_readonly" in soul and "MEMORY.md" not in soul

    # 5. Direct POST /agents/persona/memory/materialize is refused for a research_readonly agent.
    ro_entry = next(a for a in cli.agents if a["id"] == "persona-ro-pilot")
    with patch.object(adapter_main, "_persona_agent_registry_lookup", return_value=ro_entry), patch(
        "integrations.openclaw.persona_memory_bridge.urllib.request.urlopen",
        side_effect=AssertionError("memory must never be fetched for research_readonly materialize"),
    ):
        mat = client.post(
            "/api/openclaw-adapter/agents/persona/memory/materialize",
            headers=HEADERS,
            json={"persona_id": "persona-ro-pilot", "workspace_ref": str(root / "persona-ro-pilot")},
        )
    assert mat.status_code == 400
    assert mat.json()["error_code"] == "AGENT_MEMORY_POLICY_DENIED"
    assert not (root / "persona-ro-pilot" / "MEMORY.md").exists()
    assert not (root / "persona-ro-pilot" / "memory" / "context.json").exists()


def test_memory_materialize_requires_positive_ordinary_authority_and_fails_closed(env):
    """Unavailable, missing, readonly, or malformed registry entries fail closed with zero Memory calls/writes."""
    from integrations.openclaw.persona_agent_sync import (
        LEGACY_PERSONA_BROKERED_TOOLS,
        PERSONA_AGENT_TOOL_PROFILE,
        persona_agent_runtime_policy,
        persona_research_readonly_runtime_policy,
    )

    root, _, client = env
    pid = "persona-ro-guard"
    workspace = root / pid
    workspace.mkdir(parents=True)
    body = {"persona_id": pid, "workspace_ref": str(workspace)}
    sentinel_memory = {"hits": [_hit(pid, "mem-sentinel", "PRIVATE_SENTINEL_MUST_NOT_WRITE")]}
    memory_calls: list[str] = []

    def _sentinel_urlopen(request, timeout):
        memory_calls.append(request.full_url)
        return _Memory(sentinel_memory)

    # 1. Registry lookup exception (Codex2 P1 repro) and real CLI runner outage -> 503, zero Memory calls/writes.
    with patch.object(
        adapter_main, "_persona_agent_registry_lookup", side_effect=RuntimeError("registry unavailable")
    ), patch("integrations.openclaw.persona_memory_bridge.urllib.request.urlopen", side_effect=_sentinel_urlopen):
        resp = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS, json=body)
    assert resp.status_code == 503, resp.text
    assert resp.json()["error_code"] == "PERSONA_MEMORY_MATERIALIZATION_FAILED"
    assert memory_calls == []
    assert not (workspace / "MEMORY.md").exists()
    assert not (workspace / "memory" / "context.json").exists()

    def _failing_cli(args):
        return subprocess.CompletedProcess(args, 1, "", "gateway registry unavailable")

    with patch.object(adapter_main, "_gateway_state_agent_runner", _failing_cli), patch(
        "integrations.openclaw.persona_memory_bridge.urllib.request.urlopen", side_effect=_sentinel_urlopen
    ):
        resp = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS, json=body)
    assert resp.status_code == 503, resp.text
    assert resp.json()["error_code"] == "PERSONA_MEMORY_MATERIALIZATION_FAILED"
    assert memory_calls == []
    assert not (workspace / "MEMORY.md").exists()
    assert not (workspace / "memory" / "context.json").exists()

    # 2. research_readonly, missing, mismatched, and malformed/denied profiles -> 400, zero Memory calls/writes.
    ordinary_tools = persona_agent_runtime_policy()["tools"]
    denied_entries = [
        ("research_readonly", {"id": pid, **persona_research_readonly_runtime_policy()}),
        ("unregistered", None),
        ("mismatched_id", {"id": "other-persona", **persona_agent_runtime_policy()}),
        ("missing_tools", {"id": pid}),
        ("non_dict_tools", {"id": pid, "tools": ["read"]}),
        ("non_list_allow", {"id": pid, "tools": {**ordinary_tools, "allow": "read"}}),
        ("non_list_deny", {"id": pid, "tools": {**ordinary_tools, "deny": {"exec": True}}}),
        ("empty_tools", {"id": pid, "tools": {}}),
        (
            "opinion_deny_all",
            {"id": pid, "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}}},
        ),
        (
            "missing_brokered_tools",
            {
                "id": pid,
                "tools": {
                    "allow": ["read"],
                    "deny": list(PERSONA_AGENT_TOOL_PROFILE["deny"]),
                    "exec": {"security": "deny", "ask": "always"},
                },
            },
        ),
        (
            "contradictory_deny_memory_recall",
            {
                "id": pid,
                "tools": {
                    **ordinary_tools,
                    "deny": [*ordinary_tools["deny"], "persona_memory_recall"],
                },
            },
        ),
        (
            "glob_deny_persona_tools",
            {"id": pid, "tools": {**ordinary_tools, "deny": [*ordinary_tools["deny"], "persona_*"]}},
        ),
        (
            "deny_read_without_allow_read",
            {
                "id": pid,
                "tools": {
                    **ordinary_tools,
                    "allow": [t for t in ordinary_tools["allow"] if t != "read"],
                    "deny": [*ordinary_tools["deny"], "read"],
                },
            },
        ),
        (
            "wildcard_deny",
            {"id": pid, "tools": {**ordinary_tools, "deny": [*ordinary_tools["deny"], "*"]}},
        ),
        (
            "exec_not_denied",
            {"id": pid, "tools": {**ordinary_tools, "exec": {"security": "allow"}}},
        ),
    ]
    for label, entry in denied_entries:
        with patch.object(adapter_main, "_persona_agent_registry_lookup", return_value=entry), patch(
            "integrations.openclaw.persona_memory_bridge.urllib.request.urlopen", side_effect=_sentinel_urlopen
        ):
            resp = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS, json=body)
        assert resp.status_code == 400, f"{label}: {resp.status_code} {resp.text}"
        assert resp.json()["error_code"] == "AGENT_MEMORY_POLICY_DENIED", f"{label}: {resp.text}"
        assert memory_calls == [], f"{label} unexpectedly called Memory API"
        assert not (workspace / "MEMORY.md").exists(), f"{label} wrote MEMORY.md"
        assert not (workspace / "memory" / "context.json").exists(), f"{label} wrote memory/context.json"

    # 3. Authorized ordinary v2 and legacy v1 3-tool profiles still succeed.
    legacy_entry = {
        "id": pid,
        "tools": {
            "allow": ["read", *LEGACY_PERSONA_BROKERED_TOOLS],
            "deny": list(PERSONA_AGENT_TOOL_PROFILE["deny"]),
            "exec": {"security": "deny", "ask": "always"},
        },
    }
    for label, entry in (
        ("ordinary_v2", {"id": pid, **persona_agent_runtime_policy()}),
        ("ordinary_legacy_v1", legacy_entry),
    ):
        memory_calls.clear()
        with patch.object(adapter_main, "_persona_agent_registry_lookup", return_value=entry), patch(
            "integrations.openclaw.persona_memory_bridge.urllib.request.urlopen", side_effect=_sentinel_urlopen
        ):
            resp = client.post("/api/openclaw-adapter/agents/persona/memory/materialize", headers=HEADERS, json=body)
        assert resp.status_code == 200, f"{label}: {resp.status_code} {resp.text}"
        assert resp.json()["memory"]["hit_count"] == 1
        assert len(memory_calls) >= 1
        assert "PRIVATE_SENTINEL_MUST_NOT_WRITE" in (workspace / "MEMORY.md").read_text(encoding="utf-8")
        assert (workspace / "memory" / "context.json").exists()


def test_r1_adapter_ensure_activates_v3_and_research_child_rollback_and_http_tool_profile_sync(env, monkeypatch):
    """AC1+AC2: Adapter /agents/persona/ensure activates v3 + research_child by default for cohort,
    rolls back under PANTHEON_PERSONA_NATIVE_V3_ENABLED=false, and exposes HTTP /tool-profile/sync
    whose grants survive subsequent daily ensure."""
    from integrations.openclaw.persona_agent_sync import (
        DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS,
        PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL,
        PERSONA_NATIVE_TOOL_PROFILE_REVISION,
        PERSONA_TOOL_PROFILE_REVISION,
        build_governed_persona_tool_profile,
        research_child_agent_id,
    )

    root, cli, client = env
    monkeypatch.setenv("PANTHEON_OPENCLAW_GOVERNANCE_METADATA_PATH", str(root / "pantheon-agent-governance-metadata.json"))
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", raising=False)

    cohort_pid = DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS[0]
    child_id = research_child_agent_id(cohort_pid)

    # 1. Ordinary daily ensure activates v3 + dedicated read-only research_child automatically.
    cohort_persona = {"persona_id": cohort_pid, "name": "Cohort Persona", "mandate": "TW equity", "tenant_id": "tenant-dev"}
    resp = client.post(
        "/api/openclaw-adapter/agents/persona/ensure",
        headers=HEADERS,
        json={"persona": cohort_persona, "workspace_ref": str(root / cohort_pid)},
    )
    assert resp.status_code in (200, 201), resp.text
    agent_body = resp.json()["agent"]
    assert agent_body["profile_revision"].startswith(f"{PERSONA_NATIVE_TOOL_PROFILE_REVISION}:")
    assert agent_body["research_child_agent_id"] == child_id
    from integrations.openclaw.persona_agent_sync import (
        GOVERNANCE_METADATA_KEYS,
        merge_agent_governance_metadata,
    )

    # Strict schema: governance metadata + toolSearch live in the sidecar, never in agents.list.
    for raw in cli.agents:
        assert not any(k in raw for k in GOVERNANCE_METADATA_KEYS), raw
        assert "toolSearch" not in (raw.get("tools") or {}), raw
    assert cli.top_level_tool_search == {"enabled": True, "mode": "tools"}
    by_id = {a["id"]: merge_agent_governance_metadata(a)[0] for a in cli.agents}
    assert cohort_pid in by_id
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL in by_id[cohort_pid]["tools"]["allow"]
    assert by_id[cohort_pid]["tools"]["toolSearch"] == {"mode": "tools"}
    assert child_id in by_id
    assert by_id[child_id]["profile_scope"] == "research_child"
    assert by_id[child_id]["parent_persona_id"] == cohort_pid
    assert "sessions_spawn" in by_id[child_id]["tools"]["deny"]
    assert "sessions_spawn" not in by_id[child_id]["tools"]["allow"]

    # 2. Rollback via PANTHEON_PERSONA_NATIVE_V3_ENABLED=false reverts to v2 on next ensure.
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    rb = client.post(
        "/api/openclaw-adapter/agents/persona/ensure",
        headers=HEADERS,
        json={"persona": cohort_persona, "workspace_ref": str(root / cohort_pid)},
    )
    assert rb.status_code == 200, rb.text
    assert rb.json()["agent"]["profile_revision"].startswith(f"{PERSONA_TOOL_PROFILE_REVISION}:")
    assert rb.json()["agent"].get("research_child_agent_id") is None
    after_rb = next(a for a in cli.agents if a["id"] == cohort_pid)  # raw: tool lists only
    assert "tool_search" not in after_rb["tools"]["allow"]
    assert PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in after_rb["tools"]["allow"]

    # 3. Hosted HTTP P1-B sync route applies approved grant and survives subsequent daily ensure.
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    granted_pid = "persona-p1b-http-sync"
    granted_persona = {"persona_id": granted_pid, "name": "HTTP Sync Persona", "mandate": "TW equity", "tenant_id": "tenant-dev"}
    granted_profile = build_governed_persona_tool_profile(extra_granted_tools=["market_data_get_snapshot"])
    rev_id = f"ptp-{granted_pid}-r2:1234567890ab"
    grants = {"market_data_get_snapshot": {"governance_decision_id": "toolcap-http-1", "tool_version": "1.0.0"}}
    sync_resp = client.post(
        "/api/openclaw-adapter/agents/persona/tool-profile/sync",
        headers=HEADERS,
        json={
            "persona": granted_persona,
            "tool_profile": granted_profile,
            "expected_revision": rev_id,
            "tenant_id": "tenant-dev",
            "tool_grants": grants,
        },
    )
    assert sync_resp.status_code == 200, sync_resp.text
    sync_receipt = sync_resp.json()["receipt"]
    assert sync_receipt["verified"] is True
    assert sync_receipt["profile_revision"] == rev_id
    assert "market_data_get_snapshot" in sync_receipt["allowed_tools"]

    readback = client.get(f"/api/openclaw-adapter/agents/persona/{granted_pid}/tool-profile", headers=HEADERS)
    assert readback.status_code == 200, readback.text
    assert readback.json()["profile"]["profile_revision"] == rev_id
    assert "market_data_get_snapshot" in readback.json()["profile"]["tools"]["allow"]

    # Subsequent daily ensure MUST NOT wipe the approved P1-B grant!
    ensure_again = client.post(
        "/api/openclaw-adapter/agents/persona/ensure",
        headers=HEADERS,
        json={"persona": granted_persona, "workspace_ref": str(root / granted_pid)},
    )
    assert ensure_again.status_code == 200, ensure_again.text
    assert ensure_again.json()["agent"]["profile_revision"] == rev_id
    gw_entry = merge_agent_governance_metadata(next(a for a in cli.agents if a["id"] == granted_pid))[0]
    assert "market_data_get_snapshot" in gw_entry["tools"]["allow"]
    assert gw_entry["pantheon_tool_grants"] == grants

