# Agora Data / Factor — 2026-12-09 independent re-verification

## Scope and conclusion

Read-only audit of backend `341f2bc0f49400f1801c65a185bb80eef155e925`, using an isolated Python 3.12 environment. No product source was edited, no hosted data was read, no TaskStore state was changed, and no git commit was created by this auditor. Tracked checkout status is clean. The exact dependency versions, source hashes and run metadata are in `pip-freeze.txt` and `evidence.json`.

The remediation has made substantial, testable progress. The current five relevant repository test files pass **136/136**. Ordinary Data V2 dispatch, historical cutoff handling, row shapes, explicit numerical semantics, per-output PIT/lag, validity reasons, entitlement-before-cache logic, bounded subprocess execution and direct cancellation/termination have meaningful new tests and passed locally. Yesterday's 35 failing probes are **not** carried forward as present failures.

Factor activation is still **partial**, not accepted. Three remaining integration problems have fresh reproductions: (1) the default dataset consumer expects a payload the real Source Ingestion producer does not return, and drops essential query identity on its owner request; (2) the default entitlement callback substitutes global feature-catalogue membership for a principal's current dataset grant/revision; (3) cancellation of the actual Data V2 ASGI request does not reach the adapter's cancellation API, and a cancelled request can compute and populate cache afterward.

The current local audit totals **147 distinct executed cases: 143 pass, 4 unmet-contract failures, 0 errors, 0 skipped**. The 4 failures represent the 3 root-cause groups above (the source owner mismatch has two assertions). These are local verification outcomes, not a completion percentage or hosted acceptance claim.

## Fresh changes inspected

