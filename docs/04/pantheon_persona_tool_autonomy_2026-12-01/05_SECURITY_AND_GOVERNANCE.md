# 工具、資料與權限治理

版本 1.0 · 2026-12-01 · 實作及驗收規格。安全判斷由具授權的系統元件執行。模型可辨識缺口、查詢授權目錄、選擇工具並建議變更；申請、工具搜尋、能力收據及研究報告均不能充作執行許可。

## 工作身分與作用域

| 身分 | 可接觸的資料與動作 | 執行時負責者 |
|---|---|---|
| 普通 Persona 的 daily cycle | 僅可看自身有效工具與有揭露許可的需求類別，在 tenant、session、purpose 與資料授權交集內研究，經既有提案管道申請能力 | Gateway 和實際 runner 驗工具政策，資料／研究 owner 以可信主機身分再驗資源 |
| 受派研究子 Agent | 父 run 授權、子 profile、指定資料、研究目的及期限取交集；衍生的工作與回件必須能關聯原父工作 | Gateway 控制子 run，資料 owner 查交集，原 Persona 驗收產物。不繼承父的 operator、帳號或主機憑證 |
| 正式 consultation-only agent | 用經清理的卷宗形成意見；工具 deny-all | 既有 consultation provisioning 與 admission。會前 panel interpretation 仍依其註冊目的僅取允許的 committee 資料 |
| 申請審核者／profile owner | 審核具名的 capability、server/schema 版本、scope、效期、預算、適用資料；profile writer 只套用已核准的範圍 | 沿用 Governance 決議與 Persona profile owner，審核者依原有角色及規則驗證，不接受 agent 自選審核者 |
| 管理者／connector 維運 | 驗供應源、版本、digest、授權與資料權，可在核准的環境安裝／連接／撤銷 | 現有管理面與 secrets owner。Gateway 管理權、環境憑證及 token 與普通工作隔離 |
| Research／Strategy／Capital owner | 寫入可重現實驗、審查種子、依原有 gate 執行 paper／資本動作 | 僅各自 owner 能執行其流程。研究工具的 callable target 明確排除 broker、交易、RuntimeBinding、capital、paper 下單與 live |

