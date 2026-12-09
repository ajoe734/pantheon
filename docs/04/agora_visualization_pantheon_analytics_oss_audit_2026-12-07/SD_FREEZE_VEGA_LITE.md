# SD Freeze — Vega-Lite adapter, CSP, lifecycle and renderer retirement

- Task references: `AGORA-VIZ-ARCH-V23-DOCS-20261208` and `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208`, as listed by [PR 8587](https://github.com/ajoe734/pantheon/pull/8587). These references do not assert live TaskStore assignment, dependencies or completion.
- Revision: **2.3**, corrected 2026-12-08. Retains the new freeze's compiler/lifecycle, lazy-loading, benchmark and EN/zh-TW obligations; replaces its conflicting version, budget, cancellation and retirement assumptions.
- Contract label: **SPECIFIED**. Exact dependency locks, adapter implementation, CSP deployment and measured acceptance are required outputs, not completed work.
- Authorities: [SD §8](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Schema/Registry freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor freeze](./SD_FREEZE_DATA_FACTOR.md), [task/PR dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md), [correction decisions](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md).

## 1. Evidence baseline and actual prerequisites

| Source | Inspected identity / finding | Delivery implication |
|---|---|---|
| execute-plans `src/agora/widgets/ChartSpecRenderer.tsx` | `03484ef46bdfeb953468ab39fce39f811b631ee6`; statically imports ECharts/Recharts; unsupported composed ChartSpec 2.0 is unavailable | Extend the existing renderer entry, add a disjoint lazy Vega module and migrate the actual Recharts subset |
| execute-plans `scripts/bundle-budget-check.mjs` | Same pin; measures the largest matching `index-*.js` Management entry and an `evidence-*.js` chunk | Its defaults are 800 × 1024 and 150 × 1024 gzip bytes. It does not measure every initial dependency or every Agora chunk as one total. |
| Pantheon `deploy/caddy/dev.Caddyfile.tmpl` | `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`; the FE block explicitly says CSP is intentionally omitted and contains no CSP header directive | The PR-listed `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208` responsibility must supply the actual FE policy and hosted evidence |
| Pantheon `deploy/caddy/staging.Caddyfile.tmpl` | Same pin; BFF-only reverse-proxy template | Do not infer the policy of every frontend deployment from this template or claim an observed absence of a live response header |
| Registry `widget_registry.v2.json` | Same BE pin; one of 42 entries permits Vega (`branch_flow_price_overlay`); no `factor_series` / `agora.factor.series` entry | Exact capability remains required. Factor activation needs its own reviewed Registry successor/projection and data-owner prerequisites, independent of plugin completion. |
| execute-plans resolver / `src/agora/i18n.ts` | Same FE pin; resolver/hook and `agoraCopy`/widget-state copy helpers exist | Extend the canonical Data V2 request and existing localization path; do not create a second resolver or assert that Vega keys already exist |

The Caddy statements above are source findings, not a hosted probe. Hosted Vega acceptance requires the served FE/BFF/Registry/build identities and actual response policy. Local module work can use a strict CSP test fixture while the existing CSP owner delivers its release; it does not wait for unrelated hosted tasks.

## 2. Version and dependency handoff

### 2.1 Canonical inputs

New writes are **WidgetSpec 2.2 + ChartSpec 2.1**, with generated types `WidgetSpecV2_2` / `ChartSpecV2_1` and action **`params`**. Read published ChartSpec 2.0 `args` and historical V1 inputs only through the shared version-dispatched adapters specified by Schema Freeze. Do not alter published constants, add a same-version `args|params|payload` union, or invent a handwritten Vega-specific ChartSpec.

The renderer receives an already authorized, versioned resolver result plus the exact Registry pin. Data V2 uses `data_source_id + query`, with `widget_type` as capability/projection cross-check and server-derived authority. The wire fields are the generated snake_case fields; an old task label referring to `params`/`registryVersion` is not a new query envelope. Workspace camelCase projections retain their declared API mapping.

The chosen adapter must be allowed by the pinned entry. `renderer_adapter: "vega_lite"` is explicit; unsupported capability/version returns `compatibility_unavailable`, with no silent ECharts or Recharts fallback. The Plugin Runtime is a separately reviewed component host that may consume approved chart adapters, not another general chart engine.

### 2.2 Locked packages and loading

The existing FE dependency/release owner supplies one exact compatible tuple of `vega-lite`, `vega` and `vega-interpreter`, lockfile integrity and generated build identities before the adapter task consumes it. Do not treat the previous draft's unverified `6.5.0 or latest 6.x` suggestion as a frozen or compatible release. Compatibility is proved by compiling, interpreting and rendering the actual allowed subset under the selected CSP.

Record the three exact versions in `WidgetSpecV2_2.dependency_pins.vega` (`vega_lite`, `vega`, `vega_interpreter`) and the existing release/OSS inventory. Reuse the `PERSONA-TOOL-OSS-A-20261201` inventory handoff; no second dependency inventory or downloader is introduced.

The planned module is `src/agora/widgets/adapters/VegaLiteChartAdapter.tsx` in execute-plans. It is a target addition, not existing source. The small FE-SEAM PR exposes the existing renderer's closed data/event/lifecycle interface first; the adapter owner then writes its own module PR. Load Vega through a dynamic import/React lazy boundary, and extract/lazy-load ECharts through the same canonical entry where compatible with current behavior. Use the current Vite build and pinned lockfile; `manualChunks` is an implementation choice, not a second loader.

### 2.3 Budget evidence and Recharts retirement

No measured 250–350 KiB incremental size or inevitable 800 KiB violation has been established. The adapter PR must report actual results from a production build:

| Measurement | Required evidence |
|---|---|
| Existing gate | Run `node scripts/bundle-budget-check.mjs`; report Management entry and Evidence chunk with their actual configured byte budgets |
| Initially loaded dependencies | Report the entry's eagerly imported dependency closure, not only a small facade chunk |
| Agora route | Report its loaded JS/CSS contribution and any dependencies already paid by the application |
| Lazy adapters/host | Report incremental compressed transfer and parse/evaluation cost for the selected Vega/ECharts/component chunks, including shared dependencies |

Extend the existing report/build evidence where needed. Do not introduce another budget system, infer a failure from package count, or hide eager dependencies outside the checked entry file.

Stop new Recharts assignments. Migrate the existing Agora metric/line/area/bar routing and relevant interactions/theme/accessibility behavior to ECharts, then delete `RechartsRenderer` and its Agora imports/dispatch in the same owning delivery. Test actual routing against Registry capability: current v2 entries do not allow Recharts even though the kind-only dispatcher selects it. This is a concrete parity defect, not proof that every feature of one library is a strict subset of another.

Removing the **repository dependency** additionally requires the existing owners of `src/components/ui/chart.tsx`, Management `PersonaEvaluationsTab`, `StrategyPerformanceTab` and `FormulaStudio` to migrate or prove no remaining imports. Agora retirement does not wait for those unrelated source changes, and their continued package use does not justify keeping Agora's replaced adapter. Document 08 owns those separate source dependencies and bounded compatibility obligations.

## 3. Closed ChartSpec-to-Vega-Lite compiler

### 3.1 Shape and field mapping

Validate the canonical schema, exact Registry entry, fields, adapter capability and data identity before compilation. The compiler emits Vega-Lite as an internal disposable result; users and saved Library payloads cannot supply raw Vega/Vega-Lite. Do not persist the generated runtime graph as a competing chart authority.

| Canonical input | Allowed presentation mapping |
|---|---|
| `line`, `area`, `bar`, `stacked_bar`, `heatmap`, `scatter` | Corresponding line/area/bar/rect/point presentation using approved existing encodings; stacking only when the canonical closed option and Registry permit it |
| `candlestick` | Host compiler creates bounded rule/body layers from registered time/open/high/low/close fields; no indicator calculation |
| `timeline` | Registered event-time ticks; `time` or `x` supplies one explicit temporal field, optional `y` supplies the declared category. Conflicting time bindings or an unspecified interval-span form are rejected. |
| `network`, `sankey`, `gauge`, `metric`, `table` under Vega | `UNSUPPORTED_VEGA_KIND`; retain their applicable canonical adapter/builtin route rather than substituting at runtime |
| `layer`, `facet`, `concat` | Preserve canonical structure, direction, field and selection semantics; one host input dataset shared by the composition |

Only actual canonical encoding properties are accepted. Published `field_encoding` contains `field`, `type`, `aggregate`, `scale`, `format` and `title`; it does **not** contain author-supplied `timeUnit`, `bin` or `sort`. The adapter cannot accept those as an extra Vega wire schema. A compiler-owned UTC scale/format setting is an internal presentation decision derived from source/workspace metadata, not an added author field.

Registry field membership and type validation apply to each encoding and tooltip. `source`/`target` fields do not make unsupported network marks legal. Existing format strings are treated as data under an approved formatter subset, never JavaScript callbacks; unsupported formatting is rejected by migration/validation rather than silently becoming executable code.

Depth ≤4, total canonical leaves ≤8, interactions ≤16 and selections ≤8 remain the common ceilings. The Vega subset additionally rejects more than 64 actual facet cells or a projected expansion above 80,000 data marks; candlestick body/wick expansion counts separately. These are conservative admission limits, not measured latency guarantees, and tighter source/Registry bounds win. The implementation must count expansion before constructing a graph, rather than accepting an unbounded number of facet groups under a shallow tree.

### 3.2 Presentation transforms are not Factor execution

The canonical grammar's transform enum is not permission to compile all listed operators into browser calculations. Approved Vega-local operations in this release are bounded **presentation-only** `filter`, `sort` and `top_k` over the already authorized rows. Their per-kind parameters are closed and published by the Schema Freeze owner:

| Transform | Closed parameter shape and behavior |
|---|---|
| `filter` | `{field, op, value}`; `op` is `eq\|lt\|lte\|gt\|gte\|between\|in`; a scalar is finite number/string/boolean, `between` has two ordered finite numeric bounds and `in` has at most 200 same-type scalar members. Field/type must match the pinned Registry/source contract. Compile structured predicates only. |
| `sort` | `{field, order}` with `order: "asc"\|"desc"`; stable order over registered scalar fields; nulls sort last for either direction, equal keys retain source row order, and numeric/string comparison semantics are fixed in fixtures |
| `top_k` | `{field, order, k}` with `k` an integer 1–10,000; stable sort and bounded visible subset of authorized rows, never a new source query or fabricated ranking score |

A source/query variant must explicitly permit any resulting server request. Unsupported filter/sort/selection query parameters stay local or unavailable under Data Freeze; the adapter cannot issue a hidden request with a new meaning.

`rolling_mean`, `rolling_sum`, `percent_change`, `zscore`, `normalize`, `winsorize`, statistical window/rank/percentile operations and joins must not implement financial/PIT semantics in Vega. Bind their precomputed governed result fields from the Data/Factor owner. A stored transform requesting an unimplemented local operation is rejected with `UNSUPPORTED_VEGA_TRANSFORM`; it is not silently skipped. In this initial subset, encoding-level aggregation, generic `aggregate`, `window`, `rank`, `percentile`, `bucket`, `time_bucket` and `join_by_key` are also rejected unless a later versioned presentation contract explicitly closes their semantics. This keeps one numerical authority without altering the published grammar for other supported readers.

Preserve finite valid zero, explicit null gaps and `validity_reason` from `factor_rule_eval.v2`. Never recompute rolling/percent-change/zscore locally, join source series by array index, interpolate missing bars, filter out invalid points merely to make a continuous line, or convert zero to null. Source time/PIT/unit metadata remains attached to the resolved result.

### 3.3 Dataset and selections

Inject one authorized input dataset named **`agora_host_rows`**. Compiler-created derived presentation dataflows may refer to it; no leaf fetches, arbitrary URL, extra source join or credentials are available to Vega. Use bounded defensive copies so Vega's internal dataflow does not mutate cached resolver rows.

Selection declarations retain their typed point/interval fields, projection and `global|union|intersect` resolution. Vega-Lite's own generated `params` property is an internal compiler output; the application action field remains canonical ChartSpec 2.1 `params`. Bind only compiler-generated, fixture-verified signal names for the pinned package tuple. Map them to the existing typed `selection.changed` / `selection.cleared` events, with source widget, group and revision identities. Unsupported selection projection/aggregation combinations fail validation. See the official [Vega-Lite selection contract](https://vega.github.io/vega-lite/docs/selection.html).

Coalesce local notifications with the existing host frame/event scheduling, suppress echoes by origin/revision and cap re-querying selection updates at 10/s per sync group. The host validates a permitted typed query change before invoking the resolver. Register listeners once and remove them on disposal; do not recursively call a new evaluation from inside the current signal callback.

## 4. Interpreter, loader and CSP contract

### 4.1 Verified upstream API

The official [Vega-Lite compiler](https://vega.github.io/vega-lite/usage/compile.html) returns the Vega specification as `compile(vlSpec).spec`. The official [Vega interpreter guide](https://vega.github.io/vega/usage/interpreter/) specifies AST parser output and the `expressionInterpreter` View option. The application must follow that path for the selected locked tuple:

```ts
const vgSpec = compile(approvedVegaLiteSpec).spec;
const runtime = vega.parse(vgSpec, null, { ast: true });
const view = new vega.View(runtime, {
  expr: expressionInterpreter,
  loader: denyLoader,
  renderer: "canvas",
  container,
  hover: true,
  tooltip: safeTextTooltip,
});
```

This is target adapter wiring, not code already present. Use the actual named export from the selected `vega-interpreter` package, checked by type/build tests. Compiler-generated expressions are allowed only as the consequence of the closed approved compiler; user expression/event text remains forbidden. Interpreter use does not by itself establish bounded compute cost.

### 4.2 No Vega resource loading

The [official View API](https://vega.github.io/vega/docs/api/view/) warns that initial loads can occur at construction; pass the deny loader **in the constructor**, never set it after initialization. The loader interface includes resource loading and URL sanitization; see the [upstream loader API](https://github.com/vega/vega-loader#api-reference) and verify the same interface against the selected locked package.

The application-owned loader must reject **both `load` and `sanitize`** for every URI, including relative/same-origin, protocol-relative, HTTP(S), data/blob and file schemes. Where the selected loader exposes `http` or `file` delegates, reject those too; do not inherit a default network/file delegate. Check image/hyperlink paths as well as dataset loads. This adapter admits no Vega image or hyperlink capability, so it needs no URI exception. Prove zero adapter-origin network requests with deliberate data/image/href payloads under the real locked runtime.

Reject raw `data.url`, user `datasets`/`data.values`, `href`/image marks, executable formatter/callback/HTML nodes, raw expressions/signals/event selectors and unregistered options. Host-injected row values are data: an ordinary literal string is never interpreted as a URL, HTML or program. Render permitted titles, labels and tooltips as text; validation must not become a second HTML execution path.

### 4.3 Shipped CSP and accessible presentation

The existing CSP task owns the full origin/style/image/connect policy for the application. Vega activation requires a script policy without `unsafe-eval` or unrestricted inline scripts; use approved self-hosted assets and the application's established nonce/hash policy if required. Do not assume that canvas alone satisfies `style-src` or that every app script/style origin is already compatible. Record actual served response headers, build identity and attempted blocked execution/resource probes.

Canvas is the default to bound SVG DOM growth, but accessibility remains required: the existing host supplies a meaningful accessible name, keyboard-operable controls, selection feedback and an accessible data/text alternative. Tooltips use a React/text handler over allowlisted `tooltip_fields`; no `innerHTML` and no unverified claim of a library's text-only mode.

Timestamps are governed UTC instants/session identifiers from the source. Do not accept zone-less instants or let browser locale reassign a bar. Use a UTC scale and source-declared pre-binned values where appropriate; any approved internal time-unit formatting is explicit. Workspace timezone display changes labels only, not the underlying time/PIT axis. The official [Vega-Lite time-unit guide](https://vega.github.io/vega-lite/docs/timeunit.html) distinguishes local defaults from UTC scale/time-unit options; non-UTC workspace labels use the shared host formatter and its pinned timezone policy.

## 5. Serialized updates, disposal and cancellation limits

The official [View API](https://vega.github.io/vega/docs/api/view/) requires awaiting a `runAsync()` result before invoking it again. Its documented signature has no AbortSignal argument. `finalize()` removes runtime timers/listeners; neither it nor a Promise timeout is a documented interruption of an executing JavaScript dataflow. The upstream [finalize implementation](https://github.com/vega/vega/blob/main/packages/vega-view/src/finalize.js) supplies cleanup, not a CPU preemption API.

The adapter implements these application rules:

1. One View and one serialized update chain per widget instance. Coalesce pending data/resize changes to the newest request/generation, then update `agora_host_rows`, dimensions and `resize()` before the next awaited evaluation. Do not enqueue an unbounded Promise chain.
2. On spec change, unmount, access loss or error, mark the generation disposed, stop new updates/listener effects, cancel host-owned fetches/RAF callbacks and disconnect host observers. Late async completion cannot repaint or dispatch into a newer generation.
3. Remove registered signal/data listeners, hide the tooltip and finalize the old View through an idempotent disposer. If evaluation is already in flight, track its completion and finalize/release its references when safe; do not label it aborted. A replacement waits for retirement of the old active View, rather than running multiple Views for one instance.
4. Bound input rows, bytes, graph/composition/expansion and local update rate before starting work. A timeout may show an unavailable state but cannot claim that synchronous CPU has stopped. If the admitted workload fails the response/cleanup budget, tighten admission or fix the implementation before activation; do not relax CSP or invent an unsupported abort API.

The generic input cap is **10,000 rows**, with no silent truncation. Factor's stricter **5,000 output-bar** cap and all weighted execution limits remain binding. `VEGA_DATA_LIMIT_EXCEEDED` and unsupported expansion produce a controlled local state. Data-provider cancellation uses the existing resolver/owner contract and is separate from Vega dataflow completion.

## 6. Reference performance and correctness fixtures

These are **required targets and test definitions**, not measured results.

| Fixture | Workload / purpose |
|---|---|
| Generic 10k single view | 10,000 synthetic OHLCV rows for line/candlestick rendering, with explicit timestamps, zeros, gaps and fixture digest; no live Factor evaluation is implied |
| Generic 10k composition | Four canonical leaves: price + precomputed synthetic overlay in a layer, with volume and precomputed synthetic drawdown in vertical concat; one 10,000-row host dataset and interval selection |
| Real Factor journey | At most 5,000 output bars from the real versioned governed provider; exact query/rule/dataset/Registry/PIT identities, explicit validity reasons and null gaps; never expand it into a 10k Factor request to satisfy the generic benchmark |
| Admission boundary | More than 10,000 rows, oversized serialized input, excess facet/mark expansion, disallowed transform and malformed version/field/action are rejected before heavy graph creation |
| Lifecycle race | Data/spec/access changes during an active evaluation, repeated resize, rapid unmount/remount and late resolver completion cannot resurrect disposed state or leak listeners/resources |

Reference environment is production Vite build, headless Chromium through the existing Playwright runner, 1280×800 desktop viewport and interpreter active. Record exact package/build/browser versions, CPU/memory runner allocation, fixture hashes and CSP. Measure at least 30 timed samples after 5 declared warm-ups for each admitted fixture; report first lazy-load transfer/evaluation separately so warm samples cannot conceal route-load cost.

- First render target: p95 ≤1,000 ms from validated input entering compilation through first completed render, excluding provider network latency but including compile/parse/View CPU.
- Local interval-selection target: p95 ≤200 ms for the allowed event/dataflow update; provider re-query time is reported separately.
- Ten mount/unmount cycles must leave no owned signal/data listener, ResizeObserver, RAF callback, pending update queue or detached View/canvas reference after any already-running evaluation settles. Report observed heap/resource evidence; do not call `finalize()` alone proof of leak freedom.

Verify value/time/zero/null/selection/accessibility parity and runtime Registry eligibility alongside timing. Failed budgets block acceptance of the affected activation, not unrelated source deployment or other module development.

## 7. EN / zh-TW localization and user-visible states

Use the existing `src/agora/i18n.ts` helpers and i18next resource registration. The following **full target keys** remove the draft's ambiguous duplicated prefix. They are not present at the inspected baseline. Keep scoped Vega copy/fixtures in its module; the thin FE wiring owner integrates shared localization files in the writer order of document 08.

| Full key | zh-TW copy | EN copy |
|---|---|---|
| `agora.widgets.vega.unsupportedKind` | 此圖表類型暫不支援進階檢視。 | This chart type is not supported by the advanced renderer. |
| `agora.widgets.vega.invalidSpec` | 圖表規格驗證未通過，無法顯示。 | Chart specification failed validation and cannot be rendered. |
| `agora.widgets.vega.dataLimitExceeded` | 資料筆數超過圖表顯示上限（10,000 筆），請縮小時間區間。 | Data exceeds the 10,000-row chart limit; please narrow the window. |
| `agora.widgets.vega.renderFailed` | 圖表繪製發生錯誤，請重新整理或調整設定。 | Chart rendering failed; please refresh or adjust the configuration. |
| `agora.widgets.vega.compatibilityUnavailable` | 此元件版本需要新版檢視引擎，目前暫時無法顯示。 | This widget version requires an updated renderer and is currently unavailable. |

Map unsupported kind to `unsupportedKind`, invalid schema/unsupported transform/expansion to `invalidSpec`, generic row-cap rejection to `dataLimitExceeded`, controlled evaluation failure to `renderFailed`, and missing pin/module/version to `compatibilityUnavailable`. Data/Factor-specific budgets and denied/empty/stale states keep their existing canonical localized messages; do not replace a 5,000-bar Factor error with the 10,000-row generic message. Diagnostics retain typed codes, but users never see raw exception strings or untranslated keys.

## 8. Delivery and acceptance dependencies

Document 08 is the task dependency authority. FE-SEAM and exact RENDER-PINS precede the VEGA module PR. ECharts parity and Vega modules can run independently. RENDER-FE-WIRE consumes their merged outputs and the relevant real data wiring, integrates the existing host/localization path and removes obsolete Agora Recharts code. Shared files, package locks and localization changes have actual ordered task dependencies; no manual patch-request transport exists.

Local strict-CSP tests can proceed before the real Caddy policy is deployed. Hosted activation depends on the actual CSP owner evidence. A Factor example additionally depends on safe Factor wiring, the same-owner Factor Registry release → FE generated projection → Factor enable chain and real provider/PIT/resource evidence. Generic non-Factor Vega examples do not wait for plugin delivery or unrelated Library journeys. Library installation acceptance adds its actual repository/UI/pin dependencies only when that journey is tested.

Required evidence includes canonical-version fixtures, rejected raw/executable/resource input, deny-loader probes, real policy/interpreter execution, numerical/time/null parity, selection-loop suppression, lifecycle races, measured build/load/runtime budgets, bilingual/accessibility checks and the retirement diff. Record exact component/wiring PRs and served artifact identities; source presence, CI success, deployment and hosted acceptance remain separate claims.
