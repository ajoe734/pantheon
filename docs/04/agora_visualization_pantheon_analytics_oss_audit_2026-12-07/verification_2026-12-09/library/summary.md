# 2026-12-09 Library / Workspace backend re-audit

## Conclusion

本輪固定檢查 `ajoe734/pantheon@341f2bc0f49400f1801c65a185bb80eef155e925`（dev 快照），沒有修改產品程式、沒有寫 hosted、沒有改 TaskStore、沒有提交 git。

**方向已有實質修正：正規化 Library repository、request-scoped UoW、Workspace port、正式 entitlement provider、舊 codec 退場都已存在且已接到產品路徑。昨日「同 instance 遺失寫入 / dirty read」「mutation 與 receipt 分開 commit」「重播舊 ETag 卻取新 data」不能繼續當成今天仍存在的結論。**

但尚不能宣告 Library / Workspace 全部驗收完成。本輪發現：大型 replay artifact 可繞過共用儲存量 / 每日 payload quota；HTTP replay 的 metadata timestamp 仍變動；新 Vega dependency pins 的 helper、canonical validator、Library ingress 尚未一致；目前整合分支尚有 1 個既有 PG migration 測試失敗。搜尋已真正進 SQL，但在 26 萬筆合成資料上 count/page 各掃一次全量，還沒有完整容量與 restore 驗收證據。

## Pins and reviewed PRs

