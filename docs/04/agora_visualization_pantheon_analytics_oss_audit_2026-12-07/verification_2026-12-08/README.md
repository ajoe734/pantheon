# Agora 驗證證據：2026-12-08 固定快照

[完整報告](../10_IMPLEMENTATION_VERIFICATION_2026-12-08.md)記錄實際觀察、正向對照與限制。本目錄保存後端與共用證據；[前端／瀏覽器證據](https://github.com/ajoe734/execute-plans/tree/task/AGORA-VIZ-AUDIT-EVIDENCE-FE-20261208/docs/verification/agora_2026-12-08)保留在 execute-plans。

## 來源與狀態

- 測試來源：Pantheon `a4a7056ff533d9b5af655055971ddd13cdb5eabd`，execute-plans `3bf4cc664485e9dd58732f770bfc4c3a6b5bf01b`。
- 623 個既有案例通過，52 個新增驗收案例為 28 通過、24 失敗；總數不是最新 dev 的測試報告。
- 發布前 13:00:54 Asia/Taipei 已讀到 Factor #8605 合併及 Library #8606 開 PR。請先讀完整報告頂端的版本註記，再判讀歷史結論。
- `aggregate_results.json` 與各子目錄 summary 是原始結果；裡面的 scratch 絕對路徑、命令與時間戳刻意保留。引用到的 setup 診斷未全部收入本目錄。**實際 GitHub 檔案清單以 `publication_manifest.json` 為準。**

## 證據配置

| 目錄／檔案 | 用途 |
|---|---|
| `library/` | 148 個既有測試、6 個 HTTP 重播案例、4 個真 PostgreSQL 併發／CAS 案例；JUnit、HTTP／SQL 觀測與 runner |
| `data/` | 160 個既有測試、26 個 HTTP 語意案例；exact commands、輸出、數值／PIT／benchmark 記錄 |
| `final_github_snapshot.json`、`final_source_delta.json` | 原 11:56 驗證輪的 GitHub／來源快照；不是發布當下最新狀態 |
| `ci_*.json`、`hosted_metadata_*.json` | 原輪 CI／部署 metadata 的只讀回應；不宣告完成 hosted 功能驗收 |
| `publication_manifest.json` | 原始與發布內容 SHA256／size；測試檔案更名對照 |

## 如何重跑與比較修正

先建立全新、可丟棄的隔離 worktree，checkout 上述完整 SHA，按原 repo 鎖定的依賴與各 summary 記錄的版本建環境。重跑修正版本時另建第二個 worktree，保留新的來源 SHA、命令、JUnit 與輸出，與原快照比較；不可覆寫本目錄的歷史證據。

本目錄的三個失敗驗收測試以 `.py.txt` 保存原 bytes：`data/test_http_semantics.py.txt`、`library/test_http_replay.py.txt`、`library/test_realpg_isolation.py.txt`。在隔離測試目錄複製並去掉最後的 `.txt`，才能交給 pytest。這是歷史缺陷重現，不是已接入目前產品 suite 的測試；檔名避免 repo test inventory 自動收集歸檔證據。

以 `data/existing_command.json`、`data/integration_command.json`、`library/verification-report.json` 和各 summary 的 exact commands 為準。原 runner／probe 含當時的絕對工作路徑，**不是可直接在任意目錄一鍵執行的工具**；在副本調整 repo、輸出、Python、PostgreSQL 與依賴路徑。原檔案維持 byte-identical，以便核對。

路徑設定須一起調整：`data/run_checks.py` 的 `ROOT/OUT/PYTHON`、`data/extra_probes.py` 與 `data/test_http_semantics.py` 的 `ROOT/OUT`，以及 `library/run_realpg_verification.py` 的 checkout、evidence、PostgreSQL binaries 與 Python 路徑。只改 runner 不足以搬移整套案例。直接執行 Library tests 時設定 `VERIFY3_LIBRARY_REPO`；`test_http_replay.py` 與 `test_realpg_isolation.py` 必須放在同一目錄，後者會 import 前者。

**只在新執行／輸出目錄跑 probe。** 所有 probe 都會寫出結果；data test 在 import 時清空 `http_observations.jsonl`，Library 觀測檔寫在 probe 同目錄。不要在已提交的歷史證據目錄直接執行。記錄原始檔 hash、移植修改與新結果，避免覆寫證據。

真 PostgreSQL 案例使用 16.2、psycopg 3.3.9，fsync 開啟、loopback listener 與拋棄式新 cluster。runner 會在 finally 區段關閉 server。若需要設定 `TEST_DATABASE_URL`，必須指向隔離測試 cluster；測試會改寫資料。需要 Python 3.12 測試環境、repo 測試依賴、pytest／pytest-timeout／psycopg，以及自行備妥的 `initdb`、`pg_ctl`、`postgres`；runner 不會下載 binaries，須以非 root 使用者執行，並先建立 cluster 父目錄。執行前先閱讀 runner 與詳細 [Library README](./library/README.md)。

**不要只看 Library runner 的 process exit code。** 它逐套記錄 pytest exit code，但尾端沒有將測試失敗透過 `sys.exit` 傳出；結果應讀 `verification-report.json` 的每套 exit code 與 JUnit。Data runner 會傳回 pytest exit code。

新增目標契約斷言在原 SHA 會失敗；預期的歷史結果為 Library 6 fail、Data 11 fail。它們未設成 xfail，也未修改產品實作來讓測試變綠。前端另有 7 fail；需要在修正版本重跑，才能宣告已排除。

## 發布驗證

本次發布只檢查檔案完整性、JSON 可讀性、文件連結、提交範圍與 repo hooks；不把這些文件檢查計入 675 個產品案例。每份歸檔證據與原證據 bytes 一致。診斷重跑、資料庫 cluster、browser binaries、node_modules 與 dist 不提交。
