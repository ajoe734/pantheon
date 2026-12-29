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
REQUIRED_RELEASE_PAIR_KEYS = ("frontend", "backend", "pair")
REQUIRED_HISTORICAL_MCP_FLAGS = tuple(
    sorted(
        {
            sync.MCP_REGISTRATION_ENABLED_ENV,
            *(
                key
                for spec in sync.GOVERNED_MCP_SERVERS.values()
                for key in (*spec["activation_envs"], spec["owner_approval_env"])
            ),
        }
    )
)
_TRUE_FLAG_VALUES = frozenset({"1", "true", "yes", "on"})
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


def _validated_release_pair(value, *, invalid_reason: str) -> dict[str, str]:
    if not isinstance(value, dict) or set(value.keys()) != set(REQUIRED_RELEASE_PAIR_KEYS):
        raise RecoveryRefusal(invalid_reason, rolled_back=False)
    out: dict[str, str] = {}
    for key in REQUIRED_RELEASE_PAIR_KEYS:
        raw = value.get(key)
        if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
            raise RecoveryRefusal(invalid_reason, rolled_back=False)
        out[key] = raw
    return out


def _historical_all_flags_enabled(env) -> bool:
    return all(str(env.get(key) or "").strip().lower() in _TRUE_FLAG_VALUES for key in REQUIRED_HISTORICAL_MCP_FLAGS)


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
    def _read_release_pair(unavailable_reason: str) -> dict[str, str]:
        try:
            raw_pair = get_release_pair()
        except Exception as exc:  # noqa: BLE001
            raise RecoveryRefusal(unavailable_reason, rolled_back=False) from exc
        return _validated_release_pair(raw_pair, invalid_reason=unavailable_reason)

    if provenance_verified is not True:
        raise RecoveryRefusal("provenance_unverified")
    if code_digests_verified is not True:
        raise RecoveryRefusal("code_digests_unverified")
    expected_pair = _validated_release_pair(expected_release_pair, invalid_reason="release_pair_unavailable")
    if _read_release_pair("release_pair_unavailable") != expected_pair:
        raise RecoveryRefusal("release_pair_mismatch")

    with sync.agent_registry_lock():
        servers, agents = _parse_raw_openclaw_config(read_raw_config)
        if _read_release_pair("release_pair_unavailable") != expected_pair:
            raise RecoveryRefusal("release_pair_mismatch")
        if _canonical_sha256(servers) != pre_servers_sha256 or _canonical_sha256(agents) != pre_agents_sha256:
            raise RecoveryRefusal("concurrent_config_change")
        expected_active = {sid: True for sid in sync.GOVERNED_MCP_SERVERS}
        historical_expected = {
            sid: sync.build_governed_mcp_server_entry(sid, ALL_THREE_MCP_ENV) for sid in sync.GOVERNED_MCP_SERVERS
        }
        historical_legacy = {sid: _flags_only_entry(sid, ALL_THREE_MCP_ENV) for sid in HISTORICAL_TWO_SERVERS}
        if sync.governed_mcp_activation(env) != expected_active or not _historical_all_flags_enabled(env):
            raise RecoveryRefusal("activation_policy_mismatch")
        try:
            env_expected = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
        except Exception as exc:  # noqa: BLE001
            raise RecoveryRefusal("activation_policy_mismatch") from exc
        if env_expected != historical_expected:
            raise RecoveryRefusal("activation_policy_mismatch")
        if set(servers) != set(sync.GOVERNED_MCP_SERVERS):
            raise RecoveryRefusal("governed_set_mismatch")

        expected = historical_expected
        for sid in HISTORICAL_TWO_SERVERS:
            if (
                servers[sid] != historical_legacy[sid]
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

        def _verify_attributable_locked_state(*, attributable_servers, read_error_reason: str):
            try:
                live_servers, live_agents = _parse_raw_openclaw_config(read_raw_config)
                live_pair = _validated_release_pair(get_release_pair(), invalid_reason=read_error_reason)
            except RecoveryRefusal as exc:
                if exc.reason == read_error_reason:
                    raise
                raise RecoveryRefusal(read_error_reason, rolled_back=False) from exc
            except Exception as exc:  # noqa: BLE001
                raise RecoveryRefusal(read_error_reason, rolled_back=False) from exc
            try:
                current_activation = sync.governed_mcp_activation(env)
                all_flags_on = _historical_all_flags_enabled(env)
                current_expected = {
                    sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS
                }
            except Exception as exc:  # noqa: BLE001
                raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False) from exc
            if (
                live_pair != expected_pair
                or current_activation != expected_active
                or not all_flags_on
                or current_expected != expected
                or _canonical_sha256(live_agents) != pre_agents_sha256
                or sync.deny_all_agent_violations(live_agents) != []
                or not any(live_servers == candidate for candidate in attributable_servers)
            ):
                raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False)
            return live_servers, live_agents

        def _guarded_rollback(reason: str, *, attributable_servers) -> None:
            _verify_attributable_locked_state(
                attributable_servers=attributable_servers,
                read_error_reason="rollback_skipped_state_unknown",
            )
            try:
                rb_proc = raw_runner([
                    "openclaw", "config", "set", "mcp.servers",
                    json.dumps(previous_servers, sort_keys=True, separators=(",", ":")),
                    "--strict-json", "--replace",
                ])
            except Exception as exc:  # noqa: BLE001
                raise RecoveryRefusal("rollback_failed", rolled_back=False) from exc
            if rb_proc.returncode != 0:
                raise RecoveryRefusal("rollback_failed", rolled_back=False)
            try:
                restored_servers, restored_agents = _parse_raw_openclaw_config(read_raw_config)
                restored_pair = _validated_release_pair(get_release_pair(), invalid_reason="rollback_failed")
            except Exception as exc:  # noqa: BLE001
                raise RecoveryRefusal("rollback_failed", rolled_back=False) from exc
            if (
                restored_servers != previous_servers
                or _canonical_sha256(restored_servers) != pre_servers_sha256
                or _canonical_sha256(restored_agents) != pre_agents_sha256
                or sync.deny_all_agent_violations(restored_agents) != []
                or restored_pair != expected_pair
            ):
                raise RecoveryRefusal("rollback_failed", rolled_back=False)
            raise RecoveryRefusal(reason, rolled_back=True)

        write_failure = None
        try:
            write_proc = raw_runner([
                "openclaw", "config", "set", "mcp.servers",
                json.dumps(staged_servers, sort_keys=True, separators=(",", ":")),
                "--strict-json", "--replace",
            ])
        except subprocess.TimeoutExpired:
            write_failure = "recovery_write_timeout"
        except Exception:  # noqa: BLE001
            write_failure = "recovery_write_failed"
        else:
            if write_proc.returncode != 0:
                write_failure = "recovery_write_failed"

        if write_failure is not None:
            live_servers, _ = _verify_attributable_locked_state(
                attributable_servers=(previous_servers, staged_servers),
                read_error_reason="post_write_state_unknown",
            )
            if live_servers == previous_servers:
                raise RecoveryRefusal(write_failure, rolled_back=False)
            _guarded_rollback(write_failure, attributable_servers=(staged_servers,))

        staged_live, _ = _verify_attributable_locked_state(
            attributable_servers=(previous_servers, staged_servers),
            read_error_reason="post_stage_readback_unavailable",
        )
        if staged_live == previous_servers:
            raise RecoveryRefusal("recovery_stage_readback_mismatch", rolled_back=False)
        try:
            sync.checked_mcp_servers(staged_live)
        except Exception:  # noqa: BLE001
            _guarded_rollback("recovery_stage_readback_mismatch", attributable_servers=(staged_servers,))

        reconcile_set_attempted = False
        reconcile_set_succeeded = False
        guard_refusal: RecoveryRefusal | None = None
        expected_canonical_json = json.dumps(expected, sort_keys=True, separators=(",", ":"))
        staged_sha256 = _canonical_sha256(staged_servers)
        expected_sha256 = _canonical_sha256(expected)

        def _abort_guard(reason: str, cause: Exception | None = None) -> None:
            nonlocal guard_refusal
            if guard_refusal is not None:
                raise guard_refusal
            err = RecoveryRefusal(reason, rolled_back=False)
            guard_refusal = err
            if cause is not None:
                raise err from cause
            raise err

        def guarded_reconcile_runner(args):
            nonlocal reconcile_set_attempted, reconcile_set_succeeded, guard_refusal
            if guard_refusal is not None:
                raise guard_refusal
            if args[:3] == ["openclaw", "config", "get"]:
                if len(args) < 4 or args[3] not in ("mcp.servers", "agents.list"):
                    _abort_guard("rollback_skipped_state_unknown")
                path = args[3]
                try:
                    proc = raw_runner(args)
                except RecoveryRefusal as exc:
                    if guard_refusal is None:
                        guard_refusal = exc
                    raise guard_refusal
                except sync.GovernedMcpShapeError as exc:
                    _abort_guard("rollback_skipped_concurrent_change", exc)
                except RuntimeError as exc:
                    if str(exc) in ("gateway_mcp_servers_not_object", "ambiguous_governed_mcp_prefix"):
                        _abort_guard("rollback_skipped_concurrent_change", exc)
                    _abort_guard("rollback_skipped_state_unknown", exc)
                except Exception as exc:  # noqa: BLE001
                    _abort_guard("rollback_skipped_state_unknown", exc)
                if getattr(proc, "returncode", None) != 0:
                    _abort_guard("rollback_skipped_state_unknown")
                stdout_val = getattr(proc, "stdout", None)
                if not isinstance(stdout_val, str) or not stdout_val.strip():
                    _abort_guard("rollback_skipped_state_unknown")
                try:
                    seen = json.loads(stdout_val.strip())
                except Exception as exc:  # noqa: BLE001
                    _abort_guard("rollback_skipped_state_unknown", exc)
                if path == "mcp.servers":
                    if not isinstance(seen, dict):
                        _abort_guard("rollback_skipped_concurrent_change")
                    seen_sha256 = _canonical_sha256(seen)
                    if reconcile_set_attempted and not reconcile_set_succeeded:
                        if seen not in (staged_servers, expected) or seen_sha256 not in (staged_sha256, expected_sha256):
                            _abort_guard("rollback_skipped_concurrent_change")
                    else:
                        expected_seen = expected if reconcile_set_succeeded else staged_servers
                        expected_seen_sha256 = expected_sha256 if reconcile_set_succeeded else staged_sha256
                        if seen != expected_seen or seen_sha256 != expected_seen_sha256:
                            _abort_guard("rollback_skipped_concurrent_change")
                else:
                    if (
                        not isinstance(seen, list)
                        or _canonical_sha256(seen) != pre_agents_sha256
                        or sync.deny_all_agent_violations(seen) != []
                    ):
                        _abort_guard("rollback_skipped_concurrent_change")
                return proc
            if args[:3] == ["openclaw", "config", "set"]:
                if (
                    reconcile_set_attempted
                    or len(args) != 7
                    or args[3] != "mcp.servers"
                    or args[5:] != ["--strict-json", "--replace"]
                    or args[4] != expected_canonical_json
                ):
                    _abort_guard("rollback_skipped_concurrent_change")
                try:
                    target_servers = json.loads(args[4])
                except Exception as exc:  # noqa: BLE001
                    _abort_guard("rollback_skipped_concurrent_change", exc)
                if target_servers != expected:
                    _abort_guard("rollback_skipped_concurrent_change")
                try:
                    _verify_attributable_locked_state(
                        attributable_servers=(staged_servers,),
                        read_error_reason="post_write_state_unknown",
                    )
                except RecoveryRefusal as exc:
                    if guard_refusal is None:
                        guard_refusal = exc
                    raise guard_refusal
                reconcile_set_attempted = True
                try:
                    proc = raw_runner(args)
                except RecoveryRefusal as exc:
                    if guard_refusal is None:
                        guard_refusal = exc
                    raise guard_refusal
                reconcile_set_succeeded = proc.returncode == 0
                return proc
            _abort_guard("rollback_skipped_state_unknown")

        try:
            receipt = reconcile_fn(guarded_reconcile_runner, env=env)
        except RecoveryRefusal:
            if guard_refusal is not None:
                raise guard_refusal
            raise
        except Exception:  # noqa: BLE001
            if guard_refusal is not None:
                raise guard_refusal
            if not reconcile_set_attempted:
                attributable = (staged_servers,)
            elif not reconcile_set_succeeded:
                attributable = (staged_servers, expected)
            else:
                attributable = (expected,)
            _guarded_rollback("post_recovery_reconcile_failed", attributable_servers=attributable)
        if guard_refusal is not None:
            raise guard_refusal

        try:
            post_servers, post_agents = _parse_raw_openclaw_config(read_raw_config)
            post_pair = _validated_release_pair(get_release_pair(), invalid_reason="post_reconcile_readback_unavailable")
        except Exception as exc:  # noqa: BLE001
            raise RecoveryRefusal("post_reconcile_readback_unavailable", rolled_back=False) from exc
        if (
            post_pair != expected_pair
            or sync.governed_mcp_activation(env) != expected_active
            or not _historical_all_flags_enabled(env)
            or {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS} != expected
            or _canonical_sha256(post_agents) != pre_agents_sha256
            or sync.deny_all_agent_violations(post_agents) != []
        ):
            raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False)
        if not reconcile_set_attempted:
            if post_servers == staged_servers:
                _guarded_rollback("post_recovery_invariant_violation", attributable_servers=(staged_servers,))
            raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False)
        if not reconcile_set_succeeded:
            if post_servers in (staged_servers, expected):
                _guarded_rollback("post_recovery_invariant_violation", attributable_servers=(staged_servers, expected))
            raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False)
        if post_servers != expected:
            raise RecoveryRefusal("rollback_skipped_concurrent_change", rolled_back=False)
        try:
            sync.checked_mcp_servers(post_servers)
        except Exception:  # noqa: BLE001
            _guarded_rollback("post_recovery_invariant_violation", attributable_servers=(expected,))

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

    # Failure rollback check 3 (real pinned OpenClaw): external server inserted after reconcile write
    # and before exception stops rollback with 0 rollback writes and preserves the external entry.
    real_concurrent_writes = []
    real_concurrent_cli = _make_mcp_runner(gateway, sample, raw_read=True, write_log=real_concurrent_writes)
    foreign_entry = {"command": "node", "args": ["foreign.js"], "env": {}}

    def reconcile_then_foreign_insert(runner, *, env):
        sync.ensure_governed_mcp_servers(runner, env=env)
        cur = json.loads(_read_raw_config_text(gateway))
        cur["mcp"]["servers"]["unmanaged-extra"] = copy.deepcopy(foreign_entry)
        _write_config(gateway, cur)
        raise RuntimeError("injected_post_reconcile_failure")

    with pytest.raises(RecoveryRefusal, match="^rollback_skipped_concurrent_change$") as exc3:
        _one_time_existing_owner_worker_recovery(
            read_raw_config=lambda: _read_raw_config_text(gateway),
            raw_runner=real_concurrent_cli,
            env=env,
            provenance_verified=True,
            code_digests_verified=True,
            expected_release_pair=pair,
            get_release_pair=lambda: dict(pair),
            pre_servers_sha256=pre_servers_sha,
            pre_agents_sha256=pre_agents_sha,
            reconcile_fn=reconcile_then_foreign_insert,
        )
    assert exc3.value.rolled_back is False
    assert len(real_concurrent_writes) == 2
    after_concurrent = json.loads(_read_raw_config_text(gateway))
    assert after_concurrent["mcp"]["servers"]["unmanaged-extra"] == foreign_entry
    for sid, entry in expected_three.items():
        assert after_concurrent["mcp"]["servers"][sid] == entry
    assert _canonical_sha256(after_concurrent["agents"]["list"]) == pre_agents_sha
    assert sidecar_path.read_bytes() == sidecar_before
    # Restore poisoned baseline before failure rollback check 4.
    _write_config(gateway, pre_cfg)

    # Failure rollback check 4 (real pinned OpenClaw + real adapter _DEFAULT_GATEWAY_STATE_AGENT_RUNNER):
    # transient worker command drift observed on the 2nd get mcp.servers raises GovernedMcpShapeError
    # from main.py checked_mcp_servers; restoring expected in finally must NOT authorize a 3rd CLI set.
    adapter_state_dir = tmp_path / "adapter-state"
    adapter_state_dir.mkdir()
    adapter_cfg_path = adapter_state_dir / "openclaw.json"
    adapter_cfg_path.write_text(_read_raw_config_text(gateway), encoding="utf-8")
    real_shape_writes = []
    real_shape_get_mcp_calls = 0

    def real_adapter_shape_runner(args):
        nonlocal real_shape_get_mcp_calls
        if args[:3] == ["openclaw", "config", "set"]:
            real_shape_writes.append(list(args))
            out = _exec(
                gateway,
                ["env", f"PERSONA_TOOL_BROKER_TOKEN={sample['PERSONA_TOOL_BROKER_TOKEN']}", *args],
            )
            assert not any(v in out.stdout + out.stderr for v in sample.values())
            adapter_cfg_path.write_text(_read_raw_config_text(gateway), encoding="utf-8")
            return out
        if args == ["openclaw", "config", "get", "mcp.servers", "--json"]:
            real_shape_get_mcp_calls += 1
            if real_shape_get_mcp_calls == 2:
                drifted = json.loads(adapter_cfg_path.read_text(encoding="utf-8"))
                drifted["mcp"]["servers"][WORKER_SERVER_ID]["command"] = "python3"
                adapter_cfg_path.write_text(json.dumps(drifted, indent=2) + "\n", encoding="utf-8")
                try:
                    return adapter_main._DEFAULT_GATEWAY_STATE_AGENT_RUNNER(args)
                finally:
                    adapter_cfg_path.write_text(_read_raw_config_text(gateway), encoding="utf-8")
        return adapter_main._DEFAULT_GATEWAY_STATE_AGENT_RUNNER(args)

    with monkeypatch.context() as mp:
        mp.setattr(adapter_main, "_OPENCLAW_AGENT_STATE_DIR", adapter_state_dir)
        mp.setattr(adapter_main, "_gateway_state_agent_runner", adapter_main._DEFAULT_GATEWAY_STATE_AGENT_RUNNER)
        with pytest.raises(RecoveryRefusal, match="^rollback_skipped_concurrent_change$") as exc4:
            _one_time_existing_owner_worker_recovery(
                read_raw_config=lambda: _read_raw_config_text(gateway),
                raw_runner=real_adapter_shape_runner,
                env=env,
                provenance_verified=True,
                code_digests_verified=True,
                expected_release_pair=pair,
                get_release_pair=lambda: dict(pair),
                pre_servers_sha256=pre_servers_sha,
                pre_agents_sha256=pre_agents_sha,
            )
        assert exc4.value.rolled_back is False
        assert real_shape_get_mcp_calls == 2
        assert len(real_shape_writes) == 2
        after_shape = json.loads(_read_raw_config_text(gateway))
        assert after_shape["mcp"]["servers"] == expected_three
        assert _canonical_sha256(after_shape["agents"]["list"]) == pre_agents_sha
        assert sidecar_path.read_bytes() == sidecar_before
        shape_resp = adapter_main.readback_governed_mcp_servers_http()
        assert shape_resp.status_code == 200
        assert not any(v in shape_resp.body.decode("utf-8") for v in sample.values())

    # Restore poisoned baseline before the real happy-path recovery.
    _write_config(gateway, pre_cfg)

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
    elif case_name == "provenance_string_false":
        kwargs["provenance_verified"] = "false"
        expected_reason = "provenance_unverified"
    elif case_name == "provenance_dict_false":
        kwargs["provenance_verified"] = {"verified": False}
        expected_reason = "provenance_unverified"
    elif case_name == "provenance_string_true":
        kwargs["provenance_verified"] = "true"
        expected_reason = "provenance_unverified"
    elif case_name == "provenance_int_one":
        kwargs["provenance_verified"] = 1
        expected_reason = "provenance_unverified"
    elif case_name == "code_digests_unverified":
        kwargs["code_digests_verified"] = False
        expected_reason = "code_digests_unverified"
    elif case_name == "code_digests_string_unknown":
        kwargs["code_digests_verified"] = "unknown"
        expected_reason = "code_digests_unverified"
    elif case_name == "code_digests_dict_false":
        kwargs["code_digests_verified"] = {"verified": False}
        expected_reason = "code_digests_unverified"
    elif case_name == "code_digests_string_true":
        kwargs["code_digests_verified"] = "true"
        expected_reason = "code_digests_unverified"
    elif case_name == "code_digests_int_one":
        kwargs["code_digests_verified"] = 1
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
    elif case_name == "release_pair_both_none":
        kwargs["expected_release_pair"] = None
        kwargs["get_release_pair"] = lambda: None
        expected_reason = "release_pair_unavailable"
    elif case_name == "release_pair_both_empty":
        kwargs["expected_release_pair"] = {}
        kwargs["get_release_pair"] = lambda: {}
        expected_reason = "release_pair_unavailable"
    elif case_name == "release_pair_both_missing_backend":
        incomplete = {"frontend": "fe-fix", "pair": "pair-fix"}
        kwargs["expected_release_pair"] = dict(incomplete)
        kwargs["get_release_pair"] = lambda: dict(incomplete)
        expected_reason = "release_pair_unavailable"
    elif case_name == "release_pair_blank_field":
        blank = {"frontend": "fe-fix", "backend": "   ", "pair": "pair-fix"}
        kwargs["expected_release_pair"] = dict(blank)
        kwargs["get_release_pair"] = lambda: dict(blank)
        expected_reason = "release_pair_unavailable"
    elif case_name == "release_pair_live_missing_backend":
        kwargs["get_release_pair"] = lambda: {"frontend": "fe-fix", "pair": "pair-fix"}
        expected_reason = "release_pair_unavailable"
    elif case_name == "release_pair_live_error":
        def _pair_error():
            raise RuntimeError("release_pair_source_down")
        kwargs["get_release_pair"] = _pair_error
        expected_reason = "release_pair_unavailable"
    elif case_name == "activation_quantlib_pricing_disabled_with_matching_legacy_shape":
        kwargs["env"]["PERSONA_QUANTLIB_PRICING_ENABLED"] = "false"
        assert sync.governed_mcp_activation(kwargs["env"]) == {sid: True for sid in sync.GOVERNED_MCP_SERVERS}
        for sid in HISTORICAL_TWO_SERVERS:
            servers[sid] = _flags_only_entry(sid, kwargs["env"])
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "activation_policy_mismatch"
    elif case_name == "activation_research_backtest_disabled_with_matching_legacy_shape":
        kwargs["env"]["PERSONA_RESEARCH_BACKTEST_ENABLED"] = "false"
        assert sync.governed_mcp_activation(kwargs["env"]) == {sid: True for sid in sync.GOVERNED_MCP_SERVERS}
        for sid in HISTORICAL_TWO_SERVERS:
            servers[sid] = _flags_only_entry(sid, kwargs["env"])
        kwargs["pre_servers_sha256"] = _canonical_sha256(servers)
        expected_reason = "activation_policy_mismatch"
    else:
        raise AssertionError(f"unknown refusal case: {case_name}")
    cfg_text = raw_override if raw_override is not None else json.dumps(
        {"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": servers}},
        indent=2,
    ) + "\n"
    return cfg_text, kwargs, expected_reason


