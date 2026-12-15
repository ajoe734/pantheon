# 入口與刪除登錄 — 2026-12-15

[回到總索引](00_README.md)

## 判斷與處置

本輪實查 Pantheon 固定基線的完整 tracked source／tests／workflows／config／動態名稱與前端 1,096 個 tracked JS/TS modules。前端 AST graph 涵蓋 static imports/exports、literal dynamic imports、require、import type、alias 與 bundler resolution，再以 repository-wide 搜尋確認不在圖中的 consumer。沒有把 sparse checkout 的缺檔、檔名老舊、沒有 UI 按鈕或尚未接線直接當死碼。

| 類型 | 判定與交付 |
|---|---|
| 已無 caller、註冊、腳本或承諾消費者 | 本次直接刪除；附 before SHA／AST／reference 與保留路徑測試 |
| 舊 workflow 只允許已退休 host | 刪退休 dispatch wrapper；保留 unique E2E 演算法，F04 明確接回既有 gate，不宣稱義務已完成 |
| 有重疊責任且仍有 consumer | 指定唯一 owner、遷移 consumer、讀回／重放、再刪舊 writer；L02→L04 等不得跳步 |
| 正當的不同責任或版本相容 | 保留並寫清楚邊界；不是一律只准一個 endpoint／class |
| 已規劃且有消費契約、但 startup 未接線 | 任務化補接線，如 P3 writer、candidate Plugin1.2；不當作廢碼刪除 |

## 本次 Pantheon 實刪 17 個函式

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
| `scripts/replay_telemetry_incidents.py` | `_build_drift_report_from_event` | 無 caller 的動態 import helper；原 HTTP replay 不變，本次只跑 `--help`，未送 replay。 |

後端共 16 個修改檔案，包含 13 個 code 檔與 3 個測試檔。root Agora 與 Persona 的其餘 AST 完全相同；ledger 組逐檔 AST 與測試語意核對見 [cleanup_evidence.json](cleanup_evidence.json)。歷史文件與 evidence 留存，未用刪除歷史引用的方式製造 caller 歸零。

## 本次 execute-plans 實刪

刪除 **40 個未使用 source modules、3 個退休 host-only dispatch wrappers、15 個專屬 direct dependencies、38 個 orphan lock nodes**。沒有 dependency 升級、沒有新增 lock nodes，也沒有更動保留套件的版本。逐檔名稱、before SHA、原 importer 與 cascade 關係見前端專屬清理文件與中央 evidence 的 `frontend` 區。

| 已刪群組 | 現行責任／處置 |
|---|---|
| 舊 `LiveBffBanner` | `PlatformShell` 與 Agora layout 使用 `LiveStatusBanner`；README/env 名稱同步 |
| singleton `lib/stateMachine.ts` | 現行 entity-specific `lib/stateMachines/` 與 detail pages 保留 |
| 三個舊 Cockpit panels 與 anomaly helper chain | 現行 CockpitOverview／read-model／slim components 保留 |
| `EvolutionRunsPanel` | `EvolutionDetail` 的真實 program/runs/error readback 保留 |
| 未被使用的 barrels、v3/v4 helper、NavLink、UI/AI scaffolds | 只有確認無 app/test/config/dynamic consumer 的項目刪除；現行路由與 used UI 保留 |
| `agora-hosted-acceptance.yml` | 現行 PFG／integration gate 已覆蓋的 cases 保留；winner/narrow unique obligations 交 F04 |
| `srcm-p1-mgmt-ui-hosted-acceptance.yml` | 原 unmocked hosted spec 與 auth helper 保留；F04 接入現行 gate |
| `ppl-alloc-009-hosted-acceptance.yml` | 原跨 Persona allocation spec 保留；其 spec 自身 host/auth 也須遷移，不能只換 env 就算可跑 |

5 個正式 integration/deploy/watchdog/PFG workflows、全部 71 個 E2E 檔案、reviewed Plugin1.0/1.1、candidate1.2、catalog/loader 與 strict-live alias stubs 在本 patch 維持原 bytes。刪除 retired wrapper 不代表其 hosted 驗收已過。

## 仍有重複／分歧責任，已寫明下一個刪除出口

| 發現 | 現役唯一權威與處置 | 工作 |
|---|---|---|
| telemetry `runtime_summary` 仍自行重算帳本 | Runtime ledger 發布 facts；先逐 consumer 遷移並補欄位與排序，再刪重算、startup backfill 與專供重算的狀態。此檔仍有真 fill／corporate-action／settlement callers，不能現在整檔刪。 | L02、L03、L04 |
| Plugin admission 與 runtime status 各解析不同 descriptor | 共用 exact approved-version resolver；FE 只保留完整 pin，不另寫 latest-normalizer。 | G01、F01、F02 |
| Agora artifact 有 Bridge 與 distillation materializer 可重疊的建立路徑 | 同一 Agora artifact 版本只走既有 canonical seed materializer；Trainer 來源與 metadata 處理保留。先接 platform_sources，再遷移／刪重複 writer。 | P06 |
| Factor HTTP token subclass 與 direct async cancellation 不一致 | cancellation／reaping 語意集中原 executor；ASGI watcher 保留為協定適配器，HTTP 特例在 caller 遷移後刪。 | G03 |
| Survivorship 依測試函式名稱選讀取路徑 | 改由顯式測試依賴／port 與原資料 owner；先遷移 fixture／cleanup marker，再刪 test-name branch。 | P10 |
| deploy／refresh／restore／candidate 多入口 | 沿原 RC1 WP1.6 step4b→4c→4d→4e 及 step5/7/8 收斂；只有 L12 實作 refresh 搬移，L09 驗收 lease/freshness。 | L12、L09 |
| still-called proposal probe 的 retired-host guard | 修成既有 current-host/auth 邊界；仍被 integration gate 呼叫，不能當 dead code 刪除。 | F04 |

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

## 驗證與限制

| 範圍 | 實際結果 |
|---|---|
| Agora read client／Registry／Workspace／CAS | 178 passed |
| Persona regime／QuantLib | 45 passed |
| Persona terminal 選集 | 5 passed、1 failed；原始 HEAD 同一失敗，已列 R01。另 2 組 Python 行為檢查通過。 |
| Bootstrap／acceptance stage／served imports | 171 passed、3 Docker cases skipped |
| Member book/cost／lineage／telemetry | 128 passed、18 skipped（17 disposable PostgreSQL、1 vectorbt）；另 15 subtests passed |
| CI nightly／bridge／emitter 選集 | 28 passed、220 deselected；另 10 subtests passed |
| FE typecheck／strict-live production build／emitted graph parity | 通過 |
| FE focused jsdom | 11 files／152 tests passed；外部 config 只略過 Chromium installation globalSetup，未改 repo gate |
| 標準 FE test 命令 | 缺 Chromium binaries，在測試前停止；不能報全套 browser tests 通過 |

已對相同 scoped suites 補齊 import dependencies／tracked fixture 後重跑，沒有放寬產品 assertion。PG／Docker／optional vectorbt／browser／hosted 不具備的驗證範圍清楚保留；本次結果不是全專案所有測試通過。命令、log hashes 與帶檔名的摘要見 [cleanup_evidence.json](cleanup_evidence.json) 與 [validation_excerpt.txt](validation_excerpt.txt)。

本批包含產品 runtime，不能用 tooling-only 標籤繞過 canonical review。現行 boundary classifier 對 ledger/ops 11 檔回 unknown_paths/tooling_only=false 的結果原樣保存；此處語意分類不修改 manifest 或製造通過證明。
