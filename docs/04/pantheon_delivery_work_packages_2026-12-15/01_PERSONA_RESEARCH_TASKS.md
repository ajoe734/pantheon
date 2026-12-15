# Persona、工具學習與研究工作項目 — 2026-12-15

[回到總索引](00_README.md)

以下編號是本文件的交付索引。由既有 owner 對照 canonical TaskStore／Problem Register 接續原工作；不依本清單另開同義任務，也不把已完成的子範圍重開。`current_state` 為固定版本盤點，當日 hosted 狀態須由原正式收證流程確認。

<a id="p01"></a>

## P01｜把真實工具 receipts 接入既有 P3-A 量測 owner

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PERSONA-TOOL-P3-A-20261201
- PERSONA-TOOL-P2-C-20261201

### 修改與核對檔案

- `services/openclaw-gateway-adapter/persona_tool_broker.py`
- `integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`
- `services/persona/tool_usage_measurements.py`
- `services/persona/write_owner.py`
- `services/persona/test_tool_usage_measurements.py`

### 缺口與影響

PersistentToolMeasurementOwner.record_receipts 目前正式 caller 只找到 Persona HTTP handler；沒有找到 broker/native MCP/Research 終態向此 owner 投影的完整自動生產鏈。

### 已完成與仍缺內容

量測 owner、驗證規則、持久 metadata、HTTP 端點與測試已存在。這是補正式 producer/caller 的工作，不重做量測模型。

### 保留的正式流程

原工具執行 owner 產生 terminal receipt → 以來源事件與 attempt 身分投影到既有 Persona tool_measurement_owner → 既有 work summary/readback。

### 執行步驟

1. 對照實際 brokered、native MCP、Research async job 的成功、拒絕、timeout、late success、retry receipts，寫出一張 producer/field 映射；不能從模型文字推算曾執行。
2. 選擇既有 producer 終態持久化點輸出 bounded projection；同一事件重送沿既有 idempotency 去重，真正 retry 保留新的 attempt 與成本。
3. producer 綁定 tenant/persona/work/run/tool/version/profile revision；cost 無權威數據時保留 unknown，不能填假 0。
4. 在 owner 故障或重啟時，以既有 receipt/outbox/replay 能力補投，不新增第二組 job store；回讀明列 added/replayed/rejected/pending。
5. 更新 owner service-bound 測試與唯讀 acceptance probe；加入原始來源收據與 measurement 的一一對帳。

### 真正的前置條件

- **ref**：P2-C 的至少一個真實已啟用工具；**reason**：第一個服務實例的 hosted 正向驗收需要真實 terminal receipt；接線與失敗測試可先進行，不等待所有 OSS。

### 驗收條件

1. 一個真成功、一個真失敗或 timeout、一次真正 retry 的 receipt/attempt/work/cost 數可對帳。
2. 同一 receipt 重投、同一事件跨副本並發不重複計量；服務重啟後結果不變。
3. late success 不把已計過的一次工具執行再計一次；保留有意義的終態演進。
4. 缺成本/時間/品質欄位回 unknown 或 pending；錯 tenant、錯 persona、未驗證 producer 被拒絕。
5. 新投影停用時原工具仍可執行，原始 owner receipts 不丟失。

### 遷移與刪除條件

- 保留 broker audit/OpenClaw trace/Research receipt 的各自審計責任；列出同一 producer 指標的重複計算點，在 consumer 遷移後刪除重複投影，禁止新增平行 receipt 權威。

### 資源與寫入上限

- **cadence**：每個真實 terminal receipt/attempt；不得另加定時掃全庫。
- **caps**：沿用每 Persona 200 receipts、100 work summaries、100 replay receipts；每筆16 evidence refs；reason/ref 長度200。
- **growth_and_cleanup**：記錄每日事件數、平均/最大 bytes、30 Persona估算；沿既有 bounded pruning 與 metadata writer 更新 storage manifest，測重啟及滿額回收。

### 固定版本來源

- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts)
- [services/persona/tool_usage_measurements.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_usage_measurements.py)
- [services/persona/write_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/write_owner.py)
- [services/persona/test_tool_usage_measurements.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_tool_usage_measurements.py)

### 範圍界線

- 不新增工具引擎、計費權威或第二份資料庫。
- 不把策略沒有 alpha 算成工具失敗。

<a id="p02"></a>

## P02｜把 P3-B 工具經驗 writer 接進 production startup 與下一輪 recall

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PERSONA-TOOL-P3-B-20261201
- MEMORY-WRITEBACK-WIRING-20261112

### 修改與核對檔案

- `services/control-plane/persona/main.py`
- `services/persona/persona_cycle_controller.py`
- `services/persona/write_owner.py`
- `services/persona/tool_experience.py`
- `services/persona/test_tool_experience.py`

### 缺口與影響

production main.py 建立 CycleOwners 時未提供 tool_experience_writer；預設 None 使 write_tool_experiences 直接 no-op。測試手動注入 writer，未涵蓋真實 startup。

### 已完成與仍缺內容

write_owner.create_app 已建立 app.state.tool_measurement_owner 與 app.state.tool_experience_owner；read path 可從 Memory owner 讀回，應直接重用這些已建立的實例。

### 保留的正式流程

既有 Persona app.state.tool_experience_owner → production CycleOwners callback → synthesize_and_deliver/既有 Memory writeback → 下一輪 observe_tool_experiences/project_relevant_tool_experiences。

### 執行步驟

