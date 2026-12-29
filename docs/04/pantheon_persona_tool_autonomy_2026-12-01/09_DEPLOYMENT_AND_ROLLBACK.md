# 推出、觀測與回滾規格

版本 1.0 · 2026-12-01。以下是後續實作交付時的操作規格。docs PR 的 scope 為工程文件。

## 逐階段推出

| 階段 | 暴露範圍及順序 | 必看訊號 | 可逆操作與驗證 |
|---|---|---|---|
| P0 | 先取得 live identity；以單一試行租戶、普通 Persona、指定 runner 做 session 測試，再逐 runner 展開 | catalog coverage、purpose 誤判、未知／退化、原生回件成功率、原 turn 大小與耗時 | 取消該 runner 的擴充 binding，回到先前允許 profile；驗舊 session 拒絕新能力、三個原 broker tools 仍可用、會診 deny-all |
| P1 | 先開收件與唯讀查詢，再對可撤回的小範圍能力啟用 decision→profile revision | request backlog、重複與衝突、decision 未套用、runtime readback 與 revision 差距 | 暫停套用新 grant，保留已收需求及審核紀錄；若已生效，透過治理發新撤回 revision，重試進行中命令，核對零次擴權 |
| P2 | 逐項開放行情、統計、實驗；先在隔離 research 環境凍結資料與基準 | owner receipt coverage、quota／timeout、重播一致性、資料授權、樣本回退、禁止交易路徑 | 停該工具的新接單，依 owner 與授權處置在途工作；回到已通過版本，重跑凍結基準，證據依原 ref 可讀 |
| P3 | 先產生量測，再於小範圍下一輪 OODA 唯讀呈現，最後讓治理處理生命週期建議 | 未知成本比例、同一 attempt 重複計費、經驗被引用率、版本混用、撤權傳播 | 停用新投影或回到舊 Harness；保留 owner receipts 和歷史決策。撤權持續有效，回滾 prompt 或軟體均不得復權 |
| OSS-A | 使用原 CI 定時入口；以一組有代表性的元件做 baseline/candidate 比對，逐組擴大 | 最後成功掃描、未涵蓋群組、registry 錯誤、衝突、逾期建議、候選與生效版本 | 單獨停候選升級或回復最後通過的 lockfile／映像；若舊版有重大風險，依 owner 決議隔離並記錄處置 |

## 失敗時的決策

- **權限或租戶隔離失敗**。先停受影響能力與未完成的授權，重新讀取治理決議與有效 profile，查受影響的 run。保留不可變稽核資料。恢復服務需同時驗證舊 session 與新 session。
- **工作延遲或上游不穩定**。允許其他研究工作繼續。把缺失的 owner 回讀、最後 checkpoint、重試識別與費用狀態附在原 case。依是否已受理及是否可能產生副作用選擇重讀／重試，避免重複計費。
- **發行判定**。沿用倉庫 dev 的 deployed / accepted 語義。映像版本與服務健康由 manifest 證實；功能探測失敗記「已部署，未驗收」並交 owner 修復，不新增 dev 發布阻斷條件。服務實際不健康依原發布程序回退。可獨立暫停有缺陷的 capability。staging、production 依原發行規則執行。[倉庫規則](../../../AGENTS.md)

## 運行預算與資料相容

以實測的「每日工作 Persona 數 N、每人輪數 R、每輪實際 attempts A、每筆序列化 bytes B」估算新增紀錄 N×R×A 及每日 bytes N×R×A×B。大型輸出按 artifact 引用儲存，對 artifact 另量測分布。每個新增 writer 均須填列實際規模、峰值、上限、retention、負責清理者、刪除條件與 hosted 空間回讀，依倉庫規範加入既有清冊。OSS-A 的 cadence、保留上限與 Actions artifact 預算見工作單。

回滾演練包含既有未帶新欄位的資料、已核准但尚未套用的 request、已撤權的舊 session、晚到的子工作、讀取歷史研究所需的舊 schema。遇未知 schema 或版本時停止寫入；保留原始收據以便重播。回復發行版本、更新權限與清除資料由各自 owner 依序執行。

## Dev 受管 MCP 歷史回滾遮罩一次性既有 Owner 復原與撤回

