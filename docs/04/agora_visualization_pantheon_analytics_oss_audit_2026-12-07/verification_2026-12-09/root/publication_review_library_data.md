# Publication-copy review: Data/Factor and Library evidence

Date: 2026-12-09, Asia/Taipei. Reviewer task: `dec09_frontend_audit`.

**Review type:** independent cross-scope editorial/evidence review by another agent in the same OpenAI model family. This is **not** canonical cross-family product review, a TaskStore attestation, a merge approval, or hosted acceptance. No product code was changed and no test suite or hosted operation was rerun for this review.

## Outcome

The Data/Factor and Library conclusions are supported by the retained raw observations, final JUnit results, probe source and fixed product source inspected below. The summaries correctly distinguish repaired mechanisms from incomplete production wiring, and real local PostgreSQL/HTTP boundaries from hosted or authenticated end-to-end acceptance. I found no reason to withdraw the four Data unmet-contract failures or the six unique new Library failure cases.

Two editorial changes were requested during review:

1. State explicitly that the Data C02 request-cancellation probe exercises the production router/service with locally injected identity and role functions, not a complete app_factory/JWT flow or a network socket disconnect. The Data summary now contains this clarification; the root report author is carrying it into G4.
2. Present the three Library replay-artifact quota failures directly in report 12, rather than leaving this material new finding only behind a summary link. The updated G5 now includes the three negative controls, HTTP 200 + committed artifact outcome, and the reduced test-cap limitation.

The root report's final FE publication SHA/link is a publication-assembly value, not a test finding. It must be resolved to the actual published evidence head before publication; this review does not certify a placeholder link or any future commit.

## Inputs reviewed

Fixed backend source: `341f2bc0f49400f1801c65a185bb80eef155e925`.

- `data/summary.md`, final baseline/owner/cancellation JUnit files, both final observation JSONs, and both probe sources.
- `library/summary.md`, `summary.json`, all final JUnit files, selected run metadata, ingress/canonical-Vega observations, search SQL/EXPLAIN plans, both full replay response pairs, all three quota snapshots, and `test_audit_probes.py`.
- Product source for Library `_commit` / `_apply_ws`, mutation and byte budget admission, receipt persistence, and the migration failure assertion.
- Report `12_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-09.md`, particularly test accounting and G2/G4/G5. Hosted/CI conclusions are outside this cross-scope review; the root auditor owns their source verification.

No pgdata files, database binaries, dependency environments or caches are publication evidence. Library's explicit publication manifest must be used rather than recursively copying its scratch directory.

## Count and failure integrity

Counts were recomputed from final JUnit `<testcase>` records, not copied from narrative totals.

| Evidence | Actual final count | Interpretation |
|---|---:|---|
| Data `baseline.xml` | 136 pass / 0 fail / 0 error / 0 skip | Five current repository test files |
| Data `owner-contract.xml` | 6 pass / 3 fail | Failures are O02, O03 and O07 |
| Data `http-cancel.xml` | 1 pass / 1 fail | C01 control passes; C02 fails |
| Data distinct total | **147 = 143 pass + 4 fail** | Four assertions represent three root-cause groups; source mismatch/query identity share one owner-integration group |
| Library `trading_room.junit.xml` | 191 pass / 1 fail / 0 skip | 192 current repository tests |
| Library `runtime_status.junit.xml` | 12 pass / 0 fail / 0 skip | Includes the real PostgreSQL migration/status integration case; this does not mean all 12 cases individually use SQL |
| Library existing distinct total | **204 = 203 pass + 1 fail** | No skipped PostgreSQL case was promoted to a pass |
| Library new distinct cases | **9 = 3 pass + 6 fail** | Includes two intentionally observational passes, one entitlement control pass, and six unmet-contract failures |

Library's canonical Vega case appears once in `admission_controls.junit.xml` and again in `canonical_vega_recheck.junit.xml`; it is one unique case and is correctly counted only once. Replay metadata contributes two cases and quota contributes three. The observational ingress and 260k-search tests pass because the observation is reproduced; their pass does not claim the observed missing capability is complete.

Data's initial invalid dataset fixture and initial harness stats-key error are retained separately and excluded from final counts. Yesterday's failing-probe totals are not carried into this audit. I did not find evidence of a product test being modified to manufacture the four current Data failures.

## Data/Factor finding checks

### D1: actual producer/consumer contract mismatch — supported

O01 invokes the actual Source Ingestion router through FastAPI TestClient and the actual `LatestMarketSnapshot.to_public_dict` serializer, with an explicitly local three-point snapshot. It returns HTTP 200 with closes, timestamps/lineage and snapshot identity. O02 uses that actual response with the default dataset reader and records `None`.

