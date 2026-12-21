# Persona、工具學習與研究工作項目 — 2026-12-15

> **2026-12-20 更新說明（必讀）：** 本檔僅保留 12/15 的歷史詳細契約、步驟與證據。**下文中保留之 12/15「處置：需要新任務」、舊／archived `blocked` 任務狀態，以及所有自然事件等待描述（「自然樣本前提」／等自然事件）皆已失效。** 最新進度、實際修正缺口、已建立的 canonical 任務（`*-20261221` 與 `FIX-EVOLUTION-OWNER-SOURCES-20261221`）與處置請看 [00 總索引](00_README.md)、[06 盤點報告](06_PROGRESS_REPORT_2026-12-20.md) 與 [07 修正工作項目](07_REMEDIATION_TASKS_2026-12-20.md)；開工一律核對最新 live TaskStore。依 2026-12-20 `AGENTS.md`（No Natural-Event Waiting Gates），等待罕見自然事件不再是 blocking closeout 條件，改以可重現的確定性驗證結案，未發生的自然觀察列為非阻塞 monitoring。


[回到總索引](00_README.md)

以下編號是本文件的交付索引。由既有 owner 對照 canonical TaskStore／Problem Register 接續原工作；不依本清單另開同義任務，也不把已完成的子範圍重開。`current_state` 為固定版本盤點，當日 hosted 狀態須由原正式收證流程確認。

每項的「處置」與任務狀態讀自 2026-12-15 的 TaskStore；「登記簿」指 `docs/operations/problem-register.md` 的列，開單前先把實例掛到該列。2026-12-15 三位交易 Persona 的池內沒有 active 成員、補池失敗、12/14 日循環失敗；需要自然事件的驗收在這個狀態解除前不會有樣本，各項以「前提」標出。

<a id="p01"></a>

## P01｜把真實工具 receipts 接入既有 P3-A 量測 owner

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Same persona tool chain (R1), instance 2026-12-15: the three P3 owners are merged but nothing calls them」列（#8945）

### 既有任務與負責範圍

- PERSONA-TOOL-P3-A-20261201（已封存 done；#8534 已合併，hosted 未 accepted）
- PERSONA-TOOL-P2-C-20261201（已封存 done）
- PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43（live，blocked）：artifacts 含 `persona_tool_broker.py` 與 plugin 目錄；本項若改這兩處要先與它協調。

### 修改與核對檔案

- `services/persona/persona_cycle_controller.py`
- `services/control-plane/persona/main.py`
- `services/openclaw-gateway-adapter/persona_tool_broker.py`
- `integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`
- `services/persona/tool_usage_measurements.py`
- `services/persona/write_owner.py`
- `services/persona/test_tool_usage_measurements.py`

### 缺口與影響

`PersistentToolMeasurementOwner.record_receipts` 的正式 caller 只有 Persona HTTP handler（`POST /api/personas/{persona_id}/tool-measurements/receipts`），repo 內沒有任何正式程式呼叫這條路由。量測 owner 因此收不到任何工具收據。

### 已完成與仍缺內容

量測 owner、驗證規則、持久 metadata、HTTP 端點與測試已存在。上游也已有兩段：

- broker 在每次已執行的工具呼叫寫入 `measurement`，並提供 `extract_receipt_measurements`；後者只有測試呼叫。
- 日循環 controller 從 broker run record 讀出這些 `measurement`，自己組出 `tool_use.tool_measurements_summary`，沒有交給量測 owner。controller 與量測 owner 在同一個 process。

缺的是 controller 到量測 owner 的交接。broker 到量測 owner 之間沒有 outbox。

原生 OpenClaw core 工具沒有終態收據：broker 的 `record_native` 只寫 `native_authorized` 稽核列，`extract_receipt_measurements` 會略過它；plugin 的 `after_tool_call` hook 只處理 `sessions_spawn`。經 broker 的 MCP 工具才有 `measurement`。

`probe_p3a_tool_measurements` 是模組內的 CLI，沒有任何 acceptance、script、workflow 或 Compose 引用，不在 acceptance stage 內。

### 保留的正式流程

broker run record 的 `calls[].measurement` → 日循環 controller → 既有 Persona `tool_measurement_owner.record_receipts`（來源類別 `broker_receipt`）→ 既有 work summary/readback。

### 執行步驟

1. 以 broker run record 的 `calls[].measurement` 為唯一收據來源，列出 brokered MCP 工具與 Research async job 在成功、拒絕、timeout、late success、retry 時的欄位映射；不能從模型文字推算曾執行。
2. 在日循環 controller 已讀到 `measurement` 的位置，把同一批收據交給同 process 的 `record_receipts`（單批上限 50 筆）；同一事件重送沿既有 idempotency 去重，真正 retry 保留新的 attempt 與成本。
3. 收據綁定 tenant/persona/work/run/tool/version/profile revision；cost 無權威數據時保留 unknown，不能填假 0。
4. 在本項內決定量測 owner 寫入失敗時的補投方式並寫進驗收。現成的來源只有下一輪重讀仍在 broker 保留期內的 run record；不新增第二組 job store。回讀明列 added/replayed/rejected/pending。
5. 原生 core 工具：沒有終態收據前，回讀標為不計量，不以稽核列充當收據。要不要補終態收據另行決定。
6. 把 `probe_p3a_tool_measurements` 接進 acceptance stage，加入 broker 收據與 measurement 的一一對帳；更新 owner service-bound 測試。

### 真正的前置條件

- **ref**：PR #8926（open，任務 blocked）；**reason**：同樣修改 `services/control-plane/persona/main.py`，只是同檔協調，不是功能前置。
- **ref**：PERSONA-CYCLE-PROMPT-DECISION-VIEW-20261215（live，review_approved；PR #8967）；**reason**：同樣修改 `persona_cycle_controller.py`。等它合併後再改同一檔，不是功能前置。
- **ref**：PERSONA-TOOL-R1-PROPOSAL-VIA-TOOL-CALL-20261215（live，review_approved；PR #8976）；**reason**：同樣修改 `persona_tool_broker.py`，而且它合併前 Persona 在 Tool Search 下送不出提案。
- **ref**：P2-C 的至少一個真實已啟用工具（P2 MCP 的 hosted 啟用已部署、未 accepted，見登記簿 R1 列）；**reason**：hosted 正向驗收需要真實 terminal receipt；接線與失敗測試可先進行，不等待所有 OSS。
- **ref**：PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43；**reason**：同檔協調，只在本項要改 broker 或 plugin 時適用。

### 驗收條件

1. 一個真成功、一個真失敗或 timeout、一次真正 retry 的 brokered 工具 receipt/attempt/work/cost 數可對帳。前提：一位交易 Persona 的日循環成功跑完，且其中有 brokered 工具呼叫；目前不成立（見文首）。
2. 同一 receipt 重投、同一事件跨副本並發不重複計量；服務重啟後結果不變。
3. late success 不把已計過的一次工具執行再計一次；保留有意義的終態演進。
4. 缺成本/時間/品質欄位回 unknown 或 pending；錯 tenant、錯 persona、未驗證 producer 被拒絕。
5. 新投影停用時原工具仍可執行，broker 的原始收據不丟失。
6. 原生 core 工具在回讀中標為沒有收據，不計入使用。

### 遷移與刪除條件

- controller 的 `tool_measurements_summary` 與量測 owner 的 work summary 是同一批收據的兩份彙總。接線後列出兩者的讀者，遷移後只留一份。
- 保留 broker audit/OpenClaw trace/Research receipt 各自的審計責任，禁止新增平行 receipt 權威。

### 資源與寫入上限

數字來源：`docs/operations/storage-manifest.json` 的「Persona tool_usage_measurements」項目（PERSONA-TOOL-P3-A-20261201 的估算，不是 hosted 量測；目前沒有 producer，hosted 無資料可量）與 `tool_usage_measurements.py` 的常數。

- **cadence**：每個真實 terminal receipt；每輪日循環交一批；不得另加定時掃全庫。
- **size_and_count**：約 1.5 KB/筆；每輪最多 15 筆量測收據，每位 Persona 每日 1–3 輪。
- **growth_per_day**：3 位 Persona 合計約 68–200 KB/日；達上限後淨增為 0。
- **cap**：每 Persona 200 receipts、100 work summaries、100 replay receipts；每筆 16 evidence refs；reason/ref 長度 200。穩態約 350 KB/Persona。
- **cleanup**：每次寫入時 `_prune_bounded_measurement_state` 同步淘汰最舊的列；`PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED=false` 停止新寫入。這個 writer 已在 storage manifest，不需新增登記。

### 固定版本來源

- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts)
- [services/persona/tool_usage_measurements.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_usage_measurements.py)
- [services/persona/write_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/write_owner.py)
- [services/persona/test_tool_usage_measurements.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_tool_usage_measurements.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [services/control-plane/persona/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/persona/main.py)

### 範圍界線

- 不新增工具引擎、計費權威或第二份資料庫。
- 不把策略沒有 alpha 算成工具失敗。

<a id="p02"></a>

## P02｜把 P3-B 工具經驗 writer 接進 production startup 與下一輪 recall

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Same persona tool chain (R1), instance 2026-12-15: the three P3 owners are merged but nothing calls them」列（#8945）

### 既有任務與負責範圍

- PERSONA-TOOL-P3-B-20261201（已封存 done；#8540 已合併，hosted 未 accepted）
- MEMORY-WRITEBACK-WIRING-20261112（live，blocked，等 Human/Ops）：範圍是一般 Memory 寫回與 writer 白名單；它的 artifacts 不含 `main.py` 或 `tool_experience.py`，不處理本項的注入。
- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110-DEV（live，blocked）：它的 PR #8926 改同一個 `main.py`，改動緊接在 `CycleOwners(...)` 之後的 `HttpPoolCyclePorts(...)`。

### 修改與核對檔案

- `services/control-plane/persona/main.py`
- `services/persona/persona_cycle_controller.py`
- `services/persona/write_owner.py`
- `services/persona/tool_experience.py`
- `services/persona/test_tool_experience.py`
- `services/persona/test_persona_cycle_controller.py`

### 缺口與影響

`services/control-plane/persona/main.py` 以 `CycleOwners(PERSONA_OWNER_API.state.persona_owner, _pool_store(), env=env_view)` 建立 owners，沒有傳 `tool_experience_writer`。預設是 None，`write_tool_experiences` 直接回 None，所以正式啟動的日循環不會寫工具經驗。測試手動注入 writer，沒有涵蓋真實 startup。

### 已完成與仍缺內容

- `write_owner.create_app` 已建立 `tool_measurement_owner` 與 `tool_experience_owner`，掛在內層的 `PERSONA_OWNER_API.state`，不是外層的 `app.state`。
- 讀取不需要注入：`observe_tool_experiences` 沒有 reader 時經 HTTP 讀 Memory。
- 下一輪的採用、忽略、重新測試紀錄（`evaluate_tool_experience_decisions`）已在 controller 內。

仍缺兩件：注入 writer，以及 writer 本身。callback 的簽名是 `(persona, observe=, packet=)`，`synthesize_and_deliver` 需要 `hypothesis_class`、`target_tool`、`actor_id`；從這一輪挑出要綜合的對象的邏輯目前只在測試 helper（`test_tool_experience.py` 的 `_day_n_write_experiences`）。

### 保留的正式流程

`PERSONA_OWNER_API.state.tool_experience_owner` → production `CycleOwners` 的 `tool_experience_writer` → `synthesize_and_deliver`／既有 Memory writeback → 下一輪 `observe_tool_experiences`／`project_relevant_tool_experiences`。

### 執行步驟

1. 寫正式的 writer adapter：由這一輪完成的 work／receipt 與假說類別決定 `hypothesis_class` 與 `target_tool`，呼叫 `synthesize_and_deliver`；沿用至少兩個 real works、非模擬樣本與同資料商中斷歸因規則。
2. 在 `main.py` 的 `CycleOwners(...)` 注入這個 adapter。日循環啟用而 owner 缺失時留下可診斷狀態，不能默默成功。
3. 沿用既有 outbox 與 Memory typed payload；Memory 暫時故障可重試，不另開經驗儲存服務。
4. 新增從真實 app lifespan 建構 controller 的整合案例。`test_persona_cycle_controller.py` 的 `test_deployed_persona_lifespan_consumes_cycle_and_stops` 是同型測試，尚未涵蓋工具經驗；不能只用手工 `CycleOwners` 注入代替。

### 真正的前置條件

- **ref**：PERSONA-CYCLE-PROMPT-DECISION-VIEW-20261215（live，review_approved；PR #8967）；**reason**：同樣修改 `persona_cycle_controller.py`。等它合併後再改同一檔，不是功能前置。
- **ref**：P01；**reason**：`synthesize_and_deliver` 綜合的是 P3-A 的收據，P01 未接線時 hosted 上沒有可綜合的對象。startup 接線與測試可先做。
- **ref**：PR #8926（open，任務 blocked）；**reason**：同樣修改 `services/control-plane/persona/main.py`。這是同檔整合協調，不是功能前置；不等待 #8926 accepted 才開發 startup 接線。

### 驗收條件

1. 由正式 startup 跑 Day N 至既有 measurement/experience/Memory；Day N+1 可回讀並在真實 OODA 引用。前提：P01 已在 hosted 產生收據，且同一位 Persona 連續兩輪日循環都成功、至少兩個 real works 用到同一工具；目前不成立（見文首）。
2. 重跑同一 cycle 與重啟重送不產生重複經驗；Memory outage 後恢復可完成原 outbox。
3. 只有一個 real work、只有模擬樣本、過期或已撤權工具時不把經驗當可採用事實。
4. tenant/persona 隔離、同義工具去重、共用 provider outage 分組與版本漂移仍通過。
5. 停用新經驗投影不破壞一般事件 Memory 寫回。

### 遷移與刪除條件

- P3 writer/reader 是待接線的既有產品功能，不能列成廢碼刪除。
- 不另建 Memory store；若接線時發現舊同職責投影，先列 caller 遷移再刪。

### 資源與寫入上限

上限來源：`tool_experience.py` 的常數。

- **cadence**：每輪成功的日循環結束時一次（run 狀態為 ok 且 Persona 不是 consultable）。
- **size_and_count**：每則摘要最多 512 字元、16 refs；Observe 每輪最多 5 則／6144 bytes。每輪產生幾則：開單前必須量測後填入。
- **growth_per_day**：開單前必須量測後填入。
- **cap**：outbox 40 則。`_prune_tool_experience_outbox` 只移除已 delivered 的列，Memory 長時間不可用時 pending 列會超過 40；本項要補硬上限，或寫明可接受的最大值。經驗預設 TTL 90 天；至少 2 個 real works 才綜合。
- **cleanup**：同上的 prune 與 TTL；不新增常駐 worker。storage manifest 沒有工具經驗 outbox 的登記，開單時要補。

### 固定版本來源

- [services/control-plane/persona/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/persona/main.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [services/persona/write_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/write_owner.py)
- [services/persona/tool_experience.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_experience.py)
- [services/persona/test_tool_experience.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_tool_experience.py)
- [services/persona/test_persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_persona_cycle_controller.py)
- [https://github.com/ajoe734/pantheon/pull/8926](https://github.com/ajoe734/pantheon/pull/8926)

### 範圍界線

- 不把一般 Memory 已修復的歷史 pair 重開成同一缺陷。
- 不新增日循環排程、不為收證觸發實盤。

<a id="p03"></a>

## P03｜接上 P3-C 治理建議的生產者與既有執行回件

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Same persona tool chain (R1), instance 2026-12-15: the three P3 owners are merged but nothing calls them」列（#8945）

### 既有任務與負責範圍

- PERSONA-TOOL-P3-C-20261201（已封存 done；#8557 已合併，hosted 未 accepted）
- PERSONA-TOOL-P1-B-20261201（已封存 done）

### 修改與核對檔案

- `services/persona/tool_lifecycle_governance.py`
- `services/persona/tool_profile_revisions.py`
- `services/persona/persona_cycle_controller.py`
- `services/persona/write_owner.py`
- `services/persona/test_tool_lifecycle_governance.py`

### 缺口與影響

`submit_recommendation` 與 `execute_governance_decision` 的正式 caller 只有各自的 HTTP handler（`POST /api/personas/{persona_id}/tool-lifecycle/recommendations` 與 `.../recommendations/{recommendation_id}/execute`），repo 內沒有任何正式程式呼叫這兩條路由。沒有東西會自然產生建議，也沒有東西會在治理核准後觸發執行。

### 已完成與仍缺內容

建議、canary、核准決議驗證、profile revision 與撤回規則已實作。缺 producer 與 consumer 兩端：

- producer：由 experience／品質結果產生建議的呼叫點不存在。
- consumer：治理決議核准後呼叫 `execute_governance_decision` 的呼叫點不存在。P1-B 的 `apply_approved_decision` 也只有自己的 HTTP 路由（`POST /api/personas/{persona_id}/tool-profile/apply`）與 P3-C 內部呼叫，沒有正式程式呼叫那條路由。

### 保留的正式流程

P3 experience/品質結果 → 既有 tool_lifecycle_owner recommendation → 原 Governance 決議 → 原 profile/request owner 執行 → 下一輪重新讀 capability snapshot。

### 執行步驟

1. 將具 evidence refs 的 retain/deprioritise/disable/replace 建議接到既有 owner，保存影響範圍與理由；降低偏好不得直接改 grant。
2. 指定治理決議的 consumer：Governance 核准後由哪個既有 owner 呼叫 `execute_governance_decision`，並保留 decision/ref/revision/idempotency 關係。目前沒有這個呼叫點，要在本項內定出來；不另做 grant writer。
3. replacement 沿現有受權 canary 比較執行，然後由原 owner 切換；對在途 job、cache 與舊 session 留下結果。
4. OODA 下一輪重讀可用集合，記錄替代工具/無可用工具的選擇及真實研究回件。

### 真正的前置條件

- **ref**：PERSONA-CYCLE-PROMPT-DECISION-VIEW-20261215（live，review_approved；PR #8967）；**reason**：同樣修改 `persona_cycle_controller.py`。等它合併後再改同一檔，不是功能前置。
- **ref**：P01/P02；**reason**：自動建議的正向案例需要真實量測及經驗；治理 consumer 的拒絕/replay 測試可獨立。
- **ref**：既有 P1-B profile/grant owner；**reason**：權限改動維持原決議與 revision 權威。

### 驗收條件

1. retain/deprioritise 只改既定偏好；未因偏好偷改 grant。
2. 有權決議可執行一次；未核准、過期、錯 scope、重放錯 revision 均留下拒絕。
3. 舊 session、待開始 job 與新 session 在撤回後符合原政策；tenant B 不受 tenant A 影響。
4. 替換成功後下一輪真的使用新工具；被拒版本不能調用；執行中費用與取消結果可對帳。前提：P01 與 P02 已在 hosted 產生量測與經驗，且日循環連續成功到足以產生一筆自然建議與下一輪；目前不成立（見文首）。

### 遷移與刪除條件

- 列出既有 grant/disable writer、cache 與 wrapper；consumer 遷移後刪重複寫入點，保留其他 tenant 仍使用的 connector 及歷史 artifact。

### 資源與寫入上限

上限來源：`tool_profile_revisions.py`、`tool_lifecycle_governance.py` 與 `tool_experience.py` 的常數。

- **cadence**：隨 experience 更新及既有 governance decision，事件驅動，不另加全量掃描。每日次數：開單前必須量測後填入。
- **size_and_count**：開單前必須量測後填入。
- **growth_per_day**：開單前必須量測後填入。storage manifest 對 `metadata.tool_profile_state` 的現有估算約 1–2 KB/日，不含自然產生的建議。
- **cap**：每 Persona 最多 50 recommendations；每項 16 evidence refs、10 alternatives、10 affected workflows；canary 最多 10 repeats。
- **cleanup**：`tool_profile_revisions._prune_bounded_state` 在寫入時淘汰超過 50 筆的建議；測滿額、重試及 restart。

### 固定版本來源

- [services/persona/tool_lifecycle_governance.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_lifecycle_governance.py)
- [services/persona/tool_profile_revisions.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_profile_revisions.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [services/persona/write_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/write_owner.py)
- [services/persona/test_tool_lifecycle_governance.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_tool_lifecycle_governance.py)

### 範圍界線

- 不讓模型文字直接啟停服務或變更權限。
- 不新增第二套治理API/資料庫。

<a id="p04"></a>

## P04｜補齊普通 Persona 原生工具與 subagent 的精確 runtime 驗收矩陣

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 既有任務續作：PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43（blocked）

**登記簿：** RC2「Persona tool chain P0 to P3 does not reach a persona on hosted」列（R1）。

### 既有任務與負責範圍

- PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43（live，blocked，等 Human/Ops）：在同一個普通 Persona 會話上取得已驗證的 server／plugin ID、載入版本與實際 schema digest；無法確立來源時回 unknown。本項的 runtime identity 部分就是這個任務。
- PERSONA-TOOL-R1-TOOL-USE-COUNTERS-20261212（已封存 done；#8839 已部署）：日循環 packet 的逐能力 offered／used／effective 計數，由 `acceptance/persona_day.py` 讀取。登記簿記載整條工具鏈只以真實 hosted 日循環讀到的這組計數驗收，由該列的協調者讀取。本項的驗收 4 就是這個讀取。
- PERSONA-CYCLE-RECONNECT-HOSTED-ACCEPTANCE-20261112（live，in_progress，Human/Ops）：三位 Persona 自然日循環的 hosted 驗收。
- PERSONA-TOOL-P0-A-20261201、PERSONA-TOOL-P0-B-20261201、PERSONA-TOOL-P0-C-20261201（均已封存 done）

### 修改與核對檔案

- `integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`
- `services/openclaw-gateway-adapter/persona_tool_broker.py`
- `services/persona/runtime_profile.py`
- `services/persona/persona_cycle_controller.py`
- `acceptance/persona_day.py`
- `docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md`

### 缺口與影響

限定 two-tenant P0-B 及 native call 關聯已有成果，但每種現役 runner/role/purpose 的 runtime identity、native Tool Search 與 child lifecycle 不能由單一 registration probe 推定全通。這兩部分都已有 owner（見上），本項不另開任務，也不另建一份驗收矩陣。

### 已完成與仍缺內容

保持已通過子範圍；缺證據的 runtime 組合在既有任務的 evidence 中列為 unknown/deferred，不重做 Capability Snapshot 或 OpenClaw child API。PREREQ 任務要等一輪真實的 Persona 日循環產生合格會話才能收證。

### 保留的正式流程

普通Persona/session → 既有Capability Snapshot與Tool Search → native call或sessions_spawn/sessions_yield → child回件 → 同一work/run的OODA決策。

### 執行步驟

1. runtime identity 與 schema digest：沿 PREREQ-P0B-GW-RUNTIME-SCHEMA-2D2DDC43，不另列 runner／tool／digest 矩陣。
2. offered／used／effective 與 child spawn／完成／回讀：沿登記簿 R1 列，以真實日循環的計數為準；無法驗證的組合不假裝 invocable。
3. 兩處收證後仍缺的現役組合，補記在 R1 列，由該列決定是否開單。修正限同一 broker/plugin，不新建 dispatcher。

### 真正的前置條件

- **ref**：PERSONA-CYCLE-PROMPT-DECISION-VIEW-20261215（live，review_approved；PR #8967）；**reason**：同樣修改 `persona_cycle_controller.py`。等它合併後再改同一檔，不是功能前置。
- **ref**：PERSONA-TOOL-R1-PROPOSAL-VIA-TOOL-CALL-20261215（live，review_approved；PR #8976）；**reason**：同樣修改 `persona_tool_broker.py`，而且它合併前 Persona 在 Tool Search 下送不出提案。
- **ref**：三位交易 Persona 至少一輪成功的日循環，其中有工具呼叫與一次 child 委派；**reason**：兩個既有任務都只接受真實會話的證據。目前不成立（見文首）。
- **ref**：現役 OpenClaw runtime 與 P0 已有限定證據；**reason**：以真實版本補缺項，不將既有成果歸零。

### 驗收條件

1. 一般 Persona 能查自身可用集合、執行一個真實 tool 及一個 child 任務，parent/child/receipt 關係完整。
2. 在 tool 被拒/撤回、child 超時/重試時有正確終態且不以模型文字當成功。
3. consultable/正式會診 purpose 不取得一般 Persona 工具權限。
4. 同一工具的 offered/used/effective 計數與真實 call receipts 一致，未調用不計使用。

四條都要真實日循環的樣本，前提同上。

### 遷移與刪除條件

- Capabilities 資料投影與 broker 是不同責任；不刪 operator 或 consultation 契約。目前沒有指名可刪的 Persona 專用 fallback；找到具體 symbol 與它的 caller 之前不列刪除。

### 資源與寫入上限

- **cadence**：既有 session/native hooks/child lifecycle；驗收是單次有界 readback。
- **cap**：沿 broker 既有上限（`MAX_CALLS` 10,000、每筆 measurement 8,192 bytes，見 storage manifest）。
- **growth_and_cleanup**：本項不新增 writer。既有任務若新增持久欄位，由該任務附每次 call bytes 與原 retention；禁止另開 trace store。

### 固定版本來源

- [integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts)
- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [services/persona/runtime_profile.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/runtime_profile.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [acceptance/persona_day.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/persona_day.py)
- [docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md)

### 範圍界線

- 不重做sessions_spawn/sessions_yield。
- 不把開發Supervisor派工當作產品Persona委派。

<a id="p05"></a>

## P05｜核對各 OSS 能力的既有入口，按各自 gate 續作啟用／收證

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 路線圖：不是缺口

**登記簿：** RC2「Persona tool chain P0 to P3 does not reach a persona on hosted」列（R1）已記 P2 MCP server 的 hosted 啟用（#8629、#8690，已部署、未 accepted）。其餘 OSS 維持 deferred 不是缺陷，沒有列；要啟用其中一項時先登記再開單。

### 既有任務與負責範圍

- PERSONA-TOOL-P2-A-20261201（已封存 done）
- PERSONA-TOOL-P2-B-20261201（已封存 done）
- PERSONA-TOOL-P2-C-20261201（已封存 done）
- PERSONA-TOOL-OSS-A-20261201（已封存 done）

本項與下列 12 個分項列出的任務全部已封存 done，沒有 live 任務。

### 修改與核對檔案

- `services/research-worker-gateway/mcp_facade.py`
- `services/research-worker-gateway/main.py`
- `services/persona/oss_runtime.py`
- `services/research/quantlib/adapter.py`
- `services/research/vectorbt/adapter/vectorbt_adapter.py`
- `docs/04/pantheon_persona_tool_autonomy_2026-12-01/15_EXISTING_OSS_CAPABILITY_MAP.md`
- `integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts`
- `services/openclaw-gateway-adapter/persona_tool_broker.py`
- `services/research/main.py`
- `services/learning/DEFERRED_OSS_ACTIVATION_MAP.md`
- `services/registry/experiments/config.py`
- `services/registry/experiments/adapter.py`
- `services/learning/imitation/README.md`
- `services/policy-learning/main.py`
- `services/policy-learning/scheduler_worker.py`
- `cloudbuild.yaml`

### 缺口與影響

MCP facade已存在；該facade可啟用worker限statsmodels，其他worker deferred與其他獨立owner能力必須分開判讀。Adapter、dormant-smoke或catalog存在不等於普通Persona可真實使用。

### 已完成與仍缺內容

P2 與各 worker 的原啟用任務都已封存 done。P2 MCP server 的 hosted 啟用已部署、未 accepted，驗收在登記簿 R1 列。其餘 worker 維持 deferred。不新增統計/回測引擎、worker registry 或 experiment store。

### 保留的正式流程

Persona原工具集合 → 原Gateway MCP facade/獨立owner binding → 已啟用真實OSS backend → 原Research/Experiment Authority的artifact與readback。

### 執行步驟

1. 更新每一既有worker的adapter presence/runtime composition/registry/activation/backend/data entitlement/MCP identity/schema/profile/receipt/artifact/replay矩陣。
2. 先驗一個已准許的 statsmodels 或既有獨立工具；其他 worker 要啟用時各自開任務，未達條件維持 deferred。
3. 把false stub成功與真實backend結果分開；正式入口不得以sample fallback產生成功artifact。
4. 對同一owner現存REST與MCP僅保留薄協定轉接，與既有Experiment Authority共用job/artifact權威。

### 真正的前置條件

- **ref**：P04 所列的既有任務與各 worker 原 activation/data proof；**reason**：每項能力只依自己的 runtime/資料/配額前置，不等待整個工具庫或全系統。

### 驗收條件

1. 每一聲稱可調用能力均有session handshake/list/describe/call與owner receipt/artifact獨立讀回。
2. 缺backend、資料不允許、worker deferred、超配額時拒絕/待處理，不能返回stub成功。
3. 取消、timeout、restart/replay與原job權威一致；不產生重複實驗或計量。
4. 原Persona與另一獨立Persona在各自授權範圍可重播；歷史artifact仍可讀。

需要普通 Persona 真實呼叫的驗收，前提是日循環成功跑完；目前不成立（見文首）。

### 遷移與刪除條件

- stub明確隔離測試用可保留；只刪正式入口的已被替代sample成功分支。
- unused但屬原藍圖的Qlib/FinRL/RLlib adapters屬待交付能力，不因尚未啟用整批刪除。

### 資源與寫入上限

- **cadence**：按需job；沿Gateway既有quota/timeout/job retention。
- **cap**：statsmodels 的現行值見 P05-SM。其他 worker 的 CPU/RSS/時間/並行/輸出 bytes：開單前必須量測後填入，填實測值才可標 invocable。
- **growth_and_cleanup**：原job與artifact owner保存與清理；不新增writer/service。

### 固定版本來源

- [services/research-worker-gateway/mcp_facade.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/mcp_facade.py)
- [services/research-worker-gateway/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/main.py)
- [services/persona/oss_runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/oss_runtime.py)
- [services/research/quantlib/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/quantlib/adapter.py)
- [services/research/vectorbt/adapter/vectorbt_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/vectorbt/adapter/vectorbt_adapter.py)
- [docs/04/pantheon_persona_tool_autonomy_2026-12-01/15_EXISTING_OSS_CAPABILITY_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/pantheon_persona_tool_autonomy_2026-12-01/15_EXISTING_OSS_CAPABILITY_MAP.md)
- [integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts)
- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [services/research/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/main.py)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)
- [services/registry/experiments/config.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/config.py)
- [services/registry/experiments/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/adapter.py)
- [services/learning/imitation/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/imitation/README.md)
- [services/policy-learning/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/policy-learning/main.py)
- [services/policy-learning/scheduler_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/policy-learning/scheduler_worker.py)
- [cloudbuild.yaml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/cloudbuild.yaml)

### 範圍界線

- 不一次開啟全部OSS。
- 不透過一般研究MCP直接下單。

### 分項交付規則

每個 slice 獨立啟用或保持 deferred；優先 statsmodels 及已存在的 Research Authority vectorbt/QuantLib 入口。P01 收據接線與其他工作不等待所有 OSS 啟用。OpenClaw runtime 驗收歸 P04 所列的既有任務；LEAN 只走既有 handoff，不另建研究 MCP 交易入口。本項是分項能力矩陣，不是要求所有 OSS 同時啟用；未核准或資料未就緒者可維持 deferred，不能作其他 P0 工作的全域前置。

### OSS 分項矩陣

以下 12 項分別判斷啟用、收證或保持 deferred；不是額外 12 個一律必做的 P0 任務。

#### P05-SM｜statsmodels

**既有任務與負責範圍**

- PERSONA-TOOL-P2-B-20261201（已封存 done）
- PERSONA-TOOL-P2-C-20261201（已封存 done）
- RES-ACT-STAT-001-V2（已封存 done）

**已完成與仍缺內容**

Gateway registry原始狀態deferred；只有此worker可由現有isolated MCP readiness升為invocable，仍受connector/real backend/sandbox gate約束。P2 MCP 的 hosted 啟用已部署、未 accepted（登記簿 R1 列）。

**current_owner_path**

ResearchWorkerMcpFacade → dispatch_isolated_statsmodels_job → 原Gateway store/sandbox/worker

**next_slice**

核對已部署flags與sandbox；普通Persona完成一筆真實governed diagnostic，沿原owner讀回job與artifact；P3-A receipt 要等 P01 接線後才有。

**真正的前置條件**

該worker既有activation證據、governed dataset與普通Persona tool grant；不等待其他OSS。

**驗收條件**

真實backend有確定artifact；缺gate/授權/資料時明確拒絕；timeout/cancel/restart不留active job或重複計費。

**資源與寫入上限**

程式預設：active jobs 4、CPU 30 秒、wall 30 秒、memory 2048 MiB、output 262,144 bytes；sandbox 上限 CPU/wall 60 秒、memory 4096 MiB、output 1 MiB。Compose 的 `research-worker-gateway-compute-svc` 另設為 active jobs 1、sandbox memory 1024 MiB、容器上限 1536 MiB，且 `RESEARCH_WORKER_GATEWAY_STATSMODELS_MCP_ENABLED` 預設 false。驗收記錄 hosted 實際配置與峰值，不擅自上調。

**source_files**

- services/research-worker-gateway/main.py
- services/research-worker-gateway/mcp_facade.py
- services/research-worker-gateway/sandbox.py
- services/research/statsmodels/worker.py

**固定版本來源**

- [services/research-worker-gateway/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/main.py)
- [services/research-worker-gateway/mcp_facade.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/mcp_facade.py)
- [services/research-worker-gateway/sandbox.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/sandbox.py)
- [services/research/statsmodels/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/statsmodels/worker.py)

#### P05-VB｜vectorbt

**既有任務與負責範圍**

- PERSONA-TOOL-P2-C-20261201（已封存 done）
- PERSONA-TOOL-DEV-B-20261202（已封存 done）
- EXEC-OSS-VECTORBT-001、VBT-001、OSS-IMPL-003（歷史 vectorbt 任務，均已封存 done）

**已完成與仍缺內容**

Gateway facade仍deferred；獨立Research Authority MCP已有research_run_backtest，逐工具flag/owner approval/broker grant後可走真實compute。兩者狀態不能混為一談。

**current_owner_path**

research_authority_mcp.ts → PersonaToolBroker → /internal/persona-research/v1/backtest → 原Research Authority/Experiment owner

**next_slice**

沿已存在的獨立owner入口補現役runtime的real backend與exploratory/formal experiment讀回；先重用此入口，不另外將相同工作塞入Gateway新job store。

**真正的前置條件**

原vectorbt activation、可用governed market snapshot；formal experiment另依已核准immutable StrategySpec。

**驗收條件**

exploratory只得draft seed/evidence；formal可對帳原ExperimentTask/Run/Artifact；無核准、stub、未授權資料、重放與timeout有正確終態。

**資源與寫入上限**

沿原Research compute CPU/RSS/timeout/輸出與Experiment retention；填入實際served配置；不新增job/experiment writer。

**source_files**

- integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts
- services/openclaw-gateway-adapter/persona_tool_broker.py
- services/research/main.py
- services/research/vectorbt/ACTIVATION_CRITERIA.md

**固定版本來源**

- [integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts)
- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [services/research/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/main.py)
- [services/research/vectorbt/ACTIVATION_CRITERIA.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/vectorbt/ACTIVATION_CRITERIA.md)

#### P05-QL｜QuantLib

**既有任務與負責範圍**

- PERSONA-TOOL-P2-C-20261201（已封存 done）
- PERSONA-TOOL-DEV-B-20261202（已封存 done）
- RES-ACT-QUANTLIB-001-V2（已封存 done）

**已完成與仍缺內容**

Gateway facade仍deferred；Research Authority MCP獨立pricing_run_analytics已存在並標QuantLib1.43，flag/owner approval/broker grant各自驗證。單元測試通過不等於 hosted call 已驗收。

**current_owner_path**

research_authority_mcp.ts → PersonaToolBroker → /internal/persona-research/v1/pricing → QuantLib adapter/原artifact owner

**next_slice**

沿獨立pricing入口收ordinary Persona真實option/Greeks或fixed-income結果與immutable owner receipt；若只缺serving接線，修此入口。

**真正的前置條件**

原QuantLib activation、governed snapshot、授權及已部署依賴；不依賴Gateway QuantLib worker啟用。

**驗收條件**

真實backend與原計價reference可對照、結果有as-of/digest；無依賴或欠缺行情不能走sample成功；重播讀回同一身份。

**資源與寫入上限**

原compute request budget與artifact retention；記錄實際CPU/RSS/elapsed/output；不新增pricing engine或persistent store。

**source_files**

- integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts
- services/openclaw-gateway-adapter/persona_tool_broker.py
- services/research/main.py
- services/research/quantlib/adapter/quantlib_adapter.py
- services/research/quantlib/ACTIVATION_CRITERIA.md

**固定版本來源**

- [integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/research_authority_mcp.ts)
- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [services/research/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/main.py)
- [services/research/quantlib/adapter/quantlib_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/quantlib/adapter/quantlib_adapter.py)
- [services/research/quantlib/ACTIVATION_CRITERIA.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/quantlib/ACTIVATION_CRITERIA.md)

#### P05-QLIB｜Qlib

**既有任務與負責範圍**

- P2-QLIB-PROD-DATA-ACTIVATION-001（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）
- PERSONA-TOOL-P2-B-20261201（已封存 done）

**已完成與仍缺內容**

adapter、worker、preflight與Persona驗證composition已存在；Gateway與Research Authority MCP保持deferred，不能由sample workflow推定一般Persona可用。

**current_owner_path**

原Qlib activation/data proof → services/research/qlib/preflight.py與worker.py → 原Research/Registry draft artifact契約

**next_slice**

啟用時開新任務，補目標universe資料/StrategySpec及真實LightGBM evidence；通過該gate才給同owner薄MCP mapping。

**真正的前置條件**

原Qlib gate要求candidate/target binding及governed >=50 instruments、>=2年OHLCV；以當前正式gate文件及served data證實。

**驗收條件**

preflight拒絕缺資料/未綁定；real backend不能silent stub；產物draft且可獨立replay；未開gate維持deferred。

**資源與寫入上限**

沿Qlib原preflight/activation bounded run與owner artifact retention；啟用前明列CPU/RSS/time/output/parallel caps及cleanup。

**source_files**

- services/research/qlib/preflight.py
- services/research/qlib/worker.py
- services/research/qlib/adapter/production_activation.py
- services/learning/qlib/ACTIVATION_CRITERIA.md
- services/learning/DEFERRED_OSS_ACTIVATION_MAP.md

**固定版本來源**

- [services/research/qlib/preflight.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/qlib/preflight.py)
- [services/research/qlib/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/qlib/worker.py)
- [services/research/qlib/adapter/production_activation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/qlib/adapter/production_activation.py)
- [services/learning/qlib/ACTIVATION_CRITERIA.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/qlib/ACTIVATION_CRITERIA.md)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)

#### P05-FINRL｜FinRL

**既有任務與負責範圍**

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

worker/adapter/activation smoke存在；Gateway及Research Authority MCP deferred。歷史bounded smoke的依賴錯誤證據不等於當前真實backend成功。

**current_owner_path**

services/research/finrl/activation_smoke.py → 原FinRL worker/adapter → 既有research-only artifact契約

**next_slice**

啟用時開新任務，核對真實backend依賴及governed train/eval資料，完成有界train/eval讀回後再決定是否Expose Persona工具。

**真正的前置條件**

該RL gate、資料權、compute quota；不阻塞已啟用統計/定價工作。

**驗收條件**

backend缺失明確失敗無stub；成功產物具config/data/checksum與可重播指標；禁止直接order route；取消與超限回收worker。

**資源與寫入上限**

原RL train/eval quota；啟用前明列CPU/GPU/RSS/elapsed/parallel/output caps及artifact清理，不以放大全域timeout修正。

**source_files**

- services/research/finrl/activation_smoke.py
- services/research/finrl/worker.py
- services/research/finrl/engine/finrl_adapter.py
- services/learning/DEFERRED_OSS_ACTIVATION_MAP.md

**固定版本來源**

- [services/research/finrl/activation_smoke.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/finrl/activation_smoke.py)
- [services/research/finrl/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/finrl/worker.py)
- [services/research/finrl/engine/finrl_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/finrl/engine/finrl_adapter.py)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)

#### P05-RLLIB｜RLlib

**既有任務與負責範圍**

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

原train/eval worker與activation smoke存在；普通Persona MCP deferred。

**current_owner_path**

services/research/rllib/activation_smoke.py → worker.py → 既有research-only artifact/evaluation契約

**next_slice**

獨立補RLlib真實bounded train/eval與run receipt；不以Ray Tune成功代替RLlib執行成功。

**真正的前置條件**

原Ray/RLlib依賴、governed train/eval data、原activation與resource quota。

**驗收條件**

真實backend/config/seed/data版本可讀回；缺依賴/超額明確拒絕；timeout/cancel/restart沒有孤兒Ray workers或雙計費。

**資源與寫入上限**

原RL quotas與artifact retention；明列Ray worker數/CPU/GPU/RSS/elapsed/output上限，採既有job cleanup。

**source_files**

- services/research/rllib/activation_smoke.py
- services/research/rllib/worker.py
- services/research/rllib/adapter/__init__.py
- services/learning/DEFERRED_OSS_ACTIVATION_MAP.md

**固定版本來源**

- [services/research/rllib/activation_smoke.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/rllib/activation_smoke.py)
- [services/research/rllib/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/rllib/worker.py)
- [services/research/rllib/adapter/__init__.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/rllib/adapter/__init__.py)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)

#### P05-RAY｜Ray Tune

**既有任務與負責範圍**

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

獨立ray_tune_worker與activation smoke存在；Gateway registry deferred，與RLlib train能力分項驗收。

**current_owner_path**

services/research/rllib/ray_tune_activation_smoke.py → ray_tune_worker.py → 原search artifact契約

**next_slice**

以bounded search space及trial budget完成真實search；原owner留各trial/失敗/最佳選擇的可讀證據。

**真正的前置條件**

實際使用的upstream trainer及Ray Tune依賴、原quota；不要求所有RL算法完成。

**驗收條件**

總trial/並行上限被執行；單trial失敗不冒充整體成功；取消後子工作全部終止，重啟不重跑已完成trial。

**資源與寫入上限**

固定trial count、concurrency、每trial與總CPU/GPU/time/output caps；不得新增第二search/experiment store。

**source_files**

- services/research/rllib/ray_tune_activation_smoke.py
- services/research/rllib/ray_tune_worker.py
- services/learning/DEFERRED_OSS_ACTIVATION_MAP.md

**固定版本來源**

- [services/research/rllib/ray_tune_activation_smoke.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/rllib/ray_tune_activation_smoke.py)
- [services/research/rllib/ray_tune_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/rllib/ray_tune_worker.py)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)

