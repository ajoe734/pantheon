# P2-A｜把既有 Source / Research 資料能力暴露給 Persona

版本 2.0 · 2026-12-02 · 本工作不是建立新的 Market Data MCP 或行情引擎。

## 目標

讓普通 Persona 從 OpenClaw session 呼叫已存在的 Source Ingestion / Market Store / governed dataset 讀取能力。MCP wrapper 只做工具契約、可信 session identity 傳遞、資料 owner API 呼叫與 receipt 投影。

## 必須先盤點

- `services/source_ingestion/daily_bars_store.py`：既有日行情 store、snapshot/manifest。
- `services/research/governed_market_dataset.py`：既有 dataset/as-of boundary、snapshot verification。
- 相關 Source API、資料 provider、license、point-in-time 欄位、freshness、corporate action、時區與資料品質。
- 現有 BFF MCP registry 及 Research Worker Gateway；確認其實際 runtime connection，不得假設 catalog import = MCP endpoint。
- 已有資料讀取的 consumer 與既有 API；優先沿用，不新增第二個 market data service。

## 實作

1. 定義最小工具，例如 `market_data.get_snapshot`，參數為 instrument refs、期間、frequency、as_of、fields、purpose。tenant/persona/session/actor 不由模型提供，從已認證 OpenClaw/Gateway context 取得。
2. wrapper 呼叫既有 Source/Research owner API；不直接讀 DB、不繞過授權、不複製資料。owner 驗 license、tenant、資料 ACL、as-of、最大筆數、rate/cost budget。
3. 回傳 owner-issued dataset/snapshot ref、manifest digest、source/provider、available_time、timezone、adjustment policy、coverage、missingness、watermark、trace ID。大型資料以 owner artifact ref 分頁，不塞完整資料進 prompt。
4. 固定 snapshot 能在另一個授權 consumer 讀回並重播。資料修正以新的 snapshot/version 表達，不覆寫舊 evidence。
5. 若來源缺公告時間或授權，回報 source gap，轉交 Source owner；不得以程式推測不存在的市場事實。

## 不在本任務新增

- 新行情 provider、行情資料庫、ETL scheduler、PIT engine。
- Agent 自行連接外部 vendor URL。
- 直接把 raw database credential 放到 MCP server 或 Persona。

## 驗收

| ID | 案例 | 通過條件 |
|---|---|---|
| P2A-01 | Persona 搜尋並呼叫 snapshot tool | 真實 OpenClaw session → MCP → 既有 Source owner → dataset ref；不是 fixture |
| P2A-02 | 同一 as-of 重播 | 相同 snapshot version / digest / rows；資料更正產生新版本 |
| P2A-03 | 跨 tenant / 無 license / 過期 grant | owner 拒絕，無資料列與可猜測的 artifact ref 洩漏 |
| P2A-04 | 缺公告時間／資料缺欄位 | 明確 source gap，Persona 能提出資料需求或求助 |
| P2A-05 | 另一個授權 Persona 讀回 | 依自己的 grant 讀同一共享 snapshot，不讀原 Persona 私有 memory |

## 清理

列出任何重複 market reader、直接 vendor connection、舊 prompt/config。完成 consumer 遷移後刪除被取代入口。不得刪除 canonical Source writer/store。附 Legacy Removal Report、真實 owner readback、權限拒絕及重播證據。
