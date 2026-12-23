# Pantheon Dev 原卡工程計畫

RC4 WP4.3 P1 授權本機共用 development-supervisor 在派工前修訂普通已註冊 Dev 工程卡（`pantheon` 與 `execute_plans`）。模型提出工程決策，受信任的共用層持有原卡版本、選定交易和身分。原生模組只驗證及套用工程欄位。沒有新增 CLI、背景工作、派工器或 Human/Ops 權限。

## 呼叫順序

共用層從已驗證的安裝匯入模組。以下為既有 `board.transaction` 的 operation 內部呼叫。由讀取原卡時的受信任程式以 `api.task_mutation_cas_digest(original)` 保存 `observed_sha256`，提交時不得用最新資料重算以跳過衝突。

```python
from rewrite.dev_plan import apply_dev_plan

apply_dev_plan(
    api, state, task_id=key, expected_sha256=observed_sha256,
    changes=engineering_changes, reason=decision_reason,
)
```

1. `board.connect` 綁定安裝、工作目錄、狀態根目錄和外部 V2 journal。共用層先驗證自己的計畫版本及暫停狀態。全程依序持有 runtime admission 共享鎖與 canonical task state 排他鎖，進入 `authoritative_task_state_transaction`，讀取並依既有流程復原 outbox，再進入 `buffer_activity_events`。
2. 將原生函式作為第一個變更，傳入原始 `state` 和同一安裝的 `ai_status` 模組。每筆交易修訂一張卡。函式核對本機 Orchestrator、worker 標記及租約、提升的 supervisor 路徑、Dev 設定、TaskStore 身分、鎖、快照及整列 CAS。這是受信任程序內介面。身分來自既有本機安裝和程序執行邊界，不能讓模型提供模組、路徑、身分、環境或任意 Python。
3. 成功後傳入的原卡原地更新，保留原物件，`generation` 為原世代加一，缺省原世代為一。若交易組合角色變更，使用交易起始世代及同一新世代建立既有 assignment 事件。不得再加一或以舊副本覆寫工程調整。本次測試的共用 `board.commit` 要求分開提交角色與工程修訂。工程修訂本身不會解除等待或核准執行。共用層另行驗證 resume，才可在同一筆交易恢復受阻工作。
4. 外層只呼叫一次 `api.sync_all(state, refresh_views=False)`。既有 V2 outbox 可另寫入清除紀錄。鎖外依既有流程更新投影。收到 `ValueError`、`SystemExit` 或後續操作失敗時，離開整筆交易並丟棄暫存狀態和事件，不得捕捉後繼續同步。

## 欄位契約

`changes` 是非空字典，未列欄位保持原值。拒絕無變更及未知欄位。原因必填，最多 4096 字元。工程文字不得用來授權、豁免、傳遞機密或修改成本、交付目標、外部驗收及人員決定。原生層不執行文字，也不猜測自然語言是否代表核准。

| 欄位 | 語意與限制 |
| --- | --- |
| `artifacts` | 完整無重複路徑清單。保留 required_artifacts 與既有部署證據。維持單卡單倉，新增項為該倉庫的確切檔案，允許尚未建立的檔案（`scope_request=True` 僅放行 checkout 既有實體檔）。排除路徑指令、萬用字元、目錄、符號連結、受保護狀態、倉庫別名及其他任務的證據。既有授權路徑可原樣保留。 |
| `depends_on` | 完整清單，最多 256 筆。沿用既有 track，新邊須屬於已註冊 Dev 倉庫（`pantheon`／`execute_plans`，`environment=dev`、`target_branch=dev`），預設須 terminal 完成，依原生格式省略 track 覆寫。僅可移除原生 resolver 在指定 track 已判定滿足的邊。缺失、撤回或尚未滿足的義務不可推定完成。 |
| `brief` | 新增工程補述，完整保留原文與歷次補述，合計最多 16 KiB UTF-8。 |
| `next` | 下一個工程步驟，最多 6000 字元，沿用原生文字大小限制。保留人工暫停的 todo 指示。 |