#### P05-TRL｜TRL

**既有任務與負責範圍**

- P2-TRL-RUNTIME-DATA-ACTIVATION-001（已封存 done）
- OSS-NEXT-002（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

Learning adapter、preflight與worker存在；Gateway/Research Authority MCP deferred；歷史240 fixture events/pairs不是production store volume。

**current_owner_path**

原Learning owner → TRL preflight/activation_smoke/worker → FB-002 preference及原evaluation/registry draft契約

**next_slice**

在原Learning owner收真實FB-002權利/樣本量、imitation baseline、下游consumer與DPO backend證據；經核准的task再映射Persona。

**真正的前置條件**

原gate的>=200事件/>=100pairs、imitation與consumer readiness；依目前production資料核對，不能用fixture填數。

**驗收條件**

無權或不足樣本不開啟；backend缺失明確失敗；訓練/replay/評估能對帳，未經治理不能改現役模型。

**資源與寫入上限**

原Learning train quota及pair retention；明列樣本/epochs/token/GPU/RSS/time/output caps與cleanup。

**source_files**

- services/learning/trl/preflight.py
- services/learning/trl/worker.py
- services/learning/trl/ACTIVATION_CRITERIA.md
- services/learning/DEFERRED_OSS_ACTIVATION_MAP.md

