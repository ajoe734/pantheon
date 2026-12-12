# Agora Visualization & Pantheon Analytics OSS Audit

- Current revision: 2.3 — corrected architecture and executable task/PR dependencies
- Revision date: 2026-12-08
- Original source audit date: 2026-12-07
- Original audit baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`; current correction pins are recorded in documents 07/09

## Start here

Read the [design index](./00_INDEX.md), [SA](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [roadmap](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md), and [scope decision / Library contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md). The [deep review](./05_ARCHITECTURE_DEEP_RESEARCH.md) records the inspected source; the [release addendum](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) records dependency/task evidence at the audit snapshot.

For worker execution, read the [verified entrypoint and retirement map](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) and [actual task/PR dependency plan](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md). [SD §14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md#14-sd-completion-and-canonical-operation-contract) lists the concrete API/schema/storage/error/concurrency evidence required before each boundary is consumed. Specified target contracts do not mean their generated artifacts, implementation or deployment already exist.

Revision 2.3 starts with [the correction decisions](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md). Five `SD_FREEZE_*` files define Schema/Registry, Data/Factor, Library, [Vega-Lite](./SD_FREEZE_VEGA_LITE.md) and [Plugin Runtime](./SD_FREEZE_PLUGIN_RUNTIME.md). Their contradictory examples and unsafe frozen assumptions are corrected in place, including the two freezes added in existing PR #8587. Module and wiring work travels through real task-owned PRs and `depends_on`, not an assumed patch-request channel.

## Implementation verification

The latest [2026-12-09 progress recheck](./12_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-09.md) verifies Pantheon `341f2bc0` and execute-plans `38ec85d2` after 13 related BE and 4 FE merges. It credits real Repository/UoW, Data V2, numeric/PIT, process/cache, Registry and status-lease repairs, then records the remaining production-ingress, provider/grant, plugin-artifact/module, Library replay/quota/index and acceptance gaps. Verification includes real PostgreSQL 16.2, a 260,000-row search plan, actual local HTTP/ASGI paths, source-pinned frontend modules and a read-only live probe (`exit 1`, `accepted=no`). The hosted pair is still mixed and deployment stops before the switch. Source merge, local tests, deployment and acceptance are reported separately.

The historical [2026-12-08 evening progress recheck](./11_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-08.md) tests Pantheon `3c188663` and execute-plans `1f228445`, including the then-newly merged Factor, normalized Library, Vega, plugin wiring and Library UI changes. It records 703 existing product cases passing and 73 additional cases producing 38 passes and 35 failures. Those failures are not asserted to persist unchanged after the 2026-12-09 repairs. These are selected fixed-source checks, not full-repository or hosted acceptance.

The [2026-12-08 implementation verification](./10_IMPLEMENTATION_VERIFICATION_2026-12-08.md) publishes the fixed-source report and reproducible evidence. Read its publication note first: Factor #8605 merged after the test snapshot and Library #8606 was open at the publication readback. Historical tests do not prove the newer dev head passes.

## Approved architecture and product scope

Agora owns the trader workspace, chart rendering, plugin lifecycle and Library experience. Pantheon owns governed source data, Factor Rule calculation, research/artifacts and autonomous Persona policy. OpenClaw owns agent runtime/session/tool wiring. Ordinary Widget refresh follows the existing application/BFF path to data/calculation owners.

The platform already has the main authorities. Extend A3 Registry / WidgetSpec / ChartSpec, D1 and Dynamic UI; keep one definition authority, one proposal/revision lifecycle and the canonical `factor_rule_v1` calculation grammar. Library collection, publication and installation metadata reference those objects and use existing owners. The Library is not a replacement Registry, and a saved personal Widget is not automatically a new global component type.

Keep one authoritative implementation/current writer per business operation while allowing cohesive modules and independent repositories within the same BFF. Library must use normalized Postgres records and a transaction-aware Workspace Revision port. Each feature includes migration and removal of replaced paths. The inspected frontend has already removed `getWidgetData` and the hand-written duplicate V1 type; correct its remaining source/query identity and versioned interaction mapping. Supported readers remain bounded compatibility, not a reason to preserve redundant renderer implementations indefinitely.

| Required deliverable | Concrete scope | Existing integration point |
|---|---|---|
| Vega-Lite | Declarative layered/composed views, permitted interactions, compiled rendering, cleanup and saved-recipe compatibility | Versioned ChartSpec extension and Agora ChartSpecRenderer |
| Widget Plugin Runtime | Reviewed module loading, exact version/digest pin, lifecycle, host data/event adapters, errors, disable/revoke and resource budgets | Existing Workspace/A3 owners; WP-7 implements the missing D1-governed stages |
| Widget / Workspace Template Library | Personal/private collection, browse/search, publish/share, install/reuse, export/import, exact pins, explicit update and rollback | Existing WidgetSpec / DashboardRecipe / Workspace revisions plus bounded lifecycle metadata |

These are formal implementation deliverables. Choice of renderer for an individual view does not reopen their scope. Production activation follows tested contract/runtime readiness; this documentation PR does not claim that the features are already running.

Commercial payments, commissions, settlement and paid billing/subscriptions remain deferred. Non-commercial sharing, publishing and installation are included.

## OSS inventory and selection

| OSS | Ownership / role | Decision |
|---|---|---|
| ECharts | Agora renderer | Keep; use existing capabilities and Custom Series where appropriate |
| Recharts | Existing Agora and other frontend callers | Stop new Agora assignments; migrate the used subset with parity and retire its Agora path. Remove the package only after remaining UI/Management consumers have migrated under their owners |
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

Revision 2.1's required feature scope remains binding. Revision 2.3 corrects storage/evaluator/release assumptions, fixes conflicting contracts and aligns work decomposition with the existing supervisor. P0 data correctness, bounded CPU and normalized storage precede dependent activation; Vega and the plugin host remain required. No product code, package lock, deployment or task-state changes are included in this documentation update.
