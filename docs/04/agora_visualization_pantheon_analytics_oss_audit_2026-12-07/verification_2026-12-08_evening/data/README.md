# Latest Data / Factor implementation verification

Source: Pantheon `3c188663bc0b45a84a9c0f8ac6b69662e07a74ce`, frozen from the 2026-12-08 21:23 Asia/Taipei GitHub readback. Product working tree remained clean. This is a local read-only product audit, not a hosted acceptance claim.

## Actual results

| Suite | Cases | Pass | Fail | Error | Skip |
|---|---:|---:|---:|---:|---:|
| Existing trading-data / Factor / Registry / feature-catalogue / contract tests | 177 | 177 | 0 | 0 | 0 |
| Previous ordinary-data HTTP acceptance cases rerun on the new source | 18 | 11 | 7 | 0 | 0 |
| Current-API Factor HTTP/module acceptance and positive controls | 19 | 11 | 8 | 0 | 0 |
| Total | 214 | 199 | 15 | 0 | 0 |

Exact command arrays, versions, failures and file hashes are in `summary.json`, `environment.txt`, and the three final JUnit/log pairs. The first existing-suite attempt had three setup failures caused by incomplete sparse materialization and a missing collector import path. Materializing `docs/contracts` and `deploy/collector`, then setting `PYTHONPATH` to the latter, produced the final 177/177 pass. Initial setup outputs are explicitly excluded from product failures.

The ordinary HTTP test is the previous published probe with only ROOT/OUT relocation. Its eight old Factor cases were deselected because their old synthetic provider fixture lacks the newly required `available_at`; the 19 new cases exercise the current provider contract with explicit metadata. Do not count deselected or setup cases as independent new results.

## Confirmed improvements

### Current adapter inventory (not hosted coverage)

`adapter_inventory.json` records the latest Registry's **43 entries**, the service's **8 registered adapters**, and **5 matching widget_type names**. Four of those matched types have default store wiring: signal_decision_queue -> trading-room events; candidate_funnel / candidate_ranking_table -> research candidate pools; evidence_trace -> scoped research plans. The fifth, factor_series, has injectable provider interfaces but no production app_factory provider wiring. The other three adapters (strategy_performance, account_positions, risk_metrics) have no corresponding current Registry entry and default to data_provider=None. There are 38 Registry types without a same-name adapter on this trading-data dispatch path.

These counts describe source registration/binding only. They are not a measurement that four widgets return authorized hosted data, nor proof that all 38 unmatched types have no separate supported path. No all-43-widget authorized hosted journey was executed. The 4/42 inventory from the earlier report must not be repeated as current coverage.

PR #8605 makes real changes: timestamp reindexing produces `[11,null,33,44]` for a missing interior bar; ambiguous unequal arrays fail closed; `None` inputs no longer cause the old `float(None)` crash; division by zero or 1e-15 produces null; legitimate zeros remain zero; missing `available_at` is rejected; cold request rate and weighted cost guards reject their positive-control workloads. All those behaviors were exercised through actual modules and the HTTP route.

These tests keep the original auth/scope policy functions, explicitly enabling the repository's test stub-token mode. Ordinary source cases use actual in-memory domain owners. Factor fixtures are injected at the missing production rule/dataset-provider port; they are not a real licensed dataset, calendar or hosted provider.

## Remaining blockers and their evidence

### D1 — P0 source/query contract is still absent

`models.py:47-54` still accepts tenant/user, widget_type, cutoff and an open params bag. `router.py:38-69` still binds that legacy model; `adapters.py:757` dispatches on widget type. Both exact v2 requests for `agora.candidate.members` and `agora.candidate.score_components` return HTTP 422, including extra-forbidden errors for request_version/data_source_id/query/registry pins. This is an unimplemented v2.3 requirement, not evidence that a previously working V2 endpoint regressed.

Owner: existing source/query contract producer and BE/FE thin wiring tasks. Extend the same route and migrate callers; no new endpoint or second source dispatcher is needed.

### D2 — P0 historical cutoff is still misrepresented

`adapters.py:498-569`, `587-653` read the first scoped candidate pool without applying the request cutoff. `671-736` collects research evidence without its historical cutoff. The real HTTP test asks for 2026-12-02 and receives the 2026-12-08 pool/evidence with status ok and lineage.point_in_time set to the requested 12-02. Tenant/user isolation passes, so this is not a scope-fixture mistake.

The same adapters remain byte-identical to the previous a4a7056 audit baseline. Candidate `limit:1` returns two rows, unsupported lifecycle filters are ignored, and ranking rows omit the Registry-required ranking/score fields even though the score owner contains them. These are five ordinary-data failing assertions, plus the two V2-request failures above.

