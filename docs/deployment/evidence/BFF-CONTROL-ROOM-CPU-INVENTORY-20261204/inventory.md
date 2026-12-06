# Control-Room BFF CPU Inventory (`BFF-CONTROL-ROOM-CPU-INVENTORY-20261204`)

- **Register class**: RC3 WP3.4 (cockpit row)
- **Scope**: Measurement and inventory only — **0 production files changed**, **0 candidate fixes implemented**, **no VM/SSH access**.
- **Hosted baseline reference**: Root `47274656383` (BFF `0f3c8acc0`, FE `026a5f390`, 2026-12-04 08:00–08:17Z): 6 concurrent reads median **3.14 s** BFF CPU (~2.93 s net of idle) vs 3.0 s cockpit budget; 7/10 rounds hit `read_timeout` (`persona_readiness` in 6/10); median slowest read 3,342 ms (often `shell-summary`).
- **Machine-readable evidence (bounded summary)**: `docs/deployment/evidence/BFF-CONTROL-ROOM-CPU-INVENTORY-20261204/evidence.json`
- **Full uncompacted raw profiler dump**: git ancestor `b9e9ee992862` (`sha256:fe8c0921a1409a61...`, `146,429` B; retrieve via `git show b9e9ee992862b674401d3e24ad23732b4a019dcd:docs/deployment/evidence/BFF-CONTROL-ROOM-CPU-INVENTORY-20261204/evidence.json`).
- **Repro command (opt-in only, zero CI wall-clock bounds)**:
  `CONTROL_ROOM_CPU_INVENTORY_OUTPUT=/tmp/inventory.json ./.venv-pantheon/bin/python3 -m pytest -q services/control-plane/bff/tests/test_control_room_cpu_inventory.py`

---

## 1. Bottom Line: Can One Control-Room Load Fit Under 1.5 s BFF CPU?

**Unproven from the local loopback fixture alone** on single-process `uvicorn` with unchanged 3.0 s / 1.0 s read budgets:

- **What the calibrated loopback fixture actually measures (paired retained-output counterfactuals; authoritative in-round computation with zero baseline answer reuse; semantic equality asserted on all 5/5 paired rounds normalizing only 6 documented wall-clock timestamp keys)**:
  - **Pure BFF internal fixes alone** (`CAND-2 + CAND-3 + CAND-4`, zero FE/response-schema changes, all 6 routes semantically identical on 5/5 rounds): **`0.4284 s -> 0.2202 s`** (**`-0.2097 s` / `-48.95%`**), cutting owner HTTP calls `72 -> 30`.
  - **Pairing BFF internal fixes with slimming unrendered control-room work** (`CAND-1..5`, all 6 routes run with every rendered output computed authoritatively in-round and semantically verified on 5/5 rounds): **`0.4181 s -> 0.1700 s`** (**`-0.2481 s` / `-59.35%`**), cutting owner HTTP calls `72 -> 22` and payload bytes `173.3 KB -> 49.7 KB`.
  - **Optimistic route-omission upper bound** (separately measured by omitting `/quarterly-ranking`, `/shell-summary`, and `/data-sources/summary` completely; retained-output costs unmeasured): **`-76.58%`** (`0.4178 s -> 0.1053 s`). This upper bound is **not** treated as actual candidate savings.
- **Why fixture percentages do NOT establish hosted `< 1.5 s`**: Calibrated concurrent CPU is **`0.129x`** of hosted 3.14 s and **6/6 solo routes remain >30% below hosted CPU**. Linearly scaling a fixture percentage onto hosted 3.14 s is invalid because hosted CPU includes large non-fixture components: VM CPU load 7–20 on 12 vCPU (owned by the separate RC3 hosted-CPU row), real Docker-bridge TCP + `psycopg` + RS256/JWKS overhead, and unobserved historical row depth in `shell-summary`'s 4 unbounded job lists (`0.50 s` hosted vs `0.0287 s` fixture). Fitting under **1.5 s** on hosted dev is plausible only if both BFF internal and unrendered-work reductions land **and** hosted VM contention is controlled, and must be verified by post-implementation hosted measurement.

---

## 2. Calibration Against Hosted (`0f3c8acc0`)

The loopback fixture in `test_cockpit_hosted_scale_routes.py` was extended (not duplicated) with real `PostgresPersonaProvisioningStore.list_for_directory()` over 170 rows (~10.3 MB raw), 178 personas, 3 active runtimes with 13.4 KB positions (`mark_lineage` + 213-day `mark_calendar_evidence`), 30-gap `temporal_observation_coverage`, `trade_journey_projection` (158,105 journeys / 1,074,997 stages), 35 data sources, 8 open incidents, 4 pending meetings, and all 5 `shell-summary` job sources.

