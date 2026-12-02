# PERSONA-TOOL-P0-B-20261201 — Session-Bound Persona Capability Snapshot

- **Task ID**: `PERSONA-TOOL-P0-B-20261201`
- **Owner / Reviewer**: `Antigravity` / `Codex` (cross-family independent review)
- **Design PR**: [#8196](https://github.com/ajoe734/pantheon/pull/8196)
- **Base `dev` SHA**: `ef7bf6076` (includes merged `BFF-RISK-RUNTIME-CAPABILITY-20261201` #8169 `efd3bd5ee` and #8240 `ef7bf6076`)
- **Requirements / Cases**: `REQ-002`, `REQ-014`, `REQ-016` | `V02`, `V04`, `S01`, `T01`
- **Delivery States**: `merged=false` | `deployed=false` | `accepted=false`

## Summary of Delivered Surface

1. **Governed Tool Profile & Rolling Compatibility** (`integrations/openclaw/persona_agent_sync.py`):
   - Added `persona_capability_snapshot` (`PERSONA_TOOL_PROFILE_REVISION="persona-tool-profile-v2"`) alongside `read`, `persona_memory_recall`, `persona_mental_model_read`, and `persona_proposal_submit`.
   - Preserved `allow_legacy=True` for v1 3-tool profiles during rolling upgrade while enforcing every deny/exec lock.
2. **Gateway Plugin** (`integrations/openclaw/plugins/pantheon-persona-tools/`):
   - Registered `persona_capability_snapshot` in `openclaw.plugin.json` and `src/index.ts`.
   - Replaced agent-only `before_tool_call` allowlist caching with session-scoped caching (`agentId:sessionKey`) so warm `daily_cycle` state cannot widen concurrent `panel_interpretation` sessions (V02).
3. **Actual Daily Caller & Broker Client Wiring** (`integrations/openclaw/persona_ooda_runtime.py`, `services/persona/persona_cycle_controller.py`):
   - Extended `AdapterToolBrokerClient.register_run` with optional `tenant_id`, `snapshot_id`, and `profile_revision` on the single `POST /api/openclaw-adapter/agents/persona-tools/runs` path while preserving exact 3-field legacy payloads.
   - Added `CycleOwners.run_capability_binding` reusing `persona_owner` and the persistent capability snapshot owner so daily `_brokered_turn` passes owner-authenticated `tenant_id` and original recorded `snapshot_id`/`profile_revision` (failing closed when owner evidence is missing/mismatched/cross-tenant, and keeping 3-arg test stubs compatible).
4. **Live Gateway Policy, Broker Projection & Bounded Store** (`services/openclaw-gateway-adapter/persona_tool_broker.py`, `main.py`, `docs/operations/storage-manifest.json`):
   - Wired `_persona_gateway_catalog_get` to live Gateway `tools.effective` (enriched from live `tools.catalog` when needed) + `config.get`, enforcing full layered Gateway/plugin/defaults/agent/`byProvider`/sandbox policy with zero adapter-local identity fabrication; `PersonaToolBroker` fails closed on unknown runtime `server_id`/`version`/`schema_digest` (`runtime_identity_unverified`).
   - Added real SQLite DELETE TTL pruning (`run_ttl_seconds=3600s`) and hard row caps (`MAX_RUNS = 500`, `MAX_CALLS = 10000`) on `register`, `find_for_session`, and `run_record`, and reconciled only the three broker entries in `docs/operations/storage-manifest.json` (`sqlite_connect:persona_tool_broker.py` and `table:runs` marked `bounded`; shared `table:calls` coordinated with RC3 WP3.1 without touching Source Ingest entries).
5. **Persona Owner Readback & BFF Catalog Alignment** (`services/persona/write_owner.py`, `services/control-plane/bff/tools_integrations/capability_catalog.py`, `test_risk_runtime_capability.py`, and related BFF contract tests):
   - Extended `GET /api/personas/{persona_id}/action-capability` with explicit `snapshot_id` lookup, tenant ownership verification, and disclosable tenant-scoped `requestable_capabilities` filtering with zero leaked counts.
   - Aligned `/bff/tools` and fresh-process import-order checks with `PERSONA_AGENT_TOOL_PROFILE['allow']` (merged #8169).

## Verification Summary (on top of `origin/dev` `ef7bf6076`)

- **1,466 Python pytest passes** across core broker/sync/adapter/OODA/risk/consult (202 passed, 4 skipped), adapter main/bridge/compose (224 passed, 35 subtests), daily cycle/meeting actions/pool autonomy (281 passed), BFF catalog/privacy/tools (188 passed), control-plane persona/owner roles/plugin rollback/mental models (275 passed, 4 skipped, 3 subtests), persona enrollment/provisioning (114 passed), BFF capability/OpenClaw ops (39 passed), and CI suite bounds/tenant fallback audit (143 passed, 1 skipped).
- **20/20 TypeScript plugin tests** + `tsc --noEmit` clean (`integrations/openclaw/plugins/pantheon-persona-tools`).
- **Storage manifest, CI inventory, and diff budget**: `check_storage_manifest.py` (382 entries, 0 failures; `bounded=30`, `unreviewed=333`), `unittest scripts.test_check_storage_manifest` (11 OK), `ci_test_inventory.py check` (OK), and `diff_budget.py` (exit 0).

See [evidence.json](evidence.json) for full Codex REJECT closure mapping, reuse/refactor/delete matrix, runtime budget, negative samples, verification commands, and residual findings.
