"""Integrated compiled-plugin + real FastAPI adapter replay for PERSONA-TOOL-R1-NATIVE-CALL-AND-CHILD-RETURN-20261212.

Exercises the production `pantheon-persona-tools` plugin (compiled `dist/src/index.js`) over real
localhost HTTP against `services/openclaw-gateway-adapter/main.py` with external HTTP/model doubled
and zero external/hosted requests.
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict

import pytest
import uvicorn

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "integrations" / "openclaw" / "plugins" / "pantheon-persona-tools"
PLUGIN_ENTRY = PLUGIN_DIR / "dist" / "src" / "index.js"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _ensure_plugin_built() -> Path:
    if shutil.which("node") is None:
        pytest.skip("node binary unavailable")
    if not PLUGIN_ENTRY.exists():
        npm = shutil.which("npm")
        if npm is None:
            pytest.skip("npm binary unavailable to build plugin dist")
        env = dict(os.environ)
        env.setdefault("npm_config_cache", "/tmp/npm-cache-pantheon-test")
        if not (PLUGIN_DIR / "node_modules").exists():
            subprocess.run([npm, "ci", "--no-audit", "--no-fund"], cwd=PLUGIN_DIR, env=env, check=True)
        subprocess.run([npm, "run", "build"], cwd=PLUGIN_DIR, env=env, check=True)
    assert PLUGIN_ENTRY.exists(), f"missing compiled plugin entrypoint: {PLUGIN_ENTRY}"
    return PLUGIN_ENTRY


def _http_json(
    method: str,
    url: str,
    *,
    payload: Dict[str, Any] | None = None,
    headers: Dict[str, str] | None = None,
) -> tuple[int, Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_raw = exc.read().decode("utf-8")
        return exc.code, json.loads(body_raw) if body_raw else {}


def test_r1_compiled_plugin_and_adapter_http_native_call_and_child_return_replay(tmp_path, monkeypatch):
    """AC4: Production compiled plugin hooks + real FastAPI broker HTTP endpoints end-to-end replay."""
    plugin_entry = _ensure_plugin_built()
    import main as adapter_main
    from integrations.openclaw.persona_agent_sync import (
        PERSONA_NATIVE_AGENT_TOOL_PROFILE,
        PERSONA_RESEARCH_CHILD_TOOL_PROFILE,
    )
    from persona_tool_broker import (
        BrokerConfig,
        MARKET_DATA_MCP_SERVER_ID,
        PERSONA_MARKET_DATA_SNAPSHOT_TOOL,
        PersonaToolBroker,
    )

    pid = "persona-ee7112a829d38b9135ac"
    child_id = f"{pid}--research-child"
    consult_id = f"consult-mtg-88-{pid}"
    broker_token = "tok-r1-integrated-replay"
    state_db = tmp_path / "integrated_r1.sqlite3"

    ordinary_profile = copy.deepcopy(PERSONA_NATIVE_AGENT_TOOL_PROFILE)
    ordinary_profile["allow"] = list(ordinary_profile["allow"]) + [PERSONA_MARKET_DATA_SNAPSHOT_TOOL]
    agents: Dict[str, Dict[str, Any]] = {
        pid: {
            "id": pid,
            "tenant_id": "tenant-dev",
            "profile_revision": "ptp-hengyue-r4:aabbccdd",
            "tools": ordinary_profile,
            "pantheon_tool_grants": {
                PERSONA_MARKET_DATA_SNAPSHOT_TOOL: {
                    "governance_decision_id": "dec-r1-md-1",
                    "server_id": MARKET_DATA_MCP_SERVER_ID,
                    "tool_version": "1.0.0",
                    "data_classes": ["market_daily", "tw_price_daily", "official_reference"],
                },
            },
        },
        child_id: {
            "id": child_id,
            "tenant_id": "tenant-dev",
            "parent_persona_id": pid,
            "tools": copy.deepcopy(PERSONA_RESEARCH_CHILD_TOOL_PROFILE),
        },
        consult_id: {
            "id": consult_id,
            "tools": {"allow": [], "deny": ["*"]},
        },
    }
    owner_control = {
        "effective_tools": list(ordinary_profile["allow"]),
        "revoked_tools": [],
        "kill_switch_active": False,
        "snapshot_id": "snap-r1-int-1",
    }

    def doubled_memory_get(path: str, query: Dict[str, Any], **_kwargs: Any):
        q_text = str(query.get("query") or "")
        return {
            "hits": [
                {
                    "type": "persona",
                    "relevance_score": 2.0,
                    "entry": {
                        "memory_id": "pm-r1-int-1",
                        "persona_id": pid,
                        "relevance_scope": "persona_and_committee",
                        "content": {"summary": f"doubled recall hit for {q_text}", "tags": []},
                    },
                }
            ],
            "retrieval_mode": "hindsight",
        }

    def doubled_capability_get(persona_id_arg: str, *, tenant_id: str, run_purpose: str, snapshot_id: str | None = None):
        return {
            "persona_id": persona_id_arg,
            "tenant_id": tenant_id,
            "run_purpose": run_purpose,
            "status": "allowed",
            "executable": True,
            "access_status": "active",
            "can_mutate_trading_state": False,
            "can_be_assigned": False,
            "can_receive_persona_action": False,
            "snapshot_id": owner_control["snapshot_id"],
            "profile_revision": "ptp-hengyue-r4:aabbccdd",
            "effective_tools": list(owner_control["effective_tools"]),
            "revoked_tools": list(owner_control["revoked_tools"]),
            "kill_switch_active": owner_control["kill_switch_active"],
            "tool_grants": copy.deepcopy(agents[pid]["pantheon_tool_grants"]),
        }

    cfg = BrokerConfig(
        enabled=True,
        token=broker_token,
        state_path=str(state_db),
        market_data_connector_enabled=True,
    )
    broker = PersonaToolBroker(
        cfg,
        agent_lookup=lambda aid: agents.get(aid),
        memory_get=doubled_memory_get,
        capability_get=doubled_capability_get,
    )
    svc_token = "svc-tok-r1-integrated"
    svc_headers = {"X-Pantheon-Service-Token": svc_token}
    monkeypatch.setattr(adapter_main, "_ASSISTANT_SERVICE_TOKEN", svc_token)
    monkeypatch.setattr(adapter_main, "_PERSONA_TOOL_BROKER_CONFIG", cfg)
    monkeypatch.setattr(adapter_main, "_PERSONA_TOOL_BROKER", broker)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(adapter_main.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            code, _ = _http_json("GET", f"{base_url}/livez")
            if code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5.0)
        raise AssertionError("local uvicorn adapter failed to start")

    try:
        # 1. Register daily_cycle + panel_interpretation runs via real owner HTTP route.
        st_daily, daily_body = _http_json(
            "POST",
            f"{base_url}/api/openclaw-adapter/agents/persona-tools/runs",
            headers=svc_headers,
            payload={
                "persona_id": pid,
                "purpose": "daily_cycle",
                "session_user": "daily-int-1",
                "tenant_id": "tenant-dev",
                "snapshot_id": "snap-r1-int-1",
            },
        )
        assert st_daily == 201, daily_body
        parent_run_ref = daily_body["run"]["run_ref"]

        st_panel, _ = _http_json(
            "POST",
            f"{base_url}/api/openclaw-adapter/agents/persona-tools/runs",
            headers=svc_headers,
            payload={
                "persona_id": pid,
                "purpose": "panel_interpretation",
                "session_user": "panel-int-1",
                "tenant_id": "tenant-dev",
            },
        )
        assert st_panel == 201

        # 2. Drive the REAL compiled production TypeScript plugin (`dist/src/index.js`) over real HTTP!
        driver_js = tmp_path / "drive_plugin.mjs"
        driver_js.write_text(
            f"""
