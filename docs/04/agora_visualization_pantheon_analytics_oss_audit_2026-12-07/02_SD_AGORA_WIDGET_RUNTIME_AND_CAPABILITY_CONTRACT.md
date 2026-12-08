# SD — Agora Widget Runtime, Data Resolution and Factor-Series Integration

- Revision: 2.3 — corrected persistence, Factor semantics, data identity and executable delivery dependencies
- Date: 2026-12-08
- Parent: SA v2.3; [scope decision and Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md); [correction decisions](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md)
- Current correction baselines: Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`; execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`. Original audit baselines remain historical evidence in document 05.
- Status: target contract for extending existing components; the three approved product capabilities are required scope. This document does not claim they are implemented or deployed.

**Readiness:** this revision corrects decisions that allowed source/query omission, timestamp tail alignment, invalid numeric zeros and Library coupling to the legacy global JSONB store. Those earlier directions are withdrawn in the relevant sections below. The [Data/Factor contract](./SD_FREEZE_DATA_FACTOR.md), schema and Library freezes must agree before their dependent PRs integrate. Section 14 retains concrete closure evidence; [document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) uses ordinary worker PRs and TaskStore `depends_on` for thin wiring PRs. A source implementation or merged freeze with unresolved prerequisites does not establish integrated or hosted acceptance.

The five coordinated contract documents are [Schema/Registry](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor](./SD_FREEZE_DATA_FACTOR.md), [Library Persistence](./SD_FREEZE_LIBRARY_PERSISTENCE.md), [Vega-Lite](./SD_FREEZE_VEGA_LITE.md) and [Plugin Runtime](./SD_FREEZE_PLUGIN_RUNTIME.md). The two renderer/host freezes added by PR #8587 are retained with corrected version, build-integrity, resource and dependency rules. They do not override the canonical data/query/calculation or Library transaction contracts.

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
- Each business operation has one authoritative implementation and current writer. Manual, Servant and Library callers converge on the applicable existing operation; different product operations may have different endpoints.
- A domain owner is not one class, file or physical database row. Library metadata uses a normalized PostgreSQL repository and migrations in the same BFF deployment and `agora` schema, collaborating through `WorkspaceRevisionPort` and a shared unit of work. It must not grow the global Trading Room JSONB row or duplicate Workspace mutation semantics.
- D1 is a design/governance authority, not evidence of an implemented proposal/release/allowlist/revocation pipeline. Its missing implementation is explicit WP-7 work.
- Consolidation includes removal of the implementation and registrations that the feature supersedes. The relevant work package cannot close with an active old path, independent fallback or unowned cleanup promise; see §14 and Roadmap §4.

## 2. Existing components and extension points

| Existing component | Current responsibility | Extension point |
|---|---|---|
| A3 canonical Widget Registry | Widget identity, supported chart/data/interaction metadata | Versioned release/checksum and generated/pinned consumer projections |
| Pantheon WidgetSpec v2 | Widget instance source/query/chart/interactions/version | Publish the versioned successor contract in §8 without reinterpreting existing saved records |
| Agora frontend registry.ts | Frontend renderer/Widget projection | Consume/pin canonical Registry release |
| Agora ChartSpecRenderer.tsx | Render ChartSpec with existing renderers | Add the required Vega-Lite adapter and canonical composition support |
| Agora WorkspaceGridEditor.tsx and current resolver | Workspace layout/rendering; a resolver now exists but carries widget type/strategy/cutoff only | Complete source/query identity and caller migration; verify earlier switch deletion at the execution base |
| Pantheon Agora BFF / owner adapters | Product-facing API and domain owner routing | Add only missing typed read operation to existing owner |
| OpenClaw workspace skill | Generate/validate Workspace Proposal | Generalize existing view_factory/templates |
| Pantheon Factor Rule parser/evaluator | Canonical AST and existing numeric implementations | Correct and version timestamp/null/PIT semantics in this owner; add bounded process execution before chart activation |
| Research / StrategyArtifact | Formal research execution and lineage | Continue existing conversion/artifact path |
| D1 design and Agora Workspace runtime | Required review/release policy and existing workspace host; pipeline implementation is not established by the D1 document | Implement missing proposal/review evidence, CI checks, allowlist generation, release/revocation lifecycle and host interfaces in §8 |
| Existing Workspace / Widget / Revision domain ownership | Persisted user configuration and revisions | Separate normalized Library repository/service modules within the same BFF; use the Workspace revision port and shared transaction, not the legacy global JSONB row |

## 3. Canonical object mapping

| Product concept | Canonical representation | Rule |
|---|---|---|
| Widget type | A3 Registry entry / immutable type ID | One canonical definition |
| Widget instance | Existing WidgetSpec v2 / workspace instance | Reuse schema and version behavior |
| Data source | Existing data_source_id | Resolve through existing source/owner contract |
| Data query | Existing query | Typed and validated; no second query language |
| Chart description | Versioned canonical ChartSpec | Typed composition extensions compile to Vega-Lite; raw Vega specifications are not a second persisted domain grammar |
| Layout | Existing DashboardRecipe / Trading Room workspace schema | Agora-owned |
| Renderer selection | A3 Registry renderer/mode and its frontend projection | The initial modes were builtin/chart_spec; current schemas already describe Vega/plugin routing, whose corrected release and implementation gates are in §8 |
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

The original audit found byte-identical snapshots without proving automatic generation. At the current pinned FE source, `contract-drift-check.mjs` reads the canonical release manifest, copies/checks Registry release bytes and produces `types.ts` / `contract-snapshot.json`. Preserve that implemented pipeline. Remaining work is the common successor bundle, new supported contract/Registry versions, and parity across every current consumer; remove the temporary supplemental schema list only after bundle coverage is complete. Do not recreate Registry projection generation as a second job.

This is a release discipline, not a new Registry service.

