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
      Strictly read-only inspection of a deployed hosted dev target:
        - Validates expected served identities (`/bff/version`, optional FE `/deployment.json`
          consistency and `deploymentState`, expected backend/frontend SHAs & image digest).
        - Validates actual bound session runtime schema/version/digest evidence
          (`pantheon-persona-tools`, `llm_input_observed`, canonical SHA-256 recomputation over
          the returned parameter schema). For native sessions_spawn use the snapshot taken
          with include_schema_ref=sessions_spawn after tool_describe. This verifies availability
          only. Delegation, completion and artifact readback are checked by acceptance/persona_day.py.
        - Validates independent Persona owner `/api/personas/{persona_id}/action-capability`
          readback (and optional broker `/api/openclaw-adapter/agents/persona-tools/runs/{run_ref}`
          readback) with matching `snapshot_id`, `persona_id`, `tenant_id`, and allowed tools.
        - Fails closed (exit 1) on any unavailable or mismatched configured target.
        - Explicitly skips (exit 77) when required targets/evidence are not yet configured or
          available; version-only HTTP 200 can never return exit 0.
        - Never mutates config, never starts a scheduler, never creates live trading/Research runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT))
from integrations.openclaw.persona_agent_sync import research_child_agent_id  # noqa: E402
from scripts.disposable_container import label_args  # noqa: E402

PLUGIN_DIR = REPO_ROOT / "integrations" / "openclaw" / "plugins" / "pantheon-persona-tools"
PINNED_OPENCLAW_IMAGE = (
    "ghcr.io/openclaw/openclaw:2026.7.1"
    "@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c"
)
VERIFIED_PLUGIN_ID = "pantheon-persona-tools"
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ACCEPTED_DEPLOYMENT_STATES = frozenset({"accepted", "functional-accepted"})
_CORE_FORBIDDEN_VERIFIED_TOOLS = frozenset({"read", "write", "edit", "exec", "bash", "shell", "sessions_yield"})


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _canonical_digest(schema: Mapping[str, Any]) -> str:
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


def _http_get_json_safe(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 10.0,
) -> tuple[Optional[int], Any, Optional[str]]:
    try:
        code, payload = _http_json(url, method="GET", headers=headers, timeout=timeout)
        return code, payload, None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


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
        *label_args("persona-tool-probe"),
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
            subprocess.run(["docker", "rm", "-f", "-v", c1_name], capture_output=True)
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
            subprocess.run(["docker", "rm", "-f", "-v", cname], capture_output=True)
        for srv in servers:
            srv.should_exit = True
        if mock_http is not None:
            mock_http.shutdown()
            mock_http.server_close()
        shutil.rmtree(tmp_root, ignore_errors=True)


def _dedup(items: List[str]) -> List[str]:
    return list(dict.fromkeys(x for x in items if x))


