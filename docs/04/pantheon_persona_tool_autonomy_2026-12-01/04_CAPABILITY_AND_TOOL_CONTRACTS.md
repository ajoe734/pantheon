# 能力查詢、申請、研究與使用經驗契約

版本 1.0 · 2026-12-01 · P0–P3 開發規格。下列操作名稱、欄位及狀態為擬議外部語意；實作沿用已部署的 API 命名、共用錯誤格式與原有物件 ID。既有接口及程式證據另列於各節。所有對外契約都須能由真實 consumer 回讀。

## 1. 能力的三個問題

| 問題 | 授權資料來源 | Persona 可以做的事 |
|---|---|---|
| 我的研究需要什麼、有哪些可見選項？ | 租戶准許揭露的能力摘要；當次 runner 的原生目錄 | 讀已核准揭露的標籤及描述，查當次可用工具。可申請類別可只顯示通用能力名稱 |
| 哪些能力已核准用在這個目的？ | 既有治理決議、Persona Tool Profile、資料授權、目的及效期 | 查看自身生效 revision、用途與限制，可提出最小需求 |
| 現在能成功執行嗎？ | 呼叫當下的 Gateway／runner、服務 owner、租戶與資料限制及餘額 | 依 schema 呼叫，採認 owner 收據。過期、撤銷、版本不符、離線均可能拒絕 |

### 已核對的接口

