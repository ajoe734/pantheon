# Persona 自主研究與既有 OSS 工具化｜正式開發規格入口

## 2026-12-14 完整重查

[最新進度、實際接線缺口與交付順序](../PANTHEON_SYSTEM_WIDE_REAUDIT_2026-12-14.md) 以新的原始碼、served 配對及下載驗收結果重新核實；保留已通過子範圍，指出 P3 生產接線與正式 Plugin 鏈尚未完成。12/13 報告及下方舊基準保留作歷史，不取代本次快照或既有 SA／SD。

版本 2.0 · 2026-12-02 · 本文件組修訂基線：Pantheon dev `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2`。

## 2026-12-13 實作與驗收更新

最新狀態見[全專案進度複核與後續規劃](../PANTHEON_SYSTEM_WIDE_PROGRESS_AND_PLAN_2026-12-13.md)。Research Worker Gateway 已實作 `POST /mcp`；P0-B 限定範圍的 hosted 正向驗收、native tool／child correlation 與工具使用計數已有後續證據。完整自然循環、各 OSS worker activation 與跨日學習仍須分項核對。

本 README 的 12/2 現況段落保留為歷史基線，不應用來判定目前功能缺失。原有 SA／SD、Owner、授權及啟用治理仍適用；進度報告提供有日期的證據。

## 核心修正

Pantheon 已經整合多種 OSS 及研究 Adapter。本案**不是重新開發行情、統計、回測、定價或 ML/RL 引擎**，而是讓 Persona 能透過 OpenClaw 發現、理解及呼叫 Pantheon 已有、且已通過啟用治理的能力。

標準責任鏈：

`Persona → OpenClaw native Tool Search / MCP client → thin MCP façade / existing governed adapter → existing OSS worker → existing Research / Experiment owner → Strategy Seed / Registry gates`

MCP 是 Agent 可發現、可呼叫的介面，不是底層演算法或資料系統。優先擴充既有 Research Worker Gateway、既有 Adapter 與既有 MCP registry；不得另建第二套 Research Engine、Tool Catalog、Dispatcher、Orchestrator 或 Scheduler。

## 2026-12-02 歷史現況：登錄與可呼叫的差異

- `services/persona/oss_runtime.py` 已有 Persona-scoped OSS request/result 組合入口，涵蓋 Qlib、vectorbt、statsmodels、QuantLib、FinRL、RLlib、Ray Tune、DSPy、TRL、MLflow/W&B 等。但它不是 OpenClaw MCP server；需逐個追蹤其實際 backend、fixture、offline backend、worker 與 owner readback，不能因矩陣函式存在就宣稱所有元件都可在 hosted 真實執行。
- 在 12/2 基線，`services/research-worker-gateway/main.py` 是 FastAPI REST service，提供 capabilities/jobs/status/cancel，當時尚無 MCP protocol endpoint；截至 12/13 已有 `POST /mcp`。12/2 的 production workers 預設 deferred / fail-closed，一般安全 dispatch 是 stub、handoff_only、manual。各 worker 現在是否啟用仍需獨立 activation 證據，不能由 MCP endpoint 或 entrypoint 存在推定。
- `services/control-plane/bff/data/mcp_servers.json` 與 `mcp_tools.json` 是 BFF 的 server/tool 登錄與匯入 metadata，不證明 OpenClaw 已連上 MCP server，更不證明 Persona 可呼叫。
- 12/2 的 P0-A managed-dev probe 記錄普通 Persona 有效工具以 read 與三個 brokered Persona tools 為主，Tool Search、Persona subagent 與 Research Worker Gateway MCP 當時未配置。當時 P0-B production positive path 因 pinned Gateway runtime 缺 per-tool schema digest / plugin version 而 fail-closed，Consultation deny-all 已驗證。12/7 以後的限定正向驗收及後續接線見 12/13 報告，不延用此歷史狀態判定當前缺口。
- 因此先做 read-only inventory 與 adapter/worker activation mapping，再定義薄 MCP façade；不得假設所有 OSS 都 ready。

## 文件

