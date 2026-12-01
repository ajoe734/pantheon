# 系統設計｜能力解析、授權與研究證據

版本 1.0 · 2026-12-01 · 下列程式基線與提議修改可獨立審查。

## 現有實作與證據

| 判定 | 基線事實 | 實作影響 |
|---|---|---|
| 已核對原始碼 | Gateway Dockerfile 第 17 行與 Adapter Dockerfile 第 10 行皆引用 OpenClaw 2026.7.1。Compose 第 1115 行為衍生映像名稱。上游 tag、commit 與基底 digest 見治理檔。 [Gateway](../../../integrations/openclaw/gateway/Dockerfile) · [Adapter](../../../services/openclaw-gateway-adapter/Dockerfile) · [Compose](../../../docker-compose.yml) · [治理 §1、§8](../../../integrations/openclaw/governance.md) | P0 記錄 hosted manifest、正在提供服務的 gateway／adapter 映像 ID 與 CLI／server 版本，核對實際 runner。基底 digest 與衍生映像 digest 分欄 |
| 已核對指定上游 commit | 2d2ddc43 的 Tool Search 有 code、tools、directory 模式；不同 harness 有自己的發現方式。session 文件列有 spawn、yield 與子代理。 [Tool Search](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/tools/tool-search.md#L10-L82) · [Session tools](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/concepts/session-tool.md#L12-L30) · [MCP CLI](https://github.com/openclaw/openclaw/blob/2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4/docs/cli/mcp.md) | 建立 provider × runner × role 實際矩陣。在某一 runner 成功，僅能對該組合宣稱可用 |
| 已核對現有授權 | 一般 Persona 的治理 profile 定義三個 brokered tools 與原生 read；validator 檢查工具集合及執行限制。plugin hook 可依快取過濾其他工具。broker 按目的與已註冊 run 重新裁決、記錄提案。 [Profile](../../../integrations/openclaw/persona_agent_sync.py) · [Hook](../../../integrations/openclaw/plugins/pantheon-persona-tools/src/index.ts) · [Broker](../../../services/openclaw-gateway-adapter/persona_tool_broker.py) | 同步改 validator、profile 同步、hook 及 session binding。保留原 proposal／memory 語義，研究工具取得另外明定的受限用途 |
| 已核對會診 | 會中專用 agent 的 provisioning 與 admission 要求 deny-all；_persona_response 於第 1182–1185 行拒絕 function_calls。會前 panel_interpretation 為另一個 run purpose。 [Provisioning](../../../services/openclaw-gateway-adapter/consult_agent_provisioning.py) · [Provider](../../../services/openclaw-gateway-adapter/consultation_provider.py) | 同一 Persona 不同時段、不同 session 可有不同權限。測試會前、會中與同時進行的一般研究 |
| 已核對快照 | Persona write owner 已有 PersistentCapabilitySnapshotOwner、不可變快照、讀寫端點與 action-capability 查詢。控制平面的 PersonaPolicyResolver 有 ToolProfile、RoutePolicy、ConsultPolicy。 [Owner](../../../services/persona/write_owner.py) · [Resolver](../../../services/control-plane/persona/persona_policy_resolver.py) | 新工具只讀已存在快照與當次 runtime 資訊；operator bridge 的 effective list 是另一種身分的觀點 |
| 已核對研究與治理程式 | 有 governed dataset、seed materializer、獨立 Research authority、vectorbt worker；斷開資料或使用 stub 的結果不能作為正式驗收。 [Dataset](../../../services/research/governed_market_dataset.py) · [Materializer](../../../services/source_ingestion/seed_materializer.py) · [Authority](../../../services/research/experiment_orchestrator/authority.py) · [Worker](../../../services/research/vectorbt/worker.py) | 拿到工具名稱只證明發現。須由 Persona 真實調用、後端讀到授權資料，Research owner 獨立回讀，另一次執行依指定容差重現 |
| 已核對 Harness | 既有 cycle 與 adoption 流程記錄與檢驗 Persona 修改。 [Cycle](../../../services/persona/harness_cycle.py) · [Adoption](../../../services/persona/harness_adoption.py) | 沿用 Harness 經驗、重播及採用流程；治理核准另由授權 owner 保存 |
| 待服務端驗證 | 線上實際映像、已啟用 MCP servers、各 runner 在指定 persona session 的有效工具、SDK 與服務間 schema 相容性、部署中的回件機制 | P0-A 輸出帶時間與來源的證據；觀察失敗記 unknown，列需補測的 runner 或環境。Qlib、vectorbt、statsmodels、QuantLib 目錄存在並不足以宣稱 Persona 可呼叫 |

## 資料與控制流程

```mermaid
flowchart TD
  P["Persona 提出假說"] --> V["讀取當次有效能力"]
  V --> D{"已有合適工具？"}
  D -->|有| R["OpenClaw 呼叫或委派"]
  D -->|缺少| Q["建立能力申請"]
  Q --> G{"治理決議"}
  G -->|核准| B["綁定新版 profile 並回讀"]
  G -->|退回| P
  B --> V
  R --> E["Research 保存證據或反例"]
  E --> S["種子審查與策略生命週期"]
  E --> H["Harness 經驗"]
  H --> P
```

1. **發現與選擇**。由可信 owner 產生可展示 metadata。以 tenant、Persona、run purpose、session/revision 與 runner 實際清單投影。可申請項目只顯示允許揭露的能力描述。當上游不可達，回傳退化狀態與觀測時間。在直接工具與搜尋後執行兩條路徑均檢查當下授權。
2. **變更權限**。需求帶有可追溯的假說、理由、使用目的、成本與資料範圍。治理核准綁定版本、物件 digest、期限。profile owner 以預期修訂號更新，核准、已套用、runtime 見到變更是三個觀測。重試延用原 request 與 decision。核准後才可開啟或刷新適用 session；撤權以即時拒絕為優先。
3. **非同步回件**。在原工作記錄保存 parent/child run ref、工作目的、預期交付、接受條件與 deadline。OpenClaw 接受委派後即可交回當輪可完成的工作；完成通知依 tenant、parent、child 身分合併至原 case，與原生狀態讀回核對，重送只附一次。預算耗盡、父 session 關閉、子工作逾時、撤權晚到都留可讀結果。父回合結束不代表子工作成功或失敗。利用既有 OODA 的下一輪恢復，控制 prompt 大小與原 turn 時限。
4. **證據保存**。以資料時間截點、input hash、工具／程式／環境版本、seed、參數與 output hash 組成可重跑紀錄。保留成本、耗時、錯誤或拒絕原因及品質量測。經驗只引用 owner 授權可見的 evidence ref；原始資料、私有聊天、credential 留在持有者。
5. **維護與退役**。套件或 MCP 工具變動會使相容性與授權綁定失效或需重驗。以 [OSS 工作單](tasks/OSS_UPGRADE_COMPATIBILITY.md) 比較現行與候選並觀測跨版本回讀。撤權由治理執行；已產生的研究證據沿用原版本參照及讀取權限。

## 實作前需解決的具體問題

| 問題 | 負責與交付物 | 無證據時的處置 |
|---|---|---|
| hosted 跑哪個 runner？Tool Search 及子代理回件在此 runner 如何呈現？ | P0-A/C，記錄映像、原生具名行為與真實 call/announce receipt | 該格顯示「未驗證」，停止向該 profile 發布新能力 |
| profile 的現行可寫版本與可稽核 revision 在哪？ | P1-B 追第一個寫 owner、讀 consumer 與比較後交換行為 | 補強既有 owner，再進行綁定 |
| 三個真能力的服務或 wrapper 能否讀回？ | P2 具名資料來源、隔離環境、實驗 owner、重播證據 | 宣告 capability 不可用或待申請，禁止以 fixture 代填 |
| 均線／統計差異是新版本造成，還是行情被重編？ | OSS-A、P2-C 固定資料 manifest 與程式，分別變更 runtime 及資料 | 標成待測並附差異，保留現行 pin |

設計背景可接續閱讀 [OpenClaw runtime contract](../../../OPENCLAW_RUNTIME_CONTRACT.md)、[Persona runtime](../../../PERSONA_RUNTIME_MODEL.md)、[多人格意見與衝突](../../../MULTI_PERSONA_AGGREGATION_AND_CONFLICT_RESOLUTION.md)、[Persona cycle reconnect](../pantheon_persona_cycle_reconnect_2026-11-12/SD_PERSONA_CYCLE_RECONNECT_2026-11-12.md) 與 [策略池自主性](../pantheon_strategy_discovery_sources_2026-11-10/SD_PERSONA_STRATEGY_POOL_AUTONOMY_2026-11-12.md)。
