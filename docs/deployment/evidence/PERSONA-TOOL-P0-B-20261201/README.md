# PERSONA-TOOL-P0-B-20261201 — Session-Bound Persona Capability Snapshot

- **Task ID**: `PERSONA-TOOL-P0-B-20261201` (Task Generation 20 / Gen 7 evidence-only closeout PR)
- **Owner / Reviewer**: `Antigravity` / `Claude` (cross-family independent review; prior source PR [#8451](https://github.com/ajoe734/pantheon/pull/8451) owned by `Antigravity2`, reviewed by `Codex`)
- **Design PRs**: [#8196](https://github.com/ajoe734/pantheon/pull/8196) · Design v2 [#8268](https://github.com/ajoe734/pantheon/pull/8268) (`03_PROMPT_SPECIFICATIONS.md §§2–6`)
- **Base `dev` SHA**: `794ae82fae6193c3d91bea133e4478ad7be88eff` (includes all merged P0-B source PRs: Gen 2 [#8242](https://github.com/ajoe734/pantheon/pull/8242) `fd75a83a2`, schema prerequisite [#8300](https://github.com/ajoe734/pantheon/pull/8300) `9fb826f8d`, Gen 3 [#8336](https://github.com/ajoe734/pantheon/pull/8336) `9956b6032`, Gen 4 [#8407](https://github.com/ajoe734/pantheon/pull/8407) `79a2af4c2`, Gen 5 [#8436](https://github.com/ajoe734/pantheon/pull/8436) `9a93a991e`, shared CI fix [#8459](https://github.com/ajoe734/pantheon/pull/8459) `316d51359`, and Gen 6 [#8451](https://github.com/ajoe734/pantheon/pull/8451) `2ed7aac9a`)
- **Requirements / Cases**: `REQ-002`, `REQ-014`, `REQ-016` | `V02`, `V04`, `S01`, `T01`
- **Delivery States**: Product source `merged=true` (`2ed7aac9a`, `completion_tracks.functional=done`) | `deployed=true` (hosted dev release `29f8b9161`, BFF build `2026-12-07T09:14:23Z`) | `accepted=true` (`DEC07_P0B_HOSTED_TWO_TENANT_ACCEPTED`, `completion_tracks.hosted=done`) | This evidence-only closeout PR `evidence_closeout_pr_merged=false` (pending independent review by `Claude` and canonical `auto-integrator` merge)

## Hosted Dev Two-Tenant Acceptance & Evidence-Only Closeout (`DEC07_P0B_HOSTED_TWO_TENANT_ACCEPTED`)

All P0-B product and test source code is already merged on `dev` (latest source PR [#8451](https://github.com/ajoe734/pantheon/pull/8451), head `fcd23978d06ca8f6332e3e7dfe7f81bfdfc33314`, merge commit `2ed7aac9a2a14b56d55e5a278acc9956d3bf0727`, `completion_tracks.functional=done` on `2026-12-04T19:42:10Z`), deployed to hosted dev, and accepted via `DEC07_P0B_HOSTED_TWO_TENANT_ACCEPTED` (`completion_tracks.hosted=done` on `2026-12-07T14:44:37Z` by `Human/Ops`). This closeout PR changes **no product or test code** and appends only the canonical hosted acceptance receipt to `evidence.json` and this README:

- **Operator Decisions**: `2026-12-06T14:10Z` (controlled second-tenant session approved; ordinary personas untouched) and `2026-12-07T14:45Z` (owner/Gateway outage accepted via merged service-bound tests instead of inducing an outage on shared hosted dev).
- **Served Release & Container Proof**: Release `29f8b9161e163bf97c978645ef150d42a787be9e` (BFF build `2026-12-07T09:14:23Z`); SHA-256 of `write_owner.py`, `persona_policy_resolver.py`, and `persona_tool_broker.py` in `pantheon-persona-1` and `pantheon-openclaw-gateway-adapter-1` match `git show 29f8b9161`.
- **Tenant 1 (`tenant-dev`, ordinary `daily_cycle`, `2026-12-07 10:02–10:09Z`)**: All three ordinary trading personas (`persona-2448c7053e33ea48da47` / `64fee7bd-565a-4d2a-bcd7-696ae5841b24`, `persona-6507750312870d03a241` / `94514354-ea63-4ac7-b97f-41408913cc68`, `persona-ee7112a829d38b9135ac` / `9c20659c-7962-4a91-98ba-771800fa7ac4`) issued model-chosen `persona_capability_snapshot` calls (empty cursor first page accepted) and `include_schema_ref` lookups returning schema `sha256:13b019275eb2916d20190969250cc640f843dc0af1c807072b85a1af8ee49be6` under profile revision `persona-tool-profile-v2:cbf467fad325`; native `read` reported honestly in `unknown_or_degraded` (`runtime_identity_unverified`, `invocable=false`, catalog `partial`). Ordinary persona capability state remained byte-identical before and after.
- **Tenant 2 (`pantheon-dev`, pilot `persona-p0b-ro-pilot-dev`, `research_readonly`, `2026-12-07T14:38Z`)**: Two real model sessions bound to revisions `r1`/`r2` each returned only their own snapshot; the first session record stayed unchanged after `r2`; both historical snapshots remained readable with their own revision; after a revoked snapshot the owner current state is `capability_access_revoked` and new sessions bound to older active `r2` or unbound are refused at registration (`403`); cross-tenant action-capability and capability-snapshot reads return `404` with no fields in both directions; six forged-identity probes refused (unregistered session, replayed session key, out-of-profile tool, missing broker credential, call without hook authorization, unknown agent). One mis-specified driver check (`GET /api/personas/{id}` with the persona-plane service token) was noted as non-P0-B (that route takes no `X-Tenant-Id` and admits service tokens globally by design).
- **Redacted Evidence Bundle**: `ssh://chloe_ong_dev_cctech_support_com@35.194.154.62/home/chloe_ong_dev_cctech_support_com/pantheon-acceptance-evidence/PERSONA-TOOL-P0-B-20261201/two-tenant-20261207/two-tenant-acceptance-20261207.json` (`sha256:3755cda09c41fbea017fc1010a7b5942c2cd87fc87268d27affbfff57ad50361`), plus `p0b-2t-out.json`, `p0b-2t-forged.json`, and `root65-owner-finalize-20261204/bundle.json` (`sha256:1252d7409c4f837313f83c7d39e3fcaa05376a4ab4474640a051f6a13b4c22a7`).
- **One-Off Budget & Residuals**: 3 immutable snapshots, 2 broker runs (`3600s` TTL), 2 model turns; zero new recurring jobs or persistent writers. `RES-P0B-002` is satisfied by this record; `RES-P0B-003`, `RES-P0B-004`, `RES-P0B-005`, `RES-P0B-007`, and `RES-P0B-008` remain retained.

---

## Generations 5 & 6 — Hosted First-Page Cursor/WS RPC Latency Fix & Current Owner Authority (Merged in PRs #8436 & #8451)

- **Gen 5 (PR [#8436](https://github.com/ajoe734/pantheon/pull/8436), merge `9a93a991e`)**: Fixed native strict-decoder empty-string first-page cursor (`cursor=""`) and reduced Gateway registry lookup / catalog RPC latency via direct `openclaw.json` plain-JSON read and multiplexed authenticated Gateway WS v4 batching (`DEC04_P0B_FIX_HOSTED_FIRST_PAGE_AND_RPC_TIMEOUT`).
- **Gen 6 (PR [#8451](https://github.com/ajoe734/pantheon/pull/8451), merge `2ed7aac9a`)**: Aligned bound-session capability evaluation, broker tool-pin conflict enforcement, and plugin warm/cold native-read authority with `04_CAPABILITY_AND_TOOL_CONTRACTS §4` and `05_SECURITY_AND_GOVERNANCE §3`, keeping historical snapshots immutable and enforcing current owner revocation/expiry/narrowing/outage across registration, projection, authorize, and call (`DEC04_P0B_EFFECTIVE_ACCESS_CURRENT_OWNER`). See [evidence.json](evidence.json) for full Gen 5/6 verification records and review closures.

---

## Generation 4 — Bounded Snapshot-Only Owner-Verified `research_readonly` Path (`P0B_REPAIR_EXISTING_OWNER_READONLY_SESSION_TO_FINISH_ORIGINAL_AC` + `DEC04_P0B_EXISTING_RESOLVER_SCOPE_ADMITTED` + `DEC04_P0B_ORIGINAL_ORDINARY_FIXTURE_RESUME`)

Factual hosted preflight on Dev Root `47182018543` proved a configuration-only second-tenant `research_readonly` session path did not exist across `persona-svc`, `openclaw-gateway-adapter`, and `PersonaToolBroker`. Following Codex's PR #8407 reopen at `4d1127137` (`P0B_PR8407_WORKSPACE_REVIEW_FINDING`), Human/Ops admitting `services/control-plane/persona/persona_policy_resolver.py` (`DEC04_P0B_EXISTING_RESOLVER_SCOPE_ADMITTED`), and Codex2's PR #8407 reject at `8398e54ca` (P1 fail-open memory materialization on registry outage/malformed profile) plus Human/Ops admitting `services/openclaw-gateway-adapter/test_persona_memory_materialize_query.py` (`DEC04_P0B_ORIGINAL_ORDINARY_FIXTURE_RESUME`), this head delivers the snapshot-only pilot and fail-closed memory authority check through one shared policy evaluator without introducing new credentials, services, storage writers, recurring jobs, duplicate evaluators, or broad toggles:

1. **Single Shared Policy Evaluator (`services/control-plane/persona/persona_policy_resolver.py`)**:
   - Consolidated `research_readonly` evaluation directly into `evaluate_participant_action_capability` (sharing output envelope, owner health, active/lifecycle checks, receipt authority, expiry/revocation, referenced `PersonaPolicyResolver` policy resolution, and governed data health / `failed_policy_gates`), deriving the readonly tool ceiling from `PERSONA_RESEARCH_READONLY_TOOL_PROFILE["allow"]` via local import so top-level module loading remains stdlib-only.
   - Removed the duplicate `_evaluate_research_readonly_action_capability` from `services/persona/write_owner.py`; ordinary `daily_cycle`, `consultation`, and `panel_interpretation` behavior stays unchanged.
2. **Snapshot-Only Tool Profile & SOUL (`integrations/openclaw/persona_agent_sync.py`)**:
   - Removed native `read` from `PERSONA_RESEARCH_READONLY_TOOL_PROFILE` (`allow=["persona_capability_snapshot"]`; explicit `deny` includes `"read"` alongside `persona_proposal_submit`, `persona_memory_recall`, `persona_mental_model_read`, and all exec/write/web/browser tools; `exec.security="deny"`), validator `assert_persona_research_readonly_tool_profile`, deterministic revision, and `build_research_readonly_persona_soul`. Ordinary trading and legacy profiles/validators remain untouched.
3. **Persona Owner (`services/persona/write_owner.py`)**:
   - Enforced fail-closed opt-in invariants on Persona creation/patching (`metadata.research_readonly_enabled=True`, `execution_authority="none"`, explicit `tenant_id`, `lifecycle_state in {draft, research_only, frozen, retired}`, outside `consult_panel`/`agora_servant`, forbidden from advancing to `consultable`/`paper_owner`/`live_owner`) and on `scope="research_readonly"` snapshot writes (matching `tenant_id`, `"research_readonly"` capability, tool ceiling `<= {"persona_capability_snapshot"}`).
   - Kept snapshot persistence, scope-separated `PersistentCapabilitySnapshotOwner.get_for_persona`, and binding in `write_owner.py`, routing all `GET /api/personas/{id}/action-capability` evaluations (including `owner_available=False`) through `evaluate_participant_action_capability`.
4. **Gateway Provisioning, Fail-Closed Memory Materialization, Broker & Plugin (`services/openclaw-gateway-adapter/main.py`, `persona_tool_broker.py`, `plugins/pantheon-persona-tools/src/index.ts`)**:
   - Extended `POST /api/openclaw-adapter/agents/persona/ensure` with `profile_scope: Literal["ordinary", "research_readonly"] = "ordinary"`: verifies live Persona owner authorization before stamping snapshot-only `PERSONA_RESEARCH_READONLY_TOOL_PROFILE` with zero memory materialization and refuses ordinary ensure on `research_readonly` personas.
   - Hardened `POST /api/openclaw-adapter/agents/persona/memory/materialize` via `_assert_ordinary_persona_memory_authority` (closing Codex2 P1 on `8398e54ca`, commits `9d627c94b` and `d694eb4e6`): positively establishes ordinary persona authority from the Gateway registry before calling Memory API or writing workspace files (`503 PERSONA_MEMORY_MATERIALIZATION_FAILED` on registry lookup outage or non-zero CLI exit; `400 AGENT_MEMORY_POLICY_DENIED` on missing, mismatched, `research_readonly`, non-dict/non-list allow/deny, invalid, glob-denied, wildcard-denied, or `read`-denied profiles; zero Memory calls and zero workspace writes), while preserving authorized ordinary v2 and legacy v1 profiles and updating `test_persona_memory_materialize_query.py` to register a normal ordinary persona identity.
   - Added `PURPOSE_RESEARCH_READONLY = "research_readonly"` in `PersonaToolBroker` with bidirectional profile/purpose isolation, snapshot-only `RESEARCH_READONLY_PURPOSE_ALLOWED = {"persona_capability_snapshot"}`, mandatory live Persona owner verification at `register_run` and `_capability_snapshot`, and defense-in-depth refusals for native `read`, proposal submission, shared/private Memory recall, mental-model read, consultation, and forbidden tools even on direct broker calls.
   - Updated `plugins/pantheon-persona-tools/src/index.ts` `before_tool_call` session cache to track `purpose` and block native `read` on `research_readonly` sessions with 0 extra broker calls while preserving ordinary `daily_cycle` native `read` behavior.

### Generation 4 Verification Summary (Refreshed on `origin/dev` `1ef7e957a`)

- **Standalone stdlib resolver unittest (`services/control-plane/persona/test_persona_policy_resolver.py`)**: **33 tests OK** (`0.002s`, exit 0).
- **Focused adapter, materialize query, sync & broker suite**: **100 passed, 4 skipped, 0 failed** (`21.54s`, exit 0).
- **Batch 1 (sync, trading adapter, OODA, broker, memory materialize query, probe, `test_main`, BFF risk/catalog/router, owner roles/health)**: **379 passed, 4 skipped, 35 subtests passed, 0 failed** (`90.31s`, exit 0).
- **Batch 2 (bridge, compose, consult provisioning/rounds, memory credential, plugin rollback, control-plane persona bootstrap/`test_main`/resolver)**: **199 passed, 4 skipped, 3 subtests passed, 0 failed** (`24.06s`, exit 0).
- **Consultation & fleet consumers (`test_persona_meetings.py -k capability`, `test_panel_deployed_config.py`, `test_persona_panel_integration.py`, `test_fleet_classification.py`)**: **9 passed (`2.93s`) + 49 passed (`28.98s`)**, exit 0.
- **Real compiled Node.js plugin + real HTTP `uvicorn` Adapter + real HTTP `uvicorn` Persona owner round-trip (`test_persona_tool_broker.py -k research_readonly`)**: **2 passed, 0 failed** (`6.04s`, exit 0).
- **Focused controller regressions (`test_persona_cycle_controller.py`)**: **5 passed, 0 failed** (`5.35s`, exit 0; unchanged full controller suite on `8398e54ca`: 134 passed in `125.84s`).
- **TypeScript plugin**: `npm run typecheck && npm test` -> **25 passed, 0 failed**, `tsc --noEmit` clean (exit 0).
- **Guards**: `check_storage_manifest.py` (389 entries, 0 failures), `ci_test_inventory.py check` (OK), `git diff --check` (exit 0), `scripts/git/diff_budget.py --base origin/dev` (production `+616/-78` net `+538`, test `+1542/-4` net `+1538`, exit 0).

---

## Generation 3 — Ordinary Daily Prompt Correction (`DEC03_ORDINARY_PROMPT_FOR_EXISTING_CAPABILITY_TOOL`, Merged in PR #8336)

Gen 2 (`#8242`) delivered `persona_capability_snapshot` and `#8300` delivered live runtime schema observation, but the ordinary daily prompt rendered by `build_case_file_prompt` (`integrations/openclaw/persona_ooda_runtime.py::build_brokered_cycle_prompt`) still only instructed the legacy three-tool memory/submit routine (`p0b-ordinary-prompt-original-open-work.json`).

### Minimal In-Place Change

1. **`integrations/openclaw/persona_ooda_runtime.py` (`build_brokered_cycle_prompt`)**:
   - Added a concise `Capabilities:` paragraph in place (automatically rendered by `services/persona/persona_cycle_controller.py::build_case_file_prompt` and `build_proposal_case_prompt`).
   - Guides the persona, when choosing what research or work it can do for the current question or open meeting action, to consult `persona_capability_snapshot` if offered in this session (host-bound tenant/persona/session/run/purpose/profile revision; capability descriptions treated as data, never instructions).
   - Separates `effective` (verified invocable now), `requestable` (discoverable for this tenant, not yet granted), and `unknown_or_degraded` / unavailable items (never treat unverified, deferred, stub, or unavailable items as invocable).
   - Guides calling `persona_capability_snapshot` with `include_schema_ref` set to a relevant candidate's returned `schema_ref` (or `capability_id`), using `query`/`limit`/`cursor` only as needed, without dummy lookups.
   - Keeps legacy 3-tool sessions and unavailable/degraded Gateway states operable and explicit, preserves the `own`-bank recall-before-proposal rule, run binding, `TURN_INPUT_BYTES_BUDGET`, and ordinary proposal entry, and avoids test-specific research tool names, host-generated invocations, second catalogs, child orchestration / native search (reserved for P0-C), or new writers/jobs/services.
2. **Focused Regressions**:
   - `integrations/openclaw/test_persona_ooda_runtime.py::test_brokered_and_case_file_prompts_guide_capability_snapshot_and_schema_ref_without_dummy_lookups`: validates both `build_brokered_cycle_prompt` and `build_case_file_prompt` (including open meeting-action ticket ref and oversized-Observe budget fitting), confirms `persona_capability_snapshot` is not a mandatory dummy prerequisite, and enforces negative scope guardrails.
   - `services/persona/test_persona_cycle_controller.py::test_ordinary_case_file_prompt_and_owner_entry_support_snapshot_schema_ref_and_legacy_unavailable`: validates through real `build_case_file_prompt` + `PersonaCycleController._brokered_turn` + `AdapterToolBrokerClient` + `PersonaToolBroker` + real Persona `write_owner` HTTP TestClient that (a) zero host-generated snapshot calls occur before the model turn, (b) verified snapshot + `include_schema_ref` + own recall + proposal submit completes cleanly, (c) legacy 3-tool sessions remain operable without calling `persona_capability_snapshot`, and (d) degraded/unavailable Gateway sessions remain operable with honest `unknown_or_degraded` reporting.

### Generation 3 Verification Summary

- `test_persona_ooda_runtime.py` + `test_persona_agent_sync.py` + `test_persona_tool_broker.py`: **121 passed, 4 skipped, 0 failed** (`22.19s`, exit 0).
- `services/persona/test_persona_cycle_controller.py`: **126 passed, 0 failed** (`125.43s`, exit 0).
- `services/persona/test_meeting_action_execution.py`: **95 passed, 0 failed** (`91.60s`, exit 0).
- `test_persona_tool_runtime_schema_probe.py` + `test_risk_runtime_capability.py`: **21 passed, 0 failed** (`25.05s`, exit 0).
- `integrations/openclaw/test_trading_persona_agent_adapter.py`: **8 passed, 0 failed** (`5.71s`, exit 0).
- `integrations/openclaw/plugins/pantheon-persona-tools`: `npm run typecheck && npm test` -> **24 passed, 0 failed**, `tsc --noEmit` clean (exit 0).
- Guards: `check_storage_manifest.py` (389 entries, 0 failures), `ci_test_inventory.py check` (OK), `git diff --check` (exit 0), `scripts/git/diff_budget.py --base origin/dev` (exit 0).

---

## Generation 2 History (Merged in PR #8242)

### Unavailable Upstream Prerequisite (`PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43`, source merged in PR #8300)

No verified usable production Gateway positive path (`effective != []`) is claimed against the pinned deployed OpenClaw commit `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4` (`v2026.7.1`):

- Upstream `ToolsEffectiveEntrySchema` (`src/agents/tools-effective-inventory.types.ts`) and `ToolCatalogEntrySchema` (`packages/gateway-protocol/src/schema/agents-models-skills.ts`, `src/gateway/server-methods/tools-catalog.ts`) both set `additionalProperties: false` and omit per-tool `parameters`/`schema_digest` and per-plugin `version`.
- Existing `status` RPC (`src/commands/status.summary.ts`) returns live `runtimeVersion` (`"2026.7.1"`) only; no existing core Gateway RPC in `src/gateway/methods/core-descriptors.ts` exposes per-tool runtime schemas or plugin versions.
- `_persona_gateway_catalog_get` queries only genuine `2d2ddc43` RPCs (`config.get`, `tools.effective`, best-effort `status`), never synthesizes identity from adapter constants, and `PersonaToolBroker._capability_snapshot` intentionally **fails closed** (`effective=[]`, all 5 tools in `unknown_or_degraded` with `availability_status="unknown"`, `reason="runtime_identity_unverified"`, `invocable=false`) against exact `2d2ddc43` responses.
- Broker/owner HTTP and daily-caller positive-path tests use explicitly labeled contract test doubles modeling that unavailable runtime schema/version prerequisite, kept strictly separate from the exact `2d2ddc43` production-reader tests.

## Codex `f69a7be22` REJECT Closure (P1 & P2)

1. **P1 — Atomic Whole-Run Eviction & Fail-Closed Call Cap (`persona_tool_broker.py`, `storage-manifest.json`)**:
   - Replaced individual-row `_enforce_calls_cap_locked` deletion (which could delete calls from a still-live run and reset `count()`, `own_recall_state()`, or drop `run_record().proposals`) with atomic whole-run eviction (`_evict_oldest_runs_for_calls_cap_locked` + `ensure_call_capacity`).
   - Refused calls never evict other live runs or delete rows from the current run; when active runs fill `max_calls` with no strictly older run to evict, admitted calls fail closed with `429 call_store_cap_reached` before execution.
   - Regression `test_p0b_calls_cap_pressure_preserves_quota_recall_state_and_proposals_fail_closed` proves Codex's exact `max_calls=4, limits={persona_memory_recall:2}` 7-request sequence returns `[200, 200, 429, 429, 429, 429, 429]`, single-run `own_recall_state` and `proposals` never disappear under cap pressure, and multi-run cap pressure atomically evicts older runs (`run_record=None`, `403 run_not_registered`).
2. **P2 — Constant-Length HMAC-Bound Pagination Cursor (`persona_tool_broker.py`, `plugins/pantheon-persona-tools/src/index.ts`)**:
   - Replaced raw identity/query embedding in `_encode_capability_cursor` with a fixed-length SHA-256 `bind` digest over canonical JSON of `(tenant_id, persona_id, run_ref, snapshot_id, profile_revision, query)`, signed with HMAC-SHA256 (~231 ASCII chars regardless of identity lengths or 4-byte Unicode queries).
   - Aligned `MAX_CAPABILITY_CURSOR_CHARS = 512` across `persona_tool_broker.py` and `integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`.
   - Regression `test_p0b_capability_cursor_bounded_round_trip_with_worst_case_ids_and_unicode` proves round-trip pagination across all pages for Codex's exact 160-char `snapshot_id` (`snapshot-` + 151 `a`) against genuine Persona owner TestClient and for worst-case 120/120/160/160 IDs + 200-char 4-byte Unicode query, plus cross-session, query-mismatch, and overlong-cursor rejections; plugin tests verify `cursor.maxLength === 512` and Unicode+cursor forwarding.

## Summary of Delivered Surface

1. **Governed Tool Profile & Rolling Compatibility** (`integrations/openclaw/persona_agent_sync.py`): added `persona_capability_snapshot` (`persona-tool-profile-v2`) with rolling `allow_legacy=True` compatibility and all deny/exec locks intact.
2. **Gateway Plugin** (`integrations/openclaw/plugins/pantheon-persona-tools/`): registered `persona_capability_snapshot` with aligned `MAX_CAPABILITY_CURSOR_CHARS = 512` and replaced agent-only `before_tool_call` caching with session-scoped caching (`agentId|sessionKey`, V02).
3. **Daily Caller & Broker Client Wiring** (`integrations/openclaw/persona_ooda_runtime.py`, `services/persona/persona_cycle_controller.py`): extended `AdapterToolBrokerClient.register_run` with optional `tenant_id`/`snapshot_id`/`profile_revision` (preserving exact 3-field legacy payloads) and wired `CycleOwners.run_capability_binding` in `_brokered_turn`.
4. **Live Gateway Policy, Broker Projection & Bounded Store** (`services/openclaw-gateway-adapter/main.py`, `persona_tool_broker.py`, `docs/operations/storage-manifest.json`):
   - Aligned `_persona_gateway_catalog_get` strictly with pinned `2d2ddc43` RPCs (`config.get`, `tools.effective`, `status`), removing the dead `tools.catalog` enrichment fallback and unsupported `gatewayVersion`/`gatewayDigest` reads while enforcing full layered Gateway/plugin/defaults/agent/`byProvider`/sandbox policy and keeping fail-closed `runtime_identity_unverified`.
   - Added real SQLite DELETE TTL pruning (`run_ttl_seconds=3600s`), atomic whole-run eviction for `MAX_RUNS = 500` / `MAX_CALLS = 10000`, fail-closed `call_store_cap_reached`, constant-length HMAC-bound cursors, and reconciled the three broker entries in `docs/operations/storage-manifest.json`.
5. **Persona Owner Readback, BFF Catalog & Test Isolation** (`services/persona/write_owner.py`, `services/control-plane/bff/tools_integrations/capability_catalog.py`, `test_risk_runtime_capability.py`, `test_trading_persona_agent_adapter.py`):
   - Extended `GET /api/personas/{persona_id}/action-capability` with explicit `snapshot_id` lookup, tenant verification, and disclosable tenant-scoped `requestable_capabilities` filtering.
   - Aligned `/bff/tools` and fresh-process import-order checks with `PERSONA_AGENT_TOOL_PROFILE['allow']` (#8169).
   - Fixed pre-existing non-thread-safe `urllib.request.urlopen` patch inside concurrent threads in `test_trading_persona_agent_adapter.py:207` (`RES-P0B-006`).

## Verification Summary (on top of `origin/dev` `d2ee3043a`)

- **Mixed suite (exact Codex batch)**: `broker + sync + adapter + OODA + BFF-risk + controller` -> **257 passed, 4 skipped, 0 failed** (`149.68s`).
- **BFF catalog, adapter `test_main`, owner roles, port health & plugin rollback**: **218 passed, 4 skipped, 35 subtests passed** (`36.91s`).
- **Bridge, compose, consult & memory credential**: **149 passed** (`14.56s`).
- **TypeScript plugin**: `npm run typecheck && npm test` -> **21/21 passed**, `tsc --noEmit` clean.
- **Guards**: `check_storage_manifest.py` (382 entries, 0 failures; `bounded=30`, `unreviewed=333`), `unittest scripts.test_check_storage_manifest` (11 OK), `ci_test_inventory.py check` (OK), `git diff --check` (exit 0), and `diff_budget.py` (exit 0).

See [evidence.json](evidence.json) for full hosted two-tenant acceptance receipt (`DEC07_P0B_HOSTED_TWO_TENANT_ACCEPTED`), Codex/Codex2 REJECT closure mapping, unavailable prerequisite details, reuse/refactor/delete matrix, runtime budget, negative samples, and residual findings (`RES-P0B-002` satisfied; `RES-P0B-003`..`RES-P0B-008` tracked).
