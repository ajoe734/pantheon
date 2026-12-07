# SD Freeze — WidgetDataResolver Data Contract and Factor-series Contract

- Task: `AGORA-VIZ-SD-DATA-FACTOR-20261207` (WP-0 / WP-1 / WP-4, Card 2 of [08](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md))
- Date: 2026-12-07
- Contract labels (SD §14.1): **Data/Widget mapping = SPECIFIED, with open decisions D1–D3 that block WP-1 `widget_data` implementation (§6)**; **Factor-series request/result = SPECIFIED for shape, semantics and fixtures, with open decisions D1, D5–D7 that block WP-4 `factor_series` (§6)**; D4 is frozen.
- Scope: documentation with an embedded frozen fixture and guard test. No application code is changed or deleted here; deletions below are WP-1 obligations.
- Non-goals (binding): no second query service, no new DSL/evaluator, no chart-triggered Research Run/StrategyArtifact.

## 0. Source identities inspected

| Repo | Identity | Note |
|---|---|---|
| `ajoe734/pantheon` | `d541fac0b7c7268667c5cff8138fa8fa42e3a6f9` (task base on `dev`) | BE paths below |
| `ajoe734/execute-plans` | local `dev` checkout `4fd6088d5478d32911029628d5047b5e37c6bbdf` | The 07 evidence commit `3a082b20…` is **not an ancestor** of this head; every FE row below was re-read at `4fd6088d…`. WP-1 must re-confirm at its own base. |
| Registry JSON | `services/control-plane/specs/agora/widget_registry.v1.json`, 42 entries, byte-identical to FE `src/agora/widgets/widget_registry.v1.json` | all 42 `status=active` |

## 1. Verified call chain: Widget data (BE)

`POST /bff/agora/trading-data/query` — `trading_data/router.py:create_trading_data_router.query_trading_data`
→ `resolve_agora_user_scope(identity, requested_tenant_id=X-Tenant-Id|X-Pantheon-Tenant)`
→ `TradingDataService.query_widget_data(req, scope_tenant_id, scope_user_id, utc_now)` (`service.py`)
→ tenant/user predicate (`TENANT_MISMATCH` unavailable response if body ids ≠ scope)
→ `WidgetAdapterRegistry.query` (`adapters.py`) keyed **by `widget_type`** → adapter `.query(...)`.
`GET /bff/agora/trading-data/allowlist` → `list_allowlist` returns `{widget_type, source_name}` per registered adapter.

Request (`models.py:WidgetDataQueryRequest`, `extra=forbid`): `tenant_id`, `user_id`, `widget_type`, `cutoff?`, `params{}` (adapters read only `params.strategy_id`).
Response (`WidgetDataQueryResponse`) inside `AgoraEnvelope`: `widget_type`, `status ∈ {ok,degraded,unavailable}`, `source`, `as_of`, `cutoff`, `lineage[WidgetLineageRef{source_name,record_count,point_in_time,query_hash,pipeline_version}]`, `data`, `unavailable_reason`.
`WidgetUnavailableReason`: `UNWIRED_WIDGET_TYPE, STALE_DATA, SOURCE_UNAVAILABLE, TENANT_MISMATCH, FILTERED_CUTOFF, DATA_MISSING, LIVE_PROFILE_NO_FIXTURES`.