import assert from "node:assert/strict";
import {{ createPlugin, PLUGIN_ID, TOOL_RECALL, TOOL_CAPABILITY_SNAPSHOT, TOOL_SPECS }} from {json.dumps(str(plugin_entry))};

const brokerUrl = {json.dumps(f"{base_url}/internal/persona-tools/v1")};
const brokerToken = {json.dumps(broker_token)};
const pid = {json.dumps(pid)};
const childId = {json.dumps(child_id)};
const consultId = {json.dumps(consult_id)};

const instance = createPlugin({{ env: {{}} }});
const hooks = {{}};
let factory;
instance.register({{
  id: PLUGIN_ID,
  version: "1.0.0",
  pluginConfig: {{ brokerUrl, brokerToken }},
  registerTool(f) {{ factory = f; }},
  on(name, handler) {{ hooks[name] = handler; }},
}});
assert.ok(hooks.llm_input && hooks.after_tool_call && hooks.before_tool_call && hooks.subagent_spawned && hooks.subagent_ended);

const dailyCtx = {{ agentId: pid, sessionKey: `agent:${{pid}}:openresponses-user:daily-int-1`, runId: "gw-daily-1" }};
const panelCtx = {{ agentId: pid, sessionKey: `agent:${{pid}}:openresponses-user:panel-int-1`, runId: "gw-panel-1" }};
const consultCtx = {{ agentId: consultId, sessionKey: `agent:${{consultId}}:user:c1`, runId: "gw-consult-1" }};

