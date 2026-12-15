# Pantheon 剩餘工作規格與程式碼清理 — 2026-12-15

這份文件給要接手的 owner 與協調者：列出 36 個項目，每項寫明缺口、依據、步驟、驗收、資源上限，以及該由哪個任務處理。**項目不等於任務。** 依處置分類：需要新任務 17 項、既有任務續作 9 項、不開新單 6 項、路線圖 4 項。P05 內另列 12 個 OSS 分項，各自依原有條件啟用或維持 deferred。

## 先看這兩件事

第一件擋住大部分要等自然樣本的驗收；第二件的容量部分已處理，對帳仍卡住。細節見 [05](05_EXECUTION_ORDER_AND_ACCEPTANCE.md)：

1. 三位交易 Persona 無法完成一天：池內沒有 active member，補池沒有候選，12/14 與 12/15 的日循環都失敗。四個修正（#8967、#8969、#8976、#8977）已有任務，尚未合併。
2. hosted 的資料磁碟曾低於 20 GiB 下限，1 分鐘 K 線收集因此停止。2026-12-15 09:25Z 已從 200 GB 擴到 250 GB，10:31Z 的收集已收到資料，但三檔都在對帳時被隔離，見 L10。

## 怎麼使用

1. 先看「處置」欄。「既有任務續作」「不開新單」「路線圖」不開新任務。
2. 「需要新任務」的項目，先確認項目內「登記簿」那一行寫的列已存在於 `docs/operations/problem-register.md`，再開任務。優先序是建議，不改寫既有任務的 priority。
3. 開工前重讀任務與 PR 的最新狀態。本文件的任務狀態讀自 2026-12-15 的 TaskStore，會過期。
4. 標為「開單前必須量測後填入」的資源欄位，沒有數字之前不要開單。
5. 交付狀態只用 `merged`、`deployed`、`accepted`。原始碼合併不代表已部署，也不代表已驗收。

## 文件

| 文件 | 內容 |
|---|---|
| [01 Persona／Research](01_PERSONA_RESEARCH_TASKS.md) | P01–P10、12 個 OSS 分項、R01 |
| [02 Agora／前端](02_AGORA_FRONTEND_TASKS.md) | G01–G04、F01–F06 |
| [03 帳本／Memory／維運](03_LEDGER_MEMORY_OPS_TASKS.md) | L01–L15 |
| [04 入口與刪除登錄](04_ENTRYPOINT_AND_DELETION_REGISTER.md) | 已刪除、須先遷移、以及看似重複但責任不同的入口 |
| [05 執行順序與驗收](05_EXECUTION_ORDER_AND_ACCEPTANCE.md) | 阻塞、平行工作線、里程碑、缺口與項目對照 |

## 項目索引

