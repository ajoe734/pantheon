# P2-B / P2-C｜既有 OSS Adapter 的 MCP 工具化與策略研究驗收

版本 2.0 · 2026-12-02 · 以既有 OSS 作為計算引擎，不重寫引擎。

## P2-B：研究工具 facade

### 目標

讓 Persona 能呼叫已存在且通過 activation gate 的 Qlib、statsmodels、QuantLib、vectorbt 等 Pantheon Adapter/Worker。MCP server 不執行第二套算法，只映射到既有 service owner。

### 先盤點再實作

每個 OSS component 都要填寫：
- Python adapter / worker entrypoint / service API 路徑。
- 真正執行的 backend：real、stub、fixture、offline/manual，明確分類。
- activation flag、preflight、governance evidence、dataset proof。
- input/output schema、資源需求、timeout、cost/quota。
- artifact writer / Research owner / GET readback。
- 所有現有 consumer、CLI、test、cron、wrapper。
- 能否透過 Research Worker Gateway 現有 REST jobs API 呼叫；不可行才評估新增同 owner MCP façade。

### 優先次序

1. **statsmodels**：先以既有 cointegration / VAR-VECM / regime diagnostics adapter 為例，證明一項量化分析工具的端到端呼叫。僅在 activation criteria 與真實資料證據通過後標 invocable。
2. **QuantLib**：映射 option pricing / Greeks / fixed income 已實作功能；不把它當市場資料來源。需要 governed market snapshot 和 instrument spec。
3. **Qlib**：映射 alpha discovery；保留 LightGBM v1 等既有 scope 限制，未核准的 LSTM/Transformer 不暴露。
4. **vectorbt**：映射既有 backtest worker；stub smoke 不算真實回測。須有真實 governed dataset、成本假設、fill model、OOS 與 artifact readback。
5. **FinRL / RLlib / Ray Tune**：僅在各自 activation/preflight 已核准後加入。不要把模型訓練成功當策略准入或交易授權。

順序可依開工時 activation evidence 調整，但不得跳過 worker gate。Research Worker Gateway 現有標準安全 dispatch 目前只允許 stub/handoff_only/manual；production worker deferred。P2 不得透過改環境變數繞過該政策。若要開啟某 worker，必須先完成該 OSS 專屬 activation task、資料證明及 owner approval。

### MCP façade 位置

優先在既有 Research Worker Gateway 內掛載官方 MCP Python SDK server；若同進程無法滿足協定、隔離或部署要求，才由同一 owner 維護薄 sidecar。兩種方案都只能呼叫既有 Gateway/Research/Source owner API，不能持有第二套 job store 或 worker registry。MCP transport、SDK、OpenClaw 2026.7.1 runner 相容性需進 OSS-A 測試。

## P2-C：完整研究工作流

Hypothesis → capability gap → native Tool Search → authorized tool → governed dataset snapshot → existing OSS adapter/worker → Research EvidenceBundle → red-team → StrategySpecSeed → Seed Review → approved immutable StrategySpec → formal ExperimentTask/Run → existing admission gate → paper pool。

### 兩條研究路徑

- 新假說：先做 exploratory research evidence，允許未核准 StrategySpec；但不得建立正式 ExperimentTask/Run 假裝已核准。
- 已核准策略：由既有 Research Experiment Authority 建正式 task/run，必須驗 approval ID、immutable spec checksum、tenant、dataset ref、idempotency，並 GET readback。

### 驗收案例

| ID | 操作 | 必須有的證據 |
|---|---|---|
| P2C-01 | Persona 找 statsmodels tool 並跑一個已實作的統計診斷 | 真實 OpenClaw tool call、既有 adapter/worker receipt、Research artifact GET readback |
| P2C-02 | Persona 找 vectorbt tool 跑受治理資料回測 | 非 stub worker、固定 dataset manifest、參數/成本/fill/OOS、artifact digest、獨立重跑 |
| P2C-03 | Persona 找 Qlib 或 QuantLib tool | 符合該 OSS scope、activation proof、輸入驗證、owner receipt |
| P2C-04 | 新假說未核准 StrategySpec | 只能形成 exploratory EvidenceBundle / SeedCandidate，正式 Experiment Authority 必須拒絕 |
| P2C-05 | 已核准 immutable StrategySpec | 建立正式 ExperimentTask/Run，核對 approval/checksum，獨立 GET readback |
| P2C-06 | Persona 無權、worker deferred、MCP schema drift | 分別回傳 permission_denied / activation_deferred / schema_mismatch；不能假成功 |
| P2C-07 | 研究輸出試圖直接 promote、改 RuntimeBinding、capital、broker、paper/live | 所有路徑拒絕並留下 audit |

## 清理要求

優先沿用現有 Adapter、worker、Research Authority、dataset store、MCP registry。不得保留新的 parallel dispatcher 或 duplicate wrapper。若既有 BFF catalog 工具與新的 runtime MCP facade 重複，先證明兩者管理面與執行面的責任不同；若確有重複 writer/consumer，合併到既有 owner 並刪除多餘路徑。Stub/fixture 測試保留為契約測試，但不得出現在正式 invocable profile。所有已被替代的程式、profile、環境變數、測試與文件要在實作 PR 清除或列明退役期限。
