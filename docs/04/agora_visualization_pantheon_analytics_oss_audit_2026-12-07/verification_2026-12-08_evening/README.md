# 2026-12-08 晚間複驗證據

主報告：[11_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-08.md](../11_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-08.md)。本目錄追加新的固定來源證據，前輪 `verification_2026-12-08/` 保持歷史快照。

## 來源與結果

- BE 測試 pin：`3c188663bc0b45a84a9c0f8ac6b69662e07a74ce`。
- FE 測試 pin：`1f228445b71639d45729e6420c54a040d8726f6b`。
- BE 後續讀到 `b864513c185a599a4561b424e6699aa509060f92`；`root/final_source_delta.json` 記錄其相對測試 pin 僅 problem register 改動，列出的產品範圍無差異。未宣稱在新 HEAD 重跑。
- 產品選取案例 **776＝741 pass／35 fail**；既有 **703 全 pass**，補充 **73＝38 pass／35 fail**。acceptance-validator **29 pass** 另外計，不是 hosted journeys。
- 沒有修改產品 source／lockfile／原測試 config、hosted TaskStore、部署或正式資料。Local Postgres 使用私有 temporary clusters 並已關閉。

## 目錄

| 位置 | 內容／權威 |
|---|---|
| [library/ARCHIVE.md](./library/ARCHIVE.md) | Library／Workspace 的真 HTTP、Postgres、retry、receipt、entitlement 證據；175 案例 |
| [data/README.md](./data/README.md)／[ARCHIVE](./data/ARCHIVE.md) | Data V2、普通 owner、Factor／PIT／cache／semantics；214 案例 |
| [root/archive-manifest.json](./root/archive-manifest.json) | 根層原始 JSON/JUnit/log bytes 的 hashes 與明確排除項 |
| [root/github_snapshot_initial.json](./root/github_snapshot_initial.json) | 本輪固定來源與相關 PR 合併身分 |
| [root/registry_publication_comparison.json](./root/registry_publication_comparison.json)／[revalidation](./root/registry_pin_revalidation.json) | 同名 v2 的 exact-byte 變更及實際 canonical validator 結果 |
| [root/proposal_and_boundary.xml](./root/proposal_and_boundary.xml) | 現有 proposal skill 14＋boundary 15＝29 pass |
| [root/acceptance_validator.xml](./root/acceptance_validator.xml) | 證據驗證器的 29 個單元案例，與 program acceptance 分開 |
| [root/program_acceptance_probe_command.json](./root/program_acceptance_probe_command.json) | 實際 executable probe command、exit 77、pending、accepted=no |
| [root/hosted_readback_initial.json](./root/hosted_readback_initial.json)／[final](./root/hosted_ci_final.json) | 有各自採樣時間的公開 GET 身分／CSP；未寫入 hosted |
| [root/ci_and_deployment_snapshot.json](./root/ci_and_deployment_snapshot.json) | GitHub run/job/artifact metadata，非 acceptance 替代物 |
| [root/release_controller_accepted_summary.json](./root/release_controller_accepted_summary.json) | 已下載 release-controller artifact 的原 JSON 摘要；其 accepted 不等於 Root/program accepted |
| [execute-plans #1206](https://github.com/ajoe734/execute-plans/pull/1206) | FE `docs/verification/agora_2026-12-08_evening/` 保存 358 案例、source excerpts、build／bundle 與 config；FE 檔案不鏡像到此 repo |

## 重現紀律

先依各子目錄 README/ARCHIVE 安裝固定版本依賴，使用乾淨隔離 checkout。Library／Data 的 `test_*.py.txt` 是原 Python probe bytes，改名是避免 Pantheon 的全 repo pytest inventory 意外收集已知失敗的歷史測試；複製到新的執行目錄並恢復 `.py` 後才執行。不得直接在歸檔目錄跑會寫 observations 的 probe。

Root 的現有測試在測試 pin、與 Data 相同 Python 3.12 venv 執行：

```sh
python -m pytest -q \
  integrations/openclaw/skills/agora/trading_room_workspace/test_skill.py \
  services/control-plane/bff/tests/test_agora_servant_boundary_wp6.py \
  --junitxml=/absolute/new-output/proposal_and_boundary.xml

python -m pytest -q scripts/test_verify_agora_viz_v22_hosted_acceptance.py \
  --junitxml=/absolute/new-output/acceptance_validator.xml
```

若使用 sparse checkout，先 materialize 所需 contracts、deploy collector 與 test fixtures；Data ARCHIVE 記錄 import/dependency 前置。前置缺檔不是產品 defect，最終 JUnit 才是計數來源。

Registry revalidation 可在相同 pin 直接使用 repository 的真 fixture／validator 重現：

```python
from copy import deepcopy
from services.control_plane.bff.tests.test_agora_widget_contracts_v2_1 import _widget
from services.control_plane.bff.agora.widget_registry import validate_widget_spec_v21

current = _widget()
old = deepcopy(current)
old_checksum = "sha256:b0fc1962165f85580ad9115f9177dc1c524e1e3436674ac48f3d12f9d2b06225"
old["registry_checksum"] = old_checksum
old["dependency_pins"]["registry"]["checksum"] = old_checksum
print(validate_widget_spec_v21(current))
print(validate_widget_spec_v21(old))
```

這個操作使用同一合法 Widget、相同 Registry version，只同步替換 top-level/nested checksum。原 pin 42-entry bytes 與當前 43-entry bytes 的 SHA-256 已記錄；原 checksum 不是任意錯字 negative control。舊 pin 來自前輪 BE `a4a7056`／FE `3bf4cc6` 的同名正式 Registry。

## 驗證界線

本輪 FE 使用 jsdom/component/module probes，沒有重跑完整 browser／OAuth。Library fault injection 是 receipt 寫入前的例外，不是整個 process kill；capacity ceiling 已有不代表做完 64 GiB 性能驗收。Factor providers 是在既有 injection hook 放入合成資料，正式 factory 仍未接上。35 個失敗案例不等於 35 個獨立 bug。

21:43 最後 hosted 快照恰逢新 Root 部署進行中，BFF 已切至新 SHA，FE manifest 尚述前一 pair。該快照不是最終 mismatch 判定，也不是 acceptance。後續狀態需新 readback，不能改寫本輪的採樣事實。

原 logs／JSON 保留 bytes 和尾端空白；文件 whitespace 檢查只對新撰 Markdown／manifest 執行，不為了消除 log whitespace 改寫證據。`archive-manifest.json` 記錄所複製 evidence；本目錄的 `publication-manifest.json` 另外核對交付檔案、總數、repo boundary 與 companion pin。Manifest 不對自己作循環雜湊。
