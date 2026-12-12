# 系統設計｜既有 OSS、Pantheon Adapter、MCP 與 OpenClaw 的整合

版本 2.0 · 2026-12-02 · 基線 `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2`。本文件修正舊版 P2 將 Market Data MCP、Sandboxed Python、Backtest 當成新引擎開發的問題。

## 1. 正確分層

```mermaid
flowchart TD
  P[Persona Agent] --> OC[OpenClaw native Tool Search / MCP client]
  OC --> MCP[既有服務內的 thin MCP facade]
  MCP --> OWNER[既有 Pantheon owner APIs / Adapter contracts]
  OWNER --> OSS[Qlib / vectorbt / statsmodels / QuantLib / FinRL / RLlib / Ray Tune]
  OWNER --> DATA[Source Ingestion / Market Store / governed datasets]
  OWNER --> EXP[Research / Experiment Authority]
  EXP --> SEED[StrategySpecSeed / Registry / Governance]
```

MCP 層只做協定呈現、輸入驗證、session principal 映射、授權再檢查、呼叫既有服務、回傳 owner receipt。它不實作因子演算法、行情儲存、統計模型、回測或模型訓練。

## 2. 已證實的程式基線與限制

| 現有元件 | 可證實內容 | 不能推論 |
|---|---|---|
| `services/persona/oss_runtime.py` | 有 PersonaOSSRequest/Result 與 dispatch，列出 Qlib、vectorbt、statsmodels、QuantLib、FinRL、RLlib、Ray Tune、DSPy、TRL、MLflow/W&B 等工作流 | 不代表每項在 hosted 可執行；須檢查 _run_* 實作、fixture、offline backend、真正 worker、owner persistence |
| `services/research-worker-gateway/main.py` | FastAPI REST：`/api/research-worker-gateway/capabilities`、jobs、job status、cancel；有 worker registry、idempotency、safe dispatch policy | 它目前不是 MCP protocol server；不代表已開啟 production workers |
| Research Worker Gateway policy | production workers 包含 Qlib、FinRL、RLlib、Ray Tune、vectorbt、statsmodels、QuantLib 等，但 registry 狀態為 deferred；標準 safe dispatch 僅 stub、handoff_only、manual；production/paper/canary/live fail-closed | registry 有 entrypoint 不等於 activation approved；offline gate 也要單獨核對 |
| BFF `mcp_servers.json` / `mcp_tools.json` | 有 Research Worker Gateway server metadata 與 Qlib/vectorbt/FinRL/QuantLib tool descriptors，狀態 imported/registered | 這是 BFF catalog metadata，不是 OpenClaw MCP connection、server handshake 或 Persona invocation |
| OpenClaw Persona Tool Broker | 現有工具為 memory recall、mental model、proposal submit、capability snapshot；deny-first、purpose/run binding | 不是研究 OSS tools 的 broker；不要把研究呼叫塞進錯誤的 broker purpose |
| P0-A live evidence | 2026-12-02 managed-dev：OpenClaw 2026.7.1；一般 Persona tool surface 尚未配置 Tool Search，spawn 被 allowlist 阻擋；Gateway MCP 未配置；research child 未 provision。Consultation deny-all 已驗證 | 上游支援功能不代表部署可用 |
| P0-B evidence | production capability snapshot positive path 因 pinned Gateway 的 effective/catalog RPC 不提供 per-tool schema/digest、plugin version 而 fail-closed | 不能以 adapter 常數合成 runtime schema/digest |

證據：
- [OSS runtime](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/services/persona/oss_runtime.py)
- [Research Worker Gateway](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/services/research-worker-gateway/main.py)
- [MCP server catalog](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/services/control-plane/bff/data/mcp_servers.json)
- [MCP tools catalog](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/services/control-plane/bff/data/mcp_tools.json)
- [P0-A live probe](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/docs/deployment/evidence/PERSONA-TOOL-P0-A-20261201/live_probe_summary.json)
- [P0-B evidence](https://github.com/ajoe734/pantheon/blob/69c00cf5eae7564b4875210ba7c7ae0daf7e10a2/docs/deployment/evidence/PERSONA-TOOL-P0-B-20261201/evidence.json)

## 3. MCP facade 的落點

**優先選擇：在既有 Research Worker Gateway 內增加受控 MCP protocol surface，或在確認其部署限制後以同一 owner 維護的薄 sidecar 實作。** 不先新增另一個研究服務。實作前由 P2-A 比較：
- 同一 FastAPI app 可否以官方 MCP Python SDK / FastMCP 的受支援 ASGI transport 掛載，且不影響既有 REST API、health、auth、persistence posture。
- 若 SDK/transport 或部署生命週期不適合同進程，是否需要同一 owner 管理的 sidecar；sidecar 只做 MCP-to-existing-REST proxy，不持有第二份 worker registry、job store 或治理資料。
- OpenClaw pinned 版本與 MCP transport/protocol compatibility 是否通過真實 handshake/list/call。
- MCP server 只能呼叫既有 owner API；禁止跨服務 import 內部 Python module，禁止繞過 activation gate。

SDK 選擇：若需要 Python MCP server，優先官方 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)（其高階 server API 可用 FastMCP）；不要因為 FastMCP 是另一個專案就再引入第二個 framework。只有需要從多個既有 OpenAPI 快速生成工具時才評估獨立 FastMCP OpenAPI integration。最終版本由 OSS-A 及實際 OpenClaw pinned runner 相容性測試決定。

