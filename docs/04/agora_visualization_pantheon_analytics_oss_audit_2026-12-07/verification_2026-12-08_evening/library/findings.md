# Library / Workspace 最新實作驗證

## 固定來源與實跑範圍

- Pantheon `3c188663bc0b45a84a9c0f8ac6b69662e07a74ce`，包含已合併的 Library migration PR #8606。
- 產品 source 在測試前後保持 clean；沒有修改產品檔案、TaskStore 或 hosted 狀態。
- 真 PostgreSQL 16.2、psycopg 3.3.9、fsync on；兩個新建 loopback cluster 均已在 finally 正常關閉。
- 既有 trading_room suite：**161 / 161 PASS**。
- 原六個 HTTP replay 驗收：**2 PASS / 4 FAIL**；原四個 PG isolation / CAS 驗收：**2 PASS / 2 FAIL**。
- 新增 receipt fault-injection 兩案：**0 PASS / 2 FAIL**；entitlement wiring 正負對照兩案：**2 PASS / 0 FAIL**。
- 合計 **175 個案例，167 PASS、8 FAIL、0 ERROR、0 SKIP**。8 個失敗不是 8 個不同根因。

## 已照規劃交付的實際改善

1. `001_agora_library_and_idempotency.sql` 建立九張 Library table、shared idempotency 與 payload table，附 migration digest ledger、advisory lock 與 idempotent bootstrap。既有新增 migration / digest-drift / backfill / tenant-scope / cap 等測試在這輪真 PG 通過。
2. `library-v1` runtime writer 已移除；正常 Library writes 寫入 normalized tables，舊 cell 透過 backfill 改名 `library-v1.retired` 作為備份。不能再把目前實作描述成仍將所有 Library 寫回一格 JSONB。
3. 移除 512 MiB 人為 ceiling，程式的 tenant admission cap 為 64 GiB。這是門檻與 schema 的實作證據，沒有測過 64 GiB 實際操作性能。
4. 八個原 boolean idempotency call sites 已改為 shared request-hash receipt；不再於驗證前永久消耗 key。相同已完成請求的基本 replay、異 payload 409、失敗請求不占 key等既有測試通過。
5. `agora:security:revoke` 已映射到既有 identity scope。Library previews 已從 `_lib_previews` 移到 Workspace proposal 儲存集合，惟其 schema/lifecycle 收斂仍有下列限制。
6. Alias A `/bff/agora/trading-room/strategies/{id}/workspace` 已移除，負向 404 測試在 `test_agora_projections_workspace_pool_identity.py:117–119`，本輪通過；canonical B 保留。Freeze 的歷史 inventory 不代表目前仍有 Alias A。

## P0：同 instance 併發資料遺失與 dirty read 仍存在

來源 `store.py:1062–1139`：每個 `_call` 仍 hydrate 共用 instance dictionaries / Codec snapshots，並使用全 instance `_inside_persisted_call`。`__getattribute__` 見到這個旗標就繞過 persistence wrapper。`library_store.py:258–275` 的鎖只保護 callback 內部，沒有保護整個 dispatch / load / commit / read 生命週期。

真 HTTP 與獨立 psycopg connection 再現：

- 暫停同 instance 的正常 `library_read` callback，再送另一個 HTTP create：**POST 201，但 normalized `library_assets` 沒有該 asset，後續 GET 404**。
- 暫停 `library_commit` 中的修改，讓另一個 HTTP GET 讀取，最後注入 rollback：**SQL 仍是 original，HTTP 卻是 uncommitted**；rollback 後資料庫及 HTTP 恢復 original。
- 正向對照：循序 HTTP write 能由新 store instance 讀到，也可由真 SQL 讀到；不同 store instances 相同 ETag 並發修改結果為一個 200、一個 412。

對應證據：`realpg_isolation_acceptance.xml`、`realpg_isolation_observations.json`。原 probe 唯一實質資料層調整是把已退休 JSONB 的 durability observer 改查 `library_assets`，完整記錄於 `probe_adaptation.json`。

必要修正歸原 Library / Workspace persistence chain：request / transaction scoped repository 與 UoW，不共用 mutable hydrated working set；若需過渡鎖，必須包完整讀寫交易生命週期。僅把旗標改 thread-local 不足。

## P0：immutable replay 仍未完成

`library_store.py:325–355` 將 >4 KiB response 截成 `_truncated/_ref`；`library_service.py:1494–1516` 依 ref 重新讀目前資產。`service.py:758–786` 與 `library_service.py:1889–1895` 以目前 Workspace 重建舊 receipt。

已重現：

- 第一個 Workspace write 為 v2，第二個 write 為 v3，retry 第一個 key：**body 是 v3、ETag 卻是 v2**。
- Library create response 4,326 bytes，之後把 title 改成 later edit，再 retry 原 create：**body 是 later edit / v2，response ETag 卻是 v1**。
- memory 與真 PG 都失敗，立即 retry 的正向對照通過。

雖然 DDL 已建立 `trading_room_idempotency_payloads` 和 immutable_refs 模式，實際 receipt writer 沒使用它們，仍寫 stub；新增 table 不等於完成不可變回應保存。

