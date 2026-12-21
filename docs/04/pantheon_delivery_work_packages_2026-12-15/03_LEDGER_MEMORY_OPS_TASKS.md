# 帳本、Memory、資料與交付維運工作項目 — 2026-12-15

> **2026-12-20 更新說明（必讀）：** 本檔僅保留 12/15 的歷史詳細契約、步驟與證據。**下文中保留之 12/15「處置：需要新任務」、舊／archived `blocked` 任務狀態，以及所有自然事件等待描述（「自然樣本前提」／等自然事件）皆已失效。** 最新進度、實際修正缺口、已建立的 canonical 任務（`*-20261221`）與處置請看 [00 總索引](00_README.md)、[06 盤點報告](06_PROGRESS_REPORT_2026-12-20.md) 與 [07 修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md)；開工一律核對最新 live TaskStore。依 2026-12-20 `AGENTS.md`（No Natural-Event Waiting Gates），等待罕見自然事件不再是 blocking closeout 條件，改以可重現的確定性驗證結案，未發生的自然觀察列為非阻塞 monitoring。


[回到總索引](00_README.md)

以下編號是本文件的交付索引。每項的「處置」說明要不要開新任務；`既有任務續作` 與 `不開新單` 的項目回到所列任務，不依本清單另開同義任務，也不把已完成的子範圍重開。任務狀態讀自 canonical TaskStore（2026-12-15T06:42Z），程式碼行號對 `origin/dev` `ec258f0cd7`，hosted 狀態只取自 GitHub Actions artifact 與任務紀錄；當日 hosted 狀態仍須由原正式收證流程確認。

