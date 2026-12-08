# SD Freeze — Widget source/query v2 and versioned Factor-series correctness

- Original task/provenance: `AGORA-VIZ-SD-DATA-FACTOR-20261207` (WP-0 / WP-1 / WP-4), originally recorded on 2026-12-07.
- Correction revision: **2.3**, 2026-12-08.
- Decision state: source/query dispatch, timestamp joins, per-bar PIT, invalid arithmetic and single-owner execution direction are **closed by this revision**. Generated schemas, executable fixtures, governed providers, calibrated process limits and integrated release evidence remain delivery requirements; this document does not mark them VERIFIED or claim hosted completion.
- Scope: documentation only. The old normative requirements to tail-align series and preserve undefined-denominator zeros are withdrawn and replaced below. Prior fixture results describe legacy behavior only, not acceptance of the corrected semantics.
- Binding constraints: one existing trading-data route/owner; the same `factor_rule_v1` AST and canonical Factor implementation; no separate Indicator DSL/evaluator, query service, research runtime, chart-created Research Run or StrategyArtifact.
- Related authorities: [SD 02](./02_SD_AGORA_WIDGET_RUNTIME_AND_CAPABILITY_CONTRACT.md), [Schema Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md), [TaskStore delivery plan 08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md), [correction plan 09](./09_DESIGN_CORRECTIONS_AND_DELIVERY_PLAN.md).

## 0. Source identities and evidence limits

| Evidence | Pinned identity | Meaning |
|---|---|---|
| Original Pantheon audit | `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` | Historical source inventory and original synthetic parity fixture; retained as provenance, not current acceptance |
| Original frontend audit | `4fd6088d5478d32911029628d5047b5e37c6bbdf` | Original resolver/type cleanup findings; the earlier `3a082b20…` evidence was not an ancestor of that inspected head |
| Correction Pantheon source | `ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e` | Re-read evaluator, Factor adapter, trading-data models/router/service/adapters and Registry files |
| Correction frontend source | `03484ef46bdfeb953468ab39fce39f811b631ee6` | Re-read existing resolver/hook/request/cache; old switch and duplicate ChartSpec declaration already removed/consolidated |

