# Implementation Roadmap & Acceptance — Agora Visualization and Widget Library

- Revision: 2.3 — P0 remediation gate, serialized TaskStore dependencies, Recharts retirement, and hosted probes
- Date: 2026-12-08
- Parents: [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD v2.3](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), and [Scope Decision and Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
- Source-review baselines: Pantheon `ead9b7c60` (audit `29f8b9161e163bf97c978645ef150d42a787be9e`); execute-plans `03484ef46` (audit `3a082b207e9fdb615501d25099a1f3c6036f8f85`)
- Status: binding v2.3 implementation roadmap; this document does not itself mutate code, deploy, or claim hosted acceptance

## 1. Delivery scope and principle

**Vega-Lite integration, Widget Plugin Runtime, and the Widget / Workspace Template Library are required deliverables of this program.** Their delivery is sequenced by contract and runtime dependencies. None depends on first proving that ECharts cannot express a particular view. The approved scope includes personal collections, private Widgets, browsing/search, installation, reuse, publication/sharing, export/import, and exact version pinning with explicit upgrades. Only commercial marketplace payments, commissions, and billing subscriptions remain deferred within this scope decision.

This is integration using existing components. Extend A3 Registry, WidgetSpec, ChartSpec, DashboardRecipe, D1 and Dynamic UI within their existing owners. Library membership, publication, access and installation metadata may be added to the existing product owner; they do not become a second definition registry or recipe authority. No new deployment unit is proposed.

Execution follows dependencies per contract: map existing owners and behavior, freeze each boundary, implement its consumers in parallel, integrate ready slices, and validate the complete user journey. It is not a global sequence that waits for all SD or all backend work before frontend work starts. Inventory is bounded engineering preparation, not a new feasibility-research phase. Partial releases may activate individual features, but the program is not accepted until all three required deliverables pass the end-to-end acceptance in section 6.

The WP labels below are document references, not canonical task IDs. Before execution, reconcile each package with the existing problem-register class, live tasks and owning chain. Reuse those owners and tasks; do not dispatch a duplicate fleet or treat this document as a task-state write.

The [agent work packages and dependency plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) is the executable decomposition of WP-0 through WP-8: per-lane inputs/outputs, contract prerequisites, write ownership, parallel start conditions, integration and retirement. The [source map and retirement ledger](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) anchors concrete existing symbols. [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract) defines the design information each lane must finish before handing its contract to a consumer.

## 2. Work packages

### Phase P0 — Security, Cross-Repo Stability, Live Data Wiring, Normalized Persistence & CSP Gate (v2.3)

Added after the 2026-12-08 code audit (`pantheon@ead9b7c60`, `execute-plans@03484ef46`). **WP-5, WP-7, and WP-8 FE are gated behind the relevant P0 tasks below:**

1. **`P0-1` (`AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208`):** Send `If-Match` on `acceptTradingRoomWorkspaceProposalWithMeta` (unblocking `#8571` 428), forward full `params` + record-pinned `registryVersion` in `WidgetDataResolver`, and replace hand-typed query types with generated `types.ts`.
2. **`P0-2` (`AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`):** Fix `SignalDecisionQueueWidgetAdapter` cross-tenant `scope` leak, wire live `research_store`/`trading_room_store`/data providers in `agora/router.py:446` (deleting broken `research.router._get_store` import), wire fail-closed `library_entitlement_fn`, forward `strategyLens`/`installedTemplate` in `service.py:2178-2209` (removing `_WINNER_BRANCH_VIEW_IDS` hardcode), retire Alias A + `widget_registry.py` R6 singleton, and regenerate backend route snapshots.
3. **`P0-3` (`AGORA-VIZ-P0-FACTOR-HARDENING-20261208`):** Replace tail-index `_align_two_series` with timestamp-join alignment, enforce explicit PIT lag checks in `FactorSeriesWidgetAdapter`, emit `null` on zero-denominator in `evaluate_factor_series`, add CPU/rate-limit/cache guards, wire live Factor providers, and register `factor_series` in `widget_registry.v2.json`.
4. **`P0-4` (`AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208`):** Ship SQL migration runner + `001_agora_library_and_idempotency.sql` (10 normalized `agora.library_*` & `agora.trading_room_idempotency` tables), migrate `library_store.py` off `library-v1` JSONB cell, converge `libprev_*` onto `TradingRoomWorkspaceProposal`, retire remaining 8 legacy `check_idempotency` sites, map explicit RBAC `revoke` role, unify `v3_1/` + `bundle_index.v1_15.json`, test against real PostgreSQL, and align `storage-manifest.json`.
5. **`P0-5` (`AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208`):** Ship strict CSP headers without `unsafe-eval` in `deploy/caddy/*.Caddyfile*`.

### WP-0 — Contract and ownership inventory

**Owners:** Agora frontend and Pantheon control-plane contract owners.

1. Map active A3 Registry entries to frontend renderer, WidgetSpec, data source/query and existing BFF owner operation.
2. Distinguish implemented, design-only, inactive and missing-owner states. Record exact source SHAs; source presence does not establish hosted activation.
3. Confirm the Registry release/checksum consumed by frontend, backend validators and the OpenClaw workspace skill.
4. Map `getWidgetData()` callers, the Workspace Proposal Generator `view_factory`, and existing persistence/revision operations.
5. Map Factor Rule parser/evaluator outputs and existing time-series operations.
6. Locate existing collection/publication/access metadata owners, if present. Map the Library contract to them; introduce only missing metadata under the same product owner.
7. Identify the supported client/schema compatibility range and the existing D1 review/release route for the first reviewed plugin.
8. Refresh document 07's exact source/symbol/route/caller map and disposition ledger, including both ChartSpec type declarations, `getWidgetData` and registered route aliases. Record what will remain, extend, migrate/delete or retain for bounded compatibility.
9. Assign SD closure and file writers using document 08. Freeze independent contracts as they become specified; do not serialize unrelated work behind a global inventory approval.

**Acceptance:** one source-pinned inventory identifies owners, concrete seams, current consumers, retirement actions and contract dependencies for WP-1 through WP-8. Each handed-off boundary satisfies SD §14 with exact schema/type/operation/storage decisions and fixtures, not placeholder types or “map later.” Unknown deployment state is explicitly unknown. The inventory does not reopen the three approved scope decisions.

### WP-1 — Agora Widget data path consolidation

**Owner:** execute-plans / Agora frontend, with the existing product BFF/data owners.

1. Reuse or extend the existing in-application resolver/client hook using WidgetSpec `data_source_id` + `query` and existing BFF operations. `WidgetDataResolver` names a responsibility, not a mandatory extra wrapper or service.
2. Migrate active `getWidgetData()` callers to that responsibility, preserving real existing data behavior. Remove the reviewed candidate score/confidence defaults (`85` / `0.85`); absence of real data returns the defined state.
3. Map each active Widget to an authorized owner operation. Unsupported cases return explicit product-safe unavailable states, never silent `undefined` or fabricated confidence/score/return values.
4. Keep renderer components data-source agnostic: ECharts, Recharts, Vega-Lite and reviewed plugins receive validated data from the same host path.
5. Keep layout state separate from query/results. Scope caches and request deduplication to the authenticated context and exact source/query/version identity.
6. Cancel superseded requests and ignore late results. Clear protected data when access is lost or the authenticated context changes.
7. After active consumers migrate and parity is verified, remove the legacy switch and its exclusive imports/exports, fixtures and fallback branches before this work package closes. Shared host edits go through document 08's single integration writer.

**Acceptance:**

- Existing Widgets retain expected visuals and actual values after migration.
- Every active entry has an owner mapping or an explicit unavailable/inactive state; a missing mapping cannot count as a delivered target Widget.
- Loading, empty, stale, denied, unavailable, error and cancellation behavior follows the existing product error/status vocabulary.
- Ordinary refresh uses the existing product BFF and data/calculation owner; no new service, binding registry, query language, OpenClaw/MCP hop or Research Run is introduced.
- The retirement ledger proves the old dispatch is no longer reachable, including error/retry paths. A failing canonical query cannot fall back to local fabricated or legacy data.

### WP-2 — Canonical Registry/schema release and compatibility

**Owners:** Pantheon contract owner + execute-plans frontend owner + OpenClaw integration owner.

1. Reuse A3's single Registry release/version/checksum rule and generate or pin every consumer from that release.
2. Implement the SD's typed Vega/plugin contract extensions in the canonical schema family, Registry, validators and generated types. Open `options` objects are not an alternate extension mechanism.
3. Preserve the existing saved-recipe read path. Require explicit version/capability checks for recipes that use new renderer variants.
4. Define supported migrations, unknown-version errors, deterministic renderer selection and safe unavailable behavior for clients that do not support the target recipe.
5. Carry immutable Registry, renderer/plugin and presentation-version references required by Library publication/installation; do not create a parallel catalog.
6. Add checksum/type/schema drift detection to the existing CI paths. Keep current imports/snapshots until replacement generation and migrations are verified.
7. Consolidate the two existing `ChartSpecV1` declarations in generated `src/lib/bff-v1/agora/types.ts` and hand-authored `src/lib/bff-v1/agora/tradingRoomTypes.ts`; resolve the documented `payload`/`params` difference in canonical schemas and generated consumers. Do not add a third type. A temporary boundary adapter requires an owner, supported callers and removal condition.
8. Extend the existing generator/sync workflow rather than assuming Registry JSON is already generated. Retain the consumed projection, remove independently maintained duplicate definitions and stale imports after migration, and prove drift detection against the canonical release.

**Acceptance:** one canonical release is consumed consistently by frontend, backend validators and the OpenClaw proposal generator. Existing recipes load compatibly; unsupported new variants fail explicitly. Generated types and validators reject unknown fields/versions and accidental authority-bearing data. No client silently downgrades a saved renderer or resolves a pinned version to `latest`.

### WP-3 — Workspace proposal and template reuse

**Owners:** Pantheon OpenClaw integration and Agora product contract owners.

1. Extend `integrations/openclaw/skills/agora/trading_room_workspace/skill.py` through its existing `view_factory` seam.
2. Preserve proposal schema, validation and existing persistence/revision operations.
3. Extract Winner Branch-specific views into strategy-lens/template configuration and add at least one other strategy lens through the same factory.
4. Allow installed Workspace Template Library versions to enter this same proposal/preview flow, with recipient data binding and compatibility validation.
5. Validate generated Widgets against the pinned canonical Registry release, renderer capabilities and access context.
6. Preserve trader preview/edit/apply, copy-to-new-workspace, revision history, explicit upgrade and rollback. Generating or importing a proposal must not mutate the active workspace.

**Acceptance:** at least two strategy-lens proposals and one installed template use the same preview/apply/revision lifecycle. Existing Winner Branch behavior stays compatible. An unsupported or denied component has a clear resolution state before apply. Product preview/apply maps to existing proposal/create/get/accept operations in document 07. No new Workspace Compiler service, parallel proposal store or independently implemented revision/apply lifecycle is created. Genuinely missing operations may extend the same owner and client contract.

### WP-4 — Factor Rule chart-series read extension

**Owner:** existing Pantheon Factor Rule/calculation owner.

1. Reuse `factor_rule_v1` parser, AST and evaluator semantics; compile the trader-facing editor into that grammar.
2. Extend the existing calculation owner/API with the missing bounded chart-ready time-series read capability over an authorized dataset.
3. Reuse existing time-series/freshness/lineage types and exact rule/dataset version or digest references.
4. Specify timestamp, frequency, unit, warm-up, null/missing-value and point-in-time behavior. Keep presentation transforms separate from governed financial calculation semantics.
5. Bound query windows, result sizes, caching and retention under the existing owner policy and SD resource budgets.
6. Keep ordinary chart refresh read-only. Formal research continues through StrategySpec/StrategyArtifact conversion and existing Research Workers.

**Acceptance:** supported UI expressions compile to the canonical AST; frozen inputs yield matching chart-series/evaluator values on overlapping samples; warm-up and missing values are explicit; time, units and lineage remain intact through all supported renderers and recipient-bound Library imports. No second DSL/evaluator, calculation service or chart-created research job is added.

### WP-5 — Vega-Lite renderer integration

**Owner:** Agora frontend, with the A3 contract owner.

1. Implement [SD_FREEZE_VEGA_LITE.md](./SD_FREEZE_VEGA_LITE.md) inside `ChartSpecRenderer`, converting `echarts`/`echarts-for-react` and the Vega-Lite adapter to lazy `import()` chunks within `scripts/bundle-budget-check.mjs` (800 KB initial gzip cap).
2. Migrate standard `line`/`area`/`bar` callers off `RechartsRenderer` onto lazy ECharts/Vega-Lite and retire `recharts` 2.15.4 per `07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md`.
3. Pin the `vega-lite`/`vega`/`vega-interpreter` dependency set, record OSS-A inventory evidence, enforce `DENY_REMOTE_LOADER` + text-only tooltips + UTC timestamps, and verify under real Caddy CSP (`P0-5`).
4. Implement lifecycle cleanup, resizing, zh-TW i18n copy (`src/agora/i18n.ts`), and the normalized Workspace interaction contract without loop storms.
5. Deliver representative approved layer/composition and linked-selection Widgets (including a Factor Rule series example via `P0-1`/`P0-3`), benchmarked against the 10k-row/4-leaf fixture.

**Acceptance:** the target Widgets render with exact pinned contracts, resize and restore correctly, and share selection with another eligible Widget. Strict-CSP execution, rejected external data/executable input, null/freshness semantics, cleanup, failure isolation and the SD's performance budgets are verified. Existing ECharts/Recharts recipes pass regression checks. Vega-Lite ships as required scope; per-view renderer choice is not a reason to postpone the adapter.

### WP-6 — OpenClaw and Servant boundary

**Owners:** Pantheon Persona/OpenClaw integration + Agora Servant.

1. Keep Agora trader-facing Servant product tools separate from autonomous Pantheon Persona tools and grants.
2. Keep OpenClaw as the agent runtime for sessions, tool wiring and agentic delegation.
3. Ensure ordinary Widget refresh and Library metadata operations use existing product application/BFF paths.
4. Route agent-authored workspace changes through the existing proposal flow; agent output must pass the same schema, capability and access validation as manual input.
5. Keep internal Pantheon service names, worker IDs, MCP names and owner-routing details out of trader-facing recipes, Library listings, errors and status messages.
6. Reuse existing policy, broker and owner adapters; create no new Persona runtime or generic capability manager.

**Acceptance:** call-path evidence separates normal data/Library operations from agent reasoning. Product UX uses Agora vocabulary, cannot grant data rights through a prompt or shared definition, and does not expose internal identities. This boundary applies to WP-1 through WP-8.

### WP-7 — Widget Plugin Runtime

**Owners:** Agora frontend runtime owner + existing A3/D1 contract/release owners.

1. Implement the SD's host lifecycle and typed plugin contract in the existing Workspace/renderer runtime.
2. Load only reviewed, digest/version-pinned modules shipped through the approved frontend release. Private visibility does not authorize arbitrary JavaScript, remote code or a separate plugin distribution service.
3. Use the same WidgetDataResolver, normalized interaction contract, product errors, theme/accessibility rules and version compatibility checks as other renderers.
4. Implement initialization, data/configuration updates, resize, error boundaries, disposal and resource cleanup. Reject missing, incompatible, disabled or revoked artifacts before activation.
5. Extend the existing D1 proposal/review/test/release/activation/monitor/retirement pipeline with exact runtime artifact evidence. A development sandbox is not evidence of browser execution isolation.
6. Deliver at least one reviewed plugin through installation, workspace reload, upgrade and rollback, including a private-access case.
7. Measure the SD's input/render/resource limits and cleanup behavior. Same-origin reviewed modules are not represented as a hard security sandbox for arbitrary hostile code.

**Acceptance:** a released plugin runs only at its pinned supported version, consumes only host-mediated data, exchanges valid scoped events and releases listeners/resources on disposal. Denied access, unsupported versions, revoked artifacts and rendering failures produce explicit states without silently replacing the plugin or granting broader access. D1 release evidence and cross-repository compatibility are recorded; this is a required runtime deliverable.

### WP-8 — Widget and Workspace Template Library

**Owners:** Agora product/frontend + existing Agora BFF/persistence/access owners, with A3/D1 publication owners where executable artifacts are involved.

1. Implement the object distinctions, metadata ownership, access rules and lifecycle in the [Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md).
2. Deliver personal collection/save, private Widget configuration and Workspace Template creation, browse/search/filter, details/compatibility preview, install/reuse and removal.
3. Deliver publication/sharing and export/import using immutable presentation versions and dependency pins. Share recipient-safe definitions and source requirements, not the owner's dataset credentials, private results or internal routing.
4. Rebind installed/imported definitions to the recipient's authorized source/query context. Validate all required fields, Registry versions, renderer/plugin artifacts and Factor Rule references before applying a proposal.
5. Preserve exact installed versions across author updates. Offer change/compatibility information and explicit upgrade/rollback; update notices do not enable automatic execution or commercial subscriptions.
6. Implement deprecation, access withdrawal, security revocation, owner-copy deletion and existing-installation behavior exactly as defined by the Library contract. Pinning never overrides revocation.
7. Make retries/idempotency and concurrent edits safe under existing owner conventions. Report unavailable dependencies and access denials without fabricating a working installation.
8. Register new persistent metadata/writers under the existing storage owner/manifest and satisfy the Library contract's cadence, byte/count growth, caps, retention and cleanup budgets.

**Acceptance:** one Widget and one Workspace Template complete save/private collection → publish/share → recipient search/preview → install or import → recipient data binding → preview/apply → reload/reuse → explicit upgrade → rollback. The test includes Vega and a reviewed plugin, cross-account denial, an unavailable dependency, pinned-version behavior after author update, and revoked-artifact behavior. No publication grants new data rights; metadata storage remains bounded; there is one A3 definition authority and one Workspace/Widget revision lifecycle.

## 3. Dependency order (v2.3 serialized TaskStore graph)

To eliminate simultaneous conflicting edits on shared frontend (`src/agora/widgets/`, `src/agora/trading-room/`) and backend (`trading_room/`, `trading_data/`) surfaces, remaining work is serialized via explicit TaskStore `depends_on`:

```text
[P0-1 (FE If-Match/params)] ──┐
[P0-2 (BE Data/Security/WP3)] ┼─► [P0-3 (Factor)] ─┐
[P0-5 (Caddy CSP)]            │                    ├─► [WP-5 (Vega + Recharts retirement)] ─► [WP-7 (Plugin Runtime + D1)] ─► [WP-8 FE (Library UI)] ─► [Program Hosted Acceptance]
                              └─► [P0-4 (Library PG Migration)] ──────────────────────────────────────────────────────────┘
```

- `P0-1`, `P0-2`, and `P0-5` have disjoint files and execute immediately in parallel.
- `WP-5`, `WP-7`, and `WP-8 FE` execute sequentially on `execute-plans` after their P0 gates merge.
- **Executable Hosted Acceptance (`AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207`):** Per `AGENTS.md`, `0 / 15` tasks may report `accepted` until the read-only hosted probe passes against exact deployed FE/BFF/Registry/plugin SHAs and `storage-manifest.json` budgets. Note also that `docs/operations/problem-register.md` tracks the operator-authorized scope exception under the active Feature Freeze.

## 4. Consolidation and retirement order

**Consolidation and deletion are part of each feature's completion, not a later cleanup project.** Use document 07's source-pinned ledger and refresh it on the execution branch. For every changed business operation, record the existing implementation, all callers, canonical destination, disposition, migration, removal point and evidence. `REMOVE` in earlier architecture tables rejects a proposed duplicate design; it is not evidence that a real source file exists or has been deleted.

### 4.1 Required sequence within every affected work package

1. Identify actual paths, symbols, routes/aliases, registrations, exports, flags, configuration and dependencies. Check static references, dynamic/router/plugin registration, generated consumers, persistence references and supported-version obligations. One empty text search is insufficient proof of non-use.
2. Assign one authoritative operation and writer for each business meaning. Manual, Servant, Library install/import and upgrades use the applicable existing Workspace validation/proposal/accept/revision/version operation. Renderers/plugins use the same governed data-resolution path. Different product operations may have separate endpoints.
3. Extend that existing owner and freeze the concrete contract. Preserve legitimate current behavior and authorization; fabricated defaults are defects to remove, not parity targets. Reuse the Factor Rule evaluator, A3 definitions and D1 release path.
4. Migrate all active callers and stored references that require conversion. Verify behavior, permissions, failure and concurrency semantics against the new canonical path. Preserve supported readers and exact installed pins.
5. Delete the superseded implementation and exclusive code, imports/exports, route or plugin registrations, flags, config, fixtures, generated inputs and unused direct dependencies. Do not remove a dependency still used by another active path. Update examples/runbooks so they teach the canonical entry point.
6. Prove that old entry points cannot run independently or reappear through failure/retry/rollback. A canonical failure returns its defined product state; it never invokes the retired private fetch, mock, apply handler or evaluator.
7. Attach the deletion diff, caller/registration evidence, meaningful behavioral checks and compatibility disposition to the same delivery slice. The feature cannot close with `TODO cleanup later` or a newly invented cleanup task that owns its unfinished retirement.

### 4.2 Initial concrete targets and preservation rules

| Area | Required disposition |
|---|---|
| `WorkspaceGridEditor.tsx:getWidgetData` | Migrate legitimate callers to canonical source/query resolution, remove obsolete switch and fabricated `85` / `0.85` defaults; preserve the Workspace editor itself |
| Two frontend `ChartSpecV1` declarations | Normalize canonical schema and generated imports, resolve `payload`/`params`, remove superseded hand-maintained duplication and exclusive adapters when callers migrate |
| Frontend Registry JSON/projection | Establish release pin plus automated sync/drift proof first; retain the runtime projection, retire independent manual authority/stale imports; do not delete the canonical A3 JSON |
| Workspace API and client wrappers | Reuse proposal/create/get/accept/revision/version/rollback; avoid new duplicate preview/apply handlers; inventory existing aliases and remove only after caller compatibility is resolved |
| Renderer/plugin data and events | Extend the existing ChartSpecRenderer/Workspace host; remove any superseded private fetch or independent interaction authority introduced during migration |
| Library metadata/install | Add only missing metadata/operations to the existing owner; installation and upgrade delegate Workspace mutations to the same operation and store |
| Supported ECharts/Recharts, schema readers, pinned modules and store adapters | Keep while used by active or supported consumers; shared contract implementations and necessary compatibility readers are not automatically duplicate authorities |

### 4.3 Bounded compatibility and evidence

If rolling deployment requires a temporary alias/adapter, record its owner, actual consumers, supported version range, exact sunset release or condition, removal work in the owning package and verification. It must delegate to the canonical implementation, not maintain another current writer, validator, calculation or fallback. A package may ship an explicitly supported compatibility reader, but cannot claim retirement closure while a superseded independent business implementation remains active.

Rollback uses an identified compatible prior release and preserved revision data. Do not retain a permanently live old implementation solely to support rollback. Old schemas/readers and artifacts required by supported non-revoked installations remain subject to the SD/Library compatibility and retention policy.

Each lane supplies its own retirement evidence. The integration owner checks it while integrating that slice, and final acceptance verifies the complete caller matrix. No additional catch-all cleanup work package or parallel authority is created.

## 5. Cross-repository delivery and evidence

- **Pantheon:** canonical Registry/schema/version extensions; existing BFF/data/calculation and Library metadata/access owner changes; OpenClaw proposal `view_factory` changes where required.
- **execute-plans:** Registry projection, data resolver, Vega adapter, reviewed Plugin Runtime, Library UX, preview/revision and interaction integration.
- **Existing CI and release owners:** compatible source SHAs, schema/Registry checksums, frontend dependency lock evidence and plugin artifact digests. Extend existing OSS-A coverage for frontend packages; add no second inventory scheduler.

Each implementation PR has one owning repository and explicit contract prerequisites. The integrator records compatible FE/BFF/Registry/plugin identities and checks the exact deployed pair. Passing checks on one repository or merely merging documentation does not establish that the product is available.

For each writer/cache introduced by implementation, record cadence, bytes and counts at hosted scale, maximum daily growth, capacity, retention, cleanup and owner. Use the proposed budgets in the SD/Library contract as acceptance constraints; report measurements separately. Reconcile unresolved operational findings to their existing problem-register class.

Normal repository review and delivery requirements remain in force. Do not fabricate canonical review attestations, task receipts or hosted evidence. Report merged, deployed and accepted states using the repository's definitions; a partially implemented program remains incomplete against section 6.

## 6. Program acceptance and Definition of Done

The complete program is accepted only when all rows below have evidence for compatible, explicitly identified hosted versions. Each feature chain supplies an executable read-only hosted acceptance probe; use the repository's Human/Ops acceptance fallback only where such a probe cannot exist.

| Acceptance area | Required evidence |
|---|---|
| SD closure | Every consumed interface has SD §14's real schema/import/operation/storage/error/concurrency decisions and versioned fixtures; no unresolved conceptual placeholders at implementation handoff |
| Canonical entry points and retirement | Complete caller matrix; one implementation/current writer per business operation; deletion diffs and registration/dependency checks; bounded compatibility; no retired-path fallback |
| Parallel integration | Document 08's declared file writers and contract revisions; independently built contributions integrated per ready slice; all shared-host/runtime and cross-repository checks pass |
| Canonical contracts | Registry/schema/type checksum agreement across FE, BFF and OpenClaw; old-recipe compatibility and explicit unsupported-version handling |
| Data and calculation | WidgetSpec → existing BFF → governed owner → renderer path; real values, freshness/lineage, denied/missing/null behavior and frozen-input Factor Rule parity |
| Vega-Lite | Required adapter and representative composition/selection Widgets; CSP/allowlist checks, resizing, cleanup and measured budget compliance |
| Plugin Runtime | Reviewed pinned artifact through D1; lifecycle/data/event/cleanup tests, unsupported/revoked artifacts and a private-access plugin case |
| Library experience | Personal/private collection, search, save/reuse, share/publish, install, export/import and recipient binding for both a Widget and a Workspace Template |
| Version lifecycle | Immutable published pins, no silent upgrades, explicit upgrade preview/apply, rollback, deprecation/access withdrawal/revocation semantics |
| Workspace lifecycle | At least two strategy lenses and a Library template use the same proposal/preview/apply/revision path without unsolicited mutation |
| Product boundaries | No ordinary refresh through OpenClaw/MCP; no source-access escalation or leaked internal identities via UI, errors, plugins or shared recipes |
| Resource operation | SD/Library budget measurements, writer registration, caps, cleanup and bounded-growth evidence under the declared workload |
| Delivery truth | Compatible exact source/artifact/deployment identities and successful hosted acceptance; documentation, merge and deployment states reported separately |

Implementation validation uses meaningful unit/contract tests for resolver/schema/version boundaries, frontend component/visual tests for the supported renderers, integration tests for data and Library workflows, regression tests for existing Workspace lifecycle, and build/dependency validation in each owning repository. Failure cases must include denied access, incompatible versions, stale responses, unsupported import content and revoked dependencies.

For this documentation-only revision, validate document consistency, relative links, contract/owner alignment and explicit scope. It does not require product implementation tests, and its publication cannot count as any of the product acceptance evidence above.

## 7. Explicit exclusions and remaining deferral

This design revision makes no product code, dependency-lock, runtime activation, task-state or deployment changes. The target implementation adds no second registry, DSL/evaluator, generic capability manager, Persona runtime/OpenClaw fork or new microservice. It does not replace Dynamic UI, A3, D1, Factor Rule, StrategyArtifact or existing Research Workers, and does not change broker/order/capital authority.

Commercial marketplace payments, commissions and billing subscriptions remain deferred. Non-commercial sharing, private collections, search, publication, installation, import/export, versioned reuse and optional author-update notices belong to the required Library delivery. Vega-Lite and Widget Plugin Runtime likewise remain required until implemented and accepted; engineering sequencing is not a scope deferral.

## 8. Worker execution and handoff

Use the detailed task cards in [document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md), not one agent per broad WP with unrestricted access to all files. Reconcile the existing canonical tasks/owners before dispatch. The decomposition does not create TaskIDs, change dispatch authority or establish available worker capacity.

The following instruction is reusable in the existing worker packet after the coordinator fills its real task, lane, owned paths and contract revision:

> Read this pack, the current repository AGENTS/workflow instructions and the assigned lane in document 08. Verify the current source SHA and document 07's existing entry points. Complete the lane's concrete SD decisions under SD §14; freeze only the contracts your consumers need. Reuse the canonical Registry, data/calculation owner, renderer, proposal/revision lifecycle and store. Implement only your assigned files; hand shared-file changes to the named writer. Use versioned fixtures to work in parallel, then prove real integration. Migrate callers and delete the code, registrations, flags and dependencies this feature supersedes before closing the lane. Never create a second entry point, writer, Registry, DSL, runtime, service or old-path fallback. Preserve supported readers/pins and record any bounded compatibility. Return exact changes, contract revision, meaningful validation, retirement diff, residual findings and delivery evidence; do not claim hosted acceptance from mocks, a documentation update or a merge alone.

The handoff includes the lane ID, actual task/PR identity, input/output contract versions, changed and deleted paths, shared-file integration requests, validation commands/results, compatibility exceptions and any unresolved owner-bound findings. A blocked runtime prerequisite need not block independent contract or module work, but no lane may mark that prerequisite as verified without evidence.