本節僅針對已驗證的單一歷史回滾缺陷（`FIX-PERSONA-TOOL-MCP-READBACK-HOSTED-REGRESSION-20261228`）：`52153219426` 部署 `#9425`（`5315764898`）失敗並回復至僅管理兩項且使用 CLI `config get` 的舊版 `1c0f69fc9c` 時，舊版把新增的第三項 `pantheon-research-worker-gateway-mcp` 視為外部項目，並依歷史 Compose 鍵型（Adapter 僅有 `PERSONA_TOOL_BROKER_TOKEN`、無 `PERSONA_TOOL_BROKER_URL`）將 CLI 輸出的 `"__OPENCLAW_REDACTED__"` 寫回 `openclaw.json` 的 `env.PERSONA_TOOL_BROKER_TOKEN`。可重現隔離回歸位於 `services/openclaw-gateway-adapter/tests/test_persona_agent_sync_real_openclaw.py`（釘選 `ghcr.io/openclaw/openclaw:2026.7.1@sha256:6a31d44b2944e7adcd2b582bf6fb463111264ebca97a0201795b799135bd102c`、無網路、純虛構資料）；證據見 `docs/deployment/evidence/FIX-PERSONA-TOOL-MCP-READBACK-HOSTED-REGRESSION-20261228-DEV-5/evidence.json`。

### 適用邊界與硬性禁令

- 本程序**不是**通用修復規則，也不授權略過 `checked_mcp_servers`、放寬自動 `ensure_governed_mcp_servers` 對遮罩或未知登錄的拒絕、或追認任意 redacted 形狀。
- 僅限既有 `openclaw-gateway-adapter` owner 在單次覆核全部條件成立時執行；不新增服務、常駐腳本、排程或 API。
- 不觸及任何真實憑證值、不複製或輸出原始 `openclaw.json` / sidecar 內容、不變更 Governance grant / profile revision / 試點狀態，也不代表模型自然取用通過。
- 本文件本身不構成對 hosted dev 執行寫入的授權；實際處置須由原 owner 於另行確認後執行。

### 前置覆核（缺一不可）

1. **無並行發版**：確認無執行中的 `nonprod-deploy.yml`，並以既有 `scripts/dev_environment_lease.py` 核對 dev 環境無其他持有者。
2. **鎖定同版與程式摘要**：記錄並固定當前 hosted release pair（`frontend`、`backend`、`pair` 三鍵缺一不可，且皆須為非空無前後空白字串；`None`、`{}`、缺欄、空值或額外鍵皆回報 `release_pair_unavailable` 並零寫入），並在既有 `openclaw-gateway-adapter` 容器內確認部署中的 `services/openclaw-gateway-adapter/main.py` 與 `integrations/openclaw/persona_agent_sync.py` SHA-256 與預期版本一致。
3. **來源與稽核連續性**：核對 Gateway `config-io` 稽核 metadata（僅時間、類別、位元組差與相鄰雜湊連續性），確認自 `2026-12-27T18:59:18Z`（`+813` bytes）與 `2026-12-27T19:55:30Z`（`-297` bytes）後，無任何其他來源不明的 `mcp.servers` 寫入。
4. **唯讀預檢（僅回傳布林、計數、固定標籤與 SHA-256）**：
   - `openclaw.json` 為純 JSON 物件，且根層、`mcp`、`mcp.servers`、`agents` 皆不含 `$include`。
   - 計算並保存 canonical `pre_servers_sha256` 與 `pre_agents_sha256`（`json.dumps(..., sort_keys=True, separators=(",", ":"))`）。
   - 因 `pantheon-research-authority-mcp` 的啟用政策採 `any(...)`，不得僅依 `governed_mcp_activation(env)` 判定；必須**同時**核對全部 7 個歷史開關（`PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED`、`PERSONA_MARKET_DATA_MCP_ENABLED`、`PERSONA_MARKET_DATA_OWNER_APPROVED`、`PERSONA_RESEARCH_WORKER_MCP_ENABLED`、`PERSONA_RESEARCH_BACKTEST_ENABLED`、`PERSONA_QUANTLIB_PRICING_ENABLED`、`PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED`）獨立皆為啟用，且由目前 `env` 建出的完整三項與**獨立的歷史全開基準**完全相等（任一缺漏或關閉即 `activation_policy_mismatch`、零寫入）。
   - `set(servers) == set(GOVERNED_MCP_SERVERS)`（無額外／缺少項目）。
   - 兩個舊項（`pantheon-market-data-mcp`、`pantheon-research-authority-mcp`）必須與**獨立的歷史全開基準** `build_governed_mcp_server_entry(sid, ALL_THREE_MCP_ENV)` 扣除 `MCP_BROKER_REFS` 後逐鍵完全相等，且 `governed_mcp_shape_mismatches == []`。
   - `pantheon-research-worker-gateway-mcp` 的 `governed_mcp_shape_mismatches` 嚴格等於 `["broker_refs"]`，且其完整物件與獨立的歷史全開基準相比，**唯一差異**為 `env.PERSONA_TOOL_BROKER_TOKEN == "__OPENCLAW_REDACTED__"`（`PERSONA_TOOL_BROKER_URL_SECRET` 必須仍為 `"${PERSONA_TOOL_BROKER_URL}"`）。
   - `deny_all_agent_violations(agents) == []`。

