# SD — Agora Widget Runtime & Pantheon Capability Contract

- Version: 1.0
- Date: 2026-12-07
- Status: proposed detailed design; requires implementation task decomposition and contract review
- Parent: [SA](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md)

## 1. Logical architecture

```text
Trader / Trader-facing Persona
        |
        v
Agora Workspace + AI Workspace Designer
        |
        +--> Workspace Compiler
        |       |
        |       +--> Widget Catalog (product definitions)
        |       +--> Widget SDK / Renderer Registry
        |       +--> ChartSpec Renderer (ECharts / Recharts)
        |       +--> Vega-Lite Adapter (candidate)
        |       +--> Custom Widget proposal / release UI
        |
        +--> Typed Data Binding / Capability Request
                    |
                    v
             Product-facing BFF contract
                    |
                    v
       [internal routing hidden from Agora user]
                    |
                    v
              Pantheon Capability layer
                    |
          +---------+----------+
          |                    |
     Data adapters       Research/Analytics
          |                    |
          |             isolated OSS workers
          |                    |
          +----------+---------+
                     |
            Versioned Artifact Store
                     |
            authorized typed response
                     |
                     v
             Agora Renderer / Widget
```

The browser calls only Agora product APIs. Agora server-side services perform authorization and capability routing. The browser never calls an internal Worker, MCP server or research container directly.

## 2. Core object model

### 2.1 Widget Catalog Entry (Agora-owned)

Minimum fields:

```ts
type WidgetCatalogEntry = {
  widgetType: string;             // immutable canonical identifier
  displayName: string;
  description: string;
  category: string;
  rendererMode: "builtin" | "chart_spec" | "vega_lite" | "plugin";
  rendererId: string;
  widgetSpecSchemaVersion: string;
  supportedChartKinds: string[];
  supportedDataBindings: string[];
  allowedInteractions: string[];
  sensitivityCeiling: "public_market" | "user_private" | "broker_sensitive" | "restricted";
  lifecycle: "draft" | "candidate" | "active" | "deprecated" | "retired";
  pluginVersion?: string;
  rendererDigest?: string;
};
```

This catalog defines what the product can display and configure. It is not the authority for market-data entitlement or research execution.

### 2.2 Workspace Recipe (Agora-owned)

The recipe stores:
- workspace and owner scope;
- views and layout grid;
- Widget instances and instance configuration;
- ChartSpec/Vega-Lite spec version and digest;
- Widget Catalog version;
- per-instance data binding references;
- presentation version and change log.

The recipe must not contain credentials, raw private source payloads, unbounded user code, or Pantheon internal service URLs.

### 2.3 Capability Catalog (Pantheon-owned)

Minimum capability metadata:

```ts
type CapabilityDescriptor = {
  capabilityId: string;
  version: string;
  inputSchemaRef: string;
  outputSchemaRef: string;
  requiredScopes: string[];
  allowedTenantContext: "authenticated_tenant";
  dataSensitivity: string;
  freshnessPolicy: string;
  pointInTimePolicy?: string;
  resourceBudget: {
    maxRows: number;
    maxLookback: string;
    timeoutMs: number;
    maxMemoryMb?: number;
  };
  executionMode: "read" | "research";
  activationState: "active" | "deferred" | "disabled";
};
```

The capability identifier is internal. Agora maps it to a product-facing feature label. The browser must not receive internal service routing or internal tool names.

### 2.4 Data Binding

A Widget references an approved semantic data binding, not an arbitrary URL or SQL statement.

```ts
type WidgetDataBinding = {
  bindingId: string;
  outputSchemaVersion: string;
  parameters: Record<string, string | number | boolean | string[]>;
  requestedWindow?: {
    start?: string;
    end?: string;
    interval?: string;
  };
};
```

The server resolves the binding against authenticated user/tenant context. The client cannot submit or override tenant ID, user ID, provider credentials, arbitrary BFF path, SQL, or raw Worker URL.

## 3. Request and response envelope

### 3.1 Capability request

```json
{
  "request_id": "uuid",
  "product_feature": "indicator_snapshot",
  "contract_version": "1.0",
  "binding_id": "approved-semantic-binding",
  "parameters": {
    "instrument": "2330",
    "window": 20,
    "interval": "1d"
  },
  "requested_at": "RFC3339"
}
```

The product-facing feature name is mapped server-side to the internal capability. The browser must not be allowed to select arbitrary worker or MCP identifiers.

### 3.2 Result envelope

```json
{
  "request_id": "uuid",
  "status": "ready",
  "result_schema": "indicator_snapshot.v1",
  "data": {},
  "freshness": {
    "as_of": "RFC3339",
    "state": "fresh"
  },
  "lineage": {
    "artifact_ref": "opaque-product-safe-reference",
    "dataset_version": "opaque-version",
    "calculation_version": "opaque-version"
  },
  "warnings": []
}
```

