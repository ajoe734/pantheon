# Pantheon Native Dispatcher Rollout

`scripts/native_rollout/` tracks the standalone coordinator and systemd user
units that schedule and trigger immutable dev dispatcher (`supervisor`)
promotions from `origin/dev`.

The baseline commit in this directory is a byte-for-byte import of host release
`releases/cbbacd03a2e3aac9`.

## Scope and Authority Boundary

- **This coordinator owns**:
  - Polling `origin/dev` (`--schedule` via `pantheon-native-rollout.timer`).
  - Identifying eligible first-parent dispatch merges and verifying their
    canonical archive record, independent exact-head approval, GitHub merge
    commit binding, required CI checks, and `canonical_review_gate_ci.py` proof.
  - Enforcing host safety guards and bounded worker wait tracking before
    requesting promotion.
  - Preparing a clean standalone integration checkout and invoking the
    incumbent's native promotion entrypoint
    (`<active>/scripts/sync-dev-root.sh`).
- **Native promotion owns** (`scripts/sync-dev-root.sh` and
  `scripts/promote_supervisor_runtime.py`):
  - Materializing and sealing the candidate command runtime.
  - Stopping the incumbent, calling `qualify_and_drain_incumbent_writers` to
    drain active workers cleanly with `worker_promotion_drained` receipts, and
    preserving/restarting the incumbent on drain or launch failure.
  - Switching the live config atomically and verifying post-switch health.
- **No custom termination logic**: `rollout.py` never calls `os.kill`,
  `killpg`, `pkill`, or sends `SIGTERM`/`SIGKILL`. It has zero runtime
  dependencies outside Python's standard library (runs via `/usr/bin/python3 -B`).

## Bounded Worker Wait and Native Drain

Previously, `guards()` held indefinitely whenever any worker was outside
`{"completed", "failed", "superseded"}`. Because dev worker slots are rarely
all idle simultaneously, merged dispatch fixes (e.g. `#9366` at 12:20Z and
`#9370` at 13:45Z on 2026-12-26) starved in `held: waiting for native workers
to finish`.

### Current Policy

- `IDLE_WORKER_STATUSES = {"completed", "failed", "superseded"}`
- `WORKER_WAIT_LIMIT_SECONDS = 900` (15 minutes = 5 × 180s timer ticks).
- **Rationale**: 15 minutes gives short reviews and quick tasks a fair window to
  finish organically without interrupting them, while capping starvation for
  merged dispatcher fixes at ~15–18 minutes instead of hours.
- **Tracking state**: `~/.local/state/pantheon-native-rollout/wait.json`
  records 6 keys: `at` (added automatically by `save()`), `from` (incumbent
  SHA), `first_candidate`, `target`, `started_at`, and `limit_seconds`.
  - Only `--schedule` creates, updates, or clears `wait.json` during waiting;
    dry-run invocations never mutate it.
  - Direct `--promote <sha>` does **not** bypass the wait if `wait.json` is
    absent, mismatched to the incumbent SHA, skewed into the future (>30s), or
    not yet elapsed.
  - Advancing `target` from an earlier eligible commit to a newer contiguous
    eligible commit preserves the original `started_at` for the same incumbent
    SHA so incoming merges cannot reset the timer and re-starve rollout.
  - When workers become idle, when no eligible candidate exists (under
    `--schedule`), or when promotion verifies successfully, `wait.json` is
    removed.
- **Timeout handoff**: Once `elapsed >= WORKER_WAIT_LIMIT_SECONDS`, `guards()`
  returns `{"mode": "native_drain", ...}` and lets `sync-dev-root.sh` /
  `promote_supervisor_runtime.py::qualify_and_drain_incumbent_writers` drain
  active workers and recover them via `worker_promotion_drained` continuations.
- **Failure handling**: If `sync-dev-root.sh` exits non-zero, `native_switch()`
  checks incumbent health, writes `hold.json` (including `incumbent_healthy`),
  and raises `Hold`. No automatic retry or external termination occurs; the
  operator must inspect `hold.json` before clearing it.

## Multi-Fix Batching Evaluation

**Decision**: batch the maximal contiguous **verified** prefix of eligible
dispatch merges into a single promotion targeting the last commit that passed
verification (`candidates(previous, tip)` followed by `verified_prefix()` in
`plan()`).