O05's positive control succeeds only after injecting the `factor_dataset` wrapper expected by the reader. This is a synthetic control, correctly labeled as such; it does not prove the actual producer supplies a valid governed Factor dataset. O04 confirms bare closes are rejected instead of assigned fabricated dates. O03 independently records the omitted dataset/start/end/cutoff/warmup arguments and the latest-snapshot request containing only symbol/frequency/min_closes.

The supported conclusion is an incompatible owner boundary and dropped query identity. The evidence does not establish a live remote producer invocation, current hosted rule identity, or production data success. The 504 clamp is correctly discussed as a possible declared bound that cannot silently replace the requested window, rather than inherently being unsafe by itself.

### D2: default entitlement authority gap — supported with the existing qualifications

O07 calls the real default entitlement function outside an authorization context for two arbitrary nonempty principal pairs, after confirming `tw_price_daily` is a registered catalogue dataset. Both return catalogue-based entitlement. O06 supplies unknown-dataset/empty-principal denial controls. O08 demonstrates that the generic governed provider reacts correctly to a changing authoritative callback; O09 demonstrates context propagation into the provider pool.

The source and controls support the finding that the default callback does not obtain a current principal/dataset grant revision. They do not demonstrate an HTTP authentication bypass, cross-principal cache-key collision, or hosted disclosure. The summary and report correctly state those limits and preserve the alternative of an explicitly reviewed public-catalogue policy, rather than assuming one.

### D3: request cancellation is not connected to adapter cancellation — supported

C01 cancels the existing async adapter path while a synthetic dataset callback waits; after the callback is released, executor completion and cache entry counts both remain zero. C02 cancels the actual local ASGI request task using the production route/service with the same waiting-data pattern. Final observation records no response messages, one completed process calculation, one 1,517-byte cache entry, and zero executor cancellations.

The probe's injected `extract_identity` and `require_read_role` functions isolate the cancellation boundary. It is not a test of the complete authentication factory, JWT verification, or a deployed server reacting to a socket disconnect. The component's existing deadlines still apply; the result does not mean unbounded execution has returned. These distinctions are now explicit in the Data summary.

## Library finding checks

### L1: PostgreSQL execution and sole existing failure — supported

Run metadata reports PostgreSQL **16.2**, Python 3.12.16, private loopback TCP, `fsync=on`, `synchronous_commit=on`, and cleanup with no surviving recorded postmaster PID. This supports real local PostgreSQL execution; it is not SQLite or a fake SQL adapter. It should not be relabeled as the workers' previously reported PG 16.15/16.16 environment.

The sole failure in the 192-case trading-room suite is exactly the migration ledger comparison at `test_library_normalized_pg.py:49`: the expected list contains only migration 001 while the actual list additionally contains migration 002. It is not a failed SQL migration. Keeping the full migration identity/digest assertion, updated to the true manifest, is the correct proposed repair; deleting verification would not be equivalent.

The local source and passing cases support the repaired request-private transaction behavior and immutable data/ETag receipt handling. They do not show that every Workspace table has been normalized; the summary correctly preserves the remaining JSONB adapter distinction.

### L2: replay data versus full envelope — independently confirmed

I recursively compared each retained `first_body` and `replay_body`, not just the summary flags. For both `library_asset` and `workspace_proposal`, the **only** difference is:

`/meta/snapshot_at: 2026-06-22T10:00:00Z → 2026-06-22T10:00:01Z`.

Both HTTP statuses are 201, both data objects are unchanged, and each pair has an identical ETag. Library asset has `Idempotency-Replayed: true`; Workspace proposal has no replay header. The report correctly separates repaired immutable business data from the outstanding frozen response metadata/header contract. It must not describe this as returning the latest mutable data again.

The fixture controls the clock; this is a deterministic original-envelope test, not a hosted timing incident or a database durability failure.

### L3: reduced-cap quota failures — supported and properly scoped

All three observations show real HTTP 200 and committed SQL effects. For user bytes, the patched cap is 123,624 B against 123,623 B before the operation; usage becomes 200,675 B. For tenant bytes, the cap is 125,164 B against 125,163 B; usage becomes 204,149 B. With the daily payload limit set to its already-used value of 2, apply still commits and the counter remains 2.

In all three cases, immutable artifact count rises from 2 to 3 and artifact bytes from 116,673 to 193,120: a **76,447-byte** new artifact. Installation count rises from zero to one. This verifies persistence beyond merely receiving a successful response.

I checked that the monkeypatched `library_budgets` constants are read dynamically through the same `B.*` module by the production admission methods; this is not an ineffective patch of a disconnected constant. Source confirms `_apply_ws` uses `payload_write=False` and records its receipt without the large-body `admit_payload_bytes` check present in `_commit`. `save_receipt` enforces receipt count and per-artifact bounds, which is a different protection.

