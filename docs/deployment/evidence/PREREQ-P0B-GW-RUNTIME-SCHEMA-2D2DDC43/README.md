# PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43 — Session Runtime Tool Schema & Loaded Version Reader

- **Task ID**: `PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43`
- **Owner / Reviewer**: `Antigravity` / `Codex` (cross-family independent review)
- **Work Package / Parent**: RC2 WP2.3 · `PERSONA-TOOL-P0-B-20261201` ([#8242](https://github.com/ajoe734/pantheon/pull/8242), `RES-P0B-005`)
- **Base `dev` SHA**: `4686b0c816501819a651e2fa93841a3b0c40f611`
- **Delivery States**: `merged=false` | `deployed=false` | `accepted=false` | `real_pinned_gateway_e2e_verified=true` | `hosted_dev_verified=false`

## Summary of Fix

Repaired the missing runtime schema/version reader for `pantheon-persona-tools` on pinned OpenClaw `2026.7.1` (`2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`) without adding any alternate catalog, adapter constants, dispatcher, or global grant:

1. **Plugin (`integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`)**:
   - Reads host-provided `OpenClawPluginApi.id` and `OpenClawPluginApi.version` (never hardcoded or read from disk).
   - Registers an `llm_input` hook observing the exact post-normalization `event.tools` array reaching the model for `(hostPluginId|hostPluginVersion|agentId|sessionKey|runId)` (hoisted across boot/pre-warmed plugin registries, LRU-capped at 500, TTL 300s), strictly filtered to `PANTHEON_TOOLS` (ignoring core `read` and MCP/foreign entries).
   - Reuses the single `TOOL_SPECS` runtime tool definition in the session tool factory and carries narrow `plugin_runtime` metadata ONLY on existing authenticated `persona_capability_snapshot` `/authorize` (`provenance="llm_input_observed"`) and `/call` (`provenance="tool_factory_registered"`) requests.
2. **Adapter & Broker (`services/openclaw-gateway-adapter/main.py`, `persona_tool_broker.py`)**:
   - Preserves genuine `source` and `plugin_id` from pinned `2d2ddc43` `tools.effective` in `_persona_gateway_catalog_get`.
   - Persists bounded `runtime_meta` (`<= 32768` bytes) on the existing one-time `authorizations` SQLite row (deleted immediately on first use in `/call`, TTL 600s, cap 2000).
   - Validates identity binding (`agent_id`, `session_key`, `run_id`), `plugin_id == "pantheon-persona-tools"`, non-empty `plugin_version`, freshness (`<= 300s`), cross-instance version equality, and recomputed canonical SHA-256 `schema_digest`.
   - Enriches ONLY `tools.effective` entries where `source == "plugin"` and `plugin_id == "pantheon-persona-tools"`; fails closed to `unknown` (`runtime_identity_unverified`, `invocable=False`) for core/MCP tools, factory-only provenance without `llm_input_observed`, missing/stale/split-version/tampered metadata, unavailable Gateway, or revoked Persona.
3. **Executable Probe & PR #8300 Review Remediation (`services/openclaw-gateway-adapter/tests/persona_tool_runtime_schema_probe.py`)**:
   - **P1**: Relocated executable probe out of `docs/deployment/evidence/` into declared task artifact `services/openclaw-gateway-adapter/tests/`; `diff_budget.py` exits `0` with evidence files well under the 400-line cap.
   - **P2**: Hardened `--mode hosted-readonly` to validate expected served identities (`/bff/version`, FE `/deployment.json` HTTP 200 + `deploymentState` + `bffCommit`/`frontendSha` parity), bound session runtime schema/version/digest (`llm_input_observed` + recomputed canonical SHA-256), independent Persona owner `/action-capability` readback, and optional broker `run_record` readback. Fails closed (`exit 1`) on unavailable or mismatched configured targets and explicitly skips (`exit 77`) when required evidence is unavailable; version-only HTTP 200 can never pass. Covered by 8 unit tests in `test_persona_tool_runtime_schema_probe.py`.

## Real Pinned OpenClaw `2026.7.1` Gateway E2E Proof

Executed `services/openclaw-gateway-adapter/tests/persona_tool_runtime_schema_probe.py --mode local-gateway-e2e` against `ghcr.io/openclaw/openclaw:2026.7.1@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c` (`exit 0`):

- **Standard daily session (`persona-alpha` / `tenant-alpha`)**: all 4 `pantheon-persona-tools` entries verified `effective` (`version="1.0.0"`, `schema_provenance="llm_input_observed"`, `schema_transformed=false`, `recall_schema_digest="sha256:9cd7cf5322027c4b0650ec7d2e0089102a18a1b4cdf318d264267bccc697db07"`); exact `snapshot_id="snap-alpha-live-v1"` matched across tool result, broker `run_record`, and independent Persona owner HTTP readback; core `read` remained `unknown` (`runtime_identity_unverified`).
- **Runner schema transformation (`persona-beta` / `tenant-beta`, Gemini compat)**: real OpenClaw runner stripped `additionalProperties` and `maxLength`; reader reported `schema_transformed=true` with exact stripped schema and recomputed `recall_schema_digest="sha256:d68d7ae461944837f5778a9f5b2f74f91d230171249c5ea9c48333411979bd0b"`.
- **Concurrent `panel_interpretation` refusal**: blocked on live Gateway with `tool_not_allowed_for_purpose`.
- **Live plugin version bump (`1.0.0` -> `1.0.1`)**: Gateway #2 immediately reported `version="1.0.1"` from `OpenClawPluginApi.version`.

## Verification Summary (on `origin/dev` `4686b0c81`)

- Plugin TypeScript: `npm run typecheck && npm run build && npm test` -> **24/24 passed**, `tsc --noEmit` clean.
- Probe & broker unit suites: **53 passed, 4 skipped** (`12.51s`), including all 8 hosted-readonly fail-closed/skip/pass tests.
- Adapter tests (`probe`, `memory_credential`, `consultation_meeting_rounds`): **72 passed** (`12.95s`).
- OpenClaw sync/OODA/adapter & plugin rollback: **88 passed, 4 skipped** (`17.09s`).
- Persona owner roles/health & BFF capability catalog: **83 passed** (`25 + 58`).
- Real pinned OpenClaw `2026.7.1` Gateway E2E probe: **4/4 scenarios passed** (`exit 0`); `--mode hosted-readonly` explicitly skips with `exit 77` when unconfigured.
- Guards: `diff_budget.py` (`exit 0`, 0 violations), `check_storage_manifest.py` (`386` entries, `0` failures), `unittest scripts.test_check_storage_manifest` (`11 OK`), `ci_test_inventory.py check` (`OK`), `git diff --check` (`exit 0`).

See [evidence.json](evidence.json) for full runtime budget, single-source/consumer audit, verification log, and handoff instructions to the existing `PERSONA-TOOL-P0-B-20261201` hosted owner.
