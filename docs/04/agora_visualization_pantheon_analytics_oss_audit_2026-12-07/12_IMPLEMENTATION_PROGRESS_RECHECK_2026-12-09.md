# 2026-12-09 進度複核：底層修復已前進，正式入口與 hosted 驗收仍未完成

## 1. 判斷與範圍

**今天的開發大致沿著修正後的 v2.3 規劃前進，而且多項昨天的缺陷已實際修好；目前還不能把整個計畫標為完成。** 主要剩餘問題已從「缺少 Repository／有界執行／新契約」轉成「新契約沒有完整走過正式入口、真資料 owner 與 consumer 不相容、Plugin 產物與元件未完成同一次治理發布，以及部署／驗收尚未閉合」。

這是重新取得 GitHub 來源、合併紀錄、CI／部署紀錄、線上唯讀回應，並重跑現行測試與追加正式邊界探針的結果。沒有把 12 月 8 日的 35 個失敗測試直接當成今天仍失敗，也沒有用 PR 標題或 helper 測試代替整條功能驗證。

範圍是本設計包的 Agora Dynamic Visualization、Factor、Plugin 與 Widget／Workspace Template Library；不是整個 Pantheon／Persona 平台的完成度。產品程式、TaskStore、部署、hosted 業務資料均未由本次稽核修改。這份報告與證據追加到既有稽核 PR，不另建產品入口、派工器或修復工作隊列。

### 固定來源與觀察時間

| 項目 | 本輪基準 |
|---|---|
| BE 測試與程式檢查 | `341f2bc0f49400f1801c65a185bb80eef155e925` |
| FE 測試與程式檢查 | `38ec85d27e26dd28e8787d244fbac8c04ff3374d` |
| GitHub 初次快照 | 2026-12-09 20:49:15 Asia/Taipei |
| 線上 manifest／BFF／CSP 原始讀取 | 2026-12-09 20:51:26 Asia/Taipei |
| 發布前線上再次讀取 | 2026-12-09 21:21:08 Asia/Taipei；FE／BFF／CSP 仍相同，見 `hosted_readback_final.json` |
| 發布前 GitHub 讀取 | 2026-12-09 21:19:57 Asia/Taipei；BE dev 已到 `5935f51b10b57fe8cd756ed3fecaa62dccfbc731`，FE 不變；見 `github_snapshot_final.json` |
| 本地資料庫 | 真正 PostgreSQL **16.2**，獨立 loopback TCP cluster；`fsync=on`、`synchronous_commit=on` |
| FE 執行環境 | jsdom／Node 的隔離 Vitest config；未把本輪當成 Chromium／OAuth／hosted browser 驗收 |