def _load_json_file(path_str: str, label: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        raw = Path(path_str).read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError as exc:
        return None, f"{label}_unreadable:{type(exc).__name__}"
    except ValueError:
        return None, f"{label}_invalid_json"
    if not isinstance(data, dict):
        return None, f"{label}_not_object"
    return data, None


def _validate_session_snapshot(
    snap: Mapping[str, Any],
    *,
    expected_persona_id: str = "",
    expected_tenant_id: str = "",
    expected_run_ref: str = "",
    expected_plugin_version: str = "",
) -> tuple[Dict[str, Any], List[str]]:
    failures: List[str] = []
    owner_status = str(snap.get("owner_status") or "").strip()
    gateway_status = str(snap.get("gateway_status") or "").strip()
    if owner_status != "ok":
        failures.append(f"session_snapshot_owner_status_not_ok:{owner_status or 'missing'}")
    if gateway_status != "ok":
        failures.append(f"session_snapshot_gateway_status_not_ok:{gateway_status or 'missing'}")

    purpose = str(snap.get("purpose") or "").strip()
    if purpose != "daily_cycle":
        failures.append(f"session_snapshot_unexpected_purpose:{purpose or 'missing'}")

    snapshot_id = str(snap.get("snapshot_id") or "").strip()
    persona_id = str(snap.get("persona_id") or "").strip()
    tenant_id = str(snap.get("tenant_id") or "").strip()
    run_ref = str(snap.get("run_ref") or "").strip()
    profile_revision = str(snap.get("profile_revision") or "").strip()
    if not snapshot_id:
        failures.append("session_snapshot_missing_snapshot_id")
    if not persona_id:
        failures.append("session_snapshot_missing_persona_id")
    if not tenant_id:
        failures.append("session_snapshot_missing_tenant_id")
    if not run_ref:
        failures.append("session_snapshot_missing_run_ref")

    if expected_persona_id and persona_id and persona_id != expected_persona_id:
        failures.append(f"session_snapshot_persona_mismatch:expected={expected_persona_id},observed={persona_id}")
    if expected_tenant_id and tenant_id and tenant_id != expected_tenant_id:
        failures.append(f"session_snapshot_tenant_mismatch:expected={expected_tenant_id},observed={tenant_id}")
    if expected_run_ref and run_ref and run_ref != expected_run_ref:
        failures.append(f"session_snapshot_run_ref_mismatch:expected={expected_run_ref},observed={run_ref}")

    runtime_obj = snap.get("runtime") if isinstance(snap.get("runtime"), dict) else {}
    raw_effective = snap.get("effective")
    effective_map: Dict[str, Dict[str, Any]] = {}
    observed_versions: List[str] = []
    if not isinstance(raw_effective, list) or not raw_effective:
        failures.append("session_snapshot_no_verified_effective_tools")
    else:
        for entry in raw_effective:
            if not isinstance(entry, dict):
                failures.append("session_snapshot_effective_entry_not_object")
                continue
            cap_id = str(entry.get("capability_id") or "").strip()
            if not cap_id:
                failures.append("session_snapshot_effective_missing_capability_id")
                continue
            if cap_id in _CORE_FORBIDDEN_VERIFIED_TOOLS:
                failures.append(f"session_snapshot_core_tool_falsely_verified:{cap_id}")
            if entry.get("invocable") is not True:
                failures.append(f"session_snapshot_effective_not_invocable:{cap_id}")
            if str(entry.get("availability_status") or "").strip() != "verified":
                failures.append(f"session_snapshot_effective_not_verified:{cap_id}")
            server_id = str(entry.get("server_id") or "").strip()
            version = str(entry.get("version") or "").strip()
            if cap_id == "sessions_spawn":
                try:
                    approved_child = research_child_agent_id(persona_id)
                except ValueError:
                    approved_child = None
                if (not approved_child or entry.get("approved_child_agent_id") != approved_child
                        or server_id != "openclaw-gateway-core" or version != "2026.7.1"
                        or version != runtime_obj.get("deployed_version")
                        or entry.get("schema_provenance") != "tool_describe_observed"
                        or cap_id in effective_map):
                    failures.append("session_snapshot_native_spawn_unverified")
                effective_map[cap_id] = entry
                continue
            if server_id != VERIFIED_PLUGIN_ID:
                failures.append(f"session_snapshot_unexpected_server_id:{cap_id}:{server_id or 'missing'}")
            if not version or version.lower() == "unknown":
                failures.append(f"session_snapshot_version_unverified:{cap_id}")
            else:
                observed_versions.append(version)
            digest = str(entry.get("schema_digest") or "").strip()
            if not _SHA256_DIGEST_RE.match(digest):
                failures.append(f"session_snapshot_invalid_schema_digest:{cap_id}")
            provenance = str(entry.get("schema_provenance") or "").strip()
            if provenance != "llm_input_observed":
                failures.append(f"session_snapshot_unverified_provenance:{cap_id}:{provenance or 'missing'}")
            if not isinstance(entry.get("schema_transformed"), bool):
                failures.append(f"session_snapshot_missing_schema_transformed_flag:{cap_id}")
            effective_map[cap_id] = entry

    unique_versions = _dedup(observed_versions)
    loaded_version = unique_versions[0] if len(unique_versions) == 1 else ""
    if len(unique_versions) > 1:
        failures.append(f"session_snapshot_split_plugin_versions:{','.join(unique_versions)}")
    if expected_plugin_version and loaded_version != expected_plugin_version:
        failures.append(
            f"session_snapshot_plugin_version_mismatch:expected={expected_plugin_version},observed={loaded_version}"
        )

    raw_unknown = snap.get("unknown_or_degraded")
    if isinstance(raw_unknown, list):
        for entry in raw_unknown:
            if isinstance(entry, dict) and str(entry.get("capability_id") or "").strip() in _CORE_FORBIDDEN_VERIFIED_TOOLS:
                if entry.get("invocable") is not False:
                    failures.append(f"session_snapshot_core_tool_invocable:{entry.get('capability_id')}")

    sl = snap.get("schema_lookup")
    schema_lookup_summary: Dict[str, Any] = {}
    if not isinstance(sl, dict) or str(sl.get("status") or "").strip() != "found":
        failures.append("session_snapshot_missing_verified_schema_lookup")
    else:
        sl_cap = str(sl.get("capability_id") or "").strip()
        sl_server = str(sl.get("server_id") or "").strip()
        sl_ver = str(sl.get("version") or "").strip()
        sl_prov = str(sl.get("schema_provenance") or "").strip()
        sl_digest = str(sl.get("schema_digest") or "").strip()
        sl_schema = sl.get("schema")
        if "sessions_spawn" in effective_map and sl_cap != "sessions_spawn":
            failures.append("schema_lookup_native_spawn_required")
        if sl_cap == "sessions_spawn":
            properties = sl_schema.get("properties") if isinstance(sl_schema, dict) else None
            if (sl_server != "openclaw-gateway-core" or sl_ver != runtime_obj.get("deployed_version")
                    or sl_prov != "tool_describe_observed" or not isinstance(properties, dict)
                    or sl_schema.get("type") != "object" or not isinstance(sl_schema.get("required"), list)
                    or "task" not in sl_schema["required"] or any(
                        not isinstance(properties.get(key), dict) or properties[key].get("type") != "string"
                        for key in ("agentId", "task"))):
                failures.append("schema_lookup_native_spawn_unverified")
        elif sl_server != VERIFIED_PLUGIN_ID:
            failures.append(f"schema_lookup_unexpected_server_id:{sl_server or 'missing'}")
        if not sl_ver or sl_ver.lower() == "unknown":
            failures.append("schema_lookup_version_unverified")
        elif sl_cap != "sessions_spawn" and loaded_version and sl_ver != loaded_version:
            failures.append(f"schema_lookup_version_mismatch:effective={loaded_version},lookup={sl_ver}")
        if sl_cap != "sessions_spawn" and sl_prov != "llm_input_observed":
            failures.append(f"schema_lookup_unverified_provenance:{sl_prov or 'missing'}")
        if not isinstance(sl_schema, dict) or not sl_schema:
            failures.append("schema_lookup_missing_parameter_schema_object")
        else:
            recomputed = _canonical_digest(sl_schema)
            if sl_digest != recomputed:
                failures.append(f"schema_lookup_digest_mismatch:reported={sl_digest},recomputed={recomputed}")
            if sl_cap and sl_cap in effective_map:
                eff_digest = str(effective_map[sl_cap].get("schema_digest") or "").strip()
                if eff_digest != sl_digest:
                    failures.append(f"schema_lookup_effective_digest_mismatch:{sl_cap}")
            elif sl_cap:
                failures.append(f"schema_lookup_tool_not_in_effective:{sl_cap}")
        schema_lookup_summary = {
            "capability_id": sl_cap,
            "server_id": sl_server,
            "version": sl_ver,
            "schema_digest": sl_digest,
            "schema_provenance": sl_prov,
            "schema_transformed": sl.get("schema_transformed"),
        }

    summary = {
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "snapshot_id": snapshot_id,
        "run_ref": run_ref,
        "purpose": purpose,
        "profile_revision": profile_revision,
        "deployed_version": runtime_obj.get("deployed_version"),
        "server_id": schema_lookup_summary.get("server_id", ""),
        "loaded_plugin_version": loaded_version,
        "effective_tools": sorted(effective_map.keys()),
        "schema_lookup": schema_lookup_summary,
    }
    return summary, _dedup(failures)


def _validate_owner_readback(
    owner: Mapping[str, Any],
    *,
    session_summary: Optional[Mapping[str, Any]] = None,
    expected_persona_id: str = "",
) -> tuple[Dict[str, Any], List[str]]:
    failures: List[str] = []
    owner_persona = str(owner.get("persona_id") or "").strip()
    owner_snapshot = str(owner.get("snapshot_id") or "").strip()
    owner_status = str(owner.get("status") or "").strip()
    access_status = str(owner.get("access_status") or "").strip()
    owner_revision = str(owner.get("profile_revision") or "").strip()
    executable = owner.get("executable")

    if not owner_persona:
        failures.append("owner_readback_missing_persona_id")
    if not owner_snapshot:
        failures.append("owner_readback_missing_snapshot_id")
    if executable is not True:
        failures.append(f"owner_readback_not_executable:{owner_status or 'unknown'}")
    if access_status in {"revoked", "expired"}:
        failures.append(f"owner_readback_access_{access_status}")
    if owner_status in {"suspended", "downgraded_access", "expired_access", "owner_unavailable"}:
        failures.append(f"owner_readback_status_{owner_status}")
    if expected_persona_id and owner_persona and owner_persona != expected_persona_id:
        failures.append(f"owner_readback_persona_mismatch:expected={expected_persona_id},observed={owner_persona}")

    raw_owner_tools = owner.get("effective_tools") or owner.get("snapshot_effective_tools") or []
    owner_tools = {str(t).strip() for t in raw_owner_tools if str(t).strip()} if isinstance(raw_owner_tools, list) else set()

    if session_summary:
        s_persona = str(session_summary.get("persona_id") or "").strip()
        s_snapshot = str(session_summary.get("snapshot_id") or "").strip()
        s_revision = str(session_summary.get("profile_revision") or "").strip()
        if s_persona and owner_persona and owner_persona != s_persona:
            failures.append(f"owner_session_persona_mismatch:session={s_persona},owner={owner_persona}")
        if s_snapshot and owner_snapshot and owner_snapshot != s_snapshot:
            failures.append(f"owner_session_snapshot_mismatch:session={s_snapshot},owner={owner_snapshot}")
        if s_revision and owner_revision and owner_revision != s_revision:
            failures.append(f"owner_session_profile_revision_mismatch:session={s_revision},owner={owner_revision}")
        for tool_name in session_summary.get("effective_tools") or []:
            if tool_name == "sessions_spawn" and (
                not {"sessions_spawn", "tool_describe", "tool_call"} <= set(owner.get("effective_tools") or [])
                or {"sessions_spawn", "tool_describe", "tool_call"}.intersection(owner.get("revoked_tools") or [])
            ):
                failures.append("owner_native_spawn_not_authorized")
            if owner_tools and tool_name not in owner_tools:
                failures.append(f"owner_session_tool_not_permitted:{tool_name}")

    summary = {
        "persona_id": owner_persona,
        "snapshot_id": owner_snapshot,
        "status": owner_status,
        "access_status": access_status or None,
        "executable": bool(executable is True),
        "profile_revision": owner_revision or None,
        "effective_tools": sorted(owner_tools),
    }
    return summary, _dedup(failures)


def run_hosted_readonly(
    *,
    bff_url: Optional[str] = None,
    fe_url: Optional[str] = None,
    expected_backend_sha: Optional[str] = None,
    expected_frontend_sha: Optional[str] = None,
    expected_bff_image_digest: Optional[str] = None,
    expected_plugin_version: Optional[str] = None,
    session_snapshot_file: Optional[str] = None,
    session_snapshot_url: Optional[str] = None,
    session_snapshot_token: Optional[str] = None,
    owner_snapshot_file: Optional[str] = None,
    persona_api_url: Optional[str] = None,
    persona_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    persona_auth_token: Optional[str] = None,
    adapter_url: Optional[str] = None,
    run_ref: Optional[str] = None,
    adapter_service_token: Optional[str] = None,
    timeout: float = 10.0,
) -> tuple[int, Dict[str, Any]]:
    def _opt(val: Optional[str], *env_names: str) -> str:
        if val is not None:
            return val.strip()
        for name in env_names:
            v = (os.getenv(name) or "").strip()
            if v:
                return v
        return ""

    cfg_bff_url = _opt(bff_url, "PANTHEON_DEV_BFF_URL", "ACCEPTANCE_BFF_URL").rstrip("/")
    cfg_fe_url = _opt(fe_url, "PANTHEON_DEV_FE_URL", "ACCEPTANCE_FE_URL").rstrip("/")
    cfg_exp_backend = _opt(expected_backend_sha, "PANTHEON_EXPECTED_BACKEND_SHA", "ACCEPTANCE_BACKEND_SHA")
    cfg_exp_frontend = _opt(expected_frontend_sha, "PANTHEON_EXPECTED_FRONTEND_SHA", "ACCEPTANCE_FRONTEND_SHA")
    cfg_exp_img = _opt(expected_bff_image_digest, "PANTHEON_EXPECTED_BFF_IMAGE_DIGEST")
    cfg_exp_plugin_ver = _opt(expected_plugin_version, "PANTHEON_EXPECTED_PLUGIN_VERSION")
    cfg_snap_file = _opt(session_snapshot_file, "PANTHEON_HOSTED_SESSION_SNAPSHOT_FILE")
    cfg_snap_url = _opt(session_snapshot_url, "PANTHEON_HOSTED_SESSION_SNAPSHOT_URL")
    cfg_snap_token = _opt(session_snapshot_token, "PANTHEON_HOSTED_SESSION_SNAPSHOT_TOKEN")
    cfg_owner_file = _opt(owner_snapshot_file, "PANTHEON_HOSTED_OWNER_SNAPSHOT_FILE")
    cfg_persona_api = _opt(persona_api_url, "PANTHEON_HOSTED_PERSONA_API_URL").rstrip("/")
    cfg_persona_id = _opt(persona_id, "PANTHEON_HOSTED_PERSONA_ID")
    cfg_tenant_id = _opt(tenant_id, "PANTHEON_HOSTED_TENANT_ID")
    cfg_persona_token = _opt(persona_auth_token, "PANTHEON_PERSONA_SERVICE_TOKEN")
    cfg_adapter_url = _opt(adapter_url, "PANTHEON_HOSTED_ADAPTER_URL").rstrip("/")
    cfg_run_ref = _opt(run_ref, "PANTHEON_HOSTED_RUN_REF")
    cfg_adapter_token = _opt(adapter_service_token, "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN")

    any_target = any(
        (cfg_bff_url, cfg_fe_url, cfg_snap_file, cfg_snap_url, cfg_owner_file, cfg_persona_api, cfg_adapter_url)
    )
    if not any_target:
        return 77, {
            "status": "skipped",
            "mode": "hosted-readonly",
            "reason": "No hosted read-only targets configured; set PANTHEON_DEV_BFF_URL/ACCEPTANCE_BFF_URL and required session/owner readback inputs.",
            "failures": [],
            "missing_required_evidence": [
                "bff_url",
                "expected_backend_sha",
                "session_snapshot_evidence",
                "owner_snapshot_readback",
            ],
        }

    failures: List[str] = []
    missing_evidence: List[str] = []
    served_identities: Dict[str, Any] = {}
    out: Dict[str, Any] = {
        "mode": "hosted-readonly",
        "served_identities": served_identities,
    }

    # 1. Served BFF identity check.
    served_bff_sha = ""
    if cfg_bff_url:
        out["bff_url"] = cfg_bff_url
        code, ver, err = _http_get_json_safe(f"{cfg_bff_url}/bff/version", timeout=timeout)
        if err is not None:
            failures.append(f"bff_version_unreachable:{err}")
        elif code != 200:
            failures.append(f"bff_version_http_error:{code}")
            served_identities["bff"] = {"http_status": code}
        elif not isinstance(ver, dict):
            failures.append("bff_version_invalid_json")
            served_identities["bff"] = {"http_status": code}
        else:
            src_sha = str(ver.get("source_commit_sha") or "").strip()
            commit_sha = str(ver.get("commit") or "").strip()
            served_bff_sha = src_sha or commit_sha
            img_digest = str(ver.get("image_digest") or "").strip()
            served_identities["bff"] = {
                "http_status": code,
                "service": ver.get("service"),
                "version": ver.get("version"),
                "source_commit_sha": served_bff_sha,
                "image_digest": img_digest or None,
                "environment": ver.get("environment"),
            }
            if src_sha and commit_sha and src_sha != commit_sha:
                failures.append(f"bff_version_commit_fields_disagree:source_commit_sha={src_sha},commit={commit_sha}")
            if ver.get("source_commit_known") is False or not served_bff_sha or served_bff_sha.lower() == "unknown":
                failures.append("bff_version_commit_unknown")
            if cfg_exp_backend:
                if served_bff_sha != cfg_exp_backend:
                    failures.append(f"bff_backend_sha_mismatch:expected={cfg_exp_backend},observed={served_bff_sha}")
            else:
                missing_evidence.append("expected_backend_sha")
            if cfg_exp_img and img_digest != cfg_exp_img:
                failures.append(f"bff_image_digest_mismatch:expected={cfg_exp_img},observed={img_digest or 'missing'}")
    else:
        missing_evidence.append("bff_url")

    # 2. Served FE deployment.json identity check (strict fail-closed whenever FE URL is configured).
    if cfg_fe_url:
        out["fe_url"] = cfg_fe_url
        fe_code, dep, fe_err = _http_get_json_safe(f"{cfg_fe_url}/deployment.json", timeout=timeout)
        if fe_err is not None:
            failures.append(f"fe_deployment_unreachable:{fe_err}")
        elif fe_code != 200:
            failures.append(f"fe_deployment_http_error:{fe_code}")
            served_identities["fe"] = {"http_status": fe_code}
        elif not isinstance(dep, dict):
            failures.append("fe_deployment_invalid_json")
            served_identities["fe"] = {"http_status": fe_code}
        else:
            dep_state = str(dep.get("deploymentState") or "").strip()
            fe_bff_commit = str(dep.get("bffCommit") or "").strip()
            fe_sha = str(dep.get("frontendSha") or "").strip()
            served_identities["fe"] = {
                "http_status": fe_code,
                "deploymentState": dep_state,
                "bffCommit": fe_bff_commit,
                "frontendSha": fe_sha,
            }
            if dep_state not in _ACCEPTED_DEPLOYMENT_STATES:
                failures.append(f"fe_deployment_state_unaccepted:{dep_state or 'missing'}")
            if not fe_bff_commit or fe_bff_commit.lower() == "unknown":
                failures.append("fe_deployment_bff_commit_missing")
            if not fe_sha or fe_sha.lower() == "unknown":
                failures.append("fe_deployment_frontend_sha_missing")
            if served_bff_sha and fe_bff_commit and fe_bff_commit != served_bff_sha:
                failures.append(f"served_pair_backend_sha_mismatch:bff={served_bff_sha},fe={fe_bff_commit}")
            if cfg_exp_backend and fe_bff_commit and fe_bff_commit != cfg_exp_backend:
                failures.append(f"fe_expected_backend_sha_mismatch:expected={cfg_exp_backend},observed={fe_bff_commit}")
            if cfg_exp_frontend:
                if fe_sha != cfg_exp_frontend:
                    failures.append(f"fe_expected_frontend_sha_mismatch:expected={cfg_exp_frontend},observed={fe_sha}")
            else:
                missing_evidence.append("expected_frontend_sha")

    # 3. Bound session runtime schema/version/digest readback.
    session_payload: Optional[Dict[str, Any]] = None
    session_summary: Optional[Dict[str, Any]] = None
    if cfg_snap_file:
        session_payload, load_err = _load_json_file(cfg_snap_file, "session_snapshot")
        if load_err:
            failures.append(load_err)
    elif cfg_snap_url:
        snap_hdrs = {"Authorization": f"Bearer {cfg_snap_token}"} if cfg_snap_token else None
        s_code, s_body, s_err = _http_get_json_safe(cfg_snap_url, headers=snap_hdrs, timeout=timeout)
        if s_err is not None:
            failures.append(f"session_snapshot_unreachable:{s_err}")
        elif s_code != 200:
            failures.append(f"session_snapshot_http_error:{s_code}")
        elif not isinstance(s_body, dict):
            failures.append("session_snapshot_invalid_json")
        else:
            session_payload = s_body
    else:
        missing_evidence.append("session_snapshot_evidence")

    if session_payload is not None:
        session_summary, s_failures = _validate_session_snapshot(
            session_payload,
            expected_persona_id=cfg_persona_id,
            expected_tenant_id=cfg_tenant_id,
            expected_run_ref=cfg_run_ref,
            expected_plugin_version=cfg_exp_plugin_ver,
        )
        out["session_runtime_evidence"] = session_summary
        failures.extend(s_failures)

    # 4. Independent Persona owner snapshot readback.
    eff_persona_id = cfg_persona_id or (str(session_summary.get("persona_id") or "") if session_summary else "")
    eff_tenant_id = cfg_tenant_id or (str(session_summary.get("tenant_id") or "") if session_summary else "")
    eff_snapshot_id = str(session_summary.get("snapshot_id") or "") if session_summary else ""

    owner_payload: Optional[Dict[str, Any]] = None
    owner_summary: Optional[Dict[str, Any]] = None
    if cfg_owner_file:
        owner_payload, o_err = _load_json_file(cfg_owner_file, "owner_snapshot")
        if o_err:
            failures.append(o_err)
    elif cfg_persona_api:
        if not eff_persona_id:
            missing_evidence.append("owner_readback_persona_id")
        if not eff_tenant_id:
            missing_evidence.append("owner_readback_tenant_id")
        if not cfg_persona_token:
            missing_evidence.append("persona_auth_token")
        if eff_persona_id and eff_tenant_id and cfg_persona_token:
            qs = urllib.parse.urlencode(
                {k: v for k, v in (("run_purpose", "daily_cycle"), ("snapshot_id", eff_snapshot_id)) if v}
            )
            owner_url = f"{cfg_persona_api}/api/personas/{urllib.parse.quote(eff_persona_id, safe='')}/action-capability?{qs}"
            o_code, o_body, o_err = _http_get_json_safe(
                owner_url,
                headers={"Authorization": f"Bearer {cfg_persona_token}", "X-Tenant-Id": eff_tenant_id},
                timeout=timeout,
            )
            if o_err is not None:
                failures.append(f"owner_readback_unreachable:{o_err}")
            elif o_code != 200:
                failures.append(f"owner_readback_http_error:{o_code}")
            elif not isinstance(o_body, dict):
                failures.append("owner_readback_invalid_json")
            else:
                owner_payload = o_body
    else:
        missing_evidence.append("owner_snapshot_readback")

    if owner_payload is not None:
        owner_summary, o_failures = _validate_owner_readback(
            owner_payload,
            session_summary=session_summary,
            expected_persona_id=eff_persona_id,
        )
        out["owner_snapshot_readback"] = owner_summary
        failures.extend(o_failures)

    # 5. Optional independent broker run_record readback when adapter_url is configured.
    eff_run_ref = cfg_run_ref or (str(session_summary.get("run_ref") or "") if session_summary else "")
    if cfg_adapter_url:
        if not eff_run_ref:
            missing_evidence.append("adapter_run_ref")
        else:
            a_hdrs = {"X-Pantheon-Service-Token": cfg_adapter_token} if cfg_adapter_token else None
            run_url = f"{cfg_adapter_url}/api/openclaw-adapter/agents/persona-tools/runs/{urllib.parse.quote(eff_run_ref, safe='')}"
            r_code, r_body, r_err = _http_get_json_safe(run_url, headers=a_hdrs, timeout=timeout)
            if r_err is not None:
                failures.append(f"adapter_run_readback_unreachable:{r_err}")
            elif r_code != 200:
                failures.append(f"adapter_run_readback_http_error:{r_code}")
            elif not isinstance(r_body, dict) or not isinstance(r_body.get("record"), dict):
                failures.append("adapter_run_readback_invalid_json")
            else:
                rec = r_body["record"]
                rec_persona = str(rec.get("persona_id") or "").strip()
                rec_tenant = str(rec.get("tenant_id") or "").strip()
                rec_snapshot = str(rec.get("snapshot_id") or "").strip()
                rec_purpose = str(rec.get("purpose") or "").strip()
                out["broker_run_readback"] = {
                    "run_ref": eff_run_ref,
                    "persona_id": rec_persona,
                    "tenant_id": rec_tenant,
                    "snapshot_id": rec_snapshot,
                    "purpose": rec_purpose,
                }
                if rec_purpose != "daily_cycle":
                    failures.append(f"adapter_run_unexpected_purpose:{rec_purpose or 'missing'}")
                if eff_persona_id and rec_persona != eff_persona_id:
                    failures.append(f"adapter_run_persona_mismatch:expected={eff_persona_id},observed={rec_persona}")
                if eff_tenant_id and rec_tenant != eff_tenant_id:
                    failures.append(f"adapter_run_tenant_mismatch:expected={eff_tenant_id},observed={rec_tenant}")
                if eff_snapshot_id and rec_snapshot != eff_snapshot_id:
                    failures.append(f"adapter_run_snapshot_mismatch:expected={eff_snapshot_id},observed={rec_snapshot}")
                if owner_summary and owner_summary.get("snapshot_id") and rec_snapshot != owner_summary["snapshot_id"]:
                    failures.append(
                        f"adapter_run_owner_snapshot_mismatch:owner={owner_summary['snapshot_id']},broker={rec_snapshot}"
                    )

    failures = _dedup(failures)
    missing_evidence = _dedup(missing_evidence)
    out["failures"] = failures
    out["missing_required_evidence"] = missing_evidence

    if failures:
        out["status"] = "failed"
        return 1, out
    if missing_evidence:
        out["status"] = "skipped"
        out["reason"] = (
            "Served target checks did not fail, but required identity/session/owner evidence is unavailable; "
            "version-only HTTP 200 cannot pass acceptance."
        )
        return 77, out
    out["status"] = "passed"
    return 0, out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("local-gateway-e2e", "hosted-readonly"),
        default="local-gateway-e2e",
    )
    parser.add_argument("--image", default=PINNED_OPENCLAW_IMAGE)
    parser.add_argument("--bff-url", default=None)
    parser.add_argument("--fe-url", default=None)
    parser.add_argument("--expected-backend-sha", default=None)
    parser.add_argument("--expected-frontend-sha", default=None)
    parser.add_argument("--expected-bff-image-digest", default=None)
    parser.add_argument("--expected-plugin-version", default=None)
    parser.add_argument("--session-snapshot-file", default=None)
    parser.add_argument("--session-snapshot-url", default=None)
    parser.add_argument("--owner-snapshot-file", default=None)
    parser.add_argument("--persona-api-url", default=None)
    parser.add_argument("--persona-id", default=None)
    parser.add_argument("--tenant-id", default=None)
    parser.add_argument("--adapter-url", default=None)
    parser.add_argument("--run-ref", default=None)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    if args.mode == "hosted-readonly":
        code, report = run_hosted_readonly(
            bff_url=args.bff_url,
            fe_url=args.fe_url,
            expected_backend_sha=args.expected_backend_sha,
            expected_frontend_sha=args.expected_frontend_sha,
            expected_bff_image_digest=args.expected_bff_image_digest,
            expected_plugin_version=args.expected_plugin_version,
            session_snapshot_file=args.session_snapshot_file,
            session_snapshot_url=args.session_snapshot_url,
            owner_snapshot_file=args.owner_snapshot_file,
            persona_api_url=args.persona_api_url,
            persona_id=args.persona_id,
            tenant_id=args.tenant_id,
            adapter_url=args.adapter_url,
            run_ref=args.run_ref,
            timeout=args.timeout,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return code
    report = run_local_gateway_e2e(args.image)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
