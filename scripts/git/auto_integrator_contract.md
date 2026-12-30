# Auto Integrator Contract

Status: conservative first implementation for `OPS-AUTO-INTEGRATOR-001`.

`scripts/git/auto_integrator.py` is a serialized lane for the final task-PR
integration step:

```text
review_approved task OR active canonical merge_then_review task
-> clean task PR into dev -> local rebase smoke -> merge or unblock task
```

## Safety Model

- Default mode is dry-run. `--execute` is reserved for the scheduled canonical
  supervisor integration runner; workers, reviewers, and PR helpers never use
  it.
- A kernel `flock` at `.orchestrator/auto-integrator.lock` permits one
  integration pass at a time. The file retains PID/owner metadata for
  diagnostics, recovers a dead legacy owner, and never displaces a live owner.
  A concurrent scheduled pass is a bounded successful skip with
  `reason=integration_lock_held`; malformed or unusable lock state remains a
  nonzero `integration_lock_error`.
- Review-before-merge rows are eligible only at `status=review_approved`.
  Active `in_progress`/`review` rows are also eligible when canonical policy
  resolution explicitly honors `merge_then_review` (owner and reviewer are not
  independent). Approved rows are evaluated first so an unfinished
  merge-then-review row cannot starve them. `ReviewGate` performs the final
  policy decision against the live PR before merge.
- Repository scope is resolved per task via `.orchestrator/multi_repo_registry.py`:
  derives repository ID (`pantheon`, `execute_plans`), GitHub slug (`ajoe734/pantheon`,
  `ajoe734/execute-plans`), local checkout root, and target branch (`dev`).
  Path authority is anchored in `PANTHEON_STATUS_ROOT` / status file, ensuring
  sibling repository paths (e.g. `../code/execute-plans`) resolve against the
  canonical coordination root.
- While holding the integration lock, preflight verifies that the target root
  exists, is an absolute clean Git repository root, both the checkout and Git
  common dir are writable, and its origin matches the configured repository
  slug. Missing, dirty, read-only, invalid, or mismatched checkouts fail closed
  before PR review or merge operations.
- The PR head must be `task/<TASK-ID>` and the base must match the target repository's
  configured default branch (e.g. `dev`).
- The PR URL's GitHub slug must match the candidate's resolved repository slug.
  A mismatched slug, unrecognized `target_repo`, or conflicting multi-repository
  artifacts fails closed with a blocking unblock task (`invalid-repository-scope` or
  `repository_mismatch`).
- All git fetch/rebase/smoke operations and GitHub CLI merge calls execute in the
  resolved local repository root for that candidate, while canonical status tracking
  and unblock task creation remain anchored in `PANTHEON_STATUS_ROOT`.
- Draft PRs, truly missing PRs, required failing checks, missing checks, dirty merge
  states, and rebase conflicts are not merged.
- Status check classification uses a data-driven required-versus-diagnostic
  classifier: a check is ignored only when it is positively identified as
  non-required (`isRequired: false` in GraphQL context nodes) **and** its
  `workflowName` identifies the known read-only diagnostic issuer. Missing,
  ambiguous (`isRequired` omitted/None), required (`isRequired: true`), missing
  or unknown workflow provenance, stale-head, review-binding, trailer, or
  actual CI failures continue to block fail-closed. In particular, an optional
  Branch CI job remains blocking when it fails.
- The `gh pr view` rollup is enriched from GitHub GraphQL by check type plus
  check name/context. An unavailable query, malformed response, unmatched
  context, or conflicting duplicate identity cannot downgrade a check: the
  context stays ambiguous and blocking, and duplicate identities are required
  when any matching node is required.
- Dry-run and successful merge results name every explicitly non-required
  diagnostic excluded from blocking so the classifier decision is visible in
  task evidence instead of being a silent allow-list.
- `mergeStateStatus: UNSTABLE` (GitHub's status when required checks pass but
  optional diagnostic checks fail) is recognized as an eligible merge state when
  all required status checks pass.
- Merge authority is delegated to `scripts/git/task_review_merge_gate.py`.
  Every policy is pinned to the exact PR head used for its gate, checks, and
  smoke. The integrator never enables GitHub auto-merge, never rewrites that
  head, and revokes any standing auto-merge request before proceeding. A
  review-before-merge task additionally requires that exact head's canonical
  reviewer approval.
