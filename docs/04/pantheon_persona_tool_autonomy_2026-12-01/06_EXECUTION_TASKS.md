# Execution Tasks｜既有 OSS 工具化的派工順序

版本 2.0 · 2026-12-02 · 以 dev `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2` 為設計基線。表列是規劃，不代表已派入 TaskStore。

| ID | 前置 | 主責 | 交付 |
|---|---|---|---|
| P0-A | 設計 | OpenClaw/DevOps | 每種 runner、role、環境的實際版本、tool list、Tool Search、subagent、MCP 狀態 |
| P0-B | P0-A | Persona owner | session-bound Capability Snapshot 與 Gateway schema identity positive path；現有 P0-B blocked prerequisite 先解決 |
| P0-C | P0-B | OpenClaw / Persona OODA | 普通 Persona native Tool Search、subagent lifecycle、回件；Consultation deny-all 保持 |
| P1-A/B | P0 | Persona / Governance / Profile owner | ToolCapabilityRequest 分類、批准、profile revision、使用 grant 與 worker activation 分開 |
| P2-A | P1-B + Source owner | Source / Research / Gateway | 將既有 Market Store / governed dataset read API 以 thin MCP tool 暴露；不建新行情服務 |
| P2-B | P1-B + Gateway baseline | Research Worker Gateway owner | 在既有 Gateway 增加受控 MCP façade 或同 owner thin sidecar；只映射已啟用的既有 OSS adapter/worker |
| P2-C | P2-A/B + 各 OSS activation | Research / Experiment | statsmodels/QuantLib/Qlib/vectorbt 依 activation 狀態逐一真實呼叫，保存 Research evidence；正式 Experiment 沿用 Authority |
| TOOL-DEV-A | P1-B | 工程 Bridge / supervisor owner | 缺口分流，只有 missing façade/adapter/OSS gap 才受理正式工程任務 |
| TOOL-DEV-B | TOOL-DEV-A + P2-C | OSS/Research owner | autoworker 交付 thin wrapper/adapter 改善；原 Persona 及獨立 Persona 驗收 |
| P3-A/B/C | P2 | Gateway/Research/Persona/Governance | 使用成本/品質進 OODA；retain/deprioritise/disable/replace 建議及治理撤權 |
| OSS-A | 可與 P0 平行 | OSS/CI maintainers | OpenClaw、MCP SDK、OSS dependencies、worker image、adapter contracts 的週期相容性報告 |

## 任務拆分原則

- P2-A 不是「新 Market Data MCP 服務」；它是 Source owner 既有讀取 API 的 MCP binding。
- P2-B 不是「新 Backtest/Statistics engine」；它是既有 Research Worker Gateway 的 MCP protocol façade。
- P2-C 不可把所有 worker 一次開啟。逐一依 Qlib/vectorbt/statsmodels/QuantLib/FinRL/RLlib 的 activation proof、data proof 和 worker readback 放行。
- TOOL-DEV-A/B 是缺少可重用介面或功能時才啟動，不取代 P2 的既有能力接入。
- 若已有相同 TaskStore 任務，先補 acceptance contract，不重複派工。

每個 task PR 必須列基線 SHA、owner、reviewer、consumer、修改檔案、刪除檔案、service-bound tests、hosted readback、rollback。若新 wrapper 取代舊 wrapper，先遷移所有 consumer 再刪除舊實作。沒有刪除項目也要附全庫引用查核及保留理由。
