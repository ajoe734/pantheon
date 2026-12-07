# SA — Agora Dynamic Visualization & Pantheon Analytics OSS Architecture

- Version: 1.0
- Date: 2026-12-07
- Status: proposed architecture decision; extends existing Dynamic UI and A3/D1 decisions
- Product owner: Agora
- Capability/governance owner: Pantheon

## 1. Purpose

Allow every trader and trader-facing Persona to develop a highly individualized strategy workspace, analytical views, indicators and specialized visual tools without creating a separate application for every trader and without exposing the hidden platform that supplies governed data and research capabilities.

This is not a project to build a new TradingView, Grafana or quantitative-computing framework. It is a composition and governance architecture that combines existing product code with mature OSS components.

## 2. Product principle: the Magic Ring boundary

The trader should experience Agora as the complete product. The trader, human operator and trader-facing Persona must not be told that Pantheon exists or be exposed to its internal architecture.

This is a product and information-boundary requirement, not merely a branding preference.

### 2.1 User-visible surface

The trader-facing surface may expose:
- Workspace, Views, Widgets, Charts, Indicators and Research Results.
- User-facing progress, permissions, freshness, data availability and validation explanations.
- Friendly descriptions of an unavailable capability, such as “This analysis is not available yet” or “The data source is not authorized”.
- User-facing proposal and review states for a requested custom chart or analytical feature.

It must not expose:
- Pantheon name, logos, service names, internal domains or infrastructure topology.
- MCP server names, worker names, internal repository names, internal task IDs or internal agent routing.
- Internal capability registry identifiers or raw backend error messages.
- Internal governance reasoning, secrets, credentials, other users' data or private prompts.

### 2.2 Internal system boundary

Agora may call a backend capability through a stable product-facing contract. That contract must not require the browser to know which internal service, OSS package, worker or agent supplied the result.

Internal service identity, routing, tool selection, retries, governance and execution evidence remain server-side.

### 2.3 Error translation

Internal errors are mapped to stable Agora product error codes and user-safe messages. Raw stack traces, hostnames, service URLs, package names and internal correlation payloads are not sent to the browser. A separate privileged audit channel may retain technical details.

## 3. System responsibilities

### 3.1 Agora — Trader Experience & Customization Plane

Agora is the product owner for:
- Personal Workspace, Dashboard, Views, layouts and navigation.
- Widget Catalog, Widget SDK, Renderer adapters and presentation components.
- WidgetSpec, ChartSpec and DashboardRecipe as product-level presentation contracts.
- Workspace Compiler / AI Workspace Designer.
- Widget and indicator authoring UX, proposal, preview, adjustment and user confirmation.
- Personal Widget drafts, versions, rollback, sharing and publication UX.
- Visual regression, accessibility, renderer performance and frontend dependency management.
- User-facing presentation of data, analytics and research artifacts.

Agora decides what the trader sees, how the trader configures it, and how the trader interacts with it.

### 3.2 Pantheon — Hidden Capability & Governance Plane

Pantheon is responsible for:
- Persona identity, authorization and internal tool selection.
- Market data acquisition, source adapters, entitlement, freshness and point-in-time semantics.
- Formal indicator and analytics execution used by research or strategy evaluation.
- Statistical and quantitative computation.
- Backtest, experiment and research workers.
- OSS framework packaging, runtime isolation and service-specific dependency locks.
- Artifact persistence, checksums, dataset/program/parameter lineage and reproducibility.
- Tenant isolation, data sensitivity, audit, resource budgets and capability authorization.
- Strategy Registry, research evidence admission, risk/governance and downstream execution gates.

Pantheon decides whether a capability may be invoked, what data it may access, how it is computed and what evidence is retained. It does not own a trader's layout or visual design.

### 3.3 Shared contracts, single authority

A capability may be used by both products, but it has one authoritative owner. A Widget can be owned and versioned by Agora while its result is computed by Pantheon. Do not create duplicate registries that both claim to be authoritative for the same object.

| Concern | Authority |
|---|---|
| Widget identity, UI metadata, renderer and presentation version | Agora Widget Catalog |
| Workspace and layout version | Agora Workspace service |
| Approved data source and field entitlement | Pantheon Capability/Data governance |
| Calculation definition used in formal research | Pantheon Research/Indicator capability |
| Research run and artifact lineage | Pantheon Research/Artifact services |
| User-facing chart appearance | Agora |
| Strategy approval and execution permission | Existing Pantheon governance path |

## 4. Individualization model

A trader's workspace is not a fixed dashboard with a few cosmetic options. It is a versioned composition of independent product objects:

1. **Workspace** — the trader's complete working environment.
2. **View** — a page or analytical context within the workspace.
3. **Widget Instance** — a configured instance of a catalog Widget.
4. **Chart/Visualization Spec** — declarative presentation grammar for a supported renderer.
5. **Indicator Definition** — a versioned calculation definition with typed inputs and outputs.
6. **Data Binding** — a reference to an authorized product capability and its output schema.
7. **Research Artifact** — a reproducible result produced by a governed research run.
8. **Widget Plugin** — a reviewed new renderer/component package, only when declarative composition is insufficient.

These objects have independent versions and compatibility rules. Changing a chart's color or layout must not silently change its calculation. Changing a calculation must not silently change the research artifact or a formal StrategySpec.

## 5. Four levels of customization

| Level | User need | Implementation | Primary owner |
|---|---|---|---|
| 1. Composition | Arrange existing Widgets and charts | Existing WidgetSpec, ChartSpec, DashboardRecipe and Grid Editor | Agora |
| 2. Declarative visualization | Create a chart or multi-view composition not covered by a preset | Vega-Lite adapter and constrained ChartSpec extensions | Agora |
| 3. New presentation component | New interaction or visual primitive that cannot be expressed declaratively | WidgetPluginProposal, reviewed Custom Series/Widget Plugin | Agora implementation, Pantheon governance integration |
| 4. New data/research capability | Missing data, calculation, statistical method or research engine | Existing capability/OSS extension or new governed adapter/worker | Pantheon |

