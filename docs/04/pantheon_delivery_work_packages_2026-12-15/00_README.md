# Pantheon 交付工作包 — 2026-12-20 狀態更新

這是原 [#8946](https://github.com/ajoe734/pantheon/pull/8946) 工作包的持續更新入口。目錄保留 12/15 日期與原 P／G／F／L／R 索引，避免另開一套工作清單。

**先讀 [06 進度報告](06_PROGRESS_REPORT_2026-12-20.md) 與 [07 修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md)。** 兩份文件提供固定版本、實際 probe 結果、修正範圍、原 owner／canonical Task-ID 與可執行驗收。01／02／03 僅保留詳細契約與歷史依據；**其中舊的「需要新任務」、archived／舊 `blocked` 狀態與自然事件等待條件皆已失效**，以本次更新、live TaskStore 及現行 `AGENTS.md` 為準。

## 目前要處理什麼

截至 **2026-12-20T23:58Z（2026-12-21 07:58 台北）**，程式基準為 BE `origin/dev` `9dc10d4340`（`release/v2026.12.20.14`）／FE `dev` `35dba1958d`。最新已完成的 dev 部署為 [run 50667061333](https://github.com/ajoe734/pantheon/actions/runs/50667061333)（BE `b6f50fa84b` ＋ FE `35dba1958d`），其 state run [50673380577](https://github.com/ajoe734/pantheon/actions/runs/50673380577)（artifact `17385710078`）結果仍為 **7 passed／5 failed／6 skipped**（`acceptance = failed`）；這不是專案完成率。來源、新增 6 個 merged PR（`#9092`–`#9097`）與 3 次新 dev deploy 詳見 [06 報告 §1](06_PROGRESS_REPORT_2026-12-20.md#sec-1) 與 [§3](06_PROGRESS_REPORT_2026-12-20.md#sec-3)。

- **Persona 工具鏈（A1／A2）：** `services/openclaw-gateway-adapter/persona_tool_broker.py`（L5692／L5990）已附 measurement、`persona_cycle_controller.py`（L1861／L1887）已讀；P01 真正缺口是無任何 production caller 呼叫 `record_receipts` / `/tool-measurements/receipts`，P03 亦無任何 production caller 呼叫 `/tool-lifecycle/recommendations`。P02 的 `observe_tool_experiences`（L2516–L2571）已有 `read_canonical_tool_experiences_http` fallback，僅 `write_tool_experiences`（L2616–L2625）因 `main.py:336` 未注入 `tool_experience_writer` 而回 `None`（且 `/tool-experiences/synthesize` 無 production caller）。
- **Agora 來源（A3）：** `services/source_ingestion/connectors/agora_owner.py:1073` 已有 `load_agora_platform_source_desired_state()`，`controller_worker.py` 應直接重用而非另建 loader。
- **P07／P08／Evolution 最新結果（B）：** `#9092`–`#9096` 已 merged。`50673380577` 中 `template_search` 已 **PASSED**、`case-file-research-demand-evidence` 明列 `non_search=2 / visible=0`（`counts_complete=true`）、`persona-pool-refill` 僅 `persona-6507750312870d03a241` 卡 `stalled:search_only`。`FIX-EVOLUTION-OWNER-SOURCES-20261221` 已開 PR #9099（`review`）。
- **F03／L10／L11 修正（A4–A6）：** `probe:agora-viz-v22-hosted-acceptance` 回報 `owner=AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207`，與 live `blocked` 任務 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` 不一致；PR #9080 屬於 `DEV-FIX-69A8F96939B2BDAD`（`review_approved`），而 `INTRADAY-DAILY-RECONCILE-20261111` 亦已 `review_approved`；storage artifact `17358581925` 共 **12 red + 61 warnings**（特別是 `/data/runtime/paper-performance` 529 MB 61 檔與 `/data/search/search-materialize.jsonl` 60.8 MB），`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved`。
- **已合併成果不重做：** `#8994`（L04）、`#9088`（G01）、`#8943`／FE `#1241`（死碼清理）均已 merged。
- **12/20 規則：** 驗收改以確定性測試／replay／隔離情境；自然事件觀察為非阻塞 monitoring。原始 `skipped`／`failed` 如實保留。

## 文件與優先順序

| 文件 | 用途 |
|---|---|
| [06_PROGRESS_REPORT_2026-12-20.md](06_PROGRESS_REPORT_2026-12-20.md) | 最新盤點結論、版本、PR `#9092`–`#9097`、3 次新 deploy、驗收 `50673380577`、容量 12 red + 61 warnings、live TaskStore 快照 |
| [07_REMEDIATION_TASKS_2026-12-20.md](07_REMEDIATION_TASKS_2026-12-20.md) | 可承接的修正範圍、原任務／register 類別、步驟、驗收及刪除出口 |
| [05_EXECUTION_ORDER_AND_ACCEPTANCE.md](05_EXECUTION_ORDER_AND_ACCEPTANCE.md) | 平行工作線、真正相依與回交條件 |
| [04_ENTRYPOINT_AND_DELETION_REGISTER.md](04_ENTRYPOINT_AND_DELETION_REGISTER.md) | 已刪除成果、保留入口與後續退役條件 |
| [01_PERSONA_RESEARCH_TASKS.md](01_PERSONA_RESEARCH_TASKS.md) | P01–P10、R01 的 12/15 歷史原規格（舊狀態與自然等待皆已失效） |
| [02_AGORA_FRONTEND_TASKS.md](02_AGORA_FRONTEND_TASKS.md) | G01–G04、F01–F06 的 12/15 歷史原規格與 journey 矩陣（舊狀態與自然等待皆已失效） |
| [03_LEDGER_MEMORY_OPS_TASKS.md](03_LEDGER_MEMORY_OPS_TASKS.md) | L01–L15 的 12/15 歷史原規格與資源界線（舊狀態與自然等待皆已失效） |

## 36 個原項目索引及本次處置

**36 是穩定文件索引數，不是剩餘缺陷數、新開任務數或 live TaskStore 數。** 本次已讀取 canonical live TaskStore（2026-12-20T23:58Z 快照），下表列出已對應的 canonical Task-ID；**本文件 PR 本身不修改任何 TaskStore 狀態。**

| 索引 | 範圍 | 12/20 處置／對應 canonical Task-ID |
|---|---|---|
| [P01](01_PERSONA_RESEARCH_TASKS.md#p01) | 正式 receipts → measurements | Broker 已附 measurement；真正缺口為 zero production callers 呼叫 `record_receipts` / `/tool-measurements/receipts`（[07#p01](07_REMEDIATION_TASKS_2026-12-20.md#p01)）；`PERSONA-TOOL-P01-RECEIPT-WIRING-20261221` |
| [P02](01_PERSONA_RESEARCH_TASKS.md#p02) | 工具經驗 production writer／下一輪 recall | reader 已有 HTTP fallback；僅 `main.py:336` 未注入 writer（且 `/synthesize` 無 caller）（[07#p02](07_REMEDIATION_TASKS_2026-12-20.md#p02)）；`PERSONA-TOOL-P02-EXPERIENCE-WIRING-20261221` |
| [P03](01_PERSONA_RESEARCH_TASKS.md#p03) | 工具治理 recommendation／回件 | zero production callers 呼叫 `POST .../tool-lifecycle/recommendations`（[07#p03](07_REMEDIATION_TASKS_2026-12-20.md#p03)）；`PERSONA-TOOL-P03-LIFECYCLE-PRODUCER-20261221` |
| [P04](01_PERSONA_RESEARCH_TASKS.md#p04) | native tools／subagent runtime 矩陣 | 既有任務續作；確定性驗證（[07#reverify](07_REMEDIATION_TASKS_2026-12-20.md#reverify)） |
| [P05](01_PERSONA_RESEARCH_TASKS.md#p05) | 12 個 OSS 分項 | 原路線圖；逐項啟用，不全數開工 |
| [P06](01_PERSONA_RESEARCH_TASKS.md#p06) | Agora platform_sources 載入 | 重用 `agora_owner.py:1073` 既有 `load_agora_platform_source_desired_state()`（[07#p06](07_REMEDIATION_TASKS_2026-12-20.md#p06)）；`AGORA-PLATFORM-SOURCES-LOADER-20261221` |
| [P07](01_PERSONA_RESEARCH_TASKS.md#p07) | Research 引用／問題相關性與 Evolution | `#9093`／`#9095` 已 merged；`50673380577` 顯示 `non_search=2 / visible=0`（[07#p07](07_REMEDIATION_TASKS_2026-12-20.md#p07)）；`RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`、`FIX-EVOLUTION-OWNER-SOURCES-20261221`（PR #9099，`review`） |
| [P08](01_PERSONA_RESEARCH_TASKS.md#p08) | Discovery／Registry／補池 | `#9092`／`#9094`／`#9096` 已 merged；`template_search` 已 PASSED，僅 `persona-6507` `stalled:search_only`（[07#p08](07_REMEDIATION_TASKS_2026-12-20.md#p08)）；`DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221` |
| [P09](01_PERSONA_RESEARCH_TASKS.md#p09) | 基本面欄位／PIT／成本 | 保留殘項；`FUNDAMENTALS-GATE-RESIDUALS-P09-20261221` |
| [P10](01_PERSONA_RESEARCH_TASKS.md#p10) | survivorship 測試專用分流 | `SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221`（快照為 `blocked`） |
| [R01](01_PERSONA_RESEARCH_TASKS.md#r01) | SELL fixture／資金池 validation | `PAPER-SELL-TERMINAL-CI-INVENTORY-R01-20261221` |
| [G01](02_AGORA_FRONTEND_TASKS.md#g01) | Plugin approved-version resolver | [#9088](https://github.com/ajoe734/pantheon/pull/9088) merged；不重派（[07#g01](07_REMEDIATION_TASKS_2026-12-20.md#g01)） |
| [G02](02_AGORA_FRONTEND_TASKS.md#g02) | Library 實際 mutation 預算 | 寫入放大與量測語意缺口（[07#g02](07_REMEDIATION_TASKS_2026-12-20.md#g02)）；`AGORA-LIBRARY-SEARCH-DIFF-BUDGET-20261221` |
| [G03](02_AGORA_FRONTEND_TASKS.md#g03) | Factor cancellation／reaping | `FACTOR-CANCEL-UNIFICATION-G03-20261221` |
| [G04](02_AGORA_FRONTEND_TASKS.md#g04) | Data／Factor 能力契約 | 路線圖 |
| [F01](02_AGORA_FRONTEND_TASKS.md#f01) | Plugin 1.2.0 正式發行 | catalog／Registry 未發行（[07#f01](07_REMEDIATION_TASKS_2026-12-20.md#f01)）；`FE-PLUGIN-120-RELEASE-CATALOG-20261221`、`BE-PLUGIN-120-REGISTRY-RELEASE-20261221` |
| [F02](02_AGORA_FRONTEND_TASKS.md#f02) | Library lifecycle pin 一致性 | 沿 F01／F03；不另開單（[07#f02-f03](07_REMEDIATION_TASKS_2026-12-20.md#f02-f03)） |
| [F03](02_AGORA_FRONTEND_TASKS.md#f03) | 10 journeys／13 領域 program | probe 回報 owner `20261207` 與 live `blocked` 任務 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` 不一致；補 `evidence.json`（[07#f02-f03](07_REMEDIATION_TASKS_2026-12-20.md#f02-f03)） |
| [F04](02_AGORA_FRONTEND_TASKS.md#f04) | 退休 workflow 的驗收義務遷移 | 對齊 RC4 WP4.6 與 Hosted write-proof host 分歧列（[07#f04](07_REMEDIATION_TASKS_2026-12-20.md#f04)）；`FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221` |
| [F05](02_AGORA_FRONTEND_TASKS.md#f05) | 健康標籤誤顯示成功色 | 對齊 RC6 `The Agora strategy performance page shows an unavailable source in green`（[07#f05](07_REMEDIATION_TASKS_2026-12-20.md#f05)）；`FE-STRATEGY-HEALTH-STATUS-MAP-20261221` |
| [F06](02_AGORA_FRONTEND_TASKS.md#f06) | 前端死碼 | [#1241](https://github.com/ajoe734/execute-plans/pull/1241) merged；不重做 |
| [L01](03_LEDGER_MEMORY_OPS_TASKS.md#l01) | Persona Day 應執行窗口 | `PERSONA-DAY-DUE-WINDOW-FIX-20261221` |
| [L02](03_LEDGER_MEMORY_OPS_TASKS.md#l02) | 三個 Agora PnL readers | 仍讀頂層舊欄位（[07#l02](07_REMEDIATION_TASKS_2026-12-20.md#l02)）；`AGORA-PNL-LEDGER-FACTS-READERS-20261221` |
| [L03](03_LEDGER_MEMORY_OPS_TASKS.md#l03) | 同 revision stale event／refusal 排序 | `#8955` merged；原 owner 驗證（[07#l03-l04](07_REMEDIATION_TASKS_2026-12-20.md#l03-l04)） |
| [L04](03_LEDGER_MEMORY_OPS_TASKS.md#l04) | telemetry 第二套帳本重算 | [#8994](https://github.com/ajoe734/pantheon/pull/8994) merged；不重做（[07#l03-l04](07_REMEDIATION_TASKS_2026-12-20.md#l03-l04)） |
| [L05](03_LEDGER_MEMORY_OPS_TASKS.md#l05) | binding 更換的帳本連續性 | 改固定 replay／隔離驗證（[07#l05-l15](07_REMEDIATION_TASKS_2026-12-20.md#l05-l15)）；自然等待移除見 `ACCEPTANCE-NO-NATURAL-WAIT-PROBES-20261221` |
| [L06](03_LEDGER_MEMORY_OPS_TASKS.md#l06) | Paper 風險／submission 流程 | 原 owner 補可重現驗證（[07#l05-l15](07_REMEDIATION_TASKS_2026-12-20.md#l05-l15)） |
| [L07](03_LEDGER_MEMORY_OPS_TASKS.md#l07) | retirement／pause | `paper-parked-decision-superseded` passed；其餘重核（[07#l05-l15](07_REMEDIATION_TASKS_2026-12-20.md#l05-l15)） |
| [L08](03_LEDGER_MEMORY_OPS_TASKS.md#l08) | Memory 三身分隔離 | 沿既有任務核對與驗證（[07#l05-l15](07_REMEDIATION_TASKS_2026-12-20.md#l05-l15)）；不等同 P02 |
| [L09](03_LEDGER_MEMORY_OPS_TASKS.md#l09) | 市場 refresh lease／freshness | `TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221` |
| [L10](03_LEDGER_MEMORY_OPS_TASKS.md#l10) | Intraday 正式交付 | PR #9080 屬 `DEV-FIX-69A8F96939B2BDAD`（`review_approved`）；`INTRADAY-DAILY-RECONCILE-20261111` 亦已 `review_approved`（[07#l10](07_REMEDIATION_TASKS_2026-12-20.md#l10)） |
| [L11](03_LEDGER_MEMORY_OPS_TASKS.md#l11) | retention／RC3 writer 預算 | 12 red + 61 warnings（含 `paper-performance` 529 MB、`search-materialize.jsonl` 60.8 MB）；`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved`（[07#l11](07_REMEDIATION_TASKS_2026-12-20.md#l11)）；`RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221`、`RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221` |
| [L12](03_LEDGER_MEMORY_OPS_TASKS.md#l12) | 交付入口收斂 | 依原 RC1 WP1.6 管線循序續作 |
| [L13](03_LEDGER_MEMORY_OPS_TASKS.md#l13) | 3→5→10→30 Persona 容量 | 路線圖；未量測不宣稱支援 |
| [L14](03_LEDGER_MEMORY_OPS_TASKS.md#l14) | 券商後續能力 | 路線圖；Paper／sandbox／live 分開 |
| [L15](03_LEDGER_MEMORY_OPS_TASKS.md#l15) | 會議／公司行動／結算／風險情境 | 原 owner 補確定性驗證與必要隔離輸入（[07#l05-l15](07_REMEDIATION_TASKS_2026-12-20.md#l05-l15)） |

## 狀態與文件的使用界線

- 交付按 `merged`／`deployed`／`accepted` 分開記錄；需要 hosted 的項目必須附精確版本與實際結果。
- [#8847](https://github.com/ajoe734/pantheon/pull/8847) 與 [#8890](https://github.com/ajoe734/pantheon/pull/8890) 已關閉且未合併；不能把它們當已進 `dev` 的報告。
- 本次文件沿用 `#8946` 工作包與既有 PR `#9091`；沒有建立平行 task JSON、修改任何產品碼或變更 canonical TaskStore 狀態。
- 讀碼確認、TaskStore 快照與未覆核項目已分別標註。之後的 owner 回交要附新證據，不把此日期快照當成永久 live 狀態。
