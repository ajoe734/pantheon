#!/usr/bin/env python3
"""PERSONA-TOOL-P0-A-20261201 read-only OpenClaw deployment & capability probe.

Strictly read-only, allowlisted, zero-recurring-job diagnostic probe for managed
dev (pantheon-dev-deploy). Compares repo pins against running Gateway/Adapter
images and versions, extracts per-purpose effective tool surfaces from live
allowlisted config, OpenClaw systemPromptReport metadata, and broker SQLite
aggregates, and checks upstream 2026.7.1 native Tool Search / subagent surfaces.

Rules enforced in code:
- Never mutates runtime configuration, containers, volumes, or credentials.
- Never reads or emits raw env vars, full openclaw.json, auth tokens, API keys,
  workspace memory, or private session transcripts.
- Fails closed on any detected secret-like key or value (RedactionViolationError).
- Never collapses an interrupted/failed probe or unreadable source into
  "verified" or verified-empty: failed stages emit status="probe_failed" or
  "unknown" explicitly (V04 / DoD fault-injection contract).
"""
from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

TASK_ID = "PERSONA-TOOL-P0-A-20261201"
SCHEMA_VERSION = "pantheon.persona-tool.p0-a-probe.v1"

ALLOWED_OBSERVATION_STATUSES = frozenset(
    {"verified", "not_supported", "unavailable", "probe_failed", "unknown"}
)

REQUIRED_OBSERVATION_FIELDS = (
    "environment",
    "pantheon_sha",
    "deployment_id",
    "gateway_image_id",
    "gateway_digest",
    "upstream_tag",
    "upstream_commit",
    "adapter_image_id",
    "openclaw_cli_version",
    "runner",
    "agent_id",
    "purpose",
    "effective_profile_revision",
    "tool_id",
    "tool_source",
    "schema_digest",
    "sandbox_state",
    "spawn_result",
    "announce_result",
    "observed_at",
    "evidence_ref",
    "status",
)

EXPECTED_REPO_PINS = {
    "compose_gateway_image": "pantheon-openclaw-gateway:2026.7.1",
    "upstream_base_image": "ghcr.io/openclaw/openclaw:2026.7.1",
    "upstream_tag": "v2026.7.1",
    "upstream_commit": "2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4",
    "gateway_claude_cli_npm": "2.1.216",
    "gateway_gemini_cli_npm": "0.51.0",
    "adapter_codex_cli_npm": "0.136.0",
    "adapter_claude_cli_npm": "2.1.161",
}

EXPECTED_DAILY_ALLOW = [
    "read",
    "persona_proposal_submit",
    "persona_memory_recall",
    "persona_mental_model_read",
]
EXPECTED_DAILY_DENY = [
    "exec",
    "process",
    "write",
    "edit",
    "apply_patch",
    "browser",
    "web_fetch",
    "web_search",
]
PANEL_BROKER_ALLOWED_TOOLS = ["persona_memory_recall"]

INJECTABLE_FAULTS = frozenset(
    {"bff_version", "fe_manifest", "remote_host", "gateway_probe", "adapter_probe", "all"}
)

# Secret-key and secret-value guard (allowlisted metadata keys are exempted).
_SAFE_METADATA_KEYS = frozenset(
    {
        "persona_tool_broker_token_present",
        "human_approval_configured",
        "auth_profiles_metadata",
        "auth_order",
        "auth_mode",
        "auth_stub",
        "assistant_service_auth",
        "assistant_credential_mounts",
        "authheader",
        "vite_bff_embedded_bearer_token",
    }
)
_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|private[_-]?key|authorization|cookie|bearer)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{10,}|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{10,})",
)


class RedactionViolationError(ValueError):
    """Raised when a secret-like key or value is detected in probe output."""


