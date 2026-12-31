"""Exercise Tool Search through the provider boundary of the pinned Gateway."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Header
from fastapi.responses import StreamingResponse

from integrations.openclaw import persona_agent_sync as sync
from integrations.openclaw.persona_agent_sync import (
    PERSONA_NATIVE_AGENT_TOOL_PROFILE,
    TOP_LEVEL_TOOL_SEARCH,
    _split_runtime_policy,
    research_child_agent_id,
)
from integrations.openclaw.persona_ooda_runtime import run_persona_ooda_turn
from persona_tool_runtime_schema_probe import (
    PINNED_OPENCLAW_IMAGE as IMAGE,
    _validate_session_snapshot,
    PLUGIN_DIR,
    _free_port,
    _http_json,
    _start_uvicorn_app,
)
from scripts.disposable_container import label_args
from services.memory import main as memory
from services.memory.test_main import JWT_SECRET, _make_jwt
from services.persona.persona_cycle_controller import PersonaCycleController, ToolRecordError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as adapter  # noqa: E402
import persona_tool_broker as ptb  # noqa: E402
from persona_tool_broker import BrokerConfig, PersonaToolBroker, http_memory_get  # noqa: E402

AGENT = "persona-alpha"
RECALL = "persona_memory_recall"
SUBMIT = "persona_proposal_submit"
CHILD = research_child_agent_id(AGENT)
SPAWN, YIELD = "openclaw:core:sessions_spawn", "openclaw:core:sessions_yield"
SEGMENT = "read_action_evidence_segment"
CHECKSUM = "a" * 64
CHILD_ANSWER = f"Momentum holds. artifact_id: art-42, checksum: {CHECKSUM}"
STEPS = [
    (f"openclaw:pantheon-persona-tools:{RECALL}", {"bank": "own", "query": "momentum"}),
    (f"openclaw:pantheon-persona-tools:{SUBMIT}", {
        "kind": "no_action", "reason": "No change", "case_file_item_ids": [], "evidence_refs": [],
        "none_applicable_reason": "No applicable case file item",
    }),
    (SPAWN, {"agentId": "persona-child-alpha", "task": "Check momentum"}),
    (YIELD, {}),
]


def _delegating_parent(child_returned, found, yields, discovery):
    """Find sessions_spawn, spawn, maybe yield, wait for the child's own answer, read its artifact, propose."""
    def tool_call(target, args):
        return "tool_call", {"id": target, "args": args}

    yield "tool_search", {"query": "spawn a research child session"}
    messages = yield "tool_search", {"query": "yield until the child returns"}
    found += [json.dumps(m["content"]) for m in messages if m["role"] == "tool"]

    def read(messages):
        content = next(m["content"] for m in reversed(messages) if m["role"] == "tool")
        return json.loads(content[0]["text"] if isinstance(content, list) else content)

    snapshot = "openclaw:pantheon-persona-tools:persona_capability_snapshot"
    messages = yield tool_call(snapshot, {"query": "sessions_spawn"})
    before = read(messages)["result"]["details"]
    discovery.append(before)
    hint = before["unknown_or_degraded"][0]["discovery"]
    messages = yield "tool_describe", hint["tool_describe"]
    discovery.append(read(messages))
    messages = yield tool_call(snapshot, hint["recheck"])
    after = read(messages)["result"]["details"]
    discovery.append(after)
    spawn = next((e for e in after["effective"] if e["capability_id"] == "sessions_spawn"), None)
    if not spawn:
        for target, args in STEPS[:2]:
            yield tool_call(target, args)
        return
    messages = yield tool_call(SPAWN, {"agentId": spawn["approved_child_agent_id"], "task": "Check momentum", "label": "momentum"})
    if yields:
        messages = yield tool_call(YIELD, {})
    for _ in range(25):
        answer = re.search(r"artifact_id: (\S+), checksum: ([0-9a-f]{64})", json.dumps(
            [m["content"] for m in messages if m["role"] == "user"]))
        if answer and child_returned():
            break
        time.sleep(1)
        messages = yield "tool_search", {"query": "yield"}
    yield tool_call(f"openclaw:pantheon-persona-tools:{SEGMENT}", {
        "ticket_id": "rt-42", "kind": "research_artifact", "artifact_id": answer[1], "checksum": answer[2]})
    yield tool_call(*STEPS[0])
    yield tool_call(*STEPS[1])


def _scripted_model(offered, parent=None):
    parent = parent or (("tool_call", {"id": target, "args": args}) for target, args in STEPS)
    app = FastAPI()

    @app.post("/v1/chat/completions")
    def chat(body: dict):
        delta = {"role": "assistant"}
        first_user = next(m for m in body["messages"] if m["role"] == "user")
        is_child = "[Subagent Task]" in json.dumps(first_user)
        index = len(offered)
        step = None
        if not is_child:
            offered.append(sorted(tool["function"]["name"] for tool in body.get("tools", [])))
            try:
                step = parent.send(body["messages"] if index else None)
            except StopIteration:
                pass
        if step:
            delta["tool_calls"] = [{
                "index": 0, "id": f"call_{index}", "type": "function",
                "function": {"name": step[0], "arguments": json.dumps(step[1])},
            }]
        else:
            delta["content"] = CHILD_ANSWER if is_child else "Finished."

        def stream():
            for data, finish in [(delta, None), ({}, "tool_calls" if "tool_calls" in delta else "stop")]:
                chunk = {
                    "id": f"chatcmpl-{index}", "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": body["model"],
                    "choices": [{"index": 0, "delta": data, "finish_reason": finish}],
                }
                yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


@contextmanager
def _serve(app):
    port = _free_port()
    server, thread = _start_uvicorn_app(app, port)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        assert not thread.is_alive()


@pytest.fixture
def plugin(tmp_path):
    present = shutil.which("docker") and subprocess.run(
        ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=15,
    ).returncode == 0
    if not present:
        if os.getenv("CI") != "true":
            pytest.skip(f"docker pull {IMAGE} to run the real Tool Search test")
        # A missing Docker daemon or unavailable image must fail CI.
        subprocess.run(["docker", "pull", "-q", IMAGE], check=True, timeout=240)
    # The plugin suite runs npm ci concurrently. Compile this checkout in isolation.
    build = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, build, ignore=shutil.ignore_patterns("node_modules", "dist"))
    subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=build, check=True, timeout=90)
    subprocess.run(["npm", "run", "build"], cwd=build, check=True, timeout=60)
    # Mount only the compiled extension and manifests in the Gateway.
    extension = tmp_path / "pantheon-persona-tools"
    shutil.copytree(build / "dist" / "src", extension / "dist" / "src")
    for manifest in ("package.json", "openclaw.plugin.json"):
        shutil.copy2(build / manifest, extension / manifest)
    # Only fixture assets are mounted. The image runs as a different uid under worker umask 077.
    for path in (extension, *extension.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return extension


@contextmanager
def _gateway(plugin, agents, model_url, broker_url, broker_token, *, servers=None):
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    token = uuid.uuid4().hex
    name = f"persona-tool-call-{uuid.uuid4().hex[:12]}"
    config = plugin.parent / "openclaw.json"
    config.write_text(json.dumps({
        "gateway": {"mode": "local", "bind": "loopback", "http": {"endpoints": {"responses": {"enabled": True}}}},
        "models": {"providers": {"local-openai": {
            "baseUrl": f"{model_url}/v1", "apiKey": "test", "api": "openai-completions",
            "models": [{"id": "script", "name": "Script"}],
        }}},
        "tools": {"toolSearch": TOP_LEVEL_TOOL_SEARCH},
        "mcp": {"servers": servers or {}},
        "agents": {"defaults": {"skipBootstrap": True}, "list": agents},
    }))
    config.chmod(0o644)
    try:
        subprocess.run([
            "docker", "run", "-d", *label_args("persona-tool-call-real-openclaw", 1),
            "--name", name, "--network", "host",
            "-v", f"{config}:/tmp/gateway.json:ro",
            "-v", f"{plugin}:/app/dist/extensions/pantheon-persona-tools:ro",
            "-e", f"PERSONA_TOOL_BROKER_URL={broker_url}/internal/persona-tools/v1",
            "-e", f"PERSONA_TOOL_BROKER_TOKEN={broker_token}", "-e", f"OPENCLAW_GATEWAY_TOKEN={token}",
            "--entrypoint", "sh", IMAGE, "-ec",
            "mkdir -p ~/.openclaw && cp /tmp/gateway.json ~/.openclaw/openclaw.json && "
            f"exec node /app/dist/index.js gateway --bind loopback --port {port} --auth token",
        ], check=True, timeout=30)
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            try:
                if _http_json(f"{url}/readyz", timeout=2)[0] == 200:
                    break
            except OSError:
                pass
            if subprocess.check_output(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=5).strip() != b"true":
                pytest.fail("Gateway exited before readiness")
            time.sleep(1)
        else:
            pytest.fail("Gateway did not become ready")
        run = partial(run_persona_ooda_turn, gateway_url=url, token=token, timeout_seconds=90)
        run.container = name
        run.gateway_token = token
        run.gateway_url = url
        yield run
        if servers:
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=10)
            assert logs.returncode == 0
            assert not any(value in logs.stdout + logs.stderr for value in (broker_url, broker_token))
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=20)


def _in_child_sessions(container, command):
    return subprocess.check_output([
        "docker", "exec", container, "sh", "-ec",
        f"mkdir -p ~/.openclaw/agents/{CHILD}/sessions && cd ~/.openclaw/agents/{CHILD}/sessions && {command}",
    ], text=True, timeout=10)


def _local_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institution.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona.json"))


