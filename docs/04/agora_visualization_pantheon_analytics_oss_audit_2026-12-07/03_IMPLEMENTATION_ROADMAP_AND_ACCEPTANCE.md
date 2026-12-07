# Implementation Roadmap & Acceptance — Agora Architecture Consolidation

- Revision: 2.0
- Date: 2026-12-07
- Parent: SA v2.0 and SD v2.0
- Baselines: Pantheon 29f8b9161e163bf97c978645ef150d42a787be9e; execute-plans 3a082b207e9fdb615501d25099a1f3c6036f8f85
- Status: implementation plan; does not itself create tasks, change code or authorize deployment

## 1. Delivery principle

This is integration and consolidation using existing components. Do not create a new framework or deployment unit where a module, adapter, schema extension or template in an existing owner is sufficient.

Order: map existing behavior/owners → converge contracts → extend existing runtime path → remove obsolete hard-coded paths after parity → perform normal tests/release. Testing is Definition of Done, not a technology-feasibility research phase.

## 2. Work packages

### WP-0 — Contract and ownership inventory

**Owners:** Agora frontend and Pantheon control-plane contract owners.

1. Inventory active A3 Registry entries and map each to frontend renderer, WidgetSpec, data source/query and existing BFF owner operation.
2. Record implemented, proposal-only, inactive or missing-owner states.
3. Confirm exact Registry release/checksum consumed by frontend, backend validators and OpenClaw workspace skill.
4. Map getWidgetData() cases and all callers.
5. Map Workspace Proposal Generator view_factory, validator and persistence/revision calls.
6. Map Factor Rule parser/evaluator output forms and existing time-series owner operations.
7. Record source SHAs and distinguish source presence from hosted activation.

**Acceptance:** one inventory table; no new domain model; unknown deployment state remains explicitly unknown.

### WP-1 — Agora Widget data path consolidation

**Owner:** execute-plans / Agora frontend.

1. Add an in-application WidgetDataResolver module using existing WidgetSpec data_source_id + query semantics and existing BFF client operations.
2. Move existing getWidgetData() switch cases behind the resolver without behavior change.
3. Add mappings only for active Widgets whose owner operation exists.
4. Make missing mappings explicit (development validation plus product-safe unavailable state); do not return silent undefined or fabricated data.
5. Keep renderer components data-source agnostic; they receive typed data and render it.
6. Keep workspace layout state separate from query/result state.
7. Remove legacy switch only after active consumers migrate and parity tests pass.

**Acceptance:**
- Existing Widget visual behavior remains unchanged for migrated cases.
- Every active Widget has a declared owner operation or explicit unavailable/inactive state.
- Loading, empty, stale, error and cancellation behavior is consistent.
- No new service, registry, query language or data-binding store.

### WP-2 — Canonical Registry/schema release synchronization

**Owners:** Pantheon contract owner + execute-plans frontend owner + OpenClaw integration owner.

1. Reuse A3's single Registry version/checksum rule.
2. Generate or pin frontend Registry projection from canonical Registry release.
3. Ensure backend WidgetSpec/ChartSpec validators and OpenClaw workspace proposal generator consume same release identity/checksum.
4. Add drift detection to existing CI paths.
5. Keep generated types/snapshots synchronized.
6. Do not remove current local snapshot/imports until replacement generation is proven.

**Acceptance:** one canonical Registry release; three consumers declare identical version/checksum; CI detects drift; no second Catalog service or hand-maintained duplicate authority.

### WP-3 — Workspace proposal template generalization

**Owner:** Pantheon OpenClaw integration / Agora product contract owner.

1. Extend existing integrations/openclaw/skills/agora/trading_room_workspace/skill.py.
2. Preserve proposal schema, validator and persistence/revision API.
3. Extract Winner Branch-specific views behind existing view_factory seam.
4. Add other strategy-lens templates through same factory/proposal lifecycle.
5. Validate generated Widgets against canonical Registry release/checksum.
6. Preserve trader preview/edit/apply and existing revision/version/rollback.

**Acceptance:** at least two strategy-lens proposals use the same generator lifecycle; no new Workspace Compiler service, proposal store or revision API; existing Winner Branch behavior remains compatible.

### WP-4 — Factor Rule chart-series read extension

**Owner:** existing Pantheon Factor Rule/calculation owner.

1. Reuse factor_rule_v1 parser, AST and evaluator semantics.
2. Do not create a second Indicator DSL/evaluator.
3. Map current evaluator outputs and identify narrow missing chart-ready time-series read capability.
4. Extend existing calculation owner/API to return bounded typed series over an authorized existing dataset.
5. Reuse existing common time-series/freshness/lineage types; include rule/dataset version or digest, timestamp, frequency, unit, warm-up and missing-value semantics.
6. Keep chart refresh read-only and separate from Research Run creation.
7. Preserve StrategySpec/StrategyArtifact conversion for formal research.

