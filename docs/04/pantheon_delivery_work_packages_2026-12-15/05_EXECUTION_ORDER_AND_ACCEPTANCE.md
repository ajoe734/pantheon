# 平行執行順序與驗收條件 — 2026-12-20 狀態更新

[總索引](00_README.md) · [進度報告](06_PROGRESS_REPORT_2026-12-20.md) · [修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md)

> 本版取代 12/15 舊的串行順序與「等自然樣本」前置。完整狀態與來源以 [06 報告](06_PROGRESS_REPORT_2026-12-20.md) 的固定版本（`origin/dev` `9dc10d4340`／served BE `b6f50fa84b`＋FE `35dba1958d`）與 2026-12-20T23:58Z live TaskStore 快照為準；實際派工與狀態仍以 `docs/operations/problem-register.md` 與 live TaskStore 為權威。

## 第一批：可並行處理的明確工作

| 工作線 | 原項目／要交付的產物（對應 canonical Task-ID） | 可以開始的依據 |
|---|---|---|
| Persona 工具接線 | P01 補齊 production caller 呼叫 `record_receipts` / `/tool-measurements/receipts`（broker 已附 measurement）；P02 僅缺 `main.py:336` 注入 `tool_experience_writer` 與 `/synthesize` caller（reader 已有 HTTP fallback）；對應 `PERSONA-TOOL-P01-RECEIPT-WIRING-20261221`、`PERSONA-TOOL-P02-EXPERIENCE-WIRING-20261221` | 既有 owner／API 已在，不需重建引擎；共享 controller 檔由同一 owner 協調 |
| Agora 來源 | P06 重用 `services/source_ingestion/connectors/agora_owner.py:1073` 既有 `load_agora_platform_source_desired_state()` 接進 `controller_worker.py`；對應 `AGORA-PLATFORM-SOURCES-LOADER-20261221` | 已有 loader helper 與設定，只在既有 source 管道接線 |
| 帳本讀值 | L02 三個 Agora readers 改讀 ledger facts；對應 `AGORA-PNL-LEDGER-FACTS-READERS-20261221` | #8994 已合併，仍有 reader 缺口；不依賴下一次自然成交 |
| Plugin／Library | F01 正式 release（`FE-PLUGIN-120-RELEASE-CATALOG-20261221`、`BE-PLUGIN-120-REGISTRY-RELEASE-20261221`）；G02 mutation budget 差異更新（`AGORA-LIBRARY-SEARCH-DIFF-BUDGET-20261221`） | G01 #9088 已 merged；F01 與 G02 可依各自檔案並行，之後在 F03 合流 |
| Research／補池 | P07／P08 用已合併修正 `#9092`–`#9096` 重驗完整鏈；Evolution 來源缺口由 PR #9099 處理；對應 `RESEARCH-P07-CASE-DEMAND-VERIFY-20261221`、`DISCOVERY-P08-REFILL-CHAIN-VERIFY-20261221`、`FIX-EVOLUTION-OWNER-SOURCES-20261221`（`review`） | 沿原 tasks、固定輸入與完整引用鏈；不能再重做同一修正 |
| 容量／保留 | L11 與原 RC3 owners 處理 12 red + 61 warnings（含 `/data/runtime/paper-performance` 529 MB 61 檔與 `/data/search/search-materialize.jsonl` 60.8 MB）；對應 `RC3-DISTILL-QUEUE-BOUNDED-COMPACT-20261221`、`RC3-WORK-CLAIMS-ORPHAN-MOUNTS-20261221`；`TELEMETRY-14D-PRUNE-KEEPSET-BOUNDED-20261202` 已 `review_approved` | 使用現有保留規則與量測，不以無差別刪資料或擴碟取代 |
| 局部 UI | F05 狀態 mapping（`FE-STRATEGY-HEALTH-STATUS-MAP-20261221`） | 沒有其他產品前置，可獨立修改與驗證 |
| 驗收規格 | 移除自然事件等待 gate，補 deterministic case（`ACCEPTANCE-NO-NATURAL-WAIT-PROBES-20261221`） | 12/20 AGENTS 已定案；不需要再次請 operator 決定同一原則 |

## 第二批：按實際產物合流