Persona owner 已有唯讀 `GET /api/personas/{persona_id}/capability-snapshot`、按 ID 回讀與具 owner 認證的寫入處理；現有收據含 `effective_tools`、`effective_skills`、`effective_workflows`、限制及來源。單看上述 GET handler 的簽名只提供 persona ID。實作時須驗證請求所屬租戶與人格、舊資料是否有足夠的歸屬證據，然後才投影給 Agent。過期或無法驗證的收據可作診斷，執行權限依當次驗證處理。[既有收據](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/write_owner.py#L678-L695) · [owner 讀寫 API](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/write_owner.py#L2036-L2091)

上游治理 pin 為 `2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4`。該版 embedded runner 納入依 policy 過濾的 plugin 與 MCP 工具，可選 plain structured Tool Search；Codex harness 以其原生 dynamic tools 與 discovery 工作。該版的 `sessions_spawn` 為非同步，`sessions_yield` 結束本回合等待回件，`subagents` 提供其管理面。實際部署、runner、啟用範圍、事件返回 Pantheon 的路徑，均由 P0-A 量測；跨 runner 的探測結果各別記錄。[Pantheon 治理 pin](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/governance.md#L13-L18) · [pin 的 Tool Search](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/tools/tool-search.md#L19-L85) · [pin 的 subagent](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/concepts/session-tool.md#L80-L105) · [pin 的 MCP client](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/cli/mcp.md#L350-L379)

## 2. P0 自身能力投影

`persona_capability_snapshot({})` 可傳空物件，也可提供 query 與綁定此次快照的 cursor 作篩選與分頁。它是受控的唯讀工具。主機提供 tenant、persona、session、run、purpose；agent 無身分選擇欄位。應附 `schema_version`、owner `snapshot_id`、`profile_revision`、runtime/runner、量測時間、有效期限、`evidence_refs`、目錄可用／部分／未知狀態、可見能力摘要。對查詢結果過長的情況提供數量與分頁／詳情引用，游標須綁定同一身分及版本。正式會診不得看見這個工具。新增資料僅為投影；歷史不可變收據持續按原 ID 回讀。

| 能力描述 | 最小欄位或語意 | 權威及更新 |
|---|---|---|
| 可搜尋身分 | `capability_id`、能力標籤、用途、來源種類、工具名稱、有命名空間的 server ID、版本與 descriptor digest | Runtime 提供工具身分，server 身分及版本由維運驗證；同名工具須可區別 |
| 可理解契約 | input/output schema ref、資料集類別、輸出單位和時區、範例、支援的 runner 和依賴 | owner 管理的內容過濾後投影。遠端自述不得提升信任級別 |
| 作用與授權 | 資料範圍、唯讀／暫存計算／建立研究產物、隔離方式、目的、核准／待准／已撤銷；可見與可執行各有獨立欄位 | owner 核准和 runtime 實況取交集。機密以內部參照儲存，絕不進入模型輸入 |
| 品質與可用性 | 測得延遲、成本單位、上下限、資料新鮮度、錯誤分類、最後驗證時間、品質證據 | 無量測回 unknown。runtime 查詢失敗回 degraded；空的 allowlist 不會被解讀為「全部」 |

建立新普通工作 session 時，可依用途選擇對應的 owner 收據並記錄 ID；已有綁定的 session 應用既有 GET /api/capability-snapshots/{snapshot_id} 讀該筆、驗 tenant 與 run purpose。單純按人格讀最新值可能取到不同用途的收據。

P0-C 的工作關聯應能由既有 run／工作紀錄回讀 `parent_work_ref`、父 run、`child_run_ref`、child session 的受保護引用、狀態、deadline、completion event ID、owner 的產物 refs。由 Gateway 處理啟動與通知；回件先驗交付目標，再依「父工作＋子 run＋事件」去重；只容許合法狀態前進。回件早於父登錄、或通知遺失時用相同關聯從原 run 記錄補對。未讀到強制產物時維持待驗收。不得靠聊天轉述結案。

## 3. P1 ToolCapabilityRequest

擬議申請內容可由普通 Persona 的既有 proposal 提交入口傳送至 owner。既有 `CycleProposal.kind` 是封閉列舉；選用此傳輸時同步修訂生產者、schema、controller 和 owner 消費端，不能只改文字提示。與 P1 任務共用同一受理入口、同一 request ID 與單一決議紀錄。[提案 schema 與提交規格](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_ooda_runtime.py#L31-L99)

P1 擬由可信 controller 呼叫 Persona owner 的 `POST /api/personas/{persona_id}/tool-capability-requests`，以 `GET /api/personas/{persona_id}/tool-capability-requests/{request_id}` 回讀。治理決議與適用性查核沿用 Governance approval 與 evidence 介面。P1 工程任務必須同步交付 OpenAPI 與 normal entry point 測試。

| 操作 | 接受／產出 | 授權與冪等 |
|---|---|---|
| submit | 能力標籤或已知目錄 ID、策略假說引用、工作目的、現在的缺口、期望輸入和輸出、最小資料範圍、需要的副作用、期限與預算、驗收方式、已試替代、證據 refs → request ID、版本、受理狀態 | run host 寫入實際 tenant/persona 及工作 ID。相同租戶、工作、idempotency key 與 digest 回同收據；同 key 異內容回衝突 |
| read | 自身 request ID → 狀態、決議、可公開拒絕原因、限制、目標及已確認 profile revision | 依 tenant 和 persona 授權回讀；他租戶查詢不洩露存在性。申請人無決議操作 |
| decide | 受理單、預期版本、所綁的內容 digest、具名審核者、限制、期限、理由 → 既有 ApprovalDecision 引用 | Governance owner 驗角色及權限分離。新增工具／connector、資料範圍變廣或副作用變更須由對應權責人核定。核准只涵蓋具體版本與範圍 |
| apply / reconcile | 有效決議、精確 subject、預期 base revision → 新 revision 與 Gateway 套用／session readback | 僅受信任 profile writer。CAS 拒絕過時基準。既有同步機制重試同一 decision ID，維持唯一 revision；額外增權需新決議 |
| revoke | 已發行授權、理由、版本 → 撤銷收據 | Governance／獲授權值班人員撤銷；owner 於每次呼叫重新評估，撤銷封鎖早於非同步清除目錄 |

將**申請狀態**、**決議**與**套用狀態**分欄。正常順序為受理、審核、決議、套用、同步確認；同時保留拒絕、逾期、撤銷、同步失敗。批准後套用逾時依相同決議重試，依舊顯示待確認；重新開啟權限需驗證有效決議與未撤銷狀態。Connector 尚未存在可回「需維運接入」，交由現有管理流程完成信任與版本審查。

申請範例為「需要歷史期權鏈的標的、到期日、履約價、報價時間與買賣價，限研究資料集的上一年度，唯讀，用來估計事件前後波動率；驗收時須能以資料快照、時區、授權與樣本數重跑比較」。工具設定片段、套件安裝命令、私有 URL、credential、profile patch 與角色聲明均不屬於申請內容。HarnessPatch 僅變更提示或獲准的行為參數。

## 4. P2 三種研究契約

| 能力 | 輸入最低要求 | 成功收據與回讀 | 停止條件 |
|---|---|---|---|
| read-only market data / MCP | 合約化 dataset ID、標的、起訖與 as-of、頻率、還原及時區規則；owner 驗資料授權 | 唯讀資料快照、來源及版本、欄位單位、可得時間、列數、缺值與 checksum；運算只傳遞核准 artifact ref | 無資料權／費額超限／時間範圍不符，清楚分類。不可自動擴大樣本 |
| 隔離 Python／統計 | 核准 snapshot refs、程式或其不可變引用、image digest、固定依賴、參數及 random seed、資源預算 | 計算 ID、含單位的結果表、程式與輸入 digest、測試樣本及輸出 artifact；可由獨立 run 重算 | 不允許一般主機命令、變更相依、掛載憑證或網路抓取。超限終止整個工作並清除暫存 |
| 回測能力／探索研究 | hypothesis、授權資料及原型引用、時間切分、基準、成本、參數、種子、指標、冪等鍵 | Research evidence ID、狀態、manifest、資料／程式／環境版本、結果與限制。以 owner 入口回讀 | 可支援未核准的新假說，收據只作探索研究證據。資料不足或重現失敗須列為待查 |
| 同一能力／正式實驗 | 已核准不可變 StrategySpec ref、checksum、可核對的 approval、授權 dataset、相同的重現參數與冪等鍵 | Research authority 發行的 task ID、run ID、終態與 artifact ref，另經 GET 回讀 | 受理與完成分開。重送回同一工作；缺 spec、checksum 或核准時拒絕建立正式實驗 |

owner 所存 provenance 至少連結實際 run、工具版本或映像 digest、資料授權引用、input digest、output digest、發生時間與父工作。每個引用在產物提交與 consumer 回讀時均驗 tenant 和授權。在合理數值容忍度內回放，容忍值及理由須在首次測試前登錄。StrategySpecSeed 可引用探索證據及反證；已有核准 spec 時也可引用正式實驗；進入 paper 與後續策略階段由既有治理與 Registry 處理。

## 5. P3 使用經驗與退出

使用經驗依既有 tool-call ID、run、tenant、persona、工具版本及研究目的關聯。計量紀錄包含嘗試次數、延遲、單位及實付或估算成本、結果／錯誤分類、產物 ID、重跑的版本與差異、證據品質及樣本數。不因結果不佳而刪除觀測；缺少實付金額、重跑或評核應各標示 unknown。Telemetry 儲存最小資訊；Harness 經驗引用其聚合，不儲存第二份原始呼叫紀錄。

`retain`／`deprioritise` 可形成下一輪已授權工具內的選擇偏好；`disable`／`replace`／`propose` 用同一 P1 治理收據連結舊版本、比較樣本、替代方案及回滾條件。撤銷不刪歷史證據。成功標準是下個已註冊的 OODA 確實讀到經驗、引用對應證據並作出合乎當下情境的決定。
