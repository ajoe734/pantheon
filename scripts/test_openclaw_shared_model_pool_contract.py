import json
import os
import re
import shutil
import subprocess
import threading
import time
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from scripts.disposable_container import label_args  # noqa: E402

PINNED_OPENCLAW_IMAGE = (
    "ghcr.io/openclaw/openclaw:2026.7.1"
    "@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
)
CONFIGURE_SCRIPT = REPO_ROOT / "scripts" / "openclaw-configure-shared-model-pool.sh"


# Fixture values of the OPENCLAW_MODEL_CHAIN variable; the script names no model.
CHAIN = ["fx-a/model-1", "fx-b/model-2", "fx-b/model-3"]
CHAIN_ENV = {"OPENCLAW_MODEL_CHAIN": ",".join(CHAIN)}
NATIVE = {"agentRuntime": {"id": "openclaw"}}
REGISTERED = {ref: dict(NATIVE) for ref in CHAIN}
MODEL_NAME_RE = re.compile(r"\b(?:gpt-[0-9]|claude-(?:opus|sonnet|haiku)|gemini-[0-9])")


def _model_pool_batch(source: str) -> list[dict[str, object]]:
    match = re.search(r"MODEL_POOL_BATCH='(\[.*?\])'", source, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))


def test_script_names_no_model_and_static_batch_has_no_chain() -> None:
    source = CONFIGURE_SCRIPT.read_text(encoding="utf-8")
    assert not MODEL_NAME_RE.search(source)
    batch = _model_pool_batch(source)
    paths = {item["path"] for item in batch}
    assert not any(p.startswith("agents.defaults.model") for p in paths)
    assert "gateway.http.endpoints.responses.enabled" in paths
    assert {"path": "agents.defaults.skipBootstrap", "value": True} in batch


def test_chain_is_written_as_primary_and_fallbacks_with_native_runtime(tmp_path) -> None:
    result, calls = _run_model_pool_script(tmp_path, token_present=False, extra_env=CHAIN_ENV)
    assert result.returncode == 0, result.stderr
    store = result.final_config
    assert store["model"] == {"primary": CHAIN[0], "fallbacks": CHAIN[1:]}
    assert all(store["models"][ref]["agentRuntime"] == {"id": "openclaw"} for ref in CHAIN)
    # Gateway restarts after the chain write (fallback change needs a restart).
    set_idx = max(i for i, a in enumerate(calls) if "set" in a and any("agents.defaults.model.primary" in x for x in a))
    assert any("restart" in a for a in calls[set_idx:])


ROUTE_KEYS = {
    "TEST_OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1": "1", "TEST_OPENCLAW_ANTHROPIC_API_ROUTE_KEY_2": "1",
    "TEST_OPENCLAW_API_ROUTE_KEY_1": "1", "TEST_OPENCLAW_API_ROUTE_KEY_2": "1",
}


def test_unset_variable_keeps_the_shipped_default_chain(tmp_path) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from services.persona.runtime_profile import default_chain

    default = default_chain()
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config={"models": {}, "providers": {}},
        extra_env={"OPENCLAW_MODEL_CHAIN": "", **ROUTE_KEYS},
    )
    assert result.returncode == 0, result.stderr
    assert result.final_config["model"] == {"primary": default[0], "fallbacks": default[1:]}


def test_default_chain_orders_api_route_after_anthropic_and_before_subscription() -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from services.persona.runtime_profile import default_chain

    chain = default_chain()
    assert chain == [
        "anthropic-api/claude-opus-5-5", "anthropic-api-2/claude-opus-5-5",
        "openai-api/gpt-6.2-sol", "openai-api-2/gpt-6.2-sol", "openai/gpt-5.6-sol",
    ]


def test_api_route_registers_one_provider_per_key_with_env_secretref(tmp_path) -> None:
    result, calls = _run_model_pool_script(
        tmp_path, token_present=False, config={"models": {}, "providers": {}},
        extra_env={"OPENCLAW_MODEL_CHAIN": "", **ROUTE_KEYS,
                   "OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1": "sk-ant-sentinel-1",
                   "OPENCLAW_API_ROUTE_KEY_1": "sk-proj-sentinel-1", "OPENCLAW_API_ROUTE_KEY_2": "sk-proj-sentinel-2"},
    )
    assert result.returncode == 0, result.stderr
    providers = result.final_config["providers"]
    assert set(providers) == {"anthropic-api", "anthropic-api-2", "openai-api", "openai-api-2"}  # never built-in "openai"
    for pid, env_name in (("anthropic-api", "OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1"),
                          ("anthropic-api-2", "OPENCLAW_ANTHROPIC_API_ROUTE_KEY_2")):
        assert providers[pid] == {
            "baseUrl": "https://api.anthropic.com", "api": "anthropic-messages",
            "apiKey": {"source": "env", "provider": "default", "id": env_name},
            "models": [{"id": "claude-opus-5-5", "name": "claude-opus-5-5",
                        "input": ["text", "image"], "reasoning": False,
                        "contextWindow": 1000000, "maxTokens": 64000}],
        }
    for pid, env_name in (("openai-api", "OPENCLAW_API_ROUTE_KEY_1"), ("openai-api-2", "OPENCLAW_API_ROUTE_KEY_2")):
        assert providers[pid] == {
            "baseUrl": "https://api.openai.com/v1", "api": "openai-responses",
            "apiKey": {"source": "env", "provider": "default", "id": env_name},
            "models": [{"id": "gpt-6.2-sol", "name": "gpt-6.2-sol",
                        "input": ["text", "image"], "reasoning": True}],
        }
    blob = json.dumps(calls) + result.stdout + result.stderr
    assert "sk-proj-sentinel" not in blob and "sk-ant-sentinel" not in blob


def test_second_route_is_registered_and_null_apikey_entry_gets_secretref(tmp_path) -> None:
    stale = {"openai-api-2": {"apiKey": None}}
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config={"models": {}, "providers": stale},
        extra_env={"OPENCLAW_MODEL_CHAIN": "", **ROUTE_KEYS},
    )
    assert result.returncode == 0, result.stderr
    providers = result.final_config["providers"]
    assert set(providers) == {"anthropic-api", "anthropic-api-2", "openai-api", "openai-api-2"}
    assert providers["openai-api-2"]["apiKey"] == {
        "source": "env", "provider": "default", "id": "OPENCLAW_API_ROUTE_KEY_2"}


def test_missing_or_empty_api_key_drops_its_route_and_gateway_still_configures(tmp_path) -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from services.persona.runtime_profile import default_chain

    stale = {"openai-api-2": {"apiKey": {"source": "env", "provider": "default", "id": "OPENCLAW_API_ROUTE_KEY_2"}}}
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config={"models": {}, "providers": stale},
        extra_env={"OPENCLAW_MODEL_CHAIN": "", "TEST_OPENCLAW_API_ROUTE_KEY_1": "1",
                   "TEST_OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1": "1"},
    )
    assert result.returncode == 0, result.stderr
    chain = [r for r in default_chain() if not r.startswith(("openai-api-2/", "anthropic-api-2/"))]
    assert result.final_config["model"] == {"primary": chain[0], "fallbacks": chain[1:]}
    assert set(result.final_config["providers"]) == {"anthropic-api", "openai-api"}
    result, _ = _run_model_pool_script(
        tmp_path / "none" if (tmp_path / "none").mkdir() is None else tmp_path,
        token_present=False, config={"models": {}, "providers": {}}, extra_env={"OPENCLAW_MODEL_CHAIN": ""},
    )
    assert result.returncode == 0, result.stderr
    chain = [r for r in default_chain() if not r.startswith(("openai-api", "anthropic-api"))]
    assert result.final_config["model"] == {"primary": chain[0], "fallbacks": chain[1:]}
    assert result.final_config["providers"] == {}


