# Agora Visualization & Pantheon Analytics OSS Audit

- Current revision: 2.0 architecture consolidation
- Original audit date: 2026-12-07
- Architecture source baselines: Pantheon 29f8b9161e163bf97c978645ef150d42a787be9e; execute-plans 3a082b207e9fdb615501d25099a1f3c6036f8f85

## Start here

This design pack has two related concerns: OSS selection/dependency ownership, and the actual Agora/Pantheon/OpenClaw architecture for individualized Widgets and analytics.

For system architecture, read 00_INDEX.md, SA v2.0, SD v2.0, Roadmap v2.0 and 05_ARCHITECTURE_DEEP_RESEARCH.md.

## Architecture decision

The platform already has the main foundations. Do not add a second Widget Catalog, WidgetDataBinding model, Workspace Compiler service, Indicator DSL/evaluator, generic Capability Manager or Persona runtime.

- Agora owns workspace, Widget product, rendering and trader-facing Servant experience.
- Pantheon owns source/data, Factor Rule calculation, research workers, artifacts and autonomous Persona policy.
- OpenClaw owns agent loop, sessions, tool wiring and runtime execution.
- Normal Widget refresh follows Agora application/BFF path to existing Pantheon data/calculation owners; it does not route through OpenClaw/MCP.
- Extend existing Workspace Proposal Generator view_factory.
- Compile indicator authoring to existing factor_rule_v1; add only a narrow chart-ready time-series read contract.
- Keep ECharts/Recharts. Vega-Lite is conditional on an actual view requirement not expressible through ChartSpec/ECharts.
- D1 is an existing proposal/review/release pipeline; it does not imply a general production Plugin Runtime already exists.

## OSS inventory and selection

| OSS | Ownership / role | Decision |
|---|---|---|
| ECharts | Agora renderer | Keep; use existing Custom Series for missing visual primitives |
| Recharts | Agora renderer | Keep for existing standard charts |
| Vega-Lite | Agora renderer adapter | Defer unless a real ChartSpec/ECharts gap exists |
| Lightweight Charts | Agora renderer candidate | Defer unless ECharts fails a defined product requirement |
| Plotly.js | Browser renderer | Defer; Python Plotly in research dependencies does not establish frontend need |
| vectorbt / statsmodels / QuantLib / Qlib | Pantheon research worker libraries | Keep existing adapters; upgrades require independent compatibility tasks |
| TA-Lib | Pantheon calculation candidate | Only evaluate for a concrete missing indicator after parity comparison |
| Polars / DuckDB | Pantheon data processing candidates | Do not add without measured workload need |

The recurring OSS inventory remains under existing OSS-A. Its current evidence does not establish complete execute-plans npm-lock coverage; extend the existing handoff/owner scope rather than creating a second scheduler.

## Existing design authorities

- Dynamic UI: docs/04/agora_design_pack_dynui_2026-06-28/
- A3 Registry and ChartSpec: docs/04/pantheon_agora_cross_repo_2026-06-20/design-closure/A3_widget_registry_and_chart_grammar_spec.md
- D1 Widget Plugin Pipeline: docs/04/pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md
- Persona Tool Autonomy: docs/04/pantheon_persona_tool_autonomy_2026-12-01/

Revision 2.0 architecture documents supersede conflicting recommendations in revision 1.0. They do not supersede frozen A3/D1/Dynamic UI/Persona contracts.
