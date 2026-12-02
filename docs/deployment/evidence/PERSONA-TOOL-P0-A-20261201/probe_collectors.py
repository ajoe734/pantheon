"""Read-only remote/gateway/adapter collectors for PERSONA-TOOL-P0-A-20261201."""
from __future__ import annotations

import base64
import datetime
import json
import os
import subprocess
import urllib.request
from typing import Any


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def http_get_json(url: str, timeout: int = 10) -> dict[str, Any]:
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "pantheon-p0-a-probe/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return {"status": "ok", "http_status": resp.status, "body": json.loads(resp.read().decode("utf-8"))}
    except Exception as exc:
        return {"status": "probe_failed", "error": str(exc)[:240]}


_GATEWAY_PROBE_JS = r'''
const fs = require("fs"), path = require("path"), crypto = require("crypto");
const { execFileSync } = require("child_process");
const tryCmd = (b, a) => { try { return execFileSync(b, a, { encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "pipe"] }).trim(); } catch { return null; } };
const sha256File = p => { try { return crypto.createHash("sha256").update(fs.readFileSync(p)).digest("hex"); } catch { return null; } };
const cfgPath = process.env.OPENCLAW_CONFIG_PATH || "/home/node/.openclaw/openclaw.json";
const statOf = p => (fs.existsSync(p) ? (() => { const s = fs.statSync(p); return { size: s.size, mtime_ms: Math.floor(s.mtimeMs) }; })() : null);
const cfgStatBefore = statOf(cfgPath);
const res = {
  status: "verified",
  node_version: process.version,
  openclaw_version: tryCmd("node", ["dist/index.js", "--version"]),
  claude_cli_version: tryCmd("claude", ["--version"]),
  gemini_cli_version: tryCmd("gemini", ["--version"]),
  persona_tool_broker_token_present: Boolean(process.env.PERSONA_TOOL_BROKER_TOKEN && process.env.PERSONA_TOOL_BROKER_TOKEN.trim()),
  persona_tool_broker_url: process.env.PERSONA_TOOL_BROKER_URL || null,
  config_stat_before: cfgStatBefore,
};
const plugDir = "/app/dist/extensions/pantheon-persona-tools";
if (fs.existsSync(plugDir)) {
  const pkg = JSON.parse(fs.readFileSync(path.join(plugDir, "package.json"), "utf8"));
  const man = JSON.parse(fs.readFileSync(path.join(plugDir, "openclaw.plugin.json"), "utf8"));
  res.plugin_build = {
    dir: plugDir, package_name: pkg.name, package_version: pkg.version,
    manifest_id: man.id, manifest_contracts: man.contracts || null,
    manifest_sha256: sha256File(path.join(plugDir, "openclaw.plugin.json")),
    dist_src_index_sha256: sha256File(path.join(plugDir, "dist/src/index.js")),
  };
}
try {
  const parsed = JSON.parse(execFileSync("node", ["dist/index.js", "plugins", "inspect", "pantheon-persona-tools", "--runtime", "--json"], { encoding: "utf8", timeout: 15000, stdio: ["ignore", "pipe", "pipe"] }));
  const p = parsed.plugin || parsed;
  res.plugin_runtime_inspect = {
    id: p.id, status: p.status, enabled: p.enabled, origin: p.origin, source: p.source,
    toolNames: p.toolNames || [], hookCount: p.hookCount || 0, error: p.error || null,
  };
} catch (e) {
  res.plugin_runtime_inspect = { status: "probe_failed", error: String(e.message || e).slice(0, 160) };
}
if (fs.existsSync(cfgPath)) {
  const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
  const tools = cfg.tools || {}, agents = cfg.agents || {}, defaults = agents.defaults || {};
  const cliBackends = {};
  for (const [k, v] of Object.entries(defaults.cliBackends || {})) {
    if (v && typeof v === "object") cliBackends[k] = { command: v.command || null, args: Array.isArray(v.args) ? v.args : null, resumeArgs: Array.isArray(v.resumeArgs) ? v.resumeArgs : null };
  }
  const authProfiles = {};
  for (const [k, v] of Object.entries((cfg.auth && cfg.auth.profiles) || {})) {
    if (v && typeof v === "object") authProfiles[k] = { provider: v.provider || null, mode: v.mode || null };
  }
  const providers = {};
  for (const [k, v] of Object.entries((cfg.models && cfg.models.providers) || {})) {
    if (v && typeof v === "object") providers[k] = { api: v.api || null, baseUrl: v.baseUrl || null, model_ids: Array.isArray(v.models) ? v.models.map(m => m && m.id).filter(Boolean) : [] };
  }
  const agentList = (Array.isArray(agents.list) ? agents.list : []).map(a => {
    const t = a.tools || {};
    return {
      id: a.id, default: Boolean(a.default), model: a.model || null, sandbox: a.sandbox || null,
      subagents: a.subagents || null, skills: a.skills === undefined ? null : a.skills,
      contextInjection: a.contextInjection === undefined ? null : a.contextInjection,
      memorySearch: a.memorySearch ? { enabled: a.memorySearch.enabled, sources: a.memorySearch.sources } : null,
      tools: { profile: t.profile || null, allow: t.allow === undefined ? null : t.allow, deny: t.deny === undefined ? null : t.deny, exec: t.exec || null, subagents: t.subagents || null },
    };
  });
  res.gateway_config_allowlisted = {
    top_level_keys: Object.keys(cfg).sort(), tools_keys: Object.keys(tools).sort(),
    tools_tool_search: tools.toolSearch || null, tools_subagents: tools.subagents || null,
    mcp_configured: Boolean(cfg.mcp || tools.mcp || cfg.mcpServers),
    plugins_enabled_entries: Object.keys((cfg.plugins && cfg.plugins.entries) || {}).sort(),
    auth_profiles_metadata: authProfiles, models_providers: providers,
    agents_defaults: { model: defaults.model || null, sandbox: defaults.sandbox || null, subagents: defaults.subagents || null, cliBackends },
    agents_count: agentList.length, agents_list: agentList,
  };
}
const agentsRoot = "/home/node/.openclaw/agents", observedSessions = {};
if (fs.existsSync(agentsRoot)) {
  for (const agentDir of fs.readdirSync(agentsRoot).sort()) {
    const sessFile = path.join(agentsRoot, agentDir, "sessions", "sessions.json");
    if (!fs.existsSync(sessFile)) continue;
    try {
      const entries = Object.values(JSON.parse(fs.readFileSync(sessFile, "utf8")) || {}).filter(v => v && typeof v === "object").sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
      if (!entries.length) continue;
      const seen = new Map();
      for (const e of entries) {
        const toolNames = (e.systemPromptReport && e.systemPromptReport.tools && Array.isArray(e.systemPromptReport.tools.entries)) ? e.systemPromptReport.tools.entries.map(x => x.name) : null;
        const sb = (e.systemPromptReport && e.systemPromptReport.sandbox) || null;
        const sig = JSON.stringify({ p: e.modelProvider || null, m: e.model || null, t: toolNames, s: sb });
        if (!seen.has(sig)) seen.set(sig, { model_provider: e.modelProvider || null, model: e.model || null, cli_session_ids_keys: e.cliSessionIds ? Object.keys(e.cliSessionIds) : [], system_prompt_tool_names: toolNames, system_prompt_sandbox: sb, latest_updated_at_ms: e.updatedAt || null, count: 0 });
        seen.get(sig).count += 1;
      }
      observedSessions[agentDir] = { total_sessions: entries.length, latest_updated_at_ms: entries[0].updatedAt || null, distinct_runtime_observations: Array.from(seen.values()).slice(0, 6) };
    } catch {}
  }
}
res.observed_sessions = observedSessions;
const distDir = "/app/dist", distCaps = { embedded_tool_search_modes: [], embedded_tool_search_tool_ids: [], codex_dynamic_tool_namespace: null, codex_always_direct_dynamic_tools: [], subagent_tools_present_in_dist: [] };
for (const f of (fs.existsSync(distDir) ? fs.readdirSync(distDir) : [])) {
  if (!f.endsWith(".js")) continue;
  const full = path.join(distDir, f);
  let txt;
  try { if (fs.statSync(full).size > 8 * 1024 * 1024) continue; txt = fs.readFileSync(full, "utf8"); } catch { continue; }
  if (txt.includes('TOOL_SEARCH_CODE_MODE_TOOL_NAME = "tool_search_code"')) {
    distCaps.embedded_tool_search_tool_ids = ["tool_search_code", "tool_search", "tool_describe", "tool_call"];
    distCaps.embedded_tool_search_modes = ["code", "tools", "directory"];
  }
  if (txt.includes('CODEX_OPENCLAW_DYNAMIC_TOOL_NAMESPACE = "openclaw"')) {
    distCaps.codex_dynamic_tool_namespace = "openclaw";
    distCaps.codex_always_direct_dynamic_tools = ["agents_list", "sessions_spawn", "sessions_yield"];
  }
  if (txt.includes("createSessionsSpawnTool") && txt.includes("createAgentsListTool")) {
    for (const t of ["agents_list", "sessions_spawn", "sessions_yield", "subagents"]) {
      if (txt.includes(`"${t}"`) && !distCaps.subagent_tools_present_in_dist.includes(t)) distCaps.subagent_tools_present_in_dist.push(t);
    }
  }
}
res.upstream_dist_capabilities = distCaps;
res.config_stat_after = statOf(cfgPath);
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
    broker["runs_by_purpose"] = [{"purpose": r[0], "count": r[1], "min_ts": r[2], "max_ts": r[3]} for r in cur.execute("SELECT purpose, COUNT(*), MIN(registered_at), MAX(registered_at) FROM runs GROUP BY purpose ORDER BY purpose").fetchall()]
    broker["calls_by_purpose_tool_outcome"] = [{"purpose": r[0], "tool": r[1], "outcome": r[2], "reason": r[3], "count": r[4], "min_at": r[5], "max_at": r[6]} for r in cur.execute("SELECT r.purpose, c.tool, c.outcome, c.reason, COUNT(*), MIN(c.at), MAX(c.at) FROM calls c JOIN runs r ON r.run_ref = c.run_ref GROUP BY r.purpose, c.tool, c.outcome, c.reason ORDER BY r.purpose, c.tool, c.outcome").fetchall()]
    broker["recent_runs_redacted"] = [{"run_ref": r[0], "persona_id": r[1], "purpose": r[2], "registered_at": r[3]} for r in cur.execute("SELECT run_ref, persona_id, purpose, registered_at FROM runs ORDER BY registered_at DESC LIMIT 6").fetchall()]
    con.close()
res["broker_sqlite_summary"] = broker
print(json.dumps(res))
'''

