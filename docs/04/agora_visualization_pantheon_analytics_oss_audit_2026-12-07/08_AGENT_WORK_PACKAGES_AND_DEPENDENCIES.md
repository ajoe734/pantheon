# Agent Work Packages and Dependencies — Agora Visualization and Widget Library

- Revision: 2.3 — TaskStore `depends_on` serialization, P0 remediation tasks, and real PR workflow alignment
- Date: 2026-12-08
- Parents: [SD v2.3](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Roadmap WP-0–WP-8](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), [Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
- Source inventory: [Existing entrypoints and retirement](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md); use its exact source identities and recheck changed paths before implementation
- Status: binding v2.3 work sequencing; canonical tasks are maintained only via `scripts/human-ops-status.sh`

## 1. Binding execution model (v2.3 TaskStore `depends_on` serialization)

> **v2.3 Process Correction:** Revision 2.2 proposed an "Integration Owner" who received "precise wiring patch requests" from component workers. In Pantheon's actual supervisor + cross-family PR workflow, workers open independent PRs against `dev` and no patch-request relay exists—causing PRs #8563, #8565, #8571, #1200, and #1201 to edit shared files directly and causing `SD_FREEZE_*.md` updates to stay out of sync with the base pack. **Revision 2.3 retires the patch-request Integration Owner model** and replaces it with:
> 1. **Explicit TaskStore `depends_on` serialization** whenever two tasks touch shared files (`execute-plans:src/agora/widgets/`, `execute-plans:src/agora/trading-room/`, `pantheon:services/control-plane/bff/agora/trading_room/`, `trading_data/`);
> 2. **Mandatory base-doc synchronization** inside the docs PR (`AGORA-VIZ-ARCH-V23-DOCS-20261208`) so `00_INDEX`..`08` and all 5 `SD_FREEZE_*.md` files never drift apart;
> 3. **Cross-family owner/reviewer pairs** and executable read-only hosted probes (`AGENTS.md`).

Reuse the existing owner and canonical entry point. Each worker implements only its TaskStore-authorized `artifacts` surface, including removal of the code that slice supersedes. There must be one authoritative implementation per domain operation, not one endpoint for every different operation.

## 2. Live v2.3 TaskStore Execution Graph

| TaskStore ID | Repo | Status (2026-12-08) | `depends_on` | Primary Scope & Exclusive Shared-Window Owner |
|---|---|---|---|---|
| `AGORA-VIZ-ARCH-V23-DOCS-20261208` | `pantheon` | active docs PR | — | v2.3 Design Pack + `SD_FREEZE_VEGA_LITE.md` + `SD_FREEZE_PLUGIN_RUNTIME.md` |
| `AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208` | `execute_plans` | **P0 immediate** | — | Send `If-Match` on proposal accept; forward `params` + pinned `registryVersion`; generated query types |
| `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` | `pantheon` | **P0 immediate** | — | Fix `SignalDecisionQueue` tenant `scope`; wire live stores/providers + `library_entitlement_fn`; wire WP-3 `service.py`; retire Alias A + R6 singleton; regen route snapshots |
| `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208` | `pantheon` | **P0 immediate** | — | Ship real strict Caddy CSP without `unsafe-eval` |
| `AGORA-VIZ-P0-FACTOR-HARDENING-20261208` | `pantheon` | **P0** | `P0-BE-DATA-SECURITY-WIRING` | Timestamp-join alignment; PIT check; zero-denom→`null`; CPU/cache guard; live Factor providers; `factor_series` Registry entry |
| `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` | `pantheon` | **P0** | `P0-BE-DATA-SECURITY-WIRING` | SQL migration runner + 10 normalized `agora.library_*` tables; retire `library-v1` JSONB + `libprev_*` + 8 legacy `check_idempotency` sites; RBAC `revoke`; `v3_1/` + `bundle_index.v1_15.json`; real PG tests; `storage-manifest.json` |
| `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208` | `execute_plans` | **WP-5 (serialized)** | `ARCH-V23`, `P0-FE`, `P0-BE`, `P0-FACTOR`, `P0-CSP` | Lazy Vega-Lite + `vega-interpreter` adapter; lazy ECharts + **Recharts 2.15.4 retirement**; zh-TW i18n; 10k/4-leaf CSP benchmark (supersedes `20261207`) |
| `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261208` | `execute_plans` | **WP-7 (serialized)** | `WP5-20261208`, `ARCH-V23`, `P0-CSP` | Real D1 build allowlist + digest verification; Host ABI; `ErrorBoundary`; revocation polling; first reviewed plugin; zh-TW i18n (supersedes `20261207`) |
| `AGORA-VIZ-WP8-LIBRARY-FRONTEND-20261207` | `execute_plans` | **WP-8 FE (serialized)** | `P0-LIBRARY-PG`, `P0-FE`, `WP7-20261208` | Full Library UX + Vega/Plugin/Template E2E journeys |
| `AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207` | `pantheon` | **Hosted Acceptance** | `P0-1..5`, `WP5-20261208`, `WP6`, `WP7-20261208`, `WP8-FE` | Executable read-only hosted probe, `storage-manifest.json` verification, `merged`/`deployed`/`accepted` report |

*(Completed/merged v2.2 baseline tasks retained in history: `#8556` Docs v2.2, `#8558` SD Schema, `#8559` SD Data/Factor, `#8560` SD Library, `#8561` WP-2 BE, `#1200` WP-2 FE, `#8563` WP-4, `#8565` WP-3, `#8571` WP-8 BE, `#8576` WP-6, `#1201` WP-1.)*

### Legacy Reference Ownership Table (Historical v2.2 Reference — Superseded by `depends_on` Serialization Above)

Repository labels below identify the source root. `execute-plans` means `ajoe734/execute-plans`, a separate repository; never materialize that repository inside Pantheon. The integration role below has one accountable writer for each listed file, even when separate repository PRs are needed.

| Write owner | Exclusive source surface | Other workers' handoff |
|---|---|---|
| SD integrator | Original SD, Roadmap, Library contract and documents 07/08 | Contract streams submit exact decisions, schemas/examples and proposed replacements; the integrator updates shared documents |
| Canonical contract owner | Pantheon `services/control-plane/specs/agora/` affected Registry/schema/bundle members; `services/control-plane/bff/agora/widget_registry.py`; execute-plans `scripts/contract-drift-check.mjs`, `src/lib/bff-v1/agora/types.ts`, `src/lib/bff-v1/agora/contract-snapshot.json`, affected `src/lib/bff-v1/agora/tradingRoomTypes.ts`, and `src/agora/widgets/widget_registry.v1.json` or its approved successor | Consumers request schema/type changes here; generated outputs are regenerated, not independently hand-edited |
| Integration owner: frontend | execute-plans `src/agora/widgets/registry.ts`, `src/agora/widgets/ChartSpecRenderer.tsx`, `src/agora/trading-room/WorkspaceGridEditor.tsx`, `src/lib/bff-v1/agora/tradingRoom.ts`; WP-0 must identify and assign any additional shared Workspace state/navigation files before the affected UI contract freezes, adding exact paths/callers to document 07 | Resolver, renderer, plugin and Library UI workers supply modules and a precise wiring/removal patch request |
| Integration owner: backend | Pantheon `services/control-plane/bff/agora/trading_room/routes/workspaces.py`, `services/control-plane/bff/agora/trading_room/routes/common.py`, `services/control-plane/bff/agora/trading_room/router.py`, `services/control-plane/bff/agora/trading_room/service.py`, `services/control-plane/bff/agora/trading_room/store.py`, `services/control-plane/bff/agora/trading_data/router.py`, `services/control-plane/bff/agora/trading_data/service.py` | Library, Factor and proposal workers supply bounded owner modules and exact shared-operation/writer changes |
| Release/dependency owner | Each repository's affected package manifests, lockfiles, release manifests and shared OSS/CI dependency inventory configuration | Adapter/plugin workers request a compatible pinned dependency set and artifact entries; they do not independently rewrite locks |
| Proposal worker | Pantheon `integrations/openclaw/skills/agora/trading_room_workspace/skill.py` and explicitly assigned existing-package factory/template files and tests | Shared `_generate_workspace_proposal`/`view_factory` bridge wiring goes to the integration owner |
| Component workers | Separately assigned resolver, Factor-series, Vega, plugin, Library UI and Library persistence files and focused tests | Exact new module paths are proposed **under the existing owner** and assigned once the relevant SD contract closes |

Directory names in this table are ownership boundaries, not blanket permission to modify every file underneath. The implementation handoff lists the actual member files. If a schema, helper, test, model, migration sequence or generated file is needed by two lanes, assign it to one owner before editing; do not copy it into both lanes. The existing memory/Postgres adapters and supported schema readers are not duplicate authorities merely because both implementations exist.

## 3. Contract freezes and runnable dependencies

A contract freeze records the source SHA, exact path/symbol, final field/operation/type spelling, examples including failures, compatibility rules, owner, fixture digest and consumer acknowledgement in the original SD closure table. `Existing*`, unresolved transaction alternatives, unassigned files and “map later” are not a freeze. A change to a frozen interface is versioned and notified to affected consumers; parallel workers cannot silently change its meaning.

The three contract streams below start together. They freeze useful consumer subsets as soon as those subsets are closed; a Registry release can still reconcile those subsets into one canonical release. For example, existing source/query and revision contracts can be fixed before new composition fields are finished. Library metadata can be designed around canonical references while its import validator waits for the corresponding renderer/schema contract.

| Consumer lane | Contract dependency: enough to begin implementation | Actual runtime dependency: needed before integrated acceptance |
|---|---|---|
| Widget resolver, WP-1 | Data/error/auth/cancellation contract and pinned source/query schema subset | Existing trading-data query owner and shared Workspace wiring |
| Factor series, WP-4 | Canonical AST, governed dataset, bounded series result and owner-operation mapping | Real authorized dataset, evaluator and existing query-owner wiring |
| Vega adapter, WP-5 | Composition/selection schema, normalized data/event contracts and pinned dependency set | Resolver, canonical renderer dispatch and required representative data |
| Plugin host, WP-7 | Host ABI, artifact identity, lifecycle/data/event contracts and dependency pins | Reviewed D1 artifact, Registry activation and shared Workspace host wiring |
| Library persistence, WP-8 | Metadata/access/operation/idempotency contract, chosen transaction model and existing revision writer | Durable owner implementation, canonical schemas and shared mutation wiring |
| Library UI, WP-8 | Library API/status/access contracts and existing preview/apply client contract | Real Library owner, recipient binding and shared Workspace lifecycle |
| Proposal factory, WP-3 | Registry/proposal contract and injected factory/template input contract | Existing proposal bridge; installed-template case additionally needs the Library adapter |
| Boundary review, WP-6 | Current source map, access boundaries and each available contract subset | Real call traces of the assembled paths |

Fixtures are versioned test inputs and fake dependencies confined to tests. They are never production data sources, a mock SDK shipped as fallback, a second store or proof that the backend exists. A component can finish its local implementation against a frozen fixture before its dependency is deployed; it cannot claim integrated or hosted acceptance until real owners are exercised.

## 4. Parallel SD contract cards

### WP-0 / WP-2 — Canonical schemas, Registry and shared types

- **Objective/input:** close the exact successor schemas and compatibility rules from SD §§3/8/9 and the source inventory, including the existing `ChartSpecV1` `payload`/`params` divergence.
- **Output:** final schema/type and Registry release decisions, positive/negative examples, generated-output mapping, renderer/plugin/interaction contract subsets and consumer compatibility matrix.
- **Write ownership/exclusions:** canonical contract surfaces in §2; SD changes go through the SD integrator. Do not edit renderer/Workspace host files or introduce a third hand-maintained type family.
- **Depends on / can start:** no other contract stream must finish first. Start after source identities and exact affected files are assigned; consult Data and Library owners for only the fields they consume.
- **Verification:** validate old recipes, unsupported versions, unknown-field rejection and generated checksum/type parity; confirm the actual generation path for Registry projection rather than assuming it exists.
- **Retirement:** identify the duplicate manual definitions/imports to remove after consumer migration; retain required supported readers and a generated/pinned runtime projection.

### WP-0 / WP-1 / WP-4 — Data resolution and Factor-series contracts

- **Objective/input:** map active Widget source/query semantics to existing `POST /bff/agora/trading-data/query`, `TradingDataService.query_widget_data`, canonical Factor Rule and the governed dataset owner.
- **Output:** exact per-Widget operation mapping, generated type/error mapping, authorization/cache/cancellation rules, bounded series request/result contract and frozen real-value/null/warm-up fixtures.
- **Write ownership/exclusions:** assigned data/Factor design artifacts and focused contract fixtures; shared SD/schema/router edits go to their owners. No second query service, DSL, evaluator or chart-created Research Run.
- **Depends on / can start:** start from the inspected current source/query contract; freeze resolver and Factor subsets independently. Only newly required canonical fields depend on the corresponding schema-owner decision.
- **Verification:** map every active case or explicit unavailable state, exact rule/dataset identity, error/status handling and a source-backed call chain to the current calculation owner.
- **Retirement:** enumerate the old `getWidgetData` mappings/defaults and any redundant fetch/type helpers that the eventual migration replaces; do not delete necessary UI projections blindly.

### WP-0 / WP-8 — Library operations, persistence and transaction contract

- **Objective/input:** close document 06 against `TradingRoomService`, `TradingRoomStore`, `PostgresTradingRoomStore` and the existing workspace/version operations.
- **Output:** exact API/command/model/key/access/migration decisions, import/export envelope, recipient binding, idempotency/CAS/conflict semantics, writer budgets and a selected atomicity/recovery design.
- **Write ownership/exclusions:** Library-specific contract artifacts and fixtures; document 06 is updated by the SD integrator, shared schema members by the canonical owner. Do not create a Library apply/version store or infer transaction guarantees from a helper name.
- **Depends on / can start:** begin with the existing revision/source contracts; freeze metadata and API subsets without waiting for Vega/plugin implementations. Import validation closes when its required schema/pin subset is frozen.
- **Verification:** failure table covers retries, concurrent edits, access withdrawal, missing pins and partial persistence; verify whether the durable adapter can support the chosen atomic operation.
- **Retirement:** identify redundant publication/install wrappers or duplicate state only where actual source evidence exists; distinguish new required metadata from canonical payload duplication.

## 5. Independent implementation cards

Every card below requires its named contract freeze and exclusive file assignment. Its outputs include code, focused verification, the migration/removal diff and updates to the original closure ledger. A lane that needs a shared-file deletion hands that deletion to the integrator as part of the same slice; it is not complete while the superseded path remains active.

### WP-1 — Widget data resolver

- **Objective/input:** consolidate Widget data access using the frozen Data contract, current active callers and existing product client/query owner.
- **Output:** consolidated resolution in the existing resolver/client hook, or only a missing in-app module where no suitable seam exists; typed state/cancellation behavior, caller migration plan and shared-host wiring patch request.
- **Write ownership/exclusions:** assigned resolver modules/tests under existing execute-plans Agora code. No writes to `WorkspaceGridEditor.tsx`, `registry.ts`, shared clients or generated types; no renderer-specific fetch or fallback SDK.
- **Depends on / can start:** Data/source-query freeze; Factor backend and new renderer implementations may still be running. Integrated Factor cases wait for the actual Factor operation.
- **Verification:** current values remain correct; denied/empty/stale cases, cross-user cache isolation, late-response cancellation and access-loss clearing are exercised.
- **Retirement:** migrate all active callers and remove replaced switch cases, fabricated score defaults and obsolete exclusive helpers through the integrator; canonical errors never call the old switch.

### WP-4 — Factor-series owner extension

- **Objective/input:** expose the bounded series read through the existing calculation/query owners and `services/registry/factor_rule.py` semantics.
- **Output:** owner-local series implementation, exact request/result mapping, canonical-grammar UI conversion where assigned, and query-owner wiring request.
- **Write ownership/exclusions:** exact calculation-owner adapter and test files assigned at Data freeze; `factor_rule.py` changes only if that owner demonstrates a required canonical change. Shared router/service and generated clients remain owner-controlled.
- **Depends on / can start:** Factor subset freeze and governed dataset fixtures; does not wait for Vega, plugin, Library UI or proposal work.
- **Verification:** frozen-input parity with the canonical evaluator, timestamp/unit/lineage integrity, explicit warm-up/nulls and bounded request/result behavior; no research job or write side effect on refresh.
- **Retirement:** remove any series-specific duplicate calculations/helpers that this change actually replaces; do not retain an alternate evaluator on failure or remove formal Research ownership.

### WP-5 — Vega adapter and approved composition examples

- **Objective/input:** implement the required Vega adapter against the frozen composition/interaction/data contract and release-owner-pinned Vega dependency set.
- **Output:** renderer-local adapter, approved compiler/selection handling, representative composition fixtures, lifecycle/performance evidence and dispatch wiring request.
- **Write ownership/exclusions:** assigned files under execute-plans `src/agora/widgets/` and focused tests; no direct edits to `ChartSpecRenderer.tsx`, `registry.ts`, lockfiles or data owners.
- **Depends on / can start:** its schema/event/data subsets and dependency pins; use test fixtures while resolver/Factor implementation proceeds. Real representative widgets must use those owners before acceptance.
- **Verification:** strict CSP, rejected external/executable inputs, bounded layer/selection behavior, resize/dispose, linked-selection loop prevention and measured SD budgets; retain ECharts/Recharts compatibility.
- **Retirement:** remove superseded adapter glue, unused approved dependencies and temporary fixture wiring in the same slice; do not create a second chart-rendering entry or financial calculation path.

### WP-7 — Reviewed plugin host and first plugin

- **Objective/input:** implement the reviewed, pinned plugin lifecycle under the existing A3/D1/Workspace architecture using the frozen host ABI and data/event contract.
- **Output:** bounded host/module implementation, first reviewed plugin, D1 artifact identity evidence and shared-host dispatch/cleanup wiring request.
- **Write ownership/exclusions:** assigned plugin/host modules and tests under existing execute-plans Agora ownership; no shared host/Registry/client/lockfile edits or remote loader/distribution service.
- **Depends on / can start:** plugin ABI/identity/data-event freezes; does not wait for Vega or Library UI. Installation and reload acceptance require real Library and shared host integration.
- **Verification:** pinned activation, incompatible/missing/revoked rejection, denied access, lifecycle updates, failure isolation and complete resource cleanup; test the private-access case.
- **Retirement:** replace any superseded host glue once wired; remove temporary independent loaders/subscriptions. Preserve supported non-revoked pinned artifacts under the declared release policy.

### WP-8 — Library metadata, access and persistence implementation

- **Objective/input:** implement the closed Library contract within the existing trading-room product/persistence owner, preserving canonical definitions and revisions.
- **Output:** assigned metadata/access/import-export logic, required migrations, bounded cleanup, idempotency/conflict recovery and precise shared-route/service/store changes.
- **Write ownership/exclusions:** exclusively assigned Library modules/migrations/tests under the existing owner; proposed new filenames are fixed at contract closure. Only the integration owner edits shared `routes/workspaces.py`, `service.py` and `store.py`.
- **Depends on / can start:** chosen persistence/transaction/API subset; schema-dependent import validation waits only for its required schema subset, not renderer runtime completion.
- **Verification:** cross-account denial, explicit recipient binding, retry/concurrency behavior, no active partial install, immutable pins/revocation, writer growth/caps and reference-safe cleanup against the chosen adapter.
- **Retirement:** remove duplicated metadata/write wrappers that the slice replaces; no parallel apply/version store or indefinite dual-write transition. Shared writer consolidation lands with the mutation implementation.

### WP-8 — Library UI and recipient workflows

- **Objective/input:** deliver personal/private collection, search, details, save/publish/share, install/import, upgrade/rollback and removal using frozen product operations and existing Workspace UX.
- **Output:** assigned Library UI components, contract-fixture component evidence and navigation/client/preview wiring requests for the integration owner.
- **Write ownership/exclusions:** disjoint component/test files under existing execute-plans Agora ownership; no shared navigation/Workspace/client/type edits, standalone editor or second preview/apply implementation.
- **Depends on / can start:** Library API/status/access and existing preview/apply freezes. Local UI can develop before persistence is ready; completed journeys require the real backend and dependency artifacts.
- **Verification:** Widget and Workspace Template flows, recipient data requirements, denied/missing/revoked states, exact version display and explicit upgrade; UI fixtures cannot mask unavailable production operations.
- **Retirement:** remove replaced buttons/routes/wrappers and temporary mock wiring through the integration owner; all equivalent workspace mutations reach the canonical handler.

### WP-3 — Existing proposal factory and strategy lenses

- **Objective/input:** generalize the existing `view_factory` seam while preserving proposal validation and revision semantics; include a second strategy lens and the installed-template input.
- **Output:** existing-skill/factory changes, strategy configuration, tests and an exact `_generate_workspace_proposal` bridge patch request.
- **Write ownership/exclusions:** assigned `skill.py`/factory/template files and tests; the integration owner owns `routes/common.py` and shared service/writer changes. No Workspace Compiler service or recipe store.
- **Depends on / can start:** proposal/Registry/factory contract freeze. Existing strategy-lens work need not wait for the Library backend; template runtime verification waits for the installed-template adapter.
- **Verification:** two strategy lenses and a template produce valid proposals; no active workspace mutation before accept; errors, capability/access checks and revision behavior remain canonical.
- **Retirement:** remove replaced Winner Branch-only assumptions and unused aliases after caller checks; preserve supported Winner Branch behavior through the common factory, not a parallel lifecycle.

### WP-6 — Product/agent boundary verification

- **Objective/input:** verify each frozen and implemented slice against existing Servant/Persona/OpenClaw, data-access and product-vocabulary boundaries.
- **Output:** contract review findings, focused boundary probes/call traces and fixes assigned to the affected file owner.
- **Write ownership/exclusions:** exclusively assigned boundary tests/evidence; no competing writes to product modules, grant policy, task state, runtime or broker/capital authority.
- **Depends on / can start:** source map and each available contract subset; review proceeds while all implementation lanes run and examines real assembled calls when ready.
- **Verification:** ordinary refresh/Library operations use product owners; agent-authored changes pass the same validation/accept path; errors/listings/recipes do not expose internal routing or grant rights.
- **Retirement:** identify and remove prohibited bypasses through their owning slice; record unrelated findings with the existing register owner rather than silently broadening this work.

## 6. Integration, release and retirement by slice

### Shared integration — WP-1 / WP-2 / WP-3 / WP-4 / WP-5 / WP-7 / WP-8

- **Objective/input:** integrate each verified module against its frozen contract and exact shared-file patch request, using the existing canonical entry and writer.
- **Output:** a compatible wired slice, migrated callers, authoritative operation-path evidence and its removal diff; process ready slices in short windows rather than a final all-components batch.
- **Write ownership/exclusions:** the shared frontend/backend integration files in §2. Only this owner applies their changes; no alternate entry point, fixture-backed production path, old-switch fallback or dual writer to bypass incomplete integration.
- **Depends on / can start:** a slice's frozen contract, module evidence and applicable real owner; neither unrelated components nor all SD rows must finish first. Host skeleton changes can land earlier only with verified existing behavior preserved.
- **Verification:** exercise the real resolver, renderer dispatch, proposal/accept/revision and persistence paths affected by the slice, including failure/cancellation/conflict behavior and existing-flow regression.
- **Retirement:** remove the slice's superseded implementation, registration, wrappers, flags and configuration while migrating its callers. Supported readers and delegating aliases need the documented owner/version/exit policy.

### Release, dependencies and evidence — WP-2 / WP-5 / WP-7 / WP-8

- **Objective/input:** reconcile requested dependency sets, Registry/schema/plugin identities and existing OSS-A requirements as component contracts become available.
- **Output:** one compatible pinned dependency/manifest update per release, reproducible build evidence and the exact cross-repository identity set for integration and acceptance.
- **Write ownership/exclusions:** shared package/lock/release/OSS/CI surfaces in §2; no second inventory scheduler, artifact downloader or cache owner.
- **Depends on / can start:** inspect and reconcile dependency constraints during SD work; adopt pins as the relevant adapter/ABI contract freezes. Build verification needs the corresponding source; hosted acceptance needs the real integrated release.
- **Verification:** compatible locked versions, generated/Registry checksums, plugin digests and supported-pin retention; extend existing CI/OSS evidence. A requested dependency is not adopted until pinned and verified.
- **Retirement:** remove only dependencies/configuration made unused by the delivered slice and preserve artifacts required by supported installed pins; confirm no parallel lock or publication path was added.

Local component verification, integrated source verification and hosted acceptance are separate evidence levels. After real owners are assembled, validate the required cross-feature journeys on compatible identified FE/BFF/Registry/plugin versions using the Roadmap acceptance process. Follow existing dev `deployed` versus `accepted` rules; do not add a new pre-switch functional gate. A component's local fixture pass cannot establish program acceptance.

## 7. Coordinator scheduling and worker handoff

At startup, run the three SD streams and source/caller inventory concurrently. As consumer subsets freeze, release only their dependent implementation cards; unrelated unresolved SD work is not a global barrier. Keep resolver, Factor, Vega, plugin, Library persistence, Library UI and proposal work separate where their assigned files are disjoint. Boundary review and release dependency work overlap those lanes. Shared file integration is the short serialized path throughout, not a final cleanup project.

When capacity is limited, prioritize ready prerequisites and shared-contract decisions that unblock several consumers; queue other ready cards under the existing dispatcher. Do not invent an agent-count target, duplicate an owning task, split a shared file between simultaneous writers or create a new runtime/service merely to increase apparent parallelism.

Each handoff contains: owning existing WP/task reference; exact input source/contract identities; output commit/files; exclusive ownership and any transfer; `depends_on` separated into contract and real-runtime dependencies; verification commands/results; caller migration/removal ledger; bounded compatibility exceptions; writer/dependency budgets where applicable; residual findings; and the next integration/acceptance condition. No “cleanup later” row closes a replaced path.

Worker prompt:

> Reuse the existing owner and canonical entry point. Work only within your TaskStore `artifacts` contract and serialized `depends_on` sequence (v2.3 docs + all five `SD_FREEZE_*.md` specifications). Consume frozen versioned fixtures only in tests; production calls must use real existing owners with fail-closed auth/entitlement checks. Do not create a second Registry, data route, evaluator, workspace apply/revision writer, JSONB Library cell, renderer entry, SDK, scheduler or runtime. Migrate callers and delete this slice's superseded code, routes, registrations, flags, configuration and unused dependencies (including Recharts in WP-5) in the same delivery; add zh-TW i18n keys for every user-visible state. Provide meaningful verification (including real PostgreSQL when touching DB migrations) and exact source/artifact evidence. Report local verification separately from `merged`, `deployed` and `accepted`; never mutate canonical tasks or claim hosted completion merely because fixtures pass.
