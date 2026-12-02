# PERSONA-TOOL-P0-B-20261201 — Session-Bound Persona Capability Snapshot

- **Task ID**: `PERSONA-TOOL-P0-B-20261201`
- **Owner / Reviewer**: `Antigravity` / `Codex` (cross-family independent review)
- **Design PR**: [#8196](https://github.com/ajoe734/pantheon/pull/8196)
- **Base `dev` SHA**: `c0a4710b9` (includes merged `BFF-RISK-RUNTIME-CAPABILITY-20261201` #8169 `efd3bd5ee`)
- **Requirements / Cases**: `REQ-002`, `REQ-014`, `REQ-016` | `V02`, `V04`, `S01`, `T01`
- **Delivery States**: `merged=false` | `deployed=false` | `accepted=false`

## Summary of Delivered Surface

1. **Governed Tool Profile & Rolling Compatibility** (`integrations/openclaw/persona_agent_sync.py`):
   - Added `persona_capability_snapshot` (`PERSONA_TOOL_PROFILE_REVISION="persona-tool-profile-v2"`) alongside `read`, `persona_memory_recall`, `persona_mental_model_read`, and `persona_proposal_submit`.
   - Preserved `allow_legacy=True` for v1 3-tool profiles during rolling upgrade while enforcing every deny/exec lock.
2. **Gateway Plugin** (`integrations/openclaw/plugins/pantheon-persona-tools/`):
   - Registered `persona_capability_snapshot` in `openclaw.plugin.json` and `src/index.ts`.
   - Replaced agent-only `before_tool_call` allowlist caching with session-scoped caching (`agentId:sessionKey`) so warm `daily_cycle` state cannot widen concurrent `panel_interpretation` sessions (V02).
3. **Broker Projection & Adapter HTTP Wiring** (`services/openclaw-gateway-adapter/persona_tool_broker.py`, `main.py`):
   - Extended `POST /api/openclaw-adapter/agents/persona-tools/runs` (`PersonaToolRunRegistration`) with optional `tenant_id`, `snapshot_id`, and `profile_revision` (retaining 100% backwards compatibility with 3-field legacy payloads).
   - Wired `_PERSONA_TOOL_BROKER` with `http_capability_get` (Persona owner) and `_persona_gateway_catalog_get` (live authenticated Gateway `config.get` RPC — never using the operator `ToolWorkflowBridge` degraded allowlist).
   - Replaced implicit proposal fallthrough in `_execute` with explicit tool dispatch and fail-closed `unknown_tool` refusal.
   - Separated `effective`, `requestable`, and `unknown_or_degraded`, bound historical sessions to their original `snapshot_id`, enforced HMAC-signed session-bound pagination cursors, and failed closed on Gateway/owner outages, disabled plugin, pin mismatch, or revocation.
4. **Persona Owner Readback** (`services/persona/write_owner.py`):
   - Extended `GET /api/personas/{persona_id}/action-capability` with explicit `snapshot_id` lookup, tenant ownership verification, and disclosable tenant-scoped `requestable_capabilities` filtering with zero leaked counts.
5. **BFF Catalog Compatibility** (`services/control-plane/bff/tools_integrations/capability_catalog.py`):
   - Added `persona_capability_snapshot` description so `/bff/tools` and `/bff/personas/{id}/tools` remain aligned with `PERSONA_AGENT_TOOL_PROFILE` (merged #8169).

## Current Blocker Before PR Handoff (`RES-P0B-001`)

All in-contract suites pass (780+ Python tests + 20/20 TypeScript plugin tests + `check_storage_manifest.py` + `ci_test_inventory.py check`).
One out-of-contract test file from merged `#8169` — `services/control-plane/bff/tests/test_risk_runtime_capability.py:61` — still hardcodes `assert len(capability_catalog.tool_records()) == 4` inside a fresh-process import-order subprocess (while lines 161 and 182-183 of the same file already dynamically validate the 5-tool profile and pass).

Awaiting a 1-file Human/Ops `artifact-contract add` for `services/control-plane/bff/tests/test_risk_runtime_capability.py` before updating line 61, finalizing the PR, and handing off to `Codex`.

See [evidence.json](evidence.json) for full reuse/refactor/delete matrix, runtime budget, negative samples, verification commands, and residual findings.