def _formal_sync_agents(tmp_path, monkeypatch, *, grants=None, effective=None):
    """The ``agents.list`` that the adapter's own persona ensure writes for the parent and its research child."""
    config = {
        "agents.list": [{"id": "main"}],
        "agents.defaults.model": {"primary": "local-openai/script", "fallbacks": []},
        "agents.defaults.models": {"local-openai/script": {"agentRuntime": {"id": "openclaw"}}},
    }

    def cli(args):
        if args[1:3] == ["agents", "add"]:
            config["agents.list"].append({"id": args[3], "model": args[args.index("--model") + 1]})
        elif args[1:3] == ["config", "set"]:
            config[args[3]] = json.loads(args[4])
        path = args[3] if args[1:3] == ["config", "get"] else "agents.list"
        return subprocess.CompletedProcess(args, 0, json.dumps(config.get(path)), "")

    monkeypatch.setenv("PANTHEON_OPENCLAW_AGENT_REGISTRY_LOCK", str(tmp_path / "registry.lock"))
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", AGENT)
    monkeypatch.setattr(adapter, "_gateway_state_agent_runner", cli)
    monkeypatch.setattr(adapter, "_gateway_state_soul_writer", lambda *_: None)
    monkeypatch.setattr(adapter, "_gateway_state_memory_materializer", lambda *_: None)
    ensured = adapter._sync_trading_persona_agent(adapter.OpenClawTradingPersonaEnsureRequest(
        persona={"persona_id": AGENT, "name": "Alpha", "mandate": "TW equity", "tenant_id": "tenant-dev"},
        workspace_ref=str(adapter._OPENCLAW_AGENT_WORKSPACE_ROOT / AGENT),
    ))
    assert ensured["research_child_agent_id"] == CHILD
    if effective:
        revision = {"revision_id": "ptp-alpha-r3", "state": "effective", "active_grants": effective}
        state = {"active_revision": revision["revision_id"], "revisions": [revision]}
        ensured = adapter._sync_trading_persona_agent(adapter.OpenClawTradingPersonaEnsureRequest(
            persona={"persona_id": AGENT, "name": "Alpha", "mandate": "TW equity", "tenant_id": "tenant-dev",
                     "metadata": {"tool_profile_state": state}},
            workspace_ref=str(adapter._OPENCLAW_AGENT_WORKSPACE_ROOT / AGENT),
        ))
        readback = sync.readback_agent_tool_profile(cli, AGENT)
        assert ensured["status"] == "updated"
        assert ensured["tool_profile"] == readback["tools"] == PERSONA_NATIVE_AGENT_TOOL_PROFILE
        assert ensured["unpublished_mcp"] == readback["unpublished_mcp"] == {
            ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL: "mcp_grant_schema_digest_mismatch"}
    if grants:
        profile = sync.build_governed_persona_tool_profile(
            enable_native_search_and_subagent=True, extra_granted_tools=list(grants))
        receipt = sync.sync_and_verify_persona_tool_profile(
            {"persona_id": AGENT, "tenant_id": "tenant-dev", "name": "Alpha", "mandate": "TW equity"},
            tool_profile=profile, expected_revision="ptp-alpha-r3", tenant_id="tenant-dev",
            tool_grants=grants, runner=cli, soul_writer=lambda *_: None, memory_materializer=lambda *_: None)
        assert receipt["verified"] and receipt["config_digest"] == sync.persona_tool_profile_config_digest(profile)
        assert sync.readback_agent_tool_profile(cli, AGENT)["tools"] == profile
        # Daily ensure must preserve the grant and leave the child's policy untouched.
        adapter._sync_trading_persona_agent(adapter.OpenClawTradingPersonaEnsureRequest(
            persona={"persona_id": AGENT, "name": "Alpha", "mandate": "TW equity", "tenant_id": "tenant-dev"},
            workspace_ref=str(adapter._OPENCLAW_AGENT_WORKSPACE_ROOT / AGENT),
        ))
        assert sync.readback_agent_tool_profile(cli, AGENT)["config_digest"] == receipt["config_digest"]
    return config["agents.list"]


def _gateway_reader(tmp_path, monkeypatch):
    # Generate an ephemeral fixture identity for the adapter's normal operator.read batch.
    device = tmp_path / "device.json"
    subprocess.run(["node", "-e", """
        const crypto = require("node:crypto");
        const {privateKey, publicKey} = crypto.generateKeyPairSync("ed25519");
        const raw = publicKey.export({type:"spki", format:"der"}).subarray(-32);
        require("node:fs").writeFileSync(process.argv[1], JSON.stringify({
          deviceId: crypto.createHash("sha256").update(raw).digest("hex"),
          privateKeyPem: privateKey.export({type:"pkcs8", format:"pem"}),
          publicKeyPem: publicKey.export({type:"spki", format:"pem"}),
        }), {mode:0o600});
    """, str(device)], check=True, timeout=10)
    monkeypatch.setenv("OPENCLAW_DEVICE_IDENTITY_PATH", str(device))
    monkeypatch.setenv("OPENCLAW_NODE_BIN", shutil.which("node"))


def _broker(tmp_path, memory_url, agent_lookup, **kwargs):
    config = BrokerConfig(
        enabled=True, token=uuid.uuid4().hex, state_path=str(tmp_path / "broker.db"),
        memory_api_url=memory_url, memory_auth_token=_make_jwt(), memory_actor_id="memory-operator-1",
        memory_actor_roles=("operator",),
    )
    return config, PersonaToolBroker(config, agent_lookup=agent_lookup, memory_get=http_memory_get(config), **kwargs)


def _observe_hooks(broker, monkeypatch):
    hooks, handle = [], broker.handle

    def observe(**kwargs):
        response = handle(**kwargs)
        if kwargs.get("authorize_only"):
            hooks.append((kwargs["body"], response.body.get("reason")))
        return response

    monkeypatch.setattr(broker, "handle", observe)
    monkeypatch.setattr(adapter, "_PERSONA_TOOL_BROKER", broker)
    return hooks


def test_tool_search_records_one_proposal(plugin, tmp_path, monkeypatch, capsys):
    _local_memory(tmp_path, monkeypatch)
    agent = {"id": AGENT, "model": "local-openai/script", "tools": PERSONA_NATIVE_AGENT_TOOL_PROFILE}
    offered = []
    with _serve(memory.app) as memory_url, _serve(_scripted_model(offered)) as model_url:
        config, broker = _broker(tmp_path, memory_url, {AGENT: agent}.get)
        hooks = _observe_hooks(broker, monkeypatch)
        with _serve(adapter.app) as broker_url, _gateway(
                plugin, [{"id": "main"}, _split_runtime_policy(agent)[0]], model_url, broker_url, config.token) as runner:
            controller = PersonaCycleController(None, None, store_path=tmp_path / "cycle.jsonl",
                                                turn_runner=runner, tool_broker=broker)
            use = {}
            try:
                controller._brokered_turn({"persona_id": AGENT}, "Recall memory and propose.", use)
            except ToolRecordError as exc:
                refused = [(h["params"].get("id", h["tool"]), reason) for h, reason in hooks if reason]
                pytest.fail(f"{exc.reason}, refused={refused}, provider tools={offered}")
    assert offered == [["tool_call", "tool_describe", "tool_search"]] * (len(STEPS) + 1)
    assert use["memory_recall_ok"] == use["proposals_recorded"] == 1
    assert use["tool_call_by_target"] == {RECALL: 1, SUBMIT: 1}
    record = broker.run_record(use["run_ref"])
    assert [p["kind"] for p in record["proposals"]] == ["no_action"]
    assert [(c["tool"], c.get("native_target_id"), c["outcome"]) for c in record["calls"]] == [
        ("tool_call", RECALL, "ok"), (RECALL, None, "ok"),
        ("tool_call", SUBMIT, "ok"), (SUBMIT, None, "recorded"),
        ("tool_call", None, "refused"), ("tool_call", None, "refused"),
    ]
    assert [(h["tool"], reason) for h, reason in hooks] == [
        ("tool_call", None), (RECALL, None), ("tool_call", None), (SUBMIT, None),
        ("tool_call", "spawn_target_not_approved_research_child"), ("tool_call", "forbidden_tool_target"),
    ]
    outer = [h for h, _ in hooks if h["tool"] == "tool_call"]
    assert [h["params"]["id"] for h in outer] == [target for target, _ in STEPS]
    assert all(h["agent_id"] == AGENT and h["run_id"] == record["run_id"] for h, _ in hooks)
    assert len({h["session_key"] for h, _ in hooks}) == 1
    with capsys.disabled():
        print("Hook IDs", [(h["tool"], h.get("tool_call_id")) for h, _ in hooks], flush=True)
        print("OpenClaw 2026.7.1 Tool Search: memory_recall_ok=1 proposals_recorded=1", flush=True)


