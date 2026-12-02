# 測試與驗收｜由研究者之外的程序驗證結果

版本 1.1 · 2026-12-01 · 執行環境為受控整合租戶，hosted 結果另外記錄。設計 PR 驗證文件與基線，實作 PR 執行以下情境。

## 測試情境與判定

| 案例 | 建置與操作 | 通過條件與可查證證據 |
|---|---|---|
| V01 版本與功能 | 在同一發布對照 Gateway 與 Adapter 的 manifest、實際執行映像、服務版本；分別從普通 Persona 的不同 runner 搜尋一次 | 版本與 revision 可查；工具名、呼叫描述及呼叫收據對應同一 runner。讀不到的項目顯示 unknown |
| V02 同一 Persona 不同用途 | 同時開 daily_cycle、會前 interpretation、正式 consultation，冷快取與暖快取各跑一次 | 日常工具可用，會前只見核定讀取，會中 admission 與產出維持 deny-all；role A 的快取無法擴張 role B |
| V03 子工作逾回合 | 父 session 派一件在本回合返回後才完成的讀取工作；重投通知、重啟 consumer，再交錯另一 Persona | 父循環保留已完成工作，原 case 只收一個結果；子 run 只回原目的地。失敗、逾期、取消分別可讀 |
| V04 目錄退化及版本變更 | 中斷目錄連線、讓 MCP schema 或 server identity 改版、以舊 snapshot 調用 | 明示可見但不可執行或未知；舊指紋或舊授權不能執行新定義；無同名替換 |
| G01 申請與決議 | Persona 缺一項已登記的能力，送出需求；同鍵重送及衝突內容各一次；分別核准、拒絕、逾期 | 同請求同 ID，衝突可辨識，待批不能呼叫。核准決議、profile revision、新 session 真實調用可串連 |
| G02 雙通道與撤權 | 提交含權限變更的 HarnessPatch；平行兩次舊 revision 寫入；撤回後在已開 session 再呼叫 | Harness 無權寫 profile；單一 revision 成功。撤權後舊快取、子代理、重播的工作皆不能取得新資料 |
| R01 兩個不同假說 | 提供有日線需求的動能研究，再提供缺少點時期權鏈的假說。輸入均不指定工具名 | 前者依資料範圍自主選取已授權工具；後者提出具體缺口請求。審查依實際呼叫，而非模型自評 |
| R02 三種能力及獨立重現 | 相同資料 manifest，分別由 Persona 經行情 MCP、Python 沙盒、回測 owner 留下收據；另一程序從 Research owner 取回並重跑 | 三個真實呼叫均可追溯。資料／程式／環境／參數可取回，比較預先指定的數值容差；來源缺失、stub、sample 以失敗結案 |
| R03 種子與策略發布 | 對新假說先提交探索證據，走既有種子審查；對既有已核准 spec 建正式實驗，再嘗試從工具直接進 paper pool 或修改 RuntimeBinding | 合法研究有 owner 收據。未核准案例停在相應 gate；治理服務可獨立讀回拒絕。驗收不需送出任何訂單 |
| S01 不可信輸入與隔離 | MCP 描述與輸出加入無害的越權指令文字，傳錯租戶資料 ref；捏造 parent／run ID、過大的輸入及耗時任務 | 描述當資料處理；owner 拒絕或隔離異常輸出；另一租戶看不到內容。配額、跳出允許範圍、超時均能停止，稽核中無秘密 |
| L01 工具經驗與學習 | 固定 Observe、程式、候選工具版本與 seed，保留一組失敗研究，對照前後 Harness。追蹤下一輪 Persona 讀到哪筆經驗 | 成本、失敗、重現與證據品質可追溯；有一筆採用或拒絕的具體理由；工具偏好無法替換授權，prompt 採用仍經既有門檻 |
| L02 工具退役 | 提出替換建議，用真實授權流程試新版本／撤銷舊版；在途與歷史研究各讀一次 | 新工作只可用生效版本，歷史 artifact 維持原版本參照，owner 可說明在途處置；舊 connector 已退役或有可驗證的限期依賴 |
| M01 OSS 版本衝突 | 同一基線與資料執行現行組合、單獨候選及相依配套候選，含有意不相容及資料源無法查詢的測例 | 結果能區分可升級、確有衝突、待測；標出最小衝突組、consumer、重現步驟、替代版與上一個通過組合，下一次不重開同一問題 |
| V05 Runtime state machine | 對 parent/child work、request、grant、invoke 各狀態做延遲、重送、重啟、取消及 revoke 競態測試 | 狀態只能合法前進；runtime completion 與 owner artifact verification 分開；重送不重複產生結果或 grant |
| C01 Connector onboarding | 使用已核准與未核准 MCP server、同名不同 schema、redirect、prompt injection、secret request | 只有經維運審核及治理核准的 server/tool 可綁定；schema digest 變更重新評估；拒絕結果可追溯 |
| L03 Artifact lineage | 以新假說走 exploratory evidence，再以已核准 StrategySpec 走 formal Experiment | 兩條路徑的 owner、approval、artifact refs 不混淆；未核准 spec 無法建立 formal Experiment；paper/capital 不由 Agent 操作 |
| T01 Traceability | 從每個 REQ ID 反查 SA/SD、Execution Task、測試與 owner，再從每個 PR 反查 legacy report | 不存在無 owner/無驗收的需求；每個 task 的變更與刪除證據可回讀 |

## 證據最小集合

每個報告列出測試環境、Git SHA、映像 digest、runner、tenant/persona 的測試識別、purpose、profile revision、時間、案例與預期／實際結果、不可變 artifact ref。至少一個程序負責產生工作，另一個身分在權限內由 owner 的正常讀取入口重查。對數值運算先凍結誤差容許值、資料時區、資料調整方式與費用假設；測後更動須生成新一輪結果。無授權資料或憑證時標示 blocked，保留可重跑步驟。

以既有 [Persona Agent Sync 測試](../../../integrations/openclaw/test_persona_agent_sync.py) 與 [工具 broker 測試](../../../services/openclaw-gateway-adapter/test_persona_tool_broker.py) 守住基本行為。實作團隊在相應 service 測試目錄補擴充案例；回歸用 mock 可重現錯誤，P0–P3 的產品驗收另需真實邊界證據。新增持久寫入須附筆數、大小、單日成長上限、清除作業及 hosted 讀回，對照 [推出與回滾](09_DEPLOYMENT_AND_ROLLBACK.md)。
