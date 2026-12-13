# Strategy Work Workflow 與 Artifact Lineage｜由 Persona 選用既有 OSS 完成研究

版本 2.0 · 2026-12-02。

## 1. 研究流程

Hypothesis → capability gap classification → OpenClaw native Tool Search → map to existing Pantheon owner/OSS → check grant + worker activation + data entitlement → call thin MCP facade → existing Adapter/Worker executes OSS → Research owner persists evidence → independent readback/replay → red-team/consultation → StrategySpecSeed → Seed Review → approved immutable StrategySpec → formal ExperimentTask/Run → existing admission/governance gates → paper pool trial → telemetry/memory/harness experience.

## 2. 能力缺口分類優先序

| 發現 | Persona 下一步 |
|---|---|
| 有工具且已授權、worker activated | 直接呼叫並驗 owner receipt |
| 有工具但未授權 | ToolCapabilityRequest: existing_tool_permission |
| OSS/worker 存在但 deferred | ToolCapabilityRequest: worker_activation；等待該元件原 activation gate |
| Source 不足或無 entitlement | 求助 Source/Data owner |
| OSS/Adapter 有能力但沒有 Agent-facing MCP | missing_mcp_facade；優先薄 wrapper |
| Adapter 缺少既有 OSS 的必要操作 | adapter_gap；交原 adapter owner 擴充 |
| OSS 本身缺少功能 | underlying_oss_gap；先 prototype、評估擴充或新 OSS |
| 只需一次性分析 | one_off_research_compute；不建立永久工具 |

## 3. 研究工作責任

| 階段 | Persona/OpenClaw | 既有 owner |
|---|---|---|
| Hypothesis / method | 定義機制、預測、反證、基準 | OODA 保存上下文 |
| Discovery | 搜尋、describe、比較既有 OSS mapping | OpenClaw 提供 effective catalog；owner 提供 activation/scope |
| Data | 指定 point-in-time、欄位、期間 | Source/Data owner 提供授權 snapshot |
| Compute | 呼叫已啟用 Qlib/statsmodels/QuantLib/vectorbt 等 | Adapter/Worker 執行既有 OSS |
| Evidence | 解讀結果、反證、要求重跑 | Research owner 保存 artifact/receipt |
| Seed/Spec | 整理候選策略 | Seed Review/StrategySpec owner 審查 |
| Formal Experiment | 提出重驗需求 | Research Authority 僅接受已核准 immutable StrategySpec |
| Paper/Live | 只提供研究意見 | 原 Registry/Risk/Capital/Runtime owners 決定 |

## 4. Evidence lineage

每個研究 artifact 應記錄 hypothesis ref、tool ID、underlying OSS、adapter/worker version、MCP server/schema digest、OpenClaw runner、profile revision、dataset snapshot/entitlement/as-of、code/env digest、parameters/random seed、method、cost/slippage/fill assumptions、metrics、failure cases、reproduction run、reviewer dissent、seed/spec/approval refs。缺欄位標 unknown，不可由 Agent 自行填造。

## 5. Exploratory vs Formal Experiment

新假說可用既有受限 OSS adapter/worker 產出 exploratory evidence；不代表正式 Experiment。正式 Experiment 仍需已核准 immutable StrategySpec、approval decision、tenant、dataset、checksum、idempotency，沿用 Experiment Authority。兩條路徑不能共用一個假造的 status。

## 6. 失敗處理

Worker deferred、source denied、schema mismatch、budget exceeded、stub backend、owner readback failure 都要有不同狀態。不可改用未核准資料源、不可把 stub output 當結果、不可盲目重送已成功的 job。工具正確執行但策略假說被反證，仍是有效研究成果。
