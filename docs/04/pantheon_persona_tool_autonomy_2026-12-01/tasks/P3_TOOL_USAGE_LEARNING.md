# P3-A、P3-B　將工具使用結果帶回下一輪 OODA

P3-A 在 P2-C 的三種真實能力上建立可核對的量測，由 Gateway／Research owner 產生，Persona owner 彙整。P3-B 依賴 P3-A，由 Persona 與 Memory owner 延伸既有 Harness experience。兩項各自開 PR，分別驗收。

## P3-A　單次調用與工作層級測量

Persona broker 的 `run_record`、`_finish` 已持久保存部分 brokered call 的參數摘要、canonical refs 和 outcome；`_telemetry` 另有有界記憶體記錄。P2 使用的原生工具、MCP、研究 owner 及非同步回件可能不經同一函式，盤點時須對照 P2 的真實 trace。以能證明該次實際完成的服務為事實來源。[既有 broker](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/persona_tool_broker.py#L350-L410) · [結果記錄](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/persona_tool_broker.py#L540-L555)

| 量測 | 最小資料與來源 | 缺值處理 |
|---|---|---|
| 識別及成本 | tenant、persona、work、run、tool call／實際 attempt、effective tool 與版本、profile revision；由計量 owner 提供 unit、quantity、cost、currency／估算依據 | 免費有明確來源才填 0；無資料填 unknown 並標估算值 |
| 耗時與失敗 | 入列、開始、完成時間及單調計時；分類拒絕、限額、逾時、上游錯誤、無資料、驗證失敗、成功；記錄是否可重試 | 沒有終態時標 pending；工具失敗與策略沒有 alpha 分開呈現 |
| 可重現性 | input／code／env digest；驗證者、重播時間、容忍度及驗證結果；replay receipt 連到原調用 | pending、verified、diverged、unavailable 可區分 |
| 證據品質 | provenance 可追溯、時間點及授權完整性、獨立讀回、樣本／方法適切性，保留每項理由與 evidence ref | 缺一項明列；品質判斷由檢核者與 owner 提供，不由 Persona 自評當事實 |

1. 選擇既有持久化 run／owner artifact 的擴充點。用來源事件 ID、attempt ID、producer revision 及 work ref 分開識別「同一 receipt 重送」與「真的第二次計算」。後者保留實際成本；彙整工作成功率以工作為單位，各類失敗可回溯分母。原生呼叫透過已驗證的 runtime／owner receipts 接關聯，禁止從自然語言推估工具曾經呼叫。
2. 驗證生產者和 tenant 綁定，只保存必要摘要與受權 artifact refs。參數、憑證、原始資料不進模型經驗。讀回既有審計時仍檢查資料權限。跨副本同時抵達、超時後成功、重複投遞、重開服務均應保留一致終態。拒絕和失敗也會納入，區分 owner 計費與模型預估。
3. 用一個真成功、一個真失敗／超時和一次受控 retry，從工具端與 Persona 端對帳工具版本、耗時、成本單位、終態、receipt 數、工作數；原始事件重送不增加成本。刻意移除其中一項量測應回 unknown 或 pending。不同 tenant 不可讀到對方的工作或品質摘要。

**清理／回滾**：列出已有的 broker audit、OpenClaw trace、research receipt 和 memory projection 的真實 consumer；沿用有不同稽核責任的記錄，移除對同一 producer 指標重複計算或重複持久化的程式及 consumer 已遷移的舊欄位。過渡回讀舊紀錄可缺少新增量測。回滾停用新量測投影、保留 owner receipts，核對已有工作無重算。**DoD** 為可從收費、調用、研究三端對帳、具受權讀回與 regression／cleanup report。

## P3-B　帶證據的 Harness experience

現有 `HarnessSurface` 和 `PersonaPatch` 表達可修改的 Harness 面；`HarnessLoop` 已由每日循環觸發，`HarnessAdoption.verify` 會驗證 shadow comparison、paper、base/candidate digest、deny-all replay 和會診。既有 `attach_harness_observation` 以 paper book 資料評量，遇缺值或成員改變會記錄干擾因素；工具成本不能取代這項指標。[Harness 模型](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/harness.py#L22-L113) · [每輪觀測](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/harness_cycle.py#L104-L164) · [採用驗證](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/harness_adoption.py#L22-L90) · [Memory writeback](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/memory/learn_feedback_writeback.py#L66-L110)

1. 以 persona 私有範圍形成一則 experience，包括 hypothesis 類別、工具版本、適用資料、觀察期間、成功／失敗筆數、成本及延遲摘要、replay／quality 分布、干擾因素、建議與來源 refs。彙整前釐清同一資料商的中斷、同義工具及相同工作的 retries。樣本過少或只有模擬時保留觀察，等待下一輪證據。只使用 Memory owner 接受的 typed payload；缺欄位優先相容擴充既有 writeback。
2. 在既有 OODA 封包／recall 路徑載入有限筆與當輪工作、persona、資料範圍相符的經驗。摘要有大小上限及來源參照；工具版本、授權已變時先重讀 P0 snapshot，再決定是否採用。紀錄 Persona 採用、忽略或重新測試的理由。提示例：「這個統計工具上次逾時。當時資料與版本是否相同？證據是否足以改用另一個已授權工具？」
3. Persona 要長期調整提示詞或選擇偏好時，沿用 P1 對 Harness 欄位的限制與既有 shadow／consult／adoption。對同一歷史 Observe Bundle、模型設定、固定能力快照及已記錄工具結果，重播基準版與候選版，比較是否選對能力、是否錯引證據、是否在拒絕時停止。比較配對並交代變異，保留失敗案例與反證；實際耗時／成本比較另取已授權真工具 canary，同一輸入反覆獨立測量。deny-all replay 不開工具。工具效用作解釋及選擇品質 evidence；採用仍需符合既有規則。
4. 從兩次真實 daily cycle 驗收：第 N 輪收到經驗回寫 ack；第 N+1 輪用另一個 reader 查 canonical experience，觀察模型引用正確 ref 並作出可解釋選擇。附一組相反案例（例如壞行情導致兩種工具都失敗）確保混淆因素可見。若版本或 grant 改變，回讀新授權；跨 persona 記憶不可洩露。以同一錄得的經驗證明 Harness patch 無法增權。

**清理／回滾**：沿用 `relevant_experiences`、Memory 與 Persona OODA 的責任；舊 duplicated score、未檢查 scope 的舊讀取或將文字心得視為事實的程式若被取代，遷移 consumer 後刪除。由 Persona owner 恢復既有 Harness 版本／停止新投影，保留既有 experience 對應版本與失敗紀錄，確認下一輪 OODA 可正常完成。**DoD** 為 N+1 獨立 readback、配對比較與退役報告；單獨一筆成功寫入不足以證明學習生效。