| PR | Merged commit | 本輪實際核對重點 |
|---|---|---|
| [#8646](https://github.com/ajoe734/pantheon/pull/8646) | `889414b52e6b267f4b02bb0bf7a85e6656f0a37d` | ContextVar UoW、request-private working copy、immutable receipts、Workspace port / SQL repository |
| [#8667](https://github.com/ajoe734/pantheon/pull/8667) | `15f840239befecad388f3da2ebcd091518911f90` | Governed entitlement provider、SQL search 接線、dependency lock helpers |
| [#8680](https://github.com/ajoe734/pantheon/pull/8680) | `e3774bfdf2564d3d7176a627a31f3c93f83b6c17` | LibraryService repository/UoW/ports 真正注入、codec 退場、replay auth、canonical preview、PG failure cases |
| [#8682](https://github.com/ajoe734/pantheon/pull/8682) | `bb9315be9626a803541e75bb2e2042aae90e1b2f` | WidgetRuntimeStatusService 讀 Library 改走 repository/UoW，移除舊 library_read/commit 呼叫 |

## Environment and commands

本輪使用獨立 Python 3.12.16 venv 與 **真正 PostgreSQL 16.2**，不是 SQLite，也沒有用假的 PG adapter 冒充資料庫。PR 原證據自述 PG 16.15 / 16.16；本輪驗證版本是 16.2，不能將兩者混寫。

`pgserver` 套件提供原生 binaries。環境禁止 AF_UNIX socket，初次 pgserver 啟動因此失敗；改用原生 `pg_ctl`、私有 `127.0.0.1` TCP、停用 Unix socket 後正常。每個 run 都以 SQL 查證 `fsync=on`、`synchronous_commit=on`、`listen_addresses=127.0.0.1`，結束使用 `pg_ctl -m fast -w stop`；各 `*.run.json` 記錄 `postmaster_pid_exists_after_cleanup=false`。

`run_pg_verification.py` 啟動 / 關閉 DB，設定 `TEST_DATABASE_URL` 與 `PYTHONPATH`，實際執行 `python -m pytest -q -ra ... --junitxml=...`。完整 command、cwd、版本、時刻與 exit code 在各 `*.run.json`，原始 pytest 輸出與 JUnit 一併保留。產品 checkout 的 `git diff --name-only` 最後為空。

| Run | Result | 意義 |
|---|---:|---|
| `trading_room` | **191 passed, 1 failed, 0 skipped** / 192；97.05 s | 整個既有 trading_room suite，含真正 PG cases |
| `runtime_status` | **12 passed, 0 skipped**；2.53 s | 包含真正 PG migration 002 / HTTP runtime-status integration |
| `audit_probes` | **2 passed**；6.02 s | 兩個 observation probes：重現 dependency metadata ingress 缺口、26 萬筆 SQL 計畫；PASS 不表示這些缺口已修 |
| `admission_controls` | **1 passed, 1 failed**, 2 deselected；2.38 s | 正式 entitlement provider HTTP 正負控制通過；canonical Vega `latest` 負控制失敗 |
| `canonical_vega_recheck` | **1 failed**, 3 deselected；1.14 s | 同一 canonical Vega case 的重跑，補齊 HTTP boundary 與 checksum 正負控制後仍保留 failed assertion；**不得重複計入 unique case** |
| `replay_metadata` | **2 failed**, 4 deselected；1.60 s | clock 前進 1 秒的 Library / Workspace 完整 HTTP envelope 重播驗證 |
| `replay_quota` | **3 failed**, 6 deselected；3.25 s | 真 PG Library apply 的 user bytes、tenant bytes、每日 payload-write quota 邊界 |

既有 suite 合計 **203 passed / 1 failed / 0 skipped**（204 個不同 tests）。新增 audit cases 共 **9 個不同 cases：3 passed / 6 failed / 0 skipped**；其中兩個 PASS 是刻意記錄缺口 / 計畫的 observation tests。不能把這組數字與產品單元測試混成「全部已驗收」。

## Confirmed repairs

### R1. Library 已離開單列 JSONB 與 whole-tenant codec

`routes/common.py:1457–1486` 在 PG store 情況實例化 `PostgresLibraryRepository`、`postgres_transaction`、`StoreWorkspaceRevisionPort` 及 preview port；`routes/library.py:17–28` 把它們傳入正式 `LibraryService`。`library_service.py:187–216` 接收 repository / ports / UoW，不再依賴 `TradingRoomService.store` 與 library_read/library_commit closure。

`store.py:926–949` 明定 Library domain tables 由 repository 直接擁有；`library_pg.py` 已沒有 `LibraryRelationalCodec`。`WidgetRuntimeStatusService._resolve_library_access/_read_library_snapshot`（`widget_runtime_status.py:377–408`）也已採用 repository/UoW，既有 runtime-status 12 個 tests 含真 PG 均通過。

保留的 `MemoryLibraryRepository` 是測試 double，不是第二個 PG writer。既有 Workspace/intent/decision/proposal 仍使用 `trading-room-v1` JSONB adapter（`store.py:929`、`:1176–1190`）；這個限制不能描述成 Library 又被塞回 JSONB，但也不能稱全部 Workspace storage 已正規化。

### R2. 同 instance 隔離與 SQL durability 的原問題已通過有效重測

`transaction.py` 使用 ContextVar；`store.py:997–1013`、`:1168–1191` 每次呼叫建立 private working copy，不再使用 shared `_inside_persisted_call`。

真 PG 通過：

- `test_postgres_store.py::test_same_instance_concurrent_writes_and_reads_lose_nothing`：同 store、6 threads、24 writes，new instance SQL read-back，shared `_decision_events` 仍空。
- `test_postgres_store.py::test_uncommitted_write_is_invisible_to_other_requests_and_rolls_back_cleanly`：同 instance 的另一 request 看不到尚未 commit 的 write；fault rollback 後仍看不到；之後正常寫入可讀。

### R3. mutation / receipt 原子性與 immutable data / ETag 已修，但 full envelope 尚未完成

`LibraryService._commit`（`:305–348`）在一個 UoW 內依序 lock、replay、admission、mutation、audit、receipt。`_apply_ws`（`:1967–2014`）讓 LibraryRepository 與 WorkspaceRevisionPort 共用同一 UoW。`store.py:1049–1098` 的 Workspace operation 同樣加入 transaction。單筆 receipt + immutable payload 在 `library_pg.py:350–479`，不是重播時查 mutable latest state。

真 PG 通過 `test_pre_receipt_fault_rolls_back_mutation_and_retry_creates_exactly_one_proposal`、`test_workspace_v2_replay_after_v3_returns_exact_v2_body_and_etag`、`test_large_response_receipt_is_exact_immutable_payload_not_a_truncation_stub`、`test_pg16_large_export_replay_rechecks_caller_permissions_and_serves_immutable_bytes`、以及名稱以 `test_pg16_audit_case_1` 至 `_8` 開頭的八個 tests。涵蓋失敗 rollback、同 key 並行只執行一次、同 If-Match 只有一個 winner、different payload 409、cross tenant/user 拒絕。

但 full HTTP metadata / header 缺口見 F2，不能將以上通過外推成整個 HTTP body 完全固定。

### R4. Entitlement provider 已正式接線且會 fail closed

`core/app_factory.py:1664–1697` 建立 provider，known sources 取所有 released registries 的 union，傳給 Agora router。`library_service.py:1154–1195` 無 provider、provider error、None 都回空 allowlist；apply 再次檢查。

新 case **L-ENTITLEMENT** 使用相同 production provider 函式、真 PG 和 HTTP，不經 `library_test_support` 的 allow-all wrapper。結果：無 claim 的 preview `canActivate=false`、apply 422；有實際 source claim 的 preview `canActivate=true`；preview 後撤回 claim，apply 422；恢復 claim 後 apply 200。這確認 source gate 已實作。驗證中的 verified-identity 邊界由 fixture 注入；沒有宣稱 hosted JWT issuer 已向使用者發出正確 claims。

## Remaining findings

### F1 — P1: Library apply 的 replay artifact 繞過共用 byte / daily payload quotas

**三個真 PG 邊界負測均失敗，API 回 200 且實際落庫。** Case IDs：`L-REPLAY-QUOTA-user_bytes`、`L-REPLAY-QUOTA-tenant_bytes`、`L-REPLAY-QUOTA-daily_payload_writes`。

為了直接測邊界，測試只把 process 內的 budget 常數改為「目前 retained bytes + 1」，或把每日 payload cap 設為已用的 2 次；沒有改產品程式，沒有用塞滿 64 GiB 冒充容量驗收。

| Metric | Before apply | After HTTP 200 |
|---|---:|---:|
| User retained bytes | 123,623 | 200,675 |
| Tenant retained bytes | 125,163 | 204,149 |
| Immutable replay artifacts | 2 | 3 |
| Artifact payload bytes | 116,673 | 193,120 |
| Installations | 0 | 1 |
| Daily payload writes | 2 | 2 |

User cap 被設成 123,624 B，tenant cap 被設成 125,164 B，各自都被越過。新增 artifact 大小為 76,447 B。每日 payload cap 已用完時仍產生新 artifact，計數沒有增加。

原因是 `_apply_ws` 在 `library_service.py:1979–1981` 固定 `payload_write=False`，`:2009–2013` 直接 `record_receipt`；沒有一般 `_commit` 在 `:325–327` 的 `admit_payload_bytes`。`library_pg.save_receipt:422–432` 只檢查 receipt count 與單 artifact 的 256 KiB 上限。`library_repository.py:294–301` 只有 `payload_write=True` 才檢查 / 計入 daily payload count。這與 SD Freeze §1.6、§8 的 shared 32 MiB/user、64 GiB/tenant、20 payload operations/day 不符。

應把 exact-response artifact 的準備、去重後是否新增、retained bytes admission 與 daily payload-write admission 收斂到共用 receipt/UoW 路徑；超額必須在同 transaction rollback effect。不能靠調高 cap 或只改測試解決。此次只正式重現 Library install apply；其他 Workspace-only receipt writer 尚需同 owner 檢查，沒有將它們未測的結果列成已重現。

### F2 — P1: immutable data / ETag 修好，但 replay HTTP metadata 仍換成新 clock

Case IDs：`L-REPLAY-META-library_asset`、`L-REPLAY-META-workspace_proposal`。

第一次請求 clock=`2026-06-22T10:00:00Z`，同 key / body 重試 clock 只前進 1 秒。兩者 `data` 完全相同、ETag 完全相同、status 都 201；但完整 body 的唯一差異是 `/meta/snapshot_at` 變成 `2026-06-22T10:00:01Z`。這直接違反 Freeze §1.6:230「Persist original ... response metadata ... Never substitute a new clock value」。

原因在 `routes/library.py:52–75` 每次組 envelope 都重新 `ctx._meta`；`routes/workspaces.py:89–111` 的 proposal create 同樣重新組 meta；`routes/common.py:1493–1495` 取當前 `utc_now()`。另外 Workspace proposal create 的 replay 未回 `Idempotency-Replayed`；同檔 `workspaces.py:16–19` 有 helper，但 create 路徑沒有呼叫。Library asset replay 有正確 header。完整原始 response 與比對在 `replay_metadata_*.json`。

需凍結 emitted HTTP envelope 的 nondeterministic fields，並在 existing route envelope 中重播；不要再新增另一套 response 格式。既有以固定 Clock 或只比較 `data` 的測試仍有價值，但不能證明完整 HTTP 重播。

### F3 — P1: 新 dependency lock 的 helper 進度不能算完整 Library authoring / reuse 流程

`library_service.py:538–640` 已新增 plugin / Vega / Factor pins。這比昨日空清單有進度。然而 `routes/common.py:405–424` 的正式 Workspace widget allowlist 不收 `rendererAdapter`、`dependencyPins`、`plugin`；`:713–738` 仍轉成 `spec_version=2.0`；Library `_registry` / `_validate_payload`（`:489–507`）固定走目前 default registry v2，沒有接受要 pin 的 registry version。

**L-INGRESS** 正控制：取現有 Workspace 真正產生的合法 widget，POST Library asset 201。只加新 helper 使用的 metadata，每一種都 422 `unsupported fields`；同樣 Vega metadata 直接呼叫 helper 可以產生 lock。這是 integration gap，不是用另一版本 payload 製造假回歸。

**L-VEGA-21** 再用既有 `test_agora_widget_contracts_v2_1._widget(V2)` 的合法 WidgetSpec 2.1 / ChartSpec 2.0 / registry v2 pinned Vega fixture。canonical validator 接受；不正確 registry checksum 負控制拒絕。把這個現有合法 contract 的內容映入 Workspace widget，Library ingress 仍因 `dependencyPins` / `rendererAdapter` 不支援而 422。沒有使用 2.2 fixture。Factor entry 只在 registry v3；現行 2.1 validator 本來就拒絕 v3，因此本輪沒有造一個「2.1 + v3 應通過」的錯誤測試。

進一步 source gap：`_build_lock:548` 讀 `chartSpec.version` 而非 canonical 的 `spec_version`；`_vega_runtime:618` 又固定寫 `chart_spec_version=2.1`。Data requirements 的 schema digest、Factor owner digest 與 immutable frontend manifest 的真實 authority 接線亦未在本輪形成端到端證據。應先收斂版本 / adapter mapping / pins 來源，不應透過額外第二入口繞開 canonical validator。

### F4 — P1: canonical WidgetSpec 2.1 validator 仍接受 Vega `latest`

同 **L-VEGA-21** 在已確認合法的 pinned fixture 上，只把 `dependency_pins.vega.vega` 從 `5.30.0` 改成 `latest`，`validate_widget_spec_any` 仍回 `valid=true`；負控制 assertion 失敗並重跑確認。`widget_registry.py:654–659` 只檢查 adapter allowlist / 是否有 Vega pins，沒有檢查 exact version。相對的 Library `_vega_runtime:610–614` 會拒絕 `latest`，顯示不同 admission layers 不一致。

此問題不等於已透過 Library 執行任意 Vega（F3 目前仍會擋 ingress）；它是 immutable pin contract 的驗證缺口，須由 Registry/Schema owner 在既有共用 validator 收斂。

### F5 — Integration gate: 現在 dev 的既有 PG suite 不是全綠

`test_library_normalized_pg.py:49` 斷言 migration ledger 只能有 `001_agora_library_and_idempotency.sql`。目前相同 migration runner 正確套用 `002_agora_plugin_runtime_records.sql`，故測試出現 one extra item，結果 191 passed / 1 failed。這個失敗不表示 normalized migration 執行失敗，但表示跨 PR 整合測試沒有跟著 final head 收尾。

應驗證實際 migration manifest 的完整版本集與每版 digest，而不是只移除 digest/ledger assertion 使測試轉綠。

### F6 — Capacity follow-up: SQL bounded return 已成立；query work 仍為全量掃描

**L-SEARCH-260K** 在真 PG 插入 260,000 個窄 metadata search rows，table + indexes 136,855,552 B。正式 `PostgresLibraryRepository.search(scope=tenant,q=needle,limit=20)` 回 20 items、ACL-filtered total=52、有 next cursor，首次 query 約 **218.38 ms**。

同一正式 SQL 的 warm `EXPLAIN (ANALYZE, BUFFERS)`：

- count：Seq Scan，輸出 52 rows、filter 259,948 rows，execution 約 **113.799 ms**。
- page：Seq Scan + Sort + Limit，同樣先 filter 259,948 rows，execution 約 **107.448 ms**。

`library_repository.py:768–770` 使用 `strpos(extra->>'search_text', token)`；`:778–795` 每次 count 再 page。Migration 雖有 `search_vector` GIN（SQL file `:233`），此查詢沒有使用它。這次數字沒有違反一個已知 latency SLO（未找到凍結 p95 值），不能直接稱 prod 壓垮；但 `page<=50` 只能證明 Python/response bounded，不能證明 SQL cost 隨 page bounded。

本次只有單 tenant、public tenant releases、單 reader、窄 metadata、沒有 concurrent write pressure；不是 64 GiB retained payload、完整 ACL distribution、hosted capacity acceptance。原始 SQL/params/完整 plans 在 `search_260k_plan.json`。應依既有 q 的 substring/全文語意選合適 index 與 plan，再補實際容量和並發預算，不能為用 GIN 而偷偷改搜尋語意。

### F7 — Evidence / documentation limits

- `test_pg16_audit_case_1`（`:526–572`）是 `append_audit` 注入 RuntimeError，再驗 SQL rollback；不是 SIGKILL / power loss。
- `case_2`（`:575–600`）建立 fresh store/client in the same Python process；不是 OS process restart。證據檔將它寫成 crash / fresh process 過於寬泛。
- `docs/operations/storage-manifest.json:17` 的 restore_proof 是逆向計畫 + backfill / restart readback 的測試引用；所指 tests 沒有執行 pg_dump/pg_restore 災難復原演練。`library-v1.retired` 是 pre-cutover snapshot，不能不說明 RPO 就當成包含切換後新寫入的 restore。
- 同 manifest `:7926` 的 writer 描述仍寫已退休的 `LibraryStoreMixin.library_commit` / caller-tenant hydration 路徑，與本輪 source 不一致。這是文件 drift；不要反過來以舊 manifest 判定新 source 仍使用 codec。
- 64 GiB constant / cap test 不等於真 64 GiB physical storage 驗證；且 F1 已實測出 admission hole。
- 本輪所有測試均 local/private PG。沒有替任務改 accepted、沒有 claim hosted deploy 或 acceptance；由父 agent 核對 hosted/CI/任務圖。

## Minimal next work within existing owner chains

1. Library/UoW owner：把 replay payload 的 quota admission 與 frozen HTTP metadata 一起補回 canonical receipt path，保留現有 repository / Workspace writer。
2. Schema/Registry + Library interface owner：接通已凍結的 schema/adapter/version/pins 傳遞，統一 exact Vega pins 與 source-of-truth digest；不開第二套入口。
3. Integration owner / 薄接線 PR：修正 migration 002 的 full-head 測試、重跑本輪失敗 probes，更新 evidence 與 storage manifest 的現況。
4. Existing persistence owner：完成 26 萬筆代表性 query/index plan、並發、真正 restore/restart 證據，再讓上游依部署 / 驗收 gate 收尾。

`publication_manifest.json` 是可發布檔案的明確白名單；不含 pgdata、binary、venv、cache 或 postgres server log。
