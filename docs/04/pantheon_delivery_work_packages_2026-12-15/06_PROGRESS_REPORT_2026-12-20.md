# Pantheon 進度盤點報告 — 2026-12-20

[總索引](00_README.md) · [修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md) · [執行順序](05_EXECUTION_ORDER_AND_ACCEPTANCE.md)

## 結論

核心 owner、API 與多項修正已存在，但目前證據仍不足以宣稱「Persona 研究、策略入池、Paper 執行、學習回寫、Agora 操作」整條流程通過。接下來應完成既有 owner 的接線、統一讀值與正式發行產物，並在固定版本執行可重現驗證。

本報告沿用 12/15 工作包的 P／G／F／L／R 項目索引。索引不是新任務，原本「36 項、17 項需要新任務」是歷史盤點，不能拿來表示今天還有多少任務或已派多少工作。修正範圍、原 owner／canonical Task-ID、相依與驗收出口見 [07](07_REMEDIATION_TASKS_2026-12-20.md)。

<a id="sec-1"></a>

## 1. 查證時間與版本

本次狀態截點已同步至 **2026-12-20T23:58Z（2026-12-21 07:58，Asia/Taipei）**。程式碼、部署紀錄、已觀測到的 served pair 與 live TaskStore 快照分開記錄。

| 對象 | 固定版本／時間（UTC） | 證據與解讀 |
|---|---|---|
| Backend `origin/dev` | `9dc10d434080966a4714e828a3810659685c4a7a`（`release/v2026.12.20.14`） | [原始碼快照][be]；含 `#9092`–`#9097` |
| Frontend `dev` | `35dba1958d7e6d89ce339e0319f6aabd23fdd7dd` | [原始碼快照][fe]；未變動 |
| Dev Deploy 1（15:25Z 後） | BE `161b693b065ed9dd2e04114235eb14be74a482bd` ＋ FE `35dba1958d` | [run 50648033371][deploy-161b]（`16:06:35Z`–`17:22:56Z`，`success`） |
| Dev Deploy 2（15:25Z 後） | BE `b561beb637b97deffce722c1dbd08fa1ea0a0338` ＋ FE `35dba1958d` | [run 50657500134][deploy-b561]（`17:34:45Z`–`18:31:32Z`，`success`） |
| Dev Deploy 3（最新 served pair） | BE `b6f50fa84b7e6f2e4d63cf5e618f6032b06a3065` ＋ FE `35dba1958d` | [run 50667061333][deploy]（`19:04:03Z`–`20:04:07Z`，`success`） |
| 最新 state run `servedPair`／`probeRevision` | BE `b6f50fa84b7e6f2e4d63cf5e618f6032b06a3065` ＋ FE `35dba1958d` | [run 50673380577][state]／[artifact 17385710078][state-artifact]（`20:09:20Z` 產生） |
| 該 state run `checkoutRevision` | `9dc10d434080966a4714e828a3810659685c4a7a` | `#9095`（`34fc2287cf`）與 `#9097`（`9dc10d4340`）已在 checkout，但尚未進入上述 `servedPair` |
| 較前一次已完成 deploy（歷史基準） | BE `6db7a371a04b82b6962c41cb53f0f67a8041f6c4` ＋ FE `35dba1958d` | [run 50640263517][deploy-6db7]（`14:54:37Z`–`15:54:25Z`，`success`）；先前 `bc05d9e` 對應 [run 50630914889][previous-deploy] |

### Live TaskStore 關鍵狀態快照（2026-12-20T23:58Z）

