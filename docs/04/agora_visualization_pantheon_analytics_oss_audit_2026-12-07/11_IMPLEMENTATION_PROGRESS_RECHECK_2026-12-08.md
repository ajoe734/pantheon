# Agora v2.3 開發進度與方向複驗 — 2026-12-08 晚間

## 1. 結論與判定範圍

**目前沒有全部按照 v2.3 規劃完成。模組開發有實質進展，但跨層契約、交易一致性、權限、Workspace 接線與正式驗收仍有阻斷缺口。多個元件的現有測試全綠，實際組裝後卻走不到該元件，或繞過它應遵守的權威。**

本輪不是重述上一輪問題：重新固定最新來源，檢查新增 PR，執行真實模組／HTTP／Postgres 測試，比對實際 hosted 身分與 CI。Alias A、Library 全域 JSONB writer、Agora Recharts、Factor 部分對齊／除零問題已有修正，不再列為未修；新發現包括修改同版本 Registry bytes、Factor cache 跳過撤權重驗，以及 Workspace 與 canonical validator 判定相反。

檢查範圍是本設計包的 **Agora Dynamic Visualization / Factor / Plugin / Widget & Workspace Template Library**，不是整個 Pantheon／Persona 專案的完成率。下表是實作符合度，不是 live TaskStore 狀態。沒有讀寫 hosted TaskStore、改派 worker、部署、修改產品程式或寫入正式資料庫。本文件與可重現證據追加至原有 [Pantheon #8612][be-audit-pr]、[execute-plans #1206][fe-audit-pr]。

### 固定來源與新鮮度

| 證據層 | 精確身分／時間 | 可以支持的結論 |
|---|---|---|
| 實際測試 BE | `3c188663bc0b45a84a9c0f8ac6b69662e07a74ce` | 下述 BE 模組／HTTP／Postgres 結果 |
| 實際測試 FE | `1f228445b71639d45729e6420c54a040d8726f6b` | 下述 FE 元件、client、build 與新增 probes |
| 開始讀取 | 2026-12-08 21:23:05 Asia/Taipei（13:23:05 UTC） | 本輪來源快照起點 |
| BE 更新複核 | 21:37:51 讀到 `b864513c185a599a4561b424e6699aa509060f92` | 相對測試 pin 只有 `docs/operations/problem-register.md` 變更；列出的 Agora／Factor／contracts／factory／CSP／probe 路徑沒有差異。不是在新 HEAD 重跑所有測試 |
| FE 更新複核 | 同時仍為 `1f228445…` | 本輪 FE 測試仍對應已觀察到的 dev head |
| Hosted／CI 最後複核 | 見 [獨立最終 readback][hosted-final]，每項有採樣時間 | 只證明採樣當時的 served 身分與 workflow 狀態，不能外推後續變動 |

原始 [GitHub 快照][github-snapshot]、[來源差異][source-delta]、[前輪報告](./10_IMPLEMENTATION_VERIFICATION_2026-12-08.md) 分別保存。前輪證據不覆寫，也不計入本輪案例數。

## 2. 各工作包現在到哪裡

| 原規劃 | 已驗證的進展 | 仍缺的完成條件 | 本輪判定 |
|---|---|---|---|
| **WP-0：契約／權責／入口盤點** | v2.3 已有修正方向、五份 freeze、同一 owner 與退場要求 | 更新為實際 43-entry Registry／provider 覆蓋表；核對 live TaskStore 的 producer、接線責任及 `depends_on`，不可將規劃表當 queue 收據 | 文件方向已具體；執行圖未取得 live 證據 |
| **WP-1：統一資料路徑** | 舊 `getWidgetData` 已收斂；普通 owner 的認證／tenant/user 隔離控制通過 | 同一 endpoint 的 Data V2 尚未實作；FE 丟失所選 source；cutoff／filter／limit／ranking projection 錯誤 | 入口有收斂，資料契約與真實性未完成 |
| **WP-2：Schema／Registry** | BE／FE 當前 bytes 對得上；已有 bundle 1.15 檔案 | 修改已發布 v2 bytes；新 ChartSpec 2.1／WidgetSpec 2.2／Data V2／Plugin schema 未完整發布；FE generator 仍檢查 1.13 | **偏離不可變發布與單一 bundle 規劃** |
| **WP-3：Proposal／Template** | 同一 factory 的三個 lenses 與 installed-template seam 已有；service 現已轉傳 lens/template/bindings；14 個 skill 案例通過 | 真 Library recipient／dependency pins／preview／accept 全鏈與新 schema 尚未驗收；不可用舊「service 未轉傳」敘述當現況 | 來源方向正確，端到端仍依賴下游修復 |
| **WP-4：Factor Series** | 保留同一 evaluator；timestamp join、nullable／除零、缺 availability 拒絕、cost/rate guards 有修正 | 每個 output bar 的 PIT、撤權後 cache、語意版本／validity reasons、bounded process execution、真 provider 接線 | 部分修正；**尚不可宣告正式啟用完成** |
| **WP-5：Vega／渲染收斂** | [FE #1207][vega-pr] 有真 compiler/interpreter adapter、lazy chunks；Agora Recharts 路徑已刪 | 真 Workspace 用舊 validator 擋掉合法 Vega；新 schema／互動映射、實際 CSP/browser／視覺與資料 parity | adapter 已實作；使用者入口未完整接通 |
| **WP-6：OpenClaw／Servant 邊界** | 15 個 boundary 案例通過；普通 data／Library 路徑不需要新增 OpenClaw 呼叫 | 部分 Servant response／錯誤文案仍出現內部 OpenClaw 欄位或名稱；各真資料旅程仍要整合驗證 | 呼叫邊界有證據；產品詞彙與全鏈未結案 |
| **WP-7：Plugin Runtime／D1** | [FE #1208][plugin-pr] 已接入既有 host／Workspace；收到 revoked feed 時能阻擋；現有 manifest check 通過 | canonical admission、完整 artifact graph 身分、持久 release/review/status authority、120 秒 freshness、ABI／interaction 接線 | **host 存在，完整 D1 治理鏈不存在** |
| **WP-8：Library** | [BE #8606][library-pr] 已有正規化表／migration ledger／receipt 表；[FE #1209][library-ui-pr] 有 Library UI/client；Alias A 已刪 | 同 instance 交易隔離、immutable replay、mutation/receipt 原子性、獨立 repository/UoW、entitlement provider、dependency lock、真安裝旅程、容量／復原證據 | UI 與儲存遷移有進展；**交易與正式啟用仍阻斷** |
| **Program hosted acceptance** | [BE #8622][acceptance-pr] 合併了可執行 probe 及其測試 | evidence 仍 `pending`；沒有 exact served pair 的完整 13 項／journey 證據 | probe 已 merged；program 未 accepted |

這些模組 PR 已合併的事實見 [快照][github-snapshot]。`merged`、`deployed`、`accepted` 需分開報告；不能從 UI 存在、PR merged 或一組 stub 測試通過推導整個工作包已完成。

## 3. 本輪實際執行與統計

| 測試群 | 原有案例 | 新增／重跑規格 probes | PASS | FAIL | 合計 |
|---|---:|---:|---:|---:|---:|
| Library／Workspace BE | 161 | 14 | 167 | 8 | 175 |
| Data／Factor／Registry BE | 177 | 37 | 199 | 15 | 214 |
| FE renderer／Workspace／Library／plugin／client | 336 | 22 | 346 | 12 | 358 |
| Proposal skill／正常資料呼叫邊界 | 29 | 0 | 29 | 0 | 29 |
| **產品範圍合計** | **703** | **73** | **741** | **35** | **776** |

**703 個原有案例全部通過；73 個補充規格案例為 38 PASS／35 FAIL。** 35 是失敗案例／斷言數，不能解讀為 35 個獨立 bug。失敗包含缺少的新契約、既有缺陷重現及 cache 新行為，沒有混稱全部都是 regression。最終選取的 runs 無 error／skip；前置環境失敗、舊 Factor fixture 的 8 個 deselected 案例與早期單-case重跑不累計。

另有 **29 個 hosted acceptance「證據驗證器」單元測試通過**，不併入 776，因為它們驗的是 validator，不是 29 個真 hosted 旅程。[Root JUnit 與 CLI 證據][root-evidence]

額外通過：FE `typecheck:app`、`typecheck:agora`、production build、現有 bundle budget、現有 plugin manifest check；跨 repo checker 回報 52 schemas／99 routes／78 hashes／2 Registry releases 一致。這個 checker 仍讀 `bundle_index.v1_13`，所以綠燈只證明其現行檢查範圍。[FE 完整證據][fe-evidence]

### 測試方法與限制

- Library 使用真 Postgres 16.2、psycopg 3.3.9、`fsync=on`，兩個全新私有 loopback clusters；結束均已 shutdown。HTTP 與獨立 SQL observer 對照。沒有用 hosted DB，也沒有宣稱做完 64 GiB／26 萬筆搜尋壓測。
- 普通資料 probes 使用真 HTTP route、原認證／scope policy 與真 domain owner；使用 repository 的測試 token 模式。Factor 在尚未接上的 provider port 注入帶 availability 的合成資料，不當成授權資料集／真 calendar 證據。
- FE 使用實際 validator、client、PluginHost／store、Vega compiler/interpreter；原 Vitest global setup 因缺 Chromium binaries 停止，計入的 runs 使用保留 plugins／aliases／jsdom／setupFiles 的隔離 config，僅去除 browser-download globalSetup。本輪沒有重跑完整 browser／OAuth。
- 本輪檢查相關選取測試與新增 probes，沒有宣稱整個 monorepo 全測或每個 Widget 的授權 hosted journey 都跑過。
- deliberately failing probes 以證據歸檔；BE 的 `test_*.py` 改以 `.py.txt` 保存原 bytes，避免不小心被全 repo CI test inventory 自動收集。還原方式與 hash 在各 archive manifest，不修改 CI 來掩蓋失敗。

## 4. 最優先：Library 交易與儲存尚未符合修正規劃

### 4.1 已不是舊的「全 Library 一格 JSONB」，但仍依賴共用可變記憶體

正規化表、版本 migration ledger、advisory lock、`library-v1.retired` 與 64 GiB admission cap 是實際進展；不能再寫「Library 還在同一格 JSONB 全包重寫」。然而 `library_service.py` 仍拿整個 `TradingRoomService.store`，`library_pg.py` 把 tenant tables／versions／receipts 載回 `_lib_*` dictionaries，搜尋仍 Python 全量 filter/sort 後才分頁。這沒有完成 freeze 要求的獨立 repository、SQL predicate/cursor 與窄 Workspace Revision port。[Library findings][library-findings]

真 PostgreSQL／HTTP 重現兩個資料完整性問題：

1. 同一 service/store instance 的交錯呼叫中，**POST 回 201，獨立 SQL 查不到該 `library_assets`，後續 GET 回 404**。
2. 一個 HTTP reader 讀到 `uncommitted` 的暫存修改，但 SQL 仍是 `original`，writer 最後 rollback。另 instance CAS 的「一個成功、一個 412」與順序持久化 controls 都通過，將問題定位在共用 instance working state／transaction wrapper。

主要位置是 `store.py:1062–1139`、`library_store.py:258–275` 的 whole-instance load/persist／`_inside_persisted_call` 狀態，不能以「表已正規化」推論交易隔離已完成。[HTTP／SQL observations][library-isolation]

### 4.2 Idempotency 仍未重播原本不可變的結果

兩個 memory／Postgres 組合都失敗：Workspace 初次結果 v2，其他寫入推進 v3，重試第一個 key 回 **body v3／ETag v2**；大於 4 KiB 的 Library create 後再編輯，同 key 回到後來的 body／舊 ETag。`library_store.py:325–355` 將大 response 留為 stub，`library_service.py:1494–1516` 等 replay 路徑改讀 live object。immutable payload 表雖存在，尚未被這條 writer 正確使用。[Replay observations][library-replay]

另一個 fault injection 在實際 mutation 已提交、receipt 尚未寫入時拋錯：同 key retry 又建立第二個 proposal。`service.py:319–370` 的 mutation 與 receipt 是不同交易。這是例外注入，不是整個 process kill；已足以證明目前沒有 freeze 所要求的原子性。[Receipt observations][library-receipt]

**收尾條件：** 沿既有 Library migration／Workspace lifecycle owner 做 request-scoped repository/UoW；查詢留在 SQL；Workspace mutation、receipt、immutable result 在同一選定交易／復原協定；移除被取代的 shared mutable state 與 replay 回讀 live object 路徑。再證明並行、retry、failure recovery、migration/catalog readback、restore 及目標容量。不要新增第二個 Library service、第二個 Workspace writer 或永久雙寫。

## 5. Schema／Registry：當前兩端一致，仍破壞已發布身分

同樣叫 `widget_registry.v2`，舊 42 entries 與新 43 entries 的實際 bytes 不同：

| 發布名稱 | entries | exact-byte checksum |
|---|---:|---|
| 前輪已發布 v2 | 42 | `sha256:b0fc1962165f85580ad9115f9177dc1c524e1e3436674ac48f3d12f9d2b06225` |
| 本輪同名 v2 | 43 | `sha256:a58865fa5718983e180de851840f375cb5ea91c3a9418807964157155b3ccd28` |

Factor entry 是直接加進同一 v2，而非發行不可變 successor。用同一個 canonical fixture，只替換 pin：新 checksum valid，舊 checksum 回 **`REGISTRY_CHECKSUM_MISMATCH`**。這是舊合法 pin 的重驗失敗；沒有宣稱已找到 hosted 使用者資產遭破壞。[Bytes 對照][registry-bytes]、[實際 validator 結果][registry-revalidation]

`bundle_index.v1_15.json` 已存在，所以「根本沒有 1.15」已過時。但它只納入部分既有 v3_1 與 Library schema；Library 放 v3_1 的 task brief 與 freeze 的 v16 尚未正式調和。更重要的是新 ChartSpec 2.1／WidgetSpec 2.2、Data V2、evaluator version、Plugin artifact/status 契約仍未成套發布；FE `contract-drift-check.mjs` 仍預設 1.13，且保留 `widgetV31SchemaRels` 額外清單。[Schema Freeze](./SD_FREEZE_SCHEMA_REGISTRY.md)、[BE bundle source][bundle-source]、[FE checker][fe-checker]

**收尾條件：** 由現有 WP-2 唯一 release owner 保留／還原原 v2 bytes，發行正式 successor，完成目標 schema、manifest、FE generation／types／snapshot 同一批交付，刪掉額外硬編 schema source list。受影響 saved Widget／Library pins 必須有明確兼容／遷移證據。現在的 BE/FE 同步不能替代不可變發布。

## 6. Data／Factor：資料身分、歷史正確性與啟用條件

### 6.1 普通資料路徑仍不按所選 source/query 工作

目前 `POST /bff/agora/trading-data/query` 仍要求 legacy `tenant_id/user_id/widget_type/cutoff/params`。兩個合法 Data V2 請求都 HTTP 422，`request_version/data_source_id/query/Registry pins` 被 extra-forbidden；這是新契約尚未實作，不是原本可用 V2 的 regression。[Data README][data-readme]

FE 的真 resolver＋真 HTTP client 將 `candidate_ranking_table` 的兩個允許來源 `agora.candidate.members`、`agora.candidate.score_components` 送成完全相同 body。來源只留在 local validation，BE 看不到選擇。Registry missing entry 未 fail closed；Factor query semantics pin 和未知欄位遭靜默刪除。應擴充同一 endpoint／resolver，不能新增第二套查詢 API。[FE probes][fe-evidence]

普通 owner 的 scope controls 通過，但歷史語意失敗：要求 **2026-12-02 cutoff，卻拿到 12-08 pool／evidence，回 `ok`，lineage 還寫 12-02**。另有 `limit:1` 回兩筆、忽略 filter、ranking 缺實際 owner 擁有的必要 score/rank 欄位。這些 adapter 自前輪相同 bytes，重跑再次失敗。不能把資料送到 renderer 就視為「真資料已接通」。[HTTP observations][data-http]

### 6.2 Factor 有修正，但 PIT 仍可提前顯示資訊

timestamp join 的缺中間 bar 現為 `[11,null,33,44]`；歧義不同長度拒絕，`None` 不再 crash，除零／1e-15 回 null，合法零保留，缺 `available_at` 拒絕，cold cost/rate controls 通過。[Factor current probes][factor-observations]

剩餘 PIT 錯誤在 `factor_series.py:220–250`：檢查 availability 不晚於最終 cutoff／下一根 timestamp，卻沒有按每個 output bar 的 decision time 判斷。bar 1 的值到 bar 2 才 available，HTTP 仍把值畫在 bar 1。另加 lag metadata 的 probe 證明尚無 governed lag boundary，但該 metadata layout 不是已實作的 typed contract，不能誤稱舊 wire 保證被破壞。[Data／Factor 分析][data-readme]

### 6.3 新 cache 會跳過已撤銷權限的重新判定

同一 principal 首次獲授權讀取 → 撤權 → 15 秒 TTL 內重試同 key，仍 `ok`，entitlement callback 沒再被呼叫；推進時間過 TTL 後才回 `DATASET_NOT_ENTITLED`。初始未授權拒絕 control 通過，定位在 `factor_series.py:155–173` cache early return。[Factor observations][factor-observations]

**這是 provider 正式啟用前的 P0，不是聲稱 hosted 已發生資料外洩。** production `app_factory.py:1654–1681` 尚未供應 Factor rule/dataset/entitlement callbacks；測試是透過既有 hook 注入合成 provider。需先按當前授權重新判斷，再取具有完整 immutable data/evaluator/policy 身分的 cache。

### 6.4 數值／資源契約尚未補齊

- 常數序列的 `ts_corr`／`ts_rsquare` 仍產生 `[null,0,0,0]`，將 undefined 顯示為假零。
- leading null 一律當 warmup：純 arithmetic invalid 被報 warmup=4；`pct_change [0,1,2,4]` 雖值正確，warmup=2 而非 1。結果沒有逐點 validity reason。
- 同一 AST 的 scalar 與 chart 透過 context flag 給不同語意，request/result/cache 尚無 `evaluator_semantics_version`。沒有另造 evaluator 是正確方向，但語意仍須明確版本化。
- weighted rolling cost、30 requests/minute/principal、256-entry／15 秒 cache 是改善；仍無 bounded process execution、aggregate tenant fairness、queue/provider deadline、執行中 cancel/terminate、記憶體/input-byte budget 及 worst-cold BFF concurrency 證據。本輪沒有測得 hosted CPU DoS，不把 source risk 寫成已發生事故。

**收尾條件：** 接回既有 `P0-FACTOR-HARDENING` 的 numeric、execution、provider 三個切片，保留唯一 AST/evaluator，完成 versioned semantics／PIT／授權 cache／資源邊界後，才把真 governed provider 接到正式 factory。禁止在 FE 補零、另一 evaluator、另一計算服務或 mock fallback 掩蓋錯誤。[Factor findings][data-readme]

### 本輪覆蓋盤點不等於可用率

最新 Registry 是 **43 entries**，TradingData 有 8 adapters，5 個 widget_type 名稱能對到 Registry，其中 4 個有 default store wiring，Factor 只有 injection hooks。其餘 38 entries 在這條 dispatch 沒有同名 adapter；另外 3 個 adapter 不是現行 Registry entry，default provider 也未設。這是 source inventory，**不能換算成「4/43 正式可用」或宣稱那 38 個在所有既有路徑都沒資料**。缺的是完整逐 entry 的 source、權限、cutoff、schema、實際 hosted 結果表。[Current inventory][data-inventory]

## 7. Workspace：已有兩套不一致的驗證判定

新增三個真 validator probes 全部揭露實際入口與 canonical 規則不一致：

| 案例 | Canonical／Registry | 實際 Workspace 舊 validator |
|---|---|---|
| `candidate_funnel` 帶 plugin pin | `RENDERER_MISMATCH`，Registry 未批准 plugin | 接受，可進 host 分支 |
| 新 `factor_series` pin v2 | v2 有 active entry | 仍查 default v1，說未註冊 |
| 已允許的 `branch_flow_price_overlay`＋Vega layer | WidgetSpec validator 接受 | 要求舊頂層 `.kind`，拒絕 composition |

`WorkspaceGridEditor.tsx:469` 先跑舊 validator，下一行才讀 Registry pin；根因在 `workspaceValidation.ts:40–65`。因此「元件測試 pass／Registry 已加 entry」不能證明使用者可在 Workspace 使用。**這是必須收斂的第二套驗證權威，雖然沒有再開第二個 UI。** [實際 FE probe／source excerpts][fe-evidence]

另有 source/query mapping、`details.reason` 與舊 consumer `detail_type` 不一致、funnel `{stage,count}` 與 Registry `{status,count}` 不一致，以及 `DATASET_NOT_ENTITLED` 映成 unavailable 而非 denied。Library 新 error mapper 已修成接受 `details.reason`，不要把它與舊 Workspace consumer 混為一談。

**收尾條件：** 既有 FE contract／resolver／render wiring owner 把 Workspace admission 收斂到 pin-aware canonical validator，正確傳遞新 schema/query/interaction，移除舊 permissive writer；新增被禁止必須拒絕與合法 Factor/Vega 必須可到 renderer 的整合案例。不能再補第三個 validator、第二個 catalog 或旁路入口。

## 8. Plugin：D1 不再只是零程式碼，但治理鏈仍缺關鍵段落

已有 bundled component、host lifecycle、Workspace host 分支、靜態 manifest polling、build manifest 檢查；收到 revoked feed 的 control 會阻擋。因此「WP-7 完全沒做」不成立。

然而目前 host 用獨立 catalog／version support，而非 canonical WidgetSpec／Registry descriptor＋新鮮授權 context；靜態 `/plugin-manifest.json` 失敗時保留 active bundled catalog，backoff 可達 600 秒。本輪用真 `PluginHost`、真 `PluginRevocationStore` 與真 bundled component，只控制 network/time，驗出：

1. 從未成功取得 status，仍 mount 成 `ready`。
2. 成功一次後失聯 **121 秒**，`recheck()` 後仍 `ready` 並能更新。
3. 收到 revoke 的正向控制正常阻擋。

這不符合 Plugin Freeze 的 120 秒 monotonic freshness lease。它是治理缺口，不代表任意遠端 user JS 已能注入。[FE plugin freshness evidence][fe-evidence]

其餘尚未完成的原規劃：

- `catalog.ts` 手寫 loader／`?raw` source；runtime 拿 source hash 當 `artifact_digest`。新的 `plugin_build_manifest.v1` 加了單 emitted chunk hash/SRI metadata，仍非完整 approved emitted graph 的 `PluginArtifactManifestV1`、source/build recipe identity 與 generated literal loader map。
- Canonical proposal／review／release records、BE context-authorized `/widget-runtime/status`、immutable activation/revocation chain 尚未接上。不能把 D1 草稿或靜態 JSON 當成已交付服務。
- ABI 仍 `{type,payload}`／same-major compatibility；目標是 versioned canonical `{kind,params}` 與 exact supported identity。目前 pins 恰為 1.0.0，不是已執行了不相容 minor 的證據。
- Workspace host 沒把 `onPluginInteraction` 接到既有 Workspace action；plugin emit `filter_workspace` 不能只停在 host 內。

**收尾條件：** 沿既有 `AGORA-VIZ-WP7-V23-D1-WIRING-20261208` 保留原 runtime/component，完成 release-record seam，讓 build graph、host、BE status 三條 producer 平行，再以薄 wiring PR 接回既有 Workspace。插件正式啟用與新的 Registry release 綁定。不要再建第二個 host、revocation 微服務或手寫 catalog 權威。[Plugin Freeze](./SD_FREEZE_PLUGIN_RUNTIME.md)

## 9. Library UI／Vega：畫面已有，真使用旅程仍缺

### Library entitlement 與 dependency pins

production factory 沒有提供 `library_entitlement_provider`；router 的 fail-closed default 是空 allowlist。真 HTTP preview 可回 201 但 **`canActivate=false`／`library_source_entitlement_missing`**；注入允許 provider 的 control 才可啟用。這不表示 create／publish 一律壞掉，也不能用 allow-all 修復。[Receipt／entitlement observations][library-receipt]

dependency lock 目前 `plugins:[]`、`factor_rules:[]`，沒有真 Vega pins；preview 的 `LibraryPreviewView.views:[]` 與 canonical views min1 用例外 envelope 分開。需完成受控真 provider、recipient bindings、exact dependencies、同一 proposal/accept lifecycle，不能讓 saved recipe 帶空 pins 假裝可安全重現。[Library findings][library-findings]

### 現有 journey fixture 不足以驗收

FE 的 6 個 Library journeys 全過，但 fetch 接 stateful simulator，ECharts 是 div mock。`makeVegaWidgetSpec` 實際是 ChartSpec 1.0 bar、沒有 renderer_adapter；plugin fixture 的 source 不是該 Registry entry 允許的來源，hard-coded checksum 也不是本輪 bytes。它們能測 UI/client state machine，不能證明 real BFF＋Registry＋Vega/plugin＋Library 的端到端安裝旅程。[FE findings][fe-evidence]

缺的旅程至少包含：兩種非預設 strategy lenses；真資料 ECharts／Vega composition；governed Factor；已核准 plugin；save／publish／recipient preview／install／apply；explicit upgrade／rollback／revoke；同時寫入與重試；跨 tenant/user 拒絕；權限撤銷／status 失聯／舊 pin 相容性。各例必須附 exact FE/BE/Registry/plugin/data identities。

### 渲染體積已改善，仍要按量測定義解讀

Agora Recharts adapter／dispatch 已刪；Management/UI 還使用該 dependency，不能整包盲刪。ECharts、Vega、PluginHost lazy extraction 後，production 的 cold entry＋Agora **JS 靜態 import closure gzip 為 739,670 bytes**，前輪同法 1,209,278 bytes。另選 ECharts 增 386,406；Vega 增 286,725；PluginHost 增 6,112。[Build／bundle 原始結果][fe-evidence]

現有 800 KiB gate 測 initial entry 418,768 bytes，並非「Agora 加上所有 renderer 都低於 800 KiB」。上述 closure 排除 dynamic imports 直到被選取，也排除 CSS、HTTP、快取與 parse/render 時間。尚缺真 browser 的主題、resize/dispose、互動同步、無障礙、視覺 parity／strict CSP 證據。

## 10. Hosted 與驗收：不要把不同層的 accepted 混為一談

本輪初次 GET `deployment.json` 與 `/bff/version` 讀到 FE `1f228445…`／BE `468294c346e43efaa19beb8d00b2954da4873487`。FE manifest 的 `deploymentState: accepted` 與 release-controller artifact 表示該層已驗證 served pair，contract family 仍 `agora.v1.13`。[初次 readback][hosted-initial]、[controller artifact 摘要][controller-summary]

但 [Root workflow 48039381445][root-run] 的 deploy 成功後，admit/seal／compensation 相關 steps 失敗，**post-deploy acceptance skipped**；當時 problem register 記錄 lease-controller trust-root mismatch。不能用 FE manifest 的 accepted，推論整個 release／本 program 已 accepted。後續 [48064342422][next-run] 的即時狀態另存 [最終 snapshot][hosted-final]，不拿執行中 workflow 當成功或失敗結論。

21:43:33–21:43:56 的最後採樣中，新 Root 仍在 `Steady stack restart-loop check`。BFF 已服務新 run 指定的 `cd5e5a44dc97501fe388bbf7eb134012a356a8e4`，而 FE manifest 仍描述前一組 BFF `468294…`／Root `48039381445`，FE source 維持 `1f228…`。這是**部署過渡快照**，不能判定最終配對故障；也不能把上一組 manifest 的 accepted 套在新 BFF 或本 program 上。要待該 run 的最終 pair 與 acceptance readback。

PR #8622 的 probe 有價值：它驗證 13 項、journey/budget/retirement 的 structured evidence，並在資料齊備時核對 deployed metadata。但它不會自己產生／執行這 13 個真旅程。repo 的 evidence 仍 `pending`；本輪實際 CLI 回 **exit 77、overall_status=pending、accepted=no**，且在讀 hosted metadata 前即返回。[實際 command/result][acceptance-command]

CSP 初次與最後 GET 另存原 header：`script-src 'self'` 仍在。前輪已保存真 Chromium／Firebase negative 證據；本輪 FE 45 個 Firebase lock entries 與登入／auth/header source 均未變，沒有來源修正證據。本輪沒有重新執行完整 OAuth，所以這裡是「前輪重現＋現行相同依賴／policy」的持續缺口，不冒稱本輪完整登入測試失敗。需要現有 CSP/release owner 按 Firebase 真流程與 renderer strict policy一起驗證，不能隨意放寬成 `unsafe-eval`。[FE dependency/source comparison][fe-evidence]

Program 收尾應由既有 acceptance owner 收集真 journey 證據，綁 exact served pair，完成 ordinary post-deploy acceptance。不能手填布林值宣告完成，也不應另加 dev switch 前的全功能阻擋 gate。

## 11. 如何補齊並最大化平行，而不疊床架屋

以下是沿原 [08 的 producer／薄接線拆分](./08_AGENT_WORK_PACKAGES_AND_DEPENDENCIES.md) 對應本輪缺口，**不是新建 task IDs，也不是宣稱 live `depends_on` 已改好**。每個 surviving obligation 回到既有 owner chain；以真 TaskStore command/receipt 確認後再派工，不能用文件標籤冒充 canonical 任務。

| 既有責任鏈 | 應接回的剩餘工作 | 可平行的範圍／必要前置 | 可驗收的交付物 |
|---|---|---|---|
| WP-2 Schema／Registry／FE generation | immutable successor、完整 bundle、Data/Factor/Plugin 新 schema、單一 generator source | 按 schema 子集合先交付，不設「所有 SD 都完成」總屏障；release allocator 單一 | 既有 pin 仍可重驗，新 pin BE/FE 一致；hardcoded supplementary list 移除 |
| P0 BE Data Security Wiring＋WP-1 FE resolver | source/query、cutoff/filter/limit、實際 rank/score、狀態／錯誤對齊 | Data V2 seam 後 BE owner projection 與 FE mapping 可各自開 PR | 同一 endpoint，所選來源可區分、歷史 unavailable 明確，不回假成功 |
| P0 Factor Hardening | per-output PIT、version/validity、撤權 cache、bounded execution、真 provider | numeric 與 execution 可在凍結介面後平行；接線 PR depends_on 兩者與契約 | 真授權來源＋cold cost/concurrency/cancel/denial 證據；唯一 evaluator |
| P0 Library Postgres Migration／WP-8 BE | request-scoped repository、SQL bounded reads、Workspace port/UoW、receipt/result atomicity、cutover/restore | 先窄 port/interface；repository 與 domain 分離檔案後平行；共享 factory/writer 明確排序 | 本輪 8 failure cases 修正，SQL durable/rollback/retry 證據及容量計畫 |
| WP-5＋既有 FE contract/wiring | canonical Workspace admission、合法 Vega/Factor 接線、互動／視覺 parity | 核准 contract 後 adapter 模組可平行；WorkspaceGridEditor 的共享 writer 以接線依賴串接 | 被禁止設定拒絕、允許設定到 renderer；舊 validator path 退場 |
| WP-7 v2.3 D1 Wiring | record seam、build graph/loader、BE status、host freshness/ABI/actions | record/ABI seam 後 build、host、status 可平行；activation 最後消費三者 | 完整 artifact 身分、撤權/120 秒失聯停止、action 真到 Workspace |
| WP-8 Library FE／BE wiring | 真 entitlement、完整 dependency lock、recipient install/upgrade/rollback/revoke | 一般 Library journey 不等 plugin；plugin-specific journey才依賴 plugin activation | 移除不合法 fixtures 的證據盲點；真 FE→BE→DB→renderer 旅程 |
| CSP/release＋Program acceptance | 維持 strict policy 的真 auth/render 相容性、正確 trust root、exact pair acceptance | 不需阻塞獨立元件 coding；hosted journey 等它真正使用的 producer | served identity、完整 stack health、post-deploy＋program acceptance evidence |

**每條修復 PR 都要寫出被取代程式碼的刪除範圍與直接消費者。** 已退休的 Alias A、Agora Recharts、Library JSONB writer 不要重新加回；未退休的舊 Workspace validator、手寫 plugin catalog 權威、shared mutable Library persistence、live-object replay、硬編 supplementary schema list，必須由替代它的切片負責刪除，不能留一張無 owner 的 cleanup 承諾。需保留的舊版本 reader／pins 與 Management Recharts 使用者，要有明確相容範圍，避免盲刪。

本輪不從 merged PR 推論 worker 已按正確 dependency 並行，也沒有取得 live TaskStore／queue／worker receipts。**還缺的是 canonical 任務圖與真 producer 交付的對照確認**；既有 supervisor 接收本報告後應以原命令檢查與調整，不能建立第二套 dispatcher 或把共享檔 patch 交給不存在的單一 Integration Owner。

## 12. 本次發布與重現指引

BE 的測試、observations、command/JUnit、hosted／CI 快照與 hash manifest 放在 [晚間 evidence](./verification_2026-12-08_evening/README.md)。FE 測試、config、build metadata、完整 source excerpts 與 logs 留在 [execute-plans evidence][fe-evidence]；沒有將 FE source/tests/config 複製到 Pantheon。

本輪保留失敗證據與 positive controls，不把它們改成 xfail，也不為了通過修改產品或測試期望。請先讀各 README 的環境限制和 `.py.txt` 還原說明，在固定 SHA 的隔離 checkout／新 output 目錄重跑，避免 probe 覆寫歷史 evidence。可重現結果與 exact source 比追趕不停變動的 branch 名稱更重要；後續修復必須附自己的新 pin 與重跑結果。

本次獨立 agent 校閱只檢查稽核文字、數據、hash／來源界線，屬同 OpenAI 家族，不冒充 repo 要求的跨家族產品 code review 或 canonical acceptance。發布分支保持原 audit PR；實際 PR checks／review／merge 狀態由 GitHub readback 報告，不以本文件宣告任務已 accepted。

[be-audit-pr]: https://github.com/ajoe734/pantheon/pull/8612
[fe-audit-pr]: https://github.com/ajoe734/execute-plans/pull/1206
[vega-pr]: https://github.com/ajoe734/execute-plans/pull/1207
[plugin-pr]: https://github.com/ajoe734/execute-plans/pull/1208
[library-ui-pr]: https://github.com/ajoe734/execute-plans/pull/1209
[library-pr]: https://github.com/ajoe734/pantheon/pull/8606
[acceptance-pr]: https://github.com/ajoe734/pantheon/pull/8622
[github-snapshot]: ./verification_2026-12-08_evening/root/github_snapshot_initial.json
[source-delta]: ./verification_2026-12-08_evening/root/final_source_delta.json
[root-evidence]: ./verification_2026-12-08_evening/README.md
[hosted-final]: ./verification_2026-12-08_evening/root/hosted_ci_final.json
[hosted-initial]: ./verification_2026-12-08_evening/root/hosted_readback_initial.json
[controller-summary]: ./verification_2026-12-08_evening/root/release_controller_accepted_summary.json
[acceptance-command]: ./verification_2026-12-08_evening/root/program_acceptance_probe_command.json
[library-findings]: ./verification_2026-12-08_evening/library/findings.md
[library-isolation]: ./verification_2026-12-08_evening/library/realpg_isolation_observations.json
[library-replay]: ./verification_2026-12-08_evening/library/http_replay_observations.json
[library-receipt]: ./verification_2026-12-08_evening/library/receipt_and_entitlement_observations.json
[data-readme]: ./verification_2026-12-08_evening/data/README.md
[data-http]: ./verification_2026-12-08_evening/data/http_observations.jsonl
[factor-observations]: ./verification_2026-12-08_evening/data/factor_latest_observations.jsonl
[data-inventory]: ./verification_2026-12-08_evening/data/adapter_inventory.json
[registry-bytes]: ./verification_2026-12-08_evening/root/registry_publication_comparison.json
[registry-revalidation]: ./verification_2026-12-08_evening/root/registry_pin_revalidation.json
[fe-evidence]: https://github.com/ajoe734/execute-plans/tree/e397b16c97ff4c111a4618bb3656f46961700bbb/docs/verification/agora_2026-12-08_evening
[bundle-source]: https://github.com/ajoe734/pantheon/blob/3c188663bc0b45a84a9c0f8ac6b69662e07a74ce/services/control-plane/specs/agora/bundle_index.v1_15.json
[fe-checker]: https://github.com/ajoe734/execute-plans/blob/1f228445b71639d45729e6420c54a040d8726f6b/scripts/contract-drift-check.mjs
[root-run]: https://github.com/ajoe734/pantheon/actions/runs/48039381445
[next-run]: https://github.com/ajoe734/pantheon/actions/runs/48064342422
