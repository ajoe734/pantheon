# SD Freeze — Reviewed Widget Plugin Runtime, D1 Build/Release Pipeline & Host ABI (v2.3)

- Task: `AGORA-VIZ-ARCH-V23-DOCS-20261208` / governs `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261208`
- Revision: 2.3 (new contract freeze closing the WP-7 SD gap identified in the v2.2 audit)
- Date: 2026-12-08
- Contract label (SD §14.1): **SPECIFIED** — concrete D1 build/digest/manifest pipeline, Host ABI, ErrorBoundary isolation, `WidgetDataResolver` mediation, revocation polling/invalidation, CSP prerequisite, and zh-TW i18n keys are fixed. Implementation & hosted acceptance remain separate (`AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261208`).
- Parents: [SA v2.3](./01_SA_AGORA_DYNAMIC_VISUALIZATION_OSS.md), [SD v2.3 §§8, 11, 14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Schema/Registry Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor Freeze](./SD_FREEZE_DATA_FACTOR.md)

---

## 1. Reality Correction on D1 Pipeline & Prerequisites

1. **D1 reality check (v2.3 correction):** Earlier v2.0–v2.2 docs described D1 as an *"existing review/release pipeline"* to reuse. Code inspection confirms `docs/04/pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md` is a **70-line design note with zero implementation in either repository**. WP-7 therefore includes building the minimum real D1 build/digest/allowlist/revocation machinery inside `execute-plans` + `pantheon` Registry release metadata (without creating a new microservice or remote code uploader).
2. **Hard upstream prerequisites (serialized via TaskStore `depends_on`):**
   - `AGORA-VIZ-WP1-WIDGET-DATA-RESOLVER-20261207` (merged `#1201`) + `AGORA-VIZ-P0-FE-IF-MATCH-AND-PARAMS-20261208` (`params` + record-pinned `registryVersion` forwarding).
   - `AGORA-VIZ-P0-CADDY-CSP-BASELINE-20261208` (real Caddy CSP without `unsafe-eval` / arbitrary remote script origins).
   - `AGORA-VIZ-WP5-VEGA-LITE-ADAPTER-20261208` (serialized before WP-7 so `ChartSpecRenderer.tsx` / `src/agora/widgets/` has only one active FE writer at a time).

---

## 2. D1 Build-Time Allowlist & Digest Verification Architecture

Because native browser dynamic `import()` executes ES modules without returning raw chunk bytes to JS for SHA-256 verification, security relies on **build-pinned static chunk mapping + build-time chunk hashing + SRI + Registry release digest parity**:

1. **Build-time Plugin Manifest Generator (`execute-plans/scripts/generate-plugin-manifest.mjs`):**
   - Scans only reviewed, source-committed plugin entry directories under `execute-plans/src/agora/plugins/<plugin_id>/`.
   - Emits `execute-plans/src/agora/plugins/manifest.generated.ts` (and `public`/build metadata verified by `scripts/contract-drift-check.mjs`), mapping each allowed key `(plugin_id, plugin_version, host_api_version)` to:
     - a static Vite dynamic import thunk `() => import("./<plugin_id>/index.ts")` (no template-string dynamic URLs, no remote URLs, no `eval`/`new Function`);
     - `source_digest` (`sha256:<hex>` of the normalized plugin module source tree, matching `widget_registry.release.json` / `WidgetSpecV2_1.plugin.artifact_digest` for contract/CI verification);
     - `host_api_version` (`"1.0"`).
   - During `vite build` (`dist/`), a Vite plugin / post-build check computes the emitted chunk SRI/SHA-256 (`integrity="sha384-..."` / `artifact_digest`) and fails the build if any registered active plugin in `widget_registry.v2.json` is missing from `manifest.generated.ts` or has a mismatched `artifact_digest`.
2. **Fail-Closed Runtime Loader (`src/agora/plugins/PluginHost.tsx`):**
   - Before mounting any `render_mode === "plugin"` widget, `PluginHost` verifies in order:
     1. Registry entry exists in pinned `registry_version` with `render_mode === "plugin"` and `status === "active"` (not `"deprecated"`-blocked or `"revoked"`).
     2. Widget's `plugin_id`, `plugin_version`, `artifact_digest`, and `host_api_version` exactly match an entry in `manifest.generated.ts` AND the latest non-revoked release manifest entry.
     3. Plugin `host_api_version === CURRENT_PLUGIN_HOST_API_VERSION` (`"1.0"`).
     4. Any mismatch (unregistered `plugin_id`, unpinned version like `latest`/`^`, unknown `host_api_version`, digest mismatch, missing chunk, or `revoked` state) **fails closed immediately** with an explicit zh-TW product placeholder (`AGORA_PLUGIN_BLOCKED` / `AGORA_PLUGIN_REVOKED`) and **never** executes fallback code or fetches unpinned URLs.

---

## 3. Concrete Host ABI (`execute-plans/src/agora/plugins/hostAbi.ts`)

