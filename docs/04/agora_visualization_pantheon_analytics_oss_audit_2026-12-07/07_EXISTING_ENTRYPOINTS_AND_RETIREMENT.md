# Existing Entry Points, Ownership and Retirement Ledger

- Revision: 2.3 — current source map and corrective retirement obligations
- Date: 2026-12-08
- Status: binding design; source verification is not deployment or runtime acceptance
- Related: [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Roadmap](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), [task and PR dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md), [design corrections](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md)
- This PR changes documentation only. Target migrations, runtime fixes and deletions below remain implementation work unless explicitly marked present in the inspected source.

## 1. Evidence boundaries

| Repository | Immutable source snapshot | Purpose |
|---|---|---|
| `ajoe734/pantheon` | `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e` | BFF, Library, Factor, schemas and Supervisor corrections |
| `ajoe734/execute-plans` | `03484ef46bdfeb953468ab39fce39f811b631ee6` | Current resolver, generated contracts, renderer and build configuration |

Revision 2.2 inspected Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d`
and frontend `3a082b207e9fdb615501d25099a1f3c6036f8f85`. Those historical
observations are not current missing-work claims. In particular, the frontend
resolver, generated ChartSpec type consolidation, Library API and workspace
atomic commit helper now exist in source. Their presence does not prove complete
contract parity, normalized storage or hosted acceptance.

`SOURCE_PRESENT` means the named code was read at the immutable snapshot above.
`TARGET_GAP` identifies required behavior not established by that source. Before
implementation, each real task records its repository base, existing callers and
owning task chain. Do not create a duplicate task to evade a completed task's
correction/reopen procedure. This map does not assert live TaskStore admission.

## 2. One canonical application operation per semantic action

Manual UI, Servant proposals and Library installation must converge on the same
authorized application operation for the same domain action. Input collection may
differ; permissions, validation, concurrency, idempotency, versions and audit
effects cannot fork by caller.

- Reuse or extend the semantic operation. A product label such as preview/apply
  does not by itself justify a second proposal or workspace mutation API.
- An owner is not a required Python class, shared dictionary or storage adapter.
  Library uses an independent normalized Postgres repository in the same BFF
  process, DB and `agora` schema. It must not inherit or mix into the whole
  `TradingRoomStore`, or retain a second authoritative JSONB writer.
- Workspace mutation remains owned by the current lifecycle. Library accesses
  it through a narrow `WorkspaceRevisionPort` and shared DB unit of work for
  install/upgrade operations. Preserve existing CAS/receipt semantics.
- Supported legacy readers may convert input into the same canonical command.
  A fallback cannot silently select a second writer, calculator or data fetch path.
- Shared-file integration is a real task-owned PR with explicit `depends_on`.
  An integration coordinator or automatic merger is not an unimplemented patch
  transport or an agent that implicitly authors missing wiring.

## 3. Verified workspace API and client map

The BFF routes in this table are `SOURCE_PRESENT` in [workspaces.py][be-workspaces].
`build_workspaces_router(ctx)` delegates to `TradingRoomService`; the router is
mounted by [router.py][be-tr-router]. Frontend functions are in
[tradingRoom.ts][fe-client]. An unlisted client is not evidence of a missing API.

| Semantic action | Existing method and route | Lifecycle method | Verified FE client |
|---|---|---|---|
| Create proposal / preview | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals` | `create_workspace_proposal` | `createTradingRoomWorkspaceProposal` |
| Read proposal | `GET /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}` | `get_workspace_proposal` | `getTradingRoomWorkspaceProposal` |
| Accept / apply proposal | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/accept` | `accept_workspace_proposal` | `acceptTradingRoomWorkspaceProposalWithMeta` |
| Reject proposal | `POST /bff/agora/strategies/{strategy_id}/trading-room/proposals/{proposal_id}/reject` | `reject_workspace_proposal` | Not established by this client inventory |
| Read workspace | `GET /bff/agora/trading-room/workspaces/{workspace_id}` | `get_workspace` | `getTradingRoomWorkspaceWithMeta` |
| Apply layout edits | `PATCH /bff/agora/trading-room/workspaces/{workspace_id}/layout` | `update_workspace_layout` | `patchTradingRoomWorkspaceLayout` |
| Create widget revision preview | `POST /bff/agora/trading-room/workspaces/{workspace_id}/widgets/{widget_id}/revision-proposals` | `create_widget_revision_proposal` | `createWidgetRevisionProposal` |
| Accept widget revision | `POST /bff/agora/trading-room/widget-revision-proposals/{proposal_id}/accept` | `accept_widget_revision_proposal` | `acceptWidgetRevisionProposal` |
| Reject widget revision | `POST /bff/agora/trading-room/widget-revision-proposals/{proposal_id}/reject` | `reject_widget_revision_proposal` | Not established by this client inventory |
| List revision proposals | `GET /bff/agora/trading-room/workspaces/{workspace_id}/revision-proposals` | `list_workspace_revision_proposals` | Not established by this client inventory |
| List workspace versions | `GET /bff/agora/trading-room/workspaces/{workspace_id}/versions` | `list_workspace_versions` | `listTradingRoomWorkspaceVersions` |
| Roll back version | `POST /bff/agora/trading-room/workspaces/{workspace_id}/versions/{version_id}/rollback` | `rollback_workspace_version` | `rollbackTradingRoomWorkspaceVersion` |

Proposal creation already provides a preview. Existing view/widget mutations also
delegate to the same lifecycle. Reuse their authorization and mutation path rather
than adding a Library-specific workspace writer or a duplicate `/apply` API.

### 3.1 Alias A has one accountable retirement owner

The same `get_strategy_workspace` handler still exposes both GET aliases:

| Alias | Route | Disposition |
|---|---|---|
| A | `/bff/agora/trading-room/strategies/{strategy_id}/workspace` | Temporary compatibility; delete after verified caller/test migration |
| B | `/bff/agora/strategies/{strategy_id}/trading-room/workspace` | Canonical; the inspected `getTradingRoomWorkspaceByStrategyWithMeta` uses B |

The sole retirement owner is the **BE Workspace lifecycle correction chain** (WP-8
domain responsibility), mapped to PR #8587's existing target task
`AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`, through its actual retirement PR.
This mapping must be reconciled in the canonical artifact/dependency contract; the
document does not claim a TaskStore write. Its `depends_on` includes actual FE consumer/test
migration and prior writers of the same BE files; it also migrates BE callers/tests.
WP-3 supplies caller evidence but does not separately own
deletion. BE projection tests and FE hosted route stubs still mention A at the
inspected snapshots; those are concrete work, not a reason for indefinite support.
Remove the obsolete decorator and obsolete alias assertions together; keep B's
behavior tests. A calendar-only seven-day wait does not prove migration.

## 4. Existing lifecycle, Library storage and remaining gaps

| Area | Source-present implementation | Required disposition |
|---|---|---|
| Workspace lifecycle | `service.py:TradingRoomService` | Keep semantic owner; extract narrow extension interfaces as needed |
| Atomic mutation | `persist_workspace_with_version` calls `store.commit_workspace_mutation`; helper implemented through `LibraryStoreMixin` | Preserve expected-ETag/CAS, workspace/version/proposal effects and result receipt in the new transaction boundary |
| Whole-workspace accept | `accept_workspace_proposal` now accepts `if_match`; existing-workspace replacement has missing-header/wildcard checks | Retain source progress; verify concurrent acceptance and retry behavior rather than claiming no header exists |
| Workspace adapters | `TradingRoomStore`, `PostgresTradingRoomStore`, `make_trading_room_store` | Keep supported workspace and memory/test adapters; do not infer deployed durability from source |
| Library application service | `library_service.py:LibraryService` exists, with search/create/publish/install/upgrade behavior | Retain one Library service/API; replace constructor dependency on the whole `TradingRoomService` and `.store` with explicit repository + revision port + UoW |
| Library storage | `_LIBRARY_STATE_ID = "library-v1"`, separate from `"trading-room-v1"`; `_call` hydrates and rewrites Library state under a global row lock | Replace Library JSONB storage with normalized SQL repository; this is not a single combined Workspace/Library row, but Library remains one all-tenant blob |
| Search | `LibraryService.search_library` scans hydrated `search_rows.values()` | Indexed SQL query with server-side permission filtering; no full-state Python scan for the target Library |
| Capacity | Store sets 512 MiB retained-byte default and Library store checks it per tenant | Not an aggregate bound for the shared JSONB row, and not the target 64 GiB / 262,144-row normalized-storage budget |

Sources: [lifecycle][be-service], [store][be-store], [Library service][be-library-service]
and [Library mixin][be-library-store]. Current source has useful atomic behavior;
the remaining storage redesign must preserve it instead of replacing it with
separate uncoordinated commits.

The required normalized repository/migration is not established at this snapshot.
[Library Freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md) specifies the target files
`library_repository.py`, `workspace_revision_port.py`, `transaction.py` and
`migrations/001_agora_library_and_idempotency.sql` under the existing trading-room
package. They are target additions, not claims of existing infrastructure.

Install/upgrade must use one connection/transaction for Library installation,
workspace CAS/version, idempotency receipt and local audit/outbox effects. Pure
Library operations must not lock the global Workspace state. The owning migration
task supplies inventory, bounded backfill, reconciliation, cutover and rollback
evidence. Shared receipt migration includes both `_lib_receipts` in `library-v1`
and `_idempotency_receipts` in `trading-room-v1`. Final cutover gates every affected
Workspace/Library receipt writer, snapshots in Workspace-before-Library lock order,
and atomically switches the one receipt authority. The dependent wiring/retirement PR removes `_LIBRARY_STATE_ID`, old
Library hydration/serialization and old receipt writer branches after cutover.
There must never be two independently authoritative Library writers. Keep unrelated
workspace and supported memory behavior.

## 5. Data, Factor, rendering and proposal ownership

| Area | Source-present implementation | Corrective obligation |
|---|---|---|
| Data API | `trading_data/router.py:create_trading_data_router` exposes `POST /bff/agora/trading-data/query` and allowlist GET | Keep route; implement `request_version: "2.0"`, source + typed query and Registry identity through one command |
| Data request and dispatch | `trading_data/models.py`, `service.py`, `adapters.py` still select by `widget_type` | `data_source_id + query` becomes canonical resolution identity; `widget_type` remains capability/projection cross-check; enforce BE entitlement |
| FE data resolver | `WidgetDataResolver.ts`, `useWidgetData.ts` exist; editor calls the hook | Repair source/query/cache identity and contract parity; do not create another resolver or claim old `getWidgetData` still needs deletion |
| Factor projection | `trading_data/factor_series.py` calls `services/registry/factor_rule.py:evaluate_factor_series` | Reuse AST/owner with versioned timestamp/PIT/nullable semantics and bounded process execution; no second FE calculator |
| Factor defaults | Data service constructs Factor adapter with providers unset unless injected | Source default returns unavailable; not proof of a reachable production CPU exploit or of a working live provider |
| Rendering | `ChartSpecRenderer.tsx`, `registry.ts:chartRendererForKind` | ECharts default, Vega for specified grammar needs, Plugin component host reusing engines; migrate Agora Recharts and retire obsolete dispatch |
| Proposal bridge | `routes/common.py:_generate_workspace_proposal`; `WorkspaceCompiler` alias; `_build_winner_branch_views` factory | Generalize within existing flow, retain supported recipes, remove superseded fixed-only paths when migrated |
| OpenClaw generator | `integrations/openclaw/skills/agora/trading_room_workspace/skill.py` | Keep proposal output under the current lifecycle and permissions |

Sources: [data router][be-data-router], [data models][be-data-models], [data service][be-data-service],
[Factor projection][be-factor-series], [Factor evaluator][be-factor-rule], [FE resolver][fe-resolver],
[hook][fe-hook], [editor][fe-editor], [renderer][fe-renderer], [FE Registry][fe-registry],
[proposal bridge][be-common] and [OpenClaw skill][be-skill].

Factor source still aligns arrays by tail index and returns zero for some undefined
ratios/normalizations. These are defects, not parity requirements. Follow
[Data/Factor Freeze](./SD_FREEZE_DATA_FACTOR.md) for `factor_rule_eval.v2`, per-output
PIT snapshots, legitimate-zero preservation, null + validity reasons, and bounded
admission/queue/process termination. Do not turn global cutoff checks or an HTTP
timeout into claims of PIT safety or stopped CPU work.

The FE source routes metric/line/area/bar to Recharts while Registry v2 renderer
metadata does not list Recharts. Fix actual dispatch/Registry parity. Recharts also
has consumers outside Agora (`components/ui/chart.tsx`, two management detail tabs,
and `management/pages/studios/FormulaStudio.tsx`); deleting the package requires
their owners' migration. The current [bundle checker][fe-budget] budgets management
entry gzip at 800 KiB and Evidence at 150 KiB; this is not an established aggregate
Agora budget or a measurement that four engines already violate it.

Plugin release eligibility requires the **target**, not yet existing, typed
`POST /bff/agora/widget-runtime/status` operation in [Plugin Freeze](./SD_FREEZE_PLUGIN_RUNTIME.md).
It resolves authorized canonical Workspace/proposal context and exact pins through
the existing Registry/Library authorities. This is one distinct status read with
its own BE task/consumer dependency, not another data query, Registry store or
revocation writer. The freeze defines bounded full/unchanged responses and freshness;
a native imported module cannot be instantly unloaded or CPU-preempted by this read.

### 5.1 Canonical Registry, versioned contracts and one generated bundle

| Artifact | Verified present behavior | Required correction |
|---|---|---|
| Registry release | Canonical `widget_registry.v2.json`; loader hashes exact file bytes and formats `sha256:<64 lowercase hex>` | Same format in Library lock/fixtures; unrelated package/content hashes keep their own specified format |
| FE projection | `src/agora/widgets/widget_registry.v2.json` and generated contracts | Preserve immutable release bytes; new Factor/plugin registration needs a new release and generated FE projection, not mutation of published v2 |
| Generated types | `types.ts`, `contract-snapshot.json` from `contract-drift-check.mjs`; `tradingRoomTypes.ts` re-exports generated types | Historical duplicate hand-maintained ChartSpec has been removed; do not recreate it |
| Bundle discovery | Generator defaults to `bundle_index.v1_13.json` and additionally enumerates `widgetV31SchemaRels`; canonical v1_14 exists, v1_15 does not | One release owner publishes successor bundle, candidate v1_15 extending v1_14; enumerate all required schemas and switch all consumers together |
| Schema groups | `specs/agora/v3_1/` exists; planned Library `v16/` is absent | Both can be separate groups in one bundle; neither independently owns `bundle_index.v1_15.json` |
| Interaction versions | ChartSpec 1.0 uses `params`; published 2.0 uses `args`; WidgetSpec 2.1 refers to ChartSpec 2.0 | New ChartSpec 2.1 / WidgetSpec 2.2 write `params`; retain explicit older-version readers, no same-version union of three names |

Sources: [canonical Registry][be-registry-json], [loader][be-registry],
[FE Registry JSON][fe-registry-json], [generated types][fe-types],
[workspace type exports][fe-tr-types] and [generator][fe-generator].
The supplemental generator list currently does provide generation for the v3_1
schemas; default v1_13 does not imply they are all ignored. Remove that supplemental
authority only when the single successor bundle fully replaces it. If v1_15 is
already allocated at implementation time, the same release owner chooses and
records one successor and updates every consumer, rather than overwriting it.

New WidgetSpec 2.2 query uses the same source-discriminated query union as data
request v2. Unsupported legacy filters/sort/window cannot be silently dropped.
Version-specific `payload`/`args` compatibility is limited to actual historical
interaction contracts; unrelated `WorkspaceLayoutOperation.payload` remains valid.

## 6. Mandatory disposition ledger

| Artifact / branch | Current source disposition | Owner and closure evidence |
|---|---|---|
| Editor `getWidgetData` switch and invented candidate defaults | `RETIRED_IN_SOURCE` at inspected FE snapshot | WP-1 records existing deletion, verifies live source/query outcomes; does not duplicate completed work |
| Handwritten `tradingRoomTypes.ts:ChartSpecV1` | `RETIRED_IN_SOURCE`; generated re-export remains | Schema owner verifies generated contract and supported-record round trips |
| Resolver widget-type-only query/cache identity | `MIGRATE_DELETE` | WP-1 BE/FE contract and adapter PRs, then thin wiring PR; source/query/auth/version isolation tests |
| Factor tail alignment / invalid-zero semantics | `MIGRATE_DELETE` for new semantics | WP-4 versioned evaluator; preserve historical identity without silently relabeling old results |
| Whole-Library JSONB writer and Python full-state search | `MIGRATE_DELETE` | WP-8 repository/migration + dependent transaction wiring PR; backfill/cutover/rollback and old-writer removal evidence |
| Existing Workspace lifecycle CAS/receipt and supported memory adapter | `KEEP_EXTEND` | Workspace port/UoW owner retains atomic semantics; no unrelated rewrite or deletion |
| Workspace Alias A | `TEMP_COMPAT` then delete | Sole P0 BE task above owns lifecycle retirement; depends on FE migration; Alias B retained |
| Agora Recharts renderer/dispatch | `MIGRATE_DELETE` | WP-5 chart and interaction parity, actual dispatch/Registry match; remove dependency only after all repository consumers migrate |
| Hardcoded supplemental schema list | `TEMP_COMPAT` then delete | Single successor bundle + generated output parity; no second bundle authority |
| D1 proposal/review/build/host/activation/revocation chain | `TARGET_GAP` | WP-7 explicit implementation tasks; existing validator is not a completed release pipeline |
| Supported saved-version readers, recipes and plugin pins | `KEEP` with named support policy | Canonical compatibility/release owner; do not delete while supported records require them |

Each implementation row records actual repo/base SHA, exact symbols and callers,
task owner, PR dependencies, migration/release boundary and evidence commit. A
completed merge without these receipts does not close a remaining retirement row.
“Unused” without caller/reference analysis is insufficient evidence for deletion.

## 7. Retirement and completion gates

Cleanup belongs to the feature replacing the old path. The owning task cannot be
declared complete while its obsolete active writer, alias, switch or dependency is
only assigned to an unnamed future cleanup. Compatibility must name supported
versions, consumers, owner, removal trigger and release boundary. It may decode
historical records or forward to the one operation; it may not preserve competing
authorities.

Use actual module PRs and thin wiring/retirement PRs from [08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md),
with TaskStore `depends_on` and explicit functional/hosted dependency tracks where
needed. Every PR has one real author and canonical review path; shared files have
an ordered writer chain. Source merge, deployment and acceptance are distinct
records. Automatic integration merges reviewed changes; it does not supply missing
application code. Acceptance requires focused behavior evidence, compatible
contract/Registry identities and caller traces for manual, Servant and Library use.

[be-workspaces]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/routes/workspaces.py
[be-tr-router]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/router.py
[be-service]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/service.py
[be-store]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/store.py
[be-library-service]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/library_service.py
[be-library-store]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/library_store.py
[be-data-router]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/router.py
[be-data-models]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/models.py
[be-data-service]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/service.py
[be-factor-series]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/factor_series.py
[be-factor-rule]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/registry/factor_rule.py
[be-common]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_room/routes/common.py
[be-skill]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/integrations/openclaw/skills/agora/trading_room_workspace/skill.py
[be-registry]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/widget_registry.py
[be-registry-json]: https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/specs/agora/widget_registry.v2.json
[fe-client]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/lib/bff-v1/agora/tradingRoom.ts
[fe-resolver]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/WidgetDataResolver.ts
[fe-hook]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/useWidgetData.ts
[fe-editor]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/trading-room/WorkspaceGridEditor.tsx
[fe-renderer]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/ChartSpecRenderer.tsx
[fe-registry]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/registry.ts
[fe-registry-json]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/widget_registry.v2.json
[fe-types]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/lib/bff-v1/agora/types.ts
[fe-generator]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/scripts/contract-drift-check.mjs
[fe-tr-types]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/lib/bff-v1/agora/tradingRoomTypes.ts
[fe-budget]: https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/scripts/bundle-budget-check.mjs