Lineage shown to the trader is a product-safe reference. Privileged technical provenance remains in the internal audit/artifact store.

### 3.3 Degraded/unavailable behavior

- A missing or unauthorized data source returns an explicit unavailable/degraded state; never substitute mock data in strict live mode.
- A stale result must carry freshness metadata and must not silently be presented as current.
- Unsupported chart grammar returns a validation issue and a fallback or proposal path.
- Internal exceptions are translated into user-safe error codes.
- Retry behavior must be idempotent and bounded; research requests have stable request IDs and run IDs.

## 4. Rendering architecture

### 4.1 Renderer selection

| Renderer | Use |
|---|---|
| Builtin | Existing fixed product Widgets |
| ChartSpec | Existing constrained 13-kind chart grammar |
| Vega-Lite Adapter | Candidate for declarative layered/faceted/concatenated analytical views |
| ECharts Custom Series | First candidate for specialized visual marks not expressible in current grammar |
| Plugin Renderer | Only after D1 proposal/review/release lifecycle is implemented and accepted |

The existing renderer modes and code must be inspected before adding a new mode. Do not infer that the A3 design's `plugin` enum means a production Plugin Runtime already exists.

### 4.2 Vega-Lite adapter rules

Vega-Lite is a renderer adapter, not a replacement for WidgetSpec or the Capability layer.

- Accept only a restricted schema subset.
- Allowlist marks, encodings, transforms, scales, selections and composition operators.
- Prohibit arbitrary expression strings, external data URLs, remote scripts, event handlers and unapproved data access.
- Bind data only through an approved semantic binding.
- Enforce maximum rows, marks, layers, facets, points and render time.
- Store Vega-Lite version and normalized spec digest with the Widget version.
- Run schema validation, security tests, visual tests and performance tests before release.
- Provide a fallback or explicit unsupported state if the installed renderer cannot render a spec.

Implementation should use Vega-Lite's documented grammar and runtime for the actual required views, with contract, security, visual and performance acceptance tests. Synthetic/historical fixtures are test inputs, not a separate technology-feasibility project. It must not be connected to live trading actions.

### 4.3 ECharts Custom Series rules

Before adding Lightweight Charts or Plotly.js, benchmark ECharts Custom Series on at least two representative trader requests:
1. a specialized accumulation/flow heatmap;
2. a custom financial range/volume-profile visualization.

Record frame time, data preparation time, interaction latency, memory, bundle impact, accessibility and visual parity. If ECharts meets the agreed acceptance targets, do not add another renderer for the same use case.

## 5. Indicator and calculation architecture

### 5.1 Separate formula definition from execution

A trader may create an indicator definition in Agora. The definition is a versioned, typed declarative object, not arbitrary Python or JavaScript.

Example:

```json
{
  "indicator_id": "user.private.flow_concentration",
  "version": "0.1.0",
  "inputs": [
    {"name": "buy_volume", "type": "series<float>"},
    {"name": "sell_volume", "type": "series<float>"}
  ],
  "parameters": [
    {"name": "window", "type": "integer", "default": 20, "min": 2, "max": 250}
  ],
  "expression": {
    "op": "divide",
    "args": [
      {"op": "rolling_sum", "input": "buy_volume", "window": "window"},
      {"op": "add", "args": [
        {"op": "rolling_sum", "input": "buy_volume", "window": "window"},
        {"op": "rolling_sum", "input": "sell_volume", "window": "window"}
      ]}
    ]
  },
  "output": {"name": "concentration", "type": "series<float>"}
}
```

This is illustrative; it is not an approved production schema yet.

### 5.2 Execution tiers

| Tier | Purpose | Execution |
|---|---|---|
| UI preview | Check parameters and visual shape with small synthetic/sample data | Agora client-side safe subset or mocked preview; never authoritative |
| Personal research | Explore a formula against authorized historical data | Pantheon isolated research capability |
| Formal strategy research | Produce reproducible evidence for a StrategySpec | Pantheon worker with frozen dataset, code/spec digest, parameters, calendar and cost model |
| Production signal | Use in a monitored strategy path | Existing strategy approval and execution governance; not granted by Widget publication |

### 5.3 OSS reuse

- Use existing factor/indicator implementations where equivalent and validated.
- Evaluate TA-Lib only after comparing formula definitions, warm-up, NaN policy, session reset, timezone, adjustment and numerical parity against existing indicators.
- Use NumPy/Pandas/SciPy/statsmodels or existing dedicated workers where appropriate.
- Do not add a generic new computation microservice for every new indicator.
- Formal calculations must carry version, dataset lineage, parameter set, unit, frequency and missing-data policy.

## 6. Custom Widget Plugin lifecycle

The existing D1 pipeline remains the authority:

