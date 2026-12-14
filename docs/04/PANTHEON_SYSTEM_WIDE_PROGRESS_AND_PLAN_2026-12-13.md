# Pantheon 全專案進度複核與後續執行規劃

> **歷史快照：目前進度請讀 [2026-12-14 完整重查](PANTHEON_SYSTEM_WIDE_REAUDIT_2026-12-14.md)。** 該報告更正 P3 生產接線、Persona Day 日期判定，並更新 Memory、帳本、基本面與 Agora 的實際交付。下文保留 12/13 當時版本，不能當成今日狀態。

- 文件日期：2026-12-13；時間均以 Asia/Taipei 表示。
- Tier：L2 工作紀錄與執行規劃；不是新的平台政策或任務狀態來源。
- 範圍：`ajoe734/pantheon`、`ajoe734/execute-plans`，涵蓋 Persona／OpenClaw、研究與策略來源、Paper／Capital／帳本、Memory／Learning、Agora／Data／Factor／Library／Plugin、前端與交付維運。
- 詳細稽核快照：2026-12-13 18:39；程式基準與線上配對見 §2。
- 衝突規則：L1 政策及各領域 SA／SD 定義產品語義；TaskStore 決定任務狀態與派工，Problem Register 決定既有問題分類與責任鏈。本文件提供有日期的證據整理，不取代它們。
- 方法：唯讀檢查程式、PR、commit ancestry、CI、線上公開版本／健康端點，以及實際下載的 workflow artifacts。沒有重新執行產品測試、觸發 Persona cycle、修改 hosted 資料或執行交易。下列測試與驗收結果來自對應原始收據。
- 文件交付：本次將稽核結果寫入專案文件；文件的提交／審查／合併狀態，應由本次 PR 判斷，不套用不存在的產品 runtime 部署要求。

## 1. 發布時狀態刷新：2026-12-13 21:19

本節以重新取得的 PR metadata、commit ancestry、公開 hosted readback 與實際下載的驗收 artifact 更新交付狀態。線上讀取時間為 21:19:51；§2 保留 18:39 詳細稽核的固定基準，兩個時點不能混用。

