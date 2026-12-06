# TOOL-DEV-B｜既有 OSS 工具化、MCP 交付與原 Persona 研究驗收

版本 2.0 · 2026-12-02 · 依賴 TOOL-DEV-A、P2-C。

## 1. 交付優先順序

1. **Reuse existing tool**：已有可呼叫的 MCP/tool，只補描述、權限或 schema binding。
2. **Add thin MCP wrapper**：既有 Pantheon API/Adapter/Worker 可用，只缺 OpenClaw 可發現介面。MCP wrapper 呼叫既有 owner API，不複製計算。
3. **Extend existing adapter/worker**：現有 OSS 有能力但 Pantheon adapter 不足；原地擴充既有 owner，保持唯一實作。
4. **Extend existing OSS**：底層套件有擴充點但缺功能，先做受控原型、測試及 upstream contribution 評估。
5. **Adopt new OSS**：僅在以上路徑都無法滿足時，提交技術比較、授權、安全、維護、相容性及遷移方案；新 OSS 不得平行取代仍在使用的舊引擎。

## 2. 實作責任

- autoworker 使用既有 supervisor 指派的 task branch/worktree、CI、測試和 PR。
- MCP server/facade 優先在 Research Worker Gateway 同 owner 服務內掛載官方 MCP Python SDK；若同進程不可行才用同 owner sidecar proxy。不得建第二套 worker registry/job store。
- wrapper 只能呼叫既有 Research Worker Gateway REST、Source/Research owner APIs 或明確核准的 adapter contract。
- 不得跨 service import 其他服務私有 Python module。
- 只有通過元件自己的 activation gate 才能暴露 invocation；catalog metadata 不等於 activation。
- reviewer 必須獨立驗證實際 OpenClaw runner handshake/list/describe/call 和 owner readback。

## 3. 版本與契約

每個工具發布需固定：
- Pantheon adapter / worker version 或 commit。
- MCP SDK version、protocol/transport version。
- OpenClaw upstream pin、實際 gateway image digest、runner。
- tool input/output schema digest。
- underlying OSS package lock digest。
- activation proof、data entitlement、profile revision。
- owner API receipt、Research artifact refs。

Schema、worker、OSS version 變更須由 OSS-A 跑相容性測試。未知版本不可宣稱 compatible。

## 4. 原 Persona 驗收

原 Persona 以原研究 work ref 在一般 OODA/session 搜尋並呼叫已部署工具，讀回結果後判斷原缺口是否解決。第二個 Persona 需用自己的獨立 grant 及資料權限重跑；不能繼承原 Persona 的 session、secret、private memory 或 grant。

| ID | 操作 | 通過條件 |
|---|---|---|
| TDB-01 | MCP handshake/list/describe/call | OpenClaw 實際 runner 可發現及呼叫；tool id/schema/server identity 與 deployment manifest 相符 |
| TDB-02 | 呼叫既有 OSS adapter | owner API/worker 有真實執行收據；不是 stub、fixture、manual handoff；activation gate 已核准 |
| TDB-03 | Research artifact readback | Research owner 另一個 consumer 讀回相同 dataset/tool/code/env/result digest |
| TDB-04 | 原 Persona 重跑原始研究案例 | 明確判斷 solved / still blocked / hypothesis falsified，附 evidence refs；工具失敗也要留收據 |
| TDB-05 | 第二 Persona、撤權及版本改變 | 第二 Persona 獨立授權重跑；舊 session revoke 後拒絕；schema/version mismatch fail closed |

## 5. 研究結果不是工具成功的同義詞

工具可能正確執行，但策略假說被反證；這仍可視為工具交付成功。工具交付 DoD 是：介面正確、既有 OSS 被真實調用、owner artifact 可讀回、重跑可重現、原 Persona 能使用結果作決策。策略是否有獲利能力由後續研究、風險、Registry 與 paper pool gate 決定。

## 6. 清理與回滾

PR 必須附 reuse/refactor/replace/delete matrix、consumer 遷移證據、實際刪除的重複 wrapper/註冊/config/依賴/測試與 Legacy Removal Report。MCP wrapper 回滾只移除工具曝光或停用 profile grant；底層 OSS 與歷史 Research artifacts 保留。舊工具只有在所有 consumer 遷移且 revoke 驗證通過後才刪除。
