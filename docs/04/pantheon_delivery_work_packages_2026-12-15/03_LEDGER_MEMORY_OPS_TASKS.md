# 帳本、Memory、資料與交付維運工作項目 — 2026-12-15

[回到總索引](00_README.md)

以下編號是本文件的交付索引。由既有 owner 對照 canonical TaskStore／Problem Register 接續原工作；不依本清單另開同義任務，也不把已完成的子範圍重開。`current_state` 為固定版本盤點，當日 hosted 狀態須由原正式收證流程確認。

<a id="l01"></a>

## L01｜修正 Persona Day 的最近應執行窗口，保留 state verdict 的真實結果

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC2 WP2.1 Persona loop / 77b586b6
- RC1 acceptance probes / f4c32790

### 修改與核對檔案

- `acceptance/persona_day.py::cycle_day/cycle_due_at/evaluate_persona_day`
- `acceptance/test_persona_day.py`
- `.github/workflows/persona-day-acceptance.yml`
- `scripts/dev_acceptance_stage.py::state`

### 缺口與影響

cycle_day 只以 UTC 10:45 在 today/yesterday 間切換，實際 owner cron 為工作日 10:00Z；週末和週一早晨會選到沒有排程的週日。state-probes job 以 exit 0 保證上傳，其 success 不代表 JSON verdict 通過。

### 已完成與仍缺內容

基準 3c3b4ba5 仍保留此日期選擇；12/14 前報的週日紅燈不是產品執行錯誤證據。

### 保留的正式流程

沿用 owner 排程定義選定最近已過 settling window 的應執行日 → 讀取該日自然 cycle／packet → 判斷前置條件與結果 → 上傳原始 persona-day 與 state verdict；不新增另一個 cron 或日曆服務。

### 執行步驟

1. 將 owner 的實際 weekday/時區/settling-window 規則收斂為 probe 使用的共同判定；週末向前找最近應執行窗口，不自行套用股票交易日取代 Persona 排程。
2. 為 scheduled 與 manual 兩種入口保存 selected_cycle_day、due_at、observed_at、served BE/FE 身分與判定理由。
3. 保持應執行卻未消費 cron packet 的真正 failure；保留 pending 與 skipped，不把它們轉成 passed。
4. 在既有 workflow summary 明示 artifact 的 passed/failed/skipped 數及來源版本；report upload success 與業務 verdict 分開顯示。
5. 在下一個正常窗口按三人格逐項取得 cycle、tool/child、decision、writeback 收據。

### 真正的前置條件

無額外前置。

### 驗收條件

1. 週五窗口前後、週六、週日、週一 10:44Z/10:45Z 邊界都選到正確的應執行日；以 2026-12-13/14 回放消除誤判。
2. 工作日缺真正 cron packet 仍失敗；部署延遲但尚未過 settling window 不提早誤判。
3. 同一批 artifact 可清楚對照 served pair、三人格結果與原始 state verdict；上傳 job 綠燈不能改寫 failed JSON。

### 遷移與刪除條件

- 不保留另一套 today/yesterday 硬編碼路徑；trading_day 相容名稱若仍有 caller，遷移 caller 後才能移除。

### 資源與寫入上限

- **cadence**：沿用 persona-day weekday 11:30Z 排程；新增排程 0
- **cap**：沿用 persona-day job 10 分鐘、state-probes job 60 分鐘與現有查詢界限
- **cleanup**：沿用 Actions artifact retention-days=30；不新增 hosted writer

### 固定版本來源