Owner: existing BE-DATA-SECURITY-WIRING / source projection chain. Pass cutoff, typed filters and limits through the actual owner; return a controlled unavailable state when historical reads or an approved projection cannot be served.

### F1 — P0 before activation: delayed availability still leaks backwards

`factor_series.py:220-233` validates available_at against final cutoff and the next timestamp, then `248-250` evaluates the whole array without per-output PIT resolution. With available_at for bars 1/2/3 equal to bars 2/3/4, the actual HTTP response is ok and returns their numeric values on bars 1/2/3. The original decision-time policy in Freeze §4.3 requires availability no later than each output decision time.

The extra lag-metadata test also returns an early value when a two-day lag is supplied, but its field layout is not an implemented typed provider contract; classify this as confirmation of the missing governed lag boundary, not an independently promised old wire field. No per-feature FeatureDefinition, calendar or PIT-policy identity is resolved. The renamed fixture `factor_series_governed_parity.v1.json` only contains synthetic bars and same-timestamp availability; it is not production governed-dataset evidence.

Owner: existing P0-FACTOR-HARDENING semantic/provider work. Reuse the canonical PIT authority per output bar, including later eligibility of historical observations; do not replace it with a next-bar tolerance filter.

### F2 — P0 before activation: the new cache bypasses revoked entitlement

`factor_series.py:155-173` returns cache entries before calling the governed dataset provider. The test reads successfully, revokes the same user's entitlement, and repeats the identical request within TTL: the response remains ok and the entitlement callback is not invoked again. Advancing the injected monotonic clock beyond 15 seconds makes the same request return DATASET_NOT_ENTITLED. This positive control isolates the failure to cache lookup order.

The provider itself correctly denies the initial unauthorized request. This new behavior is a reproducible activation blocker introduced by caching, not a claim of a currently deployed leak: production Factor providers remain unwired.

Owner: existing Factor cache/entitlement boundary. Revalidate current authorization before serving cached results and include immutable dataset/evaluator/policy/entitlement identity as required by the frozen contract.

### F3 — P1 / activation blocker: numerical and identity contracts remain partial

`factor_rule.py:1593-1599` uses a context flag for the new chart behavior while legacy scalar evaluation retains zero, but there is no explicit evaluator_semantics_version in the request/result/cache identity. The same AST digest produces legacy scalar 0 and chart null; the test records both. No second evaluator was added, which is the correct ownership direction, but unversioned caller-specific semantics do not satisfy the frozen contract.

Constant-series ts_corr (`factor_rule.py:1905-1914`) and ts_rsquare (`1630-1648`) still return `[null,0,0,0]`, despite being undefined. Arithmetic-only nulls are reported as warmup_count=4 instead of 0; pct_change `[0,1,2,4]` has correct values `[null,null,1,1]` but warmup_count=2 instead of 1. `factor_series.py:258-262,292-294` counts all leading nulls and emits no validity_reason. These are target-contract failures even though the prior division/nullable bugs were fixed.

Owner: existing canonical Factor semantic owner. Finish the versioned operator/reason matrix and generated result contract, preserving valid zeros and old explicitly pinned research/paper behavior.

### F4 — P0 before activation: execution boundary and real providers still missing

The same synchronous HTTP -> TradingDataService -> FactorSeriesWidgetAdapter -> pure-Python evaluator path remains. The added rolling-cost sum, 30 requests/minute/principal and 256-entry/15-second cache are real improvements. They do not implement the frozen process capacity, memory/byte budgets, aggregate tenant fairness, queue/provider deadlines, running cancellation, termination/replacement or cold-workload evidence. No hosted DoS or latency measurement is claimed by this source inspection.

`agora/router.py:174-176,480-486` offers injectable provider hooks, but the production factory `core/app_factory.py:1654-1681` supplies none of them. The new integration test explicitly injects synthetic callbacks. Thus a registered Factor widget and passing injection test still do not establish a real source path. Provider activation must remain unavailable pending the missing semantic/resource work.

## Reproduction discipline

Use a fresh checkout at the pinned SHA and a separate Python 3.12 venv; dependency versions and install logs are recorded. Copy probes into a new execution/output directory and update ROOT/OUT there. They write observations on import and must not be run in the immutable historical evidence directory. The tests deliberately retain desired-contract failures, with no xfail or product patch.

No TaskStore, deployment, external account, order or production database was touched. These findings attach to existing Data/Factor work chains; they do not authorize a second evaluator, data service or scheduler.
