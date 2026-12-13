# Existing OSS Capability Map｜現有引擎、Adapter、Worker 與 MCP 缺口盤點

版本 1.0 · 2026-12-02 · 基線 `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2`。

## 1. 判讀狀態

- **Code present**：repository 有 adapter/worker 程式。
- **Composed in Persona OSS runtime**：`services/persona/oss_runtime.py` 有 request dispatch mapping。
- **Gateway registered**：Research Worker Gateway registry 有 worker metadata。
- **Activation deferred**：worker 存在但 gateway policy/activation proof 未放行。
- **BFF catalog only**：BFF MCP server/tool JSON 有 metadata；不等於 OpenClaw MCP runtime。
- **MCP runtime verified**：只有真實 OpenClaw session handshake/list/describe/call + owner readback 才能標記。

這些狀態不可合併成單一「已整合」。

## 2. 現有能力盤點

| 能力 | 現有 OSS / Pantheon owner | Repo 可證實現況 | MCP 工作方向 | 主要前置 |
|---|---|---|---|---|
| Market data / PIT snapshot | Source Ingestion、daily-bars store、governed_market_dataset | 有既有 store、snapshot/as-of 驗證；Persona MCP call path 尚未證實 | `market_data.get_snapshot` 薄 wrapper 呼叫 Source/Research owner | source license、PIT、tenant grant、owner API |
| Alpha research | Qlib | Persona OSS runtime 有 Qlib workflow；Gateway worker registry deferred；有 Qlib governance/data proof | `quant_research.run_alpha` 映射既有 Qlib adapter/worker | Qlib activation、production dataset proof、real backend |
| Backtest | vectorbt | Persona OSS runtime 有 vectorbt workflow；Gateway worker registry deferred；governance 要求 draft-only、no live influence | `backtest.run` 映射既有 vectorbt worker | vectorbt activation、真實資料、非 stub、Research readback |
| Econometrics / regime | statsmodels | Persona OSS runtime 有 workflow；Gateway worker registry deferred；治理範圍含 cointegration、VAR/VECM、Markov-switching diagnostics | `quant_research.run_diagnostics` | statsmodels activation、dataset constraints、real output |
| Pricing / Greeks / fixed income | QuantLib | Persona OSS runtime 有 workflow；Gateway worker registry deferred；治理範圍 option pricing、Greeks、fixed-income | `pricing.run_analytics` | QuantLib activation、governed market snapshot |
| RL policy training | FinRL | Persona OSS runtime 有 workflow；Gateway registry deferred；有研究-only / no-order-route constraints | `ml.train_policy`（只限已批准研究操作） | FinRL activation/preflight、compute budget、research-only |
| RL experiments | RLlib / Ray Tune | Persona OSS runtime 有 workflow；Gateway registry deferred | `ml.run_rl_experiment` / `ml.tune` | 各自 activation、resource quota、reproducible output |
| Prompt/model training | DSPy / Imitation / TRL | Persona OSS runtime 有 workflow | 僅 expose 經核准的 training/evaluation task | learning owner、data rights、Harness separation |
| Experiment tracking | MLflow / W&B | Persona OSS runtime 有 adapters；存在 offline/local backends；W&B online sync gate fail-closed | `experiment.read_result` / tracking owner tools | backend mode、credentials、online sync approval |
| Runtime handoff | LEAN | 有 LEAN runtime/bootstrap/handoff contracts | 不屬一般研究 MCP 的直接交易工具；只走既有 handoff owner | existing deployment/strategy gates，永不由 MCP 下單 |

## 3. Gateway / MCP 目前實際邊界

1. `services/research-worker-gateway/main.py` 是 FastAPI REST service，提供 `GET /api/research-worker-gateway/capabilities`、`POST /jobs`、`GET /jobs`、`GET /jobs/{id}`、status、cancel。
2. 它有 safe dispatch：stub、handoff_only、manual。Production worker family 預設 deferred；production/paper/canary/live modes fail-closed。即使 `OFFLINE_GATE_ENABLED`，仍需確認具體 worker、purpose、資料、scope 與 activation evidence，不能靠切換 env 變成正式研究能力。
3. `services/control-plane/bff/data/mcp_servers.json` 的 Research Worker Gateway endpoint 與 `mcp_tools.json` 的 imported descriptors 是 BFF catalog records。必須實測是否存在真正 MCP protocol server、OpenClaw config 是否連線、普通 Persona tool list 是否可見。
4. 因此本案應在既有 Gateway owner 內增設薄 MCP facade（或同 owner sidecar），映射現有 REST/owner APIs；不新增第二個 job store、worker registry 或 experiment store。

## 4. P2 上架狀態矩陣（每項必填）

每個 tool 上架前由 owner 填：
- `adapter_code_present`
- `persona_runtime_composed`
- `gateway_worker_registered`
- `activation_gate_state`
- `real_backend_verified`
- `data_entitlement_verified`
- `mcp_server_identity`
- `mcp_schema_digest`
- `openclaw_runner`
- `profile_revision`
- `owner_job_receipt`
- `research_artifact_readback`
- `independent_replay`

任一必要欄位未知，狀態保持 unknown/deferred，不可列為 invocable。

## 5. 開發決策

- 有 adapter + worker + owner API，只缺 Agent interface：開發薄 MCP wrapper。
- 有 adapter 但無受治理 service API：由原 service owner 補 API，再 wrapper。
- worker deferred：完成原 activation task，MCP 只顯示 deferred。
- OSS 本身沒有能力：先用 sandbox prototype 及對照證據，再交 TOOL-DEV-A；不得直接建立另一個引擎。
- 有既有 MCP tool：沿用，不建重複 wrapper。
- 工具下架：撤權及處理在途工作後移除 wrapper/config，保留 OSS 若仍有其他 consumer。
