# PERSONA-TOOL-P0-A-20261201 — Deployed OpenClaw Runtime & Effective Tools Evidence

- **Task ID**: `PERSONA-TOOL-P0-A-20261201`
- **Owner / Reviewer**: `Antigravity` / `Claude` (cross-family independent review)
- **Design PR**: [#8196](https://github.com/ajoe734/pantheon/pull/8196)
- **Branch Base**: `dev` (`acb284207`)
- **Delivery States**: `merged=false` | `deployed=false` (managed dev live runtime observed read-only at `03152507e` / Root `46783411267`, `acceptance/latest.json=failed` -> `deployed, not accepted`) | `accepted=false`
- **Requirements / Cases**: `REQ-001`, `REQ-014`, `REQ-016` | `V01`, `V02`, `V04`, `T01`

## 1. Deployed Release & Image Provenance (Managed Dev `pantheon-dev-deploy` / `35.194.154.62`)

Captured read-only at `2026-12-02T03:23:08Z` with zero runtime mutations (`openclaw.json` size & mtime unchanged, 0 container restarts).

| Surface | Repo Pin | Managed Dev Observed | Match |
|---|---|---|---|
| Pantheon Backend SHA | Current `dev` | `03152507ee1dc5082545de37e78b81cfd108f933` (Root `46783411267`, FE `78b7d39fb`) | Verified |
| Gateway Image Tag | `pantheon-openclaw-gateway:2026.7.1` | `pantheon-openclaw-gateway:2026.7.1` (`sha256:fe74b4e3...`, built `2026-12-02T01:15:36Z`, local build digest only) | Verified |
| Upstream OpenClaw Tag / Commit | `v2026.7.1` / `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4` | OCI labels `2026.7.1` / `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`; `OpenClaw 2026.7.1` | Verified |
| Gateway Node / CLIs | Node 24, Claude `2.1.216`, Gemini `0.51.0` | Node `v24.16.0`, Claude `2.1.216 (Claude Code)`, Gemini `0.51.0` | Verified |
| Gateway Plugin `pantheon-persona-tools` | Bundled stock plugin, 3 tools, 1 hook | `v1.0.0`, `loaded`, `enabled=true`, `origin=bundled`, `hookCount=1`, tools `[persona_memory_recall, persona_mental_model_read, persona_proposal_submit]`, `dist/src/index.js` SHA256 `b86aed5c...` | Verified |
| Adapter Image | `services/openclaw-gateway-adapter/Dockerfile` | `pantheon-openclaw-gateway-adapter:latest` (`sha256:e6171466...`, built `2026-12-02T01:19:41Z`, `image_labels={}`) | Verified (residual: `RES-P0A-003`) |
| Adapter OpenClaw CLI / Node / CLIs | `OpenClaw 2026.7.1`, Codex `0.136.0`, Claude `2.1.161` | `OpenClaw 2026.7.1` (isolated Node `v24.16.0`), system Node `v20.19.2`, `codex-cli 0.136.0`, `2.1.161 (Claude Code)`, `Python 3.12.16` | Verified |
| Execution Safety Flags | All fail-closed (`false`) | `PAPER=false`, `LIVE=false`, `CANARY=false`, `PRODUCTION_BROKER=false`, `CAPITAL_BINDING=false` | Verified |

## 2. Per-Purpose Effective Tool Surface Matrix

| Purpose | Agents Observed | Actual Provider / Harness | Effective Session Tool IDs | Sandbox | Native Discovery / Delegation | Status |
|---|---|---|---|---|---|---|
| `daily_cycle` | 4 active enrolled (`persona-2448...`, `persona-ee71...`, `persona-6507...`, `persona-risk-officer`) | `openclaw-embedded`: `anthropic/claude-opus-4-8`, `openai-api/gpt-6.2-sol`, `openai-api-2/gpt-6.2-sol` | `read`, `persona_memory_recall`, `persona_mental_model_read`, `persona_proposal_submit` (identical across all 3 embedded providers in `systemPromptReport`) | `mode=off, sandboxed=false` | Upstream 2026.7.1 supports embedded `tools.toolSearch` (`code`/`tools`/`directory`) & `sessions_spawn`/`sessions_yield`/`subagents`; currently **unconfigured/disabled** for personas | `verified` (profile) / `unavailable` (native search & spawn) |
| `panel_interpretation` | Same `persona-*` agent via broker `purpose=panel_interpretation` | `openclaw-embedded:anthropic/claude-opus-4-8` | Gateway exposes 4 tools; broker enforces **`persona_memory_recall` only** (committee scope + facts bank; refuses `persona_mental_model_read`, `persona_proposal_submit`) | `mode=off, sandboxed=false` | `not_supported` (recall-only pre-meeting read) | `verified` (see `RES-P0A-002` for historical 2026-11-23..24 `memory_http_403`) |
| `consultation` | 6 `consult-<sha12>-<persona_id>` agents | `openclaw-embedded:anthropic/claude-opus-4-8` | `[]` (**verified empty** in `systemPromptReport` + `tools.deny=["*"]`, `skills=[]`, `memorySearch.enabled=false`, `contextInjection="never"`) | `mode=off, sandboxed=false` | `not_supported` (deny-all) | `verified` |
| `research_child` | None provisioned (`0` matching agents) | `unprovisioned` | `none` | `unprovisioned` | `unavailable` (pending P0-C provisioning) | `unavailable` |

## 3. Runner Compatibility & Comparison with `OPENCLAW-CLI-TOOLSEARCH-ONLY-20261009`

- **Active embedded runners (`anthropic/*`, `openai-api/*`, `openai-api-2/*`)**: Confirmed testable path for P0-C. Live Gateway `/app/dist/` includes embedded `tools.toolSearch` (`code` -> `tool_search_code`; `tools`/`directory` -> `tool_search`, `tool_describe`, `tool_call`) and subagent tools (`agents_list`, `sessions_spawn`, `sessions_yield`, `subagents` — already observed live in `main`'s `systemPromptReport`). Currently `cfg.tools` is empty (`tools.toolSearch=null`, `mcp=false`) and persona `tools.allow` excludes them.
- **`claude-cli` CLI backend**: Still carries `--tools ToolSearch --allowedTools mcp__openclaw__*` from `OPENCLAW-CLI-TOOLSEARCH-ONLY-20261009`, but applies **only** to `claude-cli` (not active embedded runners). `scripts/openclaw-configure-shared-model-pool.sh` explicitly refuses CLI-runtime models for Persona chains because CLI backends lack host identity for brokered persona tools (confirmed by historical `claude-cli` persona sessions showing only `persona_proposal_submit`). **Verdict: `not_supported`, keep excluded.**
- **Codex plugin (`openai/*`)**: Uses a separate native Codex dynamic tool namespace (`openclaw`, `ALWAYS_DIRECT_DYNAMIC_TOOL_NAMES = [agents_list, sessions_spawn, sessions_yield]`). Zero active persona Codex sessions observed on dev. **Verdict: `unknown`, keep closed until separately verified in P0-C.**

## 4. Reproducibility, Digest-Referenced Summaries & Fault Injection (V04 / DoD)

Bulky full JSON reports are kept out of git and referenced by SHA-256 digest in committed summaries (`<400` lines each per `scripts/git/diff_budget.py`):
- Live capture full report (`55,890` bytes, `23` observations): SHA-256 `68be10c919aa6dc1b307707ee6b66deb331068e132de81d0a1f16698c7e886d7` -> [live_probe_summary.json](live_probe_summary.json)
- Fault-injection full report (`14,453` bytes, `4` observations, exit `1`): SHA-256 `bbb8312799dd7f9115571a54b0d7fc83da72af8bbc19d5934b4690bbfe0d4431` -> [fault_injection_summary.json](fault_injection_summary.json)

```bash
# Unit, negative, fault-injection, summary-digest & redaction tests
.venv-pantheon/bin/python3 -m pytest -q \
  docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/test_probe_openclaw_p0_a.py

# Live read-only managed dev capture (exit 0)
python3 docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/probe_openclaw_p0_a.py \
  --json-out /tmp/p0a_live_probe.json \
  --summary-out docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/live_probe_summary.json

# Intentional read-only probe interruption (exit 1; all 4 purposes -> status=unknown, spawn_result=probe_failed)
python3 docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/probe_openclaw_p0_a.py \
  --inject-fault gateway_probe \
  --json-out /tmp/p0a_fault_probe.json \
  --summary-out docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/fault_injection_summary.json
```

See [evidence.json](evidence.json) for full legacy inventory, runtime budget (`0` recurring jobs / `0` persistent writers), verification log, and 6 structured residual findings (`RES-P0A-001`..`RES-P0A-006`).
