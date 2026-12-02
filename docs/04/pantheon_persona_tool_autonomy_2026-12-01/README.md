# Persona 自主管理研究工具

[P0–P3 設計總索引](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/00_INDEX.md) · [P0–P3 與 OSS-A 派工順序](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/06_EXECUTION_TASKS.md)

## 可重用工具的開發與研究驗收

2026-12-02 補充設計。此處的工作包供工程派工與驗收使用。工程基線為 [Pantheon dev b509b59](https://github.com/ajoe734/pantheon/commit/b509b59f5d030f9ee6cbdf4563322965c42cc790)，前置規格取自 [設計 PR #8196](https://github.com/ajoe734/pantheon/pull/8196)。正式執行狀態由 TaskStore、部署清單及研究服務的實際紀錄分別確認。

Persona 對原研究問題負責。它選擇既有工具、提出需求、撰寫研究原型與驗收樣本，並決定工具是否解決問題。需要修改共用程式時，由現有工程主機接件，supervisor 指派 autoworker 實作，獨立 reviewer 審查。工具啟用後，原 Persona 在同一研究案例內驗收。其他 Persona 可依各自的授權重用已發布版本。

### 派工與驗收責任

| 工作包 | 直接前置 | 實作主責與交接對象 | 驗收證據 |
|---|---|---|---|
| [TOOL-DEV-A　從需求到工程任務](tasks/TOOL_DEVELOPMENT_INTAKE.md) | P1-B | Governance 核准開發範圍。工程工具維護者負責受理與 TaskStore 回讀。需求 owner 對原研究案例回報結果 | TDA-01～TDA-05。核准與重送後正式任務只有一筆，能從原需求讀回收據。未核准、跨租戶、停機、恢復與撤回均有可驗結果。 |
| [TOOL-DEV-B　從工程交付到原研究驗收](tasks/TOOL_DELIVERY_AND_RESEARCH_ACCEPTANCE.md) | TOOL-DEV-A、P2-C | Data／Research 維護者對工具負責。autoworker 開發，reviewer 審查，部署與 profile owner 分別交付版本與授權。原 Persona 驗收 | TDB-01～TDB-05。原 Persona 使用部署版本解決原案，第二個獨立授權的 Persona 重跑。結果錯誤、授權拒絕與版本撤回都能追到原需求。 |

P1-B 完成後，TOOL-DEV-A 可和 P2 的研究工具工作平行。TOOL-DEV-B 需要 P2-C 的真實研究產物與獨立讀回。P3 之後可引用實際使用經驗，OSS-A 接收已驗證的依賴與協定版本組合。這兩項工作沿用原派工、審查、發布及授權流程。

### 一項需求怎麼走

| Persona 發現的缺口 | 處理方式 | 原研究案例可看到的結果 |
|---|---|---|
| 有合適工具，只缺使用權 | 原 P1 治理與 profile 流程 | 綁定版本與範圍的授權，或有理由的拒絕 |
| 已有合適來源或可接入的現成 MCP | 用已審查的工具。尚未登錄的外部服務交 connector owner 驗證來源、版本、資料權利及副作用 | 既有工具的真實結果或接入處置。需要寫新整合程式時才進 TOOL-DEV-A |
| 已有資料，只需一次性計算 | P2 沙盒，用固定資料與環境保存可重跑的程式 | 研究 artifact、程式及資料版本 |
| 來源缺關鍵資料或使用授權 | 交給資料 owner。缺少真人才知道的證據時使用既有求助流程 | 資料來源、明確缺項與恢復條件 |
| 多次研究需要相同能力，現有實作不足 | 檢查既有 adapter 與進行中的工程工作。能擴充則原地擴充。治理核准開發範圍後走 A、B | 可重用發行版本、各自的使用授權、原案與獨立重跑結果 |

### 兩個決定與一條證據鏈

**開發決議**指明要建什麼、誰負責及可使用的工程資料。**使用授權**則指定實際工具版本、使用者、資料範圍、用途及期限，由既有 Governance、profile 與資料 owner 落實。工程端取件驗證並簽署本機封包，產品 BFF 只處理產品需求與受權證據。一般研究持續使用 OpenClaw，工程主機停機時產品可繼續服務。[工程與產品界線](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/docs/02-architecture/development-tooling-product-boundary.md#L13-L50)

需求版本和開發決議連到工程任務，任務連到審查過的 commit 和實際部署版本，再連到該租戶的 profile revision、工具調用及 Research 產物。原 Persona 說明原案是否解決，審查者按相同輸入重現結果。這些識別碼沿用各服務已發出的收據，產品只保留獲授權的關聯。缺失、拒絕或遲到的證據由各自 owner 記錄。

### 工具選擇與退役

優先擴充既有研究服務。對 Python 維護的能力，需要跨 OpenClaw session 以 MCP 發現、呼叫時，優先採官方 Python SDK，只公開獲准的操作。用 Inspector 驗工具列舉與呼叫，用 Conformance 驗實際版本的協定行為，再用研究樣本驗業務結果。多個既有 OpenAPI 的轉接可另評估 FastMCP。OpenHands 的隔離工作區僅在現有 autoworker 的執行環境有具體不足時評估，沿用同一份工程任務與審查紀錄。[現有研究入口](https://github.com/ajoe734/pantheon/blob/b509b59f5d030f9ee6cbdf4563322965c42cc790/services/persona/oss_runtime.py#L132-L157) · [官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk) · [MCP Inspector](https://github.com/modelcontextprotocol/inspector) · [MCP Conformance](https://github.com/modelcontextprotocol/conformance) · [FastMCP 的 OpenAPI 整合](https://gofastmcp.com/integrations/openapi) · [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk)

每個實作 PR 應列出被取代的程式、設定及使用端，完成遷移後刪除失效的 wrapper、註冊、排程、依賴及旗標，附刪除差異與由正式入口重跑的證據。仍有使用者的相容路徑要列出負責人與退役條件。歷史研究收據依原權限與期限保留。[遷移與舊碼清理規格](https://github.com/ajoe734/pantheon/blob/97e94d72f956b58c63af93dacf51ef8866782549/docs/04/pantheon_persona_tool_autonomy_2026-12-01/08_MIGRATION_AND_LEGACY_CLEANUP.md)
