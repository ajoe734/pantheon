# Supervisor 與 Auto-Worker 解阻協作修正規格 — 2026-12-21

> **狀態：** `REMEDIATION_SPECIFICATION`（開發工具與協作流程修正規格；本文件本身不修改產品執行期或任何保護護欄）  
> **適用範圍：** `ajoe734/pantheon`（`.orchestrator/rewrite/dev_plan.py`、`scripts/ai_status.py`、auto-worker skills）與本機上層 `development-supervisor`（`~/.local/share/development-supervisor/active/{board.py,plan.py,quota_transfer.py,management.py}`）  
> **關聯設計文件：** [supervisor-dev-plan.md](supervisor-dev-plan.md)、[management-ai-openclaw-dev-bridge.md](management-ai-openclaw-dev-bridge.md)、[problem-register.md](problem-register.md)  
> **查證基準：** `origin/dev` `91c02819b1a15953c3b1315bf2b0374ae409a529`（含 `PR #9100` 合併），live supervisor PID `949878`（command runtime `161b693b065ed9dd2e04114235eb14be74a482bd`），`development-supervisor` release `f24c5cba35b7`  
> **納入重核基準：** `origin/dev` `e8bdca6f636d08388c761d63294bdee7cd6c0e8f`（來源 `PR #9113`、branch `docs/supervisor-autoworker-unblock-collaboration-20261221`、commit `2ec759b77ff3a984dba75b64249c9b3827580754`）。`91c02819b1` 至 `e8bdca6f63` 間 `.orchestrator/rewrite/dev_plan.py` 與 `scripts/ai_status.py` 無異動；現行 `origin/dev` 已另含 `PR #9108`（G03）與 `PR #9118`（`WORKER-UNBLOCK-PROTOCOL-U6-20261221`，WP-U6，待 supervisor runtime promotion），`execute-plans` `PR #1247` 已合併（`7f026ba826`），本機 `development-supervisor/active` 已切換至 `20261221-u3u4u5`（`f24c5cba35b7` 仍保留於磁碟供行號對照）。

---

## 1. 背景與目標（2026-12-20/21 實測觀察）

Pantheon 的開發任務調度由**兩層 supervisor** 協作：

| 層級 | 元件與執行身分 | 職責與權限邊界 |
|---|---|---|
| **第一層：Pantheon 派工 supervisor** | `.orchestrator/supervisor.py`（PID `949878`）＋權威 `scripts/ai_status.py` | 負責 TaskStore 投影、worker 租約、review/finalize 派工與 `auto_integrator_unblock`（僅處理 CI / behind-base 合併問題）。`command_artifact_contract`（`scripts/ai_status.py:6410, 6431`；定義於 L6410，`Human/Ops` 硬性檢查於 L6431）硬性限制只有 `Human/Ops` 可增減檔案契約。 |
| **第二層：上層 `development-supervisor`** | `~/.local/share/development-supervisor/active/{supervisor.py,board.py,plan.py}`（`actor="Orchestrator"`） | 監看阻塞任務與容量，透過原生交易層 `.orchestrator/rewrite/dev_plan.py`（`apply_dev_plan`）修訂工程計畫、補充 `artifacts` 並解除範圍阻塞（設計見 [supervisor-dev-plan.md](supervisor-dev-plan.md)）。 |

### 問題摘要

在 2026-12-20 晚間至 2026-12-21 00:50Z 的 22 張補齊任務平行衝刺中，**至少 8 張任務**因「實際需修改的相鄰測試檔、同模組檔案或前端檔案不在初始 `artifacts` 契約內」而進入 `blocked (waiting_for=Human/Ops)`。核對截至 00:50Z 之權威活動紀錄後，其中 **5 張**明載於實作與本地驗證完成後遭 `handoff` 拒絕（`PR #9100`、`PR #9103`、`PR #9101`、`execute-plans PR #1247`、`execute-plans PR #1248`）；另 **3 張**為開發中提前停下申請擴充契約、尚未送交最終 `handoff`（`PR #9104` WIP 標記 Held before review、`PR #9108` 尚待 HTTP transport 遷移、`PR #9107` 僅有 Phase 1 anchor 且 Phase 2 等共享檔釋放與擴約）。分類依據詳見 `docs/deployment/evidence/DEV-TOOLING-UNBLOCK-DOC-20261221/evidence.json`。

