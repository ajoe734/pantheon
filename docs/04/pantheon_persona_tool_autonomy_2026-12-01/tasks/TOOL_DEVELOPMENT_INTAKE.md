# TOOL-DEV-A　讓已核准的工具開發需求進入現有 supervisor

前置為 [P1-B 的治理決議與 owner 回讀](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/P1_CAPABILITY_REQUEST.md)。實作主責為開發工具維護者。Persona 與 Governance 維護者負責需求投影、授權與租戶隔離。交給 [TOOL-DEV-B](TOOL_DELIVERY_AND_RESEARCH_ACCEPTANCE.md) 的產物是可獨立核對的工程任務、對應的研究案例及驗收樣本。本頁描述待實作行為。

## 適用時機

Persona 在原研究案例留下假說、已搜尋的能力、現有方法不足之處、預期輸入輸出、成功及失敗樣本、資料授權範圍與費用上限。它可提供可供審閱的沙盒原型引用。有現成版本時走 P1 申請使用。只差一次性計算時走 P2 研究沙盒。原始資料缺漏時交資料 owner。只有可重用工具需要新增或修改程式時，才由既有 Governance 記錄「准予開發此規格」的決議，將用途及資料邊界綁到需求版本。此決議只允許工程端受理。候選工具發布後，使用授權另綁實際版本、租戶、用途與期限。

範例是月營收公告時點查詢。Persona 提供能公開給工程端的測試案例，指定「20:00 才發布的公告，在當日 13:30 的查詢應排除，缺少發布時間時須回報資料不足」。若接入來源沒有原始時間戳，資料 owner 先處理缺口。多個租戶需要相同公開計算邏輯時可共用成果，各租戶的資料、研究紀錄及啟用決議分別管理。

## 既有責任與新增契約

| 位置 | 實作要求 |
|---|---|
| P1 需求與決議 owner | 沿用同一 request ID、revision、immutable 內容 digest 與 decision ref。提供僅供工程端讀取的受限需求摘要，可取核准／撤銷結果、允許公開的契約、資料分類、合成測例及 artifact refs。租戶、Persona、研究工作關聯由可信服務建立，原始研究內容與私有資料留在產品 owner。 |
| 工程端受理 | 在工程主機既有 supervisor 處理本機任務封包的週期中取件。工程服務身分驗證來源、決議有效性、操作種類、版本、digest、範圍與依賴。目標 repo、工程 owner、reviewer、資源、允許的交付路徑及成本由工程端依本地配置決定。Persona 提供的文字與原型均視為待審研究材料。 |
| 本機封包與 TaskStore | 沿用既有簽署的 DevTaskPacket、BridgeTask、allowed_repos、supervisor 受理收據與 canonical task readback。一筆核准需求對應一份不可變工程規格，含 artifact、acceptance 與對原研究案例的匿名關聯。依賴及任務身分以工程 owner 實際讀回為準。工程簽署金鑰、repo 寫入、worker lease 與任務狀態留在工程域。 |
| 交回產品 | 工程端以既有 owner 的受控寫入／證據入口交付有限狀態，綁 request revision、規格 digest、decision ref、可揭露的受理收據引用與結果。Persona 只能在自己原本的需求觀察等待、已受理、遭拒或已取消及理由。狀態的來源需可驗證。簽收工程任務時，普通 Persona 的有效工具清單仍反映原授權。 |

