# OSS-A　定期檢查第三方元件升級與相容性

**交付單位**　獨立維運實作 PR。技術負責人為維護相應 manifest／映像的服務 owner；CI／維運 owner 維護排程與報表，資安 owner 判讀 advisory，Research 與 Gateway owner 分別簽認策略及權限契約。可與 P0-A 同時開始。P0-A 提供實際 runtime digest 與 capability evidence；P2 工具啟用後納入同一機制。每個核准升級另開小範圍 PR。

## 現有基線與應修改處

- 2026-11-12 的版本盤點有固定 backend、frontend SHA 與 PyPI/npm 來源，明列 Python per-declaration 與 npm direct-lock 範圍。它留下可沿用的欄位及處置方式，未涵蓋完整 solver、inline installs 與部署版本。Actions／容器另有同日盤點。以當週 checkout 重算；文件中的版號與「當時最新」只作歷史證據。[版本盤點](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/docs/reviews/2026-11-12-oss-current-version-audit.md) · [Actions／images](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/docs/reviews/2026-11-12-oss-actions-images-audit.md)
- 現有 Dependency Alert Reachability 每日 04:17 UTC（臺灣 12:17）及部分 PR／dev push／手動執行，使用唯讀權限，把 Critical／High 與 manifest 對照，artifact 保留 30 日。目前 alerts 查詢 `per_page=100`，沒有分頁迴圈；補在本 workflow 並合併頁面後再交給既有 parser。另驗證分頁、權限／API 失敗與空清單能區別。parser 的「reachable」是 manifest 與版本範圍判定，部署暴露面另需 owner 釐清。[workflow](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/.github/workflows/dependency-alert-reachability.yml) · [parser](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/scripts/security/dependabot_reachability.py#L74-L134)
- 元件狀態沿用 OSS Integration Checklist 與各整合目錄，依實際 manifest／lock／image 修正過時陳述。Persona OSS matrix 已測出元件結果應流向哪一個 OODA 步驟，部分案例採 fixture、fake backend 或記憶體追蹤。保留作相容性回歸；正式候選另附真實後端、owner 讀回及實際 image digest。[元件登錄](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/OSS_INTEGRATION_CHECKLIST.md) · [既有測試](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/tests/e2e/test_persona_oss_runtime_matrix.py#L15-L126)

## 受管範圍與每週決策

| 元件群 | 版本來源及候選升級單位 | 業務驗證負責方 |
|---|---|---|
| OpenClaw、Gateway/adapter 的 Node／CLI、plugin、Skill、啟用中的 MCP client/server | 兩個 Dockerfile、upstream release／commit、映像 digest、plugin manifest、治理綁定及 P0-A runtime readback；工具改版包含 server identity、schema 與 scopes | Gateway／Persona 與工具 owner |
| 各 Python 服務與研究統計 | `dependencies/constraints-{core,research}.txt`、`dependencies/locks/`、服務 requirements 及 image；Qlib、vectorbt、statsmodels、QuantLib 連同 NumPy、SciPy、Pandas、PyArrow 等該環境的實際相依 | Research／Source 與受影響服務 |
| 學習、實驗與執行交接 | DSPy、imitation、TRL、FinRL、RLlib／Ray Tune、MLflow、W&B、Lean handoff；各服務核對自身容器、啟用狀態與外部服務契約 | Learning／Experiment／既有 execution owner；研究帳號只驗交接 |
| 建置及其他 runtime 依賴 | Compose/Dockerfile 的 base images、inline installs、CI Actions 及其實際 revision。前端 npm direct/transitive lock 由 execute-plans owner 在其 repo 解算，只傳已核對 SHA／回報；無讀取權限列未知 | 各 repo／映像、前端及 CI owner |

1. 在既有每日 CI 的固定每週一次排程執行完整版本盤點，另保留手動補跑。建議週二 01:00 UTC／09:00 臺灣，與每週 OSS 報告節奏對齊，重用既有 scheduled workflow，以目前週次、commit 和 environment 去重。逐環境擷取宣告、lock 實解、已建置版本、部署讀回、官方最新穩定版／受支援修補分支、發行日期、撤版或 EOL、來源、advisory、變更幅度及依賴群。無 stable、來源失聯、供應商未公開、未部署或讀不到都以獨立欄位表示。
2. 每週交付可讀摘要與機器可讀明細，包含首次觀察時間、最後驗證、owner、處置（保留、測候選、可升級、受阻、緩解）、最小相容群、原因、下次檢查日期、PR／issue／CI run 連結。週報應使用唯讀 CI artifact 與工作摘要；驗收由另一個具 actions-read 身分的 reviewer 使用 run ID 獨立下載，比對 report 中的 head SHA、lock digest、筆數、時間及部份失敗狀態。每週預期一份；排程延遲、缺 artifact 或超過八天，標「過期／缺報」由 CI owner 補跑；過期成功結果不可當成本週證明。
3. Critical／High 不等週報。沿用 GitHub security 通知及每日 reachability；收到重大上游公告或確知已遭利用即由值班 owner 手動觸發既有路徑。核對受影響 lock、組建與 deployed digest、曝露部位及修補方案。priority、期限採既有資安事件政策；若無明文，建議 Critical／確知遭利用在當日分派並訂緩解、High 在兩個工作日內完成初判。未有相容修補時停用受影響能力、限制流量或隔離暴露面，由 owner 記錄回查日期。持有 security-alert 唯讀權限的報表不自行發版或核准。以 advisory ID＋元件＋部署/lock 作用範圍去重並關聯既有修補單。
4. 版本資訊來自官方套件登錄、發行公告／release notes、受信任映像及 project advisory，設定 allowlist、timeout、bounded retries 和回應大小。沿用 upload-artifact 30 日到期；每次保留一份摘要與壓縮明細（建議最多 10 MiB，明列截斷／缺漏，缺關鍵項不能判完成），同週重跑標 superseded。升級決策所需結論、checksum、測試摘要與 rollback ref 另隨 PR 留存；不把每週原始掃描、secret、原樣私有 advisory 或無界歷史寫入 repo。

## 候選必走的相容性判斷

| 關卡 | 實作要求與判定證據 |
|---|---|
| 相依解算與重建 | 從基準 SHA 每個受影響服務的獨立環境解算完整 transitive graph，解析 includes／constraints／extras／平台標記、npm peer deps、Python／Node／OS 支援；乾淨映像可從鎖檔重建並列實際版本。solver 不可解要保存限制與依賴路徑；縮小至候選、直接衝突及必要共同升級的最小集合，記錄可重現指令與替代相容版本。不同服務可保留不同 pin。 |
| API、ABI 與舊資料 | 在實際目標架構／Python／Node 環境做 imports、native wheel/ABI、adapter public API、錯誤／單位、序列化、舊 artifact／database schema 的讀寫回歸。映像編譯成功不足以證明舊研究產物可讀。若 migration 不可逆，先完成備份／還原演練或改成相容遷移。 |
| OpenClaw／MCP 及權限 | 以 P0-A 的 baseline 與 candidate 對照真實 handshake、清單、schema、invoke、子代理回件／重送、角色與租戶隔離。一般 Persona 可讀已授權工具，Consultation 持續 deny-all，舊 session 在撤權後確實拒絕。新增副作用、出站、資料範圍或 scopes 需 P1 另案核准；版本更新本身無法擴權。 |
| 策略結果與重現性 | 以相同已授權行情快照、程式、參數、seed、日曆、費用及成交規則，分別跑基準與候選的真實後端。資料列、訊號、成交數與 lineage 比對；事先登錄可接受的數值誤差、資源及耗時預算。報告逐列列出無法解釋的差異、重跑結果及 owner 判讀；明示不適用的指標及原因。fixtures 的契約測試外，至少一份真實 Research/Experiment readback；與交易無關的套件只執行其影響面。 |
| 發行品質 | PR 記錄 release／advisory、最低已修補版本、維護分支、licence／來源信任、成對 lock／image 或 plugin digest、compat results、未適用項、scope、上線與回滾 ownership。版本含 breaking change 時另述 consumer 遷移、退役清單。所有實際部署／權限操作交由既有發布及治理路徑。 |

## Canary、回滾與驗收

在隔離研究環境用合成身分及有權讀取的固定研究資料驗證；通過後在既有發行流程以單一受限 Persona 或一個研究 worker 做 canary，監測拒絕原因、錯誤率、成本、結果漂移與 tenant isolation。重大偏差或權限放寬即停 candidate。回復上個已批准且已知安全的 image／lock／profile／schema，對帳在途工作及已產生證據；若退回會重啟已知重大漏洞，維持功能停用並改用已修補替代版本。P0 再讀 runtime digest、P2 再讀研究收據、P3 獨立核對版本對應經驗。既有交易或資本權限不屬升級驗收。

| 測例 | 通過條件 |
|---|---|
| 穩定版、僅預覽版、來源失聯以及有 101 筆以上 alerts | 能區分最新可用 vs 未知；分頁完整，查詢失敗可見；週報與 security check 各自顯示證據、日期、owner。 |
| solver 成功但行情欄位／MCP scopes 改變 | 契約或 deny-all／資料範圍測試擋下；不能因 lock 成功解除安全檢查。 |
| 兩套件互斥／已啟用工具換版 | 提交最小衝突集合、服務版本與 resolution，或保存無可行解；使用真實端點比較 baseline/candidate。 |
| 自明差異及升級／回滾 | 一個安全可升的候選有小範圍 PR、獨立核對、canary 與測試環境回滾收據；另一個不相容候選具暫緩原因及重審日期。 |
| 去重與清理 | 每個元件／部署範圍只有一位可追溯 owner；搜尋 workflow、腳本、報表及下游 consumer。合併重複查詢／來源，遷移後刪除無人讀的舊腳本或 job；保留既有安全 gate、必要的歷史稽核及測試 fixture。列出實際 diff 或零刪除理由。 |

**完成條件**　排程與手動補跑皆有一份可由 reviewer 獨立讀回的週報，重大 advisory 可觸發分派及後續修補／緩解，且至少展示一個通過與一個被攔下的候選。排程執行錯誤可個別停用新增的每週報表步驟，既有每日資安 gate 繼續運作。
