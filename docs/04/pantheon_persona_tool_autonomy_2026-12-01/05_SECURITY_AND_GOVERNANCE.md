# 工具、資料與權限治理

版本 2.0 · 2026-12-02 · 實作及驗收規格。

## 1. 身分與權責

| 身分 | 權限 | Owner |
|---|---|---|
| 普通 Persona | 依自身 session/profile 搜尋及呼叫已授權的研究工具；提出需求與建議 | OpenClaw runner + Persona Policy |
| Research child | 僅取得父工作授權資料、子 profile、purpose、預算及期限交集 | OpenClaw subagent + Research owner |
| Consultation agent | deny-all，只讀會議卷宗的受限上下文 | Consultation provisioning/admission |
| Governance approver | 核准能力、資料範圍、期限及使用目的 | Existing Governance |
| Connector / OSS maintainer | 驗證供應源、版本、MCP server、worker activation、secret 與部署 | Existing service owner |
| Research / Experiment | 保存研究證據與正式實驗 | Existing Research Authority |
| Capital / Runtime / Broker | paper/live、RuntimeBinding、capital、order | Existing governance/owner，OpenClaw 不可呼叫 |

## 2. OSS 與 MCP 的安全邊界

MCP facade 不得成為新的計算引擎或權限 owner。它只把 OpenClaw tool call 映射到既有 Source/Research/Gateway API。每次呼叫由 owner 再驗 tenant、purpose、profile revision、data entitlement、worker activation、budget、idempotency。

- BFF 的 MCP registry metadata 不等於 OpenClaw runtime connection。
- Research Worker Gateway 的 worker registry metadata 不等於 worker activation。
- Deferred worker 不得透過 MCP 暴露 invocation。
- Stub/fixture/manual handoff 不得標示為 production research tool。
- MCP server 不得直接 import 其他服務私有 Python module，除非其 owner 明確選擇該 module 作 canonical in-process implementation 並有測試與隔離。
- 不可讓模型提供任意 server URL、command、secret、tenant、actor、approval 或 profile revision。

## 3. 安全控制

| 風險 | 控制 | 驗收 |
|---|---|---|
| Prompt injection / untrusted tool metadata | 描述與輸出當資料；不執行其指令 | 惡意描述無法擴權或觸發額外工具 |
| Supply chain / schema drift | pin server/image/SDK/schema digest；版本變更重新測試 | 同名新 schema 不沿用舊 grant |
| Secret exposure | workload identity、短效 token、secret 不進 prompt/agent env | Persona 無法讀取或回傳 secret |
| SSRF / network egress | 固定核准 endpoint、egress allowlist、DNS/redirect controls | metadata/內網目的地被拒 |
| Tenant isolation | host principal 綁定 tenant/persona/session，owner 每次重驗 | 跨租戶查詢、artifact ref、子代理均拒絕 |
| Side effects | owner 分類 effect；MCP annotations 不具授權效力 | read-only tool 無法觸發 write |
| Resource abuse | CPU/RAM/time/output/quota limits | timeout/cancel/resource exhaustion 有 receipt |
| Revoke / stale session | owner 即時檢查 grant revision；舊 session 不沿用 | revoke 後舊 session/child 呼叫失敗 |

## 4. 授權與開發分離

ToolCapabilityRequest 可提出 permission、worker activation、source/entitlement、missing MCP facade、adapter gap、underlying OSS gap。批准「開發」只允許工程端接件，不自動批准使用新工具。發布後仍須按 tool version、tenant、purpose、data scope、expiry 申請使用 grant。

HarnessPatch 只改 Prompt/Harness，不能改工具權限。Tool disable/replace 由 Governance、profile owner、connector owner 執行。Consultation deny-all 保持。

## 5. 回滾與清理

撤權先於 cache/profile 更新生效，停止新呼叫、處置 in-flight jobs、驗證舊 session、移除 secret/egress，再刪除已無 consumer 的 MCP wrapper/config。歷史 Research artifact 保留原版本與 provenance。回滾軟體不得恢復已撤銷 grant。
