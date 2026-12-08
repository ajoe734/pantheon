# 歸檔與重跑說明

本目錄是 2026-12-08 晚間驗證的不可變證據副本。`archive-manifest.json` 對應原相對名稱、發布路徑、SHA256 與位元組數；除檔名更名外，來源內容沒有改寫。

所有 pytest 命名的 `test_*.py`／`*_test.py` 以 **`.py.txt`** 保存，避免 Pantheon CI test inventory 自動收集故意失敗的歷史驗收案例。重跑前在工作副本恢復 `.py`；這不是修改 CI 選擇或放寬產品驗收。

## 原結果與範圍

固定來源 Pantheon `3c188663bc0b45a84a9c0f8ac6b69662e07a74ce`。三套最終 JUnit 合計 **214 個案例：199 通過、15 失敗、0 error、0 skip**：既有 177 全過，ordinary HTTP 18 個為 11 過／7 失敗，current-API Factor 19 個為 11 過／8 失敗。

原 `README.md`、`summary.json`、`environment.txt`、正式命令／輸出與 source inventory 保持 byte-identical。原 README／summary 也記錄了環境準備過程；本歸檔只保留最終 product run，沒有收錄 install.log、install-bff.log 或 setup-existing-incomplete-sparse 的 log／XML。首次 sparse materialization／collector import path 的 setup failures 不列入這 214 個案例或 15 個失敗。實際上傳清單以 archive-manifest.json 為準。

## 隔離重跑

1. 按原 README.md／summary.json 的 exact commands，在新隔離 checkout 固定上述 SHA，建立獨立 Python 3.12 venv，依 environment.txt 的版本和 repo 測試依賴安裝。
2. 將 `test_http_semantics.py.txt`、`test_factor_latest.py.txt` 複製到新的 probe 目錄，去掉最後的 `.txt`，更新程式內 ROOT／OUT，並設定正確 PYTHONPATH。summary 記錄的絕對路徑要映射到自己的 repo、collector 與 venv。
3. 先備妥 docs/contracts、deploy/collector 與真 source tree。ordinary HTTP command 的 `-k 'not factor'` 是刻意排除八個舊 Factor fixtures；它們缺少新版 available_at，而本輪另以 19 個 current-API 案例驗證，不能把 deselected cases 重複加總。
4. Probe 在 import／執行時會覆寫 observations；只能在新執行與輸出目錄跑，不要在此 historical archive 直接執行。保留失敗斷言，修正版另存新的 SHA、命令與 JUnit。

ordinary data 案例使用實際 HTTP router／identity／scope／adapter 與 memory domain owners；Factor 使用注入的 provider-port synthetic fixtures。這不是正式 governed dataset／licensed calendar 或 hosted provider 的驗收。沒有做 all-widget authorized hosted journey、production provider activation 或 hosted DoS 測量。
