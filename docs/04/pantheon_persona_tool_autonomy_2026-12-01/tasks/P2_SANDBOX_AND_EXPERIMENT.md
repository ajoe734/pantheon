# P2-B、P2-C　從統計原型到正式實驗

兩項任務分別開 PR。P2-B 依賴 P2-A 及 P1-B，由 Research 計算環境 owner 與 Gateway 整合。P2-C 依賴 P2-B，由 Research／Experiment owner 負責，與 Source、Persona、Governance／Registry owner 驗收。介面欄位為建議；實作前固定已部署引擎、資料及授權契約。

## P2-B　可重播的沙盒 Python／統計計算

**交付行為**：Persona 在研究 session 內取得授權資料快照後，能自行選擇隔離計算能力。先交付可確實重播的一個計算環境，範例任務為計算滾動波動與兩段樣本的差異，保存可檢查程式或配方。

1. 盤點既有 Research worker、可運作的隔離後端、環境鎖檔與 artifact 儲存。執行邊界須經維運者驗證；找不到合格沙盒時回報 capability unavailable，由 P1 申請。一般 process timeout 本身無法隔離使用者程式。
2. 工具以已核准的程式碼 artifact 或限量程式內容、輸入 dataset ref、方法與參數、隨機種子、耗時／記憶體上限為輸入。由宿主建立短期隔離空間，限定無特權使用者、唯讀輸入、暫存輸出、CPU／記憶體／process／磁碟／超時上限。預設禁止對外連線、讀 host/其他工作區、安裝依賴、取得容器管理及交易憑證。核准套件與映像版本由環境 owner 供應。
3. 輸出含程式碼 hash、環境／套件鎖定 digest、dataset ref、參數、seed、單位、樣本期間與數量、統計結果、產物指紋和錯誤分類。設定數值容忍度及重播規則，區分中止、失敗與成功。啟動前重送相同工作識別回既有 receipt；執行中超時記錄狀態，先對帳再重試。Persona 只能引用已驗證的輸出。
4. 驗收採服務環境的獨立重跑，從市場工具取得固定資料、執行真實計算、用解析解或預先指定的獨立計算核對一個指標。測試超限、撤權、跨 tenant artifact 與未授權網路，檢查拒絕、成本紀錄、過期 workspace 回收及無旁路輸出。

| 盤點對象 | 清理與回滾 |
|---|---|
| 既有研究容器、套件與工作區清理流程 | 先驗證能否沿用同一個 worker runtime；移除被替代的 Persona 直接 shell 路徑、重複依賴設定及生產 fallback，保留真正使用的其他引擎。 |
| 工具綁定及工作區 | 失敗時收回綁定，取消或終止尚在執行的計算，確認資源回收。owner 儲存的產物與 receipts 依既有保存期限留存。 |

**P2-B 完成條件**：同一固定資料、程式、環境及種子的兩次獨立運行在預先指定容忍度以內，具 worker ID 與 owner readback；超額時不產出假成功。附 consumer 遷移和實際刪除清單。

## P2-C　回測、實驗收據與種子審查

**已查證的工程約束**：vectorbt 的 worker 入口預設選擇 stub，缺少 dataset path 會載入 sample。正式驗收必須明確鎖定 real backend、受治理資料與可驗證工作器。Research 既有 `ResearchAuthorityHttpClient.ensure_task/ensure_run` 會寫入後以另一個 GET 讀回；此路徑要求已核准的 immutable StrategySpec 並攜帶 approval decision ID。`StrategySpecSeedBuilder` 可把 EvidenceBundle 轉成研究種子；`convert_seed` 建構後續契約。正式實驗的先決條件決定下列兩條研究路徑。[vectorbt worker](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/vectorbt/worker.py#L16-L49) · [Experiment authority](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/experiment_orchestrator/authority.py#L78-L210) · [Seed builder](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/source_ingestion/strategy_seed_builder.py#L162) · [Seed conversion](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/strategy_spec/conversion.py#L86-L139)

| 起點 | 研究可完成的事 | 正式流程入口 |
|---|---|---|
| 新假說，尚無已核准規格 | 說明所需能力並搜尋；取得真實行情，做 sandbox 原型與探索性回測。由研究 owner 保存 evidence 與反例，交由獨立 reviewer／red team 審閱。 | EvidenceBundle → Seed Review Inbox／StrategySpecSeed 與版本 → 既有規格審查。取得適用的正式批准後，才能提交該路徑的 ExperimentTask。 |
| 已有已核准 StrategySpec，意圖為 replication | 驗證 tenant、規格 checksum、批准有效性、輸入 snapshot 與參數，使用受治理的真實 research worker。 | 既有 ExperimentTask／ExperimentRun 與 readback；回件可作下一輪 seed 建議的 evidence。 |

### 實作與驗收

1. 從 Persona 端公開受治理「提交／讀取研究回測」能力。輸入含 hypothesis ref、授權資料與程式 ref、策略規格（需要時）、交易成本／滑價與撮合假設、樣本內訓練與樣本外驗證切分、比較基準、資源預算與重送鍵。使用目前的 research owner 分派及持久化；沿用既有 backend adapter、資料限制及 trial counting。讀取核准紀錄時以 owner 身分驗證，禁止接受模型自填的 approver 或分數。
2. 在交易日 D 收盤形成訊號的案例，最早用 D+1 可成交時點估算並報未成交；對照買入持有或事先指定基準。切分前固定參數搜索空間、成本及評量標準，揭露資料可得時間、樣本數、存活者偏差、失敗／負報酬等結果。工具驗收以可重現性、資料與執行真實性判定；策略績效由既有 gate 評估。[既有樣本外 pool admission](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/pool_admission.py#L1-L24)
3. 若任務超過當輪期限，回傳 owner-issued job ID，Persona 在當輪先保存 work ref／下一步，日後由原生子代理回件或既有 OODA 讀回完成。重啟後同一工作只登錄一次 terminal result；重複回件與晚到的舊版本不覆蓋新決策。正式驗收保留 worker 真實 producer receipt；authority 回傳的 manual persistence mode 只代表登錄方式。
4. 獨立讀回完整 evidence manifest，能串起 capability selection、data digest、sandbox code/image、回測引擎／版本、參數、種子、結果指紋、反例、批准、task/run ID；reviewer 用固定輸入重跑並核對輸出。以第二個不同假說驗證選擇行為，例如僅需資料覆蓋率時只讀行情、遇到缺少定價器時提出 P1 request。拒絕 stub/sample、缺批准、換 tenant、跨 scope、無法解析 artifact、撤權後重送與超時重複計費。
5. 從 reviewer 帳號獨立讀回 seed inbox／研究紀錄；另驗證成功研究只增加證據與候選，任何 paper pool 變更須由既有 owner 核准及執行。以 paper-only 測試 principal 驗證 OpenClaw 無法變更 RuntimeBinding、下單或動用資本。既有正式會診使用 deny-all agent，在會外由研究 owner 提供已篩選 evidence。[既有 card admission 與 owner wiring](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/research/alpha_replication/card_production_wiring.py#L1-L21)

**清理矩陣**：沿用實驗 authority 與回測 worker；在正式 Persona 路徑刪除可繞過 owner 的直接 registry 寫入、影子結果庫、以 stub receipt 回報「完成」的分支（若盤點存在）。測試 fixture 與合法 smoke 命令保留明確用途。每項以 consumer 清單、遷移、提交 diff 與 E2E 讀回證明。回滾先停研究工具新提交，對帳在途工作，已有成功／失敗實驗附版本保留，既有研究服務可獨立運作。

**P2-C 完成條件**：同一條 Persona 研究鏈實際調用行情 MCP、隔離計算與回測三種能力，研究／實驗 artifact 可由另一個受權 consumer 重現。無核准規格時只驗收探索分支；正式 ExperimentRun、paper owner gate 和撤權反例須以各自合法的案例另驗。所有清理項目完成或有具名 consumer 與明確退役期限。
