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
2. **鎖定同版與程式摘要**：記錄並固定當前 hosted release pair（`frontend`、`backend`、`pair`），並在既有 `openclaw-gateway-adapter` 容器內確認部署中的 `services/openclaw-gateway-adapter/main.py` 與 `integrations/openclaw/persona_agent_sync.py` SHA-256 與預期版本一致。
3. **來源與稽核連續性**：核對 Gateway `config-io` 稽核 metadata（僅時間、類別、位元組差與相鄰雜湊連續性），確認自 `2026-12-27T18:59:18Z`（`+813` bytes）與 `2026-12-27T19:55:30Z`（`-297` bytes）後，無任何其他來源不明的 `mcp.servers` 寫入。
4. **唯讀預檢（僅回傳布林、計數、固定標籤與 SHA-256）**：
   - `openclaw.json` 為純 JSON 物件，且根層、`mcp`、`mcp.servers`、`agents` 皆不含 `$include`。
   - 計算並保存 canonical `pre_servers_sha256` 與 `pre_agents_sha256`（`json.dumps(..., sort_keys=True, separators=(",", ":"))`）。
   - `governed_mcp_activation(env)` 三項受管 server 全為 `True`。
   - `set(servers) == set(GOVERNED_MCP_SERVERS)`（無額外／缺少項目）。
   - 兩個舊項（`pantheon-market-data-mcp`、`pantheon-research-authority-mcp`）與 `build_governed_mcp_server_entry(sid, env)` 扣除 `MCP_BROKER_REFS` 後逐鍵完全相等，且 `governed_mcp_shape_mismatches == []`。
   - `pantheon-research-worker-gateway-mcp` 的 `governed_mcp_shape_mismatches` 嚴格等於 `["broker_refs"]`，且其完整物件與 `build_governed_mcp_server_entry` 相比，**唯一差異**為 `env.PERSONA_TOOL_BROKER_TOKEN == "__OPENCLAW_REDACTED__"`（`PERSONA_TOOL_BROKER_URL_SECRET` 必須仍為 `"${PERSONA_TOOL_BROKER_URL}"`）。
   - `deny_all_agent_violations(agents) == []`。

### 鎖內單次既有 Owner 復原步驟

在既有 `openclaw-gateway-adapter` 容器內，於既有共享鎖 `with agent_registry_lock():` 保護下執行：

1. **鎖內重讀與並行 CAS 覆核**：重新讀取原始 `openclaw.json` 與目前 release pair（讀取失敗回報 `release_pair_unavailable` 或寫入前 `raw_config_unavailable`），確認 `pre_servers_sha256`、`pre_agents_sha256`、release pair、完整三項結構、啟用政策與 `deny_all_agent_violations == []` 仍完全相符；任一不符立即中止且零寫入。
2. **記憶體快照**：僅於記憶體深拷貝 `previous_servers = copy.deepcopy(servers)`，供有條件失敗回復使用，不寫入磁碟或日誌。
3. **單欄暫存還原**：建立 `staged_servers = copy.deepcopy(servers)`，**僅**將 `staged_servers["pantheon-research-worker-gateway-mcp"]["env"]["PERSONA_TOOL_BROKER_TOKEN"]` 設回未展開引用 `"${PERSONA_TOOL_BROKER_TOKEN}"`，兩舊項維持原 flags-only 狀態。
4. **釘選 CLI 單欄寫回與異常處理**：執行 `openclaw config set mcp.servers <canonical staged_json> --strict-json --replace`。若逾時（`recovery_write_timeout`）、拋出 I/O 例外或 exit code 非 0（`recovery_write_failed`），必須先重讀原始 `openclaw.json` 與 release pair；若寫後狀態不可讀或不明，立即停止寫入並回報 `post_write_state_unknown`（`rolled_back=False`）。若 `mcp.servers` 仍逐欄等於 `previous_servers`，回報原失敗分類（零回復寫入、`rolled_back=False`）；僅當能確認目前狀態精確等於可歸屬的 `staged_servers` 且 release pair、`agents.list`、啟用政策與 expected builder 皆未變動時，才進入「有條件失敗回復」。
5. **暫存 readback 驗證**：立即重讀原始 `openclaw.json` 與 release pair；若讀取／解析／`$include` 或 release pair 失敗，立即停止寫入並回報 `post_stage_readback_unavailable`（`rolled_back=False`，不與寫前 `raw_config_unavailable` 混用）。若 release pair、啟用政策／expected builder、`agents.list` SHA-256 或 `deny_all_agent_violations == []` 變動，或 `mcp.servers` 出現非預期／外部項，立即停止寫入並回報 `rollback_skipped_concurrent_change`（`rolled_back=False`）。若仍等於 `previous_servers`（寫入未生效），回報 `recovery_stage_readback_mismatch`（零回復寫入、`rolled_back=False`）。僅在精確等於 `staged_servers` 但 `checked_mcp_servers` 失敗時，才進入「有條件失敗回復」。
6. **鎖內每次寫入前重驗與正式 Owner Reconcile**：在同一個 re-entrant `agent_registry_lock()` 內以守衛 runner 包裝**未修改的既有** `ensure_governed_mcp_servers(..., env=env)`，於每次後續 `openclaw config set` 前再次核對 release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、啟用政策／expected builder 及 `mcp.servers` 必須精確等於可歸屬狀態（`staged_servers` 或 `expected`）；讀取不明回報 `post_write_state_unknown`，並行變動回報 `rollback_skipped_concurrent_change`（均停止寫入、`rolled_back=False`）。若 reconcile 拋出其他例外（含寫後逾時），進入「有條件失敗回復」並於回復驗證通過後才回報 `post_recovery_reconcile_failed`（`rolled_back=True`）。
7. **後驗不變式**：重讀原始 `openclaw.json` 與 release pair；讀取失敗回報 `post_reconcile_readback_unavailable`（零回復寫入、`rolled_back=False`）。若 release pair、啟用政策／expected builder、`agents.list` SHA-256 或 `deny_all_agent_violations == []` 變動，或 `mcp.servers` 不等於 `staged_servers` 亦不等於 `expected`（例如插入外部項），立即停止寫入並保留外部資料，回報 `rollback_skipped_concurrent_change`（`rolled_back=False`）。若仍停留於 `staged_servers`（未升級完成）或 `checked_mcp_servers` 未通過，才進入「有條件失敗回復」並於驗證後回報 `post_recovery_invariant_violation`。確認三項等於 `build_governed_mcp_server_entry(sid, env)` 且既有 grants／governance sidecar 未變。
8. **完成後對帳（區分唯讀與可寫入檢查）**：
   - **唯讀檢查**：呼叫 `GET /api/openclaw-adapter/agents/mcp/governed-servers` 確認 HTTP 200、`desired_active` 三項全 `true`、`registered` 三項與預期一致、`deny_all_violations == []`；執行 `openclaw config validate` 確認 exit code 0；確認輸出僅含布林、計數、固定類別標籤與雜湊，無任何憑證值。
   - **可寫入的冪等覆核**：再次執行正常 `ensure_governed_mcp_servers` **不是唯讀操作**。只有當目前狀態已完全等於 `expected` 且啟用開關未變時才是 0 次寫入（`registered == []`、`removed == []`、`unchanged` 含全部三項）；若前次中斷於 `staged_servers` 或狀態／開關發生漂移，第二次 reconcile **仍可能寫入** `mcp.servers`。

