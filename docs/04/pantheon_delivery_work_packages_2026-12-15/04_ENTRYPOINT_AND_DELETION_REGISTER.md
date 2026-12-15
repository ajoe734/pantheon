# 入口與刪除登錄 — 2026-12-15

[回到總索引](00_README.md)

## 判斷與處置

Pantheon 以 tracked source、tests、workflows、config 與動態名稱搜尋 caller；前端以 1,096 個 tracked JS/TS modules 建立 import graph。前端 AST graph 涵蓋 static imports/exports、literal dynamic imports、require、import type、alias 與 bundler resolution，再以 repository-wide 搜尋確認不在圖中的 consumer。沒有把 sparse checkout 的缺檔、檔名老舊、沒有 UI 按鈕或尚未接線直接當死碼。

| 類型 | 判定與交付 |
|---|---|
| 已無 caller、註冊、腳本或承諾消費者 | 直接刪除；附 caller 搜尋與保留路徑測試 |
| 舊 workflow 只允許已退休 host | 刪退休 dispatch wrapper；保留 unique E2E 演算法，F04 明確接回既有 gate，不宣稱義務已完成 |
| 有重疊責任且仍有 consumer | 指定唯一 owner、遷移 consumer、讀回／重放、再刪舊 writer；L02→L04 等不得跳步 |
| 正當的不同責任或版本相容 | 保留並寫清楚邊界；不是一律只准一個 endpoint／class |
| 已規劃且有消費契約、但 startup 未接線 | 任務化補接線，如 P3 writer、candidate Plugin1.2；不當作廢碼刪除 |

## Pantheon 刪除的 17 個函式（任務 PANTHEON-DEAD-CODE-CLEANUP-20261215）

| 檔案 | 實際刪除 | 保留的路徑與判定 |
|---|---|---|
| `services/control-plane/bff/agora/widget_registry.py` | `_apply_layout_ops`；孤立 `_VALID_LAYOUT_OPS`、`SUPPORTED_WIDGET_SPEC_VERSIONS` 與 `copy` import | 正式 `TradingRoomService.update_workspace_layout → routes/common._apply_workspace_layout_ops` 保留；ETag/CAS/idempotency tests 通過。`SUPPORTED_CHART_SPEC_VERSIONS` 仍有 caller，保留。 |
| `services/control-plane/bff/agora/interaction/persona_client.py` | `_bool_from_env`、孤立 `os` import | canonical Persona read client construction 不變；無 runtime caller。 |
| `services/persona/agent_usability_validation.py` | `_build_valid_no_leakage_windows`、`_window_from_rows` | 保留 `_build_future_blind_window_admission → _window_from_rows_without_future_admission`，不讓未來方向影響 admission。 |
| `services/persona/ooda_cycle_runtime.py` | `_research_stage` | 保留真實 OODA owner evidence 路徑。 |
| `services/research/quantlib/production_option_chain.py` | `_norm_cdf`、`_norm_pdf` | 現役 QuantLib adapter 與仍被使用的 `math` 保留。 |
| `services/execution/lean_runtime/member_virtual_book.py` | `_net_interval_costs` | 舊觀察時點成本 helper 只有舊測試消費；測試移到真實 D+1 `next_open_net_returns`，保留佣金／ETF 稅額與 fill index 驗證。 |
| `services/execution/lean_runtime/paper_runtime.py` | `_is_installed_bridge_path` | 無 caller 的固定 False helper；有 caller 的 `_extract_verified_bridge` 與拒絕未驗證 provenance 保留。 |
| `services/telemetry/main.py` | `_get_retention_job` | 現役 lifecycle 與 `run_heartbeat_retention_once` 不變。 |
| `services/telemetry/lineage_read/service.py` | `_matches_any_ref`、`_data_refs`、`_as_str_set` | 無外部 caller 的封閉 helper 群；正式 scoped lineage reader 不變。 |
| `scripts/bootstrap_dev_paper_baseline.py` | `_get_json` | 原 negative test 移到真正 `urllib.request.urlopen` 邊界；只允許被 mock 的 owner POST，意外 HTTP 仍失敗。 |
| `scripts/dev_acceptance_stage.py` | `read_compose_service` | 現役 `discover_probes → _parse_compose_service` 保留，包含 invalid/conflicting header 拒絕。 |
| `scripts/ci_stage0.py` | `_normalize_open_nightly_issues` | 現役 `_split_nightly_issues` 及 consumer 保留。 |
| `scripts/replay_telemetry_incidents.py` | `_build_drift_report_from_event` | 無 caller 的動態 import helper 與只供它使用的 `sys` import；原 HTTP replay 不變。 |

後端共 13 個程式檔與 3 個測試檔。逐項的保留路徑、caller 搜尋與測試結果見 `docs/deployment/evidence/PANTHEON-DEAD-CODE-CLEANUP-20261215/evidence.json`。歷史文件與 evidence 中的舊名稱留存。

## execute-plans 的刪除（任務 FE-DEAD-CODE-CLEANUP-R2-20261215）

刪除 40 個未使用的 source modules、3 個只接受退休主機的 dispatch workflows、16 個 direct dependencies 與 39 個 lock nodes。保留的套件版本沒有變動。逐檔名稱、before SHA 與原 importer 見 execute-plans 的 `docs/maintenance/frontend-dead-code-cleanup-2026-12-15.md`。