| Route | Hosted Net CPU | Calibrated Fixture CPU | CPU Ratio | Within 30%? | Hosted Bytes | Fixture Bytes | Byte Match |
|---|---:|---:|---:|:---:|---:|---:|---:|
| `/bff/management/cockpit` | 0.99 s | 0.1288 s | 0.130x | No | 124,212 B | 117,699 B | 94.8% |
| `/bff/management/portfolio-book` | 0.49 s | 0.0618 s | 0.126x | No | 8,112 B | 7,448 B | 91.8% |
| `/bff/management/quarterly-ranking` | 0.54 s | 0.1661 s | 0.308x | No | 39,757 B | 34,805 B | 87.5% |
| `/bff/management/quarterly-ranking/formula` | 0.04 s | 0.0065 s | 0.163x | No | 6,225 B | 6,225 B | 100.0% |
| `/bff/management/shell-summary` | 0.50 s | 0.0287 s | 0.057x | No | 1,380 B | 1,278 B | 92.6% |
| `/bff/management/data-sources/summary?page_size=200` | 0.11 s | 0.0559 s | 0.509x | No | 7,572 B | 5,803 B | 76.6% |
| **6 reads concurrent** | **3.14 s** (~2.93 s net) | **0.4066 s** (base 0.3211 s, +26.6%) | **0.129x** | **No** | **187,258 B** | **173,258 B** | **92.5%** |

**Why 6/6 solo routes and concurrent 6-read stay >30% below hosted (0/6 solo within 30%; no synthetic CPU burn fabricated):**
1. **Host VM contention (5x–12.5x multiplier)**: Even the zero-owner-call, byte-identical `/quarterly-ranking/formula` takes `0.0032 s` on local uvicorn vs `0.04 s` median on hosted dev at load 6.5 and `0.09 s` at load 16.8 (load 7–20 on 12 vCPU, ~55 containers, ~93 BFF threads on one GIL).
2. **Real Docker-bridge TCP + `psycopg` wire + RS256/JWKS**: non-pooled `urllib` sockets and real Postgres wire reads across ~76 owner calls per load.
3. **Unobserved hosted row depth in `shell-summary`**: `shell-summary` queries unfiltered `/api/governance/approvals`, unfiltered `/api/evolution/proposals`, and **4 unbounded job-history lists** (`research-orchestrator/runs`, `research-worker-gateway/jobs`, `training/preview-jobs`, `policy-learning/jobs`) whose hosted row counts cannot be inspected without forbidden VM/SSH access.

**What earlier round tests did not cover**: `test_cockpit_fanout_cpu.py` used the legacy 9-route set (missing `shell-summary` and `data-sources/summary`), a shallow `DirectoryLedger`, and toy telemetry without 13.4 KB positions or trade journeys; `test_cockpit_idle_and_routes_cpu.py` used 5 routes (missing `shell-summary`) without category/section/owner-read/FE-rendered attribution; `test_cockpit_hosted_scale_routes.py` lacked calibrated position lineage, 30-gap quarterly coverage, trade journeys, Postgres provisioning store, and `shell-summary` job sources.

---

## 3. Where BFF CPU Goes (6 Concurrent Reads)

Profiler: `threading.setprofile_all_threads` + `time.thread_time()` + ASGI `ContextVar` route/section + worker-pool propagation + C-call attribution (`_json`, `_socket`, `_ssl`). Overhead: **25.78x** (`+2477.9%`; deadlines raised *only* during the instrumented pass so all 9 cockpit sections + meetings/research completed with 0 `read_timeout`; unprofiled and counterfactual passes keep all production read budgets unchanged; scaled proportionally to unprofiled median **0.4066 s**).

### By Category