Verified gaps (TARGET_GAP):
1. **No FE client exists**: `grep trading-data` over `execute-plans/src` finds nothing. The resolver needs a typed client in the existing `src/lib/bff-v1/agora/` client area (owner: FE integration owner), generated from the BE models, not hand-typed.
2. The BE query is keyed by `widget_type`, not by `data_source_id`/query; the Registry `allowed_data_sources` are not an input. Contract decision D1 (§6).
3. Default `TradingDataService()` registers adapters with `data_provider=None`. Behavior differs by adapter (verified at base d541fac0b, `trading_data/adapters.py`): the 3 non-Registry adapters (`strategy_performance`, `account_positions`, `risk_metrics`) return `unavailable` (`SOURCE_UNAVAILABLE`, or `LIVE_PROFILE_NO_FIXTURES` on live profiles). The 4 Registry-mapped adapters (`signal_decision_queue`, `candidate_funnel`, `candidate_ranking_table`, `evidence_trace`, ~lines 387-690) instead fall back to the `trading_room`/`research` `_get_store()`, swallow exceptions silently (`except Exception`), and return `status=ok` with **empty collections** on non-live profiles (or `DATA_MISSING` when empty on live profiles). So an `ok` envelope with empty data does not prove a wired source; the resolver must treat empty-`ok` per lineage `record_count`, and WP-1 owners should replace the silent fallback with an explicit provider or `SOURCE_UNAVAILABLE`.
4. **Verified authority gap (tenant isolation)**: `SignalDecisionQueueWidgetAdapter` (`adapters.py:398`) calls `tr_store.list_decision_events(strategy_id=strategy_id)` without `scope={tenant_id,user_id}`, although `TradingRoomStore.list_decision_events` (`trading_room/store.py:93-105`) supports scope filtering. In the store-fallback path events are therefore not tenant/user filtered. Residual finding for the trading-data owner; must be fixed (pass scope from the authenticated request) before the `signal_decision_queue` widget is considered live.

## 2. Widget → source/query → owner operation map (acceptance 1)

Rule: every row resolves to `POST /bff/agora/trading-data/query` with the stated `widget_type`, **or** to explicit `unavailable` (resolver returns `{status:"unavailable", reason:"UNWIRED_WIDGET_TYPE"}`; renderer shows its existing ChartNotice; no values invented). "Adapter" = registered in `TradingDataService.__init__`.

### 2.1 Mapped (adapter exists, widget in Registry)

| `widget_type` | Registry `allowed_data_sources` | Adapter `source_name` | Mapping note |
|---|---|---|---|
| `signal_decision_queue` | `agora.trading.events` | `agora.trading.events` | MAP; replaces FE switch branch 1 |
| `candidate_ranking_table` | `agora.candidate.members`, `agora.candidate.score_components` | `agora.candidate.members` | MAP for `members`; `score_components` has no adapter → that source is UNAVAILABLE |
| `candidate_funnel` | `agora.candidate.members` | `agora.candidate.members` | MAP |
| `evidence_trace` | `agora.research.evidence_refs` | `agora.research.evidence_refs` | MAP |

### 2.2 Adapter exists but widget_type absent from Registry (reconcile, not silently drop)

`strategy_performance` (`agora.trading_data.strategy_performance`), `account_positions` (`agora.trading_data.account_positions`), `risk_metrics` (`agora.trading_data.risk_metrics`). No active Registry widget references them; the SD/schema owner (WP-2) decides add-entry vs retire-adapter. Until then they are allowlisted-but-unreachable from WidgetSpecs.

### 2.3 Registry widgets with no adapter → explicit UNAVAILABLE (until an owner operation is added)

`strategy_status_summary`, `strategy_completeness_map`, `research_progress`, `position_action_queue`¹, `risk_invalidation_panel`, `servant_assessment`, `backtest_summary`, `version_comparison`, `shadow_scoreboard`, `performance_attribution`, `winner_branch_scoreboard`, `branch_profitability_table`, `branch_accumulation_heatmap`, `branch_flow_price_overlay`, `related_branch_network`, `branch_migration_sankey`, `insider_branch_probability_graph`, `event_lead_timeline`, `event_lead_distribution`, `winner_branch_score_breakdown`, `expected_value_distribution`, `position_pyramid_plan`, `confidence_decomposition`, `supply_chain_graph`, `peer_laggard_scatter`, `relative_return_matrix`, `catalyst_timeline`, `candlestick_setup`, `breakout_candidate_queue`, `volatility_regime`, `spread_zscore`, `cointegration_stability`, `regime_probability`, `volatility_surface`, `greeks_risk_grid`, `liquidity_capacity`, `slippage_impact`, `execution_schedule` (38 incl. ¹).

