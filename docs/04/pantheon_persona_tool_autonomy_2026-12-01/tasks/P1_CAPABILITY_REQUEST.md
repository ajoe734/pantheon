# P1　由 Persona 提出能力缺口，由治理核定授權範圍

前置條件是 P0 能以可信身分讀取 session 的能力與 profile revision。P1-A 由 Persona service 與 OODA 維護者負責。P1-B 由 Governance、Persona profile 維護者與 OpenClaw 整合維護者共同執行。完成後，同一筆需求須從 Persona 的工具提案一路追溯至核決、profile 修訂、Gateway 讀回與新 session 的實際行為。

## P1-A　受控需求契約與可追溯的收件

**實作入口。** 延伸現有 `CycleProposal` 的 kind 為 `tool_capability_request`。普通 Persona 仍由 `persona_proposal_submit` 提案，保留 run 登記、身份、memory recall、引用與 per-run call budget。在 controller 既有提案處理點將此 kind 交給 Persona owner，將 owner 收據回寫至 cycle 決策。僅留下原本通用的 `requires_owner_gate` 訊息不足以證明送達。正式會議與會前解讀皆不得發出此工具請求。[提案型別及 prompt](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_ooda_runtime.py#L31-L82) · [controller 分流](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/persona_cycle_controller.py#L635-L675) · [broker 驗證](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/persona_tool_broker.py#L623-L648)

| 責任 | 命令與資料 |
|---|---|
| Persona 可填 | 描述待完成的研究、能力標籤、已查 capability／snapshot 的引用、既有工具不足原因、期望輸入輸出、最小資料與期間、所需讀寫行為、成本上限及驗收例。無已知工具時只描述缺口。候選來自本租戶可揭露的 catalog ref。 |
| Controller 送件 | 從可信 run 取 tenant、persona、session、run、case file 與授權的 evidence refs；核對引文、查詢快照及 proposal index。建議使用 Persona owner 的 `POST /api/personas/{persona_id}/tool-capability-requests` 與 `GET /api/personas/{persona_id}/tool-capability-requests/{request_id}`，提交附 Idempotency-Key。這兩條是本期擬新增的 owner 介面。 |
| Persona owner | 負責 request ID、immutable 欲求內容的 digest、版本、時間、稽核與 Governance decision ref。首次持久化回 201；同租戶同鍵同內容回既有收據（200），相同鍵不同內容回 409。未授權 403，跨租戶物件依 owner 隱藏政策回 404，輸入 schema 不符 422。只有通過身分檢查的查詢能讀到自己被允許的案件。 |
| Governance | 獨佔核決與撤權。沿用既有 pending approval 與 review/decide 入口。owner 以穩定 decision ID 向 Governance 提議；重啟或網路逾時先讀回該 ID，再以相同 payload 重試。另建 proposal type 與最小提交權限，驗證現有 target/role 列舉可承接。 |

**Prompt 例。**「我需要把事件發生日和下一交易日的報酬對齊。我查過目前的資料工具，只有日線，缺少帶發布時間的公司事件。我的請求是讀取此研究租戶已授權的事件資料、回傳公告時間與版本引用，作為樣本切分的依據。」讓模型附可驗收的資料條件；執行指令、安裝網址、原始憑證、任意 endpoint 與 profile patch 都不接受。核決理由與給 Persona 的簡要回覆應分欄處理，避免洩露採購或機密資料。

**分流 HarnessPatch。** 現有 `HarnessPatchSpec` 已支援 `consult_policy`／`threshold`；不全面刪除既有可驗證的訓練用途。盤點所有 Harness 輸入、patch 套用點與可修改欄位，於型別與套用端明列准許的精確欄位；測試其中巢狀變更也無法影響 tool allow、sandbox、credential、tenant scope 或 Governance 決定。學習只可改「用何種方法選工具」。若需要增加權限，回傳應走 capability request 的原因。LessonRule 已有使用 propose-only 身分提交 Governance 並於衝突時回讀的實例。[HarnessPatchSpec](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/lesson_rule_proposals.py#L49-L88) · [現行 Governance 提議流程](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/lesson_rule_proposals.py#L187-L215)

**DoD。** 在真實普通 Persona 的一次 OODA 中產生有證據的缺口，經 broker 記錄，controller 與 Persona owner 可讀回同一 request，再由 Governance 自身 API 讀到相符案件。比較送件前後的 profile revision 與有效工具，直到授權生效前完全相同。服務重啟、同鍵重放及不同內容衝突各產生可觀察結果，並驗證被拒的請求不觸發任何工具或權限寫入。

## P1-B　由有效決議產生 profile revision 並核實生效

| 步驟 | 指派與實作細節 | 成功證據 |
|---|---|---|
| 1．核決 | Governance 的合格 reviewer 檢閱所需資料、租戶、用途、工具來源／版本與最小範圍，決定准駁、期限與可用條件。核准的 proposal 要鎖定目標 request version、digest 與具體 capability；推薦新 connector 時須先由既有整合 owner 完成審查及登錄，再核准明確版本。 | Governance 自身讀回 decision ID、target version、有效期間、actor、scope 與版本。同一 proposer 的認證無法 decide。 |
| 2．驗決議 | Persona profile owner 從 Governance canonical readback 驗證 `ApprovalEvidence.require_valid` 等現有規則，再比對 tenant、persona、用途、需求摘要、工具版本、scope、有效期。依原條件處理 expired、revoked、superseded 與附帶未滿足條件。 | 每一類失效個案都在 profile write 前被擋下；同一 decision 不能套用至其他 Persona／版本。 |
| 3．套用 | Persona owner 是權限政策紀錄者，沿用 profile ref 與 revision store；若實查現有 profile 只有 ID 與 allow list，在既有 owner 內補 revision、base revision、approved delta、decision ref 與綁定，不平行設立能力資料庫。以 compare-and-set 套用，過期 base 不自動拓寬；重讀新狀態重新驗證，超出核准範圍就重新送審。 | 舊／新 revision、scope 差異與 CAS 結果。兩筆並發核決各自可追，沒有遺失更新或自動擴大 grant。 |
| 4．同步與讀回 | 既有 gateway agent sync 套用該 tenant/persona 的受控 profile，在 registry lock 與 upstream 支援的版本保護下處理。owner 保存「已核准、尚未啟用」直到 config 與可執行 session 都讀回。Gateway 失聯或 A 寫入成功、B 逾時時依既有重試路徑重讀；以 decision/version 冪等完成。 | 真實 Gateway profile、P0 快照與新 session 的受控唯讀調用三者引用相同 revision、工具版本及租戶。 |
| 5．舊 session 與撤權 | 升級僅給新綁定 session；原 session 依原收據可回放。撤銷、到期或 kill switch 優先於所有歷史快照與 cache，在新呼叫前重新裁決。已啟動工作交由 owner 取消／隔離回件。 | Governance revoke 讀回後，用原 session、已登記 child 及新 session 各試一次，新呼叫全部被拒；刪快取或重啟不會重新放行。 |

治理 API 與 profile 同步的參考入口如下。[Governance read/review/decide](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/governance/main.py#L1809-L1842) · [決議有效性](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/governance/approval_authority.py#L104-L166) · [ToolProfile 與 Resolver](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/control-plane/persona/persona_policy_resolver.py#L74-L96) · [既有 Agent 同步](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_agent_sync.py#L681-L734)

**DoD。** 在同一試行租戶用不同角色實際送審、批准、同步並執行無副作用的已核准能力；回讀完整 request → decision → revision → snapshot → invocation 關聯。另測拒絕、逾期、撤權、撤權與套用競態、服務中斷後重送及同 Persona 兩個 session。每次只能看到及使用該身分當下可用的範圍。

## 每項 PR 的遷移、刪除與復原

| 任務 | 沿用或替換 | 必交清理與復原 |
|---|---|---|
| P1-A | 沿用 broker 提案與 controller 稽核。重構缺工具時只寫自由文字或誤送 Harness 的已知 producer（先查實）。 | 逐一追蹤 producer/consumer；新 reader 支援歷史合法 Harness 與已有請求，遷移後刪除可達的重複送件、過時 prompt、允許權限寫入的舊分支及其啟動設定。找不到舊分支就留下查核路徑與結果。回滾可停收新 kind，保留既有 request/decision 可讀與重試。 |
| P1-B | 沿用 Governance 核決、Persona owner 與 registry sync。重構任何繞過生效收據就宣稱可用的顯示。 | 在試行期列出所有 profile writer、BFF 投影、同步程式、管理工具與部署配置；遷移 consumer 後刪除已被取代的 writer 或過渡旗標。回歸現有 legitimate operator 與會議用途。失敗時凍結新 grant、撤銷新增綁定並讀回安全 revision，保留決議與稽核。 |

若存在仍在使用的 consumer，PR 需附具名系統 owner、遷移步驟、可驗證的退役條件與追蹤項目。觀測送件量、重複鍵、核准到生效延遲、apply conflict、失效決議拒絕及 revoke 生效時間；以脫敏 ID 追查，避免在日誌保存憑證與研究原文。
