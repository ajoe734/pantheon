# Architecture Deep Review — Pantheon × Agora × OpenClaw

- Revision: 2.2 — pinned findings, concrete consolidation and parallel execution
- Date: 2026-12-07
- Review baselines: Pantheon 29f8b9161e163bf97c978645ef150d42a787be9e; execute-plans 3a082b207e9fdb615501d25099a1f3c6036f8f85
- Focus: ownership, reuse, call paths, domain authority and maintainability; security is a constraint, not the main review axis

## 1. Executive findings

The repositories already contain the main building blocks:
- Agora frontend Widget Registry, ChartSpec renderer, Trading Room composition and Dynamic UI foundations.
- Pantheon WidgetSpec / ChartSpec / DashboardRecipe contracts, Agora BFF/Servant operations, Factor Rule parser/evaluator, Research Worker and StrategyArtifact conversion.
- Pantheon Persona-to-OpenClaw synchronization, OODA runtime and tool broker.
- A3 Registry/schema checksum rule, D1 Widget proposal/review/release lifecycle and Dynamic UI proposal/revision/version/rollback lifecycle.

The primary issue is incomplete convergence. Revision 2.1 also corrects the earlier scope conclusion: existing architecture is a reason to extend its owners, not to defer the approved Vega-Lite adapter, Widget Plugin Runtime or Widget / Workspace Template Library. These three capabilities are required deliverables; their implementation is not established by this source review.

The most important code-level gap is that Agora workspace data selection still uses a Widget-type switch while canonical WidgetSpec already declares source/query semantics. Registry metadata and runtime data resolution have not fully converged.

The second gap is that Factor Rule is canonical for calculations, but the inspected scalar/strategy-oriented interfaces do not establish a chart-ready bounded time-series read contract. This is a narrow extension of the existing calculation owner, not a new Indicator Engine.

The third gap is that Workspace Proposal Generator has a reusable view_factory seam, but reviewed implementation remains specialized around Winner Branch views. Generalize this seam instead of creating a Workspace Compiler service.

The required extension work then closes three product gaps: a versioned Vega rendering adapter, a real reviewed/pinned Plugin Runtime behind the existing D1 process, and Library collection/publication/installation flows over canonical Widget/recipe revisions. The source distinction between designed and implemented remains important; it no longer changes the approved scope. The [scope decision / Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) records lifecycle and acceptance details.