- [acceptance/persona_day.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/persona_day.py)
- [.github/workflows/persona-day-acceptance.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/persona-day-acceptance.yml)
- [https://github.com/ajoe734/pantheon/actions/runs/49186538030](https://github.com/ajoe734/pantheon/actions/runs/49186538030)

### 範圍界線

- 不為消除紅燈額外觸發 cycle、會議或交易
- 不把整個 state suite 加回 dev 部署的阻塞或 rollback gate

<a id="l02"></a>

## L02｜將帳本／績效／風險 consumer 統一到 runtime ledger 發布的事實

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC4 WP4.4 / 67fbd7af
- PAPER-PERF-REALIZED-FROM-LEDGER-20261212
- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213
- Agora performance/interaction owner

### 修改與核對檔案

- `services/telemetry/runtime_summary.py::_book_view/_rebuild_positions`
- `services/control-plane/bff/management_read_models/trading_performance.py::_extract_fill_ledger_realized_pnl`
- `services/telemetry/pool_risk_snapshot.py`
- `services/control-plane/bff/agora/interaction/provider.py`
- `services/control-plane/bff/agora/performance/service.py`
- `services/control-plane/bff/agora/trading_room/paper_book_readback.py`
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

runtime ledger 已發布並被部分 consumer 使用，但 trading_performance 仍保留 _cost_by_symbol fallback、pool_risk_snapshot 仍讀 _positions_by_symbol，三個 Agora consumer 仍讀沒有一致 writer 的 summary-level realized_pnl。

### 已完成與仍缺內容

3b-1 已 merged；前輪 hosted 四帳戶/三人格風險子範圍 accepted。既有成功範圍應保留；剩餘 consumer 遷移尚未完成。

### 保留的正式流程

PaperRuntime 持久帳本 → 發布 account_facts/position_facts → telemetry 保存版本化 projection → Management/Agora/risk 讀同一事實及 unavailable/refusal；UI 與 risk 不重新算成交帳本。

### 執行步驟

1. 列出每個 consumer 使用的現金、淨 realized PnL、成本、margin、持倉、幣別、成交數、binding lineage 欄位及唯一 owner，對到 ledger facts 版本。
2. 將三個 Agora reader 改讀同一個 ledger-backed read model；不要新增第二份帳本 store 或每頁各自計算 PnL。
3. 處理 trading_performance 與 pool_risk_snapshot 的舊 fallback：有帳本讀帳本；帳本拒絕/缺失時傳遞可解釋的 unavailable，不產生假 0 或假 flat。
4. 保留 Portfolio/Performance/Capital 等現有合約欄位並補 source、as_of、revision 的一致性；若需合約變更沿既有 schema owner 更新。
5. 擴充既有 published-positions probe 的 consumer 對照，確認現有四帳戶結果不變。

### 真正的前置條件

- PAPER-RUNTIME-PRE-EX-MARK-ADJUST-20261212 與 3b-1 的 margin/currency/lineage 事實必須在使用版本可讀；不得重新建立同名 writer

### 驗收條件

1. Management 與 Agora 的相同帳戶/版本 cash、net realized PnL、currency、fills 與 persisted ledger 一致，差異清單為空。
2. 跨 binding 的帳戶事實保留，binding 專屬風險/健康/quote 不誤沿用。
3. 無帳本、帳本 refused、stale revision、缺 margin/currency、未知 lineage 都回明確不可用，不回 0 當成功。
4. 消費端全樹搜尋不再依賴指定舊 internal maps；真正非 Paper 的不同責任要明確保留並標出使用者。

### 遷移與刪除條件

- 退場 summary-level realized_pnl 的無 writer 讀取，以及遷移後無 caller 的 _cost_by_symbol/_positions_by_symbol consumer 分支
- runtime_summary 的重算本體待 L04，不在此工作提前刪除

### 資源與寫入上限

- **cadence**：新增排程 0；沿用現有 owner facts 發布頻率
- **cap**：沿用現有 read-model/ledger payload cap；同一 request 的同帳戶讀取共用，不新增逐持倉 owner RPC
- **cleanup**：不新增持久 store；移除 fallback 後更新相應 reader/storage manifest 說明

### 固定版本來源

- [services/control-plane/bff/management_read_models/trading_performance.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/management_read_models/trading_performance.py)
- [services/telemetry/pool_risk_snapshot.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/pool_risk_snapshot.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [https://github.com/ajoe734/pantheon/pull/8876](https://github.com/ajoe734/pantheon/pull/8876)

### 範圍界線

- 不改交易門檻、持倉、現金或績效定義
- 不重做已 accepted 的 ledger publisher

<a id="l03"></a>

## L03｜補齊同 revision 舊帳本事件與新 refusal 的排序保護

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213
- RC4 WP4.4 telemetry ledger projection

### 修改與核對檔案

- `services/telemetry/runtime_summary.py::_store_ledger_book/_book_supersedes/_book_view`
- `services/telemetry/test_runtime_summary_ledger_book.py`
- `services/telemetry/test_runtime_summary_facts_without_recompute.py`
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

_store_ledger_book 只拒絕較低 revision；同 revision 的較舊 event 仍可覆寫，且成功 facts 會把 refusal 清為 None。需以正式事件/版本規則明確處理重放與亂序，避免較新不可用狀態被舊事件清除。

### 已完成與仍缺內容

3c3b4ba5 原始碼仍是此判定；本項是已列殘留的排序缺口，並非聲稱今天 hosted 已發生新錯帳。

### 保留的正式流程

同一 paper account 的 ledger revision＋可信 event ordering 決定 projection 接受/忽略/拒絕；保留最新有效帳本與最新有因果意義的 refusal。

### 執行步驟

1. 在現有 owner 規則內定義 lower/same/higher book revision、重放、同 revision 不同 payload、ledger_revision=null 的 refusal 與成功 book event 的優先序；整數 revision 被 _facts_kind 判為 book，不能以 R=10 refusal 假造測例。
2. 以既有 event_time/事件身分及帳戶 lineage 實作單一比較入口；不以到達順序決定業務新舊。
3. 相同已接受事件保持冪等；舊成功事件不能清除較新 refusal；新成功事實是否清除 refusal 須有可驗證排序。
4. 補 readback reason 與原始事件引用，讓 consumer 能區分資料缺失與被舊事件覆寫。

### 真正的前置條件

無額外前置。

### 驗收條件

1. 先保存 R=10 book，再收到 ledger_revision=null 的較新 refusal，最後重放 R=10 舊成功 book；最後仍保留較新 refusal。
2. R=9 遲到不覆寫 R=10；R=11 正式後繼 book 依 owner 規則恢復；同一 event 重試不改結果。
3. 跨帳戶/未知 binding lineage 不互相覆寫；重啟重放仍得到相同 projection。
4. 同一account lineage跨summary/跨binding的舊book與新refusal排序，須同時覆蓋_store_ledger_book及_book_supersedes讀回路徑；不得只測單一寫入入口。

### 遷移與刪除條件

- 收斂為一個排序判定入口，刪除不再使用的到達順序覆寫分支；不要另外建立 shadow ledger

### 資源與寫入上限

- **cadence**：現有事件流；新增 job 0
- **cap**：沿用一帳戶一個最新 projection；不得保存無限事件副本
- **cleanup**：不新增 retention writer；若新增 bounded metadata，隨該 projection 更新

### 固定版本來源

- [services/telemetry/runtime_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/runtime_summary.py)

### 範圍界線

- 不重播 hosted 寫入作為本地測試
- 不將來源 timestamp 當作未驗證的新授權身分

<a id="l04"></a>

## L04｜完成 WP4.4 step 3b-2：刪除 telemetry 的第二套帳本重算

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC4 WP4.4 step 3b-2 / 67fbd7af
- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213
- Persona/Paper ledger owner 77b586b6

### 修改與核對檔案

- `services/telemetry/runtime_summary.py::_recompute_book_with_corporate_actions/_apply_single_corporate_action_to_book/_fold_symbol_cost/_rebuild_positions/backfill_open_position_costs`
- `services/telemetry/main.py::_build_service`
- `services/telemetry/pool_risk_snapshot.py`
- `services/control-plane/bff/management_read_models/trading_performance.py`
- `docs/operations/storage-manifest.json`
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

重算不是目前的 dead code：fill、企業行為、settlement 及 startup 仍呼叫它；直接刪除會使尚未遷移的 consumer 失去資料。必須完成遷移後整組退場，避免永久維護兩本帳。

### 已完成與仍缺內容

Step 1/2/3a 已有 hosted acceptance，3b-1 merged 且有部分事實驗收；3b-2 尚未完成。

### 保留的正式流程

持久 runtime ledger 是唯一資產帳本；telemetry 保留事件、路由、身份、標記及 read projection，帳本缺失時明確 unavailable。

### 執行步驟

1. 先產生刪除清單：函式、_book_fill_log/_corporate_action_log/_futures_settlement_log 等專供重算狀態、startup backfill、測試與殘留 caller。
2. 確認 L02 consumer 遷移與 3b-1 所需 cash/margin/currency/lineage/counter/fill identity 均有現行版本證據。
3. 移除重算與 startup 重建入口、相應舊狀態及 telemetry 的第二套 mark adjustment；未持有 owner book 的 summary 明確 unavailable。
4. 保留交易事件/episode/correlation/valuation/風險等仍有正式 consumer 的功能；不得以檔案很大為由整檔刪除。
5. 把只覆蓋舊重算的測試轉成 owner book/replay/refusal 測試，保留已驗證的金融與資料語意案例；舊證據留歷史檔。
6. 在同一組帳戶上比較刪除前後讀回，取得 hosted probe，再更新 register 的 step 3b-2 狀態。

### 真正的前置條件

- L02 consumer 遷移是實際刪除前置條件
- L03 的事件排序規則可先獨立完成；若刪除同觸 _store_ledger_book，先整合避免雙方覆寫
- 3b-0/3b-1 的正式 margin/currency/lineage 供應須可用；未完成的只影響相應刪除，不阻塞其他獨立工作

### 驗收條件

1. 全樹無 production caller 指向退場的重算 helper/startup backfill。
2. 四帳戶與自然 replacement 前後，現金/持倉/淨 PnL/成本/margin/幣別/成交數/lineage 不變；不得用全部 flat 樣本代替 open position 案例。
3. 缺 owner book、來源拒絕、重啟、重複/遲到事件都保持 typed unavailable 或冪等正確值，沒有重算 fallback。
4. 企業行為數量與 futures settlement 的 owner 事實能重放；不存在的自然樣本列 pending，不偽造 accepted。

### 遷移與刪除條件

- 刪除第二套帳本計算與其專用狀態/啟動呼叫/不再使用的 imports
- 保留 persisted runtime ledger、事件追跡、member virtual attribution（不同責任，並非同一現金帳本）

### 資源與寫入上限

- **cadence**：新 job 0；刪除 startup 重算
- **cap**：現有 ledger projection cap；舊狀態若需清理則分頁有界，不掃全庫重算
- **cleanup**：在既有 writer/reclaim 流程移除已退場欄位並更新 storage manifest，明列前後狀態大小/啟動CPU差異

### 固定版本來源

- [services/telemetry/runtime_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/runtime_summary.py)
- [services/telemetry/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/main.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [https://github.com/ajoe734/pantheon/pull/8876](https://github.com/ajoe734/pantheon/pull/8876)

### 範圍界線

- 不刪仍在使用的 member virtual book 歸因與正式 ledger
- 不新建第三本暫存帳或新恢復服務

<a id="l05"></a>

## L05｜完成自然 binding 更換的帳本連續性收證與 owner handback

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202
- PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202-DEV
- RC2 Persona/Paper loop

### 修改與核對檔案

- `acceptance/probes/paper-ledger-carry-across-bindings`
- `scripts/test_dev_acceptance_stage.py`
- `services/execution/lean_runtime/paper_runtime.py`
- `services/telemetry/runtime_summary.py`

### 缺口與影響

已通過 ledger invariants 不等於一次自然 replacement 前後完整連續性。#8916 仍 open，正在建立 offline before/after audit，不應另寫一個 competing probe。

### 已完成與仍缺內容

#8916 open（ec105be1）；既有四帳戶對帳成果保留，parent 自然驗收責任未關閉。

### 保留的正式流程

既有 parent 收集完整 bounded replacement 前後事件/帳本 → #8916 既有 audit 驗證 → 原 probe/owner 判定並回填同一責任鏈。

### 執行步驟

1. 先整合 #8916 的現行審查與 input contract，新增觀察回同一 parent。
2. 收集自然 replacement 前舊 binding 最後 book、後繼 binding 第一個有效 book、帳戶身分/lineage/全部關鍵交易事件與 exact served pair。
3. 分別比較 account 累積事實保留與 binding 專屬狀態重置；確認沒有雙算成交或丟失現金。
4. 缺 before/after 或自然 replacement 時保持 pending，將缺的觀察具體列出；不得單靠單張當前 book 關閉。

### 真正的前置條件

- #8916 的既有 offline audit 需要按原審查合入；不需要等 Agora Plugin 或全案完成

### 驗收條件

1. 至少一個符合原 parent 定義的自然 replacement，前後 account identity、cash、positions、net PnL、fill watermark、lineage 一致且可解釋。
2. 重複/亂序回件、跳頁、缺 before、未知 predecessor、跨帳戶資料不能通過；頁數/總數與缺漏可核對。
3. 自然樣本 absent 用 pending；舊 invariants accepted 不被撤銷，也不被擴大成 full continuity。

### 遷移與刪除條件

- 不新增第二個 before/after checker；合併重複輸入轉換/分類到 #8916 既有入口後再刪無 caller wrapper

### 資源與寫入上限

- **cadence**：沿用 daily state probe；不新增 scheduler
- **cap**：沿用既有分頁、讀取 deadline、stdin input bound；保留完整性計數，不以 LIMIT 截斷後宣稱完整
- **cleanup**：沿用 evidence artifact retention；不新增 hosted writer

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8916](https://github.com/ajoe734/pantheon/pull/8916)
- [acceptance/probes/paper-ledger-carry-across-bindings](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/paper-ledger-carry-across-bindings)

### 範圍界線

- 不手動製造 replacement 或資金異動作為自然證據
- 不取代原 parent hosted collector

<a id="l06"></a>

## L06｜完成 Paper 研究歷史門檻、實際 submission 與風險旅程驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121
- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121-DEV
- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121-DEV-2
- PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130
- PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130-DEV

### 修改與核對檔案

- `services/execution/lean_runtime/paper_signal_producer.py`
- `services/control-plane/governance/paper_deployment_plan.py`
- `acceptance/probes/paper-risk-journey`
- `acceptance/paper_risk_journey_day.py`
- `acceptance/probes/paper-pool-drawdown-ladder`

### 缺口與影響

#8917/#8920 已處理一根K棒策略與較長歷史需求的 policy 邊界，但其 hosted producer/readback 與自然 risk journey 仍屬 parent；#8924 的完整 submission history/first BUY audit 仍 open。

### 已完成與仍缺內容

兩份歷史需求修正 merged，未將其本機測試自動算成 hosted accepted；#8924 open。

### 保留的正式流程

已驗證 artifact → Registry strategy minimum → 同一 deployment policy → Source snapshot → paper producer → order/拒絕 → telemetry trade journey → 原 risk acceptance。

### 執行步驟

1. 先核對部署已含 #8917/#8920，再在原 parent 收 producer/deployment readback，不重寫已修的 minimum 校驗。
2. 對 omitted minimum、明確更嚴 policy、one-close factor、120-close momentum、portfolio max requirement 分別收正反例；保留原策略窗口。
3. 沿 #8924 的 existing audit 收齊 scoped submission telemetry 全部分頁，判斷低於/達到目標暴險的拒絕與第一個符合條件 BUY。
4. 取得 pool health 足夠窗口後重新判 risk journey/ladder，不能把 insufficient history 改成綠燈。
5. 將 trader-book projection 與 reconciler snapshot-window 的殘留逐項交回原 owner；只有仍有程式缺口才修改原模組。

### 真正的前置條件

- 正式部署需含 #8917/#8920；#8924 待既有 review
- 資料 coverage/策略 history 達標才可判自然正向案例，資料不足先回 source owner

### 驗收條件

1. 策略需要120根時，1根歷史的create/validate/producer同樣拒絕；min=1正式策略能依原policy執行；預設2和更嚴policy仍維持。
2. 完整 telemetry 頁數/總數可核對，低於目標且有整股空間不被錯判 at-target；真正 at-target 維持 no_trade/no_order/not_submitted 且零成交，只有風險違規才是 risk rejection。
3. 有實際 risk evaluation、decision、submission/order/readback 的同一 journey；缺 natural observation 給 pending。

### 遷移與刪除條件

- 三入口 minimum 判定收斂到已建立的 Registry/Deployment 規則，不另加一組手寫策略長度表
- 不刪真實風險拒絕或缺資料 gate 來製造可交易樣本

### 資源與寫入上限

- **cadence**：沿用自然 producer 與既有 daily probes
- **cap**：維持原讀取分頁/timeout與策略窗口；無新輪詢
- **cleanup**：沿用 telemetry/evidence retention，不增加無限 submission副本

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8917](https://github.com/ajoe734/pantheon/pull/8917)
- [https://github.com/ajoe734/pantheon/pull/8920](https://github.com/ajoe734/pantheon/pull/8920)
- [https://github.com/ajoe734/pantheon/pull/8924](https://github.com/ajoe734/pantheon/pull/8924)

### 範圍界線

- 不降低研究或風險門檻
- 不新增交易、變更 binding 或啟用實盤以完成證據

<a id="l07"></a>

## L07｜完成 retirement／operator pause 的正式版本回放與自然驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203
- PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130

### 修改與核對檔案

- `services/execution/lean_runtime/paper_signal_producer.py::retirement_acceptance_report`
- `services/trade_journey/hosted_lifecycle_probe.py::AsyncpgTelemetrySource.snapshot_signals`
- `acceptance/probes/paper-parked-operator-pause`
- `services/execution/lean_runtime/test_parked_pause_history_probe.py`
- `services/execution/lean_runtime/test_retirement_release_history.py`

### 缺口與影響

#8921 已把 retirement 改為一次 signal-scoped history read，#8923 已修 pre-R2 supersession 判定次序；兩份都是本機/離線範圍，原 parent 的 hosted/natural validation 仍需完成。

### 已完成與仍缺內容

#8921/#8923 merged；不把已刪的 read-from-zero path 或修過的 predicate 再派一次。

### 保留的正式流程

原 producer 保存 release/retirement facts → 一次 scoped history reader → 單一 legacy boundary predicate → 原 acceptance probe 記錄結果。

### 執行步驟

1. 核對第一個含修正的 served backend，以原失敗 artifact（僅必要脫敏欄位或例外類型）重驗。
2. 確認 supersession 依 old-writer envelope、R2 field version、retired source與immediate successor判讀，不能依最新後代狀態誤判舊事件。
3. 比較自然 retirement 後所有相關 signal/submission/fill 的無交易證據；完整 signal集合一次讀，不回到全表read-from-zero。
4. 將沒有自然樣本/缺某筆歷史區段的情況明列 pending，回填原parent。

### 真正的前置條件

- 新 served backend 需含 #8921/#8923；不新增額外自然事件刺激

### 驗收條件

1. 原 Dec2 counterexample 與 Nov18 expiry 在 Dec8 market pause 後仍判對；缺完整 supersession 證據仍失敗。
2. retired release 的 scoped signal集合完整，無偷偷遺漏後續 order/fill；讀取次數與資料量可核對。
3. 本機 replay、merged、deployed、hosted accepted 分層回填，不混用。

### 遷移與刪除條件

- 維持已刪除的 read-from-zero retirement path，不恢復
- legacy predicate 只保留一個；歷史 release 證據需保留以判真正舊資料

### 資源與寫入上限

- **cadence**：既有 read-only state probe；新 job 0
- **cap**：signal-scoped batch + 現有分頁/timeout，不全掃 telemetry
- **cleanup**：沿用原 telemetry/evidence retention

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8921](https://github.com/ajoe734/pantheon/pull/8921)
- [https://github.com/ajoe734/pantheon/pull/8923](https://github.com/ajoe734/pantheon/pull/8923)
- [acceptance/probes/paper-parked-operator-pause](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/paper-parked-operator-pause)

### 範圍界線

- 不刪合法歷史資料或 pre-R2 compatibility 來讓驗收變綠
- 不重寫 producer 交易政策

<a id="l08"></a>

## L08｜完成一般 Memory AC1 的三身分隔離讀回收證

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- MEMORY-WRITEBACK-WIRING-20261112
- RC2 memory acceptance / f4c32790

### 修改與核對檔案

- `acceptance/memory_writeback_readback.py`
- `acceptance/test_memory_writeback_readback.py`
- `services/persona/learning_feedback_bridge.py`
- `services/memory/MEMORY_LAYER_DESIGN_NOTE.md`

### 缺口與影響

#8905 已新增 collector-batch verifier，#8907 已完成一組歷史postmortem歸屬修復；完整 operator/committee/cross-persona AC1尚未被這一組修復替代。

### 已完成與仍缺內容

歷史修復 accepted 子範圍保留；AC1 verifier存在，完整自然來源與隔離collector batch待收證。

### 保留的正式流程

自然事件經既有 writeback owner → 持久 Memory → 原trusted collector以三個已驗證caller取得觀察 → stdin verifier → 僅保存aggregate verdict。

### 執行步驟

1. 取得同一 batch_id、served SHA、自然source_event_id清單，三個觀察各含經身份系統確認的tenant/actor/role/session/persona。
2. 以operator讀自己的persona，committee只能讀shared範圍，另一persona/session的反例要能證明拒絕或不洩漏。
3. 將原始Memory response的必要結構交給既有verifier；不以query params自證caller身份。
4. 只持久保存aggregate verdict與事件/版本引用，不發布私有內容、headers或credentials。
5. 注意 GET /api/memory/retrieve 會 mark_reused，收集由原owner控制；不要在本地verifier重發請求或加週期性replay。

### 真正的前置條件

- 原Memory collector具備合法三身分context及自然事件；P3工具學習可獨立推進，不是AC1讀回的前置

### 驗收條件

1. 自己的自然Memory可讀；committee只能看persona_and_committee，不含persona_private；cross_persona無私有命中。
2. missing identity/version/batch為pending或failed依既有verifier；跨tenant、偽裝caller、version mismatch、重複entry都不能通過。
3. #8907修復pair兩次retry冪等結果保留；不要重開已修歷史pair為新任務。

### 遷移與刪除條件

- 不新增第二套Memory讀回probe或新記憶store
- 只退場collector中無caller/重複私有payload留存的轉換層，需逐項證明

### 資源與寫入上限

- **cadence**：一次受控collector batch；新增schedule 0
- **cap**：既有MAX_BYTES=2MiB、每觀察hits<=100；原檢索counter副作用由owner收集紀錄
- **cleanup**：僅aggregate verdict可保留，原敏感batch不進repo/artifact

### 固定版本來源

- [acceptance/memory_writeback_readback.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/memory_writeback_readback.py)
- [https://github.com/ajoe734/pantheon/pull/8905](https://github.com/ajoe734/pantheon/pull/8905)
- [https://github.com/ajoe734/pantheon/pull/8907](https://github.com/ajoe734/pantheon/pull/8907)

### 範圍界線

- 不把一般Memory通過當P3工具經驗已接通
- 不再次修改已修復的歷史pair

<a id="l09"></a>

## L09｜收斂市場更新的租約續跑與來源完整度判讀

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC1 WP1.6 step 8 / d10d818c
- Market data/source storage owner cb4f6795
- Release/hosted operations owner 4d1476a3

### 修改與核對檔案

- `.github/workflows/dev-tw-market-refresh.yml`
- `.github/workflows/dev-finmind-broker-backfill.yml`
- `scripts/tw_refresh_outcome_summary.py`
- `scripts/deploy_nonprod_vm.sh`
- `scripts/run_with_dev_environment_lease.sh`
- `deploy/dev-host/README.md`
- `deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer`
- `deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service`

### 缺口與影響

workflow success、already_fresh、partial和租約未取得是不同結果；前輪snapshot有daily stale、broker partial和後續exit75，必須先查最新run而不能照舊日期當今天故障。資料更新仍透過大型deploy script的refresh-only入口。

### 已完成與仍缺內容

目前正式兩個workflow共用lease/controller與refresh-only；不能直接刪除其中入口，亦不需新開平行scheduler。

### 保留的正式流程

原workflow選來源/窗口 → 共用dev environment lease → 同一source owner/refresh runner → per-source coverage/freshness/outcome → steady restore → 原artifact/summary；修正回既有owner。 現行source另定義weekday 11:30Z/13:30Z（台北19:30/21:30）的dedicated broker systemd dispatch，帶broker_window=true進同一dev-tw-market-refresh workflow；不是manual backfill或第二connector。

### 執行步驟

1. 先讀最新完成run與原始artifact，對每個來源保存session/as_of、target/observed/missing、deadline、freshness及not_run原因；已恢復項只補證據。
2. 完整核對來源dispatch：一般refresh與既有pre-open timer、GitHub schedule/manual，以及deploy/dev-host/systemd的兩個dedicated broker window。核對實際安裝狀態與run來源；Persistent=false禁止錯過窗口後補發。它們進同一workflow/connector/lease，不依名稱另造scheduler。
3. 分開表示 lease未取得、來源尚未發布、已新鮮、部分完成、真正失敗；禁止把 skipped 或exit75當已更新。
4. 核對租約釋放後既有下一窗口是否成功續跑及截止，若bounded retry有缺口修在原入口，保留holder/run identity及TTL，不繞過互斥。
5. 針對broker partial按既有receipt補缺，不重抓已完成分片；manual backfill與scheduled profile沿同一connector/receipt規則。
6. refresh實作搬移與舊入口刪除只由L12的原WP1.6 step8 owner執行；L09提供來源/租約契約並驗收遷移前後的freshness、partial補齊與lease續跑，不另派第二份extract/cleanup工作。當前資料收證可獨立進行，不等L12全項accepted。

### 真正的前置條件

- 目前資料完整度收證可獨立執行；refresh入口拆分依既有WP1.6 step8 owner協調，不阻塞前面已可做的修復

### 驗收條件

1. 租約被部署持有時無刷新寫入且結果是not_run；釋放後正常窗口恢復，不產生雙writer或重複receipt。
2. TW daily、1m、broker、月營收、財報、估值、產業分類各自session與coverage可核對；尚未到發布時間不誤判late。
3. 過deadline仍partial時明確failed/pending與missing集合，不能只因workflow或connector某步success宣告fresh。
4. 新版獨立refresh入口在實際job checkout layout執行；舊--refresh-only入口/嵌入實作只有在caller歸零後退場。
5. 兩個dedicated broker dispatch帶broker_window=true且只進同一lease/connector；missed timer因Persistent=false不晚補發；lease wait受admission/quiet cutoff約束，第二窗口由durable cursor續跑。逐一核對source設定與實際安裝/run，不把source存在寫成hosted已驗收。

### 遷移與刪除條件

- WP1.6 step8完成後刪deploy script中的refresh-only實作及舊caller，不保留第二份scheduler
- backfill入口若與scheduled同責任則委派同一runner；真正不同期間的操作可保留薄wrapper

### 資源與寫入上限

- **cadence**：沿用weekday07:00/08:00/10:30/12:30Z既有schedule與手動backfill
- **cap**：保留現有shared lease、connector資源上限/窗口/deadline；新重試必須列最大次數與總時限
- **cleanup**：receipt/cursor沿既有source retention；不得新增無界retry隊列或中間資料副本
- **dedicated_broker_windows**：沿deploy/dev-host/README現行source：Mon..Fri 11:30Z/13:30Z，Persistent=false；pre-lease coverage short-circuit；3900s admission內最多3600s lease wait且受quiet cutoff限制；2400s collect/2820s profile/48min step+600s restore。每weekday最多4次source-ingest recreate、116 controller-pause minutes；FinMind broker<2400 requests/hour並遵守共用6000/hour account cap。部署與量測由原owner核對，未在本輪hosted驗證。

### 固定版本來源

- [.github/workflows/dev-tw-market-refresh.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/dev-tw-market-refresh.yml)
- [.github/workflows/dev-finmind-broker-backfill.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/dev-finmind-broker-backfill.yml)
- [scripts/tw_refresh_outcome_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/tw_refresh_outcome_summary.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [deploy/dev-host/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/README.md)
- [deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer)
- [deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service)

### 範圍界線

- 不強制搶/清除部署租約
- 不建立第二台collector或平行資料庫來掩蓋接線問題

<a id="l10"></a>

## L10｜完成 source-ingest mount 容量與 intraday provider 的正式驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- INTRADAY-KBAR-CONNECTOR-20261111
- INTRADAY-KBAR-CONNECTOR-20261111-DEV
- RC3 storage owner / f4c32790
- Market data owner cb4f6795

### 修改與核對檔案

- `scripts/measure_hosted_storage.py`
- `.github/workflows/dev-storage-budget.yml`
- `docs/operations/storage-manifest.json`
- `services/source_ingestion/connectors`
- `scripts/deploy_nonprod_vm.sh`

### 缺口與影響

#8919 已使storage report在容器內量測各/data mount，避免以host df代替source-ingest可用空間；parent仍要收實際mount>=20GiB與provider驗收，不能只用新測量器merged關閉。

### 已完成與仍缺內容

#8919 merged，PR明示未在hosted跑；容量恢復與provider結果仍屬原parent。

### 保留的正式流程

既有storage report讀真正source mount identity/free bytes → 原source guard → bounded intraday connector → official normalized store → provider acceptance。

### 執行步驟

1. 在含#8919版本的既有daily storage run取得容器mount來源、filesystem identity與free bytes。
2. 若unknown或低於20GiB，回既有storage owner處理，留下前後測量；不得改小floor或用另一filesystem的空間補數字。
3. 在已到發布窗口且容量條件成立時沿原1m connector收provider結果，核對scope、時段、coverage、去重與receipt。
4. 回填新測量器deployed/accepted與parent provider驗收兩個狀態。

### 真正的前置條件

- #8919需要被正式測量job使用；容量不足的provider case先回原storage owner，不與其他source全面串行綁死

### 驗收條件

1. host df充足但/data/source-ingest不足的負例會報source_disk_below_floor；無法讀取則source_capacity_unknown。
2. 實際source mount通過20GiB floor，provider回件能證明目標交易時段的1m資料，而非pre-publish skip。
3. 新增量、實測memory.peak、cleanup及剩餘空間都可對照既有manifest。

### 遷移與刪除條件

- 不保留host df作source容量的替代判定；host指標可保留作host指標
- 不刪仍有正式caller的bounded refresh/steady-restore路徑

### 資源與寫入上限

- **cadence**：原daily storage report；新schedule 0
- **cap**：維持20GiB source floor與現有connector cgroup限制，依memory.peak驗證
- **cleanup**：沿原source/receipt retention與storage manifest；不另建資料鏡像

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8919](https://github.com/ajoe734/pantheon/pull/8919)
- [scripts/measure_hosted_storage.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/measure_hosted_storage.py)
- [docs/operations/storage-manifest.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/storage-manifest.json)

### 範圍界線

- 不在本次清理直接變更host容量/刪資料
- 不把單一容器memory樣本當整台VM容量證明

<a id="l11"></a>

## L11｜完成 telemetry 14天 retention 的 hosted 24h 驗收與既有 backlog 清理

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202
- RC3 WP3.2 / f4c32790

### 修改與核對檔案

- `services/telemetry/heartbeat_retention.py`
- `scripts/verify_telemetry_14d_keep_set.py`
- `scripts/telemetry_heartbeat_reclaim.py`
- `scripts/measure_hosted_storage.py`
- `docs/operations/storage-manifest.json`

### 缺口與影響

#8913 的compact anchor index在56,100-row fixture已降至21,643,264 bytes，但parent AC10要求的是hosted 24小時無14d statement timeout且prunable backlog歸零。lifecycle backlog=0不是這個指標。

### 已完成與仍缺內容

compact index程式merged；保留原fixture成功成果，hosted relation/index大小與整個24h window需由parent判定。

### 保留的正式流程

原HeartbeatRetentionJob與共享keep-set resolver → bounded candidate page/prune → 原stats → parent read-only measurements；reclaim/rebuild重用同resolver。

### 執行步驟

1. 先核對served含compact-index版本，讀telemetry_events與anchor heap/index實際大小、keep-set state及prunable backlog。
2. 連續24h按原job stats記錄14d phase取消/timeout、batch數、刪除數、sync/rebuild進度與保留集合正確性。
3. 以獨立reference verifier對同一資料版本比較keep IDs，測索引bucket碰撞、rebuild中斷/恢復與並行writer。
4. 沿現有reclaim入口處理積欠；只有取得授權的原owner執行資料清理，audit本身維持只讀。
5. 關閉parent時同時附程式版本、前後容量與完整窗口，不以本機fixture或health綠燈替代。

### 真正的前置條件

- 正式環境需含#8913及其前置compact-cache修正；無須等待Agora或Persona新增功能

### 驗收條件

1. 連續24h無14-day statement-timeout cancel，prunable rows outside keep set=0。
2. keep IDs與獨立reference一致；cache失效/重建失敗不啟動錯誤prune；碰撞不改完整identity語意。
3. 每statement仍在15秒內，每300秒run最多20×5000 rows；實測heap+indexes符合原budget。

### 遷移與刪除條件

- 移除已失去caller的舊keep-set實作才可退場；reclaim與rebuild仍要共用唯一resolver
- 本輪已刪無caller的telemetry.main._get_retention_job；保留正式run_once/startup/shutdown

### 資源與寫入上限

- **cadence**：原300秒retention job
- **cap**：batch 5000、max 20/run、statement_timeout 15000ms、現有anchor儲存預算
- **cleanup**：既有14天retain/keep rules與原reclaim；無新增writer或job

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8913](https://github.com/ajoe734/pantheon/pull/8913)
- [services/telemetry/heartbeat_retention.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/heartbeat_retention.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)

### 範圍界線

- 不放寬keep規則、timeout或budget來過關
- 不把public lifecycle backlog當retention eligible backlog

<a id="l12"></a>

## L12｜完成既有部署管線的一責任一入口：candidate重用、正式切換與restore收斂

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC1 WP1.6 steps 4b/4c/4d/4e/5/7/8 / d10d818c
- FE-PUSH-GATE-CANDIDATE-ONCE-20261212
- Frontend delivery owner 065c0719
- Release/hosted owner 4d1476a3

### 修改與核對檔案

- `.github/workflows/nonprod-deploy.yml`
- `scripts/cross_repo_release_controller.py`
- `scripts/deploy_nonprod_vm.sh`
- `scripts/compensate_cross_repo_release.sh`
- `scripts/dev_release_artifact_driver.py`
- `scripts/dev_acceptance_stage.py`
- `execute-plans:.github/workflows/pantheon-integration-gate.yml`
- `execute-plans:.github/workflows/pantheon-dev-fe-deploy.yml`

### 缺口與影響

既有register已確認多個入口重算release identity、FE同SHA重複gate/build與多個restore責任。Step1a/1b/1c/1d與3a已有完成紀錄，不能再派一次相同dead-path刪除。後續4b–4e/5等仍須按既有owner交付。

### 已完成與仍缺內容

4a push candidate一次產物已有accepted紀錄；目前保留的refresh-only、--component bff與restore皆有真caller，並非可直接刪的dead code。

### 保留的正式流程

FE push產生一次immutable candidate → BE controller採用該artifact並決定唯一pair identity → 部署切換 → 一個exact-baseline restore責任 → 獨立functional acceptance。

### 執行步驟

1. 沿原4b把FE deploy改為接受push artifact並配對controller backend，同時按原writer處理deploy evidence目錄cap。
2. 4c讓BE controller直接dispatch deploy並跳過unchanged FE；保留exact-version與compatibility檢查。
3. 4d刪已被替換的gate dispatch/watchdog/ACM重算/advisory pre-switch重複檢查與unreachable steps；4e刪BE側對應ACM重算。
4. Step5收斂exact baseline restore的唯一責任，保存baseline的完整expected-service/environment/image身分；競爭的plain restore分支只有在所有caller改接後退場。
5. Step7/8沿既有owner完成acceptance與refresh責任分離，既有job的checkout layout要真執行驗證，不只文字比對。 refresh實作搬移、caller切換與舊分支刪除的實作責任只在本項原step8；L09提供資料/lease驗收，不重複修改此責任，亦不互等整項accepted。
6. 對每個退場入口建立caller→replacement→刪除commit→首次真實job結果，不再讓無caller helper靠單一舊test存活。 caller清單必須包含兩個dedicated broker systemd窗口對dev-tw-market-refresh.yml的dispatch與broker_window=true inputs；L09驗證其業務與lease結果。

### 真正的前置條件

- 4b→4c→4d→4e按artifact producer/consumer實際依賴整合；原owner已有serial同檔計畫，勿新增競爭task
- restore/refresh清理沿原step owner協調；獨立產品工作不等整條delivery pipeline完成

### 驗收條件

1. 同一FE SHA不再被Root重複build/gate，controller與manifest使用同一pair identity；不相容pair在任何hosted改動前停止。
2. unchanged FE不重deploy；成功切換與失敗compensation都回到expected services與exact baseline，不能留下created/stopped steady service。
3. 原dev deployed/not-accepted語意保留：功能驗收失敗不回滾健康stack。
4. 退場入口無CLI/workflow/config/caller；首次真實workflow執行所期望步驟且沒有刪除路徑。

### 遷移與刪除條件

- 保留尚有正式caller的--component bff/refresh-only/compensation，按上述遷移條件退場
- 本輪只刪read_compose_service與_normalize_open_nightly_issues等完整tracked搜尋無production caller的helper；保留原parse/discover與_split_nightly_issues

### 資源與寫入上限

- **cadence**：沿用原CI/deploy/acceptance；新增schedule 0
- **cap**：artifact與hosted deploy evidence需按原4b記錄N、bytes/run、growth/day並由writer剪裁
- **cleanup**：沿現有artifact retention與manifest，不額外鏡像或建立第二個release store

### 固定版本來源

- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [.github/workflows/nonprod-deploy.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/nonprod-deploy.yml)
- [scripts/cross_repo_release_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/cross_repo_release_controller.py)
- [scripts/compensate_cross_repo_release.sh](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/compensate_cross_repo_release.sh)

### 範圍界線

- 不重做已accepted的step1/3a
- 不移除現用回復路徑或篡改canonical review/protection
- 不創第二個dispatcher/部署控制台

<a id="l13"></a>

## L13｜用實際 workload 建立 Persona 3→5→10→30 的容量與成本驗收

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC3 storage/runtime budget owner
- Persona-loop owner 77b586b6
- Market-data owner cb4f6795
- Release/hosted operations owner 4d1476a3

### 修改與核對檔案

- `docs/operations/storage-manifest.json`
- `scripts/measure_hosted_storage.py`
- `services/telemetry`
- `services/persona/persona_cycle_controller.py`
- `services/research/alpha_replication`
- `services/source_ingestion`

### 缺口與影響

單一fixture、單個container memory sample或development worker派工成功，不能推導產品可承載30人格。前報的主機空間/容器數也是舊快照。

### 已完成與仍缺內容

僅已有部分三人格/單工作負載證據；尚無30人格端到端容量驗收。此為既定擴張目標的後續驗證工作，非P0全域阻塞。

### 保留的正式流程

先讀現有三人格實際負載與限制 → 同一正式runtime/tool/source路徑逐級增加受控工作量 → 觀察排隊/延遲/成本/CPU/cgroup memory.peak/寫入/清理 → 決定下一級。

### 執行步驟

1. 盤點現行cycle/tool/research/market/retention各自cadence、峰值、queue age、token/API成本與每天儲存增量。
2. 為5/10/30階段寫明同時度、資料覆蓋、工具分佈、最長等待、失敗/重試預算與退出條件；由原owner決定既有budget數值。
3. 優先用同架構可重放工作量與已授權Paper情境量測，避免每個角色新增獨立scheduler/store。
4. 每級完成後核對writer cap/cleanup仍有效、backlog能恢復、核心三人格不被餓死；未達目標保留未達數據。

### 真正的前置條件

- 正式三人格日常循環與P3/研究相應路徑可用，才測那些功能的放大；Agora獨立旅程可平行

### 驗收條件

1. 每級給出實測吞吐、p95等待、memory.peak含子程序/page cache、CPU、儲存增長、成本與樣本窗口。
2. budget超限會限流/排隊且結果可解釋，不用隱藏失敗或降研究品質製造達標。
3. 容量結論只適用本次workload與版本；30未測不得寫成已支援30。

### 遷移與刪除條件

- 有實測結果後移除未使用的舊容量假設與重複測量入口；歷史證據保留日期
- 不刪runtime限制或storage cap

### 資源與寫入上限

- **cadence**：一次一級的受控驗證；不得新增永久壓測排程
- **cap**：由現有manifest與owner budget設定，先測量再批准下一級；停止時回收測試資源
- **cleanup**：原writer cleanup外，受控測試產物按既有artifact retention，列清理責任

### 固定版本來源

- [docs/operations/storage-manifest.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/storage-manifest.json)
- [scripts/measure_hosted_storage.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/measure_hosted_storage.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)

### 範圍界線

- 不承諾未量測的30人格容量/交期
- 不把開發supervisor容量等同產品Persona容量

<a id="l14"></a>

## L14｜補齊既有券商路線的能力邊界與下一階段交付條件

**建議優先序：P2 / 既有路線圖後續，不阻塞Paper收斂。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- EP5-BROKER-TW-001
- EP5-BROKER-TW-002-RERUN-REAL
- EP5-001-V2
- P2-BROKER-SANDBOX-ORDER-001

### 修改與核對檔案

- `services/execution/lean_runtime/runtime_bootstrap.py`
- `services/execution/shioaji_adapter.py`
- `services/broker/sinopac/adapter.py`
- `services/broker/sinopac/facade.py`
- `scripts/run_ep5_canary_readiness.py`
- `scripts/run_broker_sandbox_order_smoke.py`
- `services/broker/sinopac/README.md`

### 缺口與影響

目前Paper正式運作與歷史broker連線/sandbox收據，不能代替當前自主實盤交付；同名Shioaji adapter其實分別是payload/symbol contract與SDK lifecycle，不能當成重複整包刪掉。

### 已完成與仍缺內容

runtime_bootstrap對non-paper角色保留health-only；Sinopac SDK使用simulation=True並拒絕live。這是保留中的能力邊界，不是本次要刪的dead code。

### 保留的正式流程

保留共用symbol/intent contract → 唯一對應broker adapter/facade → 現行sandbox/正式能力辨識 → 原EP5驗收與階段交付；每種環境的證據明確分開。

### 執行步驟

1. 整理既有IBKR連線/手動order-cancel與Shioaji sandbox的證據日期/版本，標明本次未驗證的current能力。
2. 逐項對應runtime role、adapter、credentials來源、order/readback/cancel/reconcile與Memory/telemetry結果，形成原EP5缺項表。
3. 修正Sinopac README仍使用不存在services/broker/shioaji目錄的執行指令與檔案路徑，統一現行sinopac入口。
4. 如果原路線圖下一階段確實要求live，將正式activation、order/持久readback/重啟/kill-switch等未完成內容交原owner；不把health-only wrapper包裝成可交易能力。

### 真正的前置條件

- 依原EP5階段與資本/券商設定條件，不新增P0 Paper全域依賴

### 驗收條件

1. contract builder與SDK adapter的角色、caller及唯一正式入口可核對；活躍normalizer consumers均保留。
2. sandbox、手動broker、Paper、自主live四種證據互不混用；operator-live前端設定不被當brokerlive證據。
3. README所有現行指令路徑存在；下一階段未完成項有原owner與具體交付條件。

### 遷移與刪除條件

- 不刪execution.shioaji_adapter（Registry/Research/Paper有normalize_taiwan_symbol caller）
- 不刪Sinopac sandbox SDK或health-only的明確拒絕邊界；真正退場的歷史命令由原owner核對後更新文件

### 資源與寫入上限

- **cadence**：本任務為矩陣/既有收據整理與工作定義，新增job 0
- **cap**：不啟用新broker輪詢或訂單writer
- **cleanup**：歷史證據保留原日期；任何後續runtime writer由原EP5任務列cadence/cap/cleanup

### 固定版本來源

- [services/execution/lean_runtime/runtime_bootstrap.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/execution/lean_runtime/runtime_bootstrap.py)
- [services/execution/shioaji_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/execution/shioaji_adapter.py)
- [services/broker/sinopac/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/broker/sinopac/adapter.py)
- [services/broker/sinopac/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/broker/sinopac/README.md)
- [ai-task-archive/tasks/EP5-BROKER-TW-001.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/ai-task-archive/tasks/EP5-BROKER-TW-001.json)

### 範圍界線

- 本次不開啟實盤、不修改交易開關或下單
- 不以清理為理由合併不同責任的contract builder與SDK adapter

<a id="l15"></a>

## L15｜按原 owner 補齊自然事件與隔離 Persona 的 state 收證

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- MEETING-ACTION-TWO-MEETING-PROOF-20261123
- MEETING-ACTION-PROOF-OWNER-READ-20261130
- PAPER-PERSONA-RISK-PROFILE-CHANGE-20261123
- PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202
- MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201
- PROBE-PARKED-SUPERSEDED-CHAINED-RETIREMENT-20261209

### 修改與核對檔案

- `acceptance/state_probes.json`
- `acceptance/probes/meeting-action-followthrough`
- `acceptance/meeting_action_followthrough.py`
- `acceptance/probes/persona-risk-profile-change`
- `acceptance/probes/paper-corporate-action-quantity`
- `acceptance/probes/persona-member-book-official-open`
- `acceptance/probes/paper-parked-decision-superseded`
- `.github/workflows/persona-day-acceptance.yml`

### 缺口與影響

2026-12-14 前一報告的 state artifact 曾有六項 skipped；這不是驗收完成，也不能直接當成 12/15 的程式故障。不同 probe 分別缺兩場自然會議、指定隔離 Persona、持有或 parked 標的的企業行為、正式開盤資料或自然 retirement。需要按既有 probe 拆成可交付的收證子項，保留各自 pending 的原因。

### 已完成與仍缺內容

六項 skipped 是 2026-12-14 歷史快照，12/15 hosted state verdict 待原 owner 重收。本項盤點的是基準版本的原 probe、owner 與輸入條件，並未取得今天 runtime。已 accepted 的官方 source 三日 intake、舊 ledger/risk 子範圍及已修 predicate 保留。

### 保留的正式流程

原 daily state workflow → 現有 probe 與同一份 owner mapping → 經授權的 bounded read-only collector → 原 artifact verdict → 同一 parent 收證與關閉；不新增驗收框架。

### 執行步驟

1. 先讀最新完整 state artifact，逐一記錄 probe id、原 owner、served pair、觀察時間、目前 verdict、缺少的輸入和下一次有意義的自然窗口；只處理仍缺的證據。
2. MEETING-ACTION-TWO-MEETING-PROOF：用同 tenant/type/subject 的 M1 與 M2 自然會議、ticket 與 packet 串起承諾、執行、chair adoption、後續 review；另以同租戶無關 viewer 驗證私有 ticket 的 detail/list 拒絕。#8925 的 chaired in-round consultation 證據沿原 scope 整合，不能代替整個兩會議鏈。
3. PAPER-PERSONA-RISK-PROFILE-CHANGE：沿既有 operator 指定的最多三個隔離 Paper Persona 輸入 ACCEPTANCE_EXPECTED_PERSONA_IDS，驗證 requested/effective profile、persisted pool intent、approval/policy owner readback 與 reload 一致；沒有指定身分時保留 skipped，不擅自使用三個交易人格做設定變更。
4. PAPER-QUANTITY-CORPORATE-ACTION：等自然持有或 parked 標的發生正式企業行為，對照 read-only ledger、official factors、applied IDs、cash、parked conversion/halt 與 telemetry replay；source 已三日 intake 通過不等於此 consumer 已有自然樣本。
5. MEMBER-BOOK-OFFICIAL-OPEN：以每個 book 自己的 official watermark、全部 observations/unresolved、filled session 與正式 trade-journey settlement 對照；新 member 尚未被自然 cycle 觀察的真正 pending 保留，缺結構、假 mismatch 或 settlement 不一致仍是 failed。
6. paper-parked-decision-superseded 使用既有 chained retirement probe 收自然 publication replacement 的 settled decision；L07 負責已修版本與 pause predicate，兩項證據合回原 owner，避免重造 probe。
7. L05 的 binding continuity、L06 的 risk journey 與上述自然收證可平行；每項只在自身輸入齊備時驗收，不把全案串成單一前置 gate。

### 真正的前置條件

- 兩場自然會議與原 ticket/readback；#8925 僅影響它所補的 chaired in-round 子範圍
- 隔離 Paper Persona 由原 operator/owner 指定；本次 audit 不自行建立或修改
- 企業行為自然事件與正式 official-open 到達；不是可以用測試 fixture 代替的正式證據
- L05/L06/L07 按原 owner 分別接收對應子項結果

### 驗收條件

1. 最新 artifact 的每一個 skipped 都有具體 owner、原因、缺的輸入與可判定的下一窗口，沒有把綠色 upload job 當全部通過。
2. 兩會議鏈含正式 owner ticket/readback 與無關 viewer 的 404/空 list 負例；只有 M1 或只有 in-round proof 時不報 full accepted。
3. profile 的 pending_approval 仍禁止新增或增加風險且允許減風險；跨租戶/不屬於該 pool 的 policy、缺 approval、reload 不一致不能通過。
4. 企業行為數量與 cash 根據正式 factor 精確對帳、event IDs 不重複套用；沒有自然命中回 77，不拿無事件的空結果當成功。
5. official-open 完整比較既有 bound 內的 book、underlying 與 settlement；truncated listing、unknown provenance、missing official summary、錯價或錯 decision 不能通過。
6. 不存在的新自然樣本保留 pending/skipped；已 accepted 的子範圍不被撤銷，也不被擴大成整條任務完成。

### 遷移與刪除條件

- 保持 acceptance/state_probes.json 為唯一 release/state 分類名單，沿既有 probe 不另建同名 framework
- 僅當 consumer 全遷移且原 owner 確認 historical compatibility 無需保留時才刪舊 reader；舊證據保持日期

### 資源與寫入上限

- **cadence**：沿用 weekday daily state job；自然收證一次一批，不新增排程或人工事件刺激
- **cap**：meeting：96 requests / 240s / 8MiB body；risk-profile transport：24 requests / 180s、最多三 Persona；corporate-action：32MiB input；official-open：最多10 journey pages、500 detail reads；不得放寬上限宣稱完整
- **cleanup**：沿 Actions artifact retention-days=30，保存 aggregate verdict 與必要事件引用，不持久保存 credentials 或私有 ticket body

### 固定版本來源

- [acceptance/state_probes.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/state_probes.json)
- [acceptance/probes/meeting-action-followthrough](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/meeting-action-followthrough)
- [acceptance/probes/persona-risk-profile-change](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-risk-profile-change)
- [acceptance/probes/paper-corporate-action-quantity](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/paper-corporate-action-quantity)
- [acceptance/probes/persona-member-book-official-open](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-member-book-official-open)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [https://github.com/ajoe734/pantheon/pull/8925](https://github.com/ajoe734/pantheon/pull/8925)

### 範圍界線

- 不重新實作已 accepted 的 source intake、已 merged 的 retirement/pause 修正
- 不人工製造會議、持倉或企業行為來充當自然觀察
- 不把 state suite 加回 release rollback gate
