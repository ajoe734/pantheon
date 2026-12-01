# P3-C　工具保留、降低優先度、撤回與替換

**負責角色與依賴**：P3-B 提供經驗，P1-B 提供權限申請／治理決策／profile revision，P0 提供有效能力讀回。Persona owner 提供建議與上下文，Governance／profile owner 決定及執行授權，OpenClaw 與工具服務在呼叫時落實，Research／Memory 保留 evidence。P3-C 使用 P1 的同一套決策與 revision；審核人與 tool owner 的指派依部署的權限資料決定。

## 決策與操作契約

| 建議 | Persona 可做 | 需由 owner 確認的效果 |
|---|---|---|
| retain | 有理由地再次使用已授權工具，引用成功與失敗樣本 | 有效 grant 與預算仍逐次生效。 |
| de-prioritise | 在本次工作優先考慮其他已授權工具；可提 Harness 偏好並進既有驗證。 | 共用目錄排序、跨 persona 設定或權限變更須由對應 owner 決定。 |
| disable／revoke | 建議對特定 persona、用途、版本或 tenant 停用並附 evidence。 | Governance 決策後由 profile owner 推出 revision，撤銷舊 session 的授權，工具端拒絕後續調用。 |
| replace | 比較舊工具與候選版本的同一輸入、成本、可靠性、重播、資料與授權差異。 | 先驗證替代工具、核准並完成受控 canary，再切換與撤舊；必要緊急停用立即生效。 |
| propose new tool／connector | 描述缺口、預期 schema、資料授權、成本、風險、使用案例和驗收樣本；提交 P1 request。 | 環境 owner 審查供應來源、端點、版本、憑證與 egress，驗過才由 profile owner 綁定。 |

建議關聯現有 P1 request／decision。補充欄位為 action、current capability/version、candidate ref（可缺）、scope、evidence refs、替代方案、影響中的 workflows 和預期效果。scope、decision actor 和授權狀態皆由服務端驗證。狀態沿用 P1，以「做出決定」、「送出新的 profile revision」與「runtime 實際讀回」三個事實分別記錄。重送同一建議不會造成兩次撤權；舊 revision 的要求回衝突，先讀回現況再行決定。以現有 `PersonaPolicyResolver` 的 policy refs／snapshot 為延伸入口，實際路由和綁定採 P1-B 已驗收的 owner。[基線 policy resolver](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/control-plane/persona/persona_policy_resolver.py#L1-L32)

## 工程步驟

1. 由 P3-A/B 產出帶來源的建議；單一失敗只形成可讀的風險線索。服務端核對經驗屬於該 tenant、Persona、capability 及版本。將 decision、profile revision、有效時間與撤回理由串至既有 decision log。
2. 實作停用與換版時的授權失效：工具查詢目錄可暫顯 unavailable，但呼叫、結果交付均回查授權，保證撤回後無新工作。對排隊、進行中、已完成但尚未交付的工作分別定義取消／隔離及可讀範圍；遇撤權時由 owner 對仍運作的研究工作做對帳。緊急 kill switch 屬既有治理／runtime owner，其效力高於舊快照和快取。
3. 替換時固定舊／新版本 identity 與 digest，在授權測試範圍用相同資料比較 schema、成本及重播；變更權限、外送資料或副作用的版本重新進 P1 審查。新版驗證失敗時保持明確 pending／blocked。自動 fallback 只可選仍核准且對當輪工作適用的工具。
4. 下一輪 OODA 同時讀入 P3 experience 與最新有效能力；Persona 能說明選擇，並實際在受權工具完成一個研究步驟，保存新 evidence。由不同 consumer 以 revision／decision ref 讀回，核對拒絕或執行記錄。

## 驗收、觀測與清理

| 驗收案例 | 應提供的證據 |
|---|---|
| retain 與降低優先度 | 連續兩輪不同工具選擇、理由、經驗 ref；治理紀錄顯示未因偏好自動改 grant。 |
| 撤回時並發或快取仍在 | 用舊 session、已建立但未開始的 job、及新 session 三方驗證；後續拒絕或受控中止，無結果交付給已撤權者，owner 可對帳在途工作與費用。 |
| 替換成功與新版本遭拒 | 先驗舊／新真實服務比較，再驗新工具成功、舊工具遭拒；被拒版本無法調用。額外涵蓋租戶 B 的綁定不受租戶 A 的撤回影響。 |
| 新 connector 申請 | 假說缺必要能力 → P1 request → 有權人決定 → owner 綁定 → runtime 讀回／真實研究收據；拒絕時留理由並看到未授權狀態。 |
| 緊急撤回與恢復 | 撤權生效時間、最後允許與首次拒絕時間、超過政策期限告警、再取得批准後的新 revision。歷史證據依原有存取政策保存。 |

**清理矩陣**：移除被 P1-B 取代且 consumer 已遷移的舊 grant／disable 寫入點；移除已完成切換的舊 endpoint、secret 掛載、allowlist、長期臨時 flag，並由維運 owner 驗證舊憑證失效。保留歷史版本及證據參照、其他 tenant 正在使用的 connector 與研究重播所需記錄。資源移除先列 consumer、依賴與回滾條件；若需過渡，相容層要有 owner、期限及唯一允許的寫入點。

**回滾與完成條件**：出現誤判先停止套用新建議，治理端可停用出問題版本。已撤回權限須經新的治理決定才能還原；檢查舊快照無法重啟權限。發布證據須含正、反向 readback、工作與資料安全處置、跨 tenant 結果、下一輪 OODA 的實際選擇、刪除／保留與理由清單。只有建議資料列、前端顯示 disabled 或 feature flag 變更均不足以驗收。
