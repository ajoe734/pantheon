# Agora Dynamic Visualization & Pantheon Analytics OSS — Design Pack

## 2026-12-15 implementation follow-up

The [delivery work-package index](../pantheon_delivery_work_packages_2026-12-15/00_README.md) and [G01–G04 / F01–F06 specifications](../pantheon_delivery_work_packages_2026-12-15/02_AGORA_FRONTEND_TASKS.md) pin the current remaining work to Pantheon `3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad` and execute-plans `ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`. They preserve these SA/SD/freeze authorities and existing task chains; they do not create a second dispatcher or claim hosted acceptance.

The follow-up specifies the shared approved-version resolver, formal Plugin graph/ABI admission, Library lifecycle and hosted journeys, bounded index updates, Factor cancellation and data-version boundaries. The [deletion register](../pantheon_delivery_work_packages_2026-12-15/04_ENTRYPOINT_AND_DELETION_REGISTER.md) records actual dead-code removal and the remaining migration-dependent retirements. In particular, the current Library freeze requires revoked/unlisted search rows to be deleted synchronously in the source transaction; any incompatible alternative needs an explicit decision from the original WP8/SD owner before implementation.

## Original design baseline

- Current revision: 2.3 — corrected storage, calculation, contract and task/PR design
- Date: 2026-12-08
- Original audit baselines: Pantheon `29f8b9161e163bf97c978645ef150d42a787be9e`; execute-plans `3a082b207e9fdb615501d25099a1f3c6036f8f85`; current correction pins appear in the revision 2.3 section
- Status: documentation and implementation plan; source baselines do not prove feature implementation or hosted acceptance

## Documents

| Document | Purpose |
|---|---|
| [OSS Audit](./README.md) | Dependency ownership and scope overview |
| [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md) | Domain ownership independent of class/store layout; renderer convergence and formal product scope |
| [SD v2.3](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) | Correct data identity, bounded versioned Factor semantics, renderer/plugin contracts and concrete SD closure |
| [Roadmap v2.3](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md) | P0 correction order, required features, task-owned wiring/retirement and acceptance |
| [Upstream Release & Task Reconciliation](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) | Recorded release evidence and existing OSS-A/Numba ownership |
| [Architecture Deep Review](./05_ARCHITECTURE_DEEP_RESEARCH.md) | Pinned source findings, overlap matrix and implementation gaps |
| [Scope Decision & Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) | Scope correction ADR; personal/private Library, publication, install, sharing, import and version lifecycle |
| [Existing Entry Points & Retirement](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) | Verified source paths/symbols/API/client/store map; concrete consolidation and deletion ledger |
| [Agent Work Packages & Dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) | Existing TaskStore dependencies, extension seams, component PRs and thin wiring/retirement PRs |
| [Design Corrections & Delivery Plan](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md) | Verified findings, corrections to prior assumptions, one resolution per disputed contract and implementation priorities |
| [Schema / Registry Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md) | Authoritative checksum, bundle, ChartSpec/WidgetSpec version and interaction representation |
| [Data / Factor Freeze](./SD_FREEZE_DATA_FACTOR.md) | Authoritative source/query request, numerical validity, PIT and bounded execution contracts |
| [Library Persistence Freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md) | Authoritative normalized Repository, same-database transaction, Library API and migration contracts |
| [Vega-Lite Freeze](./SD_FREEZE_VEGA_LITE.md) | Supported compiler subset, CSP, lifecycle, measured bundle budgets and renderer retirement |
| [Plugin Runtime Freeze](./SD_FREEZE_PLUGIN_RUNTIME.md) | Missing D1 implementation stages, trusted build/host ABI, release identity and bounded revocation |

## Binding decisions

