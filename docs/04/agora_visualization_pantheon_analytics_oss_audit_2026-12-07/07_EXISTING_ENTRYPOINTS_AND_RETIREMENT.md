# Existing Entry Points, Ownership and Retirement Ledger

- Revision: 2.3 — verified live `origin/dev` entry points, completed deletions (#1200/#1201), and P0 remaining retirement ledger
- Date: 2026-12-08
- Status: binding v2.3 consolidation and retirement ledger; runtime acceptance remains separate
- Related: [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract), [Roadmap §4](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md#4-consolidation-and-retirement-order), [agent work packages](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)
- Scope of this documentation PR: specify extensions, migration and deletion obligations; no application code is deleted by this PR.

## 1. Evidence boundaries

The maps below were checked against these immutable source snapshots:

| Repository | Evidence commit | Meaning |
|---|---|---|
| `ajoe734/pantheon` | `ead9b7c60` (prior audit `975f608ca`) | Live `origin/dev` verified across PRs #8556, #8558–#8561, #8563, #8565, #8571, #8576 |
| `ajoe734/execute-plans` | `03484ef46` (prior audit `3a082b207`) | Live `origin/dev` verified across PR #1200 (`ChartSpecV1` retired) and PR #1201 (`getWidgetData` retired) |

These are source evidence identities. They do not assert the current `dev` head,
the deployed FE/BFF pair, or an accepted runtime. The earlier SA/SD audit baseline
is not silently replaced by this additional source inspection. Before implementation,
WP-0 must reconcile these paths against each repository's actual task base and record
the resulting commit identities, changed callers and existing task ownership.

`VERIFIED_EXISTING` means the named implementation was read at the listed commit.
`TARGET_GAP` means a required behavior is not established by that source evidence.
`NOT_FOUND` in the disposition ledger means no matching operation was identified in
the inspected surface; it is not proof that every repository file was searched.
No source observation below constitutes a passing hosted test.

## 2. One canonical application operation per semantic action

For a given domain action, manual UI, Servant proposals and Library import/install
must converge on the same authorized application operation and persistence owner.
Their input collection and presentation can differ. Validation, permissions,
concurrency, idempotency, version creation and audit effects cannot fork by caller.

- Reuse the existing operation where its semantics match. Product labels such as
  “preview” and “apply” do not justify another proposal or workspace mutation API.
- A genuinely new capability may add a typed operation to the existing responsible
  owner. Distinct capabilities may use distinct endpoints; this is not a one-URL rule.
- New helpers, adapters and modules are permitted behind the owner. They must not
  introduce another workspace service, Registry authority, calculator or writer.
- A feature flag, legacy fallback or compatibility wrapper must not select between
  two authoritative implementations of the same action after cutover.
- Existing router aliases and client convenience wrappers must be inventoried.
  Aliases calling the same operation are not automatically a second authority, but
  their supported callers and retirement conditions must be explicit.
- Plugin execution and Library installation do not authorize direct workspace/store
  writes or independent data fetching outside the established host/owner contracts.

## 3. Verified workspace API and client map

All BFF routes in this table are `VERIFIED_EXISTING` in [workspaces.py][be-workspaces].
`build_workspaces_router(ctx)` delegates to `TradingRoomService`; it is mounted by
`create_trading_room_router` in [router.py][be-tr-router], which constructs that service.
The frontend client functions are in [tradingRoom.ts][fe-client]. A blank client entry
below is not a claim that the backend route is absent.

| Semantic action | HTTP method and exact existing route | Handler → `TradingRoomService` method | Verified FE client |
|---|---|---|---|
| Create proposal / preview | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals` | `create_workspace_proposal` → same name | `createTradingRoomWorkspaceProposal` |
| Read proposal preview | `GET /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}` | `get_workspace_proposal` → same name | `getTradingRoomWorkspaceProposal` |
| Accept / apply proposal | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/accept` | `accept_workspace_proposal` → same name | `acceptTradingRoomWorkspaceProposalWithMeta` |
| Reject proposal | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/reject` | `reject_workspace_proposal` → same name | Not verified in this client inventory |
| Read workspace | `GET /bff/agora/trading-room/workspaces/{workspace_id}` | `get_workspace` → same name | `getTradingRoomWorkspaceWithMeta` |
| Apply layout edits | `PATCH /bff/agora/trading-room/workspaces/{workspace_id}/layout` | `patch_workspace_layout` → `update_workspace_layout` | `patchTradingRoomWorkspaceLayout` |
| Propose widget revision / preview | `POST /bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}/revision-proposals` | `create_widget_revision_proposal` → same name | `createWidgetRevisionProposal` |
| Accept widget revision | `POST /bff/agora/trading-room/widget-revision-proposals/{proposal_id}/accept` | `accept_widget_revision_proposal` → same name | `acceptWidgetRevisionProposal` |
| Reject widget revision | `POST /bff/agora/trading-room/widget-revision-proposals/{proposal_id}/reject` | `reject_widget_revision_proposal` → same name | Not verified in this client inventory |
| List revision proposals | `GET /bff/agora/trading-room/workspaces/{workspace_id}/revision-proposals` | `list_workspace_revision_proposals` → same name | Not verified in this client inventory |
| List workspace versions | `GET /bff/agora/trading-room/workspaces/{workspace_id}/versions` | `list_workspace_versions` → same name | `listTradingRoomWorkspaceVersions` |
| Roll back workspace version | `POST /bff/agora/trading-room/workspaces/{workspace_id}/versions/{version_id}/rollback` | `rollback_workspace_version` → same name | `rollbackTradingRoomWorkspaceVersion` |

The create-proposal handler describes a complete preview; revision creation returns
`before_after_preview=True`. An additional `/preview` or `/apply` route is not required
merely to express those existing semantics. Direct view/widget mutations also exist:
`POST .../workspaces/{workspace_id}/views`, `PATCH .../views/{view_id}`,
`POST .../workspaces/{workspace_id}/widgets`, and `PATCH .../widgets/{widget_id}`,
all under `/bff/agora/trading-room` and delegated to the same service.

`get_strategy_workspace` currently has two GET aliases:
`/bff/agora/trading-room/strategies/{strategy_id}/workspace` and
`/bff/agora/strategies/{strategy_id}/trading-room/workspace`.
The inspected `getTradingRoomWorkspaceByStrategyWithMeta` client uses the latter.
WP-0 must inventory all callers before designating or removing either alias.

## 4. Existing lifecycle and persistence owner; exact gaps

| Responsibility | Existing source path and symbol | Verified behavior |
|---|---|---|
| Application lifecycle | `services/control-plane/bff/agora/trading_room/service.py:TradingRoomService` | Routes delegate proposal, revision, layout and rollback operations here |
| Workspace/version orchestration | Same file: `persist_workspace_with_version`, `record_workspace_version` | Calls the existing store; it is the extension point for atomic lifecycle persistence |
| Store contract and memory adapter | `services/control-plane/bff/agora/trading_room/store.py:TradingRoomStore` | Owns workspace/proposal/revision/version collections and methods |
| Durable adapter | Same file: `PostgresTradingRoomStore` | Implements the same contract through a transaction-locked JSONB state row |
| Adapter selection | Same file: `make_trading_room_store` | `AGORA_TRADING_ROOM_STORE_BACKEND` selects backend; default is memory |
| Durable storage identity | `PostgresTradingRoomStore._STATE_ID`, `_table` | State `trading-room-v1`; table `<configured schema>.trading_room_store_state`; default schema `agora` |

Sources: [service.py][be-service] and [store.py][be-store]. The memory adapter is not
a second application authority. Keep it where tests or supported configurations
require it; do not claim production durability from its existence or from source alone.

The following are `TARGET_GAP` obligations for SD §14 and the lifecycle work package:

1. `require_workspace_etag` checks a previously loaded workspace value, returning
   428 for a missing header and 412 for a mismatch. `upsert_workspace` has no
   expected-version argument. This is not an atomic compare-and-swap at persistence.
2. `persist_workspace_with_version` calls `upsert_workspace` and then
   `record_workspace_version` separately. `PostgresTradingRoomStore._call` starts
   a transaction for each store method; its row lock does not make that multi-call
   application operation atomic. Specify one owner-controlled logical commit
   operation for workspace, version, proposal decision and required audit/idempotency
   effects, using the concrete atomic transaction or durable pending/recovery design
   selected under SD §14.4. Put the expected-revision check inside the authoritative
   commit boundary and define when each required effect becomes committed and
   replayable; separate uncoordinated store calls do not satisfy this requirement.
3. `check_idempotency` records a boolean key before the remaining validation/write;
   a repeated key produces 409. It does not establish request-hash checking or
   persisted result replay. Specify retry, failed-attempt, conflict and replay
   semantics together with atomic completion, then prove them with failure tests.
4. Whole-workspace `accept_workspace_proposal` currently has no `If-Match` argument;
   widget revision acceptance and rollback do. Define initial creation versus
   replacing an existing workspace, and carry the preview/base version into the
   same atomic acceptance operation. Do not assume every existing accept route
   already enforces the target optimistic concurrency contract.
5. Library metadata/version/install writes must have an explicit existing owner,
   transaction boundary and storage migration. No verified Library persistence
   implementation or publish/install route is asserted by this map.

These gaps require an extension to the owner, not a new writer beside it. Concurrency,
crash-before/after-commit, retry and cross-tenant rejection evidence must accompany
the change. Durable-backend deployment evidence remains a separate delivery gate.

## 5. Data, renderer, proposal and contract ownership

| Area | Verified source path and symbol | Required extension / retained responsibility |
|---|---|---|
| Data API | `services/control-plane/bff/agora/trading_data/router.py:create_trading_data_router` | `POST /bff/agora/trading-data/query` calls `TradingDataService.query_widget_data`; `GET /bff/agora/trading-data/allowlist` calls `list_allowlist` |
| Data owner service | `services/control-plane/bff/agora/trading_data/service.py:TradingDataService` | Retain tenant/user-scoped query ownership; extend typed owner adapters for missing sources |
| Workspace composition | `src/agora/trading-room/WorkspaceGridEditor.tsx:WorkspaceGridEditor` | Retain editor; migrate `getWidgetData` callers to the common source/query resolution path |
| Chart rendering | `src/agora/widgets/ChartSpecRenderer.tsx:ChartSpecRenderer` | Extend existing dispatch for Vega/plugin integration; retain active ECharts/Recharts/builtin adapters |
| Renderer metadata | `src/agora/widgets/registry.ts:chartRendererForKind`, `validateWidgetSpecAgainstRegistry` | Consume one canonical Registry release and supported contract versions |
| Proposal bridge | `services/control-plane/bff/agora/trading_room/routes/common.py:_generate_workspace_proposal` | Existing `WorkspaceCompiler` is an alias of this function, not a separate service |
| Current proposal factory | Same file: `_build_winner_branch_views` | Injected as `view_factory`; generalize fixed Winner Branch assumptions within this flow |
| OpenClaw generator | `integrations/openclaw/skills/agora/trading_room_workspace/skill.py:generate_trading_room_workspace_proposal` | Receives the factory, Registry and validator; keep proposal output under the existing lifecycle |

Sources: [data router][be-data-router], [data service][be-data-service], [editor][fe-editor],
[renderer][fe-renderer], [FE Registry][fe-registry], [proposal bridge][be-common] and
[OpenClaw skill][be-skill]. Query routing resolves tenant/user scope before calling
the data service. Renderers and plugins cannot bypass that boundary with a second
fetch path. Factor-series implementation must identify and extend the canonical
Factor Rule owner described in SD; this focused map does not invent its endpoint.

### 5.1 Canonical Registry and generated projections

| Artifact | Exact path | Evidence and rule |
|---|---|---|
| Canonical Registry | Pantheon `services/control-plane/specs/agora/widget_registry.v1.json` | BE loader `_load_widget_registry` in `bff/agora/widget_registry.py` reads this file |
| FE Registry snapshot | execute-plans `src/agora/widgets/widget_registry.v1.json` | Imported by `registry.ts`; identical to the inspected canonical file, blob `7a31dde1cb6df3e3040d8c6e31a38c83f982afe6` |
| Generated FE contract | execute-plans `src/lib/bff-v1/agora/types.ts` | Header identifies `scripts/contract-drift-check.mjs --write` as generator |
| Generated hash snapshot | execute-plans `src/lib/bff-v1/agora/contract-snapshot.json` | Same generator; source bundle `services/control-plane/specs/agora/bundle_index.v1_13.json` |
| Other ChartSpec declaration | execute-plans `src/lib/bff-v1/agora/tradingRoomTypes.ts:ChartSpecV1` | Hand-written declaration also consumed by the current workspace renderer |

Sources: [canonical JSON][be-registry-json], [BE loader][be-registry], [FE JSON][fe-registry-json],
[generated types][fe-types], [generator][fe-generator] and [workspace types][fe-tr-types].
The inspected generator lists only `types.ts` and `contract-snapshot.json` as outputs;
it does not establish automatic generation of the Registry JSON. WP-2 must provide
the Registry projection generation/pinning and drift checks before removing any
currently imported snapshot. A byte-identical copy is not evidence of an automated job.

`registry.ts` explicitly documents two independent `ChartSpecV1` declarations with
`click_action.payload` versus `params` differences, and validates a common structural
subset. WP-2 must select the canonical schema representation, regenerate shared types,
migrate callers through an explicit bounded adapter if needed, and remove the duplicate
hand-maintained definition. Do not create a third type to mask the disagreement.

## 6. Mandatory disposition ledger

WP-0 starts this ledger; each owning feature package updates it against its actual
base and closes its rows. The initial rows are source findings, not deletion receipts.

| File + symbol / artifact | Known callers or consumers | Target owner | Action (v2.3 live status) | Required evidence and deletion timing |
|---|---|---|---|---|
| FE `src/agora/trading-room/WorkspaceGridEditor.tsx:getWidgetData` & `85`/`0.85`/`pos_default`/`cand_default`/`\|\| 0` | `WorkspaceWidgetCard` → `ChartSpecRenderer` | `WidgetDataResolver` | **`DELETED_MERGED` (PR #1201 `03484ef46`)** | Deleted in #1201; `P0-1` completes `params` forwarding, record-pinned `registryVersion`, and generated query types |
| FE `src/lib/bff-v1/agora/tradingRoomTypes.ts:ChartSpecV1` (`payload`) & `registry.ts` structural adapter | Renderer, workspace types and Registry validation | Generated `types.ts:ChartSpecV1/V2` | **`DELETED_MERGED` (PR #1200 `783ecffa3`)** | Deleted in #1200 (read-only `decodeLegacyChartSpecV1` kept as `TEMP_COMPAT` for historical v1 records) |
| FE `src/agora/widgets/widget_registry.v1.json` & `widget_registry.v2.json` | `src/agora/widgets/registry.ts` | Pantheon canonical Registry projection | `KEEP` (generated) | Generated/verified by `scripts/contract-drift-check.mjs` in #1200; `P0-4` adds `bundle_index.v1_15.json` (`v3_1/`) |
| FE `src/agora/widgets/ChartSpecRenderer.tsx:RechartsRenderer` & `recharts` 2.15.4 | `ChartSpecRenderer` (`line`/`area`/`bar`) | Lazy ECharts / Vega-Lite adapters | `TEMP_COMPAT` → **`MIGRATE_DELETE` (WP-5)** | Migrate `line`/`area`/`bar` callers to lazy ECharts/Vega-Lite and remove `recharts` in `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208` |
| BE `services/control-plane/bff/agora/widget_registry.py:_REGISTRY_VERSION`, `_WIDGET_REGISTRY_PATH`, `_WIDGET_REGISTRY` singleton (`R6`) | `common.py:729`, `skill.py`, tests | `load_registry(version)` | **`MIGRATE_DELETE` (`P0-2`)** | Left behind in #8561; `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` migrates callers and deletes single-version globals |
| BE `services/control-plane/bff/agora/trading_room/routes/workspaces.py:229` (Alias A) & `e2e/agora-shell-hosted.spec.ts:742` | 2 test sites, route snapshots (0 prod callers) | Alias B (`/bff/agora/strategies/{id}/trading-room/workspace`) | **`MIGRATE_DELETE` (`P0-2` + `P0-1`)** | Delete Alias A decorator, migrate test sites, regenerate route snapshots |
| BE `services/control-plane/bff/agora/trading_data/adapters.py:398` (`SignalDecisionQueueWidgetAdapter` missing `scope`) & broken `from ..research.router import _get_store` | `TradingDataService.query_widget_data` | Real `trading_room_store` (with `scope`) + `research_store` | **`MIGRATE_DELETE` (`P0-2`)** | Fix cross-tenant leak and delete silent `ImportError` swallow in `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` |
| BE `services/control-plane/bff/agora/trading_room/service.py:2178-2209` (`_WINNER_BRANCH_VIEW_IDS` hardcode) | `create_workspace_proposal` | Generalized `lenses.py` / `view_factory` | **`MIGRATE_DELETE` (`P0-2`)** | Wire `strategyLens`/`installedTemplate`/`recipientBindings` and delete Winner-Branch-only rejection |
| BE `services/control-plane/bff/agora/trading_room/store.py` (`library-v1` JSONB cell) + `libprev_*` + 8 legacy `check_idempotency` sites in `service.py` | Library store & remaining workspace mutations | 10 normalized `agora.library_*` tables + canonical `TradingRoomWorkspaceProposal` + `agora.trading_room_idempotency` | **`MIGRATE_DELETE` (`P0-4`)** | Landed temporarily in #8571; replace via SQL migration runner in `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` |
| BE `services/control-plane/bff/agora/servant/router.py` & `turn_worker.py` `openclaw_*` vendor leaks (WP-6 residuals) | Servant status/error payloads | Agora-neutral error & field names | **`MIGRATE_DELETE` (Servant follow-through)** | Recorded in WP-6 (`#8576`) & `problem-register.md` |