def test_requested_api_route_ref_without_key_is_refused(tmp_path) -> None:
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config={"models": {}, "providers": {}},
        extra_env={"OPENCLAW_MODEL_CHAIN": "anthropic/x-1,openai-api/gpt-6.2-sol"},
    )
    assert result.returncode == 3
    assert "chain_model_not_registered" in result.stderr


def test_api_keys_use_non_ambient_names_never_openai_api_key() -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from services.persona.runtime_profile import AMBIENT_OPENAI_KEY_ENV_NAMES, API_ROUTES

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    gateway = compose.split("openclaw-gateway:\n", 1)[1].split("\n  openclaw-gateway-adapter:", 1)[0]
    for ambient in (*AMBIENT_OPENAI_KEY_ENV_NAMES, "OPENAI_ACCESS_TOKEN"):
        assert not re.search(rf"^\s+{ambient}:", gateway, re.M), ambient
    hosts = ("PANTHEON_OPENCLAW_ANTHROPIC_API_KEY", "PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2",
             "PANTHEON_OPENCLAW_OPENAI_API_KEY", "PANTHEON_OPENCLAW_OPENAI_API_KEY_2")
    for route, host in zip(API_ROUTES, hosts):
        assert f"{route['env']}: ${{{host}:-}}" in gateway  # empty default: gateway starts without it
        assert not route["env"].startswith(("OPENAI_", "CODEX_"))
    for path in ("scripts/deploy_nonprod_vm.sh", ".github/workflows/nonprod-deploy.yml", "scripts/openclaw-configure-shared-model-pool.sh"):
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        assert not re.search(r"(?<![A-Z_])(?:OPENAI_API_KEY|CODEX_API_KEY)\b", text), path


def test_chain_naming_a_cli_runtime_model_is_refused_and_previous_chain_kept(tmp_path) -> None:
    prev = {"primary": CHAIN[0], "fallbacks": [CHAIN[1]]}
    config = {"model": prev, "models": {**REGISTERED, "fx-c/cli": {"agentRuntime": {"id": "fx-cli"}}}}
    result, calls = _run_model_pool_script(
        tmp_path, token_present=False, config=config,
        extra_env={"OPENCLAW_MODEL_CHAIN": "fx-a/model-1,fx-c/cli"},
    )
    assert result.returncode == 3, result.stderr
    assert "chain_model_cli_runtime" in result.stderr
    assert result.final_config["model"] == prev
    assert not any("set" in a and any("agents.defaults.model.primary" in x for x in a) for a in calls)
    assert any("restart" in a for a in calls)  # rest of the configure step still completes


def test_cli_backend_provider_prefix_is_refused(tmp_path) -> None:
    config = {"model": {"primary": CHAIN[0], "fallbacks": []}, "models": REGISTERED,
              "cliBackends": {"fx-cli": {}}}
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config=config,
        extra_env={"OPENCLAW_MODEL_CHAIN": "fx-cli/some-model"},
    )
    assert result.returncode == 3
    assert "chain_model_cli_runtime" in result.stderr


def test_chain_naming_an_unregistered_model_is_refused_and_previous_chain_kept(tmp_path) -> None:
    prev = {"primary": CHAIN[0], "fallbacks": CHAIN[1:]}
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config={"model": prev, "models": REGISTERED},
        extra_env={"OPENCLAW_MODEL_CHAIN": "fx-a/model-1,fx-z/not-registered"},
    )
    assert result.returncode == 3
    assert "chain_model_not_registered" in result.stderr
    assert result.final_config["model"] == prev


def test_provider_catalog_counts_as_registered(tmp_path) -> None:
    config = {"model": {"primary": CHAIN[0], "fallbacks": []}, "models": REGISTERED,
              "providers": {"fx-p": {"models": [{"id": "m9"}]}}}
    result, _ = _run_model_pool_script(
        tmp_path, token_present=False, config=config,
        extra_env={"OPENCLAW_MODEL_CHAIN": "fx-a/model-1,fx-p/m9"},
    )
    assert result.returncode == 0, result.stderr
    assert result.final_config["model"] == {"primary": CHAIN[0], "fallbacks": ["fx-p/m9"]}


def test_claude_token_and_workspace_bindings_are_narrow_and_reference_only() -> None:
    source = CONFIGURE_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"CLAUDE_TOKEN_BATCH='(\[.*?\])'", source, re.DOTALL)
    assert match is not None
    assert json.loads(match.group(1)) == [
        {"path": 'agents.defaults.cliBackends["claude-cli"].command', "value": "claude"},
        {
            "path": 'agents.defaults.cliBackends["claude-cli"].env.CLAUDE_CODE_OAUTH_TOKEN',
            "value": "${CLAUDE_CODE_OAUTH_TOKEN}",
        },
    ]
    assert "${ANTHROPIC_WORKSPACE_ID}" not in source
    assert 'path: "models.providers.anthropic.headers.anthropic-workspace-id"' in source
    assert "delete env.ANTHROPIC_WORKSPACE_ID;" in source
    assert "OPENCLAW_LIVE_CLI_BACKEND_PRESERVE_ENV" not in source
    assert '"clearEnv"' not in source
    assert "auth-profiles.json" not in source


def test_toolsearch_override_matches_adapter_admission_and_keeps_defaults() -> None:
    sys.path.insert(0, str(REPO_ROOT / "services" / "openclaw-gateway-adapter"))
    import main as adapter

    source = CONFIGURE_SCRIPT.read_text(encoding="utf-8")
    batch = json.loads(re.search(r"CLAUDE_TOOLSEARCH_BATCH='(\[.*?\])'", source, re.DOTALL).group(1))
    values = {item["path"]: item["value"] for item in batch}
    prefix = 'agents.defaults.cliBackends["claude-cli"].'
    assert values[prefix + "args"] == adapter._CLAUDE_CLI_TOOLSEARCH_ARGS
    assert values[prefix + "resumeArgs"] == adapter._CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS
    # OpenClaw 2026.7.1 registered defaults must all survive in both lists.
    defaults = ["-p", "--output-format", "stream-json", "--include-partial-messages", "--verbose",
                "--setting-sources", "user", "--allowedTools", "mcp__openclaw__*", "--disallowedTools",
                "ScheduleWakeup,CronCreate,Bash(run_in_background:true),Monitor"]
    assert values[prefix + "args"][:len(defaults)] == defaults
    assert values[prefix + "args"][len(defaults):] == ["--tools", "ToolSearch"]


# Stand-in for openclaw/plugin-sdk/provider-auth: same exports, persists to a JSON file.
STUB_PROVIDER_AUTH_SDK = """
import fs from "node:fs";
const f = process.env.TEST_AUTH_STORE;
const load = () => JSON.parse(fs.readFileSync(f, "utf8"));
export async function upsertAuthProfileWithLock({ profileId, credential }) {
  const s = load(); s[profileId] = credential; fs.writeFileSync(f, JSON.stringify(s));
}
export async function removeProviderAuthProfilesWithLock({ provider }) {
  const s = load();
  for (const k of Object.keys(s)) if (s[k].provider === provider) delete s[k];
  fs.writeFileSync(f, JSON.stringify(s));
}
export function applyAuthProfileConfig(cfg, { profileId, provider, mode }) {
  return { ...cfg, auth: { profiles: { [profileId]: { provider, mode } }, order: { [provider]: [profileId] } } };
}
"""


# Records each cleanup call; fails for stores of an agent named by the test.
STUB_CLEANUP_CLI = r"""
const fs = require("fs");
const args = process.argv.slice(2);
const store = args[args.indexOf("--store") + 1];
fs.appendFileSync("calls.jsonl", JSON.stringify(args) + "\n");
const failing = process.env.TEST_CLEANUP_FAIL_AGENT;
if (failing && store.includes(`/agents/${failing}/`)) process.exit(7);
console.log(JSON.stringify({ applied: true, beforeCount: 1, appliedCount: 1,
  unreferencedArtifacts: { removedFiles: 2, freedBytes: 4 } }));
"""