**自然樣本前提：**截至 2026-12-15，三位交易 Persona 的池內沒有 active member，補池失敗，12/14 的日循環也失敗（[run 49435652785](https://github.com/ajoe734/pantheon/actions/runs/49435652785)）。需要自然成交、結算、持倉或帶持倉 binding 更換的驗收，在「補池成功、池內有 active member、日循環通過」三件事成立之前不會出現樣本。下文以「自然樣本前提」指這三件事。

<a id="l01"></a>

## L01｜修正 Persona Day 的最近應執行窗口，保留 state verdict 的真實結果

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**需要新任務

**登記簿：**RC2 WP2.3「the persona-day probe judges days on which no cycle is scheduled」列（#8945）

### 既有任務與負責範圍

- RC2 WP2.3 的 persona-day probe；Persona loop 領域 `77b586b6`，驗收 probe 領域 `f4c32790`
- PERSONA-DAY-ACCEPTANCE-PROBE-20261117（已封存 done）：probe 原交付
- STATE-PROBES-AFTER-DEPLOY-20261215（已封存 done；#8965 於 2026-12-15 12:35Z merged，`a871709522`；hosted 驗收待收）：state-probes job 已搬到 `dev-state-probes-acceptance.yml`，每次 dev 部署成功後也會跑。它不改日期選擇
- PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112（live，in_progress，Human/Ops）：`next` 已記下 cron 與日期選擇不一致；沒有任務在改程式

### 修改與核對檔案

- `acceptance/persona_day.py::cycle_day/cycle_due_at/evaluate_persona_day`（`cycle_day` 在 `:129-134`，註解在 `:121`）
- `acceptance/test_persona_day.py`（`:101-107` 只測平日）
- `.github/workflows/persona-day-acceptance.yml`（只剩 persona-day job）
- `.github/workflows/dev-state-probes-acceptance.yml`（state-probes job；步驟 4 的摘要加在這裡）
- `scripts/test_acceptance_workflows_truthful.py`（釘住兩個 workflow 的分工，改 workflow 時要一起通過）
- `scripts/dev_acceptance_stage.py` 的 `state` CLI 模式
- `services/control-plane/cron/workflows.py:11`、`services/openclaw-gateway-adapter/main.py:3166`（cron 定義，唯讀對照）

### 缺口與影響

`cycle_day` 只看 UTC 10:45：過了選今天，沒過選昨天，不看星期。日循環的 cron 是 `0 10 * * 1-5`，同檔 `:121` 的註解卻寫 every day。週六 10:45Z 到週日 10:45Z 選到週六，週日 10:45Z 到週一 10:45Z 選到週日；這兩天沒有循環，三位 Persona 都會報 `daily_cycle_cron_job` 失敗。run 49186538030（週一 12/14 00:40Z 手動）判的是 12/13 週日。

state-probes job 固定 exit 0（`dev-state-probes-acceptance.yml:77-81`），job 綠不代表 JSON verdict 通過。

另有兩件事影響這個 probe 的結果，不在本項修改範圍：

- GitHub `schedule` 觸發常晚 13–17 小時或沒有觸發：週五的 cron 到 12/12 週六 04:24Z 才跑，12/14 沒有排程 run。登記簿 RC1「Scheduled workflows start hours late or not at all」列。
- 日期選對之後循環本身仍失敗：run 49435652785（12/15 01:09Z，判 12/14）兩位 `turn_input_budget_exceeded`、一位 `tool_record_unavailable:no_proposal_submitted`。12/15 的循環結果相同。輸入上限由 PERSONA-CYCLE-PROMPT-DECISION-VIEW-20261215（#8967，review_approved）處理，登記簿 RC3「Unbounded data reaches the model」列；提案送不出去由 PERSONA-TOOL-R1-PROPOSAL-VIA-TOOL-CALL-20261215（#8976，review_approved）處理。

### 已完成與仍缺內容

`origin/dev` 仍是這個日期選擇。`trading_day` 是 `cycle_day` 的別名（`:142`），唯一呼叫點是 `:255`。

### 保留的正式流程

沿用 owner 排程定義選定最近已過 settling window 的應執行日 → 讀取該日自然 cycle／packet → 判斷前置條件與結果 → 上傳原始 persona-day 與 state verdict；不新增另一個 cron 或日曆服務。

### 執行步驟

1. `cycle_day` 改為回傳「最近一個已過 10:45Z 的平日」；規則來源是 cron 的 `1-5`，不套用股票交易日曆。同時修正 `:121` 的註解。
2. report 保存 selected cycle day、due_at、observed_at、served BE/FE 身分與判定理由；scheduled 與 manual 入口相同。
3. 平日缺 cron packet 仍是 failure；pending 與 skipped 不轉成 passed。
4. workflow summary 列出 artifact 的 passed/failed/skipped 數與來源版本，與 upload 成功分開顯示。

### 真正的前置條件

- 步驟 1–4 與下列驗收沒有前置，用 fixture 與既有 artifact 即可完成。
- 三位 Persona 的 cycle、tool、decision、writeback 收據不屬於本項驗收；那要等日循環先通過（自然樣本前提）。

### 驗收條件

1. 週五 10:44Z/10:45Z、週六、週日、週一 10:44Z/10:45Z 都選到正確的平日；以 run 49186538030 的時間（12/14 00:40Z）回放得到 2026-12-11，以 run 46141040434 的時間（11/28 11:42Z）回放得到 2026-11-27。
2. 平日缺 cron packet 仍失敗；當天未過 10:45Z 不提早判。
3. 同一批 artifact 可對照 served pair、三位 Persona 結果與原始 state verdict；upload job 綠燈不改寫 failed JSON。

### 遷移與刪除條件

- 不保留另一套 today/yesterday 硬編碼路徑；`trading_day` 相容名稱在 caller 遷移後移除。

### 資源與寫入上限

- **cadence**：`30 11 * * 1-5`（`persona-day-acceptance.yml:5`）與手動；新增排程 0
- **size／count**：兩個 workflow 每次 run 各一個 artifact；run 49435652785（拆分前）解壓後約 24 KB 與 35 KB
- **growth per day**：persona-day 每個平日 1 次排程 run；state-probes 每個平日 1 次，再加每次成功的 dev 部署 1 次；兩者都可手動。本項不增加觸發
- **cap**：persona-day job 10 分鐘（`persona-day-acceptance.yml:19`）、state-probes job 60 分鐘（`dev-state-probes-acceptance.yml:32`）
- **cleanup**：Actions artifact `retention-days: 30`（`persona-day-acceptance.yml:42`、`dev-state-probes-acceptance.yml:88`）；不新增 hosted writer

### 固定版本來源

- [acceptance/persona_day.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/persona_day.py)
- [.github/workflows/persona-day-acceptance.yml](https://github.com/ajoe734/pantheon/blob/548c6c9833098f168b6d9102a2f465675f85125d/.github/workflows/persona-day-acceptance.yml)
- [.github/workflows/dev-state-probes-acceptance.yml](https://github.com/ajoe734/pantheon/blob/548c6c9833098f168b6d9102a2f465675f85125d/.github/workflows/dev-state-probes-acceptance.yml)
- [https://github.com/ajoe734/pantheon/actions/runs/49186538030](https://github.com/ajoe734/pantheon/actions/runs/49186538030)

### 範圍界線

- 不為消除紅燈額外觸發 cycle、會議或交易
- 不把整個 state suite 加回 dev 部署的阻塞或 rollback gate

<a id="l02"></a>

## L02｜將帳本／績效／風險 consumer 統一到 runtime ledger 發布的事實

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**需要新任務

**登記簿：**RC4 WP4.4「the paper book is calculated twice」列；三個 Agora reader 在該列記為 Agora 領域的 residual finding，沒有任務

### 既有任務與負責範圍

- RC4 WP4.4，協調者 `67fbd7af`（記在該列；不在登記簿「Domains and owners」表內）
- PAPER-PERF-REALIZED-FROM-LEDGER-20261212（已封存 done；step 3a，#8840，2026-12-12 accepted）
- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213（已封存 done；step 3b-1，#8876 merged；hosted accepted 2026-12-15，紀錄在 #8944）
- TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215-DEV（live，review_approved；PR #8958）：收緊本項要沿用的 `_extract_fill_ledger_realized_pnl`，只接受 `ledger_book`，移除舊來源回退；不含 Agora 的三個 reader
- Agora 讀取端：登記簿各列稱 Agora coordinator 為 `70b5f70f`，「Domains and owners」表沒有 Agora 一列；開單前要確認 owner

### 修改與核對檔案

- `services/control-plane/bff/agora/interaction/provider.py`（`:779`）
- `services/control-plane/bff/agora/performance/service.py`（`:876-877`）
- `services/control-plane/bff/agora/trading_room/paper_book_readback.py`（`:1466`）
- `services/telemetry/runtime_summary.py::_book_view`（唯讀對照：summary 的 `ledger_book.account_facts`）
- `services/control-plane/bff/management_read_models/trading_performance.py::_extract_fill_ledger_realized_pnl`（唯讀對照：Management 端已採用的讀法，`:571-583`）
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

本項的範圍是三個 Agora reader。它們讀 summary 最上層的 `realized_pnl`（行號見上）；`runtime_summary.py` 只在每檔成本與持倉列內寫 `realized_pnl`，沒有寫 summary 最上層的程式，登記簿同列也記為沒有服務寫入。Management 端已改讀 runtime ledger 發布的帳本淨額（`positions_source == "ledger_book"` 時取 `realized_pnl` 減 `total_costs`）。

`trading_performance.py:589` 的 `_cost_by_symbol` 與 `pool_risk_snapshot.py:708` 的 `_positions_by_symbol` 是全樹僅有的兩個非測試的重算內部鍵讀取點。它們隨重算一起退場，屬 L04（step 3b-2），不在本項。

### 已完成與仍缺內容

Step 1、2、3a 已 accepted：Management 的持倉與帳戶 realized PnL 讀帳本。`paper-ledger-published-positions` 在 12/14 與 12/15 的 state artifact 都通過（四個帳戶，三個空倉、一個有 1 列持倉）。Agora 三個 reader 沒有任務。

### 保留的正式流程

PaperRuntime 持久帳本 → 發布 account_facts/position_facts → telemetry 保存版本化 projection → Management/Agora/risk 讀同一事實及 unavailable/refusal；UI 與 risk 不重新算成交帳本。

### 執行步驟

1. 列出三個 Agora reader 使用的現金、淨 realized PnL、幣別、成交數欄位，對到 `ledger_book.account_facts` 的對應鍵。
2. 三個 reader 改讀同一個 ledger-backed read model，沿用 Management 端 `_extract_fill_ledger_realized_pnl` 的規則；不新增第二份帳本 store，不在各頁自行計算 PnL。
3. 帳本拒絕或缺失時回傳可解釋的 unavailable，不回 0。
4. 擴充 `paper-ledger-published-positions`，加入 Agora 讀回與帳本的對照。

### 真正的前置條件

- 無程式前置；`ledger_book` 已由 step 1–3a 在 hosted 提供。
- hosted 驗收用現有四個帳戶即可，不需要新的自然成交。

### 驗收條件

1. 同一帳戶、同一帳本 revision 下，Agora 三個讀取點的淨 realized PnL 與 `ledger_book.account_facts` 一致；擴充後的 `paper-ledger-published-positions` 在 hosted exit 0，差異清單為空。
2. 無帳本、帳本 refused、缺欄位時回明確 unavailable，不回 0 當成功。
3. 全樹搜尋沒有 Agora 程式讀 summary 最上層的 `realized_pnl`。

### 遷移與刪除條件

- 移除三處對 summary 最上層 `realized_pnl` 的讀取
- `runtime_summary` 的重算本體與兩個 fallback 讀取點待 L04，不在此提前刪除

### 資源與寫入上限

- **cadence**：新增排程 0；沿用現有 ledger facts 發布
- **size／count／growth per day**：不新增 writer 或持久 store，為 0
- **cap**：沿用現有 read-model payload 上限；同一 request 的同帳戶讀取共用，不新增逐持倉 RPC
- **cleanup**：無新增資料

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

**處置：**既有任務續作：PAPER-LEDGER-PUBLISHED-FACTS-RULES-20261215（2026-12-15 08:37Z 由 `67fbd7af` 開單；#8955 於 12:20Z merged，`cb1fb5c4e3`）。剩下部署後的 hosted probe；驗收以該任務為準，本節只保留缺口的依據

**登記簿：**RC4 WP4.4「the paper book is calculated twice」列；#8944 把這個殘項歸入 step 3b-2，兩張任務由 #8956 登記

### 既有任務與負責範圍

- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213（已封存 done；結案紀錄把本缺陷列為留給 WP4.4 協調者的殘留）
- RC4 WP4.4，協調者 `67fbd7af`

### 修改與核對檔案

- `services/telemetry/runtime_summary.py::_store_ledger_book`（`:396-436`）`/_book_supersedes`（`:1355-1364`）`/_book_view`（`:1296-1342`）
- `services/telemetry/test_runtime_summary_ledger_book.py`
- `services/telemetry/test_runtime_summary_facts_without_recompute.py`
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

`_store_ledger_book` 對同一帳戶只拒絕較低的 revision（`:427`）。同 revision 的事件會整個取代已存帳本（`:429-436`）：`event_time` 換成進來的那一筆，可能較舊；`refusal` 設回 `None`。所以「R=10 帳本 → 較新的 refusal → 再來一筆 R=10 帳本事件」之後，較新的 refusal 會消失。`_book_view`（`:1308`）只在 `refusal.at` 晚於帳本 `event_time` 時顯示 refusal。

觸發條件：ingest 以 `event_id` 去重（`services/telemetry/ingest_svc.py:875-925`，`ON CONFLICT DO NOTHING`），完全相同的事件重送到不了這個函式。要有另一筆 `event_id` 不同、revision 相同的事件，或 `rebuild_runtime_summaries_from_db`（`services/telemetry/heartbeat_retention.py:4239`）重放才會發生；重放的排序尚未核對。

### 已完成與仍缺內容

以下是 #8955 合併前的判定，保留作為依據；程式修正已由 #8955 merged，尚缺 `acceptance/probes/paper-ledger-published-positions` 在部署後的 hosted dev 通過。較舊事實的防護只存在於 binding 切換等待路徑（`:3310-3313`），對應測試在 `test_runtime_summary_facts_without_recompute.py:725`。沒有 hosted 已發生錯帳的紀錄。

### 保留的正式流程

同一 paper account 的 ledger revision＋可信 event ordering 決定 projection 接受/忽略/拒絕；保留最新有效帳本與最新有因果意義的 refusal。

### 執行步驟

1. 在現有 owner 規則內定義 lower/same/higher book revision、重放、同 revision 不同 payload、`ledger_revision=null` 的 refusal 與成功 book event 的優先序。整數 revision 會被 `_facts_kind`（`:143-153`）判為 book，不能用 R=10 的 refusal 造測例。
2. 以既有 event_time、事件身分與帳戶 lineage 實作單一比較入口；不以到達順序決定新舊。
3. 相同的已接受事件保持冪等；舊的成功事件不能清除較新的 refusal；新的成功事實能否清除 refusal 要有可驗證的排序。
4. 補 readback reason 與原始事件引用，讓 consumer 能區分資料缺失與被舊事件覆寫。

### 真正的前置條件

- 無。全部以單元測試完成，不需要 hosted 自然事件。
- 先於 L04：TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215 以本任務為前置，避免兩個任務同時改 `_store_ledger_book`。

### 驗收條件

1. 先保存 R=10 book，再收到 `ledger_revision=null` 的較新 refusal，最後重放 R=10 舊成功 book；最後仍保留較新 refusal。
2. R=9 遲到不覆寫 R=10；R=11 正式後繼 book 依 owner 規則恢復；同一 event 重試不改結果。
3. 跨帳戶／未知 binding lineage 不互相覆寫；重啟重放仍得到相同 projection。
4. 同一 account lineage 跨 summary／跨 binding 的舊 book 與新 refusal 排序，同時覆蓋 `_store_ledger_book` 與 `_book_supersedes` 讀回路徑。

### 遷移與刪除條件

- 收斂為一個排序判定入口，刪除不再使用的到達順序覆寫分支；不要另外建立 shadow ledger

### 資源與寫入上限

- **cadence**：現有事件流；新增 job 0
- **size／count／growth per day**：每個 summary 一份 `ledger_book`，不新增 writer
- **cap**：沿用一帳戶一個最新 projection；不保存無限事件副本
- **cleanup**：不新增 retention writer；若新增 bounded metadata，隨該 projection 更新

### 固定版本來源

- [services/telemetry/runtime_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/runtime_summary.py)

### 範圍界線

- 不重播 hosted 寫入作為本地測試
- 不將來源 timestamp 當作未驗證的新授權身分

<a id="l04"></a>

## L04｜完成 WP4.4 step 3b-2：刪除 telemetry 的第二套帳本重算

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**既有任務續作：TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215（2026-12-15 08:37Z 由 `67fbd7af` 開單，帳本 owner `77b586b6` 看過；todo）。其中 BFF 績效讀取的部分由 TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215-DEV（#8958，review_approved）先做。驗收以原任務 TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215 為準，本節只保留盤點依據

**登記簿：**RC4 WP4.4「the paper book is calculated twice」列的 step 3b-2（兩張任務由 #8956 登記；該列在 3b-2 accepted 時關閉）

### 既有任務與負責範圍

- RC4 WP4.4 step 3b-2，協調者 `67fbd7af`；ledger owner `77b586b6`
- PAPER-LEDGER-PUBLISH-POSITIONS-20261210（step 1）、PAPER-SUMMARY-POSITIONS-FROM-LEDGER-20261211（step 2）、PAPER-PERF-REALIZED-FROM-LEDGER-20261212（step 3a）：皆已封存 done，hosted accepted
- PAPER-RUNTIME-PRE-EX-MARK-ADJUST-20261212（step 3b-0；已封存 done；#8857 hosted accepted 2026-12-15）
- PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213（step 3b-1；已封存 done；#8876 hosted accepted 2026-12-15）

### 修改與核對檔案

- `services/telemetry/runtime_summary.py`：
  - `_recompute_book_with_corporate_actions`（`:999`；呼叫點 `:3127`、`:3233`、`:3281`）
  - `_apply_single_corporate_action_to_book`（`:897`；呼叫點 `:1072`、`:1225`）
  - `_fold_symbol_cost`（`:779`；呼叫點 `:1203`、`:3081`、`:3093`、`:4155`）
  - `backfill_open_position_costs`（`:3995`）
  - telemetry 自己的除權前 mark 調整（`:986-994`、`:3237`、`:3603`）
  - `_PAPER_ACCOUNT_BOOK_KEYS`（`:444-455`）
  - `_rebuild_positions`（`:1367`）：只移除重算分支。它同時是 ledger book 的投影路徑（`:1389`；呼叫點 `:3631`、`:4215`、`:4332`、`:4351`），不能整個刪。
- `backfill_open_position_costs` 的三個呼叫點：`services/telemetry/main.py:651`、`services/telemetry/ingest_svc.py:1928`、`services/telemetry/heartbeat_retention.py:4354`
- `services/telemetry/ingest_svc.py::CanonicalFillHistoryReader`（`:1382`；使用處 `main.py:652`、`:692`、`heartbeat_retention.py:47`、`:4355`）
- `services/telemetry/heartbeat_retention.py:23`：14 天 keep-set 保留「CanonicalFillHistoryReader 需要的列」；reader 的用途改變時一起核對（L11）
- `services/telemetry/pool_risk_snapshot.py:708`（讀 `_positions_by_symbol`）
- `services/control-plane/bff/management_read_models/trading_performance.py:589`（讀 `_cost_by_symbol`）
- `docs/operations/storage-manifest.json`
- `acceptance/probes/paper-ledger-published-positions`

### 缺口與影響

重算仍在運作：成交、企業行為、期貨結算與啟動都會呼叫它。全樹只剩兩個非測試的讀取點依賴重算的內部鍵：`trading_performance.py:589`（只在 `positions_source` 缺少或為 `recompute` 時）與 `pool_risk_snapshot.py:708`（判斷空倉的最後一個 fallback）。登記簿把這兩處的遷移放在本步驟內：它們改讀帳本後才能刪重算。另有 11 個測試檔引用重算 helper 或內部鍵，`runtime_summary.py` 內 `_paper_account_recovery*` 有 19 處引用。

step 3b-0 的結案紀錄要求：在 hosted 出現任何股數型企業行為之前，3b-1／3b-2 必須處理 `runtime_summary.py` 的重複調整（runtime 與 telemetry 各調一次）。`67fbd7af` 於 2026-12-15 在本地重現：0050 的 1 拆 4 在除權日第一筆報價前顯示 47,157，應約 188,640；hosted 未發生。修正在 PAPER-LEDGER-PUBLISHED-FACTS-RULES-20261215，由 #8957 登記。

### 已完成與仍缺內容

Step 1、2、3a、3b-0、3b-1 都已 hosted accepted。3b-1 不刪任何程式，telemetry 的 mark 調整保留。3b-2 分成兩張任務：先 PAPER-LEDGER-PUBLISHED-FACTS-RULES-20261215，再 TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215。#8876 的兩個殘項歸 3b-2：L03 的排序缺陷，以及 null-lineage 帳本之後接上的歷史在 `compare_account` 出現 `summary_lineage` 不一致。

### 保留的正式流程

持久 runtime ledger 是唯一資產帳本；telemetry 保留事件、路由、身份、標記及 read projection，帳本缺失時明確 unavailable。

### 執行步驟

1. 產生刪除清單：函式、`_book_fill_log`／`_corporate_action_log`／`_futures_settlement_log` 等重算專用狀態、三個 startup backfill 呼叫點、11 個測試檔與其餘 caller。
2. 先遷移兩個 fallback 讀取點：有帳本讀帳本；帳本拒絕或缺失時回可解釋的 unavailable，不產生假 0 或假空倉。
3. 移除重算、三個 startup 呼叫點、相應舊狀態與 telemetry 的 mark 調整；`_rebuild_positions` 只留帳本投影；沒有帳本的 summary 回明確 unavailable。
4. 核對 `CanonicalFillHistoryReader` 與 `_paper_account_recovery*` 是否還有其他正式用途；仍有用途的保留，並確認 retention keep-set 的保留理由仍成立。
5. 保留交易事件、episode、correlation、valuation、風險等仍有正式 consumer 的功能；不以檔案很大為由整檔刪除。
6. 只覆蓋舊重算的測試改成帳本／重放／refusal 測試，保留已驗證的金融與資料語意案例。
7. 在同一組帳戶上比較刪除前後讀回，取得 hosted probe，再更新登記簿的 step 3b-2 狀態。

### 真正的前置條件

- 3b-0 與 3b-1 已 hosted accepted（#8944）。
- PAPER-LEDGER-PUBLISHED-FACTS-RULES-20261215（L03；#8955 已 merged）。
- BFF-STRATEGY-PAPER-RESULTS-20261215 與 TELEMETRY-POOL-EQUITY-HISTORY-READ-20261215：同樣修改 `services/telemetry/main.py`，是同檔整合順序。
- L02 的 Agora reader 不是刪除的前置：那三處不讀重算內部鍵。
- 驗收 3 的樣本要等自然樣本前提成立。

### 驗收條件

1. 全樹沒有 production caller 指向退場的重算 helper 與 startup backfill，包含 `ingest_svc.py` 與 `heartbeat_retention.py` 的呼叫點。
2. 現有四個帳戶刪除前後的現金、持倉、淨 PnL、成本、margin、幣別、成交數、lineage 不變（`paper-ledger-published-positions` hosted exit 0）。這一條用現有帳戶即可判定。
3. 帶持倉的自然 binding 更換前後同樣不變。這需要自然樣本前提成立，且更換當時有持倉；12/14 的兩次自然更換都是空倉。樣本出現前記 pending，不以空倉樣本代替。
4. 缺帳本、來源拒絕、重啟、重複或遲到事件都維持 typed unavailable 或冪等正確值，沒有重算 fallback。
5. 企業行為數量與期貨結算的帳本事實能重放；沒有自然樣本的記 pending，不偽造 accepted。

### 遷移與刪除條件

- 刪除第二套帳本計算與其專用狀態／啟動呼叫／不再使用的 imports
- 保留 persisted runtime ledger、事件追跡、member virtual attribution（不同責任，並非同一現金帳本）

### 資源與寫入上限

- **cadence**：新 job 0；移除 startup 重算
- **size／count／growth per day**：不新增 writer；移除重算專用狀態後 summary 的大小差異與啟動 CPU 差異，開單前必須量測後填入
- **cap**：現有 ledger projection 上限；清理舊狀態時分頁有界，不掃全庫重算
- **cleanup**：在既有 writer／reclaim 流程移除已退場欄位並更新 storage manifest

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

**處置：**不開新單：原卡 PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202 記明不要另開同目標的卡；剩下的「帶持倉的 binding 更換」要在 hosted 證明，但只等自然發生時收證（operator 2026-12-15 決定），不為此製造交易、持倉或池發布

**登記簿：**RC2 binding-replacement 列「the paper account resets at every pool publish」（persona-loop owner `77b586b6`）；同秒成交的重放順序殘項在其後一列（#8945）；審查不收斂記在 RC4 WP4.5

### 既有任務與負責範圍

- PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202（live，blocked，等 Human/Ops）
- PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202-DEV（已封存 done；#8916 於 2026-12-15 02:45Z merged，`bd2f7a3a50`）

### 已完成與仍缺內容

原卡已記錄：probe 在 Root 49350987850 通過 `ledger_invariants` 範圍；12/14 有兩次自然 forward 更換（10:02:40Z、10:03:25Z），更換當時都是空倉；尚未證明的是繼任 binding 在 `retired_at` 帶著非空倉的 cash 與 holdings。

收證前要知道的事：

- 合併後的 probe 連續性模式需要 `--verify-replacement --before-snapshot … --before-state-root … --after-snapshot … --after-state-root …`，沒有輸入時 exit 77。repo 內沒有 workflow 或 script 產生 before snapshot；要證帶持倉的更換，得先有人在更換前取到 before。
- `services/execution/lean_runtime/paper_runtime.py:7632` 以（`created_at`，`event_id`）排序重放成交。`created_at` 截到秒（`:808`、`:1046`），`event_id` 是隨機 uuid4（`:1047`）。同一秒內兩筆成交的 id 順序與入帳順序相反時，`ledger_fill_count` 檢查（`:7469`、`:7778`）會以 `paper_account_committed_fill_sequence_gap` 拒絕接手。#8916 的 evidence 以離線 fixture 重現，沒有 hosted 實例；已由 #8945 登記在 RC2 binding-replacement 列的下一列，還沒有任務。
- 帶持倉的更換樣本要等自然樣本前提成立（三位 Persona 能完成一天並留有持倉，見 [05](05_EXECUTION_ORDER_AND_ACCEPTANCE.md)）。

### 收證方式

等待自然發生不會自己留下證據：更換前的快照錯過就補不回來，目前也沒有程式會產生它。由 persona-loop owner `77b586b6` 以唯讀方式收：

1. 每個交易日 10:23Z 的檢查看三個交易帳戶是否有持倉。全部空倉就不用取樣。
2. 有持倉時，在下一個交易日的日循環（10:00Z）開始前取 before：runtime-manager 完整 binding 目錄、telemetry 完整歷史（兩者組成 `--before-snapshot`）、`paper-performance` 目錄的唯讀副本，以及 BFF 的 trading-pulse、portfolio-book、portfolio-book/holdings 讀回。
3. 當天沒有更換 binding，就丟棄這份 before，下一個符合條件的交易日重取。
4. 有更換時，取同一組 after，以 `--verify-replacement` 執行 probe。probe 只有在 before 與 after 之間三個交易帳戶都換過 binding 時才可能 exit 0；沒換的帳戶回 `replacement_not_observed`。只更換部分帳戶時，用 `--runtime-id` 指定有換的帳戶，該帳戶的列可以是 `passed`，但整體仍是 exit 77（`incomplete_designated_runtime_sample`）。

### 驗收條件

- 至少一個帳戶在 `retired_at` 的持倉非空，而且繼任 binding 的 cash、holdings、累計成交數、已實現損益與成本和更換前相符。
- probe 不要求持倉非空，空倉更換也可以通過；要另外確認該帳戶輸出的 `retired_holdings` 不是空的。空倉更換、離線 fixture 或 `ledger_invariants` 通過都不能代替這一條。
- 一個帳戶就夠：該帳戶的列是 `passed` 且 `retired_holdings` 非空，即證明這一條（`77b586b6` 於 2026-12-15 依原卡 acceptance 判定；原卡沒有要求三個帳戶同時更換）。整體仍是 exit 77 時要照實寫，不能寫成 probe 通過；不為此修改 probe。
- 三個帳戶的帳本恆等檢查（`ledger_invariants`）要在同一次收證中通過。
- 在取得這組證據前，原卡保持未 accepted；等待期間不擋其他項目。

### 資源與寫入上限

- **cadence**：只有帳戶帶持倉的交易日取一次 before；有更換時再取一次 after。新增排程 0
- **size／count**：每次一組快照、一份狀態目錄副本與三個 BFF 讀回；probe 每個輸入最多 32 MiB（`MAX_INPUT_BYTES`）
- **growth per day**：hosted 0，全部是唯讀。開發主機上只保留最新一份 before
- **cap／cleanup**：沒有更換的 before 在下次取樣時丟棄；有更換的那一組隨收據保存

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8916](https://github.com/ajoe734/pantheon/pull/8916)
- [acceptance/probes/paper-ledger-carry-across-bindings](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/paper-ledger-carry-across-bindings)

<a id="l06"></a>

## L06｜完成 Paper 研究歷史門檻、實際 submission 與風險旅程驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**不開新單：原卡 PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121 記明目前沒有可獨立派工的工程缺口，等自然樣本後由 Human/Ops 重收；submission 部分由 PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130 等自然訊號

**登記簿：**RC2 WP2.1「paper risk journey, 2026-12-14」列；兩根收盤的殘項在 RC2 WP2.1「same paper-risk history requirement」列（#8945）；at-target 拒絕在 RC6 WP6.1／WP6.3「Trade journey anomalies carry no reason」列

### 既有任務與負責範圍

- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121（live，blocked）
- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121-DEV（已封存 done；#8917 merged）
- PAPER-RISK-JOURNEY-HOSTED-PROOF-20261121-DEV-2（已封存 done；#8920 merged）
- PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130（live，blocked）
- PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130-DEV（已封存 done；#8924 於 2026-12-15 01:35Z merged，`7d28c554c7`）

### 已完成與仍缺內容

原卡已記錄：Root 49350987850 已含 #8917、#8920；`paper-producer-functional` 與 `paper-risk-facts-available` 通過；`paper-risk-journey` exit 77，沒有新的自然風險旅程樣本。submission 原卡等第一個「已達目標部位又收到同向訊號」的自然樣本；12/13 20:52Z 換版後 `already_at_target` 與 `single_name_limit` 都是 0 筆。收到 collector 輸出後以 `python3 -m acceptance.paper_submission_at_target < collector.json` 判定（0 通過、77 無樣本、1 失敗）。

原卡與登記簿沒有記的，只在兩張 -DEV 的結案紀錄：

- `services/control-plane/bff/personas/trader_paper_book.py:1322`（`_binding_has_executable_projection`）：`minimum_closes < 2` 的 binding 一律判為沒有可執行的 projection，只需一根收盤的策略過不了 trader paper book 這個入口。
- `services/paper_fleet_reconciler/paper_fleet_reconciler.py:2194`（`_check_market_admission`）：`minimum_closes` 取 binding 內存的 policy，缺值時用 2。結案紀錄指出這裡沒有對照 Registry 的策略需求；實際影響尚未重現。

這兩處沒有任務。自然風險旅程與 at-target 樣本都要等自然樣本前提成立。

### 驗收條件

1. `acceptance/probes/paper-risk-journey` 在 hosted exit 0，樣本是部署後自然產生的風險旅程。exit 77 是沒有新樣本，不是通過。
2. 第一個「已達目標部位又收到同向訊號」的自然樣本，以 `acceptance.paper_submission_at_target` 判定 exit 0。
3. 上面兩處 `minimum_closes` 殘項：由登記簿「same paper-risk history requirement」列的 owner 重現並決定處置；沒有決定前不當作已解決。
4. 不為取得樣本而製造訊號、成交或放寬風險門檻。

### 資源與寫入上限

- **cadence**：沿既有 state probes，加上有自然樣本時由 Human/Ops 重收一次；新增排程 0
- **size／count**：`paper-risk-journey` 最多 72 requests、240 秒，只做 GET；at-target 判定器最多 20,000 列，不連網也不讀儲存
- **growth per day**：0；本項沒有新的 hosted writer
- **cap／cleanup**：結果在既有的 state artifact，沿用 30 天保留

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8917](https://github.com/ajoe734/pantheon/pull/8917)
- [https://github.com/ajoe734/pantheon/pull/8920](https://github.com/ajoe734/pantheon/pull/8920)
- [https://github.com/ajoe734/pantheon/pull/8924](https://github.com/ajoe734/pantheon/pull/8924)

<a id="l07"></a>

## L07｜完成 retirement／operator pause 的正式版本回放與自然驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**既有任務續作：PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130（blocked）、PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203（blocked）；兩張 -DEV 的修正 #8929、#8939 已 merged，hosted 重驗留在原卡

**登記簿：**RC2 binding-replacement 列「Every pool reweight is refused with `virtual_book_high_water_history_missing`」（兩張原卡的實例記在該列）

### 既有任務與負責範圍

- PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130（live，blocked，等 Human/Ops）
- PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130-DEV-3（#8929 於 2026-12-15 08:45Z merged）
- PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203（live，blocked，等 Human/Ops）
- PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203-DEV-4（已封存 done；#8932 於 2026-12-15 merged，`5ce9db8c8c`）
- PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203-DEV-5（#8939 於 2026-12-15 09:00Z merged）

### 修改與核對檔案

程式修改由上列 DEV 卡的 PR 進行，本項不另改。

- `services/execution/lean_runtime/paper_signal_producer.py::retirement_acceptance_report`
- `services/trade_journey/hosted_lifecycle_probe.py::AsyncpgTelemetrySource.snapshot_signals`
- `acceptance/probes/paper-parked-operator-pause`
- `services/execution/lean_runtime/test_parked_pause_history_probe.py`
- `services/execution/lean_runtime/test_retirement_release_history.py`

### 缺口與影響

#8921（`530b515900`）與 #8923（`3c3b4ba5b0`）已 merged。含這兩個修正的 `3c3b4ba5b0` 已在 hosted 重驗，兩條都沒有通過：

- parked pause：唯一失敗的是 `probe:paper-parked-operator-pause`。12 筆決策中 7 筆 `invalid_outcome_evidence`；原因是 probe 的 `_outcome_times` 遇到 R2 之前寫入、沒有 `released_at` 的 marker 時丟 `KeyError`。修正在 DEV-3（#8929）：沒有年代證據時回 waiting（exit 77），有退休界線才列 legacy。
- retirement：`retirement-acceptance` 第一次執行 exit 1。歷史查詢 18.28 秒，貼近 20 秒上限；7 個退休 binding、38 筆決策，29 筆失敗（`release_lineage` 25、`runtime_outcome` 4），13 筆 waiting。查詢由 DEV-4（#8932）改成單一 statement；`release_lineage` 的逐筆原因代碼由 DEV-5（#8939）補上。

### 已完成與仍缺內容

#8929、#8939 已 merged。仍缺：含這兩個修正的版本部署後，由兩張原卡在 hosted 重驗。原卡還留著兩個待判定的問題：`hold_signal` 的 release 算不算 AC1 的合法 no-trade；25 筆 `release_lineage` 與 4 筆 `runtime_outcome` 的逐筆歸因。parked 原卡 AC9 需要的自然更換已在 12/14 發生。

### 保留的正式流程

原 producer 保存 release/retirement facts → 一次 scoped history reader → 單一 legacy boundary predicate → 原 acceptance probe 記錄結果。

### 執行步驟

1. 修正都已 merged；本項不另開修正。
2. 部署含 #8932、#8929、#8939 的版本後，由原卡執行 `ACCEPTANCE_RETIREMENTS_SINCE=2026-12-02T10:00:00Z python -m services.execution.lean_runtime.paper_signal_producer retirement-acceptance` 與 `probe:paper-parked-operator-pause`。
3. 依 DEV-5 的原因代碼把 25 筆 `release_lineage` 逐筆歸因；`hold_signal` 是否合法 no-trade 由原卡 owner 判定後記回原卡。
4. 結果分 merged、deployed、hosted accepted 回填原卡。

### 真正的前置條件

- hosted 版本含 #8932、#8929、#8939。
- 重驗讀的是已存在的退休與 parked 歷史，不需要新的自然事件。

### 驗收條件

1. `probe:paper-parked-operator-pause` 在 hosted 不再出現 `invalid_outcome_evidence`；7 筆舊 marker 各自列為 legacy 或 waiting 並有理由。
2. `retirement-acceptance` 在 20 秒上限內完成；29 筆失敗逐筆有原因代碼，並判定為真正違規或合法 no-trade。
3. 原 12/2 反例與 11/18 expiry 在 12/8 market pause 之後仍判對；缺完整 supersession 證據仍失敗。
4. 本機 replay、merged、deployed、hosted accepted 分層回填，不混用。

### 遷移與刪除條件

- 維持已刪除的 read-from-zero retirement path，不恢復
- legacy predicate 只保留一個；歷史 release 證據需保留以判真正舊資料

### 資源與寫入上限

- **cadence**：既有 read-only state probe；新 job 0
- **size／count／growth per day**：不新增 writer，為 0
- **cap**：歷史查詢 20 秒；一次全取上限 2000 IDs／2000 列／32 MiB（#8932 審查紀錄）
- **cleanup**：沿用原 telemetry／evidence retention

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

**處置：**既有任務續作：MEMORY-WRITEBACK-WIRING-20261112（blocked）

**登記簿：**RC2 principal-issuance 列「missing dedicated writer tokens for non-persona Memory feedback writers」（本卡驗收時發現；該列狀態仍是 open，所列任務 DEV-MEMORY-WRITEBACK-PRINCIPALS-20261209 已封存 done）

### 既有任務與負責範圍

- MEMORY-WRITEBACK-WIRING-20261112（live，blocked，等 Human/Ops）
- memory 的 hosted 驗收屬 Remediation mechanisms 領域 `f4c32790`

### 修改與核對檔案

- `acceptance/memory_writeback_readback.py`
- `acceptance/test_memory_writeback_readback.py`
- `services/persona/learning_feedback_bridge.py`
- `services/memory/MEMORY_LAYER_DESIGN_NOTE.md`

### 缺口與影響

#8905（`79a427dad1`，collector-batch verifier）與 #8907（`7cef68fc7c`，一組歷史 postmortem 歸屬修復）已 merged。原卡的 AC1 到 AC6 全部未關：AC1 三身分隔離讀回、AC2 bridge worker 與 postmortem 冪等寫入、AC3 research findings、AC4 writer 白名單、AC5 失敗留在佇列重試、AC6 整合測試。本項只涵蓋 AC1；AC2–AC6 仍在原卡。

### 已完成與仍缺內容

原卡現況：retrieve 只觀察到 5 次 200，沒有跨 Persona 的 403 樣本；#8905 的離線檢查 exit 77（無觀測）；等第一筆全新的自然 postmortem。原卡禁止為了補樣本重送 GET：`GET /api/memory/retrieve` 會 `mark_reused`（`services/memory/main.py:1716`、`:1720`）。

### 保留的正式流程

自然事件經既有 writeback owner → 持久 Memory → 原 trusted collector 以三個已驗證 caller 取得觀察 → stdin verifier → 僅保存 aggregate verdict。

### 執行步驟

1. 取得同一 batch_id、served SHA、自然 source_event_id 清單；三個觀察各含經身份系統確認的 tenant/actor/role/session/persona。
2. operator 讀自己的 persona，committee 只能讀 shared 範圍，另一 persona/session 的反例要能證明拒絕或不洩漏。
3. 將原始 Memory response 的必要結構交給既有 verifier；不以 query params 自證 caller 身份。
4. 只持久保存 aggregate verdict 與事件/版本引用，不發布私有內容、headers 或 credentials。
5. 收集由原 owner 控制；不在本地 verifier 重發請求，不加週期性 replay。

### 真正的前置條件

- 原 Memory collector 具備合法的三身分 context。
- 要有一筆新的自然 postmortem。它由哪類事件產生、何時會有，尚未查證，由原卡 owner 判定；P3 工具學習不是 AC1 讀回的前置。

### 驗收條件

1. 自己的自然 Memory 可讀；committee 只能看 `persona_and_committee`，不含 `persona_private`；cross_persona 無私有命中。
2. missing identity/version/batch 依既有 verifier 判 pending 或 failed；跨 tenant、偽裝 caller、version mismatch、重複 entry 都不能通過。
3. #8907 修復 pair 兩次 retry 的冪等結果保留；不重開已修的歷史 pair。

### 遷移與刪除條件

- 不新增第二套 Memory 讀回 probe 或新記憶 store
- 只退場 collector 中無 caller／重複私有 payload 留存的轉換層，需逐項證明

### 資源與寫入上限

- **cadence**：一次受控 collector batch；新增 schedule 0
- **size**：輸入上限 2 MiB（`acceptance/memory_writeback_readback.py:25`），每個觀察 hits ≤ 100（`:95`）
- **count／growth per day**：不新增 writer；每次 retrieve 會更新 reuse 計數，屬既有副作用
- **cap**：同上兩個上限
- **cleanup**：只保留 aggregate verdict；敏感 batch 不進 repo 或 artifact

### 固定版本來源

- [acceptance/memory_writeback_readback.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/memory_writeback_readback.py)
- [https://github.com/ajoe734/pantheon/pull/8905](https://github.com/ajoe734/pantheon/pull/8905)
- [https://github.com/ajoe734/pantheon/pull/8907](https://github.com/ajoe734/pantheon/pull/8907)

### 範圍界線

- 不把一般 Memory 通過當 P3 工具經驗已接通
- 不再次修改已修復的歷史 pair

<a id="l09"></a>

## L09｜收斂市場更新的租約續跑與來源完整度判讀

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**需要新任務

**登記簿：**RC1「A Taiwan refresh can take the shared lease between a Root's Deploy and Admit jobs」列（no task yet）；排程遲到在 RC1「Scheduled workflows start hours late or not at all」列

### 既有任務與負責範圍

- 資料完整度與來源：Market data／source storage 領域 `cb4f6795`
- 租約與 hosted 操作：Release／hosted operations 領域 `4d1476a3`
- TW-REFRESH-BROKER-WINDOW-DEV-HOST-DISPATCH-20261208、TW-REFRESH-BROKER-WINDOW-ROOT-LEASE-GAP-20261208（皆已封存 done）：兩個 broker 窗口的主機 timer 與租約等待
- refresh 入口搬出 deploy script 是 RC1 WP1.6 step 8，見 L12

### 修改與核對檔案

- `.github/workflows/dev-tw-market-refresh.yml`（`:88` 預設 `wait_seconds=0`；只有 broker 窗口由 `--broker-lease-window` 給等待秒數，`:91`）
- `.github/workflows/dev-finmind-broker-backfill.yml`
- `scripts/tw_refresh_outcome_summary.py`
- `scripts/deploy_nonprod_vm.sh`
- `scripts/run_with_dev_environment_lease.sh`
- `deploy/dev-host/README.md`
- `deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer`
- `deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service`
- 開發主機上的 `pantheon-tw-refresh-dispatch.timer`：不在 repo 內，只在 `deploy/dev-host/README.md:13-19` 描述

### 缺口與影響

1. 非 broker 窗口的 refresh 不等租約。租約被 Root 持有時立刻 exit 75，job 顯示 failure 而不是 `not_run`，該時段也不補跑。實例：run 49237167731 停在「Acquire shared dev environment lease」；登記簿所記 12/11 10:50Z 的 run 48767414551 exit 75，當天唯一的 KBar 1m 時段因此沒抓到。
2. 最新一次 run 49428828804（12/15 00:25Z）失敗在 `tw-official-tpex-industry-classification`：`source-ingest-scheduler exited with code 1`。日線已更新，其他來源 `already_fresh`，KBar `not_yet_published`，steady restore healthy。原因未查，沒有任務。
3. 實際派發來源有三組，判讀 run 時要分開：
   - GitHub `schedule`：`0 7`、`0 8`、`30 10`、`30 12 * * 1-5`（`dev-tw-market-refresh.yml:5-9`）。近幾日實際到達晚 15–20 小時。
   - 開發主機 `pantheon-tw-refresh-dispatch.timer`：Mon–Fri 06:40Z、07:40Z、10:50Z，Mon–Sat 台北 07:30 與 08:25（23:30Z、00:25Z），`Persistent=true`。準時執行的是這一組。
   - `pantheon-tw-broker-window-dispatch.timer`：Mon–Fri 11:30Z、13:30Z，`Persistent=false`，帶 `broker_window=true`。
4. 只有 `dev-tw-market-refresh.yml` 與 `dev-finmind-broker-backfill.yml` 呼叫 `deploy_nonprod_vm.sh --refresh-only`；兩者共用 lease 與 controller，不能直接刪其中一個入口。

### 已完成與仍缺內容

兩個 broker 窗口的主機派發與租約等待已交付。非 broker 時段的租約衝突在登記簿是 no task yet，並註明修法不能讓當天唯一的 KBar 時段無重試地消失。

### 保留的正式流程

原 workflow 選來源／窗口 → 共用 dev environment lease → 同一 source owner／refresh runner → per-source coverage／freshness／outcome → steady restore → 原 artifact／summary。broker 窗口帶 `broker_window=true` 進同一個 workflow，不是 manual backfill 或第二個 connector。

### 執行步驟

1. 讀最新完成的 run 與 artifact，逐來源記錄 session／as_of、target／observed／missing、deadline、freshness 與 not_run 原因。先查 run 49428828804 的 tpex 產業分類失敗原因；屬程式缺口就在原來源 owner 修。
2. outcome summary 把「租約未取得」「來源尚未發布」「已新鮮」「部分完成」「真正失敗」分開；exit 75 與 skipped 不算已更新，也不與來源失敗混為同一種 failure。
3. 非 broker 時段租約衝突的處理（有界等待，或由下一時段補跑）在原入口實作，保留 holder／run identity 與 TTL，不繞過互斥。
4. broker partial 依既有 receipt 補缺，不重抓已完成分片；manual backfill 與 scheduled profile 用同一 connector／receipt 規則。
5. 由 owner 把主機 timer 的實際安裝狀態與上列三組派發對照一次，結果記回登記簿對應列。

### 真正的前置條件

- 無程式前置，可獨立進行。
- 獨立 refresh 入口與 `--refresh-only` 退場的驗收歸 L12 step 8，因為它是 WP1.6 八個串行步驟的最後一步，本項的 P0 不綁在它上面。

### 驗收條件

1. 租約被 Root 持有時，refresh 沒有寫入，outcome 是 `not_run`（附 holder 與 run id）而不是來源失敗；租約釋放後，同一時段在等待上限內補跑或由下一時段接續，沒有雙 writer 或重複 receipt。以 fixture 驗證；hosted 上要等一次 Root 與 refresh 時段重疊的真實 run，出現前記 pending。
2. TW daily、1m、broker、月營收、財報、估值、產業分類各自的 session 與 coverage 可核對；未到發布時間不判 late。
3. 過 deadline 仍 partial 時明確標 failed 或 pending，並列出 missing 集合；不因 workflow 或 connector 某一步 success 就宣告 fresh。
4. 兩個 broker 窗口帶 `broker_window=true`，只進同一 lease 與 connector；錯過的 timer 不補發；等待受 admission 與 quiet cutoff 限制，第二窗口由 durable cursor 續跑。逐一對照 repo 設定與實際 run；repo 內有檔不等於 hosted 已驗收。

### 遷移與刪除條件

- `--refresh-only` 實作與舊 caller 的刪除在 L12 step 8；本項不刪
- backfill 入口與 scheduled 同責任時委派同一 runner；真正不同期間的操作可保留薄 wrapper

### 資源與寫入上限

- **cadence**：GitHub `schedule` 4 個平日時段、主機 timer 5 個時段、broker 窗口 2 個時段（來源見上）；本項新增排程 0
- **size／count／growth per day**：不新增 writer；若新增重試，次數與每日增加的 run 數開單前必須量測後填入
- **cap**：非 broker 時段的等待上限與重試次數，開單前必須量測後填入。broker 窗口沿用 `deploy/dev-host/README.md:18`：3900 秒 admission 內最多等租約 3600 秒，2400 秒 collect、2820 秒 profile、48 分鐘 step 加 600 秒 restore；每個平日最多 4 次 source-ingest recreate、116 分鐘 controller 暫停（`:26`）；FinMind broker 低於 2,400 requests／小時，帳號共用上限 6,000／小時（`:27`）
- **cleanup**：receipt 與 cursor 沿既有 source retention；不新增無界的 retry 佇列或中間資料副本

### 固定版本來源

- [.github/workflows/dev-tw-market-refresh.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/dev-tw-market-refresh.yml)
- [.github/workflows/dev-finmind-broker-backfill.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/dev-finmind-broker-backfill.yml)
- [scripts/tw_refresh_outcome_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/tw_refresh_outcome_summary.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [deploy/dev-host/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/README.md)
- [deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer)
- [deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service)

### 範圍界線

- 不強制搶／清除部署租約
- 不建立第二台 collector 或平行資料庫來掩蓋接線問題

<a id="l10"></a>

## L10｜完成 source-ingest mount 容量與 intraday provider 的正式驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**既有任務續作：INTRADAY-KBAR-CONNECTOR-20261111（blocked）

**登記簿：**RC2「Intraday 1-minute KBar K1–K3/K4 modules were merged」列；磁碟低於下限在 RC3 WP3.3「the hosted source store is below its free-space floor」列（#8945）

### 既有任務與負責範圍

- INTRADAY-KBAR-CONNECTOR-20261111（live，blocked，等 Human/Ops）
- INTRADAY-KBAR-CONNECTOR-20261111-DEV（已封存 done；#8919 merged，`a04caafc8a`）
- INTRADAY-KBAR-CONNECTOR-20261111-DEV-2（live，review_approved；PR #8938 open；修 builder cache 容量讀取逾時，RC3 WP3.1）
- INTRADAY-DAILY-RECONCILE-20261111（live，blocked；與本卡共用同一份容量處置）
- INTRADAY-HOSTED-ACCEPTANCE-20261111（live，todo）
- 儲存量測屬 Remediation mechanisms 領域 `f4c32790`；行情資料領域 `cb4f6795`

### 修改與核對檔案

- `scripts/measure_hosted_storage.py`
- `.github/workflows/dev-storage-budget.yml`
- `docs/operations/storage-manifest.json`
- `services/source_ingestion/connectors`
- `scripts/deploy_nonprod_vm.sh`

### 缺口與影響

含 #8919 的排程量測已有結果。`dev-storage-budget` run 49369618287（2026-12-14 19:12Z，head `3c3b4ba5b`）：

- `source_capacity.status` 是 `below_floor`：`/data/source-ingest` 可用 12,362,997,760 bytes，floor 21,474,836,480 bytes（`scripts/measure_hosted_storage.py:44`）。
- 報告標示這個 mount 與主機根檔案系統、Docker storage 是同一個檔案系統，總量 206,900,281,344 bytes。
- 整份報告為 red，13 項超限，包含 `telemetry_events` 5,845,041,152 bytes（上限 5 GB）與 `distill_job_queue.jsonl` 822,591,488 bytes（上限 100 MB）。

可用空間在下降：12/14 的 KBar run 49269099977 因 `disk_budget_exhausted` 失敗時是 17,179,348,992 bytes，同日 19:12Z 是 12,362,997,760 bytes。

空間在 2026-12-15 09:25Z 由擴碟恢復：operator 核准擴到 300 GB，因 Google 專案額度上限，實際由 200 GB 擴到 250 GB；`d10d818c` 回報檔案系統 242 GB、可用 62 GB。擴碟後的 refresh run 49516413872（10:31Z）沒有再出現 `disk_budget_exhausted`。下一次 `dev-storage-budget` 排程量測還沒有結果。

空間之外還有一個阻塞。行情資料 owner `cb4f6795` 回報：同一次 run 收到 0050、2317、2330 各 266 根 1m 資料，三檔都在對帳時被隔離，原因 `reconciliation_no_official_row`；它列出的三個原因修正之前，任何一天都過不了對帳。詳情登記在 RC2 的 1-minute KBar 列（#8971），修正要先由 operator 決定。

擴碟只處理容量：13 項超限沒有因此減少，而且該專案的額度已用滿，再擴要先申請。原卡要求不刪資料、不擴容、不手動重跑；DEV-2 只修 cache 容量讀取，並註明不代表來源容量已恢復。

### 已完成與仍缺內容

#8919 merged，量測器已在排程 run 執行並回報；容量已擴。1m 資料已收到，但沒有一檔通過對帳。仍缺：擴碟後的 `dev-storage-budget` 讀回、對帳規則的修正決定，以及對帳通過的 1m 資料。

### 保留的正式流程

既有 storage report 讀真正 source mount identity／free bytes → 原 source guard → bounded intraday connector → official normalized store → provider acceptance。

### 執行步驟

1. 取下一次 `dev-storage-budget` 的結果，確認 source mount 已高於 floor。13 項超限由儲存 owner 另行處理：不改小 floor，不拿另一個檔案系統的空間補數字；刪除或再擴容需要 operator 決定。
2. 對帳規則由 operator 決定並修正後，沿原 1m connector 收 provider 結果，核對 scope、時段、coverage、去重、receipt 與對帳狀態。修正前重跑收集只會再得到隔離的資料。
3. 回填量測器的 deployed／accepted 與原卡 provider 驗收兩個狀態。

### 真正的前置條件

- source mount 可用空間 ≥ 21,474,836,480 bytes，且通過 source guard 的另一個條件（10 倍預估剩餘寫入量；量測報告註明沒有評估這一項）。
- KBar 只在台北 15:50 之後的時段執行（登記簿 KBar 列），該時段要拿得到共用租約（L09）。

### 驗收條件

1. fixture：主機 df 充足但 `/data/source-ingest` 不足時報 `source_disk_below_floor`（`measure_hosted_storage.py:705`）；讀不到時報 `source_capacity_unknown`（`:709`）。hosted 上兩者是同一個檔案系統，這個負例只能用 fixture。
2. hosted 量測的 `source_capacity.status` 不再是 `below_floor`；provider 回件證明目標交易時段有 1m 資料，不是 pre-publish skip。
3. 新增量、實測 memory.peak、cleanup 與剩餘空間可對照既有 manifest。

### 遷移與刪除條件

- 不保留 host df 作 source 容量的替代判定；host 指標可保留作 host 指標
- 不刪仍有正式 caller 的 bounded refresh／steady-restore 路徑

### 資源與寫入上限

- **cadence**：`dev-storage-budget` 每日 `17 3 * * *`（`.github/workflows/dev-storage-budget.yml:9`）；新 schedule 0
- **size／count**：KBar 每個 session ≤ 200 檔、≤ 54,200 根，每日 ≤ 200 requests（登記簿 KBar 列）
- **growth per day**：KBar 1m 資料每日位元組數，開單前必須量測後填入
- **cap**：source floor 20 GiB 與 10 倍預估寫入量的 guard；共用 4,500 requests／小時（登記簿 KBar 列）
- **cleanup**：沿原 source／receipt retention 與 storage manifest；不另建資料鏡像

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8919](https://github.com/ajoe734/pantheon/pull/8919)
- [scripts/measure_hosted_storage.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/measure_hosted_storage.py)
- [docs/operations/storage-manifest.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/storage-manifest.json)

### 範圍界線

- 不在本項直接變更 host 容量或刪資料
- 不把單一容器 memory 樣本當整台 VM 容量證明

<a id="l11"></a>

## L11｜完成 telemetry 14天 retention 的 hosted 24h 驗收與既有 backlog 清理

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**既有任務續作：TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202（blocked）

**登記簿：**RC3 WP3.2「the 5 GB manifest bound for telemetry_events cannot be met」列（狀態欄仍寫 repair `todo`，比任務紀錄舊）

### 既有任務與負責範圍

- TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202（live，blocked，等 Human/Ops）
- RC3 WP3.2；儲存量測屬 Remediation mechanisms 領域 `f4c32790`

### 修改與核對檔案

- `services/telemetry/heartbeat_retention.py`
- `scripts/verify_telemetry_14d_keep_set.py`
- `scripts/telemetry_heartbeat_reclaim.py`
- `scripts/measure_hosted_storage.py`
- `docs/operations/storage-manifest.json`

### 缺口與影響

原卡在 hosted 已量到：

- 含 #8913（`c4a24512fd`）的版本上，anchor 大小 19,841,024 bytes，預算 24,000,000。
- `3c3b4ba5b0` 的容器自 12/14 18:11:25Z 啟動，到 12/15 01:10Z 沒有 14 天階段的 statement-timeout 取消。
- prune cursor 已越過最新的 ≥14 天列，待複查 0；`verify_telemetry_14d_keep_set` exit 0（missing 0、extra 0）。

還沒達成的兩件事：

- AC10 的「連續 24 小時零逾時」：不換版的話最早 2026-12-15 18:11Z 才滿；原卡以容器啟動時間起算，換版會重新起算。
- AC9 的容量：`telemetry_events` 整表 5.85 GB（12/14 19:12Z 量測 5,845,041,152 bytes），高於 5 GB 上限。原卡記明不得宣稱 AC9 達標。

### 已完成與仍缺內容

compact index 已 merged 並在 hosted 量測；56,100 列 fixture 為 21,643,264 bytes。登記簿記載 prune 之後還要執行 reclaim（`scripts/telemetry_heartbeat_reclaim.py --apply`）；reclaim 之後是否低於 5 GB 沒有量測。

### 保留的正式流程

原 HeartbeatRetentionJob 與共享 keep-set resolver → bounded candidate page／prune → 原 stats → parent read-only measurements；reclaim／rebuild 重用同 resolver。

### 執行步驟

1. 等 24 小時窗口滿，由原卡讀 job stats：14 天階段的取消／逾時數、batch 數、刪除數與 keep-set 正確性。
2. AC9 需要 operator 決定：執行 reclaim 後重量、調整保留規則，或調整 5 GB 上限。決定前 AC9 維持未達標；只有取得授權的原 owner 執行資料清理。
3. 關閉原卡時附程式版本、前後容量與完整窗口，不以本機 fixture 或 health 綠燈替代。

### 真正的前置條件

- hosted 版本含 #8913（已成立）。
- 24 小時窗口內不換版，或換版後重新起算。不需要自然交易事件。

### 驗收條件

1. 連續 24 小時沒有 14 天階段的 statement-timeout 取消，keep set 之外的可刪列為 0。
2. keep IDs 與獨立 reference 一致（`verify_telemetry_14d_keep_set` exit 0）；cache 失效／重建失敗不啟動錯誤 prune。
3. 每個 statement 在 15 秒內，每 300 秒一輪最多 20 × 5000 列。
4. `telemetry_events` 整表符合 manifest 上限；現況 5.85 GB 對 5 GB，未達標。

### 遷移與刪除條件

- 舊 keep-set 實作失去 caller 後才退場；reclaim 與 rebuild 共用唯一 resolver
- 沒有 caller 的 `_get_retention_job` 由 PANTHEON-DEAD-CODE-CLEANUP-20261215 刪除；正式的 run_once／startup／shutdown 保留

### 資源與寫入上限

- **cadence**：每 300 秒一輪（`services/telemetry/heartbeat_retention.py:80`）
- **size／count**：每輪最多 20 批 × 5000 列（`:76-77`）；anchor 19,841,024 bytes（原卡 hosted 量測），預算 24,000,000
- **growth per day**：`telemetry_events` 每日淨增量，開單前必須量測後填入
- **cap**：statement_timeout 15000 ms（`:81`）；整表 5 GB（storage manifest）
- **cleanup**：既有 14 天 keep 規則與原 reclaim；無新增 writer 或 job

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8913](https://github.com/ajoe734/pantheon/pull/8913)
- [services/telemetry/heartbeat_retention.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/telemetry/heartbeat_retention.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)

### 範圍界線

- 不放寬 keep 規則、timeout 或 budget 來過關
- 不把 public lifecycle backlog 當 retention eligible backlog

<a id="l12"></a>

## L12｜完成既有部署管線的一責任一入口：candidate重用、正式切換與restore收斂

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**需要新任務，從 step 4d 起：step 4c 已 merged，等它在 hosted accepted 之後才開 4d

**登記簿：**RC1 WP1.6「dev delivery pipeline: one path per responsibility」列

### 既有任務與負責範圍

- RC1 WP1.6：operator 2026-12-09 的決定在 `d10d818c` 的對話，step 任務由它開（記在該列；「Domains and owners」表把 deploy pipeline restructure 列在 `f4c32790`）
- FE-PUSH-GATE-CANDIDATE-ONCE-20261212（step 4a；已封存 done；execute-plans #1234，hosted accepted）
- FE-DEPLOY-ACCEPT-PUSH-CANDIDATE-20261213（step 4b；已封存 done；execute-plans #1237 merged `ec0eef45c0`，任務紀錄為 accepted）
- Frontend 領域 `065c0719`；Release／hosted 領域 `4d1476a3`
- DEV-ROOT-DEPLOY-FROM-PUSH-CANDIDATE-20261215（step 4c；已封存 done；#8953 於 2026-12-15 11:45Z merged，`4d39348c80`；hosted 驗收尚無結果）
- DEV-ROOT-BASELINE-AFTER-INTERRUPTED-ADMIT-20261215（已封存 done；#8961 於 11:50Z merged，`b0a29cd804`）：Root 49496560748 的 Admit 被 GitHub 中斷後，讓下一輪 Root 能以實際在跑的後端為基準。同樣要由之後的 Root 證明
- step 4d、4e、5 的其餘部分、6、7、8：沒有任務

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

WP1.6 是 8 個串行步驟，每一步 merged、deployed、在 hosted 驗證後才開下一步。現況：

- step 1（1a–1d）、2a、3a、4a、4b accepted；2b 併入 step 4；3b 未開，觀察 7 天到 2026-12-19。
- step 5 只有 DEV-ROLLBACK-BASELINE-SERVED-BFF-20261209（#8703）提前完成並 accepted，其餘留在 step 5。
- 4c 已 merged：controller 直接使用該前端 commit 的 push gate run 與產物派部署，不再重派 integration gate；沒有可用產物時才退回原本的 dispatch 路徑，並把原因寫進證據。前端沒有變更時仍然派一次部署，讓 `deployment.json` 的 `bffCommit` 等於線上後端。
- 下一步是 4c 的 hosted 驗收，由 #8953 之後派出的 Root 讀取；通過後才開 4d。4d、4e、5 其餘、6、7、8 都沒有任務。
- 登記簿該列仍寫「4b opens after 4a is deployed」，也寫 4c 會跳過沒有變更的前端，兩處都比任務紀錄舊；開 4d 前由該列的 owner 補上 4b、4c 的結果。

仍有真 caller、不能直接刪的入口：`--refresh-only`（`dev-tw-market-refresh.yml`、`dev-finmind-broker-backfill.yml`）、`--component bff`（`nonprod-deploy.yml:2114`、`compensate_cross_repo_release.sh:355`）、restore。

### 已完成與仍缺內容

4b 的 deploy evidence 目錄已有上限：`/var/lib/pantheon-dev-fe-deploy-evidence` FED 50、DVM 50、prepared 8（任務紀錄）。push 模式的 hosted 驗收屬於 4c，尚無結果。

### 保留的正式流程

FE push 產生一次 immutable candidate → BE controller 採用該 artifact 並決定唯一 pair identity → 部署切換 → 一個 exact-baseline restore 責任 → 獨立 functional acceptance。

### 執行步驟

1. 4c（已 merged，不開新單）：由 WP1.6 的 owner 讀 #8953 之後的第一個合格 Root：使用 push gate run、沒有重派 integration gate、served FE／BFF pair 一致、stack health 與驗收階段分開記錄。
2. 4d（execute-plans）：刪 gate dispatch 模式、watchdog、ACM 重算、advisory pre-switch 檢查與 unreachable steps。4e（pantheon）：刪 ACM 重算。
3. step 5：收斂 exact baseline restore 的唯一責任，baseline 保存完整的 expected-service／environment／image 身分；競爭的 plain restore 分支在所有 caller 改接後退場。
4. step 6：儲存與磁碟清理。
5. step 7：acceptance；README 用語與 Trading Pulse QA 重裝歸這一步。
6. step 8：market refresh 搬出 deploy script。caller 清單要包含 GitHub `schedule`、`dev-finmind-broker-backfill.yml`、repo 內兩個 broker 窗口 timer，以及不在 repo 的 `pantheon-tw-refresh-dispatch.timer` 五個時段（L09）。新入口在實際 job 的 checkout layout 執行過、caller 歸零後才刪 `--refresh-only`。
7. 每個退場入口記錄 caller → replacement → 刪除 commit → 第一次真實 job 的結果。

### 真正的前置條件

- 嚴格串行：前一步在 hosted 驗證後才開下一步，同一時間只開一張。
- staging 與 production 維持 tarball 部署，只保留 `deployment.json` 的形狀與 push-to-main 觸發；本項不改它們。

### 驗收條件

1. 同一 FE SHA 不被 Root 重複 build／gate；controller 與 manifest 用同一 pair identity；不相容 pair 在任何 hosted 改動前停止。
2. FE 未變時不重新 build 或重跑 gate，但仍派一次部署來重新綁定 served pair；成功切換與失敗 compensation 都回到 expected services 與 exact baseline，不留下 created／stopped 的 steady service。
3. dev 的 deployed／not-accepted 語意保留：功能驗收失敗不回滾健康 stack；不新增阻塞性的功能 gate。
4. 退場入口沒有 CLI／workflow／config／caller；第一次真實 workflow 執行預期步驟。
5. step 8：獨立 refresh 入口在實際 job checkout layout 執行；舊 `--refresh-only` 入口與內嵌實作在 caller 歸零後退場；遷移前後 freshness、partial 補齊與租約行為不變，判讀規則用 L09。

### 遷移與刪除條件

- 保留仍有正式 caller 的 `--component bff`、`--refresh-only`、compensation，按上述條件退場
- 沒有 production caller 的 `read_compose_service` 與 `_normalize_open_nightly_issues` 由 PANTHEON-DEAD-CODE-CLEANUP-20261215 刪除；原 parse／discover 與 `_split_nightly_issues` 保留

### 資源與寫入上限

- **cadence**：沿用原 CI／deploy／acceptance；新增 schedule 0
- **size／count**：deploy evidence FED 50、DVM 50、prepared 8（4b 任務紀錄）
- **growth per day**：每次 Root 的 bytes 與每日增量，開單前必須量測後填入
- **cap**：同上的保留數，由 writer 剪裁
- **cleanup**：沿現有 artifact retention 與 manifest；不另建 release store

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8953](https://github.com/ajoe734/pantheon/pull/8953)
- [https://github.com/ajoe734/pantheon/pull/8961](https://github.com/ajoe734/pantheon/pull/8961)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [.github/workflows/nonprod-deploy.yml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/.github/workflows/nonprod-deploy.yml)
- [scripts/cross_repo_release_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/cross_repo_release_controller.py)
- [scripts/compensate_cross_repo_release.sh](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/compensate_cross_repo_release.sh)

### 範圍界線

- 不重做已 accepted 的 step 1、3a、4a、4b，也不重做已 merged 的 4c
- 不移除現用回復路徑或篡改 canonical review／protection
- 不創第二個 dispatcher／部署控制台

<a id="l13"></a>

## L13｜用實際 workload 建立 Persona 3→5→10→30 的容量與成本驗收

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**路線圖：不是缺口

**登記簿：**尚無，開單前要先登記

### 既有任務與負責範圍

- 沒有對應任務。相關領域：儲存與量測 `f4c32790`、Persona loop `77b586b6`、行情資料 `cb4f6795`、Release／hosted `4d1476a3`

### 修改與核對檔案

- `docs/operations/storage-manifest.json`
- `scripts/measure_hosted_storage.py`
- `services/telemetry`
- `services/persona/persona_cycle_controller.py`
- `services/research/alpha_replication`
- `services/source_ingestion`

### 缺口與影響

3→5→10→30 這個擴張階梯在 repository 的文件與登記簿裡找不到來源；開單前要先由 operator 確認目標與各級人數。單一 fixture、單個 container 的 memory 樣本或 development worker 派工成功，不能推導產品可承載 30 位 Persona。

現況不具備開始量測的條件：三位交易 Persona 的日循環 12/14 失敗；主機與 source mount 共用的檔案系統剛擴到 250 GB 且額度已用滿，量測報告 13 項超限（L10）。

### 已完成與仍缺內容

只有三位 Persona 的部分負載證據，沒有任何一級的端到端容量驗收。本項是擴張前的量測工作，不是現有缺陷。

### 保留的正式流程

先讀現有三人格實際負載與限制 → 同一正式 runtime/tool/source 路徑逐級增加受控工作量 → 觀察排隊/延遲/成本/CPU/cgroup memory.peak/寫入/清理 → 決定下一級。

### 執行步驟

1. 盤點現行 cycle/tool/research/market/retention 各自的 cadence、峰值、queue age、token/API 成本與每天儲存增量。
2. 為每一級寫明同時度、資料覆蓋、工具分佈、最長等待、失敗/重試預算與退出條件。
3. 優先用同架構可重放的工作量與已授權的 Paper 情境量測，不為每個角色新增獨立 scheduler/store。
4. 每級完成後核對 writer cap/cleanup 仍有效、backlog 能恢復、三位既有 Persona 不被餓死；未達目標時保留未達數據。

### 真正的前置條件

- operator 確認擴張目標與各級人數。
- 三位 Persona 的日循環穩定通過（自然樣本前提）。
- 擴碟後的 source mount 量測高於 floor（L10）。

### 驗收條件

1. 每級給出實測吞吐、p95 等待、memory.peak（含子程序/page cache）、CPU、儲存增長、成本與樣本窗口。
2. budget 超限會限流/排隊且結果可解釋，不用隱藏失敗或降研究品質製造達標。
3. 容量結論只適用本次 workload 與版本；沒測到的級數不寫成已支援。

### 遷移與刪除條件

- 有實測結果後移除未使用的舊容量假設與重複測量入口；歷史證據保留日期
- 不刪 runtime 限制或 storage cap

### 資源與寫入上限

- **cadence**：一次一級的受控驗證；不新增永久壓測排程
- **size／count／growth per day／cap**：開單前必須量測後填入（沒有任何一級的實測數字）
- **cleanup**：受控測試產物依既有 artifact retention；每級列出清理責任，停止時回收測試資源

### 固定版本來源

- [docs/operations/storage-manifest.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/storage-manifest.json)
- [scripts/measure_hosted_storage.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/measure_hosted_storage.py)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)

### 範圍界線

- 不承諾未量測的容量或交期
- 不把開發 supervisor 容量等同產品 Persona 容量

<a id="l14"></a>

## L14｜補齊既有券商路線的能力邊界與下一階段交付條件

**建議優先序：P2 / 既有路線圖後續，不阻塞Paper收斂。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**路線圖：不是缺口

**登記簿：**尚無，開單前要先登記

### 既有任務與負責範圍

- EP5-BROKER-TW-001（已封存 done）
- EP5-BROKER-TW-002-RERUN-REAL（已封存 done，superseded）
- EP5-001-V2（已封存 done）
- P2-BROKER-SANDBOX-ORDER-001（已封存 done）
- 沒有 live 任務，也沒有指定 owner

### 修改與核對檔案

- `services/execution/lean_runtime/runtime_bootstrap.py`
- `services/execution/shioaji_adapter.py`
- `services/broker/sinopac/adapter.py`
- `services/broker/sinopac/facade.py`
- `scripts/run_ep5_canary_readiness.py`
- `scripts/run_broker_sandbox_order_smoke.py`
- `services/broker/sinopac/README.md`

### 缺口與影響

目前 Paper 正式運作與歷史 broker 連線／sandbox 收據，不能代替當前自主實盤交付。同名的 Shioaji adapter 分別是 payload／symbol contract 與 SDK lifecycle，不能當成重複整包刪掉。

唯一可以立即修的是文件錯誤：`services/broker/sinopac/README.md:1`、`:116`、`:129` 指向不存在的 `services/broker/shioaji`；`services/broker/` 下只有 `sinopac` 與 `live_activation`。

### 已完成與仍缺內容

`runtime_bootstrap.py:124`、`:131` 對 non-paper 角色只做 health。`services/broker/sinopac/adapter.py:174` 用 `sj.Shioaji(simulation=True)` 並拒絕 live（`:4`、`:11`、`:677`）。這是保留中的能力邊界，不是 dead code。

### 保留的正式流程

保留共用 symbol/intent contract → 唯一對應 broker adapter/facade → 現行 sandbox/正式能力辨識 → 原 EP5 驗收與階段交付；每種環境的證據明確分開。

### 執行步驟

1. 整理既有 IBKR 連線／手動 order-cancel 與 Shioaji sandbox 的證據日期／版本，標明未驗證的 current 能力。
2. 逐項對應 runtime role、adapter、credentials 來源、order/readback/cancel/reconcile 與 Memory/telemetry 結果，形成原 EP5 缺項表。
3. 修正 Sinopac README 的執行指令與檔案路徑，統一為現行 sinopac 入口。
4. 路線圖下一階段若要求 live，將正式 activation、order／持久 readback／重啟／kill-switch 等未完成內容交給指定的 owner；不把 health-only wrapper 包裝成可交易能力。

### 真正的前置條件

- 依原 EP5 階段與資本／券商設定條件；不新增 P0 Paper 全域依賴
- 下一階段要先有 owner

### 驗收條件

1. contract builder 與 SDK adapter 的角色、caller 及唯一正式入口可核對；活躍 normalizer consumers 均保留。
2. sandbox、手動 broker、Paper、自主 live 四種證據互不混用；operator-live 前端設定不被當 broker live 證據。
3. README 所有現行指令路徑存在；下一階段未完成項有 owner 與具體交付條件。

### 遷移與刪除條件

- 不刪 `execution.shioaji_adapter`（Registry/Research/Paper 有 `normalize_taiwan_symbol` caller）
- 不刪 Sinopac sandbox SDK 或 health-only 的明確拒絕邊界

### 資源與寫入上限

- **cadence**：本項是矩陣／既有收據整理與文件修正，新增 job 0
- **size／count／growth per day**：不新增 writer，為 0
- **cap**：不啟用新 broker 輪詢或訂單 writer
- **cleanup**：歷史證據保留原日期；後續 runtime writer 由屆時的任務列 cadence/cap/cleanup

### 固定版本來源

- [services/execution/lean_runtime/runtime_bootstrap.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/execution/lean_runtime/runtime_bootstrap.py)
- [services/execution/shioaji_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/execution/shioaji_adapter.py)
- [services/broker/sinopac/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/broker/sinopac/adapter.py)
- [services/broker/sinopac/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/broker/sinopac/README.md)
- [ai-task-archive/tasks/EP5-BROKER-TW-001.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/ai-task-archive/tasks/EP5-BROKER-TW-001.json)

### 範圍界線

- 不開啟實盤、不修改交易開關或下單
- 不以清理為理由合併不同責任的 contract builder 與 SDK adapter

<a id="l15"></a>

## L15｜按原 owner 補齊自然事件與隔離 Persona 的 state 收證

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：**不開新單：五個 probe 各自在等自然事件或 operator 指定，owner 與登記列如下；現在沒有可派的開發工作

**登記簿：**各 probe 分屬不同列（見下）；其中 `persona-risk-profile-change` 在 RC2「`probe:persona-risk-profile-change` skips on every release」列，狀態 no task yet

### 既有任務與負責範圍

- `meeting-action-followthrough`：MEETING-ACTION-TWO-MEETING-PROOF-20261123、MEETING-ACTION-PROOF-OWNER-READ-20261130（皆已封存 done）。hosted 觀察原本指向 MEETING-HOSTED-ACCEPTANCE-20261115（已封存 done），目前沒有 open 的任務持有「第二場自然會議」的觀察。相關 live 任務：CONSULT-CHAIR-EVIDENCE-DURING-ROUNDS-20261203（blocked；#8925 `501cf63910` merged）。登記簿 RC2 WP2.3 會議各列。
- `persona-risk-profile-change`：PAPER-PERSONA-RISK-PROFILE-CHANGE-20261123（已封存 done；結案為 merged，未 deployed／accepted）。
- `paper-corporate-action-quantity`：PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202（已封存 done；結案註明 hosted 驗收待收）。登記簿 RC2「Governed daily prices are raw」列。
- `persona-member-book-official-open`：MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201（live，blocked，等 Human/Ops）。登記簿 RC2「Member virtual books never record a fill」列。
- `paper-parked-decision-superseded`：PROBE-PARKED-SUPERSEDED-CHAINED-RETIREMENT-20261209（已封存 done，accepted）。修正版本與 pause predicate 見 L07。

### 已完成與仍缺內容

最新 state artifact（run 49435652785，2026-12-15 01:19Z，backend `3c3b4ba5b`）：6 passed、4 failed、7 skipped。前一份（run 49186538030，12/14 00:44Z）：8 passed、3 failed、6 skipped。state-probes job 綠燈不代表這些 probe 通過。

| probe | 目前結果 | 要先成立的條件 |
|---|---|---|
| `meeting-action-followthrough` | skipped，`m1_not_yet_observed` | 同 tenant／type／subject 的兩場自然會議。12/14 01:04Z 讀到的 Consultation outbox 最新一筆是 12/10 19:33Z |
| `persona-risk-profile-change` | skipped，沒有設定 `ACCEPTANCE_EXPECTED_PERSONA_IDS` | operator 指定最多三個隔離的 Paper Persona；找不到已指定的紀錄 |
| `paper-corporate-action-quantity` | skipped，`no_held_or_parked_corporate_action_event_yet` | 有持倉或 parked 的標的發生正式企業行為；先要自然樣本前提成立 |
| `persona-member-book-official-open` | skipped，`no_member_books_to_check`：三位交易 Persona 都是 `no_active_members`，可判定的帳本 0 本 | 補池成功、池內有 active member。`persona-pool-refill` 兩天都失敗：12/14 `pool_cycle_failed:act: TimeoutError`；12/15 `stalled:no_candidate_for_4_weekday_cycles`、`nothing_to_register:search_found_no_match` |
| `paper-parked-decision-superseded` | 12/14 passed；12/15 skipped，`replacement_settlement_pending`（12/14 更換後的兩個繼任 binding） | 兩個繼任 binding 有已結算的決策；先要自然樣本前提成立 |

### 驗收條件

1. 五個 probe 各自在 hosted exit 0，而且樣本符合上表「要先成立的條件」。skipped（77）維持 pending，不合併計算，也不互相代替。
2. 每個結果記錄當時的 served FE／BFF pair 與 artifact 的 run id，由各列的 owner 寫回原任務或登記簿。
3. `persona-risk-profile-change` 要先由 operator 指定隔離的 Paper Persona；沒有指定時不執行。
4. 不為取得樣本而製造會議、交易、企業行為或池成員。

### 資源與寫入上限

- **cadence**：沿既有 state probes；新增排程 0
- **size／count**：meeting 96 requests／240 秒／8 MiB；risk-profile 24 requests／180 秒、最多三位 Persona；corporate-action 輸入 32 MiB；official-open 最多 10 頁 journey、500 次 detail 讀取
- **growth per day**：0；本項沒有新的 hosted writer
- **cap／cleanup**：結果在既有的 state artifact，沿用 30 天保留

### 固定版本來源

- [acceptance/state_probes.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/state_probes.json)
- [acceptance/probes/meeting-action-followthrough](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/meeting-action-followthrough)
- [acceptance/probes/persona-risk-profile-change](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-risk-profile-change)
- [acceptance/probes/paper-corporate-action-quantity](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/paper-corporate-action-quantity)
- [acceptance/probes/persona-member-book-official-open](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-member-book-official-open)
- [docs/operations/problem-register.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/problem-register.md)
- [https://github.com/ajoe734/pantheon/pull/8925](https://github.com/ajoe734/pantheon/pull/8925)