### 鎖內單次既有 Owner 復原步驟

在既有 `openclaw-gateway-adapter` 容器內，於既有共享鎖 `with agent_registry_lock():` 保護下執行：

1. **鎖內重讀與並行 CAS 覆核**：重新讀取原始 `openclaw.json` 與目前完整有效的 release pair（固定或即時值為 `None`、`{}`、缺欄、空值、額外鍵或讀取失敗回報 `release_pair_unavailable`；寫入前原始檔不可讀回報 `raw_config_unavailable`），確認 `pre_servers_sha256`、`pre_agents_sha256`、完整 release pair、全部 7 個歷史開關、與獨立歷史全開基準一致的完整三項結構與 `deny_all_agent_violations == []` 仍完全相符；任一不符立即中止且零寫入。
2. **記憶體快照**：僅於記憶體深拷貝 `previous_servers = copy.deepcopy(servers)`，供有條件失敗回復使用，不寫入磁碟或日誌。
3. **單欄暫存還原**：建立 `staged_servers = copy.deepcopy(servers)`，**僅**將 `staged_servers["pantheon-research-worker-gateway-mcp"]["env"]["PERSONA_TOOL_BROKER_TOKEN"]` 設回未展開引用 `"${PERSONA_TOOL_BROKER_TOKEN}"`，兩舊項維持原 flags-only 狀態。
4. **釘選 CLI 單欄寫回與異常處理**：執行 `openclaw config set mcp.servers <canonical staged_json> --strict-json --replace`。若逾時（`recovery_write_timeout`）、拋出 I/O 例外或 exit code 非 0（`recovery_write_failed`），必須在**第一次**失敗後讀回即完整核對原始 `openclaw.json`（無 `$include` 且可解析）、完整 release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、全部 7 個歷史開關與獨立歷史全開 expected builder，以及 `mcp.servers` 必須嚴格等於 `previous_servers` 或 `staged_servers`；若寫後狀態或 release pair 不可讀／不完整／不明，立即停止寫入並回報 `post_write_state_unknown`（`rolled_back=False`）。一旦在首次讀回看到任何並行變動（包含 `expected`、外部 server，或 `agents.list`／release pair／啟用條件異動），立即停止並回報 `rollback_skipped_concurrent_change`（`rolled_back=False`、零回復寫入），**不得**延後到第二次讀回而因碰巧讀到 `staged_servers` 覆寫外部終態。若首次讀回全部不變式皆相符且 `mcp.servers` 仍逐欄等於 `previous_servers`，回報原失敗分類（零回復寫入、`rolled_back=False`）；僅當首次讀回確認全部不變式相符且目前狀態精確等於可歸屬的 `staged_servers` 時，才進入「有條件失敗回復」（並保留寫前再驗）。
5. **暫存 readback 驗證**：立即重讀原始 `openclaw.json` 與完整 release pair；若讀取／解析／`$include` 或 release pair 讀取／完整性驗證失敗，立即停止寫入並回報 `post_stage_readback_unavailable`（`rolled_back=False`，不與寫前 `raw_config_unavailable` 混用）。若 release pair、全部 7 個歷史開關／expected builder、`agents.list` SHA-256 或 `deny_all_agent_violations == []` 變動，或 `mcp.servers` 出現非預期／外部項，立即停止寫入並回報 `rollback_skipped_concurrent_change`（`rolled_back=False`）。若仍等於 `previous_servers`（寫入未生效），回報 `recovery_stage_readback_mismatch`（零回復寫入、`rolled_back=False`）。僅在精確等於 `staged_servers` 但 `checked_mcp_servers` 失敗時，才進入「有條件失敗回復」。
6. **鎖內逐階段驗證與正式 Owner Reconcile**：在同一個 re-entrant `agent_registry_lock()` 內以逐階段守衛 runner 包裝**未修改的既有** `ensure_governed_mcp_servers(..., env=env)`，並以 `reconcile_set_attempted`／`reconcile_set_succeeded` 追蹤本次實際寫入階段：
   - **每次 `config get` 回讀驗證（fail-closed、禁止第二次讀取授權回復與入口重試攔截）**：對 `mcp.servers`（reconcile `set` 前後）與 `agents.list`（reconcile `set` 後）兩種讀取目標，守衛會在**第一次**讀取即攔截任何不合法形狀、不可信狀態或讀取／解析失敗，並以 `guard_refusal` 鎖存固定分類立即停止（`rolled_back=False`、零回復寫入）；**一旦 `guard_refusal` 已鎖存，`guarded_reconcile_runner` 在每次呼叫入口即直接重拋首次拒絕，禁止任何後續 `raw_runner`／`config get`／`config set` I/O 或改寫既有分類**（非 `get`／`set` 的非預期 CLI 命令亦以 `rollback_skipped_state_unknown` 鎖存中止），**絕不**交由外層 `_guarded_rollback` 以第二次讀回碰巧等於 `staged_servers` 或 `expected` 授權回寫舊遮罩，亦不容許自訂 `reconcile_fn` 捕捉 `RecoveryRefusal` 後以同一 runner 重試或吞掉例外而推進寫入／解除鎖存。具體分類：
     - 觀察到不合法形狀或不可信狀態：`GovernedMcpShapeError`（如受管 `command` 變動或非預期遮罩）、`gateway_mcp_servers_not_object`、`ambiguous_governed_mcp_prefix`、回傳 JSON 非預期的 `mcp.servers` 物件或 `agents.list` 陣列、`mcp.servers` 與當前階段預期（`set` 送出前僅 `staged_servers`；送出結果不明僅 `staged_servers` 或 `expected`；確認成功後僅 `expected`）不符或含瞬時 `unmanaged-extra`、或 `agents.list` SHA-256／`deny_all_agent_violations == []` 漂移 → 立即中止並回報 `rollback_skipped_concurrent_change`。
     - 讀取失敗、不可用或無法解析：`gateway_mcp_raw_config_unavailable`、`agents_list_unreadable`、其他 `RuntimeError`、`OSError`、`TimeoutExpired`、非預期讀取目標、exit code 非 0、空 stdout、或無效 JSON → 立即中止並回報 `rollback_skipped_state_unknown`。
   - **單次授權 `config set` 目標與來源驗證**：本次 reconcile 最多只允許 **1 次** `openclaw config set mcp.servers <canonical expected_json> --strict-json --replace`，且送出的 payload 必須逐字元與解析後皆嚴格等於獨立歷史全開 `expected`（禁止以過期 `get` payload 重加外部項或執行第二次 `set`）；送出前再次於鎖內核對完整 release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、全部 7 個歷史開關／expected builder，以及磁碟上的來源狀態必須嚴格等於 `staged_servers`（**不**接受 `expected` 作為寫入來源）。讀取不明回報 `post_write_state_unknown`，並行變動或非法目標回報 `rollback_skipped_concurrent_change`（皆鎖存 `guard_refusal`、停止寫入、`rolled_back=False`）。
   - **依實際寫入階段歸屬的異常回復**：`config get` 的形狀錯誤、不可信狀態、失敗與解析失敗已在守衛層鎖存中止（零回復寫入）。僅在守衛未觸發（`guard_refusal is None`）且 reconcile 拋出可證明歸屬的失敗（例如 `set` 非零／逾時／I/O 例外或無前置壞讀取的內部例外）時，才依本次實際寫入紀錄執行有條件回復：尚未送出 reconcile `set` 時僅 `(staged_servers,)`；已送出但結果不明時為 `(staged_servers, expected)`；已確認 `set` 成功時僅 `(expected,)`（對方隨後退回 `staged_servers` 時禁止回寫）。僅於歸屬驗證與回復驗證皆通過後，才回報 `post_recovery_reconcile_failed`（`rolled_back=True`）。