def _run_model_pool_script(
    tmp_path, *, token_present: bool, workspace_present: bool = False,
    reject_binding: bool = False, agents=None, get_fail: bool = False, raw_state=None,
    extra_env=None, config=None, state_dir=None, auth_store_seed=None,
):
    config_store = tmp_path / "gateway-config.json"
    config_store.write_text(json.dumps(
        {"models": dict(REGISTERED), "providers": {}, "cliBackends": {}, "model": None, "skipBootstrap": None}
        if config is None else {"models": {}, "providers": {}, "cliBackends": {}, "model": None, "skipBootstrap": None, **config}
    ))
    openclaw_state_dir = Path(state_dir) if state_dir is not None else (tmp_path / "openclaw-state")
    openclaw_state_dir.mkdir(parents=True, exist_ok=True)
    state = tmp_path / "agents-state.json"
    state.write_text(raw_state if raw_state is not None else json.dumps(agents) if agents is not None else "")
    command_log = tmp_path / "docker-commands.jsonl"
    auth_store = tmp_path / "agent-auth-store.json"
    auth_store.write_text(auth_store_seed if auth_store_seed is not None else "{}")
    stub_sdk = tmp_path / "provider-auth-stub.mjs"
    stub_sdk.write_text(STUB_PROVIDER_AUTH_SDK, encoding="utf-8")
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        f"#!{sys.executable}\n" + r'''
import json, os, subprocess, sys
args = sys.argv[1:]
if "exec" in args and "-T" in args:
    sys.stdin.read()  # like docker compose exec: forwards and consumes stdin
with open(os.environ["TEST_DOCKER_LOG"], "a") as stream:
    stream.write(json.dumps(args) + "\n")
if "-e" in args:
    e_idx = args.index("-e")
    expr = args[e_idx + 1]
    if "upsert|remove" in expr:
        proc = subprocess.run(["node", "--input-type=module", "-e", expr, *args[e_idx + 2:]], env=os.environ, text=True)
        sys.exit(proc.returncode)
    if "RETIRE_STOCK_FIRST_RUN" in expr:
        env = {**os.environ, "OPENCLAW_STATE_DIR": os.environ["TEST_OPENCLAW_STATE_DIR"]}
        proc = subprocess.run(["node", "-e", expr, *args[e_idx + 2:]], env=env, text=True)
        sys.exit(proc.returncode)
    if "SESSION_STORE_CLEANUP" in expr:
        # Run the real inline step against a stub of the OpenClaw CLI.
        cli_dir = os.path.join(os.path.dirname(os.environ["TEST_DOCKER_LOG"]), "cli")
        env = {**os.environ, "OPENCLAW_STATE_DIR": os.environ["TEST_OPENCLAW_STATE_DIR"]}
        proc = subprocess.run(["node", "-e", expr], env=env, cwd=cli_dir, text=True)
        sys.exit(proc.returncode)
    if "ANTHROPIC_WORKSPACE_ID" in expr:
        sys.exit(0)
    if "process.argv[1]" in expr:
        sys.exit(0 if os.environ.get("TEST_" + args[-1]) == "1" else 1)
    sys.exit(0 if os.environ["TEST_TOKEN_PRESENT"] == "1" else 1)
if "model-chain/reconcile" in args[-1]:
    # Run the real inline client the way the adapter container would.
    proc = subprocess.run([sys.executable, *args[args.index("python3") + 1:]], env={
        "PORT": os.environ.get("TEST_ADAPTER_PORT", "9"), "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "adapter-token-sentinel"})
    sys.exit(proc.returncode)
if "dist/index.js" not in args:
    sys.exit(0)
cli = args[args.index("dist/index.js") + 1:]
state = os.environ["TEST_STATE"]
if cli[:3] == ["config", "set", "agents.list"]:
    with open(state, "w") as out:
        out.write(cli[3])
elif cli[:2] == ["config", "set"]:
    batch = json.loads(cli[cli.index("--batch-json") + 1])
    if any("cliBackends" in op["path"] for op in batch):
        if os.environ["TEST_REJECT_BINDING"] == "1":
            sys.exit(33)
    store = json.load(open(os.environ["TEST_CONFIG"]))
    for op in batch:
        pth = op["path"]
        if pth.startswith("auth."):
            kind, key = pth[len("auth."):].split('["', 1)
            store.setdefault("auth", {}).setdefault(kind, {})[key.rstrip('"]')] = op["value"]
        elif pth.startswith("models.providers."):
            store["providers"][pth[len("models.providers."):]] = op["value"]
        elif pth == "session.maintenance":
            store["sessionMaintenance"] = op["value"]
        elif pth == "agents.defaults.skipBootstrap":
            store["skipBootstrap"] = op["value"]
        elif pth == "agents.defaults.model.primary":
            store["model"] = {**(store["model"] if isinstance(store["model"], dict) else {}), "primary": op["value"]}
        elif pth == "agents.defaults.model.fallbacks":
            store["model"] = {**(store["model"] if isinstance(store["model"], dict) else {}), "fallbacks": op["value"]}
        elif pth.startswith('agents.defaults.models["'):
            ref = pth[len('agents.defaults.models["'):].split('"]')[0]
            if pth.endswith(".agentRuntime"):
                store["models"][ref]["agentRuntime"] = op["value"]
            else:
                store["models"][ref] = op["value"]
    json.dump(store, open(os.environ["TEST_CONFIG"], "w"))
elif cli[:2] == ["config", "unset"]:
    store = json.load(open(os.environ["TEST_CONFIG"]))
    if cli[2].startswith("auth."):
        kind, key = cli[2][len("auth."):].split('["', 1)
        store.setdefault("auth", {}).setdefault(kind, {}).pop(key.rstrip('"]'), None)
    else:
        store["providers"].pop(cli[2].split("models.providers.", 1)[1], None)
    json.dump(store, open(os.environ["TEST_CONFIG"], "w"))
elif cli[:2] == ["config", "get"]:
    path = cli[2]
    store = json.load(open(os.environ["TEST_CONFIG"]))
    if path == "agents.defaults.models":
        print(json.dumps(store["models"]))
    elif path == "models.providers":
        print(json.dumps(store["providers"]))
    elif path == "agents.defaults.cliBackends":
        print(json.dumps(store["cliBackends"]))
    elif path == "session.maintenance":
        print(json.dumps(store.get("sessionMaintenance")))
    elif path == "agents.defaults.skipBootstrap":
        print(json.dumps(store.get("skipBootstrap")))
    elif path == "agents.defaults.model":
        if store["model"] is None:
            sys.exit(1)
        print(json.dumps(store["model"]))
    elif path in ("agents", "agents.list"):
        if os.environ["TEST_AGENTS_GET_FAIL"] == "1":
            sys.exit(44)
        raw = open(state).read()
        lst = json.loads(raw) if raw else None
        if path == "agents.list":
            print(json.dumps(lst))
        else:
            print(json.dumps({"defaults": {}, **({} if not raw else {"list": lst})}))
    elif path == "agents.defaults.model.primary":
        print(json.dumps(store["model"]["primary"]))
    elif path == "agents.defaults.model.fallbacks":
        print(json.dumps(store["model"].get("fallbacks", [])))
    else:
        print("true")
''', encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    (tmp_path / "cli" / "dist").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cli" / "dist" / "index.js").write_text(STUB_CLEANUP_CLI, encoding="utf-8")
    result = subprocess.run(
        ["bash", str(CONFIGURE_SCRIPT)],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "TEST_DOCKER_LOG": str(command_log),
            "TEST_TOKEN_PRESENT": "1" if token_present else "0",
            "TEST_WORKSPACE_PRESENT": "1" if workspace_present else "0",
            "TEST_REJECT_BINDING": "1" if reject_binding else "0",
            "TEST_STATE": str(state),
            "TEST_AUTH_STORE": str(auth_store),
            "OPENCLAW_PROVIDER_AUTH_MODULE": str(stub_sdk),
            "TEST_CONFIG": str(config_store),
            "TEST_OPENCLAW_STATE_DIR": str(openclaw_state_dir),
            "OPENCLAW_MODEL_CHAIN": ",".join(CHAIN),
            "TEST_AGENTS_GET_FAIL": "1" if get_fail else "0",
            "CLAUDE_CODE_OAUTH_TOKEN": "test-secret-never-in-argv-or-output",
            "ANTHROPIC_WORKSPACE_ID": "test-workspace-never-in-argv-or-output",
            **(extra_env or {}),
        },
        capture_output=True, text=True, timeout=60, check=False,
    )
    raw_log = command_log.read_text(encoding="utf-8")
    assert "test-secret-never-in-argv-or-output" not in raw_log + result.stdout + result.stderr
    assert "test-workspace-never-in-argv-or-output" not in raw_log + result.stdout + result.stderr
    calls = [json.loads(line) for line in raw_log.splitlines()]
    result.final_config = json.loads(config_store.read_text())
    result.final_auth_store = json.loads(auth_store.read_text())
    final_state = state.read_text()
    try:
        result.final_agents = json.loads(final_state or "null")
    except json.JSONDecodeError:
        result.final_agents = final_state
    return result, calls