await hooks.llm_input({{
  runId: dailyCtx.runId,
  tools: TOOL_SPECS.map((s) => ({{ name: s.name, description: s.description, parameters: s.parameters }})),
}}, dailyCtx);

// A. Native OpenClaw 2026.7.1 catalog tool_call + toolId + args/input + real recall execute
assert.equal(await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{ id: "openclaw:pantheon-persona-tools:persona_memory_recall", args: {{ query: "tw momentum" }} }},
  toolCallId: "tc-native-call-1",
}}, dailyCtx), undefined);
assert.equal(await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{ toolId: "openclaw:core:read", input: {{ path: "SOUL.md" }} }},
  toolCallId: "tc-native-call-2",
}}, dailyCtx), undefined);
assert.equal(await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{
    id: "mcp:bundle-mcp:pantheon-market-data-mcp__market_data_get_snapshot",
    args: {{ instruments: ["2330"], purpose: "check" }},
  }},
  toolCallId: "tc-native-call-3",
}}, dailyCtx), undefined);

// Execute real recall through plugin tool after before_tool_call authorization
assert.equal(await hooks.before_tool_call({{
  toolName: TOOL_RECALL,
  params: {{ query: "tw momentum", bank: "own" }},
  toolCallId: "tc-rec-1",
}}, dailyCtx), undefined);
const recallTool = factory({{ agentId: pid, sessionKey: dailyCtx.sessionKey }}).find((t) => t.name === TOOL_RECALL);
const recallRes = await recallTool.execute("tc-rec-1", {{ query: "tw momentum", bank: "own" }});
assert.equal(recallRes.details.count, 1);

// B. Negative controls: unauthorized namespace, ambiguous target, forged nested args, panel & consultation deny-all
const badNs = await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{ id: "openclaw:evil-plugin:persona_memory_recall", args: {{ query: "q" }} }},
  toolCallId: "tc-bad-ns",
}}, dailyCtx);
assert.equal(badNs?.block, true);
assert.match(badNs.blockReason, /unauthorized_tool_namespace/);

const badForged = await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{
    id: "mcp:bundle-mcp:pantheon-market-data-mcp__market_data_get_snapshot",
    args: {{ instruments: ["2330"], tenant_id: "tenant-evil" }},
  }},
  toolCallId: "tc-bad-forged",
}}, dailyCtx);
assert.equal(badForged?.block, true);
assert.match(badForged.blockReason, /forged_identity_parameter/);

await hooks.llm_input({{
  runId: panelCtx.runId,
  tools: [{{ name: TOOL_RECALL, description: "Recall", parameters: TOOL_SPECS[0].parameters }}],
}}, panelCtx);
const panelBlocked = await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{ id: "openclaw:pantheon-persona-tools:persona_memory_recall", args: {{ query: "q" }} }},
  toolCallId: "tc-panel-bad",
}}, panelCtx);
assert.equal(panelBlocked?.block, true);
assert.match(panelBlocked.blockReason, /tool_not_allowed_for_purpose/);