¹ `position_action_queue` currently has an FE switch branch (§3) with sources `agora.positions.summary, agora.trading.events`; no BE adapter → after WP-1 it is UNAVAILABLE unless a position adapter is added under the existing trading-data owner (`account_positions` is the nearest existing candidate; decision D2).

Counts: 4 mapped + 38 unavailable = 42 Registry entries (verified against JSON). Non-Registry FE type `overview_decision_queue` (emitted by BE `routes/common.py:1165`, handled by FE branch 1, absent from Registry and from the BE allowlist) → **D3**: add to Registry + map to `signal_decision_queue` semantics, or treat as unavailable; it must not stay an implicit alias.

### 2.4 Resolver contract (replaces §4.3 placeholders)

```ts
// Generated from BE models (not hand-typed); names below are the BE enum values.
type WidgetDataStatus = "ok" | "degraded" | "unavailable";
type ResolveWidgetDataResult =
  | { status: "ready"; data: unknown; asOf: string; cutoff: string; lineage: WidgetLineageRef[] }     // BE status=ok
  | { status: "stale"; data: unknown; asOf: string; reason: "STALE_DATA" }                              // BE status=degraded
  | { status: "empty"; reason: "DATA_MISSING" | "FILTERED_CUTOFF" }                                    // BE unavailable with no data, source reachable
  | { status: "unavailable"; reason: WidgetUnavailableReason | "TRANSPORT_ERROR" | "FORBIDDEN" };       // incl. UNWIRED_WIDGET_TYPE
```
Rules: tenant/user come only from the authenticated context (BE rejects body mismatch; FE must not let a recipe supply them); in-flight dedupe/cache key = `(tenant, user, widget_type, strategy_id, cutoff)` plus calculation/dependency versions for Factor series; cache cleared on identity/entitlement change; `AbortSignal` cancels and late responses for a superseded key are dropped; resolver never falls back to the legacy switch on error; `FORBIDDEN`/`TENANT_MISMATCH` map to `unavailable`, never to cached prior data. D4: whether `DATA_MISSING` maps to `empty` or `unavailable` is fixed here as `empty` only when `status=unavailable ∧ reason ∈ {DATA_MISSING, FILTERED_CUTOFF}`; all other reasons → `unavailable`.

## 3. `getWidgetData` inventory and mandatory deletion (acceptance 2)

File: execute-plans `src/agora/trading-room/WorkspaceGridEditor.tsx`, function `getWidgetData(widgetType, events: TradingDecisionEvent[])` (def `:453`), single caller `WorkspaceWidgetCard` at `:436` → `ChartSpecRenderer data=`. Input is the `workspaceEvents` prop (client-side event list), not a BFF query.

| # | Branch | Behavior | Fabricated / lossy defaults | WP-1 action |
|---|---|---|---|---|
| 1 | `signal_decision_queue` \|\| `overview_decision_queue` | maps all events → `{event_id,event_type,instrument,status,suggested_action,triggered_at}` | none fabricated | MIGRATE_DELETE → §2.1 `signal_decision_queue` query; `overview_decision_queue` per D3 |
| 2 | `position_action_queue` | events with kind add/reduce/exit → `{position_id,instrument,action_type,status,triggered_at}` | **`position_id: ev.position_ref \|\| "pos_default"`** (fake identity) | MIGRATE_DELETE; missing `position_ref` ⇒ row omitted/flagged, never `pos_default` |
| 3 | `candidate_ranking_table` | events with kind entry or `candidate_ref` → `{candidate_id,instrument,score,confidence,expected_value}` | **`candidate_id: … \|\| "cand_default"`**; **`score: Math.round(ev.confidence?.value*100 \|\| 85)`**; **`confidence: ev.confidence?.value \|\| 0.85`**; **`expected_value: ev.expected_value?.net \|\| 0`** | MIGRATE_DELETE; absent confidence/EV ⇒ `null`/empty state; a legitimate `0` stays `0` (note `\|\|` also corrupts a real `confidence.value===0` into 0.85) |
| 4 | fall-through | `return undefined` for every other widget type (38+ Registry types) | silent undefined → renderer treats as no data | MIGRATE_DELETE; replaced by explicit §2.3 `unavailable` |