7. **後驗不變式**：重讀原始 `openclaw.json` 與完整 release pair；讀取或完整性驗證失敗回報 `post_reconcile_readback_unavailable`（零回復寫入、`rolled_back=False`）。若 release pair、全部 7 個歷史開關／expected builder、`agents.list` SHA-256 或 `deny_all_agent_violations == []` 變動，立即停止寫入並回報 `rollback_skipped_concurrent_change`（`rolled_back=False`）。若本次從未送出 reconcile `set`，僅在仍停留於 `staged_servers` 時才進入「有條件失敗回復」（若磁碟已變成 `expected` 或其他值，視為並行變動並回報 `rollback_skipped_concurrent_change`、`rolled_back=False`）；若 `set` 結果不明，停留於 `staged_servers` 或 `expected` 皆視為未完成並進入「有條件失敗回復」（外部狀態則跳過回復）；若 `set` 已確認成功，磁碟不等於 `expected` 即回報 `rollback_skipped_concurrent_change`（`rolled_back=False`），僅於 `checked_mcp_servers` 失敗時才以 `(expected,)` 進入「有條件失敗回復」。以上任何進入「有條件失敗回復」的路徑皆於歸屬與回復驗證通過後才回報 `post_recovery_invariant_violation`（`rolled_back=True`）。確認三項等於獨立歷史全開 `build_governed_mcp_server_entry(sid, env)` 且既有 grants／governance sidecar 未變。
8. **完成後對帳（區分唯讀與可寫入檢查）**：
   - **唯讀檢查**：呼叫 `GET /api/openclaw-adapter/agents/mcp/governed-servers` 確認 HTTP 200、`desired_active` 三項全 `true`、`registered` 三項與預期一致、`deny_all_violations == []`；執行 `openclaw config validate` 確認 exit code 0；確認輸出僅含布林、計數、固定類別標籤與雜湊，無任何憑證值。
   - **可寫入的冪等覆核**：再次執行正常 `ensure_governed_mcp_servers` **不是唯讀操作**。只有當目前狀態已完全等於 `expected` 且啟用開關未變時才是 0 次寫入（`registered == []`、`removed == []`、`unchanged` 含全部三項）；若前次中斷於 `staged_servers` 或狀態／開關發生漂移，第二次 reconcile **仍可能寫入** `mcp.servers`。

