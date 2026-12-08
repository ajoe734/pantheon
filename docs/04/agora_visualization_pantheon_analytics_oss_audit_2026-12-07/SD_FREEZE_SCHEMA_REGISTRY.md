# SD Freeze: canonical schemas, Registry pins and versioned consumer migration

- Owning task chain: `AGORA-VIZ-SD-SCHEMA-REGISTRY-20261207` / WP-0 / WP-2. This is a historical ownership reference, not evidence of a live task state or a newly dispatched task.
- Original freeze: 2026-12-07. Correction revision: **2.3**, 2026-12-08.
- Contract label: **SPECIFIED**. The correction defines implementation and migration requirements; it does not claim that the new versions, integration or hosted acceptance already exist.
- Parents: [SD](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [entry points](./07_EXISTING_ENTRYPOINTS_AND_RETIREMENT.md), [task/PR dependencies](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md), [correction decisions](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md).
- Related authorities: [Data/Factor freeze](./SD_FREEZE_DATA_FACTOR.md) owns query/evaluator semantics; [Library freeze](./SD_FREEZE_LIBRARY_PERSISTENCE.md) owns persistence, package and transaction semantics; [Vega freeze](./SD_FREEZE_VEGA_LITE.md) owns the bounded adapter; [Plugin freeze](./SD_FREEZE_PLUGIN_RUNTIME.md) owns reviewed artifact/host/status behavior. Their Registry pins and schema references must use this contract.

## 1. Provenance and current source reconciliation

The original freeze inspected Pantheon `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` and execute-plans `d6c109ad29975d64d5227759f92c26c6888ddc14`. The latter was the then locally known dev ref; the original worker reported a read-only `.git` and did not claim a fresh fetch. The original document-07 baselines were `975f608ca` and `3a082b207`, respectively. These identities remain historical provenance, not the current implementation baseline.

Original Pantheon blob evidence at `d541fac0b`:

| Path | Blob |
|---|---|
| `services/control-plane/specs/agora/widget_registry.v1.json` | `7a31dde1cb6df3e3040d8c6e31a38c83f982afe6` — identical to the original FE projection |
| `services/control-plane/specs/agora/v2/widget_spec_v2.schema.json` | `d64cc936d7e504aae48ded7a4a1eed42df53fe5a` |
| `services/control-plane/specs/agora/v2/chart_spec_v1.schema.json` | `8357d4db19b5ae1972b7eb05150cd67590920a42` |
| `services/control-plane/specs/agora/trading_room_workspace.schema.json` | `6520adefcbd2c57162c03ad8a6c0b07586c2c09a` |
| `services/control-plane/bff/agora/widget_registry.py` | `fda95e8b6b777b13412fce5a5a4d2461c099ebc9` |

Original execute-plans blobs at `d6c109ad2`: Registry v1 `7a31dde1…`, `registry.ts` `4b21606b…`, `tradingRoomTypes.ts` `550e1216…`, generated `types.ts` `a9138b8a…`, generator `67a5e714…`, renderer `0da1c37f…`, Workspace host `74e67b0b…`.

Correction inspection pins:

| Repository | Exact inspected source | Decisive current findings |
|---|---|---|
| [ajoe734/pantheon](https://github.com/ajoe734/pantheon/tree/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e) | `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e` | ChartSpec 2.0, WidgetSpec 2.1, Registry v2, release manifest and version-aware loaders now exist. Both Workspace GET aliases still exist. Bundle 1.14 exists; 1.15 and Library `v16/` do not yet exist at this pin. |
| [ajoe734/execute-plans](https://github.com/ajoe734/execute-plans/tree/03484ef46bdfeb953468ab39fce39f811b631ee6) | `03484ef46bdfeb953468ab39fce39f811b631ee6` | `tradingRoomTypes.ts` re-exports generated ChartSpec/WidgetSpec types. Registry projections are generated and checked. The generator still defaults to bundle 1.13 and separately loads a hardcoded `widgetV31SchemaRels` list. A V1 legacy `payload` decoder and V1-to-2.0 `args` migration already exist. |

Source findings that determine this correction:

1. `v2/chart_spec_v1.schema.json#/definitions/interaction` uses **`params`**. The Workspace schema references that definition. The former handwritten FE V1 `payload` definition was a divergence; it is not a reason to choose a third name.
2. Published `v3_1/chart_spec_v2.schema.json` uses **`args`**. Published `widget_spec_v2_1.schema.json` references that schema for both `chart_spec` and `interactions`. Their constants and meanings cannot be rewritten in place.
3. `widget_registry.py:registry_file_checksum` / `load_registry` return `"sha256:" + hashlib.sha256(raw_file_bytes).hexdigest()`. The Library service obtains its pin through this loader. Raw-hex Library examples conflict with that implementation and must be regenerated.
4. Registry v2's interaction capability list contains action kinds, not an `args`-specific parameter schema. The `params` correction alone therefore needs no new Registry content release. At the inspected pin, one entry allows `vega_lite`, none uses `plugin`, and no entry allows `recharts`. Runtime renderer selection must be checked against these actual pins; schema validity alone does not prove routing consistency.
5. `v3_1/` and the planned Library `v16/` are different schema groups. Both belong in one release bundle; renaming or relocating already published `v3_1/` files would create another compatibility problem.
6. Legacy `specs/agora/widget_spec.schema.json` (`spec_version: "1.0"`) is a historical bundle artifact, not the modern canonical WidgetSpec lineage. Retain supported historical readers until their actual consumers are retired.

## 2. Versioned target contract

Published artifacts remain immutable. New writes converge on **ChartSpec 2.1 + WidgetSpec 2.2** after the participating consumers support them. This document does not relabel a 2.0 payload as 2.1 or mutate the existing WidgetSpec 2.1 constant.

Paths below are relative to `services/control-plane/` in Pantheon.

| Artifact | Path | Identity / disposition |
|---|---|---|
| ChartSpec 1.0 | `specs/agora/v2/chart_spec_v1.schema.json` | Published; `params`; versioned reader retained |
| ChartSpec 2.0 | `specs/agora/v3_1/chart_spec_v2.schema.json` | Published `$id https://pantheon/agora/chart_spec/v2`; `args`; versioned reader retained |
| **ChartSpec 2.1** | `specs/agora/v3_1/chart_spec_v2_1.schema.json` | New `$id https://pantheon/agora/chart_spec/v2_1`; generated `ChartSpecV2_1`; new actions use `params` |
| WidgetSpec 2.0 / 2.1 | `specs/agora/v2/widget_spec_v2.schema.json` / `specs/agora/v3_1/widget_spec_v2_1.schema.json` | Published; retain original refs, constants and readers |
| **WidgetSpec 2.2** | `specs/agora/v3_1/widget_spec_v2_2.schema.json` | New `$id https://pantheon/agora/widget_spec/v2_2`; generated `WidgetSpecV2_2`; both chart and interaction refs target ChartSpec 2.1 |
| Registry v1 / v2 | `specs/agora/widget_registry.v1.json` / `widget_registry.v2.json` | Exact released bytes retained; current new-record default remains v2 |
| Registry v2 schema | `specs/agora/v3_1/widget_registry_v2.schema.json` | Published `$id https://pantheon/agora/widget_registry/v2`; retain its original constants |

All new schema objects use draft-07 and closed properties. Intentionally schema-bound data such as source-specific filters and plugin configuration must be validated by their registered schema; a generic `metadata`, `options` or `any` bag cannot carry executable or unvalidated runtime behavior.

### 2.1 One interaction spelling per wire version

| Wire format | Accepted action argument field | Write policy |
|---|---|---|
| Canonical ChartSpec 1.0 | `params` | Historical reader; preserve original bytes/pins |
| Historical FE V1 records | `payload` only through the identified legacy decoder | Read migration only; no new writer |
| Published ChartSpec 2.0 / WidgetSpec 2.1 | `args` | Historical reader after cutover; do not reinterpret its schema |
| **ChartSpec 2.1 / WidgetSpec 2.2** | **`params`** | Sole new-write spelling after cutover; reject `args`, `payload` and combinations |

`Interaction := { kind, params? }`. Action kinds remain the current permitted kinds. Each `params` schema is closed:

| Kind | Parameter object |
|---|---|
| Existing `open_*` actions | `{id: string}` |
| `filter_workspace` | `{group_id, fields: string[1..4], values?: (string\|number)[0..200]}` |
| `cross_highlight` | `{group_id, keys?: string[0..200]}` |
| `request_more_research`, `send_to_shadow`, `park_candidate`, `add_to_monitoring`, `remove_from_monitoring` | `{candidate_id?: string, instrument?: string}` |
| `request_widget_revision` | `{note?: string}` with length at most 500 |
| `create_journal_note` | `{ref_id?: string}` |

`widget_registry.py:_FORBIDDEN_INTERACTIONS` continues to apply in every version. The new version does not add actions, grant authority or make formerly forbidden action payloads legal. `WorkspaceLayoutOperation.payload` is an unrelated layout operation field and remains unchanged. Workspace API camelCase projections remain projections over generated canonical schemas; do not rename `chartSpec`, `widgetType` or other published Workspace fields as a side effect of this correction.

### 2.2 ChartSpec 2.1 shape and bounds

ChartSpec 2.1 preserves the closed composition, mark, encoding, transformation, selection and presentation semantics of published 2.0. Its wire change is the version discriminator and the return to `params`.

```text
ChartSpecV2_1 := { spec_version: "2.1", chart: ChartNode,
                  interactions?: Interaction[], selections?: SelectionDef[] }
ChartNode    := LeafChart | LayerNode | FacetNode | ConcatNode
LeafChart    := { node_type: "leaf", node_id, kind, encodings,
                  transforms?, tooltip_fields?, thresholds?, options? }
LayerNode    := { node_type: "layer", node_id, children: ChartNode[1..8] }
FacetNode    := { node_type: "facet", node_id, facet: {field, type}, child: ChartNode }
ConcatNode   := { node_type: "concat", node_id, direction: "horizontal"|"vertical",
                  children: ChartNode[2..8] }
SelectionDef := { selection_id, type: "point"|"interval", fields: string[1..4],
                  encodings?: ("x"|"y")[], resolve: "global"|"union"|"intersect", group_id }
```

Validator requirements:

- Existing chart kinds, encodings and transform enums, including `rolling_sum`, retain their published meaning. Financial/PIT calculations use the canonical Factor owner; a renderer must not implement a second evaluator.
- `node_id` and `group_id` use `^[a-z][a-z0-9_]{0,31}$`; node IDs are unique. Composition depth is at most 4 and total leaves at most 8. Validate before compilation.
- Encoded fields belong to the pinned Registry entry's `required_fields ∪ optional_fields`. Selection fields must be encoded by a leaf. At most 16 interactions and 8 selections are allowed.
- Closed presentation options remain `stacked`, `legend`, `palette_ref` (`default|diverging|sequential`) and `number_format_ref` (`int|pct|price|compact`).
- Reject raw Vega/Vega-Lite objects, executable expressions/callbacks/formatters, HTML, external data URLs and event selectors. Never silently strip them into a different valid chart.
- New-write adapters are ECharts or the explicitly allowed Vega-Lite subset; plugin hosting is a separately governed component capability. The contract owner publishes the closed per-kind presentation transform parameters defined in Vega Freeze §3.2 and its adapter-specific rejection rules through this same schema/validator release; the frontend does not maintain a second transform schema. Recharts is retained only for bounded historical compatibility until its owning migration completes.

Positive example:

```json
{"spec_version":"2.1","chart":{"node_type":"layer","node_id":"root","children":[
 {"node_type":"leaf","node_id":"price","kind":"line","encodings":{"x":{"field":"ts","type":"temporal"},"y":{"field":"close","type":"quantitative"}}},
 {"node_type":"leaf","node_id":"flow","kind":"bar","encodings":{"x":{"field":"ts","type":"temporal"},"y":{"field":"net_flow","type":"quantitative"}}}]},
 "selections":[{"selection_id":"brush","type":"interval","fields":["ts"],"encodings":["x"],"resolve":"global","group_id":"g1"}],
 "interactions":[{"kind":"cross_highlight","params":{"group_id":"g1"}}]}
```

Negative fixtures must cover unknown properties/versions, 5-level depth, 9 leaves, duplicate IDs, unregistered fields, executable expressions, forbidden actions, invalid per-kind parameters, and `args`/`payload` in 2.1. An old 2.0 `args` fixture must continue to validate only through its 2.0 reader. Error codes remain the existing schema/Registry codes (`SCHEMA_ADDITIONAL_PROPERTY`, `CHART_DEPTH_EXCEEDED`, `CHART_LEAF_LIMIT_EXCEEDED`, `CHART_NODE_ID_DUPLICATE`, `FIELD_NOT_REGISTERED`, `SPEC_VERSION_UNSUPPORTED`); compatibility adapters do not convert failures to success.

### 2.3 WidgetSpec 2.2 and data identity

Retain the current required identity, title, source, query, sensitivity, export, version, timestamp, interactions and dependency-pin fields. Changes and constraints are explicit:

| Field / behavior | Rule |
|---|---|
| `spec_version` | Const `"2.2"` |
| `chart_spec` | References ChartSpec 2.1. Required for `chart_spec` render mode; only allowed for plugins whose reviewed descriptor declares `accepts_chart_spec`; preserve the existing builtin rule. Never insert a dummy chart for a plugin. |
| `interactions[]` | References ChartSpec 2.1's closed `params` interaction definition |
| `registry_version` | Syntactically `^widget_registry\.v[1-9][0-9]*$`; semantic acceptance requires an exact supported entry in the release manifest and available bytes. A matching string alone grants no support; unknown/missing releases fail closed. The initial new-write release is the current v2 pin. |
| `registry_checksum` | Required canonical prefixed digest from §2.4 |
| `dependency_pins.registry` | Exact same `{version, checksum}` as the top-level pin; mismatch is `PIN_MISMATCH` |
| `render_mode` | `builtin\|chart_spec\|plugin`, equal to the pinned Registry entry's renderer; saved config cannot select a different capability |
| `renderer_adapter` | New-write enum `echarts\|builtin\|vega_lite`; selected runtime adapter must be allowed by the exact entry. For chart mode, omission selects ECharts only if allowlisted and capable of that chart; otherwise return `compatibility_unavailable`. Vega requires an explicit permitted selection. Builtin mode uses its builtin component; plugin mode uses its reviewed host descriptor. No implicit Recharts or alternate-engine fallback. |
| `plugin` | Required iff plugin mode: reviewed `{plugin_id, plugin_version, artifact_digest, host_api_version, config}`; config validates against the pinned closed descriptor schema and module is in the build allowlist |
| `dependency_pins.plugin` / `.vega` | Exact reviewed artifact/host identities or locked `vega_lite`, `vega`, `vega_interpreter` versions as applicable; validate consistency with runtime |
| `data_source_id`, `query`, `widget_type` | The data source/query selects the registered operation; `widget_type` is a pinned Registry capability cross-check, not the operation dispatcher. Use the Data/Factor freeze's V2 request contract. |
| `query` schema | Reference the same closed source-discriminated union as the V2 request: `TradingSourceQueryV2` for approved ordinary sources and `FactorSeriesQueryV2` for the Factor source. Do not retain the old WidgetSpec 2.1 required `filters` bag as a second new-write query format. An old filter/sort/window without a typed equivalent blocks migration instead of being discarded. |
| Size / row bounds | Canonical serialized widget at most 128 KiB; ordinary-source `query.limit` at most 10,000 and Vega/plugin admission at most 10,000 rows. Factor uses its own window and lower bounds from the Data/Factor freeze, not an extra untyped `limit`. |

The canonical query types are `WidgetDataQueryRequestV2`, `TradingSourceQueryV2`, `FactorSeriesQueryV2` and `FactorSeriesResultV2`, generated from the Data/Factor owner's schemas through §4. Its request uses `request_version: "2.0"`, `data_source_id`, `query`, `widget_type`, `registry_version`, `registry_checksum` and the specified optional cutoff. Tenant/user authority comes from authenticated server context. Factor semantics use `evaluator_semantics_version: "factor_rule_eval.v2"` and per-point `validity_reason`; this document does not redefine those fields or limits.

Widget negative fixtures include chart 2.0 embedded in Widget 2.2, chart 2.1 embedded in published Widget 2.1, render-mode disagreement, disallowed actual adapter, missing/unmatched Registry checksum, inconsistent dependency pins, unavailable plugin module/artifact, invalid plugin config and Registry-known widget paired with a forbidden source/query.

### 2.4 Registry bytes, checksum and future releases

Canonical Registry checksum is exactly:

```text
registry_checksum = "sha256:" + lowercase_hex(SHA256(exact_released_file_bytes))
pattern           = ^sha256:[a-f0-9]{64}$
```

Hash the released bytes including their actual whitespace/newlines. Do not parse/re-serialize JSON, strip whitespace, use Git blob IDs or omit the prefix. Example of the already released v1 pin:

```text
sha256:add7f379f4ff1f3c0c0930a566a269897cd497fb22ef53bbdfecb2b1d85c34d4
```

This applies to Registry pins in WidgetSpecs, data requests, Library lockfiles, dependency pins, release manifests and FE projections. It does **not** rename or change independently specified raw `request_sha256`, `content_sha256`, bundle-file SHA or package digest fields. Correcting a Library fixture's inner Registry pin requires recomputing any enclosing canonical payload/package digest by the Library algorithm. Verify a historical package's original digest before a versioned reader produces an explicit new-revision migration; do not rewrite an immutable stored package in place.

Registry v2 remains the exact published JSON and schema. Its entries retain the canonical widget catalog, data/field/interaction allowlists, composition/selection capabilities, sensitivity, phase and release semantics. No second runtime catalog is created. Existing Registry v2 has no plugin entry and no `factor_series` / `agora.factor.series` capability. Both Factor enablement and later plugin activation **require** a reviewed new immutable Registry content release; neither may overwrite `widget_registry.v2.json`. The Factor release defines the exact `factor_series` source/field/interaction capability and its generated data contract. It belongs to the P0 Factor path and must not wait for plugin implementation. The same release owner serializes any later plugin release on those immutable artifacts.

The same WP-2 contract/release owner allocates the next unoccupied Registry release identity for each required capability activation, supplies its matching versioned Registry schema rather than changing the published v2 `const`, and updates the release manifest, loader support, FE generated projection, fixtures and consumer compatibility identities together. New WidgetSpec 2.2 lookup uses the supported release manifest; old WidgetSpec readers keep their old enum semantics. Unknown releases never fall back to latest. A mutable revocation decision uses the existing governed release/activation path with explicit release identity; it must not change immutable artifact bytes or create a revocation microservice.

### 2.5 Plugin artifact identity is distinct from source provenance

`plugin.artifact_digest` is `sha256:` plus lowercase SHA-256 of the **canonical plugin artifact graph manifest bytes**, using the exact canonicalization rule in Plugin Freeze. It is not the reviewed source digest or the hash of only the entry chunk. The manifest binds plugin/version/host ABI, entry and every approved emitted JS/CSS/asset member with its exact-file-byte digest and size. Its own digest and Registry/loader metadata are excluded from the hashed payload. `source_digest` remains review provenance; Registry descriptors, Widget dependency pins and Library locks all use the same artifact-manifest digest.

The existing frontend build fixes the plugin output graph first, then assembles host/static-loader metadata that references those fixed outputs; build checks reject graph changes and circular digest inputs. This is one CI/release/Registry authority, not a new builder service. The proposed generated `PluginArtifactManifestV1`, `PluginRuntimeStatusRequestV1` and `PluginRuntimeStatusResponseV1`, including shared errors, are published through the same bundle owner. `PLUGIN-REVOKE` owns the target backend `POST /bff/agora/widget-runtime/status` module; its real `PLUGIN-STATUS-WIRE` router PR precedes activation. The status contract uses an HTTP 200 full/unchanged envelope and version identity, not an assumed existing status endpoint or undocumented 304 behavior. Their exact fields, contextual authorization, freshness and revocation rules belong to Plugin Freeze; the status operation is new implementation work, not evidence of an existing endpoint.

## 3. Consumer migration and compatibility handoff

`tradingRoomTypes.ts` already re-exports generated types at the inspected FE pin. Preserve that achievement; no new handwritten ChartSpec family or structural-subset workaround is needed. Existing V1 legacy decoding is retained as one bounded reader. Existing V1-to-2.0 preview may read historical material; the new-save target becomes WidgetSpec 2.2 / ChartSpec 2.1.

| Input | Reader / migration behavior | New write after cutover |
|---|---|---|
| Widget 2.0 / Chart 1.0 / Registry v1 | Validate original `params`; legacy FE `payload` only via the named decoder; preserve saved revision | Explicit preview to Widget 2.2 / Chart 2.1, retaining valid exact Registry pin |
| Widget 2.1 / Chart 2.0 / supported v1 or v2 | Validate published `args`; preserve original revision | Explicit preview converts `args → params` and bumps both schema versions |
| Widget 2.2 / Chart 2.1 / exact supported release | Validate canonical `params`, capability/pin/runtime parity | Sole standard new-write family |
| Unknown schema/release, unavailable module or mismatched digest | Product-safe `compatibility_unavailable`; no reinterpretation or newest-version fallback | Rejected |

Migration is an explicit preview accepted through the existing Workspace proposal/revision operation. A version bump is not an in-place rewrite; retain originals for rollback. V1 charts are wrapped in the same supported leaf structure, `click_action` becomes the appropriate interaction, and unsupported presentation/action fields are listed and block silent save. CamelCase Workspace wire projections keep their existing API shape.

Before enabling new writes, one compatibility record binds exact source/artifact identities for all participating consumers:

| Consumer | Required handoff |
|---|---|
| BFF `widget_registry.py` | Add new schema refs, supported version dispatch and Registry-manifest validation; retain published version readers |
| Trading Room proposals/service and OpenClaw `skill.py` | Produce Widget 2.2 / Chart 2.1 `params` only after support is available; preserve canonical proposal/accept/revision writer |
| FE generated `types.ts`, snapshot and `tradingRoomTypes.ts` | Generate/export both new types and supported old readers from the same pinned bundle |
| FE `registry.ts` / renderer / Workspace host | Version-aware validation/decoding; actual dispatch agrees with exact Registry adapter/plugin pin |
| Library export/import/install/upgrade | Exact schema and Registry pin validation, original-digest verification, explicit revision migration and rollback support |
| Data query owner / FE resolver | Matching `WidgetDataQueryRequestV2` source/query/capability semantics and authenticated context |

The compatibility record belongs in the existing release/handoff artifacts; it is not a new service or dispatch system. An unsupported participating consumer blocks that format's creation, not unrelated development or the dev deployment switch. Hosted acceptance remains separate from source integration.

## 4. One bundle, one generator authority

At the inspected pins, generated v3_1 types and Registry projections **already exist**. The remaining defect is split bundle coverage: FE's generator defaults to bundle 1.13 while its hardcoded `widgetV31SchemaRels` list separately adds three v3_1 schemas. Do not describe these types or projections as wholly manual or unverified.

The WP-2 canonical contract owner delivers one coordinated release chain:

1. Start from existing `bundle_index.v1_14.json`, preserving its inherited 1.13 members, v15 capability/handoff schemas and OpenAPI identity. Candidate **`bundle_index.v1_15.json` extends 1.14**. The owner checks the actual implementation base before allocating; if 1.15 is occupied, allocate the next free bundle once and update every reference/consumer in that release. Independent lanes may not each pick or overwrite a version.
2. Include the existing three v3_1 schemas, new ChartSpec 2.1 and WidgetSpec 2.2 schemas, frozen Data/Factor V2 request/result schemas, Plugin artifact/status schemas, Library `v16/` schemas and the Registry release/projection inputs in the same authoritative bundle and manifest traversal. The v3_1/v16 directory distinction is preserved. Enumerate actual member paths and hashes in the bundle; do not leave a prose-only extra schema list.
3. Preserve `specs/agora/widget_registry.release.json` as the canonical list of supported immutable Registry releases. Existing `services/control-plane/bff/tests/registry_release.py` calls `widget_registry.py:build_release_manifest` / `check_registry_drift` to write/check release digests; `scripts/agora_schema_bundle.py --verify` checks bundle, parent and OpenAPI hashes. Extend these existing paths instead of assuming the originally proposed `scripts/agora/registry_release.py` exists. The bundle identifies the manifest and its released members; generator coverage must verify every referenced supported release.
4. The BE contract PR publishes schema/manifest/bundle bytes and fixtures. A real FE contract PR depends on that actual task and merged SHA, updates `scripts/contract-drift-check.mjs`'s default bundle and generation-output handoff, regenerates `types.ts`, `contract-snapshot.json`, Registry projections/release manifest and affected re-exports, and records the exact Pantheon pin. No hand edits to generated JSON or types.
5. Once the new bundle owns v3_1 membership, **remove `widgetV31SchemaRels` and the equivalent hardcoded supplemental loading path**. One bundle traversal is the schema inventory. Registry references may be traversed from its manifest; that is a generated dependency graph, not a second manually maintained catalog.
6. The same release proves `SHA256(BE released bytes) == SHA256(FE projection bytes) == manifest digest == record pin`, interpreted with the appropriate prefixed Registry format. Both old and new schema fixtures must pass. A handoff missing any consuming default, snapshot, type or manifest cannot close the contract correction.

Parallel component PRs consume this merged interface and own their module changes. Shared-file wiring is delivered through actual dependent PRs described in document 08, not patch requests to a universal file writer.

## 5. Retirement and single-owner rules

| ID | Source surface / observed state | Required action and accountable owner | Closure evidence |
|---|---|---|---|
| R1 | FE former handwritten `tradingRoomTypes.ts:ChartSpecV1` | Already replaced by generated re-export; WP-2 FE owner preserves it and adds generated new-version exports | No handwritten duplicate; generated diff/check and consumer typecheck |
| R2 | FE V1 legacy `payload` decoder and published V2 `args` reader | WP-2 FE owner retains version-scoped readers; all new producers move to `params` in the new version | Positive historical reads; negative alternate spellings in new writer; no generic alias bag |
| R3 | FE `widget_registry.v{1,2}.json` / `registry.release.json` | Keep as generated pinned projections, never alternate authorities | Exact-byte drift check and consumer pin equality |
| R4 | Published schemas, old Registry bytes and legacy bundle members | Keep while a supported stored revision/bundle references them; retirement requires its owner's actual consumer inventory | Supported rollback/read fixtures and an explicit artifact retention policy |
| R5 | FE generator `widgetV31SchemaRels` supplemental list | WP-2 FE owner deletes after common bundle migration | All prior and new members generated from the one bundle; no duplicate source list |
| R6 | BE legacy Registry globals and new version loaders | WP-2 BE owner migrates modern consumers to exact version/release lookup; retain only explicitly scoped historical wrappers | Source-backed call map; no modern path bypasses pin validation |
| **R7** | Alias A and B still share `routes/workspaces.py:get_strategy_workspace`; BE tests call A and FE E2E accepts A or B | **Single accountable target task: `AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208`, acting as the WP-8 Backend Workspace lifecycle retirement owner.** The task identity is listed in PR 8587, not a claim of current live assignment. Its actual artifact/dependency contract must be reconciled through existing governance; no competing WP-8 retirement task is created. Its thin retirement PR depends on the real FE consumer/test migration task and any earlier PR writing the same BE file. Canonical **B** is `/bff/agora/strategies/{strategy_id}/trading-room/workspace`; remove **A** `/bff/agora/trading-room/strategies/{strategy_id}/workspace`. WP-3 and an unnamed BE/FE integrator are not alternative owners. | FE clients/stubs use B; BE deletes A decorator and updates tests/snapshots; B succeeds and A is 404; supported external consumers are inventoried and migrated or given an explicit version/deadline under this same owner. No arbitrary seven-day global wait. |
| R8 | FE Widget resolver/Workspace host changes already landed | WP-1 owner verifies actual source/query V2 wiring and removes any replaced fallback/mapping it still finds; historical `getWidgetData` location is not a claim it still exists | Real query-owner trace, capability mismatch tests and no fabricated-data fallback |
| R9 | Workspace `WorkspaceLayoutOperation.payload` | Keep; unrelated to action argument consolidation | Existing Workspace operation compatibility |
| R10 | Agora `chartRendererForKind` can still choose Recharts despite no v2 adapter allowlist entry | WP-5 renderer migration owner moves the existing subset to ECharts with parity, then removes Agora's Recharts routing/adapter | Actual runtime selection equals the pinned allowlist; supported legacy mappings documented; scoped renderer deletion |

Alias retirement is a source-delivery requirement with one owner and a real dependency chain. Repository caller searches do not prove an absence of live external callers; hosted evidence must be identified separately. A compatibility exception must name the actual supported consumer/version, deadline and owning migration, and cannot become an unowned permanent alias.

Agora Recharts retirement does not authorize deleting a package still imported by other product surfaces. Repository-wide package removal additionally requires the owners of `src/components/ui/chart.tsx` and the Management `PersonaEvaluationsTab`, `StrategyPerformanceTab` and `FormulaStudio` consumers to migrate or prove no remaining imports. The renderer/module plan and existing budget checks are in document 08.

## 6. Decidable acceptance

The correction is complete only when the corresponding real PRs provide:

1. Published old schema/Registry bytes unchanged; new Widget 2.2 and Chart 2.1 schemas/types/validators/producers agree on `params`, including Library and OpenClaw consumers.
2. Exact-prefixed Registry checksums across BE/FE/query/Library examples and generated artifacts, with enclosing Library/package hashes recomputed by their own canonical algorithm.
3. One allocated bundle extending 1.14, complete v3_1/Data/Factor/v16 coverage, matching FE generation/default/snapshot identities and deletion of the hardcoded supplemental schema list.
4. Versioned positive/negative migration fixtures, the Factor capability Registry release → FE generated projection → Factor enable dependency chain, and actual renderer/Registry parity. Schema-only checks cannot close a runtime Recharts mismatch or unimplemented plugin capability.
5. The single Alias A retirement PR under the named P0-BE / WP-8 lifecycle task and its FE migration dependency, plus the relevant source searches, positive B/negative A tests and identified hosted limitations.
6. Exact source, PR, CI/review and artifact identities. Local fixture verification, merged source, deployed identity and hosted acceptance are reported separately under the existing workflow.

At the correction pins, the new ChartSpec 2.1 / WidgetSpec 2.2 release, common bundle migration and the remaining retirements are **requirements, not completed product work**. Existing ChartSpec 2.0 / WidgetSpec 2.1 / Registry v2 implementations and FE generation are acknowledged as implemented source; this document supplies no new test execution or hosted evidence for them.
