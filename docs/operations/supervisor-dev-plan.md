# Pantheon Dev 原卡工程計畫

RC4 WP4.3 P1 授權本機共用 development-supervisor 在派工前修訂普通 Pantheon Dev 工程卡。模型提出工程決策，受信任的共用層持有原卡版本、選定交易和身分。原生模組只驗證及套用工程欄位。沒有新增 CLI、背景工作、派工器或 Human/Ops 權限。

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
3. 成功後傳入的原卡原地更新，保留原物件，`generation` 為原世代加一，缺省原世代為一。若同筆另作角色變更，使用交易起始世代及同一新世代建立既有 assignment 事件。不得再加一或以舊副本覆寫工程調整。共用層獨立驗證角色及 resume。任何工程修訂都不構成解除等待或核准執行。
4. 外層只呼叫一次 `api.sync_all(state, refresh_views=False)`。既有 V2 outbox 可另寫入清除紀錄。鎖外依既有流程更新投影。收到 `ValueError`、`SystemExit` 或後續操作失敗時，離開整筆交易並丟棄暫存狀態和事件，不得捕捉後繼續同步。

## 欄位契約

`changes` 是非空字典，未列欄位保持原值。拒絕無變更及未知欄位。原因必填，最多 4096 字元。工程文字不得用來授權、豁免、傳遞機密或修改成本、交付目標、外部驗收及人員決定。原生層不執行文字，也不猜測自然語言是否代表核准。

| 欄位 | 語意與限制 |
| --- | --- |
| `artifacts` | 完整無重複路徑清單。保留 required_artifacts 與既有部署證據。新增項為確切的 Pantheon 檔案，允許尚未建立的檔案。排除路徑指令、萬用字元、目錄、符號連結、受保護狀態及其他任務的證據。既有授權路徑可原樣保留。 |
| `depends_on` | 完整清單，最多 256 筆。沿用既有 track，新邊預設須 terminal 完成，依原生格式省略 track 覆寫。僅可移除原生 resolver 在指定 track 已判定滿足的邊。缺失、撤回或尚未滿足的義務不可推定完成。 |
| `brief` | 新增工程補述，完整保留原文與歷次補述，合計最多 16 KiB UTF-8。 |
| `next` | 下一個工程步驟，最多 6000 字元，沿用原生文字大小限制。保留人工暫停的 todo 指示。 |

限 `todo` 和 `blocked`。不依賴任務名稱、錯誤訊息或預存雜湊。不能變更 owner、reviewer、status、waiting_for、blocker、驗收、簽章、執行授權、權限或交付證據。保留人工決定及既有外部等待。舊式 blocker 的原始紀錄保持不變，不能從文字推斷解除。具權限、簽署封包、目錄契約、審查或交付綁定的受保護卡不由此入口修改。

沿用原生 runtime fence、衝突契約與圖驗證。拒絕在途執行、排隊、有效租約、未結算的復原或啟動保留、循環、新增無序重疊寫入、與在途卡新增重疊，及既有寫入順序的間接喪失。只有 terminal 路徑可證明寫入先後。既有未改動的重疊不會因文字修訂獲得新授權。

## 稽核、回讀與回滾

每次成功修訂緩衝一筆 `dev_plan_revised`，記錄時間、身分、原因、任務、各欄位前後值及原卡與修訂後 SHA-256。後者為合併角色或恢復前的工程步驟摘要。提交後以新交易讀取權威狀態，核對世代、變更欄位與保留條件，再比對投影與稽核事件。遇到同步中斷，先讀取 journal 和 outbox，依既有復原流程核對是否已提交，禁止盲目重送。

已提交的修訂以新 CAS 提出補償修訂，依稽核前值恢復仍合法的路徑、相依及工程指示，另加更正補述。若已有新租約、交付或不能合法刪除的相依，保留現況交原有治理程序處理。不得回寫舊世代、刪除日誌或直接改寫 JSON。程式回滾先由共用層停用呼叫，再經既有安裝流程退回先前版本。

## 隔離驗證與容量

```sh
DEV_PLAN_BOARD_DIR="$HOME/.local/share/development-supervisor/active" \
  .venv-pantheon/bin/python3 -m pytest -q .orchestrator/rewrite/test_dev_plan.py
```

外部測試從指定位置載入既有 board.py，以暫存 Git 根目錄、獨立設定、V2 journal、runtime 和日誌執行 callback。沒有指定目錄時只略過這項安裝整合測試。這個測試驗證呼叫相容性。共用層接線、CI、獨審及既有安裝流程仍須分別確認。

無定時執行，無產品主機寫入。開發端每次成功操作新增一筆既有活動事件，事件內容上限 1 MiB，另有既有封裝與 V2 差異紀錄。每日 N 次即 N 筆，內容最多 N MiB，零次為零。沒有新增檔案類型或保留副本。既有活動日誌預設 5 MiB 觸發輪替、保留最近 1000 行，歸檔和 V2 journal 仍由既有保留流程管理，沒有新增自動刪除或總量硬上限。隔離資料由測試暫存目錄管理。
