"""Persona agent sync against the real pinned OpenClaw, not a fake that accepts any config.

On 2026-12-09 every hosted ensure failed on keys that OpenClaw 2026.7.1 rejects and the test fakes had
accepted (#8691). Here the real CLI validates each write, and OpenClaw's own tool builder reports which
tools each agent ends up with. Needs Docker; outside CI it runs only if the image is already present.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid

import pytest

from integrations.openclaw import persona_agent_sync as sync
from scripts.disposable_container import label_args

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


def test_mcp_config_roundtrip_never_exposes_resolved_settings(gateway, tmp_path, monkeypatch):
    from integrations.openclaw.test_governed_mcp_registration import ON

    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "reg.lock"))
    sample = {"PERSONA_TOOL_BROKER_TOKEN": uuid.uuid4().hex,
              "PERSONA_TOOL_BROKER_URL": f"http://fixture-{uuid.uuid4().hex}.invalid"}
    seed = {"agents": {"list": [{"id": "main"}, {"id": "consult-test", "tools": {"allow": [], "deny": ["*"]}}]}}
    assert _exec(gateway, ["sh", "-c", f"mkdir -p $(dirname {CONFIG}) && cat > {CONFIG}"],
                 json.dumps(seed)).returncode == 0

    def cli(args, *, raw_read=True):
        if raw_read and args[1:4] == ["config", "get", "mcp.servers"]:
            raw = _exec(gateway, ["cat", CONFIG])
            assert not any(v in raw.stdout for v in sample.values())
            raw.stdout = json.dumps(json.loads(raw.stdout).get("mcp", {}).get("servers", {}))
            return raw
        # The adapter writing the file has no Gateway URL in its environment.
        env = {k: v for k, v in sample.items() if not raw_read or k.endswith("_TOKEN")}
        out = _exec(gateway, ["env", *(f"{k}={v}" for k, v in env.items()), *args])
        assert not any(v in out.stdout + out.stderr for v in sample.values())
        return out

    receipt = sync.ensure_governed_mcp_servers(cli, env={**ON, **sample})
    assert len(receipt["registered"]) == 2
    assert not any(v in json.dumps(receipt) for v in sample.values())
    read = cli(["openclaw", "config", "get", "mcp.servers", "--json"], raw_read=False)
    assert read.returncode == 0 and set(json.loads(read.stdout)) == set(receipt["registered"])
