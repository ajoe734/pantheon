# Agent work packages and PR dependencies — Agora visualization and Library

- Revision: **2.3** — executable task/PR dependencies and component ownership.
- Date: **2026-12-08**. Replaces revision 2.2's fixed card count and manual shared-file patch handoff.
- Parents: [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Roadmap](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), [Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md), [source inventory](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md), [correction decisions](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md).
- Contract authorities: [Schema/Registry freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor freeze](./SD_FREEZE_DATA_FACTOR.md), [Library persistence freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md).
- Scope: delivery design only. This document creates no canonical task, dispatch, assignment, review approval, product implementation or deployment. Planning labels below are not TaskStore IDs.

## 1. Use the existing Supervisor and per-task PR workflow

Each component owner implements, tests and submits its own scoped PR. A shared-file change is another explicit source task/PR with an assigned owner and real `depends_on` relationships. There is no universal integration writer, patch-request inbox or helper transport for workers to submit code through.

The applicable authorities are [Supervisor Authority V2](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/docs/02-architecture/supervisor-authority-v2.md), [dispatch policy](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/.orchestrator/dispatch_policy_contract.md) and [Git workflow](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/docs/conventions/GIT_WORKFLOW.md). Their division of responsibility is binding:

| Responsibility | Existing owner / mechanism |
|---|---|
| Canonical task lifecycle, current assignment and dependency state | TaskStore; admission or changes through existing governed commands |
| Runnable work, capacity and execution lease | Existing Supervisor/Dispatcher/Worker Manager |
| Component code and thin wiring code | The actual assigned owner of that task's PR, with an explicit artifact/file scope |
| Independent review | Assigned reviewer bound to the exact PR head; use the project's cross-family review policy |
| Task PR merge | Existing `auto_integrator.py`, after canonical review/CI checks; it merges the approved head and **does not author source wiring** |
| Deployment and hosted acceptance | Existing release/deployment/acceptance paths and explicit completion tracks |

Workers use the existing task branch, commit, handoff and finalization helpers. `task_finalize.sh`/`safe_pr.sh` push or open PRs; they are not a substitute merge authority. A changed head/base needs the normal refreshed handoff/review. Do not introduce a second dispatcher, scheduler, inbox, task database, file-level lock service, coordinator runtime or manual-pending fallback to execute this document.

### 1.1 Terminal prerequisites and hosted prerequisites are different

String TaskStore `depends_on` entries are **terminal dependencies**. Use them for contract/seam/component/wiring PR order, and bind the dependency's actual accepted output SHA and successful delivery outcome in the consumer's handoff. A terminal canceled/superseded task supplies no implementation artifact; do not accept its status as proof that its promised schema or module exists.

Use the existing `dependency_tracks` only where a consumer actually requires `functional` or `hosted` completion. Those dependencies require an explicit `completion_tracks.<track>` record with status `done`; neither `done` nor `review_approved` implies hosted success. Local module development can proceed against merged interfaces while an unrelated hosted acceptance track waits. Shared dev lease and existing deployment rules still apply.

Do not add an all-SD, all-backend or all-hosted barrier. The required dependency is the interface or real owner used by that slice. The P0 ordering below is a work-priority and activation constraint, not a new functional gate before the dev switch.

## 2. Known ownership chains and evidence boundaries

Source inspection for this plan is pinned to Pantheon **`ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`** and execute-plans **`03484ef46bdfeb953468ab39fce39f811b631ee6`**. They are separate repositories and checkouts. Do not put the FE repository inside Pantheon.

The following task identities are verified historical source/PR/evidence references. They help the canonical admission owner find existing responsibility; **this table is not a readout of live TaskStore status, current assignment, completion tracks or dispatch**. Merged earlier work does not automatically satisfy a new correction dependency. A follow-up uses the real task identity returned by the existing workflow and remains attached to the established owner chain; do not invent an ID from a planning label or reopen a closed task by editing JSON.

