# Pantheon 全專案重新查核：實際進度、接線缺口與交付順序

- 日期：2026-12-14；人類閱讀時間均為 Asia/Taipei，證據 JSON 保留 UTC。
- 範圍：`ajoe734/pantheon`、`ajoe734/execute-plans`；依既有 Persona／策略生命週期藍圖，查核自主研究、委派、資料、Paper、Memory、Agora、前端、部署及維運。
- 定位：L2 稽核快照與執行建議；不建立第二份 TaskStore，不宣稱已派工，不變更既有產品契約。
- 詳細程式基準：BE `3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35`（12/14 16:40 的 #8915）；FE `ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`（#1237）。
- Hosted 直接讀取：12/14 16:44:09–16:44:10；Plugin manifest 另於 16:45:44 讀取。更晚的業務狀態不可由本快照推定。
- 方法：重新讀兩個 repository 的主要產品呼叫鏈、merge ancestry、PR、workflow logs、原始 ZIP／JSON，直接 GET 版本／健康／manifest，並執行本機選定前端測試及跨 repo 合約檢查。未觸發 hosted 寫入、自然 cycle、部署或券商交易。
- 結構化證據：[2026-12-14-evidence.json](../deployment/evidence/PANTHEON-PROGRESS-AUDIT-20261213/2026-12-14-evidence.json)。歷史報告：[12/13](PANTHEON_SYSTEM_WIDE_PROGRESS_AND_PLAN_2026-12-13.md)。

## 1. 結論及前次報告更正

**目前是已有實際運作與分段驗收的開發系統，核心自主研究／工具學習及 Agora Plugin 交付鏈仍未完成。工程有實質進展，但不能說只剩測試，也不能用 18/20 release checks 換算整體完成率。**

最影響產品目標的缺口是：工具經驗的生產啟動接線缺失；預設 Agora 來源宣告沒有接入來源 controller；研究需求到合格候選、補池的自然正向證據未收斂；正式 Plugin 的資料／事件／artifact graph／版本判定尚未一致。一般 Memory、帳本發布、風險輸入及 Management 頁面則已有應被承認的實際成果。

前一份報告有兩種問題，必須分開更正：

| 前次表述或不足 | 本次重新核對後的結論 |
|---|---|
| #8824 open、#8884／#8876 尚未部署、基本面父卡尚未接線 | 這些在原快照之後已有交付；目前均已包含在 served BE。#8902 已把基本面接進 `market_from_dataset()`。不能繼續照抄舊狀態。 |
| Persona Day 紅燈未追到原因 | 12/13 週日及 12/14 早晨的手動驗收都判到週日，但真實 cron 是週一到週五；`cycle_day()` 沒跳過週末。不能把這個紅燈當新的 Persona 執行故障。 |
| P3 程式存在，主要等待跨日驗收 | 不夠準確。正式 `CycleOwners(...)` 沒注入 `tool_experience_writer`，日循環寫工具經驗直接 no-op。另有測量／生命週期 API，但未找到自然生產者完整接線。 |
| Memory 歷史 conflict 仍待修復 | #8907 已發布一組歷史 postmortem 歸屬修復及兩次自然 retry 的收據。這一組不能繼續列為待修；一般 Memory 的隔離讀回驗收與 P3 工具經驗仍是不同工作。 |
| 整體 state probes 只列待觀察，沒有追逐項結果 | 12/14 08:44 的獨立 state artifact 有 8 passed／3 failed／6 skipped；這與 16:34 release 的 18 passed／2 skipped 是兩套不同範圍、不同時點的證據。 |
| Agora 缺 exact identity 輸入，或只缺完整驗收 | #8891／#8901 已補 runner pins 與 graph 檢查；目前被擋是實際 Registry／graph 不一致。正式 Plugin 仍只有 1.0.0／1.1.0，1.2.0 未承認、未載入。 |
| 把 Agora 稱為 13 個相同的 user journeys | 正式規劃是 **13 個驗收領域**，其中 Library 另有 **10 個使用旅程**。兩者不可混算。 |
| 從 AgoraSeedBridge 類別存在推定種子來源已接通 | Trainer 有正式 caller；Agora 的 helper、connector 與蒸餾能力存在，但預設 platform_sources 沒被 controller 納入，不能只列為缺驗收樣本。 |