**固定版本來源**

- [services/learning/trl/preflight.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/trl/preflight.py)
- [services/learning/trl/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/trl/worker.py)
- [services/learning/trl/ACTIVATION_CRITERIA.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/trl/ACTIVATION_CRITERIA.md)
- [services/learning/DEFERRED_OSS_ACTIVATION_MAP.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/DEFERRED_OSS_ACTIVATION_MAP.md)

#### P05-DSPY｜DSPy

**既有任務與負責範圍**

- LP-001（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

Learning adapter/worker與Persona OSS驗證composition存在；不在現有Gateway已啟用MCP工具中。

**current_owner_path**

services/learning/dspy/worker.py與adapter.py → 原Learning/evaluation owner

**next_slice**

確認現役Learning API/原owner執行與權限；只對已核准training/evaluation task加薄adapter，未有真實證據保持unknown。

**真正的前置條件**

原Learning owner、feedback資料權與evaluation/Harness分工；與TRL獨立交付。

**驗收條件**

真實training output/evaluation refs可讀回；不採用Persona validation sample當production輸入；未核准更換prompt/model被拒。

**資源與寫入上限**

沿Learning LLM/token/樣本/迭代/成本上限及artifact retention；無新增訓練排程或store。

**source_files**

- services/learning/dspy/worker.py
- services/learning/dspy/adapter.py
- services/persona/oss_runtime.py

