# SA — Agora Dynamic Visualization & Pantheon Capability Architecture

- Revision: 2.0 — architecture consolidation
- Date: 2026-12-07
- Status: proposed consolidated architecture; supersedes conflicting architecture direction in revision 1.0
- Source baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`

## 1. Executive decision

The source review shows that the platform already has the principal architecture required for individualized trader workspaces and governed analytics. The problem is incomplete convergence between existing contracts and runtime implementations, not the absence of another framework.

> **Agora owns the trader-facing product and presentation. Pantheon owns governed data, calculation, research and artifacts. OpenClaw owns agent runtime mechanics. New work extends the existing domain authority; it does not create a second authority.**

Binding non-goals:
1. No second Widget Catalog, Widget data-binding domain model or Workspace platform.
2. No second Indicator DSL or calculation engine.
3. No generic Workspace Compiler service or new Persona runtime.
4. No OpenClaw/MCP/autonomous-agent hop for ordinary Widget data refresh.

The highest-value work is to connect existing WidgetSpec source/query semantics to the Agora renderer, generalize the existing Workspace Proposal Generator, and expose chart-ready time-series results from the existing Factor Rule calculation authority.

## 2. Evidence baseline and limits

The review is pinned to Pantheon merge commit `29f8b9161e163bf97c978645ef150d42a787be9e` (PR #8528) and execute-plans merge commit `3a082b207e9fdb615501d25099a1f3c6036f8f85` (PR #1196). These are source snapshots, not claims about the latest live deployment.

Key source paths:
- Agora Registry: `execute-plans/src/agora/widgets/registry.ts`
- Agora renderer: `execute-plans/src/agora/widgets/ChartSpecRenderer.tsx`
- Workspace composition/data path: `execute-plans/src/agora/trading-room/WorkspaceGridEditor.tsx`
- WidgetSpec schema: `services/control-plane/specs/agora/v2/widget_spec_v2.schema.json`
- Factor Rule: `services/registry/factor_rule.py`
- Strategy conversion: `services/research/strategy_spec/conversion.py`
- Trader-facing Servant tools: `services/control-plane/bff/agora/servant/data_tools.py`
- Persona policy: `services/control-plane/persona/persona_policy_resolver.py`
- Persona/OpenClaw sync: `integrations/openclaw/persona_agent_sync.py`
- Persona OODA runtime: `integrations/openclaw/persona_ooda_runtime.py`
- Workspace proposal generator: `integrations/openclaw/skills/agora/trading_room_workspace/skill.py`
- Internal tool broker: `services/openclaw-gateway-adapter/persona_tool_broker.py`

Source presence does not prove hosted activation, current worker image, traffic or production acceptance. Mark those states unknown until independently read back.

## 3. System responsibilities

### 3.1 Agora — product and presentation authority

Agora owns:
- Trader-facing workspace, pages, views, layout, dashboard composition and interaction.
- Widget identity as a product/presentation component, Widget instances and presentation configuration.
- Frontend Registry projection, ChartSpec rendering and renderer selection.
- Workspace Proposal / Revision / Preview / Apply / Version / Rollback UX.
- Trader-facing Servant product vocabulary and user-facing capability explanations.
- Visual composition, chart interactions, accessibility and frontend performance.

The Widget renderer is an Agora frontend concern. A schema or BFF implementation residing in the Pantheon repository does not transfer product ownership of the renderer to Pantheon.

### 3.2 Pantheon — governed capability and research authority

Pantheon owns:
- Market/source data acquisition, source semantics, entitlements and freshness.
- Canonical Factor Rule AST and calculation semantics.
- Governed analytics and research execution.
- Existing Research Workers and OSS adapters.
- Research runs, StrategyArtifact / ResearchArtifact lineage and formal StrategySpec conversion.
- Autonomous Pantheon Persona identity, policy and capability authority.
- Internal owner routing, task execution and technical provenance.

Pantheon decides whether a data/calculation/research capability is available, how it is computed, and what evidence is retained. It does not own the trader's visual layout.

### 3.3 OpenClaw — agent runtime authority

OpenClaw owns agent loop/harness, runtime selection, sessions, prompt assembly, tool wiring/effective tool catalog, channels and agent-level delegation.

Pantheon integrates Persona definitions and policies with OpenClaw through existing sync/runtime integration. Pantheon remains the domain authority for Persona identity, grants and business policy; OpenClaw remains the runtime authority for sessions and agent execution.

OpenClaw is not the Widget renderer, trader workspace database, canonical market-data store, Factor Rule engine or Research Artifact authority.

### 3.4 Two distinct Persona surfaces

Do not conflate:
1. **Agora Trader-facing Servant:** product-facing assistant with Agora vocabulary and existing Servant data tools. It must not expose Pantheon branding, internal service names, worker IDs, MCP names or internal routing. This is the Magic Ring boundary.
2. **Pantheon autonomous Persona:** internal governed agent identity integrated with OpenClaw, using assigned capabilities under existing Persona policy/tool contracts.

They may cooperate through existing product-facing operations, but are not aliases and must not be collapsed into a new Persona framework.

## 4. Domain model and single authorities

| Domain object | Authority | Permitted projections |
|---|---|---|
| Workspace / View / layout | Agora | Proposal/read projection |
| Widget definition / Registry release | Existing A3 Registry authority; Agora owns product semantics | Generated/pinned backend and OpenClaw projections |
| Widget instance / presentation config | Agora Workspace / WidgetSpec lifecycle | Validated schema snapshot |
| ChartSpec | Existing A3 canonical grammar | Renderer-specific compiled form |
| Data source and field semantics | Pantheon source/data owner | Widget references to approved source IDs |
| Factor Rule AST/calculation meaning | Pantheon Factor Rule registry/evaluator | UI editor representation compiled to canonical AST |
| Chart-ready calculated series | Existing Pantheon calculation owner via existing product-facing BFF contract | Agora renders typed result |
| Research run/artifact lineage | Pantheon Research / Artifact authority | Agora product-safe presentation |
| StrategySpec / strategy approval | Existing Pantheon governance | Agora read-only presentation |
| Trader interaction/presentation | Agora | Product-safe status/error |
| Autonomous Persona identity/policy | Pantheon | OpenClaw runtime materialization |
| Agent session/loop/tool wiring | OpenClaw | Pantheon desired-state/correlation metadata |

No second registry is introduced for an object already owned above.

## 5. KEEP / EXTEND / CONSOLIDATE / REMOVE / DEFER decisions

| Component | Decision | Direction |
|---|---|---|
| Dynamic UI Proposal / Revision / Preview / Apply / Version / Rollback | **KEEP** | Reuse existing product lifecycle |
| A3 Registry / WidgetSpec / ChartSpec / DashboardRecipe | **KEEP + EXTEND** | Canonical presentation contracts |
| Frontend Registry snapshot | **KEEP + CONSOLIDATE** | Runtime projection; pin/generate from one release/checksum |
| ECharts / Recharts / ChartSpecRenderer | **KEEP + EXTEND** | Existing Agora renderer path |
| WorkspaceGridEditor hard-coded getWidgetData switch | **CONSOLIDATE** | Replace incrementally with resolver driven by existing source/query semantics |
| New WidgetDataBinding domain/registry | **REMOVE** | Reuse WidgetSpec data_source_id + query |
| New generic Workspace Compiler service | **REMOVE** | Extend existing proposal generator/view_factory |
| New Indicator DSL/evaluator | **REMOVE** | Compile UI authoring to factor_rule_v1 |
| Chart-ready Factor Rule time-series read | **NEW, narrow contract only** | Extend existing calculation owner/API, not a new service |
| StrategyArtifact / StrategySpec conversion | **KEEP** | Existing formal research lineage |
| Agora Servant tools | **KEEP + EXTEND** | Existing product vocabulary and BFF facade |
| Pantheon Persona + OpenClaw sync/OODA | **KEEP** | Existing autonomous runtime integration |
| New Persona runtime | **REMOVE** | Existing OpenClaw integration owns runtime |
| New generic Capability Manager | **REMOVE** | Existing policy, broker, owner adapters and workers retain their authorities |
| Vega-Lite renderer | **DEFER / conditional EXTEND** | Only for a concrete view not expressible by ChartSpec/ECharts |
| General Plugin Runtime | **DEFER** | D1 is a proposal/review/release pipeline, not proof of a production runtime |
| Research Workers / OSS adapters | **KEEP + EXTEND** | Extend existing owners only for concrete method gaps |

## 6. Runtime topology — shortest valid paths

### 6.1 Ordinary Widget data refresh

~~~text
Trader browser
  -> Agora Workspace / Widget
  -> Agora WidgetDataResolver module
  -> existing Agora product-facing BFF client/contract
  -> existing Pantheon source or calculation owner
  -> typed data/result response
  -> Agora ChartSpecRenderer
~~~

This is a normal application data path. Do not detour through OpenClaw, MCP, Persona OODA or a Research Worker unless the request genuinely requires an asynchronous research job.

WidgetDataResolver is a module inside the existing Agora application, not a microservice. It reads existing WidgetSpec data_source_id/query semantics and calls existing BFF clients. It does not introduce a canonical binding registry.

### 6.2 Workspace design/change

~~~text
Trader request
  -> Agora Trader-facing Servant / existing product operation
  -> existing Workspace Proposal Generator
  -> existing view_factory + canonical Registry validator
  -> Workspace Proposal
  -> trader preview/edit/apply
  -> existing Workspace Revision / Version / Rollback
~~~

Generalize the existing view_factory seam for strategy lenses/templates. Do not create a Workspace Compiler service or parallel proposal persistence.

### 6.3 Indicator calculation and rendering

~~~text
Agora Indicator authoring UI
  -> compile UI expression to factor_rule_v1
  -> existing Pantheon Factor Rule validation/evaluation
  -> chart-ready time-series read contract
  -> Agora Widget / ChartSpecRenderer
~~~

Formal research remains separate:

~~~text
canonical factor_rule_v1 + governed dataset
  -> existing StrategySpec / Research Worker
  -> StrategyArtifact / ResearchArtifact with lineage
~~~

A chart refresh must not create a research run. A research artifact is not a live chart series.

### 6.4 Autonomous Persona work

~~~text
Pantheon Persona Registry / policy
  -> existing Persona-to-OpenClaw sync
  -> OpenClaw agent / session / tool runtime
  -> existing Pantheon tool broker / owner adapters / workers
  -> product-safe result or proposal where required
~~~

This path is for agentic reasoning, research, proposals and delegation. It is not the normal Widget refresh path.

## 7. Cross-repository contract governance

A3 already requires backend validator, Agora frontend renderer and OpenClaw workspace proposal skill to use the same Registry version and schema checksum.

Preserve that model:
- One canonical Registry release/version/checksum.
- Frontend Registry is a generated or pinned runtime projection.
- Backend validators consume the same release.
- OpenClaw proposal generation consumes the same release.
- WidgetSpec / ChartSpec / DashboardRecipe schema versions are explicit.
- Prefer additive changes; breaking changes require coordinated version bump and compatibility plan.
- Do not independently hand-maintain three copies of the same Widget definition.

This is a release discipline in existing repositories, not a new Registry service.

## 8. Individualization model

A trader's customization is composition of existing product objects:
- Workspace and View.
- Widget instance from existing Registry.
- Existing WidgetSpec source/query and presentation config.
- Existing ChartSpec.
- Existing Workspace Proposal/Revision.
- Optional canonical Factor Rule reference.
- Optional read-only Research Artifact reference.

A personal Widget does not imply a new global Widget type. Most requests should compose existing Widgets with different query/ChartSpec configuration. A new Registry entry is justified only for a genuinely new product component or renderer behavior.

## 9. Extension policy

Before adding a module, service, registry, schema family or OSS dependency, answer:
1. Which existing owner already owns this domain?
2. What exact behavior is missing?
3. Can the existing contract/module be extended compatibly?
4. Does the proposal create a second source of truth?
5. Does it add a deployment unit, network hop, state store or operational owner?
6. Could it instead be a module, adapter, generated projection or template?

Preference order:
1. configuration/composition of existing capabilities;
2. extension of existing module/schema;
3. narrow adapter at existing boundary;
4. new library only for a demonstrated gap;
5. new service only where independent scaling, lifecycle, ownership or fault isolation is demonstrably required.

## 10. Explicit non-goals

No second Widget Catalog/data-binding registry; no second Indicator DSL/formula/research engine; no generic Workspace Compiler; no generic Capability Manager; no new Persona runtime; no OpenClaw/MCP hop for ordinary chart refresh; no general Plugin Runtime merely because D1 describes a pipeline; no unconditional Vega-Lite dependency; no new workspace persistence model; no replacement of Dynamic UI, A3, D1, Factor Rule, StrategyArtifact or Research Worker architecture.

## 11. Prior design authorities

This SA consolidates and extends:
- Dynamic UI (2026-06-28): Workspace Proposal / Revision / Preview / Apply / Version / Rollback.
- A3 Widget Registry and ChartSpec Grammar (2026-06-20).
- D1 Custom Widget Plugin Pipeline (2026-06-20).
- Persona Tool Autonomy (2026-12-01).
- OpenClaw upstream agent runtime/session/tool wiring architecture.

Where this SA differs from revision 1.0, revision 2.0 takes precedence for this visualization program. Existing frozen A3/D1/Dynamic UI/Persona contracts remain authoritative within their domains.

## 12. Architecture acceptance

Accepted when each domain object has one authority; Agora owns trader-facing workspace and renderer; Pantheon owns governed data/calculation/research/artifact truth; OpenClaw owns agent runtime; normal Widget refresh uses the short application data path; workspace changes use existing proposal/revision/version lifecycle; indicator authoring compiles to canonical Factor Rule; all Registry consumers pin one release/checksum; every proposed new deployment unit has a written justification; and traders see Agora product language only.
