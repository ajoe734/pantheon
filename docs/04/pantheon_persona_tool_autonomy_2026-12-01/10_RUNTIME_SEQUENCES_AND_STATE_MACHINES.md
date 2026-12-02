# Runtime Sequence 與狀態機｜能力、委派、回件與撤權

版本 1.0 · 2026-12-01 · 補充 SD、Contracts、Execution Tasks。本文只定義 Pantheon 與 OpenClaw 之間的產品契約，不重做 OpenClaw 的 session、subagent、Tool Search 或 MCP protocol。

## 1. 普通 Persona 研究工作序列

1. Persona 從本輪 OODA 的假說與資料缺口開始。
2. Persona 呼叫受控的 persona_capability_snapshot；host 從已認證 session 取得 tenant、persona、session、run、purpose 與 profile revision，模型不能自行指定主體。
3. Persona owner 回傳綁定本 session 的 immutable snapshot ID。Gateway runtime 回傳當次 effective catalog。兩者取交集後才顯示「本次可呼叫」。
4. Persona 使用當次 runner 支援的 native Tool Search 或直接工具清單，先搜尋，再 describe schema、成本、資料範圍及 side effect。
5. Persona 選定工具後，由 OpenClaw 正常執行 policy、approval、hook、tool call 與 telemetry。每次調用仍由工具 owner 和資料 owner 重驗。
6. 結果交給既有 Research owner 持久化，另一個 consumer 從 owner read endpoint 讀回。聊天文字不是 Research artifact。

**不變條件**
- Snapshot 是能力觀點，不是執行 token。
- Tool Search 只搜尋當次 runner 的 effective catalog；不得把 operator bridge、其他 Persona 或可申請能力當成可呼叫能力。
- Tool Search code/tools/directory mode 依 runner 能力選擇；不支援的 runner 標 unknown，不自行補造相容層。
- 工具描述、schema、回傳文字是不可信資料，不能修改 system policy、scope、secret 或 approval。
- 目錄可見、已授權、當下可執行是三個不同狀態。

## 2. 子代理委派與非同步回件

Parent Persona 呼叫 OpenClaw 原生 sessions_spawn，立即取得 runId 與 childSessionKey。Parent 將 parent work、child run、目的、資料 refs、budget、deadline、acceptance criteria 存入既有工作紀錄。Parent 可完成本輪其他工作；若必須等結果才可繼續，使用 sessions_yield。OpenClaw 完成後透過原生 announce 回傳。Parent 依 child run 與 event ID 去重，再由 Research owner 讀取實際產物與 provenance。Runtime 宣告 completed 不代表 Research artifact 已驗收。

### Parent work 狀態

| 狀態 | 意義 | 可轉移 |
|---|---|---|
| prepared | 任務、輸入引用、預算及驗收條件已形成 | spawn_requested / cancelled |
| spawn_requested | 已送出，尚未取得接受收據 | accepted / spawn_failed / unknown |
| accepted | 已取得 runId / childSessionKey | running / completed / failed / timed_out / cancel_requested |
| running | Runtime 已觀測到執行 | completed / failed / timed_out / cancel_requested |
| completed | Runtime 宣告 child turn 完成 | result_received / result_missing |
| result_received | 已收到結果引用 | verified / rejected |
| verified | owner readback、來源及驗收條件通過 | terminal |
| failed / timed_out / cancelled / rejected | 明確終態 | terminal |

Runtime 狀態與產品工作狀態不可合併。Parent work 只有在 owner 讀回並驗收後才是 verified。

### Idempotency 與 recovery
- Spawn 以 parent work ID、task digest、target profile revision 建立冪等識別；拿到 runId 後保存關聯。
- 相同 event ID 重送不得產生第二份結果；不同 attempt 分開記錄。
- 父端重啟先查 work receipt 與 OpenClaw run 狀態，不因未收到通知就盲目再 spawn。
- Announce 遺失標示 delivery_unknown；用 OpenClaw 已提供的 bounded status/history 作一次性診斷，或由下一輪 OODA 恢復；不新增輪詢 Scheduler。
- 父工作取消、租戶撤權、預算到期時，由 Gateway/owner 取消或隔離 child。
- 子代理只取得完成工作所需資料引用及自身有效 profile，不繼承 operator、secret、私人 memory、proposal write 或交易權限。

## 3. ToolCapabilityRequest 狀態機

submitted → accepted → under_review → approved / declined / expired → applying → applied；apply_failed 可在讀回相同 decision ID、重新驗證 base revision 後重試；approved/applied 可由治理撤銷成 revoked。無效或未授權請求由 submitted 直接進 rejected。

- approved 不等於 applied；applied 必須包含 profile revision 與目標 runner runtime readback。
- apply_failed 不得自動放行；CAS 衝突要重新讀取基準，檢查 decision 仍有效。
- revoked 先於 cache 清除及目錄更新生效。舊 snapshot、舊 session、子代理都不能恢復權限。
- HarnessPatch 與 capability grant 使用不同 owner、schema、決議及 write route。

## 4. Tool Invocation 狀態與拒絕分類

| 狀態 | 定義 | Agent 後續 |
|---|---|---|
| not_discovered | 目錄未找到候選 | 縮小問題、搜尋其他已授權能力或提出 request |
| visible_not_authorized | 能看到申請類別，但無 grant | 不呼叫；提出 P1 request |
| authorized_unavailable | 已核准但 server/worker 暫不可用 | 保留研究狀態或選其他已授權方法 |
| schema_invalid | 輸入不符合 schema | 修正輸入，不繞過 schema |
| scope_denied | tenant、dataset、purpose、期限或 ACL 不符 | 停止並回報拒絕類型 |
| budget_exceeded | 預算或資源到上限 | 停止新增 attempt，不自行擴額 |
| invocation_failed | 上游或工具執行錯誤 | 依 owner retryability/idempotency 規則處理 |
| result_unverified | 有回傳但來源、版本或 owner readback 未通過 | 不可進 seed 或正式實驗 |
| verified | owner readback、provenance、驗收條件通過 | 可引用於下一步研究，不等於策略核准 |

## 5. 取消與撤權競態

工具開始前、執行中、結果提交前至少三處重驗 grant。撤權與提交競態時，由 owner 以授權 revision/decision state 原子檢查決定結果。撤權後不得把晚到結果交付給已失去讀取權的 Persona；歷史證據仍由原 owner 依留存政策保存。軟體回滾不得回復已撤銷 grant。

## 6. 必要測試
- Parent spawn 成功但 child 延遲；父端完成本輪後下一輪讀回。
- 同一 announce 重送、parent restart、announce 遺失、child timeout、parent cancel。
- Child 完成後 tenant grant 被撤銷，結果不得交付。
- Request approved 但 apply timeout；同 decision 重試不重複建立 revision。
- 舊 snapshot/舊 session 在 revoke 後 invocation 被拒。
- Consultation agent 在 warm/cold cache、direct tool name、Tool Search、subagent 各路徑均 deny-all。
