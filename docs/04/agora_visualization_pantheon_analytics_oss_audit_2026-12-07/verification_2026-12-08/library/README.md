# Library / Workspace verification, round 3

Source: `a4a7056ff533d9b5af655055971ddd13cdb5eabd`. Detached checkout: `/workspace/scratch/cf851ce4a273/verify3_library`. Product source status was clean before and after. This is a read-only product audit; added files are isolated scratch acceptance probes.

## Final result

| Suite | Tests | PASS | FAIL | ERROR | SKIP |
|---|---:|---:|---:|---:|---:|
| Existing complete trading_room suite | 148 | 148 | 0 | 0 | 0 |
| Additional HTTP replay acceptance | 6 | 2 | 4 | 0 | 0 |
| Additional real PostgreSQL isolation/CAS acceptance | 4 | 2 | 2 | 0 | 0 |
| Total | 158 | 152 | 6 | 0 | 0 |

These are six failing cases covering three root-cause groups and four distinct scenarios. The four receipt failures are the same two scenarios on each of the in-memory and PostgreSQL backends. No existing product tests fail in the final configured run.

## Environment and limits

Real PostgreSQL 16.2, psycopg 3.3.9, pytest 9.2.0, with PostgreSQL fsync enabled. The server used a fresh scratch cluster, listened only on 127.0.0.1, and shut down successfully in the runner's finally block. FastAPI routes were mounted using the existing repository TestClient helper; identity and clock were test fixtures. No FakeConn, AST-extracted product methods, or monkeypatched product/driver methods are used in these final acceptance probes. This verifies local backend contracts; it is not evidence of hosted deployment, production auth, or scale acceptance.

The original four skipped tests all required TEST_DATABASE_URL. After provisioning PostgreSQL, all four executed and passed, leaving zero final skips. Earlier setup logs are retained but excluded from final counts. See summary.json for exact names.

## Findings and controls

### L1 — P0: same instance can lose acknowledged writes and leak uncommitted state

The production PostgresTradingRoomStore uses the instance-wide `_inside_persisted_call` flag to bypass persistence wrapping (store.py:1037-1041,1057-1060), while hydrated state dictionaries are also shared. The Library RLock (library_store.py:126,178) protects only `_atomic`; it does not cover `_call`, dispatch, or library_read (529-530). The router builds one store/service shared by synchronous route handlers (router.py:88-116; routes/library.py:20-23,74-94).

Deterministic lost-write reproduction: hold an actual `store.library_read(callback)` callback in one thread, execute the mounted create-asset HTTP route in another, then release the reader. The create responds HTTP 201, but subsequent HTTP GET is 404 and a separate psycopg connection confirms the JSONB asset is absent. This failing test's follow-up HTTP GET uses the same app; the independent SQL read is the durable-state oracle. A separate sequential control explicitly creates a fresh store/app and reads the successful asset, and passes.

Deterministic dirty-read reproduction: hold a production library_commit callback after mutating a title, read through actual HTTP, then force that callback to raise. During the overlap, a separate SQL connection sees `original`, while HTTP exposes `uncommitted`. After rollback, actual SQL is unchanged and HTTP again returns `original`. Database rollback itself works; the app has exposed state outside database transaction isolation.

Separate-store concurrency control: two store instances PATCH the same Workspace ETag concurrently; responses are exactly [200,412], as required. The defect is not a failure of PostgreSQL row locking for isolated instances.

Fix direction: use transaction/request-scoped repository/UoW state. Do not merely make the flag thread-local because hydrated dictionaries remain shared. An interim lock must cover dispatch/load/callback/write/commit on both read and write paths. Keep same-instance and separate-instance acceptance cases.

### L2 — P1: Workspace idempotent replay returns later body under the old ETag

First PATCH produces dashboardVersion 2. Another PATCH produces version 3. Repeating the first request's identical key/body/original If-Match returns HTTP 200 with Idempotency-Replayed=true and the original v2 ETag, but data.dashboardVersion is 3. It fails for memory and real PostgreSQL. Immediate retry before any later write passes for both backends.

Source: service.py:625-645 reloads current Workspace while using the old receipt ETag/version; library_service.py:1885-1890 follows the same current-state pattern. Persist an immutable response snapshot or render from the immutable receipt-bound revision so data and ETag stay consistent.

### L3 — P1: Library response above 4 KiB replays mutable current asset

The fixture is valid: a 1,250-character Chinese description plus metadata remains within the 4 KiB metadata limit. The successful response is 4,326 bytes, causing a truncated receipt. After changing its title from `original` to `later edit`, replaying the identical original create request returns HTTP 201, original v1 ETag header, but title `later edit` and v2 ETag in the body. It fails for memory and real PostgreSQL.

Source: library_store.py:258-266 discards the response for a reference; library_service.py:1491-1513 reconstructs from the current asset; routes/library.py:44-52 emits the original ETag. Store immutable response content or a versioned immutable reference for oversized receipts.

## Reproduce

The prepared scratch PostgreSQL binaries and shared venv are used by this command. The runner initializes a fresh cluster, executes all three suites, records evidence, and stops PostgreSQL even when acceptance tests fail.

```bash
/workspace/scratch/cf851ce4a273/verify3_venv/bin/python /workspace/scratch/cf851ce4a273/verify3_evidence/library/run_realpg_verification.py
```

Authoritative output: summary.json, verification-report.json, the three `*_suite` / `*_acceptance` log-and-JUnit pairs, and the two `*_observations.json` files. Probe source is in test_http_replay.py and test_realpg_isolation.py.
