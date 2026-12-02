# Tool Catalog 與 Connector Onboarding｜重用原生目錄，不建立第二套工具管理中心

版本 1.0 · 2026-12-01 · P0/P1/P2/P3 共用規格。

## 1. 目錄責任邊界

本案不新增 Pantheon 自己的 MCP catalog service，也不複製 OpenClaw 工具目錄。OpenClaw 在當次 run 建立 effective tool catalog；Pantheon 只提供治理所需的能力摘要、授權決議、connector 信任登錄及歷史證據引用。

| 資訊 | 唯一權威 | Persona 可見範圍 |
|---|---|---|
| 當次 OpenClaw/plugin/MCP/client tool 清單與 schema | OpenClaw runtime effective catalog | 當次 runner 已允許的工具 |
| Persona Tool Profile、purpose、scope、revision | 既有 Persona Policy/profile owner | 自身 session 綁定的摘要與 revision |
| Governance approval/revoke | Governance | 自己提出 request 的可公開狀態 |
| Connector publisher、來源、artifact/version digest | 現有整合維運與供應鏈流程 | 已審核公開描述，不暴露 secret 或內網 URL |
| 資料與研究產物 | Source/Research owner | 依資料權限讀取的 dataset/artifact refs |
| 工具成本與品質 | 真正產生 invocation/billing/experiment 的 owner receipts | Persona 私有聚合經驗，不讀其他租戶原始紀錄 |

Capability snapshot 是有時間戳的唯讀投影，不是 catalog 真相。

## 2. Tool descriptor 最小欄位

| 欄位 | 說明 | 來源與規則 |
|---|---|---|
| tool_id | 有 namespace 的唯一識別 | OpenClaw effective catalog；禁止同名覆蓋 |
| source_kind | openclaw/plugin/mcp/client/pantheon_broker | Runtime |
| publisher_ref、server_id | 發布者及已審核 server 身分 | 維運登錄；不使用模型自述 |
| tool_version、schema_digest | 工具版本與輸入輸出 schema digest | 發布來源及 runtime describe |
| summary、capability_tags | 能力摘要、用途與限制 | 維運審核後供搜尋 |
| input_schema_ref、output_contract_ref | 輸入輸出格式 | Runtime describe 或 owner contract |
| data_classes、data_scope | 可處理資料類型及範圍 | Data owner/grant |
| effect_class | read-only、sandbox compute、research write、external side effect | Pantheon owner 分類；不由 tool annotation 自行宣告 |
| network_class、sandbox_class | 網路出口及隔離級別 | 部署與執行環境證據 |
| cost_model、quota_ref、latency_observation | 費用單位、額度與實測延遲 | Billing/owner receipt；無證據 unknown |
| availability_state | available/degraded/unavailable/unknown | 即時 probe，帶觀測時間 |
| approval_state、effective_scope_ref | 核准狀態與 grant 引用 | Governance/profile owner |
| evidence_refs、last_verified_at | 版本、相容性、資安、品質證據及最近驗證時間 | Owner receipts |

## 3. Discovery、request、enable、invoke 分離

1. Discover：Agent 用當次 runner 原生 Tool Search 找有效目錄。
2. Understand：Agent describe 候選，取得 schema、資料範圍、作用、成本及限制。
3. Assess：Agent 對照假說，說明必要能力、替代方案及預期產物。
4. Request：無合適工具時走 P1 ToolCapabilityRequest。Agent 不提供安裝命令、私有 endpoint、secret 或 profile patch。
5. Onboard：只有維運 owner 能核驗供應商、來源、授權、server binary/image、transport、network egress、版本及 schema。
6. Enable：Governance 核准具體 capability/version/scope/expiry，既有 profile owner 套用 revision 並讀回 Gateway。
7. Invoke：OpenClaw 正常 policy 與工具 owner 再驗；每次調用附 session、purpose、tenant、profile revision、idempotency 與 budget。
8. Evaluate/Retire：P3 經驗提出偏好或退役建議；Governance/維運 owner 決定，profile owner 撤權及清除配置。

## 4. Connector onboarding 檢查清單

| 順序 | 必查內容 | 拒絕條件 |
|---|---|---|
| 來源 | 官方 repo/release、publisher、license、維護狀態、CVE、簽章/checksum | 來源不明、license 不可接受、無風險接受的停止維護 |
| 執行方式 | remote MCP 或 stdio；固定 endpoint/image/command；協定版本 | 模型可任意提供 URL、command、redirect 或啟動參數 |
| 網路 | egress allowlist、DNS/IP/redirect 控制、阻擋 metadata/control plane/敏感內網、TLS | SSRF、任意內網存取或無法限制出站 |
| 身分與秘密 | 專用 workload identity、短效 token、audience 限制、rotation | 共用 operator token、agent 可讀 secret、憑證進 prompt |
| 工具行為 | input/output schema、side effect、資料分類、rate limit、成本 | 副作用不明、輸出不可分類、無預算 |
| 資料 | tenant/data ACL、license、地域、保存/刪除、資料權利 | 跨 tenant、超授權用途、無法履行留存規定 |
| 沙盒 | CPU/RAM/disk/process/time/output cap、掛載、網路、清理 | host root、docker socket、任意檔案或未受限網路 |
| 測試 | handshake/list/describe/call、錯誤、timeout、revoke、prompt injection、schema drift、重啟 | 只有 fixture 通過，無真實 server/owner readback |
| 核准 | publisher/server/version/schema digest、scope、owner、expiry、rollback ref、reviewer | 無 owner、撤權或回滾路徑 |

## 5. MCP / Tool Search 特別限制

- OpenClaw Tool Search 的 code bridge 只提供 search/describe/call；不是任意 Node shell，也不應用來安裝套件或開網路。依實際部署版本驗證。
- MCP annotations（例如 read-only/destructive hints）不能取代 Pantheon side-effect 分類與授權。
- MCP resources/prompts 未經核准不得因 server 已連線就自動暴露。
- Schema digest、工具名稱、publisher/server 身分、scope、副作用改變，均需重新評估；不沿用舊 grant 盲目放行。
- 授權以最小 tool/capability 為單位；不因一項研究需求就給整個 server 全部工具。
- 搜尋結果按當次 effective policy 過濾；不得暴露其他 tenant 或隱藏工具名稱。

## 6. 退役與刪除

退役 connector 前查 OpenClaw config、plugin registry、MCP server entry、profile references、active sessions、pending subagents、Research artifacts、secret mounts、network allowlists、monitoring jobs 及 docs。依序停止新工作、撤權、處置在途工作、確認舊 session 不能調用、撤除 secret/egress、刪除設定及無消費者 adapter。保留不含 secret 的歷史版本與 artifact provenance。工具從目錄消失不代表可刪除歷史研究產物。

## 7. 驗收案例
- 搜尋到已撤權工具：受控狀態可見，invoke 被拒。
- MCP 回傳 readOnlyHint 卻嘗試寫入：owner policy 阻止副作用。
- 新 connector 使用同名工具但 schema digest 不同：不得自動覆蓋舊工具。
- Connector endpoint redirect 到內網 metadata：出站政策拒絕並留 audit。
- 新版工具增加輸出欄位：舊 consumer schema contract 測試阻擋發布。
- 工具從 profile 移除後，舊 session、子代理及重播請求均無法調用。