| Category | Share | Scaled CPU (s) | Primary Drivers |
|---|---:|---:|---|
| `per_persona_overlay` | **53.84%** | 0.2189 | `copy.deepcopy` & `_directory_size` in `list_for_directory`, `_snapshot_size`, `DomainTelemetryPort._copy_json_value`, `_deep_copy` |
| `projection` | **14.64%** | 0.0595 | `derive_incident_summary_fields`, `project_job`, `project_evolution_decision`, `pm12` quarterly/portfolio projection |
| `model_validation` | **10.38%** | 0.0422 | `typing.__subclasscheck__` / `__instancecheck__`, `dataclasses._asdict_inner` |
| `framework_overhead` | **6.95%** | 0.0283 | FastAPI linear scan across ~406 routes, `auth/policy.py`, middleware, thread-pool dispatch |
| `owner_read_transport` | **11.19%** | 0.0455 | 72 HTTP calls (35 N+1 `data-sources` + duplicate `shell-summary`/cockpit reads) + 4 Postgres reads |
| `response_decoding` | **2.69%** | 0.0110 | `json.loads` / `raw_decode` / `_directory_record` |
| `json_encoding` | **0.30%** | 0.0012 | `json.dumps` — response serialization itself is negligible |

### By Route & Cockpit Section (top-10 functions per route & section in `evidence.json`)

- **Per route** (`quarterly-ranking` is the only control-room route invoking `_list_persona_records` -> `PostgresPersonaProvisioningStore.list_for_directory`):
  - `/bff/management/quarterly-ranking`: **50.07%** (0.2036 s)
  - `/bff/management/cockpit`: **28.13%** (0.1144 s)
  - `/bff/management/data-sources/summary?page_size=200`: **8.63%** (0.0351 s)
  - `/bff/management/portfolio-book`: **8.52%** (0.0347 s)
  - `/bff/management/shell-summary`: **3.81%** (0.0155 s; **0.50 s solo on hosted**)
  - `/bff/management/quarterly-ranking/formula`: **0.84%** (0.0034 s)
- **Per cockpit section**: `cockpit_orchestration` 6.24% (0.0254 s) | `trading_pulse` 4.10% (0.0167 s) | `runtime_health` 11.61% (0.0472 s) | `human_inbox` 2.73% (0.0111 s) + `persona_readiness` 0.44% (0.0018 s) | `attention` 2.16% (0.0088 s) | `alerts` 0.45% (0.0018 s) | `today` 0.21% (0.0009 s) | `anomalies` 0.18% (0.0007 s) | `operator_home` 0.00% (0.00001 s).

---

## 4. Duplicate Owner Reads in One Cold Page Load (76 Recorded, 0 Unknown)

Shared `cockpit_snapshots` (`core/owner_reads.py`) deduplicates `personas`, `bindings`, `capital_pools`, `runtime_bindings`, `sessions`, and `persona_provisioning` (1x each) across `cockpit`, `portfolio-book`, and `quarterly-ranking`. **Reads repeating >1x per cold page load:**

| Owner Endpoint | Calls | Bytes | Routes / Sections | Why Not Deduplicated |
|---|---:|---:|---|---|
| `/api/source-ingest/management/sources/{id}` | **35x** | 244 KB | `data-sources/summary` | N+1 per-source `get_source()` loop (`console_gap/datasources.py:1005`) |
| `/api/governance/approvals` | **4x** | 324.0 KB | `cockpit, shell-summary` (`human_inbox`, `runtime_health`) | Not in reusable allowlist; `shell-summary` outside `_COCKPIT_READ_PATHS`; **bug**: `build_shell_summary_counts` calls `dataset_source()` (filtered GET) AND `list_approval_queue_items()` (unfiltered GET) back-to-back |
| `/api/evolution/proposals` | **3x** | 144.7 KB | `cockpit, shell-summary` (`human_inbox`, `runtime_health`) | Request-scoped only or direct HTTP client without cockpit_snapshots reuse |
| `/api/source-ingest/evidence/items` | **3x** | 0.5 KB | `quarterly-ranking` | Read multiple times inside quarterly-ranking with distinct query parameters (not shared via cockpit_snapshots) |
| `postgres://trade_journey_projection.journeys` | **3x** | 5.7 KB | `cockpit` (`trading_pulse`) | Called 3x per cold trading_pulse (once per active runtime); shared only via @read_model_snapshot on _get_trading_pulse_sources |
| `/api/deployment/plans` | **2x** | 85.6 KB | `cockpit, shell-summary` (`runtime_health`) | cached_owner_call -> reusable_read_snapshot (cockpit_snapshots) for routes in _COCKPIT_READ_PATHS; shell-summary is NOT in _COCKPIT_READ_PATHS |
| `/api/incidents` | **2x** | 961.1 KB | `cockpit, shell-summary` (`alerts`) | Deduped within cockpit via cached_owner_call, but not in reusable allowlist and shell-summary is outside _COCKPIT_READ_PATHS |

---

## 5. Payload Bytes: 92% Unrendered by `execute-plans@026a5f390`