### 拒絕條件（0 寫入，交原 Owner 處置）

下列任一條件成立時，**不得覆寫** `mcp.servers`，必須保留現場並以固定標籤交由原 owner 處置：

- 來源未核實（`provenance_unverified`）或部署程式摘要不符（`code_digests_unverified`）；`provenance_verified` 與 `code_digests_verified` **僅接受明確布林 `True`**（`is True`），任何非 `True` 值（包含 `False`、`None`、`1`、`"false"`、`"true"`、`"unknown"`、`{"verified": false}` 等）一律以對應固定分類拒絕且零寫入。
- release pair（固定或即時）為 `None`、`{}`、缺欄（`frontend`／`backend`／`pair`）、空值／空白字串、含額外鍵或無法讀取（`release_pair_unavailable`），release pair 變動（`release_pair_mismatch`），或鎖內重讀發現並行修改（`concurrent_config_change`）。
- `mcp.servers` 含額外或缺少 server（`governed_set_mismatch`）。
- 任一受管項存在額外頂層鍵如 `cwd`、額外 `env` 鍵、command 或 args 差異（`legacy_entry_mismatch` / `worker_shape_mismatch`）。
- 非預期遮罩或引用錯誤：worker URL 與 token **同時**遮罩（counterfactual）、僅 URL 遮罩、token 被展開為實體值、token 被替換為其他 `${...}` 引用、或另兩舊項出現遮罩／引用差異。
- 全部 7 個歷史開關非獨立全開（含單獨關閉 `PERSONA_QUANTLIB_PRICING_ENABLED` 或 `PERSONA_RESEARCH_BACKTEST_ENABLED`，即便 `governed_mcp_activation(env)` 因 `any(...)` 仍回三項 `True` 且舊項依該 `env` 建置）、`env` 建置結果與獨立歷史全開基準不符（`activation_policy_mismatch`），或 flags 與啟用開關不符。
- 存在任何會診／deny-all 違規（`deny_all_violation_present`）。
- 寫入前原始 `openclaw.json` 含 `$include`、不可讀或非物件（`raw_config_unavailable`）。
- 寫後或回復前狀態不可讀（`post_write_state_unknown` / `post_stage_readback_unavailable` / `post_reconcile_readback_unavailable` / `rollback_skipped_state_unknown`），包含 reconcile 守衛在 `mcp.servers` 或 `agents.list` 的**第一次** `config get` 觀察到 `gateway_mcp_raw_config_unavailable`、`agents_list_unreadable`、`OSError`、`TimeoutExpired`、非零 exit、空 stdout 或無效 JSON；或偵測到並行變更／外部項目／不合法形狀／不可信狀態（`GovernedMcpShapeError`、`gateway_mcp_servers_not_object`、`ambiguous_governed_mcp_prefix`、非物件 `mcp.servers`、非陣列 `agents.list`、瞬時 `unmanaged-extra` 或 `get` 異常）／非法或重複 reconcile `set` payload／版本或 `agents.list` 或啟用政策漂移（`rollback_skipped_concurrent_change`）：全部鎖存固定分類並停止後續寫入（`rolled_back=False`），不得再利用下一次讀回授權回復，亦不得覆寫或刪除外部資料。

