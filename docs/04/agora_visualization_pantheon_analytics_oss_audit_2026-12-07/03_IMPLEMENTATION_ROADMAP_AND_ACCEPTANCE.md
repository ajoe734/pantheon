# Implementation Roadmap & Acceptance — Agora Visualization and Widget Library

- Revision: 2.1 — approved scope correction
- Date: 2026-12-07
- Parents: [SA v2.1](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD v2.1](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), and [Scope Decision and Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
- Source-review baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`
- Status: implementation plan for the approved product scope; this document does not create tasks, change product code, enable features, or authorize deployment

## 1. Delivery scope and principle

**Vega-Lite integration, Widget Plugin Runtime, and the Widget / Workspace Template Library are required deliverables of this program.** Their delivery is sequenced by contract and runtime dependencies. None depends on first proving that ECharts cannot express a particular view. The approved scope includes personal collections, private Widgets, browsing/search, installation, reuse, publication/sharing, export/import, and exact version pinning with explicit upgrades. Only commercial marketplace payments, commissions, and billing subscriptions remain deferred within this scope decision.

This is integration using existing components. Extend A3 Registry, WidgetSpec, ChartSpec, DashboardRecipe, D1 and Dynamic UI within their existing owners. Library membership, publication, access and installation metadata may be added to the existing product owner; they do not become a second definition registry or recipe authority. No new deployment unit is proposed.

Order: map the existing owners and behavior, release compatible contracts, implement the data and rendering paths, connect the Library lifecycle, and validate the complete user journey. Inventory is bounded engineering preparation, not a new feasibility-research phase. Partial releases may activate individual features, but the program is not accepted until all three required deliverables pass the end-to-end acceptance in section 6.

The WP labels below are document references, not canonical task IDs. Before execution, reconcile each package with the existing problem-register class, live tasks and owning chain. Reuse those owners and tasks; do not dispatch a duplicate fleet or treat this document as a task-state write.

## 2. Work packages

### WP-0 — Contract and ownership inventory

**Owners:** Agora frontend and Pantheon control-plane contract owners.

1. Map active A3 Registry entries to frontend renderer, WidgetSpec, data source/query and existing BFF owner operation.
2. Distinguish implemented, design-only, inactive and missing-owner states. Record exact source SHAs; source presence does not establish hosted activation.
3. Confirm the Registry release/checksum consumed by frontend, backend validators and the OpenClaw workspace skill.
4. Map `getWidgetData()` callers, the Workspace Proposal Generator `view_factory`, and existing persistence/revision operations.
5. Map Factor Rule parser/evaluator outputs and existing time-series operations.
6. Locate existing collection/publication/access metadata owners, if present. Map the Library contract to them; introduce only missing metadata under the same product owner.
7. Identify the supported client/schema compatibility range and the existing D1 review/release route for the first reviewed plugin.

**Acceptance:** one source-pinned inventory identifies owners, concrete seams and contract dependencies for WP-1 through WP-8. Unknown deployment state is explicitly unknown. The inventory does not reopen the three approved scope decisions.

### WP-1 — Agora Widget data path consolidation

**Owner:** execute-plans / Agora frontend, with the existing product BFF/data owners.

1. Add an in-application WidgetDataResolver module using existing WidgetSpec `data_source_id` + `query` semantics and existing BFF client operations.
2. Move current `getWidgetData()` cases behind the resolver, preserving real existing data behavior.
3. Map each active Widget to an authorized owner operation. Unsupported cases return explicit product-safe unavailable states, never silent `undefined` or fabricated confidence/score/return values.
4. Keep renderer components data-source agnostic: ECharts, Recharts, Vega-Lite and reviewed plugins receive validated data from the same host path.
5. Keep layout state separate from query/results. Scope caches and request deduplication to the authenticated context and exact source/query/version identity.
6. Cancel superseded requests and ignore late results. Clear protected data when access is lost or the authenticated context changes.
7. Remove the legacy switch only after all active consumers migrate and parity is verified.

**Acceptance:**

- Existing Widgets retain expected visuals and actual values after migration.
- Every active entry has an owner mapping or an explicit unavailable/inactive state; a missing mapping cannot count as a delivered target Widget.
- Loading, empty, stale, denied, unavailable, error and cancellation behavior follows the existing product error/status vocabulary.
- Ordinary refresh uses the existing product BFF and data/calculation owner; no new service, binding registry, query language, OpenClaw/MCP hop or Research Run is introduced.

### WP-2 — Canonical Registry/schema release and compatibility

**Owners:** Pantheon contract owner + execute-plans frontend owner + OpenClaw integration owner.

1. Reuse A3's single Registry release/version/checksum rule and generate or pin every consumer from that release.
2. Implement the SD's typed Vega/plugin contract extensions in the canonical schema family, Registry, validators and generated types. Open `options` objects are not an alternate extension mechanism.
3. Preserve the existing saved-recipe read path. Require explicit version/capability checks for recipes that use new renderer variants.
4. Define supported migrations, unknown-version errors, deterministic renderer selection and safe unavailable behavior for clients that do not support the target recipe.
5. Carry immutable Registry, renderer/plugin and presentation-version references required by Library publication/installation; do not create a parallel catalog.
6. Add checksum/type/schema drift detection to the existing CI paths. Keep current imports/snapshots until replacement generation and migrations are verified.

**Acceptance:** one canonical release is consumed consistently by frontend, backend validators and the OpenClaw proposal generator. Existing recipes load compatibly; unsupported new variants fail explicitly. Generated types and validators reject unknown fields/versions and accidental authority-bearing data. No client silently downgrades a saved renderer or resolves a pinned version to `latest`.

### WP-3 — Workspace proposal and template reuse

**Owners:** Pantheon OpenClaw integration and Agora product contract owners.

1. Extend `integrations/openclaw/skills/agora/trading_room_workspace/skill.py` through its existing `view_factory` seam.
2. Preserve proposal schema, validation and existing persistence/revision operations.
3. Extract Winner Branch-specific views into strategy-lens/template configuration and add at least one other strategy lens through the same factory.
4. Allow installed Workspace Template Library versions to enter this same proposal/preview flow, with recipient data binding and compatibility validation.
5. Validate generated Widgets against the pinned canonical Registry release, renderer capabilities and access context.
6. Preserve trader preview/edit/apply, copy-to-new-workspace, revision history, explicit upgrade and rollback. Generating or importing a proposal must not mutate the active workspace.

**Acceptance:** at least two strategy-lens proposals and one installed template use the same preview/apply/revision lifecycle. Existing Winner Branch behavior stays compatible. An unsupported or denied component has a clear resolution state before apply. No new Workspace Compiler service, parallel proposal store or revision API is created.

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

1. Implement the SD's Vega-Lite adapter inside the existing renderer architecture, alongside retained ECharts/Recharts paths.
2. Pin the Vega-Lite/Vega/interpreter dependency set and record compatibility and frontend OSS inventory evidence through the existing OSS-A owner.
3. Validate the supported declarative subset at the canonical boundary. Compile/render it through the adapter with host-provided data; reject arbitrary URLs, scripts, unapproved expressions and unsupported grammar.
4. Follow the SD's strict-CSP execution strategy and runtime budgets. Application data access stays in WidgetDataResolver; the renderer cannot select an internal service or introduce a separate calculation owner.
5. Implement lifecycle cleanup, resizing, product-safe errors and the normalized Workspace interaction contract. Linked selections must not produce loops or unintended re-query storms.
6. Deliver representative approved layer/composition and linked-selection Widgets, including an applicable Factor Rule series example, through Registry validation and saved-recipe compatibility.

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

WP-5, WP-7 and WP-8 are all committed scope. Their independent implementation can overlap once shared contracts are agreed. A release may expose only its supported entries until dependencies are ready; remaining entries stay visibly unavailable. That activation rule does not remove any required feature from the program.

## 4. Consolidation and retirement order

1. Extend the existing proposal generator and revision lifecycle; do not create a generic Workspace Compiler.
2. Resolve WidgetSpec source/query through the existing data owners; do not create a WidgetDataBinding registry.
3. Migrate the frontend data switch incrementally and remove it after active-consumer parity.
4. Compile UI indicator authoring to Factor Rule; retain governed calculation and formal research authorities.
5. Generate/pin the Registry projection before removing local snapshots/imports.
6. Release Vega/plugin schema extensions and adapters with explicit compatibility; preserve valid older recipes and communicate unsupported versions.
7. Attach Library collection/listing/publication/installation metadata to the existing product owner, keeping A3 and Workspace/Widget revisions authoritative.
8. Reuse existing Persona policy, broker, owner adapters and D1 release process. Ordinary application data and Library operations do not become OpenClaw/MCP work.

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
