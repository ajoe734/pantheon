# TOOL-DEV-B　交付可重用工具，由原 Persona 驗收研究結果

**交付目標**　當工具需求需要開發時，原 Persona 應能從同一研究工作追到實作版本，在普通研究 session 找到獲准的工具，重跑原先受阻的問題，取得可由另一位使用者驗證的結果。以下為待實作規格。

| 派工欄位 | 內容 |
|---|---|
| 直接依賴 | [TOOL-DEV-A 工程接件](TOOL_DEVELOPMENT_INTAKE.md)與 [P2-C 真實研究產物](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P2_SANDBOX_AND_EXPERIMENT.md)。P0 提供 session 能力讀回，P1-B 提供有效 grant、撤權及 profile revision。P3 可在交付後引用使用經驗。 |
| 責任 | 工具所屬 Data／Research 服務維護者負責介面與版本，autoworker 在任務專用工作樹實作。獨立 reviewer 核對 commit、測試及清理報告。發布服務記錄部署版本，Governance 與 profile owner 管理使用權，原 Persona 和另一名獲授權驗證者各自讀回研究結果。 |
| 輸入 | TOOL-DEV-A 已受理的需求 ID／revision、工程任務 ID、原研究 work ref、允許的資料範圍、測試樣本、預期結果。工程端只取可共享的規格與樣本引用。 |
| 輸出 | 綁定程式版本的工具、可追溯的交付紀錄、首次使用收據、可重現的研究 artifact，以及原 Persona 對需求的處置。研究假說被反證仍可驗收工具。 |

## 實作順序

