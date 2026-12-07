# Implementation Roadmap & Acceptance — Agora Visualization / Pantheon Analytics OSS

- Version: 1.0
- Date: 2026-12-07
- Status: proposed sequencing; task IDs and owners must be resolved against canonical TaskStore before dispatch
- Rule: no duplicate task fleet; no package upgrade until compatibility and owner checks pass

## 1. First principle: audit before implementation

The repository already contains:
- Dynamic UI Workspace Proposal, Widget Revision, versioning and rollback foundations.
- A3 Widget Registry and ChartSpec grammar.
- 42 registered Widgets in the inspected frontend registry.
- Existing ECharts and Recharts dependencies and renderers.
- D1 Custom Widget Plugin Pipeline design.
- Pantheon research adapters/workers for vectorbt, statsmodels, QuantLib and Qlib.
- OSS-A weekly dependency inventory and compatibility workflow design/evidence.

Do not recreate these capabilities. The implementation work begins with exact current-dev/task/worker/hosted evidence and root-cause ownership.

## 2. Corrections and evidence caveats

### 2.1 OSS-A already exists

The existing `PERSONA-TOOL-OSS-A-20261201` work owns the recurring OSS inventory, weekly schedule, dependency-alert pagination, artifact retention and storage-manifest entry. Its evidence says the change is not the same as a completed compatibility upgrade for every component.

Do not create a second weekly OSS workflow. Reuse OSS-A and its existing follow-up process.

### 2.2 Research runtime vs isolated framework candidate images

A prior first-pass audit compared some framework-specific Dockerfiles/locks and inferred that they represented the active Research runtime. That inference is not safe.

The OSS-A evidence contains a correction: the active Research orchestrator image observed on 2026-12-02 was Python 3.11.18, NumPy 2.4.6, vectorbt 1.1.1, Numba 0.68.0 and was built from `services/research/Dockerfile` with `dependencies/locks/services-research.txt`. The isolated `services-research-vectorbt.txt` lock was a Python 3.12 candidate/framework lock, not the active runner. The corresponding evidence also records that a Numba 0.68.1 candidate was solver-compatible, but a complete acceptance/canary/rollback conclusion must be read from its exact task and current deployment state.

Therefore:
- do not label framework-specific lock files as deployed runtime truth without image readback;
- do not claim a service is deployed because a requirements file or lock exists;
- use current image digest, Docker build input, runtime readback and task evidence;
- reconcile current OSS-A and Numba candidate work before opening a new dependency task.

### 2.3 Historical integration docs are not current runtime truth

Some integration prose still describes old pins while service requirements and lock files have since changed. Treat the manifest/lock/image/readback as separate evidence sources. Reconcile them in a scoped documentation task; do not mass-edit historical evidence or silently rewrite prior task outcomes.

### 2.4 Release version claims

The accompanying OSS audit records upstream versions observed on 2026-12-07, with links to official release pages. A “latest upstream” version is not an upgrade recommendation. Compatibility, Python/Node target, ABI, numerical parity, license, real backend and hosted image evidence still govern admission.

## 3. Work packages

### WP-0 — Canonical state and evidence reconciliation

**Owner domain:** Pantheon supervisor / OSS-A / Research; frontend owner for execute-plans.

Tasks:
1. Read current canonical TaskStore and supervisor state for OSS-A, Numba candidate, vectorbt, statsmodels, QuantLib, Qlib, and relevant Agora Dynamic UI work.
2. Read current PR states and exact merged heads; do not rely on archived task search alone.
3. Confirm current execute-plans dev SHA, package lock and active deployed frontend SHA.
4. Confirm current Research image digest and actual imported versions for the active worker.
5. Reconcile old integration docs with actual manifest/lock/image evidence.
6. Record residual findings against existing root-cause classes.

Acceptance:
- One evidence table distinguishes merged, deployed, accepted, activation-gated and deferred.
- No duplicate tasks are opened.
- Every version row identifies source file, lock, image and runtime readback separately.
- Missing evidence is marked unknown, not inferred.

### WP-1 — Visualization OSS integration (Agora)

**Owner domain:** execute-plans / Agora frontend.

