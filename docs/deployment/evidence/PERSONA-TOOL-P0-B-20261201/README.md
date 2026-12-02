# PERSONA-TOOL-P0-B-20261201 — Session-Bound Persona Capability Snapshot

- **Task ID**: `PERSONA-TOOL-P0-B-20261201`
- **Owner / Reviewer**: `Antigravity` / `Codex` (cross-family independent review)
- **Design PR**: [#8196](https://github.com/ajoe734/pantheon/pull/8196)
- **Base `dev` SHA**: `6e07148e1` (includes merged `BFF-RISK-RUNTIME-CAPABILITY-20261201` #8169 `efd3bd5ee`)
- **Requirements / Cases**: `REQ-002`, `REQ-014`, `REQ-016` | `V02`, `V04`, `S01`, `T01`
- **Delivery States**: `merged=false` | `deployed=false` | `accepted=false` | `production_gateway_positive_path_verified=false`

## Unavailable Upstream Prerequisite (`PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43`)

No verified usable production Gateway positive path (`effective != []`) is claimed against the pinned deployed OpenClaw commit `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4` (`v2026.7.1`):

- Upstream `ToolsEffectiveEntrySchema` (`src/agents/tools-effective-inventory.types.ts`) and `ToolCatalogEntrySchema` (`packages/gateway-protocol/src/schema/agents-models-skills.ts`, `src/gateway/server-methods/tools-catalog.ts`) both set `additionalProperties: false` and omit per-tool `parameters`/`schema_digest` and per-plugin `version`.
- Existing `status` RPC (`src/commands/status.summary.ts`) returns live `runtimeVersion` (`"2026.7.1"`) only; no existing core Gateway RPC in `src/gateway/methods/core-descriptors.ts` exposes per-tool runtime schemas or plugin versions.
- `_persona_gateway_catalog_get` queries only genuine `2d2ddc43` RPCs (`config.get`, `tools.effective`, best-effort `status`), never synthesizes identity from adapter constants, and `PersonaToolBroker._capability_snapshot` intentionally **fails closed** (`effective=[]`, all 5 tools in `unknown_or_degraded` with `availability_status="unknown"`, `reason="runtime_identity_unverified"`, `invocable=false`) against exact `2d2ddc43` responses.
- Broker/owner HTTP and daily-caller positive-path tests use explicitly labeled contract test doubles modeling that unavailable runtime schema/version prerequisite, kept strictly separate from the exact `2d2ddc43` production-reader tests.

## Summary of Delivered Surface

1. **Governed Tool Profile & Rolling Compatibility** (`integrations/openclaw/persona_agent_sync.py`): added `persona_capability_snapshot` (`persona-tool-profile-v2`) with rolling `allow_legacy=True` compatibility and all deny/exec locks intact.
2. **Gateway Plugin** (`integrations/openclaw/plugins/pantheon-persona-tools/`): registered `persona_capability_snapshot` and replaced agent-only `before_tool_call` caching with session-scoped caching (`agentId|sessionKey`, V02).
3. **Daily Caller & Broker Client Wiring** (`integrations/openclaw/persona_ooda_runtime.py`, `services/persona/persona_cycle_controller.py`): extended `AdapterToolBrokerClient.register_run` with optional `tenant_id`/`snapshot_id`/`profile_revision` (preserving exact 3-field legacy payloads) and wired `CycleOwners.run_capability_binding` in `_brokered_turn`.
4. **Live Gateway Policy, Broker Projection & Bounded Store** (`services/openclaw-gateway-adapter/main.py`, `persona_tool_broker.py`, `docs/operations/storage-manifest.json`):
   - Aligned `_persona_gateway_catalog_get` strictly with pinned `2d2ddc43` RPCs (`config.get`, `tools.effective`, `status`), removing the dead `tools.catalog` enrichment fallback and unsupported `gatewayVersion`/`gatewayDigest` reads while enforcing full layered Gateway/plugin/defaults/agent/`byProvider`/sandbox policy and keeping fail-closed `runtime_identity_unverified`.
   - Added real SQLite DELETE TTL pruning (`run_ttl_seconds=3600s`) and hard row caps (`MAX_RUNS = 500`, `MAX_CALLS = 10000`) and reconciled the three broker entries in `docs/operations/storage-manifest.json`.
5. **Persona Owner Readback, BFF Catalog & Test Isolation** (`services/persona/write_owner.py`, `services/control-plane/bff/tools_integrations/capability_catalog.py`, `test_risk_runtime_capability.py`, `test_trading_persona_agent_adapter.py`):
   - Extended `GET /api/personas/{persona_id}/action-capability` with explicit `snapshot_id` lookup, tenant verification, and disclosable tenant-scoped `requestable_capabilities` filtering.
   - Aligned `/bff/tools` and fresh-process import-order checks with `PERSONA_AGENT_TOOL_PROFILE['allow']` (#8169).
   - Fixed pre-existing non-thread-safe `urllib.request.urlopen` patch inside concurrent threads in `test_trading_persona_agent_adapter.py:207` that caused Codex's 87-failure mixed batch (`RES-P0B-006`).

## Verification Summary (on top of `origin/dev` `6e07148e1`)

- **Mixed suite (exact Codex batch)**: `broker + sync + adapter + OODA + BFF-risk + controller` -> **255 passed, 4 skipped, 0 failed** (`175.06s`).
- **Isolated full controller suite**: `test_persona_cycle_controller.py` -> **121 passed** (`124.72s`; no hang).
- **BFF catalog & adapter `test_main`**: **188 passed, 35 subtests passed** (`24.37s`).
- **Bridge, compose, consult & memory credential**: **149 passed** (`25.74s`); **owner roles & plugin rollback**: **30 passed, 4 skipped** (`18.18s`).
- **TypeScript plugin**: `npm run typecheck && npm test` -> **20/20 passed**, `tsc --noEmit` clean.
- **Guards**: `check_storage_manifest.py` (382 entries, 0 failures; `bounded=30`, `unreviewed=333`), `unittest scripts.test_check_storage_manifest` (11 OK), `ci_test_inventory.py check` (OK), and `diff_budget.py` (exit 0).

See [evidence.json](evidence.json) for full Codex REJECT closure mapping, unavailable prerequisite details, reuse/refactor/delete matrix, runtime budget, negative samples, and residual findings (`RES-P0B-002`..`RES-P0B-006`).