_REMOTE_COLLECTOR_TEMPLATE = r'''
import base64, datetime, json, os, subprocess
def run(cmd, timeout=25):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"rc": p.returncode, "out": p.stdout.strip(), "err": p.stderr.strip()[:300]}
    except Exception as exc:
        return {"rc": -1, "out": "", "err": str(exc)[:300]}
inject = os.environ.get("P0A_INJECT_FAULT", "").strip()
out = {"observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "hostname": run(["hostname"])["out"], "inject_fault": inject or None}
acc_path = "/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/managed-deploy-worktrees/dev-root/acceptance/latest.json"
if os.path.exists(acc_path):
    try:
        acc = json.load(open(acc_path, encoding="utf-8"))
        out["acceptance_latest"] = {"path": acc_path, "schemaVersion": acc.get("schemaVersion"), "generatedAt": acc.get("generatedAt"), "acceptance": acc.get("acceptance"), "deployment": acc.get("deployment"), "evidenceRun": acc.get("evidenceRun"), "failed_ids": [f.get("id") for f in (acc.get("failed") or []) if isinstance(f, dict)]}
    except Exception as exc:
        out["acceptance_latest"] = {"status": "probe_failed", "error": str(exc)[:200]}
else:
    out["acceptance_latest"] = {"status": "unavailable", "path": acc_path}
if os.path.islink("/var/www/pantheon-dev-fe") or os.path.exists("/var/www/pantheon-dev-fe"):
    out["fe_symlink_target"] = os.path.realpath("/var/www/pantheon-dev-fe")
containers, override_paths = {}, set()
for name in ("pantheon-openclaw-gateway-1", "pantheon-openclaw-gateway-adapter-1", "pantheon-operator-bff-1"):
    r = run(["sudo", "docker", "inspect", name], timeout=15)
    if r["rc"] != 0:
        containers[name] = {"status": "probe_failed", "error": r["err"]}; continue
    c = json.loads(r["out"])[0]
    img_id = c.get("Image", "")
    ir = run(["sudo", "docker", "image", "inspect", img_id], timeout=15)
    img = json.loads(ir["out"])[0] if ir["rc"] == 0 else {}
    clabels, ilabels = (c.get("Config") or {}).get("Labels") or {}, (img.get("Config") or {}).get("Labels") or {}
    allow_c = {k: clabels[k] for k in sorted(clabels) if k.startswith(("com.docker.compose.", "org.opencontainers.", "com.pantheon."))}
    allow_i = {k: ilabels[k] for k in sorted(ilabels) if k.startswith(("org.opencontainers.", "com.pantheon."))}
    for cfg_f in str(allow_c.get("com.docker.compose.project.config_files", "")).split(","):
        if cfg_f.endswith(".json") and os.path.exists(cfg_f): override_paths.add(cfg_f)
    st = c.get("State") or {}
    containers[name] = {
        "status": "verified", "container_id": c.get("Id", "")[:12], "container_full_id": c.get("Id", ""),
        "created": c.get("Created"), "state": {"status": st.get("Status"), "health": (st.get("Health") or {}).get("Status"), "started_at": st.get("StartedAt"), "restart_count": c.get("RestartCount")},
        "config_image": (c.get("Config") or {}).get("Image"), "image_id": img_id, "image_created": img.get("Created"),
        "image_repo_tags": img.get("RepoTags") or [], "image_repo_digests": img.get("RepoDigests") or [],
        "compose_config_hash": allow_c.get("com.docker.compose.config-hash"), "compose_config_files": allow_c.get("com.docker.compose.project.config_files"), "image_labels": allow_i,
    }
out["containers"] = containers
ov_sum = {}
for ov_path in sorted(override_paths):
    try:
        svcs = (json.load(open(ov_path, encoding="utf-8")).get("services") or {})
        ov_sum[ov_path] = {k: {"image": (svcs.get(k) or {}).get("image"), "pull_policy": (svcs.get(k) or {}).get("pull_policy")} for k in ("openclaw-gateway", "openclaw-gateway-adapter", "operator-bff") if k in svcs}
    except Exception as exc:
        ov_sum[ov_path] = {"error": str(exc)[:160]}
out["compose_override_summary"] = ov_sum
if inject in ("gateway_probe", "all"):
    out["gateway_probe"] = {"status": "probe_failed", "error": "injected_fault:gateway_probe"}
else:
    gw_r = run(["sudo", "docker", "exec", "-i", "pantheon-openclaw-gateway-1", "node", "-e", base64.b64decode("__GW_JS_B64__").decode("utf-8")], timeout=30)
    out["gateway_probe"] = json.loads(gw_r["out"]) if gw_r["rc"] == 0 else {"status": "probe_failed", "error": gw_r["err"] or f"rc={gw_r['rc']}"}
if inject in ("adapter_probe", "all"):
    out["adapter_probe"] = {"status": "probe_failed", "error": "injected_fault:adapter_probe"}
else:
    ad_r = run(["sudo", "docker", "exec", "-i", "pantheon-openclaw-gateway-adapter-1", "python3", "-c", base64.b64decode("__AD_PY_B64__").decode("utf-8")], timeout=25)
    out["adapter_probe"] = json.loads(ad_r["out"]) if ad_r["rc"] == 0 else {"status": "probe_failed", "error": ad_r["err"] or f"rc={ad_r['rc']}"}
print(json.dumps(out))
'''