@pytest.mark.parametrize("yields", [False, True], ids=["wait", "refused_yield"])
def test_research_child_through_tool_call_returns_once(plugin, tmp_path, monkeypatch, capsys, yields):
    _local_memory(tmp_path, monkeypatch)
    agents = _formal_sync_agents(tmp_path, monkeypatch)
    assert [a.get("subagents") for a in agents] == [None, {"allowAgents": [CHILD]}, None]
    offered, events, reads, found, use = [], [], [], [], {}

    def owner_read(persona_id, **query):
        reads.append((persona_id, query["tenant_id"], query["artifact_id"], query["checksum"]))
        return {"ticket_id": query["ticket_id"], "kind": query["kind"], "artifact_id": query["artifact_id"],
                "checksum": CHECKSUM, "excerpt": "momentum table"}

    def child_returned():
        return any(name == "correlate_native_child_end" for name, _ in events)

    discovery = []
    _gateway_reader(tmp_path, monkeypatch)

    def capability(persona_id, *, tenant_id, run_purpose, snapshot_id=None):
        assert persona_id == AGENT and tenant_id == "tenant-dev"
        return {"persona_id": AGENT, "tenant_id": tenant_id, "status": "allowed", "executable": True,
                "run_purpose": run_purpose, "snapshot_id": snapshot_id or "fixture-snapshot",
                "effective_tools": adapter._persona_agent_registry_lookup(AGENT)["tools"]["allow"]}

    model = _scripted_model(offered, _delegating_parent(child_returned, found, yields, discovery))
    with _serve(memory.app) as memory_url, _serve(model) as model_url:
        config, broker = _broker(tmp_path, memory_url, adapter._persona_agent_registry_lookup,
                                 action_evidence_get=owner_read, capability_get=capability,
                                 gateway_catalog_get=adapter._persona_gateway_catalog_get)
        hooks = _observe_hooks(broker, monkeypatch)
        for name in ("correlate_native_child_spawn", "correlate_native_child_end"):
            def record(_original=getattr(broker, name), _name=name, **event):
                result = _original(**event)
                events.append((_name, event))
                return result
            monkeypatch.setattr(broker, name, record)
        with _serve(adapter.app) as broker_url, _gateway(
                plugin, agents, model_url, broker_url, config.token) as runner:
            controller = PersonaCycleController(None, None, store_path=tmp_path / "cycle.jsonl",
                                                turn_runner=runner, tool_broker=broker)
            controller.owners = SimpleNamespace(
                run_capability_binding=lambda persona, run_purpose: {"tenant_id": "tenant-dev"})
            monkeypatch.setattr(adapter._OPENCLAW_AGENT_PROVIDER, "_token", runner.gateway_token)
            monkeypatch.setattr(adapter._OPENCLAW_AGENT_PROVIDER, "_gateway_url", runner.gateway_url)
            assert adapter._can_use_direct_gateway_ws_batch()
            # One finished child from 31 days ago: the next spawn's store write must remove its files.
            stale = str(uuid.uuid4())
            entry = {"sessionId": stale, "updatedAt": int((time.time() - 31 * 86400) * 1000), "spawnDepth": 1}
            _in_child_sessions(runner.container, f"touch {stale}.jsonl {stale}.trajectory.jsonl && echo '"
                               + json.dumps({f"agent:{CHILD}:subagent:{stale}": entry}) + "' > sessions.json")
            try:
                controller._brokered_turn({"persona_id": AGENT}, "Delegate one check and propose.", use)
            except ToolRecordError as exc:
                pytest.fail(f"{exc.reason}, refused={[(h['params'].get('id'), why) for h, why in hooks if why]}")
            files = _in_child_sessions(runner.container, "find . -type f -printf '%s %f\\n'").splitlines()

    before, described, after = discovery
    assert all(row == ["tool_call", "tool_describe", "tool_search"] for row in offered)
    assert before["run_ref"] == after["run_ref"] == use["run_ref"]
    assert before["snapshot_id"] == after["snapshot_id"] == "fixture-snapshot"
    assert not before["effective"] and before["unknown_or_degraded"][0]["reason"] == "runtime_identity_unverified"
    # These are the actual tool results delivered to the scripted provider.
    unverified = before["unknown_or_degraded"][0]
    assert "approved_child_agent_id" not in unverified
    assert unverified["cost"] == unverified["quota"] == "unknown"
    spawn = after["effective"][0]
    assert spawn["approved_child_agent_id"] == CHILD
    assert spawn["cost"] == "1 child slot while active. Provider price and quota unknown."
    assert described["id"] == SPAWN and described["sourceName"] == "core"
    lookup = after["schema_lookup"]
    assert lookup["schema"] == described["parameters"], after["degraded_reasons"]
    assert lookup["schema_digest"] == ptb._schema_digest(described["parameters"])
    assert lookup["server_id"] == "openclaw-gateway-core"
    assert lookup["version"] == after["runtime"]["deployed_version"] == "2026.7.1"
    assert lookup["schema_provenance"] == "tool_describe_observed"
    assert {"runtime_identity_unverified:read", "runtime_identity_unverified:sessions_yield"} <= set(after["degraded_reasons"])
    summary, failures = _validate_session_snapshot(
        after, expected_persona_id=AGENT, expected_tenant_id="tenant-dev", expected_run_ref=use["run_ref"])
    assert not failures and summary["effective_tools"] == ["sessions_spawn"]
    assert [(h["params"].get("id", h["tool"]), why) for h, why in hooks if why] == (
        [(YIELD, "forbidden_tool_target")] if yields else [])
    assert "sessions_yield" not in [h["tool"] for h, _ in hooks]
    assert SPAWN in found[0] and YIELD in found[1]
    spawns = [h for h, _ in hooks if h["tool"] == "sessions_spawn" or (h["tool"] == "tool_call" and h["params"].get("id") == SPAWN)]
    outer, inner = (h["tool_call_id"] for h in spawns)
    assert re.fullmatch(rf"tool_search_code:{outer}:sessions_spawn:\d+", inner)

    rows = [e["payload"] for e in broker._store.list_child_events_for_run(use["run_ref"])
            if e["kind"] == "_child_delegation"]
    assert len(rows) == 1
    intersection = rows[0]["intersection"]
    assert spawn["quota"] == {
        "parent_call_limit": 80, "parent_calls_remaining": 78,  # two snapshots, no native audit charges
        "max_concurrent_children": intersection["max_concurrent_children"], "available_child_slots": 2,
        "child_max_broker_calls": intersection["max_calls"], "child_run_ttl_seconds": intersection["deadline_seconds"],
    }
    assert rows[0]["untrusted_child_output"] is True
    spawned = [event for name, event in events if name == "correlate_native_child_spawn"][0]
    assert f"[pantheon_spawn:{rows[0]['spawn_correlation_token']}]" in spawned["label"]
    assert (rows[0]["spawn_outer_tool_call_id"], rows[0]["spawn_tool_call_id"]) == (outer, inner)
    assert rows[0]["spawn_correlated"] is True and rows[0]["child_run_id"] == spawned["child_run_id"]
    assert rows[0]["child_session_key"].startswith(f"agent:{CHILD}:subagent:")
    assert reads == [(AGENT, "tenant-dev", "art-42", CHECKSUM)]
    counters = {k: use[k] for k in ("child_spawn", "child_completion", "child_artifact_readback_ok")}
    assert counters == {"child_spawn": 1, "child_completion": 1, "child_artifact_readback_ok": 1}
    assert [p["kind"] for p in broker.run_record(use["run_ref"])["proposals"]] == ["no_action"]
    assert use["child_announce"] == 1
    assert use["proposals_recorded"] == 1 and use["tool_call_by_target"]["sessions_spawn"] == 1
    assert sum(name.endswith(".trajectory.jsonl") for name in files) == 1
    assert not any(name.endswith((f"{stale}.jsonl", f"{stale}.trajectory.jsonl")) for name in files)
    with capsys.disabled():
        print(f"OpenClaw 2026.7.1 research child via tool_call (sessions_yield refused={yields}):",
              json.dumps(counters), flush=True)
        print("Synced parent subagents", json.dumps(agents[1]["subagents"]), flush=True)
        print("Spawn event", json.dumps(spawned), flush=True)
        print("Research-child session files (bytes, name):", files, flush=True)


def _discover(tool, keyword, observed, market_args):
    def read(messages):
        response = next(m["content"] for m in reversed(messages) if m["role"] == "tool")
        if isinstance(response, list):
            response = response[0]["text"]
        return json.loads(response)

    for query in (tool, keyword, "pantheon-"):
        messages = yield "tool_search", {"query": query}
        observed.append(read(messages))
    if observed[0]:
        target = observed[0][0]["id"]
        messages = yield "tool_describe", {"id": target}
        observed.append(read(messages))
        if market_args:
            messages = yield "tool_call", {"id": target, "args": market_args}
            observed.append(read(messages))
    messages = yield "tool_call", {
        "id": "openclaw:pantheon-persona-tools:persona_capability_snapshot", "args": {"query": tool}}
    observed.append(read(messages))
    for target, args in STEPS[:2]:
        yield "tool_call", {"id": target, "args": args}


