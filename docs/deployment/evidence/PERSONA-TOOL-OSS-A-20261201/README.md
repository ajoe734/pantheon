# PERSONA-TOOL-OSS-A-20261201 evidence

Status: **implemented in branch; NOT merged, NOT deployed, NOT accepted.** Those three are recorded separately.

## Delivered (this PR)
- `dependency-alert-reachability.yml`: alerts query now `--paginate --slurp`; parser flattens pages (`flatten_alert_pages`), prints evaluated count. A failed page fails the step; non-array payload (e.g. 403 body) is a hard error, distinct from a valid empty list.
- New job `weekly-oss-inventory` (cron `0 1 * * 2` = Tue 09:00 Asia/Taipei, plus `workflow_dispatch`), separate from the daily gate (`17 4 * * *`, unchanged). Disable by removing/guarding that job only.
- `scripts/security/oss_weekly_inventory.py`: constraints/locks pins, Dockerfile/compose images (digest-pinned flag), Actions refs (SHA-pinned flag); optional PyPI latest-stable lookup (allowlisted hosts, timeout, retries, 2 MiB response cap, lookup budget). Separate fields for unknown states (`source_unreachable`, `no_stable_release`, `lookup_budget_exhausted`, `not_queried*`, `deployed_readback: unavailable_from_checkout`). 10 MiB cap with explicit `truncated`/`incomplete`; 30-day artifact retention; `--check-staleness` exits 3 for missing/stale (>8 days).
- Tests: `python3 -m unittest scripts.security.test_oss_weekly_inventory scripts.security.test_dependabot_reachability` → 14 OK (101+ alerts across pages, empty list, error payload, allowlist, cap, staleness).
- Local run at head 2086a3aa7: 1622 Python rows, 72 images, 11 actions, 48 lock files, ~0.5 MB.

## Storage/cadence manifest
Writer: weekly CI job, 1 artifact/week, ≤10 MiB, 30-day expiry (≤~5 live), nothing written to repo. Same-week reruns carry the same `week` field; reviewer takes latest run per week (artifact name contains run id; true overwrite not implemented).

## NOT done (residual, needs owners/other tasks)
- Deployed runner/digest readback (needs P0-A receipt); npm/frontend lock; inline `pip install`s; Node/MCP/OpenClaw plugin versions beyond the Dockerfile tag.
- Compatibility gates: no compatible-candidate review, no real incompatible/blocked case with solver conflict path, no real API/ABI or same-input Research readback, no canary/rollback receipt. `test_candidate*` dispositions in the report are only triggers for those reviews; each bump needs its own scoped PR.
- Independent cross-family review (Codex) and independent artifact download by run ID: pending.
- Legacy cleanup: no scripts/jobs deleted (zero deletions; the daily gate and parser are retained and extended; no duplicate weekly consumers found).

## Solver-level compatibility probes (2026-12-02, pip 24.0, CPython 3.12.3, linux x86_64, `pip install --dry-run --ignore-installed`)
Scope: **dependency-solver stage only.** No API/ABI, old-artifact, Research same-input readback, deployed-digest or canary evidence exists; these do NOT satisfy the compatibility gates.
- Baseline pins (`dependencies/locks/services-research-vectorbt.txt`): vectorbt 1.1.1, numpy 2.5.3, numba 0.68.0.
- Compatible candidate (solver only): `vectorbt==1.1.1 numpy==2.5.5 numba==0.68.0` resolves ("Would install ...", exit 0). numpy 2.5.5 is the latest PyPI release seen. Needs its own scoped PR with hash regeneration.
- Boundary: numba 0.68.0 metadata `Requires-Dist: numpy<2.6,>=1.22`, so numpy >=2.6 is blocked until numba releases a wider range (none exists yet; `numpy==2.6.0` has no matching distribution).
- Reproduced real conflict path (historical pair, not a repo pin): `numpy==2.0.2` + `numba==0.59.1` -> `ResolutionImpossible`: "numba 0.59.1 depends on numpy<1.27 and >=1.22" vs the user-requested numpy 2.0.2. Minimal set = {numpy, numba}; compatible alternative = numba 0.68.0 with numpy 2.x.
- The hash-pinned lock cannot be solved by editing one pin (pip `--require-hashes`); candidate PRs must regenerate hashes.
- Remaining open: the compat review is NOT complete; Research readback, canary, rollback receipt, Codex cross-family review.