- Walking `previous..tip` in first-parent order:
  - Pure `product` and `support` commits are skipped.
  - Each `dispatch` merge whose changed kinds are a subset of
    `{"dispatch", "native", "support"}` is appended to `eligible`.
  - If a `mixed scope`, `native`-only, or `other-control` commit is encountered:
    - If `eligible` is non-empty, scanning stops **before** that commit so the
      preceding verified dispatch batch can still land without carrying the
      unsupported change forward. The next rollout cycle will hold on that
      boundary commit.
    - If `eligible` is empty, scanning raises `Hold` immediately (existing
      fail-closed behavior).
- **Verified prefix (`verified_prefix()`)**: `plan()` calls `verify_change()`
  on each path-eligible commit in first-parent order and stops before the first
  `Hold` (for example, a later non-canonical tooling merge such as a
  `delivery:tooling` PR that also only touches `dispatch`/`support` paths).
  - Earlier verified fixes promote without being starved by a later failing
    merge.
  - A failing commit is **never** skipped: if the first eligible commit fails
    verification, `verified_prefix()` raises `Hold` immediately; after a
    preceding verified prefix lands, the next cycle stops on the failing commit.
- **Safety**: `promote()` still runs strict `verify_commits()` across every
  commit in the selected prefix both before and after `integration_clone()`
  (so approval revocation of the target or any commit in the batch during
  staging aborts before `native_switch()`), and post-switch checks verify the
  live hash of the union of all `ENTRYPOINTS` modified across the batch.
  Multi-fix receipts include `included_changes`.
- **Why chosen over one-commit-at-a-time**: promoting 2–3 queued dispatch
  fixes sequentially would force multiple consecutive 15-minute waits or worker
  drains; batching cuts disruption to one drain while preserving per-commit
  approval, CI, and artifact-scope verification.

## Replacement Task Branch Matching (`-vN`)

Replacement PRs use `task/<TASK-ID>-vN` (for example PR `#9375` on
`task/RUNTIME-RECOVERY-RECEIPT-LIMIT-20261226-v2`). Previously, `archived()`
and `checks()` required exact equality with `task/<TASK-ID>`, causing
`review identity drift` and blocking later fixes behind it.

- `task_branch_matches(candidate, canonical_branch)` mirrors
  `.orchestrator/common.py::task_branch_matches`:
  `re.fullmatch(re.escape(canonical_branch) + r"(?:-v[0-9]+)?", candidate)`.
- `resolve_archived_task_id(branch_suffix)` looks up exact
  `<branch_suffix>.json` first, then falls back to `<base>.json` only when
  `branch_suffix` matches `^(.+)-v[0-9]+$`.
- `archived()` binds `review_binding`, `delivery_binding`, and
  `github_review_bridge` to the **same** `expected_branch` (rejecting
  cross-binding drift such as `-v2` vs `-v3` or canonical vs `-v2`).
- `checks()` requires GitHub's `headRefName` to equal that exact bound branch,
  and `canonical_review_gate_ci.py --dry-run` validates the proof tag for that
  exact `--head-ref` and `--head-sha`.
- Other task IDs, malformed suffixes (`-v`, `-v2a`, `-v2-v3`, `-2`), and
  unapproved `head_sha` values remain rejected.

## Preserved Safety Guards

None of the following are bypassed by the bounded wait timeout or `-vN`
matching:

- Operator pause files (`~/.local/state/pantheon-native-rollout/pause` and
  `~/.local/state/development-supervisor/pause`).
- Existing promotion in progress (`promotion.phase != "ready"`).
- Watchdog safe mode (`watchdog.safe_mode_until` in the future).
- Host storage pressure (`host_storage.low is not False`).
- Outstanding `hold.json` from a prior failed/interrupted attempt.
- Clean staging checkout, matching incumbent identity, `0600` authority env
  file, active timer, and no candidate path collisions.
- Independent reviewer (`owner != reviewer`), `approve` decision, exact-head
  review proof ref, `MERGE` method, no `delivery:tooling` label, required CI
  checks green (including `Pantheon canonical review gate`), and unchanged
  `promotion` tooling between incumbent and target.

## Runtime Budget (`wait.json`)

