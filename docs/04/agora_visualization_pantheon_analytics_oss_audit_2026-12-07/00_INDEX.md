# Agora Dynamic Visualization & Pantheon Analytics OSS — Design Pack

- Current revision: 2.0 — architecture consolidation
- Date: 2026-12-07
- Source baselines: Pantheon 29f8b9161e163bf97c978645ef150d42a787be9e; execute-plans 3a082b207e9fdb615501d25099a1f3c6036f8f85
- Status: proposed consolidated SA/SD; implementation tasks must use existing ownership and TaskStore process

## Documents

| Document | Purpose |
|---|---|
| [OSS Audit](./README.md) | OSS selection and release/task reconciliation |
| [SA v2.0](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md) | System ownership, domain authority, reuse decisions and target topology |
| [SD v2.0](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) | Existing WidgetSpec data path, Factor Rule series, workspace factory and runtime contracts |
| [Roadmap v2.0](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md) | Implementation-first work packages and acceptance |
| [Architecture Deep Review](./05_ARCHITECTURE_DEEP_RESEARCH.md) | Source-based findings, overlap matrix, call paths and evidence |
| [Upstream Release & Task Reconciliation](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) | OSS releases and existing OSS-A/Numba task states |

## Binding decisions

1. Agora owns trader-facing workspace, Widgets, chart rendering and presentation.
2. Pantheon owns governed data, Factor Rule calculation, research, artifacts and autonomous Persona policy.
3. OpenClaw owns agent runtime, sessions, tool wiring and agentic execution; it is not the chart renderer or application data plane.
4. Trader-facing Agora Servant and autonomous Pantheon Persona are distinct roles.
5. Existing A3 Registry, WidgetSpec, ChartSpec and DashboardRecipe remain canonical; no second Widget Catalog or WidgetDataBinding authority.
6. Existing Workspace Proposal Generator and view_factory are extended; no generic Workspace Compiler service.
7. Existing factor_rule_v1 remains canonical calculation grammar; no second Indicator DSL/evaluator.
8. Ordinary Widget refresh uses Agora application/BFF path and existing data/calculation owners, not OpenClaw/MCP.
9. Existing Research Worker, StrategySpec and StrategyArtifact remain formal research path.
10. Vega-Lite and general Plugin Runtime are conditional/deferred, not prerequisites.
11. No new service is authorized by this design pack. A new deployment unit requires separate architecture justification.
12. Magic Ring remains: traders see Agora product language, never Pantheon internal identities.

## Revision 2.0 summary

Revision 2.0 corrects earlier language that could authorize parallel abstractions. Four actual convergence gaps are identified:
- WidgetSpec source/query is not yet the complete runtime data path; Agora still has a Widget-type data switch.
- Frontend Registry must remain a projection of one A3 Registry release/checksum.
- Workspace Proposal generation should generalize existing view_factory, not become a new compiler service.
- Factor Rule needs a chart-ready time-series read contract; it does not need a second Indicator DSL.

See Architecture Deep Review for evidence and source-baseline caveats.
