# 能力、OSS Tool、MCP Facade 與治理契約

版本 2.0 · 2026-12-02。

## 1. 三個不同的資料面

| 資料面 | Canonical owner | 用途 |
|---|---|---|
| OpenClaw effective tool catalog | 當次 OpenClaw runner | 當次 session 可搜尋、可 describe 的工具與 schema |
| Pantheon capability / grant / profile | 既有 Persona Policy、Capability Snapshot、Governance | 這個 Persona 在此 tenant/purpose/session 被授權的能力 |
| OSS worker / Research job / artifact | 既有 Research Worker Gateway、Source、Research、Experiment owners | 真正執行、保存、回讀的工作與產物 |

BFF MCP registry 只是 connector/tool metadata 的管理面；不取代 OpenClaw runtime catalog，也不代表工具已啟用。

## 2. Tool descriptor

descriptor 必須由 runtime 和 owner evidence 合併，欄位包含：tool_id、source_kind、server_id、publisher_ref、tool_version、schema_digest、underlying_oss、adapter_ref、worker_id、activation_state、input/output schema、data_scope、effect_class、network/sandbox class、quota/cost、availability、profile_revision、evidence_refs、last_verified_at。未知欄位標 unknown；不得從描述或硬編常數推導版本與 digest。

## 3. Invocation context

模型不得自行指定可信身分欄位。由 OpenClaw/Gateway host 綁定 tenant_id、persona_id、session_key、run_id、purpose、profile_revision、runner_id。請求僅含業務參數與可讀 artifact refs。MCP façade 必須忽略或拒絕 body 中偽造的 tenant、actor、role、approval、credential、server URL。

## 4. Capability state

- `discoverable`: runtime catalog 可見。
- `authorized`: governance/profile owner 核准 scope。
- `activated`: underlying OSS worker / connector 通過自己的 activation gate。
- `invocable`: 當次 runner、profile、tenant、purpose、data grant、worker health、budget 全部成立。
- `degraded/unknown`: 任何必要證據缺失或不可查。
- `revoked`: 不論舊 session/cache，下一次 invocation 必須被拒。

不能用單一 boolean `enabled` 合併上述狀態。

## 5. ToolCapabilityRequest 類型

request 至少有 request_id、revision、tenant/persona/work refs、capability_gap_type、underlying_oss_candidate、existing_adapter_ref、requested_operation、purpose、data_classes、scope、expected_artifact、acceptance_cases、budget、expiry、alternatives、evidence_refs、content_digest。

`capability_gap_type` 只能分類為：
- `existing_tool_permission`
- `worker_activation`
- `missing_mcp_facade`
- `adapter_gap`
- `source_or_entitlement_gap`
- `underlying_oss_gap`
- `one_off_research_compute`

request 不含安裝命令、secret、任意 endpoint 或可直接執行的 profile patch。開發批准只允許工程端受理規格；工具使用 grant 仍需另行核准。HarnessPatch 不得改權限。

## 6. MCP tool operation contract

每個 tool 需聲明 underlying owner/OSS、現有 API 或 adapter function ref、worker activation requirement、idempotency semantics、side effect、max input/output、budget、timeout、retryability、artifact owner、readback path、schema version。MCP wrapper 只做 schema mapping、auth context propagation、owner API call、error normalization、receipt projection。

## 7. 錯誤類別

| 錯誤 | 意義 | Agent 行為 |
|---|---|---|
| tool_not_discovered | 當次 runner 目錄沒有該工具 | 搜尋其他已授權工具或 request wrapper |
| permission_denied | 工具存在但無 grant | 申請使用權，不重試繞過 |
| activation_deferred | underlying OSS worker gate 未開 | 不呼叫；要求 activation owner 處理 |
| source_unavailable / entitlement_denied | 資料來源或使用權不足 | 求助 Source owner |
| adapter_not_exposed | 有 OSS/adapter 但沒有 service/MCP binding | request missing_mcp_facade |
| capability_not_implemented | 既有 OSS 沒有此能力 | 原型及 TOOL-DEV 工程評估 |
| schema_mismatch / version_mismatch | runtime schema 或工具版本不一致 | fail closed，走 OSS-A/connector owner |
| budget_exceeded / timeout | 資源限制或執行逾時 | 停止、保留失敗收據 |
| result_unverified | 有結果但 owner readback/provenance 不成立 | 不得進 Seed/Experiment |

## 8. 結果與 artifact

MCP result 回傳 owner-issued job_id/run_id/artifact_ref、status、tool version/schema digest、dataset snapshot ref、timestamps、cost/usage、warnings/errors。Research owner 仍是研究產物唯一寫入者。聊天回覆不是正式 evidence。正式 Experiment 必須由既有 Experiment Authority 驗 approved immutable StrategySpec 與 approval decision。
