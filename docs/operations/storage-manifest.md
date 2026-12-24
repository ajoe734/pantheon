# Storage Manifest

`docs/operations/storage-manifest.json` registers every persistent writer the code names
(RC3 WP3.2, `docs/operations/remediation-plan-20261117.md`). `scripts/check_storage_manifest.py`
discovers the same set from non-test sources and fails when the two disagree. It runs in
`branch-ci.yml` ("Storage manifest check") on every pull request.

## What is discovered

| kind | key |
|---|---|
| `jsonl` | `[A-Za-z0-9_.{}-]+\.jsonl` in `services/**/*.py` |
| `sqlite` | `...\.(sqlite3\|sqlite\|db)` in `services/**/*.py` |
| `sqlite_connect` | each `services/` file calling `sqlite3.connect` |
| `compose_path` | `/data/...(json\|jsonl\|sqlite3\|sqlite\|db)` in `docker-compose.yml` |
| `table` | `CREATE TABLE` targets (`services/**/*.py`, `*.sql`, `scripts/db_migrate.sh`); a templated target is keyed `<file>::<template>` |
| `schema_table` | `schema.table` literals on a line that mentions "table" in `services/**/*.py` |

Excluded: `test_*.py`, `tests/**`, `conftest.py`, `fixtures/**`, `reproduce_*.py`.

## Adding a writer (AGENTS.md "Runtime Budget")

When your change adds a file, table, queue or cache, the check goes red until you add an entry.
The entry must state, with numbers at hosted scale:

- `owner`, `growth_driver`, `growth_per_day`, `cap`, `cleanup`, `readers`;
- `bound_status`:
  - `bounded`: also give `bound_proof` `{file, contains}`; the check verifies the text exists
    in code. Claim it only when the code enforces the cap and the cleanup is actually invoked
    (a `prune()` that nothing calls is not a bound);
  - `unbounded`: give `register_class` and the `task` that will bound it;
  - `unreviewed`: nobody has yet judged the writer; give `register_class` and a `task`.
    This is a debt marker, not a claim.
- `measured` (optional): a size measured on hosted, with its source.

Use `name` for an exact key or `pattern` (a full-match regex) for a templated family. A
discovered name that is only a regex fragment may get a `waivers` entry with a reason. Removing
a writer from code requires removing its entry (the check fails on stale entries).

Run: `python3 scripts/check_storage_manifest.py` and
`python3 -m unittest scripts.test_check_storage_manifest`.

## Daily hosted measurement (RC3 WP3.3)

`.github/workflows/dev-storage-budget.yml` runs daily (03:17 UTC) and on demand. It measures every
manifest entry on hosted dev with `scripts/measure_hosted_storage.py`: file sizes, mtimes and
`wc -l` counts under `/data` of running containers, and `pg_total_relation_size` / `reltuples`
from `pg_class` through `docker exec psql` with `default_transaction_read_only=on`. It never reads
file contents or container environment, takes no environment lease and writes nothing on hosted.

The report (`hosted-storage-report` artifact, one per day, 30 days retention) lists, with the
manifest entry id, owner, register class and task for each finding:

Size of the `hosted-storage-report` entry: since `DEV-CONTAINER-CPU-DAILY-MEASUREMENT-20261205` it also carries one CPU row per running container (`cpu_table`/`container_cpu`, about 200 bytes each, about 60 containers = about 12 KB more per daily report); with 30-day retention that is about 360 KB more in total, removed by GitHub artifact expiry. Nothing is written on hosted. See `docs/deployment/dev-container-memory-budget.md` (CPU measurement).

| finding | severity | meaning |
|---|---|---|
| `exceeded_size` / `exceeded_growth` | red | measured bytes or change per day since the previous run is over the numeric budget in `BUDGETS` |
| `orphan_temp_files` | red | temp-named files (`*.tmp`, `*.part`, `tmp*`) older than 24 hours |
| `unbounded` | warning | an `unbounded` entry is measured but has no numeric budget yet |
| `unknown_state_file` | warning | file under `/data` older than 7 days that no manifest entry covers (grouped by directory) |

