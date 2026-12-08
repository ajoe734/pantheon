# Agora Visualization & Pantheon Analytics OSS Audit

- Current revision: 2.3 — P0 remediation gate, Vega/Plugin freezes, normalized Library persistence, and serialized TaskStore delivery
- Original source audit date: 2026-12-07; v2.3 live reconciliation: 2026-12-08
- Source review baselines: Pantheon `ead9b7c60` (audit `29f8b9161e163bf97c978645ef150d42a787be9e`); execute-plans `03484ef46` (audit `3a082b207e9fdb615501d25099a1f3c6036f8f85`)

## Start here

Read the [design index](./00_INDEX.md), [SA](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [roadmap](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), and [scope decision / Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md). The [deep review](./05_ARCHITECTURE_DEEP_RESEARCH.md) records the inspected source; the [release addendum](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) records dependency/task evidence at the audit snapshot.

For worker execution, also read the [verified entrypoint and retirement map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) and [parallel agent task cards](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md). [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract) lists the exact API/schema/storage/error/concurrency decisions required before each contract is consumed. The pack provides bounded work to complete SD; conceptual examples do not mean those contracts are already fully specified or implemented.

## Approved architecture and product scope

Agora owns the trader workspace, chart rendering, plugin lifecycle and Library experience. Pantheon owns governed source data, Factor Rule calculation, research/artifacts and autonomous Persona policy. OpenClaw owns agent runtime/session/tool wiring. Ordinary Widget refresh follows the existing application/BFF path to data/calculation owners.

The platform already has the main authorities. Extend A3 Registry / WidgetSpec / ChartSpec, D1 and Dynamic UI; keep one definition authority, one proposal/revision lifecycle and the canonical `factor_rule_v1` calculation grammar. Library collection, publication and installation metadata reference those objects and use existing owners. The Library is not a replacement Registry, and a saved personal Widget is not automatically a new global component type.

Keep one authoritative implementation and current writer per business operation. All relevant callers converge on it, and each feature includes verified migration and deletion of the old code/registrations it replaces. In particular, consolidate the source-backed legacy `getWidgetData` path and duplicate ChartSpec types; retain supported renderers, version readers and required runtime projections. Parallel work follows per-contract freezes and exclusive shared-file writers, with integration and cleanup in each ready slice.

| Required deliverable | Concrete scope | Existing integration point |
|---|---|---|
| Vega-Lite | Declarative layered/composed views, permitted interactions, compiled rendering, cleanup and saved-recipe compatibility | Versioned ChartSpec extension and Agora ChartSpecRenderer |
| Widget Plugin Runtime | Reviewed module loading, exact version/digest pin, lifecycle, host data/event adapters, errors, disable/revoke and resource budgets | Existing Workspace runtime, A3 Registry and D1 pipeline |
| Widget / Workspace Template Library | Personal/private collection, browse/search, publish/share, install/reuse, export/import, exact pins, explicit update and rollback | Existing WidgetSpec / DashboardRecipe / Workspace revisions plus bounded lifecycle metadata |

These are formal implementation deliverables. Choice of renderer for an individual view does not reopen their scope. Production activation follows tested contract/runtime readiness; this documentation PR does not claim that the features are already running.

Commercial payments, commissions, settlement and paid billing/subscriptions remain deferred. Non-commercial sharing, publishing and installation are included.

## OSS inventory and selection

| OSS | Ownership / role | Decision |
|---|---|---|
| ECharts | Agora renderer | Keep; use existing capabilities and Custom Series where appropriate |
| Recharts | Agora renderer (`TEMP_COMPAT` → `MIGRATE_DELETE`) | Migrate `line`/`area`/`bar` callers to lazy-loaded ECharts / Vega-Lite and remove `recharts` 2.15.4 before program acceptance (avoiding 4 parallel renderers) |
| Vega-Lite / Vega | Agora renderer adapter | Integrate as formal scope; pin a compatible compiler/runtime/interpreter set in the implementation lock and enforce the SD subset |
| Lightweight Charts | Optional specialized financial renderer candidate | Evaluate only for a measured product requirement; not a prerequisite for this scope |
| Plotly.js | Optional browser renderer | No addition authorized merely by Python Plotly usage in research |
| vectorbt / statsmodels / QuantLib / Qlib | Pantheon research worker libraries | Keep existing adapters; upgrades use existing compatibility and delivery owners |
| TA-Lib | Calculation candidate | Evaluate only for a concrete missing indicator with parity evidence |
| Polars / DuckDB | Data processing candidates | Evaluate only against a measured workload need |

The recurring OSS inventory stays with existing OSS-A. Its inspected evidence does not establish full execute-plans npm lock coverage. Extend that owner's frontend handoff for Vega and plugin bundles; do not add a second scheduler. Release numbers in the addendum are recorded observations, not an instruction to install the latest version without compatibility checks.

## Existing design authorities

- [Dynamic UI](../agora_design_pack_dynui_2026-06-28/README.md)
- [A3 Registry and ChartSpec](../pantheon_agora_cross_repo_2026-06-20/design-closure/A3_widget_registry_and_chart_grammar_spec.md)
- [D1 Widget Plugin Pipeline](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md)
- [Persona Tool Autonomy](../pantheon_persona_tool_autonomy_2026-12-01/04_CAPABILITY_AND_TOOL_CONTRACTS.md)

Revision 2.1's scope correction remains binding; revision 2.2 added SD completion and retirement gates; **revision 2.3** reconciles the pack against live `origin/dev` code, closes all 5 SD freezes (including Vega-Lite and Plugin Runtime), establishes the P0 remediation gate (`P0-1`..`P0-5`) ahead of WP-5/WP-7, decouples Library relational persistence from the legacy `trading_room_store_state` JSONB blob, and re-sequences TaskStore `depends_on` chains. No product code or deployment state is changed by this documentation PR.
