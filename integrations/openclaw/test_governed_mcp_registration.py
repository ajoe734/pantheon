"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC1: governed OpenClaw MCP registration."""
from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from integrations.openclaw import persona_agent_sync as sync

ON = {
    "PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED": "true",
    "PERSONA_MARKET_DATA_MCP_ENABLED": "true",
    "PERSONA_MARKET_DATA_OWNER_APPROVED": "true",
    "PERSONA_RESEARCH_BACKTEST_ENABLED": "true",
    "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED": "true",
}
CONSULT = {"id": "consult-t1-p1", "tools": {"allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}}}
PERSONA = {"id": "persona-a", "tools": {"allow": ["persona_memory_recall"], "deny": ["gateway"]}}


class FakeGateway:
    """In-memory `openclaw config get/set` for mcp.servers and agents.list."""

    def __init__(self, servers: dict | None = None, agents: list | None = None, fail_set: bool = False) -> None:
        self.cfg: dict[str, Any] = {"mcp.servers": servers, "agents.list": agents if agents is not None else [CONSULT, PERSONA]}
        self.fail_set = fail_set
        self.sets: list[str] = []

    def __call__(self, args: list[str]) -> "subprocess.CompletedProcess[str]":
        if args[:3] == ["openclaw", "config", "get"]:
            value = self.cfg.get(args[3])
            if value is None:
                return subprocess.CompletedProcess(args, 1, "", "not set")
            return subprocess.CompletedProcess(args, 0, json.dumps(value), "")
        if args[:3] == ["openclaw", "config", "set"]:
            if self.fail_set:
                return subprocess.CompletedProcess(args, 1, "", "boom")
            self.sets.append(args[3])
            self.cfg[args[3]] = json.loads(args[4])
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)


def test_registers_only_activated_servers_without_credentials():
    gw = FakeGateway()
    receipt = sync.ensure_governed_mcp_servers(gw, env=ON)
    assert set(receipt["registered"]) == {"pantheon-market-data-mcp", "pantheon-research-authority-mcp"}
    servers = gw.cfg["mcp.servers"]
    market = servers["pantheon-market-data-mcp"]
    assert market["command"] == "node" and market["args"][-1] == "--stdio"
    assert market["args"][0].endswith("/market_data_mcp.js")
    refs = {"PERSONA_TOOL_BROKER_URL_SECRET": "${PERSONA_TOOL_BROKER_URL}",
            "PERSONA_TOOL_BROKER_TOKEN": "${PERSONA_TOOL_BROKER_TOKEN}"}
    assert market["env"] == {**refs, "PERSONA_MARKET_DATA_MCP_ENABLED": "true",
                            "PERSONA_MARKET_DATA_OWNER_APPROVED": "true"}
    # Pricing flag is off, so only the backtest activation flag is carried.
    assert servers["pantheon-research-authority-mcp"]["env"] == {
        **refs, "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED": "true", "PERSONA_RESEARCH_BACKTEST_ENABLED": "true"}


@pytest.mark.parametrize("missing", ["PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED", "PERSONA_MARKET_DATA_OWNER_APPROVED"])
def test_master_switch_and_owner_approval_are_both_required(missing):
    env = {k: v for k, v in ON.items() if k != missing}
    active = sync.governed_mcp_activation(env)
    assert active["pantheon-market-data-mcp"] is False
    gw = FakeGateway()
    sync.ensure_governed_mcp_servers(gw, env=env)
    assert "pantheon-market-data-mcp" not in (gw.cfg["mcp.servers"] or {})


def test_idempotent_and_preserves_foreign_servers_and_rollback_removes_only_governed():
    foreign = {"other": {"command": "x", "args": []}}
    gw = FakeGateway(servers=dict(foreign))
    sync.ensure_governed_mcp_servers(gw, env=ON)
    n_sets = len(gw.sets)
    again = sync.ensure_governed_mcp_servers(gw, env=ON)
    assert len(gw.sets) == n_sets and again["registered"] == []
    assert gw.cfg["mcp.servers"]["other"] == foreign["other"]
    off = sync.ensure_governed_mcp_servers(gw, env={})
    assert set(off["removed"]) == {"pantheon-market-data-mcp", "pantheon-research-authority-mcp"}
    assert gw.cfg["mcp.servers"] == foreign


def test_write_failure_and_readback_mismatch_fail_closed():
    with pytest.raises(RuntimeError, match="write_failed"):
        sync.ensure_governed_mcp_servers(FakeGateway(fail_set=True), env=ON)

    class Lying(FakeGateway):
        def __call__(self, args):
            out = super().__call__(args)
            if args[:4] == ["openclaw", "config", "get", "mcp.servers"] and self.sets:
                return subprocess.CompletedProcess(args, 0, "{}", "")
            return out

    with pytest.raises(RuntimeError, match="readback_mismatch"):
        sync.ensure_governed_mcp_servers(Lying(), env=ON)


def test_consultation_deny_all_preserved_and_violation_rolls_back():
    gw = FakeGateway()
    sync.ensure_governed_mcp_servers(gw, env=ON)
    assert sync.deny_all_agent_violations(gw.cfg["agents.list"]) == []
    bad = {**CONSULT, "tools": {**CONSULT["tools"], "allow": ["pantheon-market-data-mcp__market_data_get_snapshot"]}}
    gw2 = FakeGateway(servers={"keep": {"command": "k"}}, agents=[bad])
    with pytest.raises(RuntimeError, match="deny_all_agent_policy_violation:consult-t1-p1"):
        sync.ensure_governed_mcp_servers(gw2, env=ON)
    assert gw2.cfg["mcp.servers"] == {"keep": {"command": "k"}}


def test_no_persona_profile_gains_mcp_tools_from_registration():
    """Registration adds no allow entry: every persona profile still needs its own Governance grant."""
    profile = sync.build_governed_persona_tool_profile()
    assert not any("mcp" in str(t).lower() or t in sync.GRANTABLE_PERSONA_BROKERED_TOOLS - {
        "tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield",
        "read_action_evidence_segment"} for t in profile["allow"])


def test_governed_mcp_reconcile_has_a_production_startup_caller(monkeypatch):
    """ensure_governed_mcp_servers must run from adapter startup, not only from a manual POST."""
    import threading
    import importlib
    import importlib.util
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "services" / "openclaw-gateway-adapter"))
    try:
        adapter_main = importlib.import_module("main")
    finally:
        sys.path.pop(0)

    calls = []
    ran = threading.Event()

    def fake_ensure(runner, env=None):
        calls.append(runner)
        ran.set()
        return {"status": "ok"}

    monkeypatch.setattr(adapter_main, "ensure_governed_mcp_servers", fake_ensure)
    monkeypatch.setenv(adapter_main.GOVERNED_MCP_RECONCILE_INTERVAL_ENV, "900")
    adapter_main._governed_mcp_reconcile_state.update(thread=None, stop=None, last=None)
    try:
        adapter_main.start_governed_mcp_reconcile()
        assert ran.wait(5), "startup hook never reconciled"
        assert adapter_main._governed_mcp_reconcile_state["thread"].daemon is True
    finally:
        adapter_main.stop_governed_mcp_reconcile()
    assert calls

    failing = adapter_main.reconcile_governed_mcp_servers_once(
        runner=lambda a: None, env={})
    assert failing["status"] in {"ok", "failed"}
    monkeypatch.setattr(adapter_main, "ensure_governed_mcp_servers",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gateway down")))
    assert adapter_main.reconcile_governed_mcp_servers_once()["status"] == "failed"


def test_registration_refuses_untrusted_commands_and_expanded_readback():
    sid = "pantheon-market-data-mcp"
    with pytest.raises(ValueError, match="untrusted"):
        sync.ensure_governed_mcp_servers(FakeGateway(), env={**ON, sync.PERSONA_MCP_PLUGIN_DIST_ENV: "/other"})
    for key in sync.MCP_BROKER_REFS:
        server = sync.build_governed_mcp_server_entry(sid, ON)
        server["env"][key] = "fixture-value"
        gw = FakeGateway(servers={sid: server})
        with pytest.raises(RuntimeError, match="^invalid_governed_mcp_server$"):
            sync.ensure_governed_mcp_servers(gw, env=ON)
        assert not gw.sets


def test_reconcile_rejects_a_foreign_owner_with_the_same_published_prefix():
    foreign = {"pantheon-research-authority-mc-other": {"command": "other"}}
    gw = FakeGateway(servers=foreign)
    with pytest.raises(RuntimeError, match="ambiguous_governed_mcp_prefix"):
        sync.ensure_governed_mcp_servers(gw, env=ON)
    assert not gw.sets and gw.cfg["mcp.servers"] == foreign