1. **選定交付方式。** 原 Persona 可在 P2 沙盒提交限量程式與固定輸入。已有合適工具時走原工具／P1 授權。一次性計算保留為可重跑研究 artifact。缺少資料的實際公告時間或使用授權時交資料 owner 處理。只有確定要維護共用介面才進入開發。先查現行 Python dispatcher 及 Qlib、vectorbt、statsmodels、QuantLib adapter 的真實輸入、套件與 consumer，將適用原型升級成正式實作或原地擴充既有服務。紀錄採用哪條路及原因。[現行 OSS 入口](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/services/persona/oss_runtime.py#L132-L157)
2. **實作與審查。** autoworker 沿用 supervisor、任務分支、CI 和指定 commit 的獨立審查。工具 owner 定義輸入輸出、耗時／成本上限、資料權利、錯誤與版本相容性。維運負責來源、網路與憑證。需要 MCP 且服務為 Python 時，優先以官方 SDK 封裝最小允許操作。固定 SDK／依賴鎖、server 映像 digest、工具 schema digest、實際 Gateway 版本及協定／傳輸方式，依該版本跑 Inspector 工具列舉與呼叫、Conformance 適用情境，並比對業務正反例。將已測組合交 [OSS-A](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/OSS_UPGRADE_COMPATIBILITY.md) 維護。跨服務直接沿用合適的受治理工具介面亦可。[工程合併規則](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/docs/conventions/GIT_WORKFLOW.md#L123-L185) · [官方 SDK](https://github.com/modelcontextprotocol/python-sdk) · [Inspector](https://github.com/modelcontextprotocol/inspector) · [Conformance](https://github.com/modelcontextprotocol/conformance)
3. **將可驗證的交付結果送回需求。** 工程端以唯讀引用關聯需求 revision、task、PR、merge SHA 與建置 digest。部署 owner 提供實際環境、部署 ID 及工具版本的收據。產品端沿用需求 owner 的紀錄，按來源驗證後提供給各自有權的原研究工作。每個階段可獨立失敗或延遲，呈現最後確認階段、原因及下一步。重送相同來源收據沿用既有結果，晚到的舊版本不覆寫新版本。PR 合併後待部署，部署後待 grant／profile 套用，套用後才由 OpenClaw 讀回本 session 的有效能力。工程工具離線時，已發布工具仍可由正常產品入口使用。[產品與工程權責](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/docs/02-architecture/development-tooling-product-boundary.md#L13-L81) · [Connector 接入規格](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/11_TOOL_CATALOG_AND_CONNECTOR_ONBOARDING.md)
4. **續辦原研究。** 由既有 OODA 讀回進度，續用原 hypothesis／work ref。session 可換，研究關聯須保存。依 tenant、persona、purpose、資料範圍、profile revision、效期、實際 runner／schema 核對並呼叫。將工具呼叫、資料／程式／環境版本、結果與反證寫到 Research owner。原 Persona 及獨立 reader 透過正常服務介面回讀。新假說產出探索證據。已有核准 immutable StrategySpec 的正式重跑沿用原 Experiment Authority。由原 Persona 依驗收案例確認缺口已解、仍缺資料或要求修正，附證據引用。P3 取得授權後可在下一輪引用成本、失敗、可重現性與證據品質。[探索與正式實驗](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/12_STRATEGY_WORKFLOW_AND_ARTIFACT_LINEAGE.md) · [Experiment Authority](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/services/research/experiment_orchestrator/authority.py#L96-L153)

## 驗收案例　台股月營收公告後的價格反應

Persona 要比較「某交易時點已公開」的營收及後續報酬。資料 owner 應提供有來源、版本與授權的歷史公告、修正時間及價格快照。CI 可用標示為測試資料的下午 1:30／晚上 8:00 案例驗證邏輯。hosted 驗收使用可獨立查證的真實公告原件及實際時間。未取得這類來源時回報缺少欄位與來源，研究工作保留待辦。下列各案沿用同一需求、工具版本與研究工作供對帳。

| 案例 | 輸入／事件 | 通過條件及服務端證據 |
|---|---|---|
| TDB-01　業務真值 | 預先固定收盤前、晚間公告後及事後更正的查詢時點，以 Asia/Taipei 對齊。測試資料的首版在 20:00:00 公告，規則為來源可查證的公布時間 ≤ 查詢時點。同時測 13:30、19:59:59、20:00:00、更正前後和僅知日期的紀錄。 | 13:30 與 19:59:59 均排除，20:00:00 取首版。更正發布前保留原版，自更正公布時點起才取新版。只有日期或來源無法證明到秒的紀錄，對要求秒級邊界的查詢回報時間精度不足。月別、檔案更新日或今日最新修正版都不能代替歷史可得時間。實際公告及資料 owner 答案可交叉核對。 |
| TDB-02　交付及恢復 | PR 合併、部署、套用 profile 三個事件分開送，重送一次，並讓先前 session 在過程中結束。 | 同一需求僅一份當前版本關聯。可指出何階段已確認。原 Persona 於新 session 調用核准版本，只有實際執行的 attempt 計費。同一完成通知不另建研究工作或 artifact。 |
| TDB-03　原案重跑與共用 | 原 Persona 用已授權真實快照和正式 worker 呼叫，另一個有自己 grant 的 Persona 以相同工具及授權資料獨立重跑。 | 兩份獨立 call／worker 收據。以預先指定規則比對公告集合、版本和可得時間須完全相同，衍生浮點指標依工具契約容忍度核對。兩者從 Research owner 分別讀回。共用工具版本只發布一次，第二個 Persona 無權讀原 Persona 的私有記憶、需求或未分享 artifact。 |
| TDB-04　拒絕與撤權 | 使用未授權 tenant、到期 grant、版本不符、已撤權舊 session。另用正式 Consultation session 嘗試呼叫。 | 啟動或交付前由 owner 拒絕／隔離。保留適度脫敏的拒絕收據。原研究與費用能對帳。Consultation 維持 deny-all。 |
| TDB-05　需求未解 | schema 正確但業務結果錯、資料缺時點、工具不可用、獨立重跑差異超標，或已交付版本被撤回。 | 原 Persona 記錄未達哪一項條件，需求沿同一 ID 退回修正或等待資料，新版本另驗。有了新證據才結案。 |

## 資源、清理與發布

- 試點採事件觸發，沿用 OODA、CI、既有收據與研究儲存。建議初始 hosted 預算為每日最多 10 個驗收案例，每例 2 次執行（原 Persona 執行一次，獨立 Persona 重跑一次），各來源收據只存引用。每案例驗收摘要合計上限 16 KiB，每日新增上限 160 KiB。試點診斷摘要按既有 owner 清理機制定期回收，保留 30 日，上限 300 例／4.69 MiB（未含索引）。實作時公布實測索引、紀錄及週轉空間。如需新 writer，先按 repo 規則登錄。正式研究產物、稽核紀錄與工程記錄依各 owner 既有期限保存。
- 附 [Legacy Removal Report](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/08_MIGRATION_AND_LEGACY_CLEANUP.md)。逐一列出既有 consumer、動態註冊、schema、依賴、測試與舊 wrapper。遷移使用端後在實作 PR 刪除已無使用者的路徑及設定。若屬全新能力，附盤點依據。確有舊 consumer 時列維護者及可驗證的最後退役條件。
- 回滾時停止新版本啟用，撤回授權，對帳或隔離在途工作。前版只有具有效授權且相容時才可使用。原始 artifact 與舊版本 digest 仍可依原權限追溯。合併用 GitHub SHA 回讀，部署用環境 manifest 回讀，產品驗收以 TDB-01 至 TDB-05、兩份獨立結果、拒絕收據、研究 owner 回讀及原需求處置查驗。