上層 `development-supervisor` 其實有偵測到並主動嘗試解除這些阻塞，但接連被以下 **五個結構性缺口** 攔截，導致平行開發反覆停擺等待人工介入：

1. **過度粗粒度的路徑護欄**：`_SERVICE_CONTROLS` 將整個 `services/control-plane/**`（連同 BFF 單元測試與非敏感功能檔）視為敏感控制面；`scripts/` 除直屬或 `tests/` 下的 `test_*.py` 外一刀切禁用。
2. **單一倉庫硬編碼**：`board.py` 與 `dev_plan.py` 硬寫僅允許 `pantheon`，導致所有 `execute-plans` 任務（F01-FE、F04、F05）完全無法自動修訂計畫或補列檔案。
3. **`returned_review` 與開發中 anchor PR 範圍補件混用**：`board.py` 要求存在 `github_review_bridge` 時只能走 `extend_returned_scope`，導致 Phase 1 anchor PR 要求擴充 Phase 2 範圍時誤報失敗；且缺乏針對 `stale plan`／off-lock phase reservation 的有界重試。
4. **改派 owner 時未先檢查跨模型家族獨立性**：`development-supervisor` 多次嘗試將 owner 改派給與原 reviewer 同家族的 `Codex2`（原 reviewer 為 `Codex`），送出必敗 plan。
5. **共用清單（`storage-manifest.json`）爭用與非結構化求助**：多張平行任務同時宣告 `docs/operations/storage-manifest.json`，造成 writer 鎖定與 `wait`；auto-worker 缺少統一的 preflight diff 檢查與結構化 `requested_artifacts` 回報。

本文件將上述實測問題整理為 **6 個可獨立分工、保留完整安全底線的工作包（`WP-U1`–`WP-U6`）**，供 supervisor 與 auto-worker 協作修正。

---

## 2. 實測阻塞事件與失敗原因清單（2026-12-20/21 證據）

以下紀錄直接來自 live TaskStore（`ai-status.json`）、`ai-activity-log.jsonl` 與 `~/.local/state/development-supervisor/decisions.json`。

> **快照註記：** 下表所列 PR head SHA 與狀態為 2026-12-20/21 實測當時快照；納入重核時 `PR #9108` 已合併至 `origin/dev`（`e8bdca6f63`）、`execute-plans` `PR #1247` 已合併（`7f026ba826`），其餘開啟中 PR（`#9101`、`#9103`、`#9104`、`#9107`、`execute-plans#1248`）後續亦已推進 head。