Per container memory (limit, `memory.peak`, `memory.events` max and oom_kill, restart count) is also reported with
findings `container_oom_killed` and `container_restarts_grew` (red) and `memory_limit_reached`,
`memory_peak_near_limit`, `memory_limit_missing` (warning); see docs/deployment/dev-container-memory-budget.md.

The run is red only for the red findings. The report also carries filesystem free space,
`docker system df`, and the top containers by memory. When you bound a writer, add its numeric
budget to `BUDGETS` (keyed by manifest name) in the same change.

Run: `python3 -m unittest scripts.test_measure_hosted_storage scripts.test_dev_storage_budget_workflow`.

## Canonical telemetry table retention (`public.telemetry_events`, `TELEMETRY-EVENTS-RETENTION-14D-20261125`)

`services/telemetry/heartbeat_retention.py` (`HeartbeatRetentionJob`, running every 300 s in `services/telemetry/main.py` with `<= 20` batches x `5000` rows per event class per run and a 15 s statement timeout, plus `scripts/telemetry_heartbeat_reclaim.py`) bounds `public.telemetry_events` within the 5 GB / `<= 100 MB/day` `BUDGETS` cap in `scripts/measure_hosted_storage.py`:

| Event class | Retention window | Env var (default) | Safety invariants & preserved rows |
|---|---|---|---|
| `heartbeat` | 3 days | `PANTHEON_TELEMETRY_HEARTBEAT_RAW_RETENTION_DAYS=3` | Summarized per `(runtime_id, hour_bucket)` into `public.telemetry_heartbeat_hourly_summaries` before deletion; never deletes rows above `safe_ingested_seq`. |
| `runtime_state_snapshot` | 3 days | `PANTHEON_TELEMETRY_STATE_SNAPSHOT_RETENTION_DAYS=3` | Keeps newest and oldest snapshot per runtime plus quarter-equity unknown-valuation status rows (`marks_unavailable`, `invalid_ledger`, `invalid_drawdown_series`); never deletes rows above `safe_ingested_seq`. |
| `infrastructure_health` | 7 days | `PANTHEON_TELEMETRY_INFRA_HEALTH_RETENTION_DAYS=7` | Protects any `event_id` referenced by `incident.incident_cases`, `incident.postmortems`, `incidents.json`, or BFF `downstream_health.sqlite3`; never deletes rows above `safe_ingested_seq`. |
| All other non-permanent `public.telemetry_events` rows | 14 days (2026-11-25 operator decision) | `PANTHEON_TELEMETRY_EVENTS_RETENTION_DAYS=14` | Never deletes rows above `safe_ingested_seq`; protects all incident/postmortem-referenced `event_id`s; preserves per-runtime snapshot/valuation anchors (`pnl_snapshot`, `drawdown_snapshot`, `position_snapshot`, `reconciliation_completed`/`reconciliation_failed`, distinct `quarter_equity.v1` valuation observations, binding oldest/newest/lifecycle anchors) and permanent canonical deploy/governance/fill/order/decision/episode rows (`< 15 KB/day` = `< 0.5 MB/month`). |

## Dev restore whole-env host file (`DEV-RESTORE-WHOLE-CONTAINER-ENV-20261212`, `runtime_budgets`)

One private host file, `release-artifacts/restore-env.json` (the manifest entry is
`release-artifacts/restore-env.json` in `storage-manifest.json` `runtime_budgets`; the discovery check does
not list `scripts/`, so this entry is registered by hand). Count: exactly 1 (cap of one file). Size: about
104 KB of raw `Config.Env` on hosted dev (58 containers, 103626 bytes measured 2026-12-10), about 125 KB as the
file, hard cap 512 KiB. Growth per day: 0 (each capture replaces the file whole). Mode 0600 in the owner-private
artifact root; never uploaded, printed or logged. Cleanup: removed by the workflow when the switch ends, only if
the recorded run, attempt and candidate match. Cleanup and publication lock the same directory without a lock file.
Matching cleanup and the next capture sweep interrupted `images/.restore-*` stages and `.restoreenv-tmp-*` files.
Each capture replaces any surviving environment file.
Details: `docs/deployment/dev-exact-artifact-rollback.md` "Whole container env".

## Collector host bundles and packed archives (`COLLECTOR-MARKET-BUNDLE-PACK-20261222`, `runtime_budgets`)

