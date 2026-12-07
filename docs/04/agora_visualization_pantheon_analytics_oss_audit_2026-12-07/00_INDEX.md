# Agora Dynamic Visualization & Pantheon Analytics OSS — Design Pack

- Current revision: 2.2 — SD completion, source retirement and parallel agent delivery
- Date: 2026-12-07
- Source review baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`
- Status: documentation and implementation plan; source baselines do not prove feature implementation or hosted acceptance

## Documents

| Document | Purpose |
|---|---|
| [OSS Audit](./README.md) | Dependency ownership and scope overview |
| [SA v2.2](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md) | System ownership, target topology and formal product scope |
| [SD v2.2](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) | Canonical contracts, data resolution, Vega adapter, Plugin Runtime, migration and concrete SD completion criteria |
| [Roadmap v2.2](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md) | Required work packages, mandatory deletion, dependencies and end-to-end acceptance |
| [Upstream Release & Task Reconciliation](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) | Recorded release evidence and existing OSS-A/Numba ownership |
| [Architecture Deep Review](./05_ARCHITECTURE_DEEP_RESEARCH.md) | Pinned source findings, overlap matrix and implementation gaps |
| [Scope Decision & Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) | Scope correction ADR; personal/private Library, publication, install, sharing, import and version lifecycle |
| [Existing Entry Points & Retirement](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) | Verified source paths/symbols/API/client/store map; concrete consolidation and deletion ledger |
| [Agent Work Packages & Dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) | Parallel SD/implementation task cards, contract freezes, exclusive file writers, integration and worker prompt |

## Binding decisions

1. Agora owns trader-facing workspace, Widgets, chart rendering, Plugin Runtime and Widget / Workspace Template Library.
2. Pantheon owns governed data, Factor Rule calculation, research, artifacts and autonomous Persona policy.
3. OpenClaw owns agent runtime, sessions, tool wiring and agentic execution. Ordinary Widget refresh uses the application/BFF data path.
4. Trader-facing Agora Servant and autonomous Pantheon Persona remain distinct roles. Traders see Agora product language, never Pantheon internal identities.
5. Existing A3 Registry, WidgetSpec, ChartSpec and DashboardRecipe remain canonical. Library collections/listings/installations are user lifecycle metadata referencing these objects, not a second definition registry.
6. Existing Workspace Proposal Generator and `view_factory` are extended; no generic Workspace Compiler service or duplicate recipe store.
7. Existing `factor_rule_v1` remains the canonical calculation grammar. Add a bounded chart-series read through its existing owner; do not create another DSL/evaluator.
8. **Vega-Lite integration is a required deliverable.** It extends ChartSpec and the existing Agora renderer; ECharts/Recharts remain supported. Integration is not contingent on proving those engines incapable.
9. **Widget Plugin Runtime is a required deliverable.** Implement reviewed, pinned modules in the existing Workspace runtime and D1 release process; D1 documentation alone is not an implemented runtime.
10. **Widget Library and Workspace Template Library are required deliverables.** Include personal collection, private configurations, search, installation/reuse, sharing/publication, export/import, exact version pins, explicit upgrades and rollback.
11. Commercial marketplace payments, commissions, settlement and paid billing/subscriptions remain deferred. Browsing, publishing, sharing, import and non-commercial use are in scope.
12. No new service or parallel domain authority is authorized. New schema versions, runtime adapters and bounded Library metadata belong to existing owners.
13. Each business operation has one authoritative implementation/current writer. Manual, Servant and Library callers use the applicable existing operation; distinct capabilities may have distinct endpoints.
14. Delete code and registrations superseded by each feature after verified caller migration, before its work package closes. Keep supported readers/pins and justified shared dependencies; no active retired-path fallback or unowned cleanup promise.
15. Complete exact schema/type/API/storage/concurrency/error decisions under SD §14 before handing a boundary to its consumers. Freeze independent contracts separately so parallel modules need not wait for a global SD completion barrier.
16. Use document 08's exclusive write ownership and ready-slice integration. The cards decompose existing work; they do not create TaskIDs, a second fleet or another dispatcher.

## Revision 2.1 correction

Revision 2.0 correctly removed duplicate architecture, but incorrectly used that consolidation rationale to defer three requested product capabilities. This revision separates **scope commitment** from **implementation readiness**: all three capabilities must be delivered, while production activation still requires compatible contracts, implementation, testing and ordinary release acceptance.

The work packages are sequencing, not permission to stop after the data resolver. The roadmap's completion criteria include Vega rendering, plugin lifecycle and a Library publish/install/import/upgrade/revoke journey. This revision changes documentation only; no package, runtime, deployment, task dispatch or trading authority is changed by the document update.

Revision 2.1 supersedes conflicting scope statements in revisions 1.0 and 2.0. Existing A3, D1, Dynamic UI, Factor Rule and Persona authorities remain intact; proposed schema changes go through their existing release process.

## Revision 2.2 completion and execution contract

The v2.1 pack established product scope and target semantics, but still contained conceptual interfaces and unselected storage/API decisions. It was input for SD completion, not a fully specified implementation contract. Revision 2.2 adds concrete completion records, an exact existing-source map and parallel task cards so workers can finish those decisions without creating another architecture.

The initial source-backed consolidation targets include `WorkspaceGridEditor.getWidgetData`, fabricated candidate defaults and two independent frontend `ChartSpecV1` declarations with `payload`/`params` drift. Document 07 distinguishes verified current code, missing target contracts, supported compatibility and rejected design concepts. No product code has been deleted by this documentation revision.

The source map additionally inspects Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d`; the original audit and frontend baselines above remain historical evidence. Execution must refresh the actual branch and consumers. SD finalization and runtime integration remain required work; publication of this ten-file pack does not claim implementation, deployment or hosted acceptance.
