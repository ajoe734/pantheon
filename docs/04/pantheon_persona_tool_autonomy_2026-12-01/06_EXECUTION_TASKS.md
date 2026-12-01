# Execution Tasks｜派工順序、交付範圍與驗收責任

版本 1.1 · 2026-12-01。每一列可獨立指派並交付一個 PR。表內是計畫，任務進度以正式 TaskStore 及對應 PR 為準。派工前查目前 dev 與同模組進行中工作；已存在的任務直接補驗收契約，避免重複派工。

| ID | 前置 | 實作主責 | 要交給下一棒的東西 | 工作單 |
|---|---|---|---|---|
| P0-A | 本設計 | OpenClaw 整合／部署維護者 | 部署、runner、版本與工具清單的實測矩陣；unknown 格及原因 | [版本探測](tasks/P0_CAPABILITY_VISIBILITY.md) |
| P0-B | P0-A | Persona owner | 以自身 session 身分讀取既有 capability snapshot；退化與權限分開表達 | [能力快照](tasks/P0_CAPABILITY_VISIBILITY.md) |
| P0-C | P0-B | OpenClaw 整合／Persona OODA | 受控搜尋、spawn、回件與原 case 回讀；會中及會前差異驗證 | [原生工具與委派](tasks/P0_CAPABILITY_VISIBILITY.md) |
| P1-A | P0-C | Persona／OODA | 受控 ToolCapabilityRequest、持久化 ID、重試與申請者讀回 | [需求收件](tasks/P1_CAPABILITY_REQUEST.md) |
| P1-B | P1-A | Governance／profile owner | 決議、受限 revision、套用及新 session 首次調用；舊授權撤回驗證 | [治理與生效](tasks/P1_CAPABILITY_REQUEST.md) |
| P2-A | P1-B | Source Ingestion／Research／Adapter | 實際唯讀行情 MCP，授權資料、截點、重現用 manifest | [市場資料](tasks/P2_MARKET_DATA_AND_RESEARCH_TOOLS.md) |
| P2-B | P2-A | Research 計算環境 | 有隔離與預算的 Python／統計計算，回傳可回讀產物 | [研究沙盒](tasks/P2_SANDBOX_AND_EXPERIMENT.md) |
| P2-C | P2-B | Research／Experiment | 原型、探索證據、seed 審查、正式實驗回讀；既有已核准 spec 可直接重跑 | [回測及實驗](tasks/P2_SANDBOX_AND_EXPERIMENT.md) |
| P3-A | P2-C | Gateway／Research／Persona | 同一工作能核對工具版本、成本、耗時、品質與失敗 | [使用量測](tasks/P3_TOOL_USAGE_LEARNING.md) |
| P3-B | P3-A | Persona Harness／Memory | 下一輪 OODA 實際用到經驗；固定 Observe 可作新舊 Harness 比較 | [經驗及學習](tasks/P3_TOOL_USAGE_LEARNING.md) |
| P3-C | P3-B、P1-B | Governance／Persona | 保留、降低優先、停用、替換、新增 connector；決議與實際權限回讀一致 | [生命週期](tasks/P3_TOOL_LIFECYCLE_GOVERNANCE.md) |
| OSS-A | 可隨文件先行盤點，P0-A 提供部署資訊 | OSS 整合維護者＋各元件 owner | 定期版本差異、相容性矩陣、衝突根因、可升級群組與回滾證據 | [定期 OSS 升級檢查](tasks/OSS_UPGRADE_COMPATIBILITY.md) |
| DESIGN-SUPP | 本文件組 | 架構協調者／各 owner | Runtime state machine、connector onboarding、策略 artifact lineage、RACI/traceability、開工前未知事項 | [補充設計文件 10–14](00_INDEX.md) |

## 交接方式

1. 領取工作時註記實作基線 SHA、修改與共用路徑、實際寫入 owner、獨立 reviewer、上游工作包的驗收收據。平行調查允許，共用寫入檔須按相依順序整合。
2. 每個工作單的既有路徑是查核起點。先由正常產品入口走到服務端寫入與讀回，再決定沿用、重構、換掉或移除。若另有使用者繼續使用舊語義，記名依賴、遷移順序、退役條件。
3. PR 附變更文件與符號清單、真實呼叫關聯、失敗樣本、回讀／重跑證據、刪除報告及回滾方法。審查者獨立查閱一次 owner；截圖、綠色單元測試或模型成功敘述不能證明服務端工作已完成。
4. 工程與維運分開標記 merged、deployed、accepted。後續 PR 優先使用已驗收的上一階段；只在測試環境驗收的證據須註明環境。