| PR | Merged UTC | Merge SHA | Assessment |
|---|---|---|---|
| [#8645](https://github.com/ajoe734/pantheon/pull/8645) | 2026-12-08 17:10:24 | `e3b71efb4a6c036802bd3214de738270462730ba` | Numerical/PIT changes are real; current targeted tests pass. |
| [#8661](https://github.com/ajoe734/pantheon/pull/8661) | 2026-12-09 01:50:21 | `7497b7c02c8a6f11667ab1cb0d31f7c900b7424c` | Same POST route now supports strict Data V2 and bounded legacy reading. HTTP dispatch/cutoff/shape tests pass. |
| [#8664](https://github.com/ajoe734/pantheon/pull/8664) | 2026-12-09 01:40:35 | `4ec71cb301d7b1a48cf309e76ad43c5cd8ed1fde` | Cache reauthorization and subprocess executor are implemented and tested. HTTP cancellation remains unconnected. |
| [#8673](https://github.com/ajoe734/pantheon/pull/8673) | 2026-12-09 05:30:21 | `2eca60a9a43012318fdb6b38beaf88cc23083835` | The reviewed Factor test change corrects expected envelope status from unavailable to denied, retaining reason assertion; this is consistent with the frozen contract. |
| [#8681](https://github.com/ajoe734/pantheon/pull/8681) | 2026-12-09 09:30:22 | `3abac86dbf34e0b23eef8f2db2e70f74a3daaf30` | Real callback functions are now injected by app_factory. Calling them does not establish a working production data-owner contract. |

## What is fixed locally, and what is still partial

| Area | Fresh evidence | Status / limits |
|---|---|---|
| Ordinary Data V2 | Actual FastAPI TestClient cases for source distinction, wrong registry pin, forbidden source, unsupported query, historical cutoff, filter/limit, score/rank and status/count rows. | **Locally verified.** HTTP route no longer rejects every V2 request. Legacy bodies cannot inject `data_source_id`; V2 failures do not fall back. Stores/principals are local test fixtures. |
| Numerical semantics | Current owner and adapter tests pin v1/v2, preserve legitimate zero values, return null+reason for degenerate arithmetic, distinguish execution identity, join by timestamp, and validate wire serialization. | **Locally verified.** One canonical versioned evaluator; legacy v1 behavior is retained explicitly. |
| Per-output PIT/lag | F8/F9/F15 plus late revision, cutoff, metadata/lag violations, session reset, insufficient-history versus arithmetic-null distinction. | **Locally verified.** These are stronger than the old final-cutoff-only test. |
| Authorization/cache mechanism | Revocation within TTL rechecks before hit and purges cache; legacy provider without standalone check cannot bypass reauthorization; immutable-key, absent cutoff and bounds tests. | **Mechanism verified; default owner incomplete.** Generic callback can correctly revoke, but default callback lacks a grant owner/revision. |
| Process isolation | Current tests actually use distinct OS worker PID, budget/deadline, kill+reap, replacement, queue cleanup, cancellation and fairness. | **Component verified.** Not just an unused executor class. |
| Cold workload | `test_worst_cold_concurrency_and_ordinary_bff_read_isolation` passed for 4 cold calculations, 5,000 displayed bars + 503 warmup inputs, default 2-process executor. | **Local test only.** Ordinary concurrent read is an adapter call, not the whole authenticated HTTP stack. No independent hosted percentile/RSS/aggregate-replica capacity claim. |
| Request context | New service wrapper copies contextvars into provider pool; O09 demonstrates the authorization context survives. | **Fixed locally.** Do not repeat an old missing-context finding. |
| Formal default provider | app_factory supplies callbacks, but actual source-owner response is incompatible; O02/O03 fail. | **Partial / activation blocked.** Fail-closed is good, but unavailable is not usable Factor data. |
| HTTP cancellation | Direct adapter async cancellation passes C01; cancelling the actual ASGI route fails C02. | **Partial / open.** Component cancellation is implemented; route propagation is missing. |

## Remaining findings and reproducible controls

### DF-01 — P0: default Factor data owner contract is not connected end to end

**O01** uses the actual `create_ingest_operations_router` HTTP route and an actual `LatestMarketSnapshot` serializer with a local three-bar snapshot. HTTP is 200; the response contains `schema_version`, `snapshot_id`, `symbol`, `event_time`, `observed_at`, `closes`, `lineage`, `source_ref`, and `market`. **O02** passes that actual route response to the default BFF dataset reader, with a valid governed catalogue dataset `tw_price_daily`; the reader returns `None` because it only accepts `body['factor_dataset']`.

The checked-in owner route never creates that member. No `factor_dataset` producer was found in Source Ingestion or Registry Python source. **O05**, the positive control, supplies a fabricated `factor_dataset` wrapper and is accepted, showing why the added unit test can pass while the real producer/consumer pair remains broken. This control is explicitly synthetic and is not production-data evidence. **O04** confirms bare closes fail closed and are not reconstructed into misleading dated data.

**O03** separately records the owner request made for dataset/start/end/cutoff/warmup/limit input. The default reader sends only:

`/api/source-ingest/snapshots/latest?symbol=2330&frequency=1d&min_closes=504`

It ignores `dataset_ref`, `start`, `end`, `cutoff`, and `warmup_bars`, and clamps a 5,504-bar request to 504 closes. An implicit latest-snapshot lookup is not the requested exact historical governed dataset. Even after adding a wrapper, query selection and dated/PIT metadata must be supplied by the actual owner rather than guessed by the BFF. A 504 cap can be a legitimate declared limit, but it cannot silently stand in for the wider requested window.

Source at the fixed SHA:

- `services/control-plane/bff/core/app_factory.py:1674-1698` — real callbacks are now injected.
- `services/control-plane/bff/core/app_factory.py:2085-2115` — consumer request, omitted arguments and required wrapper.
- `services/source_ingestion/routers/ingest_operations.py:224-299` — actual snapshot HTTP producer.
- `services/source_ingestion/requirement_state.py:796-844` — actual public serialization.
- `services/control-plane/bff/agora/trading_data/factor_series.py:680-705` — adapter sends full bounded query and maps missing dataset to unavailable.
- `services/control-plane/bff/agora/trading_data/test_p0_wiring.py:425-432` — new default-reader unit test fabricates its successful wrapper.

**Required next step:** extend the existing governed owner/provider contract and thin wiring task, supply source/time/lag/calendar/version/entitlement evidence, and prove a real authorized positive query plus historical/denied controls through the default factory. No second evaluator or service is needed.

### DF-02 — P0 acceptance gap: the default entitlement callback has no dataset-grant authority

`make_default_factor_entitlement()` checks only nonempty tenant/user strings and membership in `factor_rule.list_feature_definitions()`. It returns `entitled: true` with `scope: governed_feature_catalogue:v1`; its scope helper hashes only catalogue fields/minimum lags.

**O07** calls this actual default callback for two arbitrary unprovisioned principal pairs against the valid `tw_price_daily` catalogue entry. Both return entitled; both receive the same catalogue scope, without any grant-store/owner read. The final provider hash does also bind tenant/user, so this is **not** a cross-principal hash-collision finding. The missing component is current grant/revocation authority and revision, not identity inclusion in the hash.

**O06** shows unknown catalogue and empty principal are correctly denied. **O08** uses the same governed provider class with a real changing grant callback and verifies immediate denial on revocation. Together these distinguish a sound generic mechanism from an insufficient default source of authorization truth.

This is **not a demonstrated hosted data leak or HTTP authentication bypass**. The HTTP route authenticates independently, the current default dataset path fails closed, and no hosted grant was exercised. It does mean the factory default cannot substantiate the frozen requirement to recheck the principal's active dataset entitlement/revision before cache reuse.

Sources: `core/app_factory.py:2056-2080`; `trading_data/factor_providers.py:71-128`; `trading_data/factor_series.py:562-585`.

**Required next step:** bind the default callback to the existing authoritative principal/dataset grant decision and revision, then repeat granted→revoked within-TTL, denied and owner-outage cases through the formal factory path. If catalogue members are intentionally public to every admitted principal, that policy and revocation model must be explicit and reviewed rather than implied by a catalogue lookup.

### DF-03 — P1: actual HTTP cancellation does not reach bounded execution/cache admission

The route remains a synchronous `def query_trading_data`, calls `query_widget_data_v2` synchronously, then calls the adapter's ordinary `query`. No request cancellation token is propagated. The new `query_async` cancellation API is only exercised by direct tests and has no production route caller in the inspected path.

**C01 control:** cancel `adapter.query_async` while a bounded local dataset callback is waiting. After releasing the callback, there are **0 completed calculations and 0 cache entries**.

**C02 actual route:** submit a valid Data V2 command to the real ASGI app/router/service, cancel the ASGI request task while the same callback waits, then release it. The request task is cancelled and no HTTP response message is emitted, but the backend still completes **1 subprocess calculation**, stores **1 cache entry (1,517 bytes)**, and records **0 executor cancellations**. This contradicts the frozen cancellation/cache rule. The probe uses synthetic local data; it does not claim an observed hosted disconnect incident. Default wall/CPU limits still bound calculation duration; this is not a return to the previous unbounded evaluator.

The production router/service are exercised with local fixture implementations of `extract_identity` and `require_read_role`. This is not a complete app_factory/JWT authentication test or an actual socket-disconnect test; the controlled event is cancellation of the ASGI request task.

Sources: `trading_data/router.py:35-83`; `trading_data/service.py:184-196`; `trading_data/factor_series.py:870-905`. Raw observations are in `http-cancel-observations.json`.

**Required next step:** connect the existing request/adapter cancellation mechanism through the one HTTP/service path, and assert queued/running cancellation plus no late cache publication at that boundary.

## Test integrity review

Reviewed PR-file patches are preserved as `pr_8645_*.patch.txt`, `pr_8664_*.patch.txt`, and `pr_8673_*.patch.txt`.

- #8645 adds explicit v1/v2 and F5–F15 assertions. The two arithmetic-null fixture warmup expectations now become 0, matching the frozen distinction between structural warmup and invalid arithmetic. The point-value assertions remain.
- #8664 replaces coarse PIT rejection tests with per-output null/reason, eligibility and metadata tests and adds actual kill/reap/fairness tests. The inspected replacements do not blanket-skip the previous root causes. The narrower issue is **integration coverage**, not an allegation that all new tests were weakened.
- #8673's Factor test change from `status='unavailable'` to `status='denied'` retains `DATASET_NOT_ENTITLED` and aligns the contract.
- #8681 tests callback identity/callability and an injected wrapper, rather than the real default source-owner pair. Existing `create_agora_router_wires_live_factor_providers_end_to_end` uses injected local fixtures. Its title does not make its provider data production evidence.
- An HTTP `200` or client `.ok()` alone is insufficient: both denied and unavailable typed envelopes can be HTTP 200. Acceptance must inspect status, bounded reason, rows, lineage and exact identity.

## Commands, counts and artifacts

Environment installation: `python3 -m venv /workspace/scratch/cf851ce4a273/audit5_data_venv`; pytest/numeric/common dependencies and the checked-in BFF requirements were installed. See `setup-install.log` and `pip-freeze.txt` for the resulting environment. This is an isolated current dependency resolution, not a claim to reproduce a hosted lockfile.

Repository suite, cwd `audit5_be`:

```sh
/workspace/scratch/cf851ce4a273/audit5_data_venv/bin/python -m pytest \
  services/control-plane/bff/agora/trading_data/test_trading_data.py \
  services/control-plane/bff/agora/trading_data/test_p0_wiring.py \
  services/control-plane/bff/agora/trading_data/test_factor_series.py \
  services/registry/test_factor_rule.py \
  services/registry/tests/test_factor_series_contract_fixture.py \
  -q --junitxml=/workspace/scratch/cf851ce4a273/audit5_evidence/data/baseline.xml
```

Result: **136 pass, 0 fail/error/skip, 18.552s**. Per file: trading_data 6; p0_wiring 26; factor_series 44; factor_rule 27; contract_fixture 33. Raw: `baseline.log`, `baseline.xml`.

Owner probe:

```sh
PYTHONPATH=/workspace/scratch/cf851ce4a273/audit5_be \
/workspace/scratch/cf851ce4a273/audit5_data_venv/bin/python -m pytest \
  /workspace/scratch/cf851ce4a273/audit5_evidence/data/test_owner_contract_probe.py \
  -q --junitxml=/workspace/scratch/cf851ce4a273/audit5_evidence/data/owner-contract.xml
```

Result: **6 pass, 3 fail (O02/O03/O07), 0 errors/skips, 0.840s**. Raw: `owner-contract.log`, `owner-contract.xml`, `owner-contract-observations.json`.

Cancellation probe:

```sh
PYTHONPATH=/workspace/scratch/cf851ce4a273/audit5_be \
/workspace/scratch/cf851ce4a273/audit5_data_venv/bin/python -m pytest \
  /workspace/scratch/cf851ce4a273/audit5_evidence/data/test_http_cancel_probe.py \
  -q --junitxml=/workspace/scratch/cf851ce4a273/audit5_evidence/data/http-cancel.xml
```

Result: **1 pass, 1 fail (C02), 0 errors/skips, 1.128s**. Raw: `http-cancel.log`, `http-cancel.xml`, `http-cancel-observations.json`.

### Harness corrections and limits

An initial owner probe used nonexistent `tw_price_1d` rather than canonical `tw_price_daily`. The initial log/XML/observations are retained with `.initial-invalid-fixture`; those results are excluded. The final run proves catalogue membership before the grant assertion. An initial cancellation positive control referenced an unexported stats key; it was corrected to wait on the provider's explicit exit event. Those initial artifacts are retained with `.initial-harness-key-error` and excluded. No product code or assertions were changed to make the valid probes fail.

A local historical `git diff` attempted a promisor fetch and automatic approval review timed out. Read-only GitHub PR-file patch tools provided the actual patches instead. No permission bypass or hosted operation followed.

No authorized hosted dataset/grant store, actual active default rule ID, network disconnect behavior of a specific deployed ASGI server, release manifest, production hardware profile, multi-process BFF quota configuration or hosted feature acceptance was verified by this child task. Root owns deployment/CI/task-graph conclusions. These are precise limits on the evidence; they do not erase the reproducible source-boundary defects.