Each expanded row must contain repository + base SHA, exact file and symbol, all
callers/imports/routes, target owner/operation, one of `KEEP`, `EXTEND`,
`MIGRATE_DELETE`, `NOT_FOUND`, `TEMP_COMPAT`, migration dependency, responsible
package/agent, test evidence, and deletion timing/commit evidence. “Unused” without
caller/reference analysis is insufficient. A missing operation requires a contract
decision; it does not authorize a parallel service by default.

## 7. Retirement and completion gates

Cleanup is part of the feature that supersedes the implementation. A package cannot
be declared complete while its obsolete active branch, route, type, writer, switch,
fixture or dependency remains merely assigned to a later generic cleanup task.
Delete genuinely obsolete code, imports, configuration and tests that assert the
retired behavior; retain tests proving supported behavior and the consolidated path.

A necessary `TEMP_COMPAT` row must name its owner, supported versions/consumers,
removal trigger, exact deadline or release boundary, and removal evidence. Set these
before the package can complete; an unbounded compatibility TODO is a blocker.
Compatibility may decode supported historical records or forward to the canonical
operation. It may not preserve a second writer, calculator, dispatcher or fallback
that becomes authoritative when the new path fails. Unavailable data remains explicit.

Acceptance requires reference/caller searches, focused behavior tests, compatible
contract/Registry identities, and evidence that manual, Servant and Library callers
reach the intended single owner. Use SD §14 for executable-contract closure and
Roadmap §4 for cutover order. The agent plan assigns one integrator per shared file;
parallel agents must not each invent an alternative owner to avoid a file conflict.

[be-workspaces]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_room/routes/workspaces.py
[be-tr-router]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_room/router.py
[be-service]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_room/service.py
[be-store]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_room/store.py
[be-data-router]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_data/router.py
[be-data-service]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_data/service.py
[be-common]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/trading_room/routes/common.py
[be-skill]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/integrations/openclaw/skills/agora/trading_room_workspace/skill.py
[be-registry]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/bff/agora/widget_registry.py
[be-registry-json]: https://github.com/ajoe734/pantheon/blob/975f608ca37c5a72c99acb49f2562cae2f25327d/services/control-plane/specs/agora/widget_registry.v1.json
[fe-client]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/lib/bff-v1/agora/tradingRoom.ts
[fe-editor]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/trading-room/WorkspaceGridEditor.tsx
[fe-renderer]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/ChartSpecRenderer.tsx
[fe-registry]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/registry.ts
[fe-registry-json]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/widget_registry.v1.json
[fe-types]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/lib/bff-v1/agora/types.ts
[fe-generator]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/scripts/contract-drift-check.mjs
[fe-tr-types]: https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/lib/bff-v1/agora/tradingRoomTypes.ts