@pytest.fixture
def worker_owner(monkeypatch):
    """Real owner MCP facade with controlled readiness. Never execute a research job."""
    path = Path(__file__).resolve().parents[2] / "research-worker-gateway" / "mcp_facade.py"
    spec = importlib.util.spec_from_file_location("fixture_rwg_mcp", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    state = {"statsmodels_invocable": True, "isolation": {
        "available": True, "rlimit_isolation": True, "network_isolation": "linux_unshare_unprivileged_user_netns"}}
    facade = module.ResearchWorkerMcpFacade(readiness_fn=lambda: state, worker_registry_fn=dict,
                                            execute_diagnostics_fn=lambda *_: pytest.fail("unexpected job"))
    app = FastAPI()
    token = uuid.uuid4().hex
    methods = []

    @app.post("/mcp")
    def rpc(body: dict, authorization: str = Header()):
        assert authorization == f"Bearer {token}"
        methods.append(body["method"])
        assert body["method"] in {"initialize", "tools/list"}
        result = facade.handle_jsonrpc(body, host_context=None)
        if body["method"] == "tools/list" and state.get("bad_digest"):
            result["result"]["tools"][0]["_meta"]["schema_digest"] = "unknown"
        return result

    with _serve(app) as url:
        yield {"research_worker_mcp_enabled": True, "research_worker_gateway_url": url,
               "research_worker_gateway_token": token}, state, methods


def test_worker_catalog_requires_isolation_and_digest(worker_owner, tmp_path):
    kwargs, state, methods = worker_owner
    broker = PersonaToolBroker(BrokerConfig(enabled=True, token=uuid.uuid4().hex,
                                            state_path=str(tmp_path / "broker.db"), **kwargs),
                               agent_lookup=lambda _: None, memory_get=lambda *_: {})
    state["isolation"]["available"] = False
    assert broker.research_worker_descriptor() is None
    assert methods == ["initialize"]
    state["isolation"]["available"] = True
    state["bad_digest"] = True
    assert broker.research_worker_descriptor() is None
    assert methods[-1] == "tools/list"


STALE_MARKET_DIGEST = "sha256:ec7ac0d1c62a1ee4374b44e051e85445139402d0f87e4e5c9096f4b3df6039d4"


@pytest.mark.parametrize("tool,keyword,server,version,digest", [
    pytest.param(ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL, "daily bars", ptb.MARKET_DATA_MCP_SERVER_ID,
                 ptb.MARKET_DATA_TOOL_VERSION, None, id="incomplete-market-grant"),
    pytest.param(ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL, "daily bars", ptb.MARKET_DATA_MCP_SERVER_ID,
                 ptb.MARKET_DATA_TOOL_VERSION, STALE_MARKET_DIGEST, id="stale-market-grant"),
    (ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL, "daily bars", ptb.MARKET_DATA_MCP_SERVER_ID,
     ptb.MARKET_DATA_TOOL_VERSION, ptb.MARKET_DATA_SCHEMA_DIGEST),
    (ptb.PERSONA_RESEARCH_BACKTEST_TOOL, "vectorbt", ptb.RESEARCH_BACKTEST_MCP_SERVER_ID,
     ptb.RESEARCH_BACKTEST_TOOL_VERSION, ptb.RESEARCH_BACKTEST_SCHEMA_DIGEST),
    (ptb.PERSONA_PRICING_ANALYTICS_TOOL, "QuantLib", ptb.PRICING_ANALYTICS_MCP_SERVER_ID,
     ptb.PRICING_ANALYTICS_TOOL_VERSION, ptb.PRICING_ANALYTICS_SCHEMA_DIGEST),
    (ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL, "statsmodels", ptb.QUANT_DIAGNOSTICS_MCP_SERVER_ID,
     ptb.QUANT_DIAGNOSTICS_TOOL_VERSION, ptb.QUANT_DIAGNOSTICS_SCHEMA_DIGEST),
])
def test_granted_mcp_discovery(plugin, tmp_path, monkeypatch, tool, keyword, server, version, digest, request):
    _exercise_grant(plugin, tmp_path, monkeypatch, tool, keyword, server, version, digest, request)


def test_granted_market_snapshot_parquet(tmp_path, monkeypatch, request):
    """Only the owner readback needs Arrow. Always exercise market discovery above."""
    pytest.importorskip("pyarrow", reason="Real Parquet snapshot requires the full market data dependencies")
    _exercise_grant(request.getfixturevalue("plugin"), tmp_path, monkeypatch,
                    ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL, "daily bars", ptb.MARKET_DATA_MCP_SERVER_ID,
                    ptb.MARKET_DATA_TOOL_VERSION, ptb.MARKET_DATA_SCHEMA_DIGEST, request, snapshot=True)


def _exercise_grant(plugin, tmp_path, monkeypatch, tool, keyword, server, version, digest, request, *, snapshot=False):
    from integrations.openclaw.test_governed_mcp_registration import ON

    _local_memory(tmp_path, monkeypatch)
    pin = {"governance_decision_id": "fixture-grant", "tool_version": version, "server_id": server,
           "schema_digest": digest, "data_classes": ["market_daily", "official_reference"],
           "expires_at": "2099-01-01T00:00:00Z", "read_write_behavior": "read_only"}
    if digest is None:
        del pin["schema_digest"]
    withheld = digest in (None, STALE_MARKET_DIGEST)
    if withheld:
        agents = _formal_sync_agents(tmp_path, monkeypatch, effective={tool: pin})
    else:
        agents = _formal_sync_agents(tmp_path, monkeypatch, grants={tool: pin})
    env = {**ON, "PERSONA_QUANTLIB_PRICING_ENABLED": "true", "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    servers = {sid: sync.build_governed_mcp_server_entry(sid, env)
               for sid, enabled in sync.governed_mcp_activation(env).items() if enabled}
    lookup = adapter._persona_agent_registry_lookup
    assert lookup(AGENT)["pantheon_tool_grants"] == {tool: pin}
    assert tool not in lookup(CHILD)["tools"]["allow"]

    def capability(persona_id, *, tenant_id, run_purpose, snapshot_id=None):
        assert persona_id == AGENT and tenant_id == "tenant-dev"
        return {"persona_id": AGENT, "status": "allowed", "executable": True, "run_purpose": run_purpose,
                "snapshot_id": snapshot_id or "fixture-snapshot", "profile_revision": "ptp-alpha-r3",
                "effective_tools": sorted(set(lookup(AGENT)["tools"]["allow"]) | {tool}), "tool_pins": {tool: pin}}

    _gateway_reader(tmp_path, monkeypatch)
    offered, observed, use = [], [], {}
    market_args = {}
    config_args = {"research_backtest_connector_enabled": True, "quantlib_pricing_connector_enabled": True}
    readers = {}
    if tool == ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL:
        config_args, _, methods = request.getfixturevalue("worker_owner")
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    if tool == ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL:
        config_args["market_data_connector_enabled"] = True
    if snapshot:
        from services.research import governed_market_dataset as gmd
        from test_persona_tool_broker import _p2a_parquet_store

        root, days, as_of, _, _ = _p2a_parquet_store(tmp_path)
        policy = gmd.MarketPolicy(window_days=30, min_history_days=10, liquidity_days=5, min_liquidity_observations=3)
        config_args["market_data_store_root"] = str(root)
        market_args = {"instruments": ["2330"], "start_date": days[0], "end_date": days[-1],
                       "as_of": as_of, "purpose": "momentum", "limit": 2}
    model = _scripted_model(offered, _discover(tool, keyword, observed, market_args))
    with _serve(memory.app) as memory_url, _serve(model) as model_url:
        config = BrokerConfig(enabled=True, token=uuid.uuid4().hex, state_path=str(tmp_path / "broker.db"),
                              memory_api_url=memory_url, memory_auth_token=_make_jwt(),
                              memory_actor_id="memory-operator-1", memory_actor_roles=("operator",), **config_args)
        if market_args:
            reader = ptb.governed_market_data_get(config)
            readers["market_data_get"] = lambda **kw: reader(policy=policy, **kw)
        broker = PersonaToolBroker(config, agent_lookup=lookup, memory_get=http_memory_get(config),
                                   capability_get=capability, gateway_catalog_get=adapter._persona_gateway_catalog_get, **readers)
        hooks = _observe_hooks(broker, monkeypatch)
        with _serve(adapter.app) as broker_url, _gateway(
                plugin, agents, model_url, broker_url, config.token, servers=servers) as runner:
            monkeypatch.setattr(adapter._OPENCLAW_AGENT_PROVIDER, "_token", runner.gateway_token)
            monkeypatch.setattr(adapter._OPENCLAW_AGENT_PROVIDER, "_gateway_url", runner.gateway_url)
            assert adapter._can_use_direct_gateway_ws_batch()
            controller = PersonaCycleController(None, None, store_path=tmp_path / "cycle.jsonl",
                                                turn_runner=runner, tool_broker=broker)
            controller.owners = SimpleNamespace(
                run_capability_binding=lambda persona, run_purpose: {"tenant_id": "tenant-dev"})
            live = json.loads(subprocess.check_output([
                "docker", "exec", runner.container, "node", "-e",
                "console.log(JSON.stringify(require('/home/node/.openclaw/openclaw.json').agents.list))",
            ], text=True, timeout=15))
            readback = sync.readback_agent_tool_profile_from_agents(live, AGENT)
            assert readback["pantheon_tool_grants"] == {tool: pin}
            assert readback["config_digest"] == sync.persona_tool_profile_config_digest(lookup(AGENT)["tools"])
            controller._brokered_turn({"persona_id": AGENT}, "Check the granted tool.", use)
    assert use["memory_recall_ok"] == use["proposals_recorded"] == 1
    assert not [reason for _, reason in hooks if reason]
    assert all(names == ["tool_call", "tool_describe", "tool_search"] for names in offered)
    record = broker.run_record(use["run_ref"])
    cap = observed.pop()["result"]["details"]
    if withheld:
        assert not cap["effective"]
        assert cap["unknown_or_degraded"][0]["reason"] == "schema_digest_mismatch"
        assert len(observed) == 3 and not any(r["source"] == "mcp" for rows in observed for r in rows)
        assert tool not in record["granted_tools"] and tool not in record["allowed_tools"]
        assert not any(c["tool"] == tool or c.get("native_target_id") == tool for c in record["calls"])
        return
    assert record["granted_tools"] == [tool] and tool in record["allowed_tools"]
    published = f"{server[:30]}__{tool}"
    for results in observed[:3]:
        matches = [r for r in results if r["source"] == "mcp"]
        assert [r["id"] for r in matches] == [f"mcp:bundle-mcp:{published}"], results
        assert matches[0]["mcp"]["serverName"] == server
        assert matches[0]["mcp"]["toolName"] == tool
    if tool == ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL:
        # Search, tools.effective and the independent Broker read use only owner metadata.
        assert len(methods) >= 4 and methods == ["initialize", "tools/list"] * (len(methods) // 2)
    assert observed[3]["name"] == published
    parameters = observed[3]["parameters"]
    if tool == ptb.PERSONA_RESEARCH_BACKTEST_TOOL:
        # JS serializes integral number bounds without .0. Check every field and use
        # the existing P2-C canonicalizer for the owner-pinned wire digest.
        assert parameters == ptb.RESEARCH_BACKTEST_PARAMETERS_SCHEMA
        script = """
        import {computeResearchAuthoritySchemaDigest} from './dist/src/research_authority_mcp.js';
        import {readFileSync} from 'node:fs';
        console.log(computeResearchAuthoritySchemaDigest(JSON.parse(readFileSync(0, 'utf8'))));
        """
        measured = subprocess.check_output(["node", "--input-type=module", "-e", script], cwd=plugin,
                                           input=json.dumps(parameters), text=True, timeout=10).strip()
    else:
        measured = ptb._schema_digest(parameters)
    assert measured == digest
    if snapshot:
        details = observed[4]["result"]["details"]
        assert "structuredContent" not in details, "Gateway details must not duplicate structuredContent"
        result = json.loads(observed[4]["result"]["content"][0]["text"])
        receipt = result["receipt"]
        assert receipt["persona_id"] == AGENT and receipt["tenant_id"] == "tenant-dev"
        assert receipt["run_ref"] == use["run_ref"] and receipt["read_only"]
        assert all(receipt[key] == pin[key] for key in ("server_id", "schema_digest", "tool_version", "governance_decision_id"))
        assert "canonical_ids" not in result
        assert receipt["snapshot_ref"] in receipt["canonical_ids"]
        assert len(result["rows"]) == 2 and gmd.verify_snapshot(receipt["snapshot_id"], root, policy=policy)
        calls = record["calls"]
        assert receipt["snapshot_ref"] in next(c["canonical_ids"] for c in calls if c["tool"] == tool)
        assert [c["outcome"] for c in calls if c["tool"] == tool or c.get("native_target_id") == tool] == ["ok", "ok"]

    # Only Parquet and RWG have a configured owner in this fixture. A listed
    # schema alone cannot make an unconfigured compute or market route callable.
    available = snapshot or tool == ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL
    entry, = cap["effective" if available else "unknown_or_degraded"]
    if not available:
        assert entry["reason"] == ("market_data_source_unconfigured" if tool == ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL
                                   else "research_compute_service_unconfigured")
    assert entry["schema_provenance"] == (
        "research_worker_tools_list" if tool == ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL else "gateway_mcp_registration")
    assert entry["name"] == tool and entry["invocable"] is available
    assert (entry["server_id"], entry["version"], entry["schema_digest"]) == (server, version, digest)


def _parse_gateway_mcp_tool_message(messages):
    """Extract and parse a tool_call result delivered to the model provider via OpenClaw 2026.7.1."""
    raw = next(m["content"] for m in reversed(messages) if m["role"] == "tool")
    if isinstance(raw, list):
        raw = raw[0]["text"]
    assert "truncat" not in raw.lower(), f"Gateway truncated tool message ({len(raw)} chars)"
    outer = json.loads(raw)
    result = outer.get("result") or {}
    details = result.get("details") or {}
    assert "structuredContent" not in details, "Gateway details must not duplicate structuredContent"
    content = result.get("content") or []
    assert isinstance(content, list) and content and content[0].get("type") == "text"
    return raw, json.loads(content[0]["text"]), bool(result.get("isError") or details.get("status") == "error")


def test_p2_mcp_result_readback_through_gateway_no_optional_deps(plugin, worker_owner, tmp_path, monkeypatch, capsys):
    """Always-run pinned OpenClaw 2026.7.1 readback test (zero optional research deps, zero /tmp scripts)."""
    from datetime import date, timedelta
    from integrations.openclaw.test_governed_mcp_registration import ON
    from services.persona import persona_cycle_controller as pcc

    _local_memory(tmp_path, monkeypatch)
    pins = {
        ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL: {
            "governance_decision_id": "gov-rb-md", "read_write_behavior": "read_only",
            "schema_digest": ptb.MARKET_DATA_SCHEMA_DIGEST, "tool_version": ptb.MARKET_DATA_TOOL_VERSION,
            "server_id": ptb.MARKET_DATA_MCP_SERVER_ID,
            "data_classes": ["market_daily", "tw_price_daily", "official_reference"],
            "expires_at": "2099-01-01T00:00:00Z",
        },
        ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL: {
            "governance_decision_id": "gov-rb-qd", "read_write_behavior": "read_only",
            "schema_digest": ptb.QUANT_DIAGNOSTICS_SCHEMA_DIGEST, "tool_version": ptb.QUANT_DIAGNOSTICS_TOOL_VERSION,
            "server_id": ptb.QUANT_DIAGNOSTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research"],
            "expires_at": "2099-01-01T00:00:00Z",
        },
        ptb.PERSONA_PRICING_ANALYTICS_TOOL: {
            "governance_decision_id": "gov-rb-ql", "read_write_behavior": "read_only",
            "schema_digest": ptb.PRICING_ANALYTICS_SCHEMA_DIGEST, "tool_version": ptb.PRICING_ANALYTICS_TOOL_VERSION,
            "server_id": ptb.PRICING_ANALYTICS_MCP_SERVER_ID,
            "data_classes": ["market_daily", "derivatives_pricing"],
            "expires_at": "2099-01-01T00:00:00Z",
        },
        ptb.PERSONA_RESEARCH_BACKTEST_TOOL: {
            "governance_decision_id": "gov-rb-bt", "read_write_behavior": "draft_write",
            "schema_digest": ptb.RESEARCH_BACKTEST_SCHEMA_DIGEST, "tool_version": ptb.RESEARCH_BACKTEST_TOOL_VERSION,
            "server_id": ptb.RESEARCH_BACKTEST_MCP_SERVER_ID,
            "data_classes": ["market_daily", "governed_research", "backtest_research"],
            "expires_at": "2099-01-01T00:00:00Z",
        },
    }
    agents = _formal_sync_agents(tmp_path, monkeypatch, grants=pins)
    env = {**ON, "PERSONA_QUANTLIB_PRICING_ENABLED": "true", "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
    servers = {sid: sync.build_governed_mcp_server_entry(sid, env)
               for sid, enabled in sync.governed_mcp_activation(env).items() if enabled}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    lookup = adapter._persona_agent_registry_lookup

    days = []
    cur = date(2026, 11, 24)
    while len(days) < 70:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    days.sort()
    all_rows = [
        {"instrument": sym, "date": d, "open": 900.0 + i, "high": 905.0 + i, "low": 895.0 + i,
         "close": 902.0 + i, "volume": 2_500_000.0, "traded_value": 20_000_000.0, "available_time": f"{d}T11:00:00Z"}
        for sym in ("2330.TW", "2317.TW")
        for i, d in enumerate(days)
    ]
    as_of_iso = "2026-11-25T06:00:00Z"

    def fake_md(**kw):
        off = int(kw.get("offset") or 0)
        lim = int(kw.get("limit") or 50)
        chunk = all_rows[off:off + lim]
        has_more = (off + len(chunk)) < len(all_rows)
        return {
            "snapshot_id": "gmd-2026-11-24-gwreadback01",
            "snapshot_ref": "daily_bars:gmd-2026-11-24-gwreadback01",
            "manifest_digest": "sha256:" + "a" * 64,
            "as_of": as_of_iso,
            "entitlement": {"tenant_id": kw["tenant_id"], "matched_licensed_scopes": ["market_daily"]},
            "pagination": {"limit": lim, "returned_rows": len(chunk), "total_rows": len(all_rows),
                           "has_more": has_more, "next_offset": off + len(chunk) if has_more else None},
            "rows": chunk,
        }

    def fake_diag(**kw):
        return {
            "job_id": "rwg-job-gw-1", "artifact_id": "sm-art-gw-1", "result_digest": "sha256:" + "b" * 64,
            "tenant_id": kw["tenant_id"], "real_backend": True, "stub": False, "workspace_cleaned": True,
            "artifact_state": "draft", "deployment_stage": "none", "governance": {"direct_live_influence": False},
            "results_summary": {"pad": "x" * 1800},
        }

    def fake_ql(**kw):
        return {
            "artifact_id": "ql-art-gw-1", "result_digest": "sha256:" + "c" * 64,
            "real_backend": True, "stub": False, "artifact_state": "draft", "deployment_stage": "none",
            "governance": {"direct_live_influence": False}, "owner_measurement": {"pad": "y" * 3500},
        }

    def fake_bt(**kw):
        seed = {"seed_id": "seed-gw-1", "status": "draft", "metadata": {"pad": "z" * 3200}}
        return {
            "status": "completed", "research_path": "exploratory_seed_review", "research_mode": "exploratory",
            "formal_experiment_created": False, "tenant_id": kw["tenant_id"], "persona_id": kw["persona_id"],
            "trace_id": kw["trace_id"],
            "backtest": {"backtest_run_id": "vbt-gw-1", "real_backend": True, "stub": False,
                         "result_digest": "sha256:" + "d" * 64, "artifact_state": "draft",
                         "deployment_stage": "none", "artifact_bundle": {"pad": "w" * 11000}},
            "strategy_spec_seed": seed, "seed_readback": dict(seed),
            "evidence_bundle": {"evidence_bundle_id": "evb-gw-1", "metadata": {"pad": "e" * 2000}},
            "owner_measurement": {"pad": "m" * 3500},
            "governance": {"artifact_state": "draft", "deployment_stage": "none", "direct_live_influence": False,
                           "mutates_strategy_approval": False, "mutates_paper_pool": False,
                           "mutates_runtime_binding": False, "mutates_orders": False},
        }

    def capability(persona_id, *, tenant_id, run_purpose, snapshot_id=None):
        return {
            "persona_id": persona_id, "status": "allowed", "executable": True, "run_purpose": run_purpose,
            "snapshot_id": snapshot_id or "snap-gw", "profile_revision": "ptp-alpha-r3",
            "effective_tools": sorted(set(lookup(AGENT)["tools"]["allow"])), "tool_pins": copy.deepcopy(pins),
        }

    import copy
    offered, use, observed, cited_from_wire = [], {}, {}, []

    def drive():
        yield "tool_call", {"id": STEPS[0][0], "args": STEPS[0][1]}

        def find_and_describe(tool):
            hits_raw = next(m["content"] for m in reversed((yield "tool_search", {"query": tool})) if m["role"] == "tool")
            hits = json.loads(hits_raw[0]["text"] if isinstance(hits_raw, list) else hits_raw)
            target = next(h["id"] for h in hits if h["source"] == "mcp" and h["id"].endswith("__" + tool))
            yield "tool_describe", {"id": target}
            return target

        # 1. Market data limit=140 -> explicitly capped to 50, paginate 50/50/40 = 140 unique rows.
        md_target = yield from find_and_describe(ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL)
        rows, page_sizes, cursor, md = [], [], None, None
        while True:
            args = {"instruments": ["2330.TW", "2317.TW"], "as_of": as_of_iso, "window_days": 70, "limit": 140, "purpose": "gw_rb"}
            if cursor:
                args["cursor"] = cursor
            raw, payload, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": md_target, "args": args}))
            assert not is_err
            if md is None:
                assert payload["pagination"]["requested_limit"] == 140
                assert payload["pagination"]["limit"] == 50
                assert payload["pagination"]["page_limit_capped"] is True
                assert payload["pagination"]["page_limit_cap_reason"] == "gateway_tool_result_budget"
                cited_from_wire.extend(payload["receipt"]["canonical_ids"])
            else:
                assert payload["snapshot_id"] == md["snapshot_id"]
                assert payload["manifest_digest"] == md["manifest_digest"]
            md = payload
            rows.extend(payload["rows"])
            page_sizes.append(len(payload["rows"]))
            cursor = payload["pagination"]["next_cursor"]
            if not cursor:
                break
        assert page_sizes == [50, 50, 40]
        assert len({(r["instrument"], r["date"]) for r in rows}) == 140
        observed["md_pages"] = page_sizes

        # 2. Diagnostics: verify direct prefixed canonical_ids visible in provider message.
        qd_target = yield from find_and_describe(ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL)
        raw_qd, diag, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": qd_target, "args": {
            "worker": "statsmodels", "analysis_paths": ["cointegration"], "source_dataset_ref": md["snapshot_ref"],
            "snapshot_id": md["snapshot_id"], "dataset_manifest_digest": md["manifest_digest"], "as_of": as_of_iso,
            "price_series": {"2330.TW": [float(i) for i in range(10)], "2317.TW": [float(i) for i in range(10)]},
            "factor_series": {"ret": [0.01] * 10}, "purpose": "gw_rb_qd",
        }}))
        assert not is_err
        assert "canonical_ids" not in diag
        for cid in diag["receipt"]["canonical_ids"]:
            assert cid in raw_qd
        assert f"rwg_job:{diag['job_id']}" in diag["receipt"]["canonical_ids"]
        assert f"statsmodels_artifact:{diag['artifact_id']}" in diag["receipt"]["canonical_ids"]
        assert f"result_digest:{diag['result_digest']}" in diag["receipt"]["canonical_ids"]
        cited_from_wire.extend(diag["receipt"]["canonical_ids"])
        observed["qd_chars"] = len(raw_qd)

        # 3. Pricing analytics.
        ql_target = yield from find_and_describe(ptb.PERSONA_PRICING_ANALYTICS_TOOL)
        raw_ql, ql, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": ql_target, "args": {
            "worker": "quantlib", "purpose": "gw_rb_ql", "dataset_id": "ds:gw", "source_dataset_refs": [md["snapshot_ref"]],
            "valuation_date": "2026-11-24", "option_specs": [{"id": "o1"}], "bond_specs": [{"id": "b1"}],
        }}))
        assert not is_err
        assert "canonical_ids" not in ql
        for cid in ql["receipt"]["canonical_ids"]:
            assert cid in raw_ql
        cited_from_wire.extend(ql["receipt"]["canonical_ids"])
        observed["ql_chars"] = len(raw_ql)

        # 4a. Full diagnostics (with deployment_stage="none") must be refused by plugin mutation guard.
        bt_target = yield from find_and_describe(ptb.PERSONA_RESEARCH_BACKTEST_TOOL)
        ref_msgs = yield "tool_call", {"id": bt_target, "args": {
            "worker": "vectorbt", "research_mode": "exploratory", "purpose": "gw_rb_mut",
            "hypothesis": "h", "dataset": {"source_dataset_refs": [md["snapshot_ref"]], "records": []},
            "diagnostics_evidence": diag,
        }}
        ref_text = next(m["content"] for m in reversed(ref_msgs) if m["role"] == "tool")
        ref_text = ref_text[0]["text"] if isinstance(ref_text, list) else ref_text
        assert "forbidden_capability" in ref_text

        # 4b. Explicit diagnostics subset succeeds cleanly without truncation or seed_readback duplication.
        diag_subset = {k: diag[k] for k in ("real_backend", "stub", "artifact_id", "result_digest")} | {"trace_id": diag["receipt"]["trace_id"]}
        raw_bt, bt, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": bt_target, "args": {
            "worker": "vectorbt", "research_mode": "exploratory", "purpose": "gw_rb_bt",
            "hypothesis": "h", "dataset": {"source_dataset_refs": [md["snapshot_ref"]], "records": []},
            "diagnostics_evidence": diag_subset,
        }}))
        assert not is_err
        assert "seed_readback" not in bt and bt["seed_readback_verified"] is True
        assert "canonical_ids" not in bt
        for cid in bt["receipt"]["canonical_ids"]:
            assert cid in raw_bt
        cited_from_wire.extend(bt["receipt"]["canonical_ids"])
        observed["bt_chars"] = len(raw_bt)

        # 5. Same-turn proposal citing ONLY directly returned canonical_ids from provider messages.
        refs = sorted(set(cited_from_wire))
        yield "tool_call", {"id": STEPS[1][0], "args": {
            "kind": "no_action", "reason": "Cited verified direct canonical_ids from all four P2 tools.",
            "case_file_item_ids": refs, "evidence_refs": refs,
        }}

    model = _scripted_model(offered, drive())
    with _serve(memory.app) as memory_url, _serve(model) as model_url:
        config = BrokerConfig(
            enabled=True, token=uuid.uuid4().hex, state_path=str(tmp_path / "broker.db"),
            memory_api_url=memory_url, memory_auth_token=_make_jwt(),
            memory_actor_id="memory-operator-1", memory_actor_roles=("operator",),
            market_data_connector_enabled=True,
            **worker_owner[0],
            quantlib_pricing_connector_enabled=True,
            research_backtest_connector_enabled=True,
        )
        broker = PersonaToolBroker(
            config, agent_lookup=lookup, memory_get=http_memory_get(config), capability_get=capability,
            market_data_get=fake_md, research_worker_call=fake_diag, pricing_analytics_call=fake_ql,
            research_backtest_call=fake_bt,
        )
        hooks = _observe_hooks(broker, monkeypatch)
        with _serve(adapter.app) as broker_url, _gateway(
                plugin, agents, model_url, broker_url, config.token, servers=servers) as runner:
            controller = PersonaCycleController(None, None, store_path=tmp_path / "cycle.jsonl",
                                                turn_runner=runner, tool_broker=broker)
            controller.owners = SimpleNamespace(run_capability_binding=lambda persona, run_purpose: {"tenant_id": "tenant-dev"})
            _, out, ids = controller._brokered_turn({"persona_id": AGENT}, "Check P2 readback.", use)
    pcc.check_case_file_citations(out, {"groups": {"facts": {"items": []}}}, ids)
    assert use["memory_recall_ok"] == use["proposals_recorded"] == 1
    assert observed["md_pages"] == [50, 50, 40]
    assert [reason for _, reason in hooks if reason] == ["forbidden_capability"]
    with capsys.disabled():
        print("NO_OPTIONAL_DEPS_READBACK", json.dumps(observed), flush=True)


