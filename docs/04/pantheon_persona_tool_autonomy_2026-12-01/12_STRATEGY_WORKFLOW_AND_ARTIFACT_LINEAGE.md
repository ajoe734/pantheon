# Strategy Work Workflow 與 Artifact Lineage｜從假說到可重現策略研究

版本 1.0 · 2026-12-01 · P2 核心業務流程補充。

## 1. 兩條不同的研究路徑

新假說尚未有核准 StrategySpec 時，不能偽造正式 ExperimentTask 的核准前提；它可以做探索原型並產出可審查 evidence bundle。已有已核准 immutable StrategySpec 時，才可以走正式 Research ExperimentTask/Run。

Hypothesis → Capability gap analysis → OpenClaw native discovery/describe → authorized data → sandbox prototype/statistics → exploratory backtest/counterfactual → Research Evidence Bundle → independent review/red-team → StrategySpecSeed → Seed Review → StrategySpec validation/approval → immutable approved StrategySpec → formal ExperimentTask/Run → existing admission/governance gates → paper pool trial → telemetry/postmortem/memory/harness experience → next OODA.

## 2. 各階段責任與產物

| 階段 | Persona/OpenClaw 可做 | 既有 owner 必須做 | 產物與通過條件 |
|---|---|---|---|
| Hypothesis | 寫機制、標的、預測方向、regime、反證及失效條件 | OODA 保存上下文與來源引用 | hypothesis ref、時間戳、可否證預測 |
| Capability gap | 判斷需要行情、事件、計算、統計、回測、定價等能力 | Persona snapshot owner 提供自身有效能力；資料 owner 提供授權邊界 | gap statement、已試替代 |
| Discovery/describe | native Tool Search 找已授權工具，describe schema、成本、限制 | OpenClaw effective policy 過濾；connector owner 管可信目錄 | tool ID、server identity、schema digest、runner、profile revision |
| Request/onboarding | 提交缺口及驗收需求 | Governance 核准；connector 維運審來源、secret、網路與版本；profile owner 更新 | request、decision、revision、runtime readback |
| Data acquisition | 選資料集、期間、point-in-time 要求 | Source/Data owner 驗 tenant、license、entitlement、freshness、PIT、calendar、corporate actions | snapshot ref、manifest、as-of、checksum、列數、缺漏 |
| Prototype | sandbox 執行 Python/statistics 或既有 worker；委派反證 | Sandbox owner 控 image、依賴、資源、網路及 workspace 清理 | code hash、env digest、seed、參數、artifact |
| Exploratory backtest | 比 baseline、樣本內外、成本、滑價、成交時點、敏感度及反例 | Research owner 持久化探索結果 | exploratory evidence bundle、結果指紋、限制及反證 |
| Red-team/review | 委派另一 Persona/子代理獨立檢查；必要時 consult_request | Consultation 維持 deny-all 意見流程；reviewer 獨立檢查 | dissent、review disposition、未解問題 |
| Seed candidate | 整理假說與證據 | Interaction/Source guard、Seed Review Inbox、Registry owner 驗 lineage、負面記憶及 schema | seed ID、source refs、intent、redaction、negative-memory |
| StrategySpec | 解釋規則與參數，不自行授予 approval | StrategySpec owner 驗規格、版本、風險及 approval | immutable spec ID、version、checksum、approval |
| Formal experiment | 對已核准 spec 透過 Research owner 建 task/run | Research Authority 驗 approval、dataset、tenant、checksum、idempotency | task ID、run ID、terminal status、artifact ref、readback |
| Admission/paper | 解釋證據與候選 | 既有 gate、risk policy、Registry、Capital/Runtime owners 決定 | admission decision、paper pool revision |
| Learn | 解讀結果並提出 harness/tool preference 更新 | Memory/Harness owners 保存經驗並走 shadow/approval | experience ref、下一輪 OODA readback |

## 3. Research Evidence Bundle 最小 manifest

此為規格欄位，不代表已存在同名 API。P2 實作優先映射既有 EvidenceBundle、Research artifact、ExperimentRun 與 Seed provenance；只有真正缺失才擴充。