REFUSAL_CASES = (
    "provenance_unverified",
    "provenance_string_false",
    "provenance_dict_false",
    "provenance_string_true",
    "provenance_int_one",
    "code_digests_unverified",
    "code_digests_string_unknown",
    "code_digests_dict_false",
    "code_digests_string_true",
    "code_digests_int_one",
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
    "release_pair_both_none",
    "release_pair_both_empty",
    "release_pair_both_missing_backend",
    "release_pair_blank_field",
    "release_pair_live_missing_backend",
    "release_pair_live_error",
    "activation_quantlib_pricing_disabled_with_matching_legacy_shape",
    "activation_research_backtest_disabled_with_matching_legacy_shape",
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


def _make_local_file_mcp_runner(
    cfg_path: Path, sample_env, *, write_log, get_log=None, on_set=None, on_get=None
):
    set_calls = 0
    get_calls = 0

    def _default_get(path, args):
        raw = cfg_path.read_text(encoding="utf-8")
        assert not any(v in raw for v in sample_env.values())
        parsed = json.loads(raw)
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
        if path == "agents.list":
            agents = parsed.get("agents", {})
            if not isinstance(agents, dict) or "$include" in agents:
                raise RuntimeError("agents_list_unreadable")
            return subprocess.CompletedProcess(args, 0, json.dumps(agents.get("list", [])), "")
        raise AssertionError(f"unexpected config get path: {path}")

    def cli(args):
        nonlocal set_calls, get_calls
        if args[:3] == ["openclaw", "config", "get"] and len(args) >= 4:
            get_calls += 1
            if get_log is not None:
                get_log.append(list(args))
            path = args[3]
            if on_get is not None:
                outcome = on_get(get_calls, path, args, cfg_path, lambda: _default_get(path, args))
                if outcome is not None:
                    return outcome
            return _default_get(path, args)
        if args[:3] == ["openclaw", "config", "set"] and args[3] == "mcp.servers":
            set_calls += 1
            write_log.append(list(args))

            def _apply():
                parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
                parsed.setdefault("mcp", {})["servers"] = json.loads(args[4])
                tmp = cfg_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(parsed, indent=2) + "\n", encoding="utf-8")
                tmp.replace(cfg_path)

            if on_set is not None:
                outcome = on_set(set_calls, args, cfg_path, _apply)
                if outcome is not None:
                    return outcome
            _apply()
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected runner command: {args}")

    return cli