1. Agora owns trader-facing workspace, Widgets, chart rendering, Plugin Runtime and Widget / Workspace Template Library.
2. Pantheon owns governed data, Factor Rule calculation, research, artifacts and autonomous Persona policy.
3. OpenClaw owns agent runtime, sessions, tool wiring and agentic execution. Ordinary Widget refresh uses the application/BFF data path.
4. Trader-facing Agora Servant and autonomous Pantheon Persona remain distinct roles. Traders see Agora product language, never Pantheon internal identities.
5. Existing A3 Registry, WidgetSpec, ChartSpec and DashboardRecipe remain canonical. Library collections/listings/installations are user lifecycle metadata referencing these objects, not a second definition registry.
6. Existing Workspace Proposal Generator and `view_factory` are extended; no generic Workspace Compiler service or duplicate recipe store.
7. Existing `factor_rule_v1` remains the canonical calculation grammar. Add a bounded chart-series read through its existing owner; do not create another DSL/evaluator.
8. **Vega-Lite integration is a required deliverable.** Use ECharts for the converged general chart path and Vega for its declared composition cases. Existing Recharts views migrate with parity and bounded compatibility; permanent parallel support is not the goal.
9. **Widget Plugin Runtime is a required deliverable.** D1 is governing design, not an existing executable pipeline. Deliver its missing proposal/review, CI/build allowlist, host and activation/revocation steps using existing repository/release mechanisms. Plugins reuse approved engines.
10. **Widget Library and Workspace Template Library are required deliverables.** Include personal collection, private configurations, search, installation/reuse, sharing/publication, export/import, exact version pins, explicit upgrades and rollback.
11. Commercial marketplace payments, commissions, settlement and paid billing/subscriptions remain deferred. Browsing, publishing, sharing, import and non-commercial use are in scope.
12. No new microservice or parallel domain authority is authorized. This does not bind implementation to one class/store: Library uses a separate normalized Postgres Repository and narrow Workspace Revision port within the same BFF/database/schema, sharing one transaction for cross-domain mutations.
13. Each business operation has one authoritative implementation/current writer. Manual, Servant and Library callers use the applicable existing operation; distinct capabilities may have distinct endpoints.
14. Delete code and registrations superseded by each feature after verified caller migration, before its work package closes. Keep supported readers/pins and justified shared dependencies; no active retired-path fallback or unowned cleanup promise.
15. Complete exact schema/type/API/storage/concurrency/error decisions under SD §14 before handing a boundary to its consumers. Freeze independent contracts separately so parallel modules need not wait for a global SD completion barrier.
16. Use actual task-owned PRs and TaskStore `depends_on`. Merge required extension seams first; order shared-file wiring PRs by producer dependencies, with migration/deletion in each slice. `auto_integrator` merges reviewed PRs and does not write missing code. There is no patch-inbox handoff or second dispatcher.
17. Correct data identity, Factor timestamp/PIT/null semantics and CPU admission, and normalized Library storage are P0 before their dependent capabilities activate. Renderer modules can develop against specified contracts in parallel; fixtures are not live-data evidence.

## Revision 2.1 correction

Revision 2.0 correctly removed duplicate architecture, but incorrectly used that consolidation rationale to defer three requested product capabilities. This revision separates **scope commitment** from **implementation readiness**: all three capabilities must be delivered, while production activation still requires compatible contracts, implementation, testing and ordinary release acceptance.

The work packages are sequencing, not permission to stop after the data resolver. The roadmap's completion criteria include Vega rendering, plugin lifecycle and a Library publish/install/import/upgrade/revoke journey. This revision changes documentation only; no package, runtime, deployment, task dispatch or trading authority is changed by the document update.

Revision 2.1 supersedes conflicting scope statements in revisions 1.0 and 2.0. Existing A3, D1, Dynamic UI, Factor Rule and Persona authorities remain intact; proposed schema changes go through their existing release process.

## Revision 2.2 completion and execution contract

The v2.1 pack established product scope and target semantics, but still contained conceptual interfaces and unselected storage/API decisions. It was input for SD completion, not a fully specified implementation contract. Revision 2.2 adds concrete completion records, an exact existing-source map and parallel task cards so workers can finish those decisions without creating another architecture.

The initial source-backed consolidation targets include `WorkspaceGridEditor.getWidgetData`, fabricated candidate defaults and two independent frontend `ChartSpecV1` declarations with `payload`/`params` drift. Document 07 distinguishes verified current code, missing target contracts, supported compatibility and rejected design concepts. No product code has been deleted by this documentation revision.

The source map additionally inspects Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d`; the original audit and frontend baselines above remain historical evidence. Execution must refresh the actual branch and consumers. SD finalization and runtime integration remain required work; publication of this ten-file pack does not claim implementation, deployment or hosted acceptance.

## Revision 2.3 correction

The 2026-12-08 review is pinned to Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e` and execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`. The pack now contains sixteen files, including five coordinated freezes and document 09. This follow-up is consolidated into the existing [PR #8587](https://github.com/ajoe734/pantheon/pull/8587), retaining and correcting its new Vega/Plugin freezes rather than creating a competing delivery. Read document 09 first for historical observations, implemented improvements and remaining target work.

The v2.2 guidance over-constrained owner reuse to an existing store and used an integration handoff that the supervisor does not implement. Subsequent freezes also disagreed on wire formats and froze unsafe numerical/time semantics. Revision 2.3 corrects those requirements in place. It acknowledges that the old data switch and duplicated hand-written ChartSpec V1 type have been removed in source; their remaining source/query and newer interaction-version defects still need repair.

The five freezes have distinct contract authority, not competing definitions. Registry checksum is prefixed SHA-256 over exact file bytes; new interactions use versioned `params`; the new query variant carries `data_source_id + query`; one complete bundle releases all schema groups; and one real task chain owns Alias A retirement. No document publication constitutes runtime repair or hosted acceptance.
