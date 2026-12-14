# Persona 自主研究工具｜開發規格索引

## 2026-12-14 完整重查

[最新進度、實際接線缺口與交付順序](../PANTHEON_SYSTEM_WIDE_REAUDIT_2026-12-14.md) 以新的原始碼、served 配對及下載驗收結果重新核實；保留已通過子範圍，指出 P3 生產接線與正式 Plugin 鏈尚未完成。12/13 報告及下方舊基準保留作歷史，不取代本次快照或既有 SA／SD。

版本 2.0 · 2026-12-02 · 本文件組基線 `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2`。

## 2026-12-13 進度複核

[全專案進度、證據與後續規劃](../PANTHEON_SYSTEM_WIDE_PROGRESS_AND_PLAN_2026-12-13.md) 更新 Persona／OpenClaw、Research、Memory、Paper、Agora 與前端的實作及驗收狀態，並分列 18:39 詳細稽核與 21:19 發布刷新。Research Worker Gateway 已有 MCP endpoint，P0-B 也已有限定範圍的 hosted 正向驗收；這些不表示全部 OSS worker 或自然循環都已驗收。

下方文件保留原 SA／SD 分工；進度報告不取代 TaskStore 或各領域正式契約。

**核心修正：Pantheon 已有 OSS 與研究 Adapter；本案只補 Agent-facing 的薄 MCP 整合，不重做行情、統計、回測、定價或 ML/RL 引擎。** 詳見 [README](README.md)。

| 文件 | 用途 |
|---|---|
| [01 SA](01_SA_PERSONA_TOOL_AUTONOMY.md) | Persona 自主研究、能力缺口分類與權責 |
| [02 SD](02_SD_PERSONA_TOOL_AUTONOMY.md) | OSS / Adapter / Gateway / MCP / OpenClaw 現況及目標架構 |
| [03 Prompt](03_PROMPT_SPECIFICATIONS.md) | 自主研究、工具選擇、求助及學習 |
| [04 Contracts](04_CAPABILITY_AND_TOOL_CONTRACTS.md) | Snapshot、request、tool invocation、owner receipts |
| [05 Security](05_SECURITY_AND_GOVERNANCE.md) | MCP、secret、tenant、activation、revoke |
| [06 Execution Tasks](06_EXECUTION_TASKS.md) | P0–P3、TOOL-DEV-A/B、OSS-A 派工 |
| [07 Tests](07_TEST_AND_ACCEPTANCE_PLAN.md) | 真實 OSS 呼叫、Research readback、清理驗收 |
| [08 Cleanup](08_MIGRATION_AND_LEGACY_CLEANUP.md) | 遷移及刪除被取代程式 |
| [09 Deployment](09_DEPLOYMENT_AND_ROLLBACK.md) | 部署、觀測與回滾 |
| [10 Runtime](10_RUNTIME_SEQUENCES_AND_STATE_MACHINES.md) | subagent、request、grant、invoke 狀態 |
| [11 Tool Catalog](11_TOOL_CATALOG_AND_CONNECTOR_ONBOARDING.md) | 既有 OSS tool mapping 與薄 MCP facade |
| [12 Strategy Workflow](12_STRATEGY_WORKFLOW_AND_ARTIFACT_LINEAGE.md) | 新假說與正式 Experiment 分流 |
| [13 Traceability](13_TRACEABILITY_RACI_AND_RELEASE_GATES.md) | 需求、owner、release gates |
| [14 Baseline](14_BASELINE_UNKNOWNS_AND_PREIMPLEMENTATION_CHECKLIST.md) | OSS / Gateway / MCP 實際可用度 |
| [P2-A](tasks/P2_MARKET_DATA_AND_RESEARCH_TOOLS.md) | 既有 Source/Research API 的薄工具綁定 |
| [P2-B/C](tasks/P2_SANDBOX_AND_EXPERIMENT.md) | 既有 OSS adapter/worker 的 MCP facade |
| [TOOL-DEV-A](tasks/TOOL_DEVELOPMENT_INTAKE.md) | 缺口分類與既有 supervisor/autoworker 接件 |
| [TOOL-DEV-B](tasks/TOOL_DELIVERY_AND_RESEARCH_ACCEPTANCE.md) | 可重用 wrapper/adapter 交付與原 Persona 驗收 |
| [OSS-A](tasks/OSS_UPGRADE_COMPATIBILITY.md) | OSS 版本與相容性週期檢查 |

## 2026-12-02 歷史基線狀態

以下記錄原規格修訂時的觀察，不作為目前部署或驗收狀態；最新查核見上方 2026-12-13 報告。

- P0-A/B 有 evidence，但普通 Persona Tool Search/subagent 與 P0-B positive path 尚未全部 accepted。
- 當時 Research Worker Gateway 是 REST service，尚無 MCP protocol endpoint；BFF MCP registry 是 metadata，不是 runtime connection。MCP endpoint 的後續實作見 2026-12-13 報告。
- Qlib/vectorbt/statsmodels/QuantLib 等有 adapter/worker，但多個 worker 在 Gateway registry 為 deferred；不得當成已啟用。
- P2 的首要任務是薄 wrapper / facade 映射既有 owner APIs，逐項遵守 OSS activation gate。
- TOOL-DEV-A/B 僅在缺 reusable facade/adapter/OSS capability 時啟動，不取代既有 OSS integration。