### 拒絕條件（0 寫入，交原 Owner 處置）

下列任一條件成立時，**不得覆寫** `mcp.servers`，必須保留現場並以固定標籤交由原 owner 處置：

- 來源未核實（`provenance_unverified`）或部署程式摘要不符（`code_digests_unverified`）。
- release pair 無法讀取（`release_pair_unavailable`）、release pair 變動（`release_pair_mismatch`）或鎖內重讀發現並行修改（`concurrent_config_change`）。
- `mcp.servers` 含額外或缺少 server（`governed_set_mismatch`）。
- 任一受管項存在額外頂層鍵如 `cwd`、額外 `env` 鍵、command 或 args 差異（`legacy_entry_mismatch` / `worker_shape_mismatch`）。
- 非預期遮罩或引用錯誤：worker URL 與 token **同時**遮罩（counterfactual）、僅 URL 遮罩、token 被展開為實體值、token 被替換為其他 `${...}` 引用、或另兩舊項出現遮罩／引用差異。
- 啟用政策非三項全開（`activation_policy_mismatch`）或 flags 與啟用開關不符。
- 存在任何會診／deny-all 違規（`deny_all_violation_present`）。
- 寫入前原始 `openclaw.json` 含 `$include`、不可讀或非物件（`raw_config_unavailable`）。
- 寫後或回復前狀態不可讀（`post_write_state_unknown` / `post_stage_readback_unavailable` / `post_reconcile_readback_unavailable` / `rollback_skipped_state_unknown`）或偵測到並行變更／外部項目／版本或 `agents.list` 或啟用政策漂移（`rollback_skipped_concurrent_change`）：全部停止後續寫入、`rolled_back=False`，不得覆寫或刪除外部資料。

### 有條件失敗回復、安全撤回與跨版降版防呆

- **有條件失敗回復（不保證每次失敗皆自動回復，亦不保證回復失敗時 HTTP 必為 503）**：在同一個 `agent_registry_lock()` 內，**只有在寫回前重驗確認** release pair、`agents.list` SHA-256、`deny_all_agent_violations == []`、啟用政策與 expected builder 皆未變動，且目前 `mcp.servers` 精確等於本次可歸屬狀態（`staged_servers` 或 `expected`）時，才可執行 `openclaw config set mcp.servers <canonical previous_servers> --strict-json --replace`。若預檢不可讀，停止寫入並回報 `rollback_skipped_state_unknown`；若偵測到外部項或並行變更，停止寫入並回報 `rollback_skipped_concurrent_change`（皆 `rolled_back=False`）。回復寫入發生非零、逾時或例外，或回復後重讀原始 `openclaw.json`／release pair 失敗或與 `previous_servers`、`pre_servers_sha256`、`pre_agents_sha256`、`deny_all == []`、`expected_release_pair` 任一不符，統一回報 `rollback_failed`（`rolled_back=False`），不得宣稱已回復。只有回復寫入與後驗皆通過，才可標記 `rolled_back=True`。若中斷或回復失敗／跳過後磁碟上仍留有 `staged_servers` 或 `expected`，`GET /api/openclaw-adapter/agents/mcp/governed-servers` **可能回傳 HTTP 200**（僅在仍留有受污染項目或設定不可讀／非法時才為 HTTP 503），且此時若再執行 `ensure_governed_mcp_servers` 可能會產生寫入；原 owner 必須依固定分類與現場實際終態判斷後續處置。
- **復原後安全撤回**：如需撤回 worker MCP 登錄，只需將 `PERSONA_RESEARCH_WORKER_MCP_ENABLED=false`（或關閉主開關 `PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED=false`）並執行正常 `ensure_governed_mcp_servers`；僅停用項目會被移除，其餘受管項保留完整未展開引用。
- **跨版降版防呆**：未來若必須回滾到僅辨認較少受管 server、或仍使用 CLI `openclaw config get` 讀取的舊版 adapter，**必須先在具備 raw read 的新版上**停用新增 server 並經 readback 確認移除後，再執行降版，避免舊版把新 server 誤判為外部項並寫回 CLI 遮罩。