Two entries, registered by hand because the discovery check does not list `deploy/`: the bundles on the collector host
and their `raw.zip` archives. Market and macro bundles are packed after 30 days and kept 730 days, other sources 90
days. The archives alone are about 10 MB a day (about 7 GB). The uncompressed `manifest.json` and `items.jsonl` are
about 134 MB a day, so the two-year total is about 115 GB, **more than the 78 GB disk** (offline estimate). The entry
is therefore `unbounded`: packing postpones the full disk from February 2027 to roughly late summer 2027. Details:
`deploy/collector/README.md` "Packing old market bundles".

## OpenClaw gateway session directories (`OPENCLAW-GATEWAY-SESSION-STORE-CAP-20261223-DEV-3`, `runtime_budgets`)

`/home/node/.openclaw/agents/*/sessions` on the `openclaw-data` volume, registered by hand (the discovery check does
not see the upstream Gateway's writes). `scripts/openclaw-configure-shared-model-pool.sh` sets
`session.maintenance`: `maxDiskBytes` 768 MB, `highWaterBytes` 614 MB, `maxEntries` 500, `pruneAfter` 30 days.

The pinned release has one value for all agents, applied to each sessions directory separately. So every directory has
the same 768 MB cap, sized for the largest one (`structured-extraction`), and there is no smaller cap per family. The
theoretical total for about 20 directories is about 15 GB; the others were 2 to 381 MB on 2026-12-23. Sizes beyond the
2026-12-23 reading are estimates until a hosted reading. Above the cap, archives and files no entry references go first;
live transcripts and `sessions.json` stay unless the live set alone exceeds 614 MB.

The daily report (`scripts/measure_hosted_storage.py`) is red for each agent whose directory exceeds 768 MiB; an
unavailable measurement stays a warning. Every configure/deploy also runs `openclaw sessions cleanup --enforce` on each
agent store while the gateway is stopped (`OPENCLAW-GATEWAY-SESSION-STORE-CAP-20261223-DEV-4`): unreferenced transcripts
and trajectories older than 30 days are removed. A damaged `sessions.json` is not cleaned and fails the step. There is no
schedule: between two deploys such orphans accumulate until the 768 MB budget applies.

## Bounded in-memory runtime caches (0 persistent writers)

| cache | owner | cadence | hosted size & count | growth/day | cap & cleanup |
|---|---|---|---|---|---|
| `_MARKET_FACT_CACHE` (`services/execution/lean_runtime/instrument_candidates.py`) | execution (`RISK-POLICY-BLUEPRINT-LIMITS-ENFORCED-20261124`) | on-demand per expression / pre-order risk evaluation (cached for 300 s TTL per dataset partition mtime and symbol) | <= 256 entries per process (~64 KB max RSS across 3 trading personas; 0 disk bytes) | 0 bytes/day on disk; bounded in RAM | `FACT_CACHE_MAX_ENTRIES = 256`, `FACT_CACHE_TTL_SECONDS = 300.0`; expired entries evicted on every `_fact_cache_get` and oldest LRU entry evicted on `_fact_cache_put` |
| `_ledger_fill_history` (`services/execution/lean_runtime/paper_runtime.py`) | execution (`RISK-POLICY-BLUEPRINT-LIMITS-ENFORCED-20261124`) | on paper fill commit (`_commit_fill` / `_commit_futures_fill`) | <= 256 fill records per algorithm instance (~48 KB max RSS; 0 disk bytes, not persisted in `paper_performance_ledger.v1`) | 0 bytes/day on disk; bounded in RAM | hard cap of 256 records (`self._ledger_fill_history[-256:]` on append) |
| `_pool_risk_account_facts` & `_pool_risk_policy_facts` (`services/telemetry/pool_risk_snapshot.py` in existing `runtime_summaries.json`) | execution / telemetry (`PAPER-POOL-RISK-SNAPSHOT-IDLE-FACTS-20261125`) | carried in existing `runtime_state_snapshot` metadata on state change only (0/hr when unchanged; <= 4/hr MTM cap per runtime, ~3–75 events/day typical across 3 hosted runtimes, <= 288 events/day theoretical 24 h MTM ceiling) | ~332 B added per `runtime_state_snapshot` event (< 2 KB manifest threshold); 1 replaced dict each per runtime in `runtime_summaries.json` (~85 B account facts + ~270 B policy facts = ~355 B/runtime, ~1.07 KB across 3 runtimes; 0 new persistent writers) | 0 bytes/day unbounded growth (replaced in-place, never appended; never-filled backfill bounded by existing `RETENTION_TRADING_DAYS = 400` in `_pool_risk_snapshot_rows`) | replaced in-place on `current[_pool_risk_account_facts]` (<= 4 keys) and `current[_pool_risk_policy_facts]` (<= 9 keys), cleared on binding rollover |
| `_read_failure_log_last_at` (`services/telemetry/ingest_svc.py`, `CanonicalFillHistoryReader`) | telemetry (`TELEMETRY-PAPER-ACCOUNT-HISTORY-READ-FAILURE-DIAGNOSABLE-20261204`) | updated only when `complete_paper_account_history` emits a rate-limited WARNING on the final `except Exception` branch (0 writes while reads succeed; at most 1 write per `(binding_id, error_class)` per 300 s) | <= 256 entries per telemetry process (~62.6 KiB typical / <= 113.6 KiB hard RAM ceiling at 128-char sanitized key pairs, offline measurement; 0 entries while healthy, 4 entries under a single-error outage across 4 hosted paper bindings; 0 disk bytes) | 0 bytes/day on disk; 0 net RAM growth above 256 keys | `_READ_FAILURE_LOG_MAX_KEYS = 256`, `_READ_FAILURE_LOG_INTERVAL_SECONDS = 300.0`; expired keys (`>= 300 s`) pruned on every candidate emission, fails closed on saturation by suppressing untracked keys without evicting unexpired suppression entries until slots expire, released on process restart |

## Rate-limited diagnostic log emitters (existing container stdout/stderr, 0 new persistent writers)

| emitter | owner | cadence | hosted size & count | growth/day | cap & cleanup |
|---|---|---|---|---|---|
| `CanonicalFillHistoryReader._log_durable_history_read_failure` (`services/telemetry/ingest_svc.py`) (no `runtime_summaries.json` write any more) | telemetry (`TELEMETRY-PAPER-ACCOUNT-HISTORY-READ-FAILURE-DIAGNOSABLE-20261204`, `storage-manifest.json` `runtime_budgets`) | on `complete_paper_account_history` final `except Exception` only; 0 lines while reads succeed; <= 1 WARNING per `(binding_id, error_class)` per 300 s (`<= 12`/hr, `<= 288`/day per key) | 4 hosted paper bindings (`rt-ad81501b`, `rt-3252fa75`, `rt-3b65a843` + 1 binding): 0 lines/hr healthy, <= 48 lines/hr (<= 1,152 lines/day) for one persistent error class; offline payload 217–253 B typical (~353 B framed), 369 B all allowlisted attrs (~469 B framed), ~780 B hard ceiling (`_READ_FAILURE_MESSAGE_MAX_CHARS = 300`, token `max_len = 128`); `runtime_summaries.json` adds 0 B (the in-place diagnostic field was retired by `TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215`) | 0 B/day while reads succeed; ~291 KB/day payload (~407 KB/day framed) typical or ~425 KB/day payload (~540 KB/day framed) max-allowlisted in a 24 h 4-binding single-error outage; 0 B/day in `runtime_summaries.json` | in-process emission rate, message length, and 256-key rate-limit dict are bounded in code; `runtime_summaries.json` is no longer written with `positions_unavailable_error_class` or `_paper_account_recovery_error_class` (retired by TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215; the previous release's values are dropped on load). **Container log sink status**: `docker-compose.yml` (`services.telemetry`, lines 1464–1505) declares no Docker `logging:` `max-size`/`max-file` cap and no verified hosted `daemon.json` numeric cap is recorded in repo evidence (prior observation in `COMPAT-RESIDUAL-HOSTED-ACCEPT-20261111/evidence.json` showed `driver=json-file` only); container logs clear on container recreation (`docs/operations/problem-register.md:1047`). Docker log rotation cap is not claimed bounded here (existing RC3 container-runtime hygiene residual). |