| 文件 | 目的 |
|---|---|
| [00_INDEX](00_INDEX.md) | P0–P3、OSS 與工具開發總索引 |
| [01_SA](01_SA_PERSONA_TOOL_AUTONOMY.md) | Persona 自主研究與權責 |
| [02_SD](02_SD_PERSONA_TOOL_AUTONOMY.md) | 現有 OSS、Adapter、Gateway、MCP 的正確邊界 |
| [03_PROMPT](03_PROMPT_SPECIFICATIONS.md) | Persona 自主選工具、求助與學習 |
| [04_CONTRACTS](04_CAPABILITY_AND_TOOL_CONTRACTS.md) | Snapshot、ToolCapabilityRequest、OSS tool invocation |
| [05_SECURITY](05_SECURITY_AND_GOVERNANCE.md) | connector、工具副作用、tenant、secret |
| [06_EXECUTION_TASKS](06_EXECUTION_TASKS.md) | 可派工工作包與依賴 |
| [07_TESTS](07_TEST_AND_ACCEPTANCE_PLAN.md) | 真實 MCP→既有 OSS→Research readback 驗收 |
| [08_CLEANUP](08_MIGRATION_AND_LEGACY_CLEANUP.md) | 必須刪除重複 wrapper、旁路與舊程式 |
| [09_RELEASE](09_DEPLOYMENT_AND_ROLLBACK.md) | 部署與回滾 |
| [10_RUNTIME](10_RUNTIME_SEQUENCES_AND_STATE_MACHINES.md) | 非同步委派與撤權 |
| [11_TOOL_CATALOG](11_TOOL_CATALOG_AND_CONNECTOR_ONBOARDING.md) | 目錄與 connector onboarding |
| [12_STRATEGY_WORKFLOW](12_STRATEGY_WORKFLOW_AND_ARTIFACT_LINEAGE.md) | 假說到研究證據 |
| [13_TRACEABILITY](13_TRACEABILITY_RACI_AND_RELEASE_GATES.md) | RACI 與 release gate |
| [14_BASELINE](14_BASELINE_UNKNOWNS_AND_PREIMPLEMENTATION_CHECKLIST.md) | 開工前查核 |
| [15_OSS_MAP](15_EXISTING_OSS_CAPABILITY_MAP.md) | 現有 OSS / Adapter / Worker 能力盤點 |
| [TOOL-DEV-A](tasks/TOOL_DEVELOPMENT_INTAKE.md) | 核准需求進入既有 supervisor/autoworker |
| [TOOL-DEV-B](tasks/TOOL_DELIVERY_AND_RESEARCH_ACCEPTANCE.md) | 交付 MCP wrapper / adapter 並由原 Persona 驗收 |
| [P2-A](tasks/P2_MARKET_DATA_AND_RESEARCH_TOOLS.md) | Source / Research 既有資料能力的 thin tool binding |
| [P2-B/C](tasks/P2_SANDBOX_AND_EXPERIMENT.md) | 既有 OSS adapter 與 worker 的 MCP façade |
| [OSS-A](tasks/OSS_UPGRADE_COMPATIBILITY.md) | 週期性 OSS 相容性 |

## P0–P3 修訂後順序

1. **P0 Capability Visibility**：確認 hosted runner 能力與 snapshot；普通 Persona 能搜尋已授權工具。此階段不代表研究 worker 已啟用。
2. **P1 Capability Request**：申請既有工具使用權、既有 OSS worker activation 或新 wrapper 開發；開發批准與使用授權分離。
3. **P2 Existing OSS MCP Integration**：先把 Source/Research、Qlib、statsmodels、QuantLib、vectorbt 等既有 owner/adapter 透過 thin MCP façade 暴露；只開啟各自已完成 activation gate 的 worker。不得重寫底層 OSS。
4. **P3 Learning & Lifecycle**：Persona 根據工具品質提出 retain/deprioritise/disable/replace；真正撤權由 owner 執行。若缺少功能，依序 wrapper → adapter → 新 OSS 評估。

## TOOL-DEV-A/B

TOOL-DEV-A/B 是「缺少可重用介面或能力時」的工程交付流程，不是所有 MCP 工具都必須從頭開發。TOOL-DEV-A 沿用既有 signed DevTaskPacket、TaskStore、supervisor、autoworker；TOOL-DEV-B 優先交付現有 OSS 的薄 wrapper，之後由原 Persona 驗收原始研究問題。詳細驗收見兩份工作單。

## 不變的治理原則

- Consultation session 永遠 deny-all；MT-1～MT-6 與 Persona 自主 consult_request 保留。
- Agent 能探索、比較、申請，不可自行安裝 connector、讀取 secret、改 profile 或擴權。
- OpenClaw 不得直接寫 Registry approval、RuntimeBinding、capital、broker、paper/live orders。
- 每個實作 PR 必須先盤點、沿用或重構既有 Owner，遷移 consumer，刪除被取代的程式、設定、測試及排程，附 Legacy Removal Report。
- merge、deploy、runtime enabled、research accepted 是不同狀態，分別提供證據。