1. 在正式 startup 明確注入既有 app.state owner 的 callback；若日循環被啟用而必要 owner 缺失，留下可診斷狀態，不能再默默成功。
2. 以完成的 work/receipt 及假說類別挑選可綜合對象，沿用至少兩個 real works、非模擬樣本與同資料商中斷歸因規則。
3. 沿用既有 outbox 與 Memory typed payload；Memory 暫時故障可重試，不能另開經驗儲存服務。
4. 下一輪依 persona/tenant/tool version/profile revision/資料範圍召回；記錄採用、忽略、重新測試的理由與 experience refs。
5. 新增從真實 app lifespan/startup 建構出 controller 的整合案例；禁止測試只用手工 CycleOwners 注入來代替本項。

### 真正的前置條件

- **ref**：P01；**reason**：跨輪 hosted 正向驗收需由真實 producer 生成 measurements；startup 接線可先做。
- **ref**：PR #8926；**reason**：同樣修改 services/control-plane/persona/main.py；由原 owner 先整合/協調同檔修改，避免平行衝突。 此為同檔整合協調，不是功能前置；不等待#8926整項accepted才開發startup接線。

### 驗收條件

1. 由正式 startup 跑 Day N 至既有 measurement/experience/Memory；Day N+1 可回讀並在真實 OODA 引用。
2. 重跑同一 cycle 與重啟重送不產生重複經驗；Memory outage 後恢復可完成原 outbox。
3. 只有一個 real work、只有模擬樣本、過期或已撤權工具時不把經驗當可採用事實。
4. tenant/persona 隔離、同義工具去重、共用 provider outage 分組與版本漂移仍通過。
5. 停用新經驗投影不破壞一般事件 Memory 寫回。

### 遷移與刪除條件

- P3 writer/reader 是待接線的既有產品功能，不能列成廢碼刪除。
- 不另建 Memory store；若接線時發現舊同職責投影，先列 caller 遷移再刪。

### 資源與寫入上限

- **cadence**：隨既有自然 Persona cycle，每完成work集合增量綜合。
- **caps**：既有 outbox40、Observe最多5則/6144bytes、摘要512字元、refs16、TTL90天；至少2個real works。
- **growth_and_cleanup**：測每日每Persona上限與outbox滿額/失敗回收；storage manifest指向既有writer，不新增常駐worker。

### 固定版本來源