Audited against `ajoe734/execute-plans@026a5f390453147c5df348cb3c2f795c525d0715` (`OneRingCockpitPage` in `src/management/pages/oversight/_core.tsx`, 7 card components, and `TopBar.tsx`):

- **Total across 6 routes**: **173.3 KB** calibrated (**187.3 KB** hosted) -> **~13.8 KB (8.0%) rendered**, **~159.5 KB (92.0%) unrendered**.
- **`/bff/management/cockpit` (117.7 KB fixture / 124.2 KB hosted -> 90.8% unrendered)**: renders `system_health`, 9 fields of `trading_pulse.rankings[]`, `today.items[]`, 9 fields of `attention.items[]`, and `meta.surfaces`. Unrendered: `trading_pulse.runtime_rows` (69.7 KB fixture / 75.3 KB hosted — each 13.4 KB position serialized twice), `attention.{active_items,stale_items}` (7.3 KB verbatim duplicates), `human_inbox` (5.1 KB), `runtime_health` (2.6 KB, adapter `isObject` check only), `alerts` (2.3 KB), `anomalies` (2.1 KB), `operator_home` (2.1 KB, adapter `Array.isArray` check only), and `rankings[].performance_context` + `summary`/`cards` (~13.2 KB).
- **`/bff/management/quarterly-ranking` (34.8 KB fixture / 39.8 KB hosted -> 98.9% unrendered)**: `QuarterlyRankingCountdown.tsx` reads only `items[].{quarter, eligible/eligibility}` to count **2 integers** (`eligiblePersonas`, `disqualifiedPersonas`); discards 18.6 KB of `metrics` (`temporal_observation_coverage` 4.4 KB/item), `formula`, `links`, `components`.
- **`/bff/management/quarterly-ranking/formula` (6.2 KB -> 99.2% unrendered)**: reads only `formula_version` (27 B).
- **`/bff/management/portfolio-book` (7.4 KB fixture / 8.1 KB hosted -> 93.3% unrendered)**: `TotalCapitalSnapshot.tsx` + `adaptTradingCapital` render 8 capital scalars/metadata (`totalNav`, `totalCash`, `grossExposure`, `pnlToday`, `total_pnl`, `currency`, `as_of`, `unavailable_reasons`) + `persona_breakdown[]` (`persona_id`, `persona_name`, `nav`, `cash`, `gross_exposure`, `pnl`, `pnl_today`); discards `items[]` (3.2 KB) and `summary` (1.1 KB).

---

## 6. Ranked Candidate Fixes (Operator Decision Menu — None Implemented Here)

All primary candidate rows below report **exact interleaved paired retained-output counterfactual deltas** ordered by measured CPU removed per page load (`after - before`; authoritative in-round computation with zero baseline answer reuse; semantic equality asserted on **every** paired round 5/5 normalizing only 6 documented wall-clock timestamp keys). Optimistic route-omission upper bounds (retained-output costs unmeasured) are listed separately below the table.