| Task-ID | PR / 分支狀態 | 阻塞原因／所需檔案 | `development-supervisor` 實測錯誤或處置 | 對應程式位置 |
|---|---|---|---|---|
| `SURVIVORSHIP-TEST-BRANCH-CLEANUP-P10-20261221` | PR #9100（`cbcd754de7`，已合併 `91c02819b1`） | 缺 `scripts/cleanup_market_run_files.py`、`scripts/test_cleanup_market_run_files.py` | `cannot expand operational scripts or dispatch controls` | `.orchestrator/rewrite/dev_plan.py:195-197` |
| `AGORA-PNL-LEDGER-FACTS-READERS-20261221` | PR #9103（`a8887b34ae`） | 缺測試檔 `services/control-plane/bff/tests/test_agora_paper_book_readback.py` | `cannot expand sensitive service controls` | `.orchestrator/rewrite/dev_plan.py:23-27, 198-199` |
| `FACTOR-CANCEL-UNIFICATION-G03-20261221` | PR #9108（`d3809069f2`） | 缺同目錄 `services/control-plane/bff/agora/trading_data/router.py`、`test_trading_data.py` | `cannot expand sensitive service controls` | `.orchestrator/rewrite/dev_plan.py:23-27, 198-199` |
| `BE-PLUGIN-120-REGISTRY-RELEASE-20261221` | `todo`（等 F01-FE） | `services/control-plane/**` 範圍調整 | `cannot expand sensitive service controls`、`dispatcher still reserving a launch, retry after handoff` | `.orchestrator/rewrite/dev_plan.py:23-27, 198-199`、`board.py:350-360`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L384-394 `taskstore_window`） |
| `FE-RETIRED-WORKFLOW-OBLIGATIONS-F04-20261221` | `execute-plans` PR #1248（`2e287394da`） | 缺 10 個 FE 檔（PFG workflows、E2E、Vitest、`crawl_final.mjs`） | `wrong actor or project` | `board.py:320-322`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L19-24, 348-356）、`dev_plan.py:74-79, 158-163, 208, 215-216, 234-235`（原稿 L226 實為副檔名檢查） |
| `FE-PLUGIN-120-RELEASE-CATALOG-20261221` | `execute-plans` PR #1247（`080f61948b`） | 缺 `src/agora/plugins/PluginRuntime.ts`、`catalog.ts` | 跨倉庫無法自動擴充（硬要求 `pantheon`） | `board.py:320-322`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L19-24, 348-356）、`dev_plan.py:158-163, 208, 215-216, 234-235` |
| `FE-STRATEGY-HEALTH-STATUS-MAP-20261221` | `todo`（`execute-plans`） | FE 計畫修訂 | `wrong actor or project` | `board.py:320-322`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L19-24, 348-356） |
| `FUNDAMENTALS-GATE-RESIDUALS-P09-20261221` | PR #9107（`6535ee766a`） | Phase 2 需補 `services/source_ingestion/candidate_pool_market_feed.py` 與對應測試 | `need a verified scope correction on returned work` | `board.py:229-234, 262-264, 269-270`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L240-247, 296-299, 304-305）、`dev_plan.py:28-40`（原稿 L266 實為 `if not fields: return`） |
| `PERSONA-TOOL-P01-RECEIPT-WIRING-20261221` | PR #9101（`21edf50e90`） | 審查退修要求補 `services/persona/test_tool_capability_requests.py` | `stale plan PERSONA-TOOL-P01-RECEIPT-WIRING-20261221` | `dev_plan.py:571`（`stale plan` CAS 檢查）與 `board.py` 交易層 |
| `AGORA-PLATFORM-SOURCES-LOADER-20261221` | PR #9104（`3491620dd9`） | 需補 `runtime.py`、`routers/ingest_operations.py`、`persona_source_reconciler.py`、`configured.py`；共用 `storage-manifest.json` | 主動 `wait`（共用清單寫入者未釋放） | 多卡宣告同一個 `docs/operations/storage-manifest.json` |
| `P02`、`P03`、`ACCEPTANCE-NO-NATURAL-WAIT-PROBES`、`L09`、`P08` | 派工／改派階段 | supervisor 嘗試把 owner 改派給 `Codex2`（原 reviewer 為 `Codex`） | `reviewer independence` | `development-supervisor` 改派篩選未濾除同模型家族 |

> **正確保留阻塞的對照例：** `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208`（12/14 舊卡）真正等待 F01 1.2.0 正式發行與 G02 實作完成，**不得**被自動解除。

---

## 3. 六大協作修正工作包（`WP-U1` 至 `WP-U6`）

### WP-U1｜細化 `_SERVICE_CONTROLS`，區分真正安全控制面與一般 BFF／測試

- **歸屬層：** `ajoe734/pantheon`
- **修改檔案與函式：**
  - `.orchestrator/rewrite/dev_plan.py`：`_SERVICE_CONTROLS`（L23–27）、`_check_new_file`（L183–199）、`_artifacts`（L202–236）
  - `.orchestrator/rewrite/test_dev_plan.py`
- **具體改法：**
  1. 移除 `_SERVICE_CONTROLS` 頂層一刀切的 `"control-plane"` / `"control_plane"`，改採「**敏感控制面精細黑名單 ＋ 非敏感子樹同領域白名單**」。
  2. **永久禁止自動擴充（安全控制面黑名單）**：
     - `services/broker/**`、`services/capital/**`、`services/execution/**`、`services/governance/**`、`services/deployment/**`、`services/dev-paper-principal-issuer/**`、`services/runtime-manager/**`、`services/paper_fleet_reconciler/**`
     - `services/runtime_auth.py`、`services/runtime_auth_inbound.py`、`services/service_token_file.py`
     - `services/control-plane/bff/auth/**`、`services/control-plane/bff/governance/**`、`services/control-plane/bff/admin/**`（目前 `origin/dev` 尚未建立，作為防禦性前綴黑名單）
     - 任一層級路徑名稱或檔名含有 `auth`、`token`、`credential`、`secret`、`permission`、`rbac`、`oauth`、`signing` 之檔案（例如 `test_auth*.py` 亦須維持人工授權）。
  3. **僅在 `scope_request=True`（owner 主動求助且為一般 Dev 任務）時允許自動擴充**：
     - **BFF 單元測試放行**：當任務既有 `artifacts` 已包含 `services/control-plane/bff/**` 下的任一檔案，允許補入該服務的單元測試（`services/control-plane/bff/**/test_*.py` 或 `services/control-plane/bff/**/tests/test_*.py`，排除上述敏感檔名）。
     - **同父目錄 sibling 檔案放行**：當任務既有 `artifacts` 已包含某個非敏感子目錄（例如 `services/control-plane/bff/agora/trading_data/factor_executor.py`），允許補入**同一父目錄**下的非敏感產品檔或測試檔（例如 `router.py`、`test_trading_data.py`），不得跨子領域擴權（例如不得從 `trading_data` 擴至 `auth` 或其他服務）。
