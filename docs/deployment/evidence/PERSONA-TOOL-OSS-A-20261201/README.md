# PERSONA-TOOL-OSS-A-20261201 evidence

Status: **implemented in branch; NOT merged, NOT deployed, NOT accepted.** Those three are recorded separately.

## Delivered (this PR)
- `dependency-alert-reachability.yml`: alerts query now `--paginate --slurp`; parser flattens pages (`flatten_alert_pages`), prints evaluated count. A failed page fails the step; non-array payload (e.g. 403 body) is a hard error, distinct from a valid empty list.
- New job `weekly-oss-inventory` (cron `0 1 * * 2` = Tue 09:00 Asia/Taipei, plus `workflow_dispatch`), separate from the daily gate (`17 4 * * *`, unchanged). Disable by removing/guarding that job only.
- `scripts/security/oss_weekly_inventory.py`: constraints/locks pins, Dockerfile/compose images (digest-pinned flag), Actions refs (SHA-pinned flag); optional PyPI latest-stable lookup (allowlisted hosts, timeout, retries, 2 MiB response cap, lookup budget). Separate fields for unknown states (`source_unreachable`, `no_stable_release`, `lookup_budget_exhausted`, `not_queried*`, `deployed_readback: unavailable_from_checkout`). 10 MiB cap with explicit `truncated`/`incomplete`; 30-day artifact retention; `--check-staleness` exits 3 for missing/stale (>8 days).
- Tests: `python3 -m unittest scripts.security.test_oss_weekly_inventory scripts.security.test_dependabot_reachability` → 14 OK (101+ alerts across pages, empty list, error payload, allowlist, cap, staleness).
- Local run at head 2086a3aa7: 1622 Python rows, 72 images, 11 actions, 48 lock files, ~0.5 MB.

## Storage/cadence manifest (review findings 2-4, PR #8239 head bd5b18b49)
- Artifact name is now `oss-weekly-inventory-<ISO week>` (not run id). The job runs only on `refs/heads/dev`, is serialized by `concurrency: oss-weekly-inventory`, and allows at most 3 manual dispatches per UTC day (the 4th fails before upload).
- Reader/selection: before building, the job queries the artifacts API once per name for this week and the previous 5 weeks (`--window-names`, exact `name=` filter, no repo-wide paging). `plan_artifacts()` keeps dev-branch artifacts only, newest per week, at most 5 weeks, and picks `previous` = newest kept report not written by this run. That report is downloaded by its run ID and embedded as `previous` in the new report.
- Supersession: after upload, the same plan with `--current-run-id` deletes older same-week artifacts, non-dev artifacts and weeks beyond 5 (`gh api -X DELETE`). The step fails if this run's artifact is not the kept one for its week. Live bound: <= 5 x <= 10 MiB (+1 transient within a run); 30-day retention-days as a backstop.
- Missing/stale gate: the final step runs `--check-staleness` on the downloaded previous report. `missing`, `unreadable` or older than 8 days fails the weekly job (a skipped schedule or lost artifact is red). `allow_missing_previous` (dispatch input) accepts `missing` only, for the first run. The daily gate job is separate and unaffected.
- Size: `enforce_cap` now measures `serialize()` (the exact bytes the CLI writes, indent included) and truncates every collection with binary search, recording `truncated_counts`/`kept_counts`/`incomplete`. Reviewer repro cap=2000 now gives 1931 bytes; CLI test asserts the written file stays <= cap.
- Storage manifest: the entry is in `storage-manifest-entry.proposed.json` here. **Not applied**: `docs/operations/storage-manifest.json` is outside this task's artifact contract, and `ai-status artifact-contract` is Human/Ops-only and only allowed in todo/blocked. It needs that amendment.
- Tests: `python3 -m unittest scripts.security.test_oss_weekly_inventory scripts.security.test_dependabot_reachability` -> 25 OK. Offline CLI at bd5b18b49 + this change: 1622 Python rows, 72 images, 11 actions, 48 locks, 512336 bytes, `previous: missing`, deployed receipt_derived age 0d. Workflow YAML parses; jq/plan steps simulated locally. Not run on hosted CI (the weekly job only runs on dev).

## NOT done (residual, needs owners/other tasks)
- npm/frontend lock; inline `pip install`s; Node/MCP/OpenClaw plugin versions beyond the Dockerfile tag.
- Compatibility gates: no compatible-candidate review, no real incompatible/blocked case with solver conflict path, no real API/ABI or same-input Research readback, no canary/rollback receipt. `test_candidate*` dispositions in the report are only triggers for those reviews; each bump needs its own scoped PR.
- Independent cross-family review (Codex) of this change: pending. Independent download of a hosted weekly artifact by run ID: not possible before merge (the job is dev-only); first evidence is the first post-merge run.
- Legacy cleanup: no scripts/jobs deleted (zero deletions; the daily gate and parser are retained and extended; no duplicate weekly consumers found).