| 欄位群 | 最低欄位 |
|---|---|
| Identity | bundle ID、tenant ref、persona ref、parent work ref、created_at、purpose |
| Hypothesis | hypothesis ref、mechanism、universe、prediction、falsification criteria、regime assumptions |
| Capability | tool IDs、publisher/server refs、tool version、schema digest、profile revision、runner |
| Data | dataset ref、provider/source、entitlement/license、as-of、timezone、calendar、corporate-action policy、row count、missingness、content digest |
| Code/environment | code ref/hash、container image digest、language/runtime、dependency lock digest、random seed、parameters |
| Method | train/validation/OOS split、walk-forward design、baseline、cost/slippage/fill assumptions、metrics and units |
| Result | status、metrics、uncertainty、drawdown、turnover、trades、failure cases、counterfactuals、output digest |
| Reproduction | independent replay ref、replayed_at、tolerance policy、difference report、verifier |
| Review | red-team refs、dissent、reviewer disposition、limitations、open issues |
| Lineage | seed candidate ref、StrategySpec ref/version/checksum、approval ref、formal task/run refs |

### Provenance 不可缺漏
- 時間序列策略明確資料可得時間、交易時間、時區、交易日曆及訊號形成／成交時點。
- 公司行動調整資料記錄調整政策；不可將今日回補資料誤當當時可得。
- 樣本內、驗證、樣本外區間須事先固定；參數搜尋空間及試驗次數留痕。
- 費用、滑價、流動性與成交假設版本化；模擬假設須明示。
- 分開報告策略績效、統計可靠性、資料品質、可重現性，不合成 Agent 自評分數。
- 失敗、無訊號、負報酬、無法重現都要形成 evidence。

## 4. Exploratory 與 Formal Experiment 界線

| 項目 | Exploratory research | Formal Experiment |
|---|---|---|
| 假說狀態 | 新構想、尚待審查 | 已核准 immutable StrategySpec |
| 目的 | 探索可行性、反證、資料需求 | 正式評估／複製已批准策略 |
| 寫入 owner | Research evidence / seed candidate owner | Research Experiment Authority |
| 是否可直接進 paper | 否 | 否；仍須 existing admission/governance |
| 必要回讀 | EvidenceBundle / Seed Review | ExperimentTask / ExperimentRun / artifact |

現有 Research Authority 的正式 task/run 入口要求已核准 StrategySpec 與 approval decision。不得為了讓新假說有正式回測 ID 而繞過核准。若 Research owner 尚無探索 evidence 正式寫入入口，P2 在該 owner 內補最小受控入口，不建立第二個 Research service。

## 5. 失敗與重試語義
- 行情無資料、license 不足、資料延遲：停止或縮小範圍，不自動換未核准來源。
- Sandbox timeout/resource limit：保留失敗 receipt，確認 attempt 狀態後再重試。
- 回測 worker 使用 stub/sample 或未設定真實 dataset：標示未驗收。
- 同一 idempotency key 不同內容：409 conflict，建立新工作 identity。
- Worker 成功但 parent 未收到 announce：由 owner receipt 對帳，不能盲目重跑。
- Research readback 不一致：artifact unverified，不進 Seed Review。
- StrategySpec approval 失效或 checksum 不符：正式 Experiment 拒絕。
- 撤權後晚到結果：owner 隔離並重新核對資料讀取權。

## 6. P2 端到端示範
**案例 A：新假說探索**：Persona 自然語句提出動能假說，自行發現行情 MCP、sandbox statistics、backtest tool，取得固定授權資料，建立原型、樣本外與反證，Research owner 讀回 EvidenceBundle，再送 StrategySpecSeed review。此時不得假設已有 approved StrategySpec。

**案例 B：正式策略複製**：選已核准 immutable StrategySpec，驗 tenant、approval、checksum，透過 Research Authority 建立 ExperimentTask/Run，真實 worker 執行並由另一 consumer 回讀。

兩案例都要證明 OpenClaw 無法直接寫 Registry approved、RuntimeBinding、capital、broker、paper/live order。
