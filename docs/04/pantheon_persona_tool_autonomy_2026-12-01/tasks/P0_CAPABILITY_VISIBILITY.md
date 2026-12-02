# P0　讓普通 Persona 看見並使用已授權工具

實作順序為 P0-A → P0-B → P0-C。適用於指定試行租戶的一般 Persona 日常研究。交付人依序為 OpenClaw 整合維護者、Persona service 維護者、Gateway 插件與 OODA 維護者。正式會診的工具權限維持 deny-all；會前以本人身分執行的解讀須單獨驗收。部署版本、啟用的 harness、工具實際名稱與呼叫紀錄由 P0-A 建立證據。

## P0-A　比對部署版本，取得各類 session 的實際工具面

**輸入與修改位置。** 以部署對應的 Git SHA、Compose 覆寫檔、Gateway 容器 ID 建立採樣範圍。沿用現有部署診斷及 evidence 目錄的格式。Repo 基線的 Compose 標記為 `pantheon-openclaw-gateway:2026.7.1`，Dockerfile 基底為 `ghcr.io/openclaw/openclaw:2026.7.1`，治理文件另記載上游 commit 與 multi-arch digest。三者都需與執行中的衍生映像比對。[Compose](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/docker-compose.yml#L1105-L1115) · [Gateway Dockerfile](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/gateway/Dockerfile#L14-L17) · [上游固定版本](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/governance.md#L13-L19)

1. 於目標環境以唯讀身分記錄部署 revision、容器 image ID、可取得的 repo digest、容器內 OpenClaw 的版本輸出及 plugin build 身分。本機建置若無 registry digest，保存 image ID、build provenance 與來源。僅輸出欄位允許清單，避免整份環境變數或 Gateway config 進入證據。
2. 建立一般 daily、本人會前解讀、正式 consult、唯讀研究 child 四種情境。逐一列出 provider/harness、有效 session tool IDs、來源／版本、sandbox、限制與讀取時間。尚未建立的研究 child 標為待 P0-C 建立。記錄工具搜尋介面、子代理 spawn、yield、完成通知各自能否使用，並區分已觀測、明確未提供及探測失敗。
3. 對照固定上游版本。該版 embedded Tool Search 提供 experimental code、tools、directory 模式，啟用時可將符合當次 policy 的 plugin、MCP、client tools 納入目錄；Codex harness 使用另一組 native 介面。上游 spawn 在 embedded 模式的註冊有條件，僅憑工具原始碼無法證明已對 Persona 開放。對 runtime 不支援的組合保留原 profile，記錄受影響 Persona 與可驗收的支援路徑。[官方固定版 Tool Search](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/tools/tool-search.md#L10-L86) · [官方工具註冊](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/src/agents/openclaw-tools.ts#L414) · [官方子代理說明](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/tools/subagents.md)

**DoD。** 脫敏報告能用部署 revision、image ID、Gateway 版本、session 與時間重做。至少一個實際使用的普通 Persona harness 具備可測的原生發現與委派途徑，無支援組合列為阻斷。驗證時可故意中斷唯讀 probe，結果必須顯示未知。單純健康檢查成功或上游列出工具，只能當背景資料。

## P0-B　提供 persona_capability_snapshot 唯讀工具

此 PR 同步更新 ordinary daily profile allowlist、validator、agent sync、plugin 工具註冊及 broker purpose guard。在 PersonaToolBroker._execute 增加快照的明確唯讀派發；保留既有 proposal 路徑的型別檢查，未知工具明確拒絕。僅允許已註冊的日常 run 查自身資料。對會前解讀、會中 agent 和 child 預設拒絕此工具。在 provider 讀回同步後 profile，經真實 daily run 呼叫，並同時驗證舊版 profile 的 consumer。P0-C 在此基礎上加入 native Search／子代理。

**來源。** Persona service 已有不可變收據、依 ID 讀取、依 Persona 找到收據、具 tenant/actor 檢查的 action-capability 讀取方式。既有 `get_for_persona(..., run_purpose)` 對 daily 與 paper-advisory 的選取有差異。工具介面先解析當次 session 綁定的收據，以同一租戶的 Persona owner 身分檢查及 run purpose 做授權。歷史 session 查原 ID。不要把「該 Persona 最近一次收據」當成本次綁定。[持久化與選取](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/write_owner.py#L1064-L1149) · [租戶與執行用途檢查](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/persona/write_owner.py#L1873-L1895)

- 在既有 `pantheon-persona-tools` 與 `PersonaToolBroker` 新增唯讀契約，托管端從已登錄 run 和 session 取得 tenant、persona、purpose、profile revision。模型只可指定能力查詢字詞與分頁，禁止覆寫主體、endpoint、role。缺少可信租戶或快照綁定的舊 run 仍可按舊契約完成原工作，新增能力回報不可用。舊 session 的 readback 依原 schema 仍可重播。
- 回傳既有 snapshot ID，再與當次 Gateway catalog、已部署版本、可見範圍、owner 可用性和 run purpose 求交集。標出「本次可呼叫」、「本租戶可申請」、「暫不可驗證」，前兩者分別有 invoke 與 discover 的條件。可申請能力只揭露治理准許公開的描述；其他租戶和不可揭露項目不回傳名稱或命中數。動態可用性有查詢時間，不寫回覆蓋歷史收據。
- 摘要提供能力名稱、適用問題、輸入輸出型別、資料範圍、side effects、版本、成本／配額與 schema 引用。未量測欄位使用 unknown。頁面上限、過期 cursor、schema 查無項目皆有測試。工具描述視為資料。Gateway 或 owner 失聯時禁止把快取標為可執行，標上原因。operator 專用 bridge 的 degraded allowlist 不能直接成為 Persona 的目錄。[既有 operator 工具列舉行為](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/tool_workflow_bridge.py#L1274-L1352)

**DoD。** 啟動兩個租戶的真實 session；從模型發出的 snapshot tool call、broker run record 與 Persona owner 讀回對照相同 ID。將同一 Persona 開第二個 session 並切換 revision，兩個歷史快照各自可讀，第一個 session 無新授權。用受控測試資料驗證跨租戶查詢、竄改參數、未登記 run、owner 故障與撤權，一律無未授權資料或呼叫。

## P0-C　把 native Search 與子代理接到普通 Persona

**修改位置與約束。** 基線 profile 預設 allow 為 read 加三個 brokered tools。validator 僅接受指定名稱、要求三個 brokered tools、保留必備 deny 與 exec deny。現有 broker 調用此驗證。插件也在 `before_tool_call` 依 agent ID 快取前次 broker 的 allowed tools，可能造成不同 session 狀態不一致。三處須一併遷移，防止開一處即被另一處阻斷，或因冷快取而放行。[普通 Persona profile](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_agent_sync.py#L158-L214) · [broker 身分及用途](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/persona_tool_broker.py#L417-L524) · [插件 hook 與工具註冊](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts#L289-L351)

| 情境 | 工作與驗收 |
|---|---|
| 普通 Persona | 以 P0-A 證實的工具名建立明列版本的 baseline，透過既有同步寫入並讀回。使用自然語句搜尋一種研究需求，取得並 describe 受控工具，保留原生 tool call ID、schema 與 readonly 調用證據。原生搜尋內部呼叫也須套用目的工具的授權。 |
| 子代理 | 原生 spawn 只准指向獲准研究身分。從執行時核定父子 tenant、清單與 budget 交集、專用唯讀工作區、最大深度與並行數。child 不繼承操作者憑證、個人記憶、可提交提案或交易能力。以另一個可控 session 驗證無法任選身分或轉派。 |
| 非同步與重啟 | 父 run 記 parent session、child run、工作引用、deadline；子代理延遲跨越日常 turn deadline 時父端可結束本輪，保留 pending。由 OpenClaw 原生 announce 將完成事件帶回；owner 以 child run／結果 ID 冪等關聯，下一輪在同一研究脈絡讀回。測晚到、重送、已取消、父端重啟與 revocation。不以輪詢 scheduler 模擬原生回件。 |
| 會前與會中 | 會前 `panel_interpretation` 使用本人 agent，工具面僅保留原准許的 recall；它與 daily 同時執行時，即使插件快取冷或熱，原生搜尋、spawn、proposal 都被禁止。正式 consult 受 deny-all admission，仍拒絕輸出 function calls。MT-1～MT-6 與自主 consult_request 都回歸。[會議 admission](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/consultation_provider.py#L403-L439) · [正式回覆驗證](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/services/openclaw-gateway-adapter/consultation_provider.py#L1167-L1185) |

在執行端覆核 host 身分、租戶、run purpose、profile revision 及即時撤權。既有 broker 一次性 hook admission 僅涵蓋其代理工具；native 路徑需證明上游 host 有足夠 context 作相同裁決，否則該 harness／purpose 組合維持封閉。先核對 native 搜尋能否只查本次可執行集合；可申請描述由 P0-B 交付。

**Prompt 例。**「你的問題需要哪一項能力？先讀此 session 的能力摘要。用原生搜尋查到候選，讀取 schema 與成本，再決定自己做或委派。交給子代理時附資料引用與驗收問題。等候中的工作記下工作引用，下一輪只採用能回讀的證據。」以 `build_brokered_cycle_prompt` 與 `build_persona_soul` 的既有組裝入口整合；保留原有先 recall 再提案、Observe 大小控制與單輪 deadline。[Daily Prompt](https://github.com/ajoe734/pantheon/blob/7a57baabf0aff55b20497953c446a96165a83a18/integrations/openclaw/persona_ooda_runtime.py#L63-L96)

**DoD。** 附一筆模型實際搜尋、描述、呼叫工具與一筆 native 子代理完成、父端恢復、owner 讀回事例；提供同租戶並發日常／會前 run、正式會診與跨租戶拒絕的證據。任何一個原生工具都不得通往券商下單、paper/live 交易執行、資金操作或 RuntimeBinding。每項證據列實際啟用的 provider/harness。

## 清理、觀測與復原

| 任務 | 沿用／重構 | 遷移與刪除證據 |
|---|---|---|
| P0-A | 沿用現有 runtime probe 與部署 evidence | 盤點可達腳本、CI、runbook；發現同用途且已改用新輸出的探測器，更新 consumer 並刪除舊腳本與舊指引。僅做 health 的腳本有獨立用途時記明。 |
| P0-B | 沿用 Persona receipt 與 BFF consumer；在既有 broker 增設投影 | 搜尋 capability 查詢及 fallback，逐一標示 operator／Persona 讀者。刪除已由投影取代且無其他讀者的 Persona 專用分支；operator 既有契約列回歸。 |
| P0-C | 將 profile 產生、驗證、同步與 hook 使用同一版本化 policy | 遷移現行註冊、同步、OODA consumer。移除已被取代的固定 allow、跨用途快取判斷與過時 prompt；刪除以假 delegate completion 當通過的驗收。保留 deny-all 與原型態回歸測試。 |

觀測各組合可用率、denial reason、快照版本不一致、回件延遲及去重結果。遇到跨租戶暴露或會中可用工具立即停試行綁定，撤銷未完成委派、切回前一個安全 revision，再以 ordinary／panel 的實際工具讀回驗證。若前一 revision 含已撤銷 capability，產生排除該能力的新 revision。歷史收據、事件與清理對照表保留供回溯。