Also caller-side: `widget.dataAvailability === "unavailable" ? [] : …` at `:436` is a per-widget availability hint from the workspace record, not a data source; keep as an input to resolver state, not as data.

Deletion set for WP-1 (via the FE integration owner, same package, no later cleanup): `getWidgetData` (all 4 branches), the five fabricated literals `85`, `0.85`, `pos_default`, `cand_default`, `|| 0`, the `workspaceEvents`→data projection path used only by it, and any imports (`TradingDecisionEvent` stays if used elsewhere—verify). Tests asserting the defaults are removed; tests for real-value, missing-value and unavailable remain. `workspaceEvents` itself is **not** deleted (still used by the page; re-check callers).
Not to delete: `WorkspaceGridEditor`, `ChartSpecRenderer` and its `ChartNotice` states (they are the target unavailable UX).

Parity risk to test: branches 1–3 currently render from client-side `workspaceEvents`; BE adapters read provider data. WP-1 must prove identical field shapes (`event_id`, `candidate_id`, `score`…) or record an intentional adapter→renderer field mapping; mismatch ⇒ unavailable, not synthesis.

## 4. Factor-series bounded read contract (acceptance 3)

### 4.1 Verified owner and gap

- Canonical grammar/evaluator: `services/registry/factor_rule.py` (`factor_rule_v1`). Relevant verified symbols: `parse_factor_expression`, `validate_factor_rule_logic`, `resolve_point_in_time_inputs`, `required_history_bars`, `trailing_bars_required`, `_eval_node_series` (full per-bar series), `evaluate_factor_expression` (**last value only**; raises `FactorRuleValidationError` if last value non-finite), `evaluate_factor_rule_view` (action/signal/strength, scalar). Caps: `MAX_FACTOR_WINDOW_BARS = 504`. Governed feature catalogue: `FeatureDefinition`, `assert_governed_feature_inputs/observations`.
- Gap: `_eval_node_series` is private and not exposed with timestamps/lineage; no BE route returns a series. WP-4 adds a **public series function in `factor_rule.py` owner module (or a thin adapter in `services/registry/` that calls `_eval_node_series` — no re-implementation)** and a trading-data owner wiring. `services/control-plane/bff/agora/trading_data` is the query owner (extend, do not fork).
- Read-only: must not call research/vectorbt/StrategyArtifact paths; no orders, no writes.

### 4.2 Operation

Route is the existing owner: **add a new `widget_type` adapter `factor_series` registered in `TradingDataService` and served by the existing `POST /bff/agora/trading-data/query`** (D1/D5: avoids a second query service). `params` carries the series request; the adapter calls the factor_rule series function.

Request (`params`, `extra=forbid` once schema-ized):
```
rule_ref: string            // saved rule id, required
rule_digest: string         // sha256 of canonical AST; required; mismatch -> RULE_DIGEST_MISMATCH
dataset_ref: string         // governed dataset id (catalogue dataset), required
instrument: string          // exactly one symbol per request
frequency: "1d"|"1m"|"5m"|"15m"|"30m"|"60m"   // ALLOWED_BAR_FREQUENCIES (source: services/registry/strategy_artifact.py:1428, mirrored in factor_rule.py:49-56); must match dataset
window: { start: ISO-8601 UTC, end: ISO-8601 UTC }   // end exclusive of future; end <= cutoff
cutoff?: ISO-8601 UTC       // PIT cutoff (existing request field); default now
```
Bounds (frozen defaults, owner-tunable by config only): `max_points = 5000` per response; `max_window_bars = 5000`; warm-up bars fetched additionally = `required_history_bars(...)` and may not exceed `MAX_FACTOR_WINDOW_BARS` per operator; one instrument; one rule. Over-limit ⇒ HTTP 200 with `status=unavailable, reason=WINDOW_TOO_LARGE` (no truncation without `truncated:true`).

