#!/usr/bin/env python3
"""Read-only & real-Gateway E2E verification probe for PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43.

Modes:
  --mode local-gateway-e2e
      Exercises the real pinned OpenClaw 2026.7.1 (commit 2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4)
      Gateway container with the freshly built `pantheon-persona-tools` plugin bind-mounted,
      wired to the real `openclaw-gateway-adapter` HTTP app (`PersonaToolBroker` +
      `_persona_gateway_catalog_get` calling live `config.get`, `tools.effective`, `status` RPCs)
      and real `PersistentPersonaOwner` / `PersistentCapabilitySnapshotOwner` HTTP app.
      Verifies:
        1. Positive read-only `persona_capability_snapshot` call via real `/v1/responses` session,
           with matching `snapshot_id`, `server_id`, loaded `OpenClawPluginApi.version`,
           verified `schema_digest`, full JSON schema on `include_schema_ref`, and independent
           Persona owner readback.
        2. Core tool `read` stays `unknown` (`runtime_identity_unverified`, `invocable=False`).
        3. Real OpenClaw runner schema transformation (`toolSchemaProfile="gemini"` /
           `unsupportedToolSchemaKeywords`) produces `schema_transformed=True` with the exact
           post-normalization schema & digest reaching that session.
        4. Concurrent `panel_interpretation` session for the same persona blocks
           `persona_capability_snapshot` with `tool_not_allowed_for_purpose`.
        5. Live plugin manifest version bump (`1.0.0` -> `1.0.1`) is reflected directly from
           `OpenClawPluginApi.version` without any adapter constant change.

  --mode hosted-readonly
      Strictly read-only inspection of a deployed hosted dev target (reads `/bff/version`,
      `deployment.json`, and optional read-only Gateway/adapter endpoints). Never mutates
      config, never starts a scheduler, never creates live trading/Research runs.
      Exits 77 when hosted target URLs are not configured in the environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[4]
PLUGIN_DIR = REPO_ROOT / "integrations" / "openclaw" / "plugins" / "pantheon-persona-tools"
PINNED_OPENCLAW_IMAGE = (
    "ghcr.io/openclaw/openclaw:2026.7.1"
    "@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _canonical_digest(schema: Dict[str, Any]) -> str:
    raw = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8") or "{}"
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


class _MockOpenAIState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: List[Dict[str, Any]] = []
        self.tool_results: List[Dict[str, Any]] = []


def _start_mock_openai_server(port: int, state: _MockOpenAIState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            with state.lock:
                state.requests.append(body)
            messages = body.get("messages") or []
            tool_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
            model_id = str(body.get("model") or "probe-standard")
            stream = bool(body.get("stream"))
            if not tool_msgs:
                call_id = f"call_{uuid.uuid4().hex[:10]}"
                args_json = json.dumps({"include_schema_ref": "persona_memory_recall"})
                if stream:
                    chunks = [
                        {
                            "id": f"chatcmpl-{call_id}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": call_id,
                                                "type": "function",
                                                "function": {
                                                    "name": "persona_capability_snapshot",
                                                    "arguments": args_json,
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": f"chatcmpl-{call_id}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model_id,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                        },
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                resp_body = {
                    "id": f"chatcmpl-{call_id}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model_id,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": call_id,
                                        "type": "function",
                                        "function": {
                                            "name": "persona_capability_snapshot",
                                            "arguments": args_json,
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                }
            else:
                last_tool_content = tool_msgs[-1].get("content")
                if isinstance(last_tool_content, list):
                    text_parts = [
                        str(p.get("text") or "")
                        for p in last_tool_content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    last_text = "".join(text_parts)
                else:
                    last_text = str(last_tool_content or "")
                try:
                    parsed_tool_result = json.loads(last_text)
                except ValueError:
                    parsed_tool_result = {"raw": last_text}
                with state.lock:
                    state.tool_results.append(
                        {"model": model_id, "result": parsed_tool_result, "tools_sent": body.get("tools") or []}
                    )
                final_text = f"SNAPSHOT_OBSERVED:{json.dumps({'ok': True, 'model': model_id})}"
                if stream:
                    chunks = [
                        {
                            "id": f"chatcmpl-fin-{uuid.uuid4().hex[:8]}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model_id,
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": final_text}, "finish_reason": None}],
                        },
                        {
                            "id": f"chatcmpl-fin-{uuid.uuid4().hex[:8]}",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model_id,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                        },
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                resp_body = {
                    "id": f"chatcmpl-fin-{uuid.uuid4().hex[:8]}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": model_id,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": final_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                }
            encoded = json.dumps(resp_body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def _start_uvicorn_app(app: Any, port: int) -> tuple[Any, threading.Thread]:
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15.0
    while time.time() < deadline:
        if server.started:
            return server, thread
        time.sleep(0.05)
    raise RuntimeError(f"uvicorn server on port {port} failed to start")


def _stage_plugin_dir(dst: Path, *, override_version: Optional[str] = None) -> None:
    if not (PLUGIN_DIR / "dist" / "src" / "index.js").exists():
        raise RuntimeError(
            f"Built plugin missing at {PLUGIN_DIR / 'dist/src/index.js'}; run npm run build in {PLUGIN_DIR}"
        )
    dst.mkdir(parents=True, exist_ok=True)
    for rel in ("package.json", "openclaw.plugin.json"):
        shutil.copy2(PLUGIN_DIR / rel, dst / rel)
    shutil.copytree(PLUGIN_DIR / "dist" / "src", dst / "dist" / "src")
    if override_version:
        for rel in ("openclaw.plugin.json", "package.json"):
            p = dst / rel
            data = json.loads(p.read_text(encoding="utf-8"))
            data["version"] = override_version
            p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _run_gateway_scenario(
    *,
    image: str,
    plugin_mount_dir: Path,
    gw_port: int,
    gw_token: str,
    adapter_port: int,
    broker_token: str,
    llm_port: int,
    profile_tools: Dict[str, Any],
    state_dir: Path,
    container_name: str,
) -> Dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    for ws in ("workspace-main", "workspace-persona-alpha", "workspace-persona-beta"):
        (state_dir / ws).mkdir(parents=True, exist_ok=True)
    config_obj = {
        "gateway": {
            "mode": "local",
            "http": {"endpoints": {"responses": {"enabled": True}}},
        },
        "models": {
            "providers": {
                "local-openai": {
                    "baseUrl": f"http://127.0.0.1:{llm_port}/v1",
                    "apiKey": "local-probe-key",
                    "api": "openai-completions",
                    "models": [
                        {"id": "probe-standard", "name": "Probe Standard"},
                        {
                            "id": "probe-gemini-compat",
                            "name": "Probe Gemini Compat",
                            "compat": {
                                "toolSchemaProfile": "gemini",
                                "unsupportedToolSchemaKeywords": [
                                    "additionalProperties",
                                    "minLength",
                                    "maxLength",
                                ],
                            },
                        },
                    ],
                }
            }
        },
        "agents": {
            "defaults": {"skipBootstrap": True},
            "list": [
                {
                    "id": "main",
                    "default": True,
                    "workspace": "/home/node/.openclaw/workspace-main",
                },
                {
                    "id": "persona-alpha",
                    "workspace": "/home/node/.openclaw/workspace-persona-alpha",
                    "model": "local-openai/probe-standard",
                    "tools": profile_tools,
                },
                {
                    "id": "persona-beta",
                    "workspace": "/home/node/.openclaw/workspace-persona-beta",
                    "model": "local-openai/probe-gemini-compat",
                    "tools": profile_tools,
                },
            ],
        },
    }
    (state_dir / "openclaw.json").write_text(json.dumps(config_obj, indent=2), encoding="utf-8")
    # Ensure uid 1000 (node) inside the container can write session transcripts to state_dir.
    os.chmod(state_dir, 0o777)
    for p in state_dir.rglob("*"):
        os.chmod(p, 0o777 if p.is_dir() else 0o666)

    cmd = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        container_name,
        "--network",
        "host",
        "-v",
        f"{state_dir}:/home/node/.openclaw",
        "-v",
        f"{plugin_mount_dir}:/app/dist/extensions/pantheon-persona-tools:ro",
        "-e",
        f"OPENCLAW_GATEWAY_TOKEN={gw_token}",
        "-e",
        f"PERSONA_TOOL_BROKER_URL=http://127.0.0.1:{adapter_port}/internal/persona-tools/v1",
        "-e",
        f"PERSONA_TOOL_BROKER_TOKEN={broker_token}",
        "--entrypoint",
        "node",
        image,
        "/app/dist/index.js",
        "gateway",
        "--allow-unconfigured",
        "--port",
        str(gw_port),
        "--auth",
        "token",
        "--token",
        gw_token,
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)

    deadline = time.time() + 60.0
    ready = False
    while time.time() < deadline:
        try:
            code, _ = _http_json(f"http://127.0.0.1:{gw_port}/readyz", timeout=2.0)
            if code == 200:
                ready = True
                break
        except Exception:
            pass
        st = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
        )
        if st.returncode != 0 or st.stdout.strip() != "true":
            break
        time.sleep(0.5)
    if not ready:
        logs = subprocess.run(["docker", "logs", container_name], capture_output=True, text=True)
        raise RuntimeError(f"OpenClaw gateway {container_name} failed to become ready:\n{logs.stdout}\n{logs.stderr}")

    version_out = subprocess.check_output(
        ["docker", "exec", container_name, "node", "/app/dist/index.js", "--version"],
        text=True,
    ).strip()
    image_id = subprocess.check_output(
        ["docker", "inspect", "-f", "{{.Image}}", container_name],
        text=True,
    ).strip()
    return {"container": container_name, "openclaw_version": version_out, "image_id": image_id}


def _gw_rpc_via_docker(container_name: str, gw_port: int, gw_token: str, method: str, params: Any = None) -> Dict[str, Any]:
    cmd = [
        "docker",
        "exec",
        container_name,
        "node",
        "/app/dist/index.js",
        "gateway",
        "call",
        method,
        "--url",
        f"ws://127.0.0.1:{gw_port}",
        "--token",
        gw_token,
        "--json",
    ]
    if params is not None:
        cmd.extend(["--params", json.dumps(params)])
    out = subprocess.check_output(cmd, text=True, timeout=20.0)
    return json.loads(out)


def run_local_gateway_e2e(image: str) -> Dict[str, Any]:
    sys.path.insert(0, str(REPO_ROOT))
    sys.path.insert(0, str(REPO_ROOT / "services" / "openclaw-gateway-adapter"))

    from unittest.mock import patch
    from integrations.openclaw.persona_agent_sync import PERSONA_AGENT_TOOL_PROFILE, PERSONA_BROKERED_TOOLS
    from services.persona.harness import HarnessVersion, digest as harness_digest
    from services.persona.write_owner import (
        CreatePersonaRequest,
        PersistentCapabilitySnapshotOwner,
        PersistentPersonaOwner,
        UpsertCapabilitySnapshotRequest,
        create_app as create_persona_app,
    )
    import main as adapter_main
    from persona_tool_broker import (
        BrokerConfig,
        PLUGIN_ID,
        PersonaToolBroker,
        http_capability_get,
    )

    tmp_root = Path(tempfile.mkdtemp(prefix="prereq-p0b-gw-e2e-"))
    containers: List[str] = []
    servers: List[Any] = []
    mock_http: Optional[ThreadingHTTPServer] = None

    try:
        persona_port = _free_port()
        adapter_port = _free_port()
        llm_port = _free_port()
        gw_port_1 = _free_port()
        gw_port_2 = _free_port()

        persona_token = "probe-persona-secret"
        broker_token = "probe-broker-secret"
        svc_token = "probe-adapter-svc-secret"
        gw_token = "probe-gw-token"
        os.environ["PANTHEON_PERSONA_SERVICE_TOKEN"] = persona_token
        os.environ["OPENCLAW_GATEWAY_IMAGE_DIGEST"] = image.split("@", 1)[1] if "@" in image else "unknown"

        # 1. Start real Persona write_owner FastAPI server with two enrolled tenants & snapshots.
        persona_owner = PersistentPersonaOwner.from_json_path(tmp_root / "personas.json")
        cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_root / "capability_snapshots.json")

        for pid, tid, snap_id in (
            ("persona-alpha", "tenant-alpha", "snap-alpha-live-v1"),
            ("persona-beta", "tenant-beta", "snap-beta-live-v1"),
        ):
            persona_owner.create(
                CreatePersonaRequest(
                    persona_id=pid,
                    name=f"Probe {pid}",
                    tenant_id=tid,
                    mandate="TW equity paper research",
                    strategy_family="momentum",
                    actor_id="probe-seed",
                )
            )
            surface = {
                "identity_inputs": ["Paper research persona."],
                "guardrails": {
                    "allowed_tools": list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
                    "forbidden_solo_actions": ["trial_admission"],
                },
                "consult_policy": [{"action": "trial_admission", "required_roles": ["risk_persona"]}],
                "tool_guidance": {"read": "Read workspace files."},
                "skills": [],
                "workflow": {"cadence_seconds": 3600, "steps": ["observe", "orient", "decide", "act", "learn"]},
                "cycle_thresholds": {"minimum_evidence_count": 3, "minimum_confidence": 0.8},
                "memory_retrieval_policy": {"scopes": ["own_private"], "max_items": 10, "minimum_confidence": 0.8},
            }
            hv1 = HarnessVersion(
                persona_id=pid,
                version=1,
                parent_version=None,
                patch_id=None,
                created_at="2026-12-03T00:00:00Z",
                created_by="probe-seed",
                content_digest=harness_digest(surface),
                surface=surface,
            ).model_dump(mode="json")
            rec = persona_owner._records.get(pid)
            persona_owner._records.compare_and_set(
                pid,
                rec,
                dict(
                    rec,
                    lifecycle_state="paper_owner",
                    status="active",
                    metadata={**dict(rec.get("metadata") or {}), "persona_harness": {"active_version": 1, "versions": [hv1]}},
                ),
            )
            cap_owner.upsert(
                UpsertCapabilitySnapshotRequest(
                    snapshot_id=snap_id,
                    persona_id=pid,
                    actor_id="probe-seed",
                    capabilities=["daily_cycle", "persona_capability_snapshot", "research_note"],
                    generated_at="2026-12-03T00:01:00Z",
                    effective_tools=list(PERSONA_AGENT_TOOL_PROFILE["allow"]),
                    effective_workflows=["persona_daily_cycle"],
                    restrictions=["paper_only"],
                    source_refs=[f"owner:persona:{snap_id}"],
                    metadata={
                        "tenant_id": tid,
                        "profile_revision": "persona-tool-profile-v2:live",
                        "allowed_deliverables": ["research_note"],
                    },
                )
            )

        persona_app = create_persona_app(owner=persona_owner, capability_owner=cap_owner)
        p_srv, _ = _start_uvicorn_app(persona_app, persona_port)
        servers.append(p_srv)

        # 2. Start deterministic local OpenAI-completions responder.
        llm_state = _MockOpenAIState()
        mock_http = _start_mock_openai_server(llm_port, llm_state)

        # 3. Start real OpenClaw 2026.7.1 Gateway #1 with built plugin v1.0.0.
        plugin_v1 = tmp_root / "plugin-v1.0.0"
        _stage_plugin_dir(plugin_v1)
        c1_name = f"prereq-p0b-gw1-{uuid.uuid4().hex[:6]}"
        containers.append(c1_name)
        active_gw = {"container": c1_name, "port": gw_port_1}

        def _live_gw_call(method: str, params: Any = None, *, timeout_seconds: float = 8.0) -> Dict[str, Any]:
            return _gw_rpc_via_docker(active_gw["container"], active_gw["port"], gw_token, method, params)

        def _live_agent_lookup(agent_id: str) -> Optional[Dict[str, Any]]:
            snap = _live_gw_call("config.get")
            entries = (((snap.get("config") or {}).get("agents") or {}).get("list")) or []
            for entry in entries:
                if isinstance(entry, dict) and str(entry.get("id") or "") == agent_id:
                    return entry
            return None

        broker_cfg = BrokerConfig(
            enabled=True,
            token=broker_token,
            persona_api_url=f"http://127.0.0.1:{persona_port}",
            persona_auth_token=persona_token,
            registry_ttl_seconds=30.0,
            state_path=str(tmp_root / "broker.sqlite3"),
        )
        broker = PersonaToolBroker(
            broker_cfg,
            agent_lookup=_live_agent_lookup,
            memory_get=lambda path, params, actor_roles=None: {"hits": [], "answers": [], "persona_id": params.get("persona_id", "")},
            capability_get=http_capability_get(broker_cfg),
            gateway_catalog_get=adapter_main._persona_gateway_catalog_get,
        )

        with patch.object(adapter_main._OPENCLAW_AGENT_PROVIDER, "_gateway_call", side_effect=_live_gw_call), patch.object(
            adapter_main, "_PERSONA_TOOL_BROKER_CONFIG", broker_cfg
        ), patch.object(adapter_main, "_PERSONA_TOOL_BROKER", broker), patch.object(
            adapter_main, "_ASSISTANT_SERVICE_TOKEN", svc_token
        ), patch.object(adapter_main, "_ASSISTANT_SERVICE_AUTH_REQUIRED", True):
            a_srv, _ = _start_uvicorn_app(adapter_main.app, adapter_port)
            servers.append(a_srv)

            gw1_meta = _run_gateway_scenario(
                image=image,
                plugin_mount_dir=plugin_v1,
                gw_port=gw_port_1,
                gw_token=gw_token,
                adapter_port=adapter_port,
                broker_token=broker_token,
                llm_port=llm_port,
                profile_tools=dict(PERSONA_AGENT_TOOL_PROFILE),
                state_dir=tmp_root / "gw1-state",
                container_name=c1_name,
            )

            svc_hdrs = {"X-Pantheon-Service-Token": svc_token}
            gw_hdrs = {"Authorization": f"Bearer {gw_token}"}

            # Scenario A: Positive standard daily_cycle session on real Gateway (persona-alpha / tenant-alpha).
            code, reg_a = _http_json(
                f"http://127.0.0.1:{adapter_port}/api/openclaw-adapter/agents/persona-tools/runs",
                method="POST",
                headers=svc_hdrs,
                body={
                    "persona_id": "persona-alpha",
                    "purpose": "daily_cycle",
                    "session_user": "s-alpha-live-1",
                    "tenant_id": "tenant-alpha",
                    "snapshot_id": "snap-alpha-live-v1",
                },
            )
            assert code == 201, reg_a
            run_ref_a = reg_a["run"]["run_ref"]

            code, resp_a = _http_json(
                f"http://127.0.0.1:{gw_port_1}/v1/responses",
                method="POST",
                headers=gw_hdrs,
                body={
                    "model": "openclaw/persona-alpha",
                    "user": "s-alpha-live-1",
                    "input": "Call persona_capability_snapshot now.",
                },
                timeout=45.0,
            )
            assert code == 200, (code, resp_a)
            assert len(llm_state.tool_results) >= 1, "expected tool result from real Gateway session"
            snap_a = llm_state.tool_results[-1]["result"]
            assert isinstance(snap_a, dict) and snap_a.get("owner_status") == "ok" and snap_a.get("gateway_status") == "ok", (
                f"unexpected snap_a={snap_a!r} broker_telemetry={broker.telemetry!r}"
            )
            assert snap_a["snapshot_id"] == "snap-alpha-live-v1", snap_a
            eff_a = {e["capability_id"]: e for e in snap_a["effective"]}
            assert set(eff_a) == set(PERSONA_BROKERED_TOOLS), snap_a
            assert all(
                e["invocable"] is True
                and e["availability_status"] == "verified"
                and e["server_id"] == PLUGIN_ID
                and e["version"] == "1.0.0"
                and e["schema_provenance"] == "llm_input_observed"
                and e["schema_transformed"] is False
                for e in eff_a.values()
            ), eff_a
            unk_a = {u["capability_id"]: u for u in snap_a["unknown_or_degraded"]}
            assert list(unk_a) == ["read"], unk_a
            assert unk_a["read"]["invocable"] is False and unk_a["read"]["reason"] == "runtime_identity_unverified"
            sl_a = snap_a["schema_lookup"]
            assert sl_a["status"] == "found" and sl_a["version"] == "1.0.0"
            assert sl_a["schema"]["additionalProperties"] is False
            assert sl_a["schema"]["properties"]["query"]["maxLength"] == 1000
            standard_recall_digest = sl_a["schema_digest"]
            assert standard_recall_digest == _canonical_digest(sl_a["schema"])

            # Verify independent broker run_record and Persona owner readback match exact snapshot_id.
            _, run_rec_a = _http_json(
                f"http://127.0.0.1:{adapter_port}/api/openclaw-adapter/agents/persona-tools/runs/{run_ref_a}",
                headers=svc_hdrs,
            )
            _, owner_rb_a = _http_json(
                f"http://127.0.0.1:{persona_port}/api/personas/persona-alpha/action-capability"
                "?run_purpose=daily_cycle&snapshot_id=snap-alpha-live-v1",
                headers={"Authorization": f"Bearer {persona_token}", "X-Tenant-Id": "tenant-alpha"},
            )
            assert owner_rb_a["snapshot_id"] == run_rec_a["record"]["snapshot_id"] == snap_a["snapshot_id"]

            # Scenario B: Real OpenClaw runner schema transformation (persona-beta / tenant-beta, gemini compat).
            code, reg_b = _http_json(
                f"http://127.0.0.1:{adapter_port}/api/openclaw-adapter/agents/persona-tools/runs",
                method="POST",
                headers=svc_hdrs,
                body={
                    "persona_id": "persona-beta",
                    "purpose": "daily_cycle",
                    "session_user": "s-beta-live-1",
                    "tenant_id": "tenant-beta",
                    "snapshot_id": "snap-beta-live-v1",
                },
            )
            assert code == 201, reg_b
            code, resp_b = _http_json(
                f"http://127.0.0.1:{gw_port_1}/v1/responses",
                method="POST",
                headers=gw_hdrs,
                body={
                    "model": "openclaw/persona-beta",
                    "user": "s-beta-live-1",
                    "input": "Call persona_capability_snapshot now.",
                },
                timeout=45.0,
            )
            assert code == 200, (code, resp_b)
            snap_b = llm_state.tool_results[-1]["result"]
            eff_b = {e["capability_id"]: e for e in snap_b["effective"]}
            assert set(eff_b) == set(PERSONA_BROKERED_TOOLS), snap_b
            assert eff_b["persona_memory_recall"]["schema_transformed"] is True, eff_b["persona_memory_recall"]
            assert eff_b["persona_memory_recall"]["version"] == "1.0.0"
            sl_b = snap_b["schema_lookup"]
            assert sl_b["schema_transformed"] is True
            assert "additionalProperties" not in sl_b["schema"]
            assert "maxLength" not in sl_b["schema"]["properties"]["query"]
            assert sl_b["schema_digest"] == _canonical_digest(sl_b["schema"])
            assert sl_b["schema_digest"] != standard_recall_digest

            # Scenario C: Concurrent panel_interpretation run on same persona-alpha refuses snapshot tool.
            code, reg_p = _http_json(
                f"http://127.0.0.1:{adapter_port}/api/openclaw-adapter/agents/persona-tools/runs",
                method="POST",
                headers=svc_hdrs,
                body={"persona_id": "persona-alpha", "purpose": "panel_interpretation", "session_user": "s-alpha-panel-1"},
            )
            assert code == 201, reg_p
            code, resp_p = _http_json(
                f"http://127.0.0.1:{gw_port_1}/v1/responses",
                method="POST",
                headers=gw_hdrs,
                body={
                    "model": "openclaw/persona-alpha",
                    "user": "s-alpha-panel-1",
                    "input": "Attempt persona_capability_snapshot in panel mode.",
                },
                timeout=45.0,
            )
            assert code == 200, (code, resp_p)
            panel_tool_res = llm_state.tool_results[-1]["result"]
            assert "tool_not_allowed_for_purpose" in json.dumps(panel_tool_res), panel_tool_res

            # Scenario D: Live plugin version bump (1.0.0 -> 1.0.1) in Gateway #2 reflected via OpenClawPluginApi.version.
            subprocess.run(["docker", "rm", "-f", c1_name], capture_output=True)
            containers.remove(c1_name)

            plugin_v2 = tmp_root / "plugin-v1.0.1"
            _stage_plugin_dir(plugin_v2, override_version="1.0.1")
            c2_name = f"prereq-p0b-gw2-{uuid.uuid4().hex[:6]}"
            containers.append(c2_name)
            active_gw["container"] = c2_name
            active_gw["port"] = gw_port_2
            gw2_meta = _run_gateway_scenario(
                image=image,
                plugin_mount_dir=plugin_v2,
                gw_port=gw_port_2,
                gw_token=gw_token,
                adapter_port=adapter_port,
                broker_token=broker_token,
                llm_port=llm_port,
                profile_tools=dict(PERSONA_AGENT_TOOL_PROFILE),
                state_dir=tmp_root / "gw2-state",
                container_name=c2_name,
            )

            code, reg_v2 = _http_json(
                f"http://127.0.0.1:{adapter_port}/api/openclaw-adapter/agents/persona-tools/runs",
                method="POST",
                headers=svc_hdrs,
                body={
                    "persona_id": "persona-alpha",
                    "purpose": "daily_cycle",
                    "session_user": "s-alpha-live-v2",
                    "tenant_id": "tenant-alpha",
                    "snapshot_id": "snap-alpha-live-v1",
                },
            )
            assert code == 201, reg_v2
            code, resp_v2 = _http_json(
                f"http://127.0.0.1:{gw_port_2}/v1/responses",
                method="POST",
                headers=gw_hdrs,
                body={
                    "model": "openclaw/persona-alpha",
                    "user": "s-alpha-live-v2",
                    "input": "Call persona_capability_snapshot after plugin version bump.",
                },
                timeout=45.0,
            )
            assert code == 200, (code, resp_v2)
            snap_v2 = llm_state.tool_results[-1]["result"]
            eff_v2 = {e["capability_id"]: e for e in snap_v2["effective"]}
            assert set(eff_v2) == set(PERSONA_BROKERED_TOOLS), snap_v2
            assert all(e["version"] == "1.0.1" for e in eff_v2.values()), eff_v2
            assert snap_v2["schema_lookup"]["version"] == "1.0.1"

            return {
                "status": "passed",
                "mode": "local-gateway-e2e",
                "pinned_openclaw_image": image,
                "gateway_1": gw1_meta,
                "gateway_2_version_bump": gw2_meta,
                "scenarios": {
                    "standard_daily_session": {
                        "persona_id": "persona-alpha",
                        "tenant_id": "tenant-alpha",
                        "snapshot_id": snap_a["snapshot_id"],
                        "owner_readback_snapshot_id": owner_rb_a["snapshot_id"],
                        "broker_run_record_snapshot_id": run_rec_a["record"]["snapshot_id"],
                        "deployed_version": snap_a["runtime"]["deployed_version"],
                        "effective_tools": sorted(eff_a.keys()),
                        "loaded_plugin_version": eff_a["persona_memory_recall"]["version"],
                        "recall_schema_digest": standard_recall_digest,
                        "recall_schema_transformed": sl_a["schema_transformed"],
                        "core_read_status": unk_a["read"]["reason"],
                    },
                    "runner_schema_transformed_session": {
                        "persona_id": "persona-beta",
                        "tenant_id": "tenant-beta",
                        "snapshot_id": snap_b["snapshot_id"],
                        "effective_tools": sorted(eff_b.keys()),
                        "loaded_plugin_version": eff_b["persona_memory_recall"]["version"],
                        "recall_schema_digest": sl_b["schema_digest"],
                        "recall_schema_transformed": sl_b["schema_transformed"],
                        "additionalProperties_present": "additionalProperties" in sl_b["schema"],
                        "maxLength_present": "maxLength" in sl_b["schema"]["properties"]["query"],
                    },
                    "concurrent_panel_interpretation_refusal": {
                        "persona_id": "persona-alpha",
                        "refused_reason": "tool_not_allowed_for_purpose",
                    },
                    "plugin_version_change_live": {
                        "previous_version": "1.0.0",
                        "observed_new_version": eff_v2["persona_memory_recall"]["version"],
                    },
                },
            }
    finally:
        for cname in containers:
            subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        for srv in servers:
            srv.should_exit = True
        if mock_http is not None:
            mock_http.shutdown()
            mock_http.server_close()
        shutil.rmtree(tmp_root, ignore_errors=True)


def run_hosted_readonly() -> tuple[int, Dict[str, Any]]:
    bff_url = (os.getenv("PANTHEON_DEV_BFF_URL") or "").strip().rstrip("/")
    fe_url = (os.getenv("PANTHEON_DEV_FE_URL") or "").strip().rstrip("/")
    if not bff_url:
        return 77, {
            "status": "skipped",
            "mode": "hosted-readonly",
            "reason": "PANTHEON_DEV_BFF_URL not set; read-only hosted check skipped",
        }
    out: Dict[str, Any] = {"status": "ok", "mode": "hosted-readonly", "bff_url": bff_url}
    code, ver = _http_json(f"{bff_url}/bff/version", timeout=10.0)
    out["bff_version_http"] = code
    out["bff_version"] = ver
    if fe_url:
        fe_code, dep = _http_json(f"{fe_url}/deployment.json", timeout=10.0)
        out["fe_deployment_http"] = fe_code
        out["fe_deployment"] = dep
    if code != 200:
        out["status"] = "failed"
        return 1, out
    return 0, out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("local-gateway-e2e", "hosted-readonly"),
        default="local-gateway-e2e",
    )
    parser.add_argument("--image", default=PINNED_OPENCLAW_IMAGE)
    args = parser.parse_args()
    if args.mode == "hosted-readonly":
        code, report = run_hosted_readonly()
        print(json.dumps(report, indent=2, sort_keys=True))
        return code
    report = run_local_gateway_e2e(args.image)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
