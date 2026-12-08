# SD Freeze: WidgetSpec 2.1, ChartSpec 2.0 and widget_registry.v2

- Task: AGORA-VIZ-SD-SCHEMA-REGISTRY-20261207 (WP-0 / WP-2), reconciled in `AGORA-VIZ-ARCH-V23-DOCS-20261208` (v2.3)
- Date: 2026-12-08
- Contract label (SD §14.1): **SPECIFIED (v2.3 reconciled)** — schema, Registry, generation-path and compatibility choices below are fixed; BE (#8561) and FE (#1200) landed the initial v3_1/v2 contracts, while remaining v2.3 closures (`bundle_index.v1_15.json`, `factor_series` Registry entry, `widget_registry.py` R6 singleton retirement, and Alias A removal) are assigned to `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` and `AGORA-VIZ-P0-FACTOR-HARDENING-20261208`.
- Parents: [SD §8/§14](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [07 entry points](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md), [08 WP-0/WP-2 card](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md)

## 1. Source reconciliation (doc 07 vs live dev)

| Repo | Doc 07 evidence SHA | Live dev SHA inspected | Result |
|---|---|---|---|
| `ajoe734/pantheon` | `975f608ca` | `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` (this task's base) | All doc 07 Pantheon paths exist at the live SHA; see blob table |
| `ajoe734/execute-plans` | `3a082b207` | `d6c109ad29975d64d5227759f92c26c6888ddc14` (origin/dev, local clone ref; fetch was blocked by a read-only `.git`, so this is the last locally known dev ref) | FE paths and symbols below re-read at this SHA |

Pantheon blobs at `d541fac0b`:

| Path | Blob |
|---|---|
| `services/control-plane/specs/agora/widget_registry.v1.json` (42 entries) | `7a31dde1cb6df3e3040d8c6e31a38c83f982afe6` — **equal** to doc 07 value and to the FE snapshot |
| `services/control-plane/specs/agora/v2/widget_spec_v2.schema.json` | `d64cc936d7e504aae48ded7a4a1eed42df53fe5a` |
| `services/control-plane/specs/agora/v2/chart_spec_v1.schema.json` | `8357d4db19b5ae1972b7eb05150cd67590920a42` |
| `services/control-plane/specs/agora/trading_room_workspace.schema.json` | `6520adefcbd2c57162c03ad8a6c0b07586c2c09a` |
| `services/control-plane/bff/agora/widget_registry.py` | `fda95e8b6b777b13412fce5a5a4d2461c099ebc9` |
| `.../trading_room/routes/workspaces.py` / `common.py` / `service.py` / `store.py` | `757b21e7…` / `a1a318b0…` / `66f793f4…` / `ba274759…` |
| `.../trading_data/router.py`, OpenClaw `skill.py` | `43f42916…`, `bd318978…` |

execute-plans blobs at `d6c109ad2`: `widget_registry.v1.json` `7a31dde1…` (identical), `registry.ts` `4b21606b…`, `tradingRoomTypes.ts` `550e1216…`, generated `types.ts` `a9138b8a…`, `scripts/contract-drift-check.mjs` `67a5e714…`, `ChartSpecRenderer.tsx` `0da1c37f…`, `WorkspaceGridEditor.tsx` `74e67b0b…`.

Reconciliation findings (corrections/additions to doc 07):

1. **Three** WidgetSpec-family files exist, not two: the legacy `specs/agora/widget_spec.schema.json` (`spec_version` `1.0`, `$id` `…/widget_spec/v1`, a fixed `widget_type` enum unrelated to the Registry) is a retired-era artifact. It is not the canonical lineage; freeze below targets `v2/widget_spec_v2.schema.json`. It stays untouched (`KEEP` as supported historical reader, no new callers).
2. Canonical schemas have **ChartSpec `interaction.params`** (`chart_spec_v1.schema.json#/definitions/interaction`). The Workspace schema reuses it via `"chartSpec": {"$ref": "v2/chart_spec_v1.schema.json"}`, so the Pantheon side is already single-sourced on `params`. The FE hand-written `tradingRoomTypes.ts:ChartSpecV1.click_action` uses `payload` (lines ~70–72, 110); generated `types.ts:ChartSpecV1` (line ~2105) uses the schema’s `interaction`. The divergence is FE-only. `WorkspaceLayoutOperation.payload` in the Workspace schema is an unrelated layout-op field and is **not** part of this consolidation.
3. Both `get_strategy_workspace` GET aliases are present in `routes/workspaces.py` (lines 229–230). FE client `tradingRoom.ts` uses `/bff/agora/strategies/{id}/trading-room/workspace` (line ~1359); line ~1123 builds `/bff/agora/trading-room/strategies/{id}` (not the alias; no verified caller of the other alias).
4. `bundle_index.v1_13.json` / `v1_14.json` do not list the Registry or v2 chart/widget specs as bundle members; Registry JSON is therefore not covered by the existing `contract-drift-check.mjs --write` generator (confirms doc 07 §5.1).
5. `widget_registry.py` hard-codes `_REGISTRY_VERSION = "widget_registry.v1"` and one `_WIDGET_REGISTRY_PATH`; `_validate_widget_spec` and `common.py:760` (`"registry_version": _REGISTRY_VERSION`) are the producers that must become version-aware.
6. Existing Registry entries: 42, `renderer` ∈ {`chart_spec` ×41, `builtin` ×1 (`servant_assessment`)}, all `status: active`.

## 2. Frozen contracts

Identifiers are used exactly as below by all producers, validators and generated consumers. Files are new additions under `services/control-plane/specs/agora/v3_1/`; v1/v2 files are never edited in place.

| Artifact | Frozen path | `$id` |
|---|---|---|
| ChartSpec 2.0 | `specs/agora/v3_1/chart_spec_v2.schema.json` | `https://pantheon/agora/chart_spec/v2` |
| WidgetSpec 2.1 | `specs/agora/v3_1/widget_spec_v2_1.schema.json` | `https://pantheon/agora/widget_spec/v2_1` |
| Registry release | `specs/agora/widget_registry.v2.json` (v1 file retained) | n/a (JSON data) |
| Registry JSON Schema | `specs/agora/v3_1/widget_registry_v2.schema.json` | `https://pantheon/agora/widget_registry/v2` |

All schemas: draft-07, `additionalProperties: false` at every object level, no open `options` / `metadata` bag for runtime information (existing `options`/`metadata` retained only for 1.0/2.0 compatibility semantics; in 2.x `options` is a closed object of the presentation keys listed in §2.1).

### 2.1 ChartSpec 2.0

Top-level is a discriminated union on `spec_version` plus node type:

```
ChartSpecV2 := { spec_version: "2.0", chart: ChartNode, interactions?: Interaction[], selections?: SelectionDef[] }
ChartNode   := LeafChart | LayerNode | FacetNode | ConcatNode
LeafChart   := { node_type: "leaf", node_id, kind, encodings, transforms?, tooltip_fields?, thresholds?, options? }
LayerNode   := { node_type: "layer",  node_id, children: ChartNode[1..8] }
FacetNode   := { node_type: "facet",  node_id, facet: {field, type}, child: ChartNode }
ConcatNode  := { node_type: "concat", node_id, direction: "horizontal"|"vertical", children: ChartNode[2..8] }
SelectionDef:= { selection_id, type: "point"|"interval", fields: string[1..4], encodings?: ("x"|"y")[], resolve: "global"|"union"|"intersect", group_id }
```

Rules (validator-enforced, executable in fixtures):

- `kind`, `encodings` property names, `field_encoding`, `transform.type` enums are **identical to ChartSpecV1** (`chart_spec_v1.schema.json`); 2.0 adds no new kind, mark or transform. `rolling_sum` remains included as in v1.
- `node_id`: `^[a-z][a-z0-9_]{0,31}$`, unique per ChartSpec; composition depth ≤ 4; total leaf count ≤ 8. All three limits are schema/validator checked before any compile.
- Every encoded field of every leaf must be in the owning Registry entry's `required_fields ∪ optional_fields`; this is Registry-validated (the schema cannot know it).
- `selections[*].fields` must be encoded fields of at least one leaf; `group_id` must match `^[a-z][a-z0-9_]{0,31}$`.
- `Interaction := { kind, args? }` where `kind` enum equals the v1 interaction enum and `args` is a per-kind closed object (§2.4). **`params`/`payload` are not valid property names in 2.0.**
- Forbidden anywhere (rejected, not stripped): raw Vega/Vega-Lite objects, expression strings, `callback`, `formatter` code, HTML, `http(s)://` URLs, event selectors.
- 2.0 `options` closed keys: `{stacked: bool, legend: bool, palette_ref: enum[default|diverging|sequential], number_format_ref: enum[int|pct|price|compact]}`.

Positive example (layered price/flow with shared interval selection):

```json
{"spec_version":"2.0","chart":{"node_type":"layer","node_id":"root","children":[
 {"node_type":"leaf","node_id":"price","kind":"line","encodings":{"x":{"field":"ts","type":"temporal"},"y":{"field":"close","type":"quantitative"}}},
 {"node_type":"leaf","node_id":"flow","kind":"bar","encodings":{"x":{"field":"ts","type":"temporal"},"y":{"field":"net_flow","type":"quantitative"}}}]},
 "selections":[{"selection_id":"brush","type":"interval","fields":["ts"],"encodings":["x"],"resolve":"global","group_id":"g1"}],
 "interactions":[{"kind":"cross_highlight","args":{"group_id":"g1"}}]}
```

Negative examples (each MUST fail validation; fixture IDs `chart2.neg.*`):

| ID | Input | Expected error code |
|---|---|---|
| `neg.unknown_top_prop` | add `"vega":{...}` at root | `SCHEMA_ADDITIONAL_PROPERTY` |
| `neg.depth5` | nested layer depth 5 | `CHART_DEPTH_EXCEEDED` |
| `neg.leaf9` | concat with 9 leaves | `CHART_LEAF_LIMIT_EXCEEDED` |
| `neg.dup_node_id` | two nodes `id=price` | `CHART_NODE_ID_DUPLICATE` |
| `neg.expression` | encoding `field` = `"datum.x*2"` or `transforms[].params.expr` | `CHART_FORBIDDEN_EXPRESSION` |
| `neg.url` | `options.logo = "https://…"` | `SCHEMA_ADDITIONAL_PROPERTY` |
| `neg.v1_params` | `interactions[0].params` | `SCHEMA_ADDITIONAL_PROPERTY` |
| `neg.field_not_in_registry` | encoded field outside Registry entry | `FIELD_NOT_REGISTERED` |
| `neg.unknown_version` | `spec_version:"2.5"` | `SPEC_VERSION_UNSUPPORTED` (never treated as newest) |

### 2.2 WidgetSpec 2.1

Same required set as WidgetSpec 2.0 (`widget_id`, `widget_type`, `title`, `data_source_id`, `query`, `sensitivity`, `can_export`, `version`, `created_at`, `interactions`) except as noted; discriminated by `spec_version: "2.1"` **and** `render_mode`.

| Field | Rule |
|---|---|
| `spec_version` | const `"2.1"` |
| `registry_version` | enum `["widget_registry.v1","widget_registry.v2"]`; a pin, never "latest". Validator loads exactly the pinned release; unknown value → `REGISTRY_VERSION_UNSUPPORTED` |
| `registry_checksum` | required: `sha256:` + 64 hex of the pinned Registry file bytes |
| `render_mode` | enum `["builtin","chart_spec","plugin"]`; must equal the Registry entry's `renderer` (saved config cannot self-select) |
| `chart_spec` | `ChartSpecV2` — required iff `render_mode == "chart_spec"`; optional only when the Registry entry declares `plugin.accepts_chart_spec=true`; forbidden for `builtin` unless entry allows (same as 2.0 behaviour for `servant_assessment`) |
| `renderer_adapter` | optional enum `["echarts","recharts","builtin","vega_lite"]`; must be in entry `allowed_renderer_adapters`; omitted → entry default |
| `plugin` | required iff `render_mode == "plugin"`: `{plugin_id, plugin_version (semver), artifact_digest "sha256:…", host_api_version, config}`; `config` validated against the Registry descriptor’s `config_schema` (closed JSON Schema subset: object/string/number/boolean/enum/array with `maxItems`). No dummy `chart_spec` |
| `dependency_pins` | required: `{registry: {version, checksum}, plugin?: {…same as plugin…}, vega?: {vega_lite, vega, vega_interpreter}}` and must be consistent with the fields above (`PIN_MISMATCH`) |
| `interactions[]` | `Interaction` of §2.1 (`args`, not `params`) |
| Size | serialized canonical widget ≤ 128 KiB (SD §8.5) |
| `query.limit` | unchanged (≤ 10000); Vega/plugin admission cap 10,000 rows |

Positive: chart_spec instance with the §2.1 example, `renderer_adapter:"vega_lite"`, pins pointing at `widget_registry.v2` and its checksum. Positive: `plugin` instance with `plugin.config` satisfying descriptor, no `chart_spec`.

Negative (`widget21.neg.*`): `plugin` with `chart_spec` present when descriptor forbids it → `PLUGIN_CHART_SPEC_NOT_DECLARED`; `render_mode` ≠ Registry renderer → `RENDERER_MISMATCH`; plugin without `artifact_digest` → `SCHEMA_REQUIRED`; `artifact_digest` ≠ Registry release → `PLUGIN_DIGEST_MISMATCH`; `renderer_adapter:"vega_lite"` for an entry not allowing it → `ADAPTER_NOT_ALLOWED`; `dependency_pins.registry.checksum` ≠ file → `REGISTRY_CHECKSUM_MISMATCH`; unknown `spec_version` → `SPEC_VERSION_UNSUPPORTED`; a 2.1 record carrying `chart_spec.spec_version:"1.0"` → `CHART_VERSION_MISMATCH` (no mixed lineage inside 2.1; migration §3 converts first).

### 2.3 widget_registry.v2

Envelope: `{registry_version:"widget_registry.v2", schema_version:"2.0.0", created_at, supersedes:"widget_registry.v1", entries:[…]}`. Checksum is **not** embedded; it is the SHA-256 of the file bytes (as already computed by `widget_registry.py`), published in the release manifest (§4).

Each entry = every v1 field (unchanged semantics, same 42 `widget_type` values carried forward verbatim — **no second catalog**) plus:

| Added field | Rule |
|---|---|
| `renderer` | enum `builtin|chart_spec|plugin` (v1 had first two) |
| `allowed_renderer_adapters` | for `chart_spec`: subset of `echarts|recharts|builtin|vega_lite`; v1-carried entries default to their current adapter only; `vega_lite` is added only to entries that a reviewed fixture proves (initially `branch_flow_price_overlay` and one faceted entry chosen by WP-5) |
| `allowed_composition` | `{layer,facet,concat}` booleans, default all false; max depth/leaves from §2.1 |
| `allowed_selections` | `[{type, fields, resolve[]}]` — maps to `cross_highlight`/`filter_workspace` |
| `plugin` | present iff `renderer=="plugin"`: `{plugin_id, plugin_version, artifact_digest, host_api_version, module_key, config_schema, accepts_chart_spec, capabilities:{data:[…], interactions:[…]}}`; immutable once released; `module_key` must exist in the FE build-generated allowlist |
| `release` | `{state: active|deprecated|revoked, deprecated_at?, revoked_at?, replacement?}` — v1 `status` field retained and must equal `release.state` for non-plugin entries |

Positive: a v1-carried entry with `allowed_renderer_adapters:["echarts"]`. Positive: one plugin entry with full descriptor. Negative (`registry2.neg.*`): plugin entry missing `artifact_digest`; `module_key` outside allowlist; entry `renderer:"plugin"` with `allowed_chart_kinds` non-empty and `accepts_chart_spec:false`; duplicate `widget_type`; `status` ≠ `release.state`; `phase` outside v1 enum; modified descriptor under an already-released `plugin_version` (immutability drift test).

### 2.4 Interaction args (closes the `payload`/`params` question)

Canonical interaction field in **ChartSpec 2.0** (`specs/agora/v3_1/chart_spec_v2.schema.json`, merged in PR #8561 / #1200) is closed-`oneOf` **`args`**, while **ChartSpec 1.0** retains **`params`** (Pantheon source of truth, unchanged; legacy FE `click_action.payload` is read-only decoded to `params` and retired on write). No fourth interaction property name is permitted; adapters map `1.0 params ↔ 2.0 args` through one shared helper. Per-kind closed `args`: `open_*` → `{id: string}`; `filter_workspace` → `{group_id, fields: string[≤4], values?: (string|number)[≤200]}`; `cross_highlight` → `{group_id, keys?: string[≤200]}`; `request_more_research`/`send_to_shadow`/`park_candidate`/`add_to_monitoring`/`remove_from_monitoring` → `{candidate_id?: string, instrument?: string}`; `request_widget_revision` → `{note?: string ≤ 500}`; `create_journal_note` → `{ref_id?: string}`. `_FORBIDDEN_INTERACTIONS` in `widget_registry.py` continues to apply to `kind` for both 2.x and 1.x.

## 3. ChartSpecV1 payload/params consolidation plan

Decision: **one canonical definition = the Pantheon JSON Schema**; FE types derive from it via the existing generator, not by hand.

| Step | Owner / lane | Action |
|---|---|---|
| 1 | WP-2 / P0-4 contract owner | Land §2 schemas in `specs/agora/v3_1/`; add `v3_1` files (including `agora_library_v1.schema.json` — retiring any separate `v16/` folder) into **`bundle_index.v1_15.json`** and update `execute-plans/scripts/contract-drift-check.mjs` default from `v1_13` to `v1_15` so `ChartSpecV2`, `WidgetSpecV2_1`, `TradingDataQueryRequest/Response`, and Library types generate into `types.ts`/`contract-snapshot.json` |
| 2 | FE integrator | Replace `tradingRoomTypes.ts:ChartSpecV1` with `export type { ChartSpecV1 } from "./types"` (generated). Where legacy FE data uses `click_action.payload`, one bounded decode function `legacyClickActionToParams(payload)` (in `registry.ts` or a `compat/` module) maps `payload → params` on read of saved records; writes never produce `payload` |
| 3 | FE integrator | Delete the structural-subset comment/workaround in `registry.ts` (lines ~211–212 at `d6c109ad2`) once both imports resolve to the generated type; typecheck is the proof |
| 4 | WP-2 | Round-trip fixtures: v1 record with `params` → valid v1; legacy FE record with `payload` → decode → valid v1; v1 → 2.0 migration preview (`params → args`, `click_action → interactions[0]`, leaf wrapper `node_type:"leaf", node_id:"root"`) |
| 5 | WP-2 | Remove the hand-written declaration **in the same WP**; no third type; `any`/open bag not acceptable (SD §14.3) |

Migration (v1 → 2.0/2.1) is explicit-preview only; originals preserved; unsupported fields (e.g. unknown `options` keys) are listed in the preview and block silent save.

## 4. Registry projection generation path

Today: Pantheon `widget_registry.v1.json` (canonical) is hand-copied to execute-plans `src/agora/widgets/widget_registry.v1.json`; no generator covers it (verified). Frozen path:

1. **Canonical source**: Pantheon `specs/agora/widget_registry.v2.json` (and retained `…v1.json`), single editable authority. BE `widget_registry.py` changes from a single path/version constant to `load_registry(version)` over a map `{v1: path, v2: path}`; `_REGISTRY_VERSION` becomes the *default for new records*, not a global.
2. **Release manifest** `specs/agora/widget_registry.release.json`: `{releases:[{registry_version, file, sha256, state, created_at}]}`; produced by `scripts/agora/registry_release.py --write` (new script in Pantheon, deterministic) and verified by `--check` in the existing Agora contract test (`scripts/test_agora_v1_5_bundle.py` pattern). `--check` fails on checksum drift, duplicate `widget_type`, descriptor mutation under an existing plugin version, or v2 dropping a v1 `widget_type` without `release.state` explanation.
3. **FE projection**: execute-plans copies are **generated, not hand-edited**: extend `scripts/contract-drift-check.mjs` (existing generator) with a `registry` section that, given a pinned Pantheon SHA, writes `src/agora/widgets/widget_registry.v{1,2}.json` + `registry.release.json` and fails `--check` on any byte difference. Pin = Pantheon commit recorded in `contract-snapshot.json`.
4. **Consumers** (`registry.ts`, `widget_registry.py`, OpenClaw `skill.py`) take the Registry **by pinned version from the record**; none reads "latest".
5. **Drift proof** per release: sha256(Pantheon file) == sha256(FE file) == manifest entry == record pin.
6. The v1 FE JSON is `KEEP` until step 3 lands and its drift check is green, then it becomes a generated file (no deletion while saved v1 records exist).

## 5. Consumer compatibility matrix

Legend: R = reads/validates, W = may write new records, X = must return product-safe `compatibility_unavailable` state (never reinterpret).

| Consumer | WidgetSpec 2.0 / ChartSpec 1.0 / reg.v1 | WidgetSpec 2.1 / ChartSpec 2.0 / reg.v1 | WidgetSpec 2.1 / ChartSpec 2.0 / reg.v2 |
|---|---|---|---|
| Pantheon BFF validator (`widget_registry.py`) | R, W (until cutover) | R | R, W after step gate |
| Trading Room service/proposals (`common.py`, `service.py`) | R, W | R | R, W after gate |
| OpenClaw `skill.py` generator | R, W | R | W after skill update (checks reg.v2 pin) |
| FE `registry.ts` / `ChartSpecRenderer` | R | R (chart, no Vega) | R; Vega adapter only with pinned lib identities |
| FE `WorkspaceGridEditor` | R | R | R; plugin mount only with allowlisted `module_key` |
| Saved workspaces / version & rollback readers | R (preserved) | R | R |
| Library import/install (WP-8) | R | R | R, W; exact pin tuple required |

Creation gate (SD §8.1 step 3): new-format records are written only when every participating consumer advertises support, recorded in `compatibility_manifest` with consumer SHAs. Any consumer missing the schema/module/checksum → `X`. Rollback: old reader kept; v1 records never rewritten by this release.

## 6. Retirement ledger (rows for this freeze)

| ID | Repo + base SHA | File + symbol | Callers | Target | Action | Package | Timing / evidence |
|---|---|---|---|---|---|---|---|
| R1 | execute-plans `d6c109ad2` | `src/lib/bff-v1/agora/tradingRoomTypes.ts:ChartSpecV1` (hand-written, `payload`) | `registry.ts`, `ChartSpecRenderer.tsx`, workspace types | generated `types.ts:ChartSpecV1/V2` | `MIGRATE_DELETE` | WP-2 (FE integrator) | delete in WP-2 after step 2 typecheck; evidence: reference search 0 hits + round-trip fixtures |
| R2 | execute-plans `d6c109ad2` | `registry.ts` structural-subset adapter + comment (~L211) | Registry validation | generated types | `MIGRATE_DELETE` | WP-2 | removed with R1 |
| R3 | execute-plans `d6c109ad2` | `src/agora/widgets/widget_registry.v1.json` | `registry.ts` | generated projection | `KEEP` → generated | WP-2 | becomes generator output; drift check green |
| R4 | pantheon `d541fac0b` | `specs/agora/widget_registry.v1.json`, `v2/widget_spec_v2.schema.json`, `v2/chart_spec_v1.schema.json` | BE, workspace schema ref, saved records | supported historical readers | `KEEP` | — | no deletion while v1/2.0 pins exist |
| R5 | pantheon `d541fac0b` | `specs/agora/widget_spec.schema.json` (legacy 1.0) | `bundle_index.v1_1/v1_5`, `scripts/test_agora_v1_5_bundle.py` | none (historical) | `KEEP` | WP-0 | caller inventory above; revisit only with bundle retirement |
| R6 | pantheon `d541fac0b` | `widget_registry.py:_REGISTRY_VERSION`, `_WIDGET_REGISTRY_PATH`, `_WIDGET_REGISTRY` singleton | `common.py`, `skill.py`, tests | `load_registry(version)` | `EXTEND` → `MIGRATE_DELETE` | WP-2 / `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` | `#8561` added `load_registry(version)` but kept old globals; P0-2 finishes caller migration and deletes single-version globals |
| R7 | pantheon `d541fac0b` | `routes/workspaces.py:get_strategy_workspace` alias pair (L229–230) | FE uses `/strategies/{id}/trading-room/workspace` only (verified); other alias callers only in tests/snapshots | same handler | `MIGRATE_DELETE` | `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208` (reconciles WP-3 vs WP-8 split) | Canonical = `/bff/agora/strategies/{id}/trading-room/workspace`; migrate test sites + regenerate route snapshots + remove `/trading-room/strategies/{id}/workspace` in P0-2 |
| R8 | execute-plans `d6c109ad2` | `WorkspaceGridEditor.tsx:getWidgetData` (L487) | `WorkspaceWidgetCard` | common resolver | `MIGRATE_DELETE` | WP-1 | owned by WP-1, not this freeze; unchanged here |
| R9 | pantheon `d541fac0b` | Workspace schema `WorkspaceLayoutOperation.payload` | layout ops | itself | `KEEP` | — | unrelated to ChartSpec `payload/params` |

## 7. Acceptance mapping

1. Reconcile doc 07 against live dev SHAs — §1 (Pantheon `d541fac0b`, execute-plans `d6c109ad2`; corrections 1–6).
2. Freeze WidgetSpec 2.1, ChartSpec 2.0, widget_registry.v2 with positive/negative examples and consolidation plan — §2, §3.
3. Registry generation path, compatibility matrix, retirement rows — §4, §5, §6.

Not claimed: schema files do not exist yet, no fixtures were executed, no consumer was integrated, execute-plans dev was not re-fetched (read-only `.git`).