目前 `persona_agent_sync` 設定一般 Persona 的受控工具集合與 exec deny；broker 的 `resolve_agent`、run registration、hook 驗證、每次 call 要求及不同 purpose 的限制應一併驗證。P0 調整 profile 時，broker 與同步端共用可認證的版本化 profile 驗證器，保留現有三個 brokered 工具的身分及範圍。把新的搜尋名稱加進全域 allowlist 不足以保證普通 Persona，還可能影響管理者橋接或正式會診。[profile 實作](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_agent_sync.py#L163-L213) · [broker 身分查驗及呼叫](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/persona_tool_broker.py#L417-L534) · [正式會診 provisioning](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/consult_agent_provisioning.py)

## 威脅、實作與可驗收的觀測

| 風險 | 必須執行的控制 | 驗收所需證據 |
|---|---|---|
| MCP 工具描述、annotations、文件、回傳文字或 Skills 帶入外部指示 | 以資料處理。描述限長、schema 驗證、顯示受控來源。server 自述的 read-only 等屬性無授權效力。高信任環境僅載入已審版本及 instructions；若 runner 會自動注入未經審核的 instructions，該組合先停用 | 測試 server 回傳與研究無關的操作指示，指出未經允許的動作未執行，仍產生預期研究結果或可解釋的拒絕 |
| 工具版本漂移、同名工具、供應鏈變更 | 依 server/publisher 身分、tool ID、schema digest、版本及 artifact digest 綁定。對遠端服務另以核准 endpoint 身分、授權範圍及來源證據界定信任；遠端自報版本不能代替二進位驗證。名稱／scope／作用異動重新審核 | 換用第二個同名工具、同 ID 改 schema 或改版時，既有授權無法自動擴張。MCP 清單變更通知只觸發重讀 |
| 憑證外洩及跨 tenant 資料連結 | 在 host 端取得短效、按 audience 及用途限制的服務憑證，禁止 token passthrough。所有資源引用於寫、讀及委派均重新驗 tenant、persona 與資料 ACL。跨租戶回應不得暴露 catalog 或 artifact 存在 | 以兩個測試租戶與同名測試人格驗查詢、重放、回件和 artifact。只有發行租戶的同權工作能取得內容。輸出與日誌經脫敏 |
| SSRF、動態 URL 與 stdio 啟動風險 | 只允許由維運核准的 server 與傳輸，解析／重新導向均遵守出口政策，限制內網、控制面與 metadata 等目的地。內部服務只放行明確 workload identity。stdio 使用固定映像與命令、獨立限制的環境，Agent 無任意目的地或安裝入口 | 允許與拒絕各一個預設測試目的地，有相符的出口紀錄。Persona 無法寫連線設定、安裝 plugin 或讀取 secret |
| 沙盒執行任意研究程式 | 隔離於專用研究環境；只讀核准資料、獨立暫存、鎖定依賴、無宿主／憑證掛載、限制外連。設定 CPU、記憶體、程序數、磁碟、輸出及 wall time；結束時回收子程序與資料 | 從正常工具入口查到 image digest、預算、逾時／取消、清理與第二次獨立重跑。無權限程式僅得分類錯誤 |
| 搜尋包裝器、子 Agent 或替代 runner 繞過工具限制 | 於最終 target 再驗工具、資料和副作用，禁止 profile／身份冒用、任意 HTTP proxy、外掛管理與一般主機 exec。驗每個上線的 provider/runner 路徑；無法證明隔離的組合不納入 rollout | 逐 runner 實測可用研究工具成功與禁用工具被拒，包含透過 discovery wrapper／直接具名呼叫／子 run；正式 consultation 的 effective inventory 為空 |
| 工作重試、預算超支與掛起、舊 session 持有撤銷前目錄 | 依工作／操作／輸入摘要產生冪等鍵；有副作用的 owner 對同鍵原子預留預算，記錄結果或未知。逾時先查 owner receipt；撤銷在執行前與提交產物時重驗，新授權只在 session readback 後對外顯示 | 兩個同時請求只建一個 experiment，額度只扣一次；撤銷後舊父子 session 下一次呼叫與成果發布均依授權處置 |
| 假結果、授權資料外流與證據污染 | 核對類型、單位、時區、資料可得時間、版本、來源與 checksum；結果只轉為已驗的 owner artifact。限制輸出量、去識別與引用權利。不把聊天、工具自述或子 Agent 信心判斷直接轉成種子 | consumer 以獨立憑證回讀同一產物；未知來源、錯租戶、無授權或缺版本的結果不能進 Seed Review；保留失敗原因 |

MCP 規範描述工具清單、調用與輸出，annotations 的可信程度依服務而定。實際 wire version 與支援的功能由協商及探測記錄；由 OpenClaw／既有 SDK 處理協定。Pantheon 專注於業務授權、證據及資料治理。[MCP 工具規格](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) · [MCP 安全指引](https://modelcontextprotocol.io/specification/2025-11-25/basic/security_best_practices)

## 審核、緊急撤銷與回復

1. **授權範圍**　申請材料必須說明誰、用於哪個工作、什麼能力版本、能讀哪些資料及到期條件。Governance 用核准 subject 與 digest 對照實際 profile 變更。Subject 不符、撤銷、過期、缺少必要審核者，原要求拒絕並留下收據。[既有 subject 及 decider 規則](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/governance/approval_targets.py#L1-L36)
2. **停止執行**　撤銷時先使 owner 呼叫攔截生效，再移除 runtime 與 cache 中的可見項目。尚未啟動的研究工作停止；可取消的執行中工作由原 owner 取消；不可取消時記錄狀態、隔離輸出並重新驗證讀取與發布。絕不可因為撤銷通知尚未傳到舊 session 而接受已撤回授權。
3. **保留證據**　利用既有 audit trace 關聯請求、決議、版本、run／child run、工具 call、資料摘要、費用、狀態與 Reference ID。對敏感資料記受控引用與 digest；授權剝奪後保留歷史證據依權限查核，操作人員可依時間與租戶重建事件。
4. **回復服務**　維運以已驗證版本重新上架、完成租戶權限審核，重新量測相同 runner。新決議及 profile revision 驗收後才能恢復；部署版本回退不會恢復已撤銷的權限。

同一責任只由既有 owner 做最終判斷。工程 PR 需列出被取代的繞行路徑、廣域旗標、重複描述、過期 token 用法與 mock 成功分支，附遷移與刪除證據。合規的防線及診斷工具保留它們的 consumer 和控制測試。