| Property | Value |
|---|---|
| Path | `~/.local/state/pantheon-native-rollout/wait.json` (mode `0600`, atomic temp-replace) |
| Owner | Development tooling / `scripts/native_rollout/rollout.py` |
| Kind | Mutable single-file state cache |
| Cadence | At most once per timer tick (180s) while busy workers wait for an eligible candidate (skipped on dry-run) |
| Count & size at hosted scale | Development host only: 1 file, ~240 bytes typical, < 1 KiB max; 0 product-host writers |
| Growth per day | 0 bytes/day retained (overwritten in place via atomic `os.replace`) |
| Cap | 1 file; fixed 6-key JSON object (`at`, `from`, `first_candidate`, `target`, `started_at`, `limit_seconds`) |
| Cleanup | Unlinked when workers become idle, when no eligible candidate exists (`--schedule`), or after verified promotion |

Pending centralized registration in `docs/operations/storage-manifest.json` is
flagged via `"manifest_sync_required": true` in
`docs/deployment/evidence/NATIVE-ROLLOUT-STARVED-AND-VN-BRANCH-20261226/evidence.json`.

## Host Installation and Rollback (Coordinator Only)

Task `NATIVE-ROLLOUT-STARVED-AND-VN-BRANCH-20261226` **does not install** onto
the host, **does not modify systemd**, and **does not restart or switch the
dispatcher**. After the PR is reviewed, merged to `dev`, and verified, the
coordinator installs the merged commit:

```bash
# 1. Pick the merged dev commit SHA and create an immutable release dir.
REV="$(git rev-parse --short=16 <merged-dev-sha>)"
BASE="$HOME/.local/share/pantheon-native-rollout"
REL="$BASE/releases/$REV"
PREV="$(readlink -f "$BASE/current")"
install -d -m 0700 "$REL"
for f in rollout.py test_rollout.py pantheon-native-rollout.service \
         pantheon-native-rollout.timer pantheon-native-activate@.service; do
  git show "<merged-dev-sha>:scripts/native_rollout/$f" > "$REL/$f"
  chmod 0600 "$REL/$f"
done

# 2. Preflight standalone tests against the staged release.
/usr/bin/python3 -B -m unittest discover -s "$REL" -p 'test_*.py' -v

# 3. Atomically switch the `current` symlink (record $PREV for rollback).
ln -sfn "$REL" "$BASE/current.next"
mv -Tf "$BASE/current.next" "$BASE/current"

# 4. Install systemd user units only if changed, then reload.
#    (Compare with cmp first; copy only on diff.)
UNIT_DIR="$HOME/.config/systemd/user"
for u in pantheon-native-rollout.service pantheon-native-rollout.timer \
         pantheon-native-activate@.service; do
  cmp -s "$REL/$u" "$UNIT_DIR/$u" || install -m 0644 "$REL/$u" "$UNIT_DIR/$u"
done
systemctl --user daemon-reload

# 5. Read-only dry-run verification (does not write wait.json or switch).
/usr/bin/python3 -B "$BASE/current/rollout.py"
```

### Rollback / Emergency Pause

- **Pause immediately** (prevents new schedules and promotions without
  stopping running workers):
  ```bash
  touch "$HOME/.local/state/pantheon-native-rollout/pause"
  ```
- **Revert `current` symlink** to the previous release (e.g.
  `cbbacd03a2e3aac9`):
  ```bash
  BASE="$HOME/.local/share/pantheon-native-rollout"
  PREV="$BASE/releases/cbbacd03a2e3aac9"
  ln -sfn "$PREV" "$BASE/current.next"
  mv -Tf "$BASE/current.next" "$BASE/current"
  systemctl --user daemon-reload
  ```
  (Copy the three unit files from `$PREV` back to `~/.config/systemd/user/` if
  units were modified.)
- **Inspect / clear `hold.json`** after a failed promotion: inspect
  `~/.local/state/pantheon-native-rollout/hold.json` and confirm
  `incumbent_healthy: true` (or recover the supervisor first) before archiving
  the file to `hold-<timestamp>-resolved.json`.
- **Reset stale `wait.json`** if needed: remove
  `~/.local/state/pantheon-native-rollout/wait.json`; the next `--schedule`
  tick starts a fresh wait window.
