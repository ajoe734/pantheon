# Agora、Plugin、Library 與前端工作項目 — 2026-12-15

[回到總索引](00_README.md)

以下編號是本文件的交付索引。由既有 owner 對照 canonical TaskStore／Problem Register 接續原工作；不依本清單另開同義任務，也不把已完成的子範圍重開。`current_state` 為固定版本盤點，當日 hosted 狀態須由原正式收證流程確認。

<a id="g01"></a>

## G01｜統一 Plugin 安裝、驗證與 runtime status 的版本解析

**建議優先序：P0。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-WP2-CANONICAL-CONTRACTS-BE-20261207
- AGORA-VIZ-WP7-V23-D1-WIRING-20261208

### 修改與核對檔案

- `services/control-plane/bff/agora/widget_registry.py`
- `services/control-plane/bff/agora/widget_runtime_status.py`
- `services/control-plane/bff/agora/test_widget_runtime_status.py`
- `services/control-plane/bff/tests/test_agora_widget_contracts_v2_1.py`
- `services/control-plane/specs/agora/widget_registry.release.json`

### 缺口與影響

plugin_pin_errors 接受 descriptor.approved_versions，runtime status 卻只比頂層 descriptor；同一已核准歷史版本可能安裝通過而執行被判 REGISTRY_MISMATCH。兩段同責任的版本判斷已分歧。

### 已完成與仍缺內容

3c3b4ba5 仍有兩套判斷；本次只刪 unrelated dead helper，沒有冒稱此功能已修。

### 保留的正式流程

同一 immutable Registry release → 一個 exact plugin release resolver → admission／Library pin／runtime status 共同使用；狀態、撤權、Library tombstone 仍由各自現役 owner 提供。

### 執行步驟

1. 將既有 plugin_pin_errors 的 release 選取抽成同模組共用 resolver，按 plugin_id、plugin_version、artifact_digest、host_api_version 精確解析 approved version；保留原 error/reason 契約。
2. admission 與 runtime status 共用解析結果；刪除 runtime status 的第二份頂層版本比對，保留 context authorization、ETag、Library lineage、release record 與 host API 檢查。
3. 用現有 1.0.0／1.1.0 fixtures 驗證歷史與頂層版本；1.2.0 只在 F01 的正式 artifact graph 及 WP2 新 Registry release 成立後啟用。
4. Registry 歷史 v1–v4 bytes、既有 installation pins 不覆寫；新能力採新不可變 release，並由既有產生器更新合約 bundle。

### 真正的前置條件

- **ref**：F01；**reason**：只有 1.2.0 啟用與 hosted 使用驗收依賴正式產物；既有 approved_versions resolver 修正可先做。

### 驗收條件

1. 同一 approved 歷史版本在 install／preview／runtime status 得到一致版本判定；其他授權條件成立時可執行。
2. 未核准版本、digest 或 host API 不符仍按原 reason 拒絕；不可回退到 latest 或忽略 hash。
3. 已撤權／撤回 release、錯 tenant、私有 context 不可讀與 stale ETag 的原行為不退步。
4. POST full／unchanged 保持 HTTP 200 的既有契約；GET 與 POST 走同一 engine，零寫入副作用。
5. 舊 Registry 固定 SHA 與既有 artifact replay 維持一致。

### 遷移與刪除條件

- 共用 resolver 到位且 caller/tests 完整後刪除第二份版本比對；不刪支援歷史 pins 的模組或 Registry release。

### 資源與寫入上限

- **cadence**：既有按需 status read；沒有新增工作排程。
- **caps**：維持原 120s lease、64 widget IDs、32KiB request、64KiB response 與原 principal rate limit。
- **growth_and_cleanup**：0新增持久化寫入；沿既有有界 rate limiter。

### 固定版本來源

- [services/control-plane/bff/agora/widget_registry.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/widget_registry.py)
- [services/control-plane/bff/agora/widget_runtime_status.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/widget_runtime_status.py)

### 範圍界線

- 不放寬驗證使尚未交付的 artifact 通過。
- 不建立第二個 Registry、revocation store 或 Plugin Host。

<a id="g02"></a>

## G02｜Library 搜尋索引改為實際變更列更新，符合單次寫入預算

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-WP8-LIBRARY-BACKEND-20261207
- AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208

### 修改與核對檔案

- `services/control-plane/bff/agora/trading_room/library_service.py`
- `services/control-plane/bff/agora/trading_room/library_repository.py`
- `services/control-plane/bff/agora/trading_room/library_budgets.py`
- `services/control-plane/bff/agora/trading_room/test_library_normalized_pg.py`
- `docs/operations/storage-manifest.json`

### 缺口與影響

LibraryService._reindex_asset 每次重寫 private row 及全部 release rows；既有 #8884 evidence 出現20 rows/op，超出既定8 rows／16KiB搜尋列變更預算。Postgres正常化與查詢已做，不應重開儲存遷移。

### 已完成與仍缺內容

正式 SQL repository 與原 UoW 已存在；剩餘是寫入放大與預算實證。

### 保留的正式流程

既有 Library operation → 同一 UoW 的 owner mutation → 只更新受該操作影響的 search projection rows → 同一 commit；權限判定仍取 owner 狀態。

### 執行步驟

1. 逐一列出 create/update/publish/deprecate/revoke/grant/delete/restore 的受影響 row keys；資產私有標題變更不得重寫不可變已發布 release 的 listing。
2. 將 _reindex_asset 全量重建改為依實際改動的有限 delta，重用 repository put/delete API；相同投影不做無效 upsert。
3. 對 asset-wide 撤回/刪除，先依原 freeze「revoked/unlisted 搜尋列在 source transaction 同步刪除」與每 operation 最多8列/16KiB，量出受影響release上界並設計有界操作。若合法操作無法同時滿足，先交原WP8/SD owner明確裁定原子可見性、同步清理及預算契約並修訂原freeze，然後才實作。不能直接用tombstone/ACL加延後cleanup替代現行同步刪除契約，也不能新增第二排程。
4. 在既有 admission/UoW 驗證 aggregate search rows/bytes，超額時原業務與 projection 一起 rollback；不得單獨放大預算。
5. 補現有 PG fixture 的完整操作矩陣、query/row/byte measurement、重試與清理證據；更新原 storage manifest 的實際數值。

### 真正的前置條件

- **ref**：既有 WP8 SQL repository／UoW；**reason**：沿用已交付介面，這不是等待重做 migration 的新前置。

### 驗收條件

1. 每個 admitted 操作的 search row changes<=8、aggregate<=16384bytes；使用最大允許 release 數量測。
2. 發布/升級/回滾/撤回後查詢及目前權限正確；不得只對 happy path 計數。
3. 錯 tenant、撤權、revoke 立即失去可見性；不產生 per-recipient 索引複本。
4. 故障注入及併發重試只產生一筆 owner effect/receipt；budget rejection 不留部分寫入。
5. 既有260000-row查詢、keyset分頁與復原正向證據不回歸；清理不刪仍被receipt/install引用的版本。
6. revoked/unlisted search rows 的 source-TX 同步刪除依現行freeze驗證；任何替代清理方案必須先有原WP8/SD owner修訂的確切契約與對應測試，不以本工作包自行變更。

### 遷移與刪除條件

- 所有操作改走 bounded delta 後刪除無 consumer 的全量重寫 wrapper；MemoryRepository 留作與 PG 同契約的測試替身。

### 資源與寫入上限

- **cadence**：原 user action 節奏，沒有新增定時工作。
- **caps**：既有200 mutations/user/day、search row<=2KiB、<=8 rows/16KiB per op、260000 search rows aggregate。
- **growth_and_cleanup**：依原1000-user規模測每日churn及既有清理；未經契約變更不放大 cap。

### 固定版本來源