必要修正：按 freeze 保存 exact status / ETag / body 或由 immutable version + serializer / descriptor 重建，並保護其 retention 和重新檢查讀取權限；以既有四個失敗案例轉綠驗收。

## P0：八個新 receipt sites 仍在 mutation 後另開 transaction

`service.py:319–370` 的 `idempotent_receipt_call` 先 replay lookup，再呼叫 `func` 完成 mutation，最後另呼叫 `store.record_idempotency_receipt`。它沒有把 receipt 與 mutation 放到同一 transaction。

這次新增實際 HTTP fault-injection：在 receipt write 前丟出例外，獨立 SQL 已看到第一個 Workspace proposal；使用相同 Idempotency-Key 重試得到 201，SQL 看到第二個 proposal。memory 與 PG 各一案失敗。

這是 receipt-store failure 位置的故障注入，沒有宣稱做了整個 process kill。真 PG 已證明 mutation 確實先提交。原 #8606 evidence.json / PR body 本身也承認 crash 與並發首次請求可重複 mutation，不能當成已完成 idempotency contract。

證據：`receipt_and_entitlement_observations.json`、`receipt_and_entitlement.xml`。

## P1：normalized tables 做了，但設計要求的 Repository / Workspace port / bounded SQL 沒做

- `library_service.py:179–187`：仍接收整個 `TradingRoomService` 並直接用 `.store`。
- `library_pg.py:201–239`：`LibraryRelationalCodec` 將資料載回 store 的 `_lib_*` dictionaries；`load` 每次讀 caller tenant 的全部 Library tables、audit 及 receipts。
- `library_pg.py:247–275`：query 只加 tenant 條件，沒有按 resource / user ACL / cursor / limit 選取；有 revision payload 一起載入。
- `library_service.py:531–587`：在 Python 掃描、授權過濾、排序全結果，最後才 page slice。
- `PostgresLibraryRepository`、`WorkspaceRevisionPort`、共享 UoW ports 在這個目錄不存在。

這與 Freeze §1.1 的獨立 repository、SQL 授權後查詢／分頁，以及 64 GiB / 大量搜尋索引的設計不同。它改善全球 JSONB 寫入限制，但在較大 tenant 仍會把全部資料載進 BFF 記憶體；這是來源可證的 O(tenant rows/payload) 行為，尚未做 hosted-scale benchmark。應把 Codec 視為過渡實作，不能把 migration lane 當完整結案。

## P1：Library install 的真實 entitlement provider 尚未接入

- `bff/core/app_factory.py:1654–1682` 呼叫 `create_agora_router` 時沒有傳 `library_entitlement_provider`。
- `agora/router.py:119–136,173,427–431` 預設 provider None，轉成 fail-closed empty allowlist。
- `library_service.py:1023–1045,1689–1710`：資料 source 缺權限時 preview 回 201，但 `canActivate=false` 與 missingDependencies；apply 無法活化。
- 這輪以**實際 fail-closed wrapper + HTTP route**做正負對照：未接 provider 時確為 false/missing；供應合法 source allowlist 時為 true/empty。這兩案是控制測試 PASS，不是證明正式 app 已接通。

不能用放寬 default allow-all 修正。應在原 identity / authorized data owner seam 接上 provider，並補真 FE → BE 的有權/無權 install journey。create / publish 不會因此一律失敗，不應混淆。

## 其餘有來源證據的未交付項

- #8606 已提交的 `docs/deployment/evidence/.../evidence.json` 坦承：migration spec digest registration、staging/prod catalog readback、reverse-migration / restore runbook、hosted size calibration / scale 尚未完成。這輪不把其合併當 hosted DB 已驗收；hosted readiness由主審另核。
- `LibraryPreviewView` (`library_store.py:100–160`) 確實使用 Workspace proposal 集合，但產生 `views: []`；現有測試只驗 `LibraryPreviewProposalEnvelope`，不是原 canonical Workspace proposal 的 views minItems 1。應完成版本化契約整合，避免僅換儲存集合卻仍有例外生命週期。
- `library_service.py:427–456` 產生 dependency lock 時 `plugins: []`、`factor_rules: []`，沒有 Vega runtime identity。完整 plugin / Factor / Vega Library journey 尚需真正依賴 pin、相容性與撤銷接線；這裡不宣稱已發生線上安全事故。
- schema 仍由 #8606 放 `v3_1/agora_library_v1.schema.json`，而 v2.3 Library Freeze §5.2 說 v16，且該次 bundle 未新增 v1_15 OpenAPI member。交由共同 contract owner 在單一 bundle 與 consumer sync 中收斂，不能由兩邊各自聲稱為權威。

## 結論

Library **有實質進展，但未完整照 v2.3 實作，不能以 migration PR merged / 161 tests pass 宣告完成**。應保留已完成的 normalized tables、migration ledger、legacy writer retirement 與基本 CAS，優先把舊併發、exact replay 和 receipt atomicity 問題在原工作鏈修正，再補 repository / SQL 搜尋 / provider 與完整 hosted journey。沒有必要另建新微服務、第二套 Library API 或另一套 Workspace writer。
