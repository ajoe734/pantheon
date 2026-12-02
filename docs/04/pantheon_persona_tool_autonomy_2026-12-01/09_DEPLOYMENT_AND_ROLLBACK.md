# 推出、觀測與回滾規格

版本 1.0 · 2026-12-01。以下是後續實作交付時的操作規格。docs PR 的 scope 為工程文件。

## 逐階段推出

| 階段 | 暴露範圍及順序 | 必看訊號 | 可逆操作與驗證 |
|---|---|---|---|
| P0 | 先取得 live identity；以單一試行租戶、普通 Persona、指定 runner 做 session 測試，再逐 runner 展開 | catalog coverage、purpose 誤判、未知／退化、原生回件成功率、原 turn 大小與耗時 | 取消該 runner 的擴充 binding，回到先前允許 profile；驗舊 session 拒絕新能力、三個原 broker tools 仍可用、會診 deny-all |
| P1 | 先開收件與唯讀查詢，再對可撤回的小範圍能力啟用 decision→profile revision | request backlog、重複與衝突、decision 未套用、runtime readback 與 revision 差距 | 暫停套用新 grant，保留已收需求及審核紀錄；若已生效，透過治理發新撤回 revision，重試進行中命令，核對零次擴權 |
| P2 | 逐項開放行情、統計、實驗；先在隔離 research 環境凍結資料與基準 | owner receipt coverage、quota／timeout、重播一致性、資料授權、樣本回退、禁止交易路徑 | 停該工具的新接單，依 owner 與授權處置在途工作；回到已通過版本，重跑凍結基準，證據依原 ref 可讀 |
| P3 | 先產生量測，再於小範圍下一輪 OODA 唯讀呈現，最後讓治理處理生命週期建議 | 未知成本比例、同一 attempt 重複計費、經驗被引用率、版本混用、撤權傳播 | 停用新投影或回到舊 Harness；保留 owner receipts 和歷史決策。撤權持續有效，回滾 prompt 或軟體均不得復權 |
| OSS-A | 使用原 CI 定時入口；以一組有代表性的元件做 baseline/candidate 比對，逐組擴大 | 最後成功掃描、未涵蓋群組、registry 錯誤、衝突、逾期建議、候選與生效版本 | 單獨停候選升級或回復最後通過的 lockfile／映像；若舊版有重大風險，依 owner 決議隔離並記錄處置 |

## 失敗時的決策

- **權限或租戶隔離失敗**。先停受影響能力與未完成的授權，重新讀取治理決議與有效 profile，查受影響的 run。保留不可變稽核資料。恢復服務需同時驗證舊 session 與新 session。
- **工作延遲或上游不穩定**。允許其他研究工作繼續。把缺失的 owner 回讀、最後 checkpoint、重試識別與費用狀態附在原 case。依是否已受理及是否可能產生副作用選擇重讀／重試，避免重複計費。
- **發行判定**。沿用倉庫 dev 的 deployed / accepted 語義。映像版本與服務健康由 manifest 證實；功能探測失敗記「已部署，未驗收」並交 owner 修復，不新增 dev 發布阻斷條件。服務實際不健康依原發布程序回退。可獨立暫停有缺陷的 capability。staging、production 依原發行規則執行。[倉庫規則](../../../AGENTS.md)

## 運行預算與資料相容

以實測的「每日工作 Persona 數 N、每人輪數 R、每輪實際 attempts A、每筆序列化 bytes B」估算新增紀錄 N×R×A 及每日 bytes N×R×A×B。大型輸出按 artifact 引用儲存，對 artifact 另量測分布。每個新增 writer 均須填列實際規模、峰值、上限、retention、負責清理者、刪除條件與 hosted 空間回讀，依倉庫規範加入既有清冊。OSS-A 的 cadence、保留上限與 Actions artifact 預算見工作單。

回滾演練包含既有未帶新欄位的資料、已核准但尚未套用的 request、已撤權的舊 session、晚到的子工作、讀取歷史研究所需的舊 schema。遇未知 schema 或版本時停止寫入；保留原始收據以便重播。回復發行版本、更新權限與清除資料由各自 owner 依序執行。
