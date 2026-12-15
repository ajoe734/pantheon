# Pantheon 可任務化工作與程式碼清理 — 2026-12-15

本次把前輪盤點落成 **36 筆交付索引：35 筆剩餘工作規格，另 1 筆 F06 記錄本次已完成的前端清理交付**。P05 內另有 12 個按原 gate 獨立判定的 OSS 分項；它們不等於新增 12 個強制啟用任務。

本 PR 同時實際刪除 Pantheon 的 **17 個無正式 caller 的舊函式**及其孤立常數／imports，並將 3 處舊測試移到現行流程。配套 execute-plans PR 刪除 **40 個未使用 source modules、3 個退休主機限定 workflows、15 個專屬 direct dependencies（38 個 lock nodes）**。這些是已完成的 source 修改；review、merge、deploy、hosted acceptance 仍依正式 gate 判定。

配套前端交付：[execute-plans PR #1240](https://github.com/ajoe734/execute-plans/pull/1240)。本包 F03 同時提供原 Library 10 journeys 與 program 13 領域的逐項對照，不以 Plugin lifecycle 或單次寫入預算代替整體驗收。

## 基準與文件權威

- 日期：2026-12-15，Asia/Taipei。Pantheon `dev`：`3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad`；execute-plans `dev`：`ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`。
- 前輪完整查核：[2026-12-14 報告（PR #8890 固定 head）](https://github.com/ajoe734/pantheon/blob/c8d2b94f162492b1788dd8447493bd883ae6f8bf/docs/04/PANTHEON_SYSTEM_WIDE_REAUDIT_2026-12-14.md)。#8847 已關閉且未 merge；#8890 為前輪報告 PR，本次工作包與刪碼另以本 PR 交付。
- 使用者本次明確授權：把未完成項目寫成可執行工作、檢查重複流程、刪除確認無用程式。
- 本包是 L2 執行規劃與修改證據，沿既有 SA/SD、freeze、原 task owner 與 Problem Register；不另立架構、dispatcher、任務狀態來源。
- 未讀取或寫入 live canonical TaskStore；本包不代表已派工。個別 owner 欄位是既有責任鏈，未臆測目前人員或 agent 的即時分派。
- 12/14 hosted／自然事件資料一律標為歷史證據；12/15 source 合併不能自動當成 deployed 或 accepted。

## 開發單位使用方式

1. 由下表找到所屬工作，打開詳細規格與既有 owner chain。先檢查原任務／PR 最新狀態；活躍任務直接補充剩餘 slice，已關閉任務依同一問題類別建立有界 continuation，不重開已 accepted 子範圍。
2. 逐項確認真實 artifact／API 前置。已凍結的前後端契約可平行 coding；正式 activation 與 hosted 驗收才需要相容且已部署的 source pair。
3. 每個實作 PR 連結本包索引、原 task ID、實際修改檔案、驗收結果與該 slice 的退役清單。新 writer／loop 必須沿原 owner 與預算；不能因缺接線另建第二套服務。
4. 收工時分別回報 source、merged、deployed、accepted，列明 positive／negative／retry／replay 等要求是否已執行。缺樣本／缺身分／缺 backend 必須保留 blocked 或 pending。
5. 已證明無 consumer 的程式在本次清理交付；仍有 consumer 的第二流程，先完成指定遷移與對帳，再於同一 slice 刪掉。

## 文件

| 文件 | 用途 |
|---|---|
| [Persona／Research](01_PERSONA_RESEARCH_TASKS.md) | P01–P10、12 個條件式 OSS slices、R01 基線 fixture 修復 |
| [Agora／前端](02_AGORA_FRONTEND_TASKS.md) | G01–G04、F01–F06；Plugin／Library／Factor／舊驗收入口 |
| [帳本／Memory／維運](03_LEDGER_MEMORY_OPS_TASKS.md) | L01–L15；帳本遷移、自然事件、資料更新、部署與容量 |
| [入口與刪除登錄](04_ENTRYPOINT_AND_DELETION_REGISTER.md) | 哪些已刪、哪些須遷移、哪些是合法不同責任，以及逐項依據 |
| [執行順序與驗收對照](05_EXECUTION_ORDER_AND_ACCEPTANCE.md) | 平行工作線、真正前置、前輪缺口覆蓋與完成定義 |
| [work_items.json](work_items.json) | 與閱讀版相同的結構化工作規格；不是 TaskStore 匯入指令 |
| [cleanup_evidence.json](cleanup_evidence.json) | 本次 source 刪除、固定基線與實際驗證結果／限制 |
| [前端清理文件](https://github.com/ajoe734/execute-plans/blob/task/FE-DEAD-CODE-CLEANUP-20261215/docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md) | execute-plans 逐檔與 dependency 清單、保留 E2E 義務 |

## 全部工作索引

優先序是本輪執行建議，不改寫原 canonical task priority。P0 優先修會讓實際流程失真或無法閉合的缺口；P1 完成接線後的行為與正式證據；P2 為不阻塞當前主線的清理、能力或路線條件。

| 索引 | 建議 | 工作 | 本輪仍需完成的類型 |
|---|---|---|---|
| [P01](01_PERSONA_RESEARCH_TASKS.md#p01) | P0 | 把真實工具 receipts 接入既有 P3-A 量測 owner | 實作接線 |
| [P02](01_PERSONA_RESEARCH_TASKS.md#p02) | P0 | 把 P3-B 工具經驗 writer 接進 production startup 與下一輪 recall | 實作接線 |
| [P03](01_PERSONA_RESEARCH_TASKS.md#p03) | P1 | 接上 P3-C 治理建議的生產者與既有執行回件 | 實作接線與治理回件 |
| [P04](01_PERSONA_RESEARCH_TASKS.md#p04) | P1 | 補齊普通 Persona 原生工具與 subagent 的精確 runtime 驗收矩陣 | 正式 runtime 收證 |
| [P05](01_PERSONA_RESEARCH_TASKS.md#p05) | P1 | 核對各 OSS 能力的既有入口，按各自 gate 續作啟用／收證 | 分項能力／條件式啟用 |
| [P06](01_PERSONA_RESEARCH_TASKS.md#p06) | P0 | Agora 預設來源接線及策略種子單一寫入流程 | 來源與單一 writer 接線 |
| [P07](01_PERSONA_RESEARCH_TASKS.md#p07) | P1 | 補 Research Demand 的實際引用與檢索影響驗收 | 自然引用收證 |
| [P08](01_PERSONA_RESEARCH_TASKS.md#p08) | P0 | 收斂 Discovery 實際嘗試、needs_data 回饋與補池 timeout | 續 #8926 與補池收斂 |
| [P09](01_PERSONA_RESEARCH_TASKS.md#p09) | P1 | 基本面 gate 接線的剩餘欄位、時點與成本驗收 | 資料契約與成本殘項 |
| [P10](01_PERSONA_RESEARCH_TASKS.md#p10) | P2 | 移除 survivorship 以測試函式名稱選擇資料入口的相容分支 | 測試入口遷移後刪除 |
| [R01](01_PERSONA_RESEARCH_TASKS.md#r01) | P2 | 更新既有 signed SELL terminal 測試的合法 paper account fixture | 原始基線測試 fixture 修復 |
| [G01](02_AGORA_FRONTEND_TASKS.md#g01) | P0 | 統一 Plugin 安裝、驗證與 runtime status 的版本解析 | 共同版本 resolver |
| [G02](02_AGORA_FRONTEND_TASKS.md#g02) | P1 | Library 搜尋索引改為實際變更列更新，符合單次寫入預算 | 索引寫入預算修復 |
| [G03](02_AGORA_FRONTEND_TASKS.md#g03) | P1 | Factor HTTP 與直接呼叫者共用取消與資源回收流程 | 取消／回收流程收斂 |
| [G04](02_AGORA_FRONTEND_TASKS.md#g04) | P2 | 把 Data／Factor 的實際可用範圍與歷史更正回放寫成一致能力契約 | 資料能力與歷史回放契約 |
| [F01](02_AGORA_FRONTEND_TASKS.md#f01) | P0 | 完成 candidate-funnel-bars 1.2.0 正式 D1 准入與實際 artifact graph pin；接通 Workspace 點擊事件 | 正式 Plugin 准入與 graph |
| [F02](02_AGORA_FRONTEND_TASKS.md#f02) | P0 | 閉合 Library 安裝、升級、回滾、撤銷與重新開啟的完整 pin / context revision 一致性 | lifecycle 接線與讀回 |
| [F03](02_AGORA_FRONTEND_TASKS.md#f03) | P0 | 以同一組 served FE/BFF 關閉 Library 10 journeys，並回填既有 13 領域 program 驗收矩陣 | 既有 hosted journeys 收證 |
| [F04](02_AGORA_FRONTEND_TASKS.md#f04) | P1 | 遷移仍必要的舊 hosted 驗收義務到現有入口，修正仍被呼叫的 retired-host guard | 保留驗收義務遷移 |
| [F05](02_AGORA_FRONTEND_TASKS.md#f05) | P2 | 修正 Strategy Performance healthClass 將 unavailable / unhealthy 顯示為綠色的誤判 | 狀態色碼修復 |
| [F06](02_AGORA_FRONTEND_TASKS.md#f06) | P1 | 交付本次已完成的 dead-code 清理 patch，維持單一現行入口並保留可證明的歷史/計畫消費者 | 本 PR 源碼已清理，待交付 |
| [L01](03_LEDGER_MEMORY_OPS_TASKS.md#l01) | P0 | 修正 Persona Day 的最近應執行窗口，保留 state verdict 的真實結果 | 排程窗口／判定修復 |
| [L02](03_LEDGER_MEMORY_OPS_TASKS.md#l02) | P0 | 將帳本／績效／風險 consumer 統一到 runtime ledger 發布的事實 | 帳本 consumer 遷移 |
| [L03](03_LEDGER_MEMORY_OPS_TASKS.md#l03) | P0 | 補齊同 revision 舊帳本事件與新 refusal 的排序保護 | 事件排序修復 |
| [L04](03_LEDGER_MEMORY_OPS_TASKS.md#l04) | P1 | 完成 WP4.4 step 3b-2：刪除 telemetry 的第二套帳本重算 | 依遷移成果刪第二重算 |
| [L05](03_LEDGER_MEMORY_OPS_TASKS.md#l05) | P1 | 完成自然 binding 更換的帳本連續性收證與 owner handback | 續 #8916 自然 continuity |
| [L06](03_LEDGER_MEMORY_OPS_TASKS.md#l06) | P1 | 完成 Paper 研究歷史門檻、實際 submission 與風險旅程驗收 | 續 #8924 與分項風險收證 |
| [L07](03_LEDGER_MEMORY_OPS_TASKS.md#l07) | P1 | 完成 retirement／operator pause 的正式版本回放與自然驗收 | 已合併 probe 的正式驗收 |
| [L08](03_LEDGER_MEMORY_OPS_TASKS.md#l08) | P1 | 完成一般 Memory AC1 的三身分隔離讀回收證 | 一般 Memory 三身分收證 |
| [L09](03_LEDGER_MEMORY_OPS_TASKS.md#l09) | P0 | 收斂市場更新的租約續跑與來源完整度判讀 | 租約續跑與完整度判讀 |
| [L10](03_LEDGER_MEMORY_OPS_TASKS.md#l10) | P1 | 完成 source-ingest mount 容量與 intraday provider 的正式驗收 | 已合併量測的正式收證 |
| [L11](03_LEDGER_MEMORY_OPS_TASKS.md#l11) | P1 | 完成 telemetry 14天 retention 的 hosted 24h 驗收與既有 backlog 清理 | 24h retention 收證 |
| [L12](03_LEDGER_MEMORY_OPS_TASKS.md#l12) | P1 | 完成既有部署管線的一責任一入口：candidate重用、正式切換與restore收斂 | 原 RC1 部署鏈續作 |
| [L13](03_LEDGER_MEMORY_OPS_TASKS.md#l13) | P2 | 用實際 workload 建立 Persona 3→5→10→30 的容量與成本驗收 | 分階段容量驗證 |
| [L14](03_LEDGER_MEMORY_OPS_TASKS.md#l14) | P2 | 補齊既有券商路線的能力邊界與下一階段交付條件 | 原 EP5 後續路線條件 |
| [L15](03_LEDGER_MEMORY_OPS_TASKS.md#l15) | P1 | 按原 owner 補齊自然事件與隔離 Persona 的 state 收證 | 自然事件與隔離資料收證 |

## 已完成成果不重開

- #8889／#8899／#8902 已完成的基本面 reader／evaluator／父卡接線保留；P09 只處理欄位 membership、coverage、PIT 與成本殘項。
- #8907 的歷史 Memory pair 修復保留；L08 是一般 AC1 三身分讀回，P02 是工具經驗寫入，兩者不同。
- #8917／#8920 的風險歷史 probe、#8919 的 source mount 量測、#8921／#8923 的 retirement／pause probe 已 merge；僅針對未證明的部署與自然樣本接續。
- #8886 Supervisor P1 recovery cost 已 merge，不再列為 open；其容量上限不能擴大解讀為 30 Persona 已驗收。
- #8926、#8916、#8924、#8925 仍由原工作持有；本包引用其剩餘 slice，不複製一組競爭實作。
- F06 source 已完成；既有 P0-B、帳本發布／風險等 accepted 子範圍沿原收據保留，不用整體尚未完成抹除已驗證成果。

## 本次驗證的明確邊界

本地測試結果及原始基線失敗均見 cleanup_evidence。未在本輪操控 hosted 交易、建立新 broker 入口、改 canonical 任務狀態或宣告全專案已無廢碼。靜態圖與全庫 reference search 只能支持本次逐項刪除，不能替代所有 runtime 的自然驗收。