```ts
export const CURRENT_PLUGIN_HOST_API_VERSION = "1.0" as const;

export type PluginDataSnapshot = {
  state: "loading" | "ok" | "empty" | "stale" | "denied" | "unavailable";
  rows: ReadonlyArray<Readonly<Record<string, unknown>>>;
  asOf?: string;
  reason?: string;
};

export type PluginThemeContext = {
  mode: "dark" | "light";
  locale: "zh-TW" | "en";
  tokens: Readonly<Record<string, string>>;
};

export type PluginViewport = {
  width: number;
  height: number;
};

export type PluginInteractionBridge = {
  emitSelectionChanged: (payload: {
    groupId: string;
    selection: { instrument?: string; start?: string; end?: string; keys?: string[] };
  }) => void;
  emitSelectionCleared: (groupId: string) => void;
  emitChartInteraction: (interaction: {
    kind: string;
    args?: Readonly<Record<string, unknown>>;
  }) => void;
  requestQueryParamsUpdate: (patch: Readonly<Record<string, unknown>>) => void;
};

export type AgoraPluginMountArgs = {
  container: HTMLElement;
  widgetId: string;
  config: Readonly<Record<string, unknown>>;
  data: PluginDataSnapshot;
  theme: PluginThemeContext;
  viewport: PluginViewport;
  bridge: PluginInteractionBridge;
  signal: AbortSignal;
};

export type AgoraPluginUpdateArgs = {
  config: Readonly<Record<string, unknown>>;
  data: PluginDataSnapshot;
  theme: PluginThemeContext;
  viewport: PluginViewport;
};

export interface AgoraWidgetPlugin {
  readonly pluginId: string;
  readonly pluginVersion: string;
  readonly hostApiVersion: typeof CURRENT_PLUGIN_HOST_API_VERSION;
  mount: (args: AgoraPluginMountArgs) => void | Promise<void>;
  update: (args: AgoraPluginUpdateArgs) => void | Promise<void>;
  dispose: () => void;
}
```

### Host Isolation & Boundary Rules
1. **Error Boundary & Neighbor Isolation:** Every plugin mount is wrapped in a per-widget React `ErrorBoundary` + `try/catch` around `mount`/`update`/`dispose`. A throwing plugin renders the widget-local error card (`agora.widgets.plugin.crashed`) and invokes `dispose()` without crashing `WorkspaceGridEditor` or neighboring widgets.
2. **Data Mediation Only:** `requestQueryParamsUpdate` validates requested query parameter keys/limits against the widget's Registry `allowed_data_sources` and `WidgetSpecV2_1.query` schema, then delegates exclusively to `WidgetDataResolver` (`POST /bff/agora/trading-data/query`). Plugins never receive auth headers, tenant/user IDs, OpenClaw/MCP clients, or broker/order callbacks.
3. **Interaction Validation:** `emitChartInteraction` validates `kind` and `args` against the widget's Registry `allowed_interactions` before forwarding; forbidden actions (`place_order`, etc.) are rejected and logged via redacted telemetry.
4. **Zero-Leak Cleanup:** Host attaches one `AbortController` and `ResizeObserver` per mounted instance. On unmount, upgrade/rollback, logout, or revocation, host aborts `signal`, disconnects `ResizeObserver`, calls `plugin.dispose()`, and clears `container.textContent = ""`.

---

## 4. Real-Time Revocation & Lifecycle Policy

1. **Active-Session Revocation Detection:**
   - `PluginHost` reads release revocation status from `GET /bff/agora/library/releases/{release_id}` / `widget_registry.release.json` status endpoint on:
     - Workspace mount / reload / Library install or upgrade;
     - Window focus / visibility restore (throttled to `>= 60s`);
     - Periodic bounded ETag-conditional revalidation (`>= 60s` while any plugin widget is mounted).
   - If the active `plugin_id` + `plugin_version` or its Library release transitions to `revoked`, `PluginHost` **immediately** calls `plugin.dispose()`, clears cached data rows for that widget, and renders `agora.widgets.plugin.revoked` (pinned version NEVER overrides security revocation).
2. **First Reviewed Shipped Plugin (WP-7 Required Deliverable):**
   - Ship at least one real D1-reviewed plugin under `execute-plans/src/agora/plugins/branch_signal_matrix/` (e.g., `plugin_id: "branch_signal_matrix"`, `plugin_version: "1.0.0"`, `host_api_version: "1.0"`) registered in `pantheon:services/control-plane/specs/agora/widget_registry.v2.json` and `widget_registry.release.json` (and synced to `execute-plans` via `contract-drift-check.mjs`).
   - Verify full lifecycle: install → render with `WidgetDataResolver` data → resize/theme/interaction → reload → explicit upgrade (`1.0.0` → `1.0.1` or test fixture version) → rollback → simulated `revoked` block → 10× mount/unmount zero listener leak.

---

## 5. zh-TW i18n Keys & Product-Safe Error Copy (`src/agora/i18n.ts`, RC6)

| Key (`agora.widgets.plugin.*`) | zh-TW Copy | EN Copy |
|---|---|---|
| `plugin.loading` | 擴充元件載入中… | Loading plugin widget… |
| `plugin.unpinnedRejected` | 此擴充元件未鎖定安全版本，無法載入。 | This plugin lacks a pinned safe version and cannot be loaded. |
| `plugin.digestMismatch` | 擴充元件完整性驗證失敗，已封鎖執行。 | Plugin integrity check failed; execution blocked. |
| `plugin.incompatibleHost` | 此擴充元件與目前工作區版本不相容。 | This plugin version is incompatible with the current workspace host. |
| `plugin.revoked` | 此擴充元件已被安全停用，無法顯示。 | This plugin has been disabled by security policy and cannot render. |
| `plugin.crashed` | 擴充元件執行異常，已隔離保護工作區。 | Plugin encountered an error and was safely isolated. |
