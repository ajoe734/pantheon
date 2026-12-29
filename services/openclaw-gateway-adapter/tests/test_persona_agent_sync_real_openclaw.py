"""Persona agent sync against the real pinned OpenClaw, not a fake that accepts any config.

On 2026-12-09 every hosted ensure failed on keys that OpenClaw 2026.7.1 rejects and the test fakes had
accepted (#8691). Here the real CLI validates each write, and OpenClaw's own tool builder reports which
tools each agent ends up with. Needs Docker; outside CI it runs only if the image is already present.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from integrations.openclaw import persona_agent_sync as sync
from scripts.disposable_container import label_args

HISTORICAL_TWO_SERVERS = ("pantheon-market-data-mcp", "pantheon-research-authority-mcp")
WORKER_SERVER_ID = "pantheon-research-worker-gateway-mcp"
REDACTED_MARKER = "__OPENCLAW_REDACTED__"
ALL_THREE_MCP_ENV = {
    "PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED": "true",
    "PERSONA_MARKET_DATA_MCP_ENABLED": "true",
    "PERSONA_MARKET_DATA_OWNER_APPROVED": "true",
    "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true",
    "PERSONA_RESEARCH_BACKTEST_ENABLED": "true",
    "PERSONA_QUANTLIB_PRICING_ENABLED": "true",
    "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED": "true",
}
MCP_SEED_META = {"lastTouchedVersion": "2026.7.1", "lastTouchedAt": "2026-12-27T18:00:00.000Z"}

IMAGE = (
    "ghcr.io/openclaw/openclaw:2026.7.1"
    "@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
)
CONFIG = "/home/node/.openclaw/openclaw.json"
OLD, NEW, SPARE = "fx-a/model-old", "fx-a/model-new", "fx-b/model-spare"
V3 = sync.DEFAULT_P0C_V3_ACTIVE_PERSONA_IDS[0]
ORDINARY, SERVANT = "persona-ordinary", "agora-servant-x"
SEED = {
    "agents": {
        "defaults": {"model": {"primary": NEW, "fallbacks": [SPARE]}, "models": {OLD: {}, NEW: {}, SPARE: {}}},
        "list": [
            {"id": "main"},
            {"id": SERVANT, "model": {"primary": OLD, "fallbacks": []}},
            {"id": ORDINARY, "model": {"primary": OLD, "fallbacks": []}, "tools": sync.PERSONA_AGENT_TOOL_PROFILE},
            {"id": "consult-x", "tools": {"allow": [], "deny": ["*"]}},
            {"id": V3, "model": {"primary": OLD, "fallbacks": []}, "tools": sync.PERSONA_AGENT_TOOL_PROFILE},
        ],
    },
    "tools": {"toolSearch": sync.TOP_LEVEL_TOOL_SEARCH},
}
# OpenClaw's own builder, with the flag its runner sets while tools.toolSearch is enabled.
VISIBLE_TOOLS_JS = """
const fs = require("fs");
const file = fs.readdirSync("/app/dist").find((name) => /^agent-tools-.*[.]js$/.test(name));
import("/app/dist/" + file).then((mod) => {
  const build = Object.values(mod).find((fn) => fn.name === "createOpenClawCodingTools");
  const config = JSON.parse(fs.readFileSync(process.argv[1], "utf8"));
  const out = {};
  for (const { id } of config.agents.list) {
    out[id] = build({ config, agentId: id, sessionKey: `agent:${id}:main`, workspaceDir: "/tmp",
                      includeToolSearchControls: true }).map((tool) => tool.name);
  }
  fs.writeSync(1, "RESULT" + JSON.stringify(out) + "\\n");
  process.exit(0);
});
"""


@pytest.fixture(scope="module")
def gateway():
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, check=False).returncode != 0:
        if os.getenv("CI") != "true":
            pytest.skip(f"{IMAGE} is not present; docker pull it to run this test")
        if subprocess.run(["docker", "pull", "-q", IMAGE], capture_output=True, check=False, timeout=240).returncode != 0:
            pytest.skip("the pinned OpenClaw image could not be pulled")
    name = f"persona-sync-real-{uuid.uuid4().hex[:10]}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "--network", "none", *label_args("persona-sync-real-openclaw"),
         "--entrypoint", "sleep", IMAGE, "900"], check=True, capture_output=True,
    )
    try:
        yield name
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, check=False)


def _exec(name, args, stdin=None):
    return subprocess.run(["docker", "exec", "-i", name, *args], input=stdin, capture_output=True, text=True, timeout=120)


def _visible_tools(name):
    proc = _exec(name, ["node", "-e", VISIBLE_TOOLS_JS, CONFIG])
    line = next((row for row in proc.stdout.splitlines() if row.startswith("RESULT")), None)
    assert line, (proc.stdout + proc.stderr)[-2000:]
    return {agent: set(tools) for agent, tools in json.loads(line[len("RESULT"):]).items()}


def test_default_model_move_and_tool_search_scope_hold_on_real_openclaw(gateway, tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    monkeypatch.delenv(sync.ENV_PERSONA_NATIVE_V3_ENABLED, raising=False)
    monkeypatch.delenv(sync.ENV_PERSONA_NATIVE_V3_PERSONA_IDS, raising=False)
    seeded = _exec(gateway, ["sh", "-c", f"mkdir -p $(dirname {CONFIG}) && cat > {CONFIG}"], json.dumps(SEED))
    assert seeded.returncode == 0, seeded.stderr

    controls = {"tool_search", "tool_describe", "tool_call"}
    before = _visible_tools(gateway)
    # The defect: the global switch reaches agents that never asked for it, allow list or not.
    assert controls <= before["main"] and controls <= before[SERVANT] and controls <= before[ORDINARY]

    report = sync.sync_persona_agents(
        [{"persona_id": V3, "name": "V3", "mandate": "m", "tenant_id": "t"}],
        runner=lambda args: _exec(gateway, args),
        soul_writer=lambda *_: None,
        runtime_policy=sync.persona_agent_runtime_policy(),
    )
    assert report.failed == [] and report.updated == [V3]

    validated = _exec(gateway, ["openclaw", "config", "validate"])
    assert validated.returncode == 0, validated.stdout + validated.stderr
    config = json.loads(_exec(gateway, ["cat", CONFIG]).stdout)
    agents = {row["id"]: row for row in config["agents"]["list"]}
    assert agents[V3]["model"] == {"primary": NEW, "fallbacks": [SPARE]}
    assert agents[SERVANT]["model"]["primary"] == OLD  # only the synced persona moves

    after = _visible_tools(gateway)
    assert controls <= after[V3]
    for agent in ("main", SERVANT, ORDINARY, "consult-x"):
        assert after[agent] == before[agent] - set(sync.TOOL_SEARCH_CONTROL_TOOLS), agent


def _load_adapter_main():
    adapter_dir = str(Path(__file__).resolve().parents[1])
    sys.path.insert(0, adapter_dir)
    try:
        return importlib.import_module("main")
    finally:
        sys.path.pop(0)


def _canonical_sha256(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _write_config(gateway, payload):
    proc = _exec(
        gateway,
        ["sh", "-c", f"mkdir -p $(dirname {CONFIG}) && cat > {CONFIG}"],
        json.dumps(payload, indent=2) + "\n",
    )
    assert proc.returncode == 0, proc.stderr


def _read_raw_config_text(gateway):
    proc = _exec(gateway, ["cat", CONFIG])
    if proc.returncode != 0:
        raise RuntimeError("raw_config_unavailable")
    return proc.stdout


def _flags_only_entry(server_id, env):
    entry = sync.build_governed_mcp_server_entry(server_id, env)
    return {**entry, "env": {k: v for k, v in entry["env"].items() if k not in sync.MCP_BROKER_REFS}}


def _fictional_sample_env():
    return {
        "PERSONA_TOOL_BROKER_TOKEN": uuid.uuid4().hex,
        "PERSONA_TOOL_BROKER_URL": f"http://fixture-{uuid.uuid4().hex}.invalid",
    }


def _make_mcp_runner(
    gateway,
    sample_env,
    *,
    raw_read=True,
    cli_env_keys=("PERSONA_TOOL_BROKER_TOKEN",),
    write_log=None,
    fail_set_on_call=None,
):
    set_calls = 0

    def cli(args, *, raw_read=raw_read):
        nonlocal set_calls
        if raw_read and args[:3] == ["openclaw", "config", "get"] and len(args) >= 4:
            path = args[3]
            if path in ("mcp.servers", "agents.list"):
                raw = _exec(gateway, ["cat", CONFIG])
                assert not any(v in raw.stdout for v in sample_env.values())
                if raw.returncode != 0:
                    return subprocess.CompletedProcess(args, raw.returncode, "", raw.stderr)
                parsed = json.loads(raw.stdout)
                if not isinstance(parsed, dict) or "$include" in parsed:
                    raise RuntimeError("gateway_mcp_raw_config_unavailable")
                if path == "mcp.servers":
                    mcp = parsed.get("mcp", {})
                    if not isinstance(mcp, dict) or "$include" in mcp:
                        raise RuntimeError("gateway_mcp_raw_config_unavailable")
                    servers = sync.checked_mcp_servers(mcp.get("servers", {}))
                    if "$include" in servers:
                        raise RuntimeError("gateway_mcp_raw_config_unavailable")
                    return subprocess.CompletedProcess(args, 0, json.dumps(servers), "")
                agents = parsed.get("agents", {})
                if not isinstance(agents, dict) or "$include" in agents:
                    raise RuntimeError("agents_list_unreadable")
                return subprocess.CompletedProcess(args, 0, json.dumps(agents.get("list", [])), "")
        if args[:3] == ["openclaw", "config", "set"]:
            set_calls += 1
            if write_log is not None:
                write_log.append(list(args))
            if fail_set_on_call is not None and set_calls == fail_set_on_call:
                return subprocess.CompletedProcess(args, 1, "", "injected_write_failure")
        env = {k: v for k, v in sample_env.items() if k in cli_env_keys}
        out = _exec(gateway, ["env", *(f"{k}={v}" for k, v in env.items()), *args])
        assert not any(v in out.stdout + out.stderr for v in sample_env.values())
        return out

    return cli


def _legacy_two_server_reconcile(runner, env):
    """Reproduce 1c0f69fc9c's 2-server flags-only reconcile that treats the worker as foreign."""
    got = runner(["openclaw", "config", "get", "mcp.servers", "--json"])
    assert got.returncode == 0, got.stderr
    current = json.loads((got.stdout or "").strip() or "{}")
    updated = {name: value for name, value in current.items() if name not in HISTORICAL_TWO_SERVERS}
    for sid in HISTORICAL_TWO_SERVERS:
        updated[sid] = _flags_only_entry(sid, env)
    put = runner([
        "openclaw", "config", "set", "mcp.servers",
        json.dumps(updated, sort_keys=True, separators=(",", ":")),
        "--strict-json", "--replace",
    ])
    assert put.returncode == 0, put.stderr
    return updated