- **不可破壞的不變量：**
  - 非 `scope_request`（純背景調整）不得自動擴充 `services/control-plane/**`。
  - 凡涉及資金、下單、治理、授權、憑證、簽章或部署控制面，一律維持 `Human/Ops` 審核。
- **確定性驗收測試（正反案例）：**
  - 正例：L02 情境（既有 `bff/agora/trading_room/paper_book_readback.py` → 補 `bff/tests/test_agora_paper_book_readback.py`）通過；G03 情境（既有 `bff/agora/trading_data/factor_executor.py` → 補同目錄 `router.py`、`test_trading_data.py`）通過。
  - 反例：嘗試補 `services/control-plane/bff/auth/router.py`、`services/control-plane/bff/governance/router.py`、`services/broker/main.py`、`services/runtime_auth.py` 或跨子服務補 `services/control-plane/persona/main.py`（原卡僅有 `bff/agora/**`）全數拒絕。

---

### WP-U2｜將 `scripts/` 規則改為明確運維／派工／部署黑名單 ＋ 任務歸屬驗證

- **歸屬層：** `ajoe734/pantheon`
- **修改檔案與函式：**
  - `.orchestrator/rewrite/dev_plan.py`：`_check_new_file`（L195–197）、`_artifacts`（L202–236）
  - `.orchestrator/rewrite/test_dev_plan.py`
- **具體改法：**
  1. 保留硬黑名單（**永禁自動擴充**）：
     - 任務權威與狀態控制：`scripts/ai_status.py`、`scripts/ai-status.sh`、`scripts/human-ops-status.sh`、`scripts/canonical-task-state-binding.sh`
     - Git／分支／發布／部署／租約控制：`scripts/git/**`、`scripts/deploy*`、`scripts/compensate*`、`scripts/cross_repo_release*`、`scripts/auto_deploy*`、`scripts/dev_environment_lease*`、`scripts/run_with_dev_environment_lease.sh`、`scripts/disposable_container.py`
     - 任意 `.sh` 運維腳本或含 `supervisor`／`bridge`／`token`／`secret`／`grant` 之腳本
  2. 在 `scope_request=True` 時，允許補入非黑名單 `scripts/*.py`（如 `scripts/cleanup_market_run_files.py` 與 `scripts/test_cleanup_market_run_files.py`），**但必須滿足以下歸屬驗證之一**：
     - 該檔為 `test_*.py`，且對應的產品模組已在原任務 `artifacts` 中；或
     - 該精確路徑已明列於任務原始不可變 `brief` 或 `acceptance` 文字中；或
     - 該檔與任務既有 `artifacts` 之間存在靜態直接引用（import／明確字串路徑）且不在黑名單內。
- **不可破壞的不變量：**
  - Worker 不可透過 `scope_request` 取得修改派工、狀態權威、Git 流程或部署腳本的權限。
  - 所有補列檔案仍須經過既有獨立跨模型審查與 Branch CI。
- **確定性驗收測試（正反案例）：**
  - 正例：P10 情境（任務已明確提及並測試 `scripts/cleanup_market_run_files.py` / `scripts/test_cleanup_market_run_files.py`）通過。
  - 反例：補 `scripts/ai_status.py`、`scripts/git/task_start.sh`、`scripts/deploy_nonprod_vm.sh`、`scripts/run_with_dev_environment_lease.sh`、或與任務完全無關的 `scripts/unrelated_tool.py` 全數拒絕。