| 項目 | 優先序 | 工作 | 處置 |
|---|---|---|---|
| [P01](01_PERSONA_RESEARCH_TASKS.md#p01) | P0 | 把真實工具 receipts 接入既有 P3-A 量測 owner | 需要新任務 |
| [P02](01_PERSONA_RESEARCH_TASKS.md#p02) | P0 | 把 P3-B 工具經驗 writer 接進 production startup 與下一輪 recall | 需要新任務 |
| [P03](01_PERSONA_RESEARCH_TASKS.md#p03) | P1 | 接上 P3-C 治理建議的生產者與既有執行回件 | 需要新任務 |
| [P04](01_PERSONA_RESEARCH_TASKS.md#p04) | P1 | 補齊普通 Persona 原生工具與 subagent 的精確 runtime 驗收矩陣 | 既有任務續作：PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43 |
| [P05](01_PERSONA_RESEARCH_TASKS.md#p05) | P1 | 核對各 OSS 能力的既有入口，按各自 gate 續作啟用／收證 | 路線圖 |
| [P06](01_PERSONA_RESEARCH_TASKS.md#p06) | P0 | 讓 controller 載入 Agora 預設來源 | 需要新任務 |
| [P07](01_PERSONA_RESEARCH_TASKS.md#p07) | P1 | 補 Research Demand 的實際引用與檢索影響驗收 | 不開新單 |
| [P08](01_PERSONA_RESEARCH_TASKS.md#p08) | P0 | 收斂 Discovery 實際嘗試、needs_data 回饋與補池 timeout | 既有任務續作：DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110-DEV、TEMPLATE-SEARCH-CHILD-PROCESS-20261215、PERSONA-DEMAND-EMPTY-POOL-FILTER-20261215 |
| [P09](01_PERSONA_RESEARCH_TASKS.md#p09) | P1 | 基本面 gate 接線的剩餘欄位、時點與成本驗收 | 需要新任務 |
| [P10](01_PERSONA_RESEARCH_TASKS.md#p10) | P2 | 移除 survivorship 依函式名稱選擇資料入口的測試專用分支 | 需要新任務 |
| [R01](01_PERSONA_RESEARCH_TASKS.md#r01) | P2 | 修好 signed SELL terminal 測試，並確認 usability validation 讀得到資金池 | 需要新任務 |
| [G01](02_AGORA_FRONTEND_TASKS.md#g01) | P0 | 統一 Plugin 安裝、驗證與 runtime status 的版本解析 | 需要新任務 |
| [G02](02_AGORA_FRONTEND_TASKS.md#g02) | P1 | Library 搜尋索引改為實際變更列更新，符合單次寫入預算 | 需要新任務 |
| [G03](02_AGORA_FRONTEND_TASKS.md#g03) | P2 | Factor HTTP 與直接呼叫者共用取消與資源回收流程 | 需要新任務 |
| [G04](02_AGORA_FRONTEND_TASKS.md#g04) | P2 | 把 Data／Factor 的實際可用範圍與歷史更正回放寫成一致能力契約 | 路線圖 |
| [F01](02_AGORA_FRONTEND_TASKS.md#f01) | P0 | 完成 candidate-funnel-bars 1.2.0 的正式 D1 准入、artifact graph pin 與後繼 Registry | 需要新任務 |
| [F02](02_AGORA_FRONTEND_TASKS.md#f02) | P0 | 閉合 Library 安裝、升級、回滾、撤銷與重新開啟的完整 pin / context revision 一致性 | 不開新單 |
| [F03](02_AGORA_FRONTEND_TASKS.md#f03) | P0 | 以同一組 served FE/BFF 關閉 Library 10 journeys，並回填既有 13 領域 program 驗收矩陣 | 既有任務續作：AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208 |
| [F04](02_AGORA_FRONTEND_TASKS.md#f04) | P1 | 遷移仍必要的舊 hosted 驗收義務到現有入口，修正仍被呼叫的 retired-host guard | 需要新任務 |
| [F05](02_AGORA_FRONTEND_TASKS.md#f05) | P2 | 修正 Strategy Performance 把 unavailable／unhealthy 顯示成綠色 | 需要新任務 |
| [F06](02_AGORA_FRONTEND_TASKS.md#f06) | P1 | 前端死碼清理 | 不開新單 |
| [L01](03_LEDGER_MEMORY_OPS_TASKS.md#l01) | P0 | 修正 Persona Day 的最近應執行窗口，保留 state verdict 的真實結果 | 需要新任務 |
| [L02](03_LEDGER_MEMORY_OPS_TASKS.md#l02) | P0 | 將帳本／績效／風險 consumer 統一到 runtime ledger 發布的事實 | 需要新任務 |
| [L03](03_LEDGER_MEMORY_OPS_TASKS.md#l03) | P0 | 補齊同 revision 舊帳本事件與新 refusal 的排序保護 | 既有任務續作：PAPER-LEDGER-PUBLISHED-FACTS-RULES-20261215 |
| [L04](03_LEDGER_MEMORY_OPS_TASKS.md#l04) | P1 | 完成 WP4.4 step 3b-2：刪除 telemetry 的第二套帳本重算 | 既有任務續作：TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215、TELEMETRY-DELETE-LEDGER-RECOMPUTE-20261215-DEV |
| [L05](03_LEDGER_MEMORY_OPS_TASKS.md#l05) | P1 | 完成自然 binding 更換的帳本連續性收證與 owner handback | 不開新單 |
| [L06](03_LEDGER_MEMORY_OPS_TASKS.md#l06) | P1 | 完成 Paper 研究歷史門檻、實際 submission 與風險旅程驗收 | 不開新單 |
| [L07](03_LEDGER_MEMORY_OPS_TASKS.md#l07) | P1 | 完成 retirement／operator pause 的正式版本回放與自然驗收 | 既有任務續作：PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130、PAPER-RETIRED-RELEASE-PROOF-NO-TRADE-20261203 |
| [L08](03_LEDGER_MEMORY_OPS_TASKS.md#l08) | P1 | 完成一般 Memory AC1 的三身分隔離讀回收證 | 既有任務續作：MEMORY-WRITEBACK-WIRING-20261112 |
| [L09](03_LEDGER_MEMORY_OPS_TASKS.md#l09) | P0 | 收斂市場更新的租約續跑與來源完整度判讀 | 需要新任務 |
| [L10](03_LEDGER_MEMORY_OPS_TASKS.md#l10) | P1 | 完成 source-ingest mount 容量與 intraday provider 的正式驗收 | 既有任務續作：INTRADAY-KBAR-CONNECTOR-20261111 |
| [L11](03_LEDGER_MEMORY_OPS_TASKS.md#l11) | P1 | 完成 telemetry 14天 retention 的 hosted 24h 驗收與既有 backlog 清理 | 既有任務續作：TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202 |
| [L12](03_LEDGER_MEMORY_OPS_TASKS.md#l12) | P1 | 完成既有部署管線的一責任一入口：candidate重用、正式切換與restore收斂 | 需要新任務 |
| [L13](03_LEDGER_MEMORY_OPS_TASKS.md#l13) | P2 | 用實際 workload 建立 Persona 3→5→10→30 的容量與成本驗收 | 路線圖 |
| [L14](03_LEDGER_MEMORY_OPS_TASKS.md#l14) | P2 | 補齊既有券商路線的能力邊界與下一階段交付條件 | 路線圖 |
| [L15](03_LEDGER_MEMORY_OPS_TASKS.md#l15) | P1 | 按原 owner 補齊自然事件與隔離 Persona 的 state 收證 | 不開新單 |

## 同批的程式碼清理

刪除沒有 caller 的程式由兩個獨立任務交付，不在本文件的變更內：

- `PANTHEON-DEAD-CODE-CLEANUP-20261215`（[#8943](https://github.com/ajoe734/pantheon/pull/8943)）：17 個後端函式、2 個常數、3 個 import。
- `FE-DEAD-CODE-CLEANUP-R2-20261215`（[execute-plans #1241](https://github.com/ajoe734/execute-plans/pull/1241)）：40 個前端模組、3 個只接受退休主機的 workflow、16 個直接 dependency（lockfile 39 個節點）。已於 2026-12-15 merged。清單與仍欠的驗收在 execute-plans 的 `docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md`。

刪除三個 workflow 之後，有五項驗收與五項 workflow 層防護沒有東西執行，由 F04 承接。

## 已完成、不要重開

- #8889、#8899、#8902：基本面 reader、evaluator 與父卡接線。P09 只處理留下的欄位、時點與成本殘項。
- #8907：一組歷史 Memory pair 的修復。L08 是三身分讀回，P02 是工具經驗寫入，三者不同。
- #8917、#8920（風險歷史門檻）、#8919（磁碟量測）、#8921、#8923（retirement 與 pause 的 probe）已合併；剩下的是部署後的讀回與自然樣本。
- #8857、#8876（帳本步驟 3b-0、3b-1）：2026-12-15 hosted accepted。剩 step 3b-2，已開兩張任務，見 L03、L04。
- #8953（L12 的 step 4c）、#8961（Admit 中斷後的基準）、#8965（部署後自動跑 state probes）、#8955（L03 的排序修正）：2026-12-15 merged，剩 hosted 驗收。
- #8886（Supervisor 復原成本）已合併；它不證明 30 位 Persona 的容量。

## 查證範圍

- 程式碼基準：Pantheon `dev` `3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad`，並在 `ec258f0cd7` 重讀所引用的位置，2026-12-15 14:03Z 到 14:10Z 再以 `548c6c9833` 核對期間的合併與所有引用的任務、PR 狀態；execute-plans `dev` `ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`。
- 缺口由靜態閱讀、任務紀錄、GitHub Actions 的 run 與 artifact 確認。沒有登入 hosted 主機，也沒有執行 hosted 驗收。
- 盤點背景：[2026-12-14 全系統盤點（PR #8890，已關閉、未合併）](https://github.com/ajoe734/pantheon/blob/c8d2b94f162492b1788dd8447493bd883ae6f8bf/docs/04/PANTHEON_SYSTEM_WIDE_REAUDIT_2026-12-14.md)。本文件可以單獨閱讀；仍有效的剩餘工作已收進各項目。
- 本文件沒有派工，也沒有改動任何任務狀態。