POST_WRITE_FAULT_CASES = (
    "foreign_server_inserted_before_stage_readback",
    "foreign_server_inserted_before_reconcile_write",
    "foreign_server_inserted_after_reconcile_write_before_exception",
    "foreign_server_inserted_after_reconcile_before_post_check",
    "release_pair_changed_before_stage_readback",
    "release_pair_changed_after_reconcile_before_post_check",
    "release_pair_changed_before_rollback",
    "agents_changed_before_rollback",
    "activation_changed_before_rollback",
    "stage_readback_oserror",
    "post_reconcile_readback_oserror",
    "pre_rollback_read_oserror",
    "stage_write_timeout_without_mutation",
    "stage_write_timeout_after_mutation_rolls_back",
    "stage_write_timeout_after_mutation_with_foreign_server",
    "stage_write_timeout_first_read_expected_then_staged",
    "stage_write_timeout_first_read_expected_stays_expected",
    "stage_write_timeout_first_read_agents_changed_then_restored",
    "stage_write_timeout_first_read_release_pair_changed_then_restored",
    "stage_write_timeout_first_read_activation_changed_then_restored",
    "stage_write_timeout_stable_staged_then_foreign_before_rollback_set",
    "stage_write_oserror_without_mutation",
    "reconcile_write_timeout_after_mutation_rolls_back",
    "rollback_write_nonzero_leaves_staged_http_200_and_second_reconcile_writes",
    "rollback_write_timeout",
    "rollback_write_oserror",
    "rollback_post_read_oserror",
    "reconcile_get_reads_transient_foreign_server_removed_before_set",
    "reconcile_set_payload_with_foreign_server_rejected_on_staged_disk",
    "other_writer_restores_expected_before_reconcile_get_oserror",
    "other_writer_restores_expected_before_reconcile_get_succeeds",
    "other_writer_reverts_to_staged_after_reconcile_set_succeeded_before_exception",
    "release_pair_invalid_before_stage_readback",
    "release_pair_invalid_before_rollback",
    "quantlib_pricing_disabled_before_rollback",
    "reconcile_get1_transient_command_shape_error",
    "reconcile_get1_transient_redacted_token_shape_error",
    "reconcile_get1_transient_servers_not_object_error",
    "reconcile_get1_transient_servers_not_object_json",
    "reconcile_get1_transient_raw_config_unavailable",
    "reconcile_get1_transient_nonzero_exit",
    "reconcile_get1_transient_invalid_json",
    "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal",
    "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal",
    "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class",
    "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class",
    "reconcile_get2_transient_command_shape_error",
    "reconcile_get2_transient_redacted_token_shape_error",
    "reconcile_get2_transient_servers_not_object_error",
    "reconcile_get2_transient_servers_not_object_json",
    "reconcile_get2_transient_raw_config_unavailable",
    "reconcile_get2_transient_nonzero_exit",
    "reconcile_get2_transient_invalid_json",
    "reconcile_get2_transient_foreign_server",
    "reconcile_get3_agents_list_unreadable",
    "reconcile_get3_agents_list_nonzero_exit",
    "reconcile_get3_agents_list_invalid_json",
    "reconcile_get3_agents_list_empty_stdout",
    "reconcile_get3_agents_list_not_list_json",
    "reconcile_get3_agents_list_transient_change",
    "reconcile_get3_agents_list_oserror",
    "reconcile_write_nonzero_without_mutation_rolls_back",
)


