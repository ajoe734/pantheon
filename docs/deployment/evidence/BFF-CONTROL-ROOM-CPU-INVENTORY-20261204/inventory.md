# Control-Room BFF CPU Inventory (`BFF-CONTROL-ROOM-CPU-INVENTORY-20261204`)

- **Register class**: RC3 WP3.4 (cockpit row)
- **Scope**: Measurement and inventory only — **0 production files changed**, **0 candidate fixes implemented**, **no VM/SSH access**.
- **Hosted baseline reference**: Root `47274656383` (BFF `0f3c8acc0`, FE `026a5f390`, 2026-12-04 08:00–08:17Z): 6 concurrent reads median **3.14 s** BFF CPU (~2.93 s net of idle) vs 3.0 s cockpit budget; 7/10 rounds hit `read_timeout` (`persona_readiness` in 6/10); median slowest read 3,342 ms (often `shell-summary`).
- **Machine-readable evidence**: `docs/deployment/evidence/BFF-CONTROL-ROOM-CPU-INVENTORY-20261204/evidence.json`
- **Repro command (opt-in only, zero CI wall-clock bounds)**:
  `CONTROL_ROOM_CPU_INVENTORY_OUTPUT=/tmp/inventory.json ./.venv-pantheon/bin/python3 -m pytest -q services/control-plane/bff/tests/test_control_room_cpu_inventory.py`

---

## 1. Bottom Line: Can One Control-Room Load Fit Under 1.5 s BFF CPU?

**Yes — conditionally.** On single-process `uvicorn` with unchanged 3.0 s / 1.0 s read budgets:

- **Pure BFF internal fixes alone** (no frontend changes: eliminate `_snapshot_size` / port / provisioning deep copies + fix `shell-summary` sharing/filtering/unbounded jobs + batch `data-sources/summary`) cut an estimated **~35–48%**, bringing hosted round CPU from **3.14 s -> ~1.65–2.05 s** (still borderline/above 1.5 s under host load 7–10).
- **Pairing BFF internal fixes with stopping unrendered control-room work** (slim quarterly countdown + overview-only cockpit without unrendered `human_inbox`/`persona_readiness`/`alerts`/`anomalies`/`operator_home` and unrendered 75 KB `trading_pulse.runtime_rows`) cuts **72.8% on the calibrated fixture** (`0.466 s -> 0.127 s`), projecting **~0.85–1.25 s** on hosted dev (comfortably under **1.5 s** provided the separate RC3 hosted-CPU row keeps VM load out of severe saturation).

---

## 2. Calibration Against Hosted (`0f3c8acc0`)

The loopback fixture in `test_cockpit_hosted_scale_routes.py` was extended (not duplicated) with real `PostgresPersonaProvisioningStore.list_for_directory()` over 170 rows (10.3 MB raw), 178 personas, 3 active runtimes with 13.4 KB positions (`mark_lineage` + 213-day `mark_calendar_evidence`), 30-gap `temporal_observation_coverage`, `trade_journey_projection` (158,105 journeys / 1,074,997 stages), 35 data sources, 8 open incidents, 4 pending meetings, and all 5 `shell-summary` job sources.

| Route | Hosted Net CPU | Calibrated Fixture CPU | CPU Ratio | Within 30%? | Hosted Bytes | Fixture Bytes | Byte Match |
|---|---:|---:|---:|:---:|---:|---:|---:|
| `/bff/management/cockpit` | 0.99 s | 0.1407 s | 0.142x | No | 124,212 B | 117,699 B | 94.8% |
| `/bff/management/portfolio-book` | 0.49 s | 0.0628 s | 0.128x | No | 8,112 B | 7,448 B | 91.8% |
| `/bff/management/quarterly-ranking` | 0.54 s | 0.1747 s | 0.323x | No | 39,757 B | 34,805 B | 87.5% |
| `/bff/management/quarterly-ranking/formula` | 0.04 s | 0.0081 s | 0.202x | No | 6,225 B | 6,225 B | 100.0% |
| `/bff/management/shell-summary` | 0.50 s | 0.0339 s | 0.068x | No | 1,380 B | 1,278 B | 92.6% |
| `/bff/management/data-sources/summary?page_size=200` | 0.11 s | 0.0636 s | 0.578x | No | 7,572 B | 5,803 B | 76.6% |
| **6 reads concurrent** | **3.14 s** (~2.93 s net) | **0.4659 s** (base 0.3183 s, +46.4%) | **0.149x** | **No** | **187,258 B** | **173,258 B** | **92.5%** |

