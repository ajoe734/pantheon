# 系統分析｜Persona 自主研究與既有 OSS 能力工具化

版本 2.0 · 2026-12-02 · 取代 2026-12-01 版本中將 MCP 視為新研究引擎的描述。

## 1. 產品目標

Persona 是策略研究 owner：自行發現交易假說、識別研究缺口、找尋可用工具、選擇並組合既有能力、判讀證據、尋求其他 Persona／人類協助，必要時提出可重用工具開發需求。Persona 不應只輸出文字建議；它應能在授權範圍內實際調用 Pantheon 已整合的 OSS，完成可重現的研究工作。

Pantheon 已有 Qlib、vectorbt、statsmodels、QuantLib、FinRL、RLlib、Ray Tune 等 OSS adapter / worker。開發目標不是重寫這些元件，而是補足「既有能力 → Agent 可發現的契約 → OpenClaw 可調用 → Research owner 可驗收」的接縫。

## 2. 使用者故事

Persona 發現動能策略在高波動 Regime 表現下降：
1. 形成可否證假說、指定 universe、資料時點、基準與失效條件。
2. 查詢自身 session 的 capability snapshot，使用 OpenClaw native Tool Search 找到已授權工具。
3. 發現可用的 Source/Market Store、statsmodels、Qlib、vectorbt 工具；讀 schema、資料限制、版本、成本及 evidence level。
4. 若工具有權限且 worker 已通過 activation gate，直接呼叫；否則分辨是「缺授權」「worker 尚未啟用」「資料不足」「缺 MCP wrapper」「底層 OSS 沒有能力」。
5. 只需一次計算時使用既有受限研究計算環境；需要共用能力時提交 ToolCapabilityRequest。若缺資料向 Source owner 求助；方法不確定時向其他 Persona／訓練師請教。
6. 取得結果後由 Research owner 保存 dataset/code/env/tool version、參數、輸出與重跑證據。Persona 判斷策略假說成立、被反證或需要下一輪。
7. 若多個研究工作重複需要同一介面，Persona 可提出「新增 MCP wrapper」需求。開發決議核准後，由既有 supervisor/autoworker 開發，獨立 reviewer 驗收，部署後由原 Persona 重跑原案例。

## 3. 缺口類型必須正確分類

| 缺口 | 正確處置 | 不應做的事 |
|---|---|---|
| 已有 OSS / Adapter，Persona 看不到 | 補 Tool Profile、MCP facade / Tool Search binding | 重寫演算法或再建一個研究服務 |
| 已有 MCP tool，但 Persona 無權使用 | 走 P1 capability grant | 直接改 allowlist 或讓 Agent 自行擴權 |
| OSS worker 存在但 activation gate deferred | 走該元件既有 activation task / governance | 將 worker 登錄狀態當成可執行 |
| 有 adapter function，但缺穩定 service/API 契約 | 由 owner 補最小受治理 API，再以 thin MCP wrapper 暴露 | MCP server 直接 import 其他服務內部 Python module，跨越服務邊界 |
| 缺少 MCP wrapper | 新增薄 wrapper，呼叫既有 owner API | 新建行情、統計、回測引擎 |
| 既有 adapter 缺功能 | 原地擴充既有 adapter/worker，保留同一 owner | 另建同功能 adapter |
| 底層 OSS 本身缺功能 | Persona 提供證據與原型；工程端評估既有 OSS 擴充或引入新 OSS | 直接把研究原型當 production tool |
| 原始資料缺漏／授權不足 | 求助資料 owner 或申請資料權限 | 用程式推測不存在的市場事實 |

## 4. 權責

| 責任 | Owner |
|---|---|
| 假說、能力缺口分類、工具選擇、研究結果解讀、求助決策 | Persona |
| 當次 runner tool discovery、MCP client、subagent lifecycle | OpenClaw |
| MCP facade 的 protocol transport 與薄映射 | Research Worker Gateway / 指定既有服務 owner |
| OSS 演算法與資料處理 | 現有 OSS Adapter / Worker owner |
| 資料授權、point-in-time、tenant scope | Source / Data owner |
| Tool Profile、request、grant、revoke | Persona policy owner + Governance |
| 研究證據、正式 Experiment | Research / Experiment owner |
| 工程派工與程式修改 | 既有 supervisor / autoworker / 獨立 reviewer |
| 策略核准、paper/live、資金及交易 | 原 Registry / Governance / Capital / Runtime owner |

## 5. 非目標與硬限制

- 不建立第二套 Dispatcher、Orchestrator、Scheduler、Tool Catalog、Research Engine 或 Backtest Engine。
- 不讓 MCP wrapper 直接連接 broker、capital、RuntimeBinding、paper/live order。
- 不讓 Persona 直接安裝 MCP server、修改 OpenClaw config、取得 secret 或改權限。
- 不把 BFF 的 mcp_servers/mcp_tools 登錄資料當成 OpenClaw 已連線或可呼叫的證據。
- 不把 Research Worker Gateway 的 worker registry entrypoint 當成 production activation。
- 不把 `services/persona/oss_runtime.py` 的矩陣／fixture / offline backend 測試視為所有 OSS 已有 hosted 真實呼叫。
- Consultation agent 保持 deny-all；日常 Persona 的自主研究與 consult_request 不受影響。

## 6. 成功指標

1. 普通 Persona 能在真實 OpenClaw session 找到已核准的既有 OSS tool，且每次調用有 profile revision、runner、server/tool schema digest 與 owner receipt。
2. 一個市場資料能力、一個統計／量化能力、一個回測能力，分別透過薄 MCP 介面呼叫既有 Pantheon owner / OSS adapter，沒有複製演算法。
3. 新假說先形成 exploratory Research artifact；正式 Experiment 僅接受核准 immutable StrategySpec。
4. 工具缺口能分流到 grant、activation、data request、wrapper development 或底層 OSS gap。
5. 工具使用經驗進下一輪 OODA；撤權後舊 session/child 無法調用。
6. 每個實作 PR 都有 Legacy Removal Report，重複程式與失效路徑確實刪除。