**固定版本來源**

- [services/learning/dspy/worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/dspy/worker.py)
- [services/learning/dspy/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/dspy/adapter.py)
- [services/persona/oss_runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/oss_runtime.py)

#### P05-IMIT｜Imitation

**既有任務與負責範圍**

- IMITATION-TRADER-SHADOW-COMPARISON-20261127（已封存 done）
- LP-002（已封存 done）

**已完成與仍缺內容**

11/27明確退役服務入口：services/learning/imitation僅offline LP-002 package-pin/BC smoke；cloudbuild已移除imitation-worker。正式與hosted imitation在既有policy-learning服務與scheduler。

**current_owner_path**

policy-learning-svc services/policy-learning/main.py + policy-learning-shadow-eval-scheduler services/policy-learning/scheduler_worker.py → 原trader imitation/Research handoff

**next_slice**

校正P2能力表/消費者指向既有policy-learning owner；復用自然imitation candidate/shadow evaluation/readback，若Persona需工具僅映射原owner允許操作。保留offline smoke，不復活第二個imitation worker服務。

**真正的前置條件**

原IMITATION-TRADER-SHADOW-COMPARISON-20261127與policy-learning owner的候選/資料權；既有服務結果可用時不重做LP-002 activation。

**驗收條件**

正式readback來自policy-learning candidate/worker；cloudbuild/Compose未重新增加LP-002 service；offline smoke不被標production invocable；shadow候選不得直接promotion或下單。

**資源與寫入上限**

沿policy-learning原scheduler cadence/candidate caps/cleanup；無新增worker、queue、registry或訓練writer。

**source_files**

- services/learning/imitation/README.md
- cloudbuild.yaml
- services/policy-learning/main.py
- services/policy-learning/scheduler_worker.py
- services/persona/oss_runtime.py

**固定版本來源**

- [services/learning/imitation/README.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/learning/imitation/README.md)
- [cloudbuild.yaml](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/cloudbuild.yaml)
- [services/policy-learning/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/policy-learning/main.py)
- [services/policy-learning/scheduler_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/policy-learning/scheduler_worker.py)
- [services/persona/oss_runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/oss_runtime.py)

#### P05-MLFLOW｜MLflow tracking

**既有任務與負責範圍**

- LP-003（已封存 done）
- PERSONA-TOOL-P2-A-20261201（已封存 done）

**已完成與仍缺內容**

Registry experiment backend預設mlflow；Persona oss_runtime驗證路徑明確使用InMemoryMlflowBackend，不能用此結果宣稱production tracking已通。

**current_owner_path**

services/registry/experiments/adapter.py與config.py → 原Registry experiment/Research artifact readback

**next_slice**

驗證現役backend模式與tracking連線，沿原experiment.read_result/owner讀回真實run/artifact；不讓model任意切換backend或追蹤URI。

**真正的前置條件**

原Registry experiment owner及現役backend權限；不依賴W&B上線。

**驗收條件**

持久backend重啟後同run可讀；tenant隔離；缺credentials/backend明確unavailable，memory mode不能冒充遠端成功。

**資源與寫入上限**

原tracking event/artifact cap及retention；新增projection須列bytes/日增長，禁止第二experiment store。

**source_files**

- services/registry/experiments/adapter.py
- services/registry/experiments/config.py
- services/persona/oss_runtime.py

**固定版本來源**

- [services/registry/experiments/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/adapter.py)
- [services/registry/experiments/config.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/config.py)
- [services/persona/oss_runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/oss_runtime.py)

#### P05-WANDB｜W&B tracking

**既有任務與負責範圍**

- P2-WANDB-ONLINE-SYNC-001（已封存 done）
- LP-003（已封存 done）

**已完成與仍缺內容**

Registry offline/SDK online backend已存在但各有gate；Gateway明示不dispatch W&B worker，僅capability metadata。不能再建Research worker來重複同步。

**current_owner_path**

RegistryExperimentAdapter → 原WandbOnlineBackend或顯式offline backend → 同一experiment記錄

**next_slice**

啟用時開新任務，檢查允許的project/credentials與一次upload/readback；普通Persona只使用原受權tracking讀回。

**真正的前置條件**

原WANDB_ACTIVATION、test project/credentials與資料外傳授權；預設維持原關閉狀態。

**驗收條件**

offline/online在readback清楚區分；未開flag或缺credentials明確拒絕/structured skip；重試不重複run、撤權後不可續傳。

**資源與寫入上限**

原同步頻率、bytes/request與daily growth、remote retention與retry cap；不新增Gateway worker/job writer。

**source_files**

- services/registry/experiments/adapter.py
- services/registry/experiments/config.py
- services/registry/experiments/WANDB_ACTIVATION.md
- services/research-worker-gateway/main.py

**固定版本來源**

- [services/registry/experiments/adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/adapter.py)
- [services/registry/experiments/config.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/config.py)
- [services/registry/experiments/WANDB_ACTIVATION.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/experiments/WANDB_ACTIVATION.md)
- [services/research-worker-gateway/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research-worker-gateway/main.py)

<a id="p06"></a>

## P06｜讓 controller 載入 Agora 預設來源

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「The Agora platform source is declared but never scheduled」列（#8945）

### 既有任務與負責範圍

- AGORA-PLATFORM-SOURCE-20261116（已封存 done，#7456）：加入 `AgoraOwnerAdapter`、connector 定義與 `platform_sources` 宣告。它的驗收對象是知識庫、歸因與會議案卷，並規定紀錄不經既有驗證 gate 不得成為策略、規則或教訓。本項是它沒有完成的載入接線。
- DATASTRAT-IDS-005（已封存 done，#1374）：`AgoraSeedBridge`。沒有 production caller，不在本項的接線範圍。

沒有 live 任務。

### 修改與核對檔案

- `services/source_ingestion/controller_worker.py`
- `services/source_ingestion/default_desired_state.json`
- `services/source_ingestion/connectors/agora_owner.py`
- `services/source_ingestion/connector_definitions.py`
- `services/source_ingestion/tests/test_controller_worker.py`
- `docs/operations/storage-manifest.json`

只核對、不修改：`services/source_ingestion/agora_seed_bridge.py`、`services/source_ingestion/seed_materializer.py`、`services/source_ingestion/distillation_worker.py`、`services/control-plane/bff/training/service.py`。

### 缺口與影響

`default_desired_state.json` 的 `platform_sources` 有一筆 Agora baseline（connector `agora-platform-source`，每小時）。controller 的 `load_desired_state` 只讀 `personas`／`data`／`items`，不讀 `platform_sources`；專用的 `load_agora_platform_source_desired_state` 只有測試呼叫。connector 已註冊，但以預設配置啟動時這個來源不會被排程，Agora 紀錄不會進入來源管線。

本項只做這一段載入接線。沒有需要合併的重複種子寫入路徑，理由見下一節。

### 已完成與仍缺內容

`AgoraOwnerAdapter` 已註冊；BFF 的 `/internal/agora/platform-source/records` 路由與 Compose 的服務憑證設定已存在。Trainer 提交經 `TrainerSeedBridge`，已接線，維持不動。缺的是 controller 載入 `platform_sources`。

`AgoraSeedBridge` 與這個 connector 不是同一產物的兩條寫入路徑，兩者接受的種類沒有交集：

- bridge 接受 `consult_memo`、`committee_verdict`、`red_team_memo`、`seed_proposal`、`postmortem`、`evolution_decision`，自己呼叫 `store.save`，沒有 production caller。
- connector 回傳 `decision_lock`、`settled_arm`、`decision_journal`、`servant_insight`。

會診 memo、裁決、提案、postmortem 與演化決議目前沒有任何來源把它們送進來源管線。要不要送、由誰送，需要操作者另行決定，不在本項。

### 保留的正式流程

既有 source controller 納入 `platform_sources` → 已註冊 `AgoraOwnerAdapter` → 通用 pipeline → 知識庫／歸因／會議案卷；紀錄不經既有驗證 gate 不成為策略、規則或教訓。

### 執行步驟

1. 為 `platform_sources` 建立明確解析／去重／tenant／authority 規則，納入既有 desired-state checksum 及 requirement 計數；部署持有人 `persona-source-ingest-public-market` 與 `persona-source-ingest-agora-platform` 的資料不得互相覆寫。只留一個載入入口。
2. 確認四種紀錄進入通用 pipeline 後的去向符合 AGORA-PLATFORM-SOURCE-20261116 的驗收。connector 定義的 `source_kinds` 含 `strategy_seed_source`，要明確驗證這些紀錄不會未經 gate 被 distillation 物化成策略種子。
3. 由同一來源事件／版本生成穩定 idempotency key；cursor 續讀、回放與重啟不重複紀錄。
4. 在 storage manifest 登記這個來源的寫入。

### 真正的前置條件

- **ref**：PR #8926（open，任務 blocked）；**reason**：同樣修改 `services/source_ingestion/distillation_worker.py`，只是同檔協調，不是功能前置。
- **ref**：Agora owner 的 platform-source 路由契約（`services/control-plane/bff/agora/platform_source_router.py`）；**reason**：確認紀錄狀態、可見性、版本與租戶身分以它為權威來源。
- **ref**：hosted 的 platform-source 服務憑證與允許的 service actor 設定；**reason**：Compose 只有本機預設值，hosted 是否已設定尚未確認，開單前要查。

### 驗收條件

1. 只用預設配置啟動即可在 desired-state／readback 看到 Agora baseline 與其 checksum，重啟不重複 connector。
2. 一筆真實的 Agora 紀錄 → source record → 知識庫／歸因／案卷可追溯；錯 tenant 或不可讀的紀錄不流入。前提：Agora owner 端已有四種紀錄之一，hosted 現有筆數開單前要先查。依賴新成交或新結算的紀錄，在三位交易 Persona 恢復運作前不會出現（見文首）。
3. 同事件重放、cursor 續讀與 worker 重啟不重複紀錄或成本；失敗以原 queue 重試。
4. 這四種紀錄沒有未經既有 gate 而物化成策略種子；Trainer 來源不受影響。