def test_optional_claude_token_binds_before_validate_and_restart(tmp_path) -> None:
    result, calls = _run_model_pool_script(tmp_path, token_present=True, workspace_present=True)
    assert result.returncode == 0, result.stderr
    ws_binding = next(i for i, args in enumerate(calls) if any("anthropic-workspace-id" in arg for arg in args))
    binding = next(i for i, args in enumerate(calls) if any("CLAUDE_CODE_OAUTH_TOKEN" in arg for arg in args))
    validation = next(i for i, args in enumerate(calls) if args[-2:] == ["config", "validate"])
    restart = next(i for i, args in enumerate(calls) if "restart" in args)
    assert ws_binding < binding < validation < restart


def test_missing_token_preserves_native_cli_login_path(tmp_path) -> None:
    result, calls = _run_model_pool_script(tmp_path, token_present=False)
    assert result.returncode == 0, result.stderr
    bound = [arg for args in calls for arg in args if "cliBackends" in arg]
    assert all("CLAUDE_CODE_OAUTH_TOKEN" not in arg for arg in bound)
    assert any('"--tools","ToolSearch"' in arg for arg in bound)
    assert any("restart" in args for args in calls)


def test_invalid_token_binding_stops_before_gateway_restart(tmp_path) -> None:
    result, calls = _run_model_pool_script(tmp_path, token_present=True, reject_binding=True)
    assert result.returncode == 33
    assert not any("restart" in args for args in calls)


def _admission(agents):
    """Run the unchanged adapter admission guard against a rendered config."""
    sys.path.insert(0, str(REPO_ROOT / "services" / "openclaw-gateway-adapter"))
    import main as adapter
    from assistant_openclaw_provider import STRUCTURED_AGENT_ID

    class Provider:
        def _gateway_call(self, *_a, **_k):
            return {"valid": True, "config": {"agents": {"list": agents, "defaults": {"cliBackends": {
                "claude-cli": {"args": adapter._CLAUDE_CLI_TOOLSEARCH_ARGS,
                               "resumeArgs": adapter._CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS}}}}}}

    saved = adapter._OPENCLAW_AGENT_PROVIDER
    adapter._OPENCLAW_AGENT_PROVIDER = Provider()
    try:
        adapter._assert_structured_gateway_policy(STRUCTURED_AGENT_ID, deadline=time.monotonic() + 5)
    finally:
        adapter._OPENCLAW_AGENT_PROVIDER = saved


def test_provisioned_config_inserts_and_preserves_agents(tmp_path) -> None:
    existing = [{"id": "main", "default": True}, {"id": "persona-x", "tools": {"allow": ["exec"]}}]
    result, _ = _run_model_pool_script(tmp_path, token_present=False, agents=existing)
    assert result.returncode == 0, result.stderr
    _admission(result.final_agents)
    assert result.final_agents[:2] == existing
    # Rerun on its own output: idempotent, no duplicates.
    result2, _ = _run_model_pool_script(tmp_path, token_present=False, agents=result.final_agents)
    assert result2.returncode == 0, result2.stderr
    assert result2.final_agents == result.final_agents


def test_provisioned_config_updates_target_without_dropping_properties(tmp_path) -> None:
    existing = [
        {"id": "main", "default": True},
        {"id": "structured-extraction", "name": "Extractor", "tools": {"allow": ["read"], "alsoAllow": ["lookup"]}},
    ]
    result, _ = _run_model_pool_script(tmp_path, token_present=False, agents=existing)
    assert result.returncode == 0, result.stderr
    assert result.final_agents[0] == existing[0]
    assert result.final_agents[1] == {
        "id": "structured-extraction", "name": "Extractor",
        "tools": {"allow": ["read"], "alsoAllow": ["lookup"], "deny": ["*"],
                  "exec": {"security": "deny", "ask": "always"}},
        "model": {"primary": CHAIN[0], "fallbacks": CHAIN[1:]},
    }
    _admission(result.final_agents)


def test_existing_deny_all_agents_get_exec_policy(tmp_path) -> None:
    persona = {"id": "persona-opinion-abcdef0123456789abcdef01", "name": "P",
               "tools": {"allow": [], "deny": ["*"]}}
    existing = [{"id": "main", "default": True, "tools": {"allow": ["exec"]}}, persona]
    result, _ = _run_model_pool_script(tmp_path, token_present=False, agents=existing)
    assert result.returncode == 0, result.stderr
    assert result.final_agents[0] == existing[0]
    assert result.final_agents[1] == {**persona, "tools": {
        "allow": [], "deny": ["*"], "exec": {"security": "deny", "ask": "always"}}}
    _admission(result.final_agents)


def test_memory_and_structured_agents_follow_the_chain_and_are_deny_all(tmp_path) -> None:
    result, _ = _run_model_pool_script(tmp_path, token_present=False, agents=[{"id": "main"}])
    assert result.returncode == 0, result.stderr
    agent = next(a for a in result.final_agents if a["id"] == "memory-index")
    assert agent["tools"] == {"deny": ["*"], "exec": {"security": "deny", "ask": "always"}}
    assert agent["model"] == {"primary": CHAIN[0], "fallbacks": CHAIN[1:]}
    structured = next(a for a in result.final_agents if a["id"] == "structured-extraction")
    assert structured["model"] == {"primary": CHAIN[0], "fallbacks": CHAIN[1:]}
    assert sum(a["id"] == "memory-index" for a in result.final_agents) == 1
    # Same admission assertions as structured-extraction.
    _admission(result.final_agents)
    sys.path.insert(0, str(REPO_ROOT / "services" / "openclaw-gateway-adapter"))
    import main as adapter

    class Provider:
        def _gateway_call(self, *_a, **_k):
            return {"valid": True, "config": {"agents": {"list": result.final_agents, "defaults": {"cliBackends": {
                "claude-cli": {"args": adapter._CLAUDE_CLI_TOOLSEARCH_ARGS,
                               "resumeArgs": adapter._CLAUDE_CLI_TOOLSEARCH_RESUME_ARGS}}}}}}

    saved = adapter._OPENCLAW_AGENT_PROVIDER
    adapter._OPENCLAW_AGENT_PROVIDER = Provider()
    try:
        adapter._assert_structured_gateway_policy("memory-index", deadline=time.monotonic() + 5)
    finally:
        adapter._OPENCLAW_AGENT_PROVIDER = saved
    result2, _ = _run_model_pool_script(tmp_path, token_present=False, agents=result.final_agents)
    assert result2.final_agents == result.final_agents


