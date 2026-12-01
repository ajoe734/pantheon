# Persona 自主管理研究工具｜開發規格索引

版本 1.1 · 2026-12-01 · 規格提案 · 適用於 Pantheon 的普通工作 Persona 與受限研究子代理。

**交付物是開發規格。** 實作與 hosted 驗收狀態，應透過個別任務、發布清單與服務端回讀查證。本文件組的原始碼基線為 [Pantheon dev 7a57baab](https://github.com/ajoe734/pantheon/commit/7a57baabf0aff55b20497953c446a96165a83a18)。日期指規格日期。下列 task ID 是工程工作包識別碼，正式派工時再映射至現有 TaskStore。

| 要回答的問題 | 閱讀文件 |
|---|---|
| Persona 有哪些決策權，誰能授權或採用策略？ | [01 系統分析](01_SA_PERSONA_TOOL_AUTONOMY.md) |
| 能力如何解析、委派、回收、保存？目前的程式支持到哪裡？ | [02 系統設計與基線](02_SD_PERSONA_TOOL_AUTONOMY.md) |
| SOUL、每日循環、會診與學習提示要改什麼？ | [03 Prompt 規格](03_PROMPT_SPECIFICATIONS.md) |
| 實作時交換哪些資料，怎麼處理拒絕與重試？ | [04 能力與工具契約](04_CAPABILITY_AND_TOOL_CONTRACTS.md) |
| 如何管制 MCP、密鑰、資料範圍、撤權？ | [05 安全與治理](05_SECURITY_AND_GOVERNANCE.md) |
| 先派哪一項工作、驗收要交什麼？ | [06 Execution Tasks 與工作單入口](06_EXECUTION_TASKS.md) |
| 如何證明 Persona 確實完成了策略研究？ | [07 整合測試與驗收](07_TEST_AND_ACCEPTANCE_PLAN.md) |
| 舊程式、舊測試、舊設定何時刪？ | [08 遷移與退役](08_MIGRATION_AND_LEGACY_CLEANUP.md) |
| 如何逐步開放、監控及回復？ | [09 推出與回滾](09_DEPLOYMENT_AND_ROLLBACK.md) |
| Runtime 如何回收子代理回件、處理撤權與重試？ | [Runtime 序列與狀態機](10_RUNTIME_SEQUENCES_AND_STATE_MACHINES.md) |
| 工具目錄由誰管理？新 MCP connector 如何安全接入？ | [Tool Catalog 與 Connector Onboarding](11_TOOL_CATALOG_AND_CONNECTOR_ONBOARDING.md) |
| 新假說如何形成探索證據，再進入正式 Experiment？ | [策略工作流與 Artifact Lineage](12_STRATEGY_WORKFLOW_AND_ARTIFACT_LINEAGE.md) |
| 需求、任務、測試、RACI 及 release gate 如何追溯？ | [追溯、責任矩陣與 Release Gates](13_TRACEABILITY_RACI_AND_RELEASE_GATES.md) |
| 開工前哪些基線已證實、哪些仍須 live probe？ | [基線查核與未決事項](14_BASELINE_UNKNOWNS_AND_PREIMPLEMENTATION_CHECKLIST.md) |
| 哪些開源元件可更新？如何確認相容性衝突？ | [OSS 維護工作單](tasks/OSS_UPGRADE_COMPATIBILITY.md) |

## 交付判定

1. P0 交付同一工作 Persona 在真實 session 與指定 runner 進行搜尋和委派的證據。
2. P1 交付一次能力缺口申請，以及獨立核准後新 session 的權限回讀。
3. P2 交付三種真工具和可由另一個程序重跑、由 Research 讀回的成果。
4. P3 交付下一輪 OODA 確實讀取工具使用經驗，以及已撤銷工具的拒絕紀錄。
5. OSS 維護工作從 P0 盤點起步，持續比較基線與候選版；相容性結果送交負責元件的團隊決定升級。

規格對現況的主張在 SD 標示來源。文件中的新工具名、資料欄位及 API 範例屬於待實作契約。若實作當天的 dev 已有相同責任，由原 owner 補齊契約與證據即可。