## Solver-level compatibility probes (2026-12-02, pip 24.0, CPython 3.12.3, linux x86_64, `pip install --dry-run --ignore-installed`)
Scope: **dependency-solver stage only.** No API/ABI, old-artifact, Research same-input readback, deployed-digest or canary evidence exists; these do NOT satisfy the compatibility gates.
- Baseline pins (`dependencies/locks/services-research-vectorbt.txt`): vectorbt 1.1.1, numpy 2.5.3, numba 0.68.0.
- Compatible candidate (solver only): `vectorbt==1.1.1 numpy==2.5.5 numba==0.68.0` resolves ("Would install ...", exit 0). numpy 2.5.5 is the latest PyPI release seen. Needs its own scoped PR with hash regeneration.
- Boundary: numba 0.68.0 metadata `Requires-Dist: numpy<2.6,>=1.22`, so numpy >=2.6 is blocked until numba releases a wider range (none exists yet; `numpy==2.6.0` has no matching distribution).
- Reproduced real conflict path (historical pair, not a repo pin): `numpy==2.0.2` + `numba==0.59.1` -> `ResolutionImpossible`: "numba 0.59.1 depends on numpy<1.27 and >=1.22" vs the user-requested numpy 2.0.2. Minimal set = {numpy, numba}; compatible alternative = numba 0.68.0 with numpy 2.x.
- The hash-pinned lock cannot be solved by editing one pin (pip `--require-hashes`); candidate PRs must regenerate hashes.
- Remaining open: the compat review is NOT complete; Research readback, canary, rollback receipt, Codex cross-family review.

## Deployed runner/digest readback from P0-A receipt (2026-12-02, base dev c0a4710b9)
P0-A merged on dev (PR #8222, 763f6932f). `oss_weekly_inventory.py --deployed-receipt <P0-A live_probe_summary.json>` now adds a report-level `deployed` section (receipt-derived, not a live query; age reported; `stale` past 8 days, `unavailable` with reason when missing/unparseable). The weekly job passes the committed P0-A receipt.
- Receipt observed 2026-12-02T03:23:08Z, probe_status ok, managed-dev deploy run 46783411267, pantheon_sha `03152507ee1dc5082545de37e78b81cfd108f933`.
- Gateway image `sha256:fe74b4e37b9931d58b03721b3560a29e6f6152a32b7c32acd05679db29ba152c` (OpenClaw 2026.7.1, upstream commit 2d2ddc43d0dc); adapter image `sha256:e6171466c40d1bd025335d8a090df554a0cfd60947651e1c9cfea84c857d9935` (OpenClaw CLI 2026.7.1, Python 3.12.16). P0-A pin checks: gateway/adapter version match, upstream tag+commit match.
- Deployed baseline for the compat probe: `git show 03152507e:dependencies/locks/services-research-vectorbt.txt` -> vectorbt 1.1.1, numpy 2.5.3, numba 0.68.0; zero diff to this branch's head. So the solver-level candidate above is measured against the deployed baseline.
- Local run (head b0ee36a1a, `--today 2026-12-02`): 1622 Python rows, 72 images, 11 actions, 48 locks, 512 161 bytes, `deployed: receipt_derived age 0d`. Tests: 15 OK (`python3 -m unittest scripts.security.test_oss_weekly_inventory scripts.security.test_dependabot_reachability`).
- Limitation: the committed receipt ages out; once >8 days the weekly report says `stale` until P0-A's probe is re-run by its owner. This task does not run hosted probes itself.

## Delivery states (separate)
- Source/CI: on branch `task/PERSONA-TOOL-OSS-A-20261201`; merged = no (pending Codex cross-family review).
- Deployed: n/a for the workflow change (CI-only; first hosted evidence is the first Tuesday 09:00 Asia/Taipei run or a manual `workflow_dispatch` after merge, verified by downloading the artifact by run ID).
- Accepted: no.

## Residual blocker (precise; review finding 1 is not resolved by this change)
Hosted Research same-input readback, canary and rollback receipt for a compatible candidate cannot be produced inside this task: they require the candidate bump (numpy 2.5.3 -> 2.5.5 with regenerated hashes in `services-research-vectorbt.txt`) to be merged and deployed through its own scoped PR and the Research service owner's deploy/acceptance path. No such candidate is deployed (deployed lock = baseline above). Per acceptance rule "any individual version bump or deployment takes its own ordinary scoped PR", this task stops at solver-level evidence + deployed-baseline readback; the follow-up is a scoped candidate-bump task owned by the Research dependency owner.