| 合流 | 真正前置 | 出口 |
|---|---|---|
| P03 工具治理 | 可追溯 receipts／measurements 與既有治理合約（補 `POST /api/personas/{persona_id}/tool-lifecycle/recommendations` production caller）；`PERSONA-TOOL-P03-LIFECYCLE-PRODUCER-20261221` | recommendation → 決定 → profile revision 的批准／拒絕／重試驗證 |
| P08 合格策略補池 | 同 attempt 的評估、Registry／approval／baseline 引用；目前僅 `persona-6507750312870d03a241` 卡 `stalled:search_only` | 固定合格隔離案例走完註冊／候選／admit／publish／runtime；不合格案例正確停住 |
| F02／F03 Agora journeys | F01 正式 artifact／Registry、包含 G01 的服務版本、G02 必要 budget 修正；另須對齊 `probe:agora-viz-v22-hosted-acceptance` 回報 owner（`20261207`）與 live blocked 任務 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` | 同 served pair 的 10 journeys／13 領域逐列證據 |
| F04 驗收義務遷移 | 原 cases／guards 與現行 runner 的明確對照（`FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221`） | 五項 case／五項 guards 真正被執行，舊 dispatch 不復活 |
| L05／L06／L07／L08／L15 | 原契約、合法 replay／隔離資料及必要身份 | 可重現的帳本、風險、Memory、會議、公司行動、結算矩陣；自然 monitoring 另列 |
| L10 Intraday | PR #9080 屬於 `DEV-FIX-69A8F96939B2BDAD`（已 `review_approved`，待 CI／integrator 合併）；`INTRADAY-DAILY-RECONCILE-20261111` 亦已 `review_approved`；`INTRADAY-HOSTED-ACCEPTANCE-20261111` 仍為 `todo` | 固定 venue／projection／reconciliation replay，精確版本讀回 |

## 不能再使用的假相依

1. L04 不等 L02。L04 #8994 已 merged；三個 Agora reader 是另一個 residual。
2. F01 不再等 G01「寫完程式」。#9088 已 merged；整合驗證才需要包含兩者的精確 served pair。
3. P01–P03 不必先啟用 P05 的全部 OSS。沿既有 broker／owner 能完成自己的接線與驗證。
4. 會議、公司行動、帶持倉換 binding、自然成交不再是唯一結案前置。保留確定性驗證與原權限邊界。
5. 週日沒有新的交易日資料不自動代表 refresh 壞掉；先使用各功能正確的排程與窗口。
6. 顯示新版 /bff/version、Branch CI 綠燈或 supervisor 正常，不能代替產品 acceptance。
7. Storage floor 通過不代表全部 writer 預算通過；12 red（三個超標、五類 orphan、四個量測缺口）與 61 warnings（特別是 `paper-performance` 529 MB、`search-materialize.jsonl` 60.8 MB）仍須原 owner 處理。

## 第三批：退役入口與容量路線圖

- P10（`SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221`，快照為 `blocked`）、G03（`FACTOR-CANCEL-UNIFICATION-G03-20261221`）、P09（`FUNDAMENTALS-GATE-RESIDUALS-P09-20261221`）、R01（`PAPER-SELL-TERMINAL-CI-INVENTORY-R01-20261221`）、L01（`PERSONA-DAY-DUE-WINDOW-FIX-20261221`）依 live TaskStore 續作；F06／#8943／#1241 不重做。
- L09（`TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221`）驗證 refresh 的 lease／恢復與 freshness；實際搬移入口由 L12 原 RC1 WP1.6 承接，避免兩個 owner 同時重寫。
- L12 先讀最新 step／task，不沿 12/15 舊快照直接開 step4d；同一部署切換責任保持串行，其他產品工作可並行。
- P05、G04、L13、L14 依原能力路線圖啟用。30 Persona 的支援需實測，不從 CPU／磁碟餘量推算已交付。

## 回交與結案

每項由原 owner 回交 task／register 索引、PR、固定 SHA、實際執行的 deterministic case、必要 served pair／owner version、資源界線、刪除清單及 residual 歸屬。標示 merged／deployed／accepted；自然觀察放 monitoring，不改寫歷史 failed／skipped。

可以結案的依據是原任務的正確功能已被可重現證明、必要的精確版本服務健康／hosted probe 通過，且剩餘問題已正式承接。文件列出驗收方法不等於驗收已跑；本次文件 PR 沒有修改任何 live 任務狀態。