**Why every route stays >30% below hosted (and why we did not fabricate synthetic CPU burn):**
1. **Host VM contention (5x–12.5x multiplier)**: Even the zero-owner-call, byte-identical `/quarterly-ranking/formula` takes `0.0032 s` on local uvicorn (`0.0081 s` TestClient) vs `0.04 s` median on hosted dev at load 6.5 and `0.09 s` at load 16.8 (load 7–20 on 12 vCPU, ~55 containers, ~93 BFF threads on one GIL).
2. **Real Docker-bridge TCP + `psycopg` wire + RS256/JWKS**: non-pooled `urllib` sockets and real Postgres wire reads across 76 owner calls per load.
3. **Unobserved hosted row depth in `shell-summary`** (largest gap, 0.068x): `shell-summary` queries unfiltered `/api/governance/approvals`, unfiltered `/api/evolution/proposals`, and **4 unbounded job-history lists** (`research-orchestrator/runs`, `research-worker-gateway/jobs`, `training/preview-jobs`, `policy-learning/jobs`) whose hosted row counts cannot be inspected without forbidden VM/SSH access.

**What earlier round tests did not cover**: `test_cockpit_fanout_cpu.py` used the legacy 9-route set (missing `shell-summary` and `data-sources/summary`), a shallow `DirectoryLedger` (skipping real `PostgresPersonaProvisioningStore.list_for_directory` deepcopy/sizing), and toy telemetry without 13.4 KB positions or trade journeys; `test_cockpit_idle_and_routes_cpu.py` used 5 routes (missing `shell-summary`) and did not break down CPU by category/section/owner-read/FE-rendered bytes; `test_cockpit_hosted_scale_routes.py` lacked calibrated position lineage, 30-gap quarterly coverage, trade journeys, Postgres provisioning store, and `shell-summary` job sources.

---

## 3. Where BFF CPU Goes (6 Concurrent Reads)

Profiler: `threading.setprofile_all_threads` + `time.thread_time()` + ASGI `ContextVar` route/section + worker-pool propagation + C-call attribution (`_json`, `_socket`, `_ssl`). Overhead: **14.83x** (deadlines raised *only* during the profiled pass so all 9 cockpit sections ran with 0 `read_timeout`; scaled proportionally to unprofiled median **0.4659 s**).

### By Category

| Category | Share | Scaled CPU (s) | Primary Drivers |
|---|---:|---:|---|
| `per_persona_overlay` | **65.16%** | 0.3036 | `copy.deepcopy` (46,308 calls) & `_directory_size` (45,225 calls) in `list_for_directory`, `_snapshot_size` (24 calls), `DomainTelemetryPort._copy_json_value` (18,849+ calls), `_deep_copy` |
| `projection` | **11.40%** | 0.0531 | `derive_incident_summary_fields`, `project_job` (295 calls), `project_evolution_decision`, `pm12` quarterly/portfolio projection |
| `model_validation` | **10.19%** | 0.0475 | `typing.__subclasscheck__` / `__instancecheck__`, `dataclasses._asdict_inner` (5,610 calls) |
| `framework_overhead` | **6.71%** | 0.0313 | FastAPI linear scan across ~406 routes, `auth/policy.py`, middleware, thread-pool dispatch |
| `owner_read_transport` | **4.21%** | 0.0196 | 72 HTTP calls (35 N+1 `data-sources` + duplicate `shell-summary`/cockpit reads) + 4 Postgres reads |
| `response_decoding` | **1.94%** | 0.0091 | `json.loads` / `raw_decode` / `_directory_record` |
| `json_encoding` | **0.39%** | 0.0018 | `json.dumps` — response serialization itself is negligible |

### By Route & Cockpit Section

- **Per route** (note: on a cold concurrent load, whichever route enters `_list_persona_records` first pays the ~0.165 s single-flight cold directory load — here `quarterly-ranking` won that race; see counterfactuals in §6 for incremental per-route cost):
  - `/bff/management/quarterly-ranking`: **67.13%** (0.3127 s; incremental without cold-miss race = **0.1208 s**)
  - `/bff/management/cockpit`: **19.72%** (0.0919 s)
  - `/bff/management/portfolio-book`: **4.92%** (0.0229 s)
  - `/bff/management/data-sources/summary?page_size=200`: **4.54%** (0.0211 s; unprofiled incremental = **0.0669 s**)
  - `/bff/management/shell-summary`: **2.71%** (0.0126 s; unprofiled incremental = **0.0419 s**; **0.50 s solo on hosted**)
  - `/bff/management/quarterly-ranking/formula`: **0.98%** (0.0046 s)