class RecoveryRefusal(RuntimeError):
    """Fail-closed refusal carrying only fixed labels and rollback state."""

    def __init__(self, reason: str, *, rolled_back: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.rolled_back = rolled_back


def _parse_raw_openclaw_config(read_raw_config):
    try:
        parsed = json.loads(read_raw_config())
    except Exception as exc:  # noqa: BLE001
        raise RecoveryRefusal("raw_config_unavailable") from exc
    if not isinstance(parsed, dict) or "$include" in parsed:
        raise RecoveryRefusal("raw_config_unavailable")
    mcp = parsed.get("mcp", {})
    agents_cfg = parsed.get("agents", {})
    if not isinstance(mcp, dict) or "$include" in mcp:
        raise RecoveryRefusal("raw_config_unavailable")
    if not isinstance(agents_cfg, dict) or "$include" in agents_cfg:
        raise RecoveryRefusal("raw_config_unavailable")
    servers = mcp.get("servers", {})
    agents = agents_cfg.get("list")
    if not isinstance(servers, dict) or "$include" in servers or not isinstance(agents, list):
        raise RecoveryRefusal("raw_config_unavailable")
    return servers, agents


def _one_time_existing_owner_worker_recovery(
    *,
    read_raw_config,
    raw_runner,
    env,
    provenance_verified,
    code_digests_verified,
    expected_release_pair,
    get_release_pair,
    pre_servers_sha256,
    pre_agents_sha256,
    reconcile_fn=sync.ensure_governed_mcp_servers,
):
    """Exact one-time existing-owner recovery & failure rollback documented in 09_DEPLOYMENT_AND_ROLLBACK.md."""
    if not provenance_verified:
        raise RecoveryRefusal("provenance_unverified")
    if not code_digests_verified:
        raise RecoveryRefusal("code_digests_unverified")
    if get_release_pair() != expected_release_pair:
        raise RecoveryRefusal("release_pair_mismatch")

    with sync.agent_registry_lock():
        servers, agents = _parse_raw_openclaw_config(read_raw_config)
        if get_release_pair() != expected_release_pair:
            raise RecoveryRefusal("release_pair_mismatch")
        if _canonical_sha256(servers) != pre_servers_sha256 or _canonical_sha256(agents) != pre_agents_sha256:
            raise RecoveryRefusal("concurrent_config_change")
        if sync.governed_mcp_activation(env) != {sid: True for sid in sync.GOVERNED_MCP_SERVERS}:
            raise RecoveryRefusal("activation_policy_mismatch")
        if set(servers) != set(sync.GOVERNED_MCP_SERVERS):
            raise RecoveryRefusal("governed_set_mismatch")

        expected = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
        for sid in HISTORICAL_TWO_SERVERS:
            if (
                servers[sid] != _flags_only_entry(sid, env)
                or sync.governed_mcp_shape_mismatches(sid, servers[sid]) != []
            ):
                raise RecoveryRefusal("legacy_entry_mismatch")

        expected_poisoned_worker = copy.deepcopy(expected[WORKER_SERVER_ID])
        expected_poisoned_worker["env"]["PERSONA_TOOL_BROKER_TOKEN"] = REDACTED_MARKER
        if (
            sync.governed_mcp_shape_mismatches(WORKER_SERVER_ID, servers[WORKER_SERVER_ID]) != ["broker_refs"]
            or servers[WORKER_SERVER_ID] != expected_poisoned_worker
        ):
            raise RecoveryRefusal("worker_shape_mismatch")

        if sync.deny_all_agent_violations(agents) != []:
            raise RecoveryRefusal("deny_all_violation_present")

        previous_servers = copy.deepcopy(servers)
        staged_servers = copy.deepcopy(servers)
        staged_servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = (
            sync.MCP_BROKER_REFS["PERSONA_TOOL_BROKER_TOKEN"]
        )
        write_proc = raw_runner([
            "openclaw", "config", "set", "mcp.servers",
            json.dumps(staged_servers, sort_keys=True, separators=(",", ":")),
            "--strict-json", "--replace",
        ])
        if write_proc.returncode != 0:
            still_servers, _ = _parse_raw_openclaw_config(read_raw_config)
            if _canonical_sha256(still_servers) != pre_servers_sha256:
                raise RecoveryRefusal("recovery_write_partial_state")
            raise RecoveryRefusal("recovery_write_failed", rolled_back=False)

        def _rollback(reason: str) -> None:
            rb_proc = raw_runner([
                "openclaw", "config", "set", "mcp.servers",
                json.dumps(previous_servers, sort_keys=True, separators=(",", ":")),
                "--strict-json", "--replace",
            ])
            if rb_proc.returncode != 0:
                raise RecoveryRefusal("rollback_failed", rolled_back=False)
            restored_servers, _ = _parse_raw_openclaw_config(read_raw_config)
            if _canonical_sha256(restored_servers) != pre_servers_sha256:
                raise RecoveryRefusal("rollback_failed", rolled_back=False)
            raise RecoveryRefusal(reason, rolled_back=True)

        try:
            staged_readback, _ = _parse_raw_openclaw_config(read_raw_config)
            sync.checked_mcp_servers(staged_readback)
            if staged_readback != staged_servers:
                _rollback("recovery_stage_readback_mismatch")
        except RecoveryRefusal:
            raise
        except Exception:  # noqa: BLE001
            _rollback("recovery_stage_readback_mismatch")

        try:
            receipt = reconcile_fn(raw_runner, env=env)
        except Exception:  # noqa: BLE001
            _rollback("post_recovery_reconcile_failed")

        post_servers, post_agents = _parse_raw_openclaw_config(read_raw_config)
        if (
            post_servers != expected
            or _canonical_sha256(post_agents) != pre_agents_sha256
            or sync.deny_all_agent_violations(post_agents) != []
            or get_release_pair() != expected_release_pair
        ):
            _rollback("post_recovery_invariant_violation")

        return {
            "recovered": True,
            "registered": list(receipt.get("registered") or []),
            "unchanged": list(receipt.get("unchanged") or []),
            "server_count": len(post_servers),
            "pre_servers_sha256": pre_servers_sha256,
            "post_servers_sha256": _canonical_sha256(post_servers),
            "agents_unchanged": True,
            "deny_all_violations": 0,
        }


def test_mcp_config_roundtrip_never_exposes_resolved_settings(gateway, tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    sample = _fictional_sample_env()
    seed = {
        "agents": {"list": [{"id": "main"}, {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}}]},
        "meta": dict(MCP_SEED_META),
    }
    _write_config(gateway, seed)
    cli = _make_mcp_runner(gateway, sample, raw_read=True)

    receipt = sync.ensure_governed_mcp_servers(cli, env={**ALL_THREE_MCP_ENV, **sample})
    assert len(receipt["registered"]) == 3
    assert set(receipt["registered"]) == set(sync.GOVERNED_MCP_SERVERS)
    assert not any(v in json.dumps(receipt) for v in sample.values())

    raw_text = _read_raw_config_text(gateway)
    assert not any(v in raw_text for v in sample.values())
    raw_servers = json.loads(raw_text)["mcp"]["servers"]
    for sid in sync.GOVERNED_MCP_SERVERS:
        for ref_key, ref_val in sync.MCP_BROKER_REFS.items():
            assert raw_servers[sid]["env"][ref_key] == ref_val

    read = cli(["openclaw", "config", "get", "mcp.servers", "--json"], raw_read=False)
    assert read.returncode == 0 and set(json.loads(read.stdout)) == set(sync.GOVERNED_MCP_SERVERS)


def test_rollback_from_three_to_two_servers_reproduces_worker_redaction_and_controls(
    gateway, tmp_path, monkeypatch
):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    for key, val in ALL_THREE_MCP_ENV.items():
        monkeypatch.setenv(key, val)
    sample = _fictional_sample_env()
    env = {**ALL_THREE_MCP_ENV, **sample}
    agents = [{"id": "main"}, {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}}]
    original_servers = {sid: _flags_only_entry(sid, env) for sid in HISTORICAL_TWO_SERVERS}
    expected_three = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}

    _write_config(gateway, {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": original_servers}})
    orig_bytes = len(_read_raw_config_text(gateway).encode("utf-8"))

    raw_cli = _make_mcp_runner(gateway, sample, raw_read=True)
    upgrade_receipt = sync.ensure_governed_mcp_servers(raw_cli, env=env)
    assert set(upgrade_receipt["registered"]) == set(sync.GOVERNED_MCP_SERVERS)
    upgrade_raw = _read_raw_config_text(gateway)
    upgrade_bytes = len(upgrade_raw.encode("utf-8"))
    assert upgrade_bytes - orig_bytes == 813

    # Historical Compose key shape: Adapter CLI env carries only PERSONA_TOOL_BROKER_TOKEN (URL absent).
    legacy_cli_writes = []
    legacy_cli = _make_mcp_runner(
        gateway, sample, raw_read=False, cli_env_keys=("PERSONA_TOOL_BROKER_TOKEN",), write_log=legacy_cli_writes
    )
    _legacy_two_server_reconcile(legacy_cli, env)
    assert len(legacy_cli_writes) == 1
    rollback_raw = _read_raw_config_text(gateway)
    rollback_bytes = len(rollback_raw.encode("utf-8"))
    assert rollback_bytes - upgrade_bytes == -297
    assert not any(v in rollback_raw for v in sample.values())

    poisoned = json.loads(rollback_raw)["mcp"]["servers"]
    assert set(poisoned) == set(sync.GOVERNED_MCP_SERVERS)
    for sid in HISTORICAL_TWO_SERVERS:
        assert poisoned[sid] == original_servers[sid]
    assert poisoned[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_URL_SECRET"] == (
        sync.MCP_BROKER_REFS["PERSONA_TOOL_BROKER_URL_SECRET"]
    )
    assert poisoned[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] == REDACTED_MARKER

    # Normal reader, automatic reconciler, and HTTP readback all refuse with 0 writes.
    guarded_writes = []
    guarded_cli = _make_mcp_runner(gateway, sample, raw_read=True, write_log=guarded_writes)
    with pytest.raises(sync.GovernedMcpShapeError, match="^invalid_governed_mcp_server$") as caught:
        sync.checked_mcp_servers(poisoned)
    assert (caught.value.server_id, caught.value.shape) == (WORKER_SERVER_ID, "broker_refs")
    with pytest.raises(sync.GovernedMcpShapeError, match="^invalid_governed_mcp_server$") as caught_reconcile:
        sync.ensure_governed_mcp_servers(guarded_cli, env=env)
    assert (caught_reconcile.value.server_id, caught_reconcile.value.shape) == (WORKER_SERVER_ID, "broker_refs")
    assert guarded_writes == []
    assert _read_raw_config_text(gateway) == rollback_raw

    adapter_main = _load_adapter_main()
    monkeypatch.setattr(adapter_main, "_gateway_state_agent_runner", guarded_cli)
    resp = adapter_main.readback_governed_mcp_servers_http()
    assert resp.status_code == 503
    body = json.loads(resp.body)
    assert body["reason"] == "invalid_governed_mcp_server"
    assert body["server_id"] == WORKER_SERVER_ID
    assert body["shape"] == "broker_refs"
    assert not any(v in resp.body.decode("utf-8") for v in sample.values())

    # Counterfactual control: supplying both fictional URL and token redacts BOTH references (-302 bytes).
    _write_config(gateway, {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": expected_three}})
    cf_base_bytes = len(_read_raw_config_text(gateway).encode("utf-8"))
    cf_cli = _make_mcp_runner(
        gateway, sample, raw_read=False, cli_env_keys=("PERSONA_TOOL_BROKER_TOKEN", "PERSONA_TOOL_BROKER_URL")
    )
    _legacy_two_server_reconcile(cf_cli, env)
    cf_raw = _read_raw_config_text(gateway)
    assert len(cf_raw.encode("utf-8")) - cf_base_bytes == -302
    cf_worker_env = json.loads(cf_raw)["mcp"]["servers"][WORKER_SERVER_ID]["env"]
    assert cf_worker_env["PERSONA_TOOL_BROKER_URL_SECRET"] == REDACTED_MARKER
    assert cf_worker_env["PERSONA_TOOL_BROKER_TOKEN"] == REDACTED_MARKER

    # Positive control: legacy 2-server rollback reading raw JSON keeps both unresolved refs intact.
    _write_config(gateway, {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": expected_three}})
    pos_cli = _make_mcp_runner(gateway, sample, raw_read=True)
    _legacy_two_server_reconcile(pos_cli, env)
    pos_servers = json.loads(_read_raw_config_text(gateway))["mcp"]["servers"]
    for ref_key, ref_val in sync.MCP_BROKER_REFS.items():
        assert pos_servers[WORKER_SERVER_ID]["env"][ref_key] == ref_val
    assert sync.checked_mcp_servers(pos_servers) == pos_servers
    restored = sync.ensure_governed_mcp_servers(pos_cli, env=env)
    assert set(restored["registered"]) == set(HISTORICAL_TWO_SERVERS)
    assert json.loads(_read_raw_config_text(gateway))["mcp"]["servers"] == expected_three


def test_one_time_existing_owner_recovery_and_failure_rollback_on_real_openclaw(
    gateway, tmp_path, monkeypatch
):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    for key, val in ALL_THREE_MCP_ENV.items():
        monkeypatch.setenv(key, val)
    sample = _fictional_sample_env()
    env = {**ALL_THREE_MCP_ENV, **sample}
    expected_three = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
    persona_tools = json.loads(json.dumps(sync.PERSONA_AGENT_TOOL_PROFILE))
    agents = [
        {"id": "main"},
        {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}},
        {"id": "persona-a", "tools": persona_tools},
    ]
    sidecar_path = tmp_path / sync.GOVERNANCE_METADATA_FILENAME
    sidecar_doc = {
        "version": 1,
        "agents": {
            "persona-a": {
                "openclaw_tools_digest": sync.openclaw_tools_digest(persona_tools),
                "pantheon_tool_grants": {"market_data_get_snapshot": {"governance_decision_id": "dec-fixture-1"}},
            }
        },
    }
    sidecar_path.write_text(json.dumps(sidecar_doc, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    sidecar_before = sidecar_path.read_bytes()

    _write_config(gateway, {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": expected_three}})
    legacy_cli = _make_mcp_runner(gateway, sample, raw_read=False, cli_env_keys=("PERSONA_TOOL_BROKER_TOKEN",))
    _legacy_two_server_reconcile(legacy_cli, env)
    pre_cfg = json.loads(_read_raw_config_text(gateway))
    pre_servers_sha = _canonical_sha256(pre_cfg["mcp"]["servers"])
    pre_agents_sha = _canonical_sha256(pre_cfg["agents"]["list"])
    pair = {"frontend": "fe-fixture-1", "backend": "be-fixture-1", "pair": "pair-fixture-1"}

    adapter_main = _load_adapter_main()
    raw_cli = _make_mcp_runner(gateway, sample, raw_read=True)
    monkeypatch.setattr(adapter_main, "_gateway_state_agent_runner", raw_cli)
    assert adapter_main.readback_governed_mcp_servers_http().status_code == 503
    with pytest.raises(sync.GovernedMcpShapeError, match="^invalid_governed_mcp_server$"):
        sync.ensure_governed_mcp_servers(raw_cli, env=env)

    # Failure rollback check 1: staged write fails before mutating config.
    fail_write_cli = _make_mcp_runner(gateway, sample, raw_read=True, fail_set_on_call=1)
    with pytest.raises(RecoveryRefusal, match="^recovery_write_failed$") as exc1:
        _one_time_existing_owner_worker_recovery(
            read_raw_config=lambda: _read_raw_config_text(gateway),
            raw_runner=fail_write_cli,
            env=env,
            provenance_verified=True,
            code_digests_verified=True,
            expected_release_pair=pair,
            get_release_pair=lambda: dict(pair),
            pre_servers_sha256=pre_servers_sha,
            pre_agents_sha256=pre_agents_sha,
        )
    assert exc1.value.rolled_back is False
    assert _canonical_sha256(json.loads(_read_raw_config_text(gateway))["mcp"]["servers"]) == pre_servers_sha

    # Failure rollback check 2: reconcile throws after staged single-field write -> auto rollback restores pre-state.
    def failing_reconcile(_runner, *, env):
        raise RuntimeError("injected_reconcile_failure")

    with pytest.raises(RecoveryRefusal, match="^post_recovery_reconcile_failed$") as exc2:
        _one_time_existing_owner_worker_recovery(
            read_raw_config=lambda: _read_raw_config_text(gateway),
            raw_runner=raw_cli,
            env=env,
            provenance_verified=True,
            code_digests_verified=True,
            expected_release_pair=pair,
            get_release_pair=lambda: dict(pair),
            pre_servers_sha256=pre_servers_sha,
            pre_agents_sha256=pre_agents_sha,
            reconcile_fn=failing_reconcile,
        )
    assert exc2.value.rolled_back is True
    after_rb = json.loads(_read_raw_config_text(gateway))
    assert _canonical_sha256(after_rb["mcp"]["servers"]) == pre_servers_sha
    assert _canonical_sha256(after_rb["agents"]["list"]) == pre_agents_sha
    assert adapter_main.readback_governed_mcp_servers_http().status_code == 503
    assert sidecar_path.read_bytes() == sidecar_before

    # Real one-time existing-owner recovery using unmodified ensure_governed_mcp_servers.
    outcome = _one_time_existing_owner_worker_recovery(
        read_raw_config=lambda: _read_raw_config_text(gateway),
        raw_runner=raw_cli,
        env=env,
        provenance_verified=True,
        code_digests_verified=True,
        expected_release_pair=pair,
        get_release_pair=lambda: dict(pair),
        pre_servers_sha256=pre_servers_sha,
        pre_agents_sha256=pre_agents_sha,
    )
    assert outcome["recovered"] is True
    assert set(outcome["registered"]) == set(HISTORICAL_TWO_SERVERS)
    assert outcome["server_count"] == 3
    assert outcome["agents_unchanged"] is True and outcome["deny_all_violations"] == 0
    assert not any(v in json.dumps(outcome) for v in sample.values())

    # Idempotent second reconcile performs 0 writes.
    idem_writes = []
    idem_cli = _make_mcp_runner(gateway, sample, raw_read=True, write_log=idem_writes)
    idem = sync.ensure_governed_mcp_servers(idem_cli, env=env)
    assert idem_writes == []
    assert idem["registered"] == [] and idem["removed"] == []
    assert idem["unchanged"] == sorted(sync.GOVERNED_MCP_SERVERS)

    # Normal HTTP readback passes with all 3 active and registered, 0 deny-all violations, no secret leaks.
    rb_resp = adapter_main.readback_governed_mcp_servers_http()
    assert rb_resp.status_code == 200
    rb_body = json.loads(rb_resp.body)
    assert rb_body["status"] == "ok"
    assert rb_body["desired_active"] == {sid: True for sid in sync.GOVERNED_MCP_SERVERS}
    assert rb_body["registered"] == expected_three
    assert rb_body["deny_all_violations"] == []
    assert not any(v in rb_resp.body.decode("utf-8") for v in sample.values())

    validated = _exec(gateway, ["openclaw", "config", "validate"])
    assert validated.returncode == 0, validated.stdout + validated.stderr
    assert sidecar_path.read_bytes() == sidecar_before
    post_cfg = json.loads(_read_raw_config_text(gateway))
    assert _canonical_sha256(post_cfg["agents"]["list"]) == pre_agents_sha

    # Clean withdrawal: disable only the worker flag and run normal reconcile.
    withdraw_env = {**env, "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "false"}
    withdrawn = sync.ensure_governed_mcp_servers(raw_cli, env=withdraw_env)
    assert withdrawn["removed"] == [WORKER_SERVER_ID]
    remaining = json.loads(_read_raw_config_text(gateway))["mcp"]["servers"]
    assert set(remaining) == set(HISTORICAL_TWO_SERVERS)
    for sid in HISTORICAL_TWO_SERVERS:
        assert remaining[sid] == expected_three[sid]


def _refusal_case_setup(case_name, env, sample):
    expected_three = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
    servers = {sid: _flags_only_entry(sid, env) for sid in HISTORICAL_TWO_SERVERS}
    worker = copy.deepcopy(expected_three[WORKER_SERVER_ID])
    worker["env"]["PERSONA_TOOL_BROKER_TOKEN"] = REDACTED_MARKER
    servers[WORKER_SERVER_ID] = worker
    agents = [{"id": "main"}, {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}}]
    pair = {"frontend": "fe-fix", "backend": "be-fix", "pair": "pair-fix"}
    kwargs = {
        "env": dict(env),
        "provenance_verified": True,
        "code_digests_verified": True,
        "expected_release_pair": dict(pair),
        "get_release_pair": lambda: dict(pair),
        "pre_servers_sha256": _canonical_sha256(servers),
        "pre_agents_sha256": _canonical_sha256(agents),
    }
    raw_override = None
    expected_reason = ""
    if case_name == "provenance_unverified":
        kwargs["provenance_verified"] = False
        expected_reason = "provenance_unverified"
    elif case_name == "code_digests_unverified":
        kwargs["code_digests_verified"] = False
        expected_reason = "code_digests_unverified"
    elif case_name == "release_pair_changed":
        kwargs["get_release_pair"] = lambda: {**pair, "backend": "be-moved"}
        expected_reason = "release_pair_mismatch"
    elif case_name == "concurrent_config_change":
        kwargs["pre_servers_sha256"] = "0" * 64
        expected_reason = "concurrent_config_change"
    elif case_name == "extra_server_present":
        servers["unmanaged-extra"] = {"command": "node", "args": []}
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "governed_set_mismatch"
    elif case_name == "extra_entry_key":
        servers[WORKER_SERVER_ID]["cwd"] = "/tmp"
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "extra_env_key":
        servers[WORKER_SERVER_ID]["env"]["EXTRA_VAR"] = sample["PERSONA_TOOL_BROKER_TOKEN"]
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "command_diff":
        servers[WORKER_SERVER_ID]["command"] = "python3"
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "args_diff":
        servers[WORKER_SERVER_ID]["args"] = [*servers[WORKER_SERVER_ID]["args"], "--extra"]
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "both_refs_redacted":
        servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_URL_SECRET"] = REDACTED_MARKER
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "url_redacted_only":
        servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_URL_SECRET"] = REDACTED_MARKER
        servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = (
            sync.MCP_BROKER_REFS["PERSONA_TOOL_BROKER_TOKEN"]
        )
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "worker_token_expanded":
        servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = sample["PERSONA_TOOL_BROKER_TOKEN"]
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "worker_token_substituted":
        servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = "${OTHER_TOKEN}"
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "other_server_redacted":
        servers["pantheon-market-data-mcp"]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = REDACTED_MARKER
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "legacy_entry_mismatch"
    elif case_name == "activation_worker_disabled":
        kwargs["env"]["PERSONA_RESEARCH_WORKER_MCP_ENABLED"] = "false"
        expected_reason = "activation_policy_mismatch"
    elif case_name == "activation_flag_mismatch":
        servers[WORKER_SERVER_ID]["env"]["PERSONA_RESEARCH_WORKER_MCP_ENABLED"] = "false"
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "worker_shape_mismatch"
    elif case_name == "deny_all_violation_present":
        agents[1]["tools"]["allow"] = ["pantheon-market-data-mcp__market_data_get_snapshot"]
        kwargs["pre_agents_sha256"] = _canonical_sha256(agents)
        expected_reason = "deny_all_violation_present"
    elif case_name == "raw_config_include_directive":
        raw_override = json.dumps({"$include": "other.json", "agents": {"list": agents}, "mcp": {"servers": servers}})
        expected_reason = "raw_config_unavailable"
    elif case_name == "raw_config_unreadable":
        raw_override = "{not-valid-json"
        expected_reason = "raw_config_unavailable"
    else:
        raise AssertionError(f"unknown refusal case: {case_name}")
    cfg_text = raw_override if raw_override is not None else json.dumps(
        {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": servers}},
        indent=2,
    ) + "\n"
    return cfg_text, kwargs, expected_reason


REFUSAL_CASES = (
    "provenance_unverified",
    "code_digests_unverified",
    "release_pair_changed",
    "concurrent_config_change",
    "extra_server_present",
    "extra_entry_key",
    "extra_env_key",
    "command_diff",
    "args_diff",
    "both_refs_redacted",
    "url_redacted_only",
    "worker_token_expanded",
    "worker_token_substituted",
    "other_server_redacted",
    "activation_worker_disabled",
    "activation_flag_mismatch",
    "deny_all_violation_present",
    "raw_config_include_directive",
    "raw_config_unreadable",
)


@pytest.mark.parametrize("case_name", REFUSAL_CASES)
def test_one_time_owner_recovery_refuses_untrusted_or_changed_states(tmp_path, monkeypatch, case_name):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    sample = _fictional_sample_env()
    env = {**ALL_THREE_MCP_ENV, **sample}
    cfg_text, kwargs, expected_reason = _refusal_case_setup(case_name, env, sample)
    cfg_path = tmp_path / "openclaw.json"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    before = cfg_path.read_bytes()
    writes = []

    def no_write_runner(args):
        writes.append(list(args))
        raise AssertionError("recovery must not write when refused")

    with pytest.raises(RecoveryRefusal, match=f"^{expected_reason}$") as caught:
        _one_time_existing_owner_worker_recovery(
            read_raw_config=lambda: cfg_path.read_text(encoding="utf-8"),
            raw_runner=no_write_runner,
            **kwargs,
        )
    assert caught.value.rolled_back is False
    assert writes == []
    assert cfg_path.read_bytes() == before
    assert not any(v in str(caught.value) for v in sample.values())
