# 歸檔與重跑說明

本目錄是 2026-12-08 晚間驗證的不可變證據副本。`archive-manifest.json` 對應原相對名稱、發布路徑、SHA256 與位元組數；除檔名更名外，來源內容沒有改寫。

所有 pytest 命名的 `test_*.py`／`*_test.py` 以 **`.py.txt`** 保存，避免 Pantheon CI test inventory 自動收集故意失敗的歷史驗收案例。重跑前在工作副本恢復 `.py`；這不是修改 CI 選擇或放寬產品驗收。

## 原結果與範圍

固定來源 Pantheon `3c188663bc0b45a84a9c0f8ac6b69662e07a74ce`。四套最終 JUnit 合計 **175 個案例：167 通過、8 失敗、0 error、0 skip**。其中既有 trading_room suite 161 全過，補充案例 14 個為 6 過／8 失敗；失敗數不是獨立根因數。

本來源以 `findings.md`、`summary.json`、兩份 `verification-report*.json` 和 runner 說明重跑，沒有原始 `README.md`。這些原檔保持 byte-identical。這是固定快照，不宣告最新 dev 或 hosted 驗收。真 PostgreSQL 16.2／psycopg 3.3.9、fsync on、兩個新 loopback cluster 的啟停紀錄均保留，沒有提交 database cluster 或 binaries。

## 隔離重跑

1. 在新隔離 checkout 固定上述 SHA，另建 Python 3.12 venv，依記錄安裝 repo 所需測試依賴、pytest／pytest-timeout／psycopg；自行備妥 PostgreSQL 16.2 的 initdb／pg_ctl／postgres。
2. 將三份 `test_*.py.txt` 複製到新的執行目錄，去除末尾 `.txt`。`test_http_replay.py`、`test_realpg_isolation.py`、`test_receipt_and_entitlement.py` 須留在同一目錄供相互 import。
3. 複製兩個 runner 到工作副本，更新 ROOT、REPO、EVIDENCE、PG、DATA parent 和 PYTHON；直接跑測試時明確設定 `VERIFY3_LIBRARY_REPO`、PYTHONPATH 與僅指向拋棄式 cluster 的 TEST_DATABASE_URL。原始 fallback scratch 路徑不是可攜式設定。
4. 兩個 runner 會建立私有 loopback PostgreSQL 並在 finally 關閉；以非 root 使用者執行。所有 probe 都會寫／覆寫 observations，禁止在本歸檔目錄直接執行，也不能指向 production DB。
5. **runner process exit 0 不代表 pytest 全過**；以兩份 verification-report 的逐套 exit_code 與四份 JUnit 判讀。原快照保留期望契約失敗，沒有 xfail 或改產品程式令其轉綠。

PG durability observer 在本輪改查 normalized library_assets，因 library-v1 已退休；改動紀錄在 probe_adaptation.json。新增 fault injection 只在 receipt persistence 前拋例外，不是整個 process kill。Entitlement 正負對照驗證實際 wrapper 與 HTTP route，正式 app 未注入 provider 的判定來自來源。沒有做 hosted journey 或 64 GiB／26 萬列搜尋壓測。
