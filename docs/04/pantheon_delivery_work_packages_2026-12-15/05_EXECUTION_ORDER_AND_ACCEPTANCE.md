# 執行順序、依賴與驗收出口 — 2026-12-15

[回到總索引](00_README.md)

## 先按責任鏈並行，再按產物整合

| 工作線 | 可以立即做的工作 | 合流條件與下一步 |
|---|---|---|
| Persona 工具學習 | P01 receipts producer、P02 production writer、P06 來源 loader；P04 核對當前 native/subagent runtime | P01/P02 先用同一真實工具收據與下一輪 recall 閉合；P03 再使用可追溯量測建立建議與治理回件，不等待所有 OSS 啟用 |
| Research／補池 | P08 接續 #8926；P07 自然引用；P09 dataset membership／PIT／成本 | #8926 持有 main.py／pool／compiler 等共享檔案；同檔接線由原 owner 排序，其他獨立 reader／verifier 可先做 |
| Plugin／Library | G01 共用版本 resolver 與 F01 正式 graph／ABI 平行；F02 依凍結契約做 lifecycle；G02 改索引增量 | 正式 activation 需要相容 Registry release + FE artifact；F03 只讓相關 journey 等該產物。一般 Library read／CAS／privacy／portable 可先跑 |
| Data／Factor | G03 統一取消／回收；G04 誠實能力與歷史版本；L09 refresh lease／完整度 | Factor 正向 journey 只需它實際使用的授權資料與可用 provider；不是等所有頻率、所有市場、所有歷史更正完成 |
| 唯一帳本 | L02 consumer 遷移、L03 排序規則可平行；L05/L06/L07/L15 各自收自然證據 | L04 真正刪重算要等相關 ledger 欄位與 consumer 遷移可驗證；不能直接刪 runtime_summary 整檔，也不把所有自然事件驗收串成一條全域依賴 |
| 排程／資料／維運 | L01 排程判定；L08 Memory；L10 mount；L11 retention；F04 舊驗收義務承接 | L12 沿原 RC1 step4b→4c→4d→4e 與其 restore／refresh slices，不搶改正式 gate；獨立產品工作不等待整條管線完工 |
| 清理與後續能力 | 本次 BE／FE 清理 PR；P10、R01、F05 小範圍續作 | L13 依實測 3→5→10→30；L14 依原 EP5 條件；P05 每個 OSS 分別啟用或維持 deferred，不變成 P0 全域阻塞 |

相依是 producer artifact、API/data contract 或同檔整合順序。G01 與 F01 沒有「互等對方 terminal accepted」的循環；兩邊都 source-ready 才進同 pair 正式 activation。工作包不是新的跨 repo dispatcher。

## 三個實際里程碑

### M1：現行行為與進度判定可信

交付 L01、P01/P02 的真 startup 接線、P06 的預設來源路徑、P08 的原 PR 剩餘閉合、G01/F01 的正式版本產物，以及 L02/L03 所需帳本讀回。這些可以由不同 owner 並行，不以「PR 數」或「API 已存在」計完成。

出口：最近應執行窗口不誤判；有一組真工具結果形成 measurement／experience 並在下一輪 recall 可追；同一 Agora artifact 只有一條 seed 建立；研究能區分未嘗試、needs_data、研究不合格與入池成功；Plugin 的 source／artifact／ABI／Registry 與安裝 pin 一致；舊 ledger 事件不能覆寫新 refusal。

### M2：從實際使用者與 Persona 流程驗收

依原 owner 執行 P03/P04/P07/P09、F02/F03、L05–L08/L15，並完成 G02/G03、L09–L11 的範圍內資源與失敗行為。每一項只等待本身所需資料、授權或 source pair；無樣本狀態不能宣稱通過。

出口：原 10 Library journeys 與 13 領域逐列有真證據；已遷移帳本的讀回與風險一致；自然 binding、公司行動、風險 profile、兩場會議、official-open 的樣本有各自 owner。一般 Memory 與工具經驗分別驗收。source 可用與 hosted 接受分開記錄。