| Rank | ID | Candidate Change | Paired Retained-Output Fixture CPU Change (`after - before`) | Hosted Solo CPU at Stake (Unproven Until Measured on Hosted) | Touched Files | Contract / Risk |
|---:|---|---|---:|---|---|---|
| **1** | `CAND-2` | Eliminate _snapshot_size graph walks and port/provisioning deep copies on read-only snapshots | **-0.1354 s (-32.17%)** | Cross-cutting across cockpit (0.99 s), portfolio-book (0.49 s), quarterly-ranking (0.54 s); exact hosted reduction requires post-implementation measurement. | `bff/core/owner_reads.py`, `bff/ports/lifecycle_telemetry_governance.py`, `bff/ports/persona_capital_runtime.py` (+2) | Zero external API, response-schema, or frontend change; preserves snapshot memory caps and mutation safety (6/6 routes semantically identical on 5/5 rounds). (Low) |
| **2** | `CAND-1` | Slim control-room quarterly countdown (derive trading-scope membership, quarter, and full eligibility from shared snapshots without 170-row provisioning scan or 3x evidence_items fetches) | **-0.1234 s (-29.05%)** | 0.58 s combined solo (quarterly-ranking 0.54 s + formula 0.04 s); exact hosted reduction requires post-implementation measurement. | `bff/personas/routes/ranking.py`, `bff/personas/service.py`, `bff/pm12/service.py` (+2) | Full /quarterly-ranking page remains unchanged; control room calls slim view (?view=countdown) deriving exact membership, quarter, formula_version, and eligibility in-round from shared owner snapshots (5/5 unchanged routes + all retained countdown fields verified on 5/5 rounds). (Low-Medium (paired BFF + FE change; ensure active persona state in canonical directory stays parity-checked with provisioning ledger)) |
| **3** | `CAND-4` | Batch /bff/management/data-sources/summary owner read (replace 35 N+1 get_source HTTP calls with 1 batch list+details call) | **-0.0463 s (-11.33%)** | 0.11 s solo BFF CPU plus 35 concurrent socket/worker-thread trips per 30 s cold fill. | `bff/console_gap/datasources.py`, `bff/source_management_client.py`, `services/data-plane/source_ingest/ (batch detail summary endpoint)` | Zero frontend or response-schema change; 6/6 routes semantically identical on 5/5 rounds. (Low) |
| **4** | `CAND-5` | Overview-only cockpit (?view=overview) skipping 4 unrendered sections and 69.7 KB trading_pulse.runtime_rows / duplicate attention arrays | **-0.0295 s (-6.90%)** (profile self-CPU ref: `0.0155 s`, not counterfactual delta) | Hosted solo human-inbox 0.30 s (persona_readiness timed out in 6/10 rounds) + alerts 0.20 s + operator/home 0.28 s + 75.3 KB unrendered runtime_rows. | `bff/management_read_models/router.py`, `bff/management_read_models/service.py`, `bff/management_read_models/trading_performance.py` (+1) | Default /bff/management/cockpit unchanged if opt-in ?view=overview; control room trims ~90 KB of unrendered payload and drops 4 unrendered sections while keeping adapter shape checks on operator_home/runtime_health. (Low-Medium (preserve adapter shape checks on operator_home/runtime_health)) |
| **5** | `CAND-6` | Fold portfolio-book capital snapshot (all 9 TotalCapitalSnapshot.tsx fields via production trading-scope/valuation semantics) into cockpit overview | **-0.0112 s (-2.72%)** | 0.49 s solo on hosted (reuses already-fetched personas + runtime_bindings + telemetry_summaries snapshots). | `bff/management_read_models/service.py`, `bff/pm12/service.py`, `execute-plans: src/management/pages/oversight/_core.tsx` (+1) | Drops 1 of 6 concurrent HTTP requests on control room while computing and serializing all retained display values (totalNav, totalCash, grossExposure, pnlToday, total_pnl, currency, as_of, unavailable_reasons, persona_breakdown with persona names) verified field-for-field against baseline /portfolio-book on 5/5 rounds; standalone /portfolio-book unchanged. (Medium (paired BFF + FE change)) |
| **6** | `CAND-3` | Fix shell-summary snapshot sharing, double-approval bug, and unbounded job reads | **-0.0108 s (-2.49%)** | 0.50 s solo on hosted (often the slowest of the 6 reads; largest calibration gap ~0.07x because 4 job sources are unbounded on hosted). | `bff/core/owner_reads.py`, `bff/management_read_models/service.py`, `bff/ports/job_read.py` (+1) | Zero frontend or response-schema change; 6/6 routes semantically identical on 5/5 rounds. (Low) |
| — | **Combined (Internal Only)** | `CAND-2 + CAND-3 + CAND-4` (all 6 routes, 100% semantically unchanged on 5/5 rounds, 0 FE edits) | **-0.2097 s (-48.95%)** (`0.4284 s -> 0.2202 s`; calls `72 -> 30`) | Hosted outcome requires post-implementation measurement | Above BFF/source-ingest files | Zero FE/contract change |
| — | **Combined (Retained Outputs)** | `CAND-1..5` (all 6 routes run; all rendered outputs computed authoritatively in-round & semantically verified on 5/5 rounds) | **-0.2481 s (-59.35%)** (`0.4181 s -> 0.1700 s`; calls `72 -> 22`) | Hosted `< 1.5 s` **not established** from fixture alone; verify on hosted | Above BFF + `execute-plans` | Paired BFF + FE for CAND-1/5 |

**Explicit optimistic route-omission upper bounds (`after - before`; retained-output costs unmeasured; NOT primary candidate savings):**
- Omit `/quarterly-ranking` entirely: `-0.1573 s` (`-37.09%`).
- Omit `/data-sources/summary` entirely: `-0.0617 s` (`-14.40%`).
- Omit `/shell-summary` entirely: `-0.0127 s` (`-3.22%`).
- Combined `CAND-2 + CAND-5` while omitting `/quarterly-ranking`, `/shell-summary`, and `/data-sources/summary` completely: `-0.3200 s` (`-76.58%`, `0.4178 s -> 0.1053 s`).