| 項目 | 發布刷新結果 |
|---|---|
| Pantheon 最新 dev | [`ae0e9b9dd50fe4a93f337366bc351c52371d2542`](https://github.com/ajoe734/pantheon/commit/ae0e9b9dd50fe4a93f337366bc351c52371d2542) |
| execute-plans 最新 dev／served FE | [`ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`](https://github.com/ajoe734/execute-plans/commit/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b) |
| Served BE | `0f2519258a286f10994cacf20ae06ffa26e61391`；manifest、version、health 一致 |
| 新 release | [49102605158](https://github.com/ajoe734/pantheon/actions/runs/49102605158)，20:38 完成，驗收 passed；18 passed、2 skipped |
| #8874 quota／replay | 已包含在 served BE，現在是 deployed；不等於全部 Agora lifecycle accepted |
| #8884 search／restore | 19:45:33 merged，`f6182f5932bda6f02bed26ae637ac71e591fef1e`；尚未包含在 served BE |
| #8876 paper facts | 20:20:36 merged，`ae0e9b9dd50fe4a93f337366bc351c52371d2542`；尚未包含在 served BE |
| #8824／#8886 | 仍 open；#8886 限 P1 worker recovery cost，不能把撤回的 P2 或 synthetic profile 當 live capacity 證明 |

新配對的 manifest 為 accepted（acceptedAt 20:22:26），最終驗收 verdict 產生於 20:38:31，health ready 為 true，Registry 為 `widget_registry.v4`。Trading Pulse 的 zh-TW 1440、zh-TW 390、en-US 1440 三種 context，以及三人格／三 runtimes 均 pass（20:24:41），前後 pair 未漂移；Management 113 routes pass、failedRoutes／crawlFailures 為空，crawlOverall 仍是 warn。兩次 request 在送出前被終止，沒有送出的非 GET 業務請求。

兩項 skip 各為 exit 77：member-book admission 的理由是 `no_member_book_marked_after_fixed_instant`、books_checked 為 0；quantity-adjustment 的 checked 為空。17 個 state probes 只有理由、沒有本次執行結果。這些不能記為已通過，也不能直接當成程式失敗。

PR containment 使用 commit ancestry 核對：[#8874 → served BE](https://github.com/ajoe734/pantheon/compare/aaa87b710e8364342c3db51e9df81f6b157b9959...0f2519258a286f10994cacf20ae06ffa26e61391) 已包含；[#8884 → served BE](https://github.com/ajoe734/pantheon/compare/f6182f5932bda6f02bed26ae637ac71e591fef1e...0f2519258a286f10994cacf20ae06ffa26e61391) 及 [#8876 → served BE](https://github.com/ajoe734/pantheon/compare/ae0e9b9dd50fe4a93f337366bc351c52371d2542...0f2519258a286f10994cacf20ae06ffa26e61391) 尚未包含，並非只依 merge 時間推測。

來源：[最新驗收 artifact](https://github.com/ajoe734/pantheon/actions/runs/49102605158/artifacts/16675210030)、[配對與瀏覽器 proof artifact](https://github.com/ajoe734/pantheon/actions/runs/49102605158/artifacts/16674241984)、[#8876](https://github.com/ajoe734/pantheon/pull/8876)、[#8884](https://github.com/ajoe734/pantheon/pull/8884)。本次刷新確認交付狀態，沒有聲稱重新逐檔稽核全部新增程式或執行新產品測試。

## 2. 結論與證據基準

**專案有實質進展。前次的 HTTP cancellation、Factor 資料 owner 接線、新版 Widget consumer 與前端查詢改寫等缺口，已有修正並包含在已驗證的線上配對。下一階段應集中完成三人格自然運作與策略補池、跨日工具學習、帳本單一來源，以及 Agora Plugin／Library 的完整操作旅程。**

核心架構仍符合原始分工：OpenClaw 提供 session／工具執行基礎；Pantheon 管理研究、治理、資金綁定、執行與證據；Agora 提供人類交易與研究工作區。已有大量接線，不需要再建立第二套 dispatcher、資料權威或驗收服務。[架構](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/TARGET_ARCHITECTURE.md)

### 2.1 固定閱讀基準

| 項目 | 18:39 稽核所核對的值 |
|---|---|
| Pantheon `dev` | [`0f2519258a286f10994cacf20ae06ffa26e61391`](https://github.com/ajoe734/pantheon/commit/0f2519258a286f10994cacf20ae06ffa26e61391) |
| execute-plans `dev` | [`ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`](https://github.com/ajoe734/execute-plans/commit/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b) |
| Served backend | `f5d523327139cb99e26b343032a68039b0bf58c0` |
| Served frontend | `1808c9ce5017d1315a236e2d2e6ad1d1cbf82013` |
| Release workflow | [49074356885](https://github.com/ajoe734/pantheon/actions/runs/49074356885) |
| Public readback | 2026-12-13 18:34；FE manifest、BFF version 與 healthz 一致 |
| 發布驗收 | `accepted`；20 checks：18 passed、2 skipped |
| 前端巡查 | 113 routes 讀取通過；failedRoutes／crawlFailures 為空 |
| Trading Pulse | zh-TW 1440、zh-TW 390、en-US 1440 三種 hosted context 全通過 |

公開入口：[FE deployment manifest](https://app.dev.mvl-cap.tw/deployment.json)、[BFF version](https://api.dev.mvl-cap.tw/bff/version)、[BFF health](https://api.dev.mvl-cap.tw/bff/healthz)。它們會隨部署改變；上述日期快照由對應 workflow artifact 固定。

18:39 歷史快照的前端 workflow controller 是 `ec0eef45…`，但當時實際 app candidate 是 `1808c9ce…`。兩者差異為部署／QA scripts、測試與 evidence，沒有 app 產品程式差異；不能把 workflow head 當 served app SHA。[比較](https://github.com/ajoe734/execute-plans/compare/1808c9ce5017d1315a236e2d2e6ad1d1cbf82013...ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b)

### 2.2 18:39 歷史快照的驗收證據範圍

兩個 skipped 是 `persona-member-book-admission`（books_checked 0，沒有符合條件的新 member book）與 `trade-journey-quantity-adjustment`（沒有符合條件的事件）。沒有事件不等於程式故障，但也不能記為通過。

`acceptance-verdict.json` 另列 17 個 state probes，其欄位是 id／owner／reason，沒有本次執行結果。部分具有過去的獨立驗收，所以既不能把 17 項都算成未完成，也不能算成本次通過。它們包括 Agora 整體、case-file research、discovery、meeting follow-through、paper 自然事件、pool refill 與工具 lifecycle 等，須各自回到原 owner 的業務證據。

`persona-research-authority-readback` 的 release probe 雖 passed，detail 是 `approved_path: not_exercised`；它證明偽造輸入被拒，沒有證明合格研究已成功登錄。18／20 不能換算整個專案完成率。

Trading Pulse 的實際 receipt 於 15:00:10 完成：三個 context、三人格／三 runtimes／三 PnL groups，使用獨立 Registry、ledger、strategy witness，完成排名、diagnostics、鍵盤詳情往返與歷史拒單往返。它是 supplementary 唯讀驗收，仍是有效功能證據，不應因 #1235 後來改良收證程式而整套重做。

113-route crawl 的每條 route 均為 ok／dataPass true；總體 `warn` 未附逐項 warning。依相同 SHA 的 script，可能來自 `toast.success` 周邊缺少 governed／receipt 訊號的 advisory 靜態掃描；這是來源推論，不能編造失敗頁面或按鈕清單。全部原始結果見 [release artifacts](https://github.com/ajoe734/pantheon/actions/runs/49074356885)。

## 3. 各領域進度總表

| 領域 | 稽核確認的進展 | 尚待完成／驗證 |
|---|---|---|
| 發布與 Management | 配對部署與 release acceptance 通過；113 routes 可讀 | 最新 dev 的後續變更需各自核對 payload |
| Trading Pulse | 三種真實瀏覽器情境與獨立 ledger witness 通過 | member book 與 quantity adjustment 的自然樣本 |
| Persona／OpenClaw | native tool／child correlation、使用計數與模型池政策已部署 | 三人格下一次自然循環的正向證據 |
| 策略來源／Research | Trainer／Agora seed bridge 已存在；日線 PIT 與模板評估有修正 | 合格候選供應、需求去重、資料接線、補池整鏈 |
| Paper／Capital／帳本 | ledger 發布與 positions／lineage／realized PnL 遷移已分段驗收 | 其餘 facts、自然事件、第二套重算退場 |
| Memory／Learning | binding owner 回寫、歷史衝突隔離、P3 經驗與治理程式存在 | 舊資料 reconciliation、跨日 recall 與效果比較 |
| Data V2／Factor | HTTP cancellation、dated Source、當前 grants、新版規格已部署 | 整體 hosted positive path、更多資料與 issuer |
| Library | quota／replay 已部署；search／restore 發布時已合併 | #8884 部署、環境量測與完整 lifecycle |
| Plugin | 1.2.0 candidate 已驗真實 emitted JS | 正式 release admission、Registry／loader／lock／status 一致 |
| 維運／容量 | storage manifest、記憶體與日增量量測機制已建立 | 真實資料量 sizing、保留清理、擴張前容量驗收 |

## 4. Persona／OpenClaw：接線已有進展，完整日常驗收仍是主線

[#8815](https://github.com/ajoe734/pantheon/pull/8815) 修正 CaseFile／Observe prompt 的型別裁切與去重；[#8820](https://github.com/ajoe734/pantheon/pull/8820) 修正 native tool_call ID／args 與 child lifecycle；[#8743](https://github.com/ajoe734/pantheon/pull/8743) 與 [#8839](https://github.com/ajoe734/pantheon/pull/8839) 補上模型池政策及 offered／used／effective 證據。這些已部署，不能沿用「原生工具全被拒」或「使用計數未實作」的舊結論。

P0-B 也不是全部未完成：[#8581](https://github.com/ajoe734/pantheon/pull/8581) 有 12/7 hosted two-tenant acceptance，包含普通 Persona 的 model-chosen capability snapshot／schema lookup 與 pilot 版本、撤權、跨租戶拒絕。其範圍有限，native read runtime identity 仍有 unknown／degraded，不能擴張成所有工具已驗收。

目前 [Research Worker Gateway](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/research-worker-gateway/main.py) 已有 `POST /mcp`；12/2 README 的「只有 REST、不是 MCP endpoint」已落後程式。有 MCP 介面仍不表示 Qlib、FinRL、RLlib、Ray Tune 等所有 backend 已啟用，需各自的 registration／activation 證據。

現有 [persona_day](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/acceptance/persona_day.py) 與 [cycle controller](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/persona/persona_cycle_controller.py) 已區分能力 offered、used、effective，以及 not_exercised／cycle_not_run。下一個既有觀察點是 **12/14（一）18:00 台北的自然 cycle**；應取得三人格 × 能力表：prompt 能開始、工具可見／可選、child 可回讀、結果被引用、回寫可追溯。不強迫每輪呼叫所有工具，也不把未觸發算通過。

## 5. 策略來源、研究與補池：優先完成產品供應鏈

[trainer_seed_bridge.py](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/source_ingestion/trainer_seed_bridge.py) 接 committed Trainer event／explicit submission；[agora_seed_bridge.py](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/source_ingestion/agora_seed_bridge.py) 接已發表 memo、proposal、verdict、postmortem、evolution artifact，通過既有分類／遮蔽後進 draft seed review inbox。這符合人類訓練師與 Agora 互動也能成為策略來源的原設計。本輪只確認 source 路徑，未取得兩種來源近期各自到研究候選的完整 hosted 正向收據。

三個策略池缺少現行 member，應完成「研究需求 → 選擇來源 → 研究問題 → 資料與實驗 → 評估 → 候選登錄 → 入池 → 發布 → member book」。策略池空不代表歷史帳本沒有交易；不能用空資料的 probe skip 替代補池驗收。

具體剩餘工作：

- [#8824](https://github.com/ajoe734/pantheon/pull/8824) 的 actual-store 記憶體／吞吐驗證與 card admission；不要由 synthetic 測試推定 hosted 容量。
- `GATE-MARKET-FUNDAMENTALS-WIRING-20261212`：收入、財報雖可已儲存，研究 gate 仍需正確讀取；重編資料的 publication／revision／as-of 語義也要由資料 owner 決定。
- 既有 Research Demand lifecycle：舊 effective_bets 與後續 no_live_members demands 的重疊、同 seed 反覆掃描及 ticket 長期未產出候選應可追蹤、合併或 supersede。
- 已部署 [#8843](https://github.com/ajoe734/pantheon/pull/8843) 的同日同資料未通過 verdict 重用與實測記憶體 guard，須觀察自然搜尋結果。

日線 publication/capture 語義修復 [#8725](https://github.com/ajoe734/pantheon/pull/8725) 已有真實資料與評估紀錄；部分模板仍因扣成本後樣本外表現不佳被拒，是有效研究結果。補池應尋找合格候選，不能為綠燈放寬評估門檻。後續亦應驗證來源啟停、授權與原始 lineage，沿用既有 Source／Registry，避免新增第二份來源權威。

Case-file／Search 還要驗證「有用的引用」：[#8780](https://github.com/ajoe734/pantheon/pull/8780) 已改成研究問題，背景還有全表摘要成本、同頁多筆索引與市場列擠占等修正；不能只因回應有 excerpt 就算研究有效。既有 `CASE-FILE-EVIDENCE-REAL-QUESTION-20261210`／`RD-CASE-FILE-SEARCH-GRANT-20261208` 應觀察自然 cycle／meeting 的問題、相關原頁、去重、延遲與引用如何支持決策。這兩項在 release 中是等待累積資料的 state probes，§2 的 release passed 不替代它們。

## 6. Memory／Learning：從成功保存進到跨日有效使用

[#8678](https://github.com/ajoe734/pantheon/pull/8678) 的專用 writer principals、[#8819](https://github.com/ajoe734/pantheon/pull/8819) 的 Capital binding owner 查核已落地；[#8875](https://github.com/ajoe734/pantheon/pull/8875) 將歷史 attribution 衝突回 409 並限制反覆重送。這個 hold 不會修復舊事件，原 postmortem 仍需依其 owner／原始 receipt 完成 reconciliation。

P3 的 [tool_usage_measurements](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/persona/tool_usage_measurements.py)、[tool_experience](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/persona/tool_experience.py)、[tool_lifecycle_governance](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/persona/tool_lifecycle_governance.py) 已有真實 receipts／重試成本、private experience、Day N+1 版本與 grant drift、retain／deprioritise／revoke／replace 等邏輯。本輪未取得完整自然兩日 hosted proof。

驗收應追同一 Persona 的「真實工作收據 → 經驗保存 → 下輪 recall → 檢查版本／權限 → 工具選擇或執行受影響 → 品質／成本比較 → 必要時回退」。工具可靠度與策略績效須分開，unknown 不補成零。Memory evidence 中還記錄舊 E2E test import 已移除函式的 collection error，須由原測試 owner 收斂，不能宣稱整套 E2E 綠燈。

## 7. Paper／Capital／帳本：完成遷移，再刪除第二套計算

既有 WP4.4 已分段完成 ledger 發布 positions／binding lineage／turnover、summary 改讀 ledger，以及 [#8840](https://github.com/ajoe734/pantheon/pull/8840) 的 realized PnL；有各自 hosted 驗收紀錄。最新 release 的 carry-across-bindings、operator pause、drawdown ladder 與 Trading Pulse 也通過。[問題登錄](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/docs/operations/problem-register.md)

[#8876](https://github.com/ajoe734/pantheon/pull/8876) 在 18:39 稽核時為 open，**21:19 刷新已確認 merged、未部署於觀察配對**。它處理 cash、margin、labels、fill identity 等剩餘 facts；後續第二套 recompute、startup/backfill、mark adjustment 的退場仍需按 consumer 依賴順序完成。

完成判準為逐欄確認 consumer 的來源，runtime／telemetry／BFF／畫面同一事實對帳，切換完成後刪除不再使用的計算與測試，再用既有帳本 probe 證明行為一致。[#8857](https://github.com/ajoe734/pantheon/pull/8857) 的估值 facts 與 [#8800](https://github.com/ajoe734/pantheon/pull/8800) 的 industry source 也需各自自然資料／事件證據。

本輪證據主要屬 dev／paper。`operator-live` 是開發前端允許實際操作的 profile，不能由此宣稱券商 live 實盤已驗收；broker／IBKR／Shioaji 的契約或 adapter 存在，也不是實際券商營運證據。

## 8. Agora／Data／Factor／Library／Plugin

### 8.1 已修正的舊缺口

已用 GitHub compare 分別核對，18:39 served pair（BE `f5d52332…`／FE `1808c9ce…`）包含下列各自 repository 的修正；21:19 新配對也保留這些修正，應從舊「尚未修正」清單移除：

| PR | 實際進展 |
|---|---|
| [#8848](https://github.com/ajoe734/pantheon/pull/8848) | HTTP disconnect／取消會傳到 Factor 工作，不能再說只有直接 query_async 有效 |
| [#8861](https://github.com/ajoe734/pantheon/pull/8861) | 真正 factory 改讀 dated Source daily bars，傳入完整時間查詢，校驗 publication／identity，並檢查目前授權 |
| [#8850](https://github.com/ajoe734/pantheon/pull/8850) | canonical dispatcher／Library／Workspace 保留 Widget 2.2 與 Chart 2.1 |
| [#8849](https://github.com/ajoe734/pantheon/pull/8849) | verifier 比較 exact pair、Registry 與完整 plugin artifact identity |
| [FE #1230](https://github.com/ajoe734/execute-plans/pull/1230) | 未知 keys、錯誤 limit 在 transport 前拒絕，不再悄悄改寫 query／Factor semantics |
| [FE #1232](https://github.com/ajoe734/execute-plans/pull/1232) | FE 支援並保留新版 Widget／Chart 與 pins，不再強制降版 |

Factor 現有 dated path 主要是台股日線 `tw_price_daily`／`tw_price_volume` 與 dev-login current grants。更多頻率、資料集、正式 issuer 及 superseded corrected values 尚需各自版本語義與 proof。HTTP 路徑已修的同時，一般 executor token／直接 caller 的取消鎖重入 residual 仍屬原 owner 的可靠性工作，不能說 HTTP 修正無效，也不能說全部 caller 已無缺口。

### 8.2 Library 狀態不能混在一起

[#8874](https://github.com/ajoe734/pantheon/pull/8874) 補 shared receipt quota、payload write charge、原始 snapshot 與 replay header；18:39 時是 merged、未包含在 served f5d payload，**21:19 新配對已包含，狀態更新為 deployed**。原 evidence 記錄 302 real PG16 cases passed，屬 worker 留存的本地證據，非本次重跑或所有業務旅程完成。

[#8884](https://github.com/ajoe734/pantheon/pull/8884) 是 search／restore 工作；18:39 時仍 open，**21:19 已確認 merged、未部署於觀察配對**。詳細稽核時讀過的 head evidence 有 260,000 thin rows、多租戶／CJK／substring／cursor parity、PG dump→empty DB→restore 及 309 PG16 cases。這些不代替 hosted scale calibration。下一步沿用其原 owner 完成部署／驗收，不另開相同工作。

### 8.3 Plugin 正式啟用鏈仍需收斂

[FE #1233](https://github.com/ajoe734/execute-plans/pull/1233) 已有 1.2.0 candidate，正確讀取 status/count、發送 kind/params，並檢查真實 emitted JS。正式 loader/catalog 仍是舊 1.0／1.1，candidate 尚未成為正式 admitted release。

另外 Library validator 接受 approved_versions，但 [widget_runtime_status](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/services/control-plane/bff/agora/widget_runtime_status.py) 仍只比對 Registry 頂層 version／digest，形成 Library 可安裝歷史版本、runtime 回 REGISTRY_MISMATCH 的不一致。FE localeCompare 與 BE codepoint 的多檔案排序 residual 也應由同一 artifact chain 收斂。

既有 WP7 的完成順序：實際 artifact graph → production catalog/loader → 新 immutable Registry release → Library lock → runtime status → render/click → revoke／upgrade／rollback。保留既有 immutable pins，不覆寫 v4 內容或放寬 verifier。

### 8.4 整體 hosted proof 有明確輸入缺口

[proof runner](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/scripts/run_agora_viz_v23_hosted_proof.py) 要求 reviewed `expected_identity.registry_release` 及非空 plugin_artifacts；[workflow 預設 static evidence](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209/static-evidence.json) 沒有 expected_identity。因此既有 program owner 須先完成 reviewed expectations，才跑同一 exact pair 的完整 proof。

最終旅程是「建立 → 發布 → 安裝 → 重開 → 更新 → 回退 → 撤銷」，另驗 CAS、同 key replay、第二身分拒絕、Factor 有 dated finite points 的正向與拒絕、Plugin lease 到期。FE #1231 已讓 verdict 更嚴格，但真正 hosted upgrade／rollback 尚不能由 local browser fixtures 代替。Management 的 113-route crawl 與 Trading Pulse pass 也不替代這條 Agora 流程。

## 9. 前端、文件與維運

Frontend 的 Management／Agora 分工仍成立，Cockpit／Pulse／Portfolio live-only reads 與 Search strictLiveRead 有實作；不能只因 repository 保留 mocks 就判定線上使用假資料。Persona Lab 的 JSON patch／skill body 輸入、Memory quarantine 手填 receipt 等使用性問題，適合在核心旅程驗收後改善為表單、可選取證據與差異摘要。

文件有明顯漂移：Persona README 的 MCP 描述、Problem Register 部分 Agora／工具／Memory 舊狀態、前端 AGENTS 的過期 VM IP，都應改成引用現行權威與最新證據；不能由過時文字反推現在產品壞掉，也不另建立環境權威。

最近已讀運維紀錄為磁碟約 92%、剩餘約 17 GB，是當時紀錄而非本次重新 SSH 量測。擴大人格數前須核對現在的空間、記憶體、併發與每日增量。沿用 [storage manifest](https://github.com/ajoe734/pantheon/blob/0f2519258a286f10994cacf20ae06ffa26e61391/docs/operations/storage-manifest.md) 與既有量測／清理 owner；新增 writer 依 AGENTS 記錄 cadence、size/count、growth、cap、cleanup，不另添加「所有新服務／表格一律需額外核准」的規則。

## 10. 執行順序、既有承接鏈與完成判準

以下是規劃與責任對照，不代表本次已新增、派出或改寫 canonical tasks。各 owner 的當前工作與依賴須由 TaskStore／原交付記錄確認。

| 優先與主線 | 既有承接鏈 | 下一個具體成果／完成判準 |
|---|---|---|
| 首要：三人格自然工具使用 | Persona／OpenClaw；PERSONA-TOOL-R1-TOOL-USE-COUNTERS-20261212；PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112 | 下一個自然 cycle 的三人格能力表，含 prompt、native calls、child readback、引用與 terminal result；未觸發明列 not_exercised |
| 首要：研究供應與補池 | Discovery／Research／Source；RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212、GATE-MARKET-FUNDAMENTALS-WIRING-20261212、PROBE-PERSONA-POOL-REFILL-CHAIN-20261209 | 真實資料量可執行；需求可追溯且不重複；合格候選正常入池，不合格保留原因與後續研究 |
| 平行：帳本唯一來源 | RC4 WP4.4；PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213 | 剩餘 consumer facts 對帳與 hosted 驗收後，刪除第二套計算，保留原 probe 回歸 |
| 平行：Agora 完整旅程 | WP7／WP8、AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208 | 正式 Plugin release／identity 一致；已部署 quota/replay 的旅程證據；真實 hosted create→revoke 全旅程含 upgrade/rollback |
| 平行：Library search／restore | AGORA-VIZ-R2-LIB-SEARCH-RESTORE-BE-20261212 | 部署已合併 #8884；保存 restore parity 與相應環境查詢量測 |
| 後續自然循環：Memory／學習 | MEMORY-WRITEBACK-WIRING-20261112、P3 Memory／工具 lifecycle owners | 歷史衝突有處置；Day N+1 recall、版本/grant 檢查與品質／成本比較 |
| 擴張前：容量與保留 | RC3／storage manifest owners | 現在負載、日增量、cap 與 cleanup 可量測；擴張不造成其他人格飢餓 |

### 建議排程

1. **現在到下一個有效發布**：修正文檔與交付問題；完成已開的 ledger／Library／Plugin 工作及 proof expectations。Research 真實 store 容量驗證與 Persona 自然循環準備可平行進行，Persona 不需等待全部 Agora UI。
2. **12/14 正常資料 refresh 與 18:00 自然 cycle 後**：讀三人格工具使用、研究需求、來源可用性與結果；每個 failure 回到原 owner，附原始收據。日期是既有觀察窗口，不承諾當日全部通過。
3. **接續一至數次自然循環**：補池／member book、會議行動、Day N+1 Memory、自然估值事件取得各自 proof。無合格候選時保留完整拒絕與改進方向，不製造假 member 或交易。
4. **達到功能與容量門檻後**：建議按 3 → 5／10 → 30 做階段實驗，每階段量測 cycle 時間／成本、工具成功與重試、共享服務負載、資料增量及人格研究重複度；不是已具備 30 人格容量的宣告。

下一個產品里程碑：三個人格在可追溯版本與資料上完成研究與模擬交易決策，留下單一帳本與正確記憶，下輪實際使用先前經驗；人類可從畫面追到工具、資料、研究、審核、執行與結果。合理的不交易／研究不通過可以是有效決策，必須與資料不足、工具故障或流程中斷分開。

## 11. PR #8847 的更正與取代範圍

[#8847](https://github.com/ajoe734/pantheon/pull/8847) 在 18:39 與提交準備初查時仍 open。原稿是 12/12 的未合併整理，以下內容不得延續為現況：

| 原稿問題 | 本文件的更正 |
|---|---|
| #8796 指成 Library／Plugin backend | 正確相關 PR 為 #8715；#8796 是部署流程清理 |
| #8820／#8819 說成 Root116 執行之後才合併 | 它們不在 Root116 選定的 payload 76d5 中；不能由 workflow 開始時間替代 commit containment |
| #8743 表格說 merged，待辦仍要求 review／merge | 現在已部署，剩餘是具體 runtime／自然 cycle 證據 |
| header 23ae 與摘要 19cdd 基準不一致 | 以 §2 固定稽核與 §1 發布刷新分列，不混用 |
| 12/9 Factor／consumer 缺陷未重驗就繼續列未修 | 依 source／PR／served ancestry 更新為已修與已部署，保留真正 residual |
| 所有新 writer／table／service 都需額外批准 | 回歸 AGENTS 的 owner、budget、manifest 與現有交付規則，不擴張權限要求 |
| 所有任務必須經 runtime deployed | runtime 交付與 CI／文件交付分開，後者按適用檢查／審查／合併驗證 |
| Markdown 內有字面反斜線 n | 本文件使用真正換行，提交前檢查連結與格式 |

舊 PR 的交付失敗亦已核實：[Commit trailers／Service suites](https://github.com/ajoe734/pantheon/actions/runs/48980996915) 與 [canonical review gate](https://github.com/ajoe734/pantheon/actions/runs/48980996718)。四個 commits 缺必要 trailers／Task-ID 標題；docs/ 分支不符合 task/ gate；Service suites 是 skipped legs 彙總失敗，不能宣稱產品斷言壞掉。本次不製造 reviewer、TaskStore 或 canonical approval 證據，交付狀態以真正檢查結果呈現。

## 12. 證據使用與維護方式

- release 收據：`dev-acceptance-verdict-49074356885-1`（artifact 16661419762）內的 acceptance-verdict／crawl；`pantheon-cross-repo-release-49074356885-1`（artifact 16661252546）內的 Trading Pulse summary／caller receipt。Artifacts 有保留期限，若需長期留存應依既有 evidence budget 保存必要摘要與雜湊，避免無上限複製。
- 功能狀態只在所驗的 pair、資料與操作範圍內成立；release accepted 不會自動關閉所有 state probes。
- 本文程式連結固定在已讀 SHA。提交刷新若只更新 PR 狀態，不代表完整重驗新的所有程式。
- 進度看板應由現有 TaskStore／Problem Register／收據衍生，呈現程式版本、served pair、已驗使用流程、剩餘缺口、原 owner、下一次驗收條件；不增加第二份可寫任務權威。
- 範圍限制：沒有重新跑所有測試，也沒有本次登入產品執行寫入旅程；不能把前述收據改稱為本次新測試。