- Two open PRs claiming the same task branch fail closed instead of resolving
  to the first row.
- If the open PR is already gone because GitHub merged it, the integrator
  verifies the merged PR's merge commit is already in `origin/<target-branch>`
  and reports `already_merged`, preserving canonical task status without
  opening spurious unblock tasks or mutating task status to `done`.
- The integrator never resolves conflicts and never bypasses branch protection.
- Blockers publish a content-addressed request under the canonical status
  root's `.orchestrator/auto-integrator-unblock-inbox/`. The publisher has no
  generic status-command identity and never calls `assign` or `progress`.
  The request binds the canonical status-root identity and the promoted
  immutable command-runtime SHA already proven by live execute-authority
  resolution (it does not depend on cron exporting that SHA), source task
  generation, repository ID/slug, frozen PR
  and head, owner/reviewer, allow-listed reason, and exact generated
  `INTEGRATION-UNBLOCK-*` namespace.
- Only the supervisor consumes that inbox. It revalidates every binding against
  current canonical task truth and its own promoted runtime, then creates the
  unblock row idempotently through an isolated authoritative TaskStore
  transaction. Each cycle drains at most 32 requests. Every consumed source is
  moved to the outcome-specific durable archive and receives a
  `processed`, `rejected`, or `error` receipt; one malformed request or failed
  materialization/write cannot prevent a later valid request from being tried.
  Validated `processed` and `rejected` receipts are terminal content-addressed
  tombstones, so the next identical cron pass does not recreate an archived
  request. An `error` receipt remains retryable and is not a tombstone.
  Forged, stale, wrong-root, wrong-runtime, wrong-repository, arbitrary-reason,
  and arbitrary-task requests are rejected by an exact finite reason allowlist
  rather than an extensible regex family. Execute mode reports an unblock task
  ID only after publication succeeds, or when a validated `processed` tombstone
  carries that exact task ID. A `rejected` tombstone, mismatched processed task
  ID, refusal, or write failure retains the blocked candidate result but returns
  no phantom ID. One shared fail-closed builder derives IDs from the raw
  producer/consumer identity; generation and PR must be positive JSON integers
  (never booleans, floats, or numeric strings) before derivation. Dry-run may
  report the would-create ID.
- Publisher and supervisor use one pure request contract for schema, inbox,
  canonical request serialization/filename, and generated task IDs. IDs longer
  retain a readable prefix plus a deterministic digest suffix within 96
  characters. The digest covers source generation, canonical repository slug,
  PR, exact head, source task, and reason, so a new delivery candidate cannot
  alias a prior generation/head that failed for the same reason. An existing
  canonical ID is accepted only when its stored request provenance is exact.

## Merge Flow

For each eligible task, capped by `max_tasks_per_run` after observational
`waiting`, `not_ready`, and `already_merged` results are skipped:

1. Read the task row from canonical `ai-status.json` (`PANTHEON_STATUS_ROOT` or `--status-file`)
   and resolve repository scope (`repository_id` is always the config key, e.g. `execute_plans`; the supervisor matches it against the task's `target_repo` via the canonical resolver, so display-name/slug spellings like `execute-plans` are equivalent; `repository_slug`,
   dedicated `integration_path`, `target_branch`). Live execution refuses a
   repository without an explicit integration path.
2. Find the open PR for `task/<TASK-ID>` into the candidate's `target_branch` within `repository_root`.
3. If no open PR exists, check for a merged PR from the same head/base whose
   merge commit is already in `origin/<target-branch>`; if found, report `already_merged`
   and leave the task in `review_approved` for owner finalization.
4. If an active merge-then-review row has not opened a PR yet, report
   `not_ready` and continue scanning. Other missing-PR cases create an unblock
   task in `PANTHEON_STATUS_ROOT`.
5. Evaluate the review-before-merge gate against this exact PR head. Any
   pending auto-merge request on a gated PR is revoked here, before the CI and
   merge-state probes, whatever the gate decided - a PR that ends up `waiting`
   because it is `BEHIND` must not keep one. A gated PR that is not approved is
   then blocked at this step.
6. Read `autoMergeRequest` back after every revocation attempt. The command
   exit status is diagnostic only: zero can leave the grant armed, while
   nonzero can race with another actor that already turned it off. If the
   readback is unavailable or still armed, block before any merge call is
   emitted - approval of this head does not make it safe to merge alongside a
   standing grant.
