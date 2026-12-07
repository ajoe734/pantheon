# SD — Agora Widget Runtime, Data Resolution and Factor-Series Integration

- Revision: 2.0 — implementation-aligned detailed design
- Date: 2026-12-07
- Parent: SA v2.0
- Baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`
- Status: target contract for extending existing components; no new service/framework is authorized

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

## 2. Existing components and extension points

| Existing component | Current responsibility | Extension point |
|---|---|---|
| A3 canonical Widget Registry | Widget identity, supported chart/data/interaction metadata | Versioned release/checksum and generated/pinned consumer projections |
| Pantheon WidgetSpec v2 | Widget instance source/query/chart/interactions/version | Additive schema evolution only for a concrete missing field |
| Agora frontend registry.ts | Frontend renderer/Widget projection | Consume/pin canonical Registry release |
| Agora ChartSpecRenderer.tsx | Render ChartSpec with existing renderers | Extend supported kinds/interactions |
| Agora WorkspaceGridEditor.tsx | Workspace layout, rendering and current data selection | Replace hard-coded getWidgetData(widgetType, events) switch incrementally |
| Pantheon Agora BFF / owner adapters | Product-facing API and domain owner routing | Add only missing typed read operation to existing owner |
| OpenClaw workspace skill | Generate/validate Workspace Proposal | Generalize existing view_factory/templates |
| Pantheon Factor Rule parser/evaluator | Canonical calculation expression and semantics | Expose chart-ready series read using existing AST/evaluator |
| Research / StrategyArtifact | Formal research execution and lineage | Continue existing conversion/artifact path |

## 3. Canonical object mapping

| Product concept | Canonical representation | Rule |
|---|---|---|
| Widget type | A3 Registry entry / immutable type ID | One canonical definition |
| Widget instance | Existing WidgetSpec v2 / workspace instance | Reuse schema and version behavior |
| Data source | Existing data_source_id | Resolve through existing source/owner contract |
| Data query | Existing query | Typed and validated; no second query language |
| Chart description | Existing ChartSpec | No parallel Vega grammar at domain layer |
| Layout | Existing DashboardRecipe / Trading Room workspace schema | Agora-owned |
| Renderer selection | Existing frontend Registry renderer/mode | Current modes are builtin and chart_spec; do not claim plugin/Vega runtime exists |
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

Do not create a WidgetDataBinding table/registry, new Data API service, second query language or generic plugin data API.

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

## 8. Renderer extension policy

Current frontend Registry modes are builtin and chart_spec; ChartSpecRenderer uses existing ECharts/Recharts paths.

Order:
1. Express view in current ChartSpec.
2. For missing visual primitive, use ECharts Custom Series inside existing renderer.
3. Add Vega-Lite only if a required view cannot be expressed by ChartSpec/ECharts. It remains an Agora adapter, not a second Widget grammar.
4. Use D1 pipeline for a genuinely new Widget component not expressible by current renderers.

Do not add vega_lite/plugin production modes until implementation, Registry contract, generated types, runtime and compatibility behavior exist.

## 9. Workspace interaction

Cross-widget synchronization is a local Agora Workspace concern, not a new backend service. Reuse ChartSpec interactions where possible. If needed, define a small typed event in the existing Workspace runtime:

~~~ts
type WorkspaceInteraction =
  | { type: "selection.changed"; sourceWidgetId: string; groupId: string; selection: { instrument?: string; start?: string; end?: string; keys?: string[] } }
  | { type: "selection.cleared"; sourceWidgetId: string; groupId: string };
~~~

Events are scoped to a sync group. Receivers declare accepted fields. Unchanged events are not re-emitted. Highlight is distinct from re-query/recompute. Late responses are ignored if request identity no longer matches. If no current Widget needs synchronization, do not build a general event bus.

## 10. Sharing and version semantics

Reuse existing Workspace / Widget / Revision lifecycle:
- Personal configuration remains private under current ownership semantics.
- Sharing a Widget definition does not share owner's data entitlement/private data.
- Imported definitions bind to recipient's own authorized source/query context.
- Presentation revision and Factor Rule revision are independent.
- A layout/color change does not change calculation meaning.
- Factor Rule changes create a new rule revision/digest; historical artifacts retain old digest.
- Registry/renderer changes preserve saved recipe compatibility or use existing migration/unavailable behavior.
- Global Registry publication follows existing A3/D1 review/release.

Social marketplace, subscriptions to author updates and advanced sharing UX are outside first implementation slice.

## 11. OSS and dependency ownership

ECharts/Recharts remain Agora renderers; Custom Series reuses ECharts. Vega-Lite is conditional. vectorbt/statsmodels/QuantLib/Qlib remain Pantheon worker dependencies. Python research libraries are not browser renderers. Agora npm dependencies belong to execute-plans/frontend maintainers; existing OSS-A evidence does not prove frontend npm lock coverage. Extend the existing inventory handoff, not a second scheduler.

## 12. Acceptance scenarios

1. Existing Widget renders through current Registry and ChartSpecRenderer.
2. Active WidgetSpec data_source_id + query resolves through in-app resolver to existing BFF owner.
3. Every active Registry entry has a mapping or explicit unavailable/inactive state.
4. Frontend/backend/OpenClaw consumers declare identical Registry version/checksum.
5. Two strategy-lens proposals use same view_factory and existing preview/apply/revision/version lifecycle.
6. Trader-authored supported indicator compiles to factor_rule_v1.
7. Factor series has correct timestamp, frequency, unit, warm-up, null and lineage semantics.
8. Chart refresh creates no Research Run/StrategyArtifact.
9. Formal research uses existing StrategySpec/StrategyArtifact.
10. Normal Widget refresh invokes no OpenClaw/MCP/Persona OODA.
11. Trader-facing UI/tool/error surfaces use Agora vocabulary only.
12. Existing recipes load or enter explicit compatibility/migration state.

## 13. Non-goals

No new Widget Catalog/WidgetDataBinding registry, Workspace Compiler, Indicator DSL/evaluator, generic Capability Manager, Persona runtime, chart Research Worker, generic event bus, unconditional Vega-Lite/plugin runtime, social Widget marketplace, or change to broker/order/capital execution authority.