def test_p2_mcp_result_readback_real_owners_through_gateway(plugin, tmp_path, monkeypatch, capsys):
    """Full pinned OpenClaw 2026.7.1 readback test against real Parquet, statsmodels, QuantLib, and vectorbt owners."""
    pytest.importorskip("pyarrow")
    pytest.importorskip("statsmodels")
    pytest.importorskip("vectorbt")
    pytest.importorskip("QuantLib")

    import copy
    import socket
    import threading
    import urllib.request
    from datetime import date, datetime, timedelta
    import uvicorn

    from integrations.openclaw.test_governed_mcp_registration import ON
    from services.persona import persona_cycle_controller as pcc
    from services.source_ingestion import daily_bars_store as dbs
    from services.source_ingestion.corporate_action_reader import persist_verified_actions
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore

    repo_root = Path(__file__).resolve().parents[3]
    rwg_dir = repo_root / "services" / "research-worker-gateway"
    sys.path.insert(0, str(rwg_dir))
    from sandbox import probe_sandbox_isolation

    if not probe_sandbox_isolation().available:
        pytest.skip("OS userns/netns sandbox isolation unavailable on this host")

    market_dir = tmp_path / "market_store"
    monkeypatch.setenv("GOVERNED_MARKET_STORE_ROOT", str(market_dir))
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    monkeypatch.setenv("PANTHEON_STATSMODELS_BACKEND", "real")
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    monkeypatch.setenv("PANTHEON_QUANTLIB_BACKEND", "real")

    bar_store = DailyBarsStore(market_dir)
    days = []
    cur = date(2026, 11, 24)
    while len(days) < 70:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    days.sort()
    as_of_iso = "2026-11-25T06:00:00Z"

    def make_bar(sym, d, close):
        av = datetime.fromisoformat(d + "T11:00:00+00:00")
        ohlcv = {"open": round(close * 0.998, 4), "high": round(close * 1.004, 4),
                 "low": round(close * 0.995, 4), "close": round(close, 4),
                 "volume": 2_500_000.0, "adjusted": False, "traded_value": 20_000_000.0,
                 "available_time": av, "trading_status": "traded"}
        return {"market": "TW", "symbol": sym, "trade_date": d, **ohlcv,
                "source_id": "collector-tw-twse-price-history",
                "ingest_run_id": f"ing-ro-{d}", "lineage_ref": f"lin-ro-{d}",
                "content_hash": dbs._sha({k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in ohlcv.items()})}

    p2330, p2317 = 900.0, 175.0
    for i, d in enumerate(days):
        if i > 0:
            p2330 *= 1.0 + (0.008 if (i % 7) in (1, 2, 3, 4) else -0.005)
            p2317 *= 1.0 + (0.006 if (i % 7) in (1, 2, 3, 4) else -0.004)
        bar_store.write_day(d, [make_bar("2330.TW", d, p2330), make_bar("2317.TW", d, p2317)],
                            ingest_run_id=f"ing-ro-{d}", connector_id="collector-tw-twse-price-history")
    persist_verified_actions(market_dir, [])

    rwg_port = _free_port()
    rwg_token = uuid.uuid4().hex
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_DATA_DIR", str(tmp_path / "rwg-data"))
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN", rwg_token)
    monkeypatch.setenv("RESEARCH_WORKER_GATEWAY_SANDBOX_PYTHON", sys.executable)
    rwg_spec = importlib.util.spec_from_file_location(f"rwg_gw_{rwg_port}", rwg_dir / "main.py")
    rwg_mod = importlib.util.module_from_spec(rwg_spec)
    rwg_spec.loader.exec_module(rwg_mod)
    rwg_server = uvicorn.Server(uvicorn.Config(rwg_mod.app, host="127.0.0.1", port=rwg_port, log_level="error"))
    rwg_thread = threading.Thread(target=rwg_server.run, daemon=True)
    rwg_thread.start()
    rwg_url = f"http://127.0.0.1:{rwg_port}"

    orch_port = _free_port()
    compute_token = uuid.uuid4().hex
    seed_store_path = tmp_path / "seed_review_inbox.jsonl"
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(tmp_path / "orch-data"))
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS", "8")
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS", "false")
    monkeypatch.setenv("PANTHEON_OFFLINE_GATE_ENABLED", "false")
    monkeypatch.setenv("PERSONA_RESEARCH_COMPUTE_SERVICE_TOKEN", compute_token)
    monkeypatch.setenv("STRATEGY_SEED_STORE_PATH", str(seed_store_path))

    research_dir = str(repo_root / "services" / "research")
    sys.modules.pop("store", None)
    sys.path.insert(0, research_dir)
    try:
        orch_spec = importlib.util.spec_from_file_location(f"orch_gw_{orch_port}", repo_root / "services/research/main.py")
        orch_mod = importlib.util.module_from_spec(orch_spec)
        sys.modules[f"orch_gw_{orch_port}"] = orch_mod
        orch_spec.loader.exec_module(orch_mod)
    finally:
        sys.modules.pop("store", None)
        try:
            sys.path.remove(research_dir)
        except ValueError:
            pass
    orch_server = uvicorn.Server(uvicorn.Config(orch_mod.app, host="127.0.0.1", port=orch_port, log_level="error"))
    orch_thread = threading.Thread(target=orch_server.run, daemon=True)
    orch_thread.start()
    orch_url = f"http://127.0.0.1:{orch_port}"

    try:
        for hu in (f"{rwg_url}/health", f"{orch_url}/health"):
            dl = time.monotonic() + 15.0
            while time.monotonic() < dl:
                try:
                    with urllib.request.urlopen(hu, timeout=1.0) as r:
                        if r.status == 200:
                            break
                except OSError:
                    time.sleep(0.05)

        pins = {
            ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL: {
                "governance_decision_id": "gov-ro-md", "read_write_behavior": "read_only",
                "schema_digest": ptb.MARKET_DATA_SCHEMA_DIGEST, "tool_version": ptb.MARKET_DATA_TOOL_VERSION,
                "server_id": ptb.MARKET_DATA_MCP_SERVER_ID,
                "data_classes": ["market_daily", "tw_price_daily", "official_reference"],
                "expires_at": "2099-01-01T00:00:00Z",
            },
            ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL: {
                "governance_decision_id": "gov-ro-qd", "read_write_behavior": "read_only",
                "schema_digest": ptb.QUANT_DIAGNOSTICS_SCHEMA_DIGEST, "tool_version": ptb.QUANT_DIAGNOSTICS_TOOL_VERSION,
                "server_id": ptb.QUANT_DIAGNOSTICS_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research"],
                "expires_at": "2099-01-01T00:00:00Z",
            },
            ptb.PERSONA_PRICING_ANALYTICS_TOOL: {
                "governance_decision_id": "gov-ro-ql", "read_write_behavior": "read_only",
                "schema_digest": ptb.PRICING_ANALYTICS_SCHEMA_DIGEST, "tool_version": ptb.PRICING_ANALYTICS_TOOL_VERSION,
                "server_id": ptb.PRICING_ANALYTICS_MCP_SERVER_ID,
                "data_classes": ["market_daily", "derivatives_pricing"],
                "expires_at": "2099-01-01T00:00:00Z",
            },
            ptb.PERSONA_RESEARCH_BACKTEST_TOOL: {
                "governance_decision_id": "gov-ro-bt", "read_write_behavior": "draft_write",
                "schema_digest": ptb.RESEARCH_BACKTEST_SCHEMA_DIGEST, "tool_version": ptb.RESEARCH_BACKTEST_TOOL_VERSION,
                "server_id": ptb.RESEARCH_BACKTEST_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research", "backtest_research"],
                "expires_at": "2099-01-01T00:00:00Z",
            },
        }
        _local_memory(tmp_path, monkeypatch)
        agents = _formal_sync_agents(tmp_path, monkeypatch, grants=pins)
        env = {**ON, "PERSONA_QUANTLIB_PRICING_ENABLED": "true", "PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true"}
        servers = {sid: sync.build_governed_mcp_server_entry(sid, env)
                   for sid, enabled in sync.governed_mcp_activation(env).items() if enabled}
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        lookup = adapter._persona_agent_registry_lookup

        def cap_get(persona_id, *, tenant_id, run_purpose, snapshot_id=None):
            return {
                "status": "allowed", "executable": True, "snapshot_id": snapshot_id or "snap-ro",
                "persona_id": persona_id, "tenant_id": tenant_id, "run_purpose": run_purpose,
                "profile_revision": "ptp-alpha-r3", "effective_tools": list(lookup(AGENT)["tools"]["allow"]),
                "tool_pins": copy.deepcopy(pins),
            }

        broker_sizes, sizes_table, offered, use, cited_from_wire = [], [], [], {}, []

        def record_size(label, tool, raw):
            b_info = broker_sizes[-1]
            sizes_table.append({
                "label": label, "tool": tool,
                "broker_result_bytes": b_info["bytes"],
                "estimated_mcp_jsonrpc_bytes": b_info["estimated_mcp_bytes"],
                "gateway_model_chars": len(raw),
                "json_parse_ok": True,
            })

        def drive():
            yield "tool_call", {"id": STEPS[0][0], "args": STEPS[0][1]}

            def find_and_describe(tool):
                hits_raw = next(m["content"] for m in reversed((yield "tool_search", {"query": tool})) if m["role"] == "tool")
                hits = json.loads(hits_raw[0]["text"] if isinstance(hits_raw, list) else hits_raw)
                target = next(h["id"] for h in hits if h["source"] == "mcp" and h["id"].endswith("__" + tool))
                yield "tool_describe", {"id": target}
                return target

            # 1. Market data limit=140 -> explicitly capped to 50 -> 50/50/40 cursor pages.
            md_target = yield from find_and_describe(ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL)
            rows, page_sizes, cursor, md, p_idx = [], [], None, None, 1
            while True:
                args = {"instruments": ["2330.TW", "2317.TW"], "as_of": as_of_iso, "window_days": 70, "limit": 140, "purpose": "ro_md"}
                if cursor:
                    args["cursor"] = cursor
                raw, payload, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": md_target, "args": args}))
                assert not is_err
                record_size(f"market_data_limit_140_p{p_idx}", ptb.PERSONA_MARKET_DATA_SNAPSHOT_TOOL, raw)
                if md is None:
                    assert payload["pagination"]["requested_limit"] == 140
                    assert payload["pagination"]["limit"] == 50
                    assert payload["pagination"]["page_limit_capped"] is True
                    assert payload["pagination"]["page_limit_cap_reason"] == "gateway_tool_result_budget"
                    cited_from_wire.extend(payload["receipt"]["canonical_ids"])
                else:
                    assert payload["snapshot_id"] == md["snapshot_id"]
                    assert payload["manifest_digest"] == md["manifest_digest"]
                md = payload
                rows.extend(payload["rows"])
                page_sizes.append(len(payload["rows"]))
                cursor = payload["pagination"]["next_cursor"]
                p_idx += 1
                if not cursor:
                    break
            assert page_sizes == [50, 50, 40]
            rows_2330 = sorted([r for r in rows if r["instrument"].startswith("2330")], key=lambda x: x["date"])
            rows_2317 = sorted([r for r in rows if r["instrument"].startswith("2317")], key=lambda x: x["date"])
            assert len(rows_2330) == 70 and len(rows_2317) == 70

            # 2. Real isolated statsmodels diagnostics.
            closes_2330 = [float(r["close"]) for r in rows_2330[-40:]]
            closes_2317 = [float(r["close"]) for r in rows_2317[-40:]]
            returns_2330 = [0.0] + [b / a - 1.0 for a, b in zip(closes_2330, closes_2330[1:])]
            qd_target = yield from find_and_describe(ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL)
            raw_qd, diag, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": qd_target, "args": {
                "worker": "statsmodels", "analysis_paths": ["cointegration", "var_vecm"],
                "source_dataset_ref": md["snapshot_ref"], "snapshot_id": md["snapshot_id"],
                "dataset_manifest_digest": md["manifest_digest"], "as_of": as_of_iso,
                "price_series": {"2330.TW": closes_2330, "2317.TW": closes_2317},
                "factor_series": {"return_2330": returns_2330}, "seed": 42, "purpose": "ro_qd",
            }}))
            assert not is_err and diag["real_backend"] is True and diag["stub"] is False and diag["workspace_cleaned"] is True
            record_size("quant_research_run_diagnostics", ptb.PERSONA_QUANT_DIAGNOSTICS_TOOL, raw_qd)
            assert "canonical_ids" not in diag
            for cid in diag["receipt"]["canonical_ids"]:
                assert cid in raw_qd
            cited_from_wire.extend(diag["receipt"]["canonical_ids"])

            # 3. Real QuantLib pricing analytics.
            ql_target = yield from find_and_describe(ptb.PERSONA_PRICING_ANALYTICS_TOOL)
            raw_ql, ql, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": ql_target, "args": {
                "worker": "quantlib", "purpose": "ro_ql", "dataset_id": f"dataset:txo-{md['snapshot_id']}",
                "source_dataset_refs": [md["snapshot_ref"]], "valuation_date": "2026-01-15",
                "snapshot_id": md["snapshot_id"], "dataset_manifest_digest": md["manifest_digest"],
                "option_specs": [{"option_id": "TXO-1", "style": "european", "option_type": "call",
                                  "spot": 22100.0, "strike": 22000.0, "volatility": 0.22,
                                  "risk_free_rate": 0.015, "dividend_yield": 0.02, "maturity_days": 150, "quantity": 2}],
                "bond_specs": [{"instrument_id": "TWGB-10Y", "face_value": 100.0, "coupon_rate": 0.016,
                                "market_rate": 0.0175, "maturity_years": 10, "payment_frequency": 2}],
            }}))
            assert not is_err and ql["real_backend"] is True and ql["stub"] is False
            record_size("pricing_run_analytics", ptb.PERSONA_PRICING_ANALYTICS_TOOL, raw_ql)
            assert "canonical_ids" not in ql
            for cid in ql["receipt"]["canonical_ids"]:
                assert cid in raw_ql
            cited_from_wire.extend(ql["receipt"]["canonical_ids"])

            # 4. Real vectorbt exploratory backtests (2x70 and minimum legal 2x30) + SeedStore readback.
            bt_target = yield from find_and_describe(ptb.PERSONA_RESEARCH_BACKTEST_TOOL)
            diag_subset = {k: diag[k] for k in ("real_backend", "stub", "artifact_id", "result_digest")} | {"trace_id": diag["receipt"]["trace_id"]}

            def make_ds(r_list):
                return {
                    "dataset_id": f"dataset:twse-{md['snapshot_id']}", "strategy_id": "strat-tw-momentum-ro",
                    "source_dataset_refs": [md["snapshot_ref"]], "data_frequency": "daily",
                    "records": [{"instrument": f"{r['instrument'].split('.')[0]}.TWSE", "date": r["date"],
                                 "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                                 "close": float(r["close"]), "volume": float(r["volume"])} for r in r_list],
                }

            seed_store = StrategySpecSeedStore(path=seed_store_path)
            for label, r_list in [("research_run_backtest_2x70", rows_2330 + rows_2317),
                                  ("research_run_backtest_2x30", rows_2330[-30:] + rows_2317[-30:])]:
                raw_bt, bt, is_err = _parse_gateway_mcp_tool_message((yield "tool_call", {"id": bt_target, "args": {
                    "worker": "vectorbt", "research_mode": "exploratory", "purpose": label,
                    "hypothesis": f"TWSE 2330/2317 momentum ({label}).",
                    "dataset": make_ds(r_list), "strategy_params": {"short_window": 5, "long_window": 18},
                    "snapshot_id": md["snapshot_id"], "dataset_manifest_digest": md["manifest_digest"],
                    "as_of": as_of_iso, "asset_class": "equity", "market": "TW", "seed": 42,
                    "diagnostics_evidence": diag_subset,
                    "market_snapshot": {"snapshot_id": md["snapshot_id"], "manifest_digest": md["manifest_digest"]},
                }}))
                assert not is_err and bt["research_path"] == "exploratory_seed_review"
                assert bt["formal_experiment_created"] is False
                assert "seed_readback" not in bt and bt["seed_readback_verified"] is True
                saved = seed_store.get(bt["strategy_spec_seed"]["seed_id"])
                assert saved is not None and diag["artifact_id"] in str(saved)
                record_size(label, ptb.PERSONA_RESEARCH_BACKTEST_TOOL, raw_bt)
                assert "canonical_ids" not in bt
                for cid in bt["receipt"]["canonical_ids"]:
                    assert cid in raw_bt
                cited_from_wire.extend(bt["receipt"]["canonical_ids"])

            # 5. Same-turn proposal citing ONLY directly returned canonical_ids.
            refs = sorted(set(cited_from_wire))
            yield "tool_call", {"id": STEPS[1][0], "args": {
                "kind": "no_action", "reason": "Cited verified real-owner canonical_ids in same turn.",
                "case_file_item_ids": refs, "evidence_refs": refs,
            }}

        model = _scripted_model(offered, drive())
        with _serve(memory.app) as memory_url, _serve(model) as model_url:
            cfg = BrokerConfig(
                enabled=True, token=uuid.uuid4().hex, state_path=str(tmp_path / "broker.db"),
                memory_api_url=memory_url, memory_auth_token=_make_jwt(),
                memory_actor_id="memory-operator-1", memory_actor_roles=("operator",),
                limits={**ptb.DEFAULT_RUN_LIMITS, ptb.PERSONA_RESEARCH_BACKTEST_TOOL: 6},
                market_data_connector_enabled=True, market_data_store_root=str(market_dir),
                research_worker_mcp_enabled=True, research_worker_gateway_url=rwg_url,
                research_worker_gateway_token=rwg_token,
                research_backtest_connector_enabled=True, research_orchestrator_url=orch_url,
                research_compute_service_url=orch_url, research_compute_service_token=compute_token,
                strategy_seed_store_path=str(seed_store_path), quantlib_pricing_connector_enabled=True,
            )
            broker = PersonaToolBroker(cfg, agent_lookup=lookup, memory_get=http_memory_get(cfg), capability_get=cap_get)
            orig_handle = broker.handle

            def tap(**kw):
                res = orig_handle(**kw)
                if not kw.get("authorize_only") and isinstance(res.body.get("result"), dict):
                    payload = res.body["result"]
                    b_sz = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
                    # broker_result_bytes and gateway_model_chars are directly measured.
                    # estimated_mcp_bytes is a Python fixed id=1 reconstruction of the compact post-fix
                    # MCP tools/call JSON-RPC envelope (without structuredContent), not a raw stdio capture.
                    mcp_res = {"content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}], "isError": False}
                    est_m_sz = len(json.dumps({"jsonrpc": "2.0", "id": 1, "result": mcp_res}, separators=(",", ":")).encode("utf-8"))
                    broker_sizes.append({"bytes": b_sz, "estimated_mcp_bytes": est_m_sz})
                return res

            monkeypatch.setattr(broker, "handle", tap)
            hooks = _observe_hooks(broker, monkeypatch)
            with _serve(adapter.app) as broker_url, _gateway(
                    plugin, agents, model_url, broker_url, cfg.token, servers=servers) as runner:
                controller = PersonaCycleController(None, None, store_path=tmp_path / "cycle.jsonl",
                                                    turn_runner=runner, tool_broker=broker)
                controller.owners = SimpleNamespace(run_capability_binding=lambda persona, run_purpose: {"tenant_id": "tenant-dev"})
                _, out, ids = controller._brokered_turn({"persona_id": AGENT}, "Real owner P2 readback.", use)
        pcc.check_case_file_citations(out, {"groups": {"facts": {"items": []}}}, ids)
        assert not [reason for _, reason in hooks if reason]
        assert use["memory_recall_ok"] == use["proposals_recorded"] == 1
        assert orch_mod.store.list_tasks() == []
        with capsys.disabled():
            print("REAL_OWNERS_AFTER_SIZES", json.dumps(sizes_table), flush=True)
    finally:
        rwg_server.should_exit = True
        rwg_thread.join(timeout=5.0)
        orch_server.should_exit = True
        orch_thread.join(timeout=5.0)