// Consultation agent calling a Pantheon tool directly is blocked by broker (not_a_persona_agent).
const consultBlocked = await hooks.before_tool_call({{
  toolName: TOOL_RECALL,
  params: {{ query: "q" }},
  toolCallId: "tc-consult-bad",
}}, consultCtx);
assert.equal(consultBlocked?.block, true);
assert.match(consultBlocked.blockReason, /not_a_persona_agent/);

// C. Full native child lifecycle: sessions_spawn -> echoed per-call label in subagent_spawned + idempotent after_tool_call -> child readonly call -> subagent_ended -> replay
const spMainRes = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{
    agentId: childId,
    caseRef: "case:rt-int-77",
    ticketId: "rt-int-77",
    label: "breadth-check",
    task: "Verify 20-day breadth baseline",
    allowedTools: ["persona_capability_snapshot", "tool_call"],
    maxCalls: 3,
    deadlineSeconds: 180,
  }},
  toolCallId: "tc-spawn-int-1",
}}, dailyCtx);
assert.equal(spMainRes?.block, undefined);
assert.match(String(spMainRes?.params?.label ?? ""), /^breadth-check \\[pantheon_spawn:ptsp-[0-9a-f]{{16}}\\]$/);

const realChildRunId = "subrun-int-real-77";
const realChildSk = `agent:${{childId}}:subagent:uuid-int-77`;
await hooks.subagent_spawned(
  {{ runId: realChildRunId, childSessionKey: realChildSk, agentId: childId, mode: "run", label: spMainRes.params.label }},
  {{ runId: realChildRunId, childSessionKey: realChildSk, requesterSessionKey: dailyCtx.sessionKey }},
);
// Duplicate subagent_spawned replay + subsequent after_tool_call(status=accepted) are idempotent
await hooks.subagent_spawned(
  {{ runId: realChildRunId, childSessionKey: realChildSk, agentId: childId, mode: "run", label: spMainRes.params.label }},
  {{ runId: realChildRunId, childSessionKey: realChildSk, requesterSessionKey: dailyCtx.sessionKey }},
);
await hooks.after_tool_call(
  {{
    toolName: "sessions_spawn",
    params: spMainRes.params,
    toolCallId: "tc-spawn-int-1",
    result: {{ details: {{ status: "accepted", runId: realChildRunId, childSessionKey: realChildSk, mode: "run" }} }},
  }},
  {{ agentId: pid, sessionKey: dailyCtx.sessionKey, runId: dailyCtx.runId, toolCallId: "tc-spawn-int-1" }},
);

// Child executes allowed readonly catalog tool_call, while read / tool_search / nested spawn are blocked
const childCtx = {{ agentId: childId, sessionKey: realChildSk, runId: realChildRunId }};
assert.equal(await hooks.before_tool_call({{
  toolName: "tool_call",
  params: {{ id: "openclaw:pantheon-persona-tools:persona_capability_snapshot", args: {{}} }},
  toolCallId: "tc-ch-cap-1",
}}, childCtx), undefined);
const childReadDeny = await hooks.before_tool_call({{
  toolName: "read",
  params: {{ path: "SOUL.md" }},
  toolCallId: "tc-ch-read-deny",
}}, childCtx);
assert.equal(childReadDeny?.block, true);
const childSearchDeny = await hooks.before_tool_call({{
  toolName: "tool_search",
  params: {{ query: "x" }},
  toolCallId: "tc-ch-search-deny",
}}, childCtx);
assert.equal(childSearchDeny?.block, true);
const childNestedSpawnDeny = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId }},
  toolCallId: "tc-ch-spawn-deny",
}}, childCtx);
assert.equal(childNestedSpawnDeny?.block, true);

// Child completes -> subagent_ended + duplicate replay
await hooks.subagent_ended(
  {{ targetSessionKey: realChildSk, targetKind: "subagent", runId: realChildRunId, outcome: "ok", reason: "subagent-complete", endedAt: 1765500999000 }},
  {{ runId: realChildRunId, childSessionKey: realChildSk, requesterSessionKey: dailyCtx.sessionKey }},
);
await hooks.subagent_ended(
  {{ targetSessionKey: realChildSk, targetKind: "subagent", runId: realChildRunId, outcome: "ok", reason: "subagent-complete", endedAt: 1765500999000 }},
  {{ runId: realChildRunId, childSessionKey: realChildSk, requesterSessionKey: dailyCtx.sessionKey }},
);

