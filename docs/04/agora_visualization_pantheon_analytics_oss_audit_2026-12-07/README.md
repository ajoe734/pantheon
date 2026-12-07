# Agora Visualization & Pantheon Analytics OSS Audit

- Audit date: 2026-12-07
- Baseline: ajoe734/pantheon dev at 79b7a75de729a4292ddc68922cd449e128d52466; ajoe734/execute-plans dev as inspected during this audit
- Scope: read-only repository and upstream release audit; no dependency, runtime, schema, or task-board changes
- Decision status: architecture recommendations only; upgrades require separate compatibility PRs and the OSS-A approval workflow

## 1. Executive decision

Do not abandon OSS and do not build a new charting or quantitative-computing stack from scratch.

Adopt a layered strategy:

1. Agora owns visualization product capabilities: Widget SDK, Widget Catalog, chart composition, rendering adapters, custom Widget authoring, user workspace versions, and presentation UX.
2. Pantheon owns governed data and research capabilities: market-data adapters, numerical/statistical execution, indicators used in formal research, backtests, experiments, worker isolation, artifact lineage, and authorization.
3. OSS is integrated at the layer where it belongs. A charting library does not become a data owner or research engine; a research library does not become a frontend renderer.
4. Prefer existing ECharts/Recharts and existing Pantheon research adapters first. Add Vega-Lite as a candidate declarative visualization backend; do not install every chart library.
5. Do not introduce Polars, DuckDB, TA-Lib, Lightweight Charts, or Plotly.js into production merely because they are useful OSS. First establish a concrete capability gap, benchmark, compatibility envelope, and owner.

The current platform already has substantial OSS and Dynamic UI foundations. The next work is compatibility reconciliation and controlled extension, not a greenfield rebuild.

## 2. Repository facts observed

### 2.1 Agora frontend (ajoe734/execute-plans)

The current package.json and package-lock.json declare/resolve:

| Package | Declared range | Lock-resolved version | Current role |
|---|---:|---:|---|
| echarts | ^6.1.0 | 6.1.0 | Advanced chart renderer |
| echarts-for-react | ^3.0.2 | 3.0.6 | React binding for ECharts |
| recharts | ^2.15.4 | 2.15.4 | General chart renderer |
| react-grid-layout | ^1.5.0 | 1.5.3 | Workspace drag/resize |
| vega-lite / vega | absent | absent | Not integrated |
| lightweight-charts | absent | absent | Not integrated |
| plotly.js | absent | absent | Not integrated |

Code evidence:
- src/agora/widgets/registry.ts defines 13 ChartSpec kinds, 18 encoding channels, 16 transform kinds, and 15 interaction kinds.
- src/agora/widgets/ChartSpecRenderer.tsx renders through Recharts and ECharts.
- The frontend Widget Renderer Mode is currently builtin or chart_spec; it is not a general plugin runtime.
- The Widget Registry has 42 entries.
- The current renderer validates ChartSpec grammar and rejects executable/HTML/script-like values.

**Interpretation:** Agora already has two charting libraries and a controlled declarative chart grammar. The immediate gap is not a lack of chart packages. The material gap is the absence of an approved, versioned custom-renderer/plugin release path and a safe AI-authored visualization specification path beyond the current grammar.

### 2.2 Pantheon research OSS

Current service requirements and lock files show these versions:

| Component | Service requirement | Service lock observed | Current upstream release observed | Assessment |
|---|---:|---:|---:|---|
| vectorbt | 1.1.1 | 1.1.1 | 1.2.2 (2026-11-28) | Existing governed integration; candidate compatibility review, not automatic upgrade |
| statsmodels | 0.15.0 | 0.15.0 | 0.15.0 (2026-08-27) | Version current; integration prose is stale |
| QuantLib | 1.43 | 1.43 | 1.44 (2026-10-13) | Existing governed integration; candidate compatibility review |
| Qlib / pyqlib | 0.9.7 | 0.9.7 | 0.9.8 (2026-10-08) | Security/migration review candidate; activation remains gated |
| FinRL | 0.3.7 | service-specific lock requires separate verification | Not evaluated in this visualization-focused pass | Existing activation-gated research lane; not a chart renderer |

