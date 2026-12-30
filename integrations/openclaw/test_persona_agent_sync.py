"""Unit tests for persona → OpenClaw agent sync (no live gateway)."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import multiprocessing
import os
import subprocess
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List

import persona_agent_sync as sync
from integrations.openclaw.adapter.agora_servant import (
    AgoraServantAgentSyncError,
    ensure_agora_servant_agent,
)


import pytest as _pytest_chain


@_pytest_chain.fixture(autouse=True)
def _fixture_model_chain(monkeypatch):
    # The chain is a deployment variable; these are only its fixture values.
    monkeypatch.setenv("OPENCLAW_MODEL_CHAIN", "fx-a/model-1,fx-b/model-2,fx-b/model-3")


def _cp(stdout: str = "", returncode: int = 0, stderr: str = "") -> "subprocess.CompletedProcess[str]":
    return subprocess.CompletedProcess(args=["openclaw"], returncode=returncode, stdout=stdout, stderr=stderr)


PERSONA_CRYPTO = {
    "id": "persona-crypto",
    "name": "Crypto Persona",
    "mandate": "systematic_crypto_trading",
    "strategy_family": "momentum",
    "lifecycle_state": "paper_running",
}


def test_soul_is_persona_specific_not_management():
    soul = sync.build_persona_soul(PERSONA_CRYPTO)
    assert "Crypto Persona" in soul and "persona-crypto" in soul
    assert "systematic_crypto_trading" in soul and "momentum" in soul
    # Must NOT be the management assistant; must keep guardrails + Chinese.
    assert "NOT the Management AI" in soul
    assert "Paper unless a live capital binding" in soul
    assert "繁體中文" in soul
    assert "Never invoke `sessions_yield` via `tool_call`" in soul


def test_soul_includes_rich_traits_when_present():
    rich = {
        **PERSONA_CRYPTO,
        "traits": {
            "instruments": ["BTC", "ETH"],
            "risk_appetite": "moderate; max 2% per trade",
            "decision_style": "systematic, signal-driven",
            "time_horizon": "swing (days)",
            "hard_rules": "no leverage > 3x; flat on signal loss",
            "persona_voice": "terse, quantitative",
        },
    }
    soul = sync.build_persona_soul(rich)
    assert "Your trading character" in soul
    assert "BTC, ETH" in soul  # list flattened
    assert "max 2% per trade" in soul
    assert "systematic, signal-driven" in soul
    assert "no leverage > 3x" in soul
    assert "terse, quantitative" in soul


def test_soul_marks_missing_traits_honestly():
    soul = sync.build_persona_soul(PERSONA_CRYPTO)  # no traits
    assert "No detailed traits set yet" in soul
    assert "tell the operator" in soul


def test_traits_read_from_top_level_or_traits_dict():
    # top-level field also works (not only nested traits dict)
    soul = sync.build_persona_soul({**PERSONA_CRYPTO, "instruments": "gold futures (GC)"})
    assert "gold futures (GC)" in soul


def test_desired_spec_routes_and_models():
    spec = sync.desired_agent_spec(PERSONA_CRYPTO)
    assert spec.persona_id == "persona-crypto"
    assert spec.workspace.endswith("/persona-crypto")
    assert spec.model == "fx-a/model-1"  # no preferred_model => default
    assert spec.sync_generation == 1
    # preferred_model honored only if in the runtime profile provider pool
    spec2 = sync.desired_agent_spec({**PERSONA_CRYPTO, "preferred_model": "fx-b/model-3"})
    assert spec2.model == "fx-b/model-3"
    try:
        sync.desired_agent_spec({**PERSONA_CRYPTO, "preferred_model": "bogus/model"})
        assert False, "invalid model ref must fail closed"
    except ValueError as exc:
        assert "unknown_model_ref" in str(exc)


def test_desired_spec_accepts_route_policy_hard_pin():
    spec = sync.desired_agent_spec(
        PERSONA_CRYPTO,
        route_policy={"model_routing": {"mode": "hard_pin", "model": "fx-b/model-3"}},
    )
    assert spec.model == "fx-b/model-3"


def _load_deploy_script():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "openclaw-sync-persona-agents.py"
    spec = importlib.util.spec_from_file_location("openclaw_sync_persona_agents_script", script_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deploy_script_soul_matches_shared_renderer():
    deploy_script = _load_deploy_script()
    assert deploy_script.build_soul(PERSONA_CRYPTO) == sync.build_persona_soul(PERSONA_CRYPTO)
    assert "## Memory" in deploy_script.build_soul(PERSONA_CRYPTO)


def test_deploy_script_materializes_memory_when_configured(monkeypatch, tmp_path):
    deploy_script = _load_deploy_script()
    called: Dict[str, Any] = {}

    class Result:
        def to_dict(self):
            return {"hit_count": 1}

    def fake_materialize(**kwargs):
        called.update(kwargs)
        return Result()

    deploy_script._shared_materialize_memory = fake_materialize
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", "http://memory-service")
    report = {"created": [], "updated": [], "memory_materialized": [], "failed": []}

    deploy_script.record_memory_materialization(report, "persona-crypto", str(tmp_path / "workspace"))

    assert report["memory_materialized"] == ["persona-crypto"]
    assert report["failed"] == []
    assert called["memory_api_url"] == "http://memory-service"
    assert called["persona_id"] == "persona-crypto"
    assert called["workspace"].endswith("workspace")


def test_sync_creates_missing_agent_and_writes_soul():
    calls: List[List[str]] = []
    souls: Dict[str, str] = {}

    def runner(args: List[str]):
        calls.append(args)
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))  # persona-crypto absent
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    def soul_writer(ws: str, soul: str):
        souls[ws] = soul

    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=soul_writer)
    assert report.created == ["persona-crypto"]
    assert report.updated == [] and report.failed == []
    # A real `agents add` was issued with the persona id + its own workspace/model.
    add = next(c for c in calls if c[:3] == ["openclaw", "agents", "add"])
    assert "persona-crypto" in add and "--workspace" in add and "--model" in add
    # SOUL written to the agent's workspace.
    assert any(ws.endswith("/persona-crypto") for ws in souls)
    assert "Crypto Persona" in next(iter(souls.values()))


def test_sync_uses_route_policy_resolver_for_new_agent_model():
    calls: List[List[str]] = []

    def runner(args: List[str]):
        calls.append(args)
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-b/model-3"}]))
        return _cp("{}")

    report = sync.sync_persona_agents(
        [PERSONA_CRYPTO],
        runner=runner,
        soul_writer=lambda ws, s: None,
        route_policy_resolver=lambda persona: {
            "model_routing": {"mode": "hard_pin", "model": "fx-b/model-3"}
        },
    )

    assert report.created == ["persona-crypto"]
    add = next(c for c in calls if c[:3] == ["openclaw", "agents", "add"])
    assert add[add.index("--model") + 1] == "fx-b/model-3"


def test_sync_materializes_memory_after_agent_create():
    calls: List[List[str]] = []
    materialized: List[tuple[str, str, str]] = []

    def runner(args: List[str]):
        calls.append(args)
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    def materializer(workspace: str, persona: Dict[str, Any], spec: sync.PersonaAgentSpec):
        materialized.append((workspace, persona["id"], spec.persona_id))

    report = sync.sync_persona_agents(
        [PERSONA_CRYPTO],
        runner=runner,
        soul_writer=lambda ws, s: None,
        memory_materializer=materializer,
    )

    assert report.created == ["persona-crypto"]
    assert report.memory_materialized == ["persona-crypto"]
    assert materialized == [(sync.PERSONA_WORKSPACE_ROOT + "/persona-crypto", "persona-crypto", "persona-crypto")]


def _gateway(agents: List[Dict[str, Any]], default: Any):
    """Fake Gateway holding agents.list and the default chain; counts agents.list writes."""
    state: Dict[str, Any] = {"agents": agents, "writes": 0}

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"] or args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps(default))
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            state["agents"], state["writes"] = json.loads(args[4]), state["writes"] + 1
        return _cp("null")

    return state, runner


def test_pool_default_agent_follows_a_changed_gateway_primary_once():
    default = {"primary": "fx-a/model-1", "fallbacks": ["fx-b/model-2"]}
    state, runner = _gateway([{"id": "persona-crypto", "model": {"primary": "fx-b/model-3", "fallbacks": []}}], default)
    for _ in range(2):
        report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None)
        assert report.failed == [] and report.updated == ["persona-crypto"]
    assert state["agents"][0]["model"] == default
    assert state["writes"] == 1


def test_pool_default_agent_keeps_its_primary_when_the_gateway_chain_is_unreadable():
    state, runner = _gateway([{"id": "persona-crypto", "model": "fx-b/model-3"}], None)
    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None)
    assert [row["error"] for row in report.failed] == ["model_drift_update_unavailable"]
    assert state["writes"] == 0


def test_sync_confines_tool_search_to_agents_that_allow_it_and_keeps_sidecar_digests(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    v2 = sync.persona_agent_runtime_policy()["tools"]
    v3 = {k: v for k, v in sync.PERSONA_NATIVE_AGENT_TOOL_PROFILE.items() if k != "toolSearch"}
    deny_all = {"allow": [], "deny": ["*"]}
    digest = sync.openclaw_tools_digest(v2)
    sync._write_governance_metadata({"version": 1, "agents": {
        "persona-bound": {"profile_revision": "r1", "openclaw_tools_digest": digest, "tool_search": None},
        "persona-drifted": {"profile_revision": "r1", "openclaw_tools_digest": "0" * 64, "tool_search": None},
    }})
    state, runner = _gateway([
        {"id": "main"}, {"id": "consult-x", "tools": deny_all}, {"id": "persona-v3", "tools": v3},
        {"id": "persona-bound", "tools": v2}, {"id": "persona-drifted", "tools": v2},
        {"id": "persona-crypto", "model": "fx-a/model-1"},
    ], {"primary": "fx-a/model-1", "fallbacks": []})
    for _ in range(2):  # a servant-style sync without a runtime policy confines its own agent too
        assert sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None).failed == []
    assert state["writes"] == 1
    agents = {row["id"]: row for row in state["agents"]}
    controls = list(sync.TOOL_SEARCH_CONTROL_TOOLS)
    assert agents["main"]["tools"] == agents["persona-crypto"]["tools"] == {"deny": controls}
    assert agents["consult-x"]["tools"] == deny_all and agents["persona-v3"]["tools"] == v3
    assert agents["persona-bound"]["tools"] == {**v2, "deny": [*v2["deny"], *controls]}
    # Readers still see the governed profile, so its revision is unchanged; drift is not papered over.
    readback = sync.readback_agent_tool_profile(runner, "persona-bound")
    assert readback["tools"] == v2 and readback["computed_revision"] == sync.persona_tool_profile_revision(v2)
    with _pytest_chain.raises(RuntimeError, match="governance_metadata_digest_mismatch"):
        sync.readback_agent_tool_profile(runner, "persona-drifted")


def test_v3_rollback_switch_also_turns_tool_search_off_for_the_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    pid = sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS[0]
    state, runner = _gateway([{"id": pid, "model": "fx-a/model-1"}], {"primary": "fx-a/model-1", "fallbacks": []})
    for flag, denied in (("true", False), ("false", True)):
        monkeypatch.setenv(sync.ENV_PERSONA_NATIVE_V3_ENABLED, flag)
        report = sync.sync_persona_agents(
            [{**PERSONA_CRYPTO, "id": pid}], runner=runner, soul_writer=lambda ws, s: None,
            runtime_policy=sync.persona_agent_runtime_policy(),
        )
        assert report.failed == []
        assert ("tool_search" in state["agents"][0]["tools"]["deny"]) is denied


def test_sync_records_existing_agent_set_identity_failure():
    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "persona-crypto", "model": "fx-a/model-1"}]}))
        return _cp("", returncode=1, stderr="cannot set identity")

    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None)

    assert report.updated == []
    assert report.failed and report.failed[0]["persona_id"] == "persona-crypto"
    assert "cannot set identity" in report.failed[0]["error"]


def test_sync_updates_existing_agent_idempotently():
    calls: List[List[str]] = []
    souls: Dict[str, str] = {}

    def runner(args: List[str]):
        calls.append(args)
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}, {"id": "persona-crypto"}]}))
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: souls.setdefault(ws, s))
    assert report.updated == ["persona-crypto"] and report.created == []
    # Existing agent => no `agents add`, but a set-identity + SOUL refresh.
    assert not any(c[:3] == ["openclaw", "agents", "add"] for c in calls)
    assert any(c[:3] == ["openclaw", "agents", "set-identity"] for c in calls)
    assert souls  # SOUL refreshed so registry edits propagate


def test_sync_records_failure_without_raising():
    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))
        return _cp("", returncode=1, stderr="boom")

    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None)
    assert report.created == []
    assert report.failed and report.failed[0]["persona_id"] == "persona-crypto"
    assert "boom" in report.failed[0]["error"]


def test_human_list_fallback_parsing():
    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp("- main (default)\n- persona-crypto\n")  # non-JSON human output
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    report = sync.sync_persona_agents([PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None)
    assert report.updated == ["persona-crypto"]  # parsed from human lines => treated as existing


def test_agora_servant_adapter_returns_agent_projection():
    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    result = ensure_agora_servant_agent(PERSONA_CRYPTO, runner=runner, soul_writer=lambda ws, s: None)
    assert result["status"] == "created"
    assert result["agent_id"] == "persona-crypto"
    assert result["model_id"] == "openclaw/persona-crypto"
    assert result["workspace_ref"].endswith("/persona-crypto")


def test_agora_servant_adapter_raises_on_failed_sync():
    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}]}))
        return _cp("", returncode=1, stderr="cannot add")

    try:
        ensure_agora_servant_agent(PERSONA_CRYPTO, runner=runner, soul_writer=lambda ws, s: None)
        assert False, "expected servant sync failure"
    except AgoraServantAgentSyncError as exc:
        assert "cannot add" in str(exc)


def test_desired_spec_propagates_declared_runtime_profile_fallback_models_and_modes():
    default_spec = sync.desired_agent_spec(PERSONA_CRYPTO)
    assert default_spec.model == "fx-a/model-1"
    # claude-cli sonnet blocks every persona tool (no host identity): never a fallback
    assert default_spec.fallback_models == [
        "fx-b/model-2",
        "fx-b/model-3",
    ]
    assert default_spec.routing_mode == "pool_default"
    assert default_spec.model_policy() == {
        "primary": "fx-a/model-1",
        "fallbacks": ["fx-b/model-2", "fx-b/model-3"],
    }

    preferred_spec = sync.desired_agent_spec(
        {**PERSONA_CRYPTO, "preferred_model": "fx-b/model-3"}
    )
    assert preferred_spec.model == "fx-b/model-3"
    assert preferred_spec.fallback_models == [
        "fx-a/model-1",
        "fx-b/model-2",
    ]
    assert preferred_spec.routing_mode == "preferred_pool_model"

    hard_pin_spec = sync.desired_agent_spec(
        PERSONA_CRYPTO,
        route_policy={"mode": "hard_pin", "model": "fx-b/model-3"},
    )
    assert hard_pin_spec.model == "fx-b/model-3"
    assert hard_pin_spec.fallback_models == []
    assert hard_pin_spec.routing_mode == "hard_pin"
    assert hard_pin_spec.model_policy() == {
        "primary": "fx-b/model-3",
        "fallbacks": [],
    }

    fallback_spec = sync.desired_agent_spec(
        PERSONA_CRYPTO,
        route_policy={
            "mode": "fallback",
            "fallback_models": ["fx-b/model-3", "fx-b/model-2"],
        },
    )
    assert fallback_spec.model == "fx-b/model-3"
    assert fallback_spec.fallback_models == ["fx-b/model-2"]
    assert fallback_spec.routing_mode == "fallback"
    assert fallback_spec.model_policy() == {
        "primary": "fx-b/model-3",
        "fallbacks": ["fx-b/model-2"],
    }


def test_sync_persists_and_updates_model_policy_in_agents_list_for_new_and_existing_agents():
    agents_list: List[Dict[str, Any]] = [
        {
            "id": "persona-existing-single-string",
            "model": "fx-a/model-1",
            "workspace": "/home/node/.openclaw/workspaces/persona-existing-single-string",
        }
    ]

    def runner(args: List[str]):
        if args[:4] == ["openclaw", "agents", "list", "--json"]:
            return _cp(json.dumps({"agents": agents_list}))
        if args[:3] == ["openclaw", "agents", "add"]:
            aid = args[3]
            ws = args[args.index("--workspace") + 1]
            mdl = args[args.index("--model") + 1]
            agents_list.append({"id": aid, "workspace": ws, "model": mdl})
            return _cp("{}")
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps(agents_list))
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            agents_list[:] = json.loads(args[4])
            return _cp("ok")
        if args[:3] == ["openclaw", "agents", "set-identity"]:
            if args[3] != "--agent":
                return _cp("", returncode=1, stderr="error: too many arguments for 'set-identity'")
            return _cp("ok")
        return _cp("", returncode=1, stderr=f"unexpected command: {args}")

    existing_persona = {
        "id": "persona-existing-single-string",
        "name": "Existing Servant",
        "mandate": "user_private_agora_servant",
        "strategy_family": "agora_servant",
    }
    report = sync.sync_persona_agents(
        [PERSONA_CRYPTO, existing_persona],
        runner=runner,
        soul_writer=lambda ws, s: None,
    )
    assert report.created == ["persona-crypto"]
    assert report.updated == ["persona-existing-single-string"]
    assert report.failed == []

    by_id = {item["id"]: item for item in agents_list}
    expected_default_policy = {
        "primary": "fx-a/model-1",
        "fallbacks": ["fx-b/model-2", "fx-b/model-3"],
    }
    assert by_id["persona-crypto"]["model"] == expected_default_policy
    assert by_id["persona-existing-single-string"]["model"] == expected_default_policy

    # Update the already-provisioned agent's fallback order while preserving its primary model:
    updated_projection = ensure_agora_servant_agent(
        existing_persona,
        runner=runner,
        soul_writer=lambda ws, s: None,
        route_policy={
            "mode": "fallback",
            "fallback_models": ["fx-a/model-1", "fx-b/model-3"],
        },
    )
    assert updated_projection["status"] == "updated"
    assert updated_projection["model"] == "fx-a/model-1"
    assert updated_projection["fallback_models"] == ["fx-b/model-3"]
    assert updated_projection["routing_mode"] == "fallback"
    assert updated_projection["model_policy"] == {
        "primary": "fx-a/model-1",
        "fallbacks": ["fx-b/model-3"],
    }
    by_id_after = {item["id"]: item for item in agents_list}
    assert by_id_after["persona-existing-single-string"]["model"] == {
        "primary": "fx-a/model-1",
        "fallbacks": ["fx-b/model-3"],
    }


def test_sync_fails_closed_when_config_get_or_set_fails_on_existing_or_new_agent():
    """Negative counterexample regression: public sync must fail closed when
    `openclaw config get agents.list --json` exits non-zero, returns non-list JSON,
    or omits the target agent, rather than reporting `updated: 1 / failed: 0`
    without repairing the fallback array.
    """
    persona = {
        "id": "isolated-source-invariant",
        "name": "Isolated advisory",
    }
    calls: List[List[str]] = []
    souls_written: Dict[str, str] = {}

    def runner_config_get_exit_1(args: List[str]):
        calls.append(args)
        if args[:4] == ["openclaw", "agents", "list", "--json"]:
            return _cp(
                json.dumps(
                    {
                        "agents": [
                            {
                                "id": "isolated-source-invariant",
                                "model": "fx-a/model-1",
                            }
                        ]
                    }
                )
            )
        if args[:3] == ["openclaw", "agents", "set-identity"]:
            if args[3] != "--agent":
                return _cp("", returncode=1, stderr="error: too many arguments for 'set-identity'")
            return _cp("ok")
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp("", returncode=1, stderr="config read failed")
        return _cp("", returncode=1, stderr=f"unexpected command: {args}")

    report = sync.sync_persona_agents(
        [persona],
        runner=runner_config_get_exit_1,
        soul_writer=lambda ws, s: souls_written.__setitem__(ws, s),
    )
    assert report.updated == []
    assert report.created == []
    assert len(report.failed) == 1
    assert report.failed[0]["persona_id"] == "isolated-source-invariant"
    assert "config read failed" in report.failed[0]["error"]
    assert report.to_dict()["counts"] == {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "memory_materialized": 0,
        "failed": 1,
    }
    assert souls_written == {}
    assert not any(c[:4] == ["openclaw", "config", "set", "agents.list"] for c in calls)


def test_sync_refuses_pinned_primary_model_drift_without_config_rewrite_or_set_identity():
    """A primary that comes from a persona route policy is not rewritten on an existing
    agent: `model_drift_update_unavailable`, with no `agents.list` write, `set-identity`
    call or SOUL.md write. Only pool-default personas follow the Gateway default.
    """
    persona = {
        "id": "isolated-source-invariant",
        "name": "Isolated advisory",
    }
    calls: List[List[str]] = []
    config_writes: List[Any] = []
    souls_written: Dict[str, str] = {}

    def runner(args: List[str]):
        calls.append(args)
        if args[:4] == ["openclaw", "agents", "list", "--json"]:
            return _cp(
                json.dumps(
                    {
                        "agents": [
                            {
                                "id": "isolated-source-invariant",
                                "model": "fx-b/model-3",
                            }
                        ]
                    }
                )
            )
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            config_writes.append(json.loads(args[4]))
            return _cp("ok")
        return _cp("{}")

    report = sync.sync_persona_agents(
        [persona],
        runner=runner,
        soul_writer=lambda ws, s: souls_written.__setitem__(ws, s),
        route_policy_resolver=lambda _persona: {"mode": "hard_pin", "model": "fx-a/model-1"},
    )
    assert report.to_dict() == {
        "created": [],
        "updated": [],
        "unchanged": [],
        "memory_materialized": [],
        "failed": [
            {
                "persona_id": "isolated-source-invariant",
                "error": "model_drift_update_unavailable",
                "current_model": "fx-b/model-3",
                "desired_model": "fx-a/model-1",
                "repair_action": "recreate_openclaw_agent_or_add_set_model_support",
            }
        ],
        "counts": {
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "memory_materialized": 0,
            "failed": 1,
        },
    }
    assert config_writes == []
    # Only read-only calls: the agents list plus the gateway chain/registry reads.
    assert calls == [
        ["openclaw", "agents", "list", "--json"],
        ["openclaw", "config", "get", "agents.defaults.model", "--json"],
        ["openclaw", "config", "get", "agents.defaults.models", "--json"],
    ]
    assert souls_written == {}


# --- PERSONA-AGENT-PROVISION-20261112 -------------------------------------------------

def test_soul_stages_memory_candidates_and_never_tells_agent_to_edit_memory_md():
    soul = sync.build_persona_soul(PERSONA_CRYPTO)
    assert "update MEMORY.md" not in soul
    assert "stage a memory candidate" in soul
    assert "Do **not** edit MEMORY.md" in soul
    assert sync.PERSONA_PROPOSAL_TOOL in soul


def test_tool_profile_is_read_only_plus_proposal_and_validator_fails_closed():
    policy = sync.persona_agent_runtime_policy()["tools"]
    assert policy["allow"] == [
        "read",
        sync.PERSONA_PROPOSAL_TOOL,
        sync.PERSONA_MEMORY_RECALL_TOOL,
        sync.PERSONA_MENTAL_MODEL_READ_TOOL,
        sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL,
    ]
    assert "reflect" not in " ".join(policy["allow"])
    for forbidden in ("broker_place_order", "capital_allocate", "lifecycle_promote", "exec"):
        bad = {**policy, "allow": [*policy["allow"], forbidden]}
        try:
            sync.assert_persona_agent_tool_profile(bad)
        except ValueError as exc:
            assert "forbidden_tool" in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"{forbidden} must be refused")
    try:
        sync.assert_persona_agent_tool_profile({**policy, "exec": {"security": "allow"}})
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("exec must stay denied")


def test_tool_profile_requires_each_brokered_tool_and_every_current_deny():
    import pytest

    policy = sync.persona_agent_runtime_policy()["tools"]
    for tool in sync.PERSONA_BROKERED_TOOLS:
        bad = {**policy, "allow": [t for t in policy["allow"] if t != tool]}
        with pytest.raises(ValueError, match="missing"):
            sync.assert_persona_agent_tool_profile(bad)
    with pytest.raises(ValueError, match="missing_deny:web_fetch"):
        sync.assert_persona_agent_tool_profile({**policy, "deny": [d for d in policy["deny"] if d != "web_fetch"]})
    with pytest.raises(ValueError, match="forbidden_tool:persona_reflect"):
        sync.assert_persona_agent_tool_profile({**policy, "allow": [*policy["allow"], "persona_reflect"]})
    with pytest.raises(ValueError, match="duplicate"):
        sync.assert_persona_agent_tool_profile({**policy, "allow": [*policy["allow"], "read"]})


def test_tool_profile_legacy_compatibility_and_deterministic_revision():
    import pytest

    current = sync.persona_agent_runtime_policy()["tools"]
    legacy = {
        **current,
        "allow": [t for t in current["allow"] if t != sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL],
    }
    with pytest.raises(ValueError, match="missing_tool:persona_capability_snapshot"):
        sync.assert_persona_agent_tool_profile(legacy)
    sync.assert_persona_agent_tool_profile(legacy, allow_legacy=True)
    # Legacy mode still rejects forbidden tools, missing denies, and unlocked exec.
    with pytest.raises(ValueError, match="forbidden_tool:broker_place_order"):
        sync.assert_persona_agent_tool_profile(
            {**legacy, "allow": [*legacy["allow"], "broker_place_order"]}, allow_legacy=True
        )
    with pytest.raises(ValueError, match="missing_deny:exec"):
        sync.assert_persona_agent_tool_profile(
            {**legacy, "deny": [d for d in legacy["deny"] if d != "exec"]}, allow_legacy=True
        )
    rev_current = sync.persona_tool_profile_revision(current)
    rev_legacy = sync.persona_tool_profile_revision(legacy)
    assert rev_current.startswith(sync.PERSONA_TOOL_PROFILE_REVISION + ":")
    assert rev_legacy.startswith(sync.LEGACY_PERSONA_TOOL_PROFILE_REVISION + ":")
    assert rev_current != rev_legacy
    assert sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL in sync.build_persona_soul(PERSONA_CRYPTO)


def test_invalid_harness_digest_is_reported_not_rendered():
    persona = {**PERSONA_CRYPTO, "metadata": {"persona_harness": {"active_version": 1, "versions": [{"x": 1}]}}}
    version, reason = sync.active_harness_version(persona)
    assert version is None and reason == "invalid_harness_record"
    assert "invalid_harness_record" in sync.build_persona_soul(persona)


def test_runtime_policy_is_written_to_agents_list_on_create_and_update():
    state: Dict[str, Any] = {"agents": []}

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps([{"id": a["id"]} for a in state["agents"]]))
        if args[:3] == ["openclaw", "agents", "add"]:
            state["agents"].append({"id": args[3]})
            return _cp("{}")
        if args[:3] == ["openclaw", "config", "get"]:
            return _cp(json.dumps(state["agents"]))
        if args[:3] == ["openclaw", "config", "set"]:
            state["agents"] = json.loads(args[4])
            return _cp()
        return _cp()

    policy = sync.persona_agent_runtime_policy()
    for expected in ("created", "updated"):
        report = sync.sync_persona_agents(
            [PERSONA_CRYPTO], runner=runner, soul_writer=lambda ws, s: None, runtime_policy=policy,
        )
        assert getattr(report, expected) == ["persona-crypto"]
        assert state["agents"][0]["tools"] == sync.deny_tool_search_controls(policy["tools"])


def test_deploy_script_delegates_to_library_and_backfills_selected_personas(monkeypatch, capsys, tmp_path):
    script = _load_deploy_script()
    seen: Dict[str, Any] = {}

    def fake_sync(personas, **kwargs):
        seen["ids"] = [p["id"] for p in personas]
        seen["policy"] = kwargs["runtime_policy"]
        report = sync.SyncReport(created=[p["id"] for p in personas])
        return report

    monkeypatch.setattr(script, "_shared_sync", fake_sync)
    personas = tmp_path / "p.json"
    personas.write_text(json.dumps([
        {**PERSONA_CRYPTO, "id": "persona-a"}, {**PERSONA_CRYPTO, "id": "persona-b"},
        {**PERSONA_CRYPTO, "id": "persona-c"}, {**PERSONA_CRYPTO, "id": "other"},
    ]))
    monkeypatch.setattr("sys.argv", ["x", "--personas-file", str(personas),
                                     "--persona-id", "persona-a", "--persona-id", "persona-b",
                                     "--persona-id", "persona-c"])
    assert script.main() == 0
    assert seen["ids"] == ["persona-a", "persona-b", "persona-c"]
    assert seen["policy"]["tools"]["allow"] == sync.PERSONA_AGENT_TOOL_PROFILE["allow"]
    assert json.loads(capsys.readouterr().out)["counts"]["created"] == 3


def test_deploy_script_fails_closed_without_shared_library(monkeypatch):
    script = _load_deploy_script()
    monkeypatch.setattr(script, "_shared_sync", None)
    report = script.reconcile([PERSONA_CRYPTO])
    assert report["failed"][0]["error"] == "shared_reconciler_unavailable"
    monkeypatch.setattr(script, "_shared_build_soul", None)
    try:
        script.build_soul(PERSONA_CRYPTO)
    except RuntimeError as exc:
        assert "shared_soul_renderer_unavailable" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("no second renderer is permitted")


# --- shared registry lock: cross-process permission boundary ---------------

def _deny_registry_writes(monkeypatch, lock):
    # Even a privileged test runner must exercise the read-only open fallback.
    real_open = os.open

    def open_file(path, flags, *args, **kwargs):
        if path == str(lock) and flags & os.O_ACCMODE != os.O_RDONLY:
            raise PermissionError(path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_file)


def _registry_lock_child(lock, events):
    real_flock = fcntl.flock

    def observe_flock(fd, operation):
        if operation == fcntl.LOCK_EX:
            # Probe the descriptor chosen by the real reconciler, then let
            # its blocking flock run on that same descriptor.
            info = os.fstat(fd)
            assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
            try:
                real_flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                outcome = "contended"
            else:
                outcome = "acquired early"
            events.send((outcome, info.st_dev, info.st_ino))
        return real_flock(fd, operation)

    with events, _pytest_chain.MonkeyPatch.context() as patch:
        _deny_registry_writes(patch, lock)
        patch.setattr(fcntl, "flock", observe_flock)
        with sync.agent_registry_lock():
            events.send("entered")
            # Keep holding the lock for the parent's reverse probe.
            events.recv()


def test_registry_lock_read_only_existing_file_still_shared_across_processes(tmp_path, monkeypatch):
    lock = tmp_path / "state" / "lock"
    lock.parent.mkdir()
    lock.write_bytes(b"")
    lock.chmod(0o444)
    original = lock.stat()
    other_tmp = tmp_path / "gateway-tmp"
    other_tmp.mkdir()
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(lock))
    _deny_registry_writes(monkeypatch, lock)

    # Spawn a fresh interpreter so the child cannot inherit the held lock.
    ctx = multiprocessing.get_context("spawn")
    parent, worker = ctx.Pipe()
    child = ctx.Process(target=_registry_lock_child, args=(lock, worker))
    deadline = monotonic() + 20  # One hang guard for the entire exchange.

    def next_event():
        if not parent.poll(max(0, deadline - monotonic())):
            _pytest_chain.fail("registry lock child stalled")
        return parent.recv()

    with parent, worker:
        try:
            with sync.agent_registry_lock():
                with monkeypatch.context() as env:
                    env.setenv("TMPDIR", str(other_tmp))
                    child.start()
                worker.close()
                assert next_event() == ("contended", original.st_dev, original.st_ino)
            assert next_event() == "entered"
            with lock.open("rb") as probe:
                assert os.path.samestat(original, os.fstat(probe.fileno()))
                with _pytest_chain.raises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            parent.send("checked")
            child.join(timeout=max(0, deadline - monotonic()))
            assert child.exitcode == 0
        finally:
            if child.is_alive():
                child.kill()
                child.join()
    assert not (other_tmp / ".pantheon-agent-registry.lock").exists()


def test_registry_lock_unavailable_fails_closed_without_tmp_fallback(tmp_path, monkeypatch):
    import pytest

    blocker = tmp_path / "file"
    blocker.write_text("x")
    lock = blocker / "sub" / "lock"  # parent is a file -> cannot create
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", "")
    monkeypatch.setattr(sync, "PERSONA_WORKSPACE_ROOT", str(blocker / "sub" / "workspaces"))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    with pytest.raises(OSError):
        with sync.agent_registry_lock():
            pass
    assert not (tmp_path / ".pantheon-agent-registry.lock").exists()


def test_sync_follows_gateway_default_chain_and_registry_at_sync_time():
    """Persona fallbacks copy the gateway default chain; pins check gateway-registered models."""
    gateway_model = {"primary": "gw-a/one", "fallbacks": ["gw-b/two", "gw-c/cli"]}
    gateway_models = {
        "gw-a/one": {"agentRuntime": {"id": "openclaw"}},
        "gw-b/two": {"agentRuntime": {"id": "openclaw"}},
        "gw-c/cli": {"agentRuntime": {"id": "gw-cli"}},
    }
    writes: List[List[str]] = []

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "gw-a/one"}]))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps(gateway_model))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return _cp(json.dumps(gateway_models))
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "gw-a/one"}]))
        writes.append(args)
        return _cp("{}")

    report = sync.sync_persona_agents(
        [PERSONA_CRYPTO], runner=runner, soul_writer=lambda *_: None
    )
    assert not report.failed, report.failed
    written = json.loads(next(a for a in writes if a[:4] == ["openclaw", "config", "set", "agents.list"])[4])
    persona = next(a for a in written if a["id"] == "persona-crypto")
    # CLI-runtime ref never lands in a persona fallback list.
    assert persona["model"] == {"primary": "gw-a/one", "fallbacks": ["gw-b/two"]}


def test_research_readonly_tool_profile_validator_revision_and_soul():
    """Bounded research_readonly profile allows only capability_snapshot and denies native read plus all writes/proposals/memory."""
    import pytest

    policy = sync.persona_research_readonly_runtime_policy()
    tools = policy["tools"]
    assert tools["allow"] == [sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL]
    assert {
        "read",
        sync.PERSONA_PROPOSAL_TOOL,
        sync.PERSONA_MEMORY_RECALL_TOOL,
        sync.PERSONA_MENTAL_MODEL_READ_TOOL,
        "exec",
        "process",
        "write",
        "edit",
        "apply_patch",
        "browser",
        "web_fetch",
        "web_search",
    } <= set(tools["deny"])
    assert tools["exec"]["security"] == "deny"

    rev = sync.persona_tool_profile_revision(tools)
    assert rev.startswith(f"{sync.PERSONA_RESEARCH_READONLY_PROFILE_REVISION}:")
    assert sync.persona_tool_profile_revision(sync.PERSONA_AGENT_TOOL_PROFILE).startswith(
        f"{sync.PERSONA_TOOL_PROFILE_REVISION}:"
    )

    # Ordinary validator still rejects research_readonly profile (separation preserved).
    with pytest.raises(ValueError, match="persona_agent_tool_profile_missing_tool"):
        sync.assert_persona_agent_tool_profile(tools)
    # Research-readonly validator rejects ordinary profile, native read, missing denies, forbidden tools, or missing exec deny.
    with pytest.raises(ValueError, match="persona_research_readonly_tool_profile_forbidden_tool"):
        sync.assert_persona_research_readonly_tool_profile(sync.PERSONA_AGENT_TOOL_PROFILE)
    with pytest.raises(ValueError, match="persona_research_readonly_tool_profile_forbidden_tool:read"):
        sync.assert_persona_research_readonly_tool_profile(
            {**tools, "allow": ["read", sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL]}
        )
    with pytest.raises(ValueError, match="persona_research_readonly_tool_profile_missing_deny:read"):
        sync.assert_persona_research_readonly_tool_profile(
            {**tools, "deny": [d for d in tools["deny"] if d != "read"]}
        )
    for bad in (
        {**tools, "allow": []},
        {**tools, "allow": [sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL, sync.PERSONA_MEMORY_RECALL_TOOL]},
        {**tools, "deny": [d for d in tools["deny"] if d != sync.PERSONA_PROPOSAL_TOOL]},
        {**tools, "deny": [d for d in tools["deny"] if d != sync.PERSONA_MEMORY_RECALL_TOOL]},
        {**tools, "exec": {"security": "allow"}},
    ):
        with pytest.raises(ValueError):
            sync.assert_persona_research_readonly_tool_profile(bad)

    spec = sync.desired_agent_spec(
        {
            "persona_id": "persona-pilot-ro",
            "name": "Pilot RO",
            "mandate": "Bounded read-only capability acceptance",
            "lifecycle_state": "research_only",
            "tenant_id": "pantheon-dev",
            "metadata": {"research_readonly_enabled": True, "execution_authority": "none"},
        },
        profile_scope="research_readonly",
    )
    assert "research_readonly" in spec.soul
    assert sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL in spec.soul
    assert "MEMORY.md" not in spec.soul
    assert "NO native filesystem `read`" in spec.soul
    assert "NO proposal submission" in spec.soul


def test_p0c_native_tool_search_and_research_child_profiles_and_soul():
    import pytest
    # 1. Versioned v3 ordinary native profile includes P0-A verified embedded search & subagent tools.
    native_policy = sync.persona_agent_runtime_policy(enable_native_search_and_subagent=True)
    native_tools = native_policy["tools"]
    assert set(sync.NATIVE_TOOL_SEARCH_TOOLS) <= set(native_tools["allow"])
    assert set(sync.NATIVE_SUBAGENT_TOOLS) <= set(native_tools["allow"])
    assert native_tools["toolSearch"] == {"mode": "tools"}
    assert native_tools["exec"]["security"] == "deny"
    assert sync.persona_tool_profile_revision(native_tools).startswith(
        f"{sync.PERSONA_NATIVE_TOOL_PROFILE_REVISION}:"
    )
    sync.assert_persona_agent_tool_profile(native_tools, allow_native=True)
    with pytest.raises(ValueError, match="persona_agent_tool_profile_forbidden_tool"):
        sync.assert_persona_agent_tool_profile(native_tools, allow_native=False)
    with pytest.raises(ValueError, match="persona_agent_tool_profile_invalid_tool_search_mode"):
        sync.assert_persona_agent_tool_profile({**native_tools, "toolSearch": {"mode": "code"}})

    # 2. Approved read-only research child profile: snapshot + read-only search only, depth-1 lock.
    child_policy = sync.persona_research_child_runtime_policy()
    child_tools = child_policy["tools"]
    assert set(child_tools["allow"]) == {
        sync.PERSONA_CAPABILITY_SNAPSHOT_TOOL,
        *sync.NATIVE_TOOL_SEARCH_TOOLS,
    }
    assert {
        "read",
        "exec",
        "write",
        sync.PERSONA_PROPOSAL_TOOL,
        sync.PERSONA_MEMORY_RECALL_TOOL,
        sync.PERSONA_MENTAL_MODEL_READ_TOOL,
        *sync.NATIVE_SUBAGENT_TOOLS,
    } <= set(child_tools["deny"])
    assert sync.persona_tool_profile_revision(child_tools).startswith(
        f"{sync.PERSONA_RESEARCH_CHILD_PROFILE_REVISION}:"
    )
    sync.assert_persona_research_child_tool_profile(child_tools)
    for bad_child in (
        {**child_tools, "allow": [*child_tools["allow"], "sessions_spawn"]},
        {**child_tools, "allow": [*child_tools["allow"], "read"]},
        {**child_tools, "allow": [*child_tools["allow"], sync.PERSONA_PROPOSAL_TOOL]},
        {**child_tools, "deny": [d for d in child_tools["deny"] if d != "sessions_spawn"]},
        {**child_tools, "exec": {"security": "allow"}},
    ):
        with pytest.raises(ValueError):
            sync.assert_persona_research_child_tool_profile(bad_child)

    # 3. Dedicated read-only child workspace & SOUL vs ordinary SOUL guidance.
    child_spec = sync.desired_agent_spec(
        {
            "persona_id": "persona-research-child-alpha",
            "name": "Alpha Research Child",
            "mandate": "Bounded diagnostic read-only research",
            "tenant_id": "tenant-alpha",
        },
        profile_scope="research_child",
    )
    assert child_spec.workspace == f"{sync.PERSONA_WORKSPACE_ROOT}/research-child/persona-research-child-alpha"
    assert "profile_scope=research_child" in child_spec.soul
    assert "NO nested `sessions_spawn`/`sessions_yield`" in child_spec.soul
    assert "NO proposal submission" in child_spec.soul

    ordinary_soul = sync.build_persona_soul({"persona_id": "persona-alpha", "name": "Alpha", "mandate": "M"})
    assert "tool_search" in ordinary_soul and "sessions_spawn" in ordinary_soul and "announce" in ordinary_soul


def _merged_agents(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out = {}
    for agent in state["agents"]:
        merged, drift = sync.merge_agent_governance_metadata(agent)
        assert drift is None, drift
        out[agent["id"]] = merged
    return out


def test_p1b_governed_tool_profile_sync_and_verified_readback(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))

    # Forbidden tools are always rejected before sync.
    for bad in ("exec", "shell_cmd", "place_order", "runtime_binding_write", "admin_secret"):
        with pytest.raises(ValueError, match="persona_agent_tool_profile_forbidden_tool"):
            sync.build_governed_persona_tool_profile(extra_granted_tools=[bad])

    profile = sync.build_governed_persona_tool_profile(extra_granted_tools=["tool_search", "tool_describe"])
    assert "tool_search" in profile["allow"]
    assert "tool_describe" in profile["allow"]
    assert profile["toolSearch"] == {"mode": "tools"}
    assert profile["exec"]["security"] == "deny"

    state: Dict[str, Any] = {
        "agents": [{"id": "main"}, {"id": "persona-crypto", "model": "gw-a/one"}],
        "tamper_readback": False,
        "fail_set": False,
    }
    gateway_model = {"primary": "gw-a/one", "fallbacks": ["gw-b/two"]}
    gateway_models = {
        "gw-a/one": {"agentRuntime": {"id": "openclaw"}},
        "gw-b/two": {"agentRuntime": {"id": "openclaw"}},
    }

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps(gateway_model))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return _cp(json.dumps(gateway_models))
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            agents = json.loads(json.dumps(state["agents"]))
            if state["tamper_readback"]:
                for entry in agents:
                    if entry.get("id") == "persona-crypto":
                        entry["tools"]["deny"] = list(entry["tools"]["deny"]) + ["oob_drift"]
            return _cp(json.dumps(agents))
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            if state["fail_set"]:
                return subprocess.CompletedProcess(args, 1, "", "gateway timeout")
            state["agents"] = json.loads(args[4])
            return _cp("{}")
        return _cp("{}")

    rev_id = "ptp-persona-crypto-r2:abcdef123456"
    grants = {"tool_search": {"governance_decision_id": "toolcap-1", "tool_version": "2026.7.1"}}
    receipt = sync.sync_and_verify_persona_tool_profile(
        PERSONA_CRYPTO,
        tool_profile=profile,
        expected_revision=rev_id,
        tenant_id="tenant-alpha",
        tool_grants=grants,
        runner=runner,
        soul_writer=lambda *_: None,
    )
    assert receipt["verified"] is True
    assert receipt["profile_revision"] == rev_id
    assert receipt["tenant_id"] == "tenant-alpha"
    assert receipt["config_digest"] == sync.persona_tool_profile_config_digest(profile)
    assert "tool_search" in receipt["allowed_tools"]
    assert receipt["pantheon_tool_grants"] == grants

    # Readback mismatch fails closed.
    state["tamper_readback"] = True
    with pytest.raises(RuntimeError, match="governance_metadata_digest_mismatch"):
        sync.sync_and_verify_persona_tool_profile(
            PERSONA_CRYPTO,
            tool_profile=profile,
            expected_revision=rev_id,
            tenant_id="tenant-alpha",
            tool_grants=grants,
            runner=runner,
            soul_writer=lambda *_: None,
        )

    # Gateway write failure fails closed.
    state["tamper_readback"] = False
    state["fail_set"] = True
    profile_v3 = sync.build_governed_persona_tool_profile(extra_granted_tools=["tool_search", "tool_describe", "tool_call"])
    with pytest.raises(RuntimeError, match="gateway_sync_failed"):
        sync.sync_and_verify_persona_tool_profile(
            PERSONA_CRYPTO,
            tool_profile=profile_v3,
            expected_revision="ptp-persona-crypto-r3:fedcba654321",
            tenant_id="tenant-alpha",
            tool_grants=grants,
            runner=runner,
            soul_writer=lambda *_: None,
        )


def test_r1_p0c_default_v3_activation_for_dev_cohort_rollback_and_p1b_grant_preservation(tmp_path, monkeypatch):
    """AC1+AC2: Dev cohort activates v3 by default, rolls back via single flag, and daily ensure preserves P1-B grants."""
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", raising=False)

    state: Dict[str, Any] = {"agents": [{"id": "main"}]}
    gateway_model = {"primary": "gw-a/one", "fallbacks": ["gw-b/two"]}
    gateway_models = {
        "gw-a/one": {"agentRuntime": {"id": "openclaw"}},
        "gw-b/two": {"agentRuntime": {"id": "openclaw"}},
    }

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:3] == ["openclaw", "agents", "add"]:
            aid = args[3]
            if not any(a.get("id") == aid for a in state["agents"]):
                state["agents"].append({"id": aid, "model": "gw-a/one"})
            return _cp("{}")
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps(gateway_model))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return _cp(json.dumps(gateway_models))
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            state["agents"] = json.loads(args[4])
            return _cp("{}")
        return _cp("{}")

    cohort_personas = [
        {"persona_id": pid, "name": f"Cohort {i}", "mandate": "TW equity"}
        for i, pid in enumerate(sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS, 1)
    ]
    non_cohort = {"persona_id": "persona-other-v2", "name": "Other", "mandate": "TW equity"}

    # 1. Default activation (no env flags): all 3 dev cohort personas get v3 + read_action_evidence_segment; non-cohort stays v2.
    report = sync.sync_persona_agents(
        [*cohort_personas, non_cohort],
        runner=runner,
        soul_writer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy(),
    )
    assert not report.failed, report.failed
    by_id = _merged_agents(state)
    for pid in sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS:
        entry = by_id[pid]
        assert "profile_revision" not in next(a for a in state["agents"] if a["id"] == pid)
        assert "toolSearch" not in next(a for a in state["agents"] if a["id"] == pid)["tools"]
        assert entry["profile_revision"].startswith(f"{sync.PERSONA_NATIVE_TOOL_PROFILE_REVISION}:")
        assert set(sync.NATIVE_TOOL_SEARCH_TOOLS) <= set(entry["tools"]["allow"])
        assert set(sync.NATIVE_SUBAGENT_TOOLS) <= set(entry["tools"]["allow"])
        assert sync.PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL in entry["tools"]["allow"]
        assert entry["tools"]["toolSearch"] == {"mode": "tools"}
    assert by_id["persona-other-v2"]["profile_revision"].startswith(f"{sync.PERSONA_TOOL_PROFILE_REVISION}:")
    assert "tool_search" not in by_id["persona-other-v2"]["tools"]["allow"]

    # 2. Single rollback switch reverts cohort back to v2 at next ensure.
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    rb_report = sync.sync_persona_agents(
        cohort_personas,
        runner=runner,
        soul_writer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy(),
    )
    assert not rb_report.failed, rb_report.failed
    by_id_rb = _merged_agents(state)
    for pid in sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS:
        entry = by_id_rb[pid]
        assert entry["profile_revision"].startswith(f"{sync.PERSONA_TOOL_PROFILE_REVISION}:")
        assert "tool_search" not in entry["tools"]["allow"]
        assert sync.PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in entry["tools"]["allow"]
        assert "toolSearch" not in entry["tools"]

    # 3. AC2: P1-B grant synced to Gateway MUST survive subsequent ordinary daily ensure!
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    granted_profile = sync.build_governed_persona_tool_profile(extra_granted_tools=["market_data_get_snapshot"])
    rev_id = "ptp-persona-other-v2-r2:112233445566"
    grants = {"market_data_get_snapshot": {"governance_decision_id": "toolcap-md-1", "tool_version": "1.0.0"}}
    receipt = sync.sync_and_verify_persona_tool_profile(
        non_cohort,
        tool_profile=granted_profile,
        expected_revision=rev_id,
        tenant_id="tenant-alpha",
        tool_grants=grants,
        runner=runner,
        soul_writer=lambda *_: None,
    )
    assert receipt["verified"] is True
    # Run ordinary daily ensure (exact call made by adapter /agents/persona/ensure before every turn).
    ensure_report = sync.sync_persona_agents(
        [non_cohort],
        runner=runner,
        soul_writer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy(),
    )
    assert not ensure_report.failed, ensure_report.failed
    after_ensure = _merged_agents(state)["persona-other-v2"]
    assert "market_data_get_snapshot" in after_ensure["tools"]["allow"]
    assert "sessions_spawn" not in after_ensure["tools"]["allow"]
    assert "tool_search" not in after_ensure["tools"]["allow"]
    assert after_ensure["profile_revision"] == rev_id
    assert after_ensure["pantheon_tool_grants"] == grants

    # 3b. Single native grant (tool_search only) on a v2 persona MUST preserve tool_search WITHOUT widening to sessions_spawn!
    single_native_profile = sync.build_governed_persona_tool_profile(extra_granted_tools=["tool_search"])
    rev_single = "ptp-persona-other-v2-r2b:223344556677"
    grants_single = {"tool_search": {"governance_decision_id": "toolcap-ts-1", "tool_version": "2026.7.1"}}
    sync.sync_and_verify_persona_tool_profile(
        non_cohort,
        tool_profile=single_native_profile,
        expected_revision=rev_single,
        tenant_id="tenant-alpha",
        tool_grants=grants_single,
        runner=runner,
        soul_writer=lambda *_: None,
    )
    non_cohort_with_state = {
        **non_cohort,
        "metadata": {
            "tool_profile_state": {
                "active_revision": rev_single,
                "revisions": [
                    {"revision_id": "persona-tool-profile-v2:base", "revision_number": 1, "state": "superseded", "allowed_tools": list(sync.PERSONA_AGENT_TOOL_PROFILE["allow"]), "active_grants": {}},
                    {"revision_id": rev_single, "revision_number": 2, "state": "effective", "allowed_tools": [*sync.PERSONA_AGENT_TOOL_PROFILE["allow"], "tool_search"], "active_grants": grants_single},
                ],
                "revoked_decisions": {},
            }
        },
    }
    sync.sync_persona_agents(
        [non_cohort_with_state],
        runner=runner,
        soul_writer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy(),
    )
    after_single = _merged_agents(state)["persona-other-v2"]
    assert "tool_search" in after_single["tools"]["allow"]
    assert "sessions_spawn" not in after_single["tools"]["allow"]
    assert "tool_call" not in after_single["tools"]["allow"]
    assert sync.PERSONA_ACTION_EVIDENCE_SEGMENT_TOOL not in after_single["tools"]["allow"]
    assert after_single["profile_revision"] == rev_single

    # 4. Authoritative P1-B revocation sync (explicit empty grants + new revision) removes the grant cleanly.
    revoked_profile = sync.build_governed_persona_tool_profile(extra_granted_tools=[])
    rev_revoked = "ptp-persona-other-v2-r3:aabbccddeeff"
    rev_receipt = sync.sync_and_verify_persona_tool_profile(
        non_cohort,
        tool_profile=revoked_profile,
        expected_revision=rev_revoked,
        tenant_id="tenant-alpha",
        tool_grants={},
        runner=runner,
        soul_writer=lambda *_: None,
    )
    assert rev_receipt["verified"] is True
    after_revoke = _merged_agents(state)["persona-other-v2"]
    assert "market_data_get_snapshot" not in after_revoke["tools"]["allow"]
    assert after_revoke["profile_revision"] == rev_revoked
    assert after_revoke["pantheon_tool_grants"] == {}



def test_r1_p1b_strict_schema_sidecar_top_level_tool_search_and_drift_fail_closed(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    state: Dict[str, Any] = {"agents": [{"id": "main"}, {"id": "persona-crypto", "model": "gw-a/one"}], "top": None, "top_sets": 0}
    models = {"gw-a/one": {"agentRuntime": {"id": "openclaw"}}}

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps({"primary": "gw-a/one", "fallbacks": []}))
        if args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return _cp(json.dumps(models))
        if args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return _cp(json.dumps(state["agents"]))
        if args[:4] == ["openclaw", "config", "get", "tools.toolSearch"]:
            return _cp(json.dumps(state["top"])) if state["top"] is not None else _cp("", 1)
        if args[:4] == ["openclaw", "config", "set", "tools.toolSearch"]:
            state["top"] = json.loads(args[4])
            state["top_sets"] += 1
            return _cp("{}")
        if args[:4] == ["openclaw", "config", "set", "agents.list"]:
            state["agents"] = json.loads(args[4])
            return _cp("{}")
        return _cp("{}")

    profile = sync.build_governed_persona_tool_profile(extra_granted_tools=["tool_search", "tool_describe"])
    grants = {"tool_search": {"governance_decision_id": "toolcap-1", "tool_version": "2026.7.1"}}

    def do_sync():
        return sync.sync_and_verify_persona_tool_profile(
            PERSONA_CRYPTO, tool_profile=profile, expected_revision="ptp-persona-crypto-r2:abcdef123456",
            tenant_id="tenant-alpha", tool_grants=grants, runner=runner, soul_writer=lambda *_: None,
        )

    assert do_sync()["verified"] is True
    entry = next(a for a in state["agents"] if a["id"] == "persona-crypto")
    assert not ({"profile_revision", "tenant_id", "pantheon_tool_grants"} & set(entry))
    assert "toolSearch" not in entry["tools"]
    assert state["top"] == {"enabled": True, "mode": "tools"}
    sidecar = json.loads((tmp_path / sync.GOVERNANCE_METADATA_FILENAME).read_text())
    rec = sidecar["agents"]["persona-crypto"]
    assert rec["openclaw_tools_digest"] == sync.openclaw_tools_digest(entry["tools"])
    assert rec["pantheon_tool_grants"] == grants

    # Idempotent: no further top-level writes, no sidecar churn.
    sets = state["top_sets"]
    assert do_sync()["verified"] is True
    assert state["top_sets"] == sets

    # Out-of-band edit of live tools: grants/toolSearch are NOT restored, readback fails closed.
    entry["tools"]["allow"] = list(entry["tools"]["allow"]) + ["web_fetch"]
    merged, drift = sync.merge_agent_governance_metadata(entry)
    assert drift == "governance_metadata_digest_mismatch"
    assert "pantheon_tool_grants" not in merged and "toolSearch" not in merged["tools"]
    with pytest.raises(RuntimeError, match="governance_metadata_digest_mismatch"):
        sync.readback_agent_tool_profile(runner, "persona-crypto")


def _identity_skip_runner(calls: List[List[str]], agent_row: Dict[str, Any]):
    def runner(args: List[str]):
        calls.append(args)
        if args[:3] == ["openclaw", "agents", "list"]:
            return _cp(json.dumps({"agents": [{"id": "main"}, agent_row]}))
        if args[:5] == ["openclaw", "config", "get", "agents.list", "--json"]:
            return _cp(json.dumps([{"id": "main"}, {"id": "persona-crypto", "model": "fx-a/model-1"}]))
        return _cp("{}")

    return runner


def test_sync_skips_set_identity_when_identity_name_unchanged():
    for row in (
        {"id": "persona-crypto", "identityName": "Crypto Persona"},
        {"id": "persona-crypto", "identity": {"name": "Crypto Persona"}},
    ):
        calls: List[List[str]] = []
        report = sync.sync_persona_agents(
            [PERSONA_CRYPTO], runner=_identity_skip_runner(calls, row), soul_writer=lambda ws, s: None
        )
        assert report.updated == ["persona-crypto"]
        assert not any(c[:3] == ["openclaw", "agents", "set-identity"] for c in calls)


def test_sync_still_sets_identity_when_name_differs():
    calls: List[List[str]] = []
    row = {"id": "persona-crypto", "identityName": "Old Name"}
    report = sync.sync_persona_agents(
        [PERSONA_CRYPTO], runner=_identity_skip_runner(calls, row), soul_writer=lambda ws, s: None
    )
    assert report.updated == ["persona-crypto"]
    assert any(c[:3] == ["openclaw", "agents", "set-identity"] for c in calls)


OLD_CHAIN = {"primary": "fx-b/model-3", "fallbacks": ["fx-b/model-2"]}
NEW_CHAIN = {"primary": "fx-a/model-1", "fallbacks": ["fx-b/model-2", "fx-b/model-3"]}


def _chain_records(tmp_path, monkeypatch, *ids: str) -> None:
    """Sidecar records exactly as ensures before this change wrote them: no routing mode anywhere."""
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    sync._write_governance_metadata({"version": 1, "agents": {
        aid: {"tenant_id": "tenant-a", **({"profile_scope": "research_child", "parent_persona_id": aid[:-6]}
                                          if aid.endswith("-child") else {})} for aid in ids
    }})


def _owner(policies: Dict[str, Any], calls: List[Any]):
    def read(tenant_id: str, persona_id: str) -> Dict[str, Any]:
        calls.append((tenant_id, persona_id))
        policy = policies[persona_id]
        if isinstance(policy, Exception):
            raise policy
        return {"persona_id": persona_id, "metadata": {"model_routing": policy} if policy else {}}

    return read


def test_chain_reconcile_moves_existing_pool_default_agents_and_children_in_one_write(tmp_path, monkeypatch):
    _chain_records(tmp_path, monkeypatch, "persona-a", "persona-a-child", "persona-pinned", "persona-current")
    pin = {"primary": "fx-b/model-3", "fallbacks": []}
    state, runner = _gateway([
        {"id": "main"}, {"id": "structured-extraction", "model": OLD_CHAIN, "tools": {"deny": ["*"]}},
        {"id": "persona-a", "model": OLD_CHAIN, "tools": {"allow": ["x"]}},
        {"id": "persona-a-child", "model": OLD_CHAIN}, {"id": "persona-pinned", "model": pin},
        {"id": "persona-current", "model": NEW_CHAIN},
    ], NEW_CHAIN)
    calls: List[Any] = []
    read = _owner({"persona-a": None, "persona-pinned": {"mode": "hard_pin", "model": "fx-b/model-3"}}, calls)
    receipt = sync.reconcile_pool_default_model_chain(runner, read)
    assert receipt["status"] == "ok"
    assert {row["agent_id"]: row["result"] for row in receipt["agents"]} == {
        "persona-a": "updated", "persona-a-child": "updated",
        "persona-pinned": "skipped_own_route_policy", "persona-current": "unchanged",
    }
    by_id = {a["id"]: a for a in state["agents"]}
    assert by_id["persona-a"] == {"id": "persona-a", "model": NEW_CHAIN, "tools": {"allow": ["x"]}}
    assert by_id["persona-a-child"]["model"] == NEW_CHAIN and by_id["persona-pinned"]["model"] == pin
    assert by_id["structured-extraction"]["model"] == OLD_CHAIN and "model" not in by_id["main"]
    assert calls == [("tenant-a", "persona-a"), ("tenant-a", "persona-pinned")]  # only off-chain personas are read
    assert sync.reconcile_pool_default_model_chain(runner, read)["counts"]["updated"] == 0
    assert state["writes"] == 1  # idempotent


def test_chain_reconcile_follows_the_owner_policy_of_now(tmp_path, monkeypatch):
    _chain_records(tmp_path, monkeypatch, "persona-a")
    state, runner = _gateway([{"id": "persona-a", "model": OLD_CHAIN}], NEW_CHAIN)
    policies: Dict[str, Any] = {"persona-a": {"mode": "preferred_pool_model", "model": "fx-b/model-3"}}
    read = _owner(policies, [])
    assert sync.reconcile_pool_default_model_chain(runner, read)["agents"][0]["result"] == "skipped_own_route_policy"
    policies["persona-a"] = None
    assert sync.reconcile_pool_default_model_chain(runner, read)["agents"][0]["result"] == "updated"
    assert state["agents"][0]["model"] == NEW_CHAIN


def test_chain_reconcile_is_never_ok_with_an_unresolved_off_chain_agent(tmp_path, monkeypatch):
    _chain_records(tmp_path, monkeypatch, "persona-a", "persona-down")
    unrecorded = {"id": "persona-lost", "model": OLD_CHAIN, "workspace": f"{sync.PERSONA_WORKSPACE_ROOT}/persona-lost"}
    state, runner = _gateway([
        {"id": "persona-a", "model": OLD_CHAIN}, {"id": "persona-down", "model": OLD_CHAIN}, unrecorded,
        {**unrecorded, "id": "opinion-x", "workspace": f"{sync.PERSONA_WORKSPACE_ROOT}/opinion-x",
         "tools": {"allow": [], "deny": ["*"]}},
    ], NEW_CHAIN)
    receipt = sync.reconcile_pool_default_model_chain(
        runner, _owner({"persona-a": None, "persona-down": TimeoutError("owner down")}, []))
    rows = {row["agent_id"]: row for row in receipt["agents"]}
    assert receipt["status"] == "incomplete" and receipt["reason"] == "2_agents_off_chain_unresolved"
    assert rows["persona-a"]["result"] == "updated"  # one unresolved agent does not block the others
    assert rows["persona-down"]["reason"] == "TimeoutError:owner down"
    assert rows["persona-lost"]["reason"] == "ValueError:governance_record_missing" and "opinion-x" not in rows
    assert [a["model"] for a in state["agents"]] == [NEW_CHAIN, OLD_CHAIN, OLD_CHAIN, OLD_CHAIN]


def test_chain_reconcile_moves_nothing_when_the_chain_is_unreadable(tmp_path, monkeypatch):
    _chain_records(tmp_path, monkeypatch, "persona-a")
    calls: List[Any] = []
    for unreadable in (None, {}, {"primary": "", "fallbacks": []}):
        state, runner = _gateway([{"id": "persona-a", "model": OLD_CHAIN}], unreadable)
        receipt = sync.reconcile_pool_default_model_chain(runner, _owner({}, calls))
        assert (receipt["status"], receipt["reason"]) == ("chain_unreadable", "gateway_default_chain_unreadable")
        assert receipt["agents"] == [] and state["writes"] == 0 and calls == []


def test_chain_reconcile_reports_a_write_that_did_not_land(tmp_path, monkeypatch):
    _chain_records(tmp_path, monkeypatch, "persona-a")
    _state, runner = _gateway([{"id": "persona-a", "model": OLD_CHAIN}], NEW_CHAIN)

    def refusing(args: List[str]):
        return _cp(returncode=1, stderr="refused") if args[:3] == ["openclaw", "config", "set"] else runner(args)

    receipt = sync.reconcile_pool_default_model_chain(refusing, _owner({"persona-a": None}, []))
    assert (receipt["status"], receipt["reason"]) == ("write_failed", "refused")
    assert receipt["agents"][0]["result"] == "write_failed" and receipt["counts"]["updated"] == 0


def test_chain_reconcile_keeps_the_tool_profile_revision_readback(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    persona = {**PERSONA_CRYPTO, "tenant_id": "tenant-a"}
    default = dict(OLD_CHAIN)
    state, runner = _gateway([{"id": "persona-crypto", "model": OLD_CHAIN}], default)
    report = sync.sync_persona_agents(  # a real ensure writes the tools and the governance record
        [persona], runner=runner, soul_writer=lambda ws, s: None, runtime_policy=sync.persona_agent_runtime_policy())
    assert report.failed == []
    sidecar = Path(sync.agent_governance_metadata_path())
    before, before_sidecar = sync.readback_agent_tool_profile(runner, "persona-crypto"), sidecar.read_bytes()
    default.update(NEW_CHAIN)
    receipt = sync.reconcile_pool_default_model_chain(runner, _owner({"persona-crypto": None}, []))
    assert receipt["counts"]["updated"] == 1 and state["agents"][0]["model"] == NEW_CHAIN
    after = sync.readback_agent_tool_profile(runner, "persona-crypto")
    assert before["profile_revision"] and after["profile_revision"] == before["profile_revision"]
    assert after == before and sidecar.read_bytes() == before_sidecar


V3_PID = sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS[0]
V3_PERSONA = {"persona_id": V3_PID, "name": "Cohort", "mandate": "TW equity"}
V2_PERSONA = {"persona_id": "persona-other-v2", "name": "Other", "mandate": "TW equity"}


@_pytest_chain.fixture
def grant_gateway(tmp_path, monkeypatch):
    """Fake gateway with every agents.list write counted."""
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", raising=False)
    state: Dict[str, Any] = {"agents": [{"id": "main"}], "writes": 0}

    def runner(args: List[str]):
        if args[:3] == ["openclaw", "agents", "add"]:
            state["agents"].append({"id": args[3], "model": "gw-a/one"})
        elif args[:3] == ["openclaw", "agents", "list"] or args[:4] == ["openclaw", "config", "get", "agents.list"]:
            return _cp(json.dumps(state["agents"]))
        elif args[:4] == ["openclaw", "config", "get", "agents.defaults.model"]:
            return _cp(json.dumps({"primary": "gw-a/one", "fallbacks": []}))
        elif args[:4] == ["openclaw", "config", "get", "agents.defaults.models"]:
            return _cp(json.dumps({"gw-a/one": {"agentRuntime": {"id": "openclaw"}}}))
        elif args[:4] == ["openclaw", "config", "set", "agents.list"]:
            state["agents"] = json.loads(args[4])
            state["writes"] += 1
        return _cp("{}")

    def ensure(persona, policy=None, scope="ordinary"):
        report = sync.sync_persona_agents(
            [persona], runner=runner, soul_writer=lambda *_: None,
            runtime_policy=policy or sync.persona_agent_runtime_policy(), profile_scope=scope,
        )
        assert not report.failed, report.failed
        return next(a for a in state["agents"] if a["id"] == persona["persona_id"])

    state["runner"], state["ensure"] = runner, ensure
    return state


def _verified_sync(gateway, persona, profile, revision):
    receipt = sync.sync_and_verify_persona_tool_profile(
        persona, tool_profile=profile, expected_revision=revision, tenant_id="tenant-alpha",
        runner=gateway["runner"], soul_writer=lambda *_: None,
    )
    return receipt, next(a for a in gateway["agents"] if a["id"] == persona["persona_id"])


def test_new_v3_agent_may_spawn_only_its_own_research_child(grant_gateway):
    entry = grant_gateway["ensure"](V3_PERSONA)
    assert "sessions_spawn" in entry["tools"]["allow"]
    assert entry["subagents"] == {"allowAgents": [f"{V3_PID}-research-child"]}
    writes = grant_gateway["writes"]
    assert grant_gateway["ensure"](V3_PERSONA) == entry
    assert grant_gateway["writes"] == writes


@_pytest_chain.mark.parametrize("stale", [
    None, {}, {"allowAgents": []}, {"allowAgents": ["*"]}, {"allowAgents": ["persona-x-research-child"]},
    {"allowAgents": [f"{V3_PID}-research-child", "main"]},
])
def test_existing_v3_agent_converges_in_one_sync(grant_gateway, stale):
    """Only ``subagents`` is off, so the write has to come from that field alone."""
    entry = grant_gateway["ensure"](V3_PERSONA)
    entry.pop("subagents", None)
    if stale is not None:
        entry["subagents"] = {**stale, "thinking": "low"}
    kept = {"thinking": "low"} if stale is not None else {}
    writes = grant_gateway["writes"]
    for _ in range(2):
        entry = grant_gateway["ensure"](V3_PERSONA)
        assert entry["subagents"] == {**kept, "allowAgents": [f"{V3_PID}-research-child"]}
        assert grant_gateway["writes"] == writes + 1


@_pytest_chain.mark.parametrize("others", [{}, {"requireAgentId": True, "thinking": "low"}])
def test_v3_rollback_removes_only_the_grant(grant_gateway, monkeypatch, others):
    entry = grant_gateway["ensure"](V3_PERSONA)
    entry["subagents"] = {**entry.get("subagents", {}), "allowAgents": [f"{V3_PID}-research-child"], **others}
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    writes = grant_gateway["writes"]
    for _ in range(2):
        entry = grant_gateway["ensure"](V3_PERSONA)
        assert "sessions_spawn" not in entry["tools"]["allow"]
        assert entry.get("subagents", {}) == others
        assert grant_gateway["writes"] == writes + 1


def test_v2_persona_loses_a_stray_grant_and_other_agents_are_left_alone(grant_gateway):
    grant_gateway["ensure"](V2_PERSONA)["subagents"] = {"allowAgents": ["*"]}
    grant_gateway["agents"][0]["subagents"] = {"allowAgents": ["helper"]}
    assert "subagents" not in grant_gateway["ensure"](V2_PERSONA)
    assert grant_gateway["agents"][0]["subagents"] == {"allowAgents": ["helper"]}


@_pytest_chain.mark.parametrize("scope, policy", [
    ("research_readonly", sync.persona_research_readonly_runtime_policy()),
    ("research_child", sync.persona_research_child_runtime_policy()),
    # The scope alone withholds the grant, even if such a policy ever carried the tool.
    ("research_child", {"tools": {"allow": ["sessions_spawn"], "deny": []}}),
])
def test_research_scopes_never_hold_the_grant(grant_gateway, scope, policy):
    assert "subagents" not in grant_gateway["ensure"](V2_PERSONA, policy, scope)
    grant_gateway["agents"][-1]["subagents"] = {"allowAgents": ["*"], "thinking": "low"}
    assert grant_gateway["ensure"](V2_PERSONA, policy, scope)["subagents"] == {"thinking": "low"}


def test_verified_profile_sync_grants_and_revokes_without_moving_digests(grant_gateway):
    granted = sync.build_governed_persona_tool_profile(extra_granted_tools=["sessions_spawn"])
    receipt, entry = _verified_sync(grant_gateway, V2_PERSONA, granted, "ptp-persona-other-v2-r2:aa")
    assert entry["subagents"] == {"allowAgents": ["persona-other-v2-research-child"]}

    # The grant is not part of the tool profile: digest, revision and sidecar stay those of the tools.
    assert receipt["config_digest"] == sync.persona_tool_profile_config_digest(granted)
    assert receipt["profile_revision"] == "ptp-persona-other-v2-r2:aa"
    assert sync.load_governance_metadata()["agents"]["persona-other-v2"] == {
        "profile_revision": "ptp-persona-other-v2-r2:aa", "tenant_id": "tenant-alpha", "pantheon_tool_grants": {},
        "openclaw_tools_digest": sync.openclaw_tools_digest(sync.deny_tool_search_controls(granted)),
        "tool_search": None,
    }

    entry["subagents"]["thinking"] = "low"
    denied = {**granted, "deny": [*granted["deny"], "sessions_spawn"]}
    _, entry = _verified_sync(grant_gateway, V2_PERSONA, denied, "ptp-persona-other-v2-r3:bb")
    assert entry["subagents"] == {"thinking": "low"}

    _, entry = _verified_sync(grant_gateway, V2_PERSONA, granted, "ptp-persona-other-v2-r4:cc")
    assert entry["subagents"] == {"thinking": "low", "allowAgents": ["persona-other-v2-research-child"]}
    revoked = sync.build_governed_persona_tool_profile()
    _, entry = _verified_sync(grant_gateway, V2_PERSONA, revoked, "ptp-persona-other-v2-r5:dd")
    assert entry["subagents"] == {"thinking": "low"}


def _mcp_pin(tool):
    broker = importlib.import_module("services.openclaw-gateway-adapter.persona_tool_broker")
    server, version, digest = broker.MCP_CONTRACTS[tool]
    return {"server_id": server, "tool_version": version, "schema_digest": digest,
            "governance_decision_id": f"fixture-{tool}"}


@_pytest_chain.mark.parametrize("change", [
    {"server_id": "pantheon-research-authority-mcp"}, {"tool_version": "unknown"},
    {"schema_digest": "unknown"}, {"schema_digest": "sha256:" + "a" * 64}, {"governance_decision_id": ""},
    {"expires_at": "2000-01-01T00:00:00Z"}, {"expires_at": "invalid"},
])
def test_mcp_publication_requires_a_current_matching_grant(change):
    tool = "market_data_get_snapshot"
    pin = {**_mcp_pin(tool), **change}
    profile = sync.build_governed_persona_tool_profile(extra_granted_tools=[tool], enable_native_search_and_subagent=True)
    for grants in ({}, {tool: pin}):
        with _pytest_chain.raises(ValueError, match="mcp_grant"):
            sync._split_runtime_policy({"tools": profile, "pantheon_tool_grants": grants})


def test_granted_mcp_alias_drift_and_revocation(grant_gateway):
    tool = "research_run_backtest"
    pin = _mcp_pin(tool)
    profile = sync.build_governed_persona_tool_profile(
        extra_granted_tools=[tool], enable_native_search_and_subagent=True)
    runner = grant_gateway["runner"]
    sync.sync_and_verify_persona_tool_profile(
        V3_PERSONA, tool_profile=profile, tenant_id="tenant-alpha", expected_revision="fixture-r3",
        tool_grants={tool: pin}, runner=runner, soul_writer=lambda *_: None)
    entry = next(a for a in grant_gateway["agents"] if a["id"] == V3_PID)
    published = "pantheon-research-authority-mc__research_run_backtest"
    assert published in entry["tools"]["allow"] and tool not in entry["tools"]["allow"]
    assert sync.readback_agent_tool_profile(runner, V3_PID)["tools"] == profile
    entry["tools"]["allow"].remove(published)
    entry["tools"]["allow"].append("pantheon-market-data-mcp__research_run_backtest")
    with _pytest_chain.raises(RuntimeError, match="digest_mismatch"):
        sync.readback_agent_tool_profile(runner, V3_PID)
    sync.sync_and_verify_persona_tool_profile(
        V3_PERSONA, tool_profile=sync.PERSONA_NATIVE_AGENT_TOOL_PROFILE, tenant_id="tenant-alpha",
        expected_revision="fixture-r4", must_exclude_tools=[tool], runner=runner, soul_writer=lambda *_: None)
    assert all(tool not in name for a in grant_gateway["agents"] for name in a["tools"].get("allow", []))


@_pytest_chain.mark.parametrize("change,reason", [
    ({"tool_version": "", "schema_digest": "", "server_id": ""}, "mcp_grant_identity_invalid"),
    ({"schema_digest": "sha256:" + "a" * 64}, "mcp_grant_schema_digest_mismatch"),
    ({"server_id": "pantheon-research-authority-mcp"}, "mcp_grant_identity_invalid"),
    ({"expires_at": "invalid"}, "mcp_grant_expired"),
])
def test_v3_ensure_withholds_only_unverified_mcp_and_can_revoke_another(grant_gateway, change, reason):
    bad, good = "market_data_get_snapshot", "research_run_backtest"
    grants = {bad: {**_mcp_pin(bad), **change}, good: _mcp_pin(good)}
    rev = {"revision_id": "fixture-r2", "state": "effective", "active_grants": grants}
    persona = {**V3_PERSONA, "tenant_id": "tenant-alpha", "metadata": {
        "tool_profile_state": {"active_revision": rev["revision_id"], "revisions": [rev]}}}
    runner = grant_gateway["runner"]
    grant_gateway["ensure"](V3_PERSONA)
    report = sync.sync_persona_agents(
        [persona], runner=runner, soul_writer=lambda *_: None, memory_materializer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy())
    assert report.updated == report.memory_materialized == [V3_PID] and not report.failed
    assert report.to_dict()["unpublished_mcp"] == {V3_PID: {bad: reason}}
    entry = next(a for a in grant_gateway["agents"] if a["id"] == V3_PID)
    record = sync.load_governance_metadata()["agents"][V3_PID]
    assert record["openclaw_tools_digest"] == sync.openclaw_tools_digest(entry["tools"])
    assert not any(bad in name for name in entry["tools"]["allow"])
    assert sync.MCP_PUBLISHED_NAMES[good] in entry["tools"]["allow"]
    expected = sync.build_governed_persona_tool_profile(
        extra_granted_tools=[good], enable_native_search_and_subagent=True)
    rb = sync.readback_agent_tool_profile(runner, V3_PID)
    assert rb["tools"] == expected
    assert rb["config_digest"] == sync.persona_tool_profile_config_digest(expected)
    assert rb["unpublished_mcp"] == record["unpublished_mcp"] == {bad: reason}
    assert rb["pantheon_tool_grants"] == record["pantheon_tool_grants"] == grants
    assert rb["profile_revision"] == rev["revision_id"]
    writes = grant_gateway["writes"]
    grant_gateway["ensure"](V3_PERSONA)  # fallback to the verified sidecar
    assert grant_gateway["writes"] == writes and sync.readback_agent_tool_profile(runner, V3_PID) == rb

    profile = sync.build_governed_persona_tool_profile(
        extra_granted_tools=[bad], enable_native_search_and_subagent=True)
    kwargs = dict(tool_profile=profile, expected_revision="fixture-r3", tenant_id="tenant-alpha",
                  tool_grants={bad: grants[bad]}, runner=runner, soul_writer=lambda *_: None)
    with _pytest_chain.raises(RuntimeError, match=reason):
        sync.sync_and_verify_persona_tool_profile(persona, **kwargs)
    assert grant_gateway["writes"] == writes
    receipt = sync.sync_and_verify_persona_tool_profile(persona, must_exclude_tools=[good], **kwargs)
    rb = sync.readback_agent_tool_profile(runner, V3_PID)
    assert receipt["verified"] and receipt["excluded_tools_verified"] == [good]
    assert receipt["config_digest"] == sync.persona_tool_profile_config_digest(profile)
    assert receipt["runtime_config_digest"] == rb["config_digest"]
    assert receipt["runtime_allowed_tools"] == sorted(rb["tools"]["allow"])
    assert rb["tools"] == sync.PERSONA_NATIVE_AGENT_TOOL_PROFILE
    assert rb["pantheon_tool_grants"] == {bad: grants[bad]}
    assert rb["unpublished_mcp"] == {bad: reason}


def test_ensure_verbatim_expired_grant_does_not_abort_profile_sync(grant_gateway):
    tool = "market_data_get_snapshot"
    grants = {tool: {**_mcp_pin(tool), "expires_at": "2000-01-01T00:00:00Z"}}
    profile = sync.build_governed_persona_tool_profile(extra_granted_tools=[tool], enable_native_search_and_subagent=True)
    grant_gateway["ensure"](V3_PERSONA, {"profile_revision": "r2", "tools": profile, "pantheon_tool_grants": grants})
    rb = sync.readback_agent_tool_profile(grant_gateway["runner"], V3_PID)
    assert rb["tools"] == sync.PERSONA_NATIVE_AGENT_TOOL_PROFILE
    assert rb["unpublished_mcp"] == {tool: "mcp_grant_expired"}
