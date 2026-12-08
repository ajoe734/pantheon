# 發布註記：Agora 實作驗證固定快照

本頁發布完整驗證報告；**測試結果屬於 2026-12-08 11:56 的固定快照，並未針對後續提交重新驗收**。下方保留原報告，文中的「目前」以該輪時間為準。

| 範圍 | 已驗證的來源／發布前進度 |
|---|---|
| 原後端測試來源 | Pantheon `a4a7056ff533d9b5af655055971ddd13cdb5eabd` |
| 原前端測試來源 | execute-plans `3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b` |
| 原結果 | 623 個既有案例全部通過；52 個新增案例為 28 通過、24 失敗。共 675 個案例，651 通過、24 失敗；失敗數不等於獨立 bug 數。 |
| 發布前 GitHub 回讀 | **2026-12-08 13:00:54 Asia/Taipei**：Pantheon dev `6ae45e5a9733b83d0e285d1cf20110a5819d1580`；前端 dev 仍為上述 SHA。 |
| Factor 最新進度 | [PR #8605](https://github.com/ajoe734/pantheon/pull/8605) 已於 **12:55:50 Asia/Taipei** 合併，merge `92d480147e374f86d075aca606c613007c8f0a93`。該變更涉及 evaluator、provider、API 與 Registry。 |
| Library 最新進度 | [PR #8606](https://github.com/ajoe734/pantheon/pull/8606) 在回讀時為 **OPEN**，head `30a81442f55a3cc57f66b100d37ca52196560682`；diff 已含 normalized PostgreSQL Repository、migration、測試與契約更新，尚不代表通過本報告的交易與重播驗收。 |

**新版驗收邊界：**原 Factor 數值／時間對齊／PIT／provider 結論，以及「缺少 Factor Registry entry」與跨 repo contract checker 的 PASS，不能直接套用到 #8605 合併後的版本。本次發布沒有重跑新 head 的產品案例。Library `trading_room/`、普通 `trading_data/adapters.py` 與三份 CSP 設定在原測試來源到上述發布基線間未變；這只保留原問題的來源適用性，並非新版本的完整驗收。#8606 是後續修正 PR，正文的歷史進度不能用來否定它已開始實作。

## GitHub 證據與重跑入口

- [後端與共用證據、重跑限制及檔案清單](./verification_2026-12-08/README.md)
- [前端與真瀏覽器證據](https://github.com/ajoe734/execute-plans/tree/task/AGORA-VIZ-AUDIT-EVIDENCE-FE-20261208/docs/verification/agora_2026-12-08)：依原 repo 歸屬放在 execute-plans。
- 各 repo 的 `publication_manifest.json` 列出實際發布的檔案、原始 SHA256 與位元組數。歷史報告所述的完整 ZIP 是原交付封裝；本 PR 沒有把跨 repo 原始碼、依賴、資料庫 cluster 或產物 ZIP 複製進 Pantheon。
- 本次增加報告、索引與證據，沒有宣告 SD 完成、產品修復、部署成功或 canonical review 通過。發布分支識別碼不等於已登錄的 TaskStore 工作項目。

---

# Agora 最新開發完整驗證報告

**結論：部分修正方向正確，但目前整體不通過修正版 SD 的驗收。** 已以真正 PostgreSQL、實際 HTTP routes、前端真實模組、正式 build 與 Chromium 重現資料一致性、查詢語意及 CSP 相容性問題。既有綠燈不能證明新契約已完成。

- 稽核日期：2026-12-08，Asia/Taipei。
- GitHub 最後盤點截點：11:56:42（UTC 03:56:42）。
- 範圍：Agora 動態視覺化開發鏈，包括 Workspace、Library、trading-data、Factor、Registry／合約生成、FE resolver、Plugin／renderer、CSP，以及相應 PR／CI／公開部署版本。
- 測試來源：Pantheon **a4a7056ff533d9b5af655055971ddd13cdb5eabd**；execute-plans **3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b**。
- 最後盤點時 Pantheon dev 已前進到 **935b2a28de55184cddd5d8cd78d1a1097b49172c**。新增 27 個檔案變更屬 Persona／工具治理等工作；整個 bff、Agora specs、Registry、相關 CSP 與本次修正版文件路徑，對已測 a4a7056 的 diff 為空。沒有把較新整個 repository head 說成重新跑過所有 suite。
- 這輪保留產品來源、GitHub、canonical TaskStore 與部署狀態不變。建立的是隔離稽核環境、測試與報告。沒有對線上業務資料執行寫入。

## 一、實際執行與證據品質

### 1. 測試統計

| 範圍 | 通過 | 失敗 | 跳過 | 解讀 |
|---|---:|---:|---:|---|
| 既有完整 trading_room suite，真 PostgreSQL 可用 | 148 | 0 | 0 | 含原本需要 TEST_DATABASE_URL 的四個測試 |
| 既有 trading-data／Factor／Registry／feature catalogue 測試 | 160 | 0 | 0 | 範圍與 exact command 見 data/existing_command.json |
| 前端既有 Agora／Plugin／Workspace／transport 測試 | 289 | 0 | 0 | 12 個檔案 |
| 前端 contract／provenance 測試 | 18 | 0 | 0 | 2 個檔案 |
| 前端 i18n guard | 8 | 0 | 0 | 1 個檔案 |
| 新增 Library／Workspace HTTP replay 驗收 | 2 | 4 | 0 | memory 與真 PostgreSQL 各自驗證 |
| 新增真 PostgreSQL isolation／CAS 驗收 | 2 | 2 | 0 | 同 instance 失敗；循序持久化及不同 instance CAS 對照通過 |
| 新增實際後端 HTTP 語意驗收 | 15 | 11 | 0 | 真 router／identity／scope；普通資料使用真正 memory owner |
| 新增前端真實模組契約驗收 | 9 | 7 | 0 | 真 resolver／client／Registry／mapper，HTTP 邊界 capture |

合計：**623 個既有案例全部通過；52 個新增驗收案例有 28 個通過、24 個失敗。** 本輪選定範圍共 675 個案例，651 通過、24 失敗。24 個失敗包含同一根因在不同 backend／情境的重現，並非 24 個獨立 bug。新增的目標契約斷言刻意保持失敗，沒有設為 xfail 或修改產品使測試變綠。

另外完成：

- typecheck:app、typecheck:agora：通過。
- 原 canonical contract:drift：通過，52 schemas、99 routes、78 SHA entries、2 Registry releases 對齊。
- production strict-live build：通過，Vite 報告 30.82 秒。
- 現有 bundle budget：通過，量測範圍詳見第七節。
- 真 Chromium + 精確 Firebase dependency：三份 CSP 均阻擋 Google popup 所需腳本，測試用精確 allowlist 正向對照可載入該腳本。
- 公開 hosted metadata／首頁 CSP：兩次 GET readback；未登入、未操作業務資料。

### 2. 環境與限制

新增 Library database 整合驗證及原本四個需要資料庫的案例使用 PostgreSQL 16.2、psycopg 3.3.9，fsync=on，經實際 mounted FastAPI routes。既有整套 suite 仍包含原有單元測試與各自 fixtures，沒有把每個單元測試都稱為真 SQL 測試。PostgreSQL 限定 loopback、使用全新測試 cluster，測後已 shutdown。新增併發案例以 threading Events 控制正式 library_read／library_commit callback 的交錯點，沒有替換 production store method 或 driver。

Data 測試使用真 FastAPI route、extract_identity／role／scope 與 repository 明示支援的測試 token 模式；普通資料用真 MemoryResearchPlanStore／TradingRoomStore。Factor 沒有實際 production provider，故使用有明確標記的 rule／dataset provider fixture。這些不是 hosted 故障證據。

前端安裝 lockfile 相依後執行真 Vitest／TypeScript。原 global setup 的 Playwright browser download 遭遇 CDN Site Unavailable，遂使用保留 plugins、aliases、environment、setupFiles 的 audit config，只省略該下載 preflight。所選 module／jsdom 測試是真正執行，但不是宣稱未修改的完整 browser CI suite 已通過。圖表既有測試 mock ECharts／Recharts，不等同畫布、視覺或 frame-time 驗收。

獨立瀏覽器驗證使用 Chromium 158.0.8127.0、Firebase 12.16.0／@firebase/auth 1.13.3。所有外部 OAuth 網路均攔截，正向對照只證明腳本允許載入，沒有假裝 Google 登入成功。

## 二、最新 PR 狀態與已有改善

| PR | 最新狀態 | 本次判讀 |
|---|---|---|
| Pantheon #8592 | 已合併，12/8 10:25 | 修正版 v2.3 文件已進 dev；舊 #8587 closed、未合併，由此承接 |
| Pantheon #8590 | 已合併，12/8 11:40 | tenant scope、owner injection、Alias A 退場等改善成立；新資料語意與 persistence 問題仍在 |
| execute-plans #1203 | 已合併，12/8 10:15 | If-Match、重試 key 與 cache identity 改善成立；資料來源仍沒有穿過 HTTP transport |
| Pantheon #8591 | 已合併，12/8 10:10 | CSP 確實加入；Google popup 相容性未過 |
| execute-plans #1202 | 已合併，12/8 09:50 | Plugin host／lifecycle 是真實進展，尚非完整 D1 release／activation chain |

#8590 final head 是 2cda7610178f8b15d43783aa6b4c2cee60b8158c；GitHub checks 顯示成功／按條件跳過，canonical review status 亦成功。#1203 final head 44d9d9f5acd8a11db1fe961111b0c963b5ec918c 的相關 checks 與 canonical review 亦成功。因此不能繼續用「#8590 尚未合併／舊 CI 紅燈」描述現況。

已確認值得保留的修正：

1. Workspace accept 帶 If-Match、proposal base ETag；相同 retry 保留 idempotency key，412／428 要求重新讀取。
2. Alias A 的舊 workspace route 已退場，canonical B 路徑保留；舊 getWidgetData switch 與重複手寫 ChartSpec 宣告的移除方向正確。
3. 請求 body 的 tenant／user 不能覆蓋 server scope；跨 tenant／user 普通資料讀取隔離測試通過。
4. owner 未注入、owner 例外、unknown widget 的相關後端案例回明確 unavailable。
5. Factor 預設 provider 未接線時維持 unavailable。
6. 目前 generated contract 沒有內容漂移；詳見第八節排除的誤判。

來源：[BE #8590](https://github.com/ajoe734/pantheon/pull/8590)、[FE #1203](https://github.com/ajoe734/execute-plans/pull/1203)、[CSP #8591](https://github.com/ajoe734/pantheon/pull/8591)、[Docs #8592](https://github.com/ajoe734/pantheon/pull/8592)、[Plugin #1202](https://github.com/ajoe734/execute-plans/pull/1202)。

## 三、P0：Library 的同 instance 併發會破壞成功寫入與讀取隔離

### 1. HTTP 成功，資料庫卻沒有資產

一個 thread 進入正式 library_read callback 暫停，另一個 thread 經實際 HTTP route 建立 asset，最後釋放 reader。結果：

| 觀測 | 預期 | 實際 |
|---|---|---|
| POST /bff/agora/library/assets | 201 且已持久化 | 201 |
| 完成後 GET asset | 200 | 404 |
| 獨立 psycopg connection 查實際 JSONB | asset 存在 | asset 不存在 |

這不是只比較記憶體 map。持久化結論來自另一條 SQL connection。循序 create → 新 store instance GET → SQL read 的正向對照通過。

### 2. HTTP 能讀到最後 rollback 的內容

正式 library_commit callback 將 title 從 original 改為 uncommitted，暫停讓另一個 HTTP 請求讀取，再拋出例外 rollback：

- 獨立 SQL connection 在交易中仍看到 original。
- HTTP GET 卻看到 uncommitted。
- rollback 後 SQL 與 HTTP 都回 original。

資料庫 rollback 正常，應用程式已提前對外暴露未提交狀態。

### 3. 根因與必要修正

store.py 的 _inside_persisted_call 是 instance 共用旗標。另一個 thread 看到它為 true，會直接取 superclass method，跳過 persistence wrapper。_call 又把資料 hydrate 到同一組 instance dictionaries。現有 RLock 只包 _atomic，沒有包住 dispatch、load、callback、write、commit 與讀取雙側。

**只把旗標改為 thread-local 不足夠**，因為 hydrated dictionaries 仍共享。若需要過渡鎖，必須保護完整讀寫交易生命週期；最終仍應依 Freeze 交付 request／transaction scoped Repository／Unit of Work。

兩個不同 store instance 以相同 ETag 同時更新，實際回 [200,412]，證明現有資料庫 row lock／CAS 在這個情境可工作；不能以該正向案例取代同 instance 驗證。

**架構方向仍應是：同 BFF process、同資料庫／agora schema 的獨立正規化 Library Repository；保留 LibraryService 與 Workspace mutation authority，透過 transaction-aware port 協作。** 不新增微服務、不再延長全域 Library JSONB writer 的壽命，也不另建 Workspace writer。

此輪可見來源沒有可驗收的 normalized Library Repository、versioned migration、bounded backfill、SQL indexes／pagination 與舊 writer 切除證據。未推送的 worker 本地工作不在可見範圍。64 GiB／大型 corpus 能力沒有因此被證明或被壓測。

來源：[store.py](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_room/store.py#L1017-L1061)、[library_store.py](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_room/library_store.py#L529-L530)。
證據：library/realpg_isolation_observations.json、realpg_isolation_acceptance.xml、test_realpg_isolation.py。

## 四、P1：Idempotency replay 回傳「現在 body＋以前 ETag」

### Workspace replay

A 修改得到 dashboardVersion=2；B 再修改得到 version=3；以 A 原 key／body／If-Match 重送 A：

- status 200、Idempotency-Replayed=true。
- header ETag 是 A 的 v2。
- body 卻是現在的 v3。

Memory 與真正 PostgreSQL 都失敗。沒有後續修改的 immediate retry 在兩個 backend 都通過，因此測試特別揭露既有測試沒有覆蓋的「中間有人修改」情境。

根因是 _shape_replay 重新載入目前 Workspace，沿用舊 receipt 的 ETag／version。

### Library 大回應 replay

合法的 metadata／payload 建立 asset 後，response 大小為 4,326 bytes；超過 receipt 的 4 KiB inline 上限，留下 truncated descriptor。接著改 title，再重送原 create：

- replay title 變成 later edit。
- header 保持原 v1 ETag。
- body 中 asset ETag 已是 v2。
- memory／PostgreSQL 各自重現。

根因是截斷 receipt 只存 mutable asset ID，重播時讀取最新 asset。應保存不可變 response 或精確 revision/content descriptor，讓 status、body、ETag 與當時結果一致。不能用現在內容補舊回應。

來源：[Workspace replay](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_room/service.py#L625-L645)、[Library receipt](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_room/library_store.py#L258-L266)、[Library replay](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_room/library_service.py#L1491-L1513)。
證據：library/http_replay_observations.json、http_replay_acceptance.xml、test_http_replay.py。

## 五、P1：資料來源、歷史查詢與顯示 row 尚未連成正確契約

### 1. 兩個 Registry 合法來源，送出相同 HTTP body

candidate_ranking_table 允許 agora.candidate.members 與 agora.candidate.score_components。實際載入 resolver、client、Registry 後 capture HTTP，兩者送出相同 V1 body：

~~~json
{
  "tenant_id": "audit-tenant",
  "user_id": "audit-user",
  "widget_type": "candidate_ranking_table",
  "params": {"limit": 10, "strategy_id": "strategy-a"}
}
~~~

data_source_id 與 Registry pin 沒有到 BFF。更完整的 cache key 無法修補 transport 遺失的語意。對照案例改 limit 時 body 會改變，排除了 capture 假失敗。

目前 BE 仍接受 tenant_id／user_id／widget_type／cutoff／params 的舊 model；依修正版 Freeze 送 request_version=2.0、data_source_id、query 與 Registry pin，兩個來源都得到 422 extra_forbidden／missing。

這是兩件應分開描述的事：

- 現存合法來源在 FE transport 被替代，是真實語意問題。
- 修正版 Data V2 尚未交付，是目標契約驗收失敗，不能說成已交付 V2 的 regression。

score_components 尚無可見 owner，不應臆造資料；新 parser 正確辨識後應明確 unavailable。需在同一既有 query route 推進 typed source/query migration，保留閉合、無歧義的 V1 reader，拒絕不能安全轉換的輸入。

### 2. cutoff 被回填到 lineage，沒有約束讀取

以 2026-12-02 為 cutoff：

- candidate 回 12/08 snapshot，HTTP 200／status=ok。
- evidence 回 created_at=12/08，HTTP 200／ok。
- lineage 卻寫使用者要求的 12/02。

candidate／ranking 取倒序 pools[0]；evidence 收集所有 scoped references。owner 無法證明歷史可見性時應 unavailable。只過濾 pool snapshot 還不夠，member／score／evidence 的可變歷史也需要當時可見的 owner projection。

### 3. ranking、limit、funnel 欄位不一致

| 案例 | 實際 |
|---|---|
| owner 已有 effective_score=90／rank=1 | adapter 回 raw member，缺 Registry 要求的 candidate_id／instrument／effective_score |
| params.limit=1 | 回兩筆 |
| 不支援 lifecycle_state=rejected | 沒拒絕，仍回 shortlisted=2 |
| funnel_stages → FE rows | 產生 stage/count，Registry 要 status/count |

後端已有 member_projection 可供沿用；應建立 narrow、scoped、bounded owner read，避免在 FE 或另一個 BFF switch 再實作一套排名。evidence adapter 讀 private _plans／_lock 或 _list("plan") 後才 Python filter，亦尚未建立 bounded SQL read。現有 tenant response 隔離測試通過，這不是已證實資料洩漏。

### 4. 其餘前端驗收失敗

- 真 Registry v2 沒有 factor_series entry，resolver 仍 dispatch：驗證應涵蓋 entry 不存在，而不只 entry 存在時檢查。
- Factor mapper 靜默刪除 evaluator_semantics_version 與未知 query 欄位；新版本 pin 尚不能穿透。已支援欄位正向對照通過。
- BFF details.reason 被 FE 當成 detail_type 讀，workspace_already_exists 退化為 generic stale 文案。CAS 仍有拒絕，這是較低優先的錯誤訊息契約問題。
- DATASET_NOT_ENTITLED 被映射成 unavailable，沒有選到 denied 的整體 cache purge 分支。未證明跨租戶或未授權資料外洩。

來源：[FE resolver](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/agora/widgets/WidgetDataResolver.ts)、[FE query mapper](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/agora/trading-room/WorkspaceGridEditor.tsx#L320-L358)、[BE request](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_data/models.py#L44-L51)、[BE adapters](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_data/adapters.py)、[existing score projection](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/research/service.py#L1397-L1427)。
證據：data/http_observations.jsonl、data/summary.json、frontend/direction-contract.test.tsx、frontend/negative-contract-audit-round2.json。

## 六、Factor：啟用前的 P0 正確性與執行邊界仍未完成

### 實際數值與 provider boundary 結果

| 測試 | 實際結果 | 判讀 |
|---|---|---|
| div(close,d)，d=0 | HTTP 200／ok，points=[0,0]，卻宣稱 missing_value_policy=null | undefined arithmetic 假零 |
| sub(close,close) | 合法 0 保留，PASS | 不能全面把 0 改 null |
| a=[10,20,30,40]、b=[1,3,4] 相加 | [null,21,33,44] | 現在是 tail alignment；舊 port 不能表達各 feature timestamp |
| 缺 feature availability／lag metadata | 仍 200／ok | 不能聲稱 per-bar PIT 已成立 |
| 測試 provider 回 close=[null,2] | 實際 HTTP 500，float(None) | 新契約的 nullable 邊界缺失 |

最後一個案例的適用界線很重要：當前 evaluator 宣告 Sequence[float]，沒有真 production provider 證明它會送 None。新 Freeze 明訂 nullable 缺值語意，所以是啟用前要求／未正規化邊界的失敗，不是宣稱線上合法 V1 input 已經 crash。

缺中間 bar 的案例也不能假裝舊 port 已知道 b 的時間是 t1,t3,t4；它根本沒有個別時間軸。正確方向是先建立 governed timestamped inputs，再在原 canonical evaluator 實作 timestamp alignment、per-bar availability／lag 與 validity reasons。

現有 160 個通過測試仍包括 div_zero_denominator_is_zero_not_null 舊 fixture。新圖表應以 factor_rule_eval.v2 等明確語意版本驗收；歷史研究／策略結果保留原版本，不可悄悄改同一 digest 的意思。

### CPU：有成本缺口，沒有誇大成已量到線上 DoS

route 是同步 def，FastAPI 會放到 worker thread。不能說它直接在 event loop 跑計算；計算仍在 BFF process，普通 threadpool 不等於可控 CPU process isolation。

單次全新 subprocess 微 benchmark：

- ts_corr，一個 rolling node；2 features，AST 4 nodes／depth 2。
- window=504；每 feature 5,503 inputs，含 503 warm-up 與 5,000 有效輸出。
- wall=0.681490926 秒；CPU=0.681516413 秒；peak RSS=42,932 KiB。

這是單一冷算例，沒有並發或 hosted SLO 證據，不能宣稱已發生 DoS。15 秒 timeout 屬稽核 harness，產品路徑尚未看到專用 process、weighted admission、有限 queue、CPU deadline、取消／終止及 tenant cost quota。

修正應留在同一 canonical evaluator／計算 owner 與既有 deployment 單位；先完成版本化語意與 bounded execution，再接 working provider。不要另寫第二套圖表 evaluator。

來源：[canonical evaluator](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/registry/factor_rule.py)、[Factor adapter](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/services/control-plane/bff/agora/trading_data/factor_series.py)、[Data／Factor Freeze](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_DATA_FACTOR.md)。
證據：data/current_contracts.json、data/benchmark.json、data/nullable_exception.log、data/integration.xml。

## 七、CSP、Plugin、renderer 與 build

### 1. P1 發版阻擋：目前 CSP 不相容既有 Google popup 登入

用 exact Firebase 12.16.0 bundle、真正 Chromium，套用三份 repository CSP response header：

| CSP 來源 | 結果 |
|---|---|
| dev template | apis.google.com/js/api.js 被 script-src 阻擋；auth/internal-error |
| staging template | 同上 |
| production Caddyfile | 同上 |
| 測試對照：只允許該 script origin | 腳本被允許載入、無該項 CSP violation |

Auth.tsx 的 signInWithGoogle 確實使用 signInWithPopup。staging／production 使用正常 Firebase 登入 UI；dev host 另有 devLogin 分支，所以不能把此測試寫成「已登入 dev Google 並觀測正式帳號故障」。公開 dev 首頁已觀測到相同 script-src 'self' 標頭，證明該 policy 已發出，但不等同其他環境已部署。

修正需要 identity／CSP owner 共同確認精確允許來源，保留其他限制與禁止 unsafe-eval。測試對照不是最終完整 allowlist，也沒有完成真 OAuth 交易。

來源：[Auth page](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/pages/Auth.tsx#L60-L64)、[runtime host selection](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/lib/bff-v1/runtimeEnv.ts#L61-L67)、[production CSP](https://github.com/ajoe734/pantheon/blob/a4a7056ff533d9b5af655055971ddd13cdb5eabd/deploy/production/Caddyfile)。
證據：browser/csp_browser_result.json、browser/verify_csp.py、hosted_metadata_recheck.json。

### 2. D1／Plugin 有模組進展，activation chain 尚未完成

現有 lifecycle 測試涵蓋 mount／update／theme／resize、denied/ok transitions、cleanup、stale async import、pin、upgrade／rollback。這些成果應保留。

但 catalog 仍手工維護，digest 驗證 raw TypeScript source，實際編譯 module 另行載入；沒有證明 emitted artifact graph 的同一性。status 預設為 bundle catalog，沒有完整 live release／revocation control 接線；WorkspaceGridEditor 也尚未 dispatch PluginWidgetHost。

目前 Registry 42 entries，0 個 plugin renderer、1 個允許 Vega-Lite、沒有 factor_series。不能說「D1 已存在可直接沿用整套 pipeline」，也不能說「所有 Plugin code 都是零」。應沿既有 WP7-V23-D1-WIRING 交付 proposal/review/build/allowlist/runtime/status/revocation 同一條鏈，不再建立另一個 host／release service。

來源：[Plugin catalog](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/agora/plugins/catalog.ts)、[Plugin runtime](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/agora/plugins/PluginRuntime.ts)。

### 3. Renderer 與 bundle：已量測，沒有亂用 800 KiB 上限

目前實際 renderer 仍有 ECharts／Recharts；Vega 未安裝啟用，Plugin 尚未完整接線。不能說四個獨立渲染引擎都已在跑。Recharts 退場與 Registry dispatch 一致性尚未完成。

Production build 實測，使用相同 Node gzip level 9：

| 量測範圍 | JS 檔案數 | gzip bytes | KiB |
|---|---:|---:|---:|
| initial entry | 1 | 418,723 | 408.91 |
| Evidence chunk | 1 | 47,376 | 46.27 |
| Agora chunk 本身 | 1 | 590,867 | 577.02 |
| 已載 initial 後的 Agora 額外靜態依賴 | 38 | 790,555 | 772.03 |
| 冷載 entry＋Agora 靜態依賴 | 39 | 1,209,278 | 1,180.94 |

原 budget gate 通過是有效結果，但它只量 initial entry／Evidence chunk。修正版 SD 已明言 800 KiB 是 Management initial-entry 的既有上限，沒有宣稱它是 Agora 全 route 的上限。因此 1,180.94 KiB 是實測成本，不是憑空建立的新違約。CSS、後續 dynamic imports、網路與執行／渲染時間未計入。

後續應沿同一 budget owner 補 Agora route 與增量 renderer 成本，依 migration parity 退 Recharts。不要為了數字直接刪仍有其他頁面 consumer 的全域依賴。

來源：[ChartSpecRenderer](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/src/agora/widgets/ChartSpecRenderer.tsx)、[budget checker](https://github.com/ajoe734/execute-plans/blob/3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b/scripts/bundle-budget-check.mjs)。
證據：frontend/production-build.log、bundle-budget-2026-12-08.json、bundle-route-closure.json、measure-route-closure.mjs。

## 八、已排除的誤判與線上版本邊界

### 1. Generated type drift 是本地歷史不足的假陽性

最初 checker 失敗是 shallow Git history 導致 source_commit／ancestor provenance 錯誤。補齊 history、保持 worktree HEAD 與產品來源不變後，原 contract:drift 通過。CI 本來使用 fetch-depth:0。

因此不列「目前 FE／BE generated types 不同步」為產品缺陷。仍存在的架構待收斂是 bundle 1.13 加 hardcoded v3_1 schema list，再加 Python regex model parser；它應有明確 owner／退場條件，完成單一 bundle migration，不能永久形成第二份 schema 清單。

### 2. 部署中觀測到的 FE／BFF 身分不一致，不直接判定永久漂移

12/8 11:53–11:54 的兩次公開 readback：

- FE：d6c109ad29975d64d5227759f92c26c6888ddc14。
- FE manifest 綁定 BFF：5be29c57f7471023a6233d59697e22ebf7bad465。
- 實際 BFF /bff/version：b3b1ca852a429c8b85932b2b305e813ff997c4e9。
- release run 47976187670 仍在 backend deploy job 的 Dev Agora restart persistence smoke。

controller 明確允許 pre-dispatch 的 candidate BFF＋predecessor FE／manifest，FE switch 後才要求完整 candidate pair。上述觀測符合這個過渡設計，不能當永久 pair drift。也不能宣稱本輪 a4a7056／3bf4cc6 已完整 deployed／accepted。

deploymentState=accepted 的既有欄位語意是 deployed pair of record；人類報告的功能 accepted 還需要獨立 acceptance=passed。舊 acceptedAt 不能替新 runtime 背書。

來源：[release run](https://github.com/ajoe734/pantheon/actions/runs/47976187670)、[pre-dispatch identity](https://github.com/ajoe734/pantheon/blob/b3b1ca852a429c8b85932b2b305e813ff997c4e9/scripts/cross_repo_release_controller.py#L1203-L1211)、[post-switch identity](https://github.com/ajoe734/pantheon/blob/b3b1ca852a429c8b85932b2b305e813ff997c4e9/scripts/cross_repo_release_controller.py#L1373-L1380)、[acceptance 語意](https://github.com/ajoe734/pantheon/blob/b3b1ca852a429c8b85932b2b305e813ff997c4e9/docs/deployment/SD_DEV_DEPLOY_ACCEPTANCE_SPLIT_2026-11-17.md#L95-L102)。

### 3. 未驗收的範圍

沒有執行 42 個 widget 全部的 hosted authorized data journey、64 GiB Library 壓測、完整實際 OAuth、Vega 視覺 parity、Plugin 真 artifact 發布／撤銷，以及 live TaskStore 的 dependency readback。缺少實作的能力以「未交付／不可驗收」呈現，不把 future-contract 測試當已發生線上事故。

GitHub 可見 PR／branch 不能證明 worker 本地尚未推送內容。修正版文件與 problem register 的任務描述也不是 canonical TaskStore 已更新依賴的收據。

## 九、收斂修正與平行工作建議

此表是對既有工作鏈的驗收要求，不建立新 TaskID、不修改任務狀態。

| 既有工作鏈 | 必須交付 | 可平行與依賴 |
|---|---|---|
| P0-BE-DATA-SECURITY-WIRING＋既有 contract owner／FE 對應工作 | 同一 query endpoint 的 V2 source/query、bounded V1 reader、owner projection、cutoff／row schema；真 FE→BE 契約測試 | 先產出小型共同契約／extension seam；FE mapper 與 BE owner adapter 可依同一 producer commit 平行 |
| P0-LIBRARY-POSTGRES-MIGRATION | transaction scoped normalized Repository、Workspace port、共同 Unit of Work、immutable receipts、migration／cutover／舊 Library writer 移除；本輪六個失敗全部轉綠 | 與 Factor 平行；Workspace 共用檔案只由明確薄接線 PR 改，不能等抽象 integrator 代寫 |
| P0-FACTOR-HARDENING | versioned evaluator semantics、timestamp/PIT、nullable validity、bounded process/admission/cancel；provider activation gate | AST owner 與 execution boundary 可分模組平行，接 provider 前合併正確性／資源界線 |
| P0-CADDY-CSP-BASELINE | identity-compatible 精確 CSP、實際 SDK browser regression、部署 header readback | 可獨立修正，需 identity owner 核對；不用放寬 unsafe-eval |
| WP5 Vega／WP7-V23-D1-WIRING | 共用 host／data／events；artifact digest、status/revoke、Workspace wiring；renderer 成本與 retirement | 模組可平行；薄接線依 depends_on 指向實際 producer，勿把 Vega 所有 hosted 驗收當 Plugin 開發先決條件 |
| WP8 Library FE | 既有 Library／Workspace 入口上的 UI；真 query/ETag/retry/permission 行為 | 可對凍結介面開發；實際安裝／升級驗收等待 Repository 與 Workspace transaction 接線 |
| PROGRAM-HOSTED-ACCEPTANCE | exact FE/BFF release pair、真 owner／auth／migration／revocation journeys、退場證據 | 最後驗收，各 module merge 不代表已通過此階段 |

共同約束：

1. 保留單一業務權威、單一對外入口。獨立 Repository 是儲存分層，不是新微服務或第二套 Workspace。
2. 不用新 endpoint／新 evaluator／另一份 Registry／新 scheduler 迴避舊路徑錯誤。
3. 共用檔案以 extension seam 與明確 task-owned wiring PR 分工；有寫入重疊就用真 depends_on 排序。
4. 舊 JSONB Library writer、過渡 schema list、Agora Recharts dispatcher 都要有可驗證 cutover／刪除條件。不能只新增新路徑而永久保留舊寫入權威。
5. 保留本輪正向與失敗案例，修正後應在相同情境證明轉綠；不能只新增幾個 mirror implementation 測試。
6. 目前已完成的 scope／CAS／If-Match／fail-closed 修正應保留。重點是補齊跨層語意與交易，而不是整套重寫。

**可交付判定：修正版文件給出的主架構方向可以繼續；目前 implementation 仍須阻擋 Library 完整驗收、Factor provider 啟用與完整視覺化 SD 結案。普通資料與 CSP 的已重現問題需要修正，Plugin／Vega／Library UI 的缺口必須有實際後續 PR 與接線證據。**

## 十、證據包索引與重跑

同名 evidence ZIP 內以三組 summary 與原始測試輸出為權威：

- library/summary.json、README.md、verification-report.json：真 PostgreSQL、exact commands、server fsync／shutdown、三套 JUnit。
- data/summary.json、existing_command.json、integration_command.json：每個根因、真 HTTP responses、source lines、型別與 benchmark。
- frontend/summary.json、README.md：每條實際命令／flags／exit code，7 個失敗與對照，build 與 bundle。
- browser/verify_csp.py、firebase_popup_entry.mjs、csp_browser_result.json：真 browser policy test。
- final_github_snapshot.json、final_source_delta.json：最新可見 PR／source 與 byte-identical 判定。
- ci_summary.json、ci_and_deployment_status.json：exact head CI／review 與當時部署 job。
- hosted_metadata_probe.json、hosted_metadata_recheck.json：只讀部署版本／CSP 回應。
- evidence_manifest.json：封裝檔案 SHA256／size。

原有 git source、node_modules、dist、大型 Chromium／PostgreSQL binary／cluster 不放入 ZIP。它們可由鎖定 commits、lockfile 與記錄版本重建。證據使用 synthetic t1/u1 等測試資料；包含的是 private local test cluster 身分，不是 production credentials。

重跑時以各 README 與 summary 的 commands 為準。部分 Python audit runner 保留原絕對 workspace path，需將 ROOT／REPO／EVIDENCE／PG／PYTHON 改為自己的隔離 checkout／執行環境；不要在 production database 執行測試。PostgreSQL runner 會建立新 cluster 並 shutdown。前端 audit config 與測試複製到隔離 checkout 的 README 指定位置即可，產品原 config 不需修改。

第一次環境 setup／shallow history／不合法 replay fixture 的失敗輸出保留為診斷，不計入正式 24 個失敗。正式判讀以各 summary 明確指定的最後 log／JUnit 為準。
