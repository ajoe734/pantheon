# Implementation Roadmap & Acceptance — Agora Visualization and Widget Library

- Revision: 2.3 — P0 corrections, executable task dependencies and runtime wiring
- Date: 2026-12-08
- Parents: [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD v2.3](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), and [Scope Decision and Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
- Source-review baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`
- Status: implementation plan for the approved product scope; this document does not create tasks, change product code, enable features, or authorize deployment

## 1. Delivery scope and principle

**Vega-Lite integration, Widget Plugin Runtime, and the Widget / Workspace Template Library are required deliverables of this program.** Their delivery is sequenced by contract and runtime dependencies. None depends on first proving that ECharts cannot express a particular view. The approved scope includes personal collections, private Widgets, browsing/search, installation, reuse, publication/sharing, export/import, and exact version pinning with explicit upgrades. Only commercial marketplace payments, commissions, and billing subscriptions remain deferred within this scope decision.

This is integration within existing domain authorities, not a requirement to retain one class/store. Library uses normalized relational persistence and a narrow Workspace Revision port in the same BFF/database/schema. Factor uses one canonical evaluator with versioned corrected semantics and bounded process execution. D1 is a governing design; its missing executable plugin stages must be implemented through existing repository CI/build/release. No new microservice is proposed.

Execution follows dependencies per contract: map existing owners and behavior, freeze each boundary, implement its consumers in parallel, integrate ready slices, and validate the complete user journey. It is not a global sequence that waits for all SD or all backend work before frontend work starts. Inventory is bounded engineering preparation, not a new feasibility-research phase. Partial releases may activate individual features, but the program is not accepted until all three required deliverables pass the end-to-end acceptance in section 6.

The WP labels below are document references, not canonical task IDs. Before execution, reconcile each package with the existing problem-register class, live tasks and owning chain. Reuse those owners and tasks; do not dispatch a duplicate fleet or treat this document as a task-state write.

The [task/PR dependency plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) decomposes WP-0 through WP-8 into actual module, extension-seam and thin wiring PRs with TaskStore `depends_on`, artifact identities and source-writer order. The [source map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) records current implemented versus missing work. [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract) and the three corrected `SD_FREEZE_*` contracts define what consumers must read before implementation. Inferring an unavailable contract is not a permitted shortcut.

**P0 priority:** reconcile the contract/bundle identities, establish source/query identity at FE and BE, correct and bound Factor execution, and implement normalized Library persistence. Required Vega/plugin modules may develop in parallel against the corrected contracts; their activation and full user journeys depend on these actual P0 paths. The rationale and qualified source findings are in [document 09](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md).

## 2. Work packages

### P0 correction ownership and activation gates

The existing [PR #8587](https://github.com/ajoe734/pantheon/pull/8587) already lists the
following task identities. Preserve their problem/owner chains and reconcile their
actual artifacts/dependencies through TaskStore before dispatch; the table is not a
live-state readback or a claim that this document created/reopened them. Document 08
maps the independently reviewable modules and thin wiring work onto these chains.

| PR-listed task identity | Required corrective result | Dependent activation |
|---|---|---|
| `AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208` | Proposal replacement forwards preview/base `If-Match`; current resolver uses generated query v2, complete source/query and exact Registry pin; migrate Alias A FE consumers/tests | Correct proposal apply and data-backed Widgets; its name does not freeze the old generic `params` query design |
| `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` | Scoped provider injection, decision-event tenant/user propagation, fail-closed Library entitlement, lens/template factory wiring; current Registry consumers use exact version lookup; sole BE Alias A retirement after FE migration | Relevant live data, workspace/proposal and Library apply paths |
| `AGORA-VIZ-P0-FACTOR-HARDENING-20261208` | Same-owner versioned time/PIT/null semantics, measured bounded process admission and real providers; coordinate immutable Factor Registry release + FE projection with the one contract owner | Factor data/Widget activation; independent Vega/Plugin module work need not wait |
| `AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208` | Independent normalized repository/migrations, narrow Workspace port/shared transaction, both receipt-state migrations, exact bounded replay, old Library writer/preview/idempotency convergence and real PostgreSQL evidence | Durable Library and cross-domain apply; no fallback to the global Library JSONB value |
| `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208` | Deployment owner ships and verifies the CSP required by the Vega/Plugin freezes against the actual served application | Strict-CSP hosted acceptance; do not serialize unrelated source module development behind deployment |

These gates apply to their actual consumers. Do not turn them into a global
`P0 → Vega → Plugin → Library UI` implementation queue. Source-writer dependencies
serialize only shared-file commits; independent adapters, repository, host and UI
modules develop in parallel after their own interfaces are specified. Hosted
acceptance still requires the complete compatible deployed slice.

### WP-0 — Contract and ownership inventory

**Owners:** Agora frontend and Pantheon control-plane contract owners.

1. Map active A3 Registry entries to frontend renderer, WidgetSpec, data source/query and existing BFF owner operation.
2. Distinguish implemented, design-only, inactive and missing-owner states. Record exact source SHAs; source presence does not establish hosted activation.
3. Confirm the Registry release/checksum consumed by frontend, backend validators and the OpenClaw workspace skill.
4. Verify source progress: the inspected frontend removed `getWidgetData()` and the manual duplicate V1 type; backend Workspace CAS/receipt code now exists. Map remaining callers and the incomplete source/query, Library repository and renderer paths rather than repeating completed deletions.
5. Map Factor Rule parser/evaluator outputs and existing time-series operations.
6. Locate existing collection/publication/access metadata owners, if present. Map the Library contract to them; introduce only missing metadata under the same product owner.
7. Identify the supported client/schema range, existing repository PR/CI/release mechanisms, and missing D1-specific proposal/review/release records and executable stages for the first plugin.
8. Refresh document 07's map and ledger: verify already-completed switch/type deletions, then inventory current resolver/query gaps, versioned readers and route aliases. Record what remains, extends, migrates/deletes or needs bounded compatibility.
9. Assign real task/PR ownership and `depends_on` using document 08. Freeze independent contracts as they become specified, enforce their artifact identities at consumers, and sequence shared-file wiring PRs without a fictional patch handoff or global inventory approval.

**Acceptance:** one source-pinned inventory identifies owners, concrete seams, current consumers, retirement actions and contract dependencies for WP-1 through WP-8. Each handed-off boundary satisfies SD §14 with exact schema/type/operation/storage decisions and fixtures, not placeholder types or “map later.” Unknown deployment state is explicitly unknown. The inventory does not reopen the three approved scope decisions.

### WP-1 — Agora Widget data path consolidation

**Owner:** execute-plans / Agora frontend, with the existing product BFF/data owners.

1. Repair the existing `WidgetDataResolver` / `useWidgetData` and BFF query path to consume the Data Freeze's `request_version: "2.0"`, `data_source_id` and typed `query`. Widget type cross-checks Registry eligibility; it cannot stand in for data identity.
2. The old switch and fabricated defaults are removed in source. Preserve that result and make the current resolver carry complete query/cutoff/rule/dataset/semantics identity. The BE validates source/query permissions; an FE-only allowlist does not close the contract.
3. Map each active Widget to an authorized owner operation. Unsupported cases return explicit product-safe unavailable states, never silent `undefined` or fabricated confidence/score/return values.
4. Keep renderer components data-source agnostic: ECharts, Recharts, Vega-Lite and reviewed plugins receive validated data from the same host path.
5. Keep layout state separate from query/results. Scope caches and request deduplication to authenticated context, entitlement generation, complete source/query and exact dependency/evaluator versions; test two same-type Widgets with different source/query values.
6. Cancel superseded requests and ignore late results. Clear protected data when access is lost or the authenticated context changes.
7. Use the actual data wiring PR to update model/client/host consumers together. A bounded same-route V1 adapter may map only unambiguous known requests to the same owner command; retire replaced narrow keying and stale generated definitions. Verify the deleted switch does not return. Shared-file ordering is a real task dependency under document 08.

**Acceptance:**

- Existing Widgets retain expected visuals and actual values after migration.
- Every active entry has an owner mapping or an explicit unavailable/inactive state; a missing mapping cannot count as a delivered target Widget.
- Loading, empty, stale, denied, unavailable, error and cancellation behavior follows the existing product error/status vocabulary.
- Ordinary refresh uses the existing product BFF and data/calculation owner; no new service, binding registry, query language, OpenClaw/MCP hop or Research Run is introduced.
- The retirement ledger proves the old dispatch is no longer reachable, including error/retry paths. A failing canonical query cannot fall back to local fabricated or legacy data.

### WP-2 — Canonical Registry/schema release and compatibility

**Owners:** Pantheon contract owner + execute-plans frontend owner + OpenClaw integration owner.

1. Reuse A3's single Registry release/version/checksum rule and generate or pin every consumer from that release.
2. Preserve the already implemented WidgetSpec 2.1 / ChartSpec 2.0 contracts. Add the corrected target WidgetSpec 2.2 / ChartSpec 2.1 `params` contracts and matching compatibility readers; do not mutate published 2.0 `args` semantics in place or introduce a same-version three-name union.
3. Preserve the existing saved-recipe read path. Require explicit version/capability checks for recipes that use new renderer variants.
4. Define supported migrations, unknown-version errors, deterministic renderer selection and safe unavailable behavior for clients that do not support the target recipe.
5. Carry immutable Registry, renderer/plugin and presentation-version references required by Library publication/installation; do not create a parallel catalog.
6. Add checksum/type/schema drift detection to the existing CI paths. Keep current imports/snapshots until replacement generation and migrations are verified.
7. Preserve the inspected generated V1/V2 re-exports and bounded legacy `payload` reader. New writes use `params`; 2.0 `args` is decoded only by its versioned reader. Workspace layout-operation `payload` is a different field and must not be deleted indiscriminately.
8. Publish one full bundle, candidate `bundle_index.v1_15.json` extending 1.14, containing both existing `v3_1` and new Library `v16` groups plus corrected successor/query members. One contract owner reserves/reassigns the version and updates FE default, generator handoff, snapshot and CI together. Remove the temporary hardcoded supplemental schema list only after the manifest covers it. Registry checksums use `sha256:` plus lowercase hex over exact released bytes.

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
2. Correct the existing Factor-series adapter and canonical evaluator under explicit `evaluator_semantics_version: "factor_rule_eval.v2"`; preserve historical research/paper semantics identities and one AST/evaluator authority.
3. Reuse common lineage types and exact rule/dataset versions. Align features by governed timestamp/calendar identity and validity, not tail position or array length; handle nullable input and error mapping explicitly.
4. Enforce per-feature/per-bar PIT availability and lag. Undefined numerical results become null with validity reason; mathematically valid zero remains zero. The canonical owner and fixtures change together, not BFF post-processing.
5. Deliver cost-weighted admission, tenant/user limits, a bounded process executor and finite queue/deadline/termination policy before enabling providers. Point/depth caps and a cache alone are insufficient; cache identities include source/query/rule/dataset/evaluator versions. Measure admitted worst-case cold work and unrelated BFF latency.
6. Keep ordinary chart refresh read-only. Formal research continues through StrategySpec/StrategyArtifact conversion and existing Research Workers.

**Acceptance:** supported UI expressions compile to the canonical AST; missing-middle-bar, duplicate/calendar, lag/available-time, valid-zero versus undefined, nullable input and non-finite cases satisfy the corrected versioned contract. Historical parity uses its original execution identity. Cold CPU/queue/cancellation/load measurements prove the declared bounds; a default unavailable adapter is not provider activation. No second DSL/evaluator authority, microservice or chart-created Research Run is added.

### WP-5 — Vega-Lite renderer integration

**Owner:** Agora frontend, with the A3 contract owner.

1. Implement the required Vega-Lite adapter inside the existing renderer architecture. ECharts is the converged general-chart path; Recharts is a bounded compatibility/migration dependency, not a permanent peer investment.
2. Pin the Vega-Lite/Vega/interpreter dependency set and record compatibility and frontend OSS inventory evidence through the existing OSS-A owner.
3. Validate the supported declarative subset at the canonical boundary. Compile/render it through the adapter with host-provided data; reject arbitrary URLs, scripts, unapproved expressions and unsupported grammar.
4. Follow the SD's strict-CSP execution strategy and runtime budgets. Application data access stays in WidgetDataResolver; the renderer cannot select an internal service or introduce a separate calculation owner.
5. Implement lifecycle cleanup, resizing, product-safe errors and the normalized Workspace interaction contract. Linked selections must not produce loops or unintended re-query storms.
6. Deliver representative approved layer/composition and linked-selection Widgets, including an applicable Factor Rule series example, through Registry validation and saved-recipe compatibility.

**Acceptance:** the target Widgets render with exact pinned contracts, resize and restore correctly, and share selection with another eligible Widget. Strict-CSP execution, rejected external data/executable input, null/freshness semantics, cleanup, failure isolation and the SD's performance budgets are verified. Existing ECharts/Recharts recipes pass regression checks. Vega-Lite ships as required scope; per-view renderer choice is not a reason to postpone the adapter.

**Renderer retirement:** stop new Agora Recharts assignments, migrate its used metric/line/area/bar subset with visual/interaction/accessibility parity, and remove the Agora dispatcher/import path in a real retirement PR. Inventory the remaining UI/Management imports before removing the global package. The Registry's pinned allowed adapter and actual runtime dispatcher must agree. Measure initial loaded code, Agora route cost and lazy renderer increments through existing build evidence; the existing 800 KiB management-entry budget is not a total Agora-engine budget.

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

**Owners:** Agora frontend runtime and A3 contract owners, using actual repository CI/build/release owners to implement the D1 design.

1. Implement the SD's host lifecycle and typed plugin contract in the existing Workspace/renderer runtime.
2. Load only reviewed, digest/version-pinned modules shipped through the approved frontend release. Private visibility does not authorize arbitrary JavaScript, remote code or a separate plugin distribution service.
3. Use the same WidgetDataResolver, normalized interaction contract, product errors, theme/accessibility rules and version compatibility checks as other renderers.
4. Implement initialization, data/configuration updates, resize, error boundaries, disposal and resource cleanup. Reject missing, incompatible, disabled or revoked artifacts before activation.
5. Implement the missing D1-specific executable stages: proposal/review record binding, reproducible module build and allowlist generation, Registry/artifact CI checks, and activation/revocation behavior for new and mounted instances. Reuse existing PR/CI/frontend release mechanisms, not an assumed pre-existing D1 pipeline or new revocation service. A development sandbox is not browser execution isolation.
6. Deliver at least one reviewed plugin through installation, workspace reload, upgrade and rollback, including a private-access case.
7. Measure the SD's input/render/resource limits and cleanup behavior. Same-origin reviewed modules are not represented as a hard security sandbox for arbitrary hostile code.
8. Use real dependency-ordered PRs for D1 contract/seam, build/allowlist, host and activation/revocation, then a thin wiring PR. Plugins use the approved host chart/data adapters and must not bring another general chart/query stack.

**Acceptance:** a released plugin runs only at its pinned supported version, consumes only host-mediated data, exchanges valid scoped events and releases listeners/resources on disposal. Denied access, unsupported versions, revoked artifacts and rendering failures produce explicit states without silently replacing the plugin or granting broader access. D1 release evidence and cross-repository compatibility are recorded; this is a required runtime deliverable.

### WP-8 — Widget and Workspace Template Library

**Owners:** Agora product/frontend + existing Agora BFF/persistence/access owners, with A3/D1 publication owners where executable artifacts are involved.

1. Preserve existing Library API/application semantics and implement the corrected normalized `PostgresLibraryRepository` in the same BFF/database/schema. Inject a narrow Workspace Revision port and shared transaction/UoW; remove whole-service/private-store coupling. Do not put Library collections into either global JSONB state row.
2. Deliver personal collection/save, private Widget configuration and Workspace Template creation, browse/search/filter, details/compatibility preview, install/reuse and removal.
3. Deliver publication/sharing and export/import using immutable presentation versions and dependency pins. Share recipient-safe definitions and source requirements, not the owner's dataset credentials, private results or internal routing.
4. Rebind installed/imported definitions to the recipient's authorized source/query context. Validate all required fields, Registry versions, renderer/plugin artifacts and Factor Rule references before applying a proposal.
5. Preserve exact installed versions across author updates. Offer change/compatibility information and explicit upgrade/rollback; update notices do not enable automatic execution or commercial subscriptions.
6. Implement deprecation, access withdrawal, security revocation, owner-copy deletion and existing-installation behavior exactly as defined by the Library contract. Pinning never overrides revocation.
7. Use the chosen same-database transaction for CAS, Workspace version, Library installation/pins and replay receipt, preserving existing Workspace business rules. Library-only operations use scoped SQL and do not lock the global Workspace row. Verify retries/concurrency against PostgreSQL rather than only the memory adapter.
8. Deliver versioned migration SQL/identity, bounded backfill and count/digest/ACL/index readback; switch to one normalized writer and delete superseded Library JSONB/mixin persistence. Update the storage manifest to the real design and measured bounds. A per-tenant 512 MiB cap is neither normalization nor a bound on an all-tenant JSONB cell.
9. The existing Backend Workspace lifecycle/WP-8 chain owns the single Alias A retirement PR. It depends on actual FE consumer/test migration, then removes A and stale backend tests/route snapshots while keeping canonical B. Eliminate the conflicting WP-3 assignment; unknown external callers require explicit bounded compatibility evidence.

**Acceptance:** one Widget and one Workspace Template complete save/private collection → publish/share → recipient search/preview → install or import → recipient data binding → preview/apply → reload/reuse → explicit upgrade → rollback. The test includes Vega and a reviewed plugin, cross-account denial, an unavailable dependency, pinned-version behavior after author update, and revoked-artifact behavior. No publication grants new data rights; metadata storage remains bounded; there is one A3 definition authority and one Workspace/Widget revision lifecycle.

## 3. Dependency order

| Package | Prerequisites for production activation | Work that can proceed in parallel |
|---|---|---|
| WP-0 inventory | Existing source snapshots and owner access | Bounded gap/contract mapping |
| WP-2 Registry/schema | WP-0 owner/consumer map | Target schema and migration design |
| WP-1 data path | WP-2 compatible pinned release | Mapping existing Widgets and resolver implementation |
| WP-3 proposal/template flow | WP-2 compatible pinned release | Factory generalization and preview UX |
| WP-4 Factor Rule series | WP-0 calculation/data owner map | Existing owner/API extension |
| WP-5 Vega-Lite | WP-1 data path and WP-2 renderer/schema support; WP-4 for calculated-series examples | Adapter implementation and declarative fixtures |
| WP-6 boundary | WP-0 role/operation map | Applies continuously across every package |
| WP-7 Plugin Runtime | WP-1 data path, WP-2 plugin/schema support and the shared interaction contract | Host lifecycle and reviewed plugin implementation; does not wait for Vega completion |
| WP-8 Library | WP-2 pins/access contracts and WP-3 preview/revision flow; WP-1 for resolved data; WP-5/WP-7 for their installed examples | Collections, listing/search, metadata and publication UX |

This table lists activation prerequisites, not a global development barrier. [Document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) supplies actual task/PR dependencies: prerequisite contract/extension seams, independent component PRs and thin wiring/retirement PRs. Shared-file PRs follow source-writer order and consume exact merged producer commits. Do not confuse terminal `depends_on` with explicit functional/hosted completion tracks or invent a patch-request channel. Test fixtures cannot replace actual source/owner integration.

WP-5, WP-7 and WP-8 are all committed scope. Their independent implementation can overlap once their consumed contracts are specified. A release may expose only its supported entries until dependencies are ready; remaining entries stay visibly unavailable. That activation rule does not remove any required feature from the program.

## 4. Consolidation and retirement order

**Consolidation and deletion are part of each feature's completion, not a later cleanup project.** Use document 07's source-pinned ledger and refresh it on the execution branch. For every changed business operation, record the existing implementation, all callers, canonical destination, disposition, migration, removal point and evidence. `REMOVE` in earlier architecture tables rejects a proposed duplicate design; it is not evidence that a real source file exists or has been deleted.

### 4.1 Required sequence within every affected work package

1. Identify actual paths, symbols, routes/aliases, registrations, exports, flags, configuration and dependencies. Check static references, dynamic/router/plugin registration, generated consumers, persistence references and supported-version obligations. One empty text search is insufficient proof of non-use.
2. Assign one authoritative operation and writer for each business meaning. Manual, Servant, Library install/import and upgrades use the applicable existing Workspace validation/proposal/accept/revision/version operation. Renderers/plugins use the same governed data-resolution path. Different product operations may have separate endpoints.
3. Extend that existing owner and freeze the concrete contract. Preserve legitimate behavior and authorization; fabricated defaults and undefined numeric zeros are defects, not parity targets. Reuse the Factor Rule owner and A3 definitions; implement missing D1-specific release stages through existing repository mechanisms.
4. Migrate all active callers and stored references that require conversion. Verify behavior, permissions, failure and concurrency semantics against the new canonical path. Preserve supported readers and exact installed pins.
5. Delete the superseded implementation and exclusive code, imports/exports, route or plugin registrations, flags, config, fixtures, generated inputs and unused direct dependencies. Do not remove a dependency still used by another active path. Update examples/runbooks so they teach the canonical entry point.
6. Prove that old entry points cannot run independently or reappear through failure/retry/rollback. A canonical failure returns its defined product state; it never invokes the retired private fetch, mock, apply handler or evaluator.
7. Attach the deletion diff, caller/registration evidence, meaningful behavioral checks and compatibility disposition to the same delivery slice. The feature cannot close with `TODO cleanup later` or a newly invented cleanup task that owns its unfinished retirement.

### 4.2 Initial concrete targets and preservation rules

| Area | Required disposition |
|---|---|
| Former `WorkspaceGridEditor.tsx:getWidgetData` | Removed in inspected FE source; verify it remains absent and repair the new resolver's incomplete source/query/cache identity |
| Former duplicate `ChartSpecV1` declarations | Generated type re-exports now exist; preserve them and remove unnecessary new `args` writes through the versioned 2.1/2.2 successor contract and bounded readers |
| Frontend Registry JSON/projection | Establish release pin plus automated sync/drift proof first; retain the runtime projection, retire independent manual authority/stale imports; do not delete the canonical A3 JSON |
| Workspace API and client wrappers | Reuse proposal/create/get/accept/revision/version/rollback; avoid new duplicate preview/apply handlers; inventory existing aliases and remove only after caller compatibility is resolved |
| Renderer/plugin data and events | Extend the existing ChartSpecRenderer/Workspace host; remove any superseded private fetch or independent interaction authority introduced during migration |
| Library metadata/install | Implement normalized Repository/migration, reuse Workspace Revision port in the same UoW, then delete Library global-JSONB persistence and replaced mixin branches; same authority does not mean same store class |
| Supported readers, pinned modules and store adapters | Preserve justified supported compatibility. Recharts has an explicit migration/retirement task; the Workspace memory/durable adapters are not deleted merely because Library has its own Repository |

### 4.3 Bounded compatibility and evidence

If rolling deployment requires a temporary alias/adapter, record its owner, actual consumers, supported version range, exact sunset release or condition, removal work in the owning package and verification. It must delegate to the canonical implementation, not maintain another current writer, validator, calculation or fallback. A package may ship an explicitly supported compatibility reader, but cannot claim retirement closure while a superseded independent business implementation remains active.

Rollback uses an identified compatible prior release and preserved revision data. Do not retain a permanently live old implementation solely to support rollback. Old schemas/readers and artifacts required by supported non-revoked installations remain subject to the SD/Library compatibility and retention policy.

Each actual wiring/retirement task supplies its own evidence and PR. Its reviewer checks migration/removal together with the slice; the automatic integrator merges only the approved delivery. Final acceptance verifies the complete caller matrix. No unowned catch-all cleanup promise or parallel authority is created.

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
| Parallel integration | Document 08's actual task/PR dependencies, artifact/producer commits and ordered shared-file wiring; no inferred absent contracts or unmaterialized integration role |
| Canonical contracts | Registry/schema/type checksum agreement across FE, BFF and OpenClaw; old-recipe compatibility and explicit unsupported-version handling |
| Data and calculation | Full source/query identity through FE/BE/cache; governed timestamp/per-bar PIT, correct invalid/null versus real zero, versioned Factor parity and bounded cold-request CPU/queue/cancellation |
| Vega-Lite | Required adapter and representative composition/selection Widgets; CSP/allowlist checks, resizing, cleanup and measured budget compliance |
| Plugin Runtime | Real D1 proposal/review/CI/build-allowlist/host/activation/revocation trace with pinned artifacts; lifecycle/data/cleanup and private-access cases |
| Library experience | Personal/private collection, search, save/reuse, share/publish, install, export/import and recipient binding for both a Widget and a Workspace Template |
| Version lifecycle | Immutable published pins, no silent upgrades, explicit upgrade preview/apply, rollback, deprecation/access withdrawal/revocation semantics |
| Workspace lifecycle | At least two strategy lenses and a Library template use the same proposal/preview/apply/revision path without unsolicited mutation |
| Product boundaries | No ordinary refresh through OpenClaw/MCP; no source-access escalation or leaked internal identities via UI, errors, plugins or shared recipes |
| Resource operation | Normalized Library SQL/index/concurrency/migration evidence; writer registration/caps; Factor CPU/queue bounds; actual per-route/renderer build costs under the declared workload |
| Delivery truth | Compatible exact source/artifact/deployment identities and successful hosted acceptance; documentation, merge and deployment states reported separately |

Implementation validation uses meaningful unit/contract tests for resolver/schema/version boundaries, frontend component/visual tests for the supported renderers, integration tests for data and Library workflows, regression tests for existing Workspace lifecycle, and build/dependency validation in each owning repository. Failure cases must include denied access, incompatible versions, stale responses, unsupported import content and revoked dependencies.

For this documentation-only revision, validate document consistency, relative links, contract/owner alignment and explicit scope. It does not require product implementation tests, and its publication cannot count as any of the product acceptance evidence above.

## 7. Explicit exclusions and remaining deferral

This design revision makes no product code, dependency-lock, runtime activation, task-state or deployment changes. The target implementation adds no second registry, DSL/evaluator, generic capability manager, Persona runtime/OpenClaw fork or new microservice. It does not replace Dynamic UI, A3, D1, Factor Rule, StrategyArtifact or existing Research Workers, and does not change broker/order/capital authority.

Commercial marketplace payments, commissions and billing subscriptions remain deferred. Non-commercial sharing, private collections, search, publication, installation, import/export, versioned reuse and optional author-update notices belong to the required Library delivery. Vega-Lite and Widget Plugin Runtime likewise remain required until implemented and accepted; engineering sequencing is not a scope deferral.

## 8. Worker execution and handoff

Use [document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) to materialize work through existing canonical tasks/owners and real PR dependencies. Each module and thin wiring PR has an accountable worker, reviewer, artifact scope and exact contract/producer identities. Reconcile or reopen existing owning work through governed commands; the document itself creates no TaskIDs or available capacity.

The following instruction is reusable in the existing worker packet after the coordinator fills its real task, lane, owned paths and contract revision:

> Read the current AGENTS/workflow, corrected freezes and assigned task/PR dependencies. Verify source and contract artifact identities before coding; do not infer a missing contract. Reuse the domain operation while allowing the specified independent Repository, port and bounded execution modules. Work in the task's scoped files and open its own PR. Consume prerequisite extension seams and exact producer commits; shared-file wiring is a real dependent task/PR, not an assumed patch handoff. Prove actual data/query, numerical, persistence and runtime integration. Migrate callers and remove superseded implementations/registrations/config/dependencies in the owning slice. Preserve versioned historical readers and valid pins without a second writer or old-path fallback. Return exact inputs/outputs, validation, deletion evidence and owner-bound residuals; report source, deployed and accepted states separately.

The handoff includes actual task/PR identity, dependency track, exact producer commits, input/output contract versions, changed/deleted paths, validation results, compatibility exceptions and owner-bound residuals. A runtime/hosted prerequisite need not block independent module work; a missing consumed contract does block the affected implementation. No task may claim its dependency verified without the corresponding evidence.