## 4. Tool contract 應按既有 owner 能力映射

| Agent-facing capability | 既有 owner / OSS | MCP wrapper 責任 | 啟用前置 |
|---|---|---|---|
| `market_data.get_snapshot` | Source Ingestion、daily-bars store、governed_market_dataset | 轉呼叫既有資料讀取 API；要求 as-of、資料授權、snapshot manifest | source provider/license/PIT 與 tenant read grant |
| `quant_research.run_alpha` | Qlib adapter / worker | 驗證既有 Qlib request schema、呼叫 worker owner、回傳 artifact ref | Qlib activation/preflight 及 production dataset proof |
| `quant_research.run_diagnostics` | statsmodels adapter / worker | 映射 cointegration、VAR/VECM、regime diagnostics 已實作操作 | statsmodels activation criteria |
| `pricing.run_analytics` | QuantLib adapter / worker | 映射 option pricing、Greeks、fixed-income analytics | QuantLib activation criteria 與 governed market snapshot |
| `backtest.run` | vectorbt adapter / worker | 映射既有 backtest config、呼叫 worker、回傳 run/artifact | vectorbt activation criteria、真實 governed dataset |
| `ml.train_policy` | FinRL / RLlib / Ray Tune | 僅映射已啟用的訓練工作流；不把訓練當作 paper/live admission | 各自 activation gate 與研究資源預算 |
| `experiment.read_result` | Research / Experiment Authority | 讀取 task/run/artifact 狀態；不建立未核准 formal task | 正式實驗必須核准 immutable StrategySpec |

以上是語意分組與建議 tool name，不代表現有 MCP tools 已存在。實作必須逐項對照 worker entrypoint、adapter schema、activation proof 與 owner readback；不支援的功能不得宣告。

## 5. 呼叫流程

1. OpenClaw Tool Search 找到本 session 可見的 tools。
2. Persona describe tool schema，對照假說需要的輸入、輸出、限制、費用與 evidence level。
3. MCP façade 從已驗證 Gateway/session principal 取得 tenant、persona、run、purpose、profile revision；不信任模型提供的 tenant_id、actor_id、role、approval 或 server URL。
4. façade 呼叫既有 owner API。Owner 再檢查 grant、資料 ACL、worker activation、預算、idempotency。
5. OSS adapter/worker 執行既有演算法；產物由 Research owner 持久化。MCP 回傳 owner-generated refs，不自行建立第二份 registry。
6. Persona 讀回 artifact，評估結果與反證。正式 Experiment 經既有 Research Authority；新假說走 exploratory evidence/Seed Review。

## 6. 不同 OSS 狀態的呈現

- `implemented_and_activated`：有 worker、activation proof、真實 hosted call 和 owner readback。
- `implemented_but_deferred`：程式存在，但 gate 未開；可顯示待啟用，不能 invocation。
- `adapter_only`：有 Python adapter / workflow，缺正式 service-bound call path；P2 任務要補既有 owner API，不把 import 當 production。
- `catalog_only`：只有 BFF descriptor；不是 runtime MCP tool。
- `stub_or_fixture_only`：只能測 contract，不得用於研究成果驗收。
- `not_implemented`：才考慮新 OSS 或新能力開發。

## 7. 明確不做

- 不建立新的 Market Data database、統計引擎、回測引擎、ML/RL 引擎。
- 不建立與 Research Worker Gateway 平行的 OSS worker registry、job store 或 experiment store。
- 不由 MCP facade 直接 import Qlib/vectorbt/statsmodels/QuantLib library 並自行執行，除非該服務 owner 已正式選擇該進程內 adapter 作為 canonical execution path 並有資源隔離；預設呼叫 owner API。
- 不把 `services/persona/oss_runtime.py` 直接當 MCP server；它是組合入口，須確認其中每個 backend 是否適合跨服務公開。
- 不允許 worker 自行寫 Registry approval、RuntimeBinding、capital、broker 或 live execution。