- [services/control-plane/persona/main.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/persona/main.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [services/persona/write_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/write_owner.py)
- [services/persona/tool_experience.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/tool_experience.py)
- [services/persona/test_tool_experience.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/test_tool_experience.py)
- [https://github.com/ajoe734/pantheon/pull/8926](https://github.com/ajoe734/pantheon/pull/8926)

### 範圍界線

- 不把一般 Memory 已修復的歷史 pair 重開成同一缺陷。
- 不新增日循環排程、不為收證觸發實盤。

<a id="p03"></a>

## P03｜接上 P3-C 治理建議的生產者與既有執行回件

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PERSONA-TOOL-P3-C-20261201
- PERSONA-TOOL-P1-B-20261201

### 修改與核對檔案

- `services/persona/tool_lifecycle_governance.py`
- `services/persona/tool_profile_revisions.py`
- `services/persona/persona_cycle_controller.py`
- `services/persona/write_owner.py`
- `services/persona/test_tool_lifecycle_governance.py`

### 缺口與影響

submit_recommendation 與 execute_governance_decision 的正式 caller 僅見各自 HTTP handler，未見自然 experience/治理決議的完整驅動鏈。

### 已完成與仍缺內容

建議、canary、核准決議驗證、profile revision 與撤回規則已實作；缺的是實際 producer/consumer 接線與自然回件。

### 保留的正式流程

P3 experience/品質結果 → 既有 tool_lifecycle_owner recommendation → 原 Governance 決議 → 原 profile/request owner 執行 → 下一輪重新讀 capability snapshot。

### 執行步驟

1. 將具 evidence refs 的 retain/deprioritise/disable/replace 建議接到既有 owner，保存影響範圍與理由；降低偏好不得直接改 grant。
2. 在既有治理決議消費點呼叫 execute_governance_decision，保留 decision/ref/revision/idempotency 關係；不要另做 grant writer。
3. replacement 沿現有受權 canary 比較執行，然後由原 owner 切換；對在途 job、cache 與舊 session 留下結果。
4. OODA 下一輪重讀可用集合，記錄替代工具/無可用工具的選擇及真實研究回件。

### 真正的前置條件

- **ref**：P01/P02；**reason**：自動建議的正向案例需要真實量測及經驗；治理 consumer 的拒絕/replay 測試可獨立。
- **ref**：既有 P1-B profile/grant owner；**reason**：權限改動維持原決議與revision權威。

### 驗收條件

1. retain/deprioritise 只改既定偏好；未因偏好偷改 grant。
2. 有權決議可執行一次；未核准、過期、錯scope、重放錯revision均留下拒絕。
3. 舊session、待開始job與新session在撤回後符合原政策；tenant B不受tenant A影響。
4. 替換成功後下一輪真的使用新工具；被拒版本不能調用；執行中費用與取消結果可對帳。

### 遷移與刪除條件

- 列出既有 grant/disable writer、cache與wrapper；consumer遷移後刪重複寫入點，保留其他tenant仍使用的connector及歷史artifact。

### 資源與寫入上限

- **cadence**：隨experience更新及既有governance decision，不另加全量掃描。
- **caps**：既有每Persona最多50 recommendations、每項16 evidence refs、10 alternatives、10 affected workflows、canary最多10repeats。
- **growth_and_cleanup**：既有metadata owner bounded prune；測滿額、重試及restart；更新原storage budget。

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

### 既有任務與負責範圍

- PERSONA-TOOL-P0-A-20261201
- PERSONA-TOOL-P0-B-20261201
- PERSONA-TOOL-P0-C-20261201

### 修改與核對檔案

- `integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts`
- `services/openclaw-gateway-adapter/persona_tool_broker.py`
- `services/persona/runtime_profile.py`
- `services/persona/persona_cycle_controller.py`
- `docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md`

### 缺口與影響

限定two-tenant P0-B及native call關聯已有成果，但每種現役runner/role/purpose的runtime identity、native Tool Search與child lifecycle不能由單一registration probe推定全通。

### 已完成與仍缺內容

保持已通過子範圍；缺證據的runtime矩陣項明列 unknown/deferred，不重做 Capability Snapshot 或 OpenClaw child API。

### 保留的正式流程

普通Persona/session → 既有Capability Snapshot與Tool Search → native call或sessions_spawn/sessions_yield → child回件 → 同一work/run的OODA決策。

### 執行步驟

1. 依實際部署列runner版本、tool清單、MCP identity/schema digest、profile revision、角色/purpose及已驗收項。
2. 補每個尚缺的現役組合之host身分與call_id/child_id關聯；無法驗證者不假裝invocable。
3. 以既有工作證明Persona能自行選查詢/委派/等待/接回結果；必要時修同一broker/plugin的缺陷，不新建dispatcher。
4. 在所有caller切換後刪失效Persona專用fallback；保留operator入口與consultation deny-all的既有不同責任。

### 真正的前置條件

- **ref**：現役OpenClaw runtime與P0已有限定證據；**reason**：以真實版本補缺項，不將既有成果歸零。

### 驗收條件

1. 一般Persona能查自身可用集合、執行一個真實tool及一個child任務，parent/child/receipt關係完整。
2. 在tool被拒/撤回、child超時/重試時有正確終態且不以模型文字當成功。
3. consultable/正式會診purpose不取得一般Persona工具權限。
4. 同一工具的offered/used/effective計數與真實call receipts一致，未調用不計使用。

### 遷移與刪除條件

- Capabilities資料投影與broker是不同責任；僅刪已無consumer的舊Persona fallback，不刪operator或consultation契約。

### 資源與寫入上限

- **cadence**：既有session/native hooks/child lifecycle；新增驗收為單次有界readback。
- **caps**：沿原run/child/receipt caps；先列出實際值和現役組合數，保留existing bounded audit。
- **growth_and_cleanup**：新增欄位若持久化，附每次call bytes與原retention；禁止另開trace store。

### 固定版本來源

- [integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts)
- [services/openclaw-gateway-adapter/persona_tool_broker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/openclaw-gateway-adapter/persona_tool_broker.py)
- [services/persona/runtime_profile.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/runtime_profile.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P0_CAPABILITY_VISIBILITY.md)

### 範圍界線

- 不重做sessions_spawn/sessions_yield。
- 不把開發Supervisor派工當作產品Persona委派。

<a id="p05"></a>

## P05｜核對各 OSS 能力的既有入口，按各自 gate 續作啟用／收證

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- PERSONA-TOOL-P2-A-20261201
- PERSONA-TOOL-P2-B-20261201
- PERSONA-TOOL-P2-C-20261201
- OSS-A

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

以現有P2 worker activation/owner任務逐項交付；不新增統計/回測引擎、worker registry或experiment store。

### 保留的正式流程

Persona原工具集合 → 原Gateway MCP facade/獨立owner binding → 已啟用真實OSS backend → 原Research/Experiment Authority的artifact與readback。

### 執行步驟

1. 更新每一既有worker的adapter presence/runtime composition/registry/activation/backend/data entitlement/MCP identity/schema/profile/receipt/artifact/replay矩陣。
2. 先驗一個已准許的statsmodels或既有獨立工具，逐一完成各worker原activation任務；未達條件維持deferred。
3. 把false stub成功與真實backend結果分開；正式入口不得以sample fallback產生成功artifact。
4. 對同一owner現存REST與MCP僅保留薄協定轉接，與既有Experiment Authority共用job/artifact權威。

### 真正的前置條件

- **ref**：P04與各worker原activation/data proof；**reason**：每項能力只依自己的runtime/資料/配額前置，不等待整個工具庫或全系統。

### 驗收條件

1. 每一聲稱可調用能力均有session handshake/list/describe/call與owner receipt/artifact獨立讀回。
2. 缺backend、資料不允許、worker deferred、超配額時拒絕/待處理，不能返回stub成功。
3. 取消、timeout、restart/replay與原job權威一致；不產生重複實驗或計量。
4. 原Persona與另一獨立Persona在各自授權範圍可重播；歷史artifact仍可讀。

### 遷移與刪除條件

- stub明確隔離測試用可保留；只刪正式入口的已被替代sample成功分支。
- unused但屬原藍圖的Qlib/FinRL/RLlib adapters屬待交付能力，不因尚未啟用整批刪除。

### 資源與寫入上限

- **cadence**：按需job；沿Gateway既有quota/timeout/job retention。
- **caps**：每個worker以原activation合約的CPU/RSS/時間/並行/輸出bytes為準，填實測值才可標invocable。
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

每個slice由原owner獨立交付/保持deferred；優先statsmodels及已存在的Research Authority vectorbt/QuantLib入口。P01收據接線與其他工作不等待所有OSS啟用。OpenClaw runtime驗收歸P04；LEAN只走既有handoff，不另建研究MCP交易入口。 本項是分項能力矩陣，不是要求所有 OSS 同時啟用；未核准或資料未就緒者可維持 deferred，不能作其他 P0 工作的全域前置。

### OSS 分項矩陣

以下 12 項沿原 owner 分別判斷啟用、收證或保持 deferred；不是額外 12 個一律必做的 P0 任務。

#### P05-SM｜statsmodels

**既有任務與負責範圍**

- PERSONA-TOOL-P2-B-20261201
- PERSONA-TOOL-P2-C-20261201
- RES-ACT-STAT-001-V2

**已完成與仍缺內容**

Gateway registry原始狀態deferred；只有此worker可由現有isolated MCP readiness升為invocable，仍受connector/real backend/sandbox gate約束。未在本輪取得hosted新call證據。

**current_owner_path**

ResearchWorkerMcpFacade → dispatch_isolated_statsmodels_job → 原Gateway store/sandbox/worker

**next_slice**

核對已部署flags與sandbox；普通Persona完成一筆真實governed diagnostic，沿原owner讀回job、artifact及P3-A receipt。

**真正的前置條件**

該worker既有activation證據、governed dataset與普通Persona tool grant；不等待其他OSS。

**驗收條件**

真實backend有確定artifact；缺gate/授權/資料時明確拒絕；timeout/cancel/restart不留active job或重複計費。

**資源與寫入上限**

現有default active jobs4、CPU30秒、wall30秒、memory2048MiB、output262144bytes；sandbox clamp最高CPU/wall60秒、memory4096MiB、output1MiB。驗收記錄實際配置與峰值，不擅自上調。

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

- PERSONA-TOOL-P2-C-20261201
- PERSONA-TOOL-DEV-B-20261202
- 既有vectorbt activation owner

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

- PERSONA-TOOL-P2-C-20261201
- PERSONA-TOOL-DEV-B-20261202
- RES-ACT-QUANTLIB-001-V2

**已完成與仍缺內容**

Gateway facade仍deferred；Research Authority MCP獨立pricing_run_analytics已存在並標QuantLib1.43，flag/owner approval/broker grant各自驗證。本輪45個相關定價/regime測試通過不等於hosted call已驗收。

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

- P2-QLIB-PROD-DATA-ACTIVATION-001
- PERSONA-TOOL-P2-A-20261201
- PERSONA-TOOL-P2-B-20261201

**已完成與仍缺內容**

adapter、worker、preflight與Persona驗證composition已存在；Gateway與Research Authority MCP保持deferred，不能由sample workflow推定一般Persona可用。

**current_owner_path**

原Qlib activation/data proof → services/research/qlib/preflight.py與worker.py → 原Research/Registry draft artifact契約

**next_slice**

續原activation task補目標universe資料/StrategySpec及真實LightGBM evidence；通過該gate才給同owner薄MCP mapping。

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

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001
- PERSONA-TOOL-P2-A-20261201

**已完成與仍缺內容**

worker/adapter/activation smoke存在；Gateway及Research Authority MCP deferred。歷史bounded smoke的依賴錯誤證據不等於當前真實backend成功。

**current_owner_path**

services/research/finrl/activation_smoke.py → 原FinRL worker/adapter → 既有research-only artifact契約

**next_slice**

續原RL activation owner核對真實backend依賴及governed train/eval資料，完成有界train/eval讀回後再決定是否Expose Persona工具。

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

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001
- PERSONA-TOOL-P2-A-20261201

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

- P2-RL-UPSTREAM-RUNTIME-SMOKE-001
- PERSONA-TOOL-P2-A-20261201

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

- P2-TRL-RUNTIME-DATA-ACTIVATION-001
- OSS-NEXT-002
- PERSONA-TOOL-P2-A-20261201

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

- LP-001 Learning owner
- PERSONA-TOOL-P2-A-20261201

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

- IMITATION-TRADER-SHADOW-COMPARISON-20261127
- 既有Policy Learning imitation owner
- LP-002 offline harness owner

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

- LP-003 Registry experiment owner
- PERSONA-TOOL-P2-A-20261201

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

- P2-WANDB-ONLINE-SYNC-001
- LP-003 Registry experiment owner

**已完成與仍缺內容**

Registry offline/SDK online backend已存在但各有gate；Gateway明示不dispatch W&B worker，僅capability metadata。不能再建Research worker來重複同步。

**current_owner_path**

RegistryExperimentAdapter → 原WandbOnlineBackend或顯式offline backend → 同一experiment記錄

**next_slice**

續原online sync owner檢查允許的project/credentials與一次upload/readback；普通Persona只使用原受權tracking讀回。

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

## P06｜Agora 預設來源接線及策略種子單一寫入流程

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- DATASTRAT-IDS-005
- 既有Source Ingestion/Agora owner

### 修改與核對檔案

- `services/source_ingestion/controller_worker.py`
- `services/source_ingestion/default_desired_state.json`
- `services/source_ingestion/connectors/agora_owner.py`
- `services/source_ingestion/agora_seed_bridge.py`
- `services/source_ingestion/seed_materializer.py`
- `services/source_ingestion/distillation_worker.py`
- `services/control-plane/bff/training/service.py`

### 缺口與影響

default_desired_state.platform_sources有Agora baseline；controller load_desired_state只讀personas/data/items。專用loader與AgoraSeedBridge只有定義/export/測試。另一條已註冊AgoraOwnerAdapter→通用pipeline→distillation→SeedMaterializationService可寫seed，存在兩套種子寫入能力被日後同時接上的風險。

### 已完成與仍缺內容

Trainer提交確實呼叫TrainerSeedBridge，保持其已接線成果。Agora connector與蒸餾能力已存在；缺預設來源載入與published-artifact/IDS規則的唯一生產組合。

### 保留的正式流程

既有source controller納入platform_sources → 已註冊AgoraOwnerAdapter → 通用pipeline/distillation → SeedMaterializationService唯一seed持久化；Agora bridge提供必要分類/信任/lineage轉換，不能另起第二個event writer或排程。

### 執行步驟

1. 為platform_sources建立明確解析/去重/tenant/authority規則，納入既有desired-state checksum及requirement計數；部署持有人與persona owner資料不得互相覆寫。
2. 對published memo/verdict/proposal/postmortem/evolution逐項映射現有connector回件與IDS record；未發表聊天與撤回/無權artifact不得產生可用seed。
3. 把AgoraSeedBridge中的分類、redaction、trust profile、negative-memory與extraction ref接入同一materializer呼叫鏈；移除直接store.save形成的第二寫入責任後才啟用。
4. 由同一來源事件/版本生成穩定idempotency key，跨adapter回放與重啟只形成一個draft；與Trainer來源保持不同provenance。
5. 遷移helper/tests/exports；已沒有caller的直接extract facade與其獨立save分支在同一工作包刪除，禁止保留兩套正式入口。

### 真正的前置條件

- **ref**：PR #8926；**reason**：既有distillation_worker修改需先整合，重用原pending work而不重開需求追蹤。
- **ref**：既有Agora published-artifact owner contract；**reason**：確認published status/visibility/artifact版本與租戶身分是權威來源。

### 驗收條件

1. 只用預設配置啟動即可在desired-state/readback看到Agora baseline與其checksum，重啟不重複connector。
2. 真實已發表成果→source record→draft seed→research lineage可追溯；未發表、撤回、錯tenant或不可讀成果不流入。
3. 同事件重放、duplicate publish、cursor續讀與worker重啟不重複seed/成本；失敗以原queue重試。
4. 同一Agora artifact版本的seed建立只有一條canonical materialization流程；保留Trainer獨立來源語意、materializer後metadata處理及分類/審核限制。

### 遷移與刪除條件

- AgoraSeedBridge現有store.save及extract_agora_seed export只在consumer/lineage遷到canonical materializer後刪，不能本次盲刪未接線能力。
- 保留不同source provenance/薄adapter；不新增第二個seed DB、source scheduler或發布事件bus。

### 資源與寫入上限

- **cadence**：沿既有source reconcile/pull與distillation節奏。
- **caps**：沿Agora adapter max_records/cursor、既有queue與materializer caps；上線前將每次pull/seed bytes與每日增長填入原storage manifest。
- **growth_and_cleanup**：同一事件版本去重、沿原cursor/queue/seed retention；不得全量掃私有聊天。

### 固定版本來源

- [services/source_ingestion/controller_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/controller_worker.py)
- [services/source_ingestion/default_desired_state.json](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/default_desired_state.json)
- [services/source_ingestion/connectors/agora_owner.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/connectors/agora_owner.py)
- [services/source_ingestion/agora_seed_bridge.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/agora_seed_bridge.py)
- [services/source_ingestion/seed_materializer.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/seed_materializer.py)
- [services/source_ingestion/distillation_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/distillation_worker.py)
- [services/control-plane/bff/training/service.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/training/service.py)
- [https://github.com/ajoe734/pantheon/pull/8926](https://github.com/ajoe734/pantheon/pull/8926)

### 範圍界線

- 不讓Agora互動直接越過review/gate成可交易策略。
- 不重做Trainer已存在的入口。

<a id="p07"></a>

## P07｜補 Research Demand 的實際引用與檢索影響驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RD-CASE-FILE-SEARCH-GRANT-20261208
- 既有Research Demand/CaseFile owner
- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110

### 修改與核對檔案

- `services/research/research_demand.py`
- `services/research/retrieval_influence.py`
- `services/research/test_research_demand_case_file_search.py`
- `services/persona/persona_cycle_controller.py`
- `acceptance/probes/case-file-research-demand-evidence`

### 缺口與影響

12/14 08:44舊served pair的state probe仍記錄research demand非測試引用為0；CaseFile三個問題相關證據通過是另一責任鏈，不能代替此項。

### 已完成與仍缺內容

research_demand._attach_case_file 已呼叫compose_case_file/demand_case_file_influence。先用新版與真實demand確認缺在資料、scope、query或caller，不把歷史failure直接寫成最新程式又失敗。

### 保留的正式流程

Persona真實research demand → Research owner的CaseFile組合與授權檢索 → 引用/影響紀錄 → 原研究與候選判定。

### 執行步驟

1. 以最新exact served版本收集一筆未由測試工具製造的demand，追subject/query/tenant/persona來源、CaseFile及excerpt refs。
2. 逐步檢查source availability與授權、查詢內容、excerpt選擇/摘要；回傳缺資料/拒絕/timeout等實際原因，不放寬來源限制。
3. 把被採用/未採用引文及其對研究行動的影響沿既有retrieval_influence保存；不要增加另一路RAG或引用庫。
4. 驗收區分「檢索有相關證據但策略不合格」與「沒有引文/根本沒有執行」。

### 真正的前置條件

- **ref**：可授權的真實來源資料；**reason**：非測試正向驗收需要存在可讀內容；不依賴所有OSS或Plugin完成。

### 驗收條件

1. 自然demand有至少一個問題相關、具原文片段/來源/版本可讀回的非測試引用，後續研究引用同一證據。
2. 無結果/無權限/上游timeout各有可解釋終態，不捏造引文；其他tenant資料不洩入。
3. 同demand重播與重啟不重複影響紀錄；引用撤回/不可用時清楚拒絕或重搜。

### 遷移與刪除條件

- 保留共用CaseFile/Search owner；若存在舊純keyword/mock fallback只在caller遷移且無合法讀者後刪。

### 資源與寫入上限

- **cadence**：每個真實research demand；沿既有引用與influence保存。
- **caps**：依現有CaseFile/query/evidence上限；任意擴充須附每demand bytes/refs/timeout與每日增長。
- **growth_and_cleanup**：原owner idempotency與retention；無新資料庫。

### 固定版本來源

- [services/research/research_demand.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/research_demand.py)
- [services/research/retrieval_influence.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/retrieval_influence.py)
- [services/research/test_research_demand_case_file_search.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/test_research_demand_case_file_search.py)
- [services/persona/persona_cycle_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/persona_cycle_controller.py)
- [acceptance/probes/case-file-research-demand-evidence](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/case-file-research-demand-evidence)

### 範圍界線

- 不把CaseFile子驗收綠燈當整條research demand完成。
- 不降低策略gate標準。

<a id="p08"></a>

## P08｜收斂 Discovery 實際嘗試、needs_data 回饋與補池 timeout

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110
- TEMPLATE-SEARCH-SAME-DAY-REUSE-MEASURED-MEMORY-20261212
- RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212
- 既有pool refill owner
- PROBE-PERSONA-POOL-REFILL-CHAIN-20261209

### 修改與核對檔案

- `services/research/template_demand_search.py`
- `services/research/alpha_replication/replication_controller.py`
- `services/source_ingestion/discovery_summary.py`
- `services/source_ingestion/hypothesis_compiler.py`
- `services/source_ingestion/distillation_worker.py`
- `services/persona/pool_autonomy_cycle.py`
- `acceptance/probes/persona-pool-refill`

### 缺口與影響

前次state保存的template_search因memory guard零嘗試，衡岳pool refill為act timeout；最新正式修正需用新自然樣本確認。新PR8926已處理needs_data按tenant/market/card歸屬，不應重開平行實作。

### 已完成與仍缺內容

先沿#8926與既有memory/gate工作鏈收斂；市場資料已可供研究，不能將所有無策略結果都視為故障。

### 保留的正式流程

原source/distillation compiler → existing discovery summary/data needs → governed dataset/template search/replication gate → pool owner提議/審查/發布。

### 執行步驟

1. 先review/整合#8926，在同一summary中讀回tenant/market/card需求與missing_datasets，不新建需求表或第二queue。
2. 對新自然run收集每stage開始/結束、peak RSS、timeout、attempt/pass/refusal/needs_data計數，定位zero-attempt與act timeout的實際層。
3. 使用原bounded same-day reuse及現有31,200 symbol-days限制修正讀取/計算或取消邊界；保持owner只執行一次，重試採原job身分。
4. 補正確gate_completed_no_pass與根本未嘗試的判斷。pipeline實際執行完成與合格候選供應分開驗收；有自然合格候選時，再沿原pool/admission/publication收完整證據。沒有alpha不能誤判接線故障，也不能以放寬門檻或假候選製造成功；合格候選供應尚無樣本時保留pending。

### 真正的前置條件

- **ref**：PR #8926；**reason**：此PR已持有compiler/summary/pool的needs_data改動，先續作原任務。
- **ref**：P09；**reason**：只有使用基本面的候選依賴父卡資料正確性；純價量研究與P09可平行。

### 驗收條件

1. 最新自然run確實嘗試模板；不合格有合理gate原因，不以零嘗試冒充成功。
2. 合格樣本由research artifact到原pool publication可追；無合格時維持現金並留下正常完成結果。
3. memory/timeout/取消後無孤兒worker或重複計算；重啟能恢復同一work。
4. PR8926的tenant A資料缺口不出現在tenant B，來源無market/衝突不被歸為任何已完成需求。
5. gate_completed_no_pass可證明pipeline確實完成研究且不合格；不能取代合格候選交付。自然沒有合格候選時，候選登錄/入池/發布子驗收維持pending，與接線功能驗收分開記錄。

### 遷移與刪除條件

- #8926已將無歸屬舊表設為歷史；停止舊writer、確認所有讀者遷移後才按原retention移除，禁止本次直接刪DB資料。
- 同日reuse與新run路徑共用原evaluation/gate owner，不添加平行排程。

### 資源與寫入上限

- **cadence**：沿自然cycle與既有replication tick。
- **caps**：原MAX_EVALUATION_SYMBOL_DAYS31200與memory/timeout治理；#8926 proposed needs_data最多50000rows、30天expiry。
- **growth_and_cleanup**：以新run量測peakRSS/CPU/queue與每次artifact bytes；遵守原source/queue cleanup，不依賴新增常駐daemon。

### 固定版本來源

- [services/research/template_demand_search.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/template_demand_search.py)
- [services/research/alpha_replication/replication_controller.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/alpha_replication/replication_controller.py)
- [services/source_ingestion/discovery_summary.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/discovery_summary.py)
- [services/source_ingestion/hypothesis_compiler.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/hypothesis_compiler.py)
- [services/source_ingestion/distillation_worker.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/distillation_worker.py)
- [services/persona/pool_autonomy_cycle.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/pool_autonomy_cycle.py)
- [https://github.com/ajoe734/pantheon/pull/8926](https://github.com/ajoe734/pantheon/pull/8926)
- [acceptance/probes/persona-pool-refill](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/acceptance/probes/persona-pool-refill)

### 範圍界線

- 不為補池成功降低研究/風險門檻。
- 不以12/14早晨舊failure推論新版已失敗。

<a id="p09"></a>

## P09｜基本面 gate 接線的剩餘欄位、時點與成本驗收

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- GATE-MARKET-FUNDAMENTALS-WIRING-20261212
- GATE-MARKET-FUNDAMENTALS-WIRING-20261212-DEV
- GATE-MARKET-FUNDAMENTALS-WIRING-20261212-DEV-2

### 修改與核對檔案

- `services/research/template_demand_search.py`
- `services/research/alpha_templates/evaluator.py`
- `services/source_ingestion/candidate_pool_market_feed.py`
- `services/registry/candidate_pool.py`
- `services/research/tests/test_gate_market_fundamentals.py`

### 缺口與影響

基本面reader/evaluator/父卡均已接線；仍缺exact served pair coverage hold→補齊正向證據。alpha_templates._resolve_fast_zero_lag_env仍有bare-field membership殘留，candidate_pool._dated_input_features保留raw keys；vendor_latest_revision不代表首次公告PIT。

### 已完成與仍缺內容

保留#8889/#8899/#8902已交付成果；不要把已修factor_rule._lookup_raw_feature再當本項未修。

### 保留的正式流程

既有governed dataset/availability與fundamentals reader → market_from_dataset附加特徵 → 單一template/gate/Registry欄位解析 → 原research artifact。

### 執行步驟

1. 讓fast-zero-lag與dated-input提取使用相同dataset.field membership；禁止tw_index_daily.close錯映為stock close，保留合法alias相容。
2. 清楚標示資料版本與availability：若僅有latest修訂值，保留限制或以原source owner補版本，不把回測可得性宣稱成首次公告。
3. 用受控樣本重現2/60 coverage hold，補到60/60後由同版本owner重新執行，核對價量card無回歸。
4. 依原memory預算量測60×480等既有fixture的CPU/RSS和自然run耗時；處理218秒級基本面額外成本的共享讀取/增量計算，不引入第二套cache權威。

### 真正的前置條件

- **ref**：原Source資料版本/coverage owner；**reason**：資料回補和首次公告版本需原owner授權來源；程式membership修正可先完成。
- **ref**：原Registry candidate-pool owner；**reason**：candidate_pool.py非Research單一模組，需對同一欄位契約協作。

### 驗收條件

1. 錯dataset的bare field被拒/needs_data，合法daily OHLCV與revenue/statements欄位可正確讀取。
2. coverage不足不算成功；補齊後同精確版本能執行、留gate verdict/refs。
3. 無首次公告版本時輸出明確限制，未來公告/修訂不能穿越as-of。
4. 相同data revision重播結果一致；資料revision改變使cache失效；記憶體/時間守原預算。

### 遷移與刪除條件

- 刪除被canonical dataset.field解析取代且無consumer的bare-field fallback；保留有契約的alias及歷史artifact讀取。

### 資源與寫入上限

- **cadence**：沿既有template/gate請求。
- **caps**：沿既有memory與31200 symbol-days限制；不創新persistent cache。
- **growth_and_cleanup**：記錄CPU/RSS/elapsed與臨時資料bytes；若需cache先列cap/invalidation/cleanup並歸原owner。

### 固定版本來源

- [services/research/template_demand_search.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/template_demand_search.py)
- [services/research/alpha_templates/evaluator.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/alpha_templates/evaluator.py)
- [services/source_ingestion/candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/candidate_pool_market_feed.py)
- [services/registry/candidate_pool.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/registry/candidate_pool.py)
- [services/research/tests/test_gate_market_fundamentals.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/tests/test_gate_market_fundamentals.py)

### 範圍界線

- 不把目前供應商最新財報值冒稱歷史首次公告值。
- 不重開已完成reader/父卡任務。

<a id="p10"></a>

## P10｜移除 survivorship 以測試函式名稱選擇資料入口的相容分支

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC2 market-data/Source Ingestion owner
- 既有daily-bars reader遷移與survivorship工作鏈

### 修改與核對檔案

- `services/source_ingestion/survivorship_attestation.py`
- `services/source_ingestion/candidate_pool_market_feed.py`
- `services/source_ingestion/tests/test_survivorship_attestation.py`
- `services/source_ingestion/tests/test_candidate_pool_market_feed.py`
- `services/source_ingestion/tests/test_tw_suspension_holidays_intake.py`
- `scripts/cleanup_market_run_files.py`

### 缺口與影響

attest_from_daily_bars_store 透過getattr(_read_closed_days,"__name__")判斷是否遭monkeypatch，正式用_read_closed_days_from_store，測試則回到舊讀路徑；source包含為測試保留的第二入口。另有未被production呼叫的bars wrapper被cleanup script拿符號文字當遷移完成標記。

### 已完成與仍缺內容

原raw run-file回讀/歷史格式仍有正當consumer與負向測試，不能把全部reader當廢碼刪。此工作先遷移test seam與marker，最後才刪被替代wrapper。

### 保留的正式流程

survivorship owner → canonical store reader（自身可讀summary/必要raw fallback）→同一attestation；測試在該正式reader邊界注入，不按函式名稱改產品流程。

### 執行步驟

1. 將測試改在_read_closed_days_from_store或正式owner port提供受控輸入；刪survivorship中按__name__選入口的條件與舊reader import。
2. 逐一盤點_read_closed_days/_suspension_captures/_read_bars_from_daily_bars/_scan_run_file_symbols的外部測試、動態注入與cleanup marker。
3. 把cleanup_market_run_files等遷移判斷改為現行canonical caller/behavior，更新對應測試；不能因字串消失誤判未遷移。
4. 仍用的raw reader保留於同一authority內；零consumer helper及只測舊wrapper本身的冗餘測試在遷移後刪除。

### 真正的前置條件

- **ref**：原Source資料讀取owner；**reason**：確認summary缺失/歷史raw資料回讀仍可用，不能破壞survivorship或retention安全判斷。
- **ref**：scripts/cleanup_market_run_files.py owner；**reason**：此腳本會用被刪符號的文字作遷移標記，須同一變更更新其contract。

### 驗收條件

1. 產品邏輯不再依monkeypatch函式名稱分流，所有正式讀取走同一store reader。
2. summary存在、summary缺失、corrupt store、官方休市、雙市場無資料、停牌/下市與cache invalidation原案例仍通過。
3. cleanup dry-run仍正確列出已切換與未切換consumer，沒有把有效歷史fallback刪掉。
4. 全庫引用、dynamic binding與Compose檢查後被刪symbol無執行caller；變更不新增writer。

### 遷移與刪除條件

- 本輪直接刪除僅5個確定無caller的Persona/QuantLib helpers；此工作涉及讀者遷移，列為既有owner的明確後續，不能標成本輪已刪。

### 資源與寫入上限

- **cadence**：無新增job/請求。
- **caps**：沿既有window memo/reader budgets。
- **growth_and_cleanup**：無新writer；減少相容入口；永久資料刪除不在此工作。

### 固定版本來源

- [services/source_ingestion/survivorship_attestation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/survivorship_attestation.py)
- [services/source_ingestion/candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/candidate_pool_market_feed.py)
- [services/source_ingestion/tests/test_survivorship_attestation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_survivorship_attestation.py)
- [services/source_ingestion/tests/test_candidate_pool_market_feed.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_candidate_pool_market_feed.py)
- [services/source_ingestion/tests/test_tw_suspension_holidays_intake.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/source_ingestion/tests/test_tw_suspension_holidays_intake.py)
- [scripts/cleanup_market_run_files.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/cleanup_market_run_files.py)

### 範圍界線

- 不刪測試需要的原始資料樣本。
- 不以rg零結果單獨判死碼。

<a id="r01"></a>

## R01｜更新既有 signed SELL terminal 測試的合法 paper account fixture

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 AC 6
- 既有Paper Runtime / Persona validation test owner

### 修改與核對檔案

- `scripts/test_probe_dev_runtime_paper_lifecycle.py`
- `services/persona/agent_usability_validation.py`
- `services/execution/lean_runtime/paper_runtime.py`

### 缺口與影響

既有test_execute_signals_accepts_a_real_negative_sell_fill在本輪環境於清理前後都失敗。現有fixture沒有提供可讀capital pool starting cash，runtime先產生invalid_market_fill拒絕，測試未到達預期negative signed fill。

### 已完成與仍缺內容

3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad原始Persona模組與清理後模組皆為同一錯誤；五個其餘terminal分類案例通過，五個被刪函式以外的AST相同。此項是基線測試fixture殘項，不是已證實的hosted交易失敗。

### 保留的正式流程

原test fixture建立合法可讀paper account/binding與可賣持倉 → 現有PaperRuntimeService執行 → 真實signed fill → 既有classify_paper_terminal_events分類；不得放寬runtime權威或把無效fill當成功。

### 執行步驟

1. 沿原AC 6測試owner，確認當前PaperRuntimeService所需starting cash/held position/binding輸入；以現有test port構造合法scope內fixture，避免依賴外部服務。
2. 用有持倉的SELL產生負signed fill，保持fill quantity=-3.0與fill count/rate、無rejection/no-trade的原斷言。
3. 保留缺starting cash或缺持倉的獨立拒絕案例，斷言沒有成交及資金變動；勿用假cash/default fallback修測試。
4. 重跑同一terminal測試選集並與原runtime合同對照；若需產品修正，先提出可重現的runtime缺陷，不在廢碼清理PR混入。

### 真正的前置條件

- **ref**：原Paper Runtime account fixture contract；**reason**：測試應符合現行capital authority與持倉規則，不改正式交易政策。

### 驗收條件

1. 指定negative SELL測試以合法固定account/position fixture穩定通過且沒有網路依賴。
2. 缺starting cash/持倉時明確拒絕、零fill、零錯誤資金更新。
3. signed fill、risk gate rejection、recorded no trade與broker error四類仍分開；missing terminal仍使驗證失敗。

### 遷移與刪除條件

- fixture遷移後刪不符合現行account契約的舊測試初始化；不刪產品terminal assertions。

### 資源與寫入上限

- **cadence**：僅單元/整合測試。
- **caps**：無新runtime writer。
- **growth_and_cleanup**：沿pytest tmp_path與原fixture生命週期。

### 固定版本來源

- [scripts/test_probe_dev_runtime_paper_lifecycle.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/scripts/test_probe_dev_runtime_paper_lifecycle.py)
- [services/persona/agent_usability_validation.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/persona/agent_usability_validation.py)

### 範圍界線

- 本次57行刪除不修此基線fixture。
- 不修改真實hosted資金、持倉、order或stored history。

### 基線重現方式

- **command**：python -m pytest -q scripts/test_probe_dev_runtime_paper_lifecycle.py -k 'classifier_keeps_signed or execute_signals_'
- **selection_result**：5 passed, 1 failed, 73 deselected
- **single_test_command**：python -m pytest -q scripts/test_probe_dev_runtime_paper_lifecycle.py::test_execute_signals_accepts_a_real_negative_sell_fill
- **baseline_source**：git show 3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad:services/persona/agent_usability_validation.py loaded as original canonical Python module
- **baseline_result**：same single test failed, 1 failed
- **sanitized_diagnostic**：starting cash unavailable: capital pool [test fixture pool] not readable
- **sanitized_assertion**：expected 1 terminal outcomes, got 0 fills, 0 rejections, 0 no trades
- **failure_class**：pre-existing fixture/runtime-contract mismatch; not introduced by cleanup
