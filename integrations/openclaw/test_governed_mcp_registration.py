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
        self.cfg: dict[str, Any] = {"mcp.servers": servers if servers is not None else {},
                                    "agents.list": agents if agents is not None else [CONSULT, PERSONA]}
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


@pytest.mark.parametrize("exit_code,body", [(1, "{}"), (0, ""), (0, "null"), (0, "[]"), (0, "false")])
@pytest.mark.parametrize("after_removal", [False, True])
def test_unreadable_servers_cannot_authorize_replacement_or_confirm_removal(exit_code, body, after_removal):
    sid = "pantheon-research-worker-gateway-mcp"
    env = {**ON, "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    current = {sid: sync.build_governed_mcp_server_entry(sid, env)}
    if not after_removal:
        current["other"] = {"command": "keep"}
    gw = FakeGateway(servers=current)

    def run(args):
        if args[2:4] == ["get", "mcp.servers"] and bool(gw.sets) == after_removal:
            return subprocess.CompletedProcess(args, exit_code, body, "private")
        return gw(args)

    with pytest.raises(RuntimeError, match="^gateway_mcp_servers_not_object$"):
        sync.ensure_governed_mcp_servers(run, env={} if after_removal else env)
    assert gw.sets == (["mcp.servers"] if after_removal else [])
    assert gw.cfg["mcp.servers"] == ({} if after_removal else current)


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


def _drop(mapping: dict, key: str) -> dict:
    return {k: v for k, v in mapping.items() if k != key}


# Fictional values only; "private" marks content that must never reach a diagnostic.
URL_REF, TOKEN_REF = "PERSONA_TOOL_BROKER_URL_SECRET", "PERSONA_TOOL_BROKER_TOKEN"
UNSAFE_SHAPES = {
    "entry_not_object": ("entry_not_object", lambda e: "private"),
    "command": ("command", lambda e: {**e, "command": "private"}),
    "command_missing": ("command", lambda e: _drop(e, "command")),
    "args_mode": ("args", lambda e: {**e, "args": [e["args"][0], "--private"]}),
    "args_extra": ("args", lambda e: {**e, "args": [*e["args"], "private"]}),
    "args_path": ("args", lambda e: {**e, "args": ["/private.js", "--stdio"]}),
    "entry_keys": ("entry_keys", lambda e: {**e, "cwd": "private"}),
    "env_missing": ("env_not_object", lambda e: _drop(e, "env")),
    "env_list": ("env_not_object", lambda e: {**e, "env": ["private"]}),
    "ref_missing": ("broker_refs", lambda e: {**e, "env": _drop(e["env"], TOKEN_REF)}),
    "ref_expanded": ("broker_refs", lambda e: {**e, "env": {**e["env"], TOKEN_REF: "private"}}),
    "ref_redacted": ("broker_refs", lambda e: {**e, "env": {**e["env"], TOKEN_REF: "__OPENCLAW_REDACTED__"}}),
    "ref_substituted": ("broker_refs", lambda e: {**e, "env": {**e["env"], URL_REF: "${PRIVATE}"}}),
    "env_unknown_key": ("env_keys", lambda e: {**e, "env": {**e["env"], "PRIVATE": "true"}}),
    "env_dist_key": ("env_keys", lambda e: {**e, "env": {**e["env"], sync.PERSONA_MCP_PLUGIN_DIST_ENV: "/private"}}),
    "flag_value": ("env_flag_values", lambda e: {**e, "env": {**e["env"], "PERSONA_MARKET_DATA_OWNER_APPROVED": "private"}}),
}


@pytest.mark.parametrize("name", UNSAFE_SHAPES)
def test_unsafe_shapes_are_classified_and_never_written(name):
    shape, mutate = UNSAFE_SHAPES[name]
    sid = "pantheon-market-data-mcp"
    current = {sid: mutate(sync.build_governed_mcp_server_entry(sid, ON)), "other": {"command": "x"}}
    gw = FakeGateway(servers=json.loads(json.dumps(current)))
    with pytest.raises(sync.GovernedMcpShapeError, match="^invalid_governed_mcp_server$") as caught:
        sync.ensure_governed_mcp_servers(gw, env=ON)
    assert (caught.value.server_id, caught.value.shape) == (sid, shape)
    if shape != "broker_refs":
        assert caught.value.broker_ref_issues == {}
    else:
        assert caught.value.broker_ref_issues
        assert "private" not in json.dumps(caught.value.broker_ref_issues).lower()
    assert not gw.sets and gw.cfg["mcp.servers"] == current


BROKER_REF_CASES = [
    ("url_missing", lambda env: _drop(env, URL_REF), {"broker_url": "missing"}),
    ("token_missing", lambda env: _drop(env, TOKEN_REF), {"broker_token": "missing"}),
    ("url_redacted", lambda env: {**env, URL_REF: sync.OPENCLAW_REDACTED_VALUE}, {"broker_url": "redacted"}),
    ("token_redacted", lambda env: {**env, TOKEN_REF: sync.OPENCLAW_REDACTED_VALUE}, {"broker_token": "redacted"}),
    (
        "both_redacted",
        lambda env: {**env, URL_REF: sync.OPENCLAW_REDACTED_VALUE, TOKEN_REF: sync.OPENCLAW_REDACTED_VALUE},
        {"broker_url": "redacted", "broker_token": "redacted"},
    ),
    ("url_expanded", lambda env: {**env, URL_REF: "http://private.invalid"}, {"broker_url": "mismatch"}),
    ("url_substituted", lambda env: {**env, URL_REF: "${PRIVATE_URL}"}, {"broker_url": "mismatch"}),
    ("url_empty", lambda env: {**env, URL_REF: ""}, {"broker_url": "mismatch"}),
    ("url_non_string", lambda env: {**env, URL_REF: 123}, {"broker_url": "mismatch"}),
    ("token_expanded", lambda env: {**env, TOKEN_REF: "private-token"}, {"broker_token": "mismatch"}),
    ("token_substituted", lambda env: {**env, TOKEN_REF: "${PRIVATE_TOKEN}"}, {"broker_token": "mismatch"}),
    ("token_empty", lambda env: {**env, TOKEN_REF: ""}, {"broker_token": "mismatch"}),
    ("token_non_string", lambda env: {**env, TOKEN_REF: ["private"]}, {"broker_token": "mismatch"}),
    (
        "url_missing_token_redacted",
        lambda env: {**_drop(env, URL_REF), TOKEN_REF: sync.OPENCLAW_REDACTED_VALUE},
        {"broker_url": "missing", "broker_token": "redacted"},
    ),
    (
        "url_mismatch_token_missing",
        lambda env: {**_drop(env, TOKEN_REF), URL_REF: "http://private.invalid"},
        {"broker_url": "mismatch", "broker_token": "missing"},
    ),
    (
        "url_redacted_token_mismatch",
        lambda env: {**env, URL_REF: sync.OPENCLAW_REDACTED_VALUE, TOKEN_REF: "private-token"},
        {"broker_url": "redacted", "broker_token": "mismatch"},
    ),
]


@pytest.mark.parametrize("sid", sync.GOVERNED_MCP_SERVERS)
@pytest.mark.parametrize("case_name,mutate_env,expected_issues", BROKER_REF_CASES)
def test_broker_ref_issues_classify_without_values_or_writes(sid, case_name, mutate_env, expected_issues):
    env = {**ON, "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    entry = sync.build_governed_mcp_server_entry(sid, env)
    entry["env"] = mutate_env(entry["env"])
    current = {sid: entry, "other": {"command": "keep"}}
    gw = FakeGateway(servers=json.loads(json.dumps(current)))
    with pytest.raises(sync.GovernedMcpShapeError, match="^invalid_governed_mcp_server$") as caught:
        sync.ensure_governed_mcp_servers(gw, env=env)
    assert (caught.value.server_id, caught.value.shape) == (sid, "broker_refs")
    assert caught.value.broker_ref_issues == expected_issues
    assert "private" not in json.dumps(caught.value.broker_ref_issues).lower()
    assert not gw.sets and gw.cfg["mcp.servers"] == current


def test_governed_mcp_shape_error_filters_untrusted_broker_ref_issues():
    err = sync.GovernedMcpShapeError(
        "pantheon-market-data-mcp",
        "broker_refs",
        broker_ref_issues={
            "broker_url": "redacted",
            "broker_token": "private_state",
            "private_key": "missing",
        },
    )
    assert err.broker_ref_issues == {"broker_url": "redacted"}
    non_ref = sync.GovernedMcpShapeError(
        "pantheon-market-data-mcp",
        "args",
        broker_ref_issues={"broker_url": "missing"},
    )
    assert non_ref.broker_ref_issues == {}


def test_both_trusted_shapes_reconcile_without_losing_unmanaged():
    env = {**ON, "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    current = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
    legacy_worker = {
        **current["pantheon-research-worker-gateway-mcp"],
        "env": {
            k: v for k, v in current["pantheon-research-worker-gateway-mcp"]["env"].items()
            if k not in sync.MCP_BROKER_REFS
        },
    }
    assert sync.governed_mcp_broker_ref_issues(legacy_worker["env"]) == {}
    assert sync.governed_mcp_broker_ref_issues(legacy_worker["env"], require_both=True) == {
        "broker_url": "missing",
        "broker_token": "missing",
    }
    gw = FakeGateway(servers={**current, "pantheon-research-worker-gateway-mcp": legacy_worker, "keep": {"command": "x"}})
    receipt = sync.ensure_governed_mcp_servers(gw, env=env)
    assert receipt["registered"] == ["pantheon-research-worker-gateway-mcp"]
    assert gw.cfg["mcp.servers"]["pantheon-research-worker-gateway-mcp"] == current["pantheon-research-worker-gateway-mcp"]
    assert gw.cfg["mcp.servers"]["keep"] == {"command": "x"}
    assert sync.ensure_governed_mcp_servers(gw, env=env)["registered"] == []


@pytest.mark.parametrize("sid", sync.GOVERNED_MCP_SERVERS)
def test_flags_only_entries_of_every_server_reconcile_to_the_current_spec(sid):
    env = {**ON, "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    current = sync.build_governed_mcp_server_entry(sid, env)
    legacy = {**current, "env": {k: v for k, v in current["env"].items() if k not in sync.MCP_BROKER_REFS}}
    gw = FakeGateway(servers={sid: legacy, "other": {"command": "x"}})
    receipt = sync.ensure_governed_mcp_servers(gw, env=env)
    assert sid in receipt["registered"]
    assert gw.cfg["mcp.servers"][sid] == current
    assert gw.cfg["mcp.servers"]["other"] == {"command": "x"}
