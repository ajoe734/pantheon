# 需求追溯、責任矩陣與 Release Gates

版本 1.0 · 2026-12-01 · 給 Coordinator、Task Owner、Reviewer 使用。人名與 agent 身分依正式 TaskStore 及當時 reviewer 配置，不由本文件猜測。

## 1. 需求追溯

| ID | 需求 | 規格 | Execution Task | 驗收 |
|---|---|---|---|---|
| REQ-001 | 確認 Gateway/Adapter/runner 版本與能力 | 02、07、09、14 | P0-A | V01 |
| REQ-002 | 普通 Persona 看見自身有效能力 | 02、04、11 | P0-B | V02、R01 |
| REQ-003 | 普通 Persona 使用 native Tool Search | 03、04、11 | P0-C | V01、R01 |
| REQ-004 | 普通 Persona native subagent 並恢復工作 | 02、04、10 | P0-C | V03 |
| REQ-005 | Consultation deny-all、MT-1..MT-6、自主 consult_request 不退化 | 01、03、05、10 | P0-C | V02、G02 |
| REQ-006 | Persona 提出最小工具能力需求 | 01、03、04 | P1-A | G01 |
| REQ-007 | 權限決議與 HarnessPatch 分離 | 04、05 | P1-A/B | G02 |
| REQ-008 | 決議成為 profile revision 並由新 session 讀回 | 04、05、10 | P1-B | G01、G02 |
| REQ-009 | 三種真實策略研究能力 | 01、02、11、12 | P2-A/B/C | R01、R02 |
| REQ-010 | 新假說先探索，再經 Seed Review / StrategySpec gate | 01、04、12 | P2-C | R03 |
| REQ-011 | Formal Experiment 僅接受核准 immutable StrategySpec | 02、04、12 | P2-C | R03 |
| REQ-012 | 成本、失敗、重現及證據品質進下一輪 OODA | 03、04、12 | P3-A/B | L01 |
| REQ-013 | 停用、替換、connector onboarding 由治理及 owner 控制 | 05、10、11 | P3-C | L02、S01 |
| REQ-014 | 每個 PR 遷移 consumer 並刪除被取代程式 | 08 | P0-P3、OSS-A | Legacy Removal Report |
| REQ-015 | OSS 週期檢查、相容性衝突定位與升級 | OSS task、09、14 | OSS-A | M01 |
| REQ-016 | 不增加 Dispatcher/Orchestrator/Scheduler 或第二套 catalog | 01、02、11 | 全部 | Architecture review |

## 2. RACI

R = Responsible；A = Accountable；C = Consulted；I = Informed。權限決議與 profile 套用是兩個不同責任，不可混成單一模型行為。

| 工作 | R | A | C | I |
|---|---|---|---|---|
| P0-A runtime probe | OpenClaw integration / DevOps | Gateway deployment owner | Persona、Security | Coordinator |
| P0-B snapshot projection | Persona service | Persona owner | OpenClaw integration、Security | Operators |
| P0-C Search/subagent | OpenClaw integration + Persona OODA | Gateway/Persona runtime owner | Security、Consultation owner | Coordinator |
| P1-A request intake | Persona OODA + Persona service | Persona owner | Governance | Requesting Persona |
| P1-B approval/profile revision | Governance + Persona profile owner | Governance 核決；Persona policy owner 套用 | Security、OpenClaw integration | Requesting Persona |
| P2-A market data | Source/Data owner | Data entitlement owner | Research、Security | Persona |
| P2-B sandbox | Research runtime owner | Research owner | Security、DevOps | Persona |
| P2-C evidence/experiment | Research/Experiment owner | Research authority + StrategySpec approval owner | Seed Review、Risk/Red-team | Persona |
| P3-A telemetry | Gateway/tool owner/Research | 各 receipt producer owner | Persona、Quota owner | Coordinator |
| P3-B harness experience | Persona/Memory | Persona owner | Learning、Risk | Persona |
| P3-C revoke/replace | Governance + profile/connector owner | 對應授權 owner | Security、Research | Affected Personas |
| OSS-A report/solver | CI/OSS maintainer + component owner | 各元件 pin owner | Security、Research、Gateway | Coordinator |

## 3. 依賴與平行工作

Design PR → P0-A → P0-B → P0-C → P1-A → P1-B → P2-A → P2-B → P2-C → P3-A → P3-B → P3-C。

- OSS-A 可與 P0-A 平行先做 inventory；P0-A 完成後納入實際 deployment digest/runner。OpenClaw pin bump 另走 OSS 升級 PR，不混入 P0。
- P0-A 的文件與唯讀 probe 可先行；P0-B/P0-C 對共用 profile、validator、plugin、broker 檔案需順序整合。
- P2-A/P2-B 可各自準備契約與隔離環境；端到端 P2-C 要三種工具均有真實 receipt。
- P3-A/B 可先設計資料欄位；正式驗收依賴 P2 真實 producer。
- P3-C 依賴 P1 授權決議與 P3 工具經驗，不建立獨立 disable endpoint。

## 4. 每個 Execution PR 固定交付包
1. Task ID、基線 SHA、變更範圍、owner。
2. 新增/修改/刪除檔案及符號表。
3. Existing Implementation Inventory；Reuse/Refactor/Replace/Delete matrix。
4. Consumer migration 清單及舊程式刪除證據；若無刪除項，列搜尋範圍及理由。
5. API/schema/Prompt/profile revision 變更與相容性說明。
6. 單元、契約、整合及真實 service-bound E2E；mock 僅供故障測試。
7. Security/tenant/revocation 測試；paper-only 界線。
8. 部署、觀測、回滾與資料留存說明。
9. 獨立 reviewer 結果與未解問題。
10. TaskStore 狀態、PR/commit/evidence refs。Merge 不等於 hosted accepted。

## 5. Release gates

| Gate | 放行條件 | 不通過 |
|---|---|---|
| Design | SA/SD/契約/tasks/測試/legacy policy 可追溯；未知已明列 | 不派 implementation |
| P0 | 普通 Persona 真實搜尋、snapshot、subagent 回件；Consultation deny-all | 不向該 runner 開放 |
| P1 | request→decision→profile revision→runtime readback；HarnessPatch 無增權 | 不啟用批准 |
| P2 | 三種真工具、exploration evidence、approved-spec formal experiment 分流 | 不進正式 gate |
| P3 | 下一輪 OODA 讀到經驗；revoke/replace 有效；舊工具無殘留呼叫 | 不啟用自動偏好 |
| OSS | 週報證據新鮮、solver 完整、相容測試、候選與 rollback ref | 保持現行 pin，列待測/衝突 |

## 6. 版本與範圍變更
每個 task 開始時重新 checkout dev，檢查 AGENTS.md、problem register、TaskStore、active PR 與部署現況。若原始碼已有相同責任，採沿用並補證據，不另建平行模組。若新查證發現本規格錯誤，直接修正引用與驗收條件。
