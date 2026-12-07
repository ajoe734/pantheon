# SD — Agora Widget Runtime, Data Resolution and Factor-Series Integration

- Revision: 2.1 — required renderer, plugin and Library delivery contracts
- Date: 2026-12-07
- Parent: SA v2.1; [scope decision and Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md)
- Baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`
- Status: target contract for extending existing components; the three approved product capabilities are required scope. This document does not claim they are implemented or deployed.

## 1. Binding design constraints

- Existing A3 Widget Registry, WidgetSpec, ChartSpec and DashboardRecipe remain canonical.
- Agora frontend Registry is a runtime projection, not a second authority.
- Existing ChartSpecRenderer remains the chart rendering entry point.
- Existing WorkspaceGridEditor remains the workspace composition surface.
- Reuse WidgetSpec data_source_id and query; do not create a WidgetDataBinding registry.
- Extend existing Workspace Proposal Generator/view_factory; do not create a generic Workspace Compiler service.
- Existing Pantheon factor_rule_v1 AST remains the canonical calculation language.
- Existing StrategyArtifact / Research Worker flow remains the formal research path.
- Existing OpenClaw integration remains the agent runtime path; do not insert OpenClaw into normal chart refresh.
- Vega-Lite, a reviewed Widget Plugin Runtime, and Widget / Workspace Template Library are required deliveries, with implementation and acceptance gates below.
- Library search, private collection, installation, reuse, sharing and import are product scope; only commercial payments, commissions and billing subscriptions remain deferred within that scope.

## 2. Existing components and extension points

| Existing component | Current responsibility | Extension point |
|---|---|---|
| A3 canonical Widget Registry | Widget identity, supported chart/data/interaction metadata | Versioned release/checksum and generated/pinned consumer projections |
| Pantheon WidgetSpec v2 | Widget instance source/query/chart/interactions/version | Publish the versioned successor contract in §8 without reinterpreting existing saved records |
| Agora frontend registry.ts | Frontend renderer/Widget projection | Consume/pin canonical Registry release |
| Agora ChartSpecRenderer.tsx | Render ChartSpec with existing renderers | Add the required Vega-Lite adapter and canonical composition support |
| Agora WorkspaceGridEditor.tsx | Workspace layout, rendering and current data selection | Replace hard-coded getWidgetData(widgetType, events) switch incrementally |
| Pantheon Agora BFF / owner adapters | Product-facing API and domain owner routing | Add only missing typed read operation to existing owner |
| OpenClaw workspace skill | Generate/validate Workspace Proposal | Generalize existing view_factory/templates |
| Pantheon Factor Rule parser/evaluator | Canonical calculation expression and semantics | Expose chart-ready series read using existing AST/evaluator |
| Research / StrategyArtifact | Formal research execution and lineage | Continue existing conversion/artifact path |
| D1 review/release pipeline and Agora Workspace runtime | Reviewed component delivery and workspace host | Implement pinned plugin loading, lifecycle and host interfaces in §8 |
| Existing Workspace / Widget / Revision ownership | Persisted user configuration and revisions | Add Library metadata, access, import and installation operations in the same owner; see document 06 |

## 3. Canonical object mapping

| Product concept | Canonical representation | Rule |
|---|---|---|
| Widget type | A3 Registry entry / immutable type ID | One canonical definition |
| Widget instance | Existing WidgetSpec v2 / workspace instance | Reuse schema and version behavior |
| Data source | Existing data_source_id | Resolve through existing source/owner contract |
| Data query | Existing query | Typed and validated; no second query language |
| Chart description | Versioned canonical ChartSpec | Typed composition extensions compile to Vega-Lite; raw Vega specifications are not a second persisted domain grammar |
| Layout | Existing DashboardRecipe / Trading Room workspace schema | Agora-owned |
| Renderer selection | A3 Registry renderer/mode and its frontend projection | Baseline modes are builtin and chart_spec; the successor release adds Vega adapter routing and plugin mode under §8 |
| Workspace change | Existing Proposal / Revision / Version | Preserve preview/apply/rollback |
| Calculation definition | Pantheon factor_rule_v1 AST | UI editor compiles to canonical AST |
| Calculated series | Narrow read result from existing Factor Rule owner | New result contract, not new calculation definition |
| Formal research result | Existing ResearchArtifact / StrategyArtifact | Separate from interactive chart refresh |

### 3.1 Registry release synchronization

A3 requires one Registry release/version/checksum for:

1. Pantheon schema/contract validators;
2. Agora frontend Registry/renderer;
3. OpenClaw Workspace Proposal generator.

Requirements:

- Registry metadata has one canonical release identity/checksum.
- Frontend metadata is generated or pinned from that release.
- Backend and OpenClaw consumers declare the same release identity/checksum.
- Existing CI paths compare projections and reject drift.
- Do not delete the frontend snapshot until generated/pinned replacement exists and imports have migrated.

This is a release discipline, not a new Registry service.

## 4. Agora Widget data resolution

### 4.1 Current gap

The inspected WorkspaceGridEditor selects data through getWidgetData(widget.widgetType, workspaceEvents), a hard-coded Widget-type switch. It does not fully consume existing WidgetSpec source/query semantics as a generic runtime path.

### 4.2 Target implementation

Add a WidgetDataResolver module inside the existing Agora frontend/application package. It is a module, not a service and not a new authority.

Responsibilities:

1. Accept a validated existing WidgetSpec instance and workspace context.
2. Resolve existing data_source_id and query through existing product BFF client/operation mapping.
3. Return typed data or typed unavailable/degraded state.
4. Pass data to existing renderer.
5. Preserve per-widget loading/error/empty states and request cancellation.
6. Deduplicate identical in-flight requests only where existing client infrastructure supports it.
7. Keep layout state separate from query/result state.
8. Keep internal Pantheon service names, worker IDs, URLs and MCP identifiers out of browser recipes.
9. Derive tenant/user authorization from the authenticated application context. Scope any request deduplication/cache key by that context, entitlement state, source/query and exact calculation/dependency versions; never reuse another user's private result.

Do not create a WidgetDataBinding table/registry, new Data API service or second query language. Plugins receive data through this same resolver and a bounded in-process host interface; they do not receive a separate network data API.

### 4.3 Conceptual resolver interface

This is a module interface, not a new persisted schema. Use actual existing generated types and product error enums:

~~~ts
type ResolveWidgetDataInput = {
  widgetSpec: ExistingWidgetSpecV2;
  workspaceContext: ExistingWorkspaceContext;
  abortSignal?: AbortSignal;
};

type ResolveWidgetDataResult<T> =
  | { status: "ready"; data: T; freshness?: ExistingFreshnessMetadata }
  | { status: "empty"; reason?: "no_data" }
  | { status: "stale"; data: T; asOf: string }
  | { status: "unavailable"; reason: ExistingProductErrorCode };
~~~

### 4.4 Owner mapping and migration

For each active Widget, the Registry data_source_id must map to one existing BFF operation/owner. Missing mappings are explicit; do not silently return undefined or fabricate values.

Migration sequence:

1. Inventory Registry entries and current switch cases.
2. Map each active Widget to source/query and existing owner operation.
3. Move current cases behind the resolver without behavior change.
4. Add mappings only where owner operations exist.
5. Mark unsupported entries explicitly unavailable/inactive under existing lifecycle.
6. Remove old switch only after all active callers are migrated and contract tests pass.

## 5. Chart-ready Factor Rule series

### 5.1 Canonical calculation language

Pantheon services/registry/factor_rule.py defines factor_rule_v1 and operator semantics. The UI may present a trader-friendly editor, but saved calculation definitions compile to this AST. No second Indicator DSL/evaluator.

The UI compiler must emit only supported operators/node forms, preserve arity/window/reference semantics, reject unsupported expressions precisely, round-trip canonical AST where possible, and pin the AST digest/revision.

A missing operator is a gap for the existing Factor Rule owner, not a frontend-only extension.

### 5.2 Actual missing capability

Existing evaluator scalar/strategy outputs are not equivalent to a complete chart-ready time-series result. The missing capability is a bounded read path over the existing Factor Rule and governed dataset, not a new Indicator Engine.

Extend the existing calculation owner/API. Ordinary chart refresh must not create a Research Run or StrategyArtifact.

### 5.3 Conceptual result shape

Before implementation, map fields to existing common time-series/freshness/lineage types and reuse them. This is not a parallel general analytics envelope.

~~~ts
type FactorSeriesResult = {
  ruleRef: string;
  ruleVersion: string;
  ruleDigest: string;
  datasetRef: string;
  datasetVersion: string;
  instrument: string;
  frequency: string;
  unit: string;
  points: Array<{ timestamp: string; value: number | null }>;
  window: { start: string; end: string };
  asOf: string;
  warmupCount: number;
  missingValuePolicy: string;
};
~~~

Semantics:

- Timestamp is the source owner's canonical market/session timestamp, not browser-local time.
- Frequency, unit, adjustment and point-in-time behavior come from the bound source/dataset.
- Warm-up and null/missing values are explicit; never silently convert to zero.
- Include exact rule and dataset version/digest.
- Bound query window and point count under existing owner policy.
- Read-only; no order, broker or execution side effect.

### 5.4 Formal research remains separate

Promotion into formal research reuses existing StrategySpec / StrategyArtifact conversion and freezes dataset, rule AST/digest, parameters, calendar and cost assumptions. Research artifacts remain subject to existing governance. Do not turn each chart refresh into a research job.

## 6. Workspace Proposal Generator

The existing OpenClaw skill at integrations/openclaw/skills/agora/trading_room_workspace/skill.py is a proposal/validator with a view_factory seam. It is not a general-purpose compiler and should not become a new service.

Extend it by:

1. Preserving proposal schema, validation and persistence/API integration.
2. Extracting Winner Branch-specific views behind strategy-lens/template factory.
3. Adding other strategy templates by configuration, not duplicate proposal lifecycle.
4. Validating generated Widgets against the same canonical Registry release/checksum.
5. Returning a proposal for trader preview/edit/apply, not mutating active workspace directly.
6. Using existing Revision / Version / Rollback after explicit apply.

No new Workspace Compiler, recipe store or revision API.

## 7. Trader-facing Servant and autonomous Persona

| Concern | Agora Trader-facing Servant | Pantheon autonomous Persona / OpenClaw |
|---|---|---|
| User | Trader/front office | Internal autonomous agent identity |
| Vocabulary | Agora product terms | Internal capability/tool terms |
| Runtime | Existing Agora Servant/BFF interaction | OpenClaw agent/session/tool runtime |
| Authority | Agora product experience | Pantheon Persona policy/capability |
| Output | Product-safe data/proposals/explanations | Internal task evidence, product-safe projection when needed |

Normal Widget reads use Agora application/BFF path. Persona reasoning, proposals and delegated research use agent runtime. Do not put OpenClaw between browser and every chart query.

## 8. Required Vega-Lite integration and Widget Plugin Runtime

### 8.1 Existing implementation and target release

At the inspected source baseline, frontend modes are `builtin` and `chart_spec`, WidgetSpec fixes `spec_version` to `2.0`, ChartSpec fixes it to `1.0`, and WidgetSpec fixes `registry_version` to `widget_registry.v1`. Both schemas reject unknown top-level properties. These facts are source evidence, not a statement that the approved extensions already run. See the [baseline WidgetSpec](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/specs/agora/v2/widget_spec_v2.schema.json), [ChartSpec](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/specs/agora/v2/chart_spec_v1.schema.json), [Workspace schema](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/specs/agora/trading_room_workspace.schema.json), and [frontend Registry](https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/registry.ts).

The target contract release is WidgetSpec `2.1`, ChartSpec `2.0` and Registry `widget_registry.v2`. These are proposed successor identifiers to be implemented together by the existing contract owner, not versions already available. Preserve the old schemas and readers, and retain validation/runtime support for prior non-revoked Registry releases needed by installed versions. The successor validator accepts explicit old/new variants and never treats an unknown version as the newest one.

| Target extension | Required contract |
|---|---|
| Registry renderer routing | Preserve existing `builtin` / `chart_spec` modes; add `plugin`. Within `chart_spec`, allow the reviewed `vega_lite` renderer adapter. Registry metadata determines renderer eligibility; saved configuration cannot grant itself a different renderer. |
| ChartSpec composition | ChartSpec `2.0` retains existing single-chart kinds, encodings and approved transforms, and adds a closed composition union for `layer`, `facet` and `concat`. Each leaf is a canonical ChartSpec chart; node IDs are unique, fields are allowlisted, depth and leaf count are bounded. No raw Vega object or arbitrary callback field. |
| Selection | Extend existing canonical interaction definitions with typed selection projection, resolve policy and group binding. Map to `cross_highlight` / `filter_workspace`; preserve existing product actions. The schema enumerates point/interval and allowed field/encoding references. |
| Plugin descriptor | A Registry-owned immutable descriptor pins `widget_type`, exact `plugin_version`, `artifact_digest`, `host_api_version`, configuration schema and permitted data/interaction capabilities. A module key resolves only to a reviewed module in the shipped frontend release. |
| Widget instance | The `2.1` variant has closed, typed plugin reference/configuration fields and dependency pins. Require ChartSpec for chart-rendered instances; plugin instances use their Registry-declared configuration schema and may contain a canonical chart only when declared. Do not create dummy charts to satisfy the old `2.0` requirement. |
| Workspace wire projection | Extend the existing Trading Room widget/proposal/revision schemas and generated types consistently; preserve their camelCase projection of canonical fields. The target validator checks both forms against the same release and rejects mismatched pins. |

Exact property spelling is finalized once in the owning JSON Schemas and generated into consumers; the names above describe the required successor contract, not fields that current validators accept. New runtime information must not be hidden inside open-ended `options`, `metadata` or interaction `params` to bypass version validation. A composition uses the already-resolved, governed dataset declared by its Widget. A price/flow view needs an authorized owner-normalized result with both field sets; its renderer cannot join arbitrary extra sources. Composition does not authorize additional source reads or introduce calculation semantics.

Rollout sequence:

1. Publish successor schemas, canonical Registry release/checksum and generated types with compatibility fixtures for existing recipes.
2. Ship readers/validators and renderer/plugin modules in compatible Pantheon, Agora and OpenClaw releases. Record exact consumer SHAs and package/build identities.
3. Enable creation of new-format records only after all participating consumers advertise the successor release. Existing records continue to use their saved version.
4. Preview an explicit migration before saving a new revision. Preserve the original revision and a compatible runtime for rollback; never silently drop unsupported fields.
5. A consumer missing the required schema, module or checksum returns a product-safe compatibility state. It must not reinterpret a plugin as a chart or silently substitute renderer semantics.

Activation is a release gate for committed work. It does not make Vega-Lite or the Plugin Runtime optional scope.

### 8.2 Renderer routing

| View requirement | Agora path | Required acceptance example |
|---|---|---|
| Existing supported standard view | Keep its current ECharts/Recharts/builtin implementation | Existing recipes render with the same data and interactions |
| Custom ECharts visual primitive | ECharts Custom Series in the existing renderer | A reviewed primitive respects existing schema and limits |
| Declarative layered or multi-view analytical composition | Required Vega-Lite adapter inside ChartSpecRenderer | A price/flow layered view and a faceted view with a shared selection |
| Custom component behavior or controls | Required Plugin Runtime hosted in the Workspace runtime | One reviewed plugin mounts, updates, interacts, disposes and rolls back |

Routing chooses the appropriate implemented renderer per Registry entry. Vega-Lite and Plugin Runtime delivery does not depend on first proving ECharts incapable. No existing Widget is migrated solely to increase renderer usage. The Workspace owns layout and cross-Widget state; a renderer owns its view internals.

### 8.3 Vega compilation, data and lifecycle

The adapter validates canonical ChartSpec against the pinned Registry, compiles the supported subset to Vega-Lite, compiles that to Vega, and constructs the Vega View. Persist canonical ChartSpec and immutable dependency identities; the generated Vega form is a disposable build/runtime result. Pin the compatible `vega-lite`, `vega` and `vega-interpreter` versions in the frontend lockfile and release manifest. Never infer compatibility from matching package major numbers alone.

The allowed subset includes declared marks/encodings, bounded layer/facet/concat, approved presentation transforms and typed point/interval selections. Business indicators still come from Factor Rule; renderer expressions cannot become a second financial calculation engine. Reject unknown fields, unbounded composition, user-supplied expression strings, raw event selectors, executable formatters, HTML, external data/image URLs and outbound links. The compiler may generate the expressions needed for approved presentation features; these generated expressions still require a controlled execution path.

The host injects the authorized resolver result into a named dataset. Vega receives no source credentials, arbitrary URL or independent fetch capability. Provide a deny-remote loader when constructing the View, before any data request could occur; changing the loader afterward is too late for initial loads. Render tooltip values as text. Set locale/time handling from source and workspace contracts, not implicit browser defaults. Use the View update API for data/size changes and finalize the View on replacement or unmount. These lifecycle and loader requirements follow the official [Vega View API](https://vega.github.io/vega/docs/api/view/).

Vega's default expression execution generates JavaScript functions. Keep CSP without `unsafe-eval`: parse compiled Vega with AST output enabled and construct the View with the official `vega-interpreter` expression evaluator. The official interpreter documentation describes this option and its potential performance cost; benchmark the selected version and actual views under the shipped CSP instead of relaxing CSP. [Official expression interpreter documentation](https://vega.github.io/vega/usage/interpreter/).

Selection definitions expose only approved point/interval projection and `global` / `union` / `intersect` resolution. The adapter translates between Vega selection signals and the typed Workspace interaction below. Do not persist arbitrary event-stream or expression text provided by an author. Supported projections must respect the documented restrictions for aggregate, interval and binned fields. [Official Vega-Lite selection documentation](https://vega.github.io/vega-lite/docs/selection.html).

### 8.4 Reviewed plugin release and runtime

Reuse the [D1 pipeline](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md): proposal, UX/data/security review, implementation in a frontend feature branch, tests, Registry candidate, approved versioned release, controlled activation and monitoring/retirement. D1's development sandbox is not evidence of runtime isolation. The runtime work below is a required delivery in that existing pipeline.

A plugin is reviewed source shipped in the normal Agora frontend build, optionally as an application-owned lazy-loaded chunk. The Registry module key maps through a build-generated allowlist. No remote module URL, arbitrary uploaded JavaScript, iframe, `eval` or dynamic function construction is accepted from a saved Widget or Library item. Private visibility changes discovery/authorization, not the code review or release requirements. The implemented Library must let users create private configurations of approved components within their existing permissions; a new executable component still follows D1.

| Host interface | Allowed behavior |
|---|---|
| Mount | Receive an instance-scoped container, validated configuration, theme/accessibility context, current authorized data and a disposer registration hook. |
| Data/config update | Receive immutable snapshots and a request identity from the host. A supported query-change request is validated and resolved through §4; the plugin cannot choose arbitrary endpoints or supply tenant/user authority. |
| Interaction | Emit/consume only declared typed Workspace interactions. Host filters by instance, sync group and Registry capabilities. |
| Resize/theme | React to host-provided size/theme notifications; no polling loop per Widget. |
| Cleanup | Abort instance-owned work, unregister listeners/observers, release renderer resources and remove transient state on unmount, replacement, logout or revocation. |
| Error/report | Host catches supported render/event/async failures, shows a local unavailable state and records bounded product-safe diagnostics. It does not leak internal service identities or silently fabricate data. |

Lifecycle: `resolving → mounting → ready → updating → ready`, with `error` and `unavailable` exits; every exit/replacement proceeds through idempotent disposal. Host wrappers guard callbacks and rejected promises as well as render errors. Repeated failures quarantine that instance until explicit retry or a compatible version is selected; they must not trigger an unbounded remount loop. Query cancellation and request identity prevent old completions from repainting a newer instance.

The Registry release pins the plugin artifact and host API compatibility; the installed Library version records those exact identities. A release manifest/digest mismatch, missing module, incompatible host API or revoked release stops mounting and returns a compatibility/revocation state. A deprecated release may remain pinned for an existing authorized instance while migration is offered; a security-revoked release cannot continue merely because it was pinned. Revalidate on workspace open and refresh, and apply existing application invalidation on revocation: cancel in-flight work, dispose affected instances and block subsequent source reads/mounts according to the existing owner policy. No new per-plugin polling scheduler.

Reviewed plugins run in the application's browser trust domain. Host interfaces, code review, module allowlists, static checks and CSP reduce exposed behavior; they do **not** provide a security sandbox for hostile same-origin JavaScript. A promise timeout cannot interrupt an infinite synchronous loop. Therefore this release supports reviewed modules only and must not advertise arbitrary third-party code isolation. If that execution model is ever requested, it needs a separate architecture decision; it is not a prerequisite for the approved reviewed Plugin Runtime.

### 8.5 Resource and compatibility budgets

These are initial design limits and acceptance targets, not measured production results. Existing stricter source/Registry limits always win.

| Resource | Bound and cleanup |
|---|---|
| Data | Proposed Vega/plugin admission maximum: 10,000 result rows, with stricter source limits taking precedence. Existing WidgetSpec and Trading Room schemas cap an explicit `query.limit` at 10,000; that does not establish a universal returned-row bound when no limit is supplied. Preserve A3's default 10,000 series points and 200 table rows, and its 500-node graph bound, according to the relevant view. Reuse one authorized data snapshot across a composition; do not multiply source queries by its leaf count. |
| Composition | Maximum 8 leaf views and depth 4 per ChartSpec composition; validation rejects larger requests before compilation. |
| Runtime configuration | Maximum 128 KiB serialized canonical Widget configuration before data injection; Library export limits are separately governed in document 06. |
| Work in flight | One active data request and one scheduled render update per Widget; newer changes cancel/supersede older work. Coalesce resize/selection work to animation frames; emit no more than 10 re-querying selection updates per second per sync group. |
| Transient state | Keep only current and, while replacing, one previous instance snapshot. Release old references on completion/disposal and clear user-bound data on logout. Do not introduce persistent browser copies of market/private result rows. |
| Performance evidence | On the implementation's declared reference browser/device, record first render and interaction percentiles for the accepted 10,000-row workload, including a four-leaf composition. Initial targets: p95 first render ≤1 second and p95 local interaction update ≤200 ms, measured separately from network latency. Failures require bounded simplification or implementation repair, not removal from scope. |
| Packaging | Record incremental compressed bytes and module count per frontend release in existing OSS/build evidence. Lazy-load application-owned Vega/plugin chunks. Keep modules/schema readers for every supported installed non-revoked pin in the current shipped release manifest/build, or in application-owned release assets protected by those installation references. Deployment rollback retention is an additional minimum, not permission to delete a supported installed dependency. Retire a version only through the declared compatibility/deprecation process and an explicit migration or unavailable state; cap retained artifacts under the existing release/storage owner before accepting further versions. No separate artifact downloader/cache. |
| Diagnostics | Reuse existing application telemetry sampling/retention. Do not introduce a new emitter or persistent writer without cadence, maximum event size/count, daily growth, cap, cleanup and storage-manifest entry under repository policy. Library metadata writer budgets are specified in document 06. |

The limits bound admitted inputs and queued work. They do not imply that browser memory or synchronous CPU can be hard-preempted. Acceptance includes repeat mount/unmount, request cancellation, listener cleanup and a failing plugin while neighboring Widgets remain usable.

## 9. Workspace interaction

Cross-widget synchronization is a required part of the accepted linked-view use case and belongs to the existing Agora Workspace runtime. Reuse canonical ChartSpec interactions and a small local typed bridge; do not create a backend event service or general event bus.

The conceptual module interface below is translated to the generated canonical contract when §8.1 ships:

~~~ts
type WorkspaceInteraction =
  | { type: "selection.changed"; sourceWidgetId: string; groupId: string; revision: number; selection: { instrument?: string; start?: string; end?: string; keys?: string[] } }
  | { type: "selection.cleared"; sourceWidgetId: string; groupId: string; revision: number };
~~~

Events stay inside a workspace and declared sync group. Receivers declare accepted fields and behavior: local highlight, local filter or governed re-query. Validate payload sizes and fields against the Registry and the receiving source contract. Unchanged or received events are not re-emitted; `(sourceWidgetId, groupId, revision)` rejects repeats and late updates. A received event cannot trigger an order, privileged tool, research execution or undeclared source read. Query identity and cancellation discard stale responses. Keyboard interaction and clear-selection controls provide an accessible path to the same state.

## 10. Widget and Workspace Template Library

Library delivery is required: private collection, save/search, install/reuse, share/import and version pinning for Widgets and Workspace Templates. The complete ownership model, operations, access rules, lifecycle, writer budgets and acceptance are in [document 06](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md). That document is the Library contract authority within this pack; do not create a competing model here.

Runtime integration must preserve these invariants:

- A Library listing references canonical A3 definitions and existing immutable Widget/Workspace revisions. Library metadata is not a second renderer or calculation registry.
- Installing or importing validates exact dependency pins and creates an explicit recipient-bound proposal/instance through the existing preview/apply/revision flow. Shared configuration transfers no private rows, credentials or source entitlements.
- The pin tuple includes Widget type, Registry version/checksum and, for a plugin, exact plugin version, artifact digest and host API compatibility. Vega package/compiler identities belong to the associated release manifest.
- Presentation revisions and Factor Rule revisions are independent. A layout/color change cannot mutate calculation meaning; a changed rule creates a new rule revision/digest. Historical artifacts retain their original identities.
- A user chooses compatible upgrades after preview. Rollback restores an authorized compatible revision; revoked dependencies remain blocked. Missing permissions and unsupported versions produce explicit product-safe states.
- Sharing visibility, executable release eligibility and data authorization are separate checks. Unlisting stops discovery/new installs according to document 06; security revocation stops execution of an affected release.

Commercial marketplace payments, commissions and billing subscriptions remain deferred. Non-commercial sharing, import and reuse do not depend on those facilities and are not deferred.

## 11. OSS and dependency ownership

ECharts/Recharts remain Agora renderers and Custom Series reuses ECharts. Vega-Lite, Vega and its CSP-compatible interpreter are required frontend dependencies for the approved adapter, with versions selected and pinned as a tested set during implementation. vectorbt/statsmodels/QuantLib/Qlib remain Pantheon worker dependencies; Python research libraries are not browser renderers. Agora npm dependencies belong to execute-plans/frontend maintainers. Existing OSS-A evidence does not prove frontend npm-lock coverage; extend its existing inventory handoff to cover the new renderer/plugin supply chain, not a second scheduler. Distinguish an upstream release candidate from an adopted, tested lockfile version.

## 12. Acceptance scenarios

1. Existing Widget recipes render through their current Registry and ChartSpecRenderer paths, or enter an explicit unsupported-version state on an intentionally incompatible consumer.
2. Active WidgetSpec source/query resolves through the application resolver to an existing BFF owner. Every active entry has a mapping or explicit unavailable/inactive state.
3. Frontend, backend and OpenClaw consumers declare the same Registry version/checksum and generated schema release; a drift fixture fails validation.
4. At least two strategy-lens proposals use the same view_factory and existing preview/apply/revision/version lifecycle.
5. Supported indicator authoring compiles to canonical Factor Rule; chart series preserves timestamp, frequency, unit, warm-up, null and lineage semantics and matches evaluator values on frozen overlapping samples.
6. Normal chart refresh invokes no OpenClaw/MCP/Persona OODA and creates no Research Run/StrategyArtifact. Formal research retains its governed path.
7. A layered price/flow view and a faceted view render through Vega-Lite with point/interval selection, accessible clear action, data update and resize under CSP without `unsafe-eval`.
8. Raw URLs, executable expressions/callbacks, unsupported fields, excessive composition and fabricated authority fail validation before render. A private source remains inaccessible after sharing its configuration.
9. One reviewed plugin completes mount/update/resize/theme/interaction/dispose; missing artifact, digest mismatch, host API mismatch, thrown callback, rejected promise and revoked release yield local explicit failure states.
10. Repeat mount/unmount and replacement leaves no accumulating subscriptions, requests, data snapshots or active Vega Views; cross-widget updates do not loop and stale responses do not overwrite newer data.
11. The Library journeys and concurrency, permission, version-pin, revocation and bounded-writer cases in document 06 pass for both Widget and Workspace Template assets.
12. Upgrade preview, apply and rollback preserve old recipe versions and require compatible non-revoked runtime dependencies. No silent renderer or calculation substitution occurs.
13. Measure the defined resource/performance workload and incremental dependency footprint. Record evidence against exact frontend/backend/release identities; documentation or source presence alone is not hosted acceptance.
14. Trader-facing UI, tools and errors use Agora vocabulary and reveal no Pantheon, MCP, worker or internal endpoint identities.

## 13. Non-goals

This design change modifies documents only. Implementation must not create a second Widget Catalog/WidgetDataBinding authority, Workspace Compiler service, Indicator DSL/evaluator, generic Capability Manager, Persona runtime, chart Research Worker or general event service. It does not change broker/order/capital execution authority. Arbitrary unreviewed plugin execution and commercial payments/commissions/billing subscriptions are outside this approved release. Vega-Lite, the reviewed Plugin Runtime and non-commercial Library functionality are required scope.