- **`review`（1 張）：** `FIX-EVOLUTION-OWNER-SOURCES-20261221`（PR [#9099](https://github.com/ajoe734/pantheon/pull/9099)，`Codex2`／`Antigravity`）。
- **`review_approved`（5 張，含原 4 張與剛核准的 PR #9080）：**
  - `INTRADAY-DAILY-RECONCILE-20261111`（`Claude`／`Codex`）
  - `TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202`（`Antigravity2`／`Codex2`）
  - `CONSULT-CHAIR-EVIDENCE-DURING-ROUNDS-20261203`（`Claude`／`Codex`）
  - `PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203`（`Antigravity2`／`Codex`）
  - `DEV-FIX-69A8F96939B2BDAD`（`Antigravity`／`Codex`，PR [#9080](https://github.com/ajoe734/pantheon/pull/9080)，head `909392cc29`，`23:47:20Z` 核准，open 待 CI／integrator 合併）
- **`blocked`（2 張）：** `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208`（`Claude`／`Antigravity`）、`SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221`（`Codex`／`Claude`）。
- **已建立的補齊任務（`*-20261221`，21 張）：** `PERSONA-TOOL-P01-RECEIPT-WIRING-20261221`、`PERSONA-TOOL-P02-EXPERIENCE-WIRING-20261221`、`PERSONA-TOOL-P03-LIFECYCLE-PRODUCER-20261221`、`AGORA-PLATFORM-SOURCES-LOADER-20261221`、`PERSONA-DAY-DUE-WINDOW-FIX-20261221`、`ACCEPTANCE-NO-NATURAL-WAIT-PROBES-20261221`、`AGORA-PNL-LEDGER-FACTS-READERS-20261221`、`FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221`、`AGORA-LIBRARY-SEARCH-DIFF-BUDGET-20261221`、`SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221`（快照為 `blocked`）、`FE-PLUGIN-120-RELEASE-CATALOG-20261221`、`PAPER-SELL-TERMINAL-CI-INVENTORY-R01-20261221`、`BE-PLUGIN-120-REGISTRY-RELEASE-20261221`、`FUNDAMENTALS-GATE-RESIDUALS-P09-20261221`、`FE-STRATEGY-HEALTH-STATUS-MAP-20261221`、`FACTOR-CANCEL-UNIFICATION-G03-20261221`、`RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221`、`TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221`、`RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221`、`RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`、`DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221`（註：加上 `FIX-EVOLUTION-OWNER-SOURCES-20261221` 共 22 張 `*-20261221`）。

**判定規則：** `merged` 是程式已合併；`deployed` 需要 hosted 身分與 steady services 證據；`accepted` 需要該項確定性驗證通過。部署工作跑完或 workflow 呈綠色，不等於產品流程全部 accepted。[AGENTS 規則][agents]

<a id="sec-2"></a>

## 2. 已合併的修正，不再重派相同開發

| 既有 PR | 已合併內容（merge SHA／UTC） | 剩餘處理 |
|---|---|---|
| [#8994](https://github.com/ajoe734/pantheon/pull/8994) | 刪除 telemetry 的第二套 paper book 重算及其相關回補路徑 | 屬 L04。保留原 owner 的交付驗證；**不代表 L02 三處 Agora reader 已改好** |
| [#9071](https://github.com/ajoe734/pantheon/pull/9071) | 補池 probe 分頁讀 OODA | 最新 artifact 已不再是舊的 `response_too_large`；繼續查真正未閉合階段 |
| [#9073](https://github.com/ajoe734/pantheon/pull/9073)、[#9084](https://github.com/ajoe734/pantheon/pull/9084) | 拒絕互相矛盾的 L2 回答；保留重新抓取時仍有效的 deferred cards | 用固定情境驗證 yield、supersession、retry；不能要求研究一定產生合格策略 |
| [#9075](https://github.com/ajoe734/pantheon/pull/9075)、[#9087](https://github.com/ajoe734/pantheon/pull/9087) | Case-file relevance 回歸與失敗原因讀回 | 在包含修正的精確版本重跑，區分歷史案例與修正後輸入 |
| [#9082](https://github.com/ajoe734/pantheon/pull/9082) | Demand excerpt 的歸屬、可見性與讀回驗證 | 以具授權、能追溯至同 demand 的已知輸入驗證正反案例 |
| [#9081](https://github.com/ajoe734/pantheon/pull/9081)、[#9085](https://github.com/ajoe734/pantheon/pull/9085) | Discovery 週末 freshness 計算、搜尋 freshness 與成本證據 | `#9081` 是邏輯修正；`#9085` 主要為測試／證據 |
| [#9083](https://github.com/ajoe734/pantheon/pull/9083) | 補池的 Registry／approval／baseline trace | 以同一 attempt 的完整引用鏈驗證，不把 seed review 當完成註冊 |
| [#9086](https://github.com/ajoe734/pantheon/pull/9086) | Evolution／Research owner inputs 接進 workflow | workflow checkout 已使用準備參數，但本次 config 仍未配置；由 `FIX-EVOLUTION-OWNER-SOURCES-20261221`（PR #9099）接續 |
| [#9088](https://github.com/ajoe734/pantheon/pull/9088) | G01 的 approved-version resolver 統一 | **G01 已 merged。** F01 的 1.2.0 正式發行與 Registry 仍是另一項未完成義務 |
| [#9090](https://github.com/ajoe734/pantheon/pull/9090) | 開發任務恢復與 closeout tooling | 不能把 development tooling 正常當作產品功能 accepted |
| [#9092](https://github.com/ajoe734/pantheon/pull/9092) | `FIX-DISCOVERY-COMPILE-OUTCOMES-20261220`: commit rule outcomes atomically（`b561beb637`，`16:50:22Z`） | 已進 `servedPair` `b6f50fa84b`；重驗見 `DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221` |
| [#9093](https://github.com/ajoe734/pantheon/pull/9093) | `FIX-RD-CITED-TRUNCATION-20261220`: scope cited reads before pagination（`3441152deb`，`17:10:15Z`） | 已進 `servedPair` `b6f50fa84b`；`50673380577` 已得 `counts_complete=true` |
| [#9094](https://github.com/ajoe734/pantheon/pull/9094) | `FIX-POOL-TICKET-FOLLOWTHROUGH-20261220`: validate ticket receipts（`fe61a7665c`，`17:05:18Z`） | 已進 `servedPair` `b6f50fa84b`；追蹤 `persona-6507` `stalled:search_only` |
| [#9095](https://github.com/ajoe734/pantheon/pull/9095) | `FIX-CASE-EMPTY-SOURCE-20261220`: preserve empty Search outcomes（`34fc2287cf`，`18:25:14Z`） | 已在 `origin/dev` `9dc10d4340`，**尚未進 `servedPair` `b6f50fa84b`** |
| [#9096](https://github.com/ajoe734/pantheon/pull/9096) | `FIX-ISOLATED-PROFILE-INPUT-20261221`: Add optional isolated Persona inputs（`b6f50fa84b`，`17:35:14Z`） | 已進 `servedPair` `b6f50fa84b`；仍須配置合法隔離 Persona IDs |
| [#9097](https://github.com/ajoe734/pantheon/pull/9097) | `DEV-FIX-F6D54DC003C97F26`: bind TWSE for readmitted day projection（`9dc10d4340`，`18:45:15Z`） | 已在 `origin/dev` `9dc10d4340`，**尚未進 `servedPair` `b6f50fa84b`** |

重驗必須記錄所測的精確 `servedPair`／`probeRevision`；不得拿未部署的 `origin/dev` 修正去解釋舊 served run。

<a id="sec-3"></a>

## 3. 實際 state 驗收結果

最新 [run 50673380577][state] 的 [artifact 17385710078][state-artifact]（`servedPair` = BE `b6f50fa84b`／FE `35dba1958d`，`generatedAt` = `2026-12-20T20:09:20Z`）：**7 passed、5 failed、6 skipped；`acceptance = failed`**。前次歷史基準為 [run 50637468836][prev-state]／[artifact 17370816533][prev-state-artifact]（`bc05d9e`）。這是 18 個 probe 的觀測結果，不是專案完成率。

### 五個 failed：最新證據變化

| Probe | `50673380577` 原始證據 | 可執行的下一步 |
|---|---|---|
| `case-file-research-demand-evidence` | `after=2026-12-08T13:00:00+00:00`、`research_demands_citing_after_release=1`、`research_demands_citing_non_test_excerpt=0`；**明列 `citation_counts: {non_search: 2, redacted: 0, test: 0, unresolved: 0, visible: 0}`、`counts_complete=true`、`references_truncated=false`** | P07（`RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`）：在含 `#9093`／`#9095` 的精確版本追查 `non_search=2 / visible=0` |
| `case-file-research-evidence` | `case_files_from_new_composer=22`；`relevant=10`、`not_relevant=12`、`primary_reasons.unknown=12`（`detail_truncated=yes`） | P07（`RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`）：固定問題與語料驗證繁中／代碼／去重／無關內容矩陣 |
| `discovery-pipeline` | **`template_search` 已 `PASSED`（`reason=last_search_answered`，`latest_at=2026-12-18T10:16:44Z`，`attempts=73`，`outcome=completed`，`reason_code=run_budget_exhausted`）**；`governed_market_dataset`／`templates_evaluated`（171/182）／`gate_attempts`（5 completed, 0 passes）／`distillation_dead_letters`（unresolved=0）／`no_fallback_drafts` 均 PASSED；**僅 `hypothesis_cards:no_verified_hypothesis_card_last_24h` failed** | P08（`DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221`）：不再重報 `last_search_stale`；驗證 card yield 與 0 策略通過的邊界 |
| `evolution-research-owner-readback` | `reason=owner_capture_unconfigured`；AC1/2 缺 `research_export`，AC3/4/6 缺 `evolution_owner`／`postmortem_owner` | 已由 `FIX-EVOLUTION-OWNER-SOURCES-20261221`（PR #9099，`review`）接手；原鏈 `EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104` 保留 hosted 驗收 |
| `persona-pool-refill` | **僅 `persona-6507750312870d03a241` failed：`STALLED at registered reason=stalled:search_only`**（`demand=rd-796e24e24bf2055d3c42`、`action=create_research_ticket`、`match=psm-843f4e2a1fea8d3c`）；`persona-ee7112a829d38b9135ac` 為 `PENDING`（`search_only`、`candidate_count_0`） | P08（`DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221`）：追查 `persona-6507` `stalled:search_only` 與 ticket follow-through |

### 七個 passed：保留進度

- `daily-bars-volume`
- `paper-ledger-published-positions`
- `paper-parked-decision-superseded`
- `paper-risk-facts-available`
- `persona-tool-gap-intake-readback`
- `persona-tool-mcp-registration-readback`
- `persona-tool-profile-revision-readback`

後三項不能外推為 P01–P03 的量測、工具經驗與治理生產者都已接好。

### 六個 skipped：按實際原因承接

| Probe | 原始原因 | 交付處理 |
|---|---|---|
| `agora-viz-v22-hosted-acceptance` | **`evidence file absent: .../docs/deployment/evidence/AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208/evidence.json`**；五項 live assertions（`identity_parity`、`csp_baseline`、`lazy_bundle`、`agora_routes_fail_closed`、`storage_manifest_library_writer`）均 `passed`。**註（A4）：probe 回報 `owner=AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207`，與實際檢查的路徑及 live `blocked` 任務 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` 不一致** | F03：對齊 probe owner 與 live task，並補齊完整 10 journeys／13 領域矩陣 |
| `meeting-action-followthrough` | 未觀測到第一場會議 | L15：固定兩場會議 replay／隔離整合情境，後續自然觀察列 monitoring |
| `paper-corporate-action-quantity` | 沒有 held／parked 公司行動事件 | L15：公司行動 replay 驗證數量與冪等；自然事件列 monitoring |
| `paper-risk-journey` | 缺新的 governed decision、帶金額的 pre-broker refusal、broker position/cash 對帳 fill | L06：隔離 Paper 情境／可重現 replay 驗證三段關聯與金額 |
| `persona-member-book-official-open` | 三位都無 active members、`books_checked = 0` | L15／P08：以已知合格隔離案例驗證結算，並保留實際池狀態的監控 |
| `persona-risk-profile-change` | 未提供明確指定的隔離 Paper Persona IDs | `#9096` 已合入 `b6f50fa84b`，待原 owner 提供既有授權的隔離 IDs 後驗證；不能借用實盤或非隔離身份 |

### 12/20 新規則對驗收的影響

[AGENTS][agents] 已明定 **No Natural-Event Waiting Gates**。開發結案使用 unit／integration／replay／隔離模擬、獨立審查、必要 CI，以及需要時的 hosted deterministic probe 與精確版本服務健康證據。自然事件觀察保留為非阻塞營運監控。

因此本報告保留原始 7／5／6，不修改歷史 verdict；也不再以「等兩場自然會議／等公司行動／等自然成交」作為可確定性驗證工作的結案前置。具體落地見 `ACCEPTANCE-NO-NATURAL-WAIT-PROBES-20261221` 與 [07#no-natural-wait](07_REMEDIATION_TASKS_2026-12-20.md#no-natural-wait)。

<a id="sec-4"></a>

## 4. 讀碼確認的真實缺口（已修正 A1–A3）

| 工作項 | 固定版本（`9dc10d4340`）讀碼結果 | 正式修正方向 |
|---|---|---|
| P01 量測 receipts（A1） | `services/openclaw-gateway-adapter/persona_tool_broker.py`（L5692、L5990）**已附 `measurement`**，`services/persona/persona_cycle_controller.py`（L1861、L1887）**已讀 `c["measurement"]` 與 `tool_measurements_summary`**；**真正缺口是無任何 production caller 呼叫 `measurement_owner.record_receipts`（`tool_usage_measurements.py:1297`）或 `POST /api/personas/{persona_id}/tool-measurements/receipts`（`:1643`，僅測試呼叫）** | `PERSONA-TOOL-P01-RECEIPT-WIRING-20261221`：將既有 broker receipt 接回 `record_receipts`／API |
| P02 工具經驗（A2） | **reader 與 writer 分離：** `observe_tool_experiences`（`persona_cycle_controller.py` L2516–L2571）**已有 `read_canonical_tool_experiences_http` fallback**；**僅 `write_tool_experiences`（L2616–L2625）因 `services/control-plane/persona/main.py:336` 未注入 `tool_experience_writer` 而回 `None`**。另 `POST /api/personas/{persona_id}/tool-experiences/synthesize`（`tool_experience.py:1444`）無任何 production caller（僅測試呼叫） | `PERSONA-TOOL-P02-EXPERIENCE-WIRING-20261221`：於 `main.py:336` 注入 writer 並接通 `/synthesize` |
| P03 治理建議（A1） | **無任何 production caller 呼叫 `POST /api/personas/{persona_id}/tool-lifecycle/recommendations`（`services/persona/tool_lifecycle_governance.py:1294`，僅測試呼叫）** | `PERSONA-TOOL-P03-LIFECYCLE-PRODUCER-20261221`：補齊治理建議 producer 與回件 |
| P06 Agora 來源（A3） | `default_desired_state.json` 有 `platform_sources`；**`services/source_ingestion/connectors/agora_owner.py:1073` 已有 `load_agora_platform_source_desired_state()`**（目前僅測試呼叫），但 `controller_worker.py` 未呼叫該 helper | `AGORA-PLATFORM-SOURCES-LOADER-20261221`：在既有 `controller_worker.py` 直接重用該 loader |
| G02 Library 寫入 | `_reindex_asset` 遍歷全部 releases；fixture 計的是 asset 總列數 | `AGORA-LIBRARY-SEARCH-DIFF-BUDGET-20261221`：改以單次 mutation 的實際 changed rows／bytes |
| L02 三個 Agora PnL reader | `interaction/provider.py`、`performance/service.py`、`trading_room/paper_book_readback.py` 仍讀頂層 `realized_pnl` | `AGORA-PNL-LEDGER-FACTS-READERS-20261221`：統一讀 `ledger_book.account_facts` |
| F01 Plugin 1.2.0 | FE 正式 catalog／loader 只有 1.0／1.1；BE release registry 仍只有 v1–v4 | `FE-PLUGIN-120-RELEASE-CATALOG-20261221`、`BE-PLUGIN-120-REGISTRY-RELEASE-20261221` |
| F05 健康標籤 | `StrategyPerformancePage.tsx:239` 的 `healthClass` 先比 `includes("healthy")`／`includes("available")` | `FE-STRATEGY-HEALTH-STATUS-MAP-20261221`：改為明確狀態對照 |

P09、P10、R01、G03、L01、L09 已各自建立對應 `*-20261221` canonical 任務（見 [§1](#sec-1)），開工由各任務 owner 依最新程式碼驗證。

<a id="sec-5"></a>

## 5. 儲存與容量：12 red + 61 warnings（已修正 A6）

[storage run 50606980900][storage]／[artifact 17358581925][storage-artifact]，採集於 **2026-12-20T09:21:57Z（17:21:57 台北）**。量測 397 個 manifest entries 中的 109 個，共 **73 筆 findings = 12 red + 61 warnings**。

### 12 項 red

| 容量超標項目 | 實際 bytes | 上限 bytes | 原 owner／承接 |
|---|---:|---:|---|
| `distill_job_queue.jsonl` | 923,766,784 | 100,000,000 | `RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221` |
| `public.telemetry_events` | 5,868,077,056 | 5,000,000,000 | `TELEMETRY-EVENTS-RETENTION-14D-20261125`；**`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved`** |
| `reconciliation_drift.work_claims` | 68,542,464 | 50,000,000 | `RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` |

另外 5 項為 `orphan_temp_files`（paper-performance、incidents、reconciliation-drift、evolution、governance，合計 16 個檔案），4 項為 `unreadable_data_mount`（MinIO exit 127；source-ingest、telemetry、training-session exit 124），均歸 `RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` 與原 writer owners。

### 61 項 warnings（完整分類）

| Finding 類型 | 筆數 | 重要實例與數據 |
|---|---:|---|
| `unknown_state_file` | 50 | **`/data/runtime/paper-performance`：529,149,579 bytes（約 529 MB）、61 檔**；另含 `/data/reconciliation-drift`（73.5 MB、12 檔）與多筆 `/data/source-ingest/market_data_store/raw/...` |
| `unbounded` | 5 | **`/data/search/search-materialize.jsonl`：60,847,439 bytes（約 60.8 MB，`compose:search`）**；另含 `search-index.jsonl`（249 KB）、`search-pipeline.jsonl`（359 KB）、`research.research_notes`（90 KB）、`research.research_tickets`（180 KB） |
| `memory_limit_missing` | 2 | `dev-paper-principal-issuer`（peak 33.9 MB）、`minio`（peak 203.8 MB） |
| `memory_peak_near_limit` | 2 | `retrieval-postgres`（100.0%）、`strategy-distillation-worker`（100.1%） |
| `memory_limit_reached` | 1 | `strategy-distillation-worker`（limit 671,088,640、peak 671,670,272、`max_events=3076`） |
| `collection_stage_incomplete` | 1 | `docker_system_df`（exit 124、timeout 25s） |

source-ingest 所在檔案系統可用 **70,733,217,792 bytes（約 70.7 GB）**，高於 21,474,836,480 bytes 下限；但「預估剩餘工作量的 10 倍空間」條件本次未量測。不能以磁碟餘量宣稱全部容量預算通過。

<a id="sec-6"></a>

## 6. 重複流程與廢碼處置

已合併的刪除保留成果：

- Backend [#8943](https://github.com/ajoe734/pantheon/pull/8943)：17 個無 caller 函式、2 個常數、3 個 import。
- Frontend [#1241](https://github.com/ajoe734/execute-plans/pull/1241)：40 個未用模組、3 個退休主機 workflow、16 個直接 dependency。刪 workflow 後仍必要的 5 項驗收與 5 項防護由 F04（`FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221`）承接。
- Telemetry [#8994](https://github.com/ajoe734/pantheon/pull/8994)：L04 的第二套帳本重算刪除已 merged。

詳細刪除登錄與保留入口見 [04](04_ENTRYPOINT_AND_DELETION_REGISTER.md)。

<a id="sec-7"></a>

## 7. 舊報告與 PR 的正確關係（已修正 A5）

- **[#8847](https://github.com/ajoe734/pantheon/pull/8847) 為 closed、未 merged。**
- [#8890](https://github.com/ajoe734/pantheon/pull/8890) 也是 closed、未 merged。
- [#8928](https://github.com/ajoe734/pantheon/pull/8928) 在讀回時仍 open、未 merged；其文件與刪碼內容已有後繼交付，不應再次整包合併。
- [#8946](https://github.com/ajoe734/pantheon/pull/8946) 是已 merged 的 12/15 正式工作包；本次直接更新既有 PR [#9091](https://github.com/ajoe734/pantheon/pull/9091) 延續同一資料夾。
- **Intraday PR [#9080](https://github.com/ajoe734/pantheon/pull/9080)（A5 修正）：屬於 `DEV-FIX-69A8F96939B2BDAD`**（`Antigravity`／`Codex`，head `909392cc29`，已於 `2026-12-20T23:47:20Z` **`review_approved`**，仍 open 待 CI／integrator 合併），**不是 `INTRADAY-KBAR-CONNECTOR-20261111`**。原 `INTRADAY-DAILY-RECONCILE-20261111` 亦已 **`review_approved`**；`INTRADAY-HOSTED-ACCEPTANCE-20261111` 為 `todo`。
- **Evolution PR [#9099](https://github.com/ajoe734/pantheon/pull/9099)：** 屬 `FIX-EVOLUTION-OWNER-SOURCES-20261221`（`Codex2`／`Antigravity`，目前 `review`）。

<a id="sec-8"></a>

## 8. 更正先前文字判讀

1. `persona_tool_broker.py` 位於 `services/openclaw-gateway-adapter/persona_tool_broker.py` 且已附 `measurement`；P01／P03 真正缺口是零 production caller 呼叫 `record_receipts` 與 `/tool-lifecycle/recommendations`（A1）。
2. P02 `observe_tool_experiences` 已有 HTTP fallback，僅 writer 未於 `main.py:336` 注入，且 `/synthesize` 無 caller（A2）。
3. P06 `agora_owner.py:1073` 已有 `load_agora_platform_source_desired_state()` 可直接重用（A3）。
4. F03 `probe:agora-viz-v22-hosted-acceptance` 回報 owner `20261207`，與 live `blocked` 任務 `20261208` 不一致（A4）。
5. PR #9080 屬 `DEV-FIX-69A8F96939B2BDAD`（`review_approved`），非 `INTRADAY-KBAR-CONNECTOR-20261111`（A5）。
6. Storage artifact `17358581925` 除 12 red 外另有 61 warnings（含 `paper-performance` 529 MB 與 `search-materialize.jsonl` 60.8 MB）；`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved`（A6）。
7. `07` F04／F05 的 problem-register 名稱必須對齊實際列（RC4 `WP4.6`／`Hosted write-proof` 與 RC6 `The Agora strategy performance page shows an unavailable source in green`）（A7）。
8. `#9084` 修 deferred cards 錯誤跳過；`#8994` 不等於 L02 reader；`#9088` 不等於 F01 正式發行；缺自然樣本改列非阻塞監控，不得把 `skipped` 偷改 `passed`。

<a id="evidence"></a>

## Evidence

本次方法：讀取固定版本原始碼、PR metadata、deploy／state workflow artifacts 及 canonical live TaskStore 快照；沒有登入 hosted 主機或重新執行產品測試。

| 證據 | 不可變識別／取得方式 |
|---|---|
| 最新 State verdict ZIP | [run 50673380577][state]／[artifact 17385710078][state-artifact]；SHA256 `6a63a91323e16ddeedcc98614fc337953ab4e290a738aa0db500f307fac9451e` |
| 前次 State verdict ZIP（歷史） | [run 50637468836][prev-state]／[artifact 17370816533][prev-state-artifact]；SHA256 `6d6b70c9756cfbbc446dba0ad2011d3928d727da502c152dd6e2ce4b71ceab60` |
| Storage ZIP | [run 50606980900][storage]／[artifact 17358581925][storage-artifact]；SHA256 `b8f5753347cc567bded14a802704b0c2ae2597b18d3f29e79dd3440209a8fba9` |
| BE source | 本文 [be][be]（`9dc10d434080966a4714e828a3810659685c4a7a`） |
| FE source | 本文 [fe][fe]（`35dba1958d7e6d89ce339e0319f6aabd23fdd7dd`） |
| 現行交付規則 | [AGENTS][agents]；delivery states 與 12/20 No Natural-Event Waiting Gates |

[be]: https://github.com/ajoe734/pantheon/tree/9dc10d434080966a4714e828a3810659685c4a7a
[fe]: https://github.com/ajoe734/execute-plans/tree/35dba1958d7e6d89ce339e0319f6aabd23fdd7dd
[agents]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/AGENTS.md
[state]: https://github.com/ajoe734/pantheon/actions/runs/50673380577
[state-artifact]: https://github.com/ajoe734/pantheon/actions/runs/50673380577/artifacts/17385710078
[prev-state]: https://github.com/ajoe734/pantheon/actions/runs/50637468836
[prev-state-artifact]: https://github.com/ajoe734/pantheon/actions/runs/50637468836/artifacts/17370816533
[storage]: https://github.com/ajoe734/pantheon/actions/runs/50606980900
[storage-artifact]: https://github.com/ajoe734/pantheon/actions/runs/50606980900/artifacts/17358581925
[deploy]: https://github.com/ajoe734/pantheon/actions/runs/50667061333
[deploy-b561]: https://github.com/ajoe734/pantheon/actions/runs/50657500134
[deploy-161b]: https://github.com/ajoe734/pantheon/actions/runs/50648033371
[deploy-6db7]: https://github.com/ajoe734/pantheon/actions/runs/50640263517
[previous-deploy]: https://github.com/ajoe734/pantheon/actions/runs/50630914889