### 遷移與刪除條件

- 本項不刪 `AgoraSeedBridge`、`extract_agora_seed` 或它的 `store.save`。它們沒有 production consumer，也不與 connector 重複；保留或刪除，等操作者決定那六種產物要不要成為種子來源之後再處理。
- 不新增第二個 seed DB、source scheduler 或發布事件 bus。

### 資源與寫入上限

數字來源：`default_desired_state.json` 與 `connector_definitions.py` 的 `default_limits`。

- **cadence**：每小時一次 pull。
- **size_and_count**：每次 pull 上限 200 筆、16 MiB、15 秒、每秒 2 次請求；設定最多可調到 500 筆。每次實際筆數與 bytes：開單前必須量測後填入。
- **growth_per_day**：開單前必須量測後填入。
- **cap**：每次 pull 的上限同上。儲存端的總量上限：開單前必須量測後填入。
- **cleanup**：開單前必須量測後填入。storage manifest 沒有這個來源的登記，開單時要補。不得全量掃私有聊天。

### 固定版本來源

- [services/source_ingestion/controller_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/controller_worker.py)
- [services/source_ingestion/default_desired_state.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/default_desired_state.json)
- [services/source_ingestion/connectors/agora_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/connectors/agora_owner.py)
- [services/source_ingestion/agora_seed_bridge.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/agora_seed_bridge.py)
- [services/source_ingestion/seed_materializer.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/seed_materializer.py)
- [services/source_ingestion/distillation_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/distillation_worker.py)
- [services/control-plane/bff/training/service.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/training/service.py)
- [services/source_ingestion/connector_definitions.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/connector_definitions.py)
- [services/control-plane/bff/agora/platform_source_router.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/platform_source_router.py)

### 範圍界線

- 不讓Agora互動直接越過review/gate成可交易策略。
- 不重做Trainer已存在的入口。

<a id="p07"></a>

## P07｜補 Research Demand 的實際引用與檢索影響驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 不開新單：登記簿 RC2「Case-file evidence asks Search for source types it does not index」列已把剩餘原因歸入 RC4 的 case-file 類別，並載明不再從該列開單一修正；新徵狀加進 RC4 那一列。

**登記簿：** RC4「case-file research evidence is repaired one symptom at a time」列（2026-12-10 成立的類別，open）。

### 既有任務與負責範圍

- RC4 該列的協調者持有整條鏈。步驟 1a、1b、1c 已合併並部署，登記簿記為尚未達成驗收；後續步驟由該列排序。
- RD-CASE-FILE-SEARCH-GRANT-20261208（已封存 done，#8638）
- MEMORY-KNOWLEDGE-HOSTED-ACCEPTANCE-20261113（live，in_progress，Human/Ops）
- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110（live，todo，Human/Ops）

### 缺口與影響

登記簿尚未記載、屬於這一項的事實只有兩點：

- 研究需求這一端的接線已存在：`research_demand._attach_case_file` 呼叫 `compose_case_file` 與 `demand_case_file_influence`。缺的不是這段程式。
- `acceptance/probes/case-file-research-demand-evidence` 已列在 `acceptance/state_probes.json`，等待自然產生的非測試引用。RC4 那一列沒有把這個 probe 列為待驗收項；補記時加在該列。

自然引用的前提：一輪成功的日循環開出真實的 research demand，且 Search 回得出與問題相關的研究內容。目前不成立（見文首）。

### 驗收條件

1. `acceptance/probes/case-file-research-demand-evidence` 在 hosted exit 0：固定時間點之後，至少一筆自然產生的 research demand 引用非測試的 Search 摘錄。exit 77 是還沒有樣本，不是通過。
2. 引用的內容與問題相關，由 RC4 該列的協調者依該列的驗收判定；本項不另訂標準。
3. 不以手動 demand、手動 Search 查詢或測試資料湊樣本。

### 資源與寫入上限

- **cadence**：沿既有 state probes；新增排程 0
- **size／count**：probe 只做 GET，最多 50 頁、每頁 100 筆、單次逾時 60 秒
- **growth per day**：0；本項沒有新的 hosted writer
- **cap／cleanup**：結果在既有的 state artifact，沿用 30 天保留

### 固定版本來源

- [services/research/research_demand.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/research_demand.py)
- [acceptance/probes/case-file-research-demand-evidence](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/case-file-research-demand-evidence)

<a id="p08"></a>

## P08｜收斂 Discovery 實際嘗試、needs_data 回饋與補池 timeout

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 既有任務續作：DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110-DEV（blocked）、TEMPLATE-SEARCH-CHILD-PROCESS-20261215（review_approved）、PERSONA-DEMAND-EMPTY-POOL-FILTER-20261215（review_approved）

**登記簿：** RC2「Strategy discovery produces nothing although every stage was merged and reported done」列（needs_data 與 template search 記憶體拒絕；needs_data 的實例由 #8926 自己加進該列，合併前 `origin/dev` 的登記簿還沒有）。補池 act timeout 在 RC2「Pool cycle act step times out while the research owner refreshes the collector query plan」列。

### 既有任務與負責範圍

- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110-DEV（live，blocked，等 Human/Ops）：PR #8926，needs_data 按 tenant／market／card 歸屬。
- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110（live，todo，Human/Ops）：原 W3 的 hosted 驗收。
- TEMPLATE-SEARCH-SAME-DAY-REUSE-MEASURED-MEMORY-20261212（已封存 done；#8843 已部署、未 accepted）：template search 因記憶體守衛零嘗試。hosted 讀取由登記簿該列的 discovery owner 負責。
- TEMPLATE-SEARCH-CHILD-PROCESS-20261215（live，review_approved；PR #8969）：#8843 部署後沒有通過 hosted 驗收，每次服務啟動只完成一次搜尋，之後都因記憶體被拒絕。改成每次搜尋在獨立子程序執行。
- PERSONA-DEMAND-EMPTY-POOL-FILTER-20261215（live，review_approved；PR #8977）：空池的需求把已供應的資料集算成缺少，候選因此全部被排除。登記簿 RC2「an empty pool's demand search excludes every candidate」列。
- RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212（已封存 done，#8824）
- PROBE-PERSONA-POOL-REFILL-CHAIN-20261209（已封存 done）
- 補池 act timeout：沒有任務。登記簿該列由 persona-loop owner 持有，處置是先看下一輪日循環。

### 修改與核對檔案

- `services/research/main.py`
- `services/persona/pool_autonomy_cycle.py`
- `services/research/template_demand_search.py`
- `services/research/alpha_replication/replication_controller.py`
- `acceptance/probes/persona-pool-refill`

屬於 #8926、由它的 owner 修改：`services/source_ingestion/discovery_summary.py`、`services/source_ingestion/hypothesis_compiler.py`、`services/source_ingestion/distillation_worker.py`、`services/persona/pool_autonomy_cycle.py`、`services/control-plane/persona/main.py`、`services/research/alpha_replication/card_production_wiring.py`。

### 缺口與影響

這一項是四件原因不同、owner 不同的事：

1. needs_data：compiler 的缺資料統計沒有 tenant 與市場歸屬，也沒有進到 Persona 的研究需求。PR #8926 處理這件事。
2. Template search 零嘗試：2026-12-11 兩次搜尋被記憶體守衛拒絕（`market_evaluation_over_memory`）。修正 #8843 部署後仍未通過，每次服務啟動只完成第一次搜尋；後續修正是 #8969。
3. 補池 act timeout：衡岳 2026-12-11 的日循環在 act 步驟逾時。登記簿記載的原因是 `POST /api/research/persona-demands` 在同一個請求內先做 `research_demand_store.open` 再做 `_refresh_collector_query_plan`（`services/research/main.py`），沒有在日循環的 15 秒 transport timeout 內回應（`pool_autonomy_cycle.py`）。這與 template search 的記憶體或 symbol-days 上限無關。demand 仍然建立了，`open` 是 idempotent；同步刷新 query plan 的成本尚未量測。
4. 空池的候選全被排除：2026-12-15 三個 `no_live_members` 需求各排除 7,000／7,000 個候選，原因 `missing_datasets_not_required`。修正是 #8977；登記簿註明只修這個篩選不會補滿池子，策略供應仍來自 template search。

### 已完成與仍缺內容

PR #8926：open，head `bb7274e85`。前一輪審查要求修改四點：跨租戶洩漏、Research 卡片准入被 `missing_datasets` 改變、市場歸屬不明確、manifest 的寫入量估算。任務 blocked，等 Human/Ops 改派不同家族的審查者後再審。#8926 不含 `template_demand_search.py` 或 `replication_controller.py` 的改動，也不處理零嘗試與 act timeout。

程式沒有「研究完成但無合格候選」的專用狀態名稱。現有的是 template search 的 `search_completed`、拒絕時的 `template_search_unavailable:<原因>`，以及 pool cycle 的 `not_attempted`。

市場資料已可供研究，不能將所有無策略結果都視為故障。

### 保留的正式流程

原source/distillation compiler → existing discovery summary/data needs → governed dataset/template search/replication gate → pool owner提議/審查/發布。

### 執行步驟

1. needs_data：沿 DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110-DEV。先由 Human/Ops 改派審查者並解除 blocked，再審目前的 head；合併後在同一 summary 讀回 tenant／market／card 需求與 `missing_datasets`。不新建需求表或第二 queue。
2. 零嘗試與空池篩選：不開新單。#8969 與 #8977 合併並部署後，由各自的協調者在下一次自然循環讀回：全部需求都完成搜尋、沒有 `market_evaluation_over_memory` 拒絕、空池需求不再以 `missing_datasets_not_required` 排除候選。
3. act timeout：在登記簿該列的 owner 看過下一輪成功的日循環之前不改程式。若仍逾時，先量測 `open_persona_research_demand` 內 `open` 與 `_refresh_collector_query_plan` 各自的耗時，由該 owner 決定處置並記回該列；需要修正時掛在該列開任務。
4. 區分「研究完成但無合格候選」與「根本未嘗試」：先確認 `search_completed` 加上 gate 結果是否已足夠。若要新增狀態名稱，掛在 RC2 discovery 列，寫明由哪個檔案發出、哪個讀者使用。沒有 alpha 不能誤判為接線故障，也不能以放寬門檻或假候選製造成功。

### 真正的前置條件

- **ref**：PR #8926；**reason**：它持有 compiler／summary／pool 的 needs_data 改動，再審通過前不能當作已處理。
- **ref**：P09；**reason**：只有使用基本面的候選依賴父卡資料正確性；純價量研究與 P09 可平行。
- **ref**：一輪成功的日循環；**reason**：步驟 2、3 與驗收 1、2、5、6 都要自然樣本。目前不成立（見文首）。

### 驗收條件

1. 最新自然 run 確實嘗試模板；不合格有合理 gate 原因，不以零嘗試冒充成功。前提：有一輪成功的日循環開出 research demand。
2. 合格樣本由 research artifact 到原 pool publication 可追；無合格時維持現金並留下正常完成結果。前提同上，且要有自然合格候選；沒有時這一條維持 pending。
3. memory/timeout/取消後無孤兒 worker 或重複計算；重啟能恢復同一 work。
4. #8926：tenant A 的資料缺口不出現在 tenant B；來源沒有 market 或有衝突時不歸為任何需求。以再審通過的 head 為準。
5. pipeline 完成研究但無合格候選，可與未嘗試區分；這不能取代合格候選交付。自然沒有合格候選時，候選登錄／入池／發布的子驗收維持 pending，與接線功能驗收分開記錄。
6. 補池的 act 步驟在 15 秒內完成，或登記簿該列有 owner 的處置決定。