Result (`data` of `WidgetDataQueryResponse`; envelope fields `as_of`, `cutoff`, `lineage` reused, not re-declared):
```
rule_ref, rule_version, rule_digest
dataset_ref, dataset_version
instrument, frequency, unit, adjustment
points: [{ timestamp: ISO-8601 UTC, value: number | null }]   // ascending, unique, one per bar
window: { start, end }, warmup_count: int, missing_value_policy: "null",
truncated: bool
```
This maps 1:1 onto the SD §5.3 conceptual shape; `asOf` is the envelope `as_of`.

### 4.3 Frozen semantics

1. **Series length**: for a single-ref expression, output length = input length (evaluator verified: elementwise, lag and rolling ops preserve length; fixture asserts 8→8). Binary ops over two series align by **tail** (`_align_two_series`), so mixed-length inputs can shorten the series; the adapter must align output timestamps to the **tail** of the input timestamps and report the shortened head as warm-up. Fixture-proven only for equal-length input.
2. **Warm-up** = leading non-finite run; reported in `warmup_count`; points are **kept as `value:null`** (not dropped) so the axis is stable. Chart renders gaps.
3. **Null**: any non-finite evaluator value (`NaN`; e.g. `log` of non-positive, any op on a non-finite operand, insufficient window) → JSON `null`. `NaN`/`Infinity` never appear on the wire. Null is never coerced to `0` by BE or FE.
4. **Evaluator zero-semantics are inherited, not hidden**: `div`/`ratio` with `|denominator| ≤ _EPSILON` yields `0.0` in the canonical evaluator (fixture `div_zero_denominator_is_zero_not_null`). The series contract preserves parity (value `0`), and lists this as an owner-visible semantic (decision D6: UI should surface this operator's behavior; change belongs to the Factor Rule owner via canonical change, not a series-side patch).
5. **Timestamps**: the dataset owner's canonical UTC instants (daily bars = session close instant as stored, e.g. fixture `05:30:00Z` = 13:30 Asia/Taipei). Browser local time never used. PIT: inputs pass `_filter_point_in_time_series` with `decision_time = cutoff`; feature lags from `FeatureDefinition` apply.
6. **Parity**: for the last bar, `points[-1].value` must equal `evaluate_factor_expression` on the same inputs (fixture-checked) — unless last value is non-finite, where evaluate raises and the series returns `null`.
7. **Identity**: `rule_digest` and `dataset_version` are echoed from what was actually evaluated; response with a digest ≠ request digest is a contract violation.
8. **Errors** (`status=unavailable`, `reason` ∈ extended set; HTTP 200 with envelope, auth errors per router): `TENANT_MISMATCH`/403 (existing), `UNWIRED_WIDGET_TYPE` (adapter absent), `RULE_NOT_FOUND`, `RULE_DIGEST_MISMATCH`, `DATASET_NOT_ENTITLED`, `DATASET_UNAVAILABLE`, `WINDOW_TOO_LARGE`, `INVALID_RULE` (FactorRuleValidationError message not echoed verbatim to browsers), `INSUFFICIENT_HISTORY` (all-null window). Extending `WidgetUnavailableReason` is a schema-owner change (D5).
9. **Side effects**: none; no Research Run, StrategyArtifact, order or broker call; refresh is idempotent for fixed `(rule_digest, dataset_version, window, cutoff)`; caching key includes those plus tenant/user.

### 4.4 Frozen fixtures (executable)

Fixture `factor_series_parity.v1` (embedded verbatim below; generated from `services/registry/factor_rule.py:_eval_node_series` at base `d541fac0b`; 8 synthetic daily closes, `2026-11-02…11` UTC). The artifact contract for this task allows only this document and the evidence manifest, so the fixture and its guard test are carried here for the WP-4 owner to commit as files (suggested paths: `services/registry/tests/fixtures/factor_series_parity.v1.json`, `services/registry/tests/test_factor_series_contract_fixture.py`). Verification run at base: the guard below, 5 cases, `pytest.approx` abs 1e-9, plus warm-up count and `evaluate_factor_expression` last-value parity, all passed.

| Case | Expression | Parameters | `warmup_count` | Points (`null` = JSON null) |
|---|---|---|---|---|
| real values | `ts_mean(close,w)` | w=3 | 2 | null,null,101.0,102.666666666667,103.0,102.333333333333,102.0,103.666666666667 |
| warm-up (lag) | `pct_change(close,k)` | k=1 | 1 | null,0.02,−0.009803921569,0.039603960396,−0.019047619048,−0.038834951456,0.050505050505,0.038461538462 |
| warm-up (rolling) | `ts_zscore(close,w)` | w=3 | 2 | null,null,0.0,1.372812945967,0.0,−1.336306209562,0.925820099773,1.176964698553 |
| mid-series null | `log(sub(close,floor))` | floor=100 | 1 | null,0.69314718056,0.0,1.609437912434,1.098612288668,**null**,1.38629436112,2.07944154168 |
| evaluator zero | `div(close,sub(close,close))` | — | 0 | 0.0 ×8 (documented evaluator semantic, §4.3.4) |

Inputs are synthetic and prove evaluator parity only; they are **not** evidence of a governed dataset, live data, or entitlement. A governed-dataset parity fixture (real catalogue dataset, e.g. `tw_price_daily`) is a WP-4 deliverable once the data owner supplies a snapshot (D7).

## 5. Retirement obligations handed to implementers

| Item | Owner/package | Timing |
|---|---|---|
| `getWidgetData` + 5 fabricated defaults + path-only fixtures (§3) | FE integration owner, WP-1 | same package, after resolver parity; no fallback to switch |
| Any series-specific duplicate calc/helper that WP-4 replaces | WP-4 | none exist in inspected scope (`NOT_FOUND` in `services/registry/`, `trading_data/`); re-grep at WP-4 base |
| Adapters `strategy_performance`/`account_positions`/`risk_metrics` unreachable from Registry | WP-2 decision (D2) | KEEP until decided; not deleted here |

## 6. Open decisions (must be closed by named owner before dependent implementation)

| ID | Decision | Owner | Blocks |
|---|---|---|---|
| D1 | Request keying: keep `widget_type` as key (recommended; Registry `allowed_data_sources` validated FE-side against it) vs add `data_source_id` to `WidgetDataQueryRequest` | trading-data owner + WP-2 schema | WP-1 client generation |
| D2 | Position data source: extend `account_positions` for `position_action_queue` or leave UNAVAILABLE; reconcile 3 non-Registry adapters | trading-data owner / WP-2 | WP-1 branch 2 |
| D3 | `overview_decision_queue`: add to Registry or unavailable | WP-2 | WP-1 branch 1 |
| D4 | `empty` vs `unavailable` mapping (frozen in §2.4; revise only via contract revision) | — | — |
| D5 | Extend `WidgetUnavailableReason` with §4.3.8 codes and add `factor_series` adapter + params schema | trading-data owner | WP-4 wiring |
| D6 | Surface `div` near-zero→0 semantic in UI / canonical change | Factor Rule owner | WP-4 UI |
| D7 | Governed-dataset snapshot fixture and `dataset_version`/entitlement source symbols | data owner | WP-4 integrated cases |

Per SD §14.1 the Widget-data map and Factor shape/fixtures are frozen at revision `1`; changes increment the revision and notify WP-1/WP-4 consumers.

## 7. Appendix — frozen fixture JSON

```json
{
 "fixture_id": "factor_series_parity.v1",
 "source": "services/registry/factor_rule.py:_eval_node_series via parse_factor_expression",
 "inputs": {
  "close": [
   {
    "timestamp": "2026-11-02T05:30:00Z",
    "value": 100.0
   },
   {
    "timestamp": "2026-11-03T05:30:00Z",
    "value": 102.0
   },
   {
    "timestamp": "2026-11-04T05:30:00Z",
    "value": 101.0
   },
   {
    "timestamp": "2026-11-05T05:30:00Z",
    "value": 105.0
   },
   {
    "timestamp": "2026-11-06T05:30:00Z",
    "value": 103.0
   },
   {
    "timestamp": "2026-11-09T05:30:00Z",
    "value": 99.0
   },
   {
    "timestamp": "2026-11-10T05:30:00Z",
    "value": 104.0
   },
   {
    "timestamp": "2026-11-11T05:30:00Z",
    "value": 108.0
   }
  ],
  "input_name": "close",
  "note": "synthetic frozen inputs; unit-level canonical-evaluator parity only, not a governed-dataset claim"
 },
 "cases": {
  "real_ts_mean_3": {
   "expression": {
    "op": "ts_mean",
    "args": [
     {
      "ref": "close"
     },
     {
      "const_param": "w"
     }
    ]
   },
   "parameters": {
    "w": 3
   },
   "expected_points": [
    {
     "timestamp": "2026-11-02T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-03T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-04T05:30:00Z",
     "value": 101.0
    },
    {
     "timestamp": "2026-11-05T05:30:00Z",
     "value": 102.666666666667
    },
    {
     "timestamp": "2026-11-06T05:30:00Z",
     "value": 103.0
    },
    {
     "timestamp": "2026-11-09T05:30:00Z",
     "value": 102.333333333333
    },
    {
     "timestamp": "2026-11-10T05:30:00Z",
     "value": 102.0
    },
    {
     "timestamp": "2026-11-11T05:30:00Z",
     "value": 103.666666666667
    }
   ],
   "warmup_count": 2,
   "evaluate_factor_expression_last": 103.66666666666667
  },
  "warmup_pct_change_1": {
   "expression": {
    "op": "pct_change",
    "args": [
     {
      "ref": "close"
     },
     {
      "const_param": "k"
     }
    ]
   },
   "parameters": {
    "k": 1
   },
   "expected_points": [
    {
     "timestamp": "2026-11-02T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-03T05:30:00Z",
     "value": 0.02
    },
    {
     "timestamp": "2026-11-04T05:30:00Z",
     "value": -0.009803921569
    },
    {
     "timestamp": "2026-11-05T05:30:00Z",
     "value": 0.039603960396
    },
    {
     "timestamp": "2026-11-06T05:30:00Z",
     "value": -0.019047619048
    },
    {
     "timestamp": "2026-11-09T05:30:00Z",
     "value": -0.038834951456
    },
    {
     "timestamp": "2026-11-10T05:30:00Z",
     "value": 0.050505050505
    },
    {
     "timestamp": "2026-11-11T05:30:00Z",
     "value": 0.038461538462
    }
   ],
   "warmup_count": 1,
   "evaluate_factor_expression_last": 0.038461538461538464
  },
  "warmup_ts_zscore_3": {
   "expression": {
    "op": "ts_zscore",
    "args": [
     {
      "ref": "close"
     },
     {
      "const_param": "w"
     }
    ]
   },
   "parameters": {
    "w": 3
   },
   "expected_points": [
    {
     "timestamp": "2026-11-02T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-03T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-04T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-05T05:30:00Z",
     "value": 1.372812945967
    },
    {
     "timestamp": "2026-11-06T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-09T05:30:00Z",
     "value": -1.336306209562
    },
    {
     "timestamp": "2026-11-10T05:30:00Z",
     "value": 0.925820099773
    },
    {
     "timestamp": "2026-11-11T05:30:00Z",
     "value": 1.176964698553
    }
   ],
   "warmup_count": 2,
   "evaluate_factor_expression_last": 1.1769646985527396
  },
  "null_log_nonpositive": {
   "expression": {
    "op": "log",
    "args": [
     {
      "op": "sub",
      "args": [
       {
        "ref": "close"
       },
       {
        "const_param": "floor"
       }
      ]
     }
    ]
   },
   "parameters": {
    "floor": 100
   },
   "expected_points": [
    {
     "timestamp": "2026-11-02T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-03T05:30:00Z",
     "value": 0.69314718056
    },
    {
     "timestamp": "2026-11-04T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-05T05:30:00Z",
     "value": 1.609437912434
    },
    {
     "timestamp": "2026-11-06T05:30:00Z",
     "value": 1.098612288668
    },
    {
     "timestamp": "2026-11-09T05:30:00Z",
     "value": null
    },
    {
     "timestamp": "2026-11-10T05:30:00Z",
     "value": 1.38629436112
    },
    {
     "timestamp": "2026-11-11T05:30:00Z",
     "value": 2.07944154168
    }
   ],
   "warmup_count": 1,
   "evaluate_factor_expression_last": 2.0794415416798357
  },
  "div_zero_denominator_is_zero_not_null": {
   "expression": {
    "op": "div",
    "args": [
     {
      "ref": "close"
     },
     {
      "op": "sub",
      "args": [
       {
        "ref": "close"
       },
       {
        "ref": "close"
       }
      ]
     }
    ]
   },
   "parameters": {},
   "expected_points": [
    {
     "timestamp": "2026-11-02T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-03T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-04T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-05T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-06T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-09T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-10T05:30:00Z",
     "value": 0.0
    },
    {
     "timestamp": "2026-11-11T05:30:00Z",
     "value": 0.0
    }
   ],
   "warmup_count": 0,
   "evaluate_factor_expression_last": 0.0
  }
 }
}
```

## 8. Appendix — guard test (fixture path adjusted by the committing owner)

```python
"""Frozen parity fixture for the Agora Factor-series contract (AGORA-VIZ-SD-DATA-FACTOR-20261207).

Pins the canonical evaluator's per-bar series (NaN warm-up/invalid -> JSON null) so a future
bounded series read path must match ``factor_rule._eval_node_series`` and never coerce null to 0.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services.registry import factor_rule as fr

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/fixtures/factor_series_parity.v1.json"
)
_DOC = json.loads(_FIXTURE.read_text())
_CLOSES = tuple(p["value"] for p in _DOC["inputs"]["close"])


@pytest.mark.parametrize("case_id", sorted(_DOC["cases"]))
def test_series_matches_frozen_fixture(case_id):
    case = _DOC["cases"][case_id]
    parsed = fr.parse_factor_expression(
        case["expression"], allow_cross_sectional=False, allow_literal_constants=False
    )
    series, _ = fr._eval_node_series(parsed, {"close": _CLOSES}, case["parameters"])
    expected = case["expected_points"]
    assert len(series) == len(expected) == len(_CLOSES)
    for value, point in zip(series, expected):
        if point["value"] is None:
            assert not math.isfinite(value)
        else:
            assert value == pytest.approx(point["value"], abs=1e-9)
    warmup = 0
    for point in expected:
        if point["value"] is not None:
            break
        warmup += 1
    assert warmup == case["warmup_count"]
    last = case["evaluate_factor_expression_last"]
    assert fr.evaluate_factor_expression(case["expression"], {"close": _CLOSES}, case["parameters"]) == pytest.approx(last)
```