原始來源／PR／Actions／hosted 快照在 [root 證據](./verification_2026-12-09/root/)。各分項的完整說明在 [Data／Factor](./verification_2026-12-09/data/summary.md)、[Library／PG](./verification_2026-12-09/library/summary.md) 與 [FE 證據](https://github.com/ajoe734/execute-plans/tree/04d669e56ddfaf986c426ee45faebd160f7e2c47/docs/verification/agora_2026-12-09)。歷史報告 [11](./11_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-08.md) 保留原有時間與結論，不覆寫成今天的測試結果。

發布前 BE 的 [精確 diff](https://github.com/ajoe734/pantheon/compare/341f2bc0f49400f1801c65a185bb80eef155e925...5935f51b10b57fe8cd756ed3fecaa62dccfbc731) 只有 #8699 的 `docs/operations/problem-register.md` 一行替換；Agora／Factor／Plugin／Library 產品、測試、契約與 runtime config 沒有變更。本報告仍引用實際跑過的 `341f2bc0…`，不把文件變更後的新 SHA 冒充重新跑過一遍。新 BE Branch CI 48307946640 在該快照為 queued；FE Branch CI success 不代表其所有其他 Actions 都成功。

## 2. 已經合併、且有新證據支持的進展

本輪查到 **13 個相關 BE PR、4 個相關 FE PR** 已合併，Git ancestry 也確認都包含於上述測試 pin。這是來源進度，**不是 17 個功能全部驗收完成**。逐 PR 的 merge SHA、時間、是否包含於線上版本，見 [merge_ancestry.json](./verification_2026-12-09/root/merge_ancestry.json)。

| 工作面 | 今日已有的成果 | 仍未完成的邊界 |
|---|---|---|
| Schema／Registry：BE [#8642](https://github.com/ajoe734/pantheon/pull/8642)、FE [#1211](https://github.com/ajoe734/execute-plans/pull/1211) | 原 Registry v2 exact bytes 恢復；新增 v3、WidgetSpec 2.2、ChartSpec 2.1、Data V2、Plugin／Library successor schemas；共同 bundle 1.16；FE checker 實跑通過 | BE／FE 正式 semantic validator 與部分 Workspace／Library codec 仍不接受或保留新版本 |
| Library：[#8646](https://github.com/ajoe734/pantheon/pull/8646)、[#8667](https://github.com/ajoe734/pantheon/pull/8667)、[#8680](https://github.com/ajoe734/pantheon/pull/8680)、[#8682](https://github.com/ajoe734/pantheon/pull/8682) | 正規化 Repository、Workspace Revision port、交易 UoW 與正式 factory 注入；同 instance 隔離、rollback、receipt 原子性、大型 immutable data replay 真 PG 驗證通過；JSONB／codec 舊路已退場 | 新版 dependency metadata 在 HTTP ingress 被拒；完整回應 metadata replay、部分 writer budget、搜尋 index 與 hosted 容量仍需收尾 |
| Data／Factor：[#8645](https://github.com/ajoe734/pantheon/pull/8645)、[#8661](https://github.com/ajoe734/pantheon/pull/8661)、[#8664](https://github.com/ajoe734/pantheon/pull/8664)、[#8673](https://github.com/ajoe734/pantheon/pull/8673)、[#8681](https://github.com/ajoe734/pantheon/pull/8681) | 真 HTTP Data V2、歷史 cutoff、數值版本、逐輸出 PIT／lag、null reason、cache 前重新授權、有界 OS 子程序、deadline／kill／reap／replacement、context 傳遞；現行五檔 136 cases 全通過 | 正式 source owner 回應與 default reader 不相容；default entitlement 無 grant authority；HTTP cancellation 尚未傳到 executor |
| FE Workspace／Resolver：[#1212](https://github.com/ajoe734/execute-plans/pull/1212) | Grid／Proposal 接到帶 pin 的 canonical validator；舊版合法 Vega／Factor 可進；未核准 plugin 被正確拒絕；source／query／Registry pin 及 denied state 改善 | 新 2.2／2.1 runtime 未接完；invalid query 仍會被靜默改寫 |
| Plugin：BE [#8679](https://github.com/ajoe734/pantheon/pull/8679)、[#8682](https://github.com/ajoe734/pantheon/pull/8682)，FE [#1213](https://github.com/ajoe734/execute-plans/pull/1213) | 已有真 records/status service、PG migration、授權讀取及 120 秒 freshness lease；FE 無新鮮狀態會擋下、到期會 teardown；建置 manifest 與 literal loader 也已增加 | artifact pin 還是 source hash；真元件仍讀舊 row、送舊 event；Registry 尚無可啟用 plugin；D1 全鏈未驗收 |
| UI／CSP／Library journeys：BE [#8643](https://github.com/ajoe734/pantheon/pull/8643)，FE [#1214](https://github.com/ajoe734/execute-plans/pull/1214) | CSP／servant copy source 修正；Library fixture／i18n 改善；真正 BFF journey 測試已寫出 | 新 CSP 未部署；hosted journey 未跑，且其條件分支可跳過主要義務 |
| Program acceptance：[#8689](https://github.com/ajoe734/pantheon/pull/8689) | read-only verifier 現在每次真的檢查 live identity、CSP、lazy bundle、未授權路由及 writer manifest | live 結果失敗、正式 evidence 缺失；新的 ancestor 規則還會漏掉 Registry 身分變更 |

### 今天可以撤回哪些舊阻斷判斷

- 不能再說「Library 沒有正規化 Repository／port／UoW」或「仍靠同一份共享 state 作交易」。正式接線存在，真 PG 重測支持隔離與 rollback 修復。
- 不能再說「所有 Data V2 HTTP 一律 422」、「Factor 完全沒有有界程序執行」、「cache hit 完全不重查 entitlement」。這些機制今天已有測試通過。
- 不能再說「Registry v2 仍被新增 Factor 改寫」。v2 已恢復為 42 entries，SHA-256 `b0fc1962165f85580ad9115f9177dc1c524e1e3436674ac48f3d12f9d2b06225`；Factor 移到 v3，43 entries。
- 不能再說「Plugin status／lease 完全沒實作」。BE 12 個 status tests 含真 PG case 通過，FE expiry／初始拒絕測試也通過。還沒完成的是正式 release／元件／資料與事件的同一條路徑。
- Alias A 與 Agora Recharts 的退場是前一輪已有的成果；本輪沒有把它們重複計為今天新增完成。其他產品區域仍使用 Recharts，不能為了本範圍任意刪除其依賴。

## 3. 本輪實際執行證據

| 組別 | 實際結果 | 證據與界線 |
|---|---|---|
| 現行 BE Data／Factor 5 檔 | **136 pass／0 fail／0 skip** | `data/baseline.xml`；含實際本地 HTTP、子程序測試；provider 正向資料仍有 fixture |
| 真 source-owner／provider 追加探針 | **6 pass／3 fail** | O02／O03／O07；初跑錯誤 dataset 名稱已排除，不冒充產品缺陷 |
| 真 ASGI cancellation 追加探針 | **1 pass／1 fail** | async adapter 正控制過，正式 HTTP request cancellation 不傳遞 |
| Library 全 trading_room suite，真 PG16.2 | **191 pass／1 fail／0 skip** | 唯一 fail 是 migration ledger 舊斷言仍要求只有 001；002 migration 已新增；不是 SQL migration 執行失敗 |
| Plugin runtime status，真 PG16.2 | **12 pass／0 fail／0 skip** | 真的執行 PG case，沒有以跳過 PG 宣稱全過 |
| Library 追加不同邊界探針 | **3 pass／6 fail，共 9** | 其中 2 pass 是記錄 ingress／query-plan 缺口的 observation；Vega 重跑去重；quota 3、replay metadata 2、latest pin 1 個失敗 |
| BE 既有契約＋acceptance verifier | **89 pass／0 fail** | `root/existing_contract_acceptance.xml` |
| BE 新版本與 acceptance identity 追加探針 | **4 pass／3 fail** | schema-valid 2.2／2.1 被 runtime 拒絕；真 git ancestor＋不同 Registry 被 synthetic verifier 誤接受 |
| FE 現有 targeted tests | **263 pass，20 個檔案** | jsdom／Node；不是 64 個實體檔案，Vitest suite count 含 describe 群組 |
| FE 追加正式模組行為探針 | **4 pass／12 fail，共 16** | 保留合法舊版控制、非法 plugin 正確拒絕；失敗 assertions 不是 12 個獨立根因 |
| FE types／跨 repo 契約／build／manifest／既有 bundle check | **通過** | 60 schemas／99 routes／92 SHA entries／3 releases；build 使用 repository test 的公開 auth 配置；既有 Management bundle gate 不是完整 Agora async graph 預算證據 |
| Program read-only live probe | **exit 1，accepted=no** | identity、CSP、status endpoint 未過；lazy bundle／writer manifest 通過；不是完整 authenticated journey |

逐 case 身分去重後：現行 selected suites **692 個＝691 pass／1 fail**；追加 probes **43 個＝18 pass／25 fail**；合計 **735 個＝709 pass／26 fail，0 error／0 skip**。Library 的同一 Vega case 重跑已去重，初次無效 fixture／harness 與 FE 0-test preflight 不計入。詳見 [case_inventory.json](./verification_2026-12-09/root/case_inventory.json)。本輪選擇的 suite 與昨天不同，不能直接把失敗數差額解讀成修復數，也不用測試通過率冒充計畫完成率。

第一次 live CLI 遭遇 transport failure，poll 又被自動審核以可能含登入／遠端 SQL 為由攔下。核對實際檔案後，確認它只有 unauthenticated GET 與本地 git read；另一次獲允許的同一 verifier 執行完整結束，結果如上。會做登入／寫入的未合併 proof runner 並未執行。原始失敗與後續正式結果分開保存，不把工具失敗當產品測試成功。

## 4. 還缺什麼：依正式邊界排序

### G1 — 新版契約「已發布」，但 BE／FE／Library consumer 尚未完成

這不是 schema JSON 缺檔。BE 的 `PUBLISHED_*` 包含 WidgetSpec 2.2／ChartSpec 2.1，`SUPPORTED_*` 仍是 Widget 2.0／2.1 與 Chart 1.0／2.0。追加測試先證明 fixture 通過新 schema，再呼叫同一 runtime dispatcher，得到 `SPEC_VERSION_UNSUPPORTED`。舊 v2／Widget 2.1 正控制通過。

FE 也重現同樣差異：合法的 ChartSpec 2.0 Vega／Factor 可進，替換成對應新 2.1 factory output 就被拒。Workspace projection 甚至把 2.2 重建成 2.1，不能代替有語意的版本轉換。Library HTTP 欄位白名單會拒絕新 lock helper 要讀的 `rendererAdapter`、`dependencyPins`、`plugin`；既有 payload 正控制為 HTTP 201，逐一加入上述欄位得到 422。

**收尾要求：**在現有 version dispatcher、Workspace codec、Library validation／lock path 補完新版本，不再增加 validator 或入口。舊 reader 保留原版本；新寫入不得靠降標版本、丟欄位或改測試 fixture 繞過。合法新 pin 要從儲存、發布、安裝到重新開啟都保留；`latest`／不固定 pin 的負控制要拒絕。

來源：[BE dispatcher](https://github.com/ajoe734/pantheon/blob/341f2bc0f49400f1801c65a185bb80eef155e925/services/control-plane/bff/agora/widget_registry.py#L283)、[FE dispatcher](https://github.com/ajoe734/execute-plans/blob/38ec85d27e26dd28e8787d244fbac8c04ff3374d/src/agora/widgets/registry.ts#L2083)、[Workspace projection](https://github.com/ajoe734/execute-plans/blob/38ec85d27e26dd28e8787d244fbac8c04ff3374d/src/agora/trading-room/workspaceValidation.ts#L215)；重現見 root／FE／Library 各自證據。

### G2 — 正式 Factor provider 已注入，真 owner 合約仍未接通；授權來源也不完整

這是啟用前的 P0。default reader 要求 Source Ingestion 回傳 `factor_dataset`，但實際 owner HTTP router＋serializer 回的是 `closes`／lineage／snapshot 等，沒有該欄位。探針使用本地三根 synthetic bars、真正的 owner router 與 serializer；把其回應交給 default reader，得到 `None`，人工補 wrapper 的正控制才成功。這不是 hosted 真行情驗收。reader 另將完整 dataset／start／end／cutoff／warmup 查詢縮為 `symbol/frequency/min_closes<=504`，歷史 identity 沒傳到 owner。

default entitlement 只驗 feature catalogue membership 與非空 principal，沒有讀該 principal 的現行 grant／revocation revision。兩組任意未配置 principal 對合法 catalogue dataset 都回 `entitled:true`。最終 hash 仍有 tenant／user，所以這不是 hash collision；而現在 dataset path fail closed、HTTP 也有 auth，因此本報告不宣稱已發現 hosted 資料外洩。

**收尾要求：**由既有 source／authorization owner 提供可驗證的 dated/PIT dataset、查詢 identity 與 grant revision，接回同一 default factory。用正式 owner 正向資料、拒絕、owner outage、cache TTL 內撤權及歷史 cutoff 對照驗收。若 catalogue 被設計為所有已授權 principal 皆可讀，需把該政策及撤權模型明文凍結，不能以「欄位有登錄」默認授權。

來源：[default entitlement／reader](https://github.com/ajoe734/pantheon/blob/341f2bc0f49400f1801c65a185bb80eef155e925/services/control-plane/bff/core/app_factory.py#L2056)、[實際 source router](https://github.com/ajoe734/pantheon/blob/341f2bc0f49400f1801c65a185bb80eef155e925/services/source_ingestion/routers/ingest_operations.py#L224)；O01–O09 原始控制在 Data 證據。

### G3 — Plugin 有 host／status／build graph，但尚無可用的治理發布閉環

現在不能再把 D1 描述成只有 67 行草圖、實作全為零。但以下三個邊界仍不通：

1. **Registry：**v3 共 43 entries，plugin renderer 仍是 **0**。Library fixture 的 `candidate_funnel + plugin` 與正式 Registry 不符；Workspace 正確拒絕是應保留的安全控制。
2. **artifact 身分：**新 generator 能列出 emitted JS／CSS／asset graph 並驗 hash，但 catalog／loader／runtime 的 `artifact_digest` 仍等於 raw source hash。實際 build 兩個 plugin canonical manifest digest 均與該 pin 不同。不能把 graph 自洽檢查通過稱作 runtime 已鎖住整個產物。
3. **真元件：**實際 reviewed 1.0.0／1.1.0 loader 在新 `{status,count}` rows 下 host 雖 ready，卻畫 0 個 bar。只把 `status` 換回舊 `stage` 就有 2 個 bar，但點擊仍送 `{type,payload}`，新 host 只收 `{kind,params}`，因此事件為 0。這是直接 PluginHost、受控 fresh-allow status 的本地探針，不代表 Workspace／Registry 已允許啟用或 BE 真正發出 allow。當前測試甚至把真模組的事件 assertion 改為「不應收到事件」，新 envelope 成功只用替換的 synthetic module 驗。

**收尾要求：**發布新的 immutable reviewed plugin 版本，使用 canonical rows／events；用同一份 generated build manifest digest 串起 review、allowlist、Registry、Widget／Library lock、status 與 runtime。保持既有 host 與 status service，不加第二套。驗收要用真模組、真 Registry descriptor、真資料及 Workspace 事件，不得以放寬入場驗證或 synthetic module 代替。

來源：[runtime pin 比對](https://github.com/ajoe734/execute-plans/blob/38ec85d27e26dd28e8787d244fbac8c04ff3374d/src/agora/plugins/PluginRuntime.ts#L149)；其餘 module／test／manifest source anchors 與實算 digest 詳見 FE summary 的 FE-C／FE-D。

### G4 — query 與 cancellation 的元件修復，還沒完全接到實際請求生命週期

FE resolver 仍會刪掉未知 Factor 欄位、把非字串 semantics 改成 `factor_rule_eval.v2`、刪 ordinary `filters` 與負值 `limit`，再送出另一個看似合法的 query。追加四個探針捕捉到實際送出內容；BE closed models 本來會拒絕這些輸入。這違反「不支援欄位不可靜默丟棄」的既定契約。

取消方面：直接取消 `adapter.query_async` 的控制得到 0 計算／0 cache；取消真 Data V2 ASGI request，釋放正在等待的 provider 後，仍完成 1 次子程序計算並寫入 1 筆 cache，executor cancellation 計數為 0。使用的是產品 router／service，但 identity extractor／role guard 為本地 fixture，並未驗 hosted JWT 或真實 socket disconnect。正式 route 仍同步呼叫 `query`，沒有傳 cancellation token。既有 deadline 仍有效，因此不應誇大成重新回到無上限 CPU 執行。

**收尾要求：**現有 FE resolver 對原始 query 回傳明確 invalid-request，或保留給 BE 拒絕；現有 HTTP/service/adapter 路徑傳遞取消並阻止取消後 cache publication。不要再造 query mapper／executor。

### G5 — Library 交易核心已改善，仍須完成 replay／pin／quota／搜尋容量的完整契約

真 PostgreSQL 驗證支持昨日 dirty-read／lost-write／rollback／receipt 原子性問題已修。正式 Library entitlement provider 的本地 HTTP 對照也通過：無 claim 不可啟用、有 claim 可用、preview 後撤回 claim 時 apply 會再次拒絕；這是正式 provider function 與真 PG，但 verified identity boundary 是本地注入，並非 hosted JWT provisioning。

剩餘不能混在「交易已修」內一起結案：

- immutable **data 與 ETag** replay 一致，但 clock 前進一秒後，Library create 與 Workspace proposal retry 的 `/meta/snapshot_at` 都換成新時間；完整 HTTP body 尚不符合凍結的 replay metadata 契約，Workspace create 也缺 replay header。
- 新 renderer／dependency pin ingress 仍有 G1 所述問題；另合法舊版 Vega 的正控制通過，把 runtime version 改為 `latest` 的負控制仍被 validator 接受。
- 真 PG seed **260,000 筆窄 metadata rows** 後，正式 repository 回傳 page 20、total 52、有 cursor。回傳有界且不再 Python 全量 hydration；然而 count／page 的 `EXPLAIN ANALYZE` 都是 `Seq Scan`，各過濾 259,948 rows。首次約 218 ms，兩個 plan 約 114／107 ms；索引存在不等於 query 用到索引。
- Library install apply 另有三個 quota 負控制失敗：把 user／tenant cap 縮至現有用量加 1 byte，或把每日 payload cap 設為已用次數，仍回 HTTP 200、建立 installation，並寫入約 76 KB 的新 replay artifact；payload-write 計數沒有增加。這是受控縮小 budget 的邊界驗證，不是實際塞滿 32 MiB／64 GiB。`_apply_ws` 使用 `payload_write=False` 後直接 `record_receipt`，漏掉一般 `_commit` 的 shared byte admission；需沿用同一 UoW／budget 補齊。
- 這次搜尋資料表＋索引約 136.9 MB，不能推論 64 GiB、多租戶並發、hosted p95、restore／retention／清理都已過。精確 quota、replay 與搜尋結果見 Library summary／原始 JSON。

**收尾要求：**在現有 receipt/UoW 內完成 metadata／header 與 shared writer budget，修正正式 pin ingress；搜尋改用符合既有語意的 indexed plan，保留 ACL／pagination 對照，再補實際容量、清理、migration／restore 與 concurrent-tenant 證據。不要重造第二個儲存服務或回頭使用 JSONB state writer。

### G6 — 新 acceptance 測試／verifier 尚有會高估完成度的分支

FE #1214 自己的 evidence 記錄一個 local Chromium case passed、hosted case skipped。這次沒有重跑該瀏覽器 case。新的 hosted 程式確實沒有全域 intercept，但 `if (canActivate)` 包住 apply／replay／status／revoke，安裝失敗也能跳過核心義務；跨使用者拒絕是可選 token 分支；Factor 只驗 HTTP `.ok()`，typed `200 unavailable/denied` 也能過；未完成兩個真版本的 upgrade／rollback。

BE #8689 的 live read-only 檢查是進步，但新 `pair_anchor` 只證明 tested SHA 是 hosted SHA 的祖先；`check_identity` 只在 exact SHA 相同時比較 Registry release。追加本地 synthetic evidence 對照：同 SHA 改 Registry 會拒絕；改為真 git descendant、再改 Registry，卻回 `passed / accepted=yes`。這不是線上真的 accepted，而是驗證器的可重現誤接受分支。

**收尾要求：**必做的 hosted 步驟須強制成功，缺 actor／fixture／release 時報 blocked；實際檢查 rows／reason／lineage／revocation readback。Registry／artifact identity 不能因祖先關係略過；若允許沿用祖先證據，要證明有關產品／schema／artifact／授權條件未變，或重跑相應驗收。現行 program verifier 是唯一接點，不新增第二套 acceptance authority。

來源：[identity 比對條件](https://github.com/ajoe734/pantheon/blob/341f2bc0f49400f1801c65a185bb80eef155e925/scripts/verify_agora_viz_v22_hosted_acceptance.py#L206)、[hosted Library case](https://github.com/ajoe734/execute-plans/blob/38ec85d27e26dd28e8787d244fbac8c04ff3374d/e2e/agora-shell-hosted.spec.ts#L1259)。

## 5. 線上進度：實際仍是舊 FE＋部分新 BE，部署已被阻住

| 讀取項目 | 實際觀察 |
|---|---|
| FE `/deployment.json` | FE `0568a17c4b2a23deef8da1df801a819bca151c0f`，尚不含 #1211–#1214 |
| FE manifest 宣告 BFF | `e0ac8851c561b0d3c5cc304ce6ae8296af19dfc8` |
| BFF `/bff/version` 真正回報 | `9e2fdd15d6f3f4814dba8f7881a28f2d0c812c3c` |
| 該 BE 包含的本輪 PR | #8645、#8646、#8642；其餘本輪 BE PR 尚不在此 SHA |
| 網站 CSP | 仍是舊設定，缺新版 Firebase／OAuth 指定來源；不代表本輪做過完整 OAuth 瀏覽器測試 |
| Plugin status unauthenticated GET | HTTP **404**；新 route 尚未在 served BE。這是缺路由／版本落差，不是資料外洩證據 |
| program probe | **exit 1／accepted=no**；正式 R2 program evidence path 缺檔 |

FE manifest 上舊的 `deploymentState=accepted` 是舊 release 的記錄，不能覆蓋現在的 BFF mismatch，也不是 Agora v2.3 program acceptance。

本輪核對的三次 Root deploy 都在 **Capture actual prior artifacts under pinned dev lease** 失敗：

- [run 48282927391](https://github.com/ajoe734/pantheon/actions/runs/48282927391)：失敗於 18:38:10 Asia/Taipei。
- [run 48294388070](https://github.com/ajoe734/pantheon/actions/runs/48294388070)：中間另一次嘗試，同樣在 capture 步驟失敗。
- [run 48302024943](https://github.com/ajoe734/pantheon/actions/runs/48302024943)：失敗於 20:34:33 Asia/Taipei；原要配 BE `2f234277…`／FE `38ec85d2…`。

三者後續的 exact FE/BFF switch 與 acceptance verdict 都 skipped。現有 [problem-register](https://github.com/ajoe734/pantheon/blob/341f2bc0f49400f1801c65a185bb80eef155e925/docs/operations/problem-register.md#L65) 已記錄原因：baseline 沿用 FE manifest 的舊 BFF e0…，但實際 BFF 是 9e…，capture readback 因而拒絕。operator 已決定以實際在跑的為準，屬既有 RC1／WP1.6 的收尾，不應另開部署入口、偷偷改 manifest 或回退實際服務來迎合舊記錄。

此外，BE pin 的 [Branch CI 48299483131](https://github.com/ajoe734/pantheon/actions/runs/48299483131) 有 `Test sweep (shard 0)` failure，聚合 `Service suites` failure；其他 service shards／Smoke 成功不代表全綠。本地也找到 migration ledger 舊斷言，但**沒有把未取得完整 log 的 CI shard failure 擅自歸因到同一原因**。FE pin 的 Branch CI 成功，仍不能代替配對部署。

新 [#8696 hosted proof runner](https://github.com/ajoe734/pantheon/pull/8696) 在本輪快照為 open／unmerged；PR 說明未在 live 執行。它是下一步工具進度，不能拿來補成既有的真實 journey 證據。

## 6. 後續怎麼完成，仍沿用既有 owner 與平行工作規劃

現有 problem register 有 R2 **14-task／4-wave** 列表，這一輪的實際 PR 也大致沿其分工前進。但本次沒有讀取 live TaskStore／worker lease，所以不把文件中的 `depends_on` 或 PR merge 推定成所有 canonical task 都 closed、review 完成或 agent 此刻仍在跑。

| 可平行收尾的範圍 | 既有 owner chain | 結案必須交付的證據 |
|---|---|---|
| 新版 contract consumer／Workspace／Library projection | WP-2 BE＋FE、WP1/WP5 FE、Library domain/locks | 同一合法 2.2／2.1 payload 經 FE admission→BE validation→save／publish→install→reload；保留完整 pins；舊讀取與 invalid pin 負控制 |
| 真資料／授權與 HTTP cancellation | Factor provider wire、Data V2、Factor exec/cache | default factory 使用真 owner shape；authorized positive／denied／revoked-within-TTL／historical；取消無 late compute/cache |
| Plugin artifact／module／activation | WP-7 records/status＋host/build／D1 wiring | 一個新的 reviewed immutable module、一個 canonical artifact digest、真 Registry descriptor、120 秒到期／revoke、實際 rows/render/click 證據 |
| Library replay／quota／index／capacity | Library Repository/UoW、entitlement/locks、codec/PG audit | 真 PG 完整 envelope replay、writer-budget 負控制、indexed search plan、容量／多租戶／清理／restore；更新舊 migration test |
| FE resolver／Library acceptance assertions | WP1/WP5 resolver、WP-8 real journeys | 原始 invalid query 明確拒絕；必做 journey 不可 conditional skip；真 data/release readback |
| 配對部署／baseline | RC1／WP1.6 既有 deployment owner | 同次 lease 觀察實際 prior artifacts、候選完整 contract compatibility、stack exact revision readback；修好原部署路徑 |
| 最終整合與 proof | R2 program hosted acceptance／現有 proof runner | 必要修復先 merged，正確 pair 已 deployed，再跑全部 13 acceptance areas 與 10 Library journeys；各自記錄 merged／deployed／accepted |

各 owner 可平行做自己的模組與測試；共享檔與最後接線仍要用既有 task 的明確 prerequisite／薄接線 PR。**不要把剩餘工作拆成第二個 Registry、第二個 grant 判斷、第二個 validator、第二個 Plugin host 或平行 acceptance script authority。** 新增必要接線時，同 PR 刪除被取代的欄位重寫、source-hash fallback、舊 event producer 與假完成 assertion；保留受版本約束的歷史 reader。

## 7. GitHub 交付與驗證界線

本報告連同原始 logs／JUnit／JSON／probe 原始碼／重跑指令及 SHA-256 manifest，追加至既有 BE [#8612](https://github.com/ajoe734/pantheon/pull/8612) 與 FE [#1206](https://github.com/ajoe734/execute-plans/pull/1206)。FE source／tests／config 證據只放 FE repo；BE archived failing probes 用 `.py.txt`，不放進產品的 pytest 自動 inventory。歷史 evidence 不覆寫。

發布的 independent-agent 校稿是同 OpenAI family 的 publication-copy review，**不是 canonical 跨家族產品 review**，也不是 TaskStore attestation。沒有建立或偽造 review-proof tag。原 PR 維持 draft／未合併，直到既有 canonical review／merge gate 得到真實證據；本次不以文件發布宣稱產品完成或 hosted accepted。發布後 exact head、檔案 hash 與 gate 狀態以 PR 最新段落／publication manifest 為準。
