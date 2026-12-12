# 需求追溯、責任矩陣與 Release Gates

版本 2.0 · 2026-12-02。

## 1. 核心需求追溯

| ID | 需求 | Execution Task | 驗收 |
|---|---|---|---|
| REQ-001 | 真實 runner/版本/capability probe | P0-A | P0-01 |
| REQ-002 | session-bound capability snapshot | P0-B | P0-01 |
| REQ-003 | 普通 Persona native Tool Search/subagent | P0-C | P0-01/P0-02 |
| REQ-004 | ToolCapabilityRequest 分類與治理 | P1-A/B | P1-01 |
| REQ-005 | 既有 Source API 以薄 MCP tool 暴露 | P2-A | P2A-01..05 |
| REQ-006 | 既有 OSS Adapter/Worker 經 MCP 呼叫 | P2-B | P2B-01..02 |
| REQ-007 | 新假說探索證據與正式 Experiment 分流 | P2-C | P2C-01..07 |
| REQ-008 | 缺 reusable wrapper/adapter 時進既有 supervisor | TOOL-DEV-A | TDA-01..05 |
| REQ-009 | 工程交付由原 Persona/另一 Persona 驗收 | TOOL-DEV-B | TDB-01..05 |
| REQ-010 | 工具成本/失敗/品質進下一輪 OODA | P3-A/B | L01 |
| REQ-011 | revoke/replace/retire | P3-C | L02/SEC-02 |
| REQ-012 | OSS 定期版本與相容性檢查 | OSS-A | OSS-01 |
| REQ-013 | 每個 PR 清理被取代的舊程式 | 全部 | CLEAN-01 |
| REQ-014 | 不新增第二套 Dispatcher/Orchestrator/Scheduler/Catalog/Research Engine | 全部 | Architecture review |

## 2. RACI

| 工作 | R | A | C |
|---|---|---|---|
| P0 runtime probe | OpenClaw integration / DevOps | Gateway deployment owner | Persona/Security |
| P1 request/grant | Persona service + Governance | Governance authority / Persona profile owner | Security |
| P2-A Source MCP binding | Source/Research owner | Data entitlement owner | Gateway/Security |
| P2-B MCP façade | Research Worker Gateway owner | Gateway service owner | OSS adapter owners/OpenClaw/Security |
| P2-C OSS adapter/worker | Existing adapter/worker owner | Research authority | Data owner/Seed Review |
| TOOL-DEV-A | Development Bridge + supervisor | Engineering tooling owner | Governance/Persona |
| TOOL-DEV-B | Autoworker + OSS owner | Service owner | Independent reviewer/Research |
| P3 learning | Persona/Memory/Harness | Persona owner | Risk/Research |
| P3 lifecycle | Governance/profile/connector owner | Relevant policy owner | Security/Research |
| OSS-A | CI/OSS maintainer + component owners | Each component pin owner | Security/Gateway/Research |

## 3. 依賴圖

Design → P0-A → P0-B → P0-C → P1-A/B → P2-A + P2-B → P2-C → P3-A/B/C。
TOOL-DEV-A 依賴 P1-B，可與 P2 平行；TOOL-DEV-B 依賴 TOOL-DEV-A 與 P2-C。
OSS-A 可與 P0 平行；任何 SDK/OpenClaw/OSS pin bump 都走獨立升級 PR。

## 4. Release Gates

- P0：普通 Persona 真實搜尋、snapshot、subagent；Consultation deny-all。
- P1：request→decision→profile revision→runtime readback；開發批准與使用授權分離。
- P2：至少一個 Source tool、一個統計/量化 tool、一個 backtest tool 真正呼叫既有 owner/OSS，非 stub，Research readback 可重現。
- TOOL-DEV：supervisor 唯一任務、autoworker PR、獨立 reviewer、原 Persona 驗收原始案例。
- P3：下一輪 OODA 真正讀取工具經驗；revoke/replace 有效。
- OSS：solver、契約、worker activation、策略 replay、rollback 證據齊備。

## 5. 每個實作 PR 必交

基線 SHA、owner/reviewer、變更檔案與符號、existing implementation inventory、reuse/refactor/replace/delete matrix、consumer migration、Legacy Removal Report、service-bound tests、hosted call/readback、security/revoke、deployment/rollback。Merge 不等於 deployed/accepted。
