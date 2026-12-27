# SD — Intraday minute-bar data and intraday strategy research path (design only)

Task `INTRADAY-MINUTE-BARS-SD-20261111` · owner Claude · reviewer Codex · 2026-11-11
Parents: `DEV_PLAN_STRATEGY_DISCOVERY_2026-11-10.md` (plan wins where they differ), `SD_STRATEGY_DISCOVERY_SOURCES_2026-11-10.md` §9–§12, `SD_VIEW_UNIVERSE_CROSS_SECTIONAL.md`.

**Status: design only. No source file is changed.** File and symbol references were read from `origin/dev` at `7b1f7f2a5` (revised 2026-11-11 after review). Line numbers drift; the symbol names are the reference.

## 0. 中文摘要（操作者用）

* 決定（操作者 2026-11-11）：盤中資料的標準粒度是 FinMind `TaiwanStockKBar` 的 **1 分鐘 K 棒**；5/15/30/60 分鐘由系統在治理過的 feature dataset 內聚合；不使用 Shioaji。
* 資料權威：日線真值仍是 TWSE/TPEx 官方的 `normalized/tw_price_daily`。分鐘線寫到另一個 dataset `normalized/tw_price_1m`，**絕不**寫進 `tw_price_daily`（評估器以 `(symbol, date)` 為鍵、不看 provider，遇到衝突的重複列會 fail closed）。
* 每個交易日、每檔股票，把 1 分鐘線聚合後與官方日線對帳；超出容差就隔離（quarantine）該日，不自動修正。
* 策略宣告 `bar_frequency`；loader 依頻率選 dataset，不會「依序嘗試來源」。
* 規模：2 年回補，200 檔約 98,000 次請求（以每小時 4,500 次的自我限速約 22 小時），約 2,660 萬列，壓縮後穩態約 1.5 GB（含 raw/provenance、normalized、quarantine、暫存），預算 3 GB；託管容量尚未實測（pantheon-dev-deploy 的資料掛載點由 K2 實測並寫入證據），不以 worker 主機空間當依據。
* KBar 於 D 日 15:50 後才發布：盤中即時 paper 為 `unavailable`；次日 paper 為「D 日收盤後決策 → D+1 開盤價（D+1 對帳後才觀察到）延遲模擬成交 → 延後評分」，見 §6.4。
* 拆成 K1–K8 + W5 共 9 個實作／驗收任務（§9），已列入 DEV_PLAN §4。
* 需要操作者確認的只有 §10 的幾個數字（宇宙大小、容差、保留年限）；預設值已寫明，不確認也能先做。

## 1. Where the runtime assumes daily bars (inventory)

Every row below was read from the tree. "Daily-only" means the code either hard-codes 1d, or would silently treat a minute bar as a day.

