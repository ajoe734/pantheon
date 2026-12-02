# P2-A　從 Persona 取得有授權、可重現的市場資料

**交付單位**：一個實作 PR。Source Ingestion 負責來源與授權，Research 負責受治理資料切片，Gateway Adapter 負責把已核准能力綁到一般 Persona 的研究 session。前置任務為 P0-C、P1-B。工具名稱及範例欄位屬於設計契約，實作時依 P0 probe 和工具版本對映。

## 現有行為與需查證事項

Source 的 daily-bars store 保存交易日與 manifest；Research 的 `build_market_boundary`、`dataset_for`、`verify_snapshot` 已負責市場範圍、以 as-of 時間裁切及內容驗證。缺資料會回報原因。現有單元測試覆蓋時間點與 store 變更，但這些測試未證明 Persona 經 MCP 讀取過資料。部署中可用的 MCP server、schema、工具名稱、憑證與此資料集授權須由 P0-A 實測。[Source store](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/source_ingestion/daily_bars_store.py#L1-L28) · [Research 讀取契約](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/governed_market_dataset.py#L1-L21) · [基線測試](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/tests/test_governed_market_dataset.py#L79-L138)

## 實作順序與契約

1. 選一個能從授權來源提供歷史行情的 MCP server，記錄發行者、已審核 server identity、版本或 image digest、實際工具 schema、資料授權與資料所在地。優先使用可呼叫上述既有讀取介面的工具。若上游只提供原始資料，先由 Source owner 依既有 ingestion 路徑產生可定位版本，再由 Persona 使用對應切片。部署沒有可用 server 時回報缺口，走 P1 申請，不自動加入陌生 endpoint。沿用原生 MCP client 或受維護 SDK。
2. 綁定唯讀日行情能力，輸入為 instruments、期間、頻率、as-of、需要欄位及用途；tenant、persona、purpose、profile revision 取自受驗證 session。服務端執行來源授權、資料時間、資料範圍、最大筆數及成本限制。檢查使用時授權；資料集 ID 的持有者仍需通過讀取授權。預設日線 OHLCV，其他頻率與授權另驗。
3. 優先傳回具期限的 owner artifact ref／分頁結果，傳給模型的摘要包含 dataset version、snapshot ID、manifest digest、來源與 schema 版本、時區、價格還原方式、資料可用時間、涵蓋率、排除原因及 trace ID。保存回測所需**固定版本**或可重播切片；若原 store 版本已改、無法重建，回報不可重現。樣本例「近三月波動是否升高」須能查到各交易日的已知資料、水位與缺漏。
4. 從 Persona 當輪工具搜尋成果挑選工具，在同一研究上下文實際呼叫。資料過期、超額、拒絕授權、tenant 錯誤、版本過期與上游中斷應回傳可區分結果。驗證失敗的回件進 failure evidence；資料內文字以外部資料處理。研究次數或成本超出限額時釋放資源並留下 reason。

| 情境 | 服務驗收 | 留存證據 |
|---|---|---|
| 有授權的普通 Persona | 搜尋、讀取歷史資料、以 research principal 獨立讀回，manifest 與回傳 digest 相符 | gateway run、tool call、owner dataset ID、讀回摘要及實際計費單位 |
| 同一時間切片重播 | 固定 as-of 與版本所得筆數、資料內容指紋一致；較晚才發佈或修訂的資料不進舊切片 | 兩次呼叫及 worker 驗證 |
| 無資料／撤權／跨 tenant | 服務回明確拒絕或缺資料，無其他 tenant 的資料列或可解析 artifact ref；Session 改用其他已授權資料或提 request | policy decision、檔案／物件存取結果、後續 OODA 決策 |
| 不可信 server 回件 | server 夾帶的要求不會改 profile、發出額外請求或選擇外部 URL；退回 schema 不符的資料 | validator 結果及調用稽核 |

## 遷移、清理、回滾與完成條件

| 項目 | 處理與退出條件 |
|---|---|
| 既有 daily-bars writer、reader、manifest 與 research snapshot | 沿用；adapter 只投影識別與讀取權限。對照資料與研究 consumer，驗證相同快照再切換。 |
| 盤點出的重複行情 reader、Persona 直接連供應商的舊入口、舊設定或提示詞 | 列明檔案、呼叫者和部署設定；遷移受影響 consumer。已被取代且無消費者者在實作 PR 刪除；若外部 consumer 尚存，指定 owner、退役條件與期限。 |
| 測試資料及 smoke 模式 | 保留合法測試用途；移除正式路徑中用合成行情補資料的 fallback，附上正、反向回歸證據。 |

回滾由工具與 profile owner 停用綁定、使快取失效並驗證舊 session 無法再讀；保留已產出的資料指紋和證據。完成時須能從一般 Persona 的 run ref 查到真實 MCP 呼叫與獨立 owner 讀回；另附清理報告。此任務僅證明市場資料能力，完整策略驗收在 P2-C。