### M3：有證據地移除第二流程與擴張

在 L02 已遷移且相關帳本事實可讀後完成 L04 的舊重算刪除；沿 L12 完成 candidate／deploy／restore／refresh 入口收斂；F04 完成仍必要的舊 hosted case 承接，P10 完成 test-name 分流退役。L13 容量、L14 券商與 P05 遞延能力按自己的條件續作。

出口：每個退役 slice 具備 caller 歸零、fixture／動態註冊核對、對帳或重放與正常 release 證據；不留「以後清理」的無 owner 重複 writer。30 Persona 未測就不宣稱已支援。

## 前輪所有主要缺口的對應

| 12/14 盤點領域／本輪新增問題 | 此包承接 |
|---|---|
| production CycleOwners 未注入工具經驗 writer、measurements／lifecycle 缺自然 producer | P01、P02、P03 |
| ordinary Persona native tools／child／profile 能力與 OSS deferred 邊界 | P04、P05；P05-IMIT 更正唯一 policy-learning 正式入口 |
| Agora platform_sources 未載入、同 artifact 多種 seed materializer 路線 | P06 |
| Research Demand 非測試引用=0、template未嘗試、補池 act timeout | P07、P08（歷史失敗；原 owner 重收最新自然 run） |
| 基本面欄位 membership、coverage、PIT、逐 symbol 成本 | P09；資料 owner 與 G04 協調，不新增第二資料庫 |
| survivorship 的 test-name 相容分支；本輪 signed SELL 基線 fixture 失敗 | P10、R01 |
| Persona Day 週末／週一早晨誤選窗口 | L01 |
| ledger consumer 尚讀重算、同 revision stale event、第二套帳本 | L02、L03、L04 |
| natural binding continuity、paper required-history/submission、risk journey | L05、L06；保留既有 accepted facts |
| retirement/operator pause source 與 hosted 差距 | L07；#8921/#8923 已 merge 不重新開發 probe |
| Memory 一組歷史修復與完整 AC1 不同 | L08；#8907 成果保留 |
| refresh lease／source freshness、intraday mount、retention 24h | L09、L10、L11 |
| 正式部署多入口／重建 candidate、restore／refresh 活躍入口 | L12；與 F04 分責 |
| 30 Persona 未實測、Paper／sandbox／自主 live 混淆風險 | L13、L14 |
| 兩會議、corporate action、isolated risk-profile、official-open 等歷史 skipped | L15；Agora skip→F03，paper risk→L06 |
| approved_versions 與 runtime descriptor 不一致 | G01；F01/F02 消費同 resolver |
| Library _reindex_asset 寫入放大 | G02 |
| HTTP／直接 executor 的 cancellation 分流 | G03 |
| daily OHLCV 範圍、版本／時點／歷史更正回放 | G04 |
| Plugin 1.0/1.1 舊 ABI、1.2 未正式准入、graph digest | F01 |
| Library lifecycle local proof／hosted=0、同 pair 10 journeys | F02、F03 |
| retired-host manual wrappers、still-called probe guard | 本次刪 3 wrappers；F04 承接 unique obligations |
| healthClass unhealthy/unavailable 誤顯示綠色 | F05 |
| 未使用 FE components/barrels、BE 私有 helpers 與重複布局函式 | 本次 BE patch、F06、刪除登錄 |

## 每個 owner 的回交格式

回交至少包含原 task ID／本包索引、PR 與 head SHA、source-ready 結果、實際 served FE/BE 或 owner service SHA、profile／Registry／資料版本、逐項驗收 verdict 與 evidence、未完成輸入、退役檔案／caller 查核。writer／loop 附 cadence、records/bytes per request、每日增長、上限與 cleanup；無新增 writer 明示即可。

不要把本包的 35 筆 remaining specifications 當成 35 個新的執行任務：其中有既有 open PR 的續作、已合併程式的 hosted 收證、條件式路線與基線 fixture 修復。任務化的目的，是讓原工作有明確出口並停止重複實作。
