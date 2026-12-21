# Agora、Plugin、Library 與前端工作項目 — 2026-12-15

> **2026-12-20 更新說明（必讀）：** 本檔僅保留 12/15 的歷史詳細契約、步驟與證據。**下文中保留之 12/15「處置：需要新任務」、舊／archived `blocked` 任務狀態，以及所有自然事件等待描述（「自然樣本前提」／等自然事件）皆已失效。** 最新進度、實際修正缺口、已建立的 canonical 任務（`*-20261221`）與處置請看 [00 總索引](00_README.md)、[06 盤點報告](06_PROGRESS_REPORT_2026-12-20.md) 與 [07 修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md)；開工一律核對最新 live TaskStore。依 2026-12-20 `AGENTS.md`（No Natural-Event Waiting Gates），等待罕見自然事件不再是 blocking closeout 條件，改以可重現的確定性驗證結案，未發生的自然觀察列為非阻塞 monitoring。


[回到總索引](00_README.md)

以下編號是本文件的交付索引。每項的「處置」說明要不要開新任務，「登記簿」說明所屬的 Problem Register 列。任務狀態是 2026-12-15 讀 canonical TaskStore 的結果。行號以 `ajoe734/pantheon` `origin/dev` `ec258f0cd7` 與 `ajoe734/execute-plans` `origin/dev` `ec0eef45c0` 為準；引用的程式檔在這兩個 commit 與各項「固定版本來源」的 commit 之間沒有差異。沒有加 repository 前綴的路徑屬於該項的 Repository。本文件沒有讀 hosted，hosted 狀態由各項的正式收證流程確認。

<a id="g01"></a>

## G01｜統一 Plugin 安裝、驗證與 runtime status 的版本解析

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC4「Agora v2.3, instances missing from the row above」列（#8945）

### 既有任務與負責範圍

- AGORA-VIZ-R2-WP7-PLUGIN-RECORDS-STATUS-BE-20261208（已封存 done）：`widget_runtime_status.py` 的來源任務。
- AGORA-VIZ-R2-LIB-V3-PLUGIN-AND-VERSION-BE-20261209（已封存 done）：Registry v4 與 `approved_versions` 的來源任務。
- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（live，blocked）：program 驗收。它記錄的阻擋原因是 F01 的正式身分，沒有提到本項。

### 修改與核對檔案

- `services/control-plane/bff/agora/widget_registry.py`（`plugin_pin_errors`，`:590-622`）
- `services/control-plane/bff/agora/widget_runtime_status.py`（頂層比對，`:1180-1198`）
- `services/control-plane/bff/agora/trading_room/routes/common.py`（`plugin_pin_errors` 的另一個呼叫者，`:1038`）
- `services/control-plane/bff/agora/test_widget_runtime_status.py`
- `services/control-plane/bff/tests/test_agora_widget_contracts_v2_1.py`
- `services/control-plane/specs/agora/widget_registry.v4.json`（只讀，不改）

### 缺口與影響

安裝與預覽用 `plugin_pin_errors`，它把頂層 descriptor 與 `approved_versions` 都當成可選的版本（`widget_registry.py:602`）。runtime status 只拿頂層 descriptor 的 plugin_id、plugin_version、artifact_digest、host_api_version 來比，不符就回 `blocked_incompatible`／`REGISTRY_MISMATCH`（`widget_runtime_status.py:1180-1198`）；整個檔案沒有讀 `approved_versions`。

Registry v4 的 candidate-funnel-bars 頂層是 1.1.0，`approved_versions` 有 1.0.0 與 1.1.0（`widget_registry.v4.json:233-263`）。所以釘 1.0.0 的 Widget 安裝會通過，執行時被判 `REGISTRY_MISMATCH`。後繼 Registry 把頂層移到 1.2.0 之後，現有釘 1.1.0 的安裝也會落入同一情況，因此本項要在 F01 的正式啟用之前合併。

### 已完成與仍缺內容

兩套判斷仍並存。`test_widget_runtime_status.py:145-170` 的 registry resolver 是只有頂層 descriptor 的假資料，沒有任何測試用真實 v4 驗證已核准的舊版本。

本項完成後，已核准的版本不再因版本解析被擋，但 1.0.0／1.1.0 仍不會得到 `allow`：runtime status 接著要求 release record 的 `artifact_digest` 等於 pin 的 digest（`widget_runtime_status.py:1225-1231`）。release record 的 digest 是整張 artifact graph 的 canonical manifest digest，且不得等於 source digest（`widget_runtime_records.py:242-252`）；Registry v4 descriptor 放的是前端 source digest。這個 digest 語意由 F01 步驟 1 決定，不在本項。

### 保留的正式流程

同一個 immutable Registry release → 一個 exact plugin release resolver → admission、Library pin、runtime status 共用。狀態、撤權、Library tombstone 仍由各自現役的程式提供。

### 執行步驟

1. 把 `plugin_pin_errors` 的 release 選取抽成同模組的共用 resolver，按 plugin_id、plugin_version、artifact_digest、host_api_version 精確解析已核准版本；保留原 error／reason 契約。
2. admission（`widget_registry.py:741`、`routes/common.py:1038`）與 runtime status 共用解析結果；刪掉 runtime status 自己的頂層比對，保留 context authorization、ETag、Library lineage、release record 與 host API 檢查。
3. 用真實 Registry v4 補測試：1.0.0（只在 `approved_versions`）與 1.1.0（頂層）在 admission 與 runtime status 得到相同的版本判定；未核准的版本、錯的 digest、錯的 host API 仍被拒。
4. 不新增也不改寫任何 Registry release；v1–v4 的 bytes 與既有 installation pins 不動。

### 真正的前置條件

無。本項不需要 F01 的任何產出。F01 的後繼 Registry（F01 步驟 5）反過來要等本項合併。

### 驗收條件

1. 真實 v4 下，同一個已核准版本（1.0.0、1.1.0）在 install、preview、runtime status 得到一致的版本判定，runtime status 不再回 `REGISTRY_MISMATCH`。之後的 release record 檢查照原樣回報結果；`allow` 不是本項的驗收條件。
2. 未核准的版本、digest 或 host API 不符，仍按原 reason 拒絕；不回退到 latest，不忽略 hash。
3. 已撤權或撤回的 release、錯 tenant、私有 context 不可讀、stale ETag 的原行為不退步。
4. POST 的 full／unchanged 維持 HTTP 200（`widget_runtime_status.py:901-902`）；GET 與 POST 走同一個 engine，零寫入副作用。
5. 舊 Registry 的固定 SHA 與既有 artifact replay 維持一致。

### 遷移與刪除條件

- 共用 resolver 到位且呼叫者與測試完整後，刪除 runtime status 的第二份版本比對；不刪支援歷史 pins 的模組或 Registry release。

### 資源與寫入上限

- **cadence**：既有的按需 status read；沒有新增排程。
- **caps**：lease 120 秒、每次最多 64 個 widget ID、request 32 KiB、response 64 KiB、每個 principal 每小時 120 次（`widget_runtime_status.py:64-68`）；維持不變。
- **growth_and_cleanup**：0 新增持久化寫入。

### 固定版本來源

- [services/control-plane/bff/agora/widget_registry.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/widget_registry.py)
- [services/control-plane/bff/agora/widget_runtime_status.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/widget_runtime_status.py)
- [services/control-plane/specs/agora/widget_registry.v4.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/specs/agora/widget_registry.v4.json)

### 範圍界線

- 不放寬驗證讓尚未交付的 artifact 通過。
- 不建立第二個 Registry、revocation store 或 Plugin Host。
- 不處理 digest 語意與 1.2.0 的啟用（屬 F01）。

<a id="g02"></a>

## G02｜Library 搜尋索引改為實際變更列更新，符合單次寫入預算

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC4「Agora v2.3, instances missing from the row above」列（#8945）

### 既有任務與負責範圍

- AGORA-VIZ-WP8-LIBRARY-BACKEND-20261207（已封存 done）：`_reindex_asset` 的來源任務。
- AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208（已封存 done）：正規化儲存。
- AGORA-VIZ-R2-LIB-SEARCH-RESTORE-BE-20261212（已封存 done，#8884）：它的 evidence `residual_findings` 記下本項並要求掛到 RC4。

### 修改與核對檔案

- `services/control-plane/bff/agora/trading_room/library_service.py`
- `services/control-plane/bff/agora/trading_room/library_repository.py`
- `services/control-plane/bff/agora/trading_room/library_budgets.py`
- `services/control-plane/bff/agora/trading_room/test_library_normalized_pg.py`
- `docs/operations/storage-manifest.json`（Library 項目，`:7967`）
- `docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/fixtures.json`（`writer_budget_sql` 的 `search_row_changes_per_mutation`，`:22`）

### 缺口與影響

`_reindex_asset`（`library_service.py:768-789`）每次被呼叫都重寫該 asset 的 private 列，並對該 asset 的每一筆 release 各做一次 put 或 delete。呼叫點：`create_asset`（`:949`）、`update_asset`（`:1003`）、`delete_asset`（`:1046`）、`publish_release`（`:1208`）、deprecate／unlist／revoke 共用的 `_lifecycle`（`:1369`）、`put_grant`（`:1433`）、`revoke_grant`（`:1462`）、`import_package`（`:1789`）、`_save_copied_draft`（`:2071`）。

凍結的預算是每個 admitted 操作最多 8 列、16 KiB（`SD_FREEZE_LIBRARY_PERSISTENCE.md:760`）。每個 asset 最多 20 個 revision（`library_budgets.py` 的 `LIBRARY_MAX_REVISIONS_PER_ASSET`），#8884 的 evidence 量到一次 PATCH 改 20 列、36,483 bytes，並推得每次操作最多 20 列（1 列 private 加最多 19 列 release；`docs/deployment/evidence/AGORA-VIZ-R2-LIB-SEARCH-RESTORE-BE-20261212/evidence.json:136-142`、`:167`、`:194-196`）。程式裡沒有「每次操作 8 列」的常數或檢查，這個上限只寫在 freeze、storage manifest（`docs/operations/storage-manifest.json:7972`）與 program verifier（`scripts/verify_agora_viz_v22_hosted_acceptance.py:74`）。

program 驗收量的是 hosted 上單一 asset 的搜尋列數最大值（`docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/fixtures.json:22`）。hosted 上任何一個 asset 超過 8 列，resource_operation 區就會失敗，除非 evidence 帶有 `evidence_ref` 的 `ceiling_override`（verifier `:549-563`）。在現行的全量重寫下，這個數字等於一次操作改寫的列數；本項改成差異寫入之後兩者不再相等，搜尋列超過 8 列的 asset 仍會讓這個檢查失敗。所以本項要在同一個變更裡，與 live 任務的 owner 一起把 fixture 的量法改成量單次操作。

### 已完成與仍缺內容

正規化的 SQL repository 與 UoW 已存在，查詢也已完成，不重開儲存遷移。剩下的是寫入放大與預算實證。

### 保留的正式流程

既有 Library 操作 → 同一個 UoW 內的 owner mutation → 只更新該操作影響到的 search projection 列 → 同一個 commit。權限判定仍讀 owner 狀態。

### 執行步驟

