# Agora Dynamic Visualization & Pantheon Analytics OSS — Design Pack

- Version: 1.0
- Date: 2026-12-07
- Status: architecture decision and repository audit draft; not yet merged or accepted
- Parent design authorities:
  - `docs/04/agora_design_pack_dynui_2026-06-28/`
  - `docs/04/pantheon_agora_cross_repo_2026-06-20/design-closure/A3_widget_registry_and_chart_grammar_spec.md`
  - `docs/04/pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md`
  - `docs/04/pantheon_persona_tool_autonomy_2026-12-01/`

## Documents

| Document | Purpose |
|---|---|
| [OSS Audit](./README.md) | Current code/manifests/locks and upstream OSS findings |
| [SA — Architecture & Ownership](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md) | Product boundaries, invisible capability plane, design decisions |
| [SD — Runtime & Contracts](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) | Widget/indicator/data/research contracts, execution and security lifecycle |
| [Roadmap & Acceptance](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md) | Work packages, dependencies, acceptance gates and non-goals |\n| [Upstream Release & Task Reconciliation](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) | Official release updates, existing OSS-A/Numba task states and corrected adoption decisions |

## Binding decisions

1. Agora owns the trader-facing product, workspace, Widget Catalog, Widget SDK, rendering and presentation versions.
2. Pantheon owns the hidden data, analytics, research, worker, governance and capability services.
3. The trader, front-end human operator and trader-facing Persona must not be shown Pantheon branding, service names, internal URLs, MCP names, or internal architecture.
4. Existing Dynamic UI, A3 ChartSpec, D1 plugin pipeline and existing research OSS adapters are extended; they are not reimplemented.
5. ECharts and Recharts remain the current renderers. Vega-Lite is a controlled candidate adapter, not an unconditional platform dependency.
6. OSS upgrades and new runtime dependencies require the existing OSS-A process and scoped compatibility evidence. Do not create a second OSS scheduler or parallel task fleet.
7. No arbitrary AI-generated JavaScript/React/HTML, iframe or remote executable code may run in a trader's workspace.
8. A Widget may be an Agora product asset while consuming a Pantheon capability. Product ownership and computation ownership are separate.
9. Research results remain non-executable artifacts until the existing independent strategy governance and execution approval path says otherwise.
10. This pack is a design/audit deliverable. It does not authorize package upgrades, production deployment, tool permission expansion, or capital-affecting actions.

## Current delivery status

The documents are stored on branch `docs/oss-visualization-analytics-audit-20261207`. They have not been merged to `dev`, and no new canonical implementation task has been created by this design pack. The existing OSS-A inventory/weekly compatibility workflow remains the owner of recurring OSS inventory.