Pinned source links: [canonical Factor owner](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/registry/factor_rule.py), [Factor adapter/provider protocols](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/factor_series.py), [request/response models](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/models.py), [service registration](https://github.com/ajoe734/pantheon/blob/ead9b7c60d5dfb4e74f9da9c4d588132a4a8914e/services/control-plane/bff/agora/trading_data/service.py), [frontend resolver](https://github.com/ajoe734/execute-plans/blob/03484ef46bdfeb953468ab39fce39f811b631ee6/src/agora/widgets/WidgetDataResolver.ts).

Source registration, fixture passing, merged PR, deployment and authorized hosted data are distinct evidence. The original 4/42 mapped and 38/42 unmapped counts are a Registry/adapter inventory, not a measurement that four widgets return live data or that 38 currently fail in a hosted deployment. The correction baseline has eight registered adapters, including Factor with its default providers unset; do not promote that count into live coverage.

## 1. Verified current behavior and remaining defects

The existing route is `POST /bff/agora/trading-data/query`, in `trading_data/router.py:create_trading_data_router.query_trading_data`. It resolves authenticated scope, calls `TradingDataService.query_widget_data`, and dispatches through `WidgetAdapterRegistry.query` by **`widget_type`**. The request model is `extra=forbid` and accepts `tenant_id`, `user_id`, `widget_type`, optional `cutoff`, and `params`. The service checks legacy body identity against resolved scope. There is no accepted `data_source_id`/typed `query` identity in that model.

The frontend now has `WidgetDataResolver`, `useWidgetData` and a BFF client. Its `WidgetDataRequest` contains widget type, strategy ID and cutoff; it sends strategy ID in `params`. Its cache contains authenticated identity, entitlement key and Registry version but omits the selected source, complete query and exact calculation/dependency identity. The missing client and old switch are historical findings already addressed in source; the lost query identity is still a real gap.

| Area | Verified source behavior | Correction required before the affected path is active |
|---|---|---|
| Source/provider wiring | Eight adapters are registered. `FactorSeriesWidgetAdapter()` receives no rule/dataset providers by default and returns unavailable. Some other adapters fall back to store imports and swallow exceptions into empty collections. | Wire explicit scoped providers; distinguish source failure from a successful zero-row result. Do not count `ok` with empty rows or adapter registration as live data. |
| Tenant isolation | `SignalDecisionQueueWidgetAdapter` fallback calls `list_decision_events(strategy_id=...)` without the store's supported tenant/user `scope`. | Pass authenticated scope through the owner operation or fail closed; test another tenant/user's same strategy ID. No source-only client check substitutes for BFF authorization. |
| Series alignment | `_align_two_series` truncates to equal tail lengths; `evaluate_factor_series` pads/aligned timestamps at the head/tail. | Governed timestamp join and explicit gaps; missing a middle bar must not shift dates. |
| Invalid arithmetic | `div`/`ratio`, `pct_change`, zero-variance `ts_zscore` and correlation can return `0.0` for undefined operations. | Version the canonical semantics; undefined operations return reasoned nulls, while valid numeric zeros remain zero. |
| PIT | The adapter checks its common timestamp list against the final cutoff and trusts a provider's “PIT-filtered” protocol. It does not itself prove feature availability times/lag at every historical decision bar. | Supply governed time/lag metadata and use the canonical per-bar PIT policy; a final cutoff alone is insufficient. |
| Nullable input | The existing evaluator eagerly converts values to float; nullable input can raise `TypeError`, while the adapter catches `FactorRuleValidationError`. | Typed nullable normalization and controlled errors in the canonical boundary; no unhandled 500 and no zero fill. |
| CPU | Synchronous route → service → adapter → pure-Python evaluator. Existing point/window/depth bounds do not account for operator count/mix, rolling scans or concurrent users. | Admission and bounded process execution under the existing calculation owner; quotas, real termination and measured cold-workload evidence. |

The synchronous FastAPI handler does not establish direct event-loop blocking. CPU/GIL contention and request-worker exhaustion are risks once providers are connected. Default-unavailable Factor wiring and absence of a workload benchmark prevent claiming a currently demonstrated production CPU DoS.

## 2. Versioned source/query contract (D1 closed)

### 2.1 One route and one canonical command

Extend **the same** `POST /bff/agora/trading-data/query` with the following proposed generated request type, **`WidgetDataQueryRequestV2`**. These are target contract fields to implement, not fields accepted by the current model. Objects reject unknown fields.

| Field | Type / requirement |
|---|---|
| `request_version` | Required constant `"2.0"` |
| `widget_type` | Required nonempty Registry widget type; capability/presentation cross-check only |
| `data_source_id` | Required nonempty exact Registry-allowed source ID; selects source ownership |
| `query` | Required closed source-specific query object; full query participates in dispatch and request identity |
| `registry_version` | Required exact immutable Registry release |
| `registry_checksum` | Required `sha256:` + 64 lowercase hex over that exact Registry file's bytes, as defined by Schema Freeze |
| `cutoff` | Optional canonical UTC instant; server resolves omission once per request and echoes the effective cutoff |

Tenant/user are derived from authenticated server context and passed internally to every owner operation. V2 accepts no body identity override. `widget_type`, Registry capabilities, selected source, source/dataset entitlement, query shape/limits and dependency pins are validated server-side before reading data. A mismatched/unknown source is never ignored or replaced with a widget's first allowed source.

`data_source_id + query` is the source lookup identity. Where two widgets need different approved projections from the same source, the owner produces the declared projection after that lookup; `widget_type` cannot redirect the source or grant additional data. No generic arbitrary endpoint, SQL, URL or frontend calculation is part of the query.

### 2.2 Closed source variants and current coverage

The initial source query variants are **`TradingSourceQueryV2`** for the inventoried ordinary sources and **`FactorSeriesQueryV2`** for `agora.factor.series`. `TradingSourceQueryV2` permits only optional `strategy_id` (nonempty string) and optional `limit` (integer 1–10,000); absent strategy means only the current principal's authorized scope. The source owner applies its stricter row/default bounds, filters and deterministic order before returning a result. No existing query field is silently dropped: unsupported filter/selection/sort/window parameters fail `INVALID_REQUEST` until an explicit versioned source variant supports them. A selection needing unsupported query semantics stays local or unavailable, never becomes a hidden source read. The generated schema/discriminated source mapping belongs to the one Schema Freeze bundle owner.

| Widget context | Exact source | Owner / activation rule |
|---|---|---|
| `signal_decision_queue` | `agora.trading.events` | Existing decision-event adapter; fix scope propagation and verify provider/field shape before live acceptance |
| `candidate_ranking_table` | `agora.candidate.members` | Existing candidate owner; explicit ranking projection and field mapping |
| `candidate_ranking_table` | `agora.candidate.score_components` | No inspected adapter; explicitly unavailable until its real owner operation exists. Do not substitute members. |
| `candidate_funnel` | `agora.candidate.members` | Same candidate source authority with approved funnel projection |
| `evidence_trace` | `agora.research.evidence_refs` | Existing research-evidence owner with scoped provider/field mapping |
| `position_action_queue` | `agora.positions.summary` or `agora.trading.events` | Existing adapter names do not establish this complete Widget contract. Keep unavailable until an explicit typed owner projection is implemented; no implicit `account_positions` alias. |
| `factor_series` | `agora.factor.series` | Adapter exists but providers/default activation do not. Requires §4–§5 and a reviewed Registry entry permitting this source before Widget use. |

`strategy_performance`, `account_positions` and `risk_metrics` adapters lack corresponding active Registry entries at the correction baseline. Retain them for their separately inventoried callers; their presence alone does not authorize new WidgetSpec sources. `overview_decision_queue` is not an implicit alias: an unsupported context returns unavailable until the schema owner explicitly releases a compatible entry/mapping. No fabricated `pos_default`, `cand_default`, confidence, score or expected value is permitted.

The original Registry inventory also listed the following 38 entries without mapped adapters: `strategy_status_summary`, `strategy_completeness_map`, `research_progress`, `position_action_queue`, `risk_invalidation_panel`, `servant_assessment`, `backtest_summary`, `version_comparison`, `shadow_scoreboard`, `performance_attribution`, `winner_branch_scoreboard`, `branch_profitability_table`, `branch_accumulation_heatmap`, `branch_flow_price_overlay`, `related_branch_network`, `branch_migration_sankey`, `insider_branch_probability_graph`, `event_lead_timeline`, `event_lead_distribution`, `winner_branch_score_breakdown`, `expected_value_distribution`, `position_pyramid_plan`, `confidence_decomposition`, `supply_chain_graph`, `peer_laggard_scatter`, `relative_return_matrix`, `catalyst_timeline`, `candlestick_setup`, `breakout_candidate_queue`, `volatility_regime`, `spread_zscore`, `cointegration_stability`, `regime_probability`, `volatility_surface`, `greeks_risk_grid`, `liquidity_capacity`, `slippage_impact`, `execution_schedule`. This is the historical source gap list to recheck at implementation base, not a hosted availability assertion or permission to create fake data. Work packages record each source's implemented provider, real-data acceptance or explicit unavailable disposition.

### 2.3 Bounded v1 reader and rollout

Retain one bounded parser for the existing unversioned `WidgetDataQueryRequest` on the same route. It verifies legacy body identity, accepts only inventoried v1 keys, and converts known widget/parameter mappings into the same canonical v2 command. A mapping is allowed only when the legacy adapter establishes one source and every supplied parameter has a typed equivalent. Missing/ambiguous mappings and extra parameters fail closed. This parser performs no independent fetch/calculation/authorization and is never a fallback after v2 failure.

New callers write v2 after the generated consumer release gate. Inventory old callers, pin the compatibility window and remove the v1 writer/parser when their supported-reader obligation ends. The single Schema Freeze manifest publishes the request, source variants and responses with WidgetSpec `2.2` / ChartSpec `2.1`; it extends the existing bundle rather than creating another hardcoded contract list. Fixed Registry v2 can remain byte-identical where capabilities do not change; Factor/plugin activation requiring new entries needs a reviewed Registry successor.

### 2.4 Frontend states, request/cache identity and failure mapping

Preserve the existing `WidgetDataResult.state` vocabulary: `ok | empty | stale | denied | unavailable | loading`. Do not add the old conceptual `ready` vocabulary as a second public result model.

| BFF/transport result | Frontend state and data handling |
|---|---|
| Valid `status=ok` with authorized rows | `ok`, preserving source values and lineage |
| Confirmed successful reachable source with zero rows, or unavailable reason `DATA_MISSING` / `FILTERED_CUTOFF` | `empty`; source failures must not be mislabeled `DATA_MISSING` |
| `status=degraded` with authorized rows | `stale`, with `as_of` and freshness reason; cache access still reauthorized |
| Auth HTTP 401/403, `FORBIDDEN`, `TENANT_MISMATCH` or source entitlement denial | `denied`, empty rows, purge relevant identity-bound cache |
| Missing provider, incompatible contract, invalid response or all other unavailable reasons | `unavailable`, empty rows and bounded product-safe reason |
| Request in flight | `loading`; abort/supersession prevents later stale repaint |

Generate transport types from the canonical schemas and reuse the existing resolver/hook. Request deduplication/cache identity contains authenticated tenant/user, entitlement revision, Registry version/checksum, widget/projection context, `data_source_id`, the complete normalized typed `query`, effective cutoff and exact rule/dataset/evaluator/calendar/PIT/release identities where applicable. Canonical query hashing uses the one shared generated serialization contract with cross-language fixtures; no hashing of only strategy/widget IDs. Query normalization must preserve meaningful ordering and distinguish absent/defaulted fields consistently.

Where dataset/rule versions are resolved at execution, an unresolved alias cannot be a reusable result-cache key: resolve its immutable execution identity first. Omitted cutoff means a new effective server time; it cannot reuse an old unbounded “latest” cache entry. The response's existing lineage `query_hash` covers the actual canonical command/execution identity. A cache hit rechecks access and active dependencies; identity/entitlement loss clears rows. Bound count/bytes/TTL and release stale entries. Browser caches are transient; do not persist private result rows. Cancellation, denied response or mismatched response identity cannot populate cache.

## 3. Existing cleanup and source mapping obligations

The original `WorkspaceGridEditor.tsx:getWidgetData` switch projected `workspaceEvents` directly, generated `pos_default`/`cand_default`/85/0.85/zero defaults and returned undefined for unsupported types. At frontend `03484ef…`, that switch is already removed and the canonical ChartSpec type is generated/re-exported. Keep those deletions/consolidation; do not write another switch, third hand-typed ChartSpec or error fallback.

Remaining WP-1 work extends the existing resolver with full WidgetSpec source/query, fixes scoped typed BFF dispatch and preserves real-value/empty/denied behavior. Verify actual adapter-to-renderer field mapping, including source `effective_score` versus historical score fields, rather than synthesizing a field to satisfy a view. Preserve legitimately shared page inputs and the existing `WorkspaceGridEditor`, `ChartSpecRenderer` and notice states.

Integration occurs through the explicit TaskStore dependencies and thin wiring PRs in document 08. Module workers own normal PRs; shared files have a named wiring PR after dependencies merge. No worker is required to send a “patch request” through an unimplemented human integration channel.

## 4. Versioned Factor-series correctness contract

### 4.1 One AST and one semantic owner

`services/registry/factor_rule.py` remains the grammar/calculation authority for `factor_rule_v1`, including parsing/validation, governed feature inputs, `required_history_bars`, `trailing_bars_required`, PIT filtering and scalar/series evaluation. Existing `evaluate_factor_series` and `FactorSeriesWidgetAdapter` are source implementations; “no series function/adapter exists” is no longer accurate.

The correction requires the explicit target **`evaluator_semantics_version: "factor_rule_eval.v2"`** for new chart execution. It versions time alignment, PIT, numeric validity and warm-up behavior within that same owner. It is not a new AST, DSL, second evaluator service or permission to fork financial logic in BFF/frontend. Current code does not yet implement this discriminator.

`rule_digest` continues to identify the canonical AST/parameters under its existing algorithm. A digest alone cannot identify changed evaluation meaning; the execution identity adds the exact evaluator semantics/build, dataset version, calendar and PIT policy. Existing unversioned research/paper records are not automatically relabeled as verified “v1”. Inventory their build/provenance, preserve historical evidence, and migrate via the existing owner. Any new evaluation records its new semantics identity; no silent change to a saved strategy/artifact's meaning. Historical compatibility is a bounded versioned code path under the canonical owner, not a second live business authority.

### 4.2 Query and result fields

The source is **`agora.factor.series`**, on the same v2 query route and canonical command. Proposed generated **`FactorSeriesQueryV2`**, all fields required and unknown fields forbidden:

| Field | Contract |
|---|---|
| `rule_ref` | Nonempty saved governed rule ID, scoped to authenticated principal |
| `rule_digest` | Exact canonical AST/parameter digest; mismatch fails before evaluation |
| `evaluator_semantics_version` | Constant `"factor_rule_eval.v2"` for this target chart contract |
| `dataset_ref` | Exact governed dataset catalogue reference; BFF checks entitlement |
| `instrument` | Exactly one nonempty instrument per request |
| `frequency` | `"1d" \| "1m" \| "5m" \| "15m" \| "30m" \| "60m"`; must match governed source/feature policy |
| `window` | Closed `{start, end}` canonical UTC instants, `start < end <= effective cutoff`; `[start,end)` output interval |

Rule parameters are resolved from the saved rule/digest; requests cannot override them through an open bag. One rule, one instrument, at most 5,000 output bars; each rolling window ≤504 and AST depth ≤12. Required input history is calculated over the whole tree and has a separate total fetch cap; combined lag/windows cannot evade it. These ceilings are subject to stricter weighted resource admission in §5. No silent truncation and no partial success misrepresented as the requested full window.

Proposed generated **`FactorSeriesResultV2`** is the `data` member of the existing response envelope, with closed objects:

| Field | Contract |
|---|---|
| `rule_ref`, `rule_version`, `rule_digest` | Exact rule identity actually evaluated |
| `evaluator_semantics_version` | Exact `factor_rule_eval.v2`; unknown/mismatched version invalidates response |
| `dataset_ref`, `dataset_version` | Immutable governed snapshot actually read |
| `calendar_id`, `calendar_version`, `pit_policy_version` | Source-owner time axis and per-bar eligibility identities |
| `instrument`, `frequency`, `unit`, `adjustment` | Declared source/result metadata; never inferred from browser locale |
| `window` | Echoed normalized `{start,end}` |
| `points` | Ascending unique canonical-axis points `{timestamp, value, validity_reason}`; `value` is finite number or null |
| `warmup_count` | Count of leading points classified `insufficient_history`, not all leading nulls |
| `missing_value_policy` | Constant `"null"` |
| `truncated` | Constant `false` for this all-or-reject contract |

Reuse envelope `widget_type`, `source`, `status`, `as_of`, effective `cutoff`, `lineage` and `unavailable_reason`; do not add duplicate camelCase wire fields. `as_of` is provider snapshot freshness, not proof of historical PIT. Registry release identity and the canonical query hash are checked against the selected request before display/cache. The response identity must refer to the resolved execution, not merely echo unverified request pins.

### 4.3 Timestamp axis, PIT and numeric validity

**Timestamp alignment.** The source owner provides a canonical UTC bar/session axis with `calendar_id`, `calendar_version`, frequency and session rules. Normalize individual features using their own timestamped observations and join by timestamp. For equal-frequency bar inputs, missing an interior observation creates a null at that axis point; it never shifts later values or shortens the series by tail index. Equal array length is not evidence of equal timestamps. Reject duplicate/non-monotonic observation timestamps, invalid UTC instants, incompatible calendars/frequencies and inconsistent axis metadata with a controlled source/validation error. For lower-frequency/event features, only the governed feature's explicit projection/availability policy can map observations onto bars; do not add generic forward/back fill. No inner join may silently erase the missing bar.

**Per-bar PIT.** Each feature input preserves `event_time`, `available_time`, governed lag value/unit and feature-definition identity. For output decision time `t`, use observations only when both `available_time <= min(t, cutoff)` and `event_time + governed_lag <= min(t, cutoff)`, applying the canonical owner's day/minute and session policy. Reuse the existing governed FeatureDefinition/PIT authority and extend it to this series boundary; do not implement a divergent BFF filter. A published-later revision must not leak into earlier bars simply because it meets the final query cutoff. Evaluate the full required input history for each output under that output's decision-time snapshot. Do not permanently mark an observation unavailable at its own event bar and reuse that mask for later lag/window outputs: it can become eligible later, while the previously evaluated earlier output remains unchanged. A point missing a not-yet-eligible observation has `not_yet_available`; absent availability/lag metadata for the dataset is an unavailable **request**, not a guessed zero-lag policy. A snapshot-as-of series cannot claim this historical-PIT contract. Provider inability to supply the required metadata keeps Factor unavailable.

**Value validity.** `validity_reason` is a closed enum: `null`, `missing_input`, `insufficient_history`, `not_yet_available`, `zero_denominator`, `zero_variance`, `non_finite`. Finite valid values, including zero, have `validity_reason:null`; null values have exactly one non-null reason. A nullable source value is `missing_input`, not an exception or zero. Non-finite source/arithmetic values and undefined domains use `non_finite`; wire NaN/Infinity is forbidden. Unsupported types are rejected through controlled validation before evaluation.

For this v2 release the owner retains the existing absolute tolerance **epsilon = `1e-12`** in the declared operand units, but changes the undefined result: `abs(denominator) <= epsilon` in `div`/`ratio`/`pct_change` returns null with `zero_denominator`. `ts_zscore` returns null with `zero_variance` when its population standard deviation is `<= epsilon`; `ts_corr` does so when either operand window's population standard deviation is `<= epsilon`. For the existing OLS operators, `ts_rsquare` returns null/`zero_variance` when its dependent-value population variance is `<= epsilon`; finite `ts_slope`/`ts_resi` of a constant window remain valid zero when time variance is nonzero. Finite standard deviation/covariance of a constant series can also legitimately be zero; `ts_std`/`ts_cov` retain it because they do not divide by it. Pin these exact branches and the full operator domain/validity matrix in semantic fixtures; fixing division alone is insufficient. A future scale-relative/unit normalization change requires another semantics version; never silently change epsilon per caller. A valid zero numerator with valid nonzero denominator remains zero; a zero z-score with nonzero variance also remains zero.

**History and propagation.** Keep one output point for every requested governed bar, including nulls. A lag/window without enough required earlier positions produces `insufficient_history`. Once a window is structurally long enough, missing/ineligible inputs propagate their reason; rolling calculations cannot skip missing bars to fabricate a shorter complete window. Internally carry validity alongside values through the same AST. Resolve simultaneous invalid inputs deterministically: structural insufficient history first; then `not_yet_available`, `missing_input`, and other child reasons in canonical AST argument order; current-node undefined arithmetic is evaluated only after its operands are valid. `warmup_count` counts only the leading structural insufficient-history run. An all-null denominator or missing-data result retains its points/reasons and is not relabeled `INSUFFICIENT_HISTORY`.

**Parity.** Compare scalar/series consumers only under the same explicitly selected semantic version, governed inputs and time policy. Correct v2 results cannot be required to match the known legacy invalid-zero/tail-alignment defects. BFF/frontends render null gaps and preserve valid zero; they cannot repair this by converting every `0` to null or recalculating a financial operator locally.

### 4.4 Controlled failures

Reuse authentication/router HTTP behavior and the existing `WidgetDataQueryResponse` envelope. Schema-level malformed/unknown-version requests fail validation (HTTP 422); authentication/authorization uses existing HTTP 401/403. Successfully parsed domain requests that cannot execute return HTTP 200 with `status=unavailable`, no rows and a closed `unavailable_reason`. A finite arithmetic-invalid point remains a point-level validity result, not a request error.

Existing codes `RULE_NOT_FOUND`, `RULE_DIGEST_MISMATCH`, `DATASET_NOT_ENTITLED`, `DATASET_UNAVAILABLE`, `WINDOW_TOO_LARGE`, `INVALID_RULE`, `INVALID_REQUEST`, `SOURCE_UNAVAILABLE` and `UNWIRED_WIDGET_TYPE` retain their specific meanings. Add proposed codes **`SOURCE_NOT_ALLOWED`**, **`REGISTRY_MISMATCH`**, **`EVALUATOR_VERSION_UNSUPPORTED`**, **`PIT_METADATA_REQUIRED`**, **`INVALID_TIME_AXIS`**, **`COMPUTE_BUDGET_EXCEEDED`**, **`COMPUTE_BUSY`** and **`COMPUTE_DEADLINE_EXCEEDED`** through the single generated error schema. Full queue/quota exhaustion is retryable busy; malformed or over-cost requests are not retried unchanged. No automatic retry loop, unsafe evaluator detail or raw internal traceback goes to the product. Cancellation discards work/results according to §5 and produces no stale cache write.

## 5. Bounded execution under the existing calculation owner

### 5.1 Required missing implementation

The inspected Factor path has no established weighted CPU admission, enforceable deadline, process executor or result cache. The existing BFF management-read thread pool is a different I/O boundary, not proof of Factor CPU isolation. Implement a **bounded process execution adapter within the existing calculation owner/BFF deployment**, exposed through the existing query service and invoking the same canonical versioned evaluator. It is missing work with its own PR/capacity evidence. Do not pretend a suitable executor or durable task queue already exists; do not add a chart research fleet, second task store or separate service.

The request path authenticates, validates, resolves bounded provider inputs and admits/awaits bounded work; the pure-Python evaluation runs outside its request worker in a controlled process. A thread pool or response timeout alone cannot contain GIL-bound work. Provider fetches have bounded rows/bytes and their own deadline so they cannot bypass admission by materializing unlimited inputs first.

### 5.2 Admission and calibrated limits

Admission accounts for serialized AST bytes, total AST nodes/operator count, depth, feature/input count, returned and warm-up bars, memory bytes and operator-specific cost. Sum per-node cost over the actual tree; include rolling full scans, multiple passes, covariance and sort-based operators. Depth alone is not a workload estimate. For a single window-504 rolling node producing 5,000 bars with 503 warm-up inputs, each complete window scan touches **5,000 × 504 = 2,520,000** elements. Validation/sum/variance can each add work. This count is not a benchmark and does not establish a universal CPU multiplier or observed production DoS.

The implementing owner PR supplies a versioned configuration profile with finite nonzero values for every item below, exact reference hardware/worker/build identity, and cold-input measurements. These are activation prerequisites; no implicit unlimited default is allowed.

| Budget | Required bound/evidence |
|---|---|
| Input and weighted cost | Maximum AST bytes/nodes, features, total bars/bytes and weighted cost per request; current depth/window/output ceilings are upper limits, not a right to run every combination |
| Worker/process capacity | Maximum live evaluator processes, memory per process and total CPU/memory allocation; aggregate across all BFF processes/replicas |
| Queue | Maximum queued request count and bytes; queue wait deadline; rejected/expired queued items release their bounded memory |
| Principal fairness | Per-tenant and per-user in-flight, queued and cost/rate budgets; one tenant cannot consume all configured capacity |
| Time | Provider deadline, queue deadline and evaluator wall/CPU execution budget; total response deadline cannot leave unbounded background work |
| Recovery | Bounded process termination/replacement time, restart frequency and cleanup; no accumulating zombie processes/tasks |
| Optional cache | Count/byte/TTL caps, identity/entitlement/release revalidation, eviction and cleanup; measure cold requests separately |

Process-local semaphores multiplied across replicas are not a tenant-wide guarantee. The release configuration must state whether quotas are partitioned conservatively or coordinated by an existing owner mechanism, and prove the aggregate bound. Use the existing runtime/storage evidence manifest for configuration/telemetry; do not introduce an unbounded persistent diagnostics writer.

### 5.3 Cancellation, deadlines and failure isolation

Reject over-budget input before enqueueing. A full queue/quota returns the bounded busy state; do not start speculative duplicate computation. Queued cancellation removes the request and releases its input bytes. Queue expiry and client supersession prevent execution where it has not begun.

Running work must stop within the declared budget: add bounded cooperative cancellation checkpoints in the canonical evaluation path and a tested process termination/replacement policy for overrun. Merely calling `Future.cancel()` or timing out the HTTP response does not stop already running Python. Admission tokens remain charged until the process exits or bounded computation actually stops. Never acknowledge freed capacity while an abandoned evaluator continues consuming it. Process failure returns a controlled unavailable state, discards partial results and cleans up buffers; neighboring ordinary BFF reads remain within their measured workload limits.

An optional cache uses §2.4's authorized exact execution identity and cannot replace CPU admission, quota or cold-workload evidence. Cache misses, unique queries and adversarial allowed AST shapes remain bounded. These reads create no Research Run, StrategyArtifact, order, broker command or persistent chart job.

## 6. Corrected fixtures and evidence obligations

### 6.1 Semantic target cases

These fixtures specify target v2 behavior. They are **not passing tests of the current source**. The implementing owner commits them as canonical contract tests and exercises the public owner/adapter path, not only a duplicate oracle or parity with private legacy `_eval_node_series`. Preserve the original fixture's source identity in git history for historical regression only; `div_zero_denominator_is_zero_not_null` is withdrawn as a new-chart acceptance requirement.

| ID | Inputs / operation | Required outcome |
|---|---|---|
| F1 valid zero | `div(0, 1)` at an eligible bar | `{value:0, validity_reason:null}` |
| F2 denominator | `div(1,0)` and `div(1,1e-15)` | Null, `zero_denominator`; `div(1,2e-12)` remains finite under the pinned epsilon |
| F3 percent change | Eligible prices `[0,1,2]`, lag 1 | `[null,null,1]`, reasons `[insufficient_history,zero_denominator,null]`; `warmup_count=1` |
| F4 variance | Constant eligible `[5,5,5]`, z-score window 2 | Three nulls with `[insufficient_history,zero_variance,zero_variance]`; `warmup_count=1` |
| F5 legitimate zero statistics | Eligible `[1,3,2]`, z-score window 3; constant-series `ts_std` / `ts_cov` / OLS | Final z-score zero with null reason because variance is positive; standard deviation/covariance/slope/residual valid zeros remain zero; constant-series R-squared is null/`zero_variance` |
| F6 missing interior bar | A at `t1,t2,t3,t4` = `[10,20,30,40]`; B at `t1,t3,t4` = `[1,3,4]`; add on four-bar axis | `[11,null,33,44]`, only t2 has `missing_input`; no date shift, `warmup_count=0` |
| F7 timestamp mismatch despite equal lengths | Different timestamps in two equal-length inputs | Join by declared axis with explicit gaps or reject incompatible axis; never positional alignment |
| F8 unavailable then eligible | Observation event t1, available t3; governed lag allows t2 | Cannot enter t1/t2 outputs; t2 reason `not_yet_available`; becomes eligible only at t3 under declared source projection |
| F9 lag later than publication | Event t1, available t1, governed lag reaches t3 | Cannot enter t1/t2 even though publication is early; eligibility at t3 |
| F10 nullable/domain input | Source null, non-finite value, `log(0)` | `missing_input` for null; `non_finite` for non-finite/domain failure; no `float(None)` exception, NaN or Infinity wire value |
| F11 ordering | Duplicate or unsorted observation timestamps | `INVALID_TIME_AXIS`, no computed/cached partial result |
| F12 metadata gap | Provider omits feature available_time, required lag/unit, governed axis or policy identity | Fail closed before evaluation (`PIT_METADATA_REQUIRED` or `INVALID_TIME_AXIS`), not guessed zero lag |
| F13 history vs arithmetic | All-null result caused by zero denominators with enough history | Keep null points and `zero_denominator`, `warmup_count=0`; do not report all as insufficient history |
| F14 semantic identity | Same AST/dataset under explicitly pinned legacy behavior and v2 | Distinct lineage/cache/execution identities; old research/paper evidence is unchanged |
| F15 later history eligibility | Observation at t1 is unavailable at t1 but eligible at t2; evaluate a lag/window at t2 | It may contribute to t2's historical input once eligible; this does not rewrite the old t1 output or admit observations still unavailable at t2 |

Example F6 uses synthetic daily session-close instants; the timestamps are exact fixture keys, not proof of a real exchange calendar or live dataset:

```json
{
  "fixture_id": "factor_series_timestamp_join.v2",
  "evaluator_semantics_version": "factor_rule_eval.v2",
  "expression": {"op": "add", "args": [{"ref": "a"}, {"ref": "b"}]},
  "axis": ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z", "2026-11-05T05:30:00Z"],
  "a": {"timestamps": ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z", "2026-11-05T05:30:00Z"], "values": [10,20,30,40]},
  "b": {"timestamps": ["2026-11-02T05:30:00Z", "2026-11-04T05:30:00Z", "2026-11-05T05:30:00Z"], "values": [1,3,4]},
  "expected_points": [
    {"timestamp":"2026-11-02T05:30:00Z","value":11,"validity_reason":null},
    {"timestamp":"2026-11-03T05:30:00Z","value":null,"validity_reason":"missing_input"},
    {"timestamp":"2026-11-04T05:30:00Z","value":33,"validity_reason":null},
    {"timestamp":"2026-11-05T05:30:00Z","value":44,"validity_reason":null}
  ],
  "warmup_count": 0,
  "note": "Alignment-only synthetic fixture; integrated provider fixture additionally supplies governed calendar, availability and lag metadata."
}
```

### 6.2 Integrated and resource evidence

The actual governed-dataset fixture includes catalogue reference/version, entitled principal, feature-definition versions, event/available times, day/minute lag, calendar/session boundaries, null/missing bars and expected values. Freeze its immutable snapshot and exact source/build identities. A synthetic array or source registration is insufficient.

Required integration cases cover full source/query differentiation for the same widget, forbidden source despite a permissive frontend, tenant isolation, v1 ambiguity/unknown parameter rejection, complete cache-key differences, identity change while in flight, entitlement loss, dataset/evaluator version changes and late cancellation. Validate generated BE/FE wire types together with the single bundle manifest.

CPU evidence covers the largest **admitted** cold workload/operator mix, rejected expensive trees, per-user/tenant fairness, full queue, input-byte saturation, queue expiry, queued/running cancellation, hard deadline/process termination, repeated process failures and ordinary BFF reads alongside Factor load. Record actual configuration, hardware, percentiles, CPU/memory and cleanup results; do not publish operation counts as measured latency. No factor activation until these checks and real provider/PIT tests pass.

## 7. Decision closure and executable work dependencies

| Previous decision / issue | Revision 2.3 decision | Owning work and integration condition |
|---|---|---|
| D1 widget vs source/query | Closed: versioned v2 `data_source_id + query` on the existing route; widget capability cross-check; bounded v1 parser only | Data owner + schema owner publish one generated contract; BE/FE wiring PRs depend on it |
| D2 position/unreachable adapters | Closed activation behavior: explicitly unavailable for unsupported Widget/source projections; preserve separately used adapters, never auto-alias | Owner provider/Registry task can add a typed projection with evidence; no placeholder live claim |
| D3 overview alias | Closed: no implicit alias; unsupported context unavailable until reviewed Registry mapping | Schema/source owner; same single manifest |
| D4 frontend states | Closed: preserve existing `ok/empty/stale/denied/unavailable/loading` and §2.4 mapping | Existing resolver owner; no second public state model |
| D5 Factor wiring/error types | Existing adapter registration is retained; add v2 query/result/error schemas and real providers, not a duplicate adapter/service | Factor + data/schema owners; activation waits for §4–§6 |
| D6 invalid numeric zeros | Closed: canonical `factor_rule_eval.v2`, valid zero retained, undefined values null with reason, versioned compatibility | Factor semantic owner; frontend only renders validated points |
| D7 governed fixture/PIT | Required exact dataset/time/lag entitlement evidence; unavailable while missing | Existing governed data provider owner; not deferred or fabricated |
| CPU execution | Missing bounded process adapter, admission/fairness/deadlines/cancellation and calibrated profile are explicit work | Calculation owner module PR; thin existing-service wiring after interface and semantics dependencies |

Document 08 encodes the actual worker tasks and TaskStore `depends_on` edges. Numeric/time/PIT work, bounded execution module and FE resolver changes can proceed in parallel once their exact interface schemas land. A thin wiring PR consumes their merged heads and owns shared router/service files. Factor activation additionally depends on real providers and resource evidence; Vega/plugin modules can develop against fixtures while that work proceeds, but dependent real-data journeys cannot claim acceptance from mocks.

Every affected worker PR includes its ordinary CI and cross-family review, exact dependency SHAs, caller migration/deletion evidence and any bounded compatibility deadline. Remove obsolete paths in the owning package after migration; do not keep a second evaluator, alias/source fallback, manual transport model or live v1 writer for rollback convenience. Existing historical records/readers remain supported only under the explicit version/provenance policy. Documentation completion does not mark these implementation tasks complete.