工程側實作前以當下 dev 重查入口、授權 principal、工作區與收據保留方式。既有封包已可帶 owner、reviewer、相依、產物與驗收。本機 materializer 負責簽署驗證及按正式任務資料回讀。普通功能開發沿用既有授權規則。工程主機停機、無網路或主動移除開發工具時，產品仍可運作、保存待處理的合法需求及可重試原因。[封包型別](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/.orchestrator/development_bridge/dev_bridge_models.py#L81-L120) · [本機驗證](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/.orchestrator/development_bridge/dev_bridge_materialize.py#L230-L350) · [正式任務回讀](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/.orchestrator/development_bridge/dev_bridge_materialize.py#L498-L565) · [產品與工程界線](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/docs/02-architecture/development-tooling-product-boundary.md#L13-L50)

## 併發、重送與撤回

1. 需求 owner 以租戶內 request ID、revision 與決議綁定 digest。工程端對核准的「新建共享實作」採受信任 owner 指定的工具身分、相容契約版本與允許共用範圍產生穩定工作鍵。對私有需求加上租戶隔離。原需求可各自連回同一項公開工作，對外投影不揭露其他申請人或案件存在性。只有輸出、資料授權／分類、副作用、版本與規格相容的需求能共用。相似名稱或模型摘要不足以認定重複。
2. 用同一個原子操作登錄工作鍵、工程端穩定 task ID 與 packet ID。同鍵、同契約沿用既有任務，同一 request revision 附不同 digest 回衝突並保留原件。首次簽署時在工程端保存相同的封包位元組及 digest。封包或回覆遺失先按原 packet ID 查 processed receipt 及 TaskStore，確認仍需投遞且決議有效時，重送首次簽署的原件。重新產生 emitted_at 會改變 digest，即使 packet ID 相同也應被拒。產品端只保存受限收據引用。檢查已封存任務的交付身分，符合者可連結既有發行，不重新派工。遇無法核實的同名任務交由工程 owner 處理，不覆寫或另取 ID 重送。
3. 只有 supervisor 已處理封包、獨立讀回正式任務及其規格相符後，產品 owner 才標記工程已受理。檔案落入 pending 目錄、GitHub issue、一般記錄訊息皆不能代替工程收據。先完成建檔卻未回寫時，重啟後按原鍵補交收據。舊回件的 revision 不得覆蓋新修訂。工程端 claim 的逾時只用於中斷恢復。原 task 的唯一性來自持久化映射與 TaskStore，開發授權的期限由決議 owner 判斷。工作租約和既有停止狀態由工程端處理。[同一封包的重送與內容衝突](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/.orchestrator/development_bridge/dev_bridge_dispatcher.py#L1143-L1168) · [本機受理與回讀](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/docs/operations/management-ai-openclaw-dev-bridge.md#L33-L58)
4. 核准在受理前已過期或撤回時停止建檔。受理後再撤回時，以原 revision 標記該申請停止、停止對該案交付並通知工程 owner。工程 owner 依現存合法需求決定續作或按原機制停止，避免共享任務因單一租戶撤回而誤刪。TOOL-DEV-B 啟用前再次查產品授權的最新狀態。

## 驗收與發布證據

| ID | 從正常入口操作 | Reviewer 應獨立取得的結果 |
|---|---|---|
| TDA-01 | 普通 Persona 在真實 OODA 提交公告案例。有權 owner 核准一項唯讀工具開發。工程側照現有節奏受理。 | 原 request、決議、工程收據及 TaskStore 中唯一任務可串回同一 digest。任務含兩個公告時間樣本、owner、reviewer。無操作人登入產品代為派工，亦未新增使用 grant。 |
| TDA-02 | 並發重送同一核准、兩人提交可共用的公開契約、同 revision 換內容及另一個私有租戶提交類似名稱。 | 原工作只有一個正式 task ID 和一次派工資格。相容的共享需求各有獨立投影。不同 digest 衝突。私有需求無法查到其他案件。附總任務數與 readback。 |
| TDA-03 | 關閉工程主機後送件。恢復時在封包投遞後、TaskStore 建檔後回覆前兩處分別中斷，跨越工程端 claim 期限後重試。另重送同 packet ID、不同 emitted_at 的封包。 | 產品可用。受理顯示等待或已驗證結果，恢復後均連回原任務。既有封存／處理中工作可對帳，相同簽署封包可恢復，變更內容的重送遭拒，正式任務筆數維持一筆。 |
| TDA-04 | 嘗試未批准、撤回、逾期、換租戶、簽章不符、指定其他 repo、篡改 scope 或藏入安裝指令／私有 URL。受理前後各測一次撤回。 | 無效操作留下脫敏拒絕原因，未建立越權任務。受理後撤回依原關聯處置。產品 BFF／Persona 身分均無法寫工程檔案、派工、改 profile 或取得 signer。 |
| TDA-05 | 已有工具、只缺資料、沙盒可完成及真正需新開發各走一次。在工程機停機及單一租戶大量需求下繼續其他 Persona 的研究。 | 工程端只接需開發的類型。提交者可讀分流原因及下一步。依既有 intake 上限分頁、分租戶限額及退避，量測逐週期讀取量、耗時與 backlog，上限觸發時保留可恢復進度。 |

**容量與留存。** 沿用現有 supervisor 週期、封包上限、工程收據保留和產品稽核期限。實作 PR 須回報所選部署的實際 cadence、租戶數、日均／尖峰需求、單筆去識別投影大小、每日成長上限、讀取上限、過期處理與清除者。若增加持久寫入，列入現行容量清冊。僅保留每個受理版本的必要關聯與決議證據，重送不額外計費或複製研究資料。

**清理與回滾。** 開工先列出同功能 producer、consumer、flag、排程與映射。遷移到上述入口，刪除已棄用且無消費者的旁路、重複寫入、定時工作與設定，附實際檔案、引用查核、測試及刪除清單。須保留時記名仍在使用的 consumer。回滾時停用工程端受理新增需求，保留既有工程任務、原請求及可調閱的核准收據，驗證產品可獨立運作且恢復後只補處理一次。