- [services/control-plane/bff/agora/trading_room/library_service.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_room/library_service.py)
- [docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_LIBRARY_PERSISTENCE.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_LIBRARY_PERSISTENCE.md)
- [https://github.com/ajoe734/pantheon/pull/8884](https://github.com/ajoe734/pantheon/pull/8884)

### 範圍界線

- 不再建第二套 Library service、JSONB writer 或索引庫。
- 不刪仍供新環境升級的 migration/backfill 或 Memory test double。

<a id="g03"></a>

## G03｜Factor HTTP 與直接呼叫者共用取消與資源回收流程

**建議優先序：P1。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-P0-FACTOR-HARDENING-20261208
- AGORA-VIZ-WP4-FACTOR-SERIES-OWNER-20261207

### 修改與核對檔案

- `services/control-plane/bff/agora/trading_data/factor_executor.py`
- `services/control-plane/bff/agora/trading_data/router.py`
- `services/control-plane/bff/agora/trading_data/test_factor_series.py`
- `services/control-plane/bff/agora/trading_data/test_trading_data.py`
- `docs/operations/storage-manifest.json`

### 缺口與影響

HTTP path 為特定 callback/lock 時序另用 _RequestCancellationToken，直接 execute/execute_async 仍使用 base CancellationToken；兩個入口取消保證不同。execute_async 在 await future 被取消後再次 shield 同 future，不能僅由該分支宣稱底層工作已完成回收。

### 已完成與仍缺內容

HTTP disconnect 支援已有交付，不重開為完全未實作；本工作收斂共用 executor 的剩餘 caller 邊界。

### 保留的正式流程

HTTP或內部async caller → 相同 executor/token 取消協定 → queued/in-flight 終態與 child reap → 唯一 admission/fairness 釋放。

### 執行步驟

1. 盤點 execute／execute_async／HTTP _run_cancellable 的全部正式 callers，明定 cancellation 完成的共同條件。
2. 將 callback 註冊與 owner lock 的處理放回共用 executor；避免 callback 在持鎖者內重入，已取消與註冊之間的競態也須得到終態。
3. execute_async 保留可以等待底層同步工作結束的 future/完成訊號，外層取消後按原期限等待 worker 回收；不可只等待已取消的包裝 future。
4. HTTP path 改用已修共用協定；全部 caller 測試通過後移除 _RequestCancellationToken 特例，保留 ASGI disconnect watcher 的傳輸責任。
5. 以原 worker telemetry核對 queued bytes、in-flight、principal fairness及child回收，不新增另一個queue。

### 真正的前置條件

無額外前置。

### 驗收條件

1. queued cancellation、in-flight cancellation、已取消後呼叫、caller任務取消與shutdown均到達一致終態。
2. 方法返回取消結果後，對應child已回收或受原明確deadline約束的清理狀態可追；無殭屍、漏掉或重複釋放slot。
3. 另一tenant的正常短工作可持續完成；原隊列/成本/公平性上限不變。
4. HTTP disconnect成功案例維持；直接async caller不依賴HTTP專用token才能安全結束。
5. 無新持久化事件流、無退回同步阻塞BFF事件迴圈。

### 遷移與刪除條件

- 共用 owner 保證建立後刪除 HTTP-only token 特例及重複取消包裝；保留傳輸斷線監看與唯一 executor。

### 資源與寫入上限

- **cadence**：按原請求執行，0新增週期工作。
- **caps**：沿原每replica2 workers、512MiB/worker、queue16/8MiB、provider2s/queue2s/execute5s/total8s及原fairness profile。
- **growth_and_cleanup**：0新增持久化增長；每次cancel/timeout/shutdown均確認child reap及queue bytes回收。

### 固定版本來源

- [services/control-plane/bff/agora/trading_data/factor_executor.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_data/factor_executor.py)
- [services/control-plane/bff/agora/trading_data/router.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/agora/trading_data/router.py)

### 範圍界線

- 不重做已完成的 Factor 算式引擎或新建運算服務。
- 不以提高 timeout/queue/cap 掩蓋取消問題。

<a id="g04"></a>

## G04｜把 Data／Factor 的實際可用範圍與歷史更正回放寫成一致能力契約

**建議優先序：P2。** Repository：`ajoe734/pantheon`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-P0-BE-DATA-SECURITY-WIRING-20261208
- AGORA-VIZ-P0-FACTOR-HARDENING-20261208
- AGORA-VIZ-SD-DATA-FACTOR-20261207

### 修改與核對檔案

- `services/control-plane/bff/core/app_factory.py`
- `services/control-plane/bff/agora/trading_data/factor_providers.py`
- `services/control-plane/bff/agora/trading_data/factor_series.py`
- `services/research/governed_market_dataset.py`
- `services/source_ingestion/runtime.py`
- `services/control-plane/bff/agora/trading_data/test_p0_wiring.py`

### 缺口與影響

正式 default factor reader 明確限 daily OHLCV 的既有 dataset 集合與504-bar window；不能把 Registry/adapter存在推算所有頻率/issuer皆已支援。現有可得時間與版本身份也不自動代表供應商已保留被更正前的歷史值。

### 已完成與仍缺內容

已證實 default reader 支援 tw_price_daily/tw_price_volume、1d、504-bar bound，及 dev-login current grants；其他issuer保持fail-closed。dated callbacks沒有synthetic fallback，null不以zero填補。剩餘是支援邊界和歷史更正回放保證；非daily擴充只按既有原任務啟用，不設為整個Agora上線障礙。

### 保留的正式流程

同一Source dated window owner → existing factory provider adapter → Factor dataset/version/as-of輸出 → FE宣告可用集合；P09同一資料owner負責基本面版本語意。

### 執行步驟

1. 列出目前每個dataset/instrument/frequency/field可供給組合，與Registry/FE能力及不可用理由逐項對齊。
2. 固定cutoff讀取時保留event_time、available_time、dataset_version、calendar/pit政策版本與結果digest；不以run時間或最新回補時間代替事件可得性。
3. 對供應商更正前後版本，以原Source snapshot/version writer測同一cutoff重播；若沒有保留原值，明列不可重播範圍並回明確限制，不冒稱首次公告PIT。
4. 若原任務要求補版本保存，由同一Source owner完成bounded版本保留與讀取，與P09共用而不加Agora專用副本；新頻率能力各自提交原owner的獨立slice。

### 真正的前置條件

- **ref**：P09；**reason**：僅共用基本面時點/欄位契約與版本owner；daily價量支援表可先完成。

### 驗收條件

1. 所有宣稱可用組合都有真實source readback；未支援組合回明確unavailable，不用sample或其他dataset代替。
2. 更正前後、重啟/重播、cutoff邊界、缺publication metadata與calendar差異都有結果與限制。
3. 每次資料及metadata讀取都重查當前grant；舊cache不能跨tenant/撤權繼續使用。
4. 原daily正常路徑、合法zero及null/validity reason不回歸。

### 遷移與刪除條件

- 保持已移除的tail-index對齊、synthetic-zero與假成功fallback不回歸；只有全庫查出具體殘留symbol/caller後才列替代流程及刪除。已明確版本化的歷史讀者須保留到最後consumer退場。本項不重開已完成的dated/null語意修復。

### 資源與寫入上限

- **cadence**：既有Source collector/dated reader節奏；不新增採集主機或排程。
- **caps**：保留504-bar reader與原Factor輸入輸出界限；歷史版本新增保留須由Source原storage entry給明確cap。
- **growth_and_cleanup**：補版本儲存前須填每交易日/每檔每版bytes、規模、保留期限及原cleanup；沒有量測不得聲稱容量通過。

### 固定版本來源

- [services/control-plane/bff/core/app_factory.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/control-plane/bff/core/app_factory.py)
- [services/research/governed_market_dataset.py](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/services/research/governed_market_dataset.py)
- [docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_DATA_FACTOR.md](https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_DATA_FACTOR.md)

### 範圍界線

- 不將未啟用的所有市場/頻率都變成本輪必須新增功能。
- 不建立平行市場資料庫。

<a id="f01"></a>

## F01｜完成 candidate-funnel-bars 1.2.0 正式 D1 准入與實際 artifact graph pin；接通 Workspace 點擊事件

**建議優先序：P0。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-WP7-V23-D1-WIRING-20261208
- AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208
- AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212
- AGORA-VIZ-R2-WP2-CONTRACT-REGISTRY-FE-20261208

### 修改與核對檔案

- `src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts`
- `src/agora/plugins/reviewed/ (新增經 D1 審核版本，保留歷史版本原位元組)`
- `docs/contracts/agora/widget-plugin-catalog.v1.json`
- `src/agora/plugins/loaderMap.generated.ts`
- `src/agora/plugins/catalog.ts`
- `src/agora/plugins/PluginRuntime.ts::resolvePluginPin/loadPlugin/PluginHost.admit`
- `scripts/generate-plugin-manifest.mjs::buildAllowlist/generateLoaderMapSource/loaderMapProblem/buildManifest/checkEmittedGraph`
- `src/agora/widgets/ChartSpecRenderer.tsx`
- `src/agora/trading-room/WorkspaceGridEditor.tsx::pluginInteractionToSelection`
- `src/agora/plugins/candidateArtifact.test.ts`
- `src/agora/plugins/pluginManifest.test.ts`
- `src/agora/plugins/PluginRuntime.test.ts`

### 缺口與影響

已上主幹的 Host 僅接受 {kind, params}；正式 catalog/loader 仍只有 1.0.0 與 1.1.0，其程式使用 stage 與 {type,payload}。1.2.0 candidate 已使用 status/count 與新事件，但沒有正式 catalog/loader/Registry 准入。candidate 測試成功不等於正式可用，舊正式版本點擊仍被 Host 丟棄。另正式 loadPlugin 仍把 source_digest 當 artifact_digest 比較，尚未完整使用 candidate proof 已產生的 emitted graph digest。

### 已完成與仍缺內容

LOCAL_CANDIDATE_PROVEN / FORMAL_ADMISSION_INCOMPLETE。2026-12-15 清理未修改 candidate、reviewed 歷史版本、catalog、loader 或 Host。

### 保留的正式流程

經審查的新 Registry/catalog release → 唯一 generated literal loader → dist/plugin-manifest.json 的完整 emitted graph → PluginWidgetHost / PluginHost → WidgetDataResolver(status,count) → {kind:"filter_workspace",params:{fields:["status"],values:["screened"]}} → WorkspaceGridEditor 依 widget 自身宣告決定 selection group → 既有 SelectionSyncCoordinator。BE 授權的 widget-runtime/status 為 runtime 准入與撤銷來源。

### 執行步驟

1. WP2/WP7 前後端 owner 先凍結新 release 的 plugin_id、plugin_version、host_api_version、source_digest、build_recipe_digest、artifact_digest 語意；把 source bytes 與 emitted graph 的 digest 欄位分清，不重用舊 source pin 冒充 graph pin。契約由既有 Registry release 流程發布，不能手改已發布 release checksum。
2. 以 candidateFunnelBars.1.2.0.ts 的 status/count 與新 emit ABI 為待審來源；完成實際 D1 reviewer/ref 後才放入 reviewed 與 active catalog。若被拒，candidate 保留待修，正式 pin 不變；不得捏造 reviewer/ref。
3. 調整 buildAllowlist、generateLoaderMapSource、loaderMapProblem 及 loadPlugin，使新版本 source inventory、build recipe、graph manifest、literal loader 與 runtime pin 可互相驗證。現有 generateLoaderMapSource(finalized) 可產生 graph 欄位，但正式 loader parity 仍只比 source-only 產物，須一次閉合正式路徑。
4. 將 buildManifest 中 files 的 localeCompare 排序改成與 BE canonicalization 相同且與 locale 無關的既定排序；用包含大小寫、標點、子目錄的實際 graph fixtures 驗證跨語言 digest，不能只驗單一 entry.js。
5. 於同一正式 Registry/catalog release 更新 FE 型別、Registry fixture 及 Library 安裝來源；讓 resolvePluginPin、loadPlugin、BE admission/status 指向同一完整身份。既有 1.0.0/1.1.0 bytes 與 pin 保持可查核與回滾。
6. 以正式 ChartSpecRenderer → PluginWidgetHost → WorkspaceGridEditor 路徑掛載真正 emitted 1.2.0；使用非預設 strategy、真實 status/count shape，驗證單次點擊只發一次 selection 且 group 取自 host widget。
7. 完成本地圖形、ABI、lifecycle 與 graph 負向驗證後，交給 F03 的同組 FE/BFF hosted 驗收；更新既有 WP7 continuation 的 evidence，不另建第二套 Plugin runtime。

### 真正的前置條件

- **id**：AGORA-VIZ-R2-WP2-CONTRACT-REGISTRY-BE-20261208；**reason**：新 release 與 artifact pin 契約需由既有 Registry authority 核准；FE 無法自行宣布版本 active。；**blocking**：formal admission
- **id**：G01 / AGORA-VIZ-R2-WP7-PLUGIN-RECORDS-STATUS-BE-20261208；**reason**：BE admission、approved-version descriptor resolver 與 runtime status 必須回傳同一版本完整身份；F01/G01 可平行 coding，互等的是 source_ready artifacts，僅正式 activation / hosted pair 要雙方齊備，不互等 terminal accepted。；**blocking**：formal activation / hosted_pair
- **id**：AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208；**reason**：實際 CSP、served manifest、真實授權與 Workspace click→selection 由既有 program gate 收證。；**blocking**：hosted accepted

### 驗收條件

1. 新正式版本出現在核准 catalog、Registry release、literal loader 與 build manifest；每一份 ID/version/ABI/source/recipe/artifact digest 完全一致。candidate-only proof 或 synthetic plugin 成功不能作正式完成證明。
2. 以真實 production build graph 做兩次可重現輸出驗證與 FE/BE canonical digest 比對；entry 以外的 static/dynamic import、CSS、asset 均被盤點。缺檔、額外檔、改 bytes、錯 SRI、重複 identity、錯 ABI 或非核准版本均 fail closed。
3. 非預設 strategy 的 status/count 資料畫出正確圖形；點選 screened 後 Workspace 既有同步器收到一個 canonical event，欄位與值正確，plugin 不能指定別人的 group。
4. 未取得有效 BE 狀態不 mount；119999ms 有效、120000ms 阻擋；失敗 retry 不延長 lease。撤銷、切換 context revision 或 unmount 後舊 generation 的點擊無效；重複 mount/unmount 後 listener/refcount 為零。
5. 安裝新版本後 reopen 仍是同一 release/digest；回滾到既有已核准版本保留原 immutable pin。舊版本的 retired emit 必須仍被丟棄並如實顯示其限制，不能修改歷史 bytes 使測試看起來正常。
6. 實際 hosted CSP 下無 eval/任意 script 載入；受控 schema 或資料不符時顯示明確 blocked/error，不能降級到 mock 成功。

### 遷移與刪除條件

- **candidate**：source-only digest 比對作為新版本 artifact admission；**condition**：新版本正式 graph 身份閉合後從新版本路徑移除；舊已發布 source pins 以明確版本相容規則讀取，不重寫歷史 pin。
- **candidate**：candidateFunnelBars.1.2.0 candidate 專用 proof entry；**condition**：正式審核版本及所有 candidateArtifact 測試/證據消費者完成遷移後才處理；本次保留。
- **candidate**：1.0.0/1.1.0 reviewed modules 與 RetiredPluginEmitEvent 型別；**condition**：仍為 immutable releases 與歷史安裝/rollback 編譯消費者，本次不可刪；須先有正式終止相容與資料遷移決策。

### 資源與寫入上限

- **artifact_graph**：沿用既有契約：最多 256 files、8 MiB graph、128 KiB canonical manifest；不放寬。
- **host_data**：每 plugin 最多 10000 rows；event primitive array 最多 200 項。
- **cadence**：共享 status store 30s refresh、失敗 10s retry、5s request timeout、最長 120s lease。
- **cleanup**：最後 host unmount 停 timer、abort request、解除 listeners；不新增常駐 poller 或 writer。

### 固定版本來源

- **file**：docs/contracts/agora/widget-plugin-catalog.v1.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/contracts/agora/widget-plugin-catalog.v1.json
- **file**：src/agora/plugins/loaderMap.generated.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/loaderMap.generated.ts
- **file**：src/agora/plugins/PluginRuntime.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/PluginRuntime.ts
- **file**：src/agora/plugins/reviewed/candidateFunnelBars.1.1.0.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/reviewed/candidateFunnelBars.1.1.0.ts
- **file**：src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts
- **file**：scripts/generate-plugin-manifest.mjs；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/scripts/generate-plugin-manifest.mjs
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-WP7-PLUGIN-D1-HOST-BUILD-FE-20261208/evidence.json
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-PLUGIN-ARTIFACT-FE-20261212/evidence.json

### 範圍界線

- 不另建 Plugin loader/runtime/Registry。
- 不修改 immutable 1.0.0/1.1.0 bytes；不把 candidate 測試等同正式 D1 審核。
- 本清理 patch 不新增 Plugin 功能，也沒有 hosted 寫入。

<a id="f02"></a>

## F02｜閉合 Library 安裝、升級、回滾、撤銷與重新開啟的完整 pin / context revision 一致性

**建議優先序：P0。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208
- AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212
- AGORA-VIZ-R2-REGISTRY-V4-SYNC-FE-20261209

### 修改與核對檔案

- `src/agora/library/LibraryInstallBindingDialog.tsx`
- `src/agora/library/LibraryAssetDetailDrawer.tsx`
- `src/lib/bff-v1/agora/library.ts`
- `src/agora/library/LibraryJourneys.test.tsx`
- `src/agora/library/fixtures/libraryContractFixtures.ts`
- `src/agora/plugins/PluginWidgetHost.tsx`
- `src/agora/plugins/revocationPolling.ts`
- `src/agora/trading-room/WorkspaceGridEditor.tsx`
- `e2e/agora-shell-hosted.spec.ts`

### 缺口與影響

本地 fixture 及 verdict controls 已涵蓋不少 lifecycle，但真實 install/readback/runtime status 尚未證明對同一已核准舊版本使用一致 descriptor。BE approved_versions 與頂層最新 descriptor 的分岔會使合法舊 pin 被 REGISTRY_MISMATCH。FE 必須保留精確 pin、顯示真實 lifecycle 結果，並消費 BE 共用 resolver；不能自行把舊 pin 正規化成最新版本。

### 已完成與仍缺內容

LOCAL_FIXTURE_AND_VERDICT_CONTROLS_PRESENT / LIVE_LIFECYCLE_UNPROVEN。既有 evidence 明確 hosted run=0、accepted=false。此項只承接 FE seam 與回讀契約；BE resolver 在 BE 工作項實作。

### 保留的正式流程

Library preview → 帶非空 Idempotency-Key 的 apply → 既有 workspace CAS/ETag → installed list/reopen → 原 WidgetSpec pin 與 context revision → 共享 PluginRuntimeStatusStore → Host。升級/回滾/撤銷都回讀同一 installation/source release 的完整 identity。

### 執行步驟

1. 與 BE shared descriptor resolver 工作項共同列出 approved 1.0.0、1.1.0、新正式版本的 exact tuple；讓 preview、apply、installed list、runtime status 使用同一 identity 標準，FE 客戶端只保留和比較，不另寫 resolver。
2. 檢查 LibraryInstallBindingDialog 的 preview/apply 狀態機：同一 payload 的 503 retry 保留同一非空 Idempotency-Key；payload 改變則取得新 key；409 衝突明示，不把 replay 誤做新安裝。
3. 412 時重新載入 workspace / ETag 並重新 preview，確認使用者選擇仍適用再提交；禁止用舊 revision 靜默覆寫。安裝 context revision 必須傳到 PluginWidgetHost 與狀態查詢。
4. 在 install/reopen/upgrade/rollback/revoke 各步保存 source ID/version、installed ID、Registry release/checksum、plugin full pin、workspace revision；重新開 drawer 與整頁 reload 後逐項回讀比對。
5. 重用 PluginRuntimeStatusStore：同 context/widgets 共用請求，revision 切換使舊回應失效；revoke 後同一 installation 顯示 revoked_blocked，只有相符 blocked_revoked + LIBRARY_RELEASE_REVOKED 作成功負向證據。
6. 將發現的 FE 缺口補入既有 LibraryJourneys / Library client / Host lifecycle tests，再把實際 hosted journey交由 F03 收證；如果 FE 當前行為已滿足，記錄現成證據，不為 task 新寫第二套行為。

### 真正的前置條件

- **id**：G01 / AGORA-VIZ-R2-WP7-PLUGIN-RECORDS-STATUS-BE-20261208；**reason**：BE approved_versions/runtime descriptor 分岔由 G01 修正；FE seam 可平行開發，使用其 source_ready 契約後才做同 pair 正向 readback，FE 不重複實作 resolver。；**blocking**：plugin lifecycle hosted_pair
- **id**：AGORA-VIZ-R2-P0-LIB-ENTITLEMENT-AND-LOCKS-BE-20261208；**reason**：真實 entitlement、idempotency、CAS 回應與權限邊界是既有 API 契約。；**blocking**：live write/readback
- **id**：F01；**reason**：1.2.0 Plugin 完整正向互動依賴正式 D1；不阻塞 ECharts/Vega、CAS、private isolation 等獨立用例。；**blocking**：new plugin positive interaction only

### 驗收條件

1. 同一 installation 在 install→reopen→upgrade→reopen→rollback→reopen 中每次 exact ID/version/Registry checksum/plugin digest/ABI 相符，其他 workspace widgets、filter group、strategy 不變。
2. 已核准舊版本不會只因 top-level descriptor 指向新版本而報 REGISTRY_MISMATCH；不存在/未核准/不符 digest 的版本確實拒絕，不能以 latest 替換。
3. 503 後同 key retry 只建立一份安裝，回應有 Idempotency-Replayed 且 identity 相同；同 key 變 payload 為 409；412 後重新取 ETag、repreview、成功寫入新 revision，沒有 lost update。
4. revoked release 的第二次 readback 必須成功且是同一 installation 的 revoked_blocked；runtime status 必須是 blocked_revoked + LIBRARY_RELEASE_REVOKED。404/500/unavailable、任意 blocked 或空清單不能算撤銷成功。
5. 119999ms fresh / 120000ms stale、網路失敗不續租；context revision 改變後舊回應不能重新啟用 Host；最後 unmount 無 timer/listener/request 殘留。
6. 另一個授權身分讀 private asset 得 404；授權不足/entitlement 缺失顯示原錯誤且不留下半套 workspace 安裝；拒絕分支不能計成正向成功。

### 遷移與刪除條件

- **candidate**：以 latest descriptor 或頂層 label 取代安裝的 exact pin 的任何 FE fallback；**condition**：先以 approved-version 契約與持久化資料回讀證明；若存在即由同項移除，不能以名稱相近或單一 HTTP 200 代替完整 identity。
- **candidate**：額外 Library/plugin polling 或平行 lifecycle 狀態；**condition**：只使用既有共享 status store；若新修復引入第二份 store 不予驗收。

### 資源與寫入上限

- **cadence**：沿用 30s / 10s / 5s / 120s 共享狀態預算；不新增背景任務。
- **write_cap**：每一測試 run 使用明確 run ID 與限定 workspace；retry 重用 key，不能產生重複 install。
- **cleanup**：既有 finally uninstall/asset cleanup，保留執行前後 identity；部分失敗也須記錄剩餘物件給 owner 清理。

### 固定版本來源

- **file**：src/agora/library/LibraryInstallBindingDialog.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryInstallBindingDialog.tsx
- **file**：src/lib/bff-v1/agora/library.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/lib/bff-v1/agora/library.ts
- **file**：src/agora/plugins/revocationPolling.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/revocationPolling.ts
- **file**：src/agora/library/LibraryJourneys.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryJourneys.test.tsx
- **file**：e2e/agora-shell-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-shell-hosted.spec.ts
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json

### 範圍界線

- 不在 FE 重寫 BE entitlement / approved descriptor / row budget 邏輯。
- 不將 fixture 成功或 pure verdict controls 算成真實 hosted lifecycle。
- 不新增平行 Library 資料庫、writer 或 runtime store。

<a id="f03"></a>

## F03｜以同一組 served FE/BFF 關閉 Library 10 journeys，並回填既有 13 領域 program 驗收矩陣

**建議優先序：P0。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208
- AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208
- AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212

### 修改與核對檔案

- `e2e/agora-shell-hosted.spec.ts (hosted 分支、verdict helpers、local fixture 分支)`
- `e2e/helpers/auth.ts`
- `src/agora/library/LibraryJourneys.test.tsx`
- `docs/deployment/evidence/AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208/evidence.json`
- `docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json`
- `既有 program hosted acceptance 的同 pair evidence 目錄與 canonical verdict matrix`

### 缺口與影響

最近 evidence 明確寫 hosted WP8 run=0、skipped=1、accepted=false。upgrade/rollback 為本地 Chromium fixture，Factor 正向為 pure verdict；真實 second identity private denial、entitled 非空 Factor、安裝與狀態回讀仍待執行。不能以 11 個 unit tests 或 workflow green 取代 10 journeys 的逐項正式驗收。

### 已完成與仍缺內容

HOSTED_ACCEPTANCE_OPEN。已具一套 hosted spec/harness 與強化 verdict controls，可直接補齊既有路徑，不需要再造 runner。

### 保留的正式流程

現有 program owner 選定 exact FE/BFF source pair 與 deployment profile → served deployment.json / /bff/version readback → 同一 authenticated browser context + 第二個授權身分 → 既有 e2e/agora-shell-hosted.spec.ts hosted branch → 每 journey positive/negative/reopen/rollback evidence → 回填原 13 領域矩陣。

### 執行步驟

1. 沿用 program 的 canonical 13 領域 / Library 10 journeys 定義，先建立逐項 coverage 表：既有 unit fixture、local browser、pure verdict、hosted action、尚缺步驟與 owner。不能以 test() 個數重新發明 journey 定義。
2. 執行前檢查精確 FE/BFF SHA、served manifest profile、Registry release/checksum、合法 non-default strategy/workspace、兩個授權 operator 身分、可啟用的 preview 與有 entitlement 的 Factor source；缺前置條件記 blocked，不以 optional skip 當通過。
3. 在既有 hosted 分支補上目前僅本地具備的真實 upgrade/rollback/reopen 及同 installation revoke/status-before/status-after assertions。現有 fixtures 與 pure helpers留作負向控制，不得在 hosted 分支 route.fulfill 或注入 mock 成功。
4. 逐一走實際 UI/API：private ECharts/Vega 儲存/整理/查找/發布與跨帳號 404；binding preview/apply/readback；503 retry/replay 與 409；412 recovery；Plugin 精確版本安裝/升級/回滾/撤銷；非預設 strategy Factor 正向/拒絕與 null 保留；legacy Registry pin/下架/partial copy/uninstall；portable export/import/digest 與 forbidden-content 拒絕。以上是 coverage obligations，最終歸入原 10 journeys，不另造計數。
5. Factor positive 必須取得帶時間與來源身份、符合既有 schema 且含 finite 非空點的實際資料；request-only source、HTTP 200 empty、unavailable/deprecated/denied 只能記相應負向結果。資料品質/PIT/row budgets 由 BE Data/Factor 工作項提供，FE 不運算替代資料。
6. 每個 journey 保存清理前後 ID、release/version/digest、ETag、status decision、profile、served pair、request correlation、必要 screenshot/network 摘要與執行/失敗/跳過/接受數；把結果回寫原 owner evidence，失敗即 reopen 對應 WP，不整包報 done。
7. 對可獨立執行的 Library read/CAS/privacy/portable cases 先做，不因 F01 等待而把全 program 阻塞；Plugin 新正式版本正向與 Factor 正向各依對應 blocker 放行。

### 真正的前置條件

- **id**：F01；**reason**：新正式 Plugin 真正 graph pin、click→selection 與 runtime 正向需要 D1 准入完成。；**blocking**：new Plugin positive journey only
- **id**：F02 / G01；**reason**：舊/新版本 install、upgrade、rollback 的同身份 runtime readback需 source_ready 並在同 pair 部署；只阻塞 Plugin lifecycle，不阻塞一般 Library journeys。；**blocking**：plugin lifecycle hosted_pair
- **id**：G04 / AGORA-VIZ-R2-P0-FACTOR-PROVIDER-WIRE-BE-20261208；**reason**：提供已授權 finite、非空、來源與 PIT 一致的真實 Factor 正向資料；denied 不能代替。能力契約先 source_ready，適用情境才等待 hosted_pair。 已有且適用的daily provider/contract可直接供正向旅程；只有本情境實際欠缺的能力才回G04或原provider owner，不等待G04全部P2擴充。；**blocking**：Factor positive journey only
- **id**：G02；**reason**：只對應 Library 寫入預算領域驗收；一般 read/privacy/CAS/portable journeys 可平行，不以此作全 Library 前置。；**blocking**：Library bounded-write budget domain only
- **id**：RC1 WP1.6 formal delivery owner；**reason**：同 pair served manifest、測試 session、寫入 profile 與 evidence publication 由現有 post-deploy gate 控制；不另 dispatch 或建立部署入口。；**blocking**：hosted run scheduling

### 驗收條件

1. 原 Library 10 journeys 每一列有已執行正向、必要負向與具體 readback 證據；不得把 run=0、skip、pure fixture 或 HTTP-only 成功記 accepted。13 領域 program 原 coverage 表保留，FE 僅回填自己的證據。
2. 執行前後 served FE/BFF pair、profile 與 Registry 身份一致；若環境在中途部署改變，該次同 pair verdict 作廢並重跑受影響部分。
3. 另一身分 private read 真實 404；missing operator、missing activation、錯 release/digest/ETag/status、空 Factor 或兩次 revoke readback 失敗均導出 fail/blocked，不能容許 optional skip。
4. 新 Plugin 完成實際 DOM 互動；升級/回滾/重新開啟比較完整 identity；撤銷只接受同 installation 的精確 terminal state。
5. 保留未相關 workspace widgets；失敗後可重新開啟並看到正確狀態；所有本次測試建立物有 cleanup 結果，未清理項有 ID 與 owner。

### 遷移與刪除條件

- **candidate**：把 local Chromium / pure verdict success 當正式 hosted completed 的舊總結；**condition**：新增 append-only correction / evidence 指標，歷史 evidence 原文保留；canonical status 由 owner 對新同 pair verdict 更新。
- **candidate**：新增第二套 hosted E2E service/runner；**condition**：禁止新增；所有 cases 加入既有 spec、helper 與 program gate。

### 資源與寫入上限

- **cadence**：沿用既有 operator-only / post-deploy 單次 acceptance；不新增 cron。
- **current_baseline**：現有 hosted WP8 test timeout=180s，每次建立 5 assets、最多 1 installation，使用 1 個非預設 strategy workspace；portable payload 沿用既有 256 KiB 限制。
- **proposed_execution_caps**：延伸測試仍每 journey/run ≤5 assets、同時 ≤1 installation、1 workspace，升級/回滾使用同一 installation；Plugin asset 最多 3 個版本 release。503 recovery 僅一次刻意 retry，整組 Playwright retries=0；多情境串行執行與清理。這些是待落實的執行上限，不冒充已存在的 enforcement。
- **artifact_retention**：沿用掛載它的既有 gate：integration evidence 14 天，既有 PFG hosted 90 天；不另建保留政策。
- **cleanup**：existing finally uninstall/asset cleanup 必須新增結果回讀/殘留 ID；immutable 已發布 release 依現有撤銷與保留規則，不偽稱能硬刪。證據不含 token/password。

### 固定版本來源

- **file**：e2e/agora-shell-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-shell-hosted.spec.ts
- **file**：src/agora/library/LibraryJourneys.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/library/LibraryJourneys.test.tsx
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-BROWSER-VERDICTS-FE-20261212/evidence.json
- **file**：docs/deployment/evidence/AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/AGORA-VIZ-R2-WP8-LIBRARY-REAL-JOURNEYS-FE-20261208/evidence.json
- **file**：docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/06_SCOPE_DECISION_AND_LIBRARY_CONTRACT.md
- **file**：docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md；**url**：https://github.com/ajoe734/pantheon/blob/3c3b4ba5b01a785c5e6aa2f1ac41f7bbf3cd70ad/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE.md

### 範圍界線

- 不重寫 canonical 13 領域或 10 journeys 定義。
- 不為了得到綠燈解除權限、entitlement、profile 或 pin gate。
- 不在這次清理進行 hosted credentials、provider call、部署或真實資料寫入。

### 原 Library 10 journeys 對照

下表保留原驗收定義，source case 存在不代表 hosted 已接受；每列沿同一 program owner 回填，不新增平行任務。

| 原編號 | 原驗收要求 | 現有程式／證據 | 仍需完成 | 負責範圍／前置 |
|---|---|---|---|---|
| J1 | Save a private Widget and complete workspace template, collect them, search them and reuse them across the owner's eligible workspaces. | FE src/agora/library/LibraryJourneys.test.tsx 的「Journey 1 & 2」實際儲存 ECharts/Vega Widget 並測 collection/search；同檔「keeps the canonical chart and pins in both Library payloads after serialization」含 template serialization，「Journey 6」使用 seedPublishedTemplateAsset 做 template install/uninstall。本地 case 存在，不代表完整 template save→collect→search→跨 workspace reuse 已逐 assertion 證明；hosted 分支目前主要建立 widget assets。 | 由既有 Library UI 為一個 private Widget 與一份完整 Workspace Template 各完成儲存、收藏、搜尋，跨 owner 合格 workspace 重用並 reload；核對所有 template views/widgets、pins、原 workspace 與不相關 widgets。補目前未證明的真實 template save/collection/reuse steps；不要以 seeded fixture 代替來源建立。 | F03／既有 WP8 FE+BE Library owner；F02 供 install/reopen 契約。普通 template/Widget cases 可先行，只有含新 Plugin 的 template 依 F01/G01 activation。 |
| J2 | An unauthorized user cannot discover private names, counts, thumbnails, revisions or payloads through direct IDs or search. | FE LibraryJourneys.test.tsx「Journey 1 & 2」有 user-c search items/total=0、direct ID 404；BE test_library_persistence.py::test_grants_search_predicate_and_tenant_isolation 與 test_library_normalized_pg.py::test_sql_repository_pushes_acl_and_limit_into_the_query_not_python 有既有 source cases。hosted spec 有第二身分 direct private-read 404 assertion；本輪未取得真實執行證據。 | 以真實未授權身分核對 direct ID 與 search，逐項檢查 private names/counts/thumbnails/revisions/payloads，包含 pagination/count 與 grant撤回後快取；補 search/discovery hosted assertions，不能只用單一404取代全部隱私面。 | F03／既有 WP8 access/search owner；F02 僅消費 API。與 F01 無全域依賴。 |
| J3 | Publish/share a sanitized release, then install it as another authorized user with that user's source bindings. Author credentials/results are absent from package, metadata, logs and target workspace. | FE LibraryJourneys.test.tsx「Journey 1 & 2」檢查 redacted_fields 含 query.filters.account_id、授權 user-b；「Journey 3」修改 recipient symbol slot 為2317.TW。BE test_library_persistence.py::test_publish_requires_valid_confirmation_and_creates_sanitized_revision、test_publish_preview_redacts_forbidden_content、test_template_install_recipient_binding_and_unavailable_draft 存在。這些局部 source assertions 不能證明實際所有 package/metadata/logs/target workspace 無 author credentials/results。 | 以不同 author/recipient 的真實身分完成 sanitized publish/share→recipient install，讀回 recipient source/query bindings、release identity、workspace；逐一核對 package、metadata、受控 logs 與 target workspace 無 author credentials/results。敏感檢查只記 pass/fail與欄位摘要，不把實值收入 evidence。Widget/完整 template 都要有對應證據。 | F03／既有 WP8 publication、recipient binding、access owner；F02 支援精確 pin/readback；僅 Plugin example 依 F01/G01。 |
| J4 | Import a valid portable package into a private draft; reject executable content, forged identities, unsupported schemas and digests that do not match the payload. | FE LibraryJourneys.test.tsx「Journey 7」有 valid private draft、digest tamper、script/action、>256KiB與敏感度 cases；BE test_library_persistence.py::test_export_import_round_trip_and_hardening、test_import_attribution_verified_only_for_matching_local_release 存在。forged identities/unsupported schema 的逐欄位 assertion 完整度仍須核對；hosted portable journey 尚未證明。 | 沿現有 import UI/API 執行 valid package→private unverified draft；逐個拒絕 executable content、forged identities、unsupported schemas、payload/digest mismatch、超額輸入。確認無 workspace revision、execution authority或資料授權變化，失敗不留下半成品。 | F03／既有 WP8 portable codec、Registry schema、permission owner；不等待 unrelated Plugin activation。 |
| J5 | Install one Vega-backed definition and one reviewed plugin-backed definition through the same Library and canonical Registry authority. Missing runtime dependencies stay explicit; these demonstrations are required scope. | FE LibraryJourneys.test.tsx「reopens an installed v4 Library widget ... two Vega layers」、「Journey 3」、「Journey 4」及 e2e/agora-shell-hosted.spec.ts local Chromium branch 有 fixture路徑；正式 catalog/loader 仍只有舊ABI的1.0/1.1，candidate1.2未D1准入，F01已列。hosted WP8有Plugin apply/status assertions，但歷史 evidence 的 hosted run=0。 | 在同一正式 Library/Registry authority 上安裝並 reload 一個 Vega definition與一個正式 reviewed Plugin definition，驗證真資料、實際 render/click與完整 pin。missing renderer/artifact/source entitlement、錯ABI/digest皆明確 blocked，不造 fallback；Vega 可先跑，Plugin正向等正式產物。 | F03；F01＋G01 的 source artifacts與相容 hosted pair只阻塞Plugin正向；F02沿原安裝契約，WP5保留Vega owner。 |
| J6 | Publish a new version without changing existing pins. Explicit upgrade and rollback produce normal workspace revisions and preserve independent Factor Rule identity. | FE LibraryJourneys.test.tsx「Journey 4」與 local Chromium branch 測1.0→1.1→1.0；pure verdict cases核對upgrade/rollback identities；BE test_library_persistence.py::test_upgrade_rollback_and_uninstall_flow、test_library_normalized_pg.py::test_pg16_install_upgrade_rollback_quota_limits_thresholds_and_atomic_rollback 存在。完整 Factor Rule independent identity及真實hosted upgrade/rollback尚未證明。 | 發布新版本後先讀回既有安裝仍為原pin；再由明確preview/apply升級、reload、回滾、reload，逐次驗證正常workspace revision/ETag、完整release/plugin/Registry identity與獨立Factor Rule ID/version不被 presentation upgrade 改寫。保留無關 widgets與可重試收據。 | F03＋F02；Plugin版本解析依G01、使用新正式版本依F01；既有WP4 Factor Rule owner提供identity規格，非新增evaluator。 |
| J7 | Unlisting a release stops discovery and rejects new installations through direct IDs or stale search results, including when unlisting occurs between preview and apply, without deleting existing authorized installations, pins or recipient copies. Safety revocation prevents the affected plugin from executing even when installed and pinned. | FE LibraryJourneys.test.tsx「Journey 6」確有template preview後改為unlisted、apply回409且workspace revision不變；BFF client library.test.ts 有unlist-at-apply錯誤；BE test_library_persistence.py::test_unlist_between_preview_and_apply_blocks_and_leaves_workspace_untouched 存在。Plugin revoke fixture/hosted assertions存在；stale-search/direct-ID及既有recipient copies完整保留的hosted組合尚未證明。 | 真實環境先取得search結果與preview，再由author unlist；驗證新search消失、舊search/direct-ID與舊preview apply拒絕，既有授權安裝/pins/copies仍保留。另對已安裝Plugin做安全撤銷，status須精確blocked_revoked＋LIBRARY_RELEASE_REVOKED，同installation reopen為revoked_blocked且實際不能執行。 | F03＋F02／既有WP8 lifecycle owner；G01供精確status resolver，F01只涉及新Plugin版本正向前置。 |
| J8 | Permission loss stops protected data reads; a copied definition cannot grant source access, research execution or broker/order/capital actions. | FE LibraryJourneys.test.tsx「Journey 5」有Factor entitlement denial；「Journey 6」有template unavailable draft/partial copy；WidgetDataResolver.test.ts 有identity/entitlement換代與denial cache invalidation。BE test_library_persistence.py::test_collections_never_grant_access_and_mask_unavailable、test_view_only_grant_cannot_install_and_role_grant_works存在。未完整查證 copied definition所有research/broker/order/capital能力負向case；不得標covered。 | 對已安裝/複製definition撤回資料權限，確認既有cache、late response與重新開啟都停止protected reads；用正常應用邊界負向測試證明copy/share/import不授予source、research execution或broker/order/capital actions。沿原permission harness，保持合法拒絕reason。 | F03／既有WP8 access與WP6產品/Persona邊界owner；F02消費撤權結果；G04僅提供使用資料的grant/版本契約。 |
| J9 | Retry an interrupted install without duplication; reject a concurrent workspace revision conflict; never activate a partial dependency lock. | FE LibraryJourneys.test.tsx「Journey 3」有503同key retry、replay、409、412；local Chromium有503/412操作。BE test_workspace_atomic_cas.py::test_crash_before_commit_rolls_back_every_write、test_crash_after_commit_before_response_replays_exact_result，以及 test_library_normalized_pg.py PG16 audit cases1–8有source。hosted spec目前有成功replay與stale publication412，不能代替真實install中斷/並發/partial-lock證據。 | 沿原PG/transaction故障注入harness驗證commit前中斷零寫入、commit後遺失response精確replay；真實同key只一個install，換payload409；兩個同ETag更新只一勝一412，reload/repreview後可恢復。missing dependency或partial lock不得activate，Library/Workspace/pin/receipt同一原子結果。 | F03＋F02／既有WP8 SQL repository、UoW、Workspace lifecycle owner；不是新建第二transaction layer。 |
| J10 | Measure normalized-table/index counts, retained bytes, growth, indexed search/ACL plans, concurrent tenants and cleanup at the declared hosted load; enforce quotas without pruning referenced versions or leaking private data through search projections. Verify migration/backfill and the deletion of the old global Library JSONB branch. | BE test_library_normalized_pg.py 有 migration/idempotence/drift、legacy JSONB backfill、tenant ACL/keyset SQL、test_pg16_selective_260k_search_uses_gin_for_count_and_page_and_preserves_substring_semantics、test_pg16_real_backup_restore_into_empty_db_verifies_pins_receipts_grants_cleanup_and_migrations；test_library_persistence.py有quota/retention/retired codec tests。G02盤點到_reindex_asset放大；本輪未驗證宣告hosted load下的完整counts/bytes/growth/ACL/cleanup結果。 | 由既有WP8 persistence/ops owner在宣告hosted workload量測所有normalized tables/indexes counts、retained bytes與daily growth，保存EXPLAIN/ACL/keyset、concurrent tenant isolation、quota/replay rejection、retention/cleanup與referenced-version保留結果；核對migration/backfill count/digest及舊global JSONB writer/branch caller歸零。G02只修並驗≤8 search rows/16KiB per operation，不能替代本列其餘負載/ACL/保留/復原驗收。 | F03收斂原WP8 persistence/ops與storage manifest證據；G02僅單次search-write budget子項；沿原Library PostgreSQL/migration owner，不新建load服務、索引副本或cleanup排程。 |

### 原 Program 13 領域對照

下表保留原驗收定義，source case 存在不代表 hosted 已接受；每列沿同一 program owner 回填，不新增平行任務。

| 原編號 | 原驗收領域 | 目前 source 狀態 | 剩餘驗收 | 負責範圍／前置 |
|---|---|---|---|---|
| AREA01 | SD closure | 原SD、四份freeze、Registry/schema bundle與各WP實作source均存在；本次未逐一重審SD§14所有interface決策，不標整體closed。 | 依原SD§14核對每個實際consumer的schema/import/operation/storage/error/concurrency決策與versioned fixtures；任何概念placeholder或未定共享接線owner都留pending。 | F03只彙整證據；既有WP0/WP2及各SD owner提供決策，F01/G01只承接Plugin版本相關殘項。 |
| AREA02 | Canonical entry points and retirement | 本次F06與BE cleanup有實際刪除差異與caller證據；仍有F04 retired-host spec/probe遷移、G01重複resolver、G03取消特例等待完成路徑。 | 逐operation交caller矩陣、唯一實作/writer、registration/dependency檢查、compatibility截止與刪除證據；核對原Workspace Alias A等歷史退場義務是否已在原owner關閉，未核對不得稱全退場。 | 原各WP退場owner；F04、G01、G03既有slice；F06只記source完成不重派。原Alias退休仍屬WP8 Backend Workspace lifecycle。 |
| AREA03 | Parallel integration | 原08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md與中央工作包已有責任/依賴；source存在不等於所有producer commits與shared-file wiring已交付。 | 以實際task/PR與producer artifacts核對08依賴，記錄同檔wiring作者及順序；F01/G01平行coding，正式activation按source-ready合流，不新增泛用integration dispatcher。 | 原program/WP integration owner；F01/G01/F02相容artifact，F03收證。 |
| AREA04 | Canonical contracts | FE Registry/generated types、Plugin catalog/loader、BE immutable Registry releases均存在；G01 approved_versions/status分歧及F01 source/graph pin未閉合是已確認殘項。 | 同一served pair的FE/BFF/OpenClaw Registry/schema/type checksum一致；已發布old recipes/pins可讀，unsupported version明確拒絕；新release不可覆寫歷史bytes。 | 既有WP2 FE/BE/OpenClaw contract owner；G01＋F01補相應殘項，F02消費，F03核對。 |
| AREA05 | Data and calculation | WidgetDataResolver、Data V2、Factor executor/provider source與tests存在；G03 direct/HTTP取消差異、G04資料頻率與歷史回放限制待閉合，不能由adapter存在宣稱provider啟用。 | 真實source/query/cache identity、timestamp/per-bar PIT、null/invalid與合法0、versioned Factor parity、cold CPU/queue/cancel與無關BFF latency逐項留證；只對宣稱可用資料組合驗收，未支援明示。 | 原WP1/WP4 Data/Factor owner；G03、G04補既有殘項，F03只在相關journey使用其證據。 |
| AREA06 | Vega-Lite | FE src/agora/widgets/adapters/VegaLiteChartAdapter.tsx、vegaLiteCompiler.ts、vegaLiteSecurity.ts及adapter tests存在；WP5與WP1/WP5 admission evidence為歷史local證據。 | same-pair hosted下驗代表composition/linked selections、真CSP/allowlist、resize/restore、error isolation、cleanup與原SD measured budgets；一般Vega不等Plugin，Factor例才依真實Factor資料。 | 既有WP5 FE renderer／OSS-A與CSP owner；F03 J5/相關program row收證，不新建renderer任務。 |
| AREA07 | Plugin Runtime | Host/status lease、candidateArtifact graph與lifecycle tests存在；正式catalog仍舊ABI1.0/1.1，candidate1.2未正式准入。 | 真實D1 proposal/review/CI/build-allowlist/Host/activation/revocation全鏈對上exact artifact；真資料、private access、互動、upgrade/rollback與資源回收逐項驗收。 | F01＋G01原WP7/WP2 owner；F02支援Library lifecycle，F03 J5–J7收hosted證據。 |
| AREA08 | Library experience | Library UI/client/repository與FE local journeys存在；完整Widget＋Workspace Template真實personal/private collection、share/recipient flow尚未同pair驗收。 | 依J1–J5完整走兩種asset的save/collection/search/reuse/share/publish/install/export/import與recipient binding；不可用Widget-only或fixture seed代替Template來源流程。 | 原WP8 FE/BE Library owner；F02沿API，F03承接J1–J5。 |
| AREA09 | Version lifecycle | FE local upgrade/rollback/revoke與BE lifecycle tests存在；舊pin/runtime status一致性仍需G01，歷史browser evidence明示hosted未驗。 | J6/J7逐次驗immutable pins、不silent upgrade、明確preview/apply/revision、rollback、deprecation/access withdrawal/revocation；保持獨立Factor Rule identity。 | F02＋F03；G01 resolver、F01新Plugin正式artifact只限制對應版本情境；原WP8/WP7 authority不變。 |
| AREA10 | Workspace lifecycle | WorkspaceGridEditor、LibraryInstallBindingDialog、BE test_workspace_atomic_cas.py與local template install/uninstall cases存在；至少兩strategy lenses＋Library template的同一路徑完整hosted證據未核對。 | 至少兩strategy lenses與一Library template使用同一proposal/preview/apply/revision；無未授權或未確認mutation，CAS/retry/readback與不相關widgets保留按J9核對。 | 原Backend Workspace lifecycle／WP8 FE wiring owner；F02、F03 J1/J6/J9，不新建第二accept入口。 |
| AREA11 | Product boundaries | WidgetDataResolver走BFF、Library client及hosted spec的management-call負向檢查存在；PluginHost private denied tests存在。尚未逐assertion確認所有UI/errors/recipes對內部identity與完整權限面。 | ordinary refresh/Library metadata不走OpenClaw/MCP；J3/J8驗無source escalation、copy/import不能授予research/broker/order/capital，UI/errors/plugin/shared recipes不洩漏內部identities。 | 原WP6 Agora Servant與Persona/OpenClaw邊界owner，加WP8 access owner；F03收跨能力證據。 |
| AREA12 | Resource operation | PG normalized/search/backup tests、storage manifest、Factor executor caps及FE production bundle/Plugin graph checks存在；本次build通過只證明可構建，不證明所有route/renderer或hosted load預算。 | 完整J10 SQL/index/concurrency/migration/retention/cleanup；G02單次search-write預算；G03 cold CPU/queue/cancel；同宣告workload的每route/renderer實際載入成本。各owner保留writer caps、daily growth與cleanup證據，不能用單一800KiB management entry代替全Agora budget。 | F03彙整原WP8 storage/ops、WP4 Factor、WP5/WP7 FE build/OSS owners；G02/G03只補其子項，不替代完整resource驗收。 |
| AREA13 | Delivery truth | source/evidence/部署workflows存在；本工作包與F06為source交付，並沒有產生新hosted accepted證據。既有browser-verdict evidence explicitly hosted run=0。 | 逐row記compatible exact source/artifact/deployment identities、profile、Registry/data版本與hostedverdict；分開documentation/source/merged/deployed/accepted。依原流程提供read-only probe，只有無法有probe者才用原Human/Ops fallback；mutatingjourney證據仍受原owner/rule約束。 | 既有program hosted acceptance與RC1 delivery owner；F03輸出原矩陣，F04只遷移驗收義務，L12保留部署責任。 |

<a id="f04"></a>

## F04｜遷移仍必要的舊 hosted 驗收義務到現有入口，修正仍被呼叫的 retired-host guard

**建議優先序：P1。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- RC1 WP1.6 step 4b / 4c / 4d / 4e formal delivery owner
- SRCM-P1-MGMT-UI-20260824
- PPL-ALLOC-009
- AG-UIPOL-011
- AG-DYNUI-FULL-006

### 修改與核對檔案

- `.github/workflows/agora-hosted-acceptance.yml (本次刪除)`
- `.github/workflows/srcm-p1-mgmt-ui-hosted-acceptance.yml (本次刪除)`
- `.github/workflows/ppl-alloc-009-hosted-acceptance.yml (本次刪除)`
- `e2e/agora-winner-branch-hosted.spec.ts`
- `e2e/agora-narrow-responsive-hosted.spec.ts`
- `e2e/30-management-data-source-control.spec.ts`
- `e2e/ppl-alloc-009-cross-repo-hosted.spec.ts`
- `scripts/probe-persona-governed-proposal-live.mjs`
- `.github/workflows/pantheon-integration-gate.yml (由既有 RC1 owner 控制)`
- `.github/workflows/pfg-agora-journey-e2e-hosted-acceptance.yml`
- `.github/workflows/pfg-mgmt-journey-e2e-hosted-acceptance.yml`
- `e2e/helpers/auth.ts`
- `docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md`

### 缺口與影響

3 個舊 manual wrappers 預設且強制只允許退休的 35.201.204.12 sslip hosts，形成不合現行 AGENTS 的額外入口，已在本次 local patch 刪除。但其唯一驗收演算法仍有價值並全部保留；不能把刪 wrapper 說成義務完成。另 PPL spec 自身含退休 hostname 與舊登入假設；proposal probe 仍被 canonical integration gate 呼叫且 guard 仍指舊 host，二者是待修的活路徑，不能當 dead code 刪除。

### 已完成與仍缺內容

3 RETIRED DISPATCH WRAPPERS REMOVED_LOCALLY / UNIQUE ACCEPTANCE OBLIGATIONS OPEN。canonical integration/deploy/watchdog/PFG workflow 均未修改。

### 保留的正式流程

原 RC1 post-deploy gate 與現有 PFG hosted workflows → 既有 Playwright spec + auth helpers → current app.dev.mvl-cap.tw / api.dev.mvl-cap.tw → same-pair evidence。唯一 deploy 仍是 pantheon-dev-fe-deploy.yml / deploy-dev-vm.sh；不新增 dispatch 或 runner。

### 執行步驟

1. 在 RC1 owner 的既有 continuation 中逐項標記舊 wrapper 對應：Agora product journey / persona interaction 已由目前 gate 覆蓋；winner-branch、narrow-responsive、SRCM unmocked hosted、PPL cross-repo 保留為待承接 obligations，不因 wrapper 刪除而清單消失。
2. 對可直接以目前 host 執行的 winner/narrow/SRCM 使用現有 npx Playwright runner 與 e2e/helpers/auth.ts；綁定現有 post-deploy job 的 exact FE/BFF、current host、tenant、短效 session 與 audit output。不能新增第四個 hosted workflow。
3. 先區分 profile：narrow spec deploymentGate 明確要求 VITE_BFF_REAL_WRITES=false；目前 operator-live build 不可硬說通過 read-only profile。由產品/RC1 owner 明確選擇原 read-only 測試 profile，或在同一 spec 建立經核准的 profile assertion；不得直接刪掉寫入 gate。
4. 遷移 PPL spec 的 DEV_FE_HOST/DEV_BFF_HOST、deploymentGate、network capture/filter 與登入流程到現有 current-host/auth harness；quarter/run key 必須是顯式本次輸入，不能沿用 2026-Q3 與過期 run 固定值。未完成遷移前，不能以只換 env 宣稱可用。
5. 修 scripts/probe-persona-governed-proposal-live.mjs 的 DEV_BFF_HOST/host validation 與現有 current-host政策一致。它仍由 integration gate 兩處呼叫，應修復並保留，不刪除，不將 PANTHEON_PINT_ALLOW_NONSTANDARD_DEV_HOST 變成正常流程。
6. 保留 integration/branch-ci 的 PANTHEON_OLD_BFF_URL 直到 RC1 owner 檢查完 negative-target sentinel 用法；字面出現 retired host 不代表會主動請求，不能整批替換或刪除。
7. 補現有 source-contract/target-boundary 及 profile tests，讓 retired host 拒絕、current host 接受、exact pair mismatch 停止；由 RC1 原有 gate 執行後接回同一 evidence index。

### 真正的前置條件

- **id**：RC1 WP1.6 step 4b / 4c / 4d / 4e；**reason**：現有 owner 正在收斂正式 gate、candidate dispatch、watchdog；本次不搶改其 orchestration，承接 unique acceptance obligations 必須在原 continuation 中做。；**blocking**：workflow integration / hosted execution
- **id**：PPL-ALLOC-009 / Persona owner；**reason**：跨 persona allocation 寫入的合法 session、quarter 與 fixture 由既有業務 owner 確認；只修入口不可假定業務狀態有效。；**blocking**：PPL hosted positive proof

### 驗收條件

1. GitHub 可手動執行的退休 host-only wrappers 不再存在；仍只保留現行 canonical deploy/gate/PFG 流程。本清理 patch 未改其檔案。
2. 保留下來的所有 unique specs 有明確 owner、目前 host/profile 與現有 runner 命令；演算法、負向檢查、pair pin、audit output 不遺失。
3. PPL 在 migration 前保持 blocked，不對退休主機發 probe；migration 後 current host 正常驗收，retired/arbitrary host 被拒絕；network evidence 只捕獲本次允許的 current BFF。
4. proposal probe 在不設 nonstandard override 時可通過 current-host target validation；不允許任意 host，既有 same-pair/auth/negative checks 不降級。
5. profile 不符、缺 credential、exact SHA 不符、測試 skipped 都不能作 accepted；既有 negative old-host sentinel 不被誤刪。

### 遷移與刪除條件

- **candidate**：3 個舊 host-only workflow_dispatch wrappers；**condition**：本次已刪；對應 unique specs、歷史 evidence 原樣保留，後續 migration 義務在此項承接。
- **candidate**：仍有 caller 的 proposal probe / PPL unique algorithm；**condition**：目前不能刪。先修 current-host/auth 契約；若未來由既有 canonical spec 完全取代，須逐 assertion 對照且呼叫者移除後再刪。
- **candidate**：canonical integration/deploy/watchdog 的舊 dispatch 結構；**condition**：留給既有 RC1 step4 owner，非本次 cleanup scope。

### 資源與寫入上限

- **cadence**：沿用 manual/post-deploy；不新增 cron、runner service 或部署入口。
- **caps**：原三 wrappers 的 job timeout 30 分鐘、artifact retention 90 天為歷史值；接回現行 gate 時依該 gate 既有 cap，不能自動擴大。
- **cleanup**：runner output 使用本次 run key；原業務 finally cleanup保留，無 token/password入證據。

### 固定版本來源

- **file**：.github/workflows/agora-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/agora-hosted-acceptance.yml
- **file**：.github/workflows/srcm-p1-mgmt-ui-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/srcm-p1-mgmt-ui-hosted-acceptance.yml
- **file**：.github/workflows/ppl-alloc-009-hosted-acceptance.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/ppl-alloc-009-hosted-acceptance.yml
- **file**：.github/workflows/pantheon-integration-gate.yml；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/.github/workflows/pantheon-integration-gate.yml
- **file**：e2e/ppl-alloc-009-cross-repo-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/ppl-alloc-009-cross-repo-hosted.spec.ts
- **file**：scripts/probe-persona-governed-proposal-live.mjs；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/scripts/probe-persona-governed-proposal-live.mjs
- **file**：e2e/agora-narrow-responsive-hosted.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/agora-narrow-responsive-hosted.spec.ts
- **file**：e2e/30-management-data-source-control.spec.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/e2e/30-management-data-source-control.spec.ts

### 範圍界線

- 不探測退休 host。
- 不新建 wrapper/runner/dispatch；不改 RC1 canonical deployment/watchdog 設計。
- 不把廢 wrapper 的刪除當成 unique hosted acceptance 已通過。

<a id="f05"></a>

## F05｜修正 Strategy Performance healthClass 將 unavailable / unhealthy 顯示為綠色的誤判

**建議優先序：P2。** Repository：`ajoe734/execute-plans`。文件狀態：`REMAINING_WORK_SPECIFICATION`。

### 既有任務與負責範圍

- FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127

### 修改與核對檔案

- `src/agora/pages/strategy-performance/StrategyPerformancePage.tsx::healthClass`
- `src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx`
- `src/agora/i18n.ts / 既有 performance status labels（只在既有鍵不足時）`

### 缺口與影響

healthClass 先用 includes("healthy") / includes("available") 判綠色；unhealthy 包含 healthy，unavailable 包含 available，故錯誤狀態先被綠色分支吃掉。這是活頁面 bug，不是 dead code；本次只任務化，不混入清理刪碼。

### 已完成與仍缺內容

CONFIRMED_SOURCE_DEFECT / NOT_CHANGED_IN_CLEANUP。

### 保留的正式流程

原 BFF performance source-health status → 既有 status label + 明確 enum/對照表 → 同一 StrategyPerformancePage badge。

### 執行步驟

1. 列出現有 SourceHealthRow / BFF contract 可用 statuses 與缺值處理；統一 trim/case 後做 exact mapping，不能依子字串的先後順序猜健康。
2. healthy/available/declared 使用既定正向色；unhealthy/unavailable/error/missing 使用明確異常色；degraded/stale/partial 等依既有狀態語意；unknown 保持中性並呈現原狀態。
3. 以現有頁面測試渲染真實 source-health rows，驗證可見 label 與樣式，包含 unhealthy/unavailable 和大小寫/未知值；不要只寫一個複製 implementation 的 helper table 測試。

### 真正的前置條件

無額外前置。

### 驗收條件

1. unavailable 與 unhealthy 的頁面 badge 不再是正向綠色；healthy 與 available 仍正常。
2. 未知 status 不顯示為健康；大小寫/空白只依既定 normalize 契約處理，無空值 exception。
3. 中英文 label與既有狀態語意一致；不改 PnL、source-health API payload 或 backend health 判定。

### 遷移與刪除條件

- **candidate**：includes("healthy") / includes("available") 的 substring health 分類；**condition**：由同一函式中的 exact mapping 取代；不另建平行 badge 元件。

### 資源與寫入上限

- **resource_writes**：none
- **cadence**：none
- **cleanup**：none

### 固定版本來源

- **file**：src/agora/pages/strategy-performance/StrategyPerformancePage.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/pages/strategy-performance/StrategyPerformancePage.tsx
- **file**：src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/pages/strategy-performance/StrategyPerformancePage.test.tsx
- **file**：docs/deployment/evidence/FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/FE-AGORA-TRADING-ROOM-PERFORMANCE-ALIGN-20261127/evidence.json

### 範圍界線

- 不重新計算績效、不改 provider 或健康分數。
- 不把 UI bug修復混入本次純清理 patch。

<a id="f06"></a>

## F06｜交付本次已完成的 dead-code 清理 patch，維持單一現行入口並保留可證明的歷史/計畫消費者

**建議優先序：P1。** Repository：`ajoe734/execute-plans`。文件狀態：`SOURCE_COMPLETE_PENDING_REVIEW_MERGE`。

### 既有任務與負責範圍

- ACG-FE-LEGACY-DRAIN-20260828
- PFG-FE-CONSOLIDATE-20260820
- 本次 local patch FE-DEAD-CODE-CLEANUP-20261215（source 已完成，不是新 canonical active task）

### 修改與核對檔案

- `完整 40 source modules、3 workflows 與 15 direct dependency 清單見 docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md`
- `package.json`
- `package-lock.json`
- `.env.example`
- `README.md`
- `docs/management/data-source-control-center.md`
- `src/test/persona-hosted-proof-env.test.ts`
- `src/test/srcm-p1-mgmt-ui-hosted-source-contract.test.ts`

### 缺口與影響

未被 app/test/script/config 呼叫的舊 UI、單例 state machine、舊 barrel 與 scaffolds 持續構成假入口；retired host-only dispatch wrappers 與 current canonical route並存。單純在報告列出而不刪除無法降低後續誤用。

### 已完成與仍缺內容

CLOSED_SOURCE_PENDING_DELIVERY（不是新開發待辦）。本次在最新 FE dev ec0eef45 建立隔離分支，已刪 40 source modules + 3 workflows，移除 15 direct dependencies / 38 lock nodes；0 新 lock node、0 surviving version changes。local patch 未 commit，等待原 publication owner review/merge。

### 保留的正式流程

App/managementRouteManifest/current Agora routes → active pages → LiveStatusBanner / entity-specific lib/stateMachines / current Cockpit read-model components；唯一 current deploy/gate 保留。已發布 Plugin releases、candidate proof、6 strict-live Vite aliases 與有歷史 URL 相容作用的 redirect保留。

### 執行步驟

1. 已完成：以 TypeScript compiler AST 盤點 1096 tracked JS/TS modules、517 app reachable modules；跨 static import/export、literal dynamic import、require、import type、aliases、workflow/script/config/docs 查呼叫，再刪 30 zero-inbound modules 與 10 僅被它們消費的 cascade modules。
2. 已完成：刪除 3 retired-host workflow wrappers，保留全部 acceptance spec與其演算法；將只測 wrapper 存在的 assertions 移除，原 spec/auth/pair/error assertions 保留。
3. 已完成：修正 README/env 的舊 Banner 名稱與 SRCM 文件入口；移除 15 exclusive dependencies。
4. 已完成：production strict-live build、typecheck、emitted graph parity、11 files / 152 focused jsdom tests；原標準 Vitest globalSetup 缺 Chromium prerequisite 的限制記入 evidence。
5. 本次清理以正常 dev PR 交付，保留 source pair 與下述本地測試證據；review、merge、deploy 與 hosted accepted 依各自正式 gate 判定。canonical gate 若發現新 head 衝突，只重驗真正受影響部分。

### 真正的前置條件

- **id**：既有 FE dev review / integration gate；**reason**：本次交付為 local code patch，仍須正常 review/merge；未發布不能稱 production 已清乾淨。；**blocking**：merged/deployed status

### 驗收條件

1. 刪除 modules 無剩餘 import/export/config/dynamic/public API consumer；原 active route、Cockpit read-model、Evolution real runs、LiveStatusBanner與 entity state machines既有測試通過。
2. package-lock僅刪無消費依賴節點，無附帶版本升級；typecheck和production build通過。
3. canonical integration/deploy/watchdog/PFG workflows、全部 e2e algorithms、reviewed Plugin1.0/1.1、candidate1.2與6 aliases未修改。
4. git diff --check 通過；PR列明 local verified 與未執行 hosted/browser/full-suite的邊界。

### 遷移與刪除條件

- **candidate**：40 confirmed unused source modules / 3 retired workflow wrappers / 15 exclusive direct dependencies；**condition**：本次 local patch 已刪，具完整 before SHA/ref graph 與 test evidence；等待 review/merge。
- **candidate**：candidate 1.2、6 Vite strict-live alias stubs、historical Plugin1.0/1.1、compatibility redirects、still-called proposal probe/PPL spec；**condition**：存在具體消費者或待完成驗收義務，保留；不能套用 orphan filename heuristic。

### 資源與寫入上限

- **runtime_change**：無新增 requests/pollers/jobs/writers；僅降低未使用 source與direct依賴。
- **cleanup**：無資料遷移；保留歷史 evidence。

### 固定版本來源

- **file**：src/platform/PlatformShell.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/platform/PlatformShell.tsx
- **file**：src/components/layout/LiveStatusBanner.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/components/layout/LiveStatusBanner.tsx
- **file**：src/management/navigation/managementRouteManifest.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/management/navigation/managementRouteManifest.ts
- **file**：src/routes/agora.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/routes/agora.tsx
- **file**：vite.config.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/vite.config.ts
- **file**：src/lib/stateMachines/index.ts；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/lib/stateMachines/index.ts
- **file**：src/management/pages/EvolutionDetail.tsx；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/management/pages/EvolutionDetail.tsx
- **file**：docs/deployment/evidence/ACG-FE-LEGACY-DRAIN-20260828/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/ACG-FE-LEGACY-DRAIN-20260828/evidence.json
- **file**：docs/deployment/evidence/PFG-FE-CONSOLIDATE-20260820/evidence.json；**url**：https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/docs/deployment/evidence/PFG-FE-CONSOLIDATE-20260820/evidence.json

### 範圍界線

- 不順手實作新功能；不宣稱已合併或部署。
- 不整批刪除 v3/v4、mock/test scaffolding、歷史 release；保留有具體 active/config/acceptance 消費者者。