Scope:
1. Preserve current ECharts 6.1.0 and Recharts 2.15.4 until migration evidence says otherwise.
2. Implement the required bespoke visualizations using the existing ECharts Custom Series API; use the existing Dynamic UI and D1 pipeline. Performance tests are delivery acceptance, not a technology-feasibility prototype. Representative cases:
   - accumulation/flow heatmap;
   - volume-profile or financial range visualization.
3. Define benchmark data volume, frame-time target, interaction latency, memory ceiling, accessibility and bundle budget before coding.
4. Where a real user requirement cannot be expressed cleanly with the existing ChartSpec/ECharts renderer, integrate Vega-Lite as a version-pinned, restricted Renderer Adapter against the existing WidgetSpec contract. Do not create a parallel Widget/Chart grammar.
5. Implement the required layered/concatenated views, synchronized selections and cross-highlighting using Vega-Lite's existing grammar and runtime.
6. Prove schema validation rejects arbitrary expressions, URLs, scripts, external data, unbounded transforms and oversized specs.
7. Do not expose a general Plugin Renderer until D1's complete pipeline and security gates are implemented and accepted.

Acceptance:
- Existing 42 Widget registry coverage remains intact.
- Existing ChartSpec renderers retain visual parity.
- Two ECharts Custom Series prototypes meet agreed performance/accessibility targets or record a measured failure.
- Vega-Lite prototype is version-pinned and isolated behind an adapter.
- No arbitrary code execution or external data fetch is possible.
- Bundle impact and browser performance are measured.
- Tests cover malicious and oversized specifications.

### WP-2 — Widget Plugin pipeline materialization (Agora)

**Owner domain:** Agora frontend/product engineering with Pantheon security/capability review.

Scope:
1. Reuse existing `WidgetPluginProposal`; do not create a parallel proposal model.
2. Reuse the already design-frozen D1 stages. Implement the Plugin Runtime only for requirements that cannot be represented by existing ChartSpec, Vega-Lite or ECharts Custom Series; do not build a parallel plugin framework.
3. Implement the existing D1 sandbox, registry, version pinning, approval and controlled activation stages; add unit, visual, performance, privacy and accessibility acceptance tests.
4. Add versioned registry candidate and controlled activation.
5. Preserve personal/private, shared/approved and retired states.
6. Define rollback and saved-recipe compatibility.

Acceptance:
- A user request produces a proposal, not executable browser code.
- Plugin cannot access arbitrary network, browser storage, filesystem, secrets, other tenants or internal services.
- Plugin version and digest are pinned by Widget Registry and saved recipe.
- Only active, approved plugins can render.
- Revocation and rollback are tested.

### WP-3 — Indicator/Analytics capability alignment (Pantheon)

**Owner domain:** Research / Source / Governance.

Scope:
1. Inventory current factor/indicator definitions and formula semantics.
2. Compare TA-Lib candidate indicators with existing implementations.
3. Check warm-up periods, session resets, timezone, corporate-action adjustment, NaN policy, units and point-in-time semantics.
4. Define a restricted declarative Indicator DSL only if existing typed factor/indicator contracts cannot express the needed formulas.
5. Route formal calculations through existing research adapters/workers.
6. Preserve dataset, code/spec, parameter, calendar, cost model and runtime image lineage.

Acceptance:
- No duplicate indicator is admitted without a parity report.
- Formula definition is deterministic and versioned.
- Inputs are authorized and point-in-time correct.
- Real-backend execution is evidenced separately from stub tests.
- Artifact is draft/non-executable and contains full lineage.
- No order route or capital authority is introduced.

### WP-4 — Data and research OSS capability gaps (Pantheon)

**Owner domain:** Source / Research / OSS.

Candidates:
- vectorbt 1.2.2 vs currently observed active runner vectorbt 1.1.1;
- QuantLib 1.44 vs service pin 1.43;
- statsmodels 0.15.0 (current service pin; verify exact deployed image);
- Qlib 0.9.7 (current service pin; activation remains a separate gate);
- Polars / DuckDB only if measured profiling or query workloads justify adoption.