## 4. Agora Widget data resolution

### 4.1 Current gap

The original audit found `getWidgetData(widget.widgetType, workspaceEvents)`. At the correction baseline, `WidgetDataResolver.ts` and `useWidgetData.ts` exist, but their request contains only widget type, strategy and cutoff. The BFF `WidgetDataQueryRequest` likewise accepts `widget_type` plus `params`, and dispatches by widget type. This does not consume a WidgetSpec's chosen `data_source_id` and full `query`; the old Freeze D1 choice is closed by §4.2 rather than left to individual implementers. Existing source and cache shapes are verified in the [frontend resolver](https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/WidgetDataResolver.ts) and [BFF models](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/models.py).

### 4.2 Target implementation

Converge data resolution inside the existing Agora frontend/application package. `WidgetDataResolver` names this responsibility, not a requirement to create another class, wrapper, hook or service. First locate and extend an existing resolver/client hook that can own it; add only the missing in-process module if no such seam exists. Keep the existing product BFF query owner authoritative.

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

The existing `POST /bff/agora/trading-data/query` receives a versioned v2 request with `request_version: "2.0"`, `data_source_id`, a closed source-specific `query`, and Registry identity. `widget_type` is capability/renderer cross-check context, not the selected data source. The authenticated server context determines tenant/user authority; recipes cannot override it. The BFF validates the Widget/Registry source allowlist, source entitlement and typed query before dispatching the same owner command. Sending a source identifier that is ignored or validating it only in the browser fails acceptance.

The existing v1 wire shape is read by a bounded compatibility parser on that same route. It translates only inventoried, unambiguous widget-to-source mappings into the same canonical command. Multiple possible sources or unsupported parameters are rejected, not guessed. New writers use v2; no second data service or independent v1 execution/fallback path is retained. Generate BE/FE contracts together. Cache/request identity includes authenticated tenant/user, entitlement revision, Registry checksum, source ID, normalized complete query, cutoff and exact rule/dataset/evaluator/dependency versions. A widget type or strategy ID alone cannot distinguish requests.

### 4.3 Canonical resolver boundary