@pytest.mark.parametrize("case_name", POST_WRITE_FAULT_CASES)
def test_one_time_owner_recovery_post_write_and_rollback_faults(tmp_path, monkeypatch, case_name):
    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    for key, val in ALL_THREE_MCP_ENV.items():
        monkeypatch.setenv(key, val)
    sample = _fictional_sample_env()
    env = {**ALL_THREE_MCP_ENV, **sample}
    expected_three = {sid: sync.build_governed_mcp_server_entry(sid, env) for sid in sync.GOVERNED_MCP_SERVERS}
    previous_servers = {sid: _flags_only_entry(sid, env) for sid in HISTORICAL_TWO_SERVERS}
    poisoned_worker = copy.deepcopy(expected_three[WORKER_SERVER_ID])
    poisoned_worker["env"]["PERSONA_TOOL_BROKER_TOKEN"] = REDACTED_MARKER
    previous_servers[WORKER_SERVER_ID] = poisoned_worker
    staged_servers = copy.deepcopy(previous_servers)
    staged_servers[WORKER_SERVER_ID]["env"]["PERSONA_TOOL_BROKER_TOKEN"] = (
        sync.MCP_BROKER_REFS["PERSONA_TOOL_BROKER_TOKEN"]
    )
    agents = [{"id": "main"}, {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}}]
    pair = {"frontend": "fe-fix", "backend": "be-fix", "pair": "pair-fix"}
    live_pair = dict(pair)
    foreign_entry = {"command": "node", "args": ["foreign.js"], "env": {}}
    concurrent_agent = {"id": "concurrent-agent"}

    cfg_path = tmp_path / "openclaw.json"
    cfg_path.write_text(
        json.dumps({"agents": {"list": agents}, "meta": dict(MCP_SEED_META), "mcp": {"servers": previous_servers}}, indent=2) + "\n",
        encoding="utf-8",
    )
    pre_servers_sha = _canonical_sha256(previous_servers)
    pre_agents_sha = _canonical_sha256(agents)

    def _mutate_cfg(fn):
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
        fn(doc)
        cfg_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    read_calls = 0
    fail_on_read = None
    if case_name == "stage_readback_oserror":
        fail_on_read = 2
    elif case_name == "pre_rollback_read_oserror":
        fail_on_read = 3
    elif case_name in ("post_reconcile_readback_oserror", "rollback_post_read_oserror"):
        fail_on_read = 4

    def read_raw_config():
        nonlocal read_calls
        read_calls += 1
        if fail_on_read is not None and read_calls == fail_on_read:
            raise OSError("injected_read_failure")
        text = cfg_path.read_text(encoding="utf-8")
        if read_calls == 2:
            if case_name == "stage_write_timeout_first_read_expected_then_staged":
                _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(staged_servers)))
            elif case_name == "stage_write_timeout_first_read_agents_changed_then_restored":
                _mutate_cfg(lambda d: d["agents"].__setitem__("list", copy.deepcopy(agents)))
            elif case_name == "stage_write_timeout_stable_staged_then_foreign_before_rollback_set":
                _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
        elif read_calls == 3 and case_name == "stage_write_timeout_first_read_activation_changed_then_restored":
            env["PERSONA_QUANTLIB_PRICING_ENABLED"] = "true"
        return text

    def get_release_pair():
        snapshot = dict(live_pair)
        if (
            case_name == "stage_write_timeout_first_read_release_pair_changed_then_restored"
            and snapshot["backend"] == "be-moved"
        ):
            live_pair["backend"] = pair["backend"]
        return snapshot

    def on_set(call_index, args, _path, apply_write):
        if call_index == 1:
            if case_name == "foreign_server_inserted_before_stage_readback":
                apply_write()
                _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
                return subprocess.CompletedProcess(args, 0, "", "")
            if case_name == "release_pair_changed_before_stage_readback":
                apply_write()
                live_pair["backend"] = "be-moved"
                return subprocess.CompletedProcess(args, 0, "", "")
            if case_name == "release_pair_invalid_before_stage_readback":
                apply_write()
                live_pair.pop("backend", None)
                return subprocess.CompletedProcess(args, 0, "", "")
            if case_name == "stage_write_timeout_without_mutation":
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_after_mutation_rolls_back":
                apply_write()
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_after_mutation_with_foreign_server":
                apply_write()
                _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_first_read_expected_then_staged":
                apply_write()
                _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(expected_three)))
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_first_read_expected_stays_expected":
                apply_write()
                _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(expected_three)))
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_first_read_agents_changed_then_restored":
                apply_write()
                _mutate_cfg(lambda d: d["agents"]["list"].append(copy.deepcopy(concurrent_agent)))
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_first_read_release_pair_changed_then_restored":
                apply_write()
                live_pair["backend"] = "be-moved"
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_first_read_activation_changed_then_restored":
                apply_write()
                env["PERSONA_QUANTLIB_PRICING_ENABLED"] = "false"
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_timeout_stable_staged_then_foreign_before_rollback_set":
                apply_write()
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "stage_write_oserror_without_mutation":
                raise OSError("injected_write_oserror")
        if call_index == 2:
            if case_name == "reconcile_write_timeout_after_mutation_rolls_back":
                apply_write()
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "reconcile_write_nonzero_without_mutation_rolls_back":
                return subprocess.CompletedProcess(args, 1, "", "injected_reconcile_write_failure")
            if case_name == "rollback_write_nonzero_leaves_staged_http_200_and_second_reconcile_writes":
                return subprocess.CompletedProcess(args, 1, "", "injected_rollback_failure")
            if case_name == "rollback_write_timeout":
                raise subprocess.TimeoutExpired(args, timeout=120)
            if case_name == "rollback_write_oserror":
                raise OSError("injected_rollback_oserror")
        return None

    retry_refusal_cases = {
        "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal",
        "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal",
        "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class",
        "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class",
    }
    adapter_for_retry = None
    if case_name in retry_refusal_cases:
        adapter_for_retry = _load_adapter_main()
        monkeypatch.setattr(adapter_for_retry, "_OPENCLAW_AGENT_STATE_DIR", tmp_path)

    def _run_with_transient_cfg_mutation(mutate_fn, run_default):
        original_text = cfg_path.read_text(encoding="utf-8")
        _mutate_cfg(mutate_fn)
        try:
            return run_default()
        finally:
            cfg_path.write_text(original_text, encoding="utf-8")

    def _run_with_transient_raw_text(raw_text, run_default):
        original_text = cfg_path.read_text(encoding="utf-8")
        cfg_path.write_text(raw_text, encoding="utf-8")
        try:
            return run_default()
        finally:
            cfg_path.write_text(original_text, encoding="utf-8")

    def on_get(call_index, path, args, _path, run_default):
        if call_index == 1 and path == "mcp.servers":
            if case_name == "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal":
                return _run_with_transient_raw_text(
                    "{not-valid-json",
                    lambda: adapter_for_retry._DEFAULT_GATEWAY_STATE_AGENT_RUNNER(args),
                )
            if case_name in (
                "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal",
                "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class",
                "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class",
            ):
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"]["servers"][WORKER_SERVER_ID].__setitem__("command", "python3"),
                    lambda: adapter_for_retry._DEFAULT_GATEWAY_STATE_AGENT_RUNNER(args),
                )
            if case_name == "reconcile_get_reads_transient_foreign_server_removed_before_set":
                cur = json.loads(cfg_path.read_text(encoding="utf-8"))["mcp"]["servers"]
                transient = {**cur, "unmanaged-extra": copy.deepcopy(foreign_entry)}
                return subprocess.CompletedProcess(args, 0, json.dumps(transient), "")
            if case_name == "other_writer_restores_expected_before_reconcile_get_oserror":
                _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(expected_three)))
                raise OSError("injected_get_oserror")
            if case_name == "other_writer_restores_expected_before_reconcile_get_succeeds":
                _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(expected_three)))
                return None
            if case_name == "reconcile_get1_transient_command_shape_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"]["servers"][WORKER_SERVER_ID].__setitem__("command", "python3"), run_default
                )
            if case_name == "reconcile_get1_transient_redacted_token_shape_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"]["servers"][WORKER_SERVER_ID]["env"].__setitem__(
                        "PERSONA_TOOL_BROKER_TOKEN", REDACTED_MARKER
                    ),
                    run_default,
                )
            if case_name == "reconcile_get1_transient_servers_not_object_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"].__setitem__("servers", ["not-a-dict"]), run_default
                )
            if case_name == "reconcile_get1_transient_servers_not_object_json":
                return subprocess.CompletedProcess(args, 0, json.dumps(["not-a-dict"]), "")
            if case_name == "reconcile_get1_transient_raw_config_unavailable":
                return _run_with_transient_cfg_mutation(
                    lambda d: d.__setitem__("$include", "other.json"), run_default
                )
            if case_name == "reconcile_get1_transient_nonzero_exit":
                return subprocess.CompletedProcess(args, 1, "", "injected_get_failure")
            if case_name == "reconcile_get1_transient_invalid_json":
                return subprocess.CompletedProcess(args, 0, "{not-valid-json", "")
        if call_index == 2 and path == "mcp.servers":
            if case_name == "reconcile_get2_transient_command_shape_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"]["servers"][WORKER_SERVER_ID].__setitem__("command", "python3"), run_default
                )
            if case_name == "reconcile_get2_transient_redacted_token_shape_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"]["servers"][WORKER_SERVER_ID]["env"].__setitem__(
                        "PERSONA_TOOL_BROKER_TOKEN", REDACTED_MARKER
                    ),
                    run_default,
                )
            if case_name == "reconcile_get2_transient_servers_not_object_error":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["mcp"].__setitem__("servers", ["not-a-dict"]), run_default
                )
            if case_name == "reconcile_get2_transient_servers_not_object_json":
                return subprocess.CompletedProcess(args, 0, json.dumps(["not-a-dict"]), "")
            if case_name == "reconcile_get2_transient_raw_config_unavailable":
                return _run_with_transient_cfg_mutation(
                    lambda d: d.__setitem__("$include", "other.json"), run_default
                )
            if case_name == "reconcile_get2_transient_nonzero_exit":
                return subprocess.CompletedProcess(args, 1, "", "injected_get_failure")
            if case_name == "reconcile_get2_transient_invalid_json":
                return subprocess.CompletedProcess(args, 0, "{not-valid-json", "")
            if case_name == "reconcile_get2_transient_foreign_server":
                cur = json.loads(cfg_path.read_text(encoding="utf-8"))["mcp"]["servers"]
                transient = {**cur, "unmanaged-extra": copy.deepcopy(foreign_entry)}
                return subprocess.CompletedProcess(args, 0, json.dumps(transient), "")
        if call_index == 3 and path == "agents.list":
            if case_name == "reconcile_get3_agents_list_unreadable":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["agents"].__setitem__("$include", "other.json"), run_default
                )
            if case_name == "reconcile_get3_agents_list_nonzero_exit":
                return subprocess.CompletedProcess(args, 1, "", "injected_agents_get_failure")
            if case_name == "reconcile_get3_agents_list_invalid_json":
                return subprocess.CompletedProcess(args, 0, "{not-valid-json", "")
            if case_name == "reconcile_get3_agents_list_empty_stdout":
                return subprocess.CompletedProcess(args, 0, "", "")
            if case_name == "reconcile_get3_agents_list_not_list_json":
                return subprocess.CompletedProcess(args, 0, json.dumps({"not": "a-list"}), "")
            if case_name == "reconcile_get3_agents_list_transient_change":
                return _run_with_transient_cfg_mutation(
                    lambda d: d["agents"]["list"].append(copy.deepcopy(concurrent_agent)), run_default
                )
            if case_name == "reconcile_get3_agents_list_oserror":
                raise OSError("injected_agents_get_oserror")
        return None

    write_log = []
    get_log = []
    runner = _make_local_file_mcp_runner(
        cfg_path, sample, write_log=write_log, get_log=get_log, on_set=on_set, on_get=on_get
    )

    reconcile_fn = sync.ensure_governed_mcp_servers
    if case_name == "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal":
        def reconcile_fn(r, *, env):
            try:
                sync.ensure_governed_mcp_servers(r, env=env)
            except RecoveryRefusal as first_exc:
                assert first_exc.reason == "rollback_skipped_state_unknown"
                return sync.ensure_governed_mcp_servers(r, env=env)
            raise AssertionError("expected initial RecoveryRefusal before retry")
    elif case_name == "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal":
        def reconcile_fn(r, *, env):
            try:
                sync.ensure_governed_mcp_servers(r, env=env)
            except RecoveryRefusal as first_exc:
                assert first_exc.reason == "rollback_skipped_concurrent_change"
                return sync.ensure_governed_mcp_servers(r, env=env)
            raise AssertionError("expected initial RecoveryRefusal before retry")
    elif case_name == "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class":
        def reconcile_fn(r, *, env):
            try:
                sync.ensure_governed_mcp_servers(r, env=env)
            except RecoveryRefusal as first_exc:
                assert first_exc.reason == "rollback_skipped_concurrent_change"
                return _run_with_transient_raw_text(
                    "{not-valid-json",
                    lambda: sync.ensure_governed_mcp_servers(r, env=env),
                )
            raise AssertionError("expected initial RecoveryRefusal before retry")
    elif case_name == "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class":
        def reconcile_fn(r, *, env):
            try:
                sync.ensure_governed_mcp_servers(r, env=env)
            except RecoveryRefusal as first_exc:
                assert first_exc.reason == "rollback_skipped_concurrent_change"
                try:
                    sync.ensure_governed_mcp_servers(r, env=env)
                except RecoveryRefusal as second_exc:
                    assert second_exc is first_exc
                    return {}
                raise AssertionError("expected retry to re-raise first RecoveryRefusal")
            raise AssertionError("expected initial RecoveryRefusal before retry")
    elif case_name == "foreign_server_inserted_before_reconcile_write":
        def reconcile_fn(r, *, env):
            _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
            return sync.ensure_governed_mcp_servers(r, env=env)
    elif case_name == "reconcile_set_payload_with_foreign_server_rejected_on_staged_disk":
        def reconcile_fn(r, *, env):
            poisoned_target = {**staged_servers, "unmanaged-extra": copy.deepcopy(foreign_entry)}
            return r([
                "openclaw", "config", "set", "mcp.servers",
                json.dumps(poisoned_target, sort_keys=True, separators=(",", ":")),
                "--strict-json", "--replace",
            ])
    elif case_name == "foreign_server_inserted_after_reconcile_write_before_exception":
        def reconcile_fn(r, *, env):
            sync.ensure_governed_mcp_servers(r, env=env)
            _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
            raise RuntimeError("injected_post_reconcile_failure")
    elif case_name == "other_writer_reverts_to_staged_after_reconcile_set_succeeded_before_exception":
        def reconcile_fn(r, *, env):
            sync.ensure_governed_mcp_servers(r, env=env)
            _mutate_cfg(lambda d: d["mcp"].__setitem__("servers", copy.deepcopy(staged_servers)))
            raise RuntimeError("injected_post_reconcile_failure")
    elif case_name == "foreign_server_inserted_after_reconcile_before_post_check":
        def reconcile_fn(r, *, env):
            receipt = sync.ensure_governed_mcp_servers(r, env=env)
            _mutate_cfg(lambda d: d["mcp"]["servers"].__setitem__("unmanaged-extra", copy.deepcopy(foreign_entry)))
            return receipt
    elif case_name == "release_pair_changed_after_reconcile_before_post_check":
        def reconcile_fn(r, *, env):
            receipt = sync.ensure_governed_mcp_servers(r, env=env)
            live_pair["backend"] = "be-moved"
            return receipt
    elif case_name == "release_pair_changed_before_rollback":
        def reconcile_fn(_r, *, env):
            live_pair["backend"] = "be-moved"
            raise RuntimeError("injected_reconcile_failure")
    elif case_name == "release_pair_invalid_before_rollback":
        def reconcile_fn(_r, *, env):
            live_pair.pop("backend", None)
            raise RuntimeError("injected_reconcile_failure")
    elif case_name == "agents_changed_before_rollback":
        def reconcile_fn(_r, *, env):
            _mutate_cfg(lambda d: d["agents"]["list"].append(copy.deepcopy(concurrent_agent)))
            raise RuntimeError("injected_reconcile_failure")
    elif case_name == "activation_changed_before_rollback":
        def reconcile_fn(_r, *, env):
            env["PERSONA_RESEARCH_WORKER_MCP_ENABLED"] = "false"
            raise RuntimeError("injected_reconcile_failure")
    elif case_name == "quantlib_pricing_disabled_before_rollback":
        def reconcile_fn(_r, *, env):
            env["PERSONA_QUANTLIB_PRICING_ENABLED"] = "false"
            raise RuntimeError("injected_reconcile_failure")
    elif case_name in (
        "pre_rollback_read_oserror",
        "rollback_write_nonzero_leaves_staged_http_200_and_second_reconcile_writes",
        "rollback_write_timeout",
        "rollback_write_oserror",
        "rollback_post_read_oserror",
    ):
        def reconcile_fn(_r, *, env):
            raise RuntimeError("injected_reconcile_failure")

    expectations = {
        "foreign_server_inserted_before_stage_readback": ("rollback_skipped_concurrent_change", False, 1, {**staged_servers, "unmanaged-extra": foreign_entry}, agents, None),
        "foreign_server_inserted_before_reconcile_write": ("rollback_skipped_concurrent_change", False, 1, {**staged_servers, "unmanaged-extra": foreign_entry}, agents, None),
        "foreign_server_inserted_after_reconcile_write_before_exception": ("rollback_skipped_concurrent_change", False, 2, {**expected_three, "unmanaged-extra": foreign_entry}, agents, None),
        "foreign_server_inserted_after_reconcile_before_post_check": ("rollback_skipped_concurrent_change", False, 2, {**expected_three, "unmanaged-extra": foreign_entry}, agents, None),
        "release_pair_changed_before_stage_readback": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "release_pair_changed_after_reconcile_before_post_check": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "release_pair_changed_before_rollback": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "agents_changed_before_rollback": ("rollback_skipped_concurrent_change", False, 1, staged_servers, [*agents, concurrent_agent], 200),
        "activation_changed_before_rollback": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "stage_readback_oserror": ("post_stage_readback_unavailable", False, 1, staged_servers, agents, 200),
        "post_reconcile_readback_oserror": ("post_reconcile_readback_unavailable", False, 2, expected_three, agents, 200),
        "pre_rollback_read_oserror": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "stage_write_timeout_without_mutation": ("recovery_write_timeout", False, 1, previous_servers, agents, 503),
        "stage_write_timeout_after_mutation_rolls_back": ("recovery_write_timeout", True, 2, previous_servers, agents, 503),
        "stage_write_timeout_after_mutation_with_foreign_server": ("rollback_skipped_concurrent_change", False, 1, {**staged_servers, "unmanaged-extra": foreign_entry}, agents, None),
        "stage_write_timeout_first_read_expected_then_staged": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "stage_write_timeout_first_read_expected_stays_expected": ("rollback_skipped_concurrent_change", False, 1, expected_three, agents, 200),
        "stage_write_timeout_first_read_agents_changed_then_restored": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "stage_write_timeout_first_read_release_pair_changed_then_restored": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "stage_write_timeout_first_read_activation_changed_then_restored": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "stage_write_timeout_stable_staged_then_foreign_before_rollback_set": ("rollback_skipped_concurrent_change", False, 1, {**staged_servers, "unmanaged-extra": foreign_entry}, agents, None),
        "stage_write_oserror_without_mutation": ("recovery_write_failed", False, 1, previous_servers, agents, 503),
        "reconcile_write_timeout_after_mutation_rolls_back": ("post_recovery_reconcile_failed", True, 3, previous_servers, agents, 503),
        "rollback_write_nonzero_leaves_staged_http_200_and_second_reconcile_writes": ("rollback_failed", False, 2, staged_servers, agents, 200),
        "rollback_write_timeout": ("rollback_failed", False, 2, staged_servers, agents, 200),
        "rollback_write_oserror": ("rollback_failed", False, 2, staged_servers, agents, 200),
        "rollback_post_read_oserror": ("rollback_failed", False, 2, previous_servers, agents, 503),
        "reconcile_get_reads_transient_foreign_server_removed_before_set": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_set_payload_with_foreign_server_rejected_on_staged_disk": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "other_writer_restores_expected_before_reconcile_get_oserror": ("rollback_skipped_state_unknown", False, 1, expected_three, agents, 200),
        "other_writer_restores_expected_before_reconcile_get_succeeds": ("rollback_skipped_concurrent_change", False, 1, expected_three, agents, 200),
        "other_writer_reverts_to_staged_after_reconcile_set_succeeded_before_exception": ("rollback_skipped_concurrent_change", False, 2, staged_servers, agents, 200),
        "release_pair_invalid_before_stage_readback": ("post_stage_readback_unavailable", False, 1, staged_servers, agents, 200),
        "release_pair_invalid_before_rollback": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "quantlib_pricing_disabled_before_rollback": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_command_shape_error": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_redacted_token_shape_error": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_servers_not_object_error": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_servers_not_object_json": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_raw_config_unavailable": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_nonzero_exit": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "reconcile_get1_transient_invalid_json": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal": ("rollback_skipped_state_unknown", False, 1, staged_servers, agents, 200),
        "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class": ("rollback_skipped_concurrent_change", False, 1, staged_servers, agents, 200),
        "reconcile_get2_transient_command_shape_error": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_redacted_token_shape_error": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_servers_not_object_error": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_servers_not_object_json": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_raw_config_unavailable": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_nonzero_exit": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_invalid_json": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get2_transient_foreign_server": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_unreadable": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_nonzero_exit": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_invalid_json": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_empty_stdout": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_not_list_json": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_transient_change": ("rollback_skipped_concurrent_change", False, 2, expected_three, agents, 200),
        "reconcile_get3_agents_list_oserror": ("rollback_skipped_state_unknown", False, 2, expected_three, agents, 200),
        "reconcile_write_nonzero_without_mutation_rolls_back": ("post_recovery_reconcile_failed", True, 3, previous_servers, agents, 503),
    }
    exp_reason, exp_rolled_back, exp_writes, exp_servers, exp_agents, exp_http = expectations[case_name]

    with pytest.raises(RecoveryRefusal, match=f"^{exp_reason}$") as caught:
        _one_time_existing_owner_worker_recovery(
            read_raw_config=read_raw_config,
            raw_runner=runner,
            env=env,
            provenance_verified=True,
            code_digests_verified=True,
            expected_release_pair=pair,
            get_release_pair=get_release_pair,
            pre_servers_sha256=pre_servers_sha,
            pre_agents_sha256=pre_agents_sha,
            reconcile_fn=reconcile_fn,
        )

    assert caught.value.rolled_back is exp_rolled_back
    assert len(write_log) == exp_writes
    expected_read_calls = {
        "stage_write_timeout_first_read_expected_then_staged": 2,
        "stage_write_timeout_first_read_expected_stays_expected": 2,
        "stage_write_timeout_first_read_agents_changed_then_restored": 2,
        "stage_write_timeout_first_read_release_pair_changed_then_restored": 2,
        "stage_write_timeout_first_read_activation_changed_then_restored": 2,
        "stage_write_timeout_stable_staged_then_foreign_before_rollback_set": 3,
        "other_writer_restores_expected_before_reconcile_get_oserror": 2,
        "reconcile_get1_transient_command_shape_error": 2,
        "reconcile_get1_transient_redacted_token_shape_error": 2,
        "reconcile_get1_transient_servers_not_object_error": 2,
        "reconcile_get1_transient_servers_not_object_json": 2,
        "reconcile_get1_transient_raw_config_unavailable": 2,
        "reconcile_get1_transient_nonzero_exit": 2,
        "reconcile_get1_transient_invalid_json": 2,
        "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal": 2,
        "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal": 2,
        "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class": 2,
        "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class": 2,
        "reconcile_get2_transient_command_shape_error": 3,
        "reconcile_get2_transient_redacted_token_shape_error": 3,
        "reconcile_get2_transient_servers_not_object_error": 3,
        "reconcile_get2_transient_servers_not_object_json": 3,
        "reconcile_get2_transient_raw_config_unavailable": 3,
        "reconcile_get2_transient_nonzero_exit": 3,
        "reconcile_get2_transient_invalid_json": 3,
        "reconcile_get2_transient_foreign_server": 3,
        "reconcile_get3_agents_list_unreadable": 3,
        "reconcile_get3_agents_list_nonzero_exit": 3,
        "reconcile_get3_agents_list_invalid_json": 3,
        "reconcile_get3_agents_list_empty_stdout": 3,
        "reconcile_get3_agents_list_not_list_json": 3,
        "reconcile_get3_agents_list_transient_change": 3,
        "reconcile_get3_agents_list_oserror": 3,
    }
    if case_name in expected_read_calls:
        assert read_calls == expected_read_calls[case_name]
    expected_get_calls = {
        "reconcile_get1_unparseable_caught_and_retried_stops_on_first_refusal": 1,
        "reconcile_get1_command_drift_caught_and_retried_stops_on_first_refusal": 1,
        "reconcile_get1_command_drift_caught_then_retried_against_unreadable_preserves_first_class": 1,
        "reconcile_get1_command_drift_caught_retried_and_swallowed_preserves_first_class": 1,
    }
    if case_name in expected_get_calls:
        assert len(get_log) == expected_get_calls[case_name]
    final_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert final_doc["mcp"]["servers"] == exp_servers
    assert final_doc["agents"]["list"] == exp_agents
    assert not any(v in str(caught.value) for v in sample.values())
    assert not any(v in cfg_path.read_text(encoding="utf-8") for v in sample.values())

    if exp_http is not None:
        adapter_main = _load_adapter_main()
        clean_runner = _make_local_file_mcp_runner(cfg_path, sample, write_log=[])
        monkeypatch.setattr(adapter_main, "_gateway_state_agent_runner", clean_runner)
        resp = adapter_main.readback_governed_mcp_servers_http()
        assert resp.status_code == exp_http
        assert not any(v in resp.body.decode("utf-8") for v in sample.values())

    if case_name in (
        "stage_readback_oserror",
        "rollback_write_nonzero_leaves_staged_http_200_and_second_reconcile_writes",
    ):
        second_writes = []
        second_runner = _make_local_file_mcp_runner(cfg_path, sample, write_log=second_writes)
        receipt = sync.ensure_governed_mcp_servers(second_runner, env=dict(env))
        assert len(second_writes) == 1
        assert set(receipt["registered"]) == set(HISTORICAL_TWO_SERVERS)
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["mcp"]["servers"] == expected_three