Acceptance:
- Every candidate uses the real target Python/platform and correct active image lineage.
- Full transitive lock and hashes are regenerated.
- Clean image build succeeds.
- API/ABI and old-artifact compatibility pass.
- Same-input numerical regression compares baseline and candidate.
- Independent reviewer and owner sign off.
- Canary and rollback receipts are present before marking accepted.

### WP-5 — Cross-repository capability contract

**Owner domain:** Agora BFF + Pantheon Capability/BFF.

Scope:
1. Reuse current Agora BFF contracts wherever possible.
2. Define product-safe capability request and typed result envelopes only for proven gaps.
3. Bind tenant/user from authenticated server context.
4. Add schema version, freshness, sensitivity and lineage metadata.
5. Map internal service errors to user-safe Agora error codes.
6. Add cross-repo OpenAPI/TypeScript contract-drift tests.
7. Ensure browser network traces do not reveal internal Pantheon service identity.

Acceptance:
- Frontend uses only Agora product-facing API.
- No browser-to-Worker/MCP direct calls.
- Contract tests prove both sides agree on schema and error semantics.
- Tenant and sensitivity validation fail closed.
- Pantheon names, internal URLs, task IDs and raw backend errors do not leak to trader-facing pages.

## 4. Dependency order

```text
WP-0 Canonical state and evidence reconciliation
  |
  +--> WP-1 Visualization OSS foundation
          |
          +--> WP-2 Widget Plugin pipeline (only if needed)
          |
          +--> WP-5 Product-facing capability contract
                    |
                    +--> WP-3 Indicator/Analytics alignment
                    |
                    +--> WP-4 Research OSS gap work
```

WP-3 and WP-4 may be parallelized by distinct owners after WP-0 confirms existing task ownership and runtime truth. WP-2 must not be started merely because D1 exists as a design document.

## 5. Task dispatch rules

Before creating any task:
1. Search canonical TaskStore, active worker assignments and PRs using the current supervisor workflow.
2. Identify the owning root-cause class in `docs/operations/problem-register.md`.
3. Attach the work to an existing task if one already owns the obligation.
4. Create a new task only for a genuinely new gap/class.
5. Keep one owner and an independent reviewer; avoid splitting a single contract across workers without a parent integrator.
6. State files owned, files not to touch, dependencies, tests, evidence artifacts and exact acceptance conditions.
7. Do not assign frontend files to Pantheon repository workers or copy execute-plans into Pantheon.
8. Preserve the Magic Ring rule in every product-facing task.

## 6. Explicit non-goals

- No package upgrade in this design pack.
- No Python/Node global dependency upgrade.
- No Docker image build/deploy.
- No new MCP registration.
- No new Capability permission or Persona tool scope.
- No production/live execution changes.
- No second OSS weekly scheduler.
- No greenfield rewrite of Dynamic UI, ChartSpec, Widget Registry or existing Research adapters.

## 7. Final acceptance for the overall architecture

The architecture is considered implemented only when:
- Trader can create and maintain highly individualized workspaces through Agora.
- Existing Widgets and declarative chart grammar cover normal customization.
- New visual primitives use the approved Plugin pipeline, not arbitrary code injection.
- Missing data/calculation/research capabilities route to the correct Pantheon owner.
- Formal calculations and research are reproducible and governed.
- Widget, renderer, capability and artifact versions are independently traceable.
- Internal Pantheon identity remains invisible to trader-facing users.
- All OSS dependencies are pinned, reproducible and supported by current compatibility evidence.
- No duplicate task fleet or duplicated OSS scheduler has been introduced.


## 8. Updated existing-work reconciliation (2026-12-07)

This section is based on the current `dev` evidence and GitHub PR state checked on 2026-12-07. It is not a substitute for reading the canonical TaskStore before dispatch.