上述不是以「沒有新證據」推論「完全沒做」。下文逐項區分已完成子範圍、未接線、資料不足、等待自然樣本，以及驗收工具自己的問題。

## 2. 本次固定版本與實際部署

| 層次 | 確認結果 |
|---|---|
| Pantheon dev | [`3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35`](https://github.com/ajoe734/pantheon/commit/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35) |
| execute-plans dev／served FE | [`ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b`](https://github.com/ajoe734/execute-plans/commit/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b) |
| Served BE | [`c4a24512fde57b9518bb05be71162309e9db6987`](https://github.com/ajoe734/pantheon/commit/c4a24512fde57b9518bb05be71162309e9db6987)；公開 deployment／version／health 一致 |
| Release | [49233176179](https://github.com/ajoe734/pantheon/actions/runs/49233176179)；配對 acceptedAt 16:19:10，release verdict 16:34:48 |
| 公開健康 | 16:44:10：ready=true；lifecycle projector 使用 Postgres、backlog=0、quarantine=0；三池 paper risk renewal 都 renewed、degraded=false |
| 尚未包含在該 served BE | #8914／#8915，兩筆較晚合併的 retirement／pause-history 驗收修正；不能直接算已部署或已驗收 |
| Registry／profile | `widget_registry.v4`；`operator-live` 是前端業務寫入 profile，不是實盤券商啟用證據 |

來源：[FE deployment](https://app.dev.mvl-cap.tw/deployment.json)、[BFF version](https://api.dev.mvl-cap.tw/bff/version)、[BFF health](https://api.dev.mvl-cap.tw/bff/healthz)、[固定 release artifact](https://github.com/ajoe734/pantheon/actions/runs/49233176179/artifacts/16730078413)。公開網址會改變，固定時間的判斷以 artifact 與本報告證據摘要保存。

本次沒有重新 SSH 盤點整台主機。因此不能把 Problem Register 中 12/13 的「59 containers／17 GB free」當成今天的數字，也不能以 BFF ready 推論所有主機容量條件通過。

### 2.1 Release 通過的範圍

已實際下載 [acceptance artifact 16731096799](https://github.com/ajoe734/pantheon/actions/runs/49233176179/artifacts/16731096799)：20 checks 中 **18 passed、2 skipped、0 failed**。

- 113 條 Management routes 通過；`failedRoutes=[]`、`crawlFailures=[]`、`nonGetRequests=[]`，整體仍標 `warn`。沒有證據可以把 warn 編成具體失敗頁面。
- Trading Pulse 的 zh-TW 1440／zh-TW 390／en-US 1440 三種 hosted context 通過；三人格／三 runtime，包含獨立 Registry／ledger／strategy witness、診斷展開、鍵盤詳情往返與歷史拒單往返。完成時間 16:21:27。
- `persona-member-book-admission` 跳過：books_checked=0，沒有符合條件的新 member book。
- `trade-journey-quantity-adjustment` 跳過：checked=[]。
- `persona-research-authority-readback` 雖 passed，但 `approved_path=not_exercised`；只證明該次拒絕測試，不證明合格研究成功登錄。
- verdict 列出的 17 個 state probes 只有待累積理由；不能視為這次 release 又跑過 17 項業務驗收。

### 2.2 獨立 state 驗收的範圍

[Persona Day run 49186538030](https://github.com/ajoe734/pantheon/actions/runs/49186538030) 的 [state artifact 16706452296](https://github.com/ajoe734/pantheon/actions/runs/49186538030/artifacts/16706452296) 產生於 **08:44:04**；served BE 是 `36c0597d...`，不是下午的 `c4a24512...`。原始 JSON 為 **8 passed／3 failed／6 skipped**，即使上傳 state 報告的 job 為 success，也不能改寫其 verdict。

| 狀態 | 項目／含義 |
|---|---|
| Passed 8 | CaseFile 問題相關證據、daily bars volume、ledger published positions、parked decision superseded、paper risk facts、tool gap intake、MCP registration、tool profile revision |
| Failed 3 | research demand 的非測試引用為 0；最新 template search 記錄在 memory guard 下未嘗試模板；衡岳補池鏈記錄 act timeout |
| Skipped 6 | Agora 完整 program evidence 尚缺；兩次會議跟進尚缺觀察；企業行為數量缺樣本；paper risk journey 尚缺條件；member official-open 無符合 books；risk-profile change 未指定隔離 Persona |

失敗記錄主要追到先前自然資料；不能將其寫成「下午的新修正又失敗」。相反地，在取得新成功樣本之前，也不能只靠新 PR merge 宣稱業務問題解除。#8893 已修掉前一輪四項 `services` import 缺件；不應再把那些舊 import 錯誤列為當前產品故障。

## 3. 各產品主線的進度

| 主線 | 已有、且本次核實的成果 | 現階段判斷 |
|---|---|---|
| Management／Trading Pulse | 真實 BFF／帳本讀取；113-route 及三種 Pulse hosted 檢查通過 | 指定讀取與瀏覽流程 accepted；不等於全站寫入旅程完成 |
| Persona／OpenClaw | 能力快照、原生工具／child 關聯、使用計數、需求／profile／registration 路徑存在；限定 P0-B 有歷史正向驗收 | 部分能力 accepted，三人格近期完整自然循環需按正確交易日重新核對 |
| Research／策略補池 | seed bridges、模板／研究流程、記憶體治理及基本面接線已存在並有新部署 | 合格候選供應與補池未穩定；不能以「有效拒絕差策略」本身判錯 |
| 一般 Memory | 正式寫回橋接、歷史歸屬修復已有收據；隔離讀回 verifier 新增 | 一組修復 accepted；完整 AC1 讀回與跨日學習不能一併宣稱完成 |
| 工具學習 P3 | measurements／experience／lifecycle owner API 與測試存在 | 生產自動接線仍缺，是實作缺口 |
| Paper／Capital | 帳本發布、現金／成交數／幣別／風險資料有 hosted 正向證據 | 多個子範圍 accepted；唯一帳本遷移及自然更換／企業行為仍未全部完成 |
| Agora Data／Factor | dated source、HTTP cancellation、current grants、Widget 2.2／Chart 2.1、PG Library 已接入 | 已部署；資料範圍、版本與資源成本仍有殘留 |
| Plugin／Library | Host、候選產物、Library lifecycle UI、graph 驗證器存在 | 正式版本、欄位、事件與 digest 不一致；整體 program 未 accepted |
| 維運／擴張 | bounded refresh、storage manifest、retention index 改善已存在 | 仍需真實 24h 容量證據；不能由 synthetic 測量宣稱可跑 30 人格 |
| 券商實盤 | 歷史 IBKR 連線／手動 order-cancel、Shioaji sandbox 測試存在 | 本次只證實目前 Paper 主線；未證明當前自主實盤已上線 |

## 4. Persona 與工具學習：本次最重要的新實作發現

### 4.1 正式日循環沒有接上工具經驗寫入器

完整呼叫鏈是：

1. [`services/control-plane/persona/main.py`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/control-plane/persona/main.py) 的 startup 建立 `CycleOwners(..., env=env_view)`，沒有傳 `tool_experience_writer`。
2. [`persona_cycle_controller.py`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/persona/persona_cycle_controller.py) 的建構參數預設 `tool_experience_writer=None`。
3. `write_tool_experiences()` 遇到非 callable 的 writer，直接 `return None`。
4. 測試則手動注入 writer，並先建立 measurements，因而能測出理想的 Day N／Day N+1 行為；它沒有證明 production startup 已提供同樣接線。

這兩個檔案在 served `c4a24512...` 與 dev `3f3aba83...` 的 blob SHA 完全相同。本結論不是只看未部署分支，也不是因為沒有自然樣本而猜測。

P3-A `record_receipts()` 與 P3-C `submit_recommendation()`／`execute_governance_decision()` 在 repository 中找到的是各自 HTTP handler 呼叫；未找到正常 cycle／broker 的完整生產觸發鏈。準確交付應是「owner API 核心已建立，自治產生／傳遞／執行尚未完整接上」，不是「全部沒寫」或「只差驗收」。

原工作鏈為 `PERSONA-TOOL-P3-A/B/C-20261201`；接回 Gateway／Research／Persona／Governance 既有 owner，補真實 receipts → measurement → experience → recall → recommendation → owner execution 的呼叫者與錯誤結果。不可再增一套 Memory store 或工具評分服務。

### 4.2 週日日循環的紅燈來自日期選擇

[`acceptance/persona_day.py::cycle_day`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/acceptance/persona_day.py) 只在 UTC today／yesterday 間切換，未考慮 weekday cron。真實 Persona cron 為 `0 10 * * 1-5`。本次實際執行原函式，證明 12/13 晚間及 12/14 早晨兩個手動 run 都選到週日。

[49120881650](https://github.com/ajoe734/pantheon/actions/runs/49120881650) 的三人格首因是 `no_cron_run_consumed_for_2026-12-13`，並非當天新的 prompt／tool 執行錯。驗收應使用 owner 排程／交易日定義判定最近應執行窗口；不能為了消除紅燈去額外觸發交易或把所有 cycle_not_run 一律跳過。

本次查核時下一個既有自然窗口為 **12/14 18:00 台北**；判讀應等待既有 settling window，再核對實際 cycle、工具／child receipts、決策、結果與回寫。這是觀察時間，不是承諾該輪必然成功。

### 4.3 MCP 已存在，廣泛 OSS 自主研究仍未全部啟用

[`Research Worker Gateway MCP facade`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/research-worker-gateway/mcp_facade.py) 確實存在，該 facade 的可啟用 worker 枚舉目前限 `statsmodels`；Qlib、vectorbt、QuantLib、FinRL、RLlib、Ray Tune 等在這條 facade 上列為 deferred。其他獨立 owner／工具路徑是否可用，須分別核驗，不能從此推論所有研究引擎都不可用。

同樣，repository 有 adapter、Compose dormant-smoke 有 stub、或者 MCP registration probe 通過 market-data／research-authority，都不能證明所有 OSS worker 已供普通 Persona 使用。現有 P0-B 限定 two-tenant 正向驗收應保留，但不能擴張為完整 P0–P3 已交付。原始藍圖的 Qlib／FinRL／RLlib／調參／策略學習層仍需逐項確認 activation、真實 backend 與回件。

## 5. Research、資料與策略補池

Trainer 的 [commit consumer](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/control-plane/bff/training/service.py) 確實會呼叫 `TrainerSeedBridge.ingest_event()`，產生需要 review 的 seed；本次未取得這一來源到研究候選的新 hosted 全鏈樣本。

Agora 則有兩層不同的接線狀態：

- `AgoraSeedBridge` 支援 published memo／verdict／proposal 等轉 draft seed，但全 repo production caller 搜尋只見 helper 定義／export，未找到發布事件直接消費它的呼叫者。
- 另一條 `AgoraOwnerAdapter` 已註冊，可經 internal platform-source 讀取，通用 pipeline／distillation／SeedMaterializationService 也已有處理能力；不能說整套 Agora ingestion 都不存在。然而 [default_desired_state.json](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/source_ingestion/default_desired_state.json) 把 Agora baseline 放在 `platform_sources`，而 [controller_worker.py](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/source_ingestion/controller_worker.py) 的 loader 只取 `personas/data/items`；專用 platform-source loader 也未找到 production caller。兩檔在下午 served BE 與本次 dev 相同。

因此可確定的是**預設 Agora baseline 未接入 controller**；其他配置是否另行注入同一需求、是否已有實際 hosted seed receipt，本次未證實。原 `DATASTRAT-IDS-005`／來源 owner 應沿既有 connector 與 helper 補呼叫／設定接線及 lineage，不重做種子平台。

[#8824](https://github.com/ajoe734/pantheon/pull/8824) 已合併、部署，舊「open」標記失效。基本面 reader [#8889](https://github.com/ajoe734/pantheon/pull/8889)、evaluator [#8899](https://github.com/ajoe734/pantheon/pull/8899) 與父卡 [#8902](https://github.com/ajoe734/pantheon/pull/8902) 也都已部署；[`market_from_dataset()`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/research/template_demand_search.py) 現在確實附加月營收及季財報資料並以 coverage 不足回 needs_data。

但下列責任仍在：

- 新部署後的自然研究需要真正嘗試模板；早晨 artifact 仍追到 12/11 的 memory guard／零嘗試舊結果，不能據此評斷 #8902 的新執行結果。
- 已找到 CaseFile 依問題取回相關引文的 3 組通過證據；research demand 的非測試引文仍為 0，兩條來源鏈不能合併成一個「搜尋都好了」。
- 基本面父卡仍缺 exact served pair 的 coverage hold／補資料後 served 正向收據。後來修訂的供應商財報值不是首次公告值；有 available_time 不代表已完整解決歷史時點可得性。
- 作者隔離測量的 60×480 基本面 evaluation 約 218.49 秒，價量約 5.38 秒；記憶體增量約 7.504 MiB，但 CPU 成本仍需處理。這是作者測量，不是本次 hosted benchmark。
- `alpha_templates/evaluator.py::_resolve_fast_zero_lag_env` 仍有未核對 daily-price dataset membership 的 bare-field fallback；`candidate_pool.py::_dated_input_features` 仍只過濾 alias、保留複製的 raw keys。兩項已在父卡 evidence 列明；不是把 #8899 已修的 `factor_rule._lookup_raw_feature` 再列成未修。
- 三人格策略池的有效候選供應未收斂。保留現金、拒絕不合格策略可能是正確行為；不能為了讓補池 probe 變綠就降低研究門檻。

### 5.1 今日 market refresh 的真實結果

已讀 [49228846653／artifact 16726845559](https://github.com/ajoe734/pantheon/actions/runs/49228846653/artifacts/16726845559) 原始資料；主要窗口為 **15:03–15:18**：

| 資料／維運項 | 原始結果與限制 |
|---|---|
| 台股 daily | completed／refreshed，但 log freshness=stale；不能據 success 推論所有今日資料都新鮮 |
| FinMind broker | 12/11 交易日 1,624／1,960 檔，缺 336（17.14%），collecting／partial／window_exhausted；當時 overdue=false，截止 12/14 17:45 |
| 1m | skipped，當時尚未到 15:50 來源發布時間 |
| 月營收／財報／估值 | noop already_fresh，session_date=12/11 |
| TWSE／TPEx 產業分類 | session_date=12/14，already_fresh；舊「等待週一資料」應更新 |
| 受限來源工作記憶體 | peak 4,545,949,696 bytes／limit 6,442,450,944，OOM=false；不代表整台 VM 容量已驗收 |

後一輪 [49237167731](https://github.com/ajoe734/pantheon/actions/runs/49237167731) 在 **15:45:01** 取得共享環境租約時 exit75，因當時部署持有租約至 15:49:58；所有實際資料 refresh 步驟都 skipped。這是該輪未執行，不是 connector 執行失敗。應核對既有下一輪續跑與截止狀態，不重建平行排程。

## 6. 一般 Memory 與工具學習必須分開驗收

[#8894](https://github.com/ajoe734/pantheon/pull/8894) 修一般 Memory writeback；[#8905](https://github.com/ajoe734/pantheon/pull/8905) 新增隔離讀回 validator，本身明寫沒有 hosted verification。

[#8907](https://github.com/ajoe734/pantheon/pull/8907) 發布的真實收據則記錄 **09:21 修正一組歷史 postmortem 歸屬，09:24 經兩次自然 bridge retry 穩定讀回**；正確 Persona 的索引留一份，88 筆其他資料未變，原 409 conflict 消失。這是實際已完成子範圍；不能繼續說此筆歷史資料仍待修。

但完整 Memory AC1 的跨 Persona／session 隔離收證仍待原 collector；新 verifier 是驗證能力，並不自動產生那些觀察。它也不等於 §4 的工具經驗 P3 已接上。最終應分別得到「一般事件寫入／可正確取回」及「工具使用經驗確實影響下一輪選擇」的證據。

## 7. Paper 與唯一帳本：已有真成果，遷移尚未結束

12/14 08:44 state artifact 的 `paper-ledger-published-positions` 通過：四個帳戶 differences=[]，其中三個現行 Persona 帳戶為 flat，另一個 paper release 帳戶有一筆 open row。這證明有真實帳本樣本，不能說三人格都已有持倉。

該 probe 包含 ledger cash、revision、position／binding lineage、turnover、row PnL，以及 #8876 的 summary ledger_cash／fill_count／currency；`paper-risk-facts-available` 也對三人格通過，parked-superseded 對五個 retired bindings 通過。下午 release 的 carry probe 再通過三個現行帳戶，但 scope 明確是 `ledger_invariants`，不是新更換事件的完整前後證明。

仍需完成的程式及驗收：

1. [`runtime_summary.py`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/telemetry/runtime_summary.py) 的 `_recompute_book_with_corporate_actions`、startup／recovery 重算仍在；WP4.4 step 3b-2 尚未退場。#8876 是 3b-1 facts 遷移。
2. Agora interaction／performance／paper book readback 仍有 summary-level `realized_pnl` consumer，須轉到一致帳本讀法。
3. stale same-revision refusal、自然 binding 更換連續性、企業行為數量／新 margin 事件不能由目前子範圍的綠燈一併判完成。#8916 是 continuity audit 的 open PR，parent 仍持有自然驗收責任。

執行主線目前可證實的是 Paper。repository 確有歷史 IBKR 連線與一次手動 order／cancel、Shioaji sandbox 成功收據；本次沒有驗證當前自主實盤運作。現在的 runtime bootstrap 對 non-paper broker／live role 仍有 health-only 路徑，Sinopac adapter 以 simulation=True 建 SDK。不得把 `operator-live` 前端設定當作券商實盤已上線。

## 8. Agora／Plugin／Library：正式接線確實還有缺口

### 8.1 合約及資料層已前進

本次實跑原 cross-repo contract checker：**61 schemas／99 routes／94 SHA256 entries／4 Registry releases，exit 0**。前報所列 canonical consumer 不接受 WidgetSpec 2.2／ChartSpec 2.1 的特定版本支援缺口已修正；這不代表 Plugin 版本／artifact／runtime 整條接線已完成。#8848 HTTP cancellation、#8861 dated source/current grants、#8850 consumers、#8874 Library quota/replay、#8884 PG search/restore 都已包含在 served BE。

Data／Factor 仍有支援範圍限制：當前 dated 路徑以台灣 daily OHLCV 為主，其他頻率／issuer 需各自契約；superseded correction 值未完整保留。HTTP disconnect 修好，不代表每種 direct executor caller 的取消路徑都已完成。

### 8.2 正式 Plugin 與新版資料格式不一致

公開 [`plugin-manifest.json`](https://app.dev.mvl-cap.tw/plugin-manifest.json) 16:45:44 仍只有 1.0.0／1.1.0，與 [loader](https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/loaderMap.generated.ts) 一致。兩個舊模組讀 `row.stage`、發 `{type,payload}`；canonical resolver 已提供 `status/count`，PluginRuntime 接 `{kind,params}`。

既有 [ChartSpecRenderer.plugin.test.tsx](https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/widgets/ChartSpecRenderer.plugin.test.tsx) 明確斷言舊版在新版 rows 下可以顯示 ready 卻沒有按鈕。因此「測試綠」沒有證明新 Plugin 可正常畫圖互動。

[1.2.0 candidate](https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/plugins/candidates/candidateFunnelBars.1.2.0.ts) 已修正資料與事件格式，真實 emitted-module 測試也通過；但它未被正式 catalog／loader 承認。需要完成 WP7 D1 的 exact graph、WP2 新不可變 Registry、正式 loader／Library pin／runtime status，而不是再寫一個 Plugin Host。

### 8.3 Registry／graph／安裝狀態仍有分歧

- [#8891](https://github.com/ajoe734/pantheon/pull/8891) 已補 offline pins；[#8901](https://github.com/ajoe734/pantheon/pull/8901) 已在登入前驗 selected graph。v4 fixture 使用 source digest `f474...`，實際 emitted graph 是 `b843...`，離線重放被正確擋下。這個拒絕結果來自 PR 保存的離線重放與本次源碼核對，並非本次 hosted 登入／寫入測試；正式 manifest 仍只有舊版本則是本次獨立 GET 證據。不能放寬驗證或覆寫歷史 v4 bytes 來假裝完成。
- [`widget_registry.py`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/control-plane/bff/agora/widget_registry.py) 接受 `approved_versions`，但 [`widget_runtime_status.py`](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/services/control-plane/bff/agora/widget_runtime_status.py) 仍只比對頂層 1.1.0 descriptor。合法的歷史 1.0.0 install 可能被 runtime 判 `REGISTRY_MISMATCH`。
- Library `_reindex_asset()` 仍重寫 private 及所有 published／deprecated release 搜尋列；#8884 evidence 記錄 20 rows/op，超過宣告 8 rows／16 KiB 的預算。搜尋讀取優化已做，寫入預算尚未對齊。
- graph 排序的 FE localeCompare 與 BE codepoint 規則仍需由同一 graph owner 收斂。

原 parent `AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208` 應完成 **13 個驗收領域與 Library 10 個旅程**，包括真實升級、回滾、重開、撤權、lease expiration、資源預算。不能以 113-route GET crawl、離線 fixture 或匿名部署 shell probe 代替。商業付款／抽成仍不在本輪既定範圍。

## 9. 前端與維運的新核實結果

### 9.1 本次真正執行的前端測試

固定 FE `ec0eef45...`，選定 19 個既有測試檔，**371 passed／0 failed／0 skipped**，涵蓋 Cockpit／Pulse／Portfolio、Persona Lab／Memory、Agora 三個 surface、Library、Registry／resolver／Plugin。

標準測試指令先因通用 globalSetup 下載 Chromium 遇 CDN 403 而在 0 tests 停止；之後以外部暫時 jsdom 配置省略 browser provisioning，保留原始 app、tests、expected results 與 setup 執行這 19 檔。此結果是 component／Node 測試，不是完整 CI 或本次新跑的 hosted browser E2E。未改應用程式碼或測試期待值。

本次另核出小而確定的呈現錯誤：[StrategyPerformancePage `healthClass()`](https://github.com/ajoe734/execute-plans/blob/ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b/src/agora/pages/strategy-performance/StrategyPerformancePage.tsx) 先做 `includes('available')`／`includes('healthy')`，會把 `unavailable`／`unhealthy` 塗成綠色。原函式本機計算可重現；狀態文字仍可顯示 unavailable，未發現這段會改帳本數值。應由既有 performance UI owner 修正。

### 9.2 維運工作有進展，但尚不能推算擴張能力

[#8913](https://github.com/ajoe734/pantheon/pull/8913) 的 retention compact index 已部署；作者在同一 56,100-row PG fixture 測得 37,412,864 → 21,643,264 bytes，低於 24,000,000 目標。仍缺實際 hosted relation／index 大小、連續 24h 無 timeout 及 eligible backlog 清空證據。public health 的 lifecycle backlog=0 是另一個指標。

[#8898](https://github.com/ajoe734/pantheon/pull/8898)／[#8900](https://github.com/ajoe734/pantheon/pull/8900) 是開發 dispatcher／plan 改善；[#8886](https://github.com/ajoe734/pantheon/pull/8886) 的 P1 recovery cost 仍 open，其 P2 scope 已撤回。開發 worker 能派工不代表產品 Persona 已能學習或已能承載 30 人格。

目前 [Problem Register](https://github.com/ajoe734/pantheon/blob/3f3aba83ce086e6c7be4bb41eee5bc9cb9d73c35/docs/operations/problem-register.md) 的部分交付狀態落後最新 PR／served evidence。保留其問題分類與 owner 索引，但更新狀態必須回到真實版本／收據；open PR 清單也混有大量 auto-promote，不能當作未完成功能數。

## 10. 下一輪執行順序與驗收出口

以下是接回既有工作鏈的建議，不表示本文件已改 live TaskStore 或完成派工。對獨立範圍應平行處理；不新增全系統串行 barrier。

| 優先 | 既有責任鏈 | 具體剩餘交付 | 可關閉的證據 |
|---|---|---|---|
| P0 | Persona Day／原 daily acceptance owner | 修正最近應執行排程日與原始 verdict 彙整；保留真正錯誤 | 週末／週一早晨不誤判；應執行但未執行仍失敗；新自然窗口可按三人格追跡 |
| P0 | `PERSONA-TOOL-P3-A/B/C-20261201` | 補 production receipt producer、writer 注入與 lifecycle 觸發接線 | 從真 startup 出發，真實工具結果進 measurement／Memory，下一次可回憶並引用；成本／品質及建議都有 owner 收據 |
| P0 | `GATE-MARKET-FUNDAMENTALS-WIRING-20261212`、原 discovery／pool refill owner | 用新部署重驗資料 coverage／模板實際嘗試，處理引用與 act timeout、版本及效能殘留 | 可分別證明「完成研究但不合格」及「合格候選登錄／入池／發布」；不藉放寬門檻製造成功 |
| P0 | `AGORA-VIZ-WP7-V23-D1-WIRING-20261208`、WP2 Registry、WP8 Library | 一致 graph／ABI／approved versions，正式啟用既有 1.2.0 candidate | 安裝→實際資料畫圖→互動→重開→升級／回滾→撤權，精確配對上的正式驗收 |
| P1 | RC4 WP4.4／`PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213` | 完成殘留 consumer 與 3b-2 刪重算，補 natural continuity | 已過帳本不變；新 binding、公司行動／margin 等各自具有效樣本，且移除第二計算後可重放 |
| P1 | `MEMORY-WRITEBACK-WIRING-20261112` | 補 AC1 collector 的隔離讀回，不重做已修歷史 pair | 正確 Persona／session 可讀、錯誤範圍被拒、receipt 與自然來源一致 |
| P1 | `DATASTRAT-IDS-005`／來源及 Agora owner | 把 platform_sources 正式納入既有 controller，確認 published-artifact 的 seed consumer | 真實 Agora 成果→來源→draft seed→研究 lineage 可追；未發表聊天不直接變可交易策略 |
| P1 | 市場 refresh／RC3 retention／原部署 owner | 確認互斥後續跑、資料截止、真實 24h 儲存與 timeout | 各來源 freshness／coverage 可解釋，實際寫入速率、大小、cap、清理及 backlog 有量測 |
| P2 | 原 performance FE／交付文件 owner | 修 health 色碼、處置舊 host workflow、同步進度索引 | unavailable 顯示正確；文件與正式 workflow 對應實際 served 身分 |

### 10.1 建議的三個里程碑

**第一個：三人格目前可驗證的日常運作。** 每個人格在正確窗口有觀察、可解釋工具選擇／不使用、必要 child 回件、決策與結果追跡；Paper 可對帳，Memory 可追溯。允許研究後保留現金或拒絕策略，但不能以零嘗試／timeout 充當完成。

**第二個：自主研究與跨日工具學習。** 真 seed／research demand 能到實驗與候選判定；真實 measurements 可形成經驗，下一輪回憶會改變可解釋的選擇；效果變差可依既有 owner 撤回。一般聊天記憶存在不等於這個里程碑。

**第三個：Agora 全旅程與容量擴張，依實際依賴平行推進。** Agora owner 完成 13 個驗收領域與 Library 10 個旅程。Persona 容量以三人格日常運作穩定、真實 CPU／RSS／排隊／儲存與成本預算為條件，逐步量測 5／10／30 人格；只有依賴尚未完成 Plugin／Library 能力的情境，才等待該項交付。這是建議實驗順序，非已承諾的容量或工期。

## 11. 文件與查核界線

- #8847 已關閉、未 merge，由 #8890 取代；不能回答成 #8847 已合併。
- 本輪沿既有 #8890 更新文件，不另起重複盤點 PR。正式 merge 以 GitHub 狀態為準；文件 PR 不代表產品功能交付。
- 本輪沒有取得開發 Supervisor 的 live TaskStore 與即時派工 worker receipts；表中的 owner 是既有 repository 工作鏈，不宣稱目前是哪個模型正在執行。
- 本輪沒有重新跑完整 BE pytest、所有瀏覽器 E2E、券商或 hosted 寫入。作者記錄的測試／量測均明確標示，沒有冒充本次執行。
- 稽核目標是把原藍圖的每條產品責任鏈對到真正呼叫者、版本與使用結果。接線缺口必須落回既有實作 owner；已通過的子範圍保留成果，不重做平台、dispatcher、資料庫或驗收服務。