// Unrelated / forged subagent_spawned & subagent_ended fail closed silently without affecting valid sessions
await hooks.subagent_spawned(
  {{ runId: "forged-run-999", childSessionKey: `agent:${{childId}}:subagent:forged`, agentId: childId }},
  {{ runId: "forged-run-999", childSessionKey: `agent:${{childId}}:subagent:forged`, requesterSessionKey: "agent:persona-other:openresponses-user:s9" }},
);
await hooks.subagent_ended(
  {{ targetSessionKey: `agent:${{childId}}:subagent:forged`, runId: "forged-run-999", outcome: "ok" }},
  {{ runId: "forged-run-999", childSessionKey: `agent:${{childId}}:subagent:forged`, requesterSessionKey: "agent:persona-other:openresponses-user:s9" }},
);

console.log(JSON.stringify({{ ok: true, realChildRunId, realChildSk }}));
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["node", str(driver_js)],
            cwd=PLUGIN_DIR,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"node driver failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        driver_out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert driver_out["ok"] is True

        # 3. Verify unauthenticated /child-announce fails closed (401), Consultation deny-all on /authorize fails (403),
        #    and unrelated /child-announce fails closed (404).
        st_consult_tc, consult_tc_body = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/authorize",
            headers={"Authorization": f"Bearer {broker_token}"},
            payload={
                "tool": "tool_call",
                "agent_id": consult_id,
                "run_id": "gw-consult-1",
                "session_key": f"agent:{consult_id}:user:c1",
                "params": {"id": "openclaw:core:read", "args": {"path": "SOUL.md"}},
            },
        )
        assert st_consult_tc == 403 and consult_tc_body["reason"] == "not_a_persona_agent"
        st_unauth, _ = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/child-announce",
            payload={
                "event_type": "subagent_spawned",
                "child_run_id": "x",
                "child_session_key": f"agent:{child_id}:subagent:x",
                "requester_session_key": f"agent:{pid}:openresponses-user:daily-int-1",
                "child_agent_id": child_id,
            },
        )
        assert st_unauth == 401
        st_unrel, unrel_body = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/child-announce",
            headers={"Authorization": f"Bearer {broker_token}"},
            payload={
                "event_type": "subagent_ended",
                "child_run_id": "forged-run-999",
                "child_session_key": f"agent:{child_id}:subagent:forged",
                "requester_session_key": "agent:persona-other:openresponses-user:s9",
                "outcome": "ok",
            },
        )
        assert st_unrel == 404 and unrel_body["reason"] == "child_delegation_not_found"

        # 4. Parent readback through existing owner HTTP routes (/delegations/recover & /runs/{run_ref}).
        qs = urllib.parse.urlencode({"tenant_id": "tenant-dev", "persona_id": pid, "case_ref": "case:rt-int-77"})
        st_rec, rec_body = _http_json(
            "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/delegations/recover?{qs}", headers=svc_headers
        )
        assert st_rec == 200, rec_body
        deleg = rec_body["delegations"]
        assert deleg["pending"] == []
        assert len(deleg["completed_once"]) == 1
        completed = deleg["completed_once"][0]
        assert completed["child_run_id"] == "subrun-int-real-77"
        assert completed["child_session_key"] == f"agent:{child_id}:subagent:uuid-int-77"
        assert completed["requester_session_key"] == f"agent:{pid}:openresponses-user:daily-int-1"
        assert completed["ticket_id"] == "rt-int-77"
        assert completed["reservation_id"] == "tc-spawn-int-1"
        assert completed["announce"]["untrusted_child_output"] is True
        assert completed["announce"]["can_close_research_work"] is False

        # Cross-tenant recovery returns empty; empty tenant_id fails closed (422).
        qs_cross = urllib.parse.urlencode({"tenant_id": "tenant-other", "persona_id": pid, "case_ref": "case:rt-int-77"})
        st_cross, cross_body = _http_json(
            "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/delegations/recover?{qs_cross}", headers=svc_headers
        )
        assert st_cross == 200 and cross_body["delegations"]["completed_once"] == []
        qs_empty = urllib.parse.urlencode({"tenant_id": "", "persona_id": pid, "case_ref": "case:rt-int-77"})
        st_empty, _ = _http_json(
            "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/delegations/recover?{qs_empty}", headers=svc_headers
        )
        assert st_empty == 422

        # Run record readback sees the executed recall call.
        st_run, run_body = _http_json(
            "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/runs/{parent_run_ref}", headers=svc_headers
        )
        assert st_run == 200
        assert any(c["tool"] == "persona_memory_recall" and c["outcome"] == "ok" for c in run_body["record"]["calls"])

        # 5. Verify SQLite child_delegations has EXACTLY 2 rows (1 delegation updated in-place + 1 announce; 0 duplicates).
        conn = sqlite3.connect(str(state_db))
        try:
            rows = conn.execute("SELECT kind, child_run_id, length(payload) FROM child_delegations ORDER BY id").fetchall()
        finally:
            conn.close()
        assert [(r[0], r[1]) for r in rows] == [
            ("_child_delegation", "subrun-int-real-77"),
            ("_child_announce", "subrun-int-real-77"),
        ]
        assert all(r[2] < 2048 for r in rows)

        # 6. Revocation / kill-switch after spawn quarantines native subagent_ended via real HTTP.
        st_sp2, sp2_body = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/authorize",
            headers={"Authorization": f"Bearer {broker_token}"},
            payload={
                "tool": "sessions_spawn",
                "agent_id": pid,
                "run_id": "gw-daily-1",
                "session_key": f"agent:{pid}:openresponses-user:daily-int-1",
                "tool_call_id": "tc-spawn-int-2",
                "params": {"agentId": child_id, "caseRef": "case:rt-int-quar", "ticketId": "rt-int-quar"},
            },
        )
        assert st_sp2 == 200 and sp2_body["allowed"] is True
        st_corr2, _ = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/child-announce",
            headers={"Authorization": f"Bearer {broker_token}"},
            payload={
                "event_type": "subagent_spawned",
                "child_run_id": "subrun-int-quar-2",
                "child_session_key": f"agent:{child_id}:subagent:uuid-quar-2",
                "requester_session_key": f"agent:{pid}:openresponses-user:daily-int-1",
                "child_agent_id": child_id,
                "label": sp2_body["spawn_label"],
            },
        )
        assert st_corr2 == 200
        owner_control["kill_switch_active"] = True
        st_end2, end2_body = _http_json(
            "POST",
            f"{base_url}/internal/persona-tools/v1/child-announce",
            headers={"Authorization": f"Bearer {broker_token}"},
            payload={
                "event_type": "subagent_ended",
                "child_run_id": "subrun-int-quar-2",
                "child_session_key": f"agent:{child_id}:subagent:uuid-quar-2",
                "requester_session_key": f"agent:{pid}:openresponses-user:daily-int-1",
                "outcome": "ok",
            },
        )
        assert st_end2 == 200 and end2_body["announce"]["status"] == "revoked_quarantined"
        assert end2_body["announce"]["deliverable_to_persona"] is False
        qs_quar = urllib.parse.urlencode({"tenant_id": "tenant-dev", "persona_id": pid, "case_ref": "case:rt-int-quar"})
        st_rq, rq_body = _http_json(
            "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/delegations/recover?{qs_quar}", headers=svc_headers
        )
        assert st_rq == 200 and rq_body["delegations"]["completed_once"] == []
        assert len(rq_body["delegations"]["quarantined"]) == 1

        # 7. Compiled plugin + real adapter regression for AC3:
        #    (a) failed spawn A (after_tool_call error) releases concurrency slot;
        #    (b) failed spawn U (no subagent_spawned, no after_tool_call) + spawn V: label-less subagent_spawned fails closed (never attaches to U),
        #        while V's after_tool_call binds strictly to V;
        #    (c) two concurrent sibling spawns X and Y with REVERSED subagent_spawned order (Y before X) attach strictly to their own cases.
        owner_control["kill_switch_active"] = False
        st_daily2, _ = _http_json(
            "POST",
            f"{base_url}/api/openclaw-adapter/agents/persona-tools/runs",
            headers=svc_headers,
            payload={
                "persona_id": pid,
                "purpose": "daily_cycle",
                "session_user": "daily-int-order-2",
                "tenant_id": "tenant-dev",
                "snapshot_id": "snap-r1-int-1",
            },
        )
        assert st_daily2 == 201
        driver_order_js = tmp_path / "drive_plugin_order.mjs"
        driver_order_js.write_text(
            f"""
import assert from "node:assert/strict";
import {{ createPlugin, PLUGIN_ID, TOOL_SPECS }} from {json.dumps(str(plugin_entry))};

const brokerUrl = {json.dumps(f"{base_url}/internal/persona-tools/v1")};
const brokerToken = {json.dumps(broker_token)};
const pid = {json.dumps(pid)};
const childId = {json.dumps(child_id)};

const instance = createPlugin({{ env: {{}} }});
const hooks = {{}};
instance.register({{
  id: PLUGIN_ID,
  version: "1.0.0",
  pluginConfig: {{ brokerUrl, brokerToken }},
  registerTool() {{}},
  on(name, handler) {{ hooks[name] = handler; }},
}});

const ctx = {{ agentId: pid, sessionKey: `agent:${{pid}}:openresponses-user:daily-int-order-2`, runId: "gw-daily-order-2" }};
await hooks.llm_input({{
  runId: ctx.runId,
  tools: TOOL_SPECS.map((s) => ({{ name: s.name, description: s.description, parameters: s.parameters }})),
}}, ctx);

// (a) Failed spawn F released by after_tool_call error frees its concurrency slot.
const spF = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId, caseRef: "case:failed-released", ticketId: "rt-failed-rel", label: "fail-rel" }},
  toolCallId: "tc-ord-fail-rel",
}}, ctx);
assert.equal(spF?.block, undefined);
await hooks.after_tool_call(
  {{
    toolName: "sessions_spawn",
    params: spF.params,
    toolCallId: "tc-ord-fail-rel",
    result: {{ details: {{ status: "error", error: "model timeout during spawn" }} }},
  }},
  {{ agentId: pid, sessionKey: ctx.sessionKey, runId: ctx.runId, toolCallId: "tc-ord-fail-rel" }},
);

// (b) Two concurrent spawns X and Y (proving F's slot was released under cap-2!) with REVERSED subagent_spawned order (Y before X).
const spX = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId, caseRef: "case:conc-X", ticketId: "rt-conc-X", label: "slice-X" }},
  toolCallId: "tc-ord-X",
}}, ctx);
const spY = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId, caseRef: "case:conc-Y", ticketId: "rt-conc-Y", label: "slice-Y" }},
  toolCallId: "tc-ord-Y",
}}, ctx);
assert.equal(spX?.block, undefined);
assert.equal(spY?.block, undefined);

const runY = "subrun-ord-Y";
const skY = `agent:${{childId}}:subagent:uuid-ord-Y`;
const runX = "subrun-ord-X";
const skX = `agent:${{childId}}:subagent:uuid-ord-X`;

// Y arrives FIRST, then X arrives SECOND.
await hooks.subagent_spawned(
  {{ runId: runY, childSessionKey: skY, agentId: childId, mode: "run", label: spY.params.label }},
  {{ runId: runY, childSessionKey: skY, requesterSessionKey: ctx.sessionKey }},
);
await hooks.subagent_spawned(
  {{ runId: runX, childSessionKey: skX, agentId: childId, mode: "run", label: spX.params.label }},
  {{ runId: runX, childSessionKey: skX, requesterSessionKey: ctx.sessionKey }},
);
await hooks.subagent_ended(
  {{ targetSessionKey: skY, runId: runY, outcome: "ok", reason: "subagent-complete" }},
  {{ runId: runY, childSessionKey: skY, requesterSessionKey: ctx.sessionKey }},
);
await hooks.subagent_ended(
  {{ targetSessionKey: skX, runId: runX, outcome: "ok", reason: "subagent-complete" }},
  {{ runId: runX, childSessionKey: skX, requesterSessionKey: ctx.sessionKey }},
);

// (c) Failed spawn U (no subagent_spawned AND no after_tool_call) followed by spawn V:
//     label-less subagent_spawned for V MUST fail closed (never cross-attribute to U),
//     and V's after_tool_call binds strictly to V!
const spU = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId, caseRef: "case:failed-unreleased-U", ticketId: "rt-failed-U" }},
  toolCallId: "tc-ord-U",
}}, ctx);
const spV = await hooks.before_tool_call({{
  toolName: "sessions_spawn",
  params: {{ agentId: childId, caseRef: "case:ok-after-U-V", ticketId: "rt-ok-V" }},
  toolCallId: "tc-ord-V",
}}, ctx);
assert.equal(spU?.block, undefined);
assert.equal(spV?.block, undefined);

const runV = "subrun-ord-V";
const skV = `agent:${{childId}}:subagent:uuid-ord-V`;
// Label-less subagent_spawned -> refused (409 ambiguous), touches neither U nor V!
await hooks.subagent_spawned(
  {{ runId: runV, childSessionKey: skV, agentId: childId, mode: "run" }},
  {{ runId: runV, childSessionKey: skV, requesterSessionKey: ctx.sessionKey }},
);
// after_tool_call for V carries exact toolCallId + result runId/childSessionKey -> binds ONLY V!
await hooks.after_tool_call(
  {{
    toolName: "sessions_spawn",
    params: spV.params,
    toolCallId: "tc-ord-V",
    result: {{ details: {{ status: "accepted", runId: runV, childSessionKey: skV, mode: "run" }} }},
  }},
  {{ agentId: pid, sessionKey: ctx.sessionKey, runId: ctx.runId, toolCallId: "tc-ord-V" }},
);
await hooks.subagent_ended(
  {{ targetSessionKey: skV, runId: runV, outcome: "ok", reason: "subagent-complete" }},
  {{ runId: runV, childSessionKey: skV, requesterSessionKey: ctx.sessionKey }},
);
console.log(JSON.stringify({{ ok: true }}));
""",
            encoding="utf-8",
        )
        proc_ord = subprocess.run(
            ["node", str(driver_order_js)],
            cwd=PLUGIN_DIR,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_ord.returncode == 0, f"node order driver failed:\nSTDOUT:\n{proc_ord.stdout}\nSTDERR:\n{proc_ord.stderr}"

        def _recover(case_ref_val: str) -> Dict[str, Any]:
            q = urllib.parse.urlencode({"tenant_id": "tenant-dev", "persona_id": pid, "case_ref": case_ref_val})
            code, body = _http_json(
                "GET", f"{base_url}/api/openclaw-adapter/agents/persona-tools/delegations/recover?{q}", headers=svc_headers
            )
            assert code == 200, body
            return body["delegations"]

        rec_f = _recover("case:failed-released")
        assert rec_f["pending"] == [] and rec_f["completed_once"] == [] and len(rec_f["failed"]) == 1

        rec_x = _recover("case:conc-X")
        rec_y = _recover("case:conc-Y")
        assert rec_x["pending"] == [] and len(rec_x["completed_once"]) == 1
        assert rec_x["completed_once"][0]["child_run_id"] == "subrun-ord-X"
        assert rec_x["completed_once"][0]["ticket_id"] == "rt-conc-X"
        assert rec_y["pending"] == [] and len(rec_y["completed_once"]) == 1
        assert rec_y["completed_once"][0]["child_run_id"] == "subrun-ord-Y"
        assert rec_y["completed_once"][0]["ticket_id"] == "rt-conc-Y"

        rec_u = _recover("case:failed-unreleased-U")
        rec_v = _recover("case:ok-after-U-V")
        assert rec_u["completed_once"] == [] and len(rec_u["pending"]) == 1
        assert rec_v["pending"] == [] and len(rec_v["completed_once"]) == 1
        assert rec_v["completed_once"][0]["child_run_id"] == "subrun-ord-V"
        assert rec_v["completed_once"][0]["ticket_id"] == "rt-ok-V"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