def test_admission_still_rejects_agent_without_deny_all() -> None:
    import pytest

    for agents in ([{"id": "structured-extraction"}], [{"id": "main", "tools": {"deny": ["*"]}}]):
        with pytest.raises(Exception, match="verified Gateway agent"):
            _admission(agents)


def test_agents_read_failure_or_bad_shape_fails_closed(tmp_path) -> None:
    cases = (
        {"get_fail": True, "agents": [{"id": "main"}]},
        {"raw_state": '{"id": "main"}'},
        {"raw_state": "false"},
        {"raw_state": "null"},
        {"raw_state": "{malformed json"},
    )
    for index, kwargs in enumerate(cases):
        case_dir = tmp_path / str(index)
        case_dir.mkdir()
        original = kwargs.get("raw_state", json.dumps(kwargs.get("agents", [])))
        result, calls = _run_model_pool_script(case_dir, token_present=False, **kwargs)
        assert result.returncode != 0
        assert not any(
            a[-3:-1] == ["set", "agents.list"]
            or "agents.list" in a[:5] and "set" in a
            for a in calls
        )
        assert not any("restart" in a for a in calls)
        assert (case_dir / "agents-state.json").read_text() == original


STOCK_BOOTSTRAP_MD = (
    "# BOOTSTRAP.md - Hello, World\n\n"
    "_You just woke up. Time to figure out who you are._\n"
)
STOCK_IDENTITY_MD = "# IDENTITY.md - Who Am I?\n\n_Fill this in during your first conversation._\n"
STOCK_USER_MD = "# USER.md - About Your Human\n\n_Learn about the person you're helping._\n"
STOCK_SOUL_MD = "# SOUL.md - Who You Are\n\n_You're not a chatbot. You're becoming someone._\n"
STOCK_HEARTBEAT_MD = (
    "<!-- Heartbeat template; comments-only content prevents scheduled heartbeat API calls. -->\n\n"
    "# Keep this file empty (or with only comments) to skip heartbeat API calls.\n"
)
STOCK_AGENTS_MD = (
    "# AGENTS.md - Your Workspace\n\n"
    "If `BOOTSTRAP.md` exists, that's your birth certificate.\n"
)


def test_skip_bootstrap_readback(tmp_path) -> None:
    result, calls = _run_model_pool_script(tmp_path, token_present=False, extra_env=CHAIN_ENV)
    assert result.returncode == 0, result.stderr
    assert result.final_config["skipBootstrap"] is True
    assert any(args[-4:] == ["dist/index.js", "config", "get", "agents.defaults.skipBootstrap"] or
               args[-5:] == ["dist/index.js", "config", "get", "agents.defaults.skipBootstrap", "--json"]
               for args in calls)


