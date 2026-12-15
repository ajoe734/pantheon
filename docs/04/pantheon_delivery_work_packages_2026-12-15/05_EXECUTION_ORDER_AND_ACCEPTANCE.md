# 執行順序、依賴與驗收出口 — 2026-12-15

[回到總索引](00_README.md)

## 最先處理的阻塞

2026-12-15 的 hosted 現況下，第一件事沒有解決之前，多數自然樣本驗收（L04 帶持倉的 binding 更換、L05、L06、L15）不會出現樣本。第二件事的容量部分已處理，剩下對帳規則。

1. **三位交易 Persona 無法完成一天。** 三個池都沒有 active member，補池沒有候選，12/14 與 12/15 的日循環都是兩位超過輸入上限、一位沒有記錄提案（12/14 見 [run 49435652785](https://github.com/ajoe734/pantheon/actions/runs/49435652785)，12/15 見登記簿 RC3 該列）。修正都已有任務；合併與部署前，不預期會有自然樣本：輸入上限 #8967、提案 #8976、空池篩選 #8977、範本搜尋 #8969。屬 Persona loop 領域（`77b586b6`）。輸入上限在登記簿 RC3「Unbounded data reaches the model」列；補池在登記簿 WP2.3 與 pool cycle act step 各列。P08 只涵蓋其中的補池部分。
2. **hosted 的資料磁碟曾低於下限，已擴容。** 12/14 19:12Z `/data/source-ingest` 可用 12,362,997,760 bytes，下限 21,474,836,480 bytes，和主機根目錄是同一個檔案系統（`dev-storage-budget` run 49369618287）。2026-12-15 09:25Z 已擴到 250 GB，回報可用 62 GB；10:31Z 的 1m 收集已收到資料，但三檔都在對帳時被隔離；擴碟後的排程量測還沒有結果，見 L10。

## 先按責任鏈並行，再按產物整合

| 工作線 | 可以立即做的工作 | 合流條件與下一步 |
|---|---|---|
| Persona 工具學習 | P01 收據生產者、P02 的 production writer 與選擇邏輯。P04 由既有任務處理 | P01／P02 先用同一真實工具收據與下一輪 recall 閉合；P03 再使用可追溯量測建立建議與治理回件 |
| Research／補池 | P09 的欄位、時點與成本殘項，涵蓋率屬於 GATE-FUNDAMENTALS-FILER-COVERAGE-20261215。P08 由 #8926、#8969、#8977 三張既有任務處理；P07 由登記簿既有類別處理 | #8926 持有 `main.py`／pool／compiler 等共享檔案；同檔接線在它合併之後 |
| Plugin／Library | G01 版本解析與 digest 語意；F01 依 live 任務的順序先做 D1 獨立審查，再提供後繼 Registry | F02、F03 等 F01 的正式 release。G02 的寫入預算要先由原設計負責人裁決，它也會擋住 program 驗收 |
| Data／Factor | G04 的能力契約；L09 的租約結果與完整度判讀。G03 沒有正式 caller，可延後 | Factor 正向 journey 只需它實際使用的授權資料與可用 provider |
| 唯一帳本 | L02 三個 Agora reader；L03（#8955）已 merged，等 hosted probe；L04 接著刪重算 | L04 的前置 3b-0、3b-1 已在 2026-12-15 hosted accepted；不等 L02。L05、L06、L15 不開新單，等自然樣本；L05 由 operator 決定只等自然發生，更換前的快照要先取，見 L05 |
| 排程／資料／維運 | L01 日期選擇；F04 舊驗收義務承接。L07、L08、L10、L11 由既有 live 任務續作 | L12 嚴格串行，同一時間只開一張：4c 已 merged，先等它的 hosted 驗收，再開 4d；獨立產品工作不等待整條管線完工 |
| 清理與後續能力 | PANTHEON-DEAD-CODE-CLEANUP-20261215、FE-DEAD-CODE-CLEANUP-R2-20261215；P10、R01、F05 小範圍續作 | L13、L14 是路線圖；P05 每個 OSS 分別啟用或維持 deferred |

相依是 producer artifact、API／data contract 或同檔整合順序。本文件不是派工清單；開單前先看各項的「處置」與「登記簿」兩行。

## 三個實際里程碑

### M1：現行行為與進度判定可信

先解除上面第一個阻塞，並決定第二個剩下的對帳規則。同時可並行交付 L01、P01／P02 的 startup 接線、P06 的來源載入、G01／F01 的正式版本產物，以及 L02／L03 的帳本讀回。不以 PR 數或 API 已存在計完成。

出口：最近應執行窗口不誤判；有一組真工具結果形成 measurement／experience 並在下一輪 recall 可追；Agora 預設來源有實際載入；研究能區分未嘗試、needs_data、研究不合格與入池成功；Plugin 的 source／artifact／ABI／Registry 與安裝 pin 一致；舊 ledger 事件不能覆寫新 refusal。

### M2：從實際使用者與 Persona 流程驗收

依原 owner 執行 P03、P09、F02、F03，並完成 G02、L09 的資源與失敗行為；P04、P07、L07、L08、L10、L11 由既有任務收證，L05、L06、L15 等自然樣本。無樣本狀態不能宣稱通過。

出口：原 10 Library journeys 與 13 領域逐列有真證據；已遷移帳本的讀回與風險一致；自然 binding、公司行動、風險 profile、兩場會議、official-open 的樣本有各自 owner。一般 Memory 與工具經驗分別驗收。source 可用與 hosted 接受分開記錄。

### M3：有證據地移除第二流程與擴張

完成 L04 的舊重算刪除；沿 L12 完成 candidate／deploy／restore／refresh 入口收斂；F04 完成仍必要的舊 hosted case 承接，P10 移除依函式名稱分流的測試專用分支。L13 容量、L14 券商與 P05 遞延能力按自己的條件續作。

出口：每個退役 slice 具備 caller 歸零、fixture／動態註冊核對、對帳或重放與正常 release 證據；不留「以後清理」的無 owner 重複 writer。30 Persona 未測就不宣稱已支援。

## 缺口與項目對照

| 盤點到的缺口 | 對應項目 |
|---|---|
| production CycleOwners 未注入工具經驗 writer、measurements／lifecycle 缺自然 producer | P01、P02、P03 |
| ordinary Persona native tools／child／profile 能力與 OSS deferred 邊界 | P04、P05；P05-IMIT 更正唯一 policy-learning 正式入口 |
| Agora platform_sources 未載入；seed bridge 沒有 production consumer | P06 |
| Research Demand 非測試引用=0、template未嘗試、補池 act timeout | P07、P08（歷史失敗；原 owner 重收最新自然 run） |
| 基本面欄位 membership、coverage、PIT、逐 symbol 成本 | P09；資料 owner 與 G04 協調，不新增第二資料庫 |
| survivorship 依函式名稱分流的測試專用分支；signed SELL 測試失敗且不在 CI 執行 | P10、R01 |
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
| retired-host manual wrappers、仍被呼叫但寫死退休主機的 probe 與 specs | FE-DEAD-CODE-CLEANUP-R2-20261215 刪 3 wrappers；F04 承接五項驗收與五項防護 |
| healthClass unhealthy/unavailable 誤顯示綠色 | F05 |
| 未使用 FE components/barrels、BE 私有 helpers 與重複布局函式 | PANTHEON-DEAD-CODE-CLEANUP-20261215、F06、刪除登錄 |

## 每個 owner 的回交格式

回交至少包含原 task ID／本包索引、PR 與 head SHA、source-ready 結果、實際 served FE/BE 或 owner service SHA、profile／Registry／資料版本、逐項驗收 verdict 與 evidence、未完成輸入、退役檔案／caller 查核。writer／loop 附 cadence、records/bytes per request、每日增長、上限與 cleanup；無新增 writer 明示即可。

不要把本包的項目當成同樣數量的新任務。處置為「既有任務續作」「不開新單」或「路線圖」的項目不開單；處置為「需要新任務」的項目，開單前要先在問題登記簿有類別。