A user request must be classified before implementation. Do not create a new backend service to solve a presentation-only gap. Do not add a chart renderer to solve a missing data or research capability.

## 6. OSS strategy

### 6.1 Visualization OSS

| Component | Intended use | Decision |
|---|---|---|
| Apache ECharts | Existing complex 2D visualizations, heatmap, graph/network, sankey, custom series | Retain as primary advanced renderer |
| Recharts | Existing ordinary React charts | Retain for existing simple charts |
| Vega-Lite | Declarative, AI-authored layered/faceted/concatenated and interactive views | Integrate as a restricted adapter only where existing ChartSpec/ECharts cannot express a required view |
| Vega runtime | Runtime/compiler dependency required by Vega-Lite integration | Include only as needed by the adapter |
| Lightweight Charts | Specialized high-performance financial time series and chart plugins | Benchmark only if ECharts fails a defined finance-chart acceptance target |
| Plotly.js | Specialized scientific/3D visualization | Defer until a concrete user requirement proves a gap |

Do not install every library. A library is admitted only when it solves a documented gap and passes the compatibility and security gates.

### 6.2 Analytics and Research OSS

| Component | Intended use | Product/capability owner |
|---|---|---|
| NumPy / Pandas / PyArrow | Existing numerical, tabular and columnar data foundations | Pantheon |
| SciPy / statsmodels | Statistical methods and econometrics | Pantheon |
| vectorbt | Rapid vectorized strategy backtesting | Pantheon |
| QuantLib | Derivatives pricing and fixed-income analytics | Pantheon |
| Qlib | Cross-sectional alpha and ML research | Pantheon |
| FinRL / RLlib / Ray Tune | Gated ML/RL research lanes | Pantheon |
| TA-Lib | Candidate technical-indicator implementation | Pantheon, only after parity evaluation |
| Polars | Candidate high-performance DataFrame processing | Pantheon, only after profiling |
| DuckDB | Candidate ad-hoc analytical SQL over Parquet | Pantheon, only after query workload proves need |

A Python package used by a research worker does not automatically become a browser-side dependency. A chart renderer does not become the authoritative calculator of a formal trading signal.

## 7. OSS integration policy

1. Prefer an existing integrated OSS component over a new implementation.
2. Prefer a local adapter and stable contract over direct coupling from Persona or browser code to an upstream package.
3. Pin the upstream version and resolve the full dependency graph for the actual runtime environment.
4. Verify the license, source provenance, maintenance state, platform/Python/Node compatibility and security advisories.
5. Prove real-backend behavior where the capability claims real computation; stub-only tests do not prove integration.
6. Compare numerical output before and after upgrades using the same frozen dataset, calendar, parameters, fees, slippage and random seed.
7. Keep each research framework in an isolated environment when dependency families conflict.
8. Use the existing OSS-A weekly inventory/compatibility workflow. Do not create a parallel scheduler.
9. A new OSS dependency or upgrade does not automatically grant a Persona a new tool or permission.
10. Keep execution and capital authority outside visualization and research adapters.

## 8. Relationship to existing design authorities

This architecture extends rather than replaces:
- Dynamic UI design pack dated 2026-06-28: Workspace Proposal, Widget Revision Proposal, Preview/Apply, Version History and Rollback.
- A3 Widget Registry and ChartSpec Grammar: canonical Widget Registry, data-source allowlist, transforms, interactions and sensitivity rules.
- D1 Custom Widget Plugin Pipeline: new Widget proposals require triage, UX/data/security review, sandbox implementation, tests, registry candidate, approval and controlled activation.
- Persona Tool Autonomy design dated 2026-12-01: Persona requests existing capabilities through governed tools; it must not rebuild the underlying OSS research engines.

The D1 pipeline is already design-frozen as a later-stage capability. This document does not claim that a general production Plugin Runtime has already been implemented.

## 9. Architecture decisions

| ID | Decision | Rationale |
|---|---|---|
| SA-01 | Agora owns the trader-facing workspace and Widget product | Prevents product boundary confusion |
| SA-02 | Pantheon remains invisible to trader-facing users | Preserves the Magic Ring requirement |
| SA-03 | ECharts and Recharts remain; Vega-Lite is an experiment behind an adapter | Avoids redundant renderers |
| SA-04 | ECharts Custom Series is evaluated before a separate finance chart engine | Reuses existing investment |
| SA-05 | Declarative specs are preferred over arbitrary generated frontend code | Security, portability and reproducibility |
| SA-06 | Formal calculations/backtests execute in Pantheon workers | Consistent governance and research lineage |
| SA-07 | Agora Widget and Pantheon Capability registries remain separate | Different objects and authorities |
| SA-08 | Existing OSS-A owns recurring inventory and upgrade review | Prevents duplicate governance |
| SA-09 | Personal Widget does not imply global admission or research approval | Separates user customization from platform trust |
| SA-10 | Research artifacts do not directly authorize orders or capital | Preserves execution boundary |

## 10. Non-goals

- Replacing Agora's existing Dynamic UI implementation.
- Rebuilding ECharts, Recharts, Vega, vectorbt, statsmodels, QuantLib or Qlib.
- Running arbitrary AI-generated React/JavaScript/HTML in the browser.
- Exposing Pantheon, MCP, Worker or internal service identities to traders.
- Automatically publishing a personal Widget to all users.
- Allowing a visualization or indicator proposal to bypass strategy, risk or execution governance.
- Upgrading OSS dependencies as part of this design-only package.
