# Tool Catalog 與 Connector Onboarding｜以既有 OSS Adapter 為唯一計算來源

版本 2.0 · 2026-12-02。

## 1. 目錄權責

- OpenClaw runtime：當次 runner 的 effective tool catalog、Tool Search、MCP client 和實際 invocation。
- Pantheon Persona Policy / Capability Snapshot：租戶、人格、purpose、profile revision、scope 的治理投影。
- BFF `mcp_servers.json` / `mcp_tools.json`：管理端登錄與匯入 metadata；不是 MCP protocol endpoint。
- Research Worker Gateway：目前為 FastAPI REST capabilities/jobs/status/cancel API；它不是 MCP server。若要 MCP，優先在此既有服務內增加薄 protocol façade，或由同一 owner 維護的薄 sidecar proxy；不得建立第二份 worker registry/job store。
- OSS Adapter / Worker：既有計算能力與 activation gate 的唯一 owner。
- Research / Experiment：唯一研究產物及正式實驗 owner。

## 2. 既有能力優先映射

| Agent-facing capability | 現有 owner / OSS | wrapper 要做什麼 | 前置 |
|---|---|---|---|
| market_data.get_snapshot | Source Ingestion、daily-bars store、governed_market_dataset | 呼叫既有讀取 owner，回傳 point-in-time snapshot/manifest | Source license、PIT、tenant data grant |
| quant_research.run_alpha | Qlib adapter/worker | 只映射已實作的 alpha workflow | Qlib activation + production dataset proof |
| quant_research.run_diagnostics | statsmodels adapter/worker | 映射已實作的 cointegration、VAR/VECM、regime diagnostics | statsmodels activation criteria |
| pricing.run_analytics | QuantLib adapter/worker | 映射 option pricing、Greeks、fixed income | QuantLib activation criteria |
| backtest.run | vectorbt adapter/worker | 映射既有 backtest config / worker | vectorbt activation criteria + governed dataset |
| ml.train_policy | FinRL/RLlib/Ray Tune | 僅映射已啟用的研究訓練操作 | 各元件 activation gate、compute budget |
| experiment.read_result | Research / Experiment Authority | 讀既有 task/run/artifact | formal task 要有 approved immutable StrategySpec |

以上 tool names 是建議語意名稱，不是已存在的 MCP tool 名稱。每一項必須先證明 underlying adapter、worker、activation、真實 call、owner readback。

## 3. 開發順序

1. 盤點 `services/persona/oss_runtime.py` 每個 component 的真實 backend、fixtures、offline backends、source refs、artifact owner；將其當作能力 inventory / composition evidence，不直接暴露整個 dispatcher。
2. 盤點 Research Worker Gateway worker registry、activation flags、preflight、worker entrypoint、REST dispatch policy。Deferred worker 不能透過 MCP 呼叫；須走原元件 activation task。
3. 確認 BFF MCP registry 的 server endpoint、import metadata 與 OpenClaw runtime MCP config 是否為同一實際 server；目前不得假設。
4. 定義最小 tool schemas，一個 tool 對應一個業務能力，不逐一暴露 OSS 內部函式。
5. 使用官方 MCP Python SDK 在既有 Research Worker Gateway 增加受控 MCP façade，映射到該 Gateway 的既有 REST/API/owner service。若需 sidecar，必須證明同進程無法滿足 transport/security/deploy，sidecar 不持有 canonical state。
6. 由 OpenClaw 真實 runner handshake/list/describe/call，核對 session identity、profile revision、schema digest、worker activation 和 owner readback。
7. 把工具版本、SDK、MCP protocol、OpenClaw pinned version 加入 OSS-A 相容性矩陣。

## 4. 禁止的重複實作

- 不新增 market data database、stats engine、backtest engine、ML/RL engine。
- 不從 MCP server 直接 import 其他服務內部 Python modules，跨越 service boundary。
- 不複製 worker registry、job store、Experiment Authority 或 artifact store。
- 不把 BFF registry 的 imported status 當 runtime ready。
- 不把 stub、fixture、offline mock、manual handoff 當 production backend。
- 不因某個 OSS 已安裝就把所有操作開放；以 tool-level、scope-level 最小權限。

## 5. Connector 信任與啟用

外部 MCP connector 必須檢查官方來源、publisher、license、版本/digest、transport、網路出口、secret principal、schema、side effects、tenant/data scope、cost、timeout、revocation、rollback。工具描述及輸出是不可信資料。Agent 可提出 request，不能自行提供任意 endpoint/command/secret。Server/schema/版本變更要重新測試與評估授權。

## 6. 退役

先停止新工作、撤權、處理 in-flight jobs、確認舊 sessions/children 不能呼叫，再撤 secret/egress、刪除設定及無消費者 wrapper。保留歷史 artifact provenance。移除 MCP wrapper 不代表移除 underlying OSS；移除 OSS 也不能先於所有 consumer 遷移。