The source already exposes `WidgetDataResolver`, `WidgetDataRequest`, `WidgetDataScope`, `WidgetDataResult` and `useWidgetData`. Extend that path; do not introduce a parallel resolver or hand-maintained transport model. The exact v2 wire fields and generated target types are fixed in [Data/Factor Freeze §2](./SD_FREEZE_DATA_FACTOR.md#2-versioned-sourcequery-contract-d1-closed). The owning schema PR generates `WidgetDataQueryRequestV2` and the source-specific query variants once for BE/FE consumers.

Preserve the existing frontend state vocabulary `ok | empty | stale | denied | unavailable | loading`, with the response mapping in that freeze. A private source denial clears prior rows and cache entries; a missing adapter/provider is unavailable. A verified reachable source with zero rows is empty. Requests carry an AbortSignal and full canonical query identity so cancelled or superseded completions cannot update the view.

### 4.4 Owner mapping and migration

Every active Registry entry must declare an authorized source/query mapping to the existing trading-data owner, or an explicit unavailable/inactive state. The original audit's 4 mapped / 38 unmapped entries describes its source snapshot, not measured hosted data coverage. The correction baseline registers eight adapters, including the unwired Factor adapter; registration alone does not establish working providers, entitlements, field shapes or live data.

The frontend correction baseline has already removed `WorkspaceGridEditor.tsx:getWidgetData` and consolidated ChartSpec types through the generated canonical definition. Do not recreate that work or claim these source changes establish complete data integration. Recheck their absence at each dependent PR base. Remaining work is to preserve the actual WidgetSpec source and full query, implement the versioned BFF command, validate real provider field mapping and retain explicit failure states. Missing confidence/EV stays null; a legitimate numerical zero stays zero. No resolver error may reactivate the deleted switch or fabricated defaults.

## 5. Chart-ready Factor Rule series

### 5.1 Canonical calculation language

Pantheon services/registry/factor_rule.py defines factor_rule_v1 and operator semantics. The UI may present a trader-friendly editor, but saved calculation definitions compile to this AST. No second Indicator DSL/evaluator.

The UI compiler must emit only supported operators/node forms, preserve arity/window/reference semantics, reject unsupported expressions precisely, round-trip canonical AST where possible, and pin the AST digest/revision.

A missing operator is a gap for the existing Factor Rule owner, not a frontend-only extension.

### 5.2 Current implementation and unresolved correctness

At the correction baseline, `services/registry/factor_rule.py:evaluate_factor_series` and `trading_data/factor_series.py:FactorSeriesWidgetAdapter` exist. The default `TradingDataService` registers that adapter with no rule/dataset providers, so it returns unavailable. Registration is not live provider wiring. With providers supplied, the synchronous route/service/adapter call chain executes the pure-Python evaluator in the request path. Point/window/depth bounds exist, but weighted CPU admission, a bounded process executor and enforceable execution deadlines are not established. A synchronous FastAPI handler is not evidence of direct event-loop blocking; CPU/GIL contention and request-worker exhaustion remain risks to verify before activation.

The [canonical evaluator](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/registry/factor_rule.py) currently aligns unequal arrays by tail index and returns zero for several undefined denominator/variance cases. The [adapter](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/factor_series.py) checks the shared timestamp list against a query cutoff but delegates feature PIT filtering to a provider protocol without proving the required availability/lag metadata. Its provider inputs, field validity and time axis must be closed before chart execution is considered ready. The old Data Freeze's tail-alignment and invalid-zero requirements are withdrawn, not accepted as parity targets.

### 5.3 Versioned series result and numeric semantics

The canonical AST remains `factor_rule_v1`. New chart execution requires the proposed canonical `evaluator_semantics_version: "factor_rule_eval.v2"`; this version identifies numeric, alignment, validity and PIT behavior, not a second grammar or evaluator authority. It is a target contract to implement, not a claim that current code accepts that field. The [Data/Factor freeze](./SD_FREEZE_DATA_FACTOR.md) defines the exact snake_case request/result fields and cases; schema/generated clients must consume that single contract.

The result carries exact rule reference/version/digest, evaluator semantics version, dataset reference/version, calendar/PIT-policy identity, instrument/frequency/unit/adjustment, requested window, `as_of`, `warmup_count`, `missing_value_policy: "null"`, and `points[{timestamp, value, validity_reason}]`. A finite valid number has `validity_reason: null`; a null value carries a closed reason such as missing input, insufficient history, not-yet-available input, zero denominator, zero variance or non-finite arithmetic. Unknown reasons/versions fail validation.

Binding semantics:

1. **Timestamp identity:** normalize each feature to the source owner's governed calendar/session axis before combining it. Join by canonical timestamp, never array length or tail position. Reject duplicate or non-monotonic timestamps and incompatible calendars/frequencies. Preserve missing bars as explicit gaps; do not shift subsequent values into an earlier date.
2. **PIT:** each input preserves event time, available time and the governed `FeatureDefinition` lag. For historical PIT points, eligibility is determined at that point's decision time and the request cutoff; a later publication cannot enter an earlier bar simply because it is available at the query's final cutoff. Snapshot/as-of data must declare that different policy and cannot claim historical PIT. Until the provider supplies and the owner validates these identities, return an explicit unavailable state.
3. **Invalid arithmetic:** undefined near-zero division/ratio/percent change, zero-variance normalization/correlation and non-finite arithmetic produce null with the corresponding validity reason. Legitimate zero results remain zero. The epsilon/units policy is versioned by the Factor owner. Do not fix this in a BFF by replacing every numeric zero with null.
4. **Warm-up versus invalidity:** `warmup_count` counts leading insufficient-history positions under the selected rule, not every leading invalid result. Missing data and undefined arithmetic remain separately classified. An all-null arithmetic result is not mislabeled insufficient history. No JSON NaN/Infinity is emitted; nullable input is normalized or rejected with a typed error, never an uncaught `float(None)` failure.
5. **One semantic authority:** implement these rules in the canonical owner and validate all affected consumers. Parity means equal results under the same evaluator semantics version and aligned governed inputs. Agreement with a known legacy defect is not acceptance.
6. **Historical compatibility:** old unversioned records are not assumed to carry a verified v1 pin. Inventory their source/build provenance, label legacy behavior explicitly, and plan the existing-owner migration. Preserve historical research/paper evidence; a semantics change cannot silently recompute an unchanged strategy or artifact with different meaning. Any reevaluation records the new execution identity and follows existing governance.

### 5.4 Bounded execution and cache

The required execution adapter is a **new bounded process-execution implementation within the existing calculation owner**, not an already available capability or a separate research service. Reuse an appropriate owner executor if source inspection proves one exists; the inspected BFF management-read thread pool is not a Factor CPU executor. Threads or a cancelled Future alone do not establish a bound on running pure-Python work.

Admission occurs before expensive evaluation and covers serialized AST/input bytes, total AST nodes and operator count, depth, returned and warm-up points, source count, windows and weighted operator cost. The current 5,000-result-point/504-window/depth-12 limits are ceilings, not a promise to accept every tree at every ceiling. Cost uses the sum over nodes and their operator complexity, including sort-based and multi-pass operators; depth alone is insufficient. For one 504-bar rolling node and 5,000 output bars with 503 warm-up bars, each full scan visits `5,000 × 504 = 2,520,000` elements; validation, summation and variance may make separate scans. This is an operation-count illustration, not a measured latency or demonstrated hosted DoS.

The owner release configuration must declare finite nonzero worker, queue, per-tenant/user admission and execution-budget limits, together with total capacity across all BFF/owner processes and replicas. Unlimited queues, unlimited retries and unaccounted per-process pools are prohibited. The implementing PR supplies its exact calibrated values and reference workload in the existing runtime/storage manifest before activation; initial input ceilings do not replace that evidence. Reject over-budget work before enqueueing, return a bounded busy response on full admission, expire queued work, and discard cancelled/stale results.

Running work has a real completion/termination budget. A response timeout must not release admission tokens while its process continues consuming CPU indefinitely. Specify cooperative cancellation at bounded evaluation checkpoints and a tested process termination/replacement policy for overrun, including cleanup and finite restart rate. Keep admission charged until the process has exited or the bounded operation has stopped. Chart requests create no Research Run, StrategyArtifact or persistent job fleet.

A bounded result cache is optional optimization. Its identity includes authenticated tenant/user and entitlement revision, canonical source/query/window/cutoff, rule/dataset/calendar/PIT/evaluator versions and relevant release pins. Define byte/count/TTL bounds, hit reauthorization, eviction and access-loss clearing. Never persist private result rows in the browser, share another user's entry or count cache hits as evidence that cold-request CPU is safe. Provider query limits, cold/warm execution, queue saturation, cancellation and adjacent ordinary BFF reads require measured tests.

### 5.5 Formal research remains separate

Promotion into formal research reuses existing StrategySpec / StrategyArtifact conversion and freezes dataset, rule AST/digest, evaluator semantics identity, parameters, calendar/PIT and cost assumptions. Research artifacts remain subject to existing governance. Do not turn each chart refresh into a research job or silently alter historical research/paper numerical semantics while fixing the chart path.

## 6. Workspace Proposal Generator

The existing OpenClaw skill at integrations/openclaw/skills/agora/trading_room_workspace/skill.py is a proposal/validator with a view_factory seam. It is not a general-purpose compiler and should not become a new service.

Extend it by:

1. Preserving proposal schema, validation and persistence/API integration.
2. Extracting Winner Branch-specific views behind strategy-lens/template factory.
3. Adding other strategy templates by configuration, not duplicate proposal lifecycle.
4. Validating generated Widgets against the same canonical Registry release/checksum.
5. Returning a proposal for trader preview/edit/apply, not mutating active workspace directly.
6. Using existing Revision / Version / Rollback after explicit apply.

No new Workspace Compiler service, parallel recipe/proposal store or independently implemented apply/version lifecycle. A genuinely missing operation may be added to the existing owner's versioned contract and client; it must reuse the same validation and persistence operations. Product terms `preview` and `apply` already map to proposal create/get and accept in document 07; their wording does not justify new parallel `/preview` or `/apply` implementations.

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

### 8.1 Existing implementation and corrected target release

The original audit inspected WidgetSpec `2.0`, ChartSpec `1.0` and Registry `widget_registry.v1`. The correction baseline already contains WidgetSpec `2.1`, ChartSpec `2.0`, Registry `widget_registry.v2` and generated type consolidation; those source artifacts are not hypothetical missing work. However, WidgetSpec `2.1` hard-references ChartSpec `2.0`, whose interaction shape introduced `args`. Do not alter those published identities in place or describe source availability as completed cross-repository activation.

The corrected new-write contract is **WidgetSpec `2.2` + ChartSpec `2.1`**, with the canonical interaction field **`params`**. Retain bounded versioned readers for the existing supported formats, including `args` only when reading ChartSpec `2.0`; unknown versions and mixed field names fail validation. The current immutable Registry v2 may remain unchanged where its content remains valid. Adding a plugin or changing capabilities requires an explicit reviewed Registry successor release, not an in-place rewrite. Registry checksum is `sha256:` plus 64 lowercase hex digits over the exact canonical Registry file bytes. [Schema/Registry Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md) is the sole schema, version and bundle publication authority.

| Target extension | Required contract |
|---|---|
| Registry renderer routing | Retain the single dispatcher and existing `builtin` / `chart_spec` / reviewed `plugin` routing. Registry metadata determines eligibility; saved configuration cannot grant another renderer or source. |
| ChartSpec composition | ChartSpec `2.1` preserves the supported composition semantics introduced in `2.0`: closed `layer`, `facet` and `concat`, unique node IDs, allowlisted fields and bounded depth/leaf count. It corrects interaction naming to `params`; it does not admit raw Vega or callbacks. |
| Selection | Generate typed selection projection, resolve policy and group binding from the canonical schema. Map to `cross_highlight` / `filter_workspace`, preserving existing product actions and approved point/interval fields. |
| Plugin descriptor | A Registry-owned immutable descriptor pins `widget_type`, exact `plugin_version`, `artifact_digest`, `host_api_version`, configuration schema and permitted data/interaction capabilities. A module key resolves only to a reviewed module in the shipped release. |
| Widget instance | The `2.2` variant references ChartSpec `2.1`, preserves typed plugin configuration/dependency pins and requires the correct discriminated branch. No dummy chart for a plugin and no open metadata bag bypass. |
| Workspace wire projection | Generate Trading Room widget/proposal/revision projections and consumers from the same release. Preserve explicit canonical-to-wire field mapping, including camelCase where required; validate all pins and reject mixed versions. |

Compose only an already-resolved governed result. A price/flow view requires the source owner to authorize and normalize both field sets; no renderer joins undeclared extra sources or evaluates business indicators.

Rollout follows the single Schema Freeze manifest: the `bundle_index.v1_15` candidate extends the actual `v1_14` baseline and includes both existing schema families and the new contracts through one owner. Do not create a second hardcoded file list or publish a partial competing bundle.

1. Publish the successor schemas, generated types and bounded compatibility fixtures, preserving the immutable older schemas.
2. Ship compatible readers/validators and renderer/host modules in Pantheon, Agora and OpenClaw, recording exact consumer SHAs and build identities.
3. Enable new writes only after participating consumers accept the release; existing records retain their saved version until explicit preview/migration creates a new revision.
4. Preserve compatible non-revoked runtime dependencies for rollback. Missing schema/module/checksum yields an explicit compatibility state, never a silent renderer or calculation substitution.

These are activation dependencies for required scope. Data/provider wiring, correct numerical semantics and normalized Library persistence precede activation of their dependent journeys; renderer and host modules may be developed in parallel against the frozen boundaries.

### 8.2 Renderer routing and consolidation

| View requirement | Agora path | Required acceptance example |
|---|---|---|
| Standard chart or new supported view | ECharts is the default; retain the existing builtin path for its appropriate non-chart views | Equivalent data, interactions, theme and accessible behavior for existing recipes |
| Existing Recharts recipe | Bounded compatibility reader/renderer while inventoried recipes and consumers migrate to ECharts or the declared specialized view | Explicit migration parity, rollback compatibility and removal of the superseded Agora dispatch branch |
| Custom visual primitive | ECharts Custom Series in the existing renderer | A reviewed primitive respects canonical schema and resource limits |
| Declarative layered or multi-view analytical composition | Required specialized Vega-Lite adapter inside ChartSpecRenderer | A price/flow layered view and a faceted view with a shared selection |
| Custom component behavior or controls | Required Plugin Runtime as a component host, reusing the same ECharts/Vega adapters for charts | One reviewed component mounts, updates, interacts, disposes and rolls back without its own data or chart engine |

Do not add new Recharts implementations or plan four permanent chart engines. Its Agora retirement is an explicit migration task with caller/recipe evidence and a bounded compatibility deadline in the retirement ledger. Deleting the package requires a repository-wide import/dependency check: non-Agora consumers still exist at the correction baseline and must be migrated before removing their shared dependency. The Plugin Runtime is a reviewed component host, not a fourth chart engine. Workspace owns layout/cross-widget state; each renderer owns its view internals. Specialized Vega and component-host work remains required scope, with activation depending on real data and the applicable correctness/storage contracts.

### 8.3 Vega compilation, data and lifecycle

The adapter validates canonical ChartSpec against the pinned Registry, compiles the supported subset to Vega-Lite, compiles that to Vega, and constructs the Vega View. Persist canonical ChartSpec and immutable dependency identities; the generated Vega form is a disposable build/runtime result. Pin the compatible `vega-lite`, `vega` and `vega-interpreter` versions in the frontend lockfile and release manifest. Never infer compatibility from matching package major numbers alone.

The allowed subset includes declared marks/encodings, bounded layer/facet/concat, approved presentation transforms and typed point/interval selections. Business indicators still come from Factor Rule; renderer expressions cannot become a second financial calculation engine. Reject unknown fields, unbounded composition, user-supplied expression strings, raw event selectors, executable formatters, HTML, external data/image URLs and outbound links. The compiler may generate the expressions needed for approved presentation features; these generated expressions still require a controlled execution path.

The host injects the authorized resolver result into a named dataset. Vega receives no source credentials, arbitrary URL or independent fetch capability. Provide a deny-remote loader when constructing the View, before any data request could occur; changing the loader afterward is too late for initial loads. Render tooltip values as text. Set locale/time handling from source and workspace contracts, not implicit browser defaults. Use the View update API for data/size changes and finalize the View on replacement or unmount. These lifecycle and loader requirements follow the official [Vega View API](https://vega.github.io/vega/docs/api/view/).

Vega's default expression execution generates JavaScript functions. Keep CSP without `unsafe-eval`: parse compiled Vega with AST output enabled and construct the View with the official `vega-interpreter` expression evaluator. The official interpreter documentation describes this option and its potential performance cost; benchmark the selected version and actual views under the shipped CSP instead of relaxing CSP. [Official expression interpreter documentation](https://vega.github.io/vega/usage/interpreter/).

Selection definitions expose only approved point/interval projection and `global` / `union` / `intersect` resolution. The adapter translates between Vega selection signals and the typed Workspace interaction below. Do not persist arbitrary event-stream or expression text provided by an author. Supported projections must respect the documented restrictions for aggregate, interval and binned fields. [Official Vega-Lite selection documentation](https://vega.github.io/vega-lite/docs/selection.html).

### 8.4 Reviewed plugin release and runtime

The [D1 design](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md) defines governance intent; its short design document is not an implemented review/release pipeline. WP-7 must implement and verify the missing proposal/review metadata, auditable UX/data/security review evidence, CI contract/security gates, build-generated module allowlist, immutable release manifest/artifact digests, controlled activation, revocation/invalidation and bounded lifecycle operations. Allocate those as real work and dependencies in document 08; citing D1 cannot satisfy them.

Use the existing repository PR/CI/review and BFF/frontend release ownership to implement those steps. Do not create a parallel approval system or revocation microservice. The D1 development sandbox is not browser runtime isolation. Both the delivery controls and the runtime interfaces below are required before plugin activation.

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

The Registry release pins the plugin artifact and host API compatibility; the installed Library version records those exact identities. A release manifest/digest mismatch, missing module, incompatible host API or revoked release stops mounting and returns a compatibility/revocation state. A deprecated release may remain pinned for an existing authorized instance while migration is offered; a security-revoked release cannot continue merely because it was pinned. Revalidate on workspace open and refresh; implement the missing governed revocation-to-host invalidation path under the existing owner: cancel in-flight work, dispose affected instances and block subsequent source reads/mounts according to the existing owner policy. No new per-plugin polling scheduler.

Reviewed plugins run in the application's browser trust domain. Host interfaces, code review, module allowlists, static checks and CSP reduce exposed behavior; they do **not** provide a security sandbox for hostile same-origin JavaScript. A promise timeout cannot interrupt an infinite synchronous loop. Therefore this release supports reviewed modules only and must not advertise arbitrary third-party code isolation. If that execution model is ever requested, it needs a separate architecture decision; it is not a prerequisite for the approved reviewed Plugin Runtime.

### 8.5 Resource and compatibility budgets

These are initial design limits and acceptance targets, not measured production results. Existing stricter source/Registry limits always win.

| Resource | Bound and cleanup |
|---|---|
| Data | Proposed Vega/plugin admission maximum: 10,000 result rows, with stricter source limits taking precedence. Existing WidgetSpec and Trading Room schemas cap an explicit `query.limit` at 10,000; that does not establish a universal returned-row bound when no limit is supplied. Preserve A3's default 10,000 series points and 200 table rows, and its 500-node graph bound, according to the relevant view. Reuse one authorized data snapshot across a composition; do not multiply source queries by its leaf count. |
| Composition | Maximum 8 leaf views and depth 4 per ChartSpec composition; validation rejects larger requests before compilation. Vega additionally applies the [Vega Freeze](./SD_FREEZE_VEGA_LITE.md) bounds of 64 actual facet cells and 80,000 projected data marks before graph construction; these are admission limits, not latency measurements. |
| Runtime configuration | Maximum 128 KiB serialized canonical Widget configuration before data injection; Library export limits are separately governed in document 06. |
| Work in flight | One active data request and one scheduled render update per Widget; newer changes cancel/supersede older work. Coalesce resize/selection work to animation frames; emit no more than 10 re-querying selection updates per second per sync group. |
| Transient state | Keep only current and, while replacing, one previous instance snapshot. Release old references on completion/disposal and clear user-bound data on logout. Do not introduce persistent browser copies of market/private result rows. |
| Performance evidence | On the implementation's declared reference browser/device, record first render and interaction percentiles for the accepted 10,000-row workload, including a four-leaf composition. Initial targets: p95 first render ≤1 second and p95 local interaction update ≤200 ms, measured separately from network latency. Failures require bounded simplification or implementation repair, not removal from scope. |
| Packaging | Record incremental compressed bytes and module count per frontend release in existing OSS/build evidence. The existing 800 KiB management initial-entry budget is not a verified cap for all Agora lazy chunks; report initial entry and added chunks separately and meet the applicable release budget. Lazy-load application-owned Vega/plugin chunks and account for temporarily retained Recharts consumers during migration. Keep modules/schema readers for every supported installed non-revoked pin in the current shipped release manifest/build, or in application-owned release assets protected by those installation references. Deployment rollback retention is an additional minimum, not permission to delete a supported installed dependency. Retire a version only through the declared compatibility/deprecation process and an explicit migration or unavailable state; cap retained artifacts under the existing release/storage owner before accepting further versions. No separate artifact downloader/cache. |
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

- Library metadata/search/version/install records use the normalized same-database repository and migrations defined by the Library Freeze. Its service collaborates through `WorkspaceRevisionPort` and a shared unit of work; neither Library rows nor indexes go into the global JSONB Trading Room row.
- A Library listing references canonical A3 definitions and existing immutable Widget/Workspace revisions. Library metadata is not a second renderer or calculation registry.
- Import validates exact dependency pins and creates a recipient-owned private Library draft only; it does not mutate an active Workspace. A later explicit install/upgrade/rollback/uninstall uses the existing preview/apply/revision flow. Shared configuration transfers no private rows, credentials or source entitlements.
- The pin tuple includes Widget type, Registry version/checksum and, for a plugin, exact plugin version, artifact digest and host API compatibility. Vega package/compiler identities belong to the associated release manifest.
- Presentation revisions and Factor Rule revisions are independent. A layout/color change cannot mutate calculation meaning; a changed rule creates a new rule revision/digest. Historical artifacts retain their original identities.
- A user chooses compatible upgrades after preview. Rollback restores an authorized compatible revision; revoked dependencies remain blocked. Missing permissions and unsupported versions produce explicit product-safe states.
- Sharing visibility, executable release eligibility and data authorization are separate checks. Unlisting stops discovery/new installs according to document 06; security revocation stops execution of an affected release.

Commercial marketplace payments, commissions and billing subscriptions remain deferred. Non-commercial sharing, import and reuse do not depend on those facilities and are not deferred.

## 11. OSS and dependency ownership

ECharts is the standard chart engine and Custom Series reuses it. Recharts is a bounded migration dependency; retire its Agora path after recipe parity and delete the package only after all remaining repository consumers migrate. The Plugin Runtime reuses ECharts/Vega for charts. Vega-Lite, Vega and its CSP-compatible interpreter are required frontend dependencies for the approved adapter, with versions selected and pinned as a tested set during implementation. vectorbt/statsmodels/QuantLib/Qlib remain Pantheon worker dependencies; Python research libraries are not browser renderers. Agora npm dependencies belong to execute-plans/frontend maintainers. Existing OSS-A evidence does not prove frontend npm-lock coverage; extend its existing inventory handoff to cover the new renderer/plugin supply chain, not a second scheduler. Distinguish an upstream release candidate from an adopted, tested lockfile version.

## 12. Acceptance scenarios

1. Existing Widget recipes render through their current Registry and ChartSpecRenderer paths, or enter an explicit unsupported-version state on an intentionally incompatible consumer.
2. Active WidgetSpec source/full typed query reaches the existing route as `request_version: "2.0"` and is authorized by the BFF. Two queries or sources for one widget cannot collide in cache or dispatch. The bounded v1 parser translates only declared unambiguous mappings. Every active entry has a verified provider mapping or explicit unavailable/inactive state; adapter registration is not real-data acceptance.
3. Frontend, backend and OpenClaw consumers declare the same Registry version/checksum and generated schema release; a drift fixture fails validation.
4. At least two strategy-lens proposals use the same view_factory and existing preview/apply/revision/version lifecycle.
5. Supported authoring compiles to the same canonical Factor Rule AST and explicit evaluator semantics version. Timestamp-join/missing-bar, nullable-input, per-bar availability/lag, legitimate-zero, invalid-denominator/variance and warm-up fixtures pass under that version; historical research/paper identities remain reproducible. Bounded process execution passes cold-cost, quota, queue saturation, deadline, queued/running cancellation and neighboring BFF workload checks before providers activate.
6. Normal chart refresh invokes no OpenClaw/MCP/Persona OODA and creates no Research Run/StrategyArtifact. Formal research retains its governed path.
7. A layered price/flow view and a faceted view render through Vega-Lite with point/interval selection, accessible clear action, data update and resize under CSP without `unsafe-eval`.
8. Raw URLs, executable expressions/callbacks, unsupported fields, excessive composition and fabricated authority fail validation before render. A private source remains inaccessible after sharing its configuration.
9. The missing D1-derived CI/allowlist/release/revocation implementation has exact-source evidence. One reviewed plugin completes mount/update/resize/theme/interaction/dispose; missing artifact, digest mismatch, host API mismatch, thrown callback, rejected promise and revoked release yield local explicit failure states.
10. Repeat mount/unmount and replacement leaves no accumulating subscriptions, requests, data snapshots or active Vega Views; cross-widget updates do not loop and stale responses do not overwrite newer data.
11. The Library journeys and concurrency, permission, version-pin, revocation and bounded-writer cases in document 06 pass for both asset types on the normalized PostgreSQL repository. Crash/CAS/idempotency tests prove one shared commit for Library install lock, Workspace revision/version and required outbox metadata; migration cannot leave two writers.
12. Upgrade preview, apply and rollback preserve old recipe versions and require compatible non-revoked runtime dependencies. No silent renderer or calculation substitution occurs.
13. Measure the defined resource/performance workload and incremental dependency footprint. Record evidence against exact frontend/backend/release identities; documentation or source presence alone is not hosted acceptance.
14. Trader-facing UI, tools and errors use Agora vocabulary and reveal no Pantheon, MCP, worker or internal endpoint identities.
15. Every consumed boundary satisfies §14 with concrete schemas, operations, storage and failure semantics. New writes use WidgetSpec `2.2` / ChartSpec `2.1` interaction `params`; old `args` is a versioned `2.0` read conversion only. No placeholder, competing bundle list or unselected transaction alternative remains in a handed-off contract.
16. Manual, Servant, Library install/import and upgrade use the applicable canonical operation; all renderers use the canonical data path. The retirement ledger includes deletion diffs, consumer/registration checks and bounded compatibility evidence. Canonical-path failures cannot reactivate a retired implementation.
17. Parallel contributions follow document 08: independent module PRs depend on the frozen interface PRs; explicit TaskStore `depends_on` then schedules thin wiring PRs that own shared files at their exact merge bases. Workers submit normal PRs with required cross-family review/CI, never untransportable patch requests to a single human integrator. Each slice provides integration evidence; a standalone fixture is insufficient.
18. Recharts retirement has an inventoried consumer/recipe migration, measured bundle impact and deletion evidence. Keep necessary compatibility only within that declared scope; do not remove non-Agora consumers' shared package prematurely.

## 13. Non-goals

This design change modifies documents only. Implementation must not create a second Widget Catalog/WidgetDataBinding authority, Workspace Compiler service, Indicator DSL/evaluator, generic Capability Manager, Persona runtime, chart Research Worker or general event service. It does not change broker/order/capital execution authority. Arbitrary unreviewed plugin execution and commercial payments/commissions/billing subscriptions are outside this approved release. Vega-Lite, the reviewed Plugin Runtime and non-commercial Library functionality are required scope.

## 14. SD completion and canonical operation contract

### 14.1 Meaning of SD completion

The five Freeze documents and this revision fix the corrected boundary choices: source/query v2, versioned Factor semantics, WidgetSpec `2.2` / ChartSpec `2.1`, normalized same-database Library persistence, the supported Vega compiler and reviewed plugin build/host lifecycle. Document 06 defines Library product semantics. These targets do not claim generated artifacts, providers, process execution, migrations or hosted acceptance already exist. A worker must finish the concrete design within the existing WP-0/WP-2/domain packages before implementing the affected boundary. This is engineering completion evidence within the normal repository flow, not another approval service, task fleet or feasibility phase.

Use contract labels **OPEN**, **SPECIFIED** and **VERIFIED** only in the design handoff: OPEN has named unresolved decisions; SPECIFIED fixes all required source/schema/operation/storage choices and executable fixtures; VERIFIED additionally has consumer integration evidence. These are not canonical TaskStore or deployment statuses. A design can be SPECIFIED before implementation exists. Runtime delivery still follows the repository's merged/deployed/accepted definitions.

Freeze each boundary independently when its producer and consumers agree on the exact versioned artifact. An agent may implement its module against that artifact and contract fixtures while other independent boundaries remain OPEN. Do not wait for a global all-SD milestone. Mocks/fixtures are test inputs, never a production fallback or invented evidence of live data. A contract change increments its revision and explicitly notifies affected consumers; no agent silently edits the shared contract to fit its implementation.

### 14.2 Required record for every changed operation

| Record | Required concrete content before handoff |
|---|---|
| Identity and owner | Repository, inspected SHA, real source path and symbol; existing domain owner; assigned work-package lane and shared-file writer |
| Caller and entry point | UI/client/Servant/Library caller matrix; actual BFF method/path and handler or module signature; existing operation ID where present, or explicitly assigned ID in the owning contract |
| Input and output | Exact canonical schema IDs, required/optional fields, discriminated variants, generated imports, units, timestamps, enum values, null and freshness semantics |
| Authority and access | Sole validation/calculation/persistence owner, authenticated scope source, permitted source/query/action mapping and entitlement recheck point |
| State and concurrency | Actual record/table/key/index or stateless declaration; state transitions; revision precondition/CAS, transaction boundary, idempotency scope/request hash/result replay and recovery |
| Failure behavior | Actual HTTP/status/error-enum mapping, retryability, cancellation, conflict, unauthorized/not-found projection and stale-response handling |
| Version and migration | Producer/consumer compatibility matrix, exact release/checksum/digest, old-reader policy, caller/data migration and rollback strategy |
| Retirement | Each superseded path/symbol/route/flag/dependency, destination, migration evidence, deletion deadline within its work package and any bounded compatibility exception |
| Verification | Valid/invalid fixtures, meaningful failure/parity tests, reference workload, expected result and exact artifact/source identities |

Use document 07 as the starting inventory, then re-read the execution branch. A path absent from the reviewed sources is **not found in inspected scope**, not proof of global absence. Assign genuinely missing contracts under the existing owner; never fill the gap by inventing an implemented API or by duplicating its domain.

### 14.3 Required closure matrix

| Boundary | Decisions and artifacts required | Owning work |
|---|---|---|
| Widget data resolution | Implement Data Freeze v2 on the same client/router/service; source/full-query dispatch, server authorization, generated types, auth/version-scoped cache, cancellation and bounded v1 conversion; prove real providers or explicit unavailable | WP-0/WP-1; data contract stream |
| Factor series | Same AST authority with `factor_rule_eval.v2`, timestamp/calendar joins, per-bar availability/lag and reasoned nulls; preserve legitimate zero and historical execution identity; implement/calibrate bounded process admission, quotas and actual running-work termination with provider evidence | WP-4 with the data contract stream |
| Registry and presentation schemas | Implement exact WidgetSpec/ChartSpec/Registry successor schema fields, discriminators, enum/required/limit rules and old/new fixtures; preserve the existing generated type consolidation; implement WidgetSpec `2.2` / ChartSpec `2.1`, `params` and the bounded `2.0` `args` reader; define Registry projection generation/sync and drift proof | WP-2; contract/type owner |
| Renderer/plugin boundary | Implement the Vega and Plugin freezes' exact adapter/host signatures, compiler subset, lifecycle, trusted-build artifact identity, revocation freshness and localized states; retain one renderer dispatcher and distinguish error containment from JS security isolation | WP-5/WP-7 with the contract/type owner |
| Workspace interaction | Use canonical `params` in new writes and explicitly versioned legacy read conversion; exact generated action/selection payloads, local bridge signatures, sync-group ownership, event ordering/loop suppression and access-safe re-query mapping | WP-2/WP-5/WP-7; shared host integration owner |
| Workspace mutation | Preserve existing CAS; make FE proposal accept forward the preview/base ETag as `If-Match` for replacement; wire lens/template inputs through existing factory and remove remaining Winner-Branch-only postcheck; migrate legacy receipt sites through the revision port/shared UoW | WP-3/WP-8 and the reconciled P0 FE/BE task chains |
| Library persistence and API | Normalized PostgreSQL repository in the same BFF and `agora` schema, Library Freeze migrations/indexes/search/quotas, shared transaction with Workspace revision port, explicit cutover/backfill and one writer; no global-JSONB Library storage | WP-8; Library contract and persistence lanes |
| Compatibility and retirement | Full active-caller matrix and supported reader/pin scope; retain already-completed switch/type consolidation, remove designated Alias A through its sole owner, migrate Recharts recipes/consumers and delete obsolete registrations/flags/dependencies with evidence | Every affected WP; integration owner verifies each slice |
| Acceptance workload | Exact browser/device/build fixture, input dataset and data-access context; defined performance/resource measurements and executable read-only hosted probe coverage | Each feature lane with existing release/acceptance owner |

The corrected successor identifiers in §8.1 are fixed target choices and remain unimplemented until the canonical artifacts land; the same names must be used consistently across producers, validators and generated consumers. An `any`, open options bag or third hand-written ChartSpec type is not closure.

### 14.4 Normalized Library repository and shared atomic commit

The original audit found separate Workspace/version writes and incomplete CAS/idempotency behavior. At the correction baseline, `TradingRoomService.persist_workspace_with_version` already delegates to `store.commit_workspace_mutation`, with locked CAS and replayable mutation receipts; preserve and reuse that business logic. This source improvement is not proof of hosted acceptance. The remaining structural problem is `PostgresTradingRoomStore` persisting Workspace and Library state in separate all-tenant JSONB values (`trading-room-v1` and `library-v1`), which does not provide the normalized Library storage/indexing or shared repository transaction required here. Extending one domain owner does not mean adding all new tables and operations to `TradingRoomService` or serializing Library data into that row.

The chosen implementation is a **normalized PostgreSQL Library repository in the same BFF deployment, database and `agora` schema**, with versioned migrations, scoped indexed tables, bounded search/pagination and capacity/backfill/rollback rules from the Library Freeze. It owns Library metadata, versions, grants, dependency locks and install state. The existing Workspace mutation authority is exposed through `WorkspaceRevisionPort`; callers cannot bypass it to write Workspace tables or construct their own revision semantics. A shared unit of work passes the same connection/transaction across Library repository and that port.

Import-only commits a private Library draft, its immutable content/dependency lock and the Library operation receipt/audit under the repository transaction; it neither changes an active Workspace nor acquires the Workspace mutation lock. Explicit **install, upgrade, rollback or uninstall apply** that changes Workspace state uses the shared unit of work: validate pins and current authority, perform transactional expected-revision CAS, write the Workspace revision and immutable version, commit the corresponding Library installation/dependency state, and record bounded idempotency replay metadata plus required outbox/audit metadata in **one database transaction**. Creation has an explicit absent-target precondition; update requires the expected revision. Same-key/same-request retries reproduce the committed result through the Library Freeze's immutable replay contract; same-key/different-request conflicts. Failure or crash before commit leaves neither a partially changed installation nor an orphaned Workspace version. Cross-tenant uniqueness/access predicates and deletion/retention behavior are defined by that freeze.

This closes the old “atomic or reconcile later” choice for the core operation. External event delivery can occur from bounded existing-owner outbox handling after commit, but cannot justify partial primary state. Migrations and shared-port wiring precede activation; use one authoritative write path during backfill/cutover. A compatible memory repository may remain for tests or explicitly supported modes, with the same observable contract; it is not evidence that the PostgreSQL transaction is implemented. Do not introduce a separate Workspace service, second revision writer or Library microservice.

### 14.5 One authoritative operation and retirement closure

“One entry point” means one authoritative implementation per business operation, not one URL for all product functions. Library search, publication and installation are different operations. Multiple UI callers, transport aliases and renderer adapters are legitimate only when they delegate shared business meaning to the same existing operation. An alias must not independently validate, calculate or write the same state.

Manual editing, Servant-generated proposals, Library installation/import and upgrades converge on applicable shared authorization, validation and Workspace mutation operations. Builtin, ECharts, bounded Recharts compatibility, Vega and plugin components converge on the applicable data-resolution owner. No current dual writer, alternate evaluator, private renderer fetch, duplicate state authority or fallback to the retired implementation is permitted.

Consolidation is part of delivery. Complete the disposition and evidence in [document 07](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) and [Roadmap §4](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md#4-consolidation-and-retirement-order) before the affected work package closes. Delete obsolete code, imports/exports, registrations, flags, configuration, exclusive fixtures and unused direct dependencies after verified migration. Retain only justified shared dependencies, supported readers/pinned artifacts or bounded adapters that delegate to the canonical operation. A rollback uses compatible reviewed releases and preserved revisions; it does not justify keeping two live business implementations.

The [agent execution plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) assigns this closure to every lane. There is no final catch-all cleanup task that allows duplicate paths to survive feature acceptance.
