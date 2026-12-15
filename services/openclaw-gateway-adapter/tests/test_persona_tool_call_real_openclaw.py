"""Exercise Tool Search through the provider boundary of the pinned Gateway."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from integrations.openclaw.persona_agent_sync import (
    PERSONA_NATIVE_AGENT_TOOL_PROFILE,
    TOP_LEVEL_TOOL_SEARCH,
    _split_runtime_policy,
)
from integrations.openclaw.persona_ooda_runtime import run_persona_ooda_turn
from persona_tool_runtime_schema_probe import (
    PINNED_OPENCLAW_IMAGE as IMAGE,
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
from persona_tool_broker import BrokerConfig, PersonaToolBroker, http_memory_get  # noqa: E402

AGENT = "persona-alpha"
RECALL = "persona_memory_recall"
SUBMIT = "persona_proposal_submit"
STEPS = [
    (f"openclaw:pantheon-persona-tools:{RECALL}", {"bank": "own", "query": "momentum"}),
    (f"openclaw:pantheon-persona-tools:{SUBMIT}", {
        "kind": "no_action", "reason": "No change", "case_file_item_ids": [], "evidence_refs": [],
        "none_applicable_reason": "No applicable case file item",
    }),
    ("openclaw:core:sessions_spawn", {"agentId": "persona-child-alpha", "task": "Check momentum"}),
    ("openclaw:core:sessions_yield", {}),
]


def _scripted_model(offered):
    app = FastAPI()

    @app.post("/v1/chat/completions")
    def chat(body: dict):
        offered.append(sorted(tool["function"]["name"] for tool in body.get("tools", [])))
        index = len(offered) - 1
        delta = {"role": "assistant"}
        if index < len(STEPS):
            target, args = STEPS[index]
            delta["tool_calls"] = [{
                "index": 0, "id": f"call_{index}", "type": "function",
                "function": {"name": "tool_call", "arguments": json.dumps({"id": target, "args": args})},
            }]
        else:
            delta["content"] = "Finished."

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
    return extension


@contextmanager
def _gateway(plugin, agent, model_url, broker_url, broker_token):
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
        "agents": {"defaults": {"skipBootstrap": True}, "list": [{"id": "main"}, _split_runtime_policy(agent)[0]]},
    }))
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
        yield partial(run_persona_ooda_turn, gateway_url=url, token=token, timeout_seconds=90)
    except BaseException:
        subprocess.run(["docker", "logs", "--tail", "40", name], timeout=10)
        raise
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, timeout=20)


def test_tool_search_records_one_proposal(plugin, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_STORE", str(tmp_path / "institution.json"))
    monkeypatch.setenv("PANTHEON_PERSONA_MEMORY_STORE", str(tmp_path / "persona.json"))
    agent = {"id": AGENT, "model": "local-openai/script", "tools": PERSONA_NATIVE_AGENT_TOOL_PROFILE}
    offered, hooks = [], []
    with _serve(memory.app) as memory_url, _serve(_scripted_model(offered)) as model_url:
        config = BrokerConfig(
            enabled=True, token=uuid.uuid4().hex, state_path=str(tmp_path / "broker.db"),
            memory_api_url=memory_url, memory_auth_token=_make_jwt(), memory_actor_id="memory-operator-1",
            memory_actor_roles=("operator",),
        )
        broker = PersonaToolBroker(config, agent_lookup={AGENT: agent}.get, memory_get=http_memory_get(config))
        handle = broker.handle

        def observe(**kwargs):
            response = handle(**kwargs)
            if kwargs.get("authorize_only"):
                hooks.append((kwargs["body"], response.body.get("reason")))
            return response

        monkeypatch.setattr(broker, "handle", observe)
        monkeypatch.setattr(adapter, "_PERSONA_TOOL_BROKER", broker)
        with _serve(adapter.app) as broker_url, _gateway(plugin, agent, model_url, broker_url, config.token) as runner:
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
        ("tool_call", "forbidden_tool_target"), ("tool_call", "forbidden_tool_target"),
    ]
    outer = [h for h, _ in hooks if h["tool"] == "tool_call"]
    assert [h["params"]["id"] for h in outer] == [target for target, _ in STEPS]
    assert all(h["agent_id"] == AGENT and h["run_id"] == record["run_id"] for h, _ in hooks)
    assert len({h["session_key"] for h, _ in hooks}) == 1
    with capsys.disabled():
        print("Hook IDs", [(h["tool"], h.get("tool_call_id")) for h, _ in hooks], flush=True)
        print("OpenClaw 2026.7.1 Tool Search: memory_recall_ok=1 proposals_recorded=1", flush=True)
