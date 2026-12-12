# Pantheon 全系統進度與下一階段驗收基準

- 文件日期：2026-12-12
- 狀態：跨 Repository 進度基準與執行排序；不是產品功能完成宣告
- 本次 GitHub 讀取基準（更新至 13:40Z 左右）：Pantheon `dev` `23ae18a520e269dbcdc996684e913eaeab0f1d45`；execute-plans `dev` `53a0df641a175eee5bae795a2d539153d8aff79a`
- 最新已完成 hosted release：Root 116，Pantheon backend `76d5e430c` + execute-plans frontend `453e04844`，profile `operator-live`，verdict `accepted`
- 本文件只記錄截至上述讀取基準可核對的 GitHub／CI／部署／驗收證據。後續狀態以最新 workflow、served manifest、`/bff/version` 與 owner evidence 為準。

## 1. 給開發團隊的結論

1. **部署配對阻塞已有實際突破。** Root 116 完成 backend deploy、exact FE/BFF admission、frontend switch 與 post-deploy verdict，結果為 `accepted`。不得再沿用 12 月 9 日「部署仍卡在舊 FE manifest／BFF baseline」的過期結論。
2. **最新 dev 不等於最新 hosted。** Root 116 實際服務的是 backend `76d5e430c` + frontend `453e04844`；本文件讀取時 dev 已前進至 backend `19cddf0a`、frontend `53a0df64`。Root 116 只驗收其精確 release pair，不替後續合併的 PR 背書。#8743、#8820、#8819、#8828 等於 Root 116 之後才合併的工作，需由下一個精確 release pair 驗收。
3. **Persona／OpenClaw 已有真實執行鏈修復合併。** Native Tool Call、child-agent lifecycle hooks／回報關聯、Memory Writeback binding owner resolution 等已有程式與測試證據；但合併、部署、runtime enabled、hosted acceptance 仍是不同狀態。
4. **Agora short-screen／holdings widget 的特定 hosted journey 已 accepted。** 這不等於 Agora Dynamic Visualization v2.3 全部完成；WidgetSpec／ChartSpec 新版 consumer、Factor 真實 owner／授權、Plugin 真實 artifact／ABI、Library 完整 journey 仍須按各自證據追蹤。
5. **下一階段應以「同一個精確 FE/BFF pair 的端到端驗收」收斂，不應再建立平行架構。** 不新增第二套 broker、dispatcher、scheduler、registry、plugin host、Library repository 或 evaluator；沿用各既有 domain owner、TaskStore、supervisor、release controller 與 acceptance gate。

## 2. 狀態定義：不可混用

| 狀態 | 判定條件 | 不代表 |
|---|---|---|
| `merged` | PR 已合併至目標分支 | 已部署、已啟用或已驗收 |
| `deployed` | 該 commit／artifact 已包含在 hosted served pair | 功能 journey 已通過 |
| `runtime enabled` | 正式設定、授權及 runtime readback 證明能力已啟用 | 使用結果正確或業務驗收通過 |
| `accepted` | 對應 acceptance gate 在精確 served pair 上通過；跳過項目另列 | 其他未執行或 skipped 的 journey 通過 |
| `open / pending` | PR、review、CI、部署或驗收尚有未完成條件 | 可由測試 fixture 或文件宣告完成 |

**所有進度報告必須同時列出 commit／release pair、證據時間、通過／失敗／跳過項目及其範圍。** 不以 PR 數量、測試通過率、文件存在或單一總體 `accepted` 推算全系統完成率。

## 3. Repository 與 hosted 版本基準