限 `todo` 和 `blocked`。不依賴任務名稱、錯誤訊息或預存雜湊。不能變更 owner、reviewer、status、waiting_for、blocker、驗收、簽章、執行授權、權限或交付證據。保留人工決定及既有外部等待。舊式 blocker 的原始紀錄保持不變，不能從文字推斷解除。具額外權限、目錄契約、審查或交付綁定的受保護卡不由此入口修改。

沿用原生 runtime fence、衝突契約與圖驗證。拒絕在途執行、排隊、有效租約、未結算的復原或啟動保留、循環、新增無序重疊寫入、與在途卡新增重疊，及既有寫入順序的間接喪失。只有 terminal 路徑可證明寫入先後。既有未改動的重疊不會因文字修訂獲得新授權。

## 已合併來源的目錄交接

當新增檔案只落在另一張卡的上層目錄授權內，且兩卡沒有 terminal 先後關係時，同一筆交易可依下列條件確認對方已結束原始碼工作。每張重疊卡都須分別通過。明列相同檔案、萬用字元交集、反向涵蓋或 catalog 否決都不能走這條路。

1. 對方是 `blocked`，有等待對象，`functional=done` 附有非空證據清單，`hosted=external_wait`。拒絕矛盾的終局事實、未結交接、待處理的審查或復原，以及與外部等待矛盾的 blocker。原生外部 blocker 可沒有類別，此時外部等待的依據是 hosted 軌道，不解析文字。
2. 原生驗證器核對 Pantheon Dev 的 PR、來源分支、head、凍結的 base、合併方式、契約內的證據路徑及 blob。獨立審查須符合已綁定的審查模式。若有 GitHub 審查收據，另驗證其身分與同版決定。操作員接受不能替代獨審。
3. 同一張卡的 canonical integrator 收據必須是同一倉庫、目標分支、PR 及 head 的 `landed`，並且世代與當前指派完全相符。整合器可辨識的舊世代歷史收據不足以交接。全程只讀交易內資料和鎖定的執行狀態，不連線查詢 GitHub。
4. 對方保留在 runtime fence 的檢查集合中。拒絕仍有 worker、排隊、在途啟動或活動租約的交接。留存工作區配置僅在通過原生閒置檢查且工作區、任務與已完成的 queue event 一致時可接受。借用工作區或租約狀態不明時拒絕。

這只影響新檔案的寫入衝突判斷。交易不更動對方的範圍、世代、交付、審查或外部等待，不新增相依，也不會讓原有 hosted 或 terminal 相依提前滿足。收到拒絕時保留兩卡，依原生流程處理未結工作或缺證。

## 已派送的原卡

本機 dev_bridge 在派送時驗證 Ed25519 簽章、實體化任務並回讀，再於狀態根目錄的 `ai-task-archive/tasks/assistant-dev-bridge-admissions` 保存 admission。計畫交易只信任已綁定的 V2 原卡與同一根目錄的耐久派送紀錄。使用原生驗證器比對 dispatch_records、封包識別、原始任務規格及雜湊。V1 admission 不單獨保存 work_class，因此依原始欄位還原簽署內容並比對完整 packet_digest。無法還原、錯綁、缺紀錄或要求額外授權時拒絕。不接觸簽署金鑰，也不重簽或消耗 replay ledger。

一般 Dev 來源保留 dev_bridge 全部欄位、原始路由、目標、驗收與執行資源。已治理的角色調整不會改寫原始簽署身分。允許修訂頂層工程範圍及相依。受治理的工具授權不允許超出已簽署路徑。paper、live、資金、外部及敏感類別不得透過本介面變更。原生 worker 仍按現有身分、等待與執行規則派工。

新增檔案不能取得倉庫管理、工作流、派工、儲存、部署及敏感服務控制權。禁止以倉庫別名繞過路徑檢查。路徑檢查無法判斷任意程式內容或文字的實際作用，仍須經範圍檢查、獨審及 CI。

原始封包的 `read_dev_bridge_materialized_batch` 會逐項比對頂層 artifacts 和 depends_on。工程修訂後重播原封包可能報 immutable task-spec mismatch。這項原生驗證保持嚴格，回讀計畫須使用 V2 和修訂稽核，不得藉重播覆寫原卡。此相容性問題交由協調端追蹤。

## 原卡請求補列 BFF 與腳本（WP-U1、WP-U2）

只有一般 Pantheon Dev 任務的現任 owner 可透過既有 `blocker <task-id> <reason> Human/Ops artifact-contract <paths...>` 提出請求。共用層驗證解除依據後，在原交易呼叫 `apply_dev_plan(..., resolve_scope=True)`。原生層要求單一開放 blocker、同一世代、無重複的 `requested_artifacts` 與新增集合完全一致。只可保留原契約並補列 checkout 中既有的實體檔案，可同時更新 `next`。一般背景修訂、文字求助或退修補件都不能藉此增加控制面或腳本檔案。

| 新增路徑 | 每個檔案須分別提出的依據 |
| --- | --- |
| `services/control-plane/bff/**/test_*.py` | 原契約已有 BFF 檔案。L02 的 `agora/trading_room/paper_book_readback.py` 可補列 BFF 的 `tests/test_agora_paper_book_readback.py`。 |
| BFF 其他非敏感檔案 | 與原檔同一父目錄，限現有的 Python、JSON、Markdown、SQL 類型。G03 的 `agora/trading_data/factor_executor.py` 可補同目錄的 `router.py`，不能擴至其他子領域或服務。 |
| `scripts/*.py` 直屬檔案 | `test_x.py` 對應原契約的 `scripts/x.py`，或原始 `brief`／`acceptance` 明列完整路徑，或原檔和新增檔之間有任一方向的靜態直接引用。P10 同批新增清理腳本與測試時，兩者均須有原卡依據。 |

原檔必須是修訂前已授權的實體檔案。目錄、萬用字元、符號連結、同批新增檔、工程補述、`next` 及 blocker 文字均不提供歸屬證明。每筆交易只讀取一次各個需要分析的 Python 檔案，單檔上限 1 MiB。以語法樹辨識絕對 import 和完整字串路徑，不載入或執行任務程式。動態組合、註解或無法解析的原始碼不提供證明。

下列排除條件優先於上述歸屬證明。

- 任一層路徑含 `auth`（含 `oauth`）、`token`、`credential`、`secret`、`permission`、`rbac`、`signing`，不分大小寫，含測試。倉庫控制檔、套件清單及部署檔仍受保護。
- 保留 broker、capital、execution、governance、deployment、dev-paper-principal-issuer、runtime-manager、paper_fleet_reconciler 及 runtime 認證檔的限制。BFF 的 auth、governance、admin 與資金、下單及部署控制檔也不能自動補列。
- 排除 shell、子目錄（含 `scripts/git/`）、`ai_status.py`、`disposable_container.py`、部署、補償、發布、租約、派工、CI 控制、任務狀態及含 supervisor、bridge、grant 的腳本。

通過原有 CAS、簽署範圍、相依、寫入衝突及 runtime 檢查後，原生層在同一筆修訂中恢復 `in_progress`、解除該 blocker 並將世代加一。任一新增檔被拒絕或稽核緩衝失敗，整批不生效。此變更沒有修改現役 supervisor 設定、安裝版本或使用者權限。

## 請求的檔案已由子卡合併

原卡請求檔案後，工作可能改由子卡完成並合併。呼叫格式不變，仍以 `artifacts` 帶入全部請求檔案並設 `resolve_scope=True`。原生層逐檔判斷是否已交付。已交付的檔案視為請求已滿足，不寫入原卡 `artifacts`，原卡不會取得寫入權，也不參與新增範圍的寫入衝突檢查。其餘檔案照常新增並通過原有全部檢查。任一檔案不符時整筆拒絕。

每個已交付檔案須同時符合下列條件。

1. blocker 有結構化 `requested_artifacts`，且請求集合與本次帶入的檔案完全一致。文字請求不適用。
2. 子卡封存快照的 `development_for` 等於原卡編號。快照的雜湊與封存根目錄須符合 TaskStore 的 `archive_receipts`，狀態、結果及世代須符合 `terminal_facts`，結果為 `completed`，且看板上沒有同編號任務。編號字尾、`brief` 或 `next` 的文字都不是依據。
3. 子卡通過「已合併來源的目錄交接」第 2、3 項的同一組驗證，即凍結的 PR、獨立審查及當前世代的 `landed` 收據。操作員接受不能替代獨審。
4. 子卡與原卡同倉庫，且 `artifacts` 明列該檔。只列上層目錄不算。這證明子卡的交付範圍含該檔，不另外比對合併內容。
5. 封存與合併時間都晚於 blocker 的 `created_at`。較早的交付不能回答之後才提出的請求，原卡仍可依原規則申請該檔。

多張子卡涵蓋同一檔案時，採用最近封存的一張。該卡的封存、獨審或合併證據不符時整筆拒絕，不改用較舊的子卡。沒有子卡涵蓋的檔案依原規則處理。所有請求檔案仍須先通過路徑檢查，因此敏感路徑與控制檔即使已由子卡合併，也不能由此入口結清。

稽核事件 `dev_plan_revised` 以 `scope_deliveries` 逐檔記錄 `path`、`task_id`、`task_generation`、`pr`、`head_sha`、`merge_commit_sha` 及 `snapshot_sha256`。查詢只讀取請求之後封存的本機快照，不連線。

外層呼叫端必須以原生結果的 `artifacts` 為準，不得把請求清單寫回原卡。要求結果與請求清單逐項相等的呼叫端會拒絕這類交易，須先配合調整。

## 已註冊 execute-plans Dev 倉庫與 Anchor PR 補範圍（WP-U3、WP-U4）

原生 `dev_plan.py` 已將硬編碼的 `pantheon` 檢查改為讀取 live config 中 `coordination.repositories` 已註冊且滿足 `default_branch="dev"` 與 `environment="dev"`、`target_branch="dev"` 的白名單倉庫（`pantheon` → `ajoe734/pantheon`、`execute_plans` → `ajoe734/execute-plans`）。未明確宣告 `coordination.repositories` 時維持僅 `pantheon` 可用，確保既有設定相容。

- **單卡單倉不變量**：每一筆既有 `artifacts`、擬議 `artifacts` 與新增 `depends_on` 來源任務，均須嚴格解析為同一已註冊 Dev 倉庫（`pantheon` 或 `execute_plans`），拒絕省略 `target_repo` 時混用 `execute-plans:` 與 `pantheon:`／裸路徑，亦拒絕省略頂層 `target_repo` 之非 Pantheon 任務補列未加前綴的裸路徑，並拒絕重複的倉庫相對路徑。`_validate_writers` 依規範 registry 倉庫 ID 與相對路徑正規化所有未終結任務，涵蓋冒號、斜線、舊別名（`execute_plans:`、`frontend-checkout:`）與裸路徑形式，並正規化舊式 `target_repo` 別名（`frontend-checkout`、`execute_plans`、`ajoe734/execute-plans` 與 `+`／`,` 多倉字串），遇到歸屬不明或無法辨識的倉庫則採 fail-closed 拒絕重疊寫入。跨倉相依僅允許已註冊且目標分支為 `dev` 的任務。
- **`execute-plans` 專屬路徑護欄（`_check_new_file_execute_plans`）**：
  - 永久禁止自動擴充（不論是否為 `scope_request`）：所有隱藏檔與目錄（含 `.github/**`、`.env*`、`.git/**`）、`bin`/`config`/`deploy`/`env`/`ops`/`dependencies`/`tools`/`scripts`/`public` 目錄、`package*.json`、`pnpm-lock.yaml`、`yarn.lock`、`bun.lock*`、`npm-shrinkwrap.json`、`vite.config.*`、`tsconfig*.json`、`playwright.config.*`、`vitest.config.*`、`eslint.config.*`、`Dockerfile*`、`docker-compose*`、`AGENTS.md`、`CODEOWNERS`、`cloudbuild.yaml`，以及路徑任一層含 `auth`（含 `oauth`）、`token`、`credential`、`secret`、`permission`、`rbac`、`signing`、`broker`、`capital`、`execution`、`governance`、`deploy`、`live_order`／`live-order`（不分大小寫）。
  - 僅在 `scope_request=True` 且具有結構化 `requested_artifacts` 時，允許補列 checkout 既有實體檔：與既有 `artifacts` 同功能子樹下的 `src/**/*.ts`／`src/**/*.tsx`（`__tests__` 自動歸屬其父目錄，頂層 `src/*` 不得擴入子目錄），或 `e2e/*.spec.ts`（原契約已含 `e2e/` 檔案，或原始 `brief`／`acceptance` 已明列完整路徑）。
- **Anchor／WIP PR 補範圍（WP-U4）**：當任務處於 `blocked`、`waiting_for == "Human/Ops"`、具 `github_review_bridge` 且僅在 `resolve_scope=True` 時，若符合以下條件，可於單一原子交易補列檔案、解除 blocker、恢復 `in_progress` 並遞增 `generation`：
  - 無進行中 `review_decision_intent`、無 `integration_receipt`，亦無 `review_binding`、`delivery_binding`、`approved_head`、`review_file`、`manual_hold`、`operator_hold` 等保留綁定。
  - `github_review_bridge` 必須為未審查的 anchor／WIP PR：`mode != "pull_request_review"`、`decision` 為空／`anchor`／`wip`、無 `github_review_id`／`review_proof_ref`／`intent_nonce`、倉庫與 `base="dev"` 相符、`head_branch` 匹配任務分支、選填 `head_sha` 為 40 位十六進位小寫，且 `pr` 或 `pr_number` 為正整數。
  - 交易全程嚴格保留 `github_review_bridge` 不可變性；若修訂後值改變或出現於 `dev_plan_revised` diff，立即拒絕。
- **跨層追蹤**：外部 `~/.local/share/development-supervisor/active/board.py` 對應調整（含其 `REGISTERED_DEV_REPOS` 與 Pantheon 回傳的 `execute_plans` 規範鍵名對齊）不屬於 Pantheon repo 變更範圍，另外追蹤。

## 稽核、回讀與回滾

每次成功修訂緩衝一筆 `dev_plan_revised`，記錄時間、身分、原因、任務、各欄位前後值及原卡與修訂後 SHA-256。後者為合併角色或恢復前的工程步驟摘要。提交後以新交易讀取權威狀態，核對世代、變更欄位與保留條件，再比對投影與稽核事件。遇到同步中斷，先讀取 journal 和 outbox，依既有復原流程核對是否已提交，禁止盲目重送。

已提交的修訂以新 CAS 提出補償修訂，依稽核前值恢復仍合法的路徑、相依及工程指示，另加更正補述。若已有新租約、交付或不能合法刪除的相依，保留現況交原有治理程序處理。不得回寫舊世代、刪除日誌或直接改寫 JSON。程式回滾先由共用層停用呼叫，再經既有安裝流程退回先前版本。

## 隔離驗證與容量

```sh
adapter=$(mktemp -d)
cp "$HOME/.local/share/development-supervisor/active/"*.py "$adapter/"
AI_NAME=Codex2 DEV_PLAN_BOARD_DIR="$adapter" timeout 150 \
  .venv-pantheon/bin/python3 -m pytest -q -rs .orchestrator/rewrite/test_dev_plan.py
```

外部測試從隔離副本載入既有 board.py 與相依模組，以暫存 Git 根目錄、獨立設定、V2 journal、runtime 和日誌執行 callback 及已派送簽署卡的完整 board.commit。受阻案例新增三個檔案，第三個檔案落在已合併卡的目錄內。缺少 blocker 處理證據、對方缺合併收據或仍有排隊事件時交易失敗，不留下修訂或恢復紀錄。條件滿足時，共用層處理恢復，世代只增加一次。未指定目錄時略過共用層整合測試。歷史重現需在暫存副本加入 #9057 前的 `pre_9057.py`，舊版 board 測試須另開程序，僅設定 `DEV_PLAN_LEGACY_BOARD_DIR`。CI、獨審與原生安裝仍須分別確認。

無定時執行，無產品主機寫入。開發端每次成功操作新增一筆既有活動事件，事件內容上限 1 MiB，另有既有封裝與 V2 差異紀錄。每日 N 次即 N 筆，內容最多 N MiB，零次為零。沒有新增檔案類型或保留副本。既有活動日誌預設 5 MiB 觸發輪替、保留最近 1000 行，歸檔和 V2 journal 仍由既有保留流程管理，沒有新增自動刪除或總量硬上限。隔離資料由測試暫存目錄管理。