| Existing work | GitHub/source state | Acceptance interpretation | Action |
|---|---|---|---|
| PERSONA-TOOL-OSS-A-20261201 | PR #8239 merged 2026-12-03 | OSS inventory workflow source is merged; whole dev release acceptance remains separately failed on unrelated probes in the evidence | Reuse this owner; wait for first post-merge scheduled artifact and verify by run ID; no duplicate scheduler |
| RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202 | PR #8243 and evidence PR #8303 merged | Candidate evidence marks functional/hosted candidate tracks done; whole dev release state remains distinct and was reported deployed-not-accepted | Do not reopen or duplicate Numba bump; inspect evidence for any new runtime regression |
| Existing vectorbt adapter | Governed adapter/worker exists; active runner evidence used vectorbt 1.1.1 | Latest upstream 1.2.2 is only a candidate; no acceptance inferred | Candidate compatibility study only after canonical task/owner check |
| Existing statsmodels adapter | Governed adapter/worker exists; service pin 0.15.0 | Upstream pin aligns; deployed image still requires readback | No version bump; reconcile docs and actual runner |
| Existing QuantLib adapter | Governed adapter/worker exists; service pin 1.43 | PyPI QuantLib 1.44 is a candidate; package/source tag distinction applies | Candidate compatibility study only after canonical task/owner check |
| Existing Qlib adapter | Adapter/worker exists; service pin 0.9.7; activation gated | Upstream 0.9.8 has trust/security migration changes | Review migration and activation evidence; do not activate by version bump |

### 8.1 TaskStore dispatch gate

Before creating or dispatching any work package:
- read the currently bound canonical TaskStore and supervisor status;
- search active, blocked, review and completed tasks for the same obligation;
- inspect Worker lease and exact PR head;
- attach residual findings to the existing root-cause class where applicable;
- open a new task only for a genuinely unowned obligation.

GitHub PR merged state is not a substitute for TaskStore acceptance state. Do not infer a task's final state from its archive file or PR alone.

## 9. Updated next sequence

1. Verify the first post-merge OSS-A weekly artifact after the Tuesday 2026-12-08 09:00 Asia/Taipei run. Check the actual artifact by run ID and confirm it reads current lock/runner versions.
2. Reconcile any OSS-A follow-up and Research Numba candidate state in canonical TaskStore; do not create duplicate tasks.
3. If no existing owner covers it, create a scoped documentation reconciliation for stale vectorbt/statsmodels/QuantLib/Qlib integration prose.
4. Run ECharts Custom Series benchmark and Vega-Lite prototype only through the existing Agora Dynamic UI / D1 ownership path after current task reconciliation.
5. Consider vectorbt 1.2.2, QuantLib Python 1.44 and Qlib 0.9.8 only as separate candidate studies with the gates in section 3/4 of the addendum.

No new tasks are opened by this document.


## 10. Method correction — integration engineering, not technology invention (2026-12-07)

The previous wording “prototype” or “technology feasibility validation” was too exploratory for this scope and is withdrawn.

This program is ordinary product/system engineering using mature OSS and existing repository foundations. The team is not asked to invent a chart engine, statistical engine, backtester, plugin framework or new dashboard architecture.

The correct method is:

1. **Reuse first:** inspect existing source, schemas, adapters, OSS packages and frozen design decisions. Extend the existing implementation.
2. **Implement the requirement:** use documented upstream APIs and existing product contracts. Do not create a proof-of-concept branch that duplicates production code.
3. **Integrate through ownership boundaries:** Agora implements UI/Widget/Renderer and Workspace behavior; Pantheon supplies governed data, calculations, research and security capabilities.
4. **Test the implementation:** unit, contract, integration, security, visual, performance and hosted acceptance tests are normal Definition-of-Done requirements. They are not a request to re-prove that ECharts, Vega-Lite, vectorbt or QuantLib can work.
5. **Add a dependency only when required:** existing ECharts/Recharts and current research OSS are the default. Vega-Lite is an implementation choice only when the current ChartSpec/ECharts grammar cannot express a real required view. Do not add libraries just to experiment.
6. **No greenfield rewrite:** retain Workspace Proposal, Widget Revision, ChartSpec, Widget Registry, D1 Plugin Proposal and current Research Worker adapters.

Technology comparison or isolated compatibility work is justified only where a concrete integration constraint exists (for example, a breaking API, security migration, numerical regression, incompatible runtime or measured performance target). Do not turn routine integration into an open-ended R&D phase.