- **Per cockpit section** (complete top-10 functions per route & section in `evidence.json`):
  - `cockpit_orchestration`: 8.73% (0.0407 s — dominated by `_snapshot_size`)
  - `runtime_health`: 5.49% (0.0256 s — `_snapshot_size`, `_copy_json_value` 6,283 calls, `project_evolution_decision`)
  - `trading_pulse`: 2.49% (0.0116 s — `_snapshot_size`, `typing.__subclasscheck__`, `resolve_ledger_pnl_currency`)
  - `attention`: 1.13% (0.0053 s — `derive_incident_summary_fields`)
  - `human_inbox` + `persona_readiness`: **1.28%** combined (`human_inbox` 1.08% / 0.0050 s + `persona_readiness` 0.20% / 0.0009 s — low on loopback after #8408, but **#1 hosted timeout at 6/10 rounds**)
  - `alerts`: 0.25% (0.0012 s) | `today`: 0.22% (0.0010 s) | `anomalies`: 0.12% (0.0006 s) | `operator_home`: 0.00% (0.00001 s, reuses cached `runtime_health`)

---

## 4. Duplicate Owner Reads in One Cold Page Load (76 Total: 72 HTTP + 4 Postgres, 0 Unknown)

Shared `cockpit_snapshots` (`core/owner_reads.py`) properly deduplicates `personas`, `bindings`, `capital_pools`, `runtime_bindings`, `telemetry_summaries`, `sessions`, and `persona_provisioning` (1x each) across `cockpit`, `portfolio-book`, and `quarterly-ranking`. **The following reads repeat >1x per page load:**

| Owner Endpoint | Calls | Bytes | Routes / Sections | Why Not Deduplicated |
|---|---:|---:|---|---|
| `/api/source-ingest/management/sources/{id}` | **35x** | 244 KB | `data-sources/summary` | N+1 per-source `get_source()` loop (`console_gap/datasources.py:1005`) |
| `/api/governance/approvals` | **4x** | 324 KB | `cockpit` (`runtime_health`, `human_inbox`), `shell-summary` | Not in reusable allowlist; `shell-summary` not in `_COCKPIT_READ_PATHS`; **bug**: `build_shell_summary_counts` calls `dataset_source()` (filtered GET) AND `list_approval_queue_items()` (unfiltered GET) back-to-back |
| `/api/evolution/proposals` | **3x** | 145 KB | `cockpit` (`runtime_health`, `human_inbox`), `shell-summary` | Not in reusable allowlist; filtered vs unfiltered; `shell-summary` outside `_COCKPIT_READ_PATHS` |
| `/api/source-ingest/evidence/items` | **3x** | 0.5 KB | `quarterly-ranking` | 3 distinct query strings inside quarterly projection |
| `postgres://trade_journey_projection.journeys` | **3x** | 5.7 KB | `cockpit` (`trading_pulse`) | 1 query per active runtime (3 runtimes) |
| `/api/incidents` | **2x** | **961 KB** | `cockpit` (`alerts`), `shell-summary` | Not in reusable allowlist; `shell-summary` outside `_COCKPIT_READ_PATHS` |
| `/api/deployment/plans` | **2x** | 86 KB | `cockpit` (`runtime_health`), `shell-summary` | `shell-summary` outside `_COCKPIT_READ_PATHS` |

---

## 5. Payload Bytes: 92% Unrendered by `execute-plans@026a5f390`

Audited against `ajoe734/execute-plans` at commit `026a5f390453147c5df348cb3c2f795c525d0715` (`OneRingCockpitPage` in `src/management/pages/oversight/_core.tsx` and its 7 card components + `TopBar.tsx`):

- **Total across 6 routes**: **173.3 KB** calibrated (**187.3 KB** hosted) -> **~13.8 KB (8.0%) rendered**, **~159.5 KB (92.0%) unrendered**.
- **`/bff/management/cockpit` (117.7 KB fixture / 124.2 KB hosted -> 90.8% unrendered)**:
  - **Rendered**: `system_health` (262 B), 9 fields of `trading_pulse.rankings[]` (~1.3 KB), `today.items[]` (1.7 KB), 9 fields of `attention.items[]` (~4.0 KB), `meta.surfaces` (~1.3 KB).
  - **Unrendered**:
    - `trading_pulse.runtime_rows`: **69.7 KB** fixture (**75.3 KB** hosted = 60.6% of cockpit!) — each active row serializes its 13.4 KB position (`mark_lineage` 8.7 KB + `mark_calendar_evidence` 4.1 KB) **twice** (`positions` AND `telemetry_summary.positions`).
    - `attention.active_items` + `attention.stale_items`: **7.3 KB** (verbatim duplicate of `attention.items`).
    - Entire unrendered sections: `human_inbox` (5.1 KB), `runtime_health` (2.6 KB, adapter checks `isObject` only), `alerts` (2.3 KB), `anomalies` (2.1 KB), `operator_home` (2.1 KB, adapter checks `Array.isArray(cards)` only).
    - `trading_pulse.rankings[].performance_context` + `summary` + `cards`: **~13.2 KB**.
- **`/bff/management/quarterly-ranking` (34.8 KB fixture / 39.8 KB hosted -> 98.9% unrendered)**: `QuarterlyRankingCountdown.tsx` reads only `items[].{quarter, eligibility}` to count **2 integers** (`eligibleCount`, `totalCount`); all 18.6 KB of `metrics` (`temporal_observation_coverage` 4.4 KB/item), `formula`, `links`, and `components` are discarded.
- **`/bff/management/quarterly-ranking/formula` (6.2 KB -> 99.2% unrendered)**: reads only 1 string (`formula_version`, 27 B).
- **`/bff/management/portfolio-book` (7.4 KB fixture / 8.1 KB hosted -> 93.3% unrendered)**: renders 8 capital scalars + 3 `{persona_id, persona_name, nav}` lines; discards `items[]` (3.2 KB) and `summary` (1.1 KB).

---

## 6. Ranked Candidate Fixes (Operator Decision Menu — None Implemented Here)

| Rank | Candidate Change | Fixture CPU Removed | Hosted Solo CPU at Stake | Touched Files | Contract / Behavior Impact | Risk |
|---:|---|---:|---:|---|---|---|
| **1** | **Slim control-room quarterly countdown** (replace full `/quarterly-ranking` + `/formula` fetches on control room with 2 counts + `formula_version`, skipping 30-gap coverage & 3x evidence reads) | **-0.1208 s (-25.9%)** | **0.58 s** | `bff/management_read_models/{router,service}.py`, `bff/pm12/service.py`, `execute-plans` `_core.tsx` + `QuarterlyRankingCountdown.tsx` | Full `/quarterly-ranking` page unchanged; control room uses slim `?view=countdown` or cockpit summary | Low–Med |
| **2** | **Eliminate `_snapshot_size` graph walks + port & provisioning `deepcopy`** (`owner_reads._snapshot_size` O(1) encoded-byte charge; immutable/COW telemetry & `list_for_directory` views instead of 46k `deepcopy` + 45k `_directory_size` + 19k `_copy_json_value`) | **-0.0817 s (-17.5%)** (`-0.0682 s` snapshots/ports + `-0.0135 s` provisioning) | **~0.70 s** | `bff/core/owner_reads.py`, `bff/ports/{lifecycle_telemetry_governance,persona_capital_runtime}.py`, `bff/persona_provisioning.py`, `bff/personas/service.py` | **Zero external contract or FE change**; preserves memory caps and mutation safety | Low |
| **3** | **Fix `shell-summary` sharing, double-approval bug & unbounded job reads** (add `shell-summary` to `_COCKPIT_READ_PATHS`, share approvals/evolution/incidents/plans, drop double `/approvals` in `dataset_source()`, filter server-side & bound 4 job sources) | **-0.0419 s (-9.0%)** | **0.50 s** (often slowest read!) | `bff/core/owner_reads.py`, `bff/management_read_models/service.py`, `bff/ports/{job_read,ooda_management}.py` | **Zero FE or schema change**; cuts `/approvals` 4x->1x, `/evolution/proposals` 3x->1x, `/incidents` 2x->1x, `/plans` 2x->1x | Low |
| **4** | **Batch `data-sources/summary`** (replace 35-call N+1 `get_source()` fan-out with 1 batch summary call on `source-ingest`) | **-0.0669 s (-14.4%)** | **0.11 s** | `bff/console_gap/datasources.py`, `bff/source_management_client.py`, `services/data-plane/source_ingest/` | **Zero FE or schema change**; removes 35 HTTP calls & 35 GIL worker threads per cold window | Low |
| **5** | **Overview-only cockpit (`?view=overview`) + dedupe `runtime_rows` positions** (skip unrendered `human_inbox`/`persona_readiness`, `alerts`, `anomalies`, `operator_home` & 75 KB `runtime_rows` for control room) | **-0.0077 s (-1.7%)** fixture (small on loopback) | **~0.78 s + eliminates 6/10 `persona_readiness` timeouts** | `bff/management_read_models/{router,service,trading_performance}.py`, optional `execute-plans` `cockpit.ts` | Default `/cockpit` unchanged if opt-in `?view=overview`; trims ~107 KB (91%) & 4 duplicate HTTP reads | Low–Med |
| **6** | **Fold `portfolio-book` 5 totals + 3 NAVs into cockpit** (or slim portfolio-book read) | **-0.0030 s (-0.6%)** fixture | **0.49 s** | `bff/management_read_models/service.py`, `bff/pm12/service.py`, `execute-plans` `_core.tsx` + `TotalCapitalSnapshot.tsx` | Drops 1 of 6 concurrent HTTP requests; paired FE update | Med |
| — | **Combined upper bound (CAND 1–5)** | **-0.3391 s (-72.8%)** (`0.466 s -> 0.127 s`) | **Projected ~0.85–1.25 s total** | Above files | Achieves `< 1.5 s` BFF CPU target on single-process `uvicorn` with unchanged budgets | — |