```text
WidgetPluginProposal
  -> triage
  -> UX/data/security review
  -> sandbox implementation in execute-plans feature branch
  -> unit/visual/performance/privacy tests
  -> registry candidate
  -> independent review/approval
  -> versioned Widget Registry release
  -> controlled activation
  -> monitoring
  -> deprecation/retirement
```

A proposal must include:
- problem and target strategy lenses;
- why existing WidgetSpec/ChartSpec/renderer cannot satisfy it;
- required data sources and fields;
- visual grammar and interactions;
- sensitivity and tenant scope;
- performance estimate and resource budget;
- example fixture/mock and acceptance criteria;
- owner, reviewer, rollback and compatibility plan.

Security rules:
- no arbitrary remote code or iframe;
- no runtime eval/new Function;
- no browser-provided backend path or source URL;
- no hidden capability expansion;
- no broker, order, capital or RuntimeBinding authority;
- renderer follows Agora semantic tokens and accessibility;
- max render budget, row/node/point caps and explicit cleanup.

## 7. Capability gap classification

Every unsupported request is classified once:

| Gap type | Example | Owner and action |
|---|---|---|
| Composition gap | Existing chart can do it but is not configured | Agora Workspace Compiler |
| Grammar gap | Need a multi-view or special transform | Agora ChartSpec/Vega-Lite adapter |
| Renderer gap | Need a unique visual primitive or interaction | Agora WidgetPluginProposal / Custom Series |
| Data gap | Required field/provider is absent | Pantheon Source/Data owner |
| Calculation gap | New indicator/statistical method is absent | Pantheon Research/Indicator owner |
| Research engine gap | Existing OSS cannot support method/scale | Pantheon OSS/Worker owner |
| Governance gap | Entitlement, privacy or permission not approved | Pantheon Governance; fail closed |

Do not create a new task for a symptom if an existing task or root-cause class already owns it. Attach the finding to the canonical owner.

## 8. Versioning and compatibility

- Widget type identifiers are immutable.
- Widget/plugin versions use SemVer.
- Workspace recipes pin Widget and renderer versions.
- ChartSpec/Vega-Lite grammar versions are explicit.
- Capability input/output schema versions are explicit.
- Research artifacts pin calculation version, dataset version, parameters and runtime image digest.
- Breaking changes require a new major version and a recipe/artifact migration plan.
- Old recipes must either remain renderable through a compatibility adapter or be explicitly marked as requiring migration.
- A renderer update must not mutate the meaning of a saved calculation.

## 9. Security and privacy

1. Tenant/user scope comes from authenticated server context, never editable Widget fields.
2. Widget sensitivity cannot be lower than its source data sensitivity.
3. Data-source field allowlists are enforced server-side.
4. Query lookback, row count, joins, worker time and memory are bounded.
5. Personal Widgets default to private.
6. Shared Catalog publication requires review and explicit visibility selection.
7. Private user data, prompts, raw broker records and secrets cannot be used to train cross-user artifacts without the existing privacy/consent gates.
8. Internal service names and error traces are not exposed to trader-facing clients.
9. Research artifacts are draft/non-executable by default.
10. No chart or indicator path may directly create an order or grant capital authority.

## 10. Observability

Capture internally:
- workspace and Widget version;
- renderer and grammar version;
- request/run IDs;
- capability/schema version;
- dataset and calculation lineage;
- duration, row/point count, memory and failure class;
- authorization decision and policy version;
- artifact checksum and result freshness.

Trader-facing telemetry must be product-safe and must not reveal internal service identities. Operational telemetry is retained under existing storage and retention policies; do not add unbounded persistent writers.

## 11. API contract change policy

Do not add endpoints until a gap is proven against current Agora BFF and existing API contracts.

Any additive contract change must:
- be versioned and documented;
- have OpenAPI and generated TypeScript parity;
- include tenant-scope and sensitivity validation;
- have idempotency and error mapping;
- have contract tests on both repositories;
- preserve current Workspace Proposal, Widget Revision and rollback behavior;
- be accepted by both the Agora frontend owner and Pantheon BFF/capability owner.

## 12. Acceptance scenarios

1. Trader creates a four-pane synchronized chart using existing authorized data; no new backend service is needed.
2. Persona creates a constrained Vega-Lite proposal; validator rejects an unapproved URL/expression.
3. Trader requests a bespoke heatmap; system creates WidgetPluginProposal rather than injecting code into the browser.
4. Widget requests a missing market-data field; user sees a safe unavailable message while Pantheon internally routes a data-capability gap.
5. New indicator is previewed, then executed in isolated research; artifact contains dataset/spec/parameter/runtime lineage.
6. A Widget is shared; it does not expose its owner's private data or change its capability permissions.
7. Revoking a data entitlement degrades the Widget and blocks further requests without leaking backend details.
8. A renderer upgrade can still render an old saved recipe or explicitly requests migration.
9. Research output remains non-executable and cannot create broker orders.
10. User-facing pages, browser network calls and error messages contain no Pantheon service or infrastructure identity.