The older integration prose and checklist are not consistently synchronized with current service requirements:
- integrations/vectorbt/integration.md still describes 0.26.2, while the current service requirement and lock say 1.1.1.
- integrations/statsmodels/integration.md still describes 0.14.2, while current requirement and lock say 0.15.0.
- integrations/quantlib/integration.md still describes QuantLib-Python 1.18, while current requirement and lock say QuantLib 1.43.
- OSS_INTEGRATION_CHECKLIST.md describes Qlib 0.9.6, while current requirement and lock say 0.9.7.

These are documentation/version-source reconciliation items. They do not, by themselves, prove a runtime defect or authorize a version upgrade.

### 2.3 Active Research runner vs isolated framework locks — correction

A later and more authoritative OSS-A evidence packet corrected the interpretation of the framework-specific Dockerfiles and locks. They must not automatically be treated as the currently deployed Research runtime.

The active Research orchestrator image was read back on 2026-12-02 as Python 3.11.18, NumPy 2.4.6, vectorbt 1.1.1 and Numba 0.68.0. The active image is built through `services/research/Dockerfile` using `dependencies/locks/services-research.txt`. The isolated `services-research-vectorbt.txt` lock was a Python 3.12 candidate/framework lock, not the active runner lock.

The evidence also records a Numba 0.68.1 solver-compatible candidate, but the task packet distinguishes solver compatibility from full hosted acceptance, canary and rollback. The current task/PR and hosted verdict must be read before claiming that candidate is accepted.

Therefore the previous wording that inferred an active-runtime defect from the framework-specific vectorbt/statsmodels/Qlib Dockerfiles is withdrawn. The correct requirement is to trace each dependency through:
1. service requirements;
2. candidate or runtime lock;
3. Docker build context and exact lock consumed;
4. built image digest;
5. hosted runtime readback;
6. current canonical task and acceptance verdict.

A lock generated for a candidate Python/platform is not deployed truth. A Dockerfile in an isolated framework directory is not proof that the active orchestrator uses that image. Conversely, a requirements file or local smoke test is not proof that a deployed image contains the same package versions.

**Required follow-up:** use the existing OSS-A and Research dependency owner workflow to reconcile exact runtime and candidate states. Do not create a duplicate OSS weekly job, do not upgrade packages from this audit, and do not label any candidate accepted without the exact hosted acceptance and rollback evidence.

## 3. Visualization OSS assessment

| OSS | Best fit | Current status | Recommendation |
|---|---|---|---|
| Apache ECharts 6.1.0 | Complex 2D charting, heatmap, graph/network, sankey, custom series | Already integrated in Agora | **Keep as primary advanced renderer.** Evaluate its registerable Custom Series before adding another renderer. |
| Recharts 2.15.4 | Standard React line/bar/area charts | Already integrated in Agora | **Keep for existing simple charts.** Do not jump to v3.11.3 without a dedicated migration/test PR; this is a major-version change. |
| Vega-Lite 6.5.0 | Declarative multi-view chart specification suitable for AI generation | Not installed | **Recommended candidate.** Add behind an adapter and restricted schema; do not replace canonical WidgetSpec/ChartSpec. |
| Vega | Lower-level visualization grammar/runtime | Not installed | Add only as the runtime dependency required by the accepted Vega-Lite integration; keep the surface narrow. |
| TradingView Lightweight Charts 5.3.0 | Financial time-series, candlestick, custom series and chart plugins | Not installed | **Benchmark candidate, not immediate dependency.** ECharts already handles candlesticks. Add only if finance-chart latency, interaction, pane, or plugin tests show a material advantage. |
| Plotly.js | Scientific/3D and specialized interactive plots | Not installed in frontend | Defer. The Python Plotly dependency in vectorbt is not evidence that Agora needs Plotly.js. Prefer typed data artifacts and existing renderers. |

### 3.1 Why Vega-Lite is the best next visualization candidate

Vega-Lite provides a declarative JSON grammar that can represent layered, faceted, concatenated, and interactive views. This is a strong fit for AI-generated chart layouts because the AI can propose a constrained specification rather than inject React/JavaScript into production.

