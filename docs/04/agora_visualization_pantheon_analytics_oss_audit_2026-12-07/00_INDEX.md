# Agora Dynamic Visualization & Pantheon Analytics OSS — Design Pack

- Current revision: 2.3 — P0 security/data/persistence/CSP remediation, Vega/Plugin SD freezes, Recharts retirement, and serialized TaskStore execution
- Date: 2026-12-08
- Source review baselines (v2.3 live audit): Pantheon `ead9b7c60` (historical audit `29f8b9161e163bf97c978645ef150d42a787be9e`); execute-plans `03484ef46` (historical audit `3a082b207e9fdb615501d25099a1f3c6036f8f85`)
- Status: binding v2.3 architecture and remediation specification; source baselines do not prove hosted acceptance

## Documents

| Document | Purpose |
|---|---|
| [OSS Audit](./README.md) | Dependency ownership and scope overview (v2.3) |
| [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md) | System ownership, target topology and formal product scope |
| [SD v2.3](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) | Canonical contracts, data resolution, Vega adapter, Plugin Runtime, migration and concrete SD completion criteria |
| [Roadmap v2.3](./03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md) | P0 remediation gate, work packages, mandatory deletion, dependencies and end-to-end acceptance |
| [Upstream Release & Task Reconciliation](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) | Recorded release evidence and existing OSS-A/Numba ownership |
| [Architecture Deep Review](./05_ARCHITECTURE_DEEP_RESEARCH.md) | Pinned source findings, overlap matrix and implementation gaps |
| [Scope Decision & Library Contract](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md) | Scope correction ADR; personal/private Library, normalized Postgres persistence, install, sharing, import and version lifecycle |
| [Existing Entry Points & Retirement](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) | Verified live paths/symbols/API/client/store map; concrete consolidation and deletion ledger |
| [Agent Work Packages & Dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) | Serialized TaskStore `depends_on` execution graph, P0 remediation tasks, exclusive surfaces and worker prompt |
| [SD Freeze: Schema & Registry](./SD_FREEZE_SCHEMA_REGISTRY.md) | Frozen WidgetSpec 2.1, ChartSpec 2.0, `widget_registry.v2`, `bundle_index.v1_15.json` (`v3_1/`), `"sha256:"`-prefixed checksums |
| [SD Freeze: Data & Factor Series](./SD_FREEZE_DATA_FACTOR.md) | Closed D1–D7 decisions, `WidgetDataResolver`, `TradingDataService` live wiring, Factor-series timestamp-join/PIT/`null`/CPU rules |
| [SD Freeze: Library Persistence](./SD_FREEZE_LIBRARY_PERSISTENCE.md) | Atomic CAS, `If-Match`, request-hash idempotency, 10 normalized `agora.library_*` tables + SQL migration runner, Alias A retirement |
| [SD Freeze: Vega-Lite Adapter](./SD_FREEZE_VEGA_LITE.md) | WP-5 compiler subset, `vega-interpreter` CSP hardening, lazy-chunking, Recharts retirement, benchmark fixture, zh-TW i18n |
| [SD Freeze: Plugin Runtime & D1](./SD_FREEZE_PLUGIN_RUNTIME.md) | WP-7 real D1 build/digest/manifest generator, concrete Host ABI, `ErrorBoundary`, `WidgetDataResolver` mediation, revocation invalidation, zh-TW i18n |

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
16. Replace document 08's unworkable patch-request-to-sole-integrator pattern with explicit TaskStore `depends_on` serialization of thin PRs so shared files have one active writer at a time.

## Revision 2.3 remediation and course correction (2026-12-08)

Post-v2.2 implementation audit on `pantheon@ead9b7c60` and `execute-plans@03484ef46` identified P0 production/security gaps, unclosed SD prerequisites (`WP-5`, `WP-7`), and architectural drift in merged PRs (`#8561`, `#8563`, `#8565`, `#8571`, `#1200`, `#1201`). Under operator authorization ("好，按照你的建議來改"), Revision 2.3 locks in:

1. **Immediate P0 Remediation Gate (`P0-1`..`P0-5` before WP-5/WP-7/WP-8 FE):**
   - `P0-1` (`AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208`): send `If-Match` on `acceptTradingRoomWorkspaceProposalWithMeta` (preventing 428 failure against `#8571`), forward full `params` + record-pinned `registryVersion` in `WidgetDataResolver`, and retire hand-typed query interfaces.
   - `P0-2` (`AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`): fix cross-tenant leak in `SignalDecisionQueueWidgetAdapter` (`adapters.py:398` missing `scope`), wire live `research_store`/`trading_room_store`/data providers in `agora/router.py:446` (deleting broken `research.router._get_store` import), wire fail-closed `library_entitlement_fn` (`agora/router.py:400`), wire `strategyLens`/`installedTemplate` through `service.py:2178-2209`, retire Alias A and `widget_registry.py` R6 singleton, and regenerate backend route snapshots.
   - `P0-3` (`AGORA-VIZ-P0-FACTOR-HARDENING-20261208`): timestamp-join alignment, explicit PIT lag validation, `div`-by-zero→`null` in `evaluate_factor_series`, CPU/rate-limit/cache guard, live providers, and `factor_series` Registry entry.
   - `P0-4` (`AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208`): decouple Library from single-row `library-v1` JSONB (512 MiB cap) via an idempotent SQL migration runner + 10 normalized `agora.library_*` tables in the same BFF process & `agora` schema, converge `libprev_*` onto `TradingRoomWorkspaceProposal`, retire remaining 8 legacy `check_idempotency` sites, map RBAC `revoke` role, unify `specs/agora/v3_1/` + `bundle_index.v1_15.json`, run real Postgres tests, and align `storage-manifest.json`.
   - `P0-5` (`AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208`): ship real strict CSP headers without `unsafe-eval` in `deploy/caddy/*.Caddyfile*`.
2. **Closed SD Freezes for WP-5 & WP-7:** Added [SD_FREEZE_VEGA_LITE.md](./SD_FREEZE_VEGA_LITE.md) and [SD_FREEZE_PLUGIN_RUNTIME.md](./SD_FREEZE_PLUGIN_RUNTIME.md); corrected D1 from "existing pipeline" to an explicit build/digest/manifest workstream; scheduled Recharts 2.15.4 retirement via lazy-loaded ECharts + Vega-Lite; added zh-TW i18n (RC6) requirements.
3. **Governance Alignment:** Registered all P0 findings and operator Feature Freeze scope in `docs/operations/problem-register.md` and re-sequenced active TaskStore tasks (`P0 → WP-5 → WP-7 → WP-8 FE → Program Hosted Acceptance`).

## Revision 2.1 correction

Revision 2.0 correctly removed duplicate architecture, but incorrectly used that consolidation rationale to defer three requested product capabilities. This revision separates **scope commitment** from **implementation readiness**: all three capabilities must be delivered, while production activation still requires compatible contracts, implementation, testing and ordinary release acceptance.

The work packages are sequencing, not permission to stop after the data resolver. The roadmap's completion criteria include Vega rendering, plugin lifecycle and a Library publish/install/import/upgrade/revoke journey. This revision changes documentation only; no package, runtime, deployment, task dispatch or trading authority is changed by the document update.

Revision 2.1 supersedes conflicting scope statements in revisions 1.0 and 2.0. Existing A3, D1, Dynamic UI, Factor Rule and Persona authorities remain intact; proposed schema changes go through their existing release process.

## Revision 2.2 completion and execution contract

The v2.1 pack established product scope and target semantics, but still contained conceptual interfaces and unselected storage/API decisions. It was input for SD completion, not a fully specified implementation contract. Revision 2.2 adds concrete completion records, an exact existing-source map and parallel task cards so workers can finish those decisions without creating another architecture.

The initial source-backed consolidation targets include `WorkspaceGridEditor.getWidgetData`, fabricated candidate defaults and two independent frontend `ChartSpecV1` declarations with `payload`/`params` drift. Document 07 distinguishes verified current code, missing target contracts, supported compatibility and rejected design concepts. No product code has been deleted by this documentation revision.

The source map additionally inspects Pantheon `975f608ca37c5a72c99acb49f2562cae2f25327d`; the original audit and frontend baselines above remain historical evidence. Execution must refresh the actual branch and consumers. SD finalization and runtime integration remain required work; publication of this ten-file pack does not claim implementation, deployment or hosted acceptance.
