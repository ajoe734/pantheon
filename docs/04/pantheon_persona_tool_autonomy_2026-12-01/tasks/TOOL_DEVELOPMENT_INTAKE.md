# TOOL-DEV-A｜Persona 工具缺口分流與既有 supervisor 工程受理

版本 2.0 · 2026-12-02 · 前置 P1-B。此工作單已修正：不是每個缺口都開發新 MCP，也不是從頭建 OSS。

## 1. 先分類缺口，再決定是否開發

Persona 以原研究 work ref 提交 ToolCapabilityRequest，必須先做以下分流：

| 缺口類型 | 交給誰 | 何時進工程開發 |
|---|---|---|
| existing_tool_permission | Governance / Persona profile owner | 不進工程；只申請既有 tool grant |
| worker_activation | 該 OSS owner / activation task | 不進一般 MCP 開發；先完成既有 activation gate |
| source_or_entitlement_gap | Source / Data owner | 先補資料或授權，不寫 wrapper 假裝有資料 |
| one_off_research_compute | 既有 sandbox / OSS adapter | 只產出研究原型與 evidence，不必做 reusable tool |
| missing_mcp_facade | Research Worker Gateway / service owner | 底層 OSS/adapter 已有且可用，只缺 Agent-facing interface 時才開發薄 wrapper |
| adapter_gap | 現有 adapter owner | 優先原地擴充 adapter / worker；不得新增平行 adapter |
| underlying_oss_gap | Research/OSS owner | 證明現有 OSS 無法滿足，先評估擴充既有 OSS，再評估新 OSS |

只有 `missing_mcp_facade`、`adapter_gap`、經批准的 `underlying_oss_gap` 才進入本工作單。

## 2. Persona 需求封包

封包必須含：
- request ID/revision/content digest、tenant/persona/original research work refs。
- hypothesis、capability gap type、已搜尋的 OpenClaw tools/MCP、候選 OSS、既有 adapter/worker refs。
- 已檢查的現有能力與失敗證據。
- 最小工具操作、input/output schema、side effects、資料範圍。
- 測試樣本、正反例、預期結果、可重現原型 ref。
- 預算、timeout、資料授權、有效期限。
- alternatives：既有工具、grant、activation、資料求助、一次性計算。
- 工程完成後由原 Persona 驗收的原始研究案例。

## 3. 工程受理沿用現有機制

Persona 不能直接建 GitHub issue、修改 repository、啟動 worker 或簽署 packet。產品端只保存 request、治理決議與受限狀態。工程端沿用現有 signed DevTaskPacket、Development Bridge、TaskStore、supervisor、autoworker、canonical reviewer 和 exact-head merge 流程。

Supervisor 受理時：
1. 驗 request decision、revision、digest、allowed repo、scope、期限及重複工作。
2. 搜尋既有 adapter、MCP wrapper、OSS activation task、已合併 PR 和 active TaskStore，優先 reuse。
3. 建立唯一工程任務，指定實作 owner、獨立 reviewer、測試及刪除清單。
4. autoworker 在任務工作樹修改既有服務；若只是 wrapper，禁止新增演算法/資料庫/worker。
5. 回寫受限 receipt，讓原 Persona 在自己的研究工作中讀取。

## 4. 併發與恢復

同一 request revision + compatible capability contract 需沿用同一工程任務。不同內容 digest 衝突。封包重送必須重播第一次簽署的原始位元組，不可重新產生 timestamp 假裝相同 packet。工程主機離線時產品保留 pending 狀態；恢復後由既有 supervisor cycle 取件，不新增第二個 scheduler。核准撤回時停止未受理工作；受理後由工程 owner 依既有停止程序處置，不刪共享成果。

## 5. 工程 PR 強制交付

- Existing Implementation Inventory，標明 OSS / adapter / worker / API / MCP registry / runtime profile。
- Reuse / Refactor / Replace / Delete matrix。
- 新增或修改的 MCP tool 必須映射一個已存在 owner API / adapter contract；若沒有，說明為何必須先擴充 owner service。
- 不得把 BFF registry imported 狀態當 runtime ready；必須有 OpenClaw live tool list/call evidence。
- Legacy Removal Report：刪除已被取代 wrapper、profile、config、flag、duplicate worker、test branch；仍保留者列 consumer/owner/退役條件。
- 真實 service-bound test、owner readback、tenant/revoke test、cost/timeout test、rollback。

## 6. 驗收

| ID | 操作 | 通過條件 |
|---|---|---|
| TDA-01 | 有現成工具但缺 grant | 走 P1，不產生工程任務 |
| TDA-02 | Worker deferred | 轉該 OSS activation owner，不新增 wrapper 來繞 gate |
| TDA-03 | 已有 OSS/adapter 但缺 MCP façade | 核准後只產生薄 wrapper 工程任務，映射既有 API |
| TDA-04 | 缺資料/授權 | 轉 Source owner，不能假造資料 |
| TDA-05 | 真的缺 adapter/OSS 能力 | 提供原型、反例及必要性證據，經批准後進 supervisor，重送只一件任務 |