---

### WP-U3｜支援已註冊的 `execute-plans` Dev 倉庫

- **歸屬層：** `ajoe734/pantheon`（`dev_plan.py`）＋ 本機 `development-supervisor`（`board.py`）
- **修改檔案與函式：**
  - `pantheon:.orchestrator/rewrite/dev_plan.py`：`_authority`（L48–96，Pantheon 限制在 L74–79）、`_editable`（L158–172，Pantheon 限制在 L160–163）、`_artifacts`（L202–236，Pantheon 限制在 L208, 215–216, 234–235）、`_dependencies`（L239–261，Pantheon 限制在 L253–255）、新增 `_check_new_file_execute_plans(path, *, task, scope_request)`
  - `pantheon:.orchestrator/rewrite/test_dev_plan.py`
  - `development-supervisor/active/board.py`：`extend_returned_scope`（`f24c5cba35b7` L229–255，倉庫檢查在 L238–241；現行 `20261221-u3u4u5` L240–290）、`validate_pantheon` → 建議保留相容別名並擴充為 `validate_registered_dev_repo`（`f24c5cba35b7` L313–347，倉庫檢查在 L320–322；現行 `20261221-u3u4u5` `_task_repo_scope` L19–24 與 `validate_pantheon` L348–380）
  - `development-supervisor/active/test_native.py`
- **具體改法：**
  1. 取消 `"pantheon"` 單一倉庫硬編碼，改讀 `.orchestrator/config.json` 中 `coordination.repositories` 已註冊清單，白名單限於 canonical repo ID `{"pantheon", "execute_plans"}`（對應 `.orchestrator/config.json` `coordination.repositories` 與 `.orchestrator/multi_repo_registry.py:28, 446-495` 之 `validate_task_repository_scope` 回傳值，其 `display_name` 與 artifact 前綴為 `execute-plans`，repo slug 為 `ajoe734/execute-plans`）。
  2. **維持單一任務單一倉庫**：同一任務的所有 `artifacts`（既有與新增）與 `target_repo` 必須解析為**同一個** repository；嚴禁單一任務同時涵蓋 `pantheon:` 與 `execute-plans:`。
  3. 維持環境鎖定：`environment == "dev"`、`target_branch == "dev"`。
  4. 新增 `execute-plans` 專屬 `_check_new_file_execute_plans`：
     - **永久禁止自動擴充**：`.github/**`、`package.json`、`package-lock.json`、`pnpm-lock.yaml`、`vite.config.*`、`tsconfig*.json`、`.env*`、auth/token/credential 設定與任何部署設定。（如 F04 確實要修改 `.github/workflows/pfg-*.yml`，仍須由 `Human/Ops` 審核。）
     - **允許 `scope_request=True` 擴充**：與既有 `artifacts` 同功能子樹下的 `src/**/*.ts`、`src/**/*.tsx`、`src/**/*.test.ts(x)` 與 `e2e/*.spec.ts`（例如 `src/agora/plugins/PluginRuntime.ts`、`src/agora/plugins/catalog.ts`）。
- **不可破壞的不變量：**
  - 拒絕未註冊倉庫、非 `dev` 分支、跨倉庫混寫、`execute-plans` 的 `.github/workflows/**` 與套件依賴檔自動擴充。
- **確定性驗收測試（正反案例）：**
  - 正例：F01-FE 情境（既有 `execute-plans:src/agora/plugins/loaderMap.generated.ts` → 補 `src/agora/plugins/PluginRuntime.ts` 與 `catalog.ts`）通過。
  - 反例：補 `execute-plans:.github/workflows/pfg-agora-journey-e2e-hosted-acceptance.yml`、補 `execute-plans:package.json`、或把 `pantheon:` 路徑加進 `execute-plans` 任務全數拒絕。

---

### WP-U4｜分離「已退修 PR」與「Anchor PR 補範圍」，並加上有界 CAS 重試

