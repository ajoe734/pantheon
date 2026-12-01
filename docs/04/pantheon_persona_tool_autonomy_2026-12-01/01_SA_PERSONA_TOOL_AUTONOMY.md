# 系統分析｜Persona 如何把策略構想做成可驗證的工作

版本 1.0 · 2026-12-01 · 產品責任與驗收範圍

## 使用場景

澄川發現某類股票的動能在高波動日失效。它先寫下可被推翻的假說、資料時點和驗證條件，再詢問本次工作階段能讀哪些行情、能運行哪些統計或回測工具。行情不足時，它可縮小問題、向其他 Persona 或訓練師求助，或提出具體的工具能力需求。資料足夠時，它能親自計算或委派受限子代理實驗，檢查結果是否能重現，最後決定放棄、追加研究或送審。可重現的反例同樣是研究成果。

| 階段 | Persona 可以自行決定 | 對產品可觀察的結果 |
|---|---|---|
| P0 發現 | 選擇研究問題、搜尋能力、看輸入輸出與限制、委派已獲准的唯讀子工作 | 呼叫紀錄能對應目前租戶、工作階段、版本與原始研究問題 |
| P1 申請 | 描述能力缺口、可替代方法、資料範圍、成本及需要期限，追蹤核准結果 | 核准者、profile revision 及生效時間可查；拒絕理由可供下一輪規劃 |
| P2 實作 | 選工具、取資料、做原型、指定檢定、解讀結果，必要時發起會診 | 可重跑資料／程式／環境版本、實驗收據、結果及反證；候選種子可追到原始證據 |
| P3 學習 | 將成本、等待、失敗、重現性、證據品質納入下一輪選擇，提出工具保留或退役建議 | 可對照前後兩次 OODA、經驗引用、治理最終處置與撤權結果 |

## 唯一責任歸屬

| 責任 | 決策或寫入者 | 消費端與約束 |
|---|---|---|
| 假說、研究方法、採用研究結果 | 普通 Persona | Harness 提供可驗證的判斷原則。使用者可從 case file 追到資料與選擇理由 |
| 工作階段內的工具發現、執行與原生子代理生命週期 | 該 runner 的 OpenClaw 整合與原生機制 | Adapter 傳入受控身分、處理 run 關聯。現有 owner 重驗授權與用途 |
| 核准能力、撤權、profile revision | 既有 Governance 與 Persona 政策 owner 各自負責決議與套用 | Persona 只可提出需求；授權含租戶、用途、資料範圍、有效期 |
| 觀察、行情與產品資料 | Source Ingestion 與既有資料 owner | 研究取得有時間界線及授權的資料集，原始資料與秘密保留在 owner |
| 研究、實驗、策略種子與發行 | Research、Seed Review、Registry 與既有發布 owner | 依各自契約持久化。OpenClaw 持有研究工作權限，資金、RuntimeBinding、交易提交保留給現有權責服務 |
| 會議及經驗 | Consultation、Agora、Memory、Harness | 會中使用獨立意見。既有 MT-1～MT-6 與 Persona 自主 consult_request 皆可發起會診 |
| OSS 發布與升級 | 元件維護者與既有 CI／發布流程 | 定期比較版本及相容性，授權的工程 PR 才能改 pin；研究模型僅能建議 |

## 策略生命週期

新構想先形成研究案例與可重現的探索證據。Persona 可自行請另一個 Persona 提出反證，或由既有 trigger 要求正式會診。核准與發布所需的 panel memo、資料 lineage、seed review、Registry gate 與 paper trial 條件繼續由各自 owner 驗證。已核准的不可變 StrategySpec 可供正式 Experiment 重跑；新構想要先經種子審查及 spec 核准。paper pool 是下游治理結果，P2 的研究工具沒有建立部位或下單的權限。

訓練師指導、Agora 互動與交易檢討皆可成為假說來源。互動資料先經意圖分類、脫敏、可見範圍檢查與負面記憶比對，再提交可供審查的候選。保留來源授權及版本，使下一個 Persona 僅取得可共享的研究證據。[互動來源規格](../pantheon_data_strategy_source_design_2026-06-09/EPIC_INTERACTION_DERIVED_SEEDS.md)

## 設計決策與排除範圍

部署證據優先於上游功能表；目錄可見、已獲授權、當下可執行各有獨立條件。並行與回件交給 OpenClaw，產品側只保留可追溯工作關聯。本案排除建立第二套 dispatcher、orchestrator、scheduler、工具管理服務或 MCP 協定實作。會中 consultation agent 維持 deny-all；會前由原 Persona 作受限解讀的階段另行驗證。工程範圍見 [執行清單](06_EXECUTION_TASKS.md)。