The valid conclusion is that this Library install-apply writer misses the shared retained-byte/daily-payload boundary. The evidence does not establish actual exhaustion of 32 MiB/64 GiB, an unlimited writer, or equivalent behavior of every other Workspace-only writer. The summaries correctly limit the reproduced path and describe the smaller in-process caps.

### L4: 260,000-row SQL plan — supported; not a capacity certification or latency incident

The evidence records 260,000 narrow synthetic metadata rows, total table-plus-index size **136,855,552 bytes**, page size 20, filtered total 52, and a next cursor. The first repository search takes **218.38362 ms**. The captured SQL is the production repository query, not an independent approximation.

Both retained EXPLAIN plans scan the main `library_search_index` relation sequentially and remove **259,948** rows. Count/page execution times are approximately **113.799 / 107.448 ms**; the page plan additionally sorts and limits. There are auxiliary index subplans, so the accurate statement is that the main search relation is scanned, not that the entire SQL contains no index node at all.

`strpos(extra->>'search_text', token)` does not use the existing full-text search-vector GIN index. Bounded response size and removal of Python-wide hydration are real progress; they do not bound the SQL work by page size. The summary correctly avoids declaring an unspecified SLO breached or extrapolating a single tenant/reader, warm-plan, narrow-row result into 64 GiB, concurrent, hosted p95, recovery or retention acceptance. Any proposed indexed replacement must preserve the intended substring/full-text semantics.

### L5: canonical admission and entitlement controls — supported

The new metadata ingress observation includes a real current Workspace widget accepted with HTTP 201, then single added metadata fields rejected with HTTP 422 `unsupported fields`. The canonical Vega case uses the maintained WidgetSpec 2.1 / ChartSpec 2.0 / Registry v2 fixture, not a version 2.2 payload that the old dispatcher is expected to reject. The valid pin control succeeds, a checksum mismatch fails, and the `vega: latest` mutation unexpectedly still validates. The same case's rerun is correctly deduplicated.

The Library entitlement control uses the production provider function and real PostgreSQL/HTTP path, but locally injected verified-identity claims and role gates. It proves the source gate responds to absent/restored/revoked claims at preview/apply boundaries, not that a hosted identity issuer provisions those claims. The summary/report explicitly preserve this limitation.

### L6: fault/restart/restore wording — appropriately limited

The summary distinguishes injected exceptions and a fresh store/client in the same Python process from SIGKILL, power loss or an OS process restart. It also distinguishes a pre-cutover snapshot or reverse plan from a successful pg_dump/pg_restore drill with stated RPO. These qualifications should remain in the published evidence; the passing test names alone do not support the stronger claims.

## Frontend diagnostic correction made during this review

The original FE Vitest log contains both `No test files found` and the missing-Chromium globalSetup error. The filter names an actual `revocationPolling.test.ts` file; it is not an established `.tsx` typo. Frontend `summary.md` and `commands.md` now retain both diagnostics and state that this attempt executed zero tests and is excluded from all counts. The subsequent isolated-config 263-case baseline and 16-case audit run are unchanged. The FE artifact index has been refreshed after this text-only change.

## Selected reviewed input SHA-256 values

These identify the read snapshots of key evidence, not a canonical review proof or a future publication commit.

| Input | SHA-256 |
|---|---|
| `data/summary.md` | `0d768541dd82accba11ea9bc29f23bb5b9670185619355a4dc1779b84c932bf4` |
| `data/baseline.xml` | `7ad6eb6c421d60814a145d339c2da770d5799a21a4be0e13abf717dba1b771fd` |
| `data/owner-contract.xml` | `5a75c080d82226b2246c338c8f0721fd0594c8d1a7d15bf9d2c431fc11dda870` |
| `data/http-cancel.xml` | `a11ce7de8f6f6d19e9f23bfd504a657f5c6dff39fbf476800be249365bde86e1` |
| `library/summary.md` | `25d8dc3e72e269c78d8511649c992a632c92e232578519ada8e7384ae52ca00b` |
| `library/trading_room.junit.xml` | `3e44f48a3b51a3ce87fcbb4daa310c10ae8c347976196acb44ca59d0c47bd62f` |
| `library/runtime_status.junit.xml` | `fa8f4caa4a139ffb5010e933e02188ed3b7391e4198a652a107f4e3cdf7a41c6` |
| `library/search_260k_plan.json` | `d08c1d67189011a4e1e4832fba01fc3bd13ea186809f267523ab52fb032b07e1` |
| `library/replay_quota.junit.xml` | `b062c42272d47f5a999a11c1fc59f4bfcf4a48f5681bbcf9c72e1ba69fb1672e` |
| `library/replay_metadata.junit.xml` | `fa832b4846019117141ccba39ce2825e59c1da1de33c27d85617219e83d50685` |