The v2.2 [entrypoint and retirement map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) adds concrete route/client/store symbols at Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d`, retaining the reviewed frontend baseline. It verifies two independent ChartSpec types (`payload`/`params` drift), fabricated candidate defaults in the data switch and missing proof of atomic workspace/version writes and replayable idempotency. These are explicit SD/consolidation obligations, not claims of product fixes in this documentation change.

## 2. Exact baselines and evidence limits

| Repository | Source baseline | Evidence |
|---|---|---|
| ajoe734/pantheon | 29f8b9161e163bf97c978645ef150d42a787be9e | PR #8528 merge commit |
| ajoe734/execute-plans | 3a082b207e9fdb615501d25099a1f3c6036f8f85 | PR #1196 merge commit |

These are the exact snapshots reviewed. They are not assertions that no later branch commit exists.

Evidence categories:
- **Implemented in source:** source/schema/callable exists at pinned SHA.
- **Designed:** document specifies behavior, but source implementation is not proven.
- **Partially implemented:** extension point exists but full end-to-end path is absent in inspected call graph.
- **Unknown:** source review cannot prove hosted activation, current runtime image, production traffic or deployment status.

## 3. Actual component map

### 3.1 Agora / execute-plans

| Source | Observed responsibility | Architecture conclusion |
|---|---|---|
| src/agora/widgets/registry.ts | Imports Agora BFF types, contract snapshot and local Registry JSON; renderer mode union is builtin/chart_spec; entries include widget type, renderer, allowed chart kinds/data sources/transforms/interactions and lifecycle metadata | Frontend Registry projection, not a general plugin runtime |
| src/agora/widgets/ChartSpecRenderer.tsx | Receives ChartSpec and data; chooses renderer; exposes interaction callback interface | Renderer ownership is Agora; extend this entry point |
| src/agora/trading-room/WorkspaceGridEditor.tsx | Composes workspace grid, uses Registry/ChartSpecRenderer and calls getWidgetData(widget.widgetType, workspaceEvents) | Current data path has a Widget-type switch; this is convergence debt |
| package.json / lock | ECharts and Recharts are present | Existing chart engines are already available |

Registry entry count does not prove every entry has a complete data-owner operation and rendered data path.

### 3.2 Pantheon contracts and calculation/research

| Source | Observed responsibility | Architecture conclusion |
|---|---|---|
| services/control-plane/specs/agora/v2/widget_spec_v2.schema.json | Strict WidgetSpec with source/query/chart/interactions/registry and instance-version semantics | Reuse; no second WidgetDataBinding model |
| A3 widget_registry.v1.json / Registry spec | Canonical Widget metadata and shared Registry version/checksum | Frontend/backend/OpenClaw consume one release |
| services/registry/factor_rule.py | factor_rule_v1 AST parser and operator semantics | One canonical calculation language |
| services/research/strategy_spec/conversion.py | Converts compiled factor rule + governed dataset into formal strategy/research artifact | Keep formal research lineage separate from interactive chart refresh |
| Existing Research Workers / OSS adapters | Governed quantitative execution | No new chart-compute worker for ordinary rendering |

### 3.3 Servant vs Persona/OpenClaw

| Source | Observed responsibility | Architecture conclusion |
|---|---|---|
| services/control-plane/bff/agora/servant/data_tools.py | Product-semantic operations such as market bars and broker branch flow; research proposal is a draft requiring trader approval | Preserve Agora product facade |
| services/control-plane/persona/persona_policy_resolver.py | Distinguishes Agora servant/advisor non-trading identities from autonomous Persona policy paths | Do not alias Servant and autonomous Persona |
| integrations/openclaw/persona_agent_sync.py | Materializes Pantheon Persona definitions into OpenClaw agent/workspace runtime | Pantheon owns desired Persona state; OpenClaw owns runtime materialization |
| integrations/openclaw/persona_ooda_runtime.py | Runs Persona OODA through OpenClaw Gateway/OpenResponses and converts output to proposals | Agentic reasoning uses OpenClaw; chart refresh does not |
| services/openclaw-gateway-adapter/persona_tool_broker.py | Existing internal tool/capability dispatch bridge | Reuse; no generic Capability Manager |

### 3.4 Workspace proposal generation

integrations/openclaw/skills/agora/trading_room_workspace/skill.py implements a proposal/validation path with a view_factory seam. Reviewed implementation is specialized around Winner Branch view definitions. Generalize the factory/template selection and preserve existing proposal/revision APIs. It is not evidence that a separate generic Workspace Compiler service exists or is needed.

## 4. Architecture overlap and consolidation matrix

| Concern | Existing authority | Revision 1 duplication risk | Decision |
|---|---|---|---|
| Widget Catalog | A3 canonical Registry | New Catalog duplicates Registry | KEEP; frontend projection generated/pinned |
| Widget data binding | WidgetSpec data_source_id + query | New WidgetDataBinding duplicates source/query | CONSOLIDATE to WidgetSpec |
| Workspace compilation | Proposal generator + view_factory | New Workspace Compiler duplicates proposal generation | REMOVE service concept; EXTEND factory |
| Chart rendering | Agora ChartSpecRenderer + ECharts/Recharts | Separate Pantheon renderer or second chart authority | EXTEND Agora renderer with required versioned Vega adapter |
| Widget Plugin Runtime | A3 definition identity + D1 lifecycle + Agora Workspace runtime | Treat pipeline documentation as implementation, or create another framework/service | IMPLEMENT reviewed/pinned module host and lifecycle in existing runtime |
| Widget / Workspace Template Library | Canonical WidgetSpec/recipe revisions and existing Agora product owner | Duplicate definition Registry, recipe store or entitlement authority | IMPLEMENT bounded collection/publication/install metadata and product flows |
| Indicator grammar | Pantheon factor_rule_v1 | New Indicator DSL duplicates AST/semantics | REMOVE second DSL; compile UI form to Factor Rule |
| Indicator chart output | Existing evaluator/data owners | No chart-ready bounded series contract | NEW narrow read operation in existing owner |
| Strategy research | Existing StrategySpec/Artifact/Workers | New research engine for chart | KEEP |
| Trader-facing agent | Agora Servant/BFF | Expose Pantheon autonomous Persona directly | KEEP product facade separate |
| Autonomous Persona runtime | Pantheon Persona + OpenClaw | New Persona runtime | KEEP existing integration |
| Agent tools | OpenClaw effective catalog + Pantheon policy/broker/owners | Generic Capability Manager | REMOVE new manager |
| OSS inventory | Existing OSS-A for its covered scope | Assume frontend npm lock is covered | Extend existing owner handoff; no second scheduler |

## 5. Target call paths

| Flow | Entry and existing owner path | Output / boundary |
|---|---|---|
| Ordinary Widget read | Agora in-app resolver calls existing BFF operation and Pantheon data/calculation owner | Typed result to ChartSpecRenderer or plugin host; no OpenClaw/MCP/Persona loop |
| Workspace proposal | Agora Servant/product operation calls existing proposal generator, `view_factory` and Registry validator | Existing preview/edit/apply/revision/version/rollback |
| Indicator view | UI compiles supported expression to `factor_rule_v1`; existing calculation owner returns bounded series | Agora rendering; no implicit Research Run |
| Formal research | Governed dataset/rule enters existing StrategySpec conversion and Research Worker | Immutable research artifacts and lineage |
| Autonomous Persona | Persona policy/sync materializes OpenClaw session/tools; existing broker calls domain owners | Agentic reasoning/delegation, product-safe projection where needed |
| Library save/share/install | Existing Widget/recipe revision owner plus bounded access/publication/install metadata | Immutable pins, recipient source rebinding and existing proposal/apply lifecycle |
| Plugin release/render | D1 review/release and A3 definition identify a shipped frontend module; Workspace host supplies typed inputs | Explicit mount/update/dispose, error/disabled/revoked state; no remote arbitrary code loading |

The shared Registry release/checksum spans the browser projection, backend validator and OpenClaw proposal generator. Library discoverability and plugin release status do not confer data entitlement or trading authority.

## 6. Consolidation decisions

- **KEEP:** Dynamic UI lifecycle, A3 Registry/WidgetSpec/ChartSpec, Agora ChartSpecRenderer, existing BFF owner operations, Factor Rule, StrategyArtifact, Research Workers, Agora Servant, Pantheon Persona, OpenClaw integration, D1 lifecycle.
- **EXTEND:** Agora in-app data resolver; Workspace Proposal view_factory; Factor Rule chart-series read; Registry release/checksum synchronization; versioned canonical schemas and existing render host.
- **IMPLEMENT — required:** Vega-Lite adapter; reviewed/pinned Widget Plugin Runtime; Widget / Workspace Template Library including private collection, search, publication/sharing, install/reuse, export/import, version pins and explicit upgrades/rollback.
- **CONSOLIDATE:** frontend Registry snapshot into generated/pinned projection; Widget type switch into existing WidgetSpec source/query resolution.
- **REMOVE from target design:** new WidgetDataBinding authority; Workspace Compiler service; Indicator DSL/evaluator; generic Capability Manager; new Persona runtime; OpenClaw/MCP hop for ordinary chart refresh.
- **DEFER:** commercial payments, commissions, settlement and paid billing/subscriptions. Non-commercial discovery, publishing, sharing and installation are in scope.
- **OUTSIDE THIS CHANGE:** unrequested research/data dependency upgrades remain with their existing owners and compatibility process.
- **NEW (narrow):** chart-ready bounded Factor Rule time-series read operation in existing calculation owner. Not a new service.

`REMOVE from target design` rejects a proposed architecture; it does not establish that any matching source file exists. Actual retirement uses document 07's path/symbol/caller ledger and Roadmap §4: migrate callers, verify behavior and remove superseded code/registrations/dependencies before the owning feature closes. Preserve supported ECharts/Recharts paths, schema readers, installed pins and the consumed Registry projection. Neither “cleanup later” nor an error fallback to the old implementation satisfies consolidation.

## 7. Clean implementation sequence

The numbered list below groups obligations, not a global serial schedule. [Document 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) defines parallel contract streams, independently runnable modules and one writer for each shared file. Freeze each consumed boundary under [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract), then integrate ready slices with their own retirement evidence.

1. Registry/data-owner inventory: map active Widget to Registry entry, WidgetSpec, renderer, source/query and existing owner operation.
2. Registry release sync: pin/generate frontend projection and align backend/OpenClaw validators to same version/checksum.
3. Widget resolver: reuse the existing resolution responsibility, migrate legitimate switch behavior, remove fabricated defaults and delete the superseded dispatch after parity within the same package.
4. Workspace factory: extract strategy-specific views from Winner Branch into templates behind existing view_factory.
5. Factor series: add chart-ready read to existing Factor Rule owner; UI compiles to factor_rule_v1; preserve research artifact flow.
6. Required Vega integration: release compatible ChartSpec/schema extensions and render composed/interactive views through the existing Agora entry point. Keep ECharts/Recharts routing for existing views.
7. Required Plugin Runtime: implement reviewed, pinned module loading and host lifecycle/data/event/cleanup/revocation contracts through A3/D1 and Workspace.
8. Required Library: implement private save/collection, publish/share/search/install/import and exact version update/rollback using the existing proposal/revision flow.
9. Cross-capability acceptance: validate a saved Vega Widget and a reviewed plugin through Library install/upgrade/revoke journeys, including recipient entitlements, compatibility and bounded resource cleanup. All three are completion requirements; dependency order is not scope deferral.

## 8. Architecture debt to avoid

1. Treating frontend Registry snapshot as a second independently maintained Catalog.
2. Adding WidgetDataBinding store beside WidgetSpec.
3. Calling OpenClaw/MCP for ordinary chart refresh.
4. Creating a second indicator AST/evaluator.
5. Turning proposal generator into a new service rather than generalizing its factory.
6. Confusing D1 proposal/release process with an existing production plugin runtime.
7. Treating Registry entry count as proof of complete data implementation.
8. Removing old switch/snapshot before replacement is proven and imports are migrated.
9. Treating Library visibility as data or executable-code permission.
10. Treating architecture reuse, phased rollout or pending implementation as grounds to remove the approved three-feature scope.
11. Calling a plugin sandboxed merely because its reviewed code runs in the same browser origin.
12. Automatically floating installed versions to an author's latest publication.
13. Calling conceptual interfaces a completed SD while types, route/storage names, concurrency or errors remain undecided for their consumers.
14. Giving several agents write ownership of the same registry, host, service/store, generated types or lockfile, or creating a second entry point to avoid integration conflicts.
15. Reporting feature completion while superseded code, writer, route registration or failure fallback remains active without a bounded compatibility reason.

## 9. Pinned source links

- [Pantheon merge baseline](https://github.com/ajoe734/pantheon/commit/29f8b9161e163bf97c978645ef150d42a787be9e)
- [execute-plans baseline](https://github.com/ajoe734/execute-plans/commit/3a082b207e9fdb615501d25099a1f3c6036f8f85)
- [Agora Registry](https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/registry.ts)
- [Agora ChartSpecRenderer](https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/widgets/ChartSpecRenderer.tsx)
- [Agora WorkspaceGridEditor](https://github.com/ajoe734/execute-plans/blob/3a082b207e9fdb615501d25099a1f3c6036f8f85/src/agora/trading-room/WorkspaceGridEditor.tsx)
- [Pantheon WidgetSpec v2](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/specs/agora/v2/widget_spec_v2.schema.json)
- [Factor Rule](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/registry/factor_rule.py)
- [StrategySpec conversion](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/research/strategy_spec/conversion.py)
- [Agora Servant tools](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/bff/agora/servant/data_tools.py)
- [Persona policy](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/control-plane/persona/persona_policy_resolver.py)
- [Persona OpenClaw sync](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/integrations/openclaw/persona_agent_sync.py)
- [Persona OODA runtime](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/integrations/openclaw/persona_ooda_runtime.py)
- [Workspace proposal generator](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/integrations/openclaw/skills/agora/trading_room_workspace/skill.py)
- [Persona tool broker](https://github.com/ajoe734/pantheon/blob/29f8b9161e163bf97c978645ef150d42a787be9e/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [OpenClaw runtime architecture](https://github.com/openclaw/openclaw/blob/main/docs/agent-runtime-architecture.md)
- [OpenClaw agent concept](https://github.com/openclaw/openclaw/blob/main/docs/concepts/agent.md)
- [OpenClaw session concept](https://github.com/openclaw/openclaw/blob/main/docs/concepts/session.md)