### 有條件失敗回復、安全撤回與跨版降版防呆

- **有條件失敗回復（不保證每次失敗皆自動回復，亦不保證回復失敗時 HTTP 必為 503）**：stage `set` 失敗／逾時後必須先於第一次失敗讀回即通過完整鎖內核對（來源狀態僅限 `previous_servers` 或 `staged_servers`、完整 release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、全部 7 個歷史開關與獨立歷史全開 expected builder），一旦見並行變動即停止（`rolled_back=False`、零回復寫入），穩定 `staged_servers` 則進入回復並保留寫前再驗。reconcile 期間守衛在 `mcp.servers` 或 `agents.list` 任一 `config get` 首次觀察到形狀錯誤／不可信狀態（`rollback_skipped_concurrent_change`）或不可用／失敗／解析失敗（`rollback_skipped_state_unknown`）時，立即鎖存固定分類停止（`rolled_back=False`、零回復寫入），且 `guarded_reconcile_runner` 在每次呼叫入口若已鎖存 `guard_refusal` 即直接重拋首次拒絕，禁止後續 `raw_runner`／`get`／`set` I/O、重試或改寫分類，禁止再以下一次讀回授權回復；僅守衛未觸發且屬可證明歸屬的失敗（如 `set` 非零／逾時／例外或無前置壞讀取的內部例外）才進入回復。在同一個 `agent_registry_lock()` 內，**只有在寫回前重驗確認**完整有效的 release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、全部 7 個歷史開關與獨立歷史全開 expected builder 皆未變動，且目前 `mcp.servers` 精確等於**本寫入階段可歸屬狀態**（reconcile `set` 未送出前僅 `staged_servers`；`set` 已送出但結果不明時 `staged_servers` 或 `expected`；`set` 已確認成功後僅 `expected`）時，才可執行 `openclaw config set mcp.servers <canonical previous_servers> --strict-json --replace`。若預檢不可讀或 release pair 不完整，停止寫入並回報 `rollback_skipped_state_unknown`；若偵測到外部項或並行變更（含其他寫入者已先恢復 `expected` 或退回 `staged_servers`），停止寫入並回報 `rollback_skipped_concurrent_change`（皆 `rolled_back=False`）。回復寫入發生非零、逾時或例外，或回復後重讀原始 `openclaw.json`／完整 release pair 失敗或與 `previous_servers`、`pre_servers_sha256`、`pre_agents_sha256`、`deny_all == []`、`expected_release_pair` 任一不符，統一回報 `rollback_failed`（`rolled_back=False`），不得宣稱已回復。只有回復寫入與後驗皆通過，才可標記 `rolled_back=True`。若中斷或回復失敗／跳過後磁碟上仍留有 `staged_servers` 或 `expected`，`GET /api/openclaw-adapter/agents/mcp/governed-servers` **可能回傳 HTTP 200**（僅在仍留有受污染項目或設定不可讀／非法時才為 HTTP 503），且此時若再執行 `ensure_governed_mcp_servers` 可能會產生寫入；原 owner 必須依固定分類與現場實際終態判斷後續處置。
- **復原後安全撤回**：如需撤回 worker MCP 登錄，只需將 `PERSONA_RESEARCH_WORKER_MCP_ENABLED=false`（或關閉主開關 `PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED=false`）並執行正常 `ensure_governed_mcp_servers`；僅停用項目會被移除，其餘受管項保留完整未展開引用。
- **跨版降版防呆**：未來若必須回滾到僅辨認較少受管 server、或仍使用 CLI `openclaw config get` 讀取的舊版 adapter，**必須先在具備 raw read 的新版上**停用新增 server 並經 readback 確認移除後，再執行降版，避免舊版把新 server 誤判為外部項並寫回 CLI 遮罩。