7. Require green GitHub status rollup.
8. Fetch `origin/<target-branch>` and the task branch in the dedicated
   integration checkout.
9. Create a temporary detached worktree at the gate decision's exact head and
   run configured smoke commands. The integrator never pushes or rewrites it.
10. Reload canonical state into a fresh `ReviewGate`, refetch the PR, and
    require unchanged policy, owner, reviewer, head, and green checks.
11. Call the synchronous GitHub REST merge endpoint with `sha=<exact-head>`
    and `merge_method=merge`. Only `merged: true` is success; every refusal is
    waiting/blocked and never becomes an auto-merge or queue request.
12. After merge, preserve canonical task status. A review-before-merge row
    remains `review_approved` for supervisor `owned_finalize_dispatch`; an
    active merge-then-review row proceeds through its post-merge review/finalize
    lifecycle. The integrator never mutates canonical task state to `done`.

## Configuration

Optional settings live under `.orchestrator/config.json`:

```json
{
  "branch_workflow": {
    "auto_integrator": {
      "max_tasks_per_run": 1,
      "lock_file": ".orchestrator/auto-integrator.lock",
      "merge_method": "merge",
      "smoke_commands": [
        "python3 scripts/git/check_commit_trailers.py --range origin/dev..HEAD"
      ],
      "unblock_owner": "Codex",
      "unblock_reviewer": "Claude"
    }
  }
}
```

If no smoke commands are configured, the integrator still performs the rebase
probe and PR status checks. `--smoke-command` and `--skip-smoke` are dry-run
diagnostics only; live execution accepts smoke policy only from the promoted
watchdog config.

## Read-only CLI

Dry-run one task:

```bash
python3 scripts/git/auto_integrator.py --task-id TASK-123 --json
```

An isolated test may add `--no-lock`; production execution rejects
`--execute --no-lock`.

## Scheduled Runner

`scripts/run-auto-integrator.sh` is the supervisor-owned cron wrapper. It
defaults to `--execute --max-tasks 1`. The Python integrator derives canonical
status/config/lock authority from that live config's watchdog command and the
versioned command-runtime root; execute-mode CLI path overrides are rejected.
Workers and PR helpers do not invoke this executing entry point.

Use `AUTO_INTEGRATOR_DRY_RUN=1` for a non-mutating scheduled smoke and
`AUTO_INTEGRATOR_MAX_TASKS=<n>` to override the default one-task limit.

Install the cron runner with:

```bash
python3 scripts/auto_integrator_install.py \
  --repo /home/lupin/pantheon-ci-deploy/dev-root \
  --status-root /home/lupin/pantheon
```

The installed line is tagged `# pantheon-auto-integrator`, runs every five
minutes by default, and writes logs to
`$PANTHEON_STATUS_ROOT/.orchestrator/logs/auto-integrator-cron.log`.

## Non-goals

- No automatic conflict resolution.
- No admin merge or branch-protection bypass.
- No broad batching; first version is intentionally serialized.
- No publish/master promotion. “Sole task merge owner” is deliberately scoped
  to canonical `task/* -> dev` integration. `publish_promote.py` remains the
  separate release authority for `promote/* -> master` and may request its
  protected release auto-merge; it cannot be used as a task-PR merge path.

## Runtime Promotion

Successful `promote-supervisor-runtime.sh --promote` also rebinds an installed
`# pantheon-auto-integrator` cron entry to the accepted command root and live
config. It preserves its schedule and per-run limit, leaves unrelated jobs
alone, and does not enable an absent or commented-out runner. A failed
promotion leaves the existing entry unchanged. For an already stale entry,
use `scripts/auto_integrator_install.py` with the current immutable `--repo`,
canonical `--status-root`, and `--config-file` from the live supervisor.


## BEHIND return-to-owner routing

An approved (review-before-merge), green PR whose fresh `mergeStateStatus` is
`BEHIND` and whose disposable trial merge of the target branch is clean
(`exact_head_verified_clean`) used to stay `waiting` forever. It is now routed
through the existing content-addressed unblock inbox with dedicated reason
`exact-head-behind-base` (`requires_source_reopen` is `True`;
`requires_repair_task` is `False`):