- **歸屬層：** 本機 `development-supervisor`（`board.py`、`supervisor.py`）＋ `ajoe734/pantheon`（`dev_plan.py`）
- **修改檔案與函式：**
  - `development-supervisor/active/board.py`：`extend_returned_scope`（`f24c5cba35b7` L229–255；現行 `20261221-u3u4u5` L240–290）、`apply_contract`（`f24c5cba35b7` L258–310；現行 `20261221-u3u4u5` L292–345）
  - `pantheon:.orchestrator/rewrite/dev_plan.py`：`_editable`（L158–172）、`_RESERVED`（L28–40）、`_prepare` CAS 檢查（L571）
  - 對應測試：`development-supervisor/active/test_native.py`、`pantheon:.orchestrator/rewrite/test_dev_plan.py`
- **具體改法：**
  1. 在 `board.py:apply_contract` 區分兩種情境：
     - **情境 A（`returned_review` 退修補件）**：維持現行 `extend_returned_scope` 嚴格檢查（`github_review_bridge` 與原退修 review 綁定不變，僅允許新增檔案並遞增 `generation`）。
     - **情境 B（開發中／Phase 1 anchor PR 要求補範圍）**：當任務為 `blocked`、`waiting_for == "Human/Ops"`、**無**進行中的 `review_decision_intent`、**無** `integration_receipt`、且具明確 `scope_request` 時，允許走單一原子交易補列檔案並 `reopen` 恢復 `in_progress`；若存在已綁定的 `github_review_bridge` 但尚未進入核准終態，完整保留其不可變欄位或明示拒絕理由（不得泛報 `need a verified scope correction on returned work`）。
  2. 對瞬時競態（`stale plan`、`dispatcher still reserving a launch`、`affected or unattributable off-lock phase reservation` / exit code `75`）加入**有界重試**：
     - 最多重試 **3 次**，退避間隔 **8–15 秒**（含 jitter）。
     - 每次重試皆**重新讀取**最新權威 snapshot 並重算 `expected_sha256` CAS digest，確認任務仍處於 `blocked`/`todo` 且未改變既有決定；絕不使用舊 digest 盲重送。
     - 超過 3 次仍忙碌才寫入 `decisions.json` 並延至下一輪巡檢。
- **不可破壞的不變量：**
  - 嚴禁繞過 `review_decision_intent`、`integration_receipt` 或已核准 head 的凍結保護。
  - 嚴禁覆寫既有 `github_review_bridge` 審查證據或偽造退修紀錄。
- **確定性驗收測試（正反案例）：**
  - 正例：模擬 P09 Phase 1 anchor PR（blocked + `waiting_for=Human/Ops` + `requested_artifacts`）可正確補件恢復；模擬 1 次 exit 75 / `stale plan` 後重新讀 snapshot 成功 commit。
  - 反例：任務已有 `review_decision_intent` 或 `integration_receipt` 時仍拒絕自動改契約；連續 3 次 busy 後停止並保留明確診斷。

---

### WP-U5｜修正 `development-supervisor` 改派邏輯的跨模型家族預檢

- **歸屬層：** 本機 `development-supervisor`
- **修改檔案與函式：**
  - `~/.local/share/development-supervisor/active/plan.py`、`quota_transfer.py`、`management.py`
  - `~/.local/share/development-supervisor/active/test_quota_transfer.py`
- **具體改法：**
  1. 依 `AGENTS.md`（Review Independence）集中定義單一家族對照函式：
     - 家族 A：`{"Claude", "Claude2"}`
     - 家族 B：`{"Codex", "Codex2"}`
     - 家族 C：`{"Antigravity", "Antigravity2"}`
  2. 改派 `owner` 前先過濾候選清單，強制滿足 `family(candidate_owner) != family(task["reviewer"])`。
  3. 若當前唯一空閒槽與原 `reviewer` 同家族：
     - 檢查是否存在第三個健康且有容量的模型家族可同時接任 `reviewer`；若有，先評估合法的雙角色輪換計畫（須保留跨家族檢查）；
     - 若沒有可用第三家族，直接跳過本次改派並記錄 `no_cross_family_capacity`（非錯誤 failure），避免反覆送出必被拒絕的 `reviewer independence` 計畫（如 2026-12-21 的 P02、P03、L09、P08、`ACCEPTANCE-NO-NATURAL-WAIT-PROBES`）。
- **不可破壞的不變量：**
  - 絕不允許同家族審核（除非依既有規則明確記錄無其他家族容量之例外，本工作包不自動建立例外）。
