# 基線查核與未決事項｜既有 OSS / MCP 實際可用程度

版本 2.0 · 2026-12-02 · 基線 `69c00cf5eae7564b4875210ba7c7ae0daf7e10a2`。

## 已證實

1. `services/persona/oss_runtime.py` 有統一 PersonaOSSRequest/Result 和 OSS dispatch，支援元件清單包括 OpenClaw、DSPy、Imitation、TRL、Qlib、vectorbt、statsmodels、QuantLib、FinRL、RLlib、Ray Tune、MLflow、W&B、LEAN handoff。每個 _run_* 需再查 backend 與 artifact owner；該檔案不是 MCP server。
2. Research Worker Gateway 是 FastAPI REST，提供 capabilities、jobs、job status、cancel。其 worker registry 將 Qlib、FinRL、RLlib、Ray Tune、vectorbt、statsmodels、QuantLib 等標為 deferred；安全 dispatch 預設 stub/handoff_only/manual。Production / paper / canary / live 仍 fail closed。
3. BFF MCP registry 已有 research-worker-gateway server metadata 及 Qlib、vectorbt、FinRL、QuantLib descriptors，但目前這些 JSON 不證明 OpenClaw runtime 已配置該 MCP server。
4. P0-A managed-dev probe（2026-12-02）顯示普通 Persona effective tools 仍為 read + memory_recall + mental_model_read + proposal_submit；Tool Search 未配置，subagent spawn 因 persona allowlist 被阻擋，Gateway MCP 未配置。Research child 未 provision。Consultation deny-all 已驗證。
5. P0-B evidence 說明 pinned OpenClaw Gateway RPC 沒有 per-tool JSON schema/schema digest/plugin version，因此 production capability snapshot positive path fail-closed；不得以 adapter 常數合成。
6. OpenClaw pin 為 2026.7.1 / commit 2d2ddc43，gateway/adapter runtime version match 的 probe 已通過；但這不等於 Tool Search/MCP/subagent 已對普通 Persona 啟用。

## 開工前逐一確認

- hosted gateway/adapter images、OpenClaw version、runner、profile revision。
- P0-B runtime schema identity prerequisite 的正式解法及 exact evidence。
- BFF MCP registry endpoint 是否連到實際 protocol server；目前不要推論。
- Research Worker Gateway 是否 hosted deployed、persistence backend、auth principal、production adapters flag、offline gate。
- 每個 OSS worker activation flag、preflight、data proof、真實 backend、service consumer。
- OSS runtime 的每個 component 是否 fixture/offline/real backend，是否有正式 owner readback。
- Source API 的 tenant/data entitlement/PIT/manifest readback。
- MCP SDK/transport 與 OpenClaw pinned runner 的實際相容性。

## 禁止誤判

- Python import 成功 ≠ Agent 可呼叫。
- OSS package installed ≠ worker activated。
- worker registry entry ≠ production ready。
- BFF tool descriptor imported ≠ MCP server handshake。
- MCP list_tools 成功 ≠ invocation authorized。
- invocation completed ≠ Research artifact persisted/readback。
- Research artifact ≠ StrategySpec approved。
- StrategySpec approved ≠ paper/live enabled。

所有 unknown 都要保留 unknown，列出 owner、解鎖條件與下一個驗收證據。
