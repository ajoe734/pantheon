# 2026-12-09 verification evidence

Read [the consolidated Chinese progress report](../12_IMPLEMENTATION_PROGRESS_RECHECK_2026-12-09.md), [Data/Factor details](./data/summary.md), [Library/Workspace details](./library/summary.md), and [the separately owned FE evidence](https://github.com/ajoe734/execute-plans/tree/04d669e56ddfaf986c426ee45faebd160f7e2c47/docs/verification/agora_2026-12-09).

## Source and outcome

- Backend: `341f2bc0f49400f1801c65a185bb80eef155e925`.
- Frontend: `38ec85d27e26dd28e8787d244fbac8c04ff3374d`.
- Existing selected suites: **692 distinct cases = 691 pass / 1 fail**.
- Additional probes: **43 distinct cases = 18 pass / 25 fail**.
- Total: **735 = 709 pass / 26 fail, 0 errors, 0 skips**. Two passing Library observation cases record an integration gap/query plan and are not feature acceptance. The initial zero-test browser-preflight and invalid fixture/harness attempts are excluded. A repeated Vega case is counted once. See [case_inventory.json](./root/case_inventory.json) for every included case identity and duplicate disposition.

This is a fresh selected-source verification, not a full-repository pass rate, project completion percentage or hosted acceptance. The sole existing Library failure is a stale migration-ledger assertion after migration 002 was added. New failures represent the documented integration boundaries, not 25 separate root causes.

Real local PostgreSQL **16.2** was used with private loopback TCP, `fsync=on` and `synchronous_commit=on`; all clusters were shut down. The 260,000-row SQL plan uses narrow synthetic metadata, not 64 GiB of retained payload or a hosted p95 workload. HTTP/ASGI tests use the actual documented router/service seams and local identity/data fixtures; they do not establish hosted JWT issuance, real market data, socket-disconnect behavior or multi-tenant production acceptance.

The read-only live verifier completed with **exit 1 / accepted=no**. Its raw result is [live_acceptance_confirmed_readonly.json](./root/live_acceptance_confirmed_readonly.json): FE/BFF identity mismatch, old CSP and the absent status route fail; lazy-bundle and local writer-manifest checks pass. The formal R2 program evidence path is absent. It did not log in or mutate hosted state. The separate unmerged proof runner was not executed.

## Exact bytes and filename translation

`source_copy_manifest.json` maps every original audit path to its archive path with size and SHA-256. `publication_manifest.json` additionally covers this README and the copy manifest. Original logs/JSON/XML retain their bytes, including trailing whitespace. The frontend manifest/test/config remains solely in execute-plans.

Python probes and the private-PG harness are archived as **`.py.txt`** to keep deliberately failing audit cases out of Pantheon's automatic `test_*.py` inventory:

| Original execution filename | Archived filename |
|---|---|
| `root/test_contract_and_acceptance_probe.py` | `root/test_contract_and_acceptance_probe.py.txt` |
| `data/test_owner_contract_probe.py` | `data/test_owner_contract_probe.py.txt` |
| `data/test_http_cancel_probe.py` | `data/test_http_cancel_probe.py.txt` |
| `library/test_audit_probes.py` | `library/test_audit_probes.py.txt` |
| `library/run_pg_verification.py` | `library/run_pg_verification.py.txt` |
| `root/live_acceptance.json` (empty stdout from first transport failure) | `root/live_acceptance_initial.stdout.log` |

Library's inner `publication_manifest.json` is the original auditor whitelist, so it retains original execution names. Use the outer `source_copy_manifest.json` for final archive path translation. Data `.initial-*` files are preserved for transparency but are explicitly excluded from final counts. The initial live CLI stderr and the later successful execution-of-the-probe (which correctly returned a failing verdict) are distinct artifacts.

## Reproduction

1. Use isolated sibling checkouts at the exact BE/FE pins above. Do not run against an unrelated latest branch and attribute that outcome to these pins.
2. Restore the archived `.py.txt` files to their original `.py` names in a separate audit directory. Update the `/workspace/scratch/cf851ce4a273` prefix consistently in probe/harness paths and follow each subreport's exact commands. Do not install the red probes into the production CI inventory.
3. Recreate the documented Python environments from `data/pip-freeze.txt` / `library/python_dependencies.txt` and the checked-in BFF requirements. Root contract/acceptance tests used the Data environment. The PostgreSQL harness creates/stops its own private cluster; its connection must remain an isolated test database.
4. Current repository test commands and per-run exit status/version/timing are in Data summary and Library `*.run.json`. Root ran `services/control-plane/bff/tests/test_agora_widget_contracts_v2_1.py`, `scripts/test_verify_agora_viz_v22_hosted_acceptance.py`, then the archived root probe. See the corresponding XML/log files.
5. Keep unmet-contract assertions red until the owning product path is repaired. The ancestry false-acceptance probe uses complete synthetic evidence and real local git ancestry; it is not a report that hosted ever accepted that evidence.

## Publication and review boundary

This append belongs to existing [BE PR #8612](https://github.com/ajoe734/pantheon/pull/8612) and [FE PR #1206](https://github.com/ajoe734/execute-plans/pull/1206). Historical snapshots remain unchanged. Local publication commits use the scoped worker wrapper and enabled repository hooks; remote publication must match the validated local tree.

[Root/FE copy review](./root/publication_review.md) independently rechecks schema controls, actual ancestry, plugin source/build hashes and counts. [Data/Library copy review](./root/publication_review_library_data.md) independently checks raw results, replay diffs, quota controls and SQL-plan limits. These are same-OpenAI-family publication-copy reviews, not canonical cross-family product review or TaskStore attestation. The review records pin their reviewed drafts; final assembly changes consist of clarified local-fixture limits, verified case totals and immutable publication links. No review-proof tag, product-source change, deployment, hosted write or canonical task-state change is included.