- **確定性驗收測試（正反案例）：**
  - 正例：原 `owner=Antigravity, reviewer=Codex`，僅 `Codex2` 空閒時，自動跳過 `Codex2`（不產生 `reviewer independence` failure）；若有 `Claude` 空閒則可選 `Claude` 或合法輪換。
  - 反例：任何導致 `family(owner) == family(reviewer)` 的計畫在送出前就被預檢擋下。

---

### WP-U6｜Auto-Worker 結構化範圍求助協議、開卡前掃描與 `storage-manifest.json` 去爭用

- **歸屬層：** Auto-Worker skills / prompt 規範、協調端開卡流程與 `scripts/ai_status.py`（非破壞性規範強化）
- **修改範圍：**
  - `.orchestrator/skills/` 對應 worker handoff / blocker 指引（以及 `scripts/ai_status.py` 僅在需要支援結構化 `requested_artifacts` 參數時做向後相容擴充）
  - 協調端開卡流程檢核清單
- **具體改法：**
  1. **Auto-Worker 側 — Preflight diff 與結構化求助**：
     - 在大量寫碼前與 `handoff` 前，執行 `git diff --name-only origin/dev` 並與當前 `task["artifacts"]` 比對。
     - 一旦確認需要修改契約外的檔案，**立即**以結構化 `requested_artifacts`（精確倉庫相對路徑清單）＋理由回報 blocker（對應 `board.py:260`（`f24c5cba35b7`；現行 `20261221-u3u4u5` L294）既有的機械解析欄位），不要等到完整開發與 CI 跑完才被 handoff gate 擋下。`scripts/ai_status.py`（`command_blocker`）與已合併之 `PR #9118`（`WORKER-UNBLOCK-PROTOCOL-U6-20261221`，`.orchestrator/skills/worker-artifact-scope-preflight.md`）現行指令語法為 `blocker <task-id> <reason> Human/Ops artifact-contract <exact-paths...>`。
  2. **Auto-Worker 側 — `docs/operations/storage-manifest.json` 去爭用**：
     - 平行開發任務若初始契約**未**包含 `docs/operations/storage-manifest.json`，**嚴禁**自行修改該檔案。
     - 改將完整 runtime budget（`cadence`、hosted 規模筆數與 bytes、每日成長、上限、清理方式、對應建議 manifest entry）寫入該任務專屬的 `docs/deployment/evidence/<TASK-ID>/evidence.json`（並標記 `manifest_sync_required: true`）。
     - 後續由單一序列化的 manifest sync 任務或已完成所有依賴的收尾步驟統一合入 `docs/operations/storage-manifest.json`，徹底消除多卡爭搶同一檔案導致的 `wait` 與衝突。
  3. **協調端／開卡側 — 初始 `TASK_ARTIFACTS` 完整性預檢**：
     - 建卡時除目標模組與直接測試外，應先以 `git grep -l <module_name>`（限定 `origin/dev`）掃描直接 import／斷言該模組的相鄰測試（例如 `services/control-plane/bff/tests/test_agora_paper_book_readback.py`）與同目錄 `router.py`，一併納入初始契約。
     - 只有在兩張卡確實必須修改同一個檔案且具資料先後相依（例如 FE 1.2.0 `source_digest` → BE registry pin）時才設定 `depends_on`；避免為了共寫 `storage-manifest.json` 或 `persona_cycle_controller.py` 而過度序列化無關功能。
- **不可破壞的不變量：**
  - `storage-manifest.json` 的 runtime budget 揭露義務（`AGENTS.md`）維持不變，僅將「平行紀錄（`evidence.json`）」與「集中註冊（`storage-manifest.json`）」解耦。
  - 結構化 `requested_artifacts` 僅代表請求，仍須經 `WP-U1`–`WP-U4` 護欄或 `Human/Ops` 核准才能寫入任務契約。

---

## 4. 不可妥協的安全底線（Security & Governance Invariants）

不論上述六項工作包如何實作，以下底線一律不得放寬：

