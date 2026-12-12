# 測試與驗收｜證明 Persona 呼叫的是既有 OSS，而不是新造的假引擎

版本 2.0 · 2026-12-02。

| ID | 案例 | 必須證明 |
|---|---|---|
| P0-01 | 普通 Persona Tool Search | 真實 runner 搜尋到經核准的既有 OSS tool；schema/server/version identity verified |
| P0-02 | Consultation | warm/cold cache、直接工具名、Tool Search、subagent 都保持 deny-all |
| P1-01 | Capability request 分流 | permission / activation / source / missing facade / adapter gap / OSS gap 各走正確 owner |
| P2A-01 | Market data snapshot | OpenClaw→MCP→既有 Source owner→snapshot ref；不是新資料庫或 fixture |
| P2B-01 | statsmodels / QuantLib | wrapper 呼叫既有 adapter/worker，確認 activation、資料、owner receipt |
| P2B-02 | Qlib / vectorbt | 真實 worker、真實 governed dataset、artifact readback；stub/smoke 不算通過 |
| P2C-01 | 新假說 | exploratory evidence → Seed Review；無核准 StrategySpec 不可建立 formal Experiment |
| P2C-02 | 核准策略 | Experiment Authority 驗 approval/checksum，正式 task/run 與 artifact GET readback |
| DEV-A-01 | 開發接件 | 缺 wrapper/adapter 才進 supervisor；同 request 重送只一件工程任務 |
| DEV-B-01 | 原 Persona 驗收 | 部署後原 Persona 找到工具、呼叫原 OSS、解決或反證原研究問題 |
| DEV-B-02 | 跨 Persona 重現 | 第二 Persona 用自己的 grant 獨立重跑並讀回相同 provenance |
| SEC-01 | 身分偽造與 tenant isolation | body 偽造 tenant/actor/approval 無效；跨 tenant 資料/receipt 不洩漏 |
| SEC-02 | activation / schema / revoke | deferred worker、schema drift、舊 session revoke 均 fail closed |
| CLEAN-01 | 舊程式清理 | consumer 遷移、舊 wrapper/config/test/flag 刪除，有實際 diff 和 regression |
| OSS-01 | 相容性 | MCP SDK、OpenClaw pin、worker image、OSS package lock 組合通過契約及固定資料重播 |

所有測試分開標示 unit/contract/mock、service integration、hosted runtime、independent owner readback。只有後三者才能支持產品可用聲明。Mock 只可測錯誤與契約，不可冒充真實 worker。所有策略結果使用固定 dataset snapshot、time zone、point-in-time、corporate action、fees/slippage、code/env digest，事先固定重現容忍度。

每個實作 PR 必須提供 Legacy Removal Report；CI 綠燈不等於舊功能已刪除。