| 已刪群組 | 現行責任／處置 |
|---|---|
| 舊 `LiveBffBanner` | `PlatformShell` 與 Agora layout 使用 `LiveStatusBanner`；README/env 名稱同步 |
| singleton `lib/stateMachine.ts` | 現行 entity-specific `lib/stateMachines/` 與 detail pages 保留 |
| 三個舊 Cockpit panels 與 anomaly helper chain | 現行 CockpitOverview／read-model／slim components 保留 |
| `EvolutionRunsPanel` | `EvolutionDetail` 的真實 program/runs/error readback 保留 |
| 未被使用的 barrels、v3/v4 helper、NavLink、UI/AI scaffolds | 只有確認無 app/test/config/dynamic consumer 的項目刪除；現行路由與 used UI 保留 |
| `agora-hosted-acceptance.yml` | product journey 由現行 PFG workflow 與 integration gate 執行。winner branch、narrow responsive 與 persona interaction 的 `@mobile-basic` case 沒有 workflow 執行，交 F04 |
| `srcm-p1-mgmt-ui-hosted-acceptance.yml` | spec 與 auth helper 保留，但 `unmocked hosted` case 沒有 workflow 執行，交 F04 |
| `ppl-alloc-009-hosted-acceptance.yml` | spec 保留，但沒有 workflow 執行，且 spec 自身寫死退休主機與舊登入假設，交 F04 |

其餘 workflows、全部 E2E 檔案、reviewed Plugin 1.0/1.1、candidate 1.2、catalog/loader 與 strict-live alias stubs 沒有變動。三個被刪的 workflows 從未有過成功的 run；刪除不代表其 hosted 驗收已過。

## 仍有重複／分歧責任，已寫明下一個刪除出口

| 發現 | 現役唯一權威與處置 | 工作 |
|---|---|---|
| telemetry `runtime_summary` 仍自行重算帳本 | Runtime ledger 發布 facts；先逐 consumer 遷移並補欄位與排序，再刪重算、startup backfill 與專供重算的狀態。`_rebuild_positions` 同時是帳本投影路徑，且 `ingest_svc.py` 與 `heartbeat_retention.py` 仍呼叫 `backfill_open_position_costs`，不能整檔刪。 | L02、L03、L04 |
| Plugin admission 與 runtime status 各解析不同 descriptor | 共用 exact approved-version resolver；FE 只保留完整 pin，不另寫 latest-normalizer。 | G01、F01、F02 |
| Agora 的產物有兩條建立策略種子的路徑 | 兩條路徑接受的產物種類不重疊，不是同一產物的重複寫入。`agora_seed_bridge.py` 目前沒有 production consumer；先決定它承接的種類由誰餵入，再決定保留或刪除。 | P06 |
| Factor HTTP token subclass 與 direct async cancellation 不一致 | cancellation／reaping 語意集中原 executor；ASGI watcher 保留為協定適配器，HTTP 特例在 caller 遷移後刪。 | G03 |
| Survivorship 依 `_read_closed_days` 的函式名稱選讀取路徑（只有測試替換該函式時才走另一條） | 測試改在正式 store reader 注入；先遷移測試與 cleanup marker，再刪這個分支。 | P10 |
| deploy／refresh／restore／candidate 多入口 | 沿原 RC1 WP1.6 收斂。4b 已 accepted；4c 已 merged（#8953），等 hosted 驗收；4d、4e、5 的其餘部分、6、7、8 在 2026-12-15 沒有任務。只有 L12 實作 refresh 搬移，L09 驗收 lease/freshness。 | L12、L09 |
| 仍被 integration gate 呼叫、但寫死退休主機的 `probe-persona-governed-proposal-live.mjs`、`persona-interaction-cross-repo-hosted.spec.ts`、`trade-journeys-cross-repo-hosted.spec.ts` | 改成現行 host/auth 邊界；不能當 dead code 刪除。 | F04 |

## 明確保留的合法不同責任

| 保留項目 | 原因 |
|---|---|
| P3 measurement／experience／lifecycle API、writer | 尚未接齊 producer/startup，是 P01–P03 的產品義務。刪掉會消失功能。 |
| Plugin1.2 candidate、Plugin1.0/1.1 reviewed modules | 前者有候選 builder/test 與待完成 D1；後者是 immutable release／歷史安裝／rollback consumer。 |
| vectorbt／QuantLib 的 Research Authority MCP 與 Gateway 的 deferred facade | 存在合法不同 activation 路徑；優先沿已存在的 owner 入口，不因 facade deferred 宣稱無能力，也不重建引擎。 |
| LP-002 imitation offline package | 正式 imitation 在 policy-learning-svc／shadow-eval scheduler；保留離線 smoke，不復活第二服務。 |
| Shioaji contract／symbol helper 與 Sinopac SDK adapter | 前者是合約/標的正規化，後者是 SDK sandbox lifecycle；真 caller 與責任不同。 |
| member virtual book | member 歸因與 cash／asset ledger 責任不同，不直接套「兩個 book 就刪一個」。 |
| Memory test doubles、Library PG migration、歷史版本讀者 | 有測試／新環境／歷史 pin 消費者；不屬於現役第二 writer。 |
| compatibility route redirects、strict-live stubs、negative old-host sentinel | 分別是同頁 URL 相容、Vite filesystem alias、錯誤目標偵測；有具體用途。 |
| non-paper health-only、sandbox simulation-only | 現行能力邊界；不能藉清理順便打開自主實盤。 |