However, Vega-Lite must not become an escape hatch around the current safety rules:
- Keep the canonical Agora WidgetSpec and ChartSpec contracts.
- Introduce an explicit, versioned adapter or additive ChartSpec extension.
- Allow only approved data sources, fields, transforms, scales, marks, and interactions.
- Reject arbitrary expression strings, external URLs, script references, event handlers, and unapproved data access.
- Run schema validation and resource-budget checks before rendering.
- Record the Vega-Lite version and spec digest with each Widget version.
- Preserve a fallback renderer for unsupported specs.

Vega-Lite should initially render analytical charts and multi-view compositions, not replace ECharts for all chart types.

### 3.2 Why ECharts Custom Series should be evaluated before a new plugin engine

ECharts 6 supports registerable custom series and a custom-series development path. This may satisfy many bespoke visual requirements—such as range bars, special heatmaps, accumulation maps, and domain-specific marks—without adding a second finance renderer.

The D1 custom-widget pipeline remains the governance authority: proposal → triage → UX/data/security review → sandbox implementation in execute-plans → tests → registry candidate → approval → versioned registry release → controlled activation. The OSS feature does not remove that pipeline.

## 4. Analytics and research OSS assessment

| OSS | Layer | Current status in Pantheon | Recommendation |
|---|---|---|---|
| vectorbt | Backtest / vectorized portfolio research | Governed adapter and worker; current service pin 1.1.1 | Keep as primary rapid backtest lane; test 1.2.2 in isolated candidate environment |
| statsmodels | Econometrics / time-series / regime analysis | Governed adapter and worker; current pin 0.15.0 | Keep; reconcile stale integration documentation and verify real-backend smoke |
| QuantLib | Derivatives pricing / fixed income / Greeks | Governed adapter and worker; current pin 1.43 | Keep; evaluate 1.44 in isolated compatibility run |
| Qlib | Cross-sectional alpha / ML research | Adapter and worker exist; activation-gated | Keep isolated; require governed production dataset and real-backend proof before activation |
| TA-Lib | Technical-analysis indicator calculations | Not found as an integrated Pantheon dependency/adapter in this audit | Candidate for indicator parity/coverage, not yet approved. Compare against existing factor/indicator implementations first. |
| SciPy | Numerical/statistical primitives | Present as a transitive dependency in research locks; no dedicated Agora-facing capability contract found | Reuse through research adapters; do not create a duplicate generic SciPy service. |
| Polars | Columnar DataFrame / lazy processing | Not found in current service requirements | Defer until profiling demonstrates a Pandas/PyArrow bottleneck. |
| DuckDB | Embedded analytical SQL over Parquet | Not installed as a Pantheon research dependency; existing market-data design explicitly chose PyArrow/Hive partitioning and left DuckDB optional | Do not add by default. Revisit only for measured interactive/ad-hoc analytical query needs. |
| NumPy / Pandas / PyArrow | Numerical, tabular and columnar data foundations | Already used in research/data services | Retain service-specific pins and avoid one global version forced across incompatible workers. |

Important distinction: a package listed in requirements or a lock is not proof that the real backend is installed, invoked, and validated in the deployed worker. Continue to distinguish stub smoke, real-backend smoke, activation-ready, and production-active evidence.

## 5. Target division of responsibility

### Agora owns
- Widget SDK, Widget Catalog and renderer adapters.
- Workspace Compiler and declarative chart composition.
- ECharts/Recharts/Vega-Lite presentation integration.
- Custom Widget proposal UX, preview, user confirmation and personal/shared release UX.
- Widget code, visual tests, accessibility and renderer performance.
- Workspace and Widget presentation versions.

### Pantheon owns
- Market data and source entitlements.
- Governed indicator/analytics execution used for formal research.
- Research Worker, backtest and experiment execution.
- Numerical-library packaging and service-specific dependency locks.
- Data lineage, PIT semantics, sensitivity, resource budgets and artifact provenance.
- Capability authorization and governance.

A Widget remains an Agora product asset even when it consumes a Pantheon calculation. Pantheon must not own the trader's layout or visual design. The trader must never be exposed to Pantheon branding or internal service names.