| Layer | Where | Fact | Intraday impact |
| --- | --- | --- | --- |
| Ingestion: official daily | `services/source_ingestion/connectors/taiwan_official.py` (`TaiwanOfficialMarketDatasetAdapter`, `SOURCE_INGEST_TW_HISTORY_TRADING_DAYS_DEFAULT = 40`); `provider_adapters.py` `_taiwan_official` (`dataset = request.get("dataset") or "tw_price_daily"`, `required_priority_records`, `per_symbol_depth`) | per-date all-stock pages, daily closes per active paper symbol | untouched; remains daily truth |
| Ingestion: FinMind | `services/source_ingestion/connectors/finmind_taiwan.py` `FINMIND_TAIWAN_DATASETS` (`TaiwanStockPrice` → `tw_price_daily`, `TaiwanStockDayTrading`), `FinMindTaiwanDatasetAdapter`, `FinMindLiveFetcher.fetch_dataset` / `_get` (Bearer token, `_FINMIND_MAX_RESPONSE_BYTES`), `FinMindQuotaError` on 402, `build_finmind_fetch_plan` (`FINMIND_ARCHIVE_DATASETS`, one request per symbol/dataset/date) | no KBar entry. `TaiwanStockPrice` maps to `tw_price_daily` here, so a second writer to that dataset already exists in code; it must stay out of the evaluator path (SD §4) | K1 adds `TaiwanStockKBar` → `tw_price_1m` only |
| Connector registry | `services/source_ingestion/connector_definitions.py` (`datasets=("tw_price_daily",)`, `storage_targets ("normalized/tw_price_daily","features/returns")`), `default_desired_state.json`, `active_universe.py` (`dataset="tw_price_daily"`, `storage_targets`, `build_active_universe_job_fanout`) | cadence 86400 s, one daily dataset per universe member | K1/K2 add a separate `tw_price_1m` connector and job class |
| Storage / reads | `services/research/alpha_templates/evaluator.py` `_snapshot_root` (`normalized/tw_price_daily`), `_read_snapshot_rows`, `load_tw_price_daily_snapshot`, `GOVERNED_SNAPSHOT_SOURCE_KIND`; duplicate rule: conflicting OHLC for `(symbol, date)` raises `TaiwanEvaluationDataError`, same OHLC keeps larger volume; bar `ts` = `T14:30:00+08:00` | key is `(symbol, date)` with no provider; availability stamped at 14:30 | **hard reason minute data must be a separate dataset**. K4 adds a frequency-aware loader beside it |
| Other readers | `scripts/project_market_data_to_bff_agora_surfaces.py` (accepts only `tw_price_daily` SourceRecords); `services/control-plane/bff/personas/service.py` (`"dataset": "tw_price_daily"`); `docker-compose.yml` `TRAINING_SESSION_SOURCE_DATASET_ID` default `tw_price_daily` | daily dataset id literal | unchanged; they never see `tw_price_1m` |
| Feature datasets | `services/registry/factor_rule.py` `PRICE_VOLUME_DATASETS` (`tw_price_volume`, `tw_price_daily`, `ohlcv`, …), `BUILT_IN_PRICE_VOLUME_FIELDS`, `MAX_FACTOR_WINDOW_BARS = 504`, `FeatureDefinition.min_availability_lag_days` | windows are in bars but the lag is in days; no frequency in a feature definition | K4 adds `tw_price_1m`/`tw_price_5m`… with a minute-granular availability lag |
| Strategy artifact | `services/registry/strategy_artifact.py` `EXECUTION_RECIPE_KIND = "close_to_close_momentum"`, `_EXECUTION_RECIPE_KEYS` (`bar_frequency`, `data_source`), `validate_execution_recipe` (only checks non-blank), contradiction check against `market_scope.frequency` (`:1381`) | frequency is a free string, validated for consistency only | K4 adds an allowed set (`1d`,`1m`,`5m`,`15m`,`30m`,`60m`) and the dataset it maps to |
| Strategy spec conversion | `services/research/strategy_spec/conversion.py` (`recipe["bar_frequency"]`, `metadata.get("frequency")`) | carries frequency through | no change beyond the allowed set |
| Backtest engine | `services/research/vectorbt/adapter/vectorbt_adapter.py` (`data_frequency = … or "daily"` at `prepare`, `MIN_BARS`, `_req_iso_date` keys records by ISO date, annualisation via `daily_rets`, default recipe `"bar_frequency": "1d"` at `:1822`, `"data_source": "source-ingest:twse/daily-bars"`) | dates are ISO days; two bars on one date collide; Sharpe/annualisation assume 1 return per day | K5 |
| Alpha template evaluation | `evaluator.py` `HORIZON_KEYS = ("1d","5d","20d")`, `turnover_1d`, IC decay `1d→20d`, `ts` = 14:30 | horizons are days | K5 adds minute horizons for intraday templates; daily results unchanged |
| Replication gate | `services/research/replication/gate.py` `ReplicationGate`, `FamilyTrialCounterStore`; `gate_config.py` `GateConfig`/`AdmissionRules`; fixtures `recorded_backtest_tw_2330*.json` carry `bar_frequency` | gate windows and minimum-sample thresholds are written in days; fixtures are daily | K6 |
| Paper execution | `services/execution/lean_runtime/paper_signal_producer.py` `_bar_identity` (daily keys on calendar date; other cadences key on exact `event_time`), the `grading` block (`closes` + `decision_id_for_bar` only when `bar_frequency ∈ {1d,d,1day,daily}`, otherwise `None` with the comment "other cadences are not graded because their bars are not one session each"), `is_trading_day` use at `:1534/:1546`; `instrument_candidates.py` `is_trading_day` | **non-daily decisions are produced but never graded**; the session calendar is day-level | K7 |
| Persona provisioning | `services/control-plane/bff/persona_provisioning_coordinator.py` `_paper_universe` (`bar_frequency = request_payload.get("bar_frequency") or "1d"`), `rebalance_cadence: "{bar_frequency} bar close, paper only"`, recipe at `:2188-2288` | default 1d; already passes frequency through | K7 validates the allowed set at provisioning |
| Research / BFF carriage | `services/control-plane/bff/agora/research/service.py:350`, `services/training-session/main.py:513` | carry `bar_frequency` in parameters | no logic change |
| Evolution search | `services/evolution/` (`seed_data.py` `window="1d"`); discovery-side search is plan task D1 | mutation surface has no frequency axis; `bar_frequency` is not a mutable control | K8: frequency stays immutable per persona; search runs inside it |
| Source-to-paper snapshot boundary | `services/source_ingestion/pipeline.py` `persist_latest_market_snapshots` (projects every completed ingest); `services/source_ingestion/requirement_state.py` `LatestMarketSnapshotStore` / `_point_from_record` (accepts `symbol`/`close`, no dataset or frequency check, stored keyed by symbol only); `services/source_ingestion/routers/ingest_operations.py` `GET /api/source-ingest/snapshots/latest` (takes `symbol` only); consumers `services/execution/lean_runtime/paper_signal_producer.py` `_market_input_for_binding` (`paper_signal_producer.py:1058`), `services/paper_fleet_reconciler/paper_fleet_reconciler.py`, `services/control-plane/bff/agora/operational_readiness.py`, `services/trade_journey/hosted_lifecycle_probe.py`, `services/execution/lean_runtime/performance_telemetry.py` | a completed `tw_price_1m` ingest would be projected into the same per-symbol latest-close store and overwrite or contaminate the daily close that paper consumers read. Separate storage folders do not prevent this | K2 excludes `tw_price_1m` from `persist_latest_market_snapshots` (that exclusion is permanent: the generic post-ingest path never writes minute data); K4 adds dataset/frequency-keyed storage, a `frequency` query parameter (default `1d`) **and a separate post-reconciliation writer** (§9 K4); K7 selects by declared frequency |
| Calendar | `taiwan_official.py` `fetch_holiday_calendar_payload`, `TW_HOLIDAY_CALENDAR_SCHEMA_HASH`; `instrument_candidates.is_trading_day(day, holidays)` | governed TW holiday calendar exists, day-level | reused; no new calendar |

Not found in the tree: any minute-bar dataset, any `TaiwanStockKBar` reference, and any intraday session-time constant. `FINMIND-BROKER-BRANCH-ENABLE-20261111` lives in the task store, not in the tree; K1 depends on it by task id (shared token, quota meta, fetcher).

## 2. Decision (operator, 2026-11-11)

