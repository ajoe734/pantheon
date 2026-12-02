# 開工前基線查核與未決事項

版本 1.0 · 2026-12-01 · 防止工程團隊把設計假設當成線上事實。

## 1. 已證實的 Repository 基線（2026-12-01 本次讀取）

| 項目 | 已證實內容 | 不能據此推論 |
|---|---|---|
| Pantheon dev 基線 | 本文件組初始基線 commit 7a57baabf0aff55b20497953c446a96165a83a18 | 開工時 dev 仍是此 SHA；每個 task 必須重新讀最新 dev |
| OpenClaw upstream pin | integrations/openclaw/governance.md 記載 tag v2026.7.1、commit 2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4、image ghcr.io/openclaw/openclaw:2026.7.1；兩個 Dockerfile 使用該 tag | hosted runtime 的衍生 image digest 或實際執行版本 |
| Persona Tool Profile | persona_agent_sync.py 有受控工具 profile、validator 與同步；普通 Persona 有既有 brokered tools | 每種 provider/runner 的 effective tool list 一致 |
| Persona Tool Broker | 有 run registration、purpose、工具呼叫記錄、記憶讀取及 proposal submit | native Tool Search/subagent 已接入同一 broker |
| Capability Snapshot | Persona write owner 有持久化 snapshot 與 readback 能力 | snapshot 已含當次 Gateway catalog、runner、schema digest 或每個 session 授權交集 |
| Consultation | consultation agent provisioning/admission 維持 deny-all；正式會議 prompt 將執行工作留給後續 owner | 會前 interpretation、正式會議與日常 session 使用同一 profile |
| Research | Research 有正式 authority；vectorbt worker 有 real/stub backend 分支；部分 OSS 元件有獨立 adapter | 所有工具已可從 Persona session 呼叫；smoke/stub 等於 production |
| OSS inventory | 有 OSS_INTEGRATION_CHECKLIST.md、治理文件、版本 audit、Dependabot reachability workflow | 已有完整 transitive solver、週報、所有環境 deployed digest 或候選相容矩陣 |

## 2. P0-A 必須完成的 live/runtime probe

每個環境、runner、agent role 分別記錄：
- Pantheon commit / deployment manifest / image ID / repo digest。
- Gateway derived image、upstream base tag/commit/digest、容器內 OpenClaw version。
- Adapter image、複製進去的 OpenClaw CLI version 與 Node runtime。
- Agent ID、provider/harness、effective tool profile、per-agent allow/deny、sandbox、subagent restrictions。
- Tool Search mode、實際 search/describe/call tool IDs；MCP server identity、transport、protocol negotiation version。
- sessions_spawn、sessions_yield、subagents 是否出現在該 session effective tool list；spawn 接受、child identity、completion announce 是否回原 parent。
- 普通 Persona、會前 interpretation、正式 Consultation、研究 child 四種用途；冷/暖快取與重啟。
- 觀測時間、執行者、request ID、結果 refs；讀不到、探測失敗、根本不存在分開記錄。

不得匯出整份 gateway config、environment、token、auth profile、workspace memory 或私人 transcript。證據使用 allowlisted fields 及脫敏摘要。

## 3. 開工前必須釐清的問題

| 問題 | Owner/Task | 未釐清時 |
|---|---|---|
| hosted 是否與 repo pin 一致？gateway/adapter 是否同 release？ | Deployment owner / P0-A | 該環境不可作 P0 acceptance |
| 各 provider/harness 如何暴露 Tool Search？embedded runner 與 Codex native dynamic tools 是否不同？ | OpenClaw owner / P0-A | 分別標支援，不宣稱通用 |
| 子代理是否使用相同 profile？auth 是否隔離？announce 在 gateway restart 後能否恢復？ | OpenClaw/Security / P0-A/P0-C | 只開已證實 runner |
| capability snapshot 是否具 session binding、tenant、purpose、profile revision？ | Persona owner / P0-B | 不用 latest snapshot 冒充當次授權 |
| action-capability snapshot 與 Tool Profile 的寫入權威在哪？ | Persona/Governance / P1-B | 補強既有 owner，不新增 policy DB |
| ToolCapabilityRequest 是否映射現有 proposal/approval target？ | Persona/Governance / P1-A/B | OpenAPI 與 approval tests 通過前不套用 |
| market data MCP 的供應商、license、PIT、費率、地域條件？ | Data owner / P2-A | 不接真資料、不宣稱驗收 |
| sandbox 可否延伸既有 worker？網路出口及 workspace 清理如何驗？ | Research/Security / P2-B | 不開任意 exec 或套件安裝 |
| 新假說 exploratory evidence 由哪個 Research owner 寫？Seed Review 如何讀？ | Research/Seed owner / P2-C | 不改正式 Experiment authority 接受未核准 spec |
| OSS 週報資料讀權、solver、image registry、前端 repo 讀權及 artifact retention？ | CI/OSS owner / OSS-A | 缺項列 unknown |

## 4. P0 Probe 證據格式

每筆 observation 至少包含 environment、pantheon_sha、deployment_id、gateway_image_id、gateway_digest、upstream_tag、upstream_commit、adapter_image_id、openclaw_cli_version、runner、agent_id、purpose、effective_profile_revision、tool_id、tool_source、schema_digest、sandbox_state、spawn_result、announce_result、observed_at、evidence_ref、status。

Status 僅 verified、not_supported、unavailable、probe_failed、unknown。不得將空清單當成 verified-empty，除非已證明查詢成功且授權範圍完整。

## 5. 不能跳過的工程流程
1. 重新讀最新 dev、AGENTS.md、problem register、相關 TaskStore 與 active PR；不得使用文件基線 SHA 直接開工。
2. 先查現有 owner、API、schema、consumer、compose、runtime profile、CI 與 hosted evidence。
3. 建立 reuse/refactor/replace/delete 矩陣，指定唯一 writer 與唯一 canonical read path。
4. 先修契約與測試，再接新能力；真實 E2E 由 service-bound entry point 執行。
5. 完成舊 consumer 遷移，移除不再使用的 code/config/prompt/job/flag/dependency/test branch；附全庫引用與 runtime consumer 證據。
6. 獨立 reviewer 重新讀 owner receipt、權限及研究 artifact；不得用同一 Agent 自述作唯一證據。
7. 分開回報 merged、deployed、accepted。未知及未部署不得宣稱完成。

## 6. 變更控制
當部署版本、工具目錄、owner 路徑或既有資料契約改變，先更新本清單及 SD baseline facts，再修改相應 task。若新查證發現本文件主張錯誤，直接更正引用及驗收條件，不得保留錯誤操作指示。