| Existing task identity | Responsibility / evidence reference |
|---|---|
| `AGORA-VIZ-ARCH-V21-DOCS-20261207` | Prior architecture/documentation chain |
| `AGORA-VIZ-SD-SCHEMA-REGISTRY-20261207` | Schema/Registry contract chain |
| `AGORA-VIZ-SD-DATA-FACTOR-20261207` | Data/query/Factor contract chain |
| `AGORA-VIZ-SD-LIBRARY-PERSISTENCE-20261207` | Library persistence contract chain |
| `AGORA-VIZ-WP2-CANONICAL-CONTRACTS-BE-20261207` | BE contracts; [Pantheon PR 8561](https://github.com/ajoe734/pantheon/pull/8561) |
| `AGORA-VIZ-WP2-CANONICAL-CONTRACTS-FE-20261207` | FE generated contract consumers; [execute-plans PR 1200](https://github.com/ajoe734/execute-plans/pull/1200) |
| `AGORA-VIZ-WP1-WIDGET-DATA-RESOLVER-20261207` | FE resolver; [execute-plans PR 1201](https://github.com/ajoe734/execute-plans/pull/1201) |
| `AGORA-VIZ-WP3-PROPOSAL-FACTORY-20261207` | Existing proposal factory; [Pantheon PR 8565](https://github.com/ajoe734/pantheon/pull/8565) |
| `AGORA-VIZ-WP4-FACTOR-SERIES-OWNER-20261207` | Factor owner extension; [Pantheon PR 8563](https://github.com/ajoe734/pantheon/pull/8563) |
| `AGORA-VIZ-WP6-BOUNDARY-VERIFICATION-20261207` | Boundary verification; [Pantheon PR 8576](https://github.com/ajoe734/pantheon/pull/8576) |
| `AGORA-VIZ-WP8-LIBRARY-BACKEND-20261207` | Library / Workspace lifecycle backend; [Pantheon PR 8571](https://github.com/ajoe734/pantheon/pull/8571) |

PR 1201's description explicitly said its request/response shape was inferred while the Data/Factor freeze was unavailable. The current source therefore needs the V2 query contract handoff and parity checks; a merged resolver PR alone does not close the source/query disagreement. Schema generation and Registry pin loading already exist, and must be extended rather than recreated.

### 2.1 PR 8587 responsibility reconciliation

[PR 8587's document head `e513f1e60f36bb0b73669130d7e1bfe8c1cb765f`](https://github.com/ajoe734/pantheon/blob/e513f1e60f36bb0b73669130d7e1bfe8c1cb765f/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) lists the following correction task IDs. Preserve their responsibilities, but its heading describing a live graph and its abbreviated dependency strings are not live TaskStore evidence. This revision has not read or changed their canonical state. Reconcile artifact scopes, assigned owners and full real dependency IDs through the existing governance before dispatch; do not copy the old blanket WP-5 → WP-7 → Library serialization.

| PR-listed task identity | Preserved responsibility and this document's planning mapping |
|---|---|
| `AGORA-VIZ-ARCH-V23-DOCS-20261208` | Current design correction chain and PR 8587; contract/doc handoff |
| `AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208` | Existing FE proposal-accept `If-Match` caller parity, generated contracts, source/query/pin forwarding and action `params`: CONTRACT-FE, RESOLVER, DATA-FE-WIRE and scoped caller corrections. The task name does not authorize a second `params` query envelope. |
| `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` | Existing BE data scope/provider/entitlement and proposal wiring responsibilities, plus the **sole target ALIAS-RETIRE task identity** as the WP-8 BE Workspace lifecycle correction. QUERY-BE, provider wiring and PROPOSAL-TEMPLATE-WIRE producer scopes must be reconciled into actual scoped tasks/PRs where needed. |
| `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208` | CSP-BASELINE: actual FE document policy in existing Caddy/release ownership; required hosted renderer/plugin evidence, not a prerequisite to independent module coding |
| `AGORA-VIZ-P0-FACTOR-HARDENING-20261208` | FACTOR-NUMERIC, FACTOR-EXEC, FACTOR-WIRE and Factor activation evidence; the same WP-2 contract owner supplies the real Factor Registry release/generation dependencies |
| `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` | LIB-PORT, LIB-REPOSITORY, LIB-DOMAIN and LIB-BE-WIRE: normalized tables, both receipt banks, preview/proposal migration, remaining legacy idempotency callers, ACL/revocation and cutover. Library schema group remains v16 under the common bundle owner. |
| `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208` | FE-SEAM, ECHARTS-PARITY, VEGA and RENDER-FE-WIRE, with the existing dependency/budget owner; module development proceeds on frozen interfaces |
| `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261208` | Historical task reference from the original PR head; the newer repository mapping in §2.2 names `AGORA-VIZ-WP7-V23-D1-WIRING-20261208` for the follow-through. Do not admit a competing runtime task from this old reference. |
| `AGORA-VIZ-WP8-LIBRARY-FRONTEND-20261207` | LIB-UI, LIB-FE-WIRE and actual FE alias migration producer; only plugin-specific journeys require plugin activation |
| `AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207` | Cross-feature hosted evidence using explicit completion tracks and exact served identities; no inferred completion from this table |

The sole Alias A retirement identity is **`AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`**. Its semantic responsibility is the BE Workspace lifecycle/WP-8 retirement lane; FE migration is a producer, not a co-owner. Verify/update that task's alias artifacts and actual FE `depends_on` through canonical governance before dispatch. Do not create a competing WP-8 task or claim this document has performed the assignment/contract change.

Avoid a task-level cycle: this P0-BE task cannot simultaneously be the terminal QUERY-BE prerequisite of a FE migration task and depend on that same FE migration task for Alias deletion. Keep Alias retirement on the named task; represent any required query/provider/proposal producer work as real separately scoped task/PR outputs under the existing owner chain, or consume already verified outputs. Do not fake a completed dependency or use a document label as a task ID to resolve the cycle.

### 2.2 Preserve the existing plugin PR and newer responsibility mapping

The newer [problem register at `aa5c7f269703ae675ad5ba89278e9f2ddf9410b3`](https://github.com/ajoe734/pantheon/blob/aa5c7f269703ae675ad5ba89278e9f2ddf9410b3/docs/operations/problem-register.md) names **`AGORA-VIZ-WP7-V23-D1-WIRING-20261208`** as the v2.3 follow-through and explicitly preserves **`AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261207` / [execute-plans PR #1202](https://github.com/ajoe734/execute-plans/pull/1202)**. This is the current repository ownership reference, superseding the original PR's `...PLUGIN-RUNTIME-20261208` planning reference. It does not prove a live TaskStore transition or authorize creating a duplicate task.

PR #1202 was open at the inspected head `ab38c675e422a9f2f695695a45510a21e3252895`. Its source contains `src/agora/plugins/hostApi.ts`, `PluginRuntime.ts`, `PluginWidgetHost.tsx`, `catalog.ts` and the `candidate-funnel-bars` component. Preserve and reconcile those modules through that existing PR/owner chain. The v2.3 follow-through maps PLUGIN-RECORD-SEAM, PLUGIN-CI, PLUGIN-HOST, PLUGIN-REVOKE, PLUGIN-STATUS-WIRE and PLUGIN-ACTIVATE to actual scoped producers and wiring tasks as needed. Do not implement a second Plugin Host or require another example component to replace this existing contribution. The [Plugin Freeze](./SD_FREEZE_PLUGIN_RUNTIME.md) specifies the digest, ABI, `params`, data, generated-catalog and status corrections that remain necessary; source presence and locally reported tests do not satisfy them automatically.

The register records a serialized execution plan. This document's narrower interface/module dependencies are a **proposed correction to that plan**, not a claim that canonical dependencies have already changed. Reconcile them through the existing governed dependency/assignment commands before parallel dispatch. Preserve any real safety or hosted prerequisites; remove only blanket sequencing that is replaced by verified producer contracts and explicit shared-file wiring order.

## 3. Admission packet: make every planned slice executable

Before admitting a slice, use the existing task/artifact contract to record the following. These are required contents of that contract and its evidence, not a new packet format or a second task store.

| Required item | Decidable content |
|---|---|
| Responsibility | Existing WP/owner chain, one actual assigned owner, repository, task identity and reviewer from canonical admission |
| Inputs | Exact source base, merged producer PR/commit, frozen contract/schema/artifact versions and hashes |
| Files | Exact file allowlist, including migrations, tests, generated outputs, manifests and lockfiles; planned new files identified as new |
| Dependencies | Real TaskStore IDs replacing the relevant planning labels; source prerequisites in `depends_on`, necessary functional/hosted prerequisites explicitly in `dependency_tracks` |
| Output | Its own PR, exact head, source artifact/evidence paths and integration surface |
| Wiring | Either the slice contains its full wiring, or it names the actual dependent thin wiring task/owner and the call sites that task changes |
| Retirement | Replaced code/routes/types/registrations/defaults to delete, caller migrations, bounded compatibility exception and named owner/deadline |
| Acceptance | Meaningful positive/negative checks, actual owner call path, concurrency/performance or migration evidence where relevant, and separate source/deployed/hosted claims |

A component's local tests may pass against frozen fixtures before real integration. Test fixtures are not production fallback data, another SDK/store or proof of a deployed provider. A component PR may close its component task while a separately assigned wiring task remains open; the WP/feature does not close until the wiring and retirement tasks have delivered. A missing wiring owner is an admission defect, not a later cleanup item.

File overlap is resolved **before concurrent admission**: extract a necessary extension seam in a small prerequisite PR, or give later writers real dependencies on earlier writers of that file. A markdown “exclusive writer” title does not serialize TaskStore work. Do not assign a large service or all frontend hosts to one permanent writer when disjoint modules can progress independently.

## 4. Contract and P0 data/persistence lanes

Planning labels in the tables are local document references only. The canonical admission owner resolves them to actual task IDs and verifies output SHAs. `Correction freeze` means the merged revision-2.3 contract relevant to the slice, not an invented task ID. Source rows use full repository-relative paths where practical. In tables, BE `trading_room/...` and `trading_data/...` abbreviate `services/control-plane/bff/agora/trading_room/...` and `services/control-plane/bff/agora/trading_data/...`; sibling filenames inherit that explicitly named directory. FE paths are relative to execute-plans. Exact affected tests/fixtures are added to the task's artifact scope before admission.

| Planning label / accountable owner | Own PR output and source scope | Terminal source prerequisites | Required closure |
|---|---|---|---|
| **CONTRACT-BE** — WP-2 BE contract owner | Published new ChartSpec 2.1 / WidgetSpec 2.2, Data V2, Library and Plugin artifact/status schemas; bundle/Registry manifest/validation changes under `services/control-plane/specs/agora/`, `services/control-plane/bff/agora/widget_registry.py` and existing release checks | Correction freezes for the particular schema subsets | `params` is the only new action field; old constants/bytes retained; prefixed exact-byte Registry pins; candidate bundle 1.15 extends 1.14 and contains v3_1 + v16 + new schemas; one version allocator |
| **CONTRACT-FE** — WP-2 FE contract owner | `scripts/contract-drift-check.mjs`, generation handoff, `types.ts`, snapshot, generated Registry files, re-exports and version-aware `registry.ts` readers/validators | CONTRACT-BE merged artifacts | Regenerate from one pinned bundle; delete `widgetV31SchemaRels` supplemental source list; old readers + new writers agree; preserve Workspace camelCase API projections |
| **QUERY-BE** — WP-1 Data/query owner | Existing `trading_data/router.py` / `service.py` V2 dispatch and source resolver seam; `services/control-plane/bff/agora/router.py` supplies actual ordinary-provider/entitlement wiring under its admitted scope | CONTRACT-BE's Data V2 subset | Same `POST /bff/agora/trading-data/query`; `data_source_id + query` selects the operation, `widget_type` + Registry pin cross-check capability; authenticated context supplies authority; bounded legacy parser only |
| **FACTOR-REGISTRY-BE** — WP-2 canonical release owner | Reviewed immutable successor Registry entry for `factor_series` / `agora.factor.series`, matching Registry schema/manifest/validation fixtures | CONTRACT-BE and FACTOR-WIRE's safe source implementation; the exact release identity is allocated by this same owner | Actual Factor source/field/capability mapping; retain v2 bytes; do not wait for plugin work or reuse a plugin-only release promise |
| **FACTOR-REGISTRY-FE** — WP-2 FE generation owner | Generated release projection/manifest/types from the actual Factor Registry release; no manual catalog | FACTOR-REGISTRY-BE and CONTRACT-FE | Exact BE/FE release/checksum/capability parity; supported older releases retained |
| **CSP-BASELINE** — PR-listed P0 Caddy/release owner | Existing `deploy/caddy/dev.Caddyfile.tmpl`, associated security-header tests and actual served FE release-policy evidence | Actual frontend origin/build-policy inventory | Shipped script policy excludes `unsafe-eval`; audit affected app origins/inline handling. Local renderer tests need a strict-policy fixture; hosted activation additionally needs this real policy evidence. |
| **FACTOR-NUMERIC** — WP-4 canonical evaluator owner | `services/registry/factor_rule.py` and owner-local semantics/parity fixtures | Corrected Data/Factor numeric/time/PIT contract | Versioned `factor_rule_eval.v2`; timestamp/calendar alignment, PIT availability/lag, explicit null/validity reasons and no false-zero or look-ahead repair by the chart |
| **FACTOR-EXEC** — WP-4 series execution owner | Existing `trading_data/factor_series.py` and narrow execution/provider modules/tests under the existing owner | CONTRACT-BE's Factor types plus frozen evaluator/provider interface | Bounded process execution, calibrated cost/admission/deadline/cancellation/cache and real governed provider interface; no synchronous CPU-heavy evaluator on the BFF event loop; no new calculation service |
| **LIB-PORT** — WP-8 BE Workspace lifecycle owner | Narrow `trading_room/workspace_revision_port.py` and `transaction.py` seams, plus only required existing caller edits | Corrected Library transaction/operation contract | One existing Workspace mutation/revision operation accessible through a transaction port; explicit shared receipt authority/UoW; inventory Workspace-only and cross-domain writers as well as Library writers; no `TradingRoomStore` inheritance/mixin requirement |
| **LIB-REPOSITORY** — WP-8 Library persistence owner | `trading_room/library_repository.py`, `library_models.py`, `library_budgets.py`, normalized `agora` SQL and `trading_room/migrations/001_agora_library_and_idempotency.sql`, scoped storage tests | LIB-PORT; CONTRACT-BE only for schema types actually imported | Normalized/indexed Library tables in the same BFF process/schema; versioned migration/spec digest/catalog readback; bounded backfill/cutover/quota/search evidence for both `_lib_receipts` in `library-v1` and `_idempotency_receipts` in `trading-room-v1`; no global JSONB Library state |
| **LIB-DOMAIN** — WP-8 Library operation owner | Refactor only the existing `library_service.py` to consume the port/repository interface; focused import/export/access tests. Shared model/budget changes belong to LIB-REPOSITORY. | LIB-PORT and applicable CONTRACT-BE Library/schema pins | Preserve one existing Library service; implement access/idempotency/pin/recipient rules using injected narrow ports, no copied service or second Workspace writer |
| **RESOLVER** — WP-1 FE resolver owner | Existing `WidgetDataResolver.ts`, `useWidgetData.ts` and focused tests | CONTRACT-FE's generated Data V2 types | Canonical request mapping and state/cancellation/cache semantics; states `ok\|empty\|stale\|denied\|unavailable\|loading`; no invented rows/default scores or renderer-specific fetch |
| **LIB-UI** — WP-8 FE Library owner | Existing/planned `src/lib/bff-v1/agora/library.ts` client, disjoint `src/agora/library/` panels/dialogs and tests listed by Library Freeze §5.2; exact files admitted with the API contract | CONTRACT-FE's Library/API subset | Save/search/share/install/import/upgrade/rollback/remove and denied/missing/revoked states using the canonical client; no separate editor or apply path |
| **PROPOSAL** — WP-3 proposal owner | Existing `integrations/openclaw/skills/agora/trading_room_workspace/skill.py` and assigned factory/template modules/tests | CONTRACT-BE proposal/Registry subset | New schema writes and two strategy lenses through existing `view_factory`; installed-template input through the same proposal/accept operation, no Workspace Compiler service |
| **BOUNDARY** — WP-6 boundary owner | Assigned tests and evidence only; findings corrected by each actual source owner | Each available frozen interface; assembled source dependencies only for the trace being verified | Product data/Library refresh remains in product owners; Persona/OpenClaw uses the same validation/revision path; no grant, management or execution bypass |

`workspace_revision_port.py`, `transaction.py`, `library_repository.py` and the stated SQL migration are **target files**, not claims that an existing implementation or migration runner already provides them. The Library freeze defines the migration deliverables and recovery model. Current `prod_preflight.py` does not establish a general `schema_migrations` ledger; reuse the existing release migration-spec/digest/readback mechanism and implement the missing operation explicitly.

The existing Library/Workspace migration chain owns both receipt banks. It captures consistent source identities for `library-v1` and `trading-room-v1`, migrates all still-valid receipts, and gates **all affected Workspace and Library mutation writers**, including preview/proposal writes, during final reconciliation. The final legacy lock order is Workspace row then Library row; verify exact request hash/status/ETag/immutable result reference replay, then switch shared receipt authority and remove both old receipt branches. Keep unrelated Workspace state storage. Use Library Freeze's precise protocol and bounded large-response reference retention; no extra migration task/owner is needed solely for receipts.

The Library repository is independent of the legacy global JSONB store while remaining in the same BFF process and `agora` schema. Library-only reads/writes do not acquire the global Workspace row lock. Operations changing a Workspace use the one Workspace revision port and the selected transaction/recovery protocol. Do not preserve a permanent dual-write or put Library metadata back into `PostgresTradingRoomStore` to avoid defining the port.

P0 query identity, Factor correctness/CPU containment and normalized Library persistence receive scheduling priority. The Factor numeric and execution modules, Library repository and domain modules, FE resolver/UI, and proposal work can develop in parallel where their merged interfaces and file scopes permit. A real-data activation waits for the relevant repaired owner; a component fixture pass is not an activation dependency substitute.

## 5. Required renderer and plugin lanes

ECharts remains the primary chart adapter. Vega-Lite remains required for the reviewed composition subset. Plugin Runtime remains required as a **reviewed component host**, not a fourth general-purpose chart engine. It receives normalized data and permitted events through the same host interfaces; plugins do not fetch through a private data path or choose their own evaluator.

Stop adding Recharts use. Migrate the current Agora subset to ECharts with tested parity and delete the superseded Agora adapter/routing when that migration lands. Historical compatibility is bounded by explicit records and owners; permanent parallel implementations are not the target.

| Planning label / accountable owner | Own PR output | Terminal source prerequisites | Required closure |
|---|---|---|---|
| **FE-SEAM** — WP-5 FE runtime owner | Small prerequisite change to existing `ChartSpecRenderer.tsx`, `registry.ts` and necessary Workspace host wiring: closed version-aware adapter/host interfaces and lifecycle/event/data seams | CONTRACT-FE | Preserve the canonical renderer/Workspace entry; enable disjoint adapter/host modules without every worker editing the same host; no generic replacement framework/catalog |
| **RENDER-PINS** — Existing FE release/dependency owner | Existing package manifest/lock and release/OSS inventory updates with one compatible pinned Vega/host dependency set | Relevant composition/host ABI freeze | Reproducible locked dependencies and existing build/OSS checks; no second package inventory or dependency updater |
| **ECHARTS-PARITY** — WP-5 chart adapter owner | Assigned ECharts adapter module extraction/extension and focused visual/data/interaction tests | FE-SEAM | Metric/line/area/bar and other actual migrated cases preserve values, null gaps, labels, theme, resize/dispose, interactions and accessibility; prove actual Registry/adapter selection parity |
| **VEGA** — WP-5 Vega owner | Disjoint reviewed composition/compiler/selection adapter modules and tests | FE-SEAM and RENDER-PINS | Closed ChartSpec 2.1 compilation, strict CSP/external-expression rejection, bounded composition/selection, linked-event loop prevention, cleanup and representative real-data cases |
| **PLUGIN-RECORD-SEAM** — WP-7 plugin release owner | Implement and merge the proposal/review/release-record mapping and persistence, host ABI and versioned fixtures through existing product/release owners; own target `services/control-plane/bff/agora/trading_room/migrations/002_agora_widget_plugin_release_state.sql` (confirm its unused number through the existing migration owner; never edit Library 001); consume generated `PluginArtifactManifestV1` and `PluginRuntimeStatusRequestV1` / `PluginRuntimeStatusResponseV1` from the one bundle | CONTRACT-BE/CONTRACT-FE plugin schema subset and corrected plugin/Registry/data capabilities | Exact proposal/review identity, reviewer decision, source/PR/CI/artifact linkage, immutable descriptor/digest, activation/revocation records and module ABI. Fix concrete record/file ownership before consumers start. |
| **PLUGIN-CI** — WP-7 build owner | Existing CI/release integration, artifact validation and build-generated module allowlist | PLUGIN-RECORD-SEAM; RENDER-PINS where dependencies change | Review/CI checks bind the exact source/artifact; unknown modules/digests/capabilities cannot enter shipped allowlist; no remote arbitrary-code loader |
| **PLUGIN-HOST** — WP-7 FE host owner | Reconcile PR #1202's `src/agora/plugins/hostApi.ts`, `PluginRuntime.ts`, `PluginWidgetHost.tsx` and reviewed component modules/tests; add the missing shared `runtimeStatus.ts` manager | PLUGIN-RECORD-SEAM and FE-SEAM, plus required RENDER-PINS; preserve the existing runtime PR/owner chain in §2.2 | Pinned mount/update/unmount, controlled data/event access, failure isolation, complete timer/listener/subscription cleanup; no second host, ABI, data or chart entry |
| **PLUGIN-REVOKE** — WP-7 BE plugin lifecycle owner | Target `services/control-plane/bff/agora/widget_runtime_status.py`, canonical release-state/Library tombstone readers and revocation/status behavior | PLUGIN-RECORD-SEAM and generated status types; actual required state-reader interfaces | Implement target `POST /bff/agora/widget-runtime/status`: authorize Workspace/proposal context before deriving pins; exact request/status/freshness behavior from Plugin Freeze, HTTP 200 `full`/`unchanged` without invented 304 semantics; no revocation microservice |

### 5.1 D1 is a design input, not delivered infrastructure

[D1](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md) is a short design draft. Existing descriptor validation is useful code, but it does not prove an implemented proposal store, review workflow, CI allowlist generation, runtime host or revocation/activation chain.

WP-7 therefore has at least four independently reviewable deliverable groups:

1. **Proposal/review/release records and ABI** — PLUGIN-RECORD-SEAM supplies the actual persisted identity model and maps it to existing PR/review/artifact records. It must identify exact files/operations and merge the interface before consumers rely on it.
2. **CI/build allowlist and artifact identity** — PLUGIN-CI extends the existing CI/build/release path and binds exact review/source/artifact identities.
3. **Runtime component host** — PLUGIN-HOST implements the governed lifecycle, data/event boundary and first reviewed component.
4. **Revocation and activation** — PLUGIN-REVOKE plus PLUGIN-ACTIVATE below enforce state transitions, invalidation, dependency checks and a reviewed release. No separate runtime or service is introduced for revocation.

After the record/ABI seam merges, CI, host and revocation modules can run in parallel under disjoint file scopes. The first reviewed plugin and its Registry activation cannot be accepted by citing the D1 document. Their own tests, source/CI/review/artifact records and real integration are required. Existing Registry v2 contains no plugin entry; activation publishes a new immutable Registry release through the WP-2 release owner, retaining prior bytes/pins.

### 5.2 Measure the existing budgets and honor other owners

At the inspected FE source, `scripts/bundle-budget-check.mjs` measures **Management initial entry gzip with an 800 KiB budget** and an Evidence entry budget of 150 KiB. It is not an 800 KiB sum of all Agora chunks. Report initial-entry results, the actual Agora route load and the incremental asynchronous renderer/host chunks separately using the existing build artifacts/checker; extend its evidence where needed, not a second budget system. Do not claim a measured budget violation merely from counting libraries.

Agora migration is required, but repository-wide Recharts package removal has additional owners. `src/components/ui/chart.tsx` and Management `PersonaEvaluationsTab`, `StrategyPerformanceTab` and `FormulaStudio` still import it. The final dependency-removal PR requires their actual migration/no-import evidence. Do not delete their dependency blindly or keep the Agora adapter merely because another product surface still needs the package.

## 6. Thin wiring, activation and retirement PRs

These are ordinary owned source tasks, not work delegated to `auto_integrator.py`. Their owners write code, obtain independent review and hand off exact PR heads through the same workflow as every other component.

| Planning label / **single accountable owner** | Exact integration purpose | Required terminal `depends_on` producers | Acceptance / retirement in this PR |
|---|---|---|---|
| **FACTOR-WIRE** — WP-4 Factor owner | Existing `trading_data/service.py` and scoped `services/control-plane/bff/agora/router.py` provider wiring connect the repaired evaluator, execution/provider module and V2 result | QUERY-BE, FACTOR-NUMERIC, FACTOR-EXEC | Real governed provider plus numeric/time/PIT/null parity and calibrated admission/cancellation; delete obsolete sync/tail-align/false-zero paths for the new semantics, retaining only explicitly versioned historical behavior |
| **LIB-BE-WIRE** — **WP-8 BE Workspace lifecycle owner** | Inject normalized repository/UoW into existing `library_service.py`; connect existing `routes/library.py`, `routes/common.py`, `router.py`, `service.py`, `store.py` and retire `library_store.py` coupling only where needed | LIB-PORT, LIB-REPOSITORY, LIB-DOMAIN; migration/backfill/cutover proof for both receipt banks and all affected mutation writers | Same Library operations and one Workspace mutation writer; remove `_LIBRARY_STATE_ID`/`library-v1` JSONB reader/writer, superseded receipt branches in both domains and mixin coupling, obsolete wrappers/flags and dual writes; preserve the Workspace state adapter; verify Workspace-only and committed-install replay plus quota/search/recovery behavior |
| **DATA-FE-WIRE** — WP-1 FE resolver owner | Canonical `tradingRoom.ts` client and `WorkspaceGridEditor.tsx` use the V2 resolver/registered data path | QUERY-BE, RESOLVER, FE-SEAM; Factor-specific enablement is a separate dependent slice below | Correct source/query/capability request and errors, authenticated-context isolation, cancellation and no old-switch/fabricated-value fallback. Non-Factor cases need not wait for Factor activation; this task does not enable a missing Registry capability. |
| **FACTOR-ENABLE-FE** — WP-1 FE resolver owner for the Factor slice | Existing resolver/client/host enables the reviewed Factor capability using the real generated release | FACTOR-WIRE, FACTOR-REGISTRY-FE and DATA-FE-WIRE; prior writers of any actually changed shared files | Real provider/PIT/resource evidence, exact request/result/Registry parity and supported chart rendering. No dependency on plugin activation; lack of Registry capability remains unavailable. |
| **LIB-FE-WIRE** — WP-8 FE Library owner | Existing client/navigation/Workspace preview and mutation wiring uses real Library operations | LIB-UI, LIB-BE-WIRE, DATA-FE-WIRE where writing the same client/host files | Real non-plugin install/reload/share/upgrade/rollback/removal, recipient/access loss, exact pin display and conflict behavior; delete temporary UI/mock/wrapper paths and preserve the canonical Workspace accept/revision flow. Plugin-specific hosted journeys follow PLUGIN-ACTIVATE; they are not a circular terminal prerequisite for this source wiring |
| **PROPOSAL-TEMPLATE-WIRE** — WP-3 proposal owner | `_generate_workspace_proposal` / existing factory bridge consumes installed templates through the same lifecycle | PROPOSAL, LIB-BE-WIRE for installed-template inputs; prior writers of `routes/common.py` | Two lenses plus template, validated source/pins, no mutation before accept; remove replaced Winner Branch-only assumptions and duplicate template/apply wrappers |
| **RENDER-FE-WIRE** — WP-5 FE runtime owner | Existing renderer/Workspace host dispatch connects ECharts parity and the approved Vega module | FE-SEAM, ECHARTS-PARITY, VEGA, relevant DATA-FE-WIRE/FACTOR-ENABLE-FE; LIB-FE-WIRE if sharing its host files | Actual runtime adapter matches pinned Registry capability; required real-data composition works; delete Agora Recharts routing/imports and replaced adapter code after parity, no permanent four-engine fallback |
| **PLUGIN-STATUS-WIRE** — WP-7 BE plugin lifecycle owner | Thin registration/injection of `widget_runtime_status.py` in existing `services/control-plane/bff/agora/router.py` | PLUGIN-REVOKE, actual Workspace read-port producer and prior router writers; LIB-REPOSITORY migration-registration output when updating shared migration-spec/deploy lists; LIB-BE-WIRE for Library-backed status contexts | Real authenticated status endpoint and state-reader behavior; Library tombstones are consulted for installed content; missing authority fails closed. Do not claim a target operation is already served. |
| **PLUGIN-ACTIVATE** — WP-7 release/host owner, with WP-2 Registry release owner supplying its own release PR | Activate the first reviewed component through existing build/Registry/Workspace paths | PLUGIN-RECORD-SEAM, PLUGIN-CI, PLUGIN-HOST, PLUGIN-REVOKE, PLUGIN-STATUS-WIRE, the real Registry release task, relevant data/renderer wiring and served CSP evidence through its required completion track; LIB-BE-WIRE/LIB-FE-WIRE for Library install journeys | Exact review/CI/artifact/allowlist pin, controlled activation, missing/revoked rejection, host cleanup and real data path. Publish a new Registry release rather than overwrite v2. |
| **ALIAS-FE** — WP-8 FE Workspace consumer owner | Current Workspace client and `e2e/agora-shell-hosted.spec.ts` use canonical B only | Any earlier task writing the same affected FE client/test file | Remove A-or-B stubs and A callers; record supported external consumer inventory; no new route |
| **ALIAS-RETIRE** — **`AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`**, the sole target BE Workspace lifecycle/WP-8 retirement task | Delete Alias A decorator from `routes/workspaces.py:get_strategy_workspace`; update BE tests and affected API snapshots | **Actual ALIAS-FE task** and prior BE writers of `routes/workspaces.py` | B `/bff/agora/strategies/{strategy_id}/trading-room/workspace` succeeds; A `/bff/agora/trading-room/strategies/{strategy_id}/workspace` is 404; known callers migrated; no unowned alias or arbitrary seven-day wait |
| **RECHARTS-PACKAGE-REMOVE** — Existing FE dependency owner | Remove package/lock entry only when all repository consumers have migrated | RENDER-FE-WIRE plus actual tasks/evidence for the four remaining non-Agora consumers | No package import/use remains; existing build/budget checks pass; no duplicated lock/dependency mechanism |

If LIB-FE-WIRE already migrates every Alias A consumer/stub and records the required evidence, its actual task is the ALIAS-FE producer: do not create an empty duplicate PR. The BE retirement task still depends on that real consumer-migration task.

A single source row may need a narrowly split PR where a repository boundary or independent-file scope requires it; the split retains one accountable owner per task and real dependencies. In particular, Registry publication and FE plugin activation are separate repository PRs. The activation task must refer to the **actual Registry release task**, not claim that its own prose includes another owner's release.

Hosted acceptance tasks additionally select the necessary `functional`/`hosted` dependency tracks and identify the served FE/BFF/Registry/plugin/migration tuple. A renderer module does not wait for unrelated Library UI hosted acceptance. A Library plugin-install journey does require those real integrated dependencies. Use existing Roadmap acceptance, deployment identity and dev lease rules.

## 7. Encode same-file writer order, keep modules parallel

The following order is a source-write dependency plan. At admission, replace each label with a real task ID. If a slice demonstrably does not touch a listed file, do not create a false dependency for it; record the narrower file scope. If a new overlap is discovered, update actual task dependencies before dispatch. Do not rely on rebase conflicts to implement the order.

| Shared source surface | Required writer order for the planned touching tasks |
|---|---|
| BE `specs/agora/` bundle/Registry manifests and `bff/agora/widget_registry.py` | CONTRACT-BE → FACTOR-REGISTRY-BE → later plugin Registry release PR; one bundle/version allocator; Factor must not wait for plugin |
| BE `trading_data/router.py` / `service.py` | QUERY-BE → FACTOR-WIRE |
| BE `services/control-plane/bff/agora/router.py` | QUERY-BE ordinary-provider/security wiring → FACTOR-WIRE scoped provider injection → PLUGIN-STATUS-WIRE. Any Library wiring that also touches this file is assigned its actual preceding/following writer edges before admission; it is not an implicit concurrent edit. |
| BE `trading_room/library_service.py` | LIB-DOMAIN → LIB-BE-WIRE |
| BE `trading_room/service.py` / `store.py` / transaction wiring | LIB-PORT → LIB-BE-WIRE |
| BE `trading_room/routes/common.py` | Any required LIB-PORT edit → LIB-BE-WIRE → PROPOSAL-TEMPLATE-WIRE |
| BE `trading_room/routes/workspaces.py` / its snapshots | Any required LIB-PORT/LIB-BE-WIRE edit → ALIAS-RETIRE |
| Shared `migration-spec.json` / existing deployment migration registration | LIB-REPOSITORY registers Library 001 → PLUGIN-STATUS-WIRE registers the independently authored plugin-state 002. PLUGIN-RECORD-SEAM owns only its plugin SQL; host/CI modules do not wait for all Library implementation. |
| FE `registry.ts` | CONTRACT-FE → FE-SEAM → RENDER-FE-WIRE → plugin activation wiring if it touches this file |
| FE `ChartSpecRenderer.tsx` | FE-SEAM → RENDER-FE-WIRE → plugin activation wiring only if the plugin actually consumes that chart host |
| FE `WorkspaceGridEditor.tsx` | FE-SEAM → DATA-FE-WIRE → LIB-FE-WIRE → RENDER-FE-WIRE → plugin activation wiring |
| FE `tradingRoom.ts` / shared client models | CONTRACT-FE where required → DATA-FE-WIRE → LIB-FE-WIRE → ALIAS-FE only if it still changes that client |
| FE `e2e/agora-shell-hosted.spec.ts` | LIB-FE-WIRE → ALIAS-FE if any separate alias change remains; otherwise use LIB-FE-WIRE itself as the retirement prerequisite |
| FE `src/agora/i18n.ts` and existing shared i18next resource files | LIB-FE-WIRE if it changes these files → RENDER-FE-WIRE → PLUGIN-ACTIVATE. Vega/plugin module owners keep proposed copy/fixtures in their disjoint modules; the actual wiring PR performs shared registration. |
| FE package manifest, lockfile and existing release inventory | RENDER-PINS → any separately required plugin dependency update → RECHARTS-PACKAGE-REMOVE |
| Generated types, snapshots and Registry projections | CONTRACT-FE → FACTOR-REGISTRY-FE → later plugin/schema generation PR; generated files are never independently handwritten by consumers |

FACTOR-ENABLE-FE is inserted after DATA-FE-WIRE and the latest merged writer of each file it actually changes. Its admission records those real edges; if the generalized resolver needs no further host edit, do not force an unrelated Library/renderer dependency. It must still consume the Factor Registry projection and real provider evidence.

These chains serialize only actual shared source writes. Factor evaluator/execution modules, normalized Library repository, Library UI, proposal skill, ECharts/Vega modules, plugin CI/host/revocation and boundary evidence can run in parallel once their own prerequisite interfaces are merged. The producer's code is already in its own PR; no worker is asked to invent a patch-request transport to reach an integrator.

Necessary extraction PRs are intentionally small. Reuse existing `WidgetDataResolver`, `useWidgetData`, `ChartSpecRenderer`, proposal factory, Library service and Workspace mutation operations. Extract a narrow port/adapter interface where it eliminates an actual shared-file conflict; do not introduce a second renderer registry, query service, Library store authority, Workspace compiler/apply/version store or generic orchestration layer.

## 8. Integration proof and definition of done

| Evidence level | What it proves | What it cannot establish alone |
|---|---|---|
| Contract fixtures / local component tests | The module implements the frozen interface, including rejection paths | Real provider availability, correct cross-repository wiring or hosted behavior |
| Source integration against merged producer SHAs | The canonical query/revision/repository/renderer/release path is wired and old paths are removed | That this exact version tuple is deployed or accepted |
| Migration/backfill/readback evidence | The selected database transition, identity and recovery properties on the tested database | A different environment's migration state |
| Existing CI + canonical exact-head review | The submitted head meets the repository's source/review gate | Permission to change the reviewed head, or automatic hosted acceptance |
| Hosted acceptance on identified served tuple | The required real user journeys and safety/cleanup/failure cases work for those identities | Unobserved consumers, later releases or every supported historical pin |

Each wiring task must include a caller/entrypoint retirement diff, positive canonical-path and negative retired-path checks, exact artifact/commit identities, and remaining bounded compatibility consumers. Meaningful performance tests are required for the Factor admission/worker budget and Library scale/lock/search behavior; superficial tests mirroring implementation are insufficient. Stop broadening verification when the concrete acceptance risks are resolved.

The cross-feature closeout requires the P0 query/Factor/Library corrections, one schema/bundle/generator authority, actual required Vega and plugin delivery, Agora Recharts migration, Alias A deletion and applicable migration/hosted evidence. Source work must not be called complete while its named thin wiring/retirement task is unassigned. Repository-wide dependency removal has the explicit additional consumer dependencies in §5.2; the record must say if those remain outstanding.

## 9. Worker prompt

> Work in the existing owning WP/task chain and the real canonical task assigned through the Supervisor. Use your exact repository/base, approved file/artifact scope and actual `depends_on` prerequisites; the planning labels in document 08 are not task IDs. Deliver your component or thin wiring change in your own PR through existing commit, CI, independent review and exact-head handoff. Consume the merged revision-2.3 contract: ChartSpec 2.1 / WidgetSpec 2.2 new writes use `params`; Registry pins are `sha256:` plus the hash of exact released bytes; Data V2 dispatch uses source/query with Registry capability cross-check; Factor uses the repaired versioned numeric/time/PIT semantics and bounded execution; Library uses normalized repositories plus the existing Workspace revision port. Preserve published old schemas and bounded version readers. Reuse the existing product entry and owner. If a required shared-file seam has not merged, make it an actual prerequisite task/PR; do not send a manual patch request to a hypothetical integrator or create a second service, dispatcher, SDK, Registry, evaluator or mutation writer. D1 is design input and its missing records/CI/allowlist/host/revocation work must be implemented. Fixtures stay in tests. Migrate callers and delete the superseded code, routes, wrappers, registrations, flags and unused dependencies in the assigned delivery, retaining only explicitly bounded compatibility. Your handoff names exact producer and output SHAs, verification, the actual dependent wiring/retirement task where applicable, and separate merged/deployed/hosted claims. Do not edit canonical task JSON or infer task/hosted completion from a PR, old evidence file or this document.
