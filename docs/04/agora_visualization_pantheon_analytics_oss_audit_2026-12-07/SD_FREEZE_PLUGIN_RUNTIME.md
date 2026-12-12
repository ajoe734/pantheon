# SD Freeze — Reviewed Widget Plugin Delivery, Artifact Identity and Host Runtime

- Revision: **2.3**, corrected 2026-12-08.
- Provenance: the draft introduced in PR #8587 at `e513f1e60f36bb0b73669130d7e1bfe8c1cb765f` referenced `AGORA-VIZ-ARCH-V23-DOCS-20261208` / `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261208`. These are recorded source references, not a claim that this document creates, dispatches or completes canonical tasks.
- Evidence baselines: Pantheon `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e`; execute-plans `03484ef46bdfeb953468ab39fce39f811b631ee6`.
- Additional implementation provenance: open execute-plans [PR #1202](https://github.com/ajoe734/execute-plans/pull/1202), source head `ab38c675e422a9f2f695695a45510a21e3252895`; Pantheon [problem register at `aa5c7f269703ae675ad5ba89278e9f2ddf9410b3`](https://github.com/ajoe734/pantheon/blob/aa5c7f269703ae675ad5ba89278e9f2ddf9410b3/docs/operations/problem-register.md) records follow-through `AGORA-VIZ-WP7-V23-D1-WIRING-20261208` while preserving #1202 / `AGORA-VIZ-WP7-PLUGIN-RUNTIME-20261207`. These are source/task-lineage references, not a live task-status or acceptance claim.
- Decision state: the target ownership, artifact/host/status contracts and limits below are fixed for implementation. Generated schemas, migrations, release records, CI/build wiring, modules and hosted evidence remain required. No source presence, design label or PR merge proves runtime acceptance.
- Authorities: [SD 02](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Schema Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [Data/Factor Freeze](./SD_FREEZE_DATA_FACTOR.md), [Library Freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md), [actual task/PR dependency plan 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md).

## 1. Source reality and executable delivery dependencies

[D1](../pantheon_agora_cross_repo_2026-06-20/design-closure/D1_custom_widget_plugin_pipeline.md) is a short governance/design draft. It is not an implemented proposal/review/CI/allowlist/activation/revocation pipeline. Conversely, “zero plugin implementation anywhere” is too broad: the original correction baseline already has plugin descriptor/schema validation and Registry manifest/drift helpers in `services/control-plane/bff/agora/widget_registry.py`, with corresponding frontend validation. Registry v2 at that baseline has no plugin entry.

The additional #1202 source head already implements `src/agora/plugins/hostApi.ts`, `PluginRuntime.ts`, `PluginWidgetHost.tsx`, `catalog.ts` and `reviewed/candidateFunnelBars.1.0.0.ts` / `candidateFunnelBars.1.1.0.ts`. Preserve and refactor that work under the existing `candidate-funnel-bars` plugin identity and `candidate_funnel` Widget. Its handwritten catalog hashes `?raw` source under the name `artifact_digest`, its runtime accepts same-major ABI compatibility, and its interaction shape uses `payload`. Those are specific reconciliation gaps against §§2–3, not reasons to build a second host. The PR evidence records the missing freeze and does not establish Workspace wiring, live revocation or hosted acceptance. Complete those missing links through the recorded V2.3 follow-through and document 08's real dependency/PR chain; do not erase #1202's source contribution or infer it is merged/deployed.

Extend the existing frontend build/release and Pantheon Registry/Library owners. No builder service, plugin uploader, separate approval system, remote code loader, second chart engine or revocation microservice is introduced. Plugins are trusted reviewed components in the application browser realm; this is not a platform for hostile uploaded JavaScript.

Document 08 owns actual TaskStore IDs, file assignments and shared-file order. Its planning labels are used here only to identify responsibilities:

| Work / owner | Required deliverable | Source dependencies and parallelism |
|---|---|---|
| `PLUGIN-RECORD-SEAM`, WP-7 release owner with WP-2 schema owner | Review/release-state record mapping, artifact/status schemas, Host ABI, concrete persistence/migration and generated fixtures | Depends on the corrected schema/data interfaces. Merge this narrow seam before CI/host/status consumers. |
| `PLUGIN-CI`, frontend build owner | Reviewed source-input inventory, emitted-artifact graph, static loaders and existing CI/release evidence | Can run parallel with host and revocation after the seam; uses the existing build/lockfile owner. |
| `PLUGIN-HOST`, frontend host owner | Refactor #1202's existing host/runtime/ABI and candidate component; add the bounded shared-status helper and generated type consumers | Depends on the ABI/record seam and FE seam; it does not wait for all WP-5 work. |
| `PLUGIN-REVOKE`, backend plugin lifecycle owner | Canonical release-state adapter, the status read operation in §5, Library tombstone integration and controlled release transitions | Parallel with CI/host after the seam; no per-install fan-out writer. |
| `PLUGIN-STATUS-WIRE`, backend registration owner | Thin registration of the generated status operation in `services/control-plane/bff/agora/router.py` | Depends on `PLUGIN-REVOKE` and the required Library/Workspace read adapters; follows the actual prior writers of that shared router in document 08. |
| `PLUGIN-ACTIVATE`, release/host wiring owner | Thin shared-file PR integrating the merged producers, real Registry successor, reviewed component and exact release evidence | Depends on CI, host, `PLUGIN-STATUS-WIRE`, the actual Registry release task, real data wiring and served CSP. Library install journeys also depend on Library BE/FE wiring. |

Only shared dispatcher/editor/i18n/client files require explicit writer order. Independent plugin modules do not serialize behind the entire Vega task. The Caddy/CSP and query/security tasks listed in the existing PR are required activation evidence where applicable, not proof of their current TaskStore or hosted status. Every module/wiring change follows the normal PR, CI and independent review flow; no patch-request transport to a universal integrator is assumed.

## 2. Reviewed build, artifact identity and immutable Registry publication

### 2.1 Four distinct identities

| Identity | Exact meaning | Where used |
|---|---|---|
| `source_digest` | `sha256:` plus SHA-256 of the canonical source-input manifest: sorted reviewed input paths with each file's exact-byte hash/length, plus pinned build-config/lockfile identities | Review/build provenance; never substituted for runtime `artifact_digest` |
| Emitted file `sha256` | Raw lowercase 64-hex SHA-256 of one final emitted JS/CSS/asset file's exact bytes | File entries in the artifact manifest and deployment verification |
| `artifact_digest` | `sha256:` plus SHA-256 of canonical **PluginArtifactManifestV1** bytes covering the complete approved emitted graph | One identical pin in Registry plugin descriptor, WidgetSpec plugin/dependency pins, Library lock and shipped loader metadata |
| `registry_checksum` | `sha256:` plus SHA-256 of the exact released Registry file bytes, including its formatting | Schema Freeze's separate Registry release identity; not a re-serialized JSON hash |

The proposed generated **`PluginArtifactManifestV1`** is a closed object with `manifest_version: "1.0"`, `plugin_id`, exact SemVer `plugin_version`, exact `host_api_version`, `source_digest`, `build_recipe_digest` (both prefixed SHA-256 pins), `entry` and `files`. `files` contains the complete reachable approved static/dynamic JS, CSS and local asset graph, with closed records `{path, kind, bytes, sha256}`; `kind` is `js | css | asset`. Every import/reference resolves inside this graph or to an explicitly pinned application-owned shared file included in the graph. No arbitrary external URL, runtime-selected module path or omitted transitive chunk is permitted. `entry` identifies one listed JS file.

Canonical manifest serialization is UTF-8, without BOM or final newline, object keys sorted lexicographically, separators `,` and `:`, and no insignificant whitespace. Manifest keys are the fixed ASCII schema names; plugin IDs use the existing canonical pattern `^[a-z][a-z0-9_.-]{0,63}$` (including the existing `candidate-funnel-bars` ID); paths are at most 256 ASCII characters from letters/digits/`._/-`, with nonempty segments and no `.`/`..` segment; digest fields use their declared lowercase hex format; `files` is sorted by `path`, source-input records likewise, and duplicate paths are rejected. Sizes are nonnegative safe integers; floats, NaN, Infinity, absolute paths, `..`, backslashes and symlink escapes are rejected. Hash exact source bytes; do not normalize source whitespace or line endings. This matches the existing canonical-JSON conventions while removing numeric/key-order ambiguity. The artifact manifest excludes its own digest and excludes the final Registry, application loader metadata and release-status records: those refer to it, not vice versa.

The manifest is release evidence subordinate to the same reviewed Registry/release authority, not another editable plugin catalog. The WP-2 contract owner includes this schema and the status schemas in the one bundle/generator. Its generated types and golden byte/hash fixtures are part of `PLUGIN-RECORD-SEAM`; CI and runtime consume that definition rather than maintain separate digest algorithms.

### 2.2 Two build phases inside the existing frontend release

1. The existing PR/review/CI records identify the proposal, permitted capabilities, exact reviewed source SHA and source-input digest. Keep reviewer decisions and CI/artifact links under the existing governance records. No separate “approve plugin” path may bypass repository review.
2. Build the reviewed component's emitted graph with pinned toolchain/lockfile inputs. The graph does not import final Registry/loader metadata that contains its own digest. Host services are passed through the ABI, not imported from a mutable application singleton. Finalize its bytes before computing `PluginArtifactManifestV1` and `artifact_digest`.
3. Generate the static loader map from those finalized artifacts. Target frontend build modules are `scripts/generate-plugin-manifest.mjs` and `src/agora/plugins/manifest.generated.ts` (missing implementation work). Each allowed identity maps to a **literal, application-owned immutable asset import thunk** and exact manifest digest. It cannot construct an import URL from a Widget, Library payload, status response or other user data. Replace the independent handwritten entries and `?raw`-as-artifact hashing in #1202's `catalog.ts`; its callers migrate to the generated map in the same wiring package. If a temporary import-compatible re-export is needed, it delegates only to that generated map and has an explicit deletion point; no second editable catalog, verifier or source-hash fallback survives. A raw source hash remains provenance only and is never relabeled as a verified emitted-artifact digest.
4. The Registry release owner publishes the next unoccupied immutable Registry content release with that artifact pin. **Do not edit published `widget_registry.v2.json` or its schema constant.** Update its supported manifest/loader/FE projection through the single schema owner; keep prior released bytes and supported readers.
5. Assemble the normal application release, copying the finalized plugin graph unchanged into its immutable assets. The host loader/Registry projection can now refer to the final digest without changing the plugin bytes. CI re-hashes the final deployed graph, checks every Registry/Widget/Library pin, and rejects missing/extra/unreviewed files, a changed dependency graph or mutable same-version artifacts. Do not “solve” a hash cycle by weakening digest comparison or repeatedly patching a hash into the file it hashes.
6. Existing deployment verification binds frontend build ID, Registry identity, artifact manifest and exact served assets. A mismatched or partially deployed combination remains unavailable. Artifact retention follows supported installed pins and the existing release/storage owner; account for its count/bytes before admitting new versions, rather than deleting a still-supported installed dependency.

The Vite build manifest can enumerate emitted imports and assets, but does not by itself establish a reviewed allowlist or graph integrity. Use the repository's adopted Vite version and verify the actual build output. See the official [Vite 5 backend integration manifest](https://v5.vite.dev/guide/backend-integration).

### 2.3 Runtime integrity claim and browser limits

The runtime first validates its canonical WidgetSpec `2.2`, ChartSpec `2.1` where declared, exact Registry pin, current authorized status and static loader identity. It compares `artifact_digest` with the shipped artifact-manifest identity, loads only the generated literal thunk, and rechecks generation/status freshness after asynchronous import before creating an instance. Module exports must report the same plugin/version/host API. Unknown pins, missing chunks, rejected imports and incompatible versions produce a local unavailable state; no alternate renderer/module/source is a fallback.

**A normal native `import()` call does not supply a per-call SRI parameter or return raw module bytes for pre-execution verification.** Comparing strings in metadata is not browser verification of the fetched JS. This release's baseline trust is reviewed code, controlled build/deployment, immutable application-owned assets and actual CSP. A malicious same-origin deployment is outside what that metadata comparison can contain. Import may execute module top-level code before its exports are inspected; reviewed plugins must have no top-level side effects.

Where the deployment additionally uses browser-enforced module integrity, it must implement and test an actual supported mechanism for the complete graph. HTML import maps can provide module integrity metadata; writing `import()` or adding `integrity` only to an entry script does not prove coverage of every descendant. Browser/version support, ordering and negative modified-child-chunk tests are required before claiming runtime SRI. No fetch-then-import-by-URL race, blob/eval loader or silent no-SRI fallback may be advertised as equivalent integrity enforcement. See the official [HTML module fetch/integrity model](https://html.spec.whatwg.org/multipage/webappapis.html#fetching-scripts) and [import maps](https://html.spec.whatwg.org/multipage/webappapis.html#import-maps).

## 3. Host ABI, data and chart mediation

### 3.1 Concrete module boundary

The source entry points are #1202's `execute-plans/src/agora/plugins/hostApi.ts`, `PluginRuntime.ts` and `PluginWidgetHost.tsx`. Reconcile the following contract in those files and migrate their existing consumers; do not add a parallel `hostAbi.ts`, `PluginHost.tsx` or second runtime merely to match names in an earlier draft. A scoped `runtimeStatus.ts` helper may be added for §5, but the existing runtime/host is its only plugin lifecycle caller.

The target ABI is exact SemVer **`1.0.0`**, replacing the PR's implicit same-major acceptance with explicit exact compatibility. The signature below is the contract to consolidate in existing `hostApi.ts`, not a second hand-maintained ABI beside its current exports. Reuse/migrate existing export names and remove obsolete payload/compatibility paths. If a required change breaks an already released ABI or component artifact, publish a new immutable ABI/component version through the same owner rather than silently rewriting an accepted pin. The source PR's version examples are not proof that either artifact is released or compatible. No `latest`, range or loose `1.0` comparison is accepted.

The following signature is the seam contract. `ChartSpecV2_1`, `WidgetSpecV2_2` and `WidgetDataQueryRequestV2` are the proposed generated canonical types from the single bundle. `PluginDataSnapshot` reuses the existing resolver result fields; implementations import the existing result type rather than hand-maintain a second transport model. Plugin-specific `TConfig` is generated from its reviewed closed configuration schema.

```ts
import type {
  ChartSpecV2_1,
  WidgetSpecV2_2,
  WidgetDataQueryRequestV2,
} from "@/lib/bff-v1/agora/types";
import type { WidgetDataResult } from "@/agora/widgets/WidgetDataResolver";

export const CURRENT_PLUGIN_HOST_API_VERSION = "1.0.0" as const;
export type PluginDataSnapshot = Readonly<WidgetDataResult>;
export type PluginInteraction = NonNullable<WidgetSpecV2_2["interactions"]>[number];
export type PluginQuery = WidgetDataQueryRequestV2["query"];
export type PluginThemeContext = Readonly<{
  mode: "dark" | "light";
  locale: "zh-TW" | "en";
  tokens: Readonly<Record<string, string>>;
}>;
export type PluginViewport = Readonly<{ width: number; height: number }>;

export interface PluginChartHandle {
  update: (chart: ChartSpecV2_1) => void;
  dispose: () => void;
}
export interface PluginHostBridge {
  emitInteraction: (interaction: PluginInteraction) => void;
  requestQueryUpdate: (query: PluginQuery) => void;
  renderChart: (container: HTMLElement, chart: ChartSpecV2_1) => PluginChartHandle;
  registerCleanup: (cleanup: () => void) => void;
}
export type AgoraPluginUpdateArgs<TConfig> = Readonly<{
  config: Readonly<TConfig>;
  data: PluginDataSnapshot;
  theme: PluginThemeContext;
  viewport: PluginViewport;
  requestId: string;
}>;
export type AgoraPluginMountArgs<TConfig> = AgoraPluginUpdateArgs<TConfig> & Readonly<{
  container: HTMLElement;
  widgetId: string;
  bridge: PluginHostBridge;
  signal: AbortSignal;
}>;
export interface AgoraWidgetPlugin<TConfig> {
  mount: (args: AgoraPluginMountArgs<TConfig>) => void | Promise<void>;
  update: (args: AgoraPluginUpdateArgs<TConfig>) => void | Promise<void>;
  dispose: () => void;
}
export interface AgoraWidgetPluginModule<TConfig> {
  readonly pluginId: string;
  readonly pluginVersion: string;
  readonly hostApiVersion: typeof CURRENT_PLUGIN_HOST_API_VERSION;
  create: () => AgoraWidgetPlugin<TConfig>;
}
```

`create()` returns a fresh instance for each Widget. A cached imported module is not a shared mutable Widget instance. The factory and all lifecycle calls use host-owned generation identity; an old import/mount/update completion cannot repaint a replacement instance. The host registers cleanup before invoking work, retains at most one active and one pending update snapshot, and coalesces newer updates. The generated signature does not turn TypeScript readonly into a security boundary; runtime schema checks, immutable copies and reviewed use remain required.

### 3.2 Typed data and interaction rules

- `requestQueryUpdate` submits a complete **same-source typed query**, not an arbitrary patch bag. The host validates it against WidgetSpec `2.2`, the Registry's capabilities and Data V2's source-discriminated query union, then uses the one existing `WidgetDataResolver`/BFF route. It cannot change tenant/user, source, Registry/evaluator pin or endpoint. Changes to such identities require the normal validated Widget revision flow.
- New interactions use generated `{kind, params?}`. `args` is only an old ChartSpec 2.0 reader, never a plugin ABI alternative. Allowlist the actual action and its closed params; unsupported actions, raw URLs and broker/order commands fail before dispatch. Reuse SD 02's selection bridge, sync groups, event identity, cancellation and loop suppression.
- `renderChart` and its handle's configuration update delegate to the existing `ChartSpecRenderer` ECharts/Vega adapters with the host's current authorized result. The host pushes data snapshots into those handles; the plugin cannot supply replacement chart rows through this bridge. Validate the chart and container belongs to this Widget. Plugins do not embed another chart library or financial evaluator, receive credentials, fetch their own source rows, or create Research Runs. Review/static checks enforce the code's adherence; same-origin JS is not physically incapable of calling browser networking APIs.
- Host data preserves Data Freeze states `ok | empty | stale | denied | unavailable | loading`, finite values, null gaps, validity reasons and versioned identity. The first component cannot fabricate “realistic” rows or default confidence/score when its provider is unavailable.

## 4. Lifecycle, error containment, CSP and resource limits

`resolving → mounting → ready → updating → ready` is the normal lifecycle; error, status expiry, denial, replacement, logout and revocation exit through idempotent disposal. Wrap synchronous lifecycle/bridge calls, returned promises and registered event callbacks. A React ErrorBoundary protects a React subtree's render errors; it does not automatically catch arbitrary plugin event handlers, timers or rejected asynchronous work. The host must explicitly handle those supported callbacks. See [React error boundary guidance](https://react.dev/reference/react/Component#catching-rendering-errors-with-an-error-boundary).

On disposal, stop new bridge calls, invalidate the generation, abort the instance signal, cancel owned requests/updates, disconnect host observers, dispose child chart handles, run registered cleanup once and clear the instance container. A thrown disposer is recorded through bounded diagnostics and cannot prevent remaining host cleanup. Abort is cooperative; native imported modules cannot be unloaded by clearing the container. Limit unique artifact imports for the browser document lifetime and release retained instance data/listeners even when module code remains cached. That import-count budget does not reset on logout or tenant changes; only a normal document reload starts a new module lifetime.

**This is error containment for reviewed code, not hostile-JavaScript isolation.** ErrorBoundary, readonly types, DOM containers and promise deadlines do not stop infinite synchronous loops, global DOM access, same-origin fetches or arbitrary retained references. The host cannot preempt or terminate JavaScript executing in its own realm. No product copy may claim “safely sandboxed” or guaranteed neighbor isolation. Reject unsafe code during review/CI and verify bounded behavior with the supported inputs. A future hostile-code runtime would require a separate architecture decision and is outside this approved reviewed-component scope.

CSP must be proven on the actual served application response, not only a source Caddy file or report-only header. Plugin code introduces no `unsafe-eval`, arbitrary remote script origin, inline executable handler, blob loader, iframe or unreviewed dynamic compilation. Retain the application's approved nonce/hash requirements and necessary style policy; do not break existing chart styles by inventing a blanket style rule. `connect-src` and script policy constrain the page's destinations, not one plugin's privileges within that page. Backend authorization remains authoritative. Test both allowed application resources and forbidden script/eval/network cases against the real deployment. See [CSP Level 3](https://www.w3.org/TR/CSP3/).

| Resource | Initial target bound / evidence |
|---|---|
| Configuration and data | SD 02's 128 KiB canonical Widget configuration; at most 10,000 ordinary-source rows, with stricter view/source/Factor limits winning. No per-plugin persistent private-data cache. |
| Instances and queued work | At most 32 mounted plugin instances and 32 distinct plugin artifact imports per browser document lifetime; one active plus one pending update per instance. Exceeding the limit gives a local unavailable state; no forced reload/remount loop. |
| Lifecycle | One host-owned AbortController per instance, bounded observer/subscription ownership, asynchronous mount/update completion deadline of 2 seconds. Deadline failure quarantines the instance; this is not synchronous CPU preemption. |
| Artifact manifest | At most 128 KiB metadata, 256 emitted files and 8 MiB total uncompressed reachable bytes per plugin artifact; the applicable frontend release/bundle budget can be stricter. No duplicate ECharts/Vega/runtime framework hidden in the component graph. |
| Refresh and events | Existing SD 02 interaction/update coalescing and one data request per Widget; one shared status manager in §5, never per-plugin polling. |
| Performance | On the declared browser/device/build, SD 02's 10,000-row workload: p95 first render ≤1 second and p95 local interaction ≤200 ms, excluding network time. Report module-load, status-read and data-fetch latency separately; measure representative neighboring Widgets and repeated cleanup. |
| Packaging/retention | Report initial route bytes and all added lazy chunks under the existing build evidence. The 800 KiB Management initial-entry budget is not an established cap for all Agora chunks. Keep referenced supported artifact versions under the existing release owner's finite count/byte cap; reject additional releases when safe cleanup is impossible. |
| Diagnostics | Reuse existing bounded telemetry/audit ownership. No per-render or per-status-poll durable writer; record cadence/bytes/retention for genuine release/revocation records. |

## 5. Canonical release status and bounded revocation observation

### 5.1 Authority, persistence and exact owner

Immutable Registry/artifact pins identify reviewed code; current activation/revocation is a mutable lifecycle decision owned by the same governed Registry release owner. `PLUGIN-RECORD-SEAM` maps existing proposal/PR/reviewer/CI/artifact records into the release record, with a normalized same-database **target** `agora.widget_plugin_release_state` relation where durable state is missing. This is a trace/state record under the existing release authority, not another Widget definition catalog or approval workflow. Its dedicated target SQL file is `services/control-plane/bff/agora/trading_room/migrations/002_agora_widget_plugin_release_state.sql`, owned by `PLUGIN-RECORD-SEAM`; that owner confirms the migration identity is unused at its execution base. It does not edit or append Plugin DDL to the Library-owned `001_agora_library_and_idempotency.sql`. Shared `migration-spec.json`/deployment gate registration follows the actual Library migration-registration writer through `PLUGIN-STATUS-WIRE` as ordered in document 08; independent host/CI modules need not wait for that registration. This uses the established migration/release mechanism and does not assume the table, migration or runner state already exists.

The relation is keyed by `(plugin_id, plugin_version)` with immutable `artifact_digest`, `source_digest`, `host_api_version` and build/review evidence references. It carries `state: reviewed | active | deprecated | revoked`, monotonic `state_revision`, update timestamps and a bounded reason code. One plugin version cannot change artifact/host identity; `revoked` is terminal for that version, and recovery uses a newly reviewed version rather than erasing the tombstone. State writes occur only through the existing authorized release workflow's implementation, with CAS, bounded audit and exact evidence; regular runtime reads cannot publish or revoke. Initial caps are 10,000 retained release-state records, 16 KiB per record and at most eight immutable evidence references per record. Ordinary release creation/activation/deprecation is capped at 100 state mutations per day. Security revocation uses a separate bounded terminal-transition envelope: each existing version can move to `revoked` at most once, without inserting another release-state row; duplicate revocation retries replay the same operation and produce no new audit/effect. At the retained-record ceiling, one complete emergency sweep is at most 10,000 existing-row transitions (at most 156.25 MiB of row images), plus at most one 2 KiB audit record per transition (19.54 MiB total), with any existing-outbox effect additionally reserved under that owner's declared cap. Register the sweep's measured index/WAL/replication overhead and bounded concurrency/lock deadlines in the existing storage/release manifest. Ordinary admission reserves this emergency capacity in advance; quota exhaustion cannot turn the 100/day ordinary limit into a security-revocation block. Revoked tombstones remain retained and immutable, so repeatedly retrying a revocation cannot reset this bound. If many versions require revocation, execute bounded operator-controlled batches through the same owner with per-version atomic commits; a specific version is blocked when its own transition commits, not by claiming an instantaneous unbounded fan-out. There is no new queue/service or unbounded event history.

Library release tombstones remain **Library** authority, with immediate state gating and derived installation status under the Library Freeze. Do not duplicate Library revocation state in a plugin catalog or update every recipient installation synchronously. The status read joins the required authorities. Unlisting retains existing installations where the Library policy permits; security revocation blocks a pinned instance. Source entitlements remain separate from sharing rights.

The sole backend implementation owner is document 08's **`PLUGIN-REVOKE` plugin lifecycle owner**. Target module `services/control-plane/bff/agora/widget_runtime_status.py` exports the read orchestration and router factory, injected with the existing authenticated scope/policy, canonical Workspace revision read port, Registry release-state reader and Library release-state reader. It owns no competing mutations. The `PLUGIN-STATUS-WIRE` thin PR registers its factory in the existing `services/control-plane/bff/agora/router.py` after the preceding shared-router writers and required read adapters; it does not create another BFF host. The shared `runtimeStatus.ts` helper and existing `PluginRuntime.ts` / `PluginWidgetHost.tsx` consume the generated result; `PLUGIN-ACTIVATE` cannot pass without the merged backend status operation and host/poller integration.

### 5.2 New typed read operation — explicitly missing implementation

**Target operation:** `widget_runtime.status.query`, **`POST /bff/agora/widget-runtime/status`**. It is a distinct bounded read action in the existing BFF, not an already available `widget_registry.release.json` status endpoint. The existing Library detail route is not silently repurposed as a complete plugin-status authority.

The single Schema Freeze bundle generates **`PluginRuntimeStatusRequestV1`**, **`PluginRuntimeStatusResponseV1`** and the closed status/error variants. All objects reject extra fields; IDs/revision tokens are nonempty bounded strings (IDs ≤128 UTF-8 bytes, context revision ≤256 bytes). Request body ≤32 KiB; response ≤64 KiB. The proposed request is:

| Field | Contract |
|---|---|
| `request_version` | Constant `"1.0"` |
| `context` | Closed `{kind, id, revision}`; `kind` is `workspace`, `workspace_proposal` or `widget_revision_proposal`; revision is the exact existing canonical ETag/revision token |
| `widget_ids` | 1–64 unique Widget IDs in that context, sorted for canonical identity |
| `known_status_revision` | Optional exact prefixed SHA-256 token from a previously authorized response for the same request identity |

Authenticate with the existing BFF context; no body tenant/user, raw module URL or caller-provided release override. Authorize the canonical context before disclosing its status. Load its exact revision, derive its Widget/Registry/plugin pins and any Library installation/preview release lineage, then evaluate current release/Library policy. A client cannot omit a revoked Library dependency by leaving a release ID out of its request. Missing lineage, unknown pin or unresolved lifecycle authority fails closed. Every check is a read; normal status polling creates no Library receipt, revision, audit record or task.

The response is the existing Agora envelope with `data` containing:

| Field | Contract |
|---|---|
| `status_version` | Constant `"1.0"` |
| `mode` | `"full"` or `"unchanged"` |
| `context_revision` | Exact authorized revision checked |
| `request_hash` | `sha256:` + canonical request-identity hash over authenticated scope/policy identity, context/revision and sorted widget set; excludes `known_status_revision` |
| `status_revision` | `sha256:` + canonical hash of that request identity and current immutable pins, decisions and underlying lifecycle/authorization revisions; excludes freshness timestamps |
| `checked_at`, `valid_until` | UTC instants; `valid_until` is at most 120 seconds after `checked_at` |
| `items` | Required only for `mode="full"`; one item per requested Widget, same sorted order; forbidden for `unchanged` |

Each item contains `widget_id`, `plugin_id`, `plugin_version`, `artifact_digest`, `host_api_version`, `decision` and `reason_code`. Plugin identity fields are exact nonempty pins for permitted execution; null is allowed only for an unavailable/incompatible unresolved descriptor. `decision` is `allow | allow_deprecated | blocked_revoked | blocked_incompatible | unavailable`. `reason_code` is null for `allow`, otherwise one of `DEPRECATED_RELEASE`, `PLUGIN_RELEASE_REVOKED`, `LIBRARY_RELEASE_REVOKED`, `REGISTRY_MISMATCH`, `ARTIFACT_UNAVAILABLE`, `HOST_API_UNSUPPORTED`, `DEPENDENCY_UNAVAILABLE` or `STATUS_UNAVAILABLE`, consistent with its decision. User-visible copy is mapped locally; no arbitrary internal error string is displayed.

Both modes return **HTTP 200** and headers `ETag: "plugin-status:<status_revision hex>"`, `Cache-Control: private, no-store` through the existing envelope/client plumbing. This POST uses **body `known_status_revision`**, not `If-None-Match`; it does **not** return 304. The server rechecks current access and all authorities even for `unchanged`. It may return `unchanged` only if the supplied token equals the currently calculated token for that same complete request identity. The client extends freshness only when it retains the corresponding authorized full result; otherwise it requests a full response without the token on the next admitted cycle and remains blocked.

Malformed fields/limits use HTTP 422 (`VALIDATION_FAILED`, reason `plugin_status_invalid_request`); actual oversized body uses 413 (`REQUEST_TOO_LARGE`, `plugin_status_request_too_large`). Authentication uses existing 401 (`AUTH_REQUIRED` / `AUTH_EXPIRED`) or 403 (`FORBIDDEN`); unauthorized private context is masked as 404 (`RESOURCE_NOT_FOUND`, `plugin_status_context_not_found`). Revision mismatch uses 409 (`RESOURCE_CONFLICT`, `plugin_status_context_changed`) and requires reloading the context. Unavailable backend authority uses 503 (`DEPENDENCY_UNAVAILABLE`, `plugin_status_authority_unavailable`); bounded read admission uses 429 (`RATE_LIMITED`, `plugin_status_rate_limited`) with `Retry-After`. Reuse those existing `ErrorCode` members. Add the proposed reason strings and client mapping once through the contract owner. The actual `BffErrorEnvelope` is `{error: {code, i18nKey, message, retryable, userActionable, details?}}`, where `details` has `reason` plus optional `precondition_failed` / `suggestion`; no new top-level `detail_type` wire field is invented. Validation/oversize/private-not-found errors are not retried unchanged; 409 requires context reload, and 429/503 use the bounded next revalidation cycle. No error response silently refreshes a status lease.

The backend read profile has a 5-second execution deadline and finite per-user/tenant admission. Initial principal ceiling is 120 status requests per rolling hour with no automatic retry burst; integrate that profile with the existing BFF admission owner, implementing the bounded adapter if absent. Each admitted status request reads authoritative mutable lifecycle/access state in a consistent read snapshot; a cache of mutable state requires transaction-linked revision invalidation, not only a TTL. Immutable artifact reads may be cached with bounded auth/version scope. Responses reflect the checked snapshot and cannot serve a known revoked result as active; a concurrently committed revocation is observed on the next check within the client freshness rule. Status is advisory execution freshness, **not an authorization token for data**: each data query still validates authenticated source/Registry/dependency access. General source rights are not granted or revoked by merely installing a Library configuration.

### 5.3 One shared frontend status manager

`PLUGIN-HOST` implements one manager per authenticated application session, scoped by identity, entitlement revision and frontend build. It serves at most two canonical contexts and 64 total requested Widgets, with at most one in-flight request. It batches/deduplicates subscribers, performs at most one request per context per 60-second cycle, and has no per-widget timers or parallel retry fan-out. A request timeout is 10 seconds; cap/backoff and `Retry-After` are honored. New Widgets remain in checking/unavailable state until their own exact context/pin has fresh status.

Mount/reload, install/upgrade and focus/visibility restore request revalidation through that same manager. Coalesce events and respect the per-context cadence; retries use the next bounded cycle, not an unbounded loop. Stop polling with no plugin consumers; clear identities on logout, tenant/user/entitlement change or incompatible build. Hidden tabs pause regular polling, invalidate execution permission, and require revalidation before interaction/query/mount resumes. A single manager expiry timer tracks the earliest lease; it does not add a timer to every Widget.

The client accepts freshness only for matching auth scope, request hash, context revision and exact pins. Use the server expiry plus a local monotonic elapsed-time ceiling of 120 seconds; a browser wall-clock rollback cannot extend a lease. On network failure, retain permission only until the prior known lease expires. At expiry, unknown state, denial or known revocation, stop new mount/update/interaction/query work, cancel pending resolver work, clear protected rows and dispose the affected instance through §4. A status response arriving for an older context or user cannot restore it.

Server release checks use the current tombstone immediately after its transaction commits. **An already mounted browser observes revocation at its next successful revalidation, or stops on freshness expiry**; the design does not promise immediate global fan-out. Suspended JavaScript cannot be forcibly cleaned up by a timer that is not running; visibility resume must revalidate before enabling work. Disposal does not revoke arbitrary already-executed same-origin code, terminate a synchronous loop or unload an imported module. These limits are part of the reviewed-code model, not exceptions to hide in acceptance reports.

## 6. First reviewed component and product copy

WP-7 must ship one real reviewed component by reusing/refactoring #1202's **`candidate-funnel-bars`** for the existing **`candidate_funnel`** Widget. Preserve the component lineage in `src/agora/plugins/reviewed/candidateFunnelBars.1.0.0.ts` / `candidateFunnelBars.1.1.0.ts`; use a new immutable version if the corrected ABI, interaction or artifact contract requires one. This contract does not mandate another example plugin, host or catalog.

The component consumes the real authorized candidate owner through `agora.candidate.members` and its approved `candidate_funnel` projection, with the same Data V2 typed query and recipient scope checks. Fixture bars may test rendering but cannot supply runtime fallback or real-data acceptance. An unavailable candidate provider remains explicitly unavailable. Refactor presentation through the existing ECharts bridge or accessible component content; do not retain or introduce an independent chart engine, financial evaluator or private source fetch path. The component's existing selection/configuration behavior must migrate to canonical `params` and the host bridge rather than keep a `payload` compatibility writer.

Publish its approved entry only in the next immutable Registry release. Real-data acceptance includes entitled and denied recipients, actual scoped provider output, missing-data states and the exact runtime/status/build identities. Synthetic fixtures remain tests. Verify install → render → data/config update → resize/theme/selection → reload → explicit reviewed upgrade → compatible rollback → revoked/stale-status block, plus at least 10 mount/unmount cycles without accumulating owned resources. Library steps depend on its normalized repository/wiring and use its receipt/replay contract; the plugin does not create another installer or preview/apply operation.

Use the existing i18n owner (target `src/agora/i18n.ts`, if still the actual execution-base owner). Keys below are the complete keys, with no accidental doubled `plugin.plugin` prefix:

| Key | zh-TW | EN |
|---|---|---|
| `agora.widgets.plugin.loading` | 擴充元件載入中… | Loading component… |
| `agora.widgets.plugin.unpinnedRejected` | 此擴充元件缺少相容的固定版本，無法載入。 | This component lacks a compatible pinned version. |
| `agora.widgets.plugin.digestMismatch` | 擴充元件與已核准版本不符，已停止載入。 | This component does not match the approved release. |
| `agora.widgets.plugin.incompatibleHost` | 此擴充元件與目前工作區版本不相容。 | This component is incompatible with this workspace version. |
| `agora.widgets.plugin.revoked` | 此擴充元件已被停用，無法顯示。 | This component has been disabled and cannot be displayed. |
| `agora.widgets.plugin.statusUnavailable` | 暫時無法確認此擴充元件的狀態，已停止顯示。 | This component's current status cannot be confirmed. |
| `agora.widgets.plugin.crashed` | 此擴充元件發生錯誤，已停止顯示。 | This component encountered an error and has stopped displaying. |
| `agora.widgets.plugin.limitReached` | 工作區已達擴充元件使用上限。 | This workspace has reached its component limit. |

Errors expose Agora product vocabulary, not internal services, endpoints, worker IDs or security claims that the host cannot guarantee. Accessible live-status text and keyboard focus restoration accompany local failure/clear controls.

## 7. Verification and release gate

| Evidence | Required cases |
|---|---|
| Canonical identities | Golden source/artifact-manifest serialization; exact emitted-file hashes; source digest cannot satisfy artifact pin; changed child/CSS dependency changes artifact digest; no digest self-reference; old Registry v2 bytes unchanged |
| Build/deployment | Only reviewed source enters the allowlist; final deployed graph equals the pinned manifest; unregistered, missing, partial or modified graph fails CI/deployment checks; metadata matching is not falsely reported as runtime SRI |
| Generated contracts | WidgetSpec 2.2/ChartSpec 2.1 `params`; same Data V2 query union; invalid mixed schema/query/action names rejected; one bundle and no duplicate generated models |
| Status authority | Auth/context/lineage checks, forged/omitted dependency attempts, source entitlement separation, unlisted-vs-revoked policy, typed full/unchanged response, access recheck on unchanged, changed context/hash, malformed/oversized requests and bounded errors |
| Status client | 64-target/two-context caps, one in-flight request, coalesced cadence, timeout/rate limit, outage beyond 120 seconds, focus/visibility resume, clock rollback, tenant/user change, stale response and no-consumer cleanup |
| Lifecycle and trust limits | Fresh per-Widget instance, import/mount/update errors and promise rejection, guarded event callback, late completion, throwing dispose, listener/observer/chart/request cleanup and quarantined retry; evidence does not assert hostile-code or CPU isolation |
| CSP and performance | Actual response headers and browser negative script/eval/network tests; adopted browser/bundler versions; SD workload latency, neighboring Widgets, memory/listener trends, initial and lazy bytes measured separately |
| First component/Library | Reconciled #1202 candidate-funnel-bars source lineage, real authorized candidate provider, all required lifecycle journeys, no fake bars/fallback, unchanged historical pins or explicit new immutable versions, normalized Library install/apply and exact immutable receipt replay |

Final handoff names source/module PR heads, schema bundle, Registry release/checksum, source/artifact/build identities, release-state revision, hosted CSP evidence and exact runtime results. Existing TaskStore `depends_on` and document 08's thin wiring PRs bind these producers. Passing a document review, unit fixture or source-only CI check does not mark deployment or hosted acceptance complete.