### 遷移與刪除條件

- #8926 把沒有歸屬的舊表 `needs_data_cards`／`needs_data_counts` 留作歷史，不再寫入或讀取。合併後確認沒有其他讀者，才按原 retention 移除；不直接刪 DB 資料。
- 同日reuse與新run路徑共用原evaluation/gate owner，不添加平行排程。

### 資源與寫入上限

- **cadence**：沿自然 cycle 與既有 replication tick；無新排程。
- **size_and_count**／**growth_per_day**：`needs_data_demand` 最壞情況約 12,000 列（3.6 MB）／日。這是 #8926 目前 head 的估算，審查曾指出寫入量估算有誤，以再審後的 storage manifest 為準。新 run 的 peak RSS、CPU 與 artifact bytes：開單前必須量測後填入。
- **cap**：`MAX_EVALUATION_SYMBOL_DAYS` 31,200（`template_demand_search.py`）；`needs_data_demand` 最多 50,000 列、30 天到期（#8926）。
- **cleanup**：`needs_data_demand` 依 30 天到期；其餘遵守原 source/queue cleanup，不依賴新增常駐 daemon。

### 固定版本來源

- [services/research/template_demand_search.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/template_demand_search.py)
- [services/research/alpha_replication/replication_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/alpha_replication/replication_controller.py)
- [services/source_ingestion/discovery_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/discovery_summary.py)
- [services/source_ingestion/hypothesis_compiler.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/hypothesis_compiler.py)
- [services/source_ingestion/distillation_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/distillation_worker.py)
- [services/persona/pool_autonomy_cycle.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/pool_autonomy_cycle.py)
- [services/research/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/main.py)
- [https://github.com/ajoe734/pantheon/pull/8969](https://github.com/ajoe734/pantheon/pull/8969)
- [https://github.com/ajoe734/pantheon/pull/8977](https://github.com/ajoe734/pantheon/pull/8977)
- [https://github.com/ajoe734/pantheon/pull/8926](https://github.com/ajoe734/pantheon/pull/8926)
- [acceptance/probes/persona-pool-refill](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-pool-refill)

### 範圍界線

- 不為補池成功降低研究/風險門檻。
- 不以12/14早晨舊failure推論新版已失敗。

<a id="p09"></a>

## P09｜基本面 gate 接線的剩餘欄位、時點與成本驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Same strategy-discovery class (owner `2dc972b7`), residuals recorded only in the evidence of GATE-MARKET-FUNDAMENTALS-WIRING-20261212」列（#8945）。首次公告版本的前視風險另記在 RC2「Collector daily prices store the capture day as their availability」列，由行情資料 owner 決定。

### 既有任務與負責範圍

- GATE-MARKET-FUNDAMENTALS-WIRING-20261212（已封存 done）
- GATE-MARKET-FUNDAMENTALS-WIRING-20261212-DEV（已封存 done）
- GATE-MARKET-FUNDAMENTALS-WIRING-20261212-DEV-2（已封存 done）

- GATE-FUNDAMENTALS-FILER-COVERAGE-20261215（live，todo；等 TEMPLATE-SEARCH-CHILD-PROCESS-20261215）：涵蓋率只計算會申報的公司，ETF 不再讓基本面卡片永遠被擋。**涵蓋率的規則與 hosted 讀回都屬於它，不屬於本項。** 它也改 `template_demand_search.py`、`candidate_pool.py`、`vectorbt_adapter.py` 與 `test_gate_market_fundamentals.py`
- GATE-FUNDAMENTALS-FILER-COVERAGE-20261215-DEV（live，review_approved；PR #8972）：只加回歸測試基準

本項只包含下面四個程式殘項與版本標示。它們記在前三個任務 evidence 的 `residual_findings`，沒有任務承接；上面兩張任務的 artifacts 與部分殘項同檔，但 acceptance 沒有涵蓋這些殘項。

### 修改與核對檔案

- `services/research/template_demand_search.py`
- `services/research/alpha_templates/evaluator.py`
- `services/source_ingestion/candidate_pool_market_feed.py`
- `services/registry/candidate_pool.py`
- `services/research/vectorbt/adapter/vectorbt_adapter.py`
- `services/research/tests/test_gate_market_fundamentals.py`

### 缺口與影響

基本面 reader／evaluator／父卡均已接線。剩下四個程式殘項：

1. `alpha_templates/evaluator.py` 的 `_resolve_fast_zero_lag_env` 最後會退回只用欄位名查值（`zero_lag_fields.get(inp["field"])`），不檢查 dataset 歸屬。
2. `registry/candidate_pool.py` 的 `_dated_input_features` 只過濾 alias，複製出來的 dict 仍留著原始 key；`dataset.field` 下格式不良的未來列仍可能讓觀測驗證失敗。
3. `vectorbt_adapter.py` 的 `_measure_pit_history` 在 lookup 之後另外用未限定 dataset 的名稱與欄位檢查。
4. 成本：60×480 的 `replay_screened_views`，基本面卡 218.49 秒，日線卡 5.38 秒。原因是 `ScreenReplay.step_env` 遇到額外特徵或非日線輸入時回 None，退回一般路徑。

另有一個資料限制：基本面值的版本標記是 `provider_latest_revision_not_first_release`，是供應商最新修訂值，不是首次公告值，重編的季度有前視風險。

### 已完成與仍缺內容

保留#8889/#8899/#8902已交付成果；不要把已修factor_rule._lookup_raw_feature再當本項未修。涵蓋率目前被 ETF 拉低而擋住所有基本面卡片，由 GATE-FUNDAMENTALS-FILER-COVERAGE-20261215 修正與收證。

### 保留的正式流程

既有governed dataset/availability與fundamentals reader → market_from_dataset附加特徵 → 單一template/gate/Registry欄位解析 → 原research artifact。

### 執行步驟

1. 讓 fast-zero-lag、dated-input 與 `_measure_pit_history` 使用相同的 dataset.field membership；禁止 `tw_index_daily.close` 錯映為 stock close，保留合法 alias 相容。
2. 清楚標示資料版本與 availability：只有最新修訂值時保留限制，或由原 source owner 補版本；不把回測可得性宣稱成首次公告。
3. 不處理涵蓋率，也不為湊滿 60/60 回補資料。只核對四個殘項修正後，價量卡片的成員、交易與判定沒有改變，可沿用 #8972 的回歸基準。
4. 依原 memory 預算量測 60×480 等既有 fixture 的 CPU/RSS 和自然 run 耗時；處理基本面卡退回一般路徑的額外成本，不引入第二套 cache 權威。

### 真正的前置條件

- **ref**：GATE-FUNDAMENTALS-FILER-COVERAGE-20261215；**reason**：同檔。殘項 2、3 與成本項等它合併後再改；殘項 1 只在 `alpha_templates/evaluator.py`，可以先做。
- **ref**：行情資料 owner 對首次公告版本的決定（見登記簿）；**reason**：資料回補和首次公告版本需原 owner 授權來源；程式 membership 修正可先完成。
- **ref**：原Registry candidate-pool owner；**reason**：candidate_pool.py非Research單一模組，需對同一欄位契約協作。

### 驗收條件

1. 錯dataset的bare field被拒/needs_data，合法daily OHLCV與revenue/statements欄位可正確讀取。
2. 涵蓋率不足仍不算成功；本項不改涵蓋率規則、門檻或它的驗收。
3. 無首次公告版本時輸出明確限制，未來公告/修訂不能穿越as-of。
4. 相同 data revision 重播結果一致；資料 revision 改變使 cache 失效；記憶體/時間守原預算。自然 run 的耗時要等一輪成功的日循環開出使用基本面的研究；目前不成立（見文首），fixture 量測可先做。

### 遷移與刪除條件

- 刪除被canonical dataset.field解析取代且無consumer的bare-field fallback；保留有契約的alias及歷史artifact讀取。

### 資源與寫入上限

- **cadence**：沿既有 template/gate 請求；無新 job。
- **size_and_count**：現況是 60×480 fixture 上基本面卡 218.49 秒、日線卡 5.38 秒（GATE-MARKET-FUNDAMENTALS-WIRING-20261212 的 evidence）。修正後的 CPU/RSS/耗時：開單前必須量測後填入。
- **cap**：沿既有 memory 守衛與 31,200 symbol-days 限制；不建新的 persistent cache。
- **growth_and_cleanup**：無新 writer。若需 cache，先列 cap／invalidation／cleanup 並歸原 owner。

### 固定版本來源

- [https://github.com/ajoe734/pantheon/pull/8972](https://github.com/ajoe734/pantheon/pull/8972)
- [services/research/template_demand_search.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/template_demand_search.py)
- [services/research/alpha_templates/evaluator.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/alpha_templates/evaluator.py)
- [services/source_ingestion/candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/candidate_pool_market_feed.py)
- [services/registry/candidate_pool.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/candidate_pool.py)
- [services/research/tests/test_gate_market_fundamentals.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/tests/test_gate_market_fundamentals.py)
- [services/research/vectorbt/adapter/vectorbt_adapter.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/vectorbt/adapter/vectorbt_adapter.py)
- [services/source_ingestion/connectors/finmind_taiwan.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/connectors/finmind_taiwan.py)

### 範圍界線

- 不重做涵蓋率修正；那是 GATE-FUNDAMENTALS-FILER-COVERAGE-20261215 的範圍。
- 不把目前供應商最新財報值冒稱歷史首次公告值。
- 不重開已完成reader/父卡任務。

<a id="p10"></a>

## P10｜移除 survivorship 依函式名稱選擇資料入口的測試專用分支

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Survivorship attestation keeps a branch that only tests reach」列（#8945）

### 既有任務與負責範圍

- SOURCE-SURVIVORSHIP-ATTESTATION-WINDOW-READ-20261129（已封存 done）：加入 `attest_daily_bars_window`。
- 沒有 live 任務。檔案屬 RC2 行情資料／Source Ingestion 領域。

### 修改與核對檔案

- `services/source_ingestion/survivorship_attestation.py`
- `services/source_ingestion/candidate_pool_market_feed.py`
- `services/source_ingestion/runtime.py`
- `services/source_ingestion/tests/test_survivorship_attestation.py`
- `services/source_ingestion/tests/test_candidate_pool_market_feed.py`
- `services/source_ingestion/tests/test_tw_suspension_holidays_intake.py`
- `scripts/cleanup_market_run_files.py`
- `scripts/test_cleanup_market_run_files.py`

### 缺口與影響

`survivorship_attestation.py` 的 `attest_daily_bars_window` 用 `getattr(_read_closed_days, "__name__", "")` 判斷 `_read_closed_days` 是否被 monkeypatch：名稱仍是 `_read_closed_days` 時走 `_read_closed_days_from_store`，否則呼叫被替換進來的函式。產品程式因此留著一條只有測試會走到的入口。`attest_daily_bars_window_full` 沒有這個分支。

`candidate_pool_market_feed.py` 的 `_read_closed_days`、`_suspension_captures`、`_read_bars_from_daily_bars` 沒有 production caller；`_read_closed_days` 只剩上述分支引用。

`scripts/cleanup_market_run_files.py` 的 `KNOWN_RUN_FILE_READERS` 把 `_read_bars_from_daily_bars` 記為 `switched_marker`。腳本本身只用 `switched` 布林值；標記字串只在兩個測試裡被斷言存在（`scripts/test_cleanup_market_run_files.py` 與 `tests/test_candidate_pool_market_feed.py`）。這是子字串比對，刪掉 wrapper 後 `_read_bars_from_daily_bars_with_adjustment` 仍會讓它通過，所以這個標記無法區分 wrapper 還在或已刪。

### 已完成與仍缺內容

原raw run-file回讀/歷史格式仍有正當consumer與負向測試，不能把全部reader當廢碼刪。此工作先遷移test seam與marker，最後才刪被替代wrapper。

### 保留的正式流程

survivorship owner → canonical store reader（自身可讀summary/必要raw fallback）→同一attestation；測試在該正式reader邊界注入，不按函式名稱改產品流程。

### 執行步驟

1. 將測試改在 `_read_closed_days_from_store` 或正式 owner port 提供受控輸入（目前 `test_survivorship_attestation.py` 以 `monkeypatch.setattr(feed, "_read_closed_days", ...)` 注入）；刪 survivorship 中按 `__name__` 選入口的條件與舊 reader import。
2. 逐一盤點 `_read_closed_days`、`_suspension_captures`、`_read_bars_from_daily_bars` 與 `runtime.py` 的 `_scan_run_file_symbols` 的外部測試、動態注入與 cleanup marker。
3. 把 `switched_marker` 改成只會命中現行 caller 的字串，並同步更新上述兩個測試；不能因字串消失誤判未遷移，也不能因子字串仍在誤判 wrapper 還在。
4. 仍用的raw reader保留於同一authority內；零consumer helper及只測舊wrapper本身的冗餘測試在遷移後刪除。

### 真正的前置條件

- **ref**：原Source資料讀取owner；**reason**：確認summary缺失/歷史raw資料回讀仍可用，不能破壞survivorship或retention安全判斷。
- **ref**：scripts/cleanup_market_run_files.py owner；**reason**：標記字串與兩個測試要在同一變更更新。

### 驗收條件

1. 產品邏輯不再依monkeypatch函式名稱分流，所有正式讀取走同一store reader。
2. summary存在、summary缺失、corrupt store、官方休市、雙市場無資料、停牌/下市與cache invalidation原案例仍通過。
3. cleanup dry-run仍正確列出已切換與未切換consumer，沒有把有效歷史fallback刪掉。
4. 全庫引用、dynamic binding與Compose檢查後被刪symbol無執行caller；變更不新增writer。

### 遷移與刪除條件

- 死碼清理刪除的 17 個函式（見 [04](04_ENTRYPOINT_AND_DELETION_REGISTER.md)）不含本項的 reader。本項涉及讀者遷移，要先完成步驟 1–3 才能刪。

### 資源與寫入上限

- **cadence**：無新增job/請求。
- **cap**：沿既有window memo/reader budgets。
- **growth_and_cleanup**：無新writer；減少相容入口；永久資料刪除不在此工作。

### 固定版本來源

- [services/source_ingestion/survivorship_attestation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/survivorship_attestation.py)
- [services/source_ingestion/candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/candidate_pool_market_feed.py)
- [services/source_ingestion/tests/test_survivorship_attestation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_survivorship_attestation.py)
- [services/source_ingestion/tests/test_candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_candidate_pool_market_feed.py)
- [services/source_ingestion/tests/test_tw_suspension_holidays_intake.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_tw_suspension_holidays_intake.py)
- [scripts/cleanup_market_run_files.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/cleanup_market_run_files.py)
- [scripts/test_cleanup_market_run_files.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/test_cleanup_market_run_files.py)
- [services/source_ingestion/runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/runtime.py)

### 範圍界線

- 不刪測試需要的原始資料樣本。
- 不以rg零結果單獨判死碼。

<a id="r01"></a>

## R01｜修好 signed SELL terminal 測試，並確認 usability validation 讀得到資金池

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

**處置：** 需要新任務

**登記簿：** RC2「Same class (test files no CI job runs), instance 2026-12-15」列（#8945）

### 既有任務與負責範圍

- INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107（已封存 done）：AC 6 要求 persona validation 模組接受 signed quantity 與 rejection terminal，並有測試涵蓋。
- CI-EVERY-TEST-FILE-RUNS-20261119（已封存 done，#7620）：建立 CI 豁免清單。
- 沒有 live 任務處理這個測試。四個 live 的 blocked 任務持有 `paper_runtime.py`（PAPER-PARKED-DECISION-SETTLE-BEFORE-RETIREMENT-R2-20261130、PAPER-SUBMISSION-AT-TARGET-NOT-RISK-REJECTION-20261130、MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201、PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202）；修正若要動它，先協調。

### 修改與核對檔案

- `scripts/test_probe_dev_runtime_paper_lifecycle.py`
- `docs/operations/ci-test-inventory.json`
- `services/persona/agent_usability_validation.py`

只核對、不預期修改：`services/execution/lean_runtime/paper_runtime.py`、`services/capital/risk_policy.py`、`scripts/ci_test_inventory.py`。

### 缺口與影響

`test_execute_signals_accepts_a_real_negative_sell_fill` 在 `origin/dev` 失敗。測試直接呼叫產品函式 `_execute_signals`，只給一筆方向為 SHORT 的 SELL signal，沒有自己的 account 或持倉 fixture。

失敗的經過：`_execute_signals` 建立 `PaperRuntimeService` 時沒有傳 `capital_pool_reader`；runtime 的 `_ensure_starting_cash` 改用 `read_capital_pool_record`，它只在 `PANTHEON_CAPITAL_POOL_STORE_PATH`、`CAPITAL_DATA_DIR`、`PANTHEON_GOVERNANCE_DATA_DIR` 或 `DEPLOYMENT_DATA_DIR` 指到含該 pool 的 store 時才讀得到。測試環境都沒設，於是丟出 `starting cash unavailable`，下單被記為 `invalid_market_fill`。這個原因不在 `PAPER_GATE_REJECTION_REASONS` 內，所以既不算 fill，也不算 rejection 或 no trade，斷言失敗。

整個測試檔自 2026-11-19 起列在 `docs/operations/ci-test-inventory.json` 的豁免清單，CI 的 Test sweep 不執行它；檔內其餘 78 個測試項也因此沒有 CI 執行。

### 已完成與仍缺內容

同一選集的其餘五個 terminal 分類案例通過。`origin/dev` 不含死碼清理，同樣失敗，所以這個失敗與清理無關。這不是已證實的 hosted 交易失敗。

尚未確認兩件事：

- `_execute_signals` 在正式的 usability validation 流程中（同檔有三處呼叫）是否讀得到 `pool-usability-<persona>` 的 capital pool。讀不到的話，這是產品缺陷，不只是測試問題。
- 資金可讀之後，沒有持倉的 SHORT SELL 在現行規則下會成交為 -3.0，還是被拒。

### 保留的正式流程

`_execute_signals` → 現有 `PaperRuntimeService` → 真實 signed fill → 既有 `classify_paper_terminal_events` 分類；不得放寬 runtime 權威或把無效 fill 當成功。

### 執行步驟

1. 先確認正式 usability validation 流程的 capital pool 來源：`pool-usability-<persona>` 的紀錄由誰建立，`_execute_signals` 執行的環境是否設定了上述 store 路徑。讀不到時，把它當 validation／runtime 缺陷提出並登記，不在測試裡繞過。
2. 正式流程讀得到時：測試用 `tmp_path` 建立含 `pool-usability-persona-terminal` 的 capital pool store，以 `monkeypatch.setenv("PANTHEON_CAPITAL_POOL_STORE_PATH", ...)` 指過去。不用假 cash 或 default fallback。
3. 確認 SHORT SELL 的預期結果，再決定保留 `fill_quantity == -3.0` 的斷言，或先建立持倉再賣。保留 fill count/rate 與無 rejection/no-trade 的原斷言。
4. 保留缺 starting cash 的獨立拒絕案例，斷言沒有成交及資金變動。
5. 測試通過後，在同一變更移除 `ci-test-inventory.json` 的這一筆豁免，讓 Test sweep 開始執行整個檔案。移除前先確認其餘 78 項在 CI 環境通過；豁免紀錄是 2026-11-19 在開發機量到的 1 failed、78 passed。

### 真正的前置條件

- **ref**：原 Paper Runtime 的 capital authority 與持倉規則；**reason**：測試應符合現行規則，不改正式交易政策。
- **ref**：持有 `paper_runtime.py` 的四個 live 任務；**reason**：只在步驟 1 的結論需要改 runtime 時適用。

### 驗收條件

1. 指定的 negative SELL 測試穩定通過，沒有網路依賴。
2. 缺 starting cash 時明確拒絕、零 fill、零資金更新。
3. signed fill、risk gate rejection、recorded no trade與broker error四類仍分開；missing terminal仍使驗證失敗。
4. `ci-test-inventory.json` 不再列這個檔案，CI 的 Test sweep 執行它且全部通過。

### 遷移與刪除條件

- 移除豁免清單的這一筆；不刪產品 terminal assertions。

### 資源與寫入上限

- **cadence**：僅單元/整合測試。
- **cap**：無新runtime writer。
- **growth_and_cleanup**：沿pytest tmp_path與原fixture生命週期。

### 固定版本來源

- [scripts/test_probe_dev_runtime_paper_lifecycle.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/test_probe_dev_runtime_paper_lifecycle.py)
- [services/persona/agent_usability_validation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/agent_usability_validation.py)
- [services/execution/lean_runtime/paper_runtime.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/execution/lean_runtime/paper_runtime.py)
- [services/capital/risk_policy.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/capital/risk_policy.py)
- [docs/operations/ci-test-inventory.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/operations/ci-test-inventory.json)
- [scripts/ci_test_inventory.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/ci_test_inventory.py)

### 範圍界線

- 死碼清理（17 個函式，見 [04](04_ENTRYPOINT_AND_DELETION_REGISTER.md)）不修這個測試。
- 不修改真實hosted資金、持倉、order或stored history。

### 基線重現方式

- **command**：python -m pytest -q scripts/test_probe_dev_runtime_paper_lifecycle.py -k 'classifier_keeps_signed or execute_signals_'
- **selection_result**：5 passed, 1 failed, 73 deselected
- **single_test_command**：python -m pytest -q scripts/test_probe_dev_runtime_paper_lifecycle.py::test_execute_signals_accepts_a_real_negative_sell_fill
- **baseline_source**：`origin/dev`；這三個檔案與 3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad 相同
- **baseline_result**：same single test failed, 1 failed
- **sanitized_diagnostic**：starting cash unavailable: capital pool [test fixture pool] not readable
- **sanitized_assertion**：expected 1 terminal outcomes, got 0 fills, 0 rejections, 0 no trades
- **failure_class**：CI 豁免中的既有失敗；`_execute_signals` 讀不到 capital pool