## 6. Recommended target architecture

    Trader
      |
      v
    Agora Workspace / AI Widget Designer
      |
      +--> Widget SDK + Catalog + Versioned WidgetSpec
      |       |
      |       +--> ECharts renderer (existing)
      |       +--> Recharts renderer (existing)
      |       +--> Vega-Lite adapter (candidate)
      |       +--> Approved custom ECharts series / Widget plugins (D1 pipeline)
      |
      +--> Typed Data / Analytics Capability Contract
              |
              v
          Pantheon BFF / Capability authorization
              |
              +--> Governed Market Data adapters
              +--> Indicator / Analytics workers
              +--> vectorbt / statsmodels / QuantLib / Qlib
              |
              v
          Versioned Research Artifact + lineage + freshness
              |
              v
          Agora renderer

The frontend must not run formal backtests or fetch private market data directly. It receives authorized, typed result payloads and renders them. The backend must not return arbitrary HTML/JavaScript as a Widget implementation.

## 7. Compatibility and admission gates

Every new OSS or upgrade candidate must provide:

1. Official upstream source, release/tag/commit, license and release date.
2. Python/Node/OS architecture compatibility for the actual target image.
3. Complete resolved transitive lock, hashes, and reproducible clean build.
4. API/ABI and schema compatibility with the existing adapter and old artifacts.
5. Unit, contract, visual, performance and security tests appropriate to the component.
6. Real-backend smoke where the feature claims to execute research; stub tests alone are insufficient.
7. Baseline-versus-candidate numerical comparison using the same frozen dataset, strategy, parameters, calendar, fees, slippage and random seed.
8. Explicit output lineage and artifact version.
9. Owner/reviewer approval and rollback image/lock reference.
10. No widening of Persona tools, tenant scope, broker authority, capital binding or runtime permissions.

Use the existing OSS-A weekly inventory and upgrade process. Do not create a parallel OSS scheduler or duplicate task fleet. Every actual upgrade is a separate narrowly scoped PR after the candidate passes the gates above.

## 8. Prioritized next actions

| Priority | Action | Owner domain | Why |
|---|---|---|---|
| P0 | Reconcile OSS integration docs/checklist with current requirements and lock versions for vectorbt, statsmodels, QuantLib and Qlib | Pantheon OSS / Research | Current documentation disagrees with current manifests |
| P0 | Align vectorbt, statsmodels and Qlib Docker build inputs with the correct service locks and Python target | Pantheon Research / Build | Reproducible runtime proof is incomplete if images install unbounded requirements instead of the intended lock |
| P1 | Integrate Vega-Lite adapter only for required views that current ChartSpec/ECharts cannot express; preserve restricted grammar | Agora FE | Reuse mature declarative visualization OSS without arbitrary frontend code |
| P1 | Benchmark ECharts Custom Series for two representative bespoke financial visualizations | Agora FE | May cover most new chart needs without a new rendering engine |
| P1 | Compare vectorbt 1.1.1 → 1.2.2 and QuantLib 1.43 → 1.44 in isolated workers | Pantheon Research | Current upstream releases are newer, but compatibility is unproven |
| P2 | Evaluate TA-Lib against existing factor/indicator implementations | Pantheon Research | Avoid duplicate indicators and inconsistent formula definitions |
| P2 | Evaluate Lightweight Charts only if ECharts benchmark reveals a finance-chart performance/interaction gap | Agora FE | Avoid redundant renderer dependencies |
| Defer | Polars, DuckDB, Plotly.js | Respective owners | No measured capability gap justifies adding them now |

## 9. Non-goals of this audit

- No package was upgraded.
- No Docker image was rebuilt or deployed.
- No Widget Renderer or ChartSpec schema was changed.
- No new Worker or MCP tool was registered.
- No task was opened or dispatched.
- No claim is made that a real backend or hosted environment was revalidated during this read-only pass.

## 10. Upstream references