1. **不得自動核准或代簽**：supervisor 不得替 reviewer `approve`、不得替 `Human/Ops` `operator_accept`、不得繞過跨模型獨立審查或 GitHub required checks。
2. **控制面與供應鏈絕對隔離**：永久禁止透過自動範圍擴充修改 `.orchestrator/**`、`scripts/ai_status.py`、`scripts/git/**`、`.github/workflows/**`、`AGENTS.md`、`CODEOWNERS`、`Dockerfile*`、`docker-compose*`、`package*.json`、`pnpm-lock.yaml`、部署/補償腳本、金鑰/憑證與 `broker`/`capital`/`execution`/`governance`/`auth` 安全控制面。
3. **保留真實外部與產品前置阻塞**：不得自動解除真正的產品/環境相依（例如 `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208`、`Human/Ops` operator hold、`live`／資金影響／生產環境任務）。
4. **單一任務單一倉庫**：禁止在同一張任務的 `artifacts` 內混用 `pantheon:` 與 `execute-plans:`。
5. **全流程可稽核**：每次自動補件或改派都必須寫入權威 TaskStore V2 event log 與 `dev_plan_revised` 稽核事件，禁止手改 JSON 或刪除歷史失敗紀錄。

---

## 5. 分工、執行順序與驗證方式

### 建議平行順序

| 批次 | 工作包 | 歸屬層 | 可並行性與相依 |
|---|---|---|---|
| **第一批** | `WP-U1` ＋ `WP-U2` | `pantheon` `.orchestrator/rewrite/dev_plan.py` | 建議同一 owner 一次交付並共跑 `test_dev_plan.py`，避免同檔衝突 |
| **第一批** | `WP-U5` | `development-supervisor` `plan.py` / `quota_transfer.py` / `management.py` | 與 Pantheon repo 完全獨立，可立即平行 |
| **第一批** | `WP-U6` | Auto-Worker skills / 開卡檢查規範 | 與 `dev_plan.py`／`board.py` 無程式碼衝突，可立即平行 |
| **第二批** | `WP-U3` | `pantheon` `dev_plan.py` ＋ `development-supervisor` `board.py` | 在 `WP-U1`/`WP-U2` 合併後接續 `dev_plan.py`；跨層契約對齊 `execute-plans` 規則 |
| **第二批** | `WP-U4` | `development-supervisor` `board.py` ＋ `pantheon` `dev_plan.py` | 與 `WP-U3` 共用 `board.py` / `dev_plan.py`，建議序列合流或由同一 owner 執行 |

### 隔離驗證指令

沿用 [supervisor-dev-plan.md](supervisor-dev-plan.md) 的隔離驗證方法（不碰 live TaskStore 或共享 worktree）：

```sh
# 1. Pantheon dev_plan 單元與整合測試（含隔離 board.py 副本）
adapter=$(mktemp -d)
cp "$HOME/.local/share/development-supervisor/active/"*.py "$adapter/"
AI_NAME=Codex DEV_PLAN_BOARD_DIR="$adapter" timeout 90 \
  .venv-pantheon/bin/python3 -m pytest -q .orchestrator/rewrite/test_dev_plan.py

# 2. development-supervisor 原生與改派回歸測試（WP-U3/U4/U5）
python3 -m unittest discover -s "$HOME/.local/share/development-supervisor/active" -p 'test_*.py'
```

> **交付狀態註記：** 原快照後 `WP-U6` 已透過 `PR #9118` 合併至 `origin/dev`（待 runtime promotion），本機 `development-supervisor/active` 亦已切換至 `20261221-u3u4u5`；**本文件本身不修改任何程式碼或護欄**，各工作包仍須分別完成獨立跨模型審查、Branch CI 與既有 runtime promotion 流程。

---

## 6. Runtime Budget（遵守 `AGENTS.md` 規定）

本規格所列的六項修正均屬開發工具與協作流程層：

- **排程與產品主機影響：** 不新增任何定時排程、不新增產品容器寫入、不建立第二套 TaskStore 或平行 JSON 佇列。
- **持久化寫入與上限：**
  - 每次成功計畫修訂維持既有 1 筆 `dev_plan_revised` 稽核事件（單筆上限 1 MiB）寫入 `ai-activity-log.jsonl`（預設 5 MiB 輪替、保留最近 1000 行）與 V2 event log。
  - `WP-U4` 的 CAS 重試硬上限為 **3 次／事件**（8–15s jitter），避免忙碌狀態下產生事件放大。
  - `decisions.json` 為單任務覆寫結構，總大小隨活躍任務數線性有界。
  - `WP-U6` 的 runtime budget 紀錄沿用既有 `docs/deployment/evidence/<TASK-ID>/evidence.json`，不新增額外檔案類型。