- At most one BEHIND return per repository and target branch may be outstanding
  at a time: the oldest eligible candidate by approval time (task id breaks
  ties; never dict or row order) is returned, and no further BEHIND candidate in
  that repository/target branch is returned while a processed
  `exact-head-behind-base` receipt names a source task that is still in the
  canonical `tasks` list with status `in_progress`, `review`, or
  `review_approved` at a generation at least the returned one (or while an
  unprocessed `exact-head-behind-base` request is still in the inbox). `done`
  tasks leave `tasks`, and `blocked` or `todo` source tasks do not hold the
  queue so one stuck task cannot freeze the repository. Other BEHIND candidates
  stay `waiting` and report which task they are queued behind.
- Under the canonical task-state lock, the supervisor's
  `materialize_auto_integrator_unblock_requests` revalidates that the source task
  is still `review_approved` with the same `generation` and `delivery_binding`
  PR/head as the request. If stale, it records a rejected receipt and changes
  nothing. If valid, after releasing the canonical lock it invokes
  `scripts/ai_status.py reopen <source_task_id> <message>` through
  `status_command_subprocess_context(config)` with `AI_NAME=Human/Ops`,
  `PANTHEON_LOCAL_HUMAN_OPS=1`, and
  `HUMAN_OPS_REASON=auto-integrator-behind-unblock:<request_sha256>`
  (`ORCH_RUN_ID` stripped)—without creating a child repair task—with a fixed
  message telling the owner to merge `origin/<target>` into the task branch with
  no other change and resubmit, and telling the reviewer to confirm
  `git diff origin/<target>...HEAD` equals the previously approved change. On a
  non-zero exit code it keeps the request in the inbox for retry; on success it
  writes the `processed` receipt. Replays are idempotent by revalidating that
  the source is still `review_approved` at the request head before calling.
- Repair tasks created from an unblock request carry a delivery rule in their
  acceptance and `next`: the fix is delivered from the repair task's own branch
  and PR (its own Task-ID only) and the source PR is superseded or no longer
  stranded. The worker must not push to the source task's branch, because
  commits carrying the repair task id make the source task's handoff fail the
  commit trailer check (`check_commit_trailers`, unchanged). If the defect is in
  the source PR's own commits, the repair branch starts from `origin/dev` and
  restates the needed change as its own commit. A needed file outside the repair
  task's artifact contract is reported as a block naming the file, not worked
  around. The exact-head-behind-base source return is unchanged.
- Only `BEHIND` routes. Other non-direct merge states keep waiting; a real
  conflict keeps the `exact-head-merge-conflict` path.
- The integrator never pushes or rewrites the approved head.
- The one-level repair rule still applies: a repair task that is itself BEHIND is
  excluded from routing and reported as waiting for an operator.
- Branch protection and the strict requirement are unchanged. Takes effect only
  after a runtime promotion.

## BLOCKED with in-flight checks waits

When `mergeStateStatus` is `BLOCKED`, the integrator first scans the raw
`statusCheckRollup` (not `latest_check_runs`) for any entry whose conclusion,
state or status is in `PENDING_VALUES`. If one exists it returns `waiting`,
names the incomplete checks in the detail, and opens no `merge-state-blocked`
unblock task. A same-name run superseded by a later-started one (for example
the duplicate push/pull_request `Branch CI Gate` runs) can still be running
while GitHub reports `BLOCKED`. When every rollup entry is complete, `BLOCKED`
still opens the `merge-state-blocked` task. Other merge states are unchanged.

## Workflow Lookup Caching and REST 403 GraphQL Fallback

To prevent shared-token REST HTTP 403 exhaustion on
`repos/<owner>/<repo>/actions/workflows?per_page=100` from stalling otherwise
green PRs, `scripts/git/auto_integrator.py` applies two caller-layer defenses
without modifying `scripts/git/github_review_bridge.py` or weakening any merge
guard:

- **Per-workflow, per-repository ID cache (`PrObservationCache`)**:
  Canonical review gate IDs continue to use the bare normalized `<owner>/<repo>`
  key, while Branch CI Gate IDs use `<owner>/<repo>::branch-ci.yml`. Only
  numeric workflow IDs are loaded/stored. Branch CI lookups never fall back to
  a canonical gate key, refuse to store or return an ID colliding with the
  repository's active canonical gate ID, and setting a canonical gate ID evicts
  any colliding Branch CI entry. On a cached Branch CI hit, HTTP 404, any run
  whose workflow path is not `.github/workflows/branch-ci.yml`, or a
  `not_dispatched` result triggers eviction (for 404 / wrong workflow) and a
  live inventory revalidation before any CI dispatch can be attempted. Any live
  inventory response without exactly one active Branch CI Gate workflow also
  evicts the cached ID. Final merge revalidation (`revalidate_before_merge`)
  always sets `bypass_workflow_cache=True` so it requires fresh authoritative
  active workflow identity and current run proof, falling back to verified
  GraphQL only on REST 403.
- **Fail-closed GraphQL `checkSuites` fallback on REST 403**:
  When REST workflow inventory, workflow runs, or run-attempt jobs fail with
  HTTP 403 / rate-limit exhaustion, the integrator queries GraphQL
  `commit.checkSuites` (and `node.checkRuns` for jobs/steps) using two bounded
  queries. It accepts a suite only when repository, commit SHA, active workflow
  name (`Branch CI Gate`) and path (`.github/workflows/branch-ci.yml`), unique
  workflow ID, `workflow_dispatch` event, exact PR binding (`number`,
  `headRefOid`, `headRefName`, `baseRefName`, non-fork `headRepository`),
  latest `runAttempt`, `detailsUrl`, and non-truncated `pageInfo`/`totalCount`
  for suites, PRs, check runs, and steps all match. Conflicting live REST vs
  GraphQL workflow IDs are rejected fail-closed before updating the cache or
  accepting proof, both on REST-runs-403 fallback and on REST-jobs-403 fallback
  (via `expected_workflow_id`). When REST runs succeeded but
  REST jobs hit HTTP 403, the GraphQL `checkSuites` fallback re-evaluates the
  complete snapshot via `_select_latest_bound_full_ci_run` and requires strict
  agreement with the selected REST run (`id`, `run_attempt`, `head_sha`,
  `status`, `conclusion`, and `workflow_id` when present), failing closed if a
  newer queued, failed, or disagreeing run appears before final revalidation.
  GraphQL job verification queries `checkRuns(filterBy: {checkType: ALL})` (so
  no duplicate or superseded check run is hidden) and requires `runAttempt == 1`
  because GitHub's GraphQL `CheckRun` exposes no per-job `runAttempt` field;
  rerun attempts (`attempt > 1`) wait fail-closed until REST attempt-specific
  jobs are readable. Downstream job verification
  (`Pin dispatch merge base`, `Prepare merged PR tree`, `Service suites` leg
  and docs-only proof) runs unchanged. GraphQL fallback never returns
  `not_dispatched`, so REST 403 never triggers duplicate CI dispatches; pending,
  missing, ambiguous, mismatched, or truncated suites stay `waiting` (`unknown`),
  while proven failed required jobs still report `blocked` (`ci-red`) /
  `final-ci-red`.
- **Single-file cache runtime budget**:
  - Path: `<status_root>/.orchestrator/worker-runtime/auto-integrator-pr-cache.json`
    (git-ignored via `.gitignore`, mode `0600`, atomic temp-file replace).
  - Cadence: saved at most once per `--execute` cron run (every 5 minutes) when
    dirty or when expired/over-cap entries require pruning (including idle runs).
  - Hosted count & size: 1 file on the development host, `<= 64` PR entries,
    `<= 32` workflow ID entries, `<= 131072` bytes (128 KiB).
  - Growth per day: `0` B steady-state (in-place atomic overwrite).
  - Enforced caps & cleanup: `PR_CACHE_MAX_ENTRIES = 64`,
    `PR_CACHE_MAX_WORKFLOW_IDS = 32`, `PR_CACHE_MAX_BYTES = 131072`,
    `PR_CACHE_WAITING_TTL_SECONDS = 1800` (never extended by HTTP 304),
    `PR_CACHE_ENTRY_RETENTION_SECONDS = 21600`,
    `PR_CACHE_WORKFLOW_ID_TTL_SECONDS = 21600`. Expired entries, invalid JSON,
    non-digit workflow IDs, and bad timestamps are dropped on load/save (fail
    open). Pending serialized registration in
    `docs/operations/storage-manifest.json` is recorded with
    `manifest_sync_required: true` in task evidence.