1. 逐一列出上述九個呼叫點各自影響的 row key。asset 私有欄位的變更不重寫已發布 release 的 listing 列。
2. 把 `_reindex_asset` 的全量重寫改成只寫實際變動的列，重用 repository 的 put／delete；投影沒有變就不 upsert。
3. 對必須一次動到整個 asset 的操作（硬刪 asset 走 `delete_search_rows_for_asset`，`:1031`；grant 變更；asset 欄位更新），先量出最多會動幾列。freeze 同時要求每次操作最多 8 列，以及 revoked／unlisted 列在 source transaction 內同步刪除（`:760`）；一個 asset 最多 20 個 revision，兩者可能無法同時滿足。無法同時滿足時，先由 SD freeze 的負責人裁定並修訂 freeze，再實作。不以 tombstone 或 ACL 加延後清理取代同步刪除，也不新增排程。
4. 在既有的 admission／UoW 驗證每次操作的搜尋列數與 bytes；超額時業務寫入與 projection 一起 rollback，不單獨放大預算。
5. 用既有的 PG fixture 補齊九個呼叫點的操作矩陣、列數與 bytes 量測、重試與清理證據；把實測值寫回 storage manifest。

### 真正的前置條件

無。沿用已交付的 SQL repository 與 UoW，不等待任何 migration。

### 驗收條件

1. 每個 admitted 操作改動的搜尋列數 ≤ 8、合計 ≤ 16,384 bytes；用允許的最大 release 數量測。若步驟 3 的裁定修訂了上限，以修訂後的 freeze 為準。
2. 發布、升級、回滾、撤回之後，查詢結果與目前權限正確；不只計 happy path。
3. 錯 tenant、撤權、revoke 立即失去可見性；不產生 per-recipient 的索引複本。
4. 故障注入與併發重試只產生一筆 owner effect 與 receipt；預算拒絕不留下部分寫入。
5. 既有的 260,000 列查詢、keyset 分頁與復原證據不回歸；清理不刪仍被 receipt 或 installation 引用的版本。
6. revoked／unlisted 搜尋列在 source transaction 內同步刪除，依現行 freeze 驗證。

### 遷移與刪除條件

- 所有呼叫點改成有界的差異寫入後，刪除沒有呼叫者的全量重寫函式；MemoryRepository 留作與 PG 同契約的測試替身。

### 資源與寫入上限

- **cadence**：使用者操作觸發，沒有排程。
- **size**：每列 ≤ 2 KiB（`LIBRARY_MAX_SEARCH_ROW_BYTES`）；每次操作 ≤ 8 列／16 KiB（freeze `:760`）。目前實測最多 20 列、36,483 bytes（#8884 evidence）。
- **count**：260,000 列、507.82 MiB（1,000 位使用者 ×（50＋200）＋10,000；freeze `:760`）。
- **growth_per_day**：寫入 churn 上限 3.05 GiB／日（freeze `:760`）；每位使用者每日 200 次 mutation（`LIBRARY_DAILY_MUTATIONS_PER_USER`）。現行程式在 1,000 位使用者下最多 4,000,000 次 upsert／日，是凍結值 1,600,000 的 2.5 倍（#8884 evidence `:141`）。
- **cap**：同上，本項不放大。
- **cleanup**：revoked／unlisted 列在 source transaction 內同步刪除；rebuild 原地取代，不產生第二代索引（freeze `:760`）。
- **hosted 實際列數與每日增量**：開單前必須量測後填入。

### 固定版本來源