- Apache ECharts releases: https://github.com/apache/echarts/releases
- ECharts Custom Series: https://echarts.apache.org/handbook/en/how-to/custom-series/
- Vega-Lite releases: https://github.com/vega/vega-lite/releases
- Vega-Lite documentation: https://vega.github.io/vega-lite/
- Lightweight Charts releases: https://github.com/tradingview/lightweight-charts/releases
- Lightweight Charts plugin development: https://tradingview.github.io/lightweight-charts/docs/plugins/intro
- Recharts releases: https://github.com/recharts/recharts/releases
- vectorbt releases: https://github.com/polakowo/vectorbt/releases
- statsmodels releases: https://github.com/statsmodels/statsmodels/releases
- QuantLib PyPI: https://pypi.org/project/QuantLib/
- Qlib releases: https://github.com/microsoft/qlib/releases
- TA-Lib PyPI: https://pypi.org/project/TA-Lib/
- Polars PyPI: https://pypi.org/project/polars/
- DuckDB PyPI: https://pypi.org/project/duckdb/

---

**Audit conclusion:** retain the existing OSS foundation; adopt Vega-Lite as the first controlled visualization experiment; use ECharts Custom Series for bespoke visuals where possible; do not add a second financial renderer until benchmarked; reconcile the stale manifests/docs and lock-to-image build path before any package upgrades.


## 11. Additional binding architecture decisions (2026-12-07)

The accompanying SA/SD/roadmap documents are part of this audit package:
- `00_INDEX.md`
- `01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md`
- `02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md`
- `03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md`

These add the Magic Ring product-boundary requirement: trader-facing users and Personas see Agora only; Pantheon service names, internal endpoints, MCP/Worker identifiers, internal task IDs and raw backend errors must not leak to the product UI. They also formalize the distinction between Agora Widget ownership and Pantheon computation/capability ownership.

### Existing OSS-A work must be reused

The existing `PERSONA-TOOL-OSS-A-20261201` inventory owns the recurring OSS weekly scan, Dependabot alert pagination, bounded artifact retention and storage-manifest entry. This audit does not propose a second scheduler. The existing OSS-A evidence also explicitly distinguishes inventory/solver output from real runtime readback, compatibility acceptance, canary and rollback.

### Official upstream release references checked for this audit

| Project | Observed release | Official evidence |
|---|---:|---|
| Apache ECharts | 6.1.0 | [GitHub Releases](https://github.com/apache/echarts/releases) |
| Vega-Lite | 6.5.0 (2026-10-08) | [GitHub Releases](https://github.com/vega/vega-lite/releases) |
| Lightweight Charts | 5.3.0 | [GitHub Releases](https://github.com/tradingview/lightweight-charts/releases) |
| Recharts | 3.11.3 | [GitHub Releases](https://github.com/recharts/recharts/releases) |
| vectorbt | 1.2.2 (2026-11-28) | [GitHub Releases](https://github.com/polakowo/vectorbt/releases) |
| QuantLib | 1.44 (2026-10-13) | [PyPI release](https://pypi.org/project/QuantLib/1.44/) |

An upstream release being newer is only an inventory fact. It does not mean that Pantheon should upgrade it. Compatibility, actual Python/Node target, license, API/ABI, numerical parity, real-backend execution and hosted acceptance remain required.


## 12. Research addendum and corrected release/task status

See [04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md](./04_UPSTREAM_RELEASE_AND_TASK_RECONCILIATION.md) for the 2026-12-07 official release recheck and existing task/PR reconciliation.

Corrections to preserve:
- Qlib upstream has 0.9.8; the current Pantheon pin remains 0.9.7. The 0.9.8 release introduces security changes to executable recorder loading, expression parsing and trusted local imports; treat it as a migration candidate, not a blind bump.
- QuantLib Python package 1.44 exists on PyPI with provenance, while the upstream C++ GitHub Releases page observed here still lists 1.43 as Latest. Do not conflate package distribution version and source repository release tag.
- PERSONA-TOOL-OSS-A-20261201 PR #8239 is merged to dev. The recurring workflow is already owned; do not create another. The evidence separately records whole-dev releases as deployed-not-accepted due unrelated probes, and the first post-merge Tuesday hosted artifact is due after this audit date.
- RESEARCH-OSS-NUMBA-0681-CANDIDATE-20261202 PRs #8243 and #8303 are merged. Candidate-specific same-input, canary and rollback tracks are marked done in its evidence; this does not imply whole-dev release acceptance.

The detailed addendum distinguishes upstream releases, repo pins, actual runner versions, merged source and acceptance states. No dependency was upgraded by this research update.