def test_retires_stock_first_run_files_installs_service_agents_and_is_idempotent(tmp_path) -> None:
    import hashlib

    state_dir = tmp_path / "gateway-state"
    ws_structured = state_dir / "workspace-structured-extraction"
    ws_memory = state_dir / "workspace-memory-index"
    ws_custom = state_dir / "workspace-operator-custom"
    ws_consult = state_dir / "workspaces" / "consult-9903f889006b-persona-risk-officer"
    ws_agora = state_dir / "workspaces" / "agora-servant-1"
    ws_persona = state_dir / "workspaces" / "persona-2448c7053e33ea48da47"

    for d in (ws_structured, ws_memory, ws_custom, ws_consult, ws_agora, ws_persona):
        d.mkdir(parents=True, exist_ok=True)

    # 1. structured-extraction and memory-index have full stock templates.
    for ws in (ws_structured, ws_memory):
        (ws / "BOOTSTRAP.md").write_text(STOCK_BOOTSTRAP_MD, encoding="utf-8")
        (ws / "IDENTITY.md").write_text(STOCK_IDENTITY_MD, encoding="utf-8")
        (ws / "USER.md").write_text(STOCK_USER_MD, encoding="utf-8")
        (ws / "SOUL.md").write_text(STOCK_SOUL_MD, encoding="utf-8")
        (ws / "HEARTBEAT.md").write_text(STOCK_HEARTBEAT_MD, encoding="utf-8")
        (ws / "AGENTS.md").write_text(STOCK_AGENTS_MD, encoding="utf-8")
        (ws / "TOOLS.md").write_text("# TOOLS.md - Local Notes\n", encoding="utf-8")

    # 2. consult panel has stock BOOTSTRAP.md and stock SOUL.md (only BOOTSTRAP.md is retired here).
    (ws_consult / "BOOTSTRAP.md").write_text(STOCK_BOOTSTRAP_MD, encoding="utf-8")
    (ws_consult / "SOUL.md").write_text(STOCK_SOUL_MD, encoding="utf-8")

    # 3. agora-servant and trading persona have Pantheon-rendered SOUL.md and MEMORY.md.
    pantheon_soul = "# SOUL.md — 青禾 (`persona-2448c7053e33ea48da47`)\n\nYou are 青禾.\n"
    pantheon_memory = "# MEMORY.md\n\n- Canonical memory entry pmem-1\n"
    (ws_agora / "BOOTSTRAP.md").write_text(STOCK_BOOTSTRAP_MD, encoding="utf-8")
    (ws_agora / "SOUL.md").write_text("# SOUL.md — Agora Servant (`agora-servant-1`)\n", encoding="utf-8")
    (ws_persona / "SOUL.md").write_text(pantheon_soul, encoding="utf-8")
    (ws_persona / "MEMORY.md").write_text(pantheon_memory, encoding="utf-8")

    # 4. operator-authored non-stock BOOTSTRAP.md (same filename, non-stock content) must be left alone.
    operator_bootstrap = "# Operator Custom Notes\n\nDo not move this file.\n"
    (ws_custom / "BOOTSTRAP.md").write_text(operator_bootstrap, encoding="utf-8")

    result1, _ = _run_model_pool_script(
        tmp_path, token_present=False, state_dir=state_dir, extra_env=CHAIN_ENV,
    )
    assert result1.returncode == 0, result1.stderr
    assert result1.final_config["skipBootstrap"] is True

    # Stock BOOTSTRAP.md retired from structured-extraction, memory-index, consult, agora-servant.
    for ws in (ws_structured, ws_memory, ws_consult, ws_agora):
        assert not (ws / "BOOTSTRAP.md").exists(), ws
    # Non-stock BOOTSTRAP.md kept untouched.
    assert (ws_custom / "BOOTSTRAP.md").read_text(encoding="utf-8") == operator_bootstrap
    # Pantheon-rendered SOUL.md and MEMORY.md untouched; consult SOUL.md untouched.
    assert (ws_persona / "SOUL.md").read_text(encoding="utf-8") == pantheon_soul
    assert (ws_persona / "MEMORY.md").read_text(encoding="utf-8") == pantheon_memory
    assert (ws_agora / "SOUL.md").read_text(encoding="utf-8") == "# SOUL.md — Agora Servant (`agora-servant-1`)\n"
    assert (ws_consult / "SOUL.md").read_text(encoding="utf-8") == STOCK_SOUL_MD

    # Service agents: stock IDENTITY, USER, SOUL, HEARTBEAT retired; Pantheon-authored AGENTS.md installed.
    expected_structured_agents = (
        REPO_ROOT / "integrations" / "openclaw" / "service_agents" / "structured-extraction" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    expected_memory_agents = (
        REPO_ROOT / "integrations" / "openclaw" / "service_agents" / "memory-index" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    for ws, expected_agents in ((ws_structured, expected_structured_agents), (ws_memory, expected_memory_agents)):
        for retired_name in ("BOOTSTRAP.md", "IDENTITY.md", "USER.md", "SOUL.md", "HEARTBEAT.md"):
            assert not (ws / retired_name).exists(), (ws, retired_name)
        installed = (ws / "AGENTS.md").read_text(encoding="utf-8")
        assert installed == expected_agents
        assert "no first-run ritual" in installed.lower()
        assert "never ask the caller a question" in installed.lower()
        assert "structured output" in installed.lower()

    # Archive directory outside every workspace holds all retired files and one receipt line per file.
    archive_root = state_dir / "retired-stock-bootstrap"
    assert archive_root.is_dir()
    receipts_file = archive_root / "receipts.jsonl"
    receipts = [json.loads(line) for line in receipts_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    # 6 stock files in workspace-structured-extraction + 6 in workspace-memory-index + 1 in consult + 1 in agora = 14
    assert len(receipts) == 14
    expected_bootstrap_sha = hashlib.sha256(STOCK_BOOTSTRAP_MD.encode("utf-8")).hexdigest()
    for receipt in receipts:
        assert set(receipt) >= {"workspace", "file", "sha256", "time", "archive_path"}
        archived_file = state_dir / receipt["archive_path"]
        assert archived_file.is_file()
        assert hashlib.sha256(archived_file.read_bytes()).hexdigest() == receipt["sha256"]
        if receipt["file"] == "BOOTSTRAP.md":
            assert receipt["sha256"] == expected_bootstrap_sha

    # Second run is idempotent: moves nothing, writes no new receipts.
    run2_dir = tmp_path / "run2"
    run2_dir.mkdir()
    result2, _ = _run_model_pool_script(
        run2_dir, token_present=False, state_dir=state_dir, extra_env=CHAIN_ENV,
    )
    assert result2.returncode == 0, result2.stderr
    assert "RETIRED_STOCK_WORKSPACE_FILE" not in result2.stdout
    receipts_after = [
        json.loads(line) for line in receipts_file.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert receipts_after == receipts


def test_configure_cli_never_runs_in_the_serving_gateway_cgroup() -> None:
    text = (REPO_ROOT / "scripts/openclaw-configure-shared-model-pool.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # No compose exec into the serving gateway may start node / the openclaw CLI.
    for match in re.finditer(r"compose exec[^\n]*", code):
        assert "node" not in match.group(0).split(), match.group(0)
        assert "dist/index.js" not in match.group(0), match.group(0)
    assert not re.search(r"compose exec -T -u node openclaw-gateway", code)
    # The CLI goes through one one-off container of the same service.
    run = re.search(r"compose run [^\n]*openclaw-gateway[^\n]*", code)
    assert run, "one-off compose run missing"
    assert "--rm" in run.group(0) and "--no-deps" in run.group(0)
    assert "docker rm -f" in code  # removed on failure too


def test_anthropic_route_workspace_header_is_per_route_literal_only_when_set() -> None:
    sys.path.insert(0, str(REPO_ROOT))
    from services.persona.runtime_profile import api_route_provider_value

    ids = ["claude-opus-5-5"]
    one = api_route_provider_value("OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1", ids, "anthropic-api",
                                   {"ANTHROPIC_WORKSPACE_ID": "wrkspc_1"})
    two = api_route_provider_value("OPENCLAW_ANTHROPIC_API_ROUTE_KEY_2", ids, "anthropic-api-2",
                                   {"ANTHROPIC_WORKSPACE_ID": "wrkspc_1"})
    assert one["headers"] == {"anthropic-workspace-id": "wrkspc_1"}
    assert "headers" not in two  # Account 1's workspace never leaks to Account 2
    blank = api_route_provider_value("OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1", ids, "anthropic-api",
                                     {"ANTHROPIC_WORKSPACE_ID": "  "})
    assert "headers" not in blank


ROUTE_ENVS = {
    "anthropic-api": "OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1", "anthropic-api-2": "OPENCLAW_ANTHROPIC_API_ROUTE_KEY_2",
    "openai-api": "OPENCLAW_API_ROUTE_KEY_1", "openai-api-2": "OPENCLAW_API_ROUTE_KEY_2",
}
SENTINELS = {name: f"sk-sentinel-{i}" for i, name in enumerate(ROUTE_ENVS.values())}


def test_present_routes_get_one_keyref_only_auth_profile_and_rerun_is_idempotent(tmp_path) -> None:
    env = {"OPENCLAW_MODEL_CHAIN": "", **ROUTE_KEYS, **SENTINELS}
    first, calls = _run_model_pool_script(tmp_path, token_present=False, config={"models": {}, "providers": {}}, extra_env=env)
    assert first.returncode == 0, first.stderr
    expected = {
        f"{pid}:pantheon-env": {"type": "api_key", "provider": pid,
                                "keyRef": {"source": "env", "provider": "default", "id": name}}
        for pid, name in ROUTE_ENVS.items()
    }
    assert first.final_auth_store == expected
    assert all("key" not in cred and "apiKey" not in cred for cred in first.final_auth_store.values())
    auth = first.final_config["auth"]
    assert set(auth["profiles"]) == set(expected)
    assert auth["order"] == {pid: [f"{pid}:pantheon-env"] for pid in ROUTE_ENVS}
    blob = json.dumps(calls) + first.stdout + first.stderr + json.dumps(first.final_auth_store) + json.dumps(first.final_config)
    assert not any(v in blob for v in SENTINELS.values())
    (tmp_path / "again").mkdir()
    second, _ = _run_model_pool_script(
        tmp_path / "again", token_present=False, config=first.final_config, extra_env=env,
        auth_store_seed=json.dumps(first.final_auth_store),
    )
    assert second.returncode == 0, second.stderr
    assert second.final_auth_store == expected
    assert second.final_config["auth"] == auth


def test_route_without_key_has_its_profile_and_order_removed(tmp_path) -> None:
    env = {"OPENCLAW_MODEL_CHAIN": "", "TEST_OPENCLAW_ANTHROPIC_API_ROUTE_KEY_1": "1", **SENTINELS}
    seed = {f"{pid}:pantheon-env": {"type": "api_key", "provider": pid,
                                    "keyRef": {"source": "env", "provider": "default", "id": name}}
            for pid, name in ROUTE_ENVS.items()}
    config = {"models": {}, "providers": {}, "auth": {
        "profiles": {k: {"provider": v["provider"], "mode": "api_key"} for k, v in seed.items()},
        "order": {pid: [f"{pid}:pantheon-env"] for pid in ROUTE_ENVS}}}
    result, _ = _run_model_pool_script(tmp_path, token_present=False, config=config, extra_env=env,
                                       auth_store_seed=json.dumps(seed))
    assert result.returncode == 0, result.stderr
    assert set(result.final_auth_store) == {"anthropic-api:pantheon-env"}
    assert set(result.final_config["auth"]["profiles"]) == {"anthropic-api:pantheon-env"}
    assert set(result.final_config["auth"]["order"]) == {"anthropic-api"}


def _run_with_adapter(tmp_path, receipt, **kwargs):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("X-Pantheon-Service-Token")))
            body = json.dumps({"status": receipt["status"], "receipt": receipt}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        extra_env = {"TEST_ADAPTER_PORT": str(server.server_port), **kwargs.pop("extra_env", {})}
        result, calls = _run_model_pool_script(tmp_path, token_present=False, extra_env=extra_env, **kwargs)
    finally:
        server.shutdown()
        server.server_close()
    assert "adapter-token-sentinel" not in result.stdout + result.stderr + json.dumps(calls)
    return result, calls, seen


def _advisory(result):
    lines = [l for l in result.stdout.splitlines() if l.startswith("ADVISORY_CHECK_RESULT ")]
    assert len(lines) == 1
    return json.loads(lines[0].split(" ", 1)[1])


def test_persona_agents_are_reconciled_after_the_chain_write_and_before_the_restart(tmp_path) -> None:
    rows = [{"agent_id": "persona-a", "result": "updated"}, {"agent_id": "persona-a-child", "result": "updated"}]
    receipt = {"status": "ok", "reason": "", "chain": CHAIN, "counts": {"updated": 2}, "agents": rows}
    result, calls, seen = _run_with_adapter(tmp_path, receipt)
    assert result.returncode == 0, result.stderr
    assert seen == [("/api/openclaw-adapter/agents/persona/model-chain/reconcile", "adapter-token-sentinel")]
    reconcile = next(i for i, a in enumerate(calls) if "model-chain/reconcile" in a[-1])
    assert max(i for i, a in enumerate(calls) if "set" in a) < reconcile
    assert reconcile < next(i for i, a in enumerate(calls) if "restart" in a)
    reported = [json.loads(l.split(" ", 1)[1]) for l in result.stdout.splitlines()
                if l.startswith("PERSONA_MODEL_CHAIN_RECONCILE_AGENT ")]
    assert reported == rows
    assert _advisory(result) == {"check": "persona_agent_model_chain", "status": "passed", "reason": "",
                                 "mode": "advisory", "scope": "configure_script"}


def test_incomplete_or_unreachable_persona_reconcile_is_reported_and_never_fails_configure(tmp_path) -> None:
    receipt = {"status": "incomplete", "reason": "1_agents_off_chain_unresolved", "chain": CHAIN,
               "counts": {"updated": 0, "unresolved": 1}, "agents": [{"agent_id": "persona-a", "result": "unresolved"}]}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    result, _, _ = _run_with_adapter(tmp_path / "a", receipt)
    assert result.returncode == 0 and _advisory(result)["status"] == "failed"
    assert "1_agents_off_chain_unresolved" in result.stdout
    result, calls = _run_model_pool_script(tmp_path / "b", token_present=False)  # nothing listens
    assert result.returncode == 0 and _advisory(result)["status"] == "failed"
    assert "PERSONA_MODEL_CHAIN_RECONCILE status=request_failed" in result.stdout
    assert any("restart" in a for a in calls)


SESSION_MAINTENANCE = {
    "mode": "enforce", "pruneAfter": "30d", "maxEntries": 500, "resetArchiveRetention": "30d",
    "maxDiskBytes": "768mb", "highWaterBytes": "614mb",
}


def _session_maintenance() -> dict:
    text = CONFIGURE_SCRIPT.read_text(encoding="utf-8")
    batch = re.search(r"SESSION_MAINTENANCE_BATCH='(\[.*?\])'", text, re.DOTALL)
    assert batch, "session maintenance batch missing"
    (operation,) = json.loads(batch.group(1))
    assert operation["path"] == "session.maintenance"
    return operation["value"]


def test_session_maintenance_is_set_explicitly_before_validate_and_restart(tmp_path) -> None:
    assert _session_maintenance() == SESSION_MAINTENANCE
    result, calls = _run_model_pool_script(tmp_path, token_present=False)
    assert result.returncode == 0, result.stderr
    assert result.final_config["sessionMaintenance"] == SESSION_MAINTENANCE
    written = next(i for i, a in enumerate(calls) if "set" in a and '"session.maintenance"' in a[-1])
    validation = next(i for i, a in enumerate(calls) if a[-2:] == ["config", "validate"])
    assert written < validation < next(i for i, a in enumerate(calls) if "restart" in a)


# Runs inside the pinned image: builds over-budget session directories (sparse
# files, the real file name shapes) and lets one ordinary session store write
# apply the maintenance read from openclaw.json.
SESSION_STORE_PROBE = r"""
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { execFileSync } from "node:child_process";
const stateDir = path.join(process.env.HOME, ".openclaw");
fs.mkdirSync(stateDir, { recursive: true });
fs.writeFileSync(path.join(stateDir, "openclaw.json"),
  JSON.stringify({ session: { maintenance: JSON.parse(process.env.MAINTENANCE) } }));
execFileSync("node", ["/app/dist/index.js", "config", "validate"], { stdio: "ignore" });
const { v: updateSessionStore } = await import("/app/dist/store-CRMOBYMq.js");
const MB = 1024 * 1024;
const report = {};
for (const agent of ["structured-extraction", "main"]) {
  const dir = path.join(stateDir, "agents", agent, "sessions");
  fs.mkdirSync(dir, { recursive: true });
  const file = (name, bytes, ageHours) => {
    const full = path.join(dir, name);
    fs.writeFileSync(full, "");
    fs.truncateSync(full, bytes);
    const when = new Date(Date.now() - ageHours * 3600e3);
    fs.utimesSync(full, when, when);
    return name;
  };
  const session = (id, bytes, ageHours) => [
    file(`${id}.jsonl`, bytes, ageHours),
    file(`${id}.trajectory.jsonl`, 2 * bytes, ageHours),
    file(`${id}.trajectory-path.json`, 268, ageHours),
  ];
  const live = [];
  const entries = {};
  for (let i = 0; i < 3; i++) {
    const id = crypto.randomUUID();
    // Older than every removable file: age alone must not select a live file.
    live.push(...session(id, 40 * MB, 100 + i));
    entries[`agent:${agent}:openresponses:${crypto.randomUUID()}`] =
      { sessionId: id, sessionFile: path.join(dir, `${id}.jsonl`), updatedAt: Date.now() - i * 1000 };
  }
  // A cron run whose entry is gone: its trajectory and pointer stayed behind.
  const orphan = session(crypto.randomUUID(), 100 * MB, 50).slice(1);
  fs.rmSync(path.join(dir, orphan[0].replace(".trajectory.jsonl", ".jsonl")));
  const archive = (ageHours) => file(
    `${crypto.randomUUID()}.jsonl.deleted.${new Date(Date.now() - ageHours * 3600e3).toISOString().replaceAll(":", "-")}`,
    150 * MB, ageHours);
  const oldArchive = archive(48);
  const newArchive = archive(1);
  await updateSessionStore(path.join(dir, "sessions.json"), (store) => { Object.assign(store, entries); });
  const left = new Set(fs.readdirSync(dir));
  report[agent] = {
    liveMissing: live.filter((n) => !left.has(n)),
    sessionsJsonEntries: Object.keys(JSON.parse(fs.readFileSync(path.join(dir, "sessions.json"), "utf8"))).length,
    orphanLeft: orphan.filter((n) => left.has(n)).length,
    oldArchiveLeft: left.has(oldArchive),
    newArchiveLeft: left.has(newArchive),
  };
}
console.log("PROBE " + JSON.stringify(report));
"""


def test_pinned_gateway_cleanup_keeps_live_transcripts_and_sessions_json() -> None:
    present = shutil.which("docker") and subprocess.run(
        ["docker", "image", "inspect", PINNED_OPENCLAW_IMAGE], capture_output=True, timeout=15,
    ).returncode == 0
    if not present:
        if os.getenv("CI") != "true":
            pytest.skip(f"docker pull {PINNED_OPENCLAW_IMAGE} to run the real session cleanup test")
        subprocess.run(["docker", "pull", "-q", PINNED_OPENCLAW_IMAGE], check=True, timeout=240)
    result = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "none", *label_args("openclaw-session-cap", 1),
         "-e", "MAINTENANCE=" + json.dumps(_session_maintenance()),
         "--entrypoint", "node", PINNED_OPENCLAW_IMAGE, "--input-type=module"],
        input=SESSION_STORE_PROBE, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    line = next(l for l in result.stdout.splitlines() if l.startswith("PROBE "))
    # 360 MB live + 300 MB orphan (200 + pointer) + 300 MB archives > 768 MB:
    # the oldest removable files go until the directory is under 614 MB.
    expected = {"liveMissing": [], "sessionsJsonEntries": 3, "orphanLeft": 0,
                "oldArchiveLeft": False, "newArchiveLeft": True}
    assert json.loads(line[6:]) == {"structured-extraction": expected, "main": expected}


def _session_stores(tmp_path, stores) -> Path:
    state_dir = tmp_path / "openclaw-state"
    for agent, content in stores.items():
        sessions = state_dir / "agents" / agent / "sessions"
        sessions.mkdir(parents=True)
        if content is not None:
            (sessions / "sessions.json").write_text(content, encoding="utf-8")
    return state_dir


def _cleanup_lines(result) -> dict:
    rows = [json.loads(line.split(" ", 1)[1]) for line in result.stdout.splitlines()
            if line.startswith("SESSION_CLEANUP ")]
    return {row["agent"]: row["status"] for row in rows}


def _cleaned_agents(tmp_path) -> list[str]:
    log = tmp_path / "cli" / "calls.jsonl"
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    for args in calls:
        assert args[:4] == ["sessions", "cleanup", "--enforce", "--store"] and args[-1] == "--json"
    return [Path(args[4]).parts[-3] for args in calls]


def _gateway_actions(calls) -> list[str]:
    actions = []
    for args in calls:
        if any("// SESSION_STORE_CLEANUP" in value for value in args):
            actions.append("cleanup")
        elif "openclaw-gateway" in args and ("stop" in args or "restart" in args):
            actions.append("stop" if "stop" in args else "restart")
    return actions


def test_session_cleanup_covers_every_store_while_the_gateway_is_stopped(tmp_path) -> None:
    _session_stores(tmp_path, {"main": "{}", "p1-research-child": '{"k":{"sessionId":"abc"}}', "empty": None})
    result, calls = _run_model_pool_script(tmp_path, token_present=False)
    assert result.returncode == 0, result.stderr
    assert _cleaned_agents(tmp_path) == ["main", "p1-research-child"]
    assert _cleanup_lines(result) == {"main": "ok", "p1-research-child": "ok"}
    assert _gateway_actions(calls) == ["stop", "cleanup", "restart"]


@pytest.mark.parametrize("damaged", ["{not json", "[]", '{"k":null}', '{"k":{"sessionId":"../x"}}'])
def test_damaged_session_store_is_never_cleaned_and_fails_the_step(tmp_path, damaged) -> None:
    _session_stores(tmp_path, {"broken": damaged, "main": "{}"})
    result, calls = _run_model_pool_script(tmp_path, token_present=False)
    assert result.returncode == 1
    assert "OPENCLAW_SESSION_CLEANUP_FAILED" in result.stderr
    assert "Configured OpenClaw" not in result.stdout
    assert _cleanup_lines(result) == {"broken": "failed", "main": "ok"}
    assert _cleaned_agents(tmp_path) == ["main"]
    assert _gateway_actions(calls) == ["stop", "cleanup", "restart"]


def test_failed_session_cleanup_is_reported_and_not_masked(tmp_path) -> None:
    _session_stores(tmp_path, {"main": "{}", "other": "{}"})
    result, calls = _run_model_pool_script(
        tmp_path, token_present=False,
        extra_env={"TEST_CLEANUP_FAIL_AGENT": "main", "OPENCLAW_MODEL_CHAIN": "nobody/unknown"},
    )
    # A refused chain (advisory exit 3) must not hide the failed cleanup.
    assert result.returncode == 1
    assert "OPENCLAW_SESSION_CLEANUP_FAILED" in result.stderr
    assert "Configured OpenClaw" not in result.stdout
    assert _cleanup_lines(result) == {"main": "failed", "other": "ok"}
    assert _gateway_actions(calls) == ["stop", "cleanup", "restart"]


# Runs inside the pinned image: one store per agent kind, orphan files on both
# sides of the age limit, then the inline step of the configure script.
ORPHAN_PROBE = r"""
const fs = require("fs");
const path = require("path");
const { execFileSync } = require("child_process");
const stateDir = path.join(process.env.HOME, ".openclaw");
fs.mkdirSync(stateDir, { recursive: true });
fs.writeFileSync(path.join(stateDir, "openclaw.json"), JSON.stringify({
  session: { maintenance: JSON.parse(process.env.MAINTENANCE) },
  agents: { list: [{ id: "structured-extraction" }, { id: "memory-index" }] },
}));
const [LIVE, OLD, YOUNG] = ["1", "2", "3"].map((d) => `${d.repeat(8)}-1111-4111-8111-${d.repeat(12)}`);
const names = (id) => [`${id}.jsonl`, `${id}.trajectory.jsonl`, `${id}.trajectory-path.json`];
const agents = ["main", "p1", "p1-research-child", "structured-extraction"];
const dirOf = (agent) => path.join(stateDir, "agents", agent, "sessions");
for (const agent of [...agents, "broken"]) {
  const dir = dirOf(agent);
  fs.mkdirSync(dir, { recursive: true });
  for (const [id, days] of [[LIVE, 31], [OLD, 31], [YOUNG, 29]]) {
    for (const name of names(id)) {
      const file = path.join(dir, name);
      fs.writeFileSync(file, "x");
      const when = new Date(Date.now() - days * 86400e3);
      fs.utimesSync(file, when, when);
    }
  }
  fs.writeFileSync(path.join(dir, "sessions.json"), agent === "broken" ? "{not json"
    : JSON.stringify({ [`agent:${agent}:openresponses:x`]: { sessionId: LIVE, updatedAt: Date.now() } }));
}
let exit = 0;
try {
  execFileSync("node", ["-e", process.env.STEP], { cwd: "/app", stdio: "inherit" });
} catch (err) {
  exit = err.status;
}
const report = {};
for (const agent of [...agents, "broken"]) {
  const left = new Set(fs.readdirSync(dirOf(agent)));
  report[agent] = {
    live: names(LIVE).filter((n) => left.has(n)).length,
    old: names(OLD).filter((n) => left.has(n)).length,
    young: names(YOUNG).filter((n) => left.has(n)).length,
    store: left.has("sessions.json"),
  };
}
console.log("PROBE " + JSON.stringify({ exit, report }));
"""


def test_pinned_cleanup_step_removes_only_aged_orphans_of_every_agent() -> None:
    present = shutil.which("docker") and subprocess.run(
        ["docker", "image", "inspect", PINNED_OPENCLAW_IMAGE], capture_output=True, timeout=15,
    ).returncode == 0
    if not present:
        if os.getenv("CI") != "true":
            pytest.skip(f"docker pull {PINNED_OPENCLAW_IMAGE} to run the real session cleanup test")
        subprocess.run(["docker", "pull", "-q", PINNED_OPENCLAW_IMAGE], check=True, timeout=240)
    step = re.search(r"<<'SESSION_CLEANUP_JS' \|\| true\n(.*?)\nSESSION_CLEANUP_JS\n",
                     CONFIGURE_SCRIPT.read_text(encoding="utf-8"), re.DOTALL).group(1)
    result = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "none", *label_args("openclaw-session-cap", 1),
         "-e", "MAINTENANCE=" + json.dumps(_session_maintenance()), "-e", "STEP=" + step,
         "--entrypoint", "node", PINNED_OPENCLAW_IMAGE],
        input=ORPHAN_PROBE, capture_output=True, text=True, timeout=180, check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    probe = json.loads(next(l for l in result.stdout.splitlines() if l.startswith("PROBE "))[6:])
    cleaned = {"live": 3, "old": 0, "young": 3, "store": True}
    assert probe == {"exit": 1, "report": {
        "main": cleaned, "p1": cleaned, "p1-research-child": cleaned, "structured-extraction": cleaned,
        # Damaged store: nothing is removed.
        "broken": {"live": 3, "old": 3, "young": 3, "store": True},
    }}