1. **Canonical intraday grain = FinMind `TaiwanStockKBar`, 1 minute.** Fields: `date, minute, stock_id, open, high, low, close, volume`.
2. **Coarser bars (5/15/30/60 minute) are derived by aggregation** in governed feature datasets from the stored 1-minute rows. They are never fetched separately and never ingested as their own truth.
3. **Shioaji is out of scope.** No broker-API data path.
4. **Source authority.** Daily OHLCV truth is TWSE/TPEx official in `normalized/tw_price_daily`. Minute bars live in `normalized/tw_price_1m`. No component writes minute data into `tw_price_daily`, and no component reads `tw_price_1m` as daily truth.
5. **Dataset selection is by declared frequency.** A strategy declares `bar_frequency`; the loader maps it through a fixed table (§6.1) and fails closed if the dataset is missing or unreconciled. It never tries sources in order and never substitutes daily or synthetic bars.

## 3. Ingestion contract (KBar connector)

* New dataset row in `FINMIND_TAIWAN_DATASETS`: `dataset = "TaiwanStockKBar"`, `normalized_dataset = "tw_price_1m"`, `cadence = "daily_after_close"`. FinMind documents KBar as updated at about 15:50 Asia/Taipei (https://finmind.github.io/tutor/TaiwanMarket/Technical/#taiwanstockkbar-sponsor), so **the stored feed is a post-close historical feed, not a live intraday feed** (see §6.4). A new adapter class sits beside `FinMindTaiwanBrokerDailyReportAdapter`, reusing `FinMindLiveFetcher` (token read from `FINMIND_API_TOKEN` only; never logged, never in a URL or evidence file).
* One request = one `(stock_id, date)`. **Unverified:** whether FinMind accepts a multi-day range for KBar. K1 first probes this with one request and records the answer in its evidence; if ranges work, backfill requests drop by the range length and §4 is an upper bound.
* Quota: SponsorYear = 6,000 requests/hour. The scheduler self-limits to **4,500/hour** (25 % headroom for the broker and daily jobs that share the token) and reads `_extract_quota_meta` from every response; a `FinMindQuotaError` (HTTP 402) stops the run and resumes at the next hour. Nothing falls back to another source.
* Each record keeps `source = finmind`, `dataset = TaiwanStockKBar`, request id, content hash, `fetched_at`, and the raw row; normalized row = `{symbol, session_date, bar_start, bar_end, open, high, low, close, volume, provider_published_at, fetched_at, reconciled_at, bar_availability_ts}`, where `bar_availability_ts` = max(`bar_end`, `fetched_at`, `reconciled_at`) — the time the bar was actually obtainable and reconciled, never `bar_end` for after-close data.
* **Unit check (unverified):** FinMind KBar `volume` may be shares or lots. K1 compares the sum of one day against the official daily volume for two symbols and records the factor; the reconciliation (§5) then enforces it.

## 4. Storage, retention, backfill volume

Assumptions (stated so they can be recalculated): active universe N = **200** symbols (core + candidate tiers from `active_universe.py`; operator may change, §10); ≈ 490 trading days in two years; ≤ 271 bars per symbol-day (09:00–13:30 regular session; FinMind may include one closing-auction bar).

| Quantity | Formula | Result |
| --- | --- | --- |
| Backfill requests | N × 490 | 98,000 (49,000 at N = 100; ≈ 24,500 at N = 50) |
| Backfill wall time at 4,500/h | 98,000 / 4,500 | ≈ 21.8 h, resumable per hour |
| Daily incremental requests | N | 200/day (≈ 4 % of one hour's budget) |
| Rows after 2 years | 200 × 490 × 271 | ≈ 26.6 M |
| Normalized, gzip JSONL (≈ 130 B/row, ≈ 8:1) | 26.6 M rows | ≈ 0.45 GB |
| Retained raw/provenance (≈ 200 B/row raw row + request id + hash, gzip ≈ 8:1) | 26.6 M rows | ≈ 0.7 GB |
| Quarantine (assume ≤ 10 % of days held) | 10 % × normalized+raw | ≤ 0.12 GB |
| Temporary (one day-shard rewrite + one hour of fetch buffer, 2× largest day) | | ≤ 0.2 GB |
| **Steady-state footprint** | sum | **≈ 1.5 GB; budget 3 GB (2× margin)** |

**Hosted capacity is not evidenced by this SD.** The current hosted dev host is VM `pantheon-dev-deploy` in project `pantheon-dev-20260902` (`docs/deployment/vm-dev-staging-prod-management-plan.md` §3.1: one 200 GB boot disk shared with the deployment). The figures `df` on the worker host (`pantheon-dev.c.erudite-acre-504305-m8.internal`) are a different machine and are **not** used. K2 must run `df --output=source,size,avail` on the configured `INTRADAY_STORE_ROOT` **on the hosted host**, record hostname, project, mount, size and available bytes in its evidence, and the disk guard below is evaluated against that measured mount. Until that evidence exists, the capacity claim is "projected 3 GB budget, free space unmeasured".

* **Layout:** `normalized/tw_price_1m/<session_date>/<shard>.jsonl.gz`, sorted by `(symbol, bar_start)`, one manifest per day with row counts, per-symbol counts and a content hash. Date-partitioned like `tw_price_daily` so the existing snapshot tooling pattern applies.
* **Idempotency:** the key is `(symbol, session_date, bar_start)`. A re-fetch with identical content is a no-op; differing content for an existing key is a conflict → the day is quarantined (§5), never overwritten.
* **Retention:** rolling **2 years** of accepted days; quarantined days are kept until resolved (§5) with a 90-day expiry after resolution. Anything older than 2 years is removed by a manifest-driven pruner that logs what it deleted.
* **Disk guard:** the backfill job refuses to start unless free space on the `INTRADAY_STORE_ROOT` mount ≥ 10× the projected remaining bytes (raw + normalized + quarantine + temporary) and ≥ 20 GB; it stops, reports `disk_budget_exhausted`, and does not delete other datasets.
* **Backfill order:** newest day first (recent data is what paper strategies need), then backwards; the job reports coverage per symbol so research knows the actual usable history.

## 5. Daily reconciliation against official OHLCV

For every `(symbol, session_date)` that has both a `tw_price_1m` day and an official `tw_price_daily` row:

| Field | Aggregation of 1-minute bars | Compared with official | Default tolerance |
| --- | --- | --- | --- |
| open | open of first bar of the session | official open | \|Δ\| ≤ max(1 tick, 0.1 %) |
| high | max of highs | official high | same |
| low | min of lows | official low | same |
| close | close of last regular-session bar | official close | same |
| volume | sum of volumes after the unit factor (§3) | collector close-capture provisional row (`collector_close`, `bundle_run_id` matching `close-<session_date>-<HHMM>` with date equal to `session_date`, matching symbol & venue, `collector_capture_time` on `session_date` in Asia/Taipei, `available_at <= reconciled_at`; evening `run-<date>T12xxxxZ` and other non-close-capture rows ignored); operator decision 2026-12-22, effective from `2026-12-15` (official `tw_price_daily` total volume is retained for reference only and is never a fallback; `official_total` remains valid for pre-`2026-12-15` records) | relative Δ ≤ 2 % |
| coverage | bar count / expected bars | ≥ 95 % of expected minutes for the session; no gap > 10 consecutive minutes | — |

* **Operator decision (2026-12-22) — volume comparison basis:** Official `tw_price_daily` total volume includes trading outside the regular continuous session and closing auction (e.g. after-hours fixed-price and block trades), while 1-minute KBar rows do not, and `tw_price_daily_volume_components` has no producer on hosted dev. Effective from `2026-12-15`, volume reconciliation compares the minute sum against the collector close-capture row: the provisional `collector_close` `tw_price_daily` row of the same symbol and verified venue whose `collector_close.bundle_run_id` matches `close-<session_date>-<HHMM>` (written by `capture-close` in `deploy/collector/collector_stack/runner.py`, with date equal to `session_date`), whose `collector_capture_time` falls on `session_date` in `Asia/Taipei`, and whose `available_at` is not later than `reconciled_at`. Non-close-capture provisional rows — specifically the same-day evening collector run (`run-<date>T12xxxxZ`, whose volume is the full-day official total including after-hours trades), later-day backfill captures (`backfill-<date>`), wrong-date `close-*` runs, and rows with missing or malformed `bundle_run_id` — are ignored rather than used as the volume basis or counted as conflicts. If multiple available `close-<session_date>-<HHMM>` rows exist for a symbol-day, all must pass provisional/venue/validity checks; identical volumes resolve deterministically to the earliest `(effective_available_at, captured_at, bundle_run_id, line_sha256, path, line)`, while disagreeing volumes fail closed with `closing_report_conflict`. The closing report is strictly a provisional source: reconciliation records carry `basis = "closing_report_provisional"`, `closing_report_provisional = true`, `closing_report_official = false`, both the official total volume and the closing report volume, `closing_report_captured_at`, and both source references (`closing_report_ref` records `bundle_run_id`, and `acceptance/intraday_hosted.py` rejects any missing or non-close-capture `bundle_run_id`); the provisional row never replaces an official value. `open`, `high`, `low`, and `close` remain compared with the official `tw_price_daily` row, and no tolerance is widened. Absent any close-capture row (or when not yet available), the symbol-day stays pending within the existing bounded lookback (`closing_report_lookback_trading_days = 5` trading days) and is then quarantined with named reason `closing_report_missing` (or `closing_report_conflict` / `closing_report_market_mismatch` / `closing_report_availability_unknown` / `closing_report_invalid`); neither the official total volume nor the evening collector row is ever used as a fallback.
* **Observed change in the close-capture volume (from 2026-12-22):** TWSE states, in the notes of its `MI_INDEX` and `STOCK_DAY` reports, that totals include regular, odd-lot, after-hours fixed-price and block trades (auctions and tender offers excluded). Through 2026-12-21 the 14:40 `MI_INDEX` 成交股數 for 2330, 0050 and 2317 equalled the official total minus intraday odd-lot (`TWTC7U`), after-hours odd-lot (`TWT53U`), after-hours fixed-price (`BFT41U`) and block (`BFIAUU`) volume. From 2026-12-22 to 2026-12-24 it includes the odd-lot and fixed-price volume, so it is no longer a regular-session board-lot figure (one unexplained 15,000-share difference: 2317 on 2026-12-23). Figures, response hashes and the official statement: `docs/deployment/evidence/INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225-DEV-6/evidence.json` (`official_volume_evidence`, copied from anchor `82e441da69` of the parent task branch, which is not on `dev`).
* **Basis when the close-capture volume is not a whole number of lots:** the close-capture row is not compared with the minute sum. The comparison uses `official_total_minus_non_regular_categories` (official total minus `intraday_odd`, `afterhours_odd`, `afterhours_fixed`, `block`) with the same tolerance; the record also keeps the close-capture figure and reference. While any category is missing, invalid or not yet available the symbol-day stays `pending_official` with that reason: it never passes, is never quarantined for this, and does not expire with the closing-report lookback. A whole-lot close-capture volume keeps the closing-report basis. `acceptance/intraday_hosted.py` accepts the component basis only with both provenances and rejects a pass that compares a non-whole-lot close-capture volume.
* **Quarantines and re-judgement:** the one-time re-judgement rule is unchanged. Symbol-days already quarantined under the closing-report basis are not eligible; they return only through a later minute re-fetch that passes.
* **Capture side:** once per trading day the `capture-close` timer tick runs `run_volume_components` for the symbols in `<collector data root>/state/volume-component-symbols.txt` (at most the first 200; no list means no request). Nothing is requested before 18:00 Asia/Taipei because block trading runs until 17:00. A day publishes one bundle `volume-components-<date>` or none; at most 6 attempts of four requests, no same-day retry after a refusal, and the block/pause state is kept apart from the price source. Manual and scheduled runs together make at most 24 requests per calendar day. The collector keeps at most 4 MiB per trade date and refuses new bundles at 600 bundles or 1 GiB; it removes a components bundle only when older than 730 days, packed and verifying, even when the source is not listed in `archive_sources`; Pantheon stores no further rows at 4 GiB, 5000 run files or 1500 cached bundles, and the retention sweeper removes copies older than 730 days that are sealed, unpinned and no longer referenced by the 1-minute store. This runs on hosted only after the parent task `INTRADAY-CLOSE-CAPTURE-ODD-LOT-BASIS-20261225` completes the operator-approved collector install and the download condition check, including writing the symbol list. Until then, affected symbol-days stay pending. TPEx component sources have not been investigated.
* One tick = the TWSE tick size at the official close price (price-band table, parameterised in config).
* **Outcome is binary per day.** `pass` → the day is eligible for loaders. `fail` or `no_official_row` or `official_row_conflict` → the day goes to `normalized/tw_price_1m_quarantine/<session_date>/` with `{symbol, field, observed, official, tolerance, reason, source_refs}`.
* **Nothing is silently fixed.** No bar is edited, interpolated, clipped, or replaced by an official value. A quarantined day is excluded from every dataset the loader can see; a strategy whose window needs it reports `insufficient_clean_history` instead of running on a partial day.
* A symbol-day can leave quarantine only by (a) a re-fetch that then passes (`refetch_reconciled_pass`), (b) the 2026-12-22 operator-authorised one-time re-judgement (`volume_basis_closing_report_rejudged_pass`) for symbol-days from `2026-12-15` onward whose only violation was `volume_outside_tolerance` under the prior volume basis or that were quarantined with `no_official_row_for_symbol_day` and now have both the official row and the same-day closing report, or (c) an operator-recorded waiver with a reason (waived days carry a `waived=true` marker and are excluded from replication and hosted acceptance evidence). Consistent with the 2026-12-16 immutability principle, one-time re-judgement never rewrites minute shards, raw files, manifests, or existing quarantine JSON records; it embeds the `quarantine_resolution` entry (naming the basis change and operator decision date `2026-12-22`) atomically inside the existing reconciliation record store (`normalized/tw_price_1m_reconciled/<session_date>/<SYMBOL>.json`), adding no new persistent writer.
* Tolerances are configuration (`config/intraday_reconciliation.json`), initial values above. K3 measures the pass rate on the first two weeks of real data and reports it; if the pass rate is below 90 % the tolerances are not widened automatically — the report goes to the operator (§10-Q2).
* The reconciliation never writes to `tw_price_daily`. A failing day produces an alert/evidence record, not a daily-data change.
* Days with a daily row but no minute data are reported as `minute_missing` (coverage), not quarantined.

## 6. Point-in-time and session rules

### 6.1 Frequency → dataset table

| `bar_frequency` | Dataset | Source |
| --- | --- | --- |
| `1d` | `tw_price_daily` | official |
| `1m` | `tw_price_1m` | KBar, reconciled days only |
| `5m`, `15m`, `30m`, `60m` | `tw_price_5m` … `tw_price_60m` (governed feature datasets) | aggregation of reconciled `tw_price_1m` |

Any other value is rejected by `validate_execution_recipe` and at provisioning.

### 6.2 Session

* Regular session **09:00–13:30 Asia/Taipei**. Bars outside it (pre-open 08:30–09:00, any after-hours or fixed-price session 13:40–14:30) are dropped at normalisation and counted in the manifest; they are not stored in `tw_price_1m`.
* **Odd-lot** trading (intraday odd-lot sessions) and after-hours are excluded. If KBar cannot separate them, K1 records that, and reconciliation (§5) is the guard: volume outside tolerance quarantines the day.
* **Holidays and half days** come from the governed TW calendar (`fetch_holiday_calendar_payload`, `is_trading_day`). Bars on a non-trading day are rejected. A trading day with an early close is handled by an `expected_bars` override from the calendar record; absent that record the day is quarantined.
* Trading halts and limit-lock minutes can produce empty minutes. A missing minute is **not** forward-filled in storage; aggregation marks the bucket `partial` and strategies see the bar only when its coverage meets the rule in §5 (`partial` buckets are skipped, never imputed).

### 6.3 No look-ahead

* A bar is stamped `bar_start` and `bar_end`; its `bar_availability_ts` = max(`bar_end`, actual `fetched_at`, actual `reconciled_at`) as defined in §3. **Backdating is prohibited:** a bar fetched after the close must not be assigned `bar_end` (or any time earlier than its real fetch/reconciliation) for live or paper admission. A decision at time t may use only bars with `bar_availability_ts ≤ t`. For aggregated bars the whole bucket must have closed: the 09:00–09:05 bar is usable from 09:05, never earlier.
* Aggregated bars align to session start (09:00 buckets), never to wall-clock hours, and the last bucket of the day is truncated at 13:30 (60-minute buckets: 09:00, 10:00, 11:00, 12:00, 13:00–13:30 as a half bucket, flagged).
* Execution at the decision bar uses the **next** bar's open (backtest and paper), the same rule as the daily path; no fill at the signal bar's own close.
* The feature `min_availability_lag_days` becomes `min_availability_lag` with a unit (`days` | `minutes`); minute features default to 0 minutes beyond bar close.
* Overnight gaps: indicators with a lookback may span sessions only if the feature definition declares `cross_session = true`; the default is within-session (window resets at 09:00), because the open gap is a different regime.
* The daily official row for day D is available only after the official refresh; an intraday strategy must not read day D's daily OHLC during day D.

### 6.4 Historical replay versus live paper capability

| Mode | Data | Availability rule | Status |
| --- | --- | --- | --- |
| Historical replay / backtest / replication | reconciled `tw_price_1m` days | replay may use `bar_end` as the simulated decision clock **only inside a replay run**, labelled `replay`; never presented as live evidence | supported by K5/K6 |
| Live intraday paper (decisions during 09:00–13:30) | none today: KBar arrives ≈ 15:50 and needs reconciliation, so no bar of day D exists during day D | needs an authorised intraday feed | **`unavailable`** — `SignalDecisionUnavailable(reason=no_live_intraday_feed)` |
| Next-session paper (day D data decides, D+1 executes) | reconciled `tw_price_1m` day D | complete timeline below | supported by K7 as *delayed simulated settlement* |

**Next-session timeline** (all times Asia/Taipei; D = a trading day, D+1 = the next trading day from the governed calendar, so weekends/holidays are skipped):

| Step | Time | Event | Recorded field |
| --- | --- | --- | --- |
| 1 | D ≥ 15:50 | KBar for D published; K2 job fetches | `fetched_at` |
| 2 | after step 1 and after official daily row for D exists | K3 reconciles D; pass ⇒ visible | `reconciled_at`, `bar_availability_ts` |
| 3 | after `bar_availability_ts` of D, before D+1 08:55 | decision submission window: the producer reads D bars via `snapshots/latest?frequency=…` and emits a decision whose **execution target is the D+1 first regular bar (`bar_start` = D+1 09:00)** | `decision_time`, `execution_target_bar_start` |
| 4 | D+1 09:00–13:30 | no price is available (feed is post-close); the order sits `pending_settlement`. It is **not** filled at D's close, at any already-past D bar open, or at an estimate | — |
| 5 | D+1 ≥ 15:50, after K3 reconciles D+1 | settlement job observes the real D+1 09:00 bar open and fills the paper order at that price | `price_observed_at`, `settlement_mode = delayed_simulated` |
| 6 | immediately after step 5, and after the horizon bar is reconciled | grading: return from D+1 first-bar open to close of the horizon-th bar of D+1 (truncated at 13:30, flagged) | `graded_at` |

Rules: the fill is a **simulated settlement at a real, later-observed price**, labelled `delayed_simulated`, and is never counted as live-fill evidence or used to claim execution latency. If D+1 is not reconciled by D+2 08:55 the decision is closed `expired_no_price` (no fill, no grade, no substitute price). A decision submitted outside the step-3 window is rejected. Intraday positions are flat by D+1 13:25 (the horizon is within the D+1 session). Live-intraday and intraday-window scheduling stay disabled until an authorised feed exists (new operator decision and connector task; Shioaji out of scope).

## 7. How intraday strategies are backtested, graded, replicated, executed

No step may fall back to daily or synthetic data. A missing or quarantined window ends the run with a named reason.

* **Backtest (K5).** The engine takes the dataset by frequency (§6.1). Bars keyed by `(symbol, bar_start)` (not ISO date); returns annualised with `bars_per_year = 252 × bars_per_session(frequency)`; costs per fill (existing cost model, applied per round trip; intraday strategies are cost-dominated so the gate shows gross and net); no overnight position unless the recipe declares `holding = overnight`; positions must be flat by 13:25 by default. Alpha-template IC horizons for intraday templates are `1, 5, 15, 30 bars`, reported next to (not instead of) the daily set.
* **Grading (K7).** Today decisions at non-daily frequency are produced but `grading` is `None` (`paper_signal_producer.py` grading block). K7 gives each intraday decision a grading target: the return from the executed bar's open (the D+1 first bar in next-session mode, §6.4 step 5) to the close of the horizon-th bar (`decision_id_for_bar` keyed by `bar_start`), graded only after the horizon bar is available and reconciled (step 6). Daily grading is unchanged. A decision whose horizon crosses the session end is graded to 13:30 and marked `truncated`.
* **Replication gate (K6).** Windows and minimum samples are expressed in sessions and in trades (not days alone): a candidate needs ≥ 60 sessions of clean 1-minute history (≈ 3 months) and ≥ 300 trades in-sample, and ≥ 20 sessions / ≥ 100 trades out of sample, with the deflated threshold (design §10.3) counting every frequency and wrapper variant as a trial. Because only ~2 years exist, no walk-forward longer than 12 + 6 months is claimed. These numbers are proposals (§10-Q3).
* **Paper execution (K7).** The producer admits a decision only for a fully-closed, reconciled bar of the declared frequency whose `bar_availability_ts ≤` decision time (§6.4: with the KBar feed that means next-session paper only, following the six-step timeline; the next-bar-open rule maps to the D+1 09:00 bar observed in step 5); `_bar_identity` already keys non-daily by exact `event_time` and is kept; the daily-date normalisation stays for `1d`. Intraday-window scheduling (09:00–13:30, none after 13:25) is enabled only when a live feed exists (§6.4); otherwise live-intraday is `unavailable`. No data for the bar ⇒ `SignalDecisionUnavailable` with a reason, never a reused previous bar.
* **Evolution search (K8).** `bar_frequency` is immutable per persona (like `symbols`); the evolution loop searches parameters inside the declared frequency only, and trial counting includes the frequency. Tied to D1 (`EVOLUTION-AUTO-CONSUMER-SEARCH`).

## 8. Failure modes made explicit

| Event | Behaviour |
| --- | --- |
| FinMind 402 / quota | stop; resume next hour; alert; no other source |
| Token missing | `FinMindCredentialError`, task reports blocked; no placeholder data |
| KBar day disagrees with official day | quarantine (§5) |
| Official daily row not yet available | day stays `pending_reconciliation`, invisible to loaders |
| Conflicting duplicate minute row | quarantine day; never overwrite |
| Disk guard trips | stop with `disk_budget_exhausted`; other datasets untouched |
| Live intraday decision requested, no authorised live feed | `SignalDecisionUnavailable(no_live_intraday_feed)`; no after-close data used |
| Strategy declares a frequency with no reconciled window | `insufficient_clean_history`; no synthetic bars |

## 9. Implementation tasks (all `ajoe734/pantheon`; dependencies in the task store are authoritative)

Ids carry suffix `-20261111`; plan tasks C2/D1 keep their plan ids. Owners alternate Claude/Antigravity; reviewer is the other lane. DEV_PLAN §4 aliases K1–K8/W5 map 1:1 to the ids below.

| # | Task id | Depends on | Exact artifacts |
| --- | --- | --- | --- |
| K1 | `INTRADAY-KBAR-CONNECTOR-20261111` | `FINMIND-BROKER-BRANCH-ENABLE-20261111` | `services/source_ingestion/connectors/finmind_taiwan.py` (KBar dataset row, `FinMindTaiwanKBarAdapter`, `fetch_kbar`), `services/source_ingestion/connector_definitions.py` (connector `tw_price_1m`), `services/source_ingestion/connectors/__init__.py`, `services/source_ingestion/tests/test_finmind_kbar.py`, `services/source_ingestion/tests/test_finmind_kbar_availability.py`, `docs/deployment/evidence/INTRADAY-KBAR-CONNECTOR-20261111/evidence.json` (range-request, volume-unit, publication-time probes) |
| K2 | `INTRADAY-1M-STORE-BACKFILL-20261111` | `INTRADAY-KBAR-CONNECTOR-20261111` | `services/source_ingestion/intraday_store.py` (partitioned gz writer, manifest, idempotency, pruner, disk guard on `INTRADAY_STORE_ROOT`), `services/source_ingestion/intraday_backfill.py` (4,500/h limiter, resume, newest-first), `services/source_ingestion/active_universe.py` (job class for `tw_price_1m`), `services/source_ingestion/default_desired_state.json`, `services/source_ingestion/pipeline.py` (`persist_latest_market_snapshots` skips `tw_price_1m`), `services/source_ingestion/tests/test_intraday_store.py`, `services/source_ingestion/tests/test_intraday_backfill.py`, `services/source_ingestion/tests/test_pipeline_snapshot_dataset_isolation.py` (minute ingest leaves the daily latest close unchanged), `docs/deployment/evidence/INTRADAY-1M-STORE-BACKFILL-20261111/evidence.json` (hosted `df` of the store mount on `pantheon-dev-deploy`, per-symbol coverage) |
| K3 | `INTRADAY-DAILY-RECONCILE-20261111` | `INTRADAY-1M-STORE-BACKFILL-20261111` | `services/source_ingestion/intraday_reconcile.py` (reconcile + quarantine writer; returns per-day `ReconciliationResult`), `config/intraday_reconciliation.json`, `scripts/report_intraday_reconciliation.py` (read-only), `services/source_ingestion/tests/test_intraday_reconcile.py` (sets `reconciled_at`/`bar_availability_ts`; quarantined-day fixture; never writes `tw_price_daily`), `docs/deployment/evidence/INTRADAY-DAILY-RECONCILE-20261111/evidence.json` |
| K4 | `INTRADAY-FEATURE-AGGREGATION-20261111` | `INTRADAY-DAILY-RECONCILE-20261111` | `services/registry/factor_rule.py` (frequency-aware datasets, `min_availability_lag` unit), `services/registry/strategy_artifact.py` (allowed `bar_frequency` set, §6.1 table), `services/research/intraday_bars.py` (aggregation, buckets, `partial`, fail-closed loader), `services/control-plane/bff/persona_provisioning_coordinator.py`, `services/source_ingestion/requirement_state.py` (`LatestMarketSnapshotStore` keyed by `(symbol, dataset/frequency)`; `_point_from_record` rejects another dataset; `append_normalized_records` gains a `dataset` argument), `services/source_ingestion/routers/ingest_operations.py` (`snapshots/latest` accepts `frequency`, default `1d`), **`services/source_ingestion/intraday_snapshot_projection.py` (new; `project_reconciled_minute_snapshots(store, results)` — the only writer of minute snapshots: it takes only `pass` days from K3's `ReconciliationResult`, calls `LatestMarketSnapshotStore.append_normalized_records(..., dataset="tw_price_1m")` (the existing write entry reached from `pipeline.py:395`), and is invoked at the end of the K3 reconcile run in `intraday_reconcile.py`; K2's exclusion in `persist_latest_market_snapshots` is never removed)**, tests `services/source_ingestion/tests/test_snapshot_frequency_isolation.py`, **`services/source_ingestion/tests/test_intraday_snapshot_projection.py` (end-to-end ingest → reconciliation → `GET snapshots/latest?frequency=1m` returns the reconciled bar; a quarantined or `pending_reconciliation` day returns nothing; default `frequency=1d` results are byte-identical before/after; a frequency-keyed store that is simply empty does not satisfy the test)**, `services/research/tests/test_intraday_bars.py`, `services/registry/tests/test_strategy_artifact_bar_frequency.py`, `docs/deployment/evidence/INTRADAY-FEATURE-AGGREGATION-20261111/evidence.json` |
| K5 | `INTRADAY-BACKTEST-ENGINE-20261111` | `INTRADAY-FEATURE-AGGREGATION-20261111` | `services/research/vectorbt/adapter/vectorbt_adapter.py`, `services/research/alpha_templates/evaluator.py`, `services/research/tests/test_vectorbt_intraday.py` (no-look-ahead, `replay` label), `docs/deployment/evidence/INTRADAY-BACKTEST-ENGINE-20261111/evidence.json` |
| K6 | `INTRADAY-REPLICATION-GATE-20261111` | `INTRADAY-BACKTEST-ENGINE-20261111`, `REPLICATION-GATE-REAL-BACKTEST` (plan C2) | `services/research/replication/gate.py`, `services/research/replication/gate_config.py`, `services/research/replication/GATE_CONTRACT.md`, `services/research/replication/fixtures/recorded_backtest_1m_2330.json`, `services/research/replication/fixtures/recorded_backtest_1m_2330_2317.json`, `services/research/replication/tests/test_gate_intraday.py`, `docs/deployment/evidence/INTRADAY-REPLICATION-GATE-20261111/evidence.json` |
| K7 | `INTRADAY-PAPER-EXECUTION-GRADING-20261111` | `INTRADAY-FEATURE-AGGREGATION-20261111`, `INTRADAY-BACKTEST-ENGINE-20261111` | `services/execution/lean_runtime/paper_signal_producer.py` (`_market_input_for_binding` selects the snapshot by declared frequency via `snapshots/latest?frequency=`; availability-gated admission; step-3 submission window and `execution_target_bar_start`; intraday `grading`; `no_live_intraday_feed`), `services/execution/lean_runtime/intraday_settlement.py` (new; step-5 `delayed_simulated` settlement from the observed D+1 open, `expired_no_price`), `services/execution/lean_runtime/instrument_candidates.py` (session helper next to `is_trading_day`; D+1 resolution), `services/execution/lean_runtime/test_intraday_paper_grading.py` (non-daily decision graded; missing bar ⇒ `SignalDecisionUnavailable`; after-close bar not admitted before `bar_availability_ts`; **D decision is never filled at D close or a past D open; fill only after D+1 is reconciled; unreconciled D+1 ⇒ `expired_no_price`**; mixed daily/minute snapshot regression), `docs/deployment/evidence/INTRADAY-PAPER-EXECUTION-GRADING-20261111/evidence.json` |
| K8 | `INTRADAY-EVOLUTION-SEARCH-20261111` | `INTRADAY-REPLICATION-GATE-20261111`, `INTRADAY-PAPER-EXECUTION-GRADING-20261111`, `EVOLUTION-AUTO-CONSUMER-SEARCH` (plan D1) | mutation boundary = `EvolutionProgram.mutation_rules` (`services/evolution/models.py`) as validated and appended in `services/evolution/program_service.py` (`ProgramService`; the `mutation_rules` update path near line 1286): a rule touching `bar_frequency` is rejected; `services/evolution/seed_data.py` (`window` seeds stay frequency-declared); `FamilyTrialCounterStore` in `services/research/replication/gate.py` (frequency in the trial key); tests `services/evolution/tests/test_intraday_frequency_immutable.py`, `docs/deployment/evidence/INTRADAY-EVOLUTION-SEARCH-20261111/evidence.json` |
| W5 | `INTRADAY-HOSTED-ACCEPTANCE-20261111` | `INTRADAY-1M-STORE-BACKFILL-20261111`, `INTRADAY-DAILY-RECONCILE-20261111`, `INTRADAY-REPLICATION-GATE-20261111`, `INTRADAY-PAPER-EXECUTION-GRADING-20261111` | Human/Ops → Claude: on `pantheon-dev-deploy` ≥ 20 reconciled sessions with real provider/fetched/reconciled timestamps, a quarantined day with reason, store-mount `df`, one intraday persona run through the full §6.4 six-step timeline (decision D, `pending_settlement`, `delayed_simulated` fill from the real D+1 open, graded), live-intraday reporting `unavailable`; evidence `docs/deployment/evidence/INTRADAY-HOSTED-ACCEPTANCE-20261111/evidence.json` |

K7/W5 acceptance is next-session paper (§6.4 timeline) unless a live feed is authorised (§6.4). Critical path: K1 → K2 → K3 → K4 → K5 → K6/K7 → W5. K1/K2 can start now; K6 also waits for the replication task `C2` already in the plan.

## 10. Open questions for the operator (defaults used if unanswered)

* **Q1 Universe size.** Default 200 symbols (≈ 22 h backfill). More symbols scale requests linearly.
* **Q2 Reconciliation tolerance.** Default 0.1 %/1 tick price, 2 % volume, 95 % coverage; calibrated on real data by K3 and reported, not auto-widened.
* **Q3 Replication thresholds.** Default ≥ 60 clean sessions and ≥ 300 trades in-sample.
* **Q4 Retention.** Default 2 rolling years.
* **Q5 Odd-lot.** If KBar cannot separate odd-lot volume, accept the 2 % volume tolerance as the guard (default) or require a different source.

## 11. Unverified items

* KBar publication time (documented ≈ 15:50) must be confirmed by K1 from real `fetched_at` values.

* Whether `TaiwanStockKBar` accepts a date range (affects request count only).
* KBar volume unit and whether the closing-auction bar is present.
* Whether KBar history is available for the full two years for every active symbol (K2 reports per-symbol coverage).
* Whether the shared token's 6,000 requests/hour is enforced per token across datasets (assumed yes; hence the 25 % headroom).
* Early-close/half-day records in the governed calendar.