**Acceptance:** supported UI expression compiles to canonical Factor Rule AST; same frozen input/rule produces matching chart-series and evaluator values on overlapping samples; time/unit/warm-up/null semantics are explicit; no new calculation service, AST, DSL or Research Worker.

### WP-5 — Renderer extension only for concrete missing views

**Owner:** Agora frontend.

1. First use existing ChartSpec and ECharts/Recharts.
2. For a missing visual primitive, use ECharts Custom Series inside existing renderer.
3. Add Vega-Lite only if a required view cannot be represented by current ChartSpec/ECharts and the requirement is documented.
4. Keep any Vega-Lite integration as an Agora renderer adapter, not a second canonical Widget grammar.
5. Materialize D1 plugin runtime only when an actual Widget cannot be expressed through current renderers and the D1 process requires it.

**Acceptance:** no renderer package is added solely for exploration; existing WidgetSpec/ChartSpec remain canonical; every renderer extension has a concrete target Widget and saved-recipe compatibility; no generic plugin runtime is claimed to exist before implementation.

### WP-6 — OpenClaw and Servant boundary

**Owners:** Pantheon Persona/OpenClaw integration + Agora Servant.

1. Keep Agora Trader-facing Servant product tools separate from autonomous Pantheon Persona tools.
2. Keep OpenClaw as agent runtime for autonomous Persona sessions, tool wiring and agentic delegation.
3. Ensure normal Widget refresh calls existing product BFF/data path, not OpenClaw/MCP.
4. Ensure workspace proposal generation enters existing proposal flow.
5. Do not add a new Persona runtime, generic capability manager or tool broker.
6. Keep Pantheon identifiers internal; map user-facing status/errors to Agora vocabulary.

**Acceptance:** call graph demonstrates separate normal data and agentic reasoning paths; no new runtime/deployment unit; no Pantheon/MCP/worker identifiers in trader-facing surface.

## 3. Dependency order

~~~text
WP-0 contract/owner inventory
  |
  +--> WP-2 Registry/schema release synchronization
  |       |
  |       +--> WP-1 WidgetDataResolver migration
  |       +--> WP-3 Workspace view_factory generalization
  |
  +--> WP-4 Factor Rule series extension
  |
  +--> WP-6 Servant/OpenClaw boundary cleanup (parallel where independent)
  |
  +--> WP-5 renderer extensions only if concrete view gap remains
~~~

WP-1 and WP-3 depend on Registry contract pinning. WP-4 can proceed independently after existing evaluator and data owner are mapped. WP-5 is not a prerequisite for data resolution or workspace generalization.

## 4. Consolidation and retirement order

1. Do not create generic Workspace Compiler; extend existing proposal generator.
2. Do not create WidgetDataBinding model; resolve existing WidgetSpec source/query.
3. Replace frontend data switch incrementally; retain until parity is proven.
4. Do not create Indicator DSL; compile UI authoring to Factor Rule.
5. Do not create Capability Manager; reuse current Persona policy, tool broker and owner adapters.
6. Do not route chart refresh through OpenClaw/MCP.
7. Do not delete frontend Registry projection before generated/pinned replacement and import migration.
8. Do not introduce Vega-Lite or general Plugin Runtime without concrete requirement.

## 5. Cross-repository delivery sequence

- Pantheon: Registry/schema release and owner API changes where needed.
- execute-plans: generated Registry projection, WidgetDataResolver and renderer/workspace changes.
- Pantheon OpenClaw integration: proposal generator template generalization.
- Existing CI: verify Registry checksum, schema compatibility and generated type parity.

Avoid one oversized cross-repository PR. Each change has one owning repository and small contract dependency PR where required. Integrator records compatible SHAs.

## 6. Normal engineering Definition of Done

- Unit tests for resolver, mappings and view factory.
- Contract tests for WidgetSpec / ChartSpec / Factor Rule series.
- Frontend component/visual tests for existing and new Widget cases.
- Integration test from WidgetSpec through existing BFF owner to renderer.
- Frozen-input parity test for Factor Rule chart series.
- Workspace proposal preview/apply/version/rollback regression tests.
- CI check for Registry/schema checksum drift.
- Call-path test proving normal chart refresh does not invoke OpenClaw/MCP.
- Build/dependency tests in each owning repository.

## 7. Explicit non-goals

No product code changes in this design PR; no new microservice, event bus, registry, capability manager, compiler or calculation engine; no unconditional Vega-Lite dependency; no general Plugin Runtime in first implementation slice; no new Persona runtime/OpenClaw fork; no replacement of Dynamic UI, A3, D1, Factor Rule, StrategyArtifact or existing Research Workers; no order execution/broker/capital permission changes.