- [services/control-plane/bff/agora/trading_room/library_service.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_room/library_service.py)
- [docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_LIBRARY_PERSISTENCE.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_LIBRARY_PERSISTENCE.md)
- [https://github.com/ajoe734/pantheon/pull/8884](https://github.com/ajoe734/pantheon/pull/8884)

### 範圍界線

- 不再建第二套 Library service、JSONB writer 或索引庫。
- 不刪仍供新環境升級使用的 migration／backfill 或 Memory 測試替身。

<a id="g03"></a>

## G03｜Factor HTTP 與直接呼叫者共用取消與資源回收流程

**建議優先序：P2。** 理由：下面兩個缺陷目前沒有正式呼叫者會走到。Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC4「Agora v2.3, instances missing from the row above」列（#8945）

### 既有任務與負責範圍

- AGORA-VIZ-R2-P0-FACTOR-EXEC-CACHE-BE-20261208（已封存 done）：`execute_async` 與 `query_async` 的來源任務。
- AGORA-VIZ-R2-DATA-V2-HTTP-CANCEL-20261212（已封存 done）：加入 `_RequestCancellationToken`；它的 evidence 把本項記為留給 executor 負責人的殘留缺陷（`docs/deployment/evidence/AGORA-VIZ-R2-DATA-V2-HTTP-CANCEL-20261212/evidence.json:42`）。

### 修改與核對檔案

- `services/control-plane/bff/agora/trading_data/factor_executor.py`
- `services/control-plane/bff/agora/trading_data/factor_series.py`（`query_async`，`:907-935`）
- `services/control-plane/bff/agora/trading_data/router.py`
- `services/control-plane/bff/agora/trading_data/test_factor_series.py`
- `services/control-plane/bff/agora/trading_data/test_trading_data.py`

### 缺口與影響

共用 executor 有兩個潛在缺陷：

1. 用已經取消的 base `CancellationToken` 呼叫 `execute`，executor 會自鎖。`execute` 持有 `self._cond`（建在非重入的 `threading.Lock` 上，`factor_executor.py:814-815`、`:1047`）時註冊 `cancel_token.on_cancel(self._notify_cond)`（`:1105`）；base token 已取消時 `on_cancel` 當場執行 callback（`:320-356`），callback 又要取得 `self._cond`（`:1425-1427`）。HTTP 路徑改用 `_RequestCancellationToken` 避開（`router.py:20-32`、`:42`）。
2. `execute_async`（`factor_executor.py:1405-1423`）與 `query_async`（`factor_series.py:907-935`）在外層被取消後 `await asyncio.shield(fut)`，但此時 `fut` 本身已是 cancelled，shield 立刻返回，不會等到底層的同步工作結束。

`execute_async` 在 `origin/dev` 沒有任何呼叫者；`query_async` 只有測試呼叫（`test_factor_series.py:1332`、`:1337`）。正式路徑只有 HTTP router → `adapters.py:987-989` → `factor_series.py:789` → `execute`，已受 `_RequestCancellationToken` 保護。

### 已完成與仍缺內容

HTTP disconnect 的取消已交付。剩下的是共用 executor 對 base token 的自鎖，以及兩個沒有正式呼叫者的 async 包裝。

### 保留的正式流程

HTTP 或內部呼叫者 → 同一個 executor 與 token 取消協定 → queued／in-flight 到達終態並回收 child → 唯一的 admission／fairness 釋放。

### 執行步驟

1. 先決定 `execute_async` 與 `query_async` 的去留。兩者沒有正式呼叫者：刪除的話第 2 個缺陷隨之消失，相關測試一併移除；要保留就改成等待底層同步工作的完成訊號（不是已取消的包裝 future），並設等待期限。
2. 在共用 executor 修第 1 個缺陷：註冊 callback 時不在持有 `self._cond` 的狀態下同步重入；「已取消」與「註冊」之間的競態要得到終態。
3. HTTP 路徑改用修好的共用協定；全部呼叫者的測試通過後移除 `_RequestCancellationToken`，保留 ASGI disconnect watcher。
4. 用既有的 worker telemetry 核對 queued bytes、in-flight、principal fairness 與 child 回收；不新增 queue。

### 真正的前置條件

無。

### 驗收條件

1. 以已取消的 base token 呼叫 `execute`，在既有期限內回傳取消結果，executor 仍能服務下一個請求。
2. queued 取消、in-flight 取消、呼叫端 task 取消與 shutdown 都到達一致的終態。
3. 方法回傳取消結果時，對應的 child 已回收，或其清理狀態受既有 deadline 約束且可追；沒有殭屍、漏放或重複釋放 slot。
4. 另一個 tenant 的正常短工作持續完成；隊列、成本與公平性上限不變。
5. HTTP disconnect 的既有成功案例維持。
6. 沒有新的持久化事件流；不退回會阻塞 BFF event loop 的同步呼叫。

### 遷移與刪除條件

- 共用協定建立後刪除 HTTP 專用的 token 子類與重複的取消包裝；保留傳輸層的斷線監看與唯一的 executor。

### 資源與寫入上限

- **cadence**：隨請求執行，0 新增週期工作。
- **caps**：每個 replica 2 個 worker、每個 worker 512 MiB、execute 5 秒、合計 8 秒，以及同一段設定裡的 queue 與 provider 期限（`factor_executor.py:94-115`）；維持不變。
- **growth_and_cleanup**：0 新增持久化寫入；每次 cancel、timeout、shutdown 都確認 child 已回收、queue bytes 已釋放。

### 固定版本來源

- [services/control-plane/bff/agora/trading_data/factor_executor.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_data/factor_executor.py)
- [services/control-plane/bff/agora/trading_data/router.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_data/router.py)
- [services/control-plane/bff/agora/trading_data/factor_series.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_data/factor_series.py)

### 範圍界線

- 不重做 Factor 算式引擎，不新建運算服務。
- 不以提高 timeout、queue 或 cap 掩蓋取消問題。

<a id="g04"></a>

## G04｜把 Data／Factor 的實際可用範圍與歷史更正回放寫成一致能力契約

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 路線圖：不是缺口

**登記簿：** 尚無，開單前要先登記

### 既有任務與負責範圍

- AGORA-VIZ-R2-P0-FACTOR-PROVIDER-WIRE-BE-20261208（已封存 done）：預設 Factor reader 的接線。
- AGORA-VIZ-R2-FACTOR-OWNER-PIT-BE-20261212（已封存 done）：`_DAILY_FACTOR_DATASETS` 與 PIT lag 檢查。
- AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208、AGORA-VIZ-P0-FACTOR-HARDENING-20261208、AGORA-VIZ-SD-DATA-FACTOR-20261207（皆已封存 done）。
- INTRADAY-KBAR-CONNECTOR-20261111、INTRADAY-DAILY-RECONCILE-20261111（live，blocked，等待 Human/Ops）：Source 端非日線頻率的工作。

### 修改與核對檔案

- `services/control-plane/bff/core/app_factory.py`
- `services/control-plane/bff/agora/trading_data/factor_providers.py`
- `services/control-plane/bff/agora/trading_data/factor_series.py`
- `services/source_ingestion/routers/ingest_operations.py`（`/api/source-ingest/history/daily-bars`，`:312`）
- `services/source_ingestion/runtime.py`
- `services/research/governed_market_dataset.py`
- `services/control-plane/bff/agora/trading_data/test_p0_wiring.py`

### 缺口與影響

預設 Factor reader 依設計只供 `tw_price_daily` 與 `tw_price_volume` 的 `1d` 資料（`app_factory.py:2077`、`:2127-2129`），單次最多 504 根（`:2134`），欄位限 open、high、low、close、volume（`:2141-2144`）；其他 dataset 與頻率回 `None`。資料授權只發給 dev-login 身分（`:2084-2095`）；以 Firebase 登入的使用者不會被授權，拿不到 Factor 資料。

這些是程式裡明寫的邊界，不是回歸。Registry 或 adapter 存在，不代表其他頻率、欄位或身分已支援。

### 已完成與仍缺內容

日線 OHLCV、504 根上限、PIT lag 檢查與 dev-login 授權已交付。下列三項是尚未排入的新能力，各自成立時再開單：

- 非日線頻率（Source 端的 INTRADAY 工作仍 blocked）。
- Firebase 身分的來源授權。
- 供應商更正前的歷史值保留，以及同一個 cutoff 的重播。本文件沒有驗證 Source 目前是否保留更正前的值。

### 保留的正式流程

同一個 Source dated window → 既有的 factory provider adapter → Factor 的 dataset／version／as-of 輸出 → 前端宣告的可用集合。基本面的版本語意由 P09 的資料負責人決定。

### 執行步驟

開單時的做法：

1. 列出目前每個 dataset／instrument／frequency／field 可供給的組合，與 Registry、前端宣告的能力及不可用理由逐項對齊。
2. 固定 cutoff 讀取時保留 event_time、available_time、dataset_version、calendar／PIT 政策版本與結果 digest；不以執行時間或最新回補時間代替事件可得時間。
3. 對供應商更正前後的版本，用 Source 原有的 snapshot／version writer 測同一個 cutoff 的重播。沒有保留原值的範圍要明列為不可重播，並回明確的限制。
4. 需要補版本保存時，由 Source 的負責人在原有的 writer 完成有上限的保留與讀取，與 P09 共用，不加 Agora 專用副本。新頻率各自成為獨立的任務。

### 真正的前置條件

- [P09](01_PERSONA_RESEARCH_TASKS.md#p09)：只共用基本面的時點／欄位契約與版本負責人；日線價量的支援表不必等它。
- 非日線頻率要等 INTRADAY-KBAR-CONNECTOR-20261111 與 INTRADAY-DAILY-RECONCILE-20261111。

### 驗收條件

1. 宣稱可用的每個組合都有真實的 source readback；未支援的組合回明確的 unavailable，不用 sample 或其他 dataset 代替。
2. 更正前後、重啟與重播、cutoff 邊界、缺 publication metadata 與 calendar 差異，都有結果與限制。
3. 每次資料與 metadata 讀取都重查當前 grant；舊 cache 不跨 tenant、不在撤權後繼續使用。
4. 既有的日線正常路徑、合法的 0 與 null／validity reason 不回歸。

### 遷移與刪除條件

- 沒有待刪的目標。已版本化的歷史讀者保留到最後一個使用者退場。

### 資源與寫入上限

- **cadence**：既有的 Source collector 與 dated reader 節奏；不新增採集主機或排程。
- **caps**：504 根 reader 上限（`app_factory.py:2134`）與既有的 Factor 輸入輸出界限維持不變。
- **歷史版本保留（若開單）**：每交易日每檔每版的 bytes、筆數、每日增量、上限、保留期限與清理方式，開單前必須量測後填入。

### 固定版本來源

- [services/control-plane/bff/core/app_factory.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/core/app_factory.py)
- [services/research/governed_market_dataset.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/governed_market_dataset.py)
- [docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_DATA_FACTOR.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_DATA_FACTOR.md)
- [services/source_ingestion/routers/ingest_operations.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/routers/ingest_operations.py)

### 範圍界線

- 尚未啟用的市場與頻率不因本項而變成必須新增的功能。
- 不建立平行的市場資料庫。

<a id="f01"></a>

## F01｜完成 candidate-funnel-bars 1.2.0 的正式 D1 准入、artifact graph pin 與後繼 Registry

**建議優先序：P0。** Repository：`ajoe734/execute-plans`（前端准入）；後繼 Registry release 在 `ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC4「Agora v2.3, instances missing from the row above」列（#8945）

### 既有任務與負責範圍

- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（live，blocked，等待 Antigravity）：它的 `next` 把本項記為阻擋原因：1.1.0 仍釘 `f474cdac…`，正式整圖是 `b8436de4…`，1.2.0 未入正式包；要先由原 WP7 的 D1 獨立審查正式發行與 ABI 身分，再由 WP2 提供不可變的後繼 Registry 與鏡像。這張任務只等待，不做這兩件事。
- D1 獨立審查與後繼 Registry 都還沒有任務。
- AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212（已封存 done）：交付 1.2.0 candidate 與 emitted graph 的證明。它的 evidence `release_handoff` 寫明：需要獨立的 D1 審查；不得把 source pin 放進 artifact 欄位；只能經不可變的後繼 Registry 發布。
- AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208、AGORA-VIZ-R2-WP2-CONTRACT-REGISTRY-FE-20261208、AGORA-VIZ-WP7-V23-D1-WIRING-20261208（皆已封存 done）。

### 修改與核對檔案

- `src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts`
- `src/agora/plugins/reviewed/`（新增經 D1 審查的版本；歷史版本的 bytes 不動）
- `docs/contracts/agora/widget-plugin-catalog.v1.json`
- `src/agora/plugins/loaderMap.generated.ts`
- `src/agora/plugins/catalog.ts`
- `src/agora/plugins/PluginRuntime.ts`（`resolvePluginPin` `:55`、`loadPlugin` `:142`）
- `src/agora/plugins/hostApi.ts`
- `scripts/generate-plugin-manifest.mjs`（`buildAllowlist` `:67`、`generateLoaderMapSource` `:100`、`loaderMapProblem` `:131`、檔案排序 `:177`）
- `src/agora/widgets/ChartSpecRenderer.tsx`、`src/agora/trading-room/WorkspaceGridEditor.tsx`（只核對）
- `src/agora/widgets/widget_registry.v4.json`、`src/agora/widgets/registry.release.json`（前端的 Registry 鏡像）
- `src/agora/plugins/candidateArtifact.test.ts`、`pluginManifest.test.ts`、`PluginRuntime.test.ts`
- `pantheon:services/control-plane/specs/agora/`（新增後繼 Registry release 檔；v1–v4 不動）、`widget_registry.release.json`
- `pantheon:services/control-plane/bff/agora/widget_registry.py`（`REGISTRY_RELEASE_FILES`，`:268`）

### 缺口與影響

Host 只接受 `{kind, params}` 事件，沒有 `kind` 的舊形狀直接丟棄（`PluginRuntime.ts:273-285`）。正式的 catalog 與 loader 只有 1.0.0 與 1.1.0；這兩版讀 `stage` 欄位並送出 `{type, payload}`（`reviewed/candidateFunnelBars.1.1.0.ts:18`、`:48`），而 Registry 規定的欄位是 `status` 與 `count`。所以正式版本的點擊全部被 Host 丟棄。1.2.0 candidate 已改讀 `status`／`count` 並送出 `{kind: "filter_workspace", params}`（`candidates/candidateFunnelBars.1.2.0.ts:14-16`、`:50`），但只有 `candidateArtifact.test.ts` 使用它，沒有進 catalog、loader 或 Registry。

Workspace 端的接線已經存在：`WorkspaceGridEditor.tsx:374`（`pluginInteractionToSelection`）、`:847-848`，`ChartSpecRenderer.tsx:69`、`:714`、`:728`。缺的是一個會送出 canonical 事件的正式版本。

digest 有兩種，現在共用同一個欄位名：

- catalog、loader 與 Registry v4 的 `artifact_digest` 是模組 source bytes 的 sha256（1.0.0 `ddf23df1…`、1.1.0 `f474cdac…`；`widget-plugin-catalog.v1.json:9`、`:18`）。`loadPlugin` 也拿 `source_digest` 跟它比（`PluginRuntime.ts:150`）。
- 後端 release record 的 `artifact_digest` 是整張 emitted graph 的 canonical manifest digest，且不得等於 source digest（`pantheon:services/control-plane/bff/agora/widget_runtime_records.py:242-252`）；runtime status 要求它等於 pin 的 digest（`pantheon:services/control-plane/bff/agora/widget_runtime_status.py:1225-1231`）。整圖 digest：1.0.0 `3efb99b5…`、1.1.0 `b8436de4…`（`pantheon:docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/static-evidence.json:9`、`:14`），1.2.0 candidate `050d5247…`（`docs/deployment/evidence/AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212/evidence.json:84`）。

產生器另有兩處不一致：`generateLoaderMapSource(allow, finalized)` 能寫出 graph 欄位（`scripts/generate-plugin-manifest.mjs:100-129`），但 `loaderMapProblem` 只跟 source-only 的輸出比對（`:131-138`）；`buildManifest` 用 `localeCompare` 排序檔案（`:177`），後端檢查的是 Python `sorted` 的順序（`widget_runtime_records.py:222`），含大小寫或標點的路徑會排出不同結果。

### 已完成與仍缺內容

1.2.0 只有本地的 candidate 證明。正式准入還缺：

- catalog 的 1.2.0 項目與真實的 D1 審查紀錄（reviewer 與 ref）；
- `src/agora/plugins/reviewed/` 下的 1.2.0 模組與 loader 項目；
- Pantheon 的後繼 Registry release（v4 不可變、不含 1.2.0）、`REGISTRY_RELEASE_FILES` 項目、release manifest 與前端鏡像；
- 綁定新 Registry 版本與 checksum 的後端 plugin release record；
- 上述 digest 語意的決定；
- 前後端一致的檔案排序。

### 保留的正式流程

經審查的新 Registry／catalog release → 唯一的 generated literal loader → `dist/plugin-manifest.json` 的完整 emitted graph → `PluginWidgetHost`／`PluginHost` → `WidgetDataResolver`（`status`、`count`）→ `{kind: "filter_workspace", params: {fields: ["status"], values: [...]}}` → `WorkspaceGridEditor` 依 widget 自身的宣告決定 selection group → 既有的 `SelectionSyncCoordinator`。runtime 的准入與撤銷以後端的 `widget-runtime/status` 為準。

### 執行步驟

1. 決定 digest 語意並寫進契約：pin、catalog、loader、Registry descriptor 與 release record 各放 source digest 還是 graph digest，欄位分開命名；不把舊的 source pin 當成 graph pin。已發布的 Registry v1–v4 與 1.0.0／1.1.0 的 bytes、checksum 不改。這一步同時決定 1.0.0／1.1.0 在後繼 Registry 的 `approved_versions` 裡用哪個 digest；不決定的話，它們有了真實的 release record 之後仍會被 runtime status 擋下。
2. 以 `candidateFunnelBars.1.2.0.ts` 為待審來源，完成獨立的 D1 審查：reviewer 與 owner 屬不同模型家族，審查要綁定 source commit、輸入、Host ABI、artifact manifest、digest 與 emitted bytes。通過後才放進 `reviewed/` 與 active catalog；被拒就保留 candidate，正式 pin 不變。不捏造 reviewer 或 ref。
3. 調整 `buildAllowlist`、`generateLoaderMapSource`、`loaderMapProblem` 與 `loadPlugin`，讓 source inventory、build recipe、graph manifest、literal loader 與 runtime pin 互相驗證；`loaderMapProblem` 要比對含 graph 欄位的輸出。
4. `buildManifest` 的檔案排序改成與後端相同、與 locale 無關的順序；用含大小寫、標點、子目錄的 graph fixture 驗證前後端算出同一個 digest，不只驗單一個 `entry.js`。
5. Pantheon 端發布不可變的後繼 Registry release（頂層 1.2.0，`approved_versions` 保留 1.0.0 與 1.1.0），更新 `REGISTRY_RELEASE_FILES`、release manifest 與合約 bundle；前端同步鏡像、型別、fixture 與 Library 安裝來源。這一步要在 G01 合併之後。
6. 用正式路徑 `ChartSpecRenderer` → `PluginWidgetHost` → `WorkspaceGridEditor` 掛載實際 emitted 的 1.2.0，驗證一次點擊只產生一個 selection，group 取自 host widget。
7. 本地的圖形、ABI、lifecycle 與 graph 負向驗證完成，且合併、部署之後，hosted 收證交給 AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（見 F03）。

### 真正的前置條件

- **G01 已合併**：本項需要 G01 的共用 resolver。後繼 Registry 把頂層移到 1.2.0 之後，1.0.0／1.1.0 的 pin 只能靠 `approved_versions` 解析；沒有 G01，runtime status 會把它們判成 `REGISTRY_MISMATCH`。只有步驟 5 要等 G01，步驟 1–4 不必等。G01 不需要本項的任何產出。
- **D1 獨立審查**：沒有任務，隨本項一起安排。
- **Pantheon 後繼 Registry release**：沒有任務。開本項時一併開 Pantheon 端的任務，或把它明列為本項的跨庫範圍。
- hosted accepted 不是本項的前置；它由 live 任務判定，而 live 任務正在等本項。

### 驗收條件

1. 新的正式版本出現在 catalog、Registry release、literal loader 與 build manifest；各處的 ID、version、ABI，以及 source、recipe、artifact digest，依步驟 1 的定義一致。candidate-only 的證明或 synthetic plugin 不算。
2. 以真實的 production build graph 做兩次可重現的輸出驗證，並比對前後端的 canonical digest；entry 以外的 static／dynamic import、CSS、asset 都被盤點。缺檔、多檔、改 bytes、錯 SRI、重複 identity、錯 ABI、未核准的版本都 fail closed。
3. 真實資料下的互動。前提：`candidate_funnel` 讀所選 strategy 的研究候選池，`status` 取自候選的 `lifecycle_state`（`pantheon:services/control-plane/bff/agora/trading_data/adapters.py:736`）；live profile 下候選池是空的就回 `DATA_MISSING`（`:729`）。2026-12-15 三位交易 persona 的策略池沒有有效成員、補池失敗；研究候選池有沒有資料要先讀回確認，沒有就記 blocked。有資料時：圖形正確；點選任一列後，Workspace 的同步器收到一個 canonical event，欄位是 `status`、值是被點的那一列；plugin 不能指定別的 group。
4. 沒有取得有效的後端狀態就不 mount；119,999 ms 有效、120,000 ms 阻擋；失敗重試不延長 lease。撤銷、切換 context revision 或 unmount 之後，舊 generation 的點擊無效；重複 mount／unmount 之後 listener 與 refcount 歸零。
5. 安裝新版本後重新開啟仍是同一個 release 與 digest；回滾到已核准的舊版本時保留原本的 immutable pin。舊版本送出的舊形狀事件仍被丟棄，並如實顯示這個限制；不修改歷史 bytes。
6. hosted CSP 下沒有 eval 或任意 script 載入；schema 或資料不符時顯示明確的 blocked／error，不降級成 mock 成功。這一條由 live 任務的 hosted 執行收證。

### 遷移與刪除條件

- **candidate**：以 source-only digest 比對當作新版本的 artifact admission；**condition**：新版本的正式 graph 身份閉合後，從新版本的路徑移除；已發布的舊 source pin 依明確的版本相容規則讀取，不重寫歷史 pin。
- **candidate**：`candidateFunnelBars.1.2.0` 的 candidate 專用 proof entry；**condition**：正式審查的版本與所有 `candidateArtifact` 測試、證據的使用者遷移完成後才處理。
- **candidate**：1.0.0／1.1.0 的 reviewed 模組與 `RetiredPluginEmitEvent` 型別；**condition**：仍是 immutable release 與歷史安裝、rollback 的編譯使用者，不能刪；要先有正式的終止相容與資料遷移決定。

### 資源與寫入上限

- **artifact_graph**：最多 256 個檔案、8 MiB graph、128 KiB canonical manifest（`pantheon:services/control-plane/bff/agora/widget_runtime_records.py:36-38`）；不放寬。
- **host_data**：每個 plugin 最多 10,000 列（`PluginRuntime.ts:95`）；事件的陣列參數最多 200 項（`:113`）。
- **cadence**：共用 status store 每 30 秒 refresh、失敗 10 秒後重試、request timeout 5 秒、lease 最長 120 秒（`revocationPolling.ts:25-28`）。
- **新增寫入**：正式啟用新增 1 個不可變的 Registry release 檔與 1 筆 plugin release record；沒有新增週期性寫入。release record 的大小與保留上限，開單前必須量測後填入。
- **cleanup**：最後一個 host unmount 時停 timer、abort request、解除 listener；不新增常駐 poller。

### 固定版本來源

- **file**：docs/contracts/agora/widget-plugin-catalog.v1.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/contracts/agora/widget-plugin-catalog.v1.json
- **file**：src/agora/plugins/loaderMap.generated.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/loaderMap.generated.ts
- **file**：src/agora/plugins/PluginRuntime.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/PluginRuntime.ts
- **file**：src/agora/plugins/reviewed/candidateFunnelBars.1.1.0.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/reviewed/candidateFunnelBars.1.1.0.ts
- **file**：src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts
- **file**：scripts/generate-plugin-manifest.mjs；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/scripts/generate-plugin-manifest.mjs
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208/evidence.json
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212/evidence.json

### 範圍界線

- 不另建 Plugin loader、runtime 或 Registry。
- 不修改 immutable 的 1.0.0／1.1.0 bytes；不把 candidate 測試等同正式的 D1 審查。

<a id="f02"></a>

## F02｜閉合 Library 安裝、升級、回滾、撤銷與重新開啟的完整 pin / context revision 一致性

**建議優先序：P0。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 不開新單：前端沒有已確認的缺陷；版本解析的分歧在後端，屬 G01；hosted 的生命週期收證屬 AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（見 F03）。

**登記簿：** RC4「Agora Dynamic Visualization & Widget Library v2.3 spec/implementation audit」列（列有上述任務）。

### 既有任務與負責範圍

- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（live，blocked）。
- AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208、AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212、AGORA-VIZ-R2-REGISTRY-V4-SYNC-FE-20261209（皆已封存 done）。

### 缺口與影響

任務紀錄裡沒有、做 G01 或 F03 時用得到的事實：

- 前端的 validator 與後端 admission 是同一個規則，已經讀 `approved_versions`（`src/agora/widgets/registry.ts:2109-2115`）；G01 合併後前端不必改版本解析。
- 503 重試沿用同一個 Idempotency-Key（`src/agora/library/LibraryInstallBindingDialog.tsx:92`、`:207`、`:263`），412 有專門的處理（`:257`）；runtime status 以 context revision 區分（`src/agora/plugins/revocationPolling.ts:89`、`:229`）。
- 安裝、升級、回滾、撤銷與 120 秒 lease 的覆蓋都是本地 fixture（`src/agora/library/LibraryJourneys.test.tsx:430` 的 Journey 4 等）。
- hosted WP8 library：run 0、skipped 1、accepted false（`docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json:65-68`）。
- hosted 執行若找出前端缺陷，屆時依登記簿流程另開。

### 驗收條件

1. 版本解析：由 G01 的驗收判定，本項不重複。
2. hosted 生命週期：安裝、升級、回滾、撤銷與重新開啟，各有同一組 served FE／BFF 的真實結果，由 AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208 收證，驗收條件見 F03。
3. 本地 fixture 通過不能代替第 2 條；hosted run 為 0 時維持未 accepted。

### 資源與寫入上限

- **cadence**：0；本項不新增測試、排程或呼叫
- **size／count／growth per day**：0；本項沒有新的 writer。hosted 執行的寫入量與清理列在 F03
- **cap／cleanup**：沿用 F03

### 固定版本來源

- **file**：src/agora/library/LibraryInstallBindingDialog.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryInstallBindingDialog.tsx
- **file**：src/lib/bff-v1/agora/library.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/lib/bff-v1/agora/library.ts
- **file**：src/agora/plugins/revocationPolling.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/revocationPolling.ts
- **file**：src/agora/library/LibraryJourneys.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryJourneys.test.tsx
- **file**：e2e/agora-shell-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-shell-hosted.spec.ts
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json

<a id="f03"></a>

## F03｜以同一組 served FE/BFF 關閉 Library 10 journeys，並回填既有 13 領域 program 驗收矩陣

**建議優先序：P0。** Repository：`ajoe734/pantheon`（runner、verifier、workflow 與 evidence）；`ajoe734/execute-plans` 提供被部署的前端。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 既有任務續作：AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（blocked）

**登記簿：** RC4「Agora Dynamic Visualization & Widget Library v2.3 spec/implementation audit」列（列有本任務）。該列寫的阻擋原因還是等待部署；任務的 `next` 已改為等 Plugin 的正式身分。

### 既有任務與負責範圍

- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208（live，blocked；owner Claude、reviewer Antigravity、等待 Antigravity；target repo pantheon；hosted track `external_wait`；最後更新 2026-12-14T00:59:53Z）。
- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208-DEV（已封存 done，#8891）、-DEV-2（已封存 done，#8901）。
- AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209、AGORA-VIZ-R2-HOSTED-PROOF-FIXTURES-20261209（皆已封存 done）。
- AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208、AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212（皆已封存 done）。

### 修改與核對檔案

- `.github/workflows/agora-viz-v23-hosted-proof.yml`
- `scripts/run_agora_viz_v23_hosted_proof.py`
- `scripts/verify_agora_viz_v22_hosted_acceptance.py`
- `docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/fixtures.json`、`static-evidence.json`
- `docs/deployment/evidence/AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208/evidence.json`（live 任務的 artifact；`origin/dev` 還沒有這個檔案）
- `execute-plans:e2e/agora-shell-hosted.spec.ts`、`execute-plans:src/agora/library/LibraryJourneys.test.tsx`（只核對）

### 缺口與影響

program 驗收還沒有通過。live 任務的驗收條件是 `verify_agora_viz_v22_hosted_acceptance.py` 對實際服務的那一對 FE／BFF exit 0 且 `overall_status=accepted`。證據由 `agora-viz-v23-hosted-proof.yml`（手動 `workflow_dispatch`）執行 `run_agora_viz_v23_hosted_proof.py` 產生，runner 自己呼叫 verifier。

runner 在登入之前先檢查 plugin fixture：fixture 與 Registry 釘的 digest 必須等於前端 build manifest 的整圖 digest（`run_agora_viz_v23_hosted_proof.py:306-367`）。不符就記入 `problems`，而登入與之後所有的檢查只在 `problems` 為空時執行（`:1296-1305`）。現在 1.1.0 釘的是 source digest、整圖是另一個 digest，所以 runner 在登入前就停，與 Plugin 無關的 Library 旅程也不會執行。

前端的 `execute-plans:e2e/agora-shell-hosted.spec.ts` 不是 program 驗收的機制。它的 hosted 分支（`:1438-1445`）要把前端 base URL 設成外部環境並提供短效 token 才會跑（`:20-39`），execute-plans 沒有任何 workflow 執行這個檔案，Pantheon 的 runner 也不呼叫它。前端最近的 evidence 記 hosted WP8 library run 0、skipped 1、accepted false（`execute-plans:docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json:65-68`）。

### 已完成與仍缺內容

runner、verifier、fixtures 與 workflow 都已合併。live 任務的 `next` 記載 Root 49156094829（FE `ec0eef45c`、BFF `36c0597d1`）已包含 #8891 與 #8901。還缺的是 Plugin 的正式身分（F01 與後繼 Registry），以及之後的一次完整執行。accepted 為 0。

### 保留的正式流程

live 任務的 owner 以實際服務的 FE／BFF SHA 手動觸發 `agora-viz-v23-hosted-proof.yml` → runner 以 dev-login 的 operator、peer、viewer（另有選用的 admin）身分，對 dev 的 FE／BFF 依序執行 edge、Library、並發 tenant、plugin status lease、Postgres、fixture probes、source checks（pytest、vitest 與 plugin manifest parity）、browser checks → cleanup → writer budget → verifier（`:1305-1344`）。

### 執行步驟

1. 解除阻擋：F01 完成（1.2.0 的 D1 與正式 graph 身分），Pantheon 的後繼 Registry 與前端鏡像合併，且這一對版本 deployed。G01 要在後繼 Registry 之前合併。
2. live 任務的 owner 以實際服務的 FE／BFF SHA 觸發 workflow。執行中途若部署換版，runner 會把前後讀到的身分差異記為 `delivery_truth` 失敗（`:1330-1341`），該次作廢重跑。
3. 依下面兩張表逐列核對 verifier 要求的 key 是否都有 hosted 觀測。只有 attestation、沒有觀測的 key 不會變成通過（`:1245-1246`）。
4. 失敗的區域重開對應的工作，不整包報 done。
5. 是否在 `execute-plans:e2e/agora-shell-hosted.spec.ts` 補 hosted 的 upgrade／rollback／revoke assertion 並接上 workflow，由 live 任務的 owner 決定。live 任務的 `next` 寫明這一輪維持 Pantheon 範圍、不重做驗證器、不做跨庫操作或新旅程；要做就先改 live 任務的範圍，不另開平行任務。

### 真正的前置條件

- **F01 與 Pantheon 後繼 Registry**：擋住整個 runner，不只 Plugin 旅程。
- **G01**：在後繼 Registry 之前合併。
- **Factor 正向**：資料授權只發給 dev-login 身分（`services/control-plane/bff/core/app_factory.py:2084-2095`），資料限 `tw_price_daily`／`tw_price_volume` 的 `1d`。runner 用 dev-login 登入（`:273-275`），符合。live 任務的驗收文字同時列了 Firebase auth；Firebase 身分拿不到 Factor 資料（見 G04）。
- **搜尋列預算**：`search_row_changes_per_mutation` 量的是 hosted 上單一 asset 的搜尋列數最大值，上限 8（見 G02）。
- **strategy lens**：至少兩個不同的 lens（verifier `:504-508`），由 `static-evidence.json` 的 `strategy_lenses` 提供（runner `:1244`）；該檔現列 3 個。
- **部署**：這一對版本要 deployed。觸發 hosted proof 是 live 任務 owner 的手動動作，不屬於 RC1 WP1.6 的部署步驟。

### 驗收條件

1. verifier exit 0 且 `overall_status=accepted`，對象是實際服務的那一對 FE／BFF；merged、deployed、accepted 分開回報。
2. 13 個區域各自通過 verifier 要求的 key。Library 10 journeys 每一條都有 hosted 觀測；run 0、skip、本地 fixture、只有 HTTP 成功或只有 attestation 都不算。
3. 執行前後 served FE／BFF、profile 與 Registry 身分一致。
4. 另一個身分讀 private asset 得到真實的 404；缺 operator、缺 activation、錯的 release／digest／ETag／status、空的 Factor、撤銷後的 readback 失敗，都導出 fail 或 blocked。
5. 新 Plugin 完成實際的 DOM 互動；升級、回滾、重新開啟時比對完整 identity；撤銷只接受同一個 installation 的精確終態。
6. cleanup：proof 建立的 release 已撤銷或下架、asset 已刪除（runner `:688-715`）；失敗時列出殘留的 ID。

### 遷移與刪除條件

- **candidate**：把本地 Chromium 或 pure verdict 的成功當成 hosted 完成的舊總結；**condition**：以新的同 pair verdict 加上 append-only 的更正指標，歷史 evidence 原文保留。
- **candidate**：第二套 hosted runner；**condition**：不新增。program 驗收只走上述 workflow。

### 資源與寫入上限

- **cadence**：手動觸發，沒有排程；同一時間只跑一個（concurrency group，`agora-viz-v23-hosted-proof.yml:34`）。
- **每次執行**：job 上限 45 分鐘（`:42`）；artifact 保留 90 天（`:295`）。
- **每次建立的 asset、release、installation 數量與 bytes**：開單前必須量測後填入。
- **累積**：proof 發布的 release 以撤銷（有 admin 身分時）或下架收尾；revoked tombstone 永不清除（`SD_FREEZE_LIBRARY_PERSISTENCE.md:394`），計入每個 tenant 10,000 筆 release 的上限（`:759`）。每次執行留下幾筆，開單前必須量測後填入。
- **cleanup**：runner 的 `cleanup` 在 `finally` 執行（`:1324-1325`）；證據不含 token 或密碼。

### 固定版本來源

- **file**：e2e/agora-shell-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-shell-hosted.spec.ts
- **file**：src/agora/library/LibraryJourneys.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryJourneys.test.tsx
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208/evidence.json
- **file**：docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md
- **file**：docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md
- **file**：scripts/run_agora_viz_v23_hosted_proof.py；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/run_agora_viz_v23_hosted_proof.py
- **file**：scripts/verify_agora_viz_v22_hosted_acceptance.py；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/verify_agora_viz_v22_hosted_acceptance.py
- **file**：.github/workflows/agora-viz-v23-hosted-proof.yml；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/agora-viz-v23-hosted-proof.yml

### 範圍界線

- 不重寫 13 領域或 10 journeys 的定義。
- 不為了得到綠燈而解除權限、entitlement、profile 或 pin gate；不從線上值反填 pin。

### 原 Library 10 journeys 對照

下表保留原驗收定義（`06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md` §11，原文照錄），source case 存在不代表 hosted 已接受；每列由 live 任務回填，不新增平行任務。runner 在 Plugin 身分不符時登入前就停，所以每一列都要等 F01 的正式身分與後繼 Registry 到位才會執行。最後一欄的 verifier 區是 `verify_agora_viz_v22_hosted_acceptance.py:492-527` 要求該 journey 出現的區域。

| 原編號 | 原驗收要求 | 現有程式／證據 | 仍需完成 | 負責範圍／前置 |
|---|---|---|---|---|
| J1 | Save a private Widget and complete workspace template, collect them, search them and reuse them across the owner's eligible workspaces. | FE src/agora/library/LibraryJourneys.test.tsx 的「Journey 1 & 2」實際儲存 ECharts/Vega Widget 並測 collection/search；同檔「keeps the canonical chart and pins in both Library payloads after serialization」含 template serialization，「Journey 6」使用 seedPublishedTemplateAsset 做 template install/uninstall。本地 case 存在，不代表完整 template save→collect→search→跨 workspace reuse 已逐 assertion 證明；hosted 分支目前主要建立 widget assets。 | 由既有 Library UI 為一個 private Widget 與一份完整 Workspace Template 各完成儲存、收藏、搜尋，跨 owner 合格 workspace 重用並 reload；核對所有 template views/widgets、pins、原 workspace 與不相關 widgets。補目前未證明的真實 template save/collection/reuse steps；不要以 seeded fixture 代替來源建立。 | verifier 區：library_experience。行為來自既有 WP8 Library（已封存 done）；含新 Plugin 的 template 另需 F01。 |
| J2 | An unauthorized user cannot discover private names, counts, thumbnails, revisions or payloads through direct IDs or search. | FE LibraryJourneys.test.tsx「Journey 1 & 2」有 user-c search items/total=0、direct ID 404；BE test_library_persistence.py::test_grants_search_predicate_and_tenant_isolation 與 test_library_normalized_pg.py::test_sql_repository_pushes_acl_and_limit_into_the_query_not_python 有既有 source cases。hosted spec 有第二身分 direct private-read 404 assertion；尚無真實執行證據。 | 以真實未授權身分核對 direct ID 與 search，逐項檢查 private names/counts/thumbnails/revisions/payloads，包含 pagination/count 與 grant撤回後快取；補 search/discovery hosted assertions，不能只用單一404取代全部隱私面。 | verifier 區：library_experience、product_boundaries。 |
| J3 | Publish/share a sanitized release, then install it as another authorized user with that user's source bindings. Author credentials/results are absent from package, metadata, logs and target workspace. | FE LibraryJourneys.test.tsx「Journey 1 & 2」檢查 redacted_fields 含 query.filters.account_id、授權 user-b；「Journey 3」修改 recipient symbol slot 為2317.TW。BE test_library_persistence.py::test_publish_requires_valid_confirmation_and_creates_sanitized_revision、test_publish_preview_redacts_forbidden_content、test_template_install_recipient_binding_and_unavailable_draft 存在。這些局部 source assertions 不能證明實際所有 package/metadata/logs/target workspace 無 author credentials/results。 | 以不同 author/recipient 的真實身分完成 sanitized publish/share→recipient install，讀回 recipient source/query bindings、release identity、workspace；逐一核對 package、metadata、受控 logs 與 target workspace 無 author credentials/results。敏感檢查只記 pass/fail與欄位摘要，不把實值收入 evidence。Widget/完整 template 都要有對應證據。 | verifier 區：library_experience、product_boundaries。Plugin 例另需 F01。 |
| J4 | Import a valid portable package into a private draft; reject executable content, forged identities, unsupported schemas and digests that do not match the payload. | FE LibraryJourneys.test.tsx「Journey 7」有 valid private draft、digest tamper、script/action、>256KiB與敏感度 cases；BE test_library_persistence.py::test_export_import_round_trip_and_hardening、test_import_attribution_verified_only_for_matching_local_release 存在。forged identities/unsupported schema 的逐欄位 assertion 完整度仍須核對；hosted portable journey 尚未證明。 | 沿現有 import UI/API 執行 valid package→private unverified draft；逐個拒絕 executable content、forged identities、unsupported schemas、payload/digest mismatch、超額輸入。確認無 workspace revision、execution authority或資料授權變化，失敗不留下半成品。 | verifier 區：library_experience。 |
| J5 | Install one Vega-backed definition and one reviewed plugin-backed definition through the same Library and canonical Registry authority. Missing runtime dependencies stay explicit; these demonstrations are required scope. | FE LibraryJourneys.test.tsx「reopens an installed v4 Library widget ... two Vega layers」、「Journey 3」、「Journey 4」及 e2e/agora-shell-hosted.spec.ts local Chromium branch 有 fixture路徑；正式 catalog/loader 仍只有舊ABI的1.0/1.1，candidate1.2未D1准入，F01已列。hosted WP8有Plugin apply/status assertions，但歷史 evidence 的 hosted run=0。 | 在同一正式 Library/Registry authority 上安裝並 reload 一個 Vega definition與一個正式 reviewed Plugin definition，驗證真資料、實際 render/click與完整 pin。missing renderer/artifact/source entitlement、錯ABI/digest皆明確 blocked，不造 fallback；Plugin 正向等正式產物。 | verifier 區：library_experience。Plugin 正向需 F01、後繼 Registry 與 G01；資料前提見 F01 驗收條件 3。 |
| J6 | Publish a new version without changing existing pins. Explicit upgrade and rollback produce normal workspace revisions and preserve independent Factor Rule identity. | FE LibraryJourneys.test.tsx「Journey 4」與 local Chromium branch 測1.0→1.1→1.0；pure verdict cases核對upgrade/rollback identities；BE test_library_persistence.py::test_upgrade_rollback_and_uninstall_flow、test_library_normalized_pg.py::test_pg16_install_upgrade_rollback_quota_limits_thresholds_and_atomic_rollback 存在。完整 Factor Rule independent identity及真實hosted upgrade/rollback尚未證明。 | 發布新版本後先讀回既有安裝仍為原pin；再由明確preview/apply升級、reload、回滾、reload，逐次驗證正常workspace revision/ETag、完整release/plugin/Registry identity與獨立Factor Rule ID/version不被 presentation upgrade 改寫。保留無關 widgets與可重試收據。 | verifier 區：version_lifecycle。舊版本的 runtime 判定需 G01，新版本需 F01。Factor Rule identity 規格沿既有 WP4（已封存 done），不新增 evaluator。 |
| J7 | Unlisting a release stops discovery and rejects new installations through direct IDs or stale search results, including when unlisting occurs between preview and apply, without deleting existing authorized installations, pins or recipient copies. Safety revocation prevents the affected plugin from executing even when installed and pinned. | FE LibraryJourneys.test.tsx「Journey 6」確有template preview後改為unlisted、apply回409且workspace revision不變；BFF client library.test.ts 有unlist-at-apply錯誤；BE test_library_persistence.py::test_unlist_between_preview_and_apply_blocks_and_leaves_workspace_untouched 存在。Plugin revoke fixture/hosted assertions存在；stale-search/direct-ID及既有recipient copies完整保留的hosted組合尚未證明。 | 真實環境先取得search結果與preview，再由author unlist；驗證新search消失、舊search/direct-ID與舊preview apply拒絕，既有授權安裝/pins/copies仍保留。另對已安裝Plugin做安全撤銷，status須精確blocked_revoked＋LIBRARY_RELEASE_REVOKED，同installation reopen為revoked_blocked且實際不能執行。 | verifier 區：version_lifecycle。runtime status 的精確判定需 G01。 |
| J8 | Permission loss stops protected data reads; a copied definition cannot grant source access, research execution or broker/order/capital actions. | FE LibraryJourneys.test.tsx「Journey 5」有Factor entitlement denial；「Journey 6」有template unavailable draft/partial copy；WidgetDataResolver.test.ts 有identity/entitlement換代與denial cache invalidation。BE test_library_persistence.py::test_collections_never_grant_access_and_mask_unavailable、test_view_only_grant_cannot_install_and_role_grant_works存在。未完整查證 copied definition所有research/broker/order/capital能力負向case；不得標covered。 | 對已安裝/複製definition撤回資料權限，確認既有cache、late response與重新開啟都停止protected reads；用正常應用邊界負向測試證明copy/share/import不授予source、research execution或broker/order/capital actions。沿原permission harness，保持合法拒絕reason。 | verifier 區：product_boundaries。Factor 資料授權只發給 dev-login 身分（見 G04）。 |
| J9 | Retry an interrupted install without duplication; reject a concurrent workspace revision conflict; never activate a partial dependency lock. | FE LibraryJourneys.test.tsx「Journey 3」有503同key retry、replay、409、412；local Chromium有503/412操作。BE test_workspace_atomic_cas.py::test_crash_before_commit_rolls_back_every_write、test_crash_after_commit_before_response_replays_exact_result，以及 test_library_normalized_pg.py PG16 audit cases1–8有source。hosted spec目前有成功replay與stale publication412，不能代替真實install中斷/並發/partial-lock證據。 | 沿原PG/transaction故障注入harness驗證commit前中斷零寫入、commit後遺失response精確replay；真實同key只一個install，換payload409；兩個同ETag更新只一勝一412，reload/repreview後可恢復。missing dependency或partial lock不得activate，Library/Workspace/pin/receipt同一原子結果。 | verifier 區：resource_operation。沿既有 SQL repository、UoW 與 Workspace lifecycle，不新建第二個 transaction layer。 |
| J10 | Measure normalized-table/index counts, retained bytes, growth, indexed search/ACL plans, concurrent tenants and cleanup at the declared hosted load; enforce quotas without pruning referenced versions or leaking private data through search projections. Verify migration/backfill and the deletion of the old global Library JSONB branch. | BE test_library_normalized_pg.py 有 migration/idempotence/drift、legacy JSONB backfill、tenant ACL/keyset SQL、test_pg16_selective_260k_search_uses_gin_for_count_and_page_and_preserves_substring_semantics、test_pg16_real_backup_restore_into_empty_db_verifies_pins_receipts_grants_cleanup_and_migrations；test_library_persistence.py有quota/retention/retired codec tests。G02盤點到_reindex_asset放大；尚未驗證宣告hosted load下的完整counts/bytes/growth/ACL/cleanup結果。 | 由既有WP8 persistence/ops owner在宣告hosted workload量測所有normalized tables/indexes counts、retained bytes與daily growth，保存EXPLAIN/ACL/keyset、concurrent tenant isolation、quota/replay rejection、retention/cleanup與referenced-version保留結果；核對migration/backfill count/digest及舊global JSONB writer/branch caller歸零。G02只修並驗≤8 search rows/16KiB per operation，不能替代本列其餘負載/ACL/保留/復原驗收。 | verifier 區：resource_operation。單次搜尋列寫入預算見 G02；G02 不能代替本列其餘的負載、ACL、保留與復原量測。不新建 load 服務、索引副本或 cleanup 排程。 |

### 原 Program 13 領域對照

下表保留原驗收領域（`03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md` §6，領域名稱照錄；「剩餘驗收」是摘要，原條文以該文件的 Required evidence 欄為準），source case 存在不代表 hosted 已接受；每列由 live 任務回填，不新增平行任務。

| 原編號 | 原驗收領域 | 目前 source 狀態 | 剩餘驗收 | 負責範圍／前置 |
|---|---|---|---|---|
| AREA01 | SD closure | 原SD、四份freeze、Registry/schema bundle與各WP實作source均存在；本次未逐一重審SD§14所有interface決策，不標整體closed。 | 依原SD§14核對每個實際consumer的schema/import/operation/storage/error/concurrency決策與versioned fixtures；只要還有概念 placeholder 或未定的共享接線 owner，本區就不通過。 | F03只彙整證據；既有WP0/WP2及各SD owner提供決策，F01/G01只承接Plugin版本相關殘項。 |
| AREA02 | Canonical entry points and retirement | 本次F06與BE cleanup有實際刪除差異與caller證據；仍有F04 retired-host spec/probe遷移、G01重複resolver、G03取消特例等待完成路徑。 | 逐operation交caller矩陣、唯一實作/writer、registration/dependency檢查、compatibility截止與刪除證據，不得有 retired-path fallback；verifier 另要求 evidence 帶 `retirement_ledger`（`:595-599`）；核對原Workspace Alias A等歷史退場義務是否已在原owner關閉，未核對不得稱全退場。 | 原各WP退場owner；F04、G01、G03既有slice；F06 由 FE-DEAD-CODE-CLEANUP-R2-20261215 交付。原Alias退休仍屬WP8 Backend Workspace lifecycle。 |
| AREA03 | Parallel integration | 原08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md與中央工作包已有責任/依賴；source存在不等於所有producer commits與shared-file wiring已交付。 | 以實際task/PR與producer artifacts核對08依賴，記錄同檔wiring作者及順序；G01 先合併，F01 的正式啟用單向依賴 G01；不新增泛用integration dispatcher。 | 原program/WP integration owner；F01、G01 的產出；F03收證。 |
| AREA04 | Canonical contracts | FE Registry/generated types、Plugin catalog/loader、BE immutable Registry releases均存在；G01 approved_versions/status分歧及F01 source/graph pin未閉合是已確認殘項。 | 同一served pair的FE/BFF/OpenClaw Registry/schema/type checksum一致；已發布old recipes/pins可讀，unsupported version明確拒絕；新release不可覆寫歷史bytes。 | 既有WP2 FE/BE/OpenClaw contract owner；G01＋F01補相應殘項，F03核對。 |
| AREA05 | Data and calculation | WidgetDataResolver、Data V2、Factor executor/provider source與tests存在；G03 的取消缺陷目前沒有正式呼叫者會走到；G04 列出 reader 的設計邊界，不能由adapter存在宣稱其他頻率或身分已啟用。 | 真實source/query/cache identity、timestamp/per-bar PIT、null/invalid與合法0、versioned Factor parity、cold CPU/queue/cancel與無關BFF latency逐項留證。 | 原WP1/WP4 Data/Factor owner；G03 修共用 executor，G04 是路線圖；F03只在相關journey使用其證據。 |
| AREA06 | Vega-Lite | FE src/agora/widgets/adapters/VegaLiteChartAdapter.tsx、vegaLiteCompiler.ts、vegaLiteSecurity.ts及adapter tests存在；WP5與WP1/WP5 admission evidence為歷史local證據。 | same-pair hosted下驗代表composition/linked selections、真CSP/allowlist、resize/restore、error isolation、cleanup與原SD measured budgets；Factor例依真實Factor資料。 | 既有WP5 FE renderer／OSS-A與CSP owner；F03 J5/相關program row收證，不新建renderer任務。 |
| AREA07 | Plugin Runtime | Host/status lease、candidateArtifact graph與lifecycle tests存在；正式catalog仍舊ABI1.0/1.1，candidate1.2未正式准入。 | 真實D1 proposal/review/CI/build-allowlist/Host/activation/revocation全鏈對上exact artifact；真資料、private access、互動、upgrade/rollback與資源回收逐項驗收。 | F01＋G01原WP7/WP2 owner；F03 J5–J7收hosted證據。 |
| AREA08 | Library experience | Library UI/client/repository與FE local journeys存在；完整Widget＋Workspace Template真實personal/private collection、share/recipient flow尚未同pair驗收。 | 依J1–J5完整走兩種asset的save/collection/search/reuse/share/publish/install/export/import與recipient binding；不可用Widget-only或fixture seed代替Template來源流程。 | 原WP8 FE/BE Library owner；F03承接J1–J5。 |
| AREA09 | Version lifecycle | FE local upgrade/rollback/revoke與BE lifecycle tests存在；舊pin/runtime status一致性仍需G01，歷史browser evidence明示hosted未驗。 | J6/J7逐次驗immutable pins、不silent upgrade、明確preview/apply/revision、rollback、deprecation/access withdrawal/revocation；保持獨立Factor Rule identity。 | F03；G01 resolver、F01新Plugin正式artifact只限制對應版本情境；原WP8/WP7 authority不變。 |
| AREA10 | Workspace lifecycle | WorkspaceGridEditor、LibraryInstallBindingDialog、BE test_workspace_atomic_cas.py與local template install/uninstall cases存在；至少兩strategy lenses＋Library template的同一路徑完整hosted證據未核對。 | 至少兩strategy lenses與一Library template使用同一proposal/preview/apply/revision；無未授權或未確認mutation，CAS/retry/readback與不相關widgets保留按J9核對。 | 原Backend Workspace lifecycle／WP8 FE wiring owner；F03 J1／J6；verifier 在本區要求至少兩個不同的 strategy lens（由 `static-evidence.json` 的 `strategy_lenses` 提供）與 flows `library_template_same_path`、`no_unsolicited_mutation`；J9 的 verifier 綁定在 AREA12。不新建第二accept入口。 |
| AREA11 | Product boundaries | WidgetDataResolver走BFF、Library client及hosted spec的management-call負向檢查存在；PluginHost private denied tests存在。尚未逐assertion確認所有UI/errors/recipes對內部identity與完整權限面。 | ordinary refresh/Library metadata不走OpenClaw/MCP；J2／J3／J8（verifier 綁定）驗無source escalation、copy/import不能授予research/broker/order/capital，UI/errors/plugin/shared recipes不洩漏內部identities。 | 原WP6 Agora Servant與Persona/OpenClaw邊界owner，加WP8 access owner；F03收跨能力證據。 |
| AREA12 | Resource operation | PG normalized/search/backup tests、storage manifest、Factor executor caps及FE production bundle/Plugin graph checks存在；本次build通過只證明可構建，不證明所有route/renderer或hosted load預算。 | J9 與 J10（verifier 綁定）；完整J10 SQL/index/concurrency/migration/retention/cleanup；storage manifest 的 writer 登記；G02單次search-write預算；G03 cold CPU/queue/cancel；同宣告workload的每route/renderer實際載入成本。各owner保留writer caps、daily growth與cleanup證據，不能用單一800KiB management entry代替全Agora budget。 | F03彙整原WP8 storage/ops、WP4 Factor、WP5/WP7 FE build/OSS owners；G02/G03只補其子項，不替代完整resource驗收。 |
| AREA13 | Delivery truth | source/evidence/部署workflows存在；本工作包與F06為source交付，並沒有產生新hosted accepted證據。既有browser-verdict evidence explicitly hosted run=0。 | 逐row記compatible exact source/artifact/deployment identities、profile、Registry/data版本與hostedverdict；分開documentation/source/merged/deployed/accepted。依原流程提供read-only probe，只有無法有probe者才用原Human/Ops fallback；mutatingjourney證據仍受原owner/rule約束。 | 既有program hosted acceptance與RC1 delivery owner；F03輸出原矩陣，F04只遷移驗收義務，L12保留部署責任。 |

<a id="f04"></a>

## F04｜遷移仍必要的舊 hosted 驗收義務到現有入口，修正仍被呼叫的 retired-host guard

**建議優先序：P1。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC4 WP4.6「replaced code and retired entry points stay in the repository」列；寫入證明的主機分歧在 RC4「Hosted write-proof path pins two different hosts」列（#8945）

### 既有任務與負責範圍

- 沒有任務擁有本項。RC1 WP1.6 第 4 步（4b–4e）是部署管線的工作：4b 部署接受 push 產物、4c controller 直接派部署、4d 刪 gate 的 dispatch 模式與 watchdog、4e 刪 ACM；不含 hosted 驗收 spec 的遷移。4b 是 FE-DEPLOY-ACCEPT-PUSH-CANDIDATE-20261213（已封存 done），4c 是 DEV-ROOT-DEPLOY-FROM-PUSH-CANDIDATE-20261215（已封存 done，merged，等 hosted 驗收），4d、4e 還沒有任務。
- FE-DEAD-CODE-CLEANUP-R2-20261215（execute-plans PR #1241，2026-12-15 14:05Z merged，`122eb1f43a`）：刪除三個 wrapper，並在 `docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md` 把下列義務交給本項。三個 wrapper 已不在 `origin/dev`。
- execute-plans PR #729「DEV-HOSTED-JOURNEY: retire the pinned dev host」（open，2026-09-04 之後沒有更新，TaskStore 沒有對應的任務）：改過同一批檔案。開單時先決定沿用或關閉。
- PPL-ALLOC-009、AG-DYNUI-FULL-006（皆已封存 done）：PPL spec 與 winner-branch spec 所屬的任務。

### 修改與核對檔案

- `e2e/agora-winner-branch-hosted.spec.ts`
- `e2e/agora-narrow-responsive-hosted.spec.ts`
- `e2e/persona-interaction-cross-repo-hosted.spec.ts`
- `e2e/trade-journeys-cross-repo-hosted.spec.ts`
- `e2e/30-management-data-source-control.spec.ts`
- `e2e/ppl-alloc-009-cross-repo-hosted.spec.ts`
- `scripts/probe-persona-governed-proposal-live.mjs`
- `scripts/ensure-persona-hosted-proof-servant.mjs`（只核對；已要求現行主機）
- `src/test/deploy-safe-defaults.test.ts`
- `src/test/persona-hosted-proof-credentials.test.ts`
- `crawl_final.mjs`
- `.github/workflows/pantheon-integration-gate.yml`
- `.github/workflows/pfg-agora-journey-e2e-hosted-acceptance.yml`、`.github/workflows/pfg-mgmt-journey-e2e-hosted-acceptance.yml`
- `e2e/helpers/auth.ts`
- `pantheon:scripts/verify_external_source_management_acceptance.py`（只在新增 producer 的同一個變更裡改）

### 缺口與影響

三個 manual wrapper（`agora-hosted-acceptance.yml`、`srcm-p1-mgmt-ui-hosted-acceptance.yml`、`ppl-alloc-009-hosted-acceptance.yml`）的預設值與 target guard 都只允許退休的 `35.201.204.12.sslip.io` 主機。它們共 14 次執行（2、4、8 次，2026-07-24 至 2026-08-30）全部失敗，所以刪除不減少實際覆蓋；但下面四組義務要有人承接。

**一、刪除後沒有任何 workflow 執行的驗收**

| # | 驗收 | 原 wrapper | 目前狀態 |
|---|---|---|---|
| A1 | `e2e/agora-winner-branch-hosted.spec.ts` | `agora-hosted-acceptance.yml` | 無 runner |
| A2 | `e2e/agora-narrow-responsive-hosted.spec.ts` | 同上 | 無 runner |
| A3 | `e2e/persona-interaction-cross-repo-hosted.spec.ts` 的 `@mobile-basic` case（`:735`） | 同上 | integration gate 只以 `--grep '@desktop-full'` 執行同一檔案（`pantheon-integration-gate.yml:1367-1368`、`:1968-1969`），mobile case 無 runner |
| A4 | `e2e/30-management-data-source-control.spec.ts` 的 `unmocked hosted` case | `srcm-p1-mgmt-ui-hosted-acceptance.yml` | 無 runner |
| A5 | `e2e/ppl-alloc-009-cross-repo-hosted.spec.ts` | `ppl-alloc-009-hosted-acceptance.yml` | 無 runner，且 spec 自身寫死退休主機 |

`e2e/agora-product-journey.spec.ts` 仍由 PFG Agora workflow 與 integration gate 執行，不在此列。`e2e/trade-journeys-cross-repo-hosted.spec.ts` 的 `@mobile-basic` case（`:351`）一直沒有 runner，與這次刪除無關。

**二、只存在於 wrapper、spec 本身沒有的防護**

| # | 防護 |
|---|---|
| G1 | checkout 的 HEAD 必須等於預期 FE SHA |
| G2 | FE／BFF 預期 SHA 必填且為完整 40 碼；spec 內的配對檢查在兩個 SHA 都有設時才執行 |
| G3 | 缺少登入憑證時失敗；spec 在沒有 token 時是 skip |
| G4 | tenant 固定為 `tenant-dev` |
| G5 | 證據檔缺少時上傳失敗，並保留 90 天 |

wrapper 刪除後，沒有任何測試斷言這五項。

**三、仍寫死退休主機的地方**

- `e2e/persona-interaction-cross-repo-hosted.spec.ts:59-60`（斷言在 `:216`、`:248-249`）：integration gate 仍呼叫（`:1367`、`:1968`）。
- `e2e/trade-journeys-cross-repo-hosted.spec.ts:46-47`（斷言在 `:115-116`、`:205`）：integration gate 仍呼叫（`:2001`）。
- `e2e/ppl-alloc-009-cross-repo-hosted.spec.ts:64-65`（斷言在 `:278-279`，network filter 在 `:380`、`:423`）。
- `scripts/probe-persona-governed-proposal-live.mjs:26`，guard 在 `:132-135`：BFF 主機不是退休主機就拒絕，除非設了 `PANTHEON_PINT_ALLOW_NONSTANDARD_DEV_HOST`。integration gate 有兩處呼叫它（`:1196`、`:1964`），都沒有設這個 override。
- `src/test/deploy-safe-defaults.test.ts:110`：斷言現行路由的文字「包含」`35.201.204.12`；spec 遷移後這條會失敗，要一起改。
- `src/test/persona-hosted-proof-credentials.test.ts:24-25`：測試用的 URL 字串。
- `crawl_final.mjs:2`：沒有呼叫者的腳本。
- 三個 wrapper 本身（已由 PR #1241 刪除）。

`authorized-write-proof` job（`pantheon-integration-gate.yml:1726`）在同一個 job 裡先跑 `scripts/ensure-persona-hosted-proof-servant.mjs`（`:1951`；它只接受 `api.dev.mvl-cap.tw`，script `:120-122`），再跑上面的 probe 與兩個 spec；所以這個 job 對任何一個主機都過不了。這些步驟只在手動的寫入證明路徑執行（`PANTHEON_PINT_HOSTED_PROBE` 預設 `"false"`，`:485`；步驟條件 `:1358`；job 條件 `:1729-1740`），一般 push／PR 的 gate 不受影響。

不必改的：`PANTHEON_OLD_BFF_URL`（`pantheon-integration-gate.yml:459`、`branch-ci.yml:254`）是用來偵測誤連舊 target 的 negative sentinel；`src/test/paired-release-workflow.test.ts:341` 斷言 gate 不含退休位址。

**四、SRCM browser evidence 沒有 producer**

`pantheon:scripts/verify_external_source_management_acceptance.py` 的 full 模式只接受 `ajoe734/execute-plans` 的 `srcm-p1-mgmt-ui-hosted-acceptance.yml` 所產生的 `pantheon.external-source-management.browser-evidence.v2`（`:56`、`:1348-1360`），並要求 10 條 journey 各有截圖與 HAR 條目（`:60-71`、`:1362-1367`、`:1407-1414`）。那個 workflow 只跑一條唯讀 case、沒有擷取 HAR（`srcm-p1-mgmt-ui-hosted-acceptance.yml:148-157`），從未產生這種 evidence；execute-plans 也沒有其他程式產生這個 schema。所以 full 模式在 wrapper 刪除之前就無法通過：缺的是 producer。新增 producer 的人要在同一個變更裡改掉 verifier 釘住的 workflow 名稱；這個檢查維持 fail-closed，不放寬。

### 已完成與仍缺內容

三個 wrapper 已由 PR #1241 刪除。spec、probe 與 gate 都還沒改；A1–A5、G1–G5、主機遷移與 SRCM producer 全部未做。

### 保留的正式流程

現有的 integration gate 與 PFG hosted workflows → 既有的 Playwright spec 與 `e2e/helpers/auth.ts` → `app.dev.mvl-cap.tw`／`api.dev.mvl-cap.tw` → 同一對版本的 evidence。部署入口仍只有 `pantheon-dev-fe-deploy.yml`／`deploy-dev-vm.sh`；不新增部署入口或 dispatch。

### 執行步驟

1. A1、A2、A4：用清理文件「現有 runner 命令與必要前置」列的命令在現行主機執行，接到現有的 PFG hosted workflow 或 integration gate；接到哪一個由前端領域的負責對話決定。A3：在已經跑 `@desktop-full` 的地方加跑 `@mobile-basic`，或在承接的 workflow 跑整個檔案。
2. 把 G1–G5 做進承接的 runner，並補上斷言這五項的測試。
3. A2 的 `deploymentGate` 要求 `VITE_BFF_REAL_WRITES` 為 `"false"`（`e2e/agora-narrow-responsive-hosted.spec.ts:77-89`）。先讀 hosted 的 `deployment.json` 確認目前的 profile；不符時由產品與前端的負責人決定驗哪個 profile，不刪這個 gate。
4. 把第三組的 spec 與 probe 改成現行主機契約（`e2e/agora-product-journey.spec.ts:52-53` 與 `ensure-persona-hosted-proof-servant.mjs:120-122` 已是現行主機）；`PANTHEON_PINT_ALLOW_NONSTANDARD_DEV_HOST` 不成為正常流程。同時修改 `deploy-safe-defaults.test.ts:110` 與 `persona-hosted-proof-credentials.test.ts:24-25`；刪除 `crawl_final.mjs`。
5. A5 另外要遷移 deployment gate、network capture／filter 與登入流程；quarter 與 run key 改成每次顯式輸入（目前預設 `2026-Q3` 與 `local`，`:41`、`:46`）。完成之前維持 blocked；只換 env 不算遷移。
6. SRCM：決定 producer 放在哪個現有 workflow，產出符合 schema 的 evidence（10 條 journey、截圖、HAR），並在同一個變更裡更新 verifier 釘住的 workflow 名稱。
7. 補 target-boundary 測試：退休主機被拒、現行主機通過、exact pair 不符就停。

### 真正的前置條件

- **接線位置**：先與 RC1 WP1.6 的負責對話確認 4d 的範圍。4d 計畫刪除 gate 的 dispatch 模式；A3 與第三組的兩個 spec 目前只在 gate 的 `workflow_dispatch` 寫入證明路徑執行，不要接到即將刪除的路徑上。
- **A5 的正向驗收**：需要輸入的季別有可提交的 quarterly-ranking recommendation（spec `:965`、`:1054`），並要求 hosted manifest 的 `deploymentState` 是 `accepted`（`:291`）。2026-12-15 三位交易 persona 沒有有效的池成員、補池失敗、12/14 的每日循環失敗，這個樣本目前可能產生不了。遷移後先用 spec 的唯讀診斷模式（`:642-646`）確認，再排正向執行。
- **A2 的 profile**：見步驟 3。
- **憑證**：hosted 憑證與短效 session 由現有的負責人提供，不寫進 repository 或證據。

### 驗收條件

1. A1–A5 各有一個會執行它的現有 workflow 或 job，最近一次執行不是 skip。
2. G1–G5 在承接的 runner 生效，並各有測試斷言。
3. execute-plans 的程式、workflow 與測試不再出現退休主機，只剩 `PANTHEON_OLD_BFF_URL` sentinel 與 `paired-release-workflow.test.ts:341` 的否定斷言。
4. probe 不設 override 就通過現行主機的 target 檢查，其他主機被拒；既有的 same-pair、auth 與負向檢查不降級。
5. `authorized-write-proof` job 的 servant preflight、probe 與兩個 spec 對同一個現行主機都通過 target 檢查。
6. profile 不符、缺憑證、exact SHA 不符或測試被 skip，都不算 accepted。
7. SRCM verifier 的 full 模式仍然 fail-closed；有 producer 之前不宣稱 SRCM 的 browser 驗收通過。

### 遷移與刪除條件

- **candidate**：三個只允許退休主機的 wrapper；**condition**：已由 FE-DEAD-CODE-CLEANUP-R2-20261215 刪除；spec 與歷史 evidence 原樣保留。
- **candidate**：proposal probe 與 PPL spec；**condition**：有呼叫者或未完成的驗收，不能刪；先修主機與登入契約。
- **candidate**：`crawl_final.mjs`；**condition**：沒有呼叫者，隨本項刪除。
- **candidate**：gate 的 dispatch 結構；**condition**：屬 RC1 WP1.6，不在本項。

### 資源與寫入上限

- **cadence**：手動或 post-deploy；不新增 cron、runner service 或部署入口。
- **caps**：三個 wrapper 原本是 job 30 分鐘、artifact 保留 90 天（`agora-hosted-acceptance.yml:42`、`:241`）；兩個 PFG workflow 也是 30 分鐘、90 天。接到現有 workflow 後沿用該 workflow 的上限，不自動放大。
- **每次多出的執行時間與 artifact 大小**（含 SRCM producer 的 HAR 與截圖）：開單前必須量測後填入。
- **cleanup**：runner output 以本次的 run key 命名；業務資料既有的 finally cleanup 保留；證據不含 token 或密碼。

### 固定版本來源

- **file**：.github/workflows/agora-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/agora-hosted-acceptance.yml
- **file**：.github/workflows/srcm-p1-mgmt-ui-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/srcm-p1-mgmt-ui-hosted-acceptance.yml
- **file**：.github/workflows/ppl-alloc-009-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/ppl-alloc-009-hosted-acceptance.yml
- **file**：.github/workflows/pantheon-integration-gate.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/pantheon-integration-gate.yml
- **file**：e2e/ppl-alloc-009-cross-repo-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/ppl-alloc-009-cross-repo-hosted.spec.ts
- **file**：scripts/probe-persona-governed-proposal-live.mjs；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/scripts/probe-persona-governed-proposal-live.mjs
- **file**：e2e/agora-narrow-responsive-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-narrow-responsive-hosted.spec.ts
- **file**：e2e/30-management-data-source-control.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/30-management-data-source-control.spec.ts
- **file**：e2e/persona-interaction-cross-repo-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/persona-interaction-cross-repo-hosted.spec.ts
- **file**：e2e/trade-journeys-cross-repo-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/trade-journeys-cross-repo-hosted.spec.ts
- **file**：src/test/deploy-safe-defaults.test.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/test/deploy-safe-defaults.test.ts
- **file**：scripts/verify_external_source_management_acceptance.py；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/verify_external_source_management_acceptance.py

### 範圍界線

- 不探測退休主機。
- 不改 RC1 的部署與 watchdog 設計。
- 不把 wrapper 的刪除當成 hosted 驗收已通過。
- 不放寬 SRCM verifier 的 producer 檢查。

<a id="f05"></a>

## F05｜修正 Strategy Performance 把 unavailable／unhealthy 顯示成綠色

**建議優先序：P2。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC6「The Agora strategy performance page shows an unavailable source in green」列（#8945）

### 既有任務與負責範圍

- AG-DYNUI-LIVE-PERFORMANCE-010（已封存 done）：`healthClass` 的來源任務。
- FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127（已封存 done）：改過同一頁，沒有改這個函式。

### 修改與核對檔案

- `src/agora/pages/strategy-performance/StrategyPerformancePage.tsx`（`healthClass`，`:239-251`）
- `src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx`
- `src/agora/i18n.ts`（只在既有的鍵不足時）

### 缺口與影響

`healthClass` 用子字串判斷，而且先判正向：`includes("healthy")` 或 `includes("available")` 就回綠色。`unavailable` 含 `available`，`unhealthy` 含 `healthy`，所以異常狀態顯示成綠色。

後端的 `performance_surface_status` 只回 `ok`、`degraded`、`unavailable`（`pantheon:services/control-plane/bff/agora/performance/service.py:530-544`）。結果是 `unavailable` 顯示綠色；`ok` 不符合任何分支，落到中性灰。badge 在 `:1523`，資料列由 `sourceHealthRows`（`:213-225`）組出。測試檔沒有 source-health badge 顏色的案例。

### 已完成與仍缺內容

缺陷已在 source 確認，尚未修改。

### 保留的正式流程

BFF 的 performance source-health status → 既有的 status label 與明確的對照表 → 同一個 `StrategyPerformancePage` badge。

### 執行步驟

1. 列出 `sourceHealthRows` 與 BFF 契約會出現的 status 與缺值處理；統一 trim 與大小寫之後做 exact mapping，不靠子字串的先後順序。
2. `ok`、`healthy`、`available`、`declared` 用正向色；`unhealthy`、`unavailable`、`error`、`missing` 用異常色；`degraded`、`stale`、`partial` 用警示色；其他值保持中性並顯示原狀態。
3. 用既有的頁面測試渲染真實的 source-health 列，驗證看得到的 label 與樣式，包含 `ok`、`unavailable`、`unhealthy`、大小寫與未知值；不只寫一個複製實作的對照表測試。

### 真正的前置條件

無。

### 驗收條件

1. `unavailable` 與 `unhealthy` 的 badge 不是正向綠色；`ok`、`healthy`、`available` 是正向色。
2. 未知的 status 不顯示為健康；大小寫與空白只依既定的 normalize 處理；空值不拋例外。
3. 中英文 label 與既有的狀態語意一致；不改 PnL、source-health 的 API payload 或後端的健康判定。

### 遷移與刪除條件

- **candidate**：`includes("healthy")`／`includes("available")` 的子字串分類；**condition**：由同一個函式裡的 exact mapping 取代；不另建平行的 badge 元件。

### 資源與寫入上限

- **resource_writes**：none
- **cadence**：none
- **cleanup**：none

### 固定版本來源

- **file**：src/agora/pages/strategy-performance/StrategyPerformancePage.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/pages/strategy-performance/StrategyPerformancePage.tsx
- **file**：src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx
- **file**：docs/deployment/evidence/FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127/evidence.json

### 範圍界線

- 不重新計算績效，不改 provider 或健康分數。

<a id="f06"></a>

## F06｜前端死碼清理

**建議優先序：P1。** Repository：`ajoe734/execute-plans`。文件狀態：`SOURCE_MERGED`。

**處置：** 不開新單：清理由 FE-DEAD-CODE-CLEANUP-R2-20261215 交付，execute-plans PR #1241 已於 2026-12-15 14:05Z merged（`122eb1f43a`）。

**登記簿：** RC4 WP4.6「replaced code and retired entry points stay in the repository」列（#8945）

### 既有任務與負責範圍

- FE-DEAD-CODE-CLEANUP-R2-20261215（execute-plans PR #1241，merged）。PR #1240 是它取代的前一版，已關閉、未合併。

### 缺口與影響

範圍：刪除 40 個未使用的 source module、3 個只允許退休主機的 manual workflow、16 個 direct dependency，package-lock 移除 39 個節點。清單與本地驗證在 `docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md`。部署與 hosted 驗收依正式 gate 判定。三個 workflow 刪除後失去 runner 的驗收由 F04 承接。

### 驗收條件

1. 40 個模組、16 個套件與 3 個 workflow 在合併後的 `dev` 沒有剩餘的使用者：已由 #1241 的獨立審查確認。
2. 下一個帶有 `122eb1f43a` 的前端版本部署後，既有的頁面巡檢沒有因為缺少模組而失敗。這一條尚無結果。
3. 失去 runner 的驗收全部列在維護紀錄，並由 F04 承接。

### 資源與寫入上限

- **cadence**：0；沒有新增排程、工作或 writer
- **size／count**：淨減 4,979 行產品程式；evidence.json 338 行（上限 400）
- **growth per day**：0
- **cap／cleanup**：不適用

### 固定版本來源

- **file**：docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md；**url**：https://github.com/ajoe734/execute-plans/blob/122eb1f43ac5e2162c295c26ce21f58e2510958b/docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md
- **file**：docs/deployment/evidence/FE-DEAD-CODE-CLEANUP-R2-20261215/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/122eb1f43ac5e2162c295c26ce21f58e2510958b/docs/deployment/evidence/FE-DEAD-CODE-CLEANUP-R2-20261215/evidence.json
- **file**：package.json；**url**：https://github.com/ajoe734/execute-plans/blob/122eb1f43ac5e2162c295c26ce21f58e2510958b/package.json
- **url**：https://github.com/ajoe734/execute-plans/pull/1241
