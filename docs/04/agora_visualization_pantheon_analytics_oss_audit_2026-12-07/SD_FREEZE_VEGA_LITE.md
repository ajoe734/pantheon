# SD Freeze — Vega-Lite Adapter, Bundle Budget, Recharts Retirement & CSP Contract (v2.3)

- Task: `AGORA-VIZ-ARCH-V23-DOCS-20261208` / governs `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208`
- Revision: 2.3 (new contract freeze closing the WP-5 SD gap identified in the v2.2 audit)
- Date: 2026-12-08
- Contract label (SD §14.1): **SPECIFIED** — compiler subset, security hardening, CSP prerequisite, bundle lazy-loading, Recharts retirement path, benchmark fixture, and zh-TW i18n keys are fixed. Implementation & hosted acceptance remain separate (`AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208`).
- Parents: [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD v2.3 §§8, 11, 14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Schema/Registry Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor Freeze](./SD_FREEZE_DATA_FACTOR.md)

---

## 1. Source Baselines & Blocking Prerequisites

| Item | Verified Baseline | Prerequisite Status in v2.3 |
|---|---|---|
| `execute-plans` `ChartSpecRenderer.tsx` | `03484ef46` (PR #1201 merged) | Currently statically imports both `echarts-for-react` and `recharts` at module top level; composed `ChartSpec 2.0` nodes (`layer`/`facet`/`concat`) currently return `compatibility_unavailable` |
| `execute-plans` `scripts/bundle-budget-check.mjs` | `03484ef46` | Enforces initial JS gzip `<= 800 KB` (`index-*.js`) and Evidence async chunk `<= 150 KB` |
| `pantheon` `deploy/caddy/*.Caddyfile*` | `ead9b7c60` | **Currently omits `Content-Security-Policy` header** (`dev.Caddyfile.tmpl:31–33` comment: *"CSP is intentionally omitted here"*). **WP-5 hosted acceptance is BLOCKED on `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208`** shipping real CSP without `unsafe-eval`. |
| `pantheon` `widget_registry.v2.json` | `ead9b7c60` (PR #8561) | Currently only 1 of 42 entries (`branch_flow_price_overlay`) allows `vega_lite`; `factor_series` is not yet registered (`AGORA-VIZ-P0-FACTOR-HARDENING-20261208`) |
| `execute-plans` `WidgetDataResolver.ts` | `03484ef46` (PR #1201) | Needs `params` + record-pinned `registryVersion` forwarding (`AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208`) before Vega-Lite can display Factor-Series examples |

---

## 2. Dependency Tuple, Lockfile & Lazy-Chunk Architecture

1. **Pinned package tuple (`execute-plans/package.json` + `package-lock.json`):**
   - Select and exact-pin one mutually compatible tuple of `vega-lite` (candidate `6.5.0` or latest compatible `6.x`), `vega`, and `vega-interpreter` with exact resolved versions in `package-lock.json` and `WidgetSpecV2_1.dependency_pins.vega` (`{vega_lite, vega, vega_interpreter}`).
   - Never infer compatibility from matching major versions; verify `vega-lite.compile(vlSpec)` → `vega.parse(vgSpec, null, { ast: true })` → `new vega.View(runtime, { expr: vegaInterpreter, ... })` in unit + Playwright CSP tests.
   - Extend `PERSONA-TOOL-OSS-A-20261201` inventory handoff evidence in WP-5 PR evidence.

2. **Mandatory Code Splitting & Bundle Budget Guard:**
   - Adding `vega-lite` + `vega` + `vega-interpreter` (~250–350 KB gzipped) statically into `ChartSpecRenderer.tsx` would violate `scripts/bundle-budget-check.mjs` (`initialManagementJsGzipBytes <= 800 KB`).
   - Therefore, WP-5 **MUST**:
     1. Refactor `ChartSpecRenderer.tsx` so `VegaLiteAdapter` (`src/agora/widgets/adapters/VegaLiteChartAdapter.tsx`), `ECharts` (`echarts-for-react` / `echarts`), and any non-critical heavy chart engine load via `React.lazy` / dynamic `import(...)` chunks (`vite.config.ts` manualChunks / dynamic split).
     2. Record incremental gzipped chunk sizes for the initial entry chunk and the Vega chunk in WP-5 `evidence.json` and run `node scripts/bundle-budget-check.mjs` as a required gate.

3. **Recharts 2.15.4 Retirement Direction (4 Engines → 2 Chart Engines + Plugin Host):**
   - **Architectural correction (v2.3):** Maintaining four parallel rendering engines (`ECharts`, `Recharts`, `Vega-Lite`, `Plugin Runtime`) quadruples theme/dark-mode, resize, tooltip, a11y, and linked-selection maintenance. Recharts 2.15.4 only renders basic `line` / `area` / `bar` — a strict subset of both ECharts and Vega-Lite.
   - **Concrete plan:**
     - Retain `RechartsRenderer` during WP-5 only as a bounded `TEMP_COMPAT` target while migrating `line` / `area` / `bar` `ChartSpecRenderer` cases onto ECharts (or Vega-Lite when `renderer_adapter === "vega_lite"`), preserving visual/DOM test parity and existing `data-testid` contracts.
     - Once all callers of `RechartsRenderer` pass parity on ECharts/Vega-Lite (targeted completion inside `WP-5` or a dedicated follow-through before `AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207`), delete `RechartsRenderer` and remove `"recharts"` from `execute-plans/package.json` and `package-lock.json` (`07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md`). Do not upgrade to Recharts 3.x.

---

## 3. ChartSpec 2.0 → Vega-Lite Subset Compiler Contract

### 3.1 Allowed Structural Mapping

- **Leaf (`node_type === "leaf"`):**
  - Allowed `kind` values for `vega_lite` adapter: `line`, `area`, `bar`, `stacked_bar`, `heatmap`, `scatter`, `timeline`, `candlestick` (rendered as layered `rule` + `bar` marks). Unsupported kinds (`network`, `sankey`, `gauge`, `metric`, `table`) MUST fail closed at validation time (`UNSUPPORTED_VEGA_KIND`) rather than falling back to ECharts or rendering blank.
  - Encodings map strictly from `ChartSpecV2_leaf.encodings` (`x`, `y`, `color`, `size`, `shape`, `opacity`, `row`, `column`, `open`, `high`, `low`, `close`, `volume`, `time`) with explicit `type` (`quantitative | temporal | nominal | ordinal`) and allowlisted `aggregate` / `timeUnit` / `bin` / `sort`.
  - **Transforms:** map only allowlisted `ChartSpecV2_transform.type` (`filter`, `sort`, `top_k`, `aggregate`, `window`, `rolling_mean`, `rolling_sum`, `percent_change`, `rank`, `percentile`, `normalize`, `winsorize`, `zscore`, `bucket`, `time_bucket`, `join_by_key`) into compiled Vega-Lite transform objects using structured predicates only.
- **Composition (`layer`, `facet`, `concat`):**
  - Strictly enforce `MAX_CHART_DEPTH = 4` and `MAX_CHART_LEAVES = 8` (already frozen in `chart_spec_v2.schema.json` and `registry.ts`).
  - All leaves in a composition share **one** host-injected named dataset (`data: { name: "agora_host_rows" }`), never duplicating source fetches per leaf.
- **Selections & Linked Interactions:**
  - Map `ChartSpecV2.selections[]` (`type: "point" | "interval"`, `fields[1..4]`, `encodings[0..2]`, `resolve: "global" | "union" | "intersect"`, `group_id`) to Vega-Lite `params` (`select` + `resolve`) and wire `view.addSignalListener(...)` to `WorkspaceInteraction` (`selection.changed` / `selection.cleared`) with `(sourceWidgetId, groupId, revision)` loop suppression and `requestAnimationFrame` coalescing (max 10 re-querying selection updates/s per sync group).
  - Map `ChartSpecV2.interactions` (`args` in 2.0, normalized via shared `toNormalizedChartInteraction` helper from `1.0 params`) via `onInteraction` callback.

### 3.2 Hard Security & Expression Rejections (Fail-Closed)

The compiler & validator MUST reject (never strip silently and continue) any spec or runtime data containing:
1. User-supplied raw Vega/Vega-Lite JSON (`$schema`, `autosize`, `usermeta`, `datasets`, `data.url`, `data.values` remote feeds), raw `expr` strings, `calculate` expression text, `signal` strings, or `event` selector strings.
2. Any URL scheme (`http://`, `https://`, `javascript:`, `data:` except host-controlled inline non-executable assets), `href` channels, or raw HTML strings in titles/labels/tooltips.
3. Unregistered `palette_ref` / `number_format_ref` values outside `chart_spec_v2.schema.json` enums.

---

## 4. Runtime Security, CSP, Tooltip & Timezone Hardening

1. **Zero `unsafe-eval` via `vega-interpreter`:**
   - Always compile via `compile(vlSpec).spec` → `vega.parse(vgSpec, null, { ast: true })` → `new vega.View(runtime, { expr: expressionInterpreter, loader: DENY_REMOTE_LOADER, renderer: "canvas", hover: true })`.
   - **`DENY_REMOTE_LOADER`:** construct an explicit custom Vega `loader` whose `load(uri)` and `http(uri)` immediately reject with `Error("agora_vega_remote_loader_denied")`. Pass it in `new vega.View(...)` options at construction time—never mutate after initialization.
2. **Renderer Mode & CSP:**
   - Default `renderer: "canvas"` (avoids large-SVG DOM bloat at 10,000 rows and works cleanly under strict `style-src` / `img-src`).
   - Verified under real Caddy CSP from `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208`: `script-src 'self'` with **no `'unsafe-eval'`** and **no `'unsafe-inline'` scripts**.
3. **XSS-Safe Tooltip Rendering:**
   - Do **not** inject raw HTML from data fields into `tooltip`. Use a custom React/text tooltip handler (or escaped plain-text formatter via `vega-tooltip` text-only mode / `view.tooltip(handler)` writing React text nodes only) reading only allowlisted `tooltip_fields`.
4. **Canonical Market Timestamps (UTC / Session Alignment):**
   - Backend timestamps are UTC/exchange-session ISO timestamps from `TradingDataService`. Compile temporal encodings with `timeUnit: { unit: ..., utc: true }` and explicit display formatter in `Asia/Taipei` or UTC per workspace contract—never rely on implicit browser-local timezone parsing (`new Date(dateStr)` without zone).
5. **Lifecycle & Resource Cleanup:**
   - Exactly one active `vega.View` per widget instance; on data/resize update use `view.data("agora_host_rows", rows).resize().runAsync()`; on unmount/spec change/error call `view.finalize()`, clear all signal listeners, and abort pending `runAsync` work.
   - Hard admission cap: reject `> 10,000` input rows (explicit `VEGA_DATA_LIMIT_EXCEEDED` degraded/unavailable state, never silent truncation without notice).

---

## 5. Reference Performance Benchmark Fixture (SD §14.3 Closure)

- **Reference environment:** Headless Chromium (Playwright in CI / dev runner), desktop viewport `1280×800`, production build (`vite build`), `vega-interpreter` AST evaluator active, real Caddy strict CSP (no `unsafe-eval`).
- **Benchmark workload:**
  1. Single-leaf `line` / `candlestick` chart with **10,000** synthetic OHLCV rows;
  2. **4-leaf** layered + vertically concatenated composition (`layer` of price + Factor-Series MA overlay, `concat` with volume bar and drawdown area) sharing one **10,000-row** dataset with interval brush selection across leaves.
- **Measured targets (excluding network latency):**
  - `p95` first render (`mount` → `view.runAsync()` resolved) `<= 1,000 ms`;
  - `p95` local interval selection update `<= 200 ms`;
  - Repeat 10× mount/unmount memory/listener check: zero lingering `ResizeObserver`, signal listeners, or detached DOM/canvas references.

---

## 6. zh-TW i18n Keys & Product-Safe Error Copy (`src/agora/i18n.ts`, RC6)

WP-5 MUST add localized EN/zh-TW messages in `execute-plans/src/agora/i18n.ts` (never hardcoded English strings or internal error tokens in UI):

| Key (`agora.widgets.vega.*`) | zh-TW Copy | EN Copy |
|---|---|---|
| `vega.unsupportedKind` | 此圖表類型暫不支援進階檢視。 | This chart type is not supported by the advanced renderer. |
| `vega.invalidSpec` | 圖表規格驗證未通過，無法顯示。 | Chart specification failed validation and cannot be rendered. |
| `vega.dataLimitExceeded` | 資料筆數超過圖表顯示上限（10,000 筆），請縮小時間區間。 | Data exceeds the 10,000-row chart limit; please narrow the window. |
| `vega.renderFailed` | 圖表繪製發生錯誤，請重新整理或調整設定。 | Chart rendering failed; please refresh or adjust the configuration. |
| `vega.compatibilityUnavailable` | 此元件版本需要新版檢視引擎，目前暫時無法顯示。 | This widget version requires an updated renderer and is currently unavailable. |