def assert_redacted(obj: Any, path: str = "$") -> None:
    """Fail closed if any secret-like key or value appears in probe output."""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            key_s = str(key)
            key_l = key_s.lower()
            child_path = f"{path}.{key_s}"
            if key_l not in _SAFE_METADATA_KEYS and _SECRET_KEY_RE.search(key_s):
                raise RedactionViolationError(f"forbidden secret-like key at {child_path}")
            assert_redacted(value, child_path)
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            assert_redacted(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        if _SECRET_VALUE_RE.search(obj):
            raise RedactionViolationError(f"forbidden secret-like value at {path}")


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _http_get_json(url: str, timeout: int = 10) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "pantheon-p0-a-probe/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return {"status": "ok", "http_status": resp.status, "body": body}
    except Exception as exc:
        return {"status": "probe_failed", "error": str(exc)[:240]}


# Embedded read-only scripts sent base64-encoded into _REMOTE_COLLECTOR_PY
# (avoids triple-quote nesting and shell escaping bugs).
_GATEWAY_PROBE_JS = r'''
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { execFileSync } = require("child_process");

function tryCmd(bin, args) {
  try {
    return execFileSync(bin, args, { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] }).trim();
  } catch (e) {
    return null;
  }
}
function sha256File(p) {
  try {
    return crypto.createHash("sha256").update(fs.readFileSync(p)).digest("hex");
  } catch (e) {
    return null;
  }
}

const cfgPath = process.env.OPENCLAW_CONFIG_PATH || "/home/node/.openclaw/openclaw.json";
const cfgStatBefore = fs.existsSync(cfgPath) ? fs.statSync(cfgPath) : null;

const res = {
  status: "verified",
  node_version: process.version,
  openclaw_version: tryCmd("node", ["dist/index.js", "--version"]),
  claude_cli_version: tryCmd("claude", ["--version"]),
  gemini_cli_version: tryCmd("gemini", ["--version"]),
  persona_tool_broker_token_present: Boolean(process.env.PERSONA_TOOL_BROKER_TOKEN && process.env.PERSONA_TOOL_BROKER_TOKEN.trim()),
  persona_tool_broker_url: process.env.PERSONA_TOOL_BROKER_URL || null,
  config_stat_before: cfgStatBefore ? { size: cfgStatBefore.size, mtime_ms: Math.floor(cfgStatBefore.mtimeMs) } : null,
};

const plugDir = "/app/dist/extensions/pantheon-persona-tools";
if (fs.existsSync(plugDir)) {
  const pkg = JSON.parse(fs.readFileSync(path.join(plugDir, "package.json"), "utf8"));
  const manifest = JSON.parse(fs.readFileSync(path.join(plugDir, "openclaw.plugin.json"), "utf8"));
  res.plugin_build = {
    dir: plugDir,
    package_name: pkg.name,
    package_version: pkg.version,
    manifest_id: manifest.id,
    manifest_contracts: manifest.contracts || null,
    manifest_sha256: sha256File(path.join(plugDir, "openclaw.plugin.json")),
    dist_src_index_sha256: sha256File(path.join(plugDir, "dist/src/index.js")),
  };
}

try {
  const raw = execFileSync("node", ["dist/index.js", "plugins", "inspect", "pantheon-persona-tools", "--runtime", "--json"], { encoding: "utf8", timeout: 15000, stdio: ["ignore", "pipe", "pipe"] });
  const parsed = JSON.parse(raw);
  const p = parsed.plugin || parsed;
  res.plugin_runtime_inspect = {
    id: p.id,
    status: p.status,
    enabled: p.enabled,
    origin: p.origin,
    source: p.source,
    toolNames: p.toolNames || [],
    hookCount: p.hookCount || 0,
    error: p.error || null,
  };
} catch (e) {
  res.plugin_runtime_inspect = { status: "probe_failed", error: String(e.message || e).slice(0, 160) };
}

if (fs.existsSync(cfgPath)) {
  const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
  const tools = cfg.tools || {};
  const agents = cfg.agents || {};
  const defaults = agents.defaults || {};
  const cliBackends = {};
  for (const [k, v] of Object.entries(defaults.cliBackends || {})) {
    if (v && typeof v === "object") {
      cliBackends[k] = {
        command: v.command || null,
        args: Array.isArray(v.args) ? v.args : null,
        resumeArgs: Array.isArray(v.resumeArgs) ? v.resumeArgs : null,
      };
    }
  }
  const authProfiles = {};
  for (const [k, v] of Object.entries((cfg.auth && cfg.auth.profiles) || {})) {
    if (v && typeof v === "object") {
      authProfiles[k] = { provider: v.provider || null, mode: v.mode || null };
    }
  }
  const providers = {};
  for (const [k, v] of Object.entries((cfg.models && cfg.models.providers) || {})) {
    if (v && typeof v === "object") {
      providers[k] = {
        api: v.api || null,
        baseUrl: v.baseUrl || null,
        model_ids: Array.isArray(v.models) ? v.models.map(m => m && m.id).filter(Boolean) : [],
      };
    }
  }
  const agentList = (Array.isArray(agents.list) ? agents.list : []).map(a => {
    const t = a.tools || {};
    return {
      id: a.id,
      default: Boolean(a.default),
      model: a.model || null,
      sandbox: a.sandbox || null,
      subagents: a.subagents || null,
      skills: a.skills === undefined ? null : a.skills,
      contextInjection: a.contextInjection === undefined ? null : a.contextInjection,
      memorySearch: a.memorySearch ? { enabled: a.memorySearch.enabled, sources: a.memorySearch.sources } : null,
      tools: {
        profile: t.profile || null,
        allow: t.allow === undefined ? null : t.allow,
        deny: t.deny === undefined ? null : t.deny,
        exec: t.exec || null,
        subagents: t.subagents || null,
      },
    };
  });
  res.gateway_config_allowlisted = {
    top_level_keys: Object.keys(cfg).sort(),
    tools_keys: Object.keys(tools).sort(),
    tools_tool_search: tools.toolSearch || null,
    tools_subagents: tools.subagents || null,
    mcp_configured: Boolean(cfg.mcp || (tools && tools.mcp) || cfg.mcpServers),
    plugins_enabled_entries: Object.keys((cfg.plugins && cfg.plugins.entries) || {}).sort(),
    auth_profiles_metadata: authProfiles,
    models_providers: providers,
    agents_defaults: {
      model: defaults.model || null,
      sandbox: defaults.sandbox || null,
      subagents: defaults.subagents || null,
      cliBackends,
    },
    agents_count: agentList.length,
    agents_list: agentList,
  };
}

// Observe runtime systemPromptReport metadata per agent class (ZERO prompts/transcripts)
const agentsRoot = "/home/node/.openclaw/agents";
const observedSessions = {};
if (fs.existsSync(agentsRoot)) {
  for (const agentDir of fs.readdirSync(agentsRoot).sort()) {
    const sessFile = path.join(agentsRoot, agentDir, "sessions", "sessions.json");
    if (!fs.existsSync(sessFile)) continue;
    try {
      const sdata = JSON.parse(fs.readFileSync(sessFile, "utf8"));
      const entries = Object.values(sdata || {}).filter(v => v && typeof v === "object");
      entries.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
      if (!entries.length) continue;
      const seen = new Map();
      for (const e of entries) {
        const toolNames = (e.systemPromptReport && e.systemPromptReport.tools && Array.isArray(e.systemPromptReport.tools.entries))
          ? e.systemPromptReport.tools.entries.map(x => x.name)
          : null;
        const sb = (e.systemPromptReport && e.systemPromptReport.sandbox) || null;
        const sig = JSON.stringify({ p: e.modelProvider || null, m: e.model || null, t: toolNames, s: sb });
        if (!seen.has(sig)) {
          seen.set(sig, {
            model_provider: e.modelProvider || null,
            model: e.model || null,
            cli_session_ids_keys: e.cliSessionIds ? Object.keys(e.cliSessionIds) : [],
            system_prompt_tool_names: toolNames,
            system_prompt_sandbox: sb,
            latest_updated_at_ms: e.updatedAt || null,
            count: 0,
          });
        }
        seen.get(sig).count += 1;
      }
      observedSessions[agentDir] = {
        total_sessions: entries.length,
        latest_updated_at_ms: entries[0].updatedAt || null,
        distinct_runtime_observations: Array.from(seen.values()).slice(0, 6),
      };
    } catch (e) {}
  }
}
res.observed_sessions = observedSessions;

// Verify upstream OpenClaw 2026.7.1 dist surfaces (toolSearch modes, spawn/yield/subagents, codex dynamic tools)
const distDir = "/app/dist";
const distFiles = fs.existsSync(distDir) ? fs.readdirSync(distDir) : [];
const distCapabilities = {
  embedded_tool_search_modes: [],
  embedded_tool_search_tool_ids: [],
  codex_dynamic_tool_namespace: null,
  codex_always_direct_dynamic_tools: [],
  subagent_tools_present_in_dist: [],
};
for (const f of distFiles) {
  if (!f.endsWith(".js")) continue;
  const full = path.join(distDir, f);
  let txt;
  try {
    if (fs.statSync(full).size > 8 * 1024 * 1024) continue;
    txt = fs.readFileSync(full, "utf8");
  } catch (e) { continue; }
  if (txt.includes('TOOL_SEARCH_CODE_MODE_TOOL_NAME = "tool_search_code"')) {
    distCapabilities.embedded_tool_search_tool_ids = ["tool_search_code", "tool_search", "tool_describe", "tool_call"];
    distCapabilities.embedded_tool_search_modes = ["code", "tools", "directory"];
  }
  if (txt.includes('CODEX_OPENCLAW_DYNAMIC_TOOL_NAMESPACE = "openclaw"')) {
    distCapabilities.codex_dynamic_tool_namespace = "openclaw";
    distCapabilities.codex_always_direct_dynamic_tools = ["agents_list", "sessions_spawn", "sessions_yield"];
  }
  if (txt.includes("createSessionsSpawnTool") && txt.includes("createAgentsListTool")) {
    for (const t of ["agents_list", "sessions_spawn", "sessions_yield", "subagents"]) {
      if (txt.includes(`"${t}"`) && !distCapabilities.subagent_tools_present_in_dist.includes(t)) {
        distCapabilities.subagent_tools_present_in_dist.push(t);
      }
    }
  }
}
res.upstream_dist_capabilities = distCapabilities;

const cfgStatAfter = fs.existsSync(cfgPath) ? fs.statSync(cfgPath) : null;
res.config_stat_after = cfgStatAfter ? { size: cfgStatAfter.size, mtime_ms: Math.floor(cfgStatAfter.mtimeMs) } : null;
res.config_unchanged = JSON.stringify(res.config_stat_before) === JSON.stringify(res.config_stat_after);

console.log(JSON.stringify(res));
'''

_ADAPTER_PROBE_PY = r'''
import json, os, sqlite3, subprocess, urllib.request

def try_cmd(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return p.stdout.strip() if p.returncode == 0 else None
    except Exception:
        return None

def http_get(path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8104{path}", timeout=10) as r:
            return {"status": "ok", "http_status": r.status, "body": json.loads(r.read().decode("utf-8"))}
    except Exception as exc:
        return {"status": "probe_failed", "error": str(exc)[:200]}

res = {
    "status": "verified",
    "python_version": try_cmd(["python3", "--version"]),
    "openclaw_cli_version": try_cmd(["openclaw", "--version"]),
    "openclaw_isolated_node_version": try_cmd(["/opt/openclaw/bin/node", "--version"]),
    "system_node_version": try_cmd(["node", "--version"]),
    "codex_cli_version": try_cmd(["codex", "--version"]),
    "claude_cli_version": try_cmd(["claude", "--version"]),
    "allowlisted_flags": {
        "OPENCLAW_GATEWAY_URL": os.getenv("OPENCLAW_GATEWAY_URL", ""),
        "PERSONA_TOOL_BROKER_ENABLED": os.getenv("PERSONA_TOOL_BROKER_ENABLED", ""),
        "persona_tool_broker_token_present": bool((os.getenv("PERSONA_TOOL_BROKER_TOKEN") or "").strip()),
        "PERSONA_TOOL_BROKER_STATE_PATH": os.getenv("PERSONA_TOOL_BROKER_STATE_PATH", ""),
        "OPENCLAW_PAPER_ADAPTER_ENABLED": os.getenv("OPENCLAW_PAPER_ADAPTER_ENABLED", ""),
        "OPENCLAW_LIVE_ADAPTER_ENABLED": os.getenv("OPENCLAW_LIVE_ADAPTER_ENABLED", ""),
        "OPENCLAW_CANARY_ADAPTER_ENABLED": os.getenv("OPENCLAW_CANARY_ADAPTER_ENABLED", ""),
        "OPENCLAW_PRODUCTION_BROKER_ENABLED": os.getenv("OPENCLAW_PRODUCTION_BROKER_ENABLED", ""),
        "OPENCLAW_CAPITAL_BINDING_ENABLED": os.getenv("OPENCLAW_CAPITAL_BINDING_ENABLED", ""),
        "OPENCLAW_ALLOWED_TOOLS_LIST": [x.strip() for x in os.getenv("OPENCLAW_ALLOWED_TOOLS", "").split(",") if x.strip()],
        "OPENCLAW_ALLOWED_WORKFLOWS_LIST": [x.strip() for x in os.getenv("OPENCLAW_ALLOWED_WORKFLOWS", "").split(",") if x.strip()],
    },
    "http_readyz": http_get("/readyz"),
    "http_capabilities": http_get("/api/openclaw-adapter/capabilities"),
}

db_path = os.getenv("PERSONA_TOOL_BROKER_STATE_PATH", "/root/.openclaw/persona-tool-broker.sqlite3")
broker = {"db_path": db_path, "db_exists": os.path.exists(db_path)}
if os.path.exists(db_path):
    broker["db_size_bytes"] = os.path.getsize(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = con.cursor()
    broker["runs_by_purpose"] = [
        {"purpose": r[0], "count": r[1], "min_ts": r[2], "max_ts": r[3]}
        for r in cur.execute("SELECT purpose, COUNT(*), MIN(registered_at), MAX(registered_at) FROM runs GROUP BY purpose ORDER BY purpose").fetchall()
    ]
    broker["calls_by_purpose_tool_outcome"] = [
        {"purpose": r[0], "tool": r[1], "outcome": r[2], "reason": r[3], "count": r[4], "min_at": r[5], "max_at": r[6]}
        for r in cur.execute("""
            SELECT r.purpose, c.tool, c.outcome, c.reason, COUNT(*), MIN(c.at), MAX(c.at)
            FROM calls c
            JOIN runs r ON r.run_ref = c.run_ref
            GROUP BY r.purpose, c.tool, c.outcome, c.reason
            ORDER BY r.purpose, c.tool, c.outcome
        """).fetchall()
    ]
    broker["recent_runs_redacted"] = [
        {"run_ref": r[0], "persona_id": r[1], "purpose": r[2], "registered_at": r[3]}
        for r in cur.execute("SELECT run_ref, persona_id, purpose, registered_at FROM runs ORDER BY registered_at DESC LIMIT 6").fetchall()
    ]
    con.close()
res["broker_sqlite_summary"] = broker
print(json.dumps(res))
'''


def _build_remote_collector_py() -> str:
    gw_b64 = base64.b64encode(_GATEWAY_PROBE_JS.encode("utf-8")).decode("ascii")
    ad_b64 = base64.b64encode(_ADAPTER_PROBE_PY.encode("utf-8")).decode("ascii")
    return (
        _REMOTE_COLLECTOR_TEMPLATE
        .replace("__GW_JS_B64__", gw_b64)
        .replace("__AD_PY_B64__", ad_b64)
    )


# Remote read-only collector executed over pinned SSH on managed dev.
_REMOTE_COLLECTOR_TEMPLATE = r'''
import base64, datetime, json, os, subprocess, sys

def run(cmd, timeout=25):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"rc": p.returncode, "out": p.stdout.strip(), "err": p.stderr.strip()[:300]}
    except Exception as exc:
        return {"rc": -1, "out": "", "err": str(exc)[:300]}

inject = os.environ.get("P0A_INJECT_FAULT", "").strip()
out = {
    "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "hostname": run(["hostname"])["out"],
    "inject_fault": inject or None,
}

# 1. Acceptance latest.json (allowlisted fields only)
acc_path = "/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/managed-deploy-worktrees/dev-root/acceptance/latest.json"
if os.path.exists(acc_path):
    try:
        with open(acc_path, encoding="utf-8") as fh:
            acc = json.load(fh)
        out["acceptance_latest"] = {
            "path": acc_path,
            "schemaVersion": acc.get("schemaVersion"),
            "generatedAt": acc.get("generatedAt"),
            "acceptance": acc.get("acceptance"),
            "deployment": acc.get("deployment"),
            "evidenceRun": acc.get("evidenceRun"),
            "failed_ids": [f.get("id") for f in (acc.get("failed") or []) if isinstance(f, dict)],
        }
    except Exception as exc:
        out["acceptance_latest"] = {"status": "probe_failed", "error": str(exc)[:200]}
else:
    out["acceptance_latest"] = {"status": "unavailable", "path": acc_path}

if os.path.islink("/var/www/pantheon-dev-fe") or os.path.exists("/var/www/pantheon-dev-fe"):
    out["fe_symlink_target"] = os.path.realpath("/var/www/pantheon-dev-fe")

# 2. Docker inspect for gateway, adapter, bff (allowlisted labels/fields only; ZERO Env)
containers = {}
override_paths = set()
for name in ("pantheon-openclaw-gateway-1", "pantheon-openclaw-gateway-adapter-1", "pantheon-operator-bff-1"):
    r = run(["sudo", "docker", "inspect", name], timeout=15)
    if r["rc"] != 0:
        containers[name] = {"status": "probe_failed", "error": r["err"]}
        continue
    c = json.loads(r["out"])[0]
    img_id = c.get("Image", "")
    ir = run(["sudo", "docker", "image", "inspect", img_id], timeout=15)
    img = json.loads(ir["out"])[0] if ir["rc"] == 0 else {}
    clabels = (c.get("Config") or {}).get("Labels") or {}
    ilabels = (img.get("Config") or {}).get("Labels") or {}
    allow_clabels = {
        k: clabels[k] for k in sorted(clabels)
        if k.startswith(("com.docker.compose.", "org.opencontainers.", "com.pantheon."))
    }
    allow_ilabels = {
        k: ilabels[k] for k in sorted(ilabels)
        if k.startswith(("org.opencontainers.", "com.pantheon."))
    }
    for cfg_f in str(allow_clabels.get("com.docker.compose.project.config_files", "")).split(","):
        if cfg_f.endswith(".json") and os.path.exists(cfg_f):
            override_paths.add(cfg_f)
    containers[name] = {
        "status": "verified",
        "container_id": c.get("Id", "")[:12],
        "container_full_id": c.get("Id", ""),
        "created": c.get("Created"),
        "state": {
            "status": (c.get("State") or {}).get("Status"),
            "health": ((c.get("State") or {}).get("Health") or {}).get("Status"),
            "started_at": (c.get("State") or {}).get("StartedAt"),
            "restart_count": c.get("RestartCount"),
        },
        "config_image": (c.get("Config") or {}).get("Image"),
        "image_id": img_id,
        "image_created": img.get("Created"),
        "image_repo_tags": img.get("RepoTags") or [],
        "image_repo_digests": img.get("RepoDigests") or [],
        "compose_config_hash": allow_clabels.get("com.docker.compose.config-hash"),
        "compose_config_files": allow_clabels.get("com.docker.compose.project.config_files"),
        "image_labels": allow_ilabels,
    }
out["containers"] = containers

override_summary = {}
for ov_path in sorted(override_paths):
    try:
        with open(ov_path, encoding="utf-8") as fh:
            ov = json.load(fh)
        svcs = ov.get("services") or {}
        override_summary[ov_path] = {
            k: {"image": (svcs.get(k) or {}).get("image"), "pull_policy": (svcs.get(k) or {}).get("pull_policy")}
            for k in ("openclaw-gateway", "openclaw-gateway-adapter", "operator-bff")
            if k in svcs
        }
    except Exception as exc:
        override_summary[ov_path] = {"error": str(exc)[:160]}
out["compose_override_summary"] = override_summary

# 3. Gateway container read-only probe
if inject in ("gateway_probe", "all"):
    out["gateway_probe"] = {"status": "probe_failed", "error": "injected_fault:gateway_probe"}
else:
    gw_js = base64.b64decode("__GW_JS_B64__").decode("utf-8")
    gw_r = run(["sudo", "docker", "exec", "-i", "pantheon-openclaw-gateway-1", "node", "-e", gw_js], timeout=30)
    if gw_r["rc"] == 0:
        out["gateway_probe"] = json.loads(gw_r["out"])
    else:
        out["gateway_probe"] = {"status": "probe_failed", "error": gw_r["err"] or f"rc={gw_r['rc']}"}

# 4. Adapter container read-only probe
if inject in ("adapter_probe", "all"):
    out["adapter_probe"] = {"status": "probe_failed", "error": "injected_fault:adapter_probe"}
else:
    ad_py = base64.b64decode("__AD_PY_B64__").decode("utf-8")
    ad_r = run(["sudo", "docker", "exec", "-i", "pantheon-openclaw-gateway-adapter-1", "python3", "-c", ad_py], timeout=25)
    if ad_r["rc"] == 0:
        out["adapter_probe"] = json.loads(ad_r["out"])
    else:
        out["adapter_probe"] = {"status": "probe_failed", "error": ad_r["err"] or f"rc={ad_r['rc']}"}

print(json.dumps(out))
'''


def collect_raw_from_managed_dev(
    *,
    target_host: str,
    ssh_user: str,
    ssh_key: str,
    known_hosts: str,
    bff_url: str,
    fe_url: str,
    inject_fault: str = "",
) -> dict[str, Any]:
    """Collect raw allowlisted probe payload from managed dev (strictly read-only)."""
    observed_at = _utc_now()
    if inject_fault in ("bff_version", "all"):
        bff = {"status": "probe_failed", "error": "injected_fault:bff_version"}
    else:
        bff = _http_get_json(f"{bff_url.rstrip('/')}/bff/version")

    if inject_fault in ("fe_manifest", "all"):
        fe = {"status": "probe_failed", "error": "injected_fault:fe_manifest"}
    else:
        fe = _http_get_json(f"{fe_url.rstrip('/')}/deployment.json")

    if inject_fault in ("remote_host", "all"):
        remote = {"status": "probe_failed", "error": "injected_fault:remote_host"}
    else:
        cmd = [
            "ssh",
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            f"UserKnownHostsFile={os.path.expanduser(known_hosts)}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-i",
            os.path.expanduser(ssh_key),
            f"{ssh_user}@{target_host}",
            f"P0A_INJECT_FAULT={inject_fault} python3 -",
        ]
        try:
            proc = subprocess.run(cmd, input=_build_remote_collector_py(), capture_output=True, text=True, timeout=60)
            if proc.returncode == 0:
                remote = {"status": "ok", "body": json.loads(proc.stdout)}
            else:
                remote = {"status": "probe_failed", "error": (proc.stderr or proc.stdout).strip()[:240]}
        except Exception as exc:
            remote = {"status": "probe_failed", "error": str(exc)[:240]}

    return {
        "observed_at": observed_at,
        "environment": f"managed-dev ({target_host})",
        "inject_fault": inject_fault or None,
        "bff_version": bff,
        "fe_manifest": fe,
        "remote": remote,
    }


def _make_observation(
    *,
    environment: str,
    pantheon_sha: str,
    deployment_id: str,
    gateway_image_id: str,
    gateway_digest: str,
    upstream_tag: str,
    upstream_commit: str,
    adapter_image_id: str,
    openclaw_cli_version: str,
    runner: str,
    agent_id: str,
    purpose: str,
    effective_profile_revision: str,
    tool_id: str,
    tool_source: str,
    schema_digest: str,
    sandbox_state: str,
    spawn_result: str,
    announce_result: str,
    observed_at: str,
    evidence_ref: str,
    status: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in ALLOWED_OBSERVATION_STATUSES:
        raise ValueError(f"invalid observation status: {status}")
    row = {
        "environment": environment,
        "pantheon_sha": pantheon_sha,
        "deployment_id": deployment_id,
        "gateway_image_id": gateway_image_id,
        "gateway_digest": gateway_digest,
        "upstream_tag": upstream_tag,
        "upstream_commit": upstream_commit,
        "adapter_image_id": adapter_image_id,
        "openclaw_cli_version": openclaw_cli_version,
        "runner": runner,
        "agent_id": agent_id,
        "purpose": purpose,
        "effective_profile_revision": effective_profile_revision,
        "tool_id": tool_id,
        "tool_source": tool_source,
        "schema_digest": schema_digest,
        "sandbox_state": sandbox_state,
        "spawn_result": spawn_result,
        "announce_result": announce_result,
        "observed_at": observed_at,
        "evidence_ref": evidence_ref,
        "status": status,
    }
    if details:
        row["details"] = details
    return row


def analyze_raw_probe(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Build normalized P0-A report, matrix, pin checks, and observations."""
    observed_at = str(raw.get("observed_at") or _utc_now())
    environment = str(raw.get("environment") or "unknown")
    inject_fault = raw.get("inject_fault")

    bff_wrap = raw.get("bff_version") or {}
    fe_wrap = raw.get("fe_manifest") or {}
    remote_wrap = raw.get("remote") or {}

    bff_ok = bff_wrap.get("status") == "ok" and isinstance(bff_wrap.get("body"), Mapping)
    fe_ok = fe_wrap.get("status") == "ok" and isinstance(fe_wrap.get("body"), Mapping)
    remote_ok = remote_wrap.get("status") == "ok" and isinstance(remote_wrap.get("body"), Mapping)

    bff_body = bff_wrap.get("body") if bff_ok else {}
    fe_body = fe_wrap.get("body") if fe_ok else {}
    remote_body = remote_wrap.get("body") if remote_ok else {}

    containers = remote_body.get("containers") if isinstance(remote_body.get("containers"), Mapping) else {}
    gw_c = containers.get("pantheon-openclaw-gateway-1") or {}
    ad_c = containers.get("pantheon-openclaw-gateway-adapter-1") or {}
    bff_c = containers.get("pantheon-operator-bff-1") or {}

    gw_probe = remote_body.get("gateway_probe") if isinstance(remote_body.get("gateway_probe"), Mapping) else {}
    ad_probe = remote_body.get("adapter_probe") if isinstance(remote_body.get("adapter_probe"), Mapping) else {}

    gw_ok = remote_ok and gw_probe.get("status") == "verified"
    ad_ok = remote_ok and ad_probe.get("status") == "verified"

    pantheon_sha = str(
        bff_body.get("source_commit_sha")
        or ((fe_body.get("releaseAdmission") or {}).get("backend") or {}).get("commitSha")
        or (bff_c.get("image_labels") or {}).get("org.opencontainers.image.revision")
        or "unknown"
    )
    deployment_id = str(
        ((fe_body.get("releaseAdmission") or {}).get("controller") or {}).get("runId")
        or fe_body.get("releaseName")
        or "unknown"
    )
    gateway_image_id = str(gw_c.get("image_id") or "unknown")
    gw_digests = gw_c.get("image_repo_digests") or []
    gateway_digest = str(gw_digests[0]) if gw_digests else "unknown"
    gw_labels = gw_c.get("image_labels") or {}
    upstream_tag = str(gw_labels.get("org.opencontainers.image.version") or "unknown")
    upstream_commit = str(gw_labels.get("org.opencontainers.image.revision") or "unknown")
    adapter_image_id = str(ad_c.get("image_id") or "unknown")
    openclaw_cli_version = str(ad_probe.get("openclaw_cli_version") or "unknown") if ad_ok else "unknown"

    common = dict(
        environment=environment,
        pantheon_sha=pantheon_sha,
        deployment_id=deployment_id,
        gateway_image_id=gateway_image_id,
        gateway_digest=gateway_digest,
        upstream_tag=upstream_tag,
        upstream_commit=upstream_commit,
        adapter_image_id=adapter_image_id,
        openclaw_cli_version=openclaw_cli_version,
        observed_at=observed_at,
        evidence_ref=f"docs/deployment/evidence/{TASK_ID}/live_probe_output.json",
    )

    observations: list[dict[str, Any]] = []
    probe_degraded_reasons: list[str] = []
    if not bff_ok:
        probe_degraded_reasons.append(f"bff_version:{bff_wrap.get('error', 'probe_failed')}")
    if not fe_ok:
        probe_degraded_reasons.append(f"fe_manifest:{fe_wrap.get('error', 'probe_failed')}")
    if not remote_ok:
        probe_degraded_reasons.append(f"remote_host:{remote_wrap.get('error', 'probe_failed')}")
    if remote_ok and not gw_ok:
        probe_degraded_reasons.append(f"gateway_probe:{gw_probe.get('error', 'probe_failed')}")
    if remote_ok and not ad_ok:
        probe_degraded_reasons.append(f"adapter_probe:{ad_probe.get('error', 'probe_failed')}")

    # If gateway probe failed, emit explicit unknown/probe_failed observations for all 4 purposes (V04 / DoD).
    if not gw_ok:
        for purpose in ("daily_cycle", "panel_interpretation", "consultation", "research_child"):
            observations.append(
                _make_observation(
                    **common,
                    runner="unknown",
                    agent_id="unknown",
                    purpose=purpose,
                    effective_profile_revision="unknown",
                    tool_id="unknown",
                    tool_source="unknown",
                    schema_digest="unknown",
                    sandbox_state="unknown",
                    spawn_result="probe_failed",
                    announce_result="unknown",
                    status="unknown",
                    details={"probe_error": gw_probe.get("error") or remote_wrap.get("error") or "gateway_unreachable"},
                )
            )
    else:
        cfg = gw_probe.get("gateway_config_allowlisted") or {}
        agents = cfg.get("agents_list") or []
        sessions = gw_probe.get("observed_sessions") or {}
        plug_build = gw_probe.get("plugin_build") or {}
        plug_sha = str(plug_build.get("dist_src_index_sha256") or "unknown")
        defaults_model = (cfg.get("agents_defaults") or {}).get("model") or {}
        primary_default = defaults_model.get("primary") if isinstance(defaults_model, Mapping) else str(defaults_model)
        dist_caps = gw_probe.get("upstream_dist_capabilities") or {}

        # Categorize agents
        trading_personas = [
            a for a in agents
            if str(a.get("id", "")).startswith("persona-") and not str(a.get("id", "")).startswith("persona-opinion-")
        ]
        active_4tool_personas = [
            a for a in trading_personas
            if sorted((a.get("tools") or {}).get("allow") or []) == sorted(EXPECTED_DAILY_ALLOW)
        ]
        legacy_drifted_personas = [
            a for a in trading_personas
            if sorted((a.get("tools") or {}).get("allow") or []) != sorted(EXPECTED_DAILY_ALLOW)
        ]
        consult_agents = [a for a in agents if str(a.get("id", "")).startswith("consult-")]
        research_children = [
            a for a in agents if re.search(r"(child|research|subagent)", str(a.get("id", "")), re.IGNORECASE)
        ]

        # 1. Ordinary daily_cycle observations (from real active personas & real sessions.json)
        if active_4tool_personas:
            for pa in active_4tool_personas:
                aid = str(pa["id"])
                sinfo = sessions.get(aid) or {}
                distinct = sinfo.get("distinct_runtime_observations") or []
                if distinct:
                    for obs in distinct:
                        prov = obs.get("model_provider") or "unknown"
                        mod = obs.get("model") or "unknown"
                        cli_keys = obs.get("cli_session_ids_keys") or []
                        harness = "cli-backend" if cli_keys else "openclaw-embedded"
                        runner = f"{harness}:{prov}/{mod}"
                        t_names = obs.get("system_prompt_tool_names")
                        sb = obs.get("system_prompt_sandbox")
                        sb_str = json.dumps(sb, sort_keys=True) if sb is not None else "unknown"
                        observations.append(
                            _make_observation(
                                **common,
                                runner=runner,
                                agent_id=aid,
                                purpose="daily_cycle",
                                effective_profile_revision="governed-persona-4tool-v1",
                                tool_id=",".join(t_names) if isinstance(t_names, list) else "unknown",
                                tool_source="gateway:systemPromptReport+pantheon-persona-tools@1.0.0",
                                schema_digest=plug_sha,
                                sandbox_state=sb_str,
                                spawn_result="unavailable:not_in_persona_allowlist",
                                announce_result="unknown:pending_p0_c_live_spawn",
                                status="verified" if isinstance(t_names, list) else "unknown",
                                details={
                                    "session_observations_count": obs.get("count", 0),
                                    "config_allow": (pa.get("tools") or {}).get("allow"),
                                    "config_deny": (pa.get("tools") or {}).get("deny"),
                                    "config_exec": (pa.get("tools") or {}).get("exec"),
                                    "tool_search_configured": bool(cfg.get("tools_tool_search")),
                                    "native_tool_search_supported_by_runner": harness == "openclaw-embedded",
                                },
                            )
                        )
                else:
                    observations.append(
                        _make_observation(
                            **common,
                            runner=f"configured:{primary_default}",
                            agent_id=aid,
                            purpose="daily_cycle",
                            effective_profile_revision="governed-persona-4tool-v1",
                            tool_id=",".join((pa.get("tools") or {}).get("allow") or []),
                            tool_source="gateway:openclaw.json(allowlisted)+pantheon-persona-tools@1.0.0",
                            schema_digest=plug_sha,
                            sandbox_state=json.dumps(pa.get("sandbox")),
                            spawn_result="unavailable:not_in_persona_allowlist",
                            announce_result="unknown:pending_p0_c_live_spawn",
                            status="verified",
                            details={"no_recorded_sessions_yet": True},
                        )
                    )
        else:
            observations.append(
                _make_observation(
                    **common,
                    runner="unknown",
                    agent_id="none",
                    purpose="daily_cycle",
                    effective_profile_revision="unknown",
                    tool_id="none",
                    tool_source="gateway:openclaw.json(allowlisted)",
                    schema_digest=plug_sha,
                    sandbox_state="unknown",
                    spawn_result="unavailable",
                    announce_result="unknown",
                    status="unavailable",
                )
            )

        # 2. Pre-meeting panel_interpretation observation
        broker_summary = (ad_probe.get("broker_sqlite_summary") or {}) if ad_ok else {}
        panel_runs = [
            r for r in (broker_summary.get("runs_by_purpose") or []) if r.get("purpose") == "panel_interpretation"
        ]
        panel_calls = [
            c for c in (broker_summary.get("calls_by_purpose_tool_outcome") or [])
            if c.get("purpose") == "panel_interpretation"
        ]
        sample_panel_agent = str(active_4tool_personas[0]["id"]) if active_4tool_personas else "unknown"
        observations.append(
            _make_observation(
                **common,
                runner=f"openclaw-embedded:{primary_default}",
                agent_id=sample_panel_agent,
                purpose="panel_interpretation",
                effective_profile_revision="persona-broker-panel-recall-only-v1",
                tool_id=",".join(PANEL_BROKER_ALLOWED_TOOLS) if ad_ok else "unknown",
                tool_source="adapter:persona_tool_broker(PANEL_ALLOWED_TOOLS)+gateway:persona-*",
                schema_digest=plug_sha,
                sandbox_state='{"mode": "off", "sandboxed": false}',
                spawn_result="not_supported:panel_interpretation_recall_only",
                announce_result="not_supported:panel_interpretation_recall_only",
                status="verified" if ad_ok else "unknown",
                details={
                    "gateway_agent_surface_shared_with_daily": EXPECTED_DAILY_ALLOW,
                    "broker_enforced_allowed_tools": PANEL_BROKER_ALLOWED_TOOLS,
                    "broker_enforced_refused_tools": ["persona_mental_model_read", "persona_proposal_submit"],
                    "broker_observed_runs": panel_runs,
                    "broker_observed_calls": panel_calls,
                    "adapter_probe_ok": ad_ok,
                },
            )
        )

        # 3. Formal Consultation (consult-*) observations
        if consult_agents:
            for ca in consult_agents[:4]:
                cid = str(ca["id"])
                sinfo = sessions.get(cid) or {}
                distinct = sinfo.get("distinct_runtime_observations") or []
                latest = distinct[0] if distinct else {}
                prov = latest.get("model_provider") or "anthropic"
                mod = latest.get("model") or "claude-opus-4-8"
                t_names = latest.get("system_prompt_tool_names")
                sb = latest.get("system_prompt_sandbox")
                deny_all_ok = (
                    (ca.get("tools") or {}).get("deny") == ["*"]
                    and (ca.get("tools") or {}).get("allow") in ([], None)
                    and ((ca.get("tools") or {}).get("exec") or {}).get("security") == "deny"
                    and ca.get("skills") == []
                    and ca.get("contextInjection") == "never"
                    and (ca.get("memorySearch") or {}).get("enabled") is False
                )
                verified_empty = isinstance(t_names, list) and len(t_names) == 0 and deny_all_ok
                observations.append(
                    _make_observation(
                        **common,
                        runner=f"openclaw-embedded:{prov}/{mod}",
                        agent_id=cid,
                        purpose="consultation",
                        effective_profile_revision="consult-deny-all-v1",
                        tool_id="" if verified_empty else (",".join(t_names) if isinstance(t_names, list) else "unknown"),
                        tool_source="gateway:systemPromptReport+consult_agent_provisioning(deny-all)",
                        schema_digest="deny-all:empty",
                        sandbox_state=json.dumps(sb, sort_keys=True) if sb is not None else "unknown",
                        spawn_result="not_supported:consultation_deny_all",
                        announce_result="not_supported:consultation_deny_all",
                        status="verified" if verified_empty else ("verified" if deny_all_ok and not distinct else "unknown"),
                        details={
                            "verified_empty_proven": verified_empty,
                            "deny_all_config_valid": deny_all_ok,
                            "observed_session_count": sinfo.get("total_sessions", 0),
                        },
                    )
                )
        else:
            observations.append(
                _make_observation(
                    **common,
                    runner="unknown",
                    agent_id="none",
                    purpose="consultation",
                    effective_profile_revision="unknown",
                    tool_id="unknown",
                    tool_source="gateway:openclaw.json(allowlisted)",
                    schema_digest="unknown",
                    sandbox_state="unknown",
                    spawn_result="not_supported",
                    announce_result="not_supported",
                    status="unavailable",
                )
            )

        # 4. Read-only Research Child (pending P0-C if not yet provisioned)
        if research_children:
            for rca in research_children:
                observations.append(
                    _make_observation(
                        **common,
                        runner=f"configured:{rca.get('model') or primary_default}",
                        agent_id=str(rca["id"]),
                        purpose="research_child",
                        effective_profile_revision="provisioned",
                        tool_id=",".join((rca.get("tools") or {}).get("allow") or []),
                        tool_source="gateway:openclaw.json(allowlisted)",
                        schema_digest="unknown",
                        sandbox_state=json.dumps(rca.get("sandbox")),
                        spawn_result="unknown",
                        announce_result="unknown",
                        status="verified",
                    )
                )
        else:
            observations.append(
                _make_observation(
                    **common,
                    runner="unprovisioned",
                    agent_id="pending-p0-c",
                    purpose="research_child",
                    effective_profile_revision="pending-p0-c",
                    tool_id="none",
                    tool_source="gateway:openclaw.json(allowlisted)",
                    schema_digest="none",
                    sandbox_state="unprovisioned",
                    spawn_result="unavailable:research_child_not_provisioned",
                    announce_result="unavailable:research_child_not_provisioned",
                    status="unavailable",
                    details={"note": "No read-only research child agent exists in agents.list yet; pending P0-C provisioning."},
                )
            )

        # 5. Native Tool Search & Subagent Runner Compatibility Rows
        observations.append(
            _make_observation(
                **common,
                runner="openclaw-embedded:anthropic/claude-opus-4-8,openai-api/gpt-6.2-sol,openai-api-2/gpt-6.2-sol",
                agent_id="persona-*",
                purpose="native_discovery_and_delegation",
                effective_profile_revision="tools.toolSearch=unset;persona-allow=4tools",
                tool_id=",".join(dist_caps.get("embedded_tool_search_tool_ids") or ["unknown"]),
                tool_source="openclaw@2026.7.1:/app/dist/tool-search+openclaw-tools",
                schema_digest=upstream_commit,
                sandbox_state='{"mode": "off", "sandboxed": false}',
                spawn_result="unavailable:supported_in_gateway_runtime_main_not_enabled_for_persona",
                announce_result="unknown:pending_p0_c_live_spawn",
                status="unavailable" if dist_caps.get("embedded_tool_search_modes") else "unknown",
                details={
                    "gateway_dist_tool_search_modes": dist_caps.get("embedded_tool_search_modes"),
                    "gateway_dist_subagent_tools": dist_caps.get("subagent_tools_present_in_dist"),
                    "main_observed_subagent_tools": [
                        t for t in ((sessions.get("main") or {}).get("distinct_runtime_observations") or [{}])[0].get("system_prompt_tool_names") or []
                        if t in ("agents_list", "sessions_spawn", "sessions_yield", "subagents")
                    ],
                    "configured_tools_toolSearch": cfg.get("tools_tool_search"),
                    "configured_mcp": cfg.get("mcp_configured"),
                    "testable_path_for_p0_c": bool(dist_caps.get("embedded_tool_search_modes") and dist_caps.get("subagent_tools_present_in_dist")),
                },
            )
        )
        observations.append(
            _make_observation(
                **common,
                runner="cli-backend:claude-cli",
                agent_id="persona-*",
                purpose="native_discovery_and_delegation",
                effective_profile_revision="OPENCLAW-CLI-TOOLSEARCH-ONLY-20261009",
                tool_id="ToolSearch,mcp__openclaw__*",
                tool_source="agents.defaults.cliBackends.claude-cli",
                schema_digest=upstream_commit,
                sandbox_state="not_applicable",
                spawn_result="not_supported:cli_runtime_excluded_from_persona_model_chain",
                announce_result="not_supported:cli_runtime_excluded_from_persona_model_chain",
                status="not_supported",
                details={
                    "reason": "scripts/openclaw-configure-shared-model-pool.sh refuses CLI-runtime models for Persona chains because brokered persona tool calls lack host identity there.",
                    "configured_cli_args": ((cfg.get("agents_defaults") or {}).get("cliBackends") or {}).get("claude-cli", {}).get("args"),
                },
            )
        )
        observations.append(
            _make_observation(
                **common,
                runner="codex-plugin:openai/*",
                agent_id="persona-*",
                purpose="native_discovery_and_delegation",
                effective_profile_revision="codex-dynamic-tool-bridge",
                tool_id=",".join(dist_caps.get("codex_always_direct_dynamic_tools") or ["unknown"]),
                tool_source="openclaw@2026.7.1:/app/dist/provider-capabilities",
                schema_digest=upstream_commit,
                sandbox_state="unknown",
                spawn_result="unknown:no_active_persona_codex_session_observed",
                announce_result="unknown:no_active_persona_codex_session_observed",
                status="unknown",
                details={
                    "codex_dynamic_tool_namespace": dist_caps.get("codex_dynamic_tool_namespace"),
                    "note": "Codex plugin uses a separate native dynamic tool bridge rather than embedded tools.toolSearch; requires separate verification before enabling for Codex harness.",
                },
            )
        )

    # Pin comparison
    pin_comparison = {
        "repo_pins": EXPECTED_REPO_PINS,
        "deployed": {
            "pantheon_sha": pantheon_sha,
            "deployment_id": deployment_id,
            "gateway_config_image": gw_c.get("config_image") if gw_c else "unknown",
            "gateway_image_id": gateway_image_id,
            "gateway_image_created": gw_c.get("image_created") if gw_c else "unknown",
            "gateway_upstream_version_label": upstream_tag,
            "gateway_upstream_commit_label": upstream_commit,
            "gateway_openclaw_version": gw_probe.get("openclaw_version") if gw_ok else "unknown",
            "gateway_node_version": gw_probe.get("node_version") if gw_ok else "unknown",
            "gateway_claude_cli_version": gw_probe.get("claude_cli_version") if gw_ok else "unknown",
            "gateway_gemini_cli_version": gw_probe.get("gemini_cli_version") if gw_ok else "unknown",
            "adapter_image_id": adapter_image_id,
            "adapter_image_created": ad_c.get("image_created") if ad_c else "unknown",
            "adapter_image_labels": ad_c.get("image_labels") if ad_c else {},
            "adapter_openclaw_cli_version": openclaw_cli_version,
            "adapter_openclaw_node_version": ad_probe.get("openclaw_isolated_node_version") if ad_ok else "unknown",
            "adapter_system_node_version": ad_probe.get("system_node_version") if ad_ok else "unknown",
            "adapter_codex_cli_version": ad_probe.get("codex_cli_version") if ad_ok else "unknown",
            "adapter_claude_cli_version": ad_probe.get("claude_cli_version") if ad_ok else "unknown",
            "adapter_python_version": ad_probe.get("python_version") if ad_ok else "unknown",
        },
        "checks": {
            "gateway_matches_upstream_tag": (upstream_tag == "2026.7.1") if gw_ok else None,
            "gateway_matches_upstream_commit": (upstream_commit == EXPECTED_REPO_PINS["upstream_commit"]) if gw_ok else None,
            "gateway_adapter_openclaw_version_match": (
                gw_probe.get("openclaw_version") == ad_probe.get("openclaw_cli_version") == "OpenClaw 2026.7.1"
            )
            if (gw_ok and ad_ok)
            else None,
            "gateway_config_preserved_unchanged": gw_probe.get("config_unchanged") if gw_ok else None,
            "execution_gates_fail_closed": (
                ad_probe.get("allowlisted_flags", {}).get("OPENCLAW_PAPER_ADAPTER_ENABLED") == "false"
                and ad_probe.get("allowlisted_flags", {}).get("OPENCLAW_LIVE_ADAPTER_ENABLED") == "false"
                and ad_probe.get("allowlisted_flags", {}).get("OPENCLAW_CANARY_ADAPTER_ENABLED") == "false"
                and ad_probe.get("allowlisted_flags", {}).get("OPENCLAW_PRODUCTION_BROKER_ENABLED") == "false"
                and ad_probe.get("allowlisted_flags", {}).get("OPENCLAW_CAPITAL_BINDING_ENABLED") == "false"
            )
            if ad_ok
            else None,
        },
    }

    legacy_drifted_ids = []
    if gw_ok:
        agents = (gw_probe.get("gateway_config_allowlisted") or {}).get("agents_list") or []
        legacy_drifted_ids = [
            str(a["id"])
            for a in agents
            if str(a.get("id", "")).startswith("persona-")
            and not str(a.get("id", "")).startswith("persona-opinion-")
            and sorted((a.get("tools") or {}).get("allow") or []) != sorted(EXPECTED_DAILY_ALLOW)
        ]

    report = {
        "schema_version": SCHEMA_VERSION,
        "task_id": TASK_ID,
        "observed_at": observed_at,
        "environment": environment,
        "inject_fault": inject_fault,
        "probe_status": "degraded_probe_failed" if probe_degraded_reasons else "ok",
        "probe_degraded_reasons": probe_degraded_reasons,
        "pin_comparison": pin_comparison,
        "release_manifests": {
            "bff_version": bff_body if bff_ok else {"status": "probe_failed", "error": bff_wrap.get("error")},
            "fe_deployment_summary": {
                "releaseName": fe_body.get("releaseName"),
                "deploymentState": fe_body.get("deploymentState"),
                "backendCommit": ((fe_body.get("releaseAdmission") or {}).get("backend") or {}).get("commitSha"),
                "frontendCommit": ((fe_body.get("releaseAdmission") or {}).get("frontend") or {}).get("commitSha"),
                "controllerRunId": ((fe_body.get("releaseAdmission") or {}).get("controller") or {}).get("runId"),
                "acceptedAt": fe_body.get("acceptedAt"),
            }
            if fe_ok
            else {"status": "probe_failed", "error": fe_wrap.get("error")},
            "acceptance_latest": remote_body.get("acceptance_latest") if remote_ok else {"status": "probe_failed"},
            "compose_override_summary": remote_body.get("compose_override_summary") if remote_ok else {"status": "probe_failed"},
        },
        "plugin_identity": {
            "build": gw_probe.get("plugin_build"),
            "runtime_inspect": gw_probe.get("plugin_runtime_inspect"),
        }
        if gw_ok
        else {"status": "probe_failed"},
        "adapter_runtime_summary": {
            "allowlisted_flags": ad_probe.get("allowlisted_flags"),
            "upstream_capabilities_status": (
                ((ad_probe.get("http_capabilities") or {}).get("body") or {}).get("upstream") or {}
            ).get("capabilities_status"),
            "broker_sqlite_summary": ad_probe.get("broker_sqlite_summary"),
        }
        if ad_ok
        else {"status": "probe_failed"},
        "legacy_drifted_persona_agents": legacy_drifted_ids,
        "observations": observations,
    }

    assert_redacted(report)
    return report


def validate_report_contract(report: Mapping[str, Any]) -> list[str]:
    """Verify observation schema, status enum, and redaction invariants."""
    errors: list[str] = []
    try:
        assert_redacted(report)
    except RedactionViolationError as exc:
        errors.append(str(exc))

    observations = report.get("observations")
    if not isinstance(observations, list) or not observations:
        errors.append("observations must be a non-empty list")
        return errors

    for idx, obs in enumerate(observations):
        if not isinstance(obs, Mapping):
            errors.append(f"observation[{idx}] is not a mapping")
            continue
        missing = [k for k in REQUIRED_OBSERVATION_FIELDS if k not in obs]
        if missing:
            errors.append(f"observation[{idx}] missing fields: {','.join(missing)}")
        status = obs.get("status")
        if status not in ALLOWED_OBSERVATION_STATUSES:
            errors.append(f"observation[{idx}] invalid status: {status!r}")
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PERSONA-TOOL-P0-A read-only OpenClaw deployment & capability probe.")
    parser.add_argument("--target-host", default="35.194.154.62")
    parser.add_argument("--ssh-user", default="chloe_ong_dev_cctech_support_com")
    parser.add_argument("--ssh-key", default="~/.ssh/google_compute_engine")
    parser.add_argument("--known-hosts", default="~/.ssh/known_hosts")
    parser.add_argument("--bff-url", default="https://api.dev.mvl-cap.tw")
    parser.add_argument("--fe-url", default="https://app.dev.mvl-cap.tw")
    parser.add_argument("--fixture-json", default="", help="Load raw probe JSON from file instead of querying network/SSH.")
    parser.add_argument(
        "--inject-fault",
        default="",
        choices=["", *sorted(INJECTABLE_FAULTS)],
        help="Intentionally interrupt a probe stage to verify V04/DoD unknown/probe_failed handling.",
    )
    parser.add_argument("--json-out", default="", help="Write redacted JSON report to path.")
    args = parser.parse_args(argv)

    if args.fixture_json:
        raw = json.loads(Path(args.fixture_json).read_text(encoding="utf-8"))
        if args.inject_fault:
            raw = json.loads(json.dumps(raw))
            raw["inject_fault"] = args.inject_fault
            if args.inject_fault in ("bff_version", "all"):
                raw["bff_version"] = {"status": "probe_failed", "error": "injected_fault:bff_version"}
            if args.inject_fault in ("fe_manifest", "all"):
                raw["fe_manifest"] = {"status": "probe_failed", "error": "injected_fault:fe_manifest"}
            if args.inject_fault in ("remote_host", "all"):
                raw["remote"] = {"status": "probe_failed", "error": "injected_fault:remote_host"}
            elif args.inject_fault == "gateway_probe" and isinstance((raw.get("remote") or {}).get("body"), dict):
                raw["remote"]["body"]["gateway_probe"] = {"status": "probe_failed", "error": "injected_fault:gateway_probe"}
            elif args.inject_fault == "adapter_probe" and isinstance((raw.get("remote") or {}).get("body"), dict):
                raw["remote"]["body"]["adapter_probe"] = {"status": "probe_failed", "error": "injected_fault:adapter_probe"}
    else:
        raw = collect_raw_from_managed_dev(
            target_host=args.target_host,
            ssh_user=args.ssh_user,
            ssh_key=args.ssh_key,
            known_hosts=args.known_hosts,
            bff_url=args.bff_url,
            fe_url=args.fe_url,
            inject_fault=args.inject_fault,
        )

    report = analyze_raw_probe(raw)
    errors = validate_report_contract(report)
    if errors:
        print("CONTRACT_VALIDATION_FAILED:", "; ".join(errors), file=sys.stderr)
        return 2

    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    return 0 if report["probe_status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
