# 修正工作項目與驗收出口 — 2026-12-20

[總索引](00_README.md) · [盤點報告](06_PROGRESS_REPORT_2026-12-20.md) · [執行順序](05_EXECUTION_ORDER_AND_ACCEPTANCE.md)

## 使用方式與任務權威

本文件更新既有工作包，供各 owner 接手；P01 等是穩定文件索引。已於 canonical TaskStore（2026-12-20T23:58Z 快照）確認的補齊任務 ID（`*-20261221` 與 `FIX-EVOLUTION-OWNER-SOURCES-20261221`）列於各節，**不得照表重複另開同義任務**。本文件 PR 本身不修改 TaskStore 狀態。

每項先分清楚：程式缺口、部署／配置差異、確定性驗證缺口、非阻塞監控。原 01／02／03 中的 API 契約、資源上限、租戶／權限界線仍保留；日期、PR 狀態、舊「需要新任務」、archived `blocked` 與自然事件等待條件均已失效，由本次更新覆蓋。

證據基準為 BE `origin/dev` `9dc10d434080966a4714e828a3810659685c4a7a`（最新 served pair BE `b6f50fa84b7e6f2e4d63cf5e618f6032b06a3065`）、FE `35dba1958d7e6d89ce339e0319f6aabd23fdd7dd`；狀態與資源 artifact 的版本、時間及 digest 見 [06 報告](06_PROGRESS_REPORT_2026-12-20.md#evidence)。

<a id="no-natural-wait"></a>

## 必先修正：驗收規格不再等待罕見自然事件

**承接任務：** `ACCEPTANCE-NO-NATURAL-WAIT-PROBES-20261221`（跨原 RC2 WP2.1／WP2.3 各 probe owner，涵蓋 P04、P07、F03、L05–L08、L15；沒有第二個驗收 dispatcher）。依 [12/20 AGENTS 規則][agents] 調整，不重開新的「自然證據任務」。

**要修改的內容：**

1. 在既有 acceptance runner、`.github/workflows/dev-state-probes-acceptance.yml` 與各任務 AC 中，明確記錄確定性案例、輸入來源、預期結果、對應 service／FE／BE SHA。
2. 可用既存合法樣本 replay；需要構造情境時在隔離測試環境標示 simulation／fixture。hosted 僅在原權限範圍跑必要的 deterministic probe，不動真實資金或借用其他租戶。
3. 把「缺兩場自然會議／沒有公司行動／等待帶持倉換 binding」從開發阻塞移至營運 monitoring；保留原始自然觀察結果與未適用原因。
4. workflow summary 同時呈現執行是否成功與 probe 真正 verdict。不可把 advisory exit 0、skipped 或沒有樣本寫成 accepted。
5. 缺 authorized owner input、隔離 Persona ID、契約或正式 artifact 的項目仍要具體列出，不能藉此規則忽略。
6. 若原 deterministic evidence 已足夠，原 owner 可據此結案；若缺可執行驗證，補在原任務。

**驗收：** 固定輸入重跑結果可重現；負案例能失敗；自然事件缺席不阻塞已完成確定性驗證的任務；exact-version／服務健康與原始歷史 verdict 均保留。

<a id="p01-p03"></a>

## P01／P02／P03：Persona 工具量測、經驗與治理接線

**建議順序：P01、P02 優先；P03 隨後。** 原類別 RC2「Same persona tool chain (R1), instance 2026-12-15: the three P3 owners are merged but nothing calls them」。完整契約見 [01](01_PERSONA_RESEARCH_TASKS.md)。

<a id="p02"></a>

### P02：production writer 與下一輪 recall

**Canonical Task-ID：** `PERSONA-TOOL-P02-EXPERIENCE-WIRING-20261221`

**已確認缺口（A2 修正）：** **reader 與 writer 分離**——`observe_tool_experiences`（[`services/persona/persona_cycle_controller.py`][persona-controller] L2516–L2571）**已有 `read_canonical_tool_experiences_http` fallback**；**僅 `write_tool_experiences`（L2616–L2625）因 [`services/control-plane/persona/main.py:336`][persona-main] 建立 `CycleOwners(PERSONA_OWNER_API.state.persona_owner, _pool_store(), env=env_view)` 時未注入 `tool_experience_writer` 而回 `None`**。另 `POST /api/personas/{persona_id}/tool-experiences/synthesize`（`services/persona/tool_experience.py:1444`）無任何 production caller（僅測試呼叫）。

**檔案範圍：**

- `services/control-plane/persona/main.py`
- `services/persona/persona_cycle_controller.py`
- `services/persona/tool_experience.py`、`services/persona/write_owner.py`
- 同模組既有 tests；不新建第二經驗 store。

**實作工作：**

1. 在 `main.py:336` 沿既有 owner port／組態注入 `tool_experience_writer`（保留 reader 既有 HTTP fallback，並確認生產環境配置），保留租戶、Persona、profile revision 與工具 receipt 的歸屬。
2. 接通 `POST /api/personas/{persona_id}/tool-experiences/synthesize` 的正式 caller，在成功、失敗、拒絕與 timeout 都有明確 receipt disposition 後寫入 experience；同 receipt 重送應冪等。
3. 下一輪依同 Persona 與授權範圍 recall，讓工具選擇使用經驗；讀取不可用須保留可追溯原因，不能靜默假裝已學習。
4. 刪除被取代的 local fallback 之前，核對 caller 與歷史資料 reader。

**驗收：** 啟動組態測試證明 production writer port 非空；固定成功／失敗 receipts 經完整 owner integration 後，可在下一輪追到相同 experience；跨 Persona／tenant 的隔離負案例通過；重試不重複寫。

**資源：** 沿原 P02 的保留與上限；回交單次 records／bytes、日增長、重試上限、cleanup 與 storage-manifest 對應。

<a id="p01"></a>

### P01：工具 receipts 進入既有 measurements owner

**Canonical Task-ID：** `PERSONA-TOOL-P01-RECEIPT-WIRING-20261221`

**已確認缺口（A1 修正）：** 正確路徑為 [`services/openclaw-gateway-adapter/persona_tool_broker.py`][tool-broker]。broker L5692／L5990 **已附 `measurement`**（`TOOL_RECEIPT_MEASUREMENT_SCHEMA_VERSION`、`classify_tool_outcome`），controller [`services/persona/persona_cycle_controller.py`][persona-controller] L1861（`c["measurement"]`）／L1887（`tool_use["tool_measurements_summary"]`）**已讀**；**真正缺口是無任何 production caller 呼叫 `measurement_owner.record_receipts`（`services/persona/tool_usage_measurements.py:1297`）或 `POST /api/personas/{persona_id}/tool-measurements/receipts`（`:1643`，僅測試呼叫）**。

**範圍：** `services/openclaw-gateway-adapter/persona_tool_broker.py`、`services/persona/tool_usage_measurements.py`、controller／startup、native plugin 的既有 receipt 邊界。

**工作：** 將既有 broker receipt 接回 `measurement_owner.record_receipts` 或 `POST /api/personas/{persona_id}/tool-measurements/receipts`；盤清 request／receipt／measurement 歸屬；去除重複聚合與無 caller 的替代摘要。MCP 與 native adapter 共用既有 broker／receipt 模型。

**驗收：** 固定成功、拒絕、timeout、重送 receipts 有正確計數與成本；同 receipt 不重算，失敗不被記成功；輸入可追到原工具操作。API 單獨測試通過不足以證明 production 已接線。

<a id="p03"></a>

### P03：治理建議 producer 與回件

**Canonical Task-ID：** `PERSONA-TOOL-P03-LIFECYCLE-PRODUCER-20261221`

**已確認缺口（A1 修正）：** **無任何 production caller 呼叫 `POST /api/personas/{persona_id}/tool-lifecycle/recommendations`（`services/persona/tool_lifecycle_governance.py:1294`，僅測試呼叫）**。

**範圍：** `services/persona/tool_lifecycle_governance.py`、`services/persona/tool_profile_revisions.py`、controller／write_owner。

**工作與驗收：** 用可追溯量測形成 recommendation 並呼叫上述既有 route，沿治理 owner 回件到 profile revision；以批准、拒絕、過期、重試的固定 replay 驗證。生產者不能自批自放權；拒絕不啟用、重送不重複啟用。依原契約移除確定失去 caller 的分歧分支，不另造第二治理入口。

<a id="p06"></a>

## P06：Agora 平台來源要能被實際載入

**Canonical Task-ID：** `AGORA-PLATFORM-SOURCES-LOADER-20261221`

**既有類別：** RC2「The Agora platform source is declared but never scheduled」。

**證據（A3 修正）：** [default_desired_state.json][source-default] 有 `platform_sources`；**[`services/source_ingestion/connectors/agora_owner.py:1073`][agora-owner] 已有 `load_agora_platform_source_desired_state()`**（目前僅測試呼叫），但 [controller_worker.py][source-loader] 只從 `personas/data/items` 取資料，未重用該 helper。

**範圍：** `services/source_ingestion/controller_worker.py`、`default_desired_state.json`、`connectors/agora_owner.py`、`connector_definitions.py`、既有 controller tests 及必要 storage-manifest 欄位。

**實作工作：**

1. **直接重用 `agora_owner.py:1073` 既有 `load_agora_platform_source_desired_state()`**，在 `controller_worker.py` 合併 platform 與 Persona desired state，不另建第二套 loader。
2. 依既有 stable source key 去重，保持來源 enable／disable、owner 更新及設定錯誤的明確處置。
3. 由原 scheduler 排程 connector，保留公開／私有內容的授權邊界；不另建 Agora 專用 scheduler。
4. 分別核對 source ingestion → distillation／seed materialization 的真 caller；`agora_seed_bridge.py` 未接線不能直接視為死碼，先確認它承接的產物種類。

**驗收：** default-only、owner-only、合併、重複、disabled、非法設定、無權限內容均有固定 integration 案例；平台來源恰好排程一次，關閉後停止；來源 ID、receipt 與下游 seed 可以追溯。

**資源／刪除：** 沿現有 cadence 與 source 配額量測；若兩條轉換承接不同產物則保留。

<a id="p07"></a>

## P07：Research 引用、問題相關性與 owner 讀回

**既有類別：** RC4「case-file research evidence is repaired one symptom at a time」；不得為同一 case-file 症狀另建一套檢索。

### Demand 與 case-file

**Canonical Task-ID：** `RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`

**狀態：** `#9075`、`#9082`、`#9087`、`#9093`（`servedPair` 已含）、`#9095`（在 `9dc10d4340`，尚未部署）已 merged。最新 run `50673380577`（見 [報告 §3](06_PROGRESS_REPORT_2026-12-20.md#sec-3)）明確回報 `citation_counts: {non_search: 2, redacted: 0, test: 0, unresolved: 0, visible: 0}`、`counts_complete=true`、`references_truncated=false`；`case-file-research-evidence` 為 `relevant=10`、`not_relevant=12`。

**工作：**

1. 在包含 `#9093`／`#9095` 的精確 SHA 重驗，追查 `non_search=2 / visible=0` 的根因。
2. 固定問題與授權語料，覆蓋繁中公司名、股票代碼、不同頁面、重複 excerpt、無關頁面、缺項與不可見來源。
3. Demand／tenant／Persona／snapshot／excerpt 必須屬同一條鏈；區分真正無引用、權限遮蔽與歸屬錯誤。
4. 歷史不相關案例另保留，不拿它們累積的總數代替修正後 deterministic cohort。

**驗收：** 有效引用可讀回且確實與問題相關；無效／跨範圍引用失敗或明確 unavailable；reason 在輸出截斷前仍可見；用同一輸入可重現。

### Evolution／Research owner inputs

**Canonical Task-ID：** `FIX-EVOLUTION-OWNER-SOURCES-20261221`（PR [#9099](https://github.com/ajoe734/pantheon/pull/9099)，目前 `review`；原鏈 `EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104` 保留 hosted 驗收）。

**狀態：** `#9086` 已接 workflow；`50673380577` 仍回報 `owner_capture_unconfigured`。AC1／2 缺 `research_export`；AC3／4／6 缺 `evolution_owner`／`postmortem_owner`。

**工作與驗收：**

- 由原鏈配置既有授權的 capture／export、tenant ID 與 owner read endpoints；憑證只留原 secret／config 管道，不寫進報告。
- 沿既有 probe 檢查 `RESEARCH_ALPHA_OWNER_CAPTURE`／export 及 `EVOLUTION_RECOUNT_*` 輸入，資料必須與同一服務版本／租戶相符。
- 回交 AC1／2／3／4／6 各自結果。僅增加 workflow 參數或只等待下次部署，均不算完成配置缺口。

<a id="p08"></a>

## P08：Discovery 到 Registry／補池的完整鏈

**Canonical Task-ID：** `DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221`

**既有類別：** RC2 discovery 與 pool-cycle 類別。已有修正 `#9071`、`#9073`、`#9081`、`#9083`、`#9084`、`#9085`、`#9092`、`#9094`、`#9096`；不重寫同一修正。

**最新狀態（`50673380577`）：** `discovery-pipeline` 的 **`template_search` 已 PASSED**（`last_search_answered`），僅 `hypothesis_cards:no_verified_hypothesis_card_last_24h` failed；`persona-pool-refill` **僅 `persona-6507750312870d03a241` failed**（`STALLED at registered reason=stalled:search_only`，`demand=rd-796e24e24bf2055d3c42`、`action=create_research_ticket`、`match=psm-843f4e2a1fea8d3c`），`persona-ee7112a829d38b9135ac` 為 `PENDING`（`search_only`、`candidate_count_0`）。

**工作：**

1. 用固定時間驗證週五→週日→週一 freshness；Discovery 修正不自動代表 L01 Persona Day 的日曆已修正。
2. 用已知通過、研究未通過、needs_data、timeout、預算耗盡輸入驗證 demand → search → evaluation 的不同結果。0 策略通過是可接受的研究輸出。
3. 追查 `persona-6507` 的 `stalled:search_only` 與 ticket receipt follow-through，對合格隔離案例追到同一 attempt 的 Registry／approval／baseline／candidate visibility／admit／publish／runtime。
4. 補池 probe 的分頁、上限、去重、輸出截斷保留邊界。
5. 驗證 refetch／supersession 不會錯誤略過已驗證的 deferred card，也不重複產生相同卡片。

**驗收：** 固定合格案例可完整追溯，固定失敗案例停在正確階段；重試與重啟不重複建 demand／卡片／publication。實際三位 Persona 的空池另做營運監控。

**資源：** 沿既有 search／compiler／pool 預算；回交 calls、候選數、wall time、response bytes 上限。

<a id="g01"></a>

## G01／F01／F02／F03：正式 Plugin 發行與整合驗證

### G01：保留已合併成果

[#9088](https://github.com/ajoe734/pantheon/pull/9088) 已 merged。原 `AGORA-VIZ-R2-G01-APPROVED-VERSION-STATUS-20261220` 的共同 resolver 為後續唯一版本解析入口。不再開「重寫 approved_versions resolver」任務。

<a id="f01"></a>

### F01：candidate-funnel-bars 1.2.0 正式發行

**Canonical Task-IDs：** `FE-PLUGIN-120-RELEASE-CATALOG-20261221`、`BE-PLUGIN-120-REGISTRY-RELEASE-20261221`

**原 RC4 Agora v2.3 類別。** [catalog][catalog]／[loader][loader] 仍只有正式 1.0／1.1，[Registry release][registry] 仍 v1–v4。G01 已解除原始碼前置，不表示 F01 已發行。

**範圍與產物：**

- FE（`ajoe734/execute-plans`）：`docs/contracts/agora/widget-plugin-catalog.v1.json`、reviewed module 與 `src/agora/plugins/loaderMap.generated.ts`。
- BE：`services/control-plane/specs/agora/widget_registry.release.json` 與既有 Registry 發行流程。

**工作與驗收：** 完成真實 D1 獨立審查；明定 source 與 emitted artifact graph 的身分及可重現 build；產出不可變後繼 Registry 與完整 pin；消費 `#9088` resolver。錯版本／錯 digest／不符 ABI 被拒絕；install、reload、upgrade、rollback、revoke 後前後端 pin／context revision 一致。

<a id="f02-f03"></a>

### F02／F03：同一組版本的完整 user journeys

**原任務：** `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208`（live `blocked`，`Claude`／`Antigravity`）。F02 不另開單；沿原 [02 的 10 journeys／13 領域矩陣](02_AGORA_FRONTEND_TASKS.md)。

**A4 修正（owner 不一致）：** `probe:agora-viz-v22-hosted-acceptance` 在 `50673380577` 回報 **`"owner": "AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207"`**，但實際檢查的路徑是 `docs/deployment/evidence/AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208/evidence.json`，與 live `blocked` 任務 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` 不一致。須對齊 probe owner 欄位與實際任務，並在同一 served pair 補齊完整 `evidence.json`。

**工作與驗收：** F01 發行、G02 budget 決策及必要實作就緒後，在同一 served FE／BE pair 執行既有 runner，逐列留下輸入、權限、預期、實際與證據。五個 live assertions 通過不等於整個 program 通過。

<a id="g02"></a>

## G02：Library 搜尋投影的實際 mutation 預算

**Canonical Task-ID：** `AGORA-LIBRARY-SEARCH-DIFF-BUDGET-20261221`

**原 RC4 Agora v2.3 類別。** [library_service.py][library-service] 的 `_reindex_asset` 仍遍歷全部 releases；[fixture][library-fixture] 的 `search_row_changes_per_mutation` 計的是 asset 總列數，沒有量出該操作實際變更。

**必須先得到的設計產物：** 明確解決「最多 20 revisions」與「單次 8 列／16 KiB」在刪除／撤權上的衝突；不得默默放寬預算或把即時撤權改成延後清理。

**檔案：** `library_service.py`、`library_repository.py`、`library_budgets.py`、`test_library_normalized_pg.py`、既有 fixture 與 storage-manifest 的 Library 項目。

**驗收：** 各操作都能說明 changed rows／bytes 並符合已定案預算；超限不部分提交；撤權立即生效；重試冪等；不引入第二 index store。

<a id="l02"></a>

## L02／L03／L04：帳本事實與三處 Agora 讀值

### L02：仍須修改三個 consumer

**Canonical Task-ID：** `AGORA-PNL-LEDGER-FACTS-READERS-20261221`

**原 RC4 WP4.4「the paper book is calculated twice」的 Agora residual。** 三處仍讀頂層 `realized_pnl`：

1. [interaction/provider.py][pnl-interaction]
2. [performance/service.py][pnl-performance]
3. [trading_room/paper_book_readback.py][pnl-book]

**工作與驗收：** 對齊既有 Management 使用的 `ledger_book.account_facts` 淨額規則；核對 account／binding／revision／currency；缺失、refused 或不一致回 `unavailable` 與原因，不能當 0。用同帳戶／同 revision 的固定帳本驗證三處及 Management 回傳一致。

<a id="l03-l04"></a>

### L03／L04：不要重新開發已合併項目

- L03 的 `#8955` 已 merged；沿原 task 保留 stale-event／refusal 確定性回歸與必要 served 讀回。
- L04 的 [#8994](https://github.com/ajoe734/pantheon/pull/8994) 已 merged；L04 不必等待 L02，反過來 `#8994` 也不能拿來宣稱 L02 完成。

<a id="f04"></a>

## F04：把保留的驗收義務接回現行入口

**Canonical Task-ID：** `FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221`

**登記簿對齊（A7 修正）：** 對齊 `docs/operations/problem-register.md` 實際列——RC4 **`WP4.6 replaced code and retired entry points stay in the repository`** 與 RC4 **`Hosted write-proof path pins two different hosts`**。

**原規格與逐項對照：** [02 的 F04](02_AGORA_FRONTEND_TASKS.md#f04)。前端清理已刪三個退休主機 workflows；保留的 5 項 case／5 項 guards 要由現行 runner 執行，不能只存在 repo。

**範圍：** 現行 `pantheon-integration-gate.yml`、PFG Agora／Management runners、既有 auth helper、仍被呼叫的 proposal probe 與 hosted E2E files。

**驗收：** 現行 runner 清楚列出 case 選取與結果；錯 host、缺 auth、錯 served pair、unsafe writes 仍被拒絕；五項 case 與五項 guards 各有映射，無第二套 dispatch。

<a id="f05"></a>

## F05：健康狀態顏色誤判

**Canonical Task-ID：** `FE-STRATEGY-HEALTH-STATUS-MAP-20261221`

**登記簿對齊（A7 修正）：** 對齊 `docs/operations/problem-register.md` 實際列——RC6 **`The Agora strategy performance page shows an unavailable source in green`**。

[StrategyPerformancePage.tsx:239][health] 的 `healthClass` 使用子字串判斷，`unhealthy`／`unavailable` 會命中 `healthy`／`available`。

**修改與驗收：** 在原函式 normalize 後用明確狀態 mapping，沿現有設計 token；核對 `ok`／`healthy`／`available`、`unhealthy`／`unavailable`、`degraded`／`stale`、空值／未知值；未知狀態不能顯示成功。

<a id="l10"></a>

## L10：Intraday 原任務續作

**正確歸屬（A5 修正）：**

- **PR [#9080](https://github.com/ajoe734/pantheon/pull/9080)**（head `909392cc29`）屬於 **`DEV-FIX-69A8F96939B2BDAD`**（`Antigravity`／`Codex`，已於 `2026-12-20T23:47:20Z` **`review_approved`**，仍 open 待 CI／integrator 合併），**不是 `INTRADAY-KBAR-CONNECTOR-20261111`**。
- **`INTRADAY-DAILY-RECONCILE-20261111`**（`Claude`／`Codex`）已 **`review_approved`**。
- **`INTRADAY-HOSTED-ACCEPTANCE-20261111`**（`Human/Ops`／`Codex`）仍為 **`todo`**。

**驗收：** 固定官方分鐘／日線資料 replay 能正確分類 `complete`、`pending`、`mismatch`、無資料；部署後確定性讀回核對精確版本與來源。實際下一交易日收集列營運監控。

<a id="l11"></a>

## L11／RC3：有界 writer、retention 與量測缺口

**需優先止住超標增長；沿既有 RC3 WP3.1／WP3.2／WP3.3。** [storage artifact 17358581925][storage-artifact]（[報告 §5](06_PROGRESS_REPORT_2026-12-20.md#sec-5)）共 **12 red + 61 warnings**。

| 修正範圍 | 原 owner／任務承接（A6 修正） | 可執行工作與出口 |
|---|---|---|
| `distill_job_queue.jsonl`（923.8 MB vs 100 MB 上限） | `RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221` | 沿既有 queue 邏輯有界 compaction／retention，保留未完成工作與重試身分 |
| `public.telemetry_events`（5.87 GB vs 5 GB 上限） | `TELEMETRY-EVENTS-RETENTION-14D-20261125`；**`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved`** | 核對 14 天 keepset、batch 上限、索引及失敗重啟；處理 backlog 並量測前後 rows／bytes |
| `reconciliation_drift.work_claims`（68.5 MB vs 50 MB 上限） | `RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` | 區分 active lease／terminal／過期 claim，有界保留與回收 |
| 5 個 `orphan_temp_files` 目錄＋4 個 `unreadable_data_mount` | `RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` | 核對活躍持有者與年齡後清理；修 MinIO exit 127 與其餘 exit 124 的有界掃描 |
| **61 個 warnings（特別標註）** | `RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` 與各 writer owners | **50 `unknown_state_file`（含 `/data/runtime/paper-performance` 529,149,579 bytes / 61 檔）**、**5 `unbounded`（含 `/data/search/search-materialize.jsonl` 60,847,439 bytes）**、2 `memory_limit_missing`、2 `memory_peak_near_limit`、1 `memory_limit_reached`（`strategy-distillation-worker`）、1 `collection_stage_incomplete` |

**共同驗收：** 清理與重啟的 deterministic regression 通過；回交 cadence、單次筆數／bytes、日增長、cap、cleanup 與 manifest。

<a id="l05-l15"></a>

## L05／L06／L07／L08／L15：保留原 owner，補齊可重現驗證

| 項目／原任務 | 要補的工作 | 確定性驗收 |
|---|---|---|
| L05／`PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202` | 帶持倉更換 binding 的帳本連續性、同秒事件排序 | 已保存合法事件或隔離 replay；cash／asset／cost／retired holdings 一致 |
| L06／`PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121` | governed decision、帶金額 refusal、fill 與現金持倉對帳 | 同一 decision／order／fill 身分與金額驗證 |
| L07／原 retirement、pause 任務 | 原 scope 尚未有確定性證據的 lifecycle 邊界 | 退役／暫停／替換／重試 replay；`parked-decision-superseded` 已 passed |
| L08／`MEMORY-WRITEBACK-WIRING-20261112` | 一般 Memory AC1 三身分與租戶隔離讀回 | 正確 writer／reader 可讀，其他身份拒絕；不與 P02 混成一張 |
| L15／`MEETING-ACTION-TWO-MEETING-PROOF-20261123` | meeting1 產出 action、meeting2 followthrough | 固定兩場會議合法 replay／隔離 integration，不等待自然排程 |
| L15／`PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202` | held／parked 公司行動數量調整 | 固定事件時間、比例、重送；數量與現金處置冪等 |
| L15／`MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201` | official open 與 member settlement | 固定官方 bars／多 member 帳本 replay；缺資料要 `unavailable` |
| L15／`PAPER-PERSONA-RISK-PROFILE-CHANGE-20261123` | 已授權隔離 IDs 與風險 profile 變更（`#9096` 已進 `b6f50fa84b`） | 明確提供 `ACCEPTANCE_EXPECTED_PERSONA_IDS`；在隔離 Paper 情境驗證 |

<a id="reverify"></a>

## 其餘項目：對應已建任務與路線圖

| 索引 | 對應 canonical Task-ID／處置 | Owner 下一步 |
|---|---|---|
| P04 | 原 `PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43` | 固定 profile／runtime 版本，自然事件等待改為 deterministic scenario |
| P05 | 12 個 OSS 分項路線圖 | 沿原 owner／adapter；不全數啟用 |
| P09 | `FUNDAMENTALS-GATE-RESIDUALS-P09-20261221` | 補齊剩餘欄位、PIT 時點與逐 symbol 成本殘項 |
| P10 | `SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221`（快照為 `blocked`） | 移除依函式名稱分流的測試專用分支 |
| R01 | `PAPER-SELL-TERMINAL-CI-INVENTORY-R01-20261221` | 修復 signed SELL terminal 測試並移出豁免清單 |
| G03 | `FACTOR-CANCEL-UNIFICATION-G03-20261221` | 統一 Factor HTTP 與 direct async 取消與回收 |
| G04 | Data／Factor 能力契約路線圖 | 按實際支持範圍寫契約 |
| L01 | `PERSONA-DAY-DUE-WINDOW-FIX-20261221` | 修正 Persona Day 週末／假日應執行窗口並保留真實 state verdict |
| L09 | `TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221` | 強化台股市場更新租約競爭等待、續跑與來源完整度判讀 |
| L12 | RC1 WP1.6 收斂 | 序列交付，不得沿舊文另開第二個 step4d 任務 |
| L13 | Persona 3→5→10→30 容量／成本路線圖 | 逐級實測，不從磁碟餘量推算 |
| L14 | 券商能力邊界路線圖 | Paper／sandbox／live 分開 |

## 退役與刪碼的驗收規則

[04 刪除登錄](04_ENTRYPOINT_AND_DELETION_REGISTER.md) 保留已刪清單；F06、`#8943`、`#1241`、L04 `#8994` 不再重派同一刪除。任何新的刪除必須先有 caller 搜尋、consumer 核對與唯一保留入口。

## 每項回交內容

回交到原任務，至少包含：Task-ID、索引、problem-register 類別與 owner、修改檔案與唯一保留入口、PR 與 head／merge SHA（需要 hosted 的附 served FE／BE SHA）、實際執行的 deterministic case、交付狀態（`merged`／`deployed`／`accepted`）、writer／job 資源預算、以及 residual 承接者。

[agents]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/AGENTS.md
[persona-main]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/persona/main.py
[persona-controller]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/persona/persona_cycle_controller.py
[tool-broker]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/openclaw-gateway-adapter/persona_tool_broker.py
[agora-owner]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/source_ingestion/connectors/agora_owner.py
[source-default]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/source_ingestion/default_desired_state.json
[source-loader]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/source_ingestion/controller_worker.py
[catalog]: https://github.com/ajoe734/execute-plans/blob/35dba1958d7e6d89ce339e0319f6aabd23fdd7dd/docs/contracts/agora/widget-plugin-catalog.v1.json
[loader]: https://github.com/ajoe734/execute-plans/blob/35dba1958d7e6d89ce339e0319f6aabd23fdd7dd/src/agora/plugins/loaderMap.generated.ts
[registry]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/specs/agora/widget_registry.release.json
[library-service]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/bff/agora/trading_room/library_service.py
[library-fixture]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/fixtures.json
[pnl-interaction]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/bff/agora/interaction/provider.py
[pnl-performance]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/bff/agora/performance/service.py
[pnl-book]: https://github.com/ajoe734/pantheon/blob/9dc10d434080966a4714e828a3810659685c4a7a/services/control-plane/bff/agora/trading_room/paper_book_readback.py
[health]: https://github.com/ajoe734/execute-plans/blob/35dba1958d7e6d89ce339e0319f6aabd23fdd7dd/src/agora/pages/strategy-performance/StrategyPerformancePage.tsx
[storage-artifact]: https://github.com/ajoe734/pantheon/actions/runs/50606980900/artifacts/17358581925