def build_remote_collector_py() -> str:
    gw_b64 = base64.b64encode(_GATEWAY_PROBE_JS.encode("utf-8")).decode("ascii")
    ad_b64 = base64.b64encode(_ADAPTER_PROBE_PY.encode("utf-8")).decode("ascii")
    return _REMOTE_COLLECTOR_TEMPLATE.replace("__GW_JS_B64__", gw_b64).replace("__AD_PY_B64__", ad_b64)


def collect_raw_from_managed_dev(
    *, target_host: str, ssh_user: str, ssh_key: str, known_hosts: str,
    bff_url: str, fe_url: str, inject_fault: str = "",
) -> dict[str, Any]:
    """Collect raw allowlisted probe payload from managed dev (strictly read-only)."""
    observed_at = utc_now()
    bff = {"status": "probe_failed", "error": "injected_fault:bff_version"} if inject_fault in ("bff_version", "all") else http_get_json(f"{bff_url.rstrip('/')}/bff/version")
    fe = {"status": "probe_failed", "error": "injected_fault:fe_manifest"} if inject_fault in ("fe_manifest", "all") else http_get_json(f"{fe_url.rstrip('/')}/deployment.json")
    if inject_fault in ("remote_host", "all"):
        remote: dict[str, Any] = {"status": "probe_failed", "error": "injected_fault:remote_host"}
    else:
        cmd = [
            "ssh", "-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", f"UserKnownHostsFile={os.path.expanduser(known_hosts)}", "-o", "StrictHostKeyChecking=yes",
            "-i", os.path.expanduser(ssh_key), f"{ssh_user}@{target_host}", f"P0A_INJECT_FAULT={inject_fault} python3 -",
        ]
        try:
            proc = subprocess.run(cmd, input=build_remote_collector_py(), capture_output=True, text=True, timeout=60)
            remote = {"status": "ok", "body": json.loads(proc.stdout)} if proc.returncode == 0 else {"status": "probe_failed", "error": (proc.stderr or proc.stdout).strip()[:240]}
        except Exception as exc:
            remote = {"status": "probe_failed", "error": str(exc)[:240]}
    return {
        "observed_at": observed_at, "environment": f"managed-dev ({target_host})",
        "inject_fault": inject_fault or None, "bff_version": bff, "fe_manifest": fe, "remote": remote,
    }
