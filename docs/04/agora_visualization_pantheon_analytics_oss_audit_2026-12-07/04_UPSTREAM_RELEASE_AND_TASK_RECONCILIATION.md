# Research Addendum — Upstream Releases, OSS-A State & Adoption Decisions

- Original audit date: 2026-12-07
- Correction date: 2026-12-08
- Current revision: 2.3 — renderer convergence; original release observations retained
- Original delivery branch: docs/agora-architecture-consolidation-20261207
- Original audit branch: docs/oss-visualization-analytics-audit-20261207
- Scope: official upstream release verification and read-only GitHub task/PR/evidence reconciliation
- No package upgrades, worker changes, deployment, or task dispatch performed

## 1. Corrections to the first audit

Release and task observations below are the recorded audit snapshot, not a fresh claim of latest package or hosted state. Revision 2.1 changes the adoption direction to match the approved product scope in the [SA](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md) and [scope decision](./06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md). It does not change package pins or existing architectural ownership. Implementation must read back exact current locks and upstream compatibility before choosing the dependency tuple.

Revision 2.3 adds [corrected entrypoint/retirement evidence](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md) and [actual task/PR dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md). Dependency and release contributions are real task-owned PRs ordered with their consumers, not a patch handoff to an assumed integrator. Recharts migration/retirement and measured route/bundle cost follow [document 09](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md#6-renderer-convergence-and-investment-order). Remove a dependency only after all relevant consumers and supported pins are checked. This addendum creates no second scheduler, task fleet or unrelated package-upgrade scope.

### 1.1 Verified upstream release state as of 2026-12-07

| Project | Repository/package currently used | Upstream release evidence | Adoption decision |
|---|---|---|---|
| Apache ECharts | execute-plans lock: 6.1.0 | 6.1.0 shown in official releases | Keep; benchmark Custom Series |
| Recharts | execute-plans lock: 2.15.4 | 3.11.3 latest, released Nov 29 | Do not major-upgrade without migration and visual regression evidence |
| Vega-Lite | Not installed | 6.5.0, released Oct 8 | Required integration through the versioned ChartSpec/renderer adapter; pin a compatible Vega-Lite/Vega/interpreter set during implementation |
| Lightweight Charts | Not installed | 5.3.0, released Nov 10 | Benchmark only if ECharts misses a defined finance-chart target |
| vectorbt | Active Research runner evidence: 1.1.1 | 1.2.2, released Nov 28 | Candidate compatibility study; do not upgrade based on release number alone |
| statsmodels | Service requirements: 0.15.0 | 0.15.0, released Aug 27 | Version aligns; verify actual runner/image separately |
| Qlib / pyqlib | Service requirements: 0.9.7 | 0.9.8, released Oct 8 | Security-relevant candidate review; not an automatic upgrade |
| QuantLib Python package | Service requirement: quantlib 1.43 | PyPI QuantLib 1.44 released Oct 13, full provenance shown | Candidate review. Distinguish Python package release from upstream C++ GitHub tag list; the upstream GitHub releases page observed in this audit still lists 1.43 as Latest |

Official sources:
- ECharts: https://github.com/apache/echarts/releases
- Recharts: https://github.com/recharts/recharts/releases
- Vega-Lite: https://github.com/vega/vega-lite/releases
- Lightweight Charts: https://github.com/tradingview/lightweight-charts/releases
- vectorbt: https://github.com/polakowo/vectorbt/releases
- statsmodels: https://github.com/statsmodels/statsmodels/releases
- Qlib: https://github.com/microsoft/qlib/releases
- QuantLib Python package: https://pypi.org/project/QuantLib/1.44/
- QuantLib upstream C++ releases: https://github.com/lballabio/QuantLib/releases

### 1.2 Important QuantLib version distinction

The prior audit's shorthand “QuantLib 1.44 upstream release” was imprecise.

- PyPI package `QuantLib==1.44` exists, was released 2026-10-13, and PyPI reports provenance for all 33 files.
- The upstream `lballabio/QuantLib` GitHub Releases page observed in this research lists 1.43 as Latest.
- Pantheon currently pins `quantlib==1.43` in the inspected service lock.

Therefore the candidate must be described as **Python package 1.44 vs Pantheon pin 1.43**, not as proof that the C++ upstream release tag has advanced to 1.44. Before any bump, verify wheel/source provenance, CPython 3.11 target, C++ binding behavior, ABI, numerical parity and worker image.

### 1.3 Qlib 0.9.8 is a security-relevant candidate, not just a routine version bump

The official 0.9.8 release notes describe security hardening:
- executable recorder artifact loading is restricted unless the source is explicitly trusted;
- expression evaluation is replaced by a restricted parser;
- configuration-driven local Python imports require explicit trust;
- trusted legacy artifacts/configurations may require migration.

Pantheon currently pins pyqlib 0.9.7 and keeps the Qlib lane activation-gated. The correct next step is a focused migration/compatibility study covering existing recorder artifacts, expressions, local modules and the exact governed worker. Do not silently upgrade or weaken the new trust restrictions to preserve old behavior.

## 2. Canonical existing OSS work — no duplicate task

### 2.1 PERSONA-TOOL-OSS-A-20261201

GitHub PR #8239 is **merged** to dev on 2026-12-03 (merge state verified through GitHub API). The work owns the weekly OSS inventory workflow and dependency alert reachability checks. Its evidence includes bounded artifact retention, storage manifest, lock/runner-aware version lookup and Python compatibility disposition.

However, do not collapse the delivery states:
- PR/source merged: yes.
- Candidate dependency acceptance: separate tasks and evidence.
- Whole dev release acceptance: the 2026-12-02/03 release records in the OSS-A evidence say **deployed, not accepted** because existing unrelated dev acceptance probes failed.
- First post-merge weekly hosted inventory artifact: the schedule is Tuesday 09:00 Asia/Taipei; as of this audit date (Monday 2026-12-07), the next scheduled run has not yet occurred. Verify the artifact by run ID after that run.

Do not create a second weekly OSS scheduler.

### 2.2 RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202

PR #8243 (lock update) and PR #8303 (evidence) are merged. The evidence records:
- only Numba changed from 0.68.0 to 0.68.1 in the active Research lock;
- NumPy 2.4.6, vectorbt 1.1.1 and Python 3.11.18 remained unchanged;
- isolated same-input results had 0.0 metric drift;
- canary/rollback and permission/tenant checks were recorded;
- functional and hosted candidate tracks are marked done in the candidate evidence.

This does **not** mean the entire dev release was accepted: the whole-release dev acceptance verdicts remained failed on unrelated pre-existing probes. Keep candidate acceptance and whole-release acceptance as separate facts.

### 2.3 Active Research Python boundary

The OSS-A correction identifies the active Research runner as Python 3.11.18, NumPy 2.4.6, vectorbt 1.1.1, Numba 0.68.1 after the candidate. NumPy 2.5.x requires Python >=3.12 and is not installable on that active Python 3.11 runner. Do not use the isolated Python 3.12 framework lock as the deployed runner baseline.

Source of truth for this reconciliation:
- `docs/deployment/evidence/PERSONA-TOOL-OSS-A-20261201/README.md`
- `docs/deployment/evidence/RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202/evidence.json`
- PR #8239: https://github.com/ajoe734/pantheon/pull/8239
- PR #8243: https://github.com/ajoe734/pantheon/pull/8243
- PR #8303: https://github.com/ajoe734/pantheon/pull/8303

## 3. Revised adoption decisions

### 3.1 Visualization

1. The audit snapshot contains ECharts 6.1.0 and Recharts 2.15.4. Retain working readers during migration, converge the Agora general-chart path on ECharts and retire its Recharts path after parity; other frontend callers must be handled before global dependency removal. These recorded versions are not a newly verified latest-version recommendation.
2. Integrate Vega-Lite as a required declarative adapter in the existing Agora ChartSpecRenderer. The recorded candidate is 6.5.0; implementation selects and locks a compatible Vega-Lite/Vega/interpreter tuple with regression evidence. Integration is not conditional on ECharts failing a requirement. The SD defines allowed composition, interaction, expression compilation, data loading and CSP behavior; user-authored arbitrary execution and remote data loading are not supported.
3. Benchmark ECharts Custom Series for:
   - accumulation / flow heatmap;
   - volume profile or custom financial range visualization.
4. Only evaluate Lightweight Charts 5.3.0 if benchmark evidence shows ECharts fails agreed finance-chart latency, pane, interaction or rendering targets.
5. Do not add Plotly.js merely because Python vectorbt uses Plotly for plotting extras; that does not establish a browser-side Agora requirement.
6. Recharts 3.11.3 is a historical release observation only. This plan creates no new Agora major-upgrade lane; Agora converges on ECharts and retires its Recharts path.
7. Implement Widget Plugin Runtime through existing A3/D1 and Workspace owners, with reviewed shipped module pins, host lifecycle and resource cleanup. Extend the existing OSS-A frontend inventory handoff to cover its dependency/release manifest.
8. Deliver Widget / Workspace Template Library with personal/private collection, search, publication/sharing, install/reuse, export/import and exact version pins. These product flows do not require commercial marketplace billing. Payments, commissions, settlement and paid billing/subscriptions remain deferred.

### 3.2 Research

1. vectorbt 1.2.2: isolate in a candidate image and compare API/ABI, indicator behavior, portfolio metrics, NaN handling, calendars, fees/slippage and saved artifact compatibility against the active 1.1.1 runner.
2. statsmodels 0.15.0: version is aligned with the service pin; validate real runtime image and current integration evidence rather than upgrading.
3. Qlib 0.9.8: run a security/migration review first, particularly trusted recorder loading and restricted expression parsing.
4. QuantLib 1.44: verify the PyPI package's CPython 3.11 wheel/provenance and compare pricing/Greeks/fixed-income outputs against the 1.43 baseline.
5. TA-Lib: remain candidate-only until parity with existing indicator calculations is tested for warm-up, NaN, timezone/session, adjustment and point-in-time semantics.
6. Polars and DuckDB: do not add without measured bottlenecks or an explicit workload requiring them.

## 4. Research gates and required evidence

Every candidate upgrade or new dependency must have its own scoped task/PR and:
- exact current runner image digest and package readback;
- exact candidate Python/Node, OS and architecture;
- full resolved lock with hashes;
- clean reproducible image build and dependency health check;
- API/ABI and old artifact compatibility tests;
- same-input numerical comparison on frozen data, calendar, parameters, costs and random seeds;
- resource/performance benchmark;
- security/license/provenance review;
- independent review and hosted candidate evidence;
- rollback proof and explicit acceptance state.

A solver dry-run is only dependency-resolution evidence. A package import is only installation evidence. Neither proves research correctness or hosted acceptance.

## 5. Work that should not be opened again

- Weekly OSS inventory and Dependabot reachability: existing PERSONA-TOOL-OSS-A-20261201.
- Active Research Numba 0.68.1 candidate: existing RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202.
- Existing vectorbt/statsmodels/QuantLib/Qlib adapters: extend their owning work; do not create replacement engines.
- Agora Dynamic UI / ChartSpec / Widget Registry: extend existing implementations and implement missing D1-specific stages through existing PR/CI/release mechanisms; retain one dashboard/plugin host.

Any further task must be reconciled with canonical TaskStore and current worker/PR state before dispatch.

## 6. Explicit non-actions

This addendum is research and documentation only:
- no package pin changed;
- no lock regenerated;
- no Docker image built or deployed;
- no new Worker/MCP tool or permission registered;
- no new task dispatched;
- no claim that a new candidate is accepted.