| 項目 | Backend / Pantheon | Frontend / execute-plans |
|---|---|---|
| Repository | [ajoe734/pantheon](https://github.com/ajoe734/pantheon) | [ajoe734/execute-plans](https://github.com/ajoe734/execute-plans) |
| branch | `dev` | `dev` |
| 本次讀取 HEAD | `23ae18a520e269dbcdc996684e913eaeab0f1d45` | `53a0df641a175eee5bae795a2d539153d8aff79a` |
| HEAD commit 時間 | 2026-12-12 13:05:23Z | 2026-12-12 10:50:27Z |
| Root 116 served commit | `76d5e430c6b5613e0ca465913d7bfb64fdd6ef06` | `453e04844f673ecfb2b306f6d9fe89e288409c8e` |

- [Root 116 release workflow](https://github.com/ajoe734/pantheon/actions/runs/48948421784)
- [Pantheon dev branch](https://github.com/ajoe734/pantheon/tree/dev)\n- [Pantheon latest dev commit](https://github.com/ajoe734/pantheon/commit/23ae18a520e269dbcdc996684e913eaeab0f1d45)
- [execute-plans dev branch](https://github.com/ajoe734/execute-plans/tree/dev)
- [Dev environment canonical identity／release rules](../deployment/vm-dev-staging-prod-management-plan.md#31-dev)
- [Frontend hosting rules](../frontend/execute-plans-dev-hosting.md)

Root 116 workflow於 2026-12-12 07:43Z dispatch；Deploy job、Admit and switch job及 post-deploy verdict均成功。Deploy 包含 exact FE/BFF pair contract precheck、immutable admission、prior artifact capture、backend deployment、public BFF version smoke、Agora restart-persistence smoke；Admit and switch 完成 exact frontend gate and switch。Problem Register 記錄該 release 為 `accepted`。

### Root 116 acceptance 限制

- 17 項 release checks passed。
- 3 項 skipped：
  - `persona-member-book-admission`：當時沒有 pool 具備 current member。
  - `trade-journey-quantity-adjustment`：outage 後該觀察窗口沒有交易 decisions，exit 77。
  - `trading-pulse-operator`：`ranking_sample_changed_during_read`。
- Read-only hosted check 約於 2026-12-12 10:18Z：BFF `76d5e430c`、59 個 containers running、無 unhealthy container；renewal health 已設定且三個 pools 均 renewed。
- 因此 Root 116 的 `accepted` 是精確 release gate 的狀態，不得描述成 Member Book 或 Trading Pulse 所有 journey 都通過。

## 4. 跨系統工作面狀態

### 4.1 Persona／OpenClaw Agent Runtime

| 工作 | 證據／PR | 狀態與限制 |
|---|---|---|
| Native Tool Call、per-call correlation、child lifecycle hooks 與 authenticated child announce | [Pantheon #8820](https://github.com/ajoe734/pantheon/pull/8820) | merged；plugin npm tests 41 passed、broker/integrated replay 72 passed 4 skipped、adapter 143 passed。這些是 targeted tests，不等於 Root 116 hosted acceptance。 |
| Memory Writeback binding owner resolution | [Pantheon #8819](https://github.com/ajoe734/pantheon/pull/8819) | merged；移除錯誤 persona ID prefix stripping，透過 Capital binding readback 驗證 owner／tenant／pool／persona；保留既有 30s cadence。Hosted historical Memory 仍須以既有 task 的 external_wait／hosted evidence 判定。 |
| OpenClaw pool default model 與 Tool Search scope | [Pantheon #8743](https://github.com/ajoe734/pantheon/pull/8743) | 已於 2026-12-12 11:45Z merged；但晚於 Root 116 的 deploy cut，尚不能標記 deployed／hosted accepted。AC7 仍須在包含此 merge 的新 served pair 上執行。測試需確認 real OpenClaw case 是 pass 而非 CI skip。 |
| Chair Round-2 source refs | [Pantheon #8818](https://github.com/ajoe734/pantheon/pull/8818) | merged；Round-2 prompt 要求 recoverable research assignments 帶真實 source_refs。 |
| Persona tool autonomy 基本原則 | [Persona Tool Autonomy README](./pantheon_persona_tool_autonomy_2026-12-01/README.md) | 沿用既有 OSS、Research Worker Gateway、MCP registry 與 OpenClaw；不可將登錄視為可呼叫，也不可重寫研究引擎。 |

**下一個驗收目標：**在同一 hosted release 上證明普通 Persona 的授權工具可搜尋／呼叫、tool_call args 與 call identity 正確、child spawn/end 可回到正確 parent、拒絕／逾時／重播不會錯配，以及 Memory writeback 只寫入已驗證的 binding owner。#8743 需先完成既有 review／merge／deploy 流程，再做 AC7 readback。

### 4.2 Agora Dynamic Visualization／Widget Runtime

| 工作 | 證據／PR | 狀態與限制 |
|---|---|---|
| Holdings Widget short-screen、1280px grid、menu first-click | [execute-plans #1225](https://github.com/ajoe734/execute-plans/pull/1225)、[Pantheon #8795](https://github.com/ajoe734/pantheon/pull/8795) | 特定 hosted journey 已 accepted；以真實 pointer／scrollbar 測試。不得擴大宣稱整個 Agora v2.3 accepted。 |
| Library v3／Plugin／version backend | [Pantheon #8796](https://github.com/ajoe734/pantheon/pull/8796) 及 Agora v2.3 既有 task chain | 已有多項 backend work merged；每個 consumer 與 hosted journey仍依 exact release evidence 判定。 |
| Factor fairness timing／UTC-day budget SQL | [Pantheon Agora R2 PR search](https://github.com/ajoe734/pantheon/pulls?q=AGORA-VIZ-R2) | 相關修正已合併；測試穩定化或 SQL 修正本身不代表完整 Factor provider acceptance。 |
| Schema／Registry 與 runtime consumer | [Agora design index](./agora_visualization_pantheon_analytics_oss_audit_2026-12-07/00_INDEX.md) | 必須確認新 WidgetSpec 2.2／ChartSpec 2.1 從 schema、dispatcher、Workspace codec、Library validation、install 到 reopen 都保留 exact version/pins；不能以 schema published 或 projection 降版代替支援。 |
| Plugin artifact／Host ABI | [Plugin Runtime freeze](./agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_PLUGIN_RUNTIME.md) | 必須用真正 reviewed artifact 驗證 build digest、Registry admission、status lease、data row 與 event ABI、activation/revoke。舊 row／event fixture 或 synthetic module 不足以通過。 |
| Library 完整生命週期 | [Library persistence freeze](./agora_visualization_pantheon_analytics_oss_audit_2026-12-07/SD_FREEZE_LIBRARY_PERSISTENCE.md) | 正規化 Repository／UoW／PG isolation 已有實質修復；剩餘 quota、完整 replay metadata、exact pin、搜尋成本、備份還原及 hosted journey 逐項驗收。 |

### 4.3 Factor／Data V2

既有 Data V2、PIT／lag、null reason、cache reauthorization、bounded subprocess、deadline／kill／reap 已有合併及測試證據。後續只處理正式 owner integration 的剩餘差距：

1. Source owner 的實際 response schema 必須與 default Factor reader 一致；不准以 synthetic wrapper 掩蓋真 owner mismatch。
2. source/query identity、start/end/cutoff/warmup、資料版本與逐輸出 PIT 必須原樣傳遞。
3. entitlement 必須讀取正式 grant／revocation authority 與 revision；catalogue membership 或非空 principal 不是授權證據。
4. HTTP cancellation 必須傳遞至 executor，並證明取消後不繼續計算或寫 cache。
5. cache hit／TTL 內撤權、owner outage、歷史 cutoff、缺資料與不可用結果均需 positive／negative controls。

既有設計及最新 source-pinned audit：
[Agora design pack](./agora_visualization_pantheon_analytics_oss_audit_2026-12-07/00_INDEX.md)、
[2026-12-09 implementation recheck](https://github.com/ajoe734/pantheon/blob/18dc207b195830c611934d5ed4887e8180336aee/docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/12_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-09.md)。

### 4.4 Trading Pulse／Paper Trading／Member Book

| 工作 | 證據／PR | 狀態與限制 |
|---|---|---|
| PnL／scope witness 從授權 ledger observations 恢復 | [Pantheon #8828](https://github.com/ajoe734/pantheon/pull/8828) | merged；290 focused tests passed。明確保留來源 provenance、currency、economic interval、timestamp consistency。 |
| 三個 hosted browser contexts strict-pair read-only QA | [execute-plans #1228](https://github.com/ajoe734/execute-plans/pull/1228) | predecessor evidence checkpoint closed but unmerged；#8828 的 hosted acceptance 仍 pending。不可用 offline replay 或單元測試宣稱 hosted accepted。 |
| Member Book admission | [Problem Register](../operations/problem-register.md) | Root 116 因沒有 pool current member 而 skipped。這是當時前置資料狀態，不應偽裝成程式通過或立即另開同根因 bug。應在 pools 有有效 member 且正式 mark 後重跑既有 probe。 |
| Quantity adjustment journey | Root 116 | 因觀察窗口無 decisions 而 skipped；在有真實 decision 的窗口重跑，不以空資料通過。 |

### 4.5 Search／資料索引與平台治理

- [Pantheon #8801](https://github.com/ajoe734/pantheon/pull/8801) schema apply-on-start 已在 Root 115 served release accepted，UndefinedColumn errors 為 0。
- [Pantheon #8814](https://github.com/ajoe734/pantheon/pull/8814) 已合併：排除 market rows、bounded retirement、提高既有 refresh batch/budget、揭露 backlog freshness。Root 116 payload backend 為 `76d5e430c`；problem register 明確指出 #8814 尚未部署，故不得標為 hosted accepted。
- [Pantheon #8821](https://github.com/ajoe734/pantheon/pull/8821) 更新 37 個 reader inventory sites；這是 CI inventory／storage manifest 治理，不是產品 runtime 功能。
- [Pantheon #8831](https://github.com/ajoe734/pantheon/pull/8831) 僅更新 RC4 hosted evidence register，沒有改產品程式。

## 5. 既有問題的延續方式與禁止重複建置

以下是架構邊界，不是新增服務的需求：

| 領域 | 唯一既有權責／入口 | 不得新增的平行實作 |
|---|---|---|
| Agent runtime／sessions／tool calling | OpenClaw + 既有 Pantheon adapter／persona tool broker | 第二個 Agent runtime、session store、tool dispatcher |
| Task assignment／worker coordination | 既有 TaskStore、supervisor、autoworker、既有 dependency/review flow | 第二個 scheduler、dispatcher、patch inbox 或平行任務資料庫 |
| Research／OSS | 既有 Research Worker Gateway、domain adapters、既有 OSS owners | 新 Research Engine、重寫 Qlib/vectorbt/statsmodels/QuantLib |
| Market/source data | 既有 Source Ingestion／data owners | 第二套行情服務或 Factor 私有資料複本 |
| Factor | 既有 `factor_rule_v1` grammar、Factor owner、既有 bounded executor | 第二個 evaluator／DSL／cache authority |
| Widget／Chart definitions | A3 Registry、WidgetSpec、ChartSpec、DashboardRecipe | 第二個 Registry 或 Library 自有定義庫 |
| Plugin | D1 governed pipeline、既有 Workspace Host／build/release mechanism | 第二個 Plugin Host、runtime loader 或獨立 activation registry |
| Library | 同一 BFF／DB 的 normalized Postgres Repository、transaction-aware Workspace Revision port | JSONB aggregate writer、第二份 Library DB／Repository service |
| FE/BFF release | Pantheon Nonprod Deploy、exact FE/BFF admission、既有 lease/release controller | 第二個 deploy orchestrator、手動切換旁路 |

每一個新 task／PR 必須在描述中列出：
- 現有 owner／入口及被呼叫的既有實作。
- 新增或修改的唯一責任。
- consumer migration 與舊路徑刪除證據。
- 不新增 persistent writer、recurring job、table、service、queue 的聲明；若確實需要，須先提出可量測理由與核准。
- 依賴的 Task-ID／PR、exact base SHA、測試及 hosted acceptance。

## 6. 下一階段優先順序

### P0 — 以精確 pair 推進已合併工作，不重開部署架構

1. 以最新綠色 Branch CI 的 backend／frontend pair 執行既有 publish cut 與 Root release。
2. 部署後核對 `deployment.json`、`/bff/version`、artifact/image digest、profile、服務健康及 exact pair admission。
3. 對照 merged-after-Root-116 的工作逐項確認是否進入候選 payload；尤其 #8828、#8820、#8819、#8814、#8821、#8831 及 execute-plans #1229。不得假設因已 merge 就自動包含於 Root 116。
4. 若 release 為 deployed-not-accepted，按既有 acceptance stage 開 incident／接回原 task；不要以重複部署或更換驗收版本規避。

### P0 — Persona/OpenClaw 正式執行閉環

1. 完成 #8743 review／merge／部署與 AC7 hosted readback。
2. 在 hosted 真實 session 驗證 native tool_call、toolCallId correlation、args/schema、授權拒絕、timeout/replay。
3. 驗證 subagent spawn/end／child announce 的 parent-child correlation，並證明重播不重複寫入。
4. 驗證 Memory writeback binding owner、tenant、pool、persona 與 receipt；讀回真實 Memory，不以 bridge unit test 代替。

### P1 — Agora v2.3 剩餘功能旅程

1. 新版 Widget/Chart format 的完整 create → validate → save → publish → install → reopen → update/rollback journey。
2. 一個真正 reviewed Plugin 從 build digest → review → Registry admission → Host data/event → status lease → activation → revoke 的完整旅程。
3. Library install quota、replay metadata、exact pin、search performance、backup/restore 的 positive／negative evidence。
4. Factor 真實 source owner、grant/revocation、historical cutoff、cache revocation、HTTP cancellation 的正式驗收。
5. 所有必要 journey 必須實際執行；缺資料／環境時明確標 `blocked` 或 `skipped`，不能把 skip 當 pass。

### P1 — Trading Pulse／Paper／Member Book

1. #8828 在最新精確 hosted pair 上重跑原三個 browser contexts 的 read-only QA。
2. PnL、scope、currency、subtotal、ranking、freshness 與 source consistency 全部使用獨立授權 ledger evidence。
3. 在有有效 pool member 與正式 marks 的窗口重跑 Member Book admission。
4. 在有實際 decisions 的窗口重跑 quantity-adjustment journey。
5. 原有 probe 若因資料前置條件 skipped，保留 skip 原因並安排下一個有效窗口，不建立替代性「永遠 pass」探針。

### P2 — 週期性治理與容量

1. Search index #8814 部署後驗證 active market rows 退場、backlog、freshness 與查詢延遲。
2. 持續檢查 storage manifest、persistent writer、container health、disk headroom。
3. OSS compatibility 只依既有 OSS-A 與 CI compatibility evidence；不另建排程。
4. 跨 family review、canonical review proof 與 release evidence 依現有 branch protection／review gate 執行。

## 7. 每個功能的最低驗收證據格式

每一個 owner task 在關閉前至少提供：

1. **Identity**：Pantheon SHA、execute-plans SHA、release/root run、served FE/BFF pair、artifact/image digest、profile。
2. **Implementation**：修改的唯一 owner、正式入口與 consumer，不只列 helper／fixture。
3. **Positive path**：真實授權資料與實際使用結果。
4. **Negative path**：未授權、錯誤版本、撤權、timeout、owner outage、重播等適用負控制。
5. **Persistence／replay**：若有狀態，證明 transaction、idempotency、receipt、重開／重播一致。
6. **Operations**：runtime budget、resource bound、logs/health、rollback／revoke。
7. **Tests**：命令、唯一 case 數、pass/fail/error/skip，列出原始 log／artifact；不可將 fixture pass 說成 hosted proof。
8. **Hosted readback**：由 acceptance gate 對同一 exact pair 執行，列出通過、失敗、跳過及原因。
9. **Cleanup**：舊 writer／route／adapter／test／config／dependency 的移除或保留理由。
10. **Review**：task owner、獨立 reviewer、canonical review proof、PR merge SHA。

狀態只能按證據升級：`open → merged → deployed → accepted`；`runtime enabled` 另記，不可從 merged 推論。

## 8. 報告與派工規則

- 本文件是跨系統狀態快照與排序依據，不取代各 domain SA／SD、TaskStore、Problem Register 或 task-owned evidence。
- Problem Register 繼續作為 root-cause class 與 hosted remediation 狀態的唯一活文件；細節寫在原 task，不把所有問題複製成第二張清單。
- 若已存在同根因 work package，將 residual attach 到原 task；只有既有 owner chain 確認沒有涵蓋時才開新 task。
- PR 標題含「tests & proof」或「evidence」不等於產品程式已變更；文件更新不等於 hosted acceptance。
- 每次新進度複核先讀最新兩個 `dev` HEAD、開放／近期合併 PR、Branch CI、Root release、served manifest、BFF version 與 Problem Register，再更新此文件的 snapshot；保留舊快照，不覆寫歷史測試結果。
- 不以新增微服務、抽象框架或重複的治理層解決整合問題。先修現有 owner 的 contract、consumer wiring、release pair 與 acceptance。

## 9. 主要既有文件入口

- [Agora Dynamic Visualization design index](./agora_visualization_pantheon_analytics_oss_audit_2026-12-07/00_INDEX.md)
- [Persona Tool Autonomy README](./pantheon_persona_tool_autonomy_2026-12-01/README.md)
- [Persona Tool Autonomy index](./pantheon_persona_tool_autonomy_2026-12-01/00_INDEX.md)
- [Problem Register](../operations/problem-register.md)
- [Remediation Plan](../operations/remediation-plan-20261117.md)
- [Dev／Staging／Prod management plan](../deployment/vm-dev-staging-prod-management-plan.md)
- [execute-plans dev hosting](../frontend/execute-plans-dev-hosting.md)

---

**本文件的核心判斷：** 目前已從「底層大量缺失、部署 pair 不穩」進展到「多項底層能力已合併、Root 116 已 accepted，但最新 dev 與 hosted 仍有版本差距，且部分跨系統 journey 未完成」。接下來的工作是以既有 owner 與 release pipeline 收斂真實端到端驗收，不是再造一套架構。
\n\n### Snapshot refresh note — 2026-12-12 13:40Z\n\n本文件原始草稿以 Pantheon `19cddf0a` 為基準；在建立 PR 期間，`dev` 又前進 43 commits 至 `23ae18a`。因此已將基準更新為最新 `dev` HEAD，並重新讀取 #8743：它已 merged（11:45Z），但晚於 Root 116，不能宣稱已部署。Frontend `dev` 在此次刷新時仍為 `53a0df64`。Root 116 hosted pair 仍是 `76d5e430c` + `453e04844`。本文件所有 merged-after-Root-116 的工作仍需由下一個精確 pair 重新驗收。\n