# Pantheon Git Workflow

Status: canonical · Owner: chair-review · Last reviewed: 2026-11-09

Operational source of truth for Pantheon branching, per-task PR flow,
nightly publish, promote to master, hotfixes, and CI gates. If anything
here conflicts with `AI_COLLABORATION_GUIDE.md`, this file wins.

This document supersedes the wave-based design (2026-05-16) after a
peer review flagged that wave + permanent worker-branch does not fit
Pantheon's 24/7 multi-AI / multi-sub-lane parallel execution.

---

## 1. Branch Topology

```
master   ── PR-only ── canonical / production source
   ▲
   │ promote/<v> PR  (auto-merged after soak + CI)
   │
publish/v<YYYY>.<MM>.<DD>.<N> ── immutable snapshots from dev
   ▲
   │ nightly-publish-cut.yml  (cron hourly :00 UTC)
   │
dev      ── PR-only ── integration line, every task PR lands here
   ▲                       ↑
   │ PR (CI + review   hotfix/<topic> ── dual-PR back to dev + master
   │      gate, § 2.3.1)
   │
task/<TASK-ID>  ── ephemeral, auto-deleted by GitHub when PR merges
```

### 1.1 Branch types (5 total)

| Type        | Naming                                | Lifetime          | Writer                                |
|-------------|---------------------------------------|-------------------|---------------------------------------|
| canonical   | `master`                              | permanent         | PR auto-merge only (promote / hotfix) |
| integration | `dev`                                 | permanent         | canonical exact-head supervisor runner (task); explicit policy lane for hotfix/tooling |
| task        | `task/<TASK-ID>`                      | minutes to hours  | one autoworker / human; PR + auto-delete |
| publish     | `publish/v<YYYY>.<MM>.<DD>.<N>`       | permanent (snapshot) | nightly cron after release-state discipline; immutable after cut |
| hotfix      | `hotfix/<topic>`                      | < 24 h            | one author; dual-PR (master + dev)    |

### 1.2 Tag types

| Tag                              | When set                                          | What it marks                                   |
|----------------------------------|---------------------------------------------------|-------------------------------------------------|
| `release/v<YYYY>.<MM>.<DD>.<N>`  | At publish snapshot creation                      | Immutable snapshot ref                          |
| `prod/v<YYYY>.<MM>.<DD>.<N>`     | When promote PR merges into master                | Production release marker                       |
| `archive/<branch>-<YYYY-MM-DD>`  | Before retiring any branch                        | Snapshot of branch tip prior to deletion        |
| `recovery/<timestamp>`           | Before destructive ops that may go wrong          | Manual backup point (used for rebase rescue)    |

### 1.3 Why per-task branches, not per-worker

Earlier design used one permanent `worker/<name>` branch per autoworker
(8 branches). That assumed each AI runs one task at a time. Pantheon's
reality:

- Codex / Codex2 lanes split into parallel sub-lanes.
- Sidecar dispatch spawns concurrent helper workers on the same lane.
- Multiple tasks per agent can run in parallel through the orchestrator.

A single permanent `worker/codex` cannot serve N concurrent sub-lanes
without serializing them (loses throughput) or fanning out into
`worker/codex-a/b/c` (loses simplicity). Ephemeral `task/<TASK-ID>`
branches scale naturally: one branch per task, deleted on merge, no
collision between parallel workers.

---

## 2. Task Branch Lifecycle (the main loop)

### 2.1 Open a task branch

```bash
./scripts/git/task_start.sh <TASK-ID>
```

Equivalent to:

```bash
git fetch origin dev
git checkout -B task/<TASK-ID> origin/dev
```

The helper also echoes the recommended `--index-file` path
(`/tmp/git-index-task-<TASK-ID>`) for `worker_commit.py` to use.

### 2.2 Commit task work

Workers must use `scripts/git/worker_commit.py` so staging discipline is
enforced (see § 5.4):

```bash
python3 scripts/git/worker_commit.py \
  --task-id "$TASK" \
  --message-file /tmp/$TASK-msg.txt \
  --scope <path1> <path2> ... \
  --index-file /tmp/git-index-task-$TASK
```

`--scope` is mandatory. The wrapper resets staging, stages only the
declared scope, verifies, then `git commit -F <message-file>`.

### 2.3 Open the PR

```bash
./scripts/git/task_finalize.sh <TASK-ID>
```

Equivalent to:

```bash
git push -u origin task/<TASK-ID>
gh pr create --base dev --head task/<TASK-ID> \
  --title "<TASK-ID>: <subject>" --body-file /tmp/<TASK-ID>-pr-body.md
# merge authority comes from the canonical task contract, see § 2.3.1
```

Merge and **auto-delete of the `task/<TASK-ID>` branch** still happen on
GitHub, but only the canonical supervisor integration runner requests the
merge after CI and the review gate are satisfied.

#### 2.3.1 Review-before-merge gate

`scripts/git/task_review_merge_gate.py` resolves merge authority from
canonical task state alone — the task row in the bound status root plus
the immutable `review_approved` activity record. No label, helper flag,
or PR field can open it.

| Canonical contract | Policy | What the helper does |
|--------------------|--------|----------------------|
| independent reviewer assigned (the normal task) | `review_before_merge` | opens the PR with auto-merge **off** and revokes any auto-merge request found on the head |
| row declares `merge_policy: merge_then_review` **and** requires no independent review | `merge_then_review` | opens the PR with auto-merge **off**; the canonical runner alone evaluates and merges it |
| task row missing, unreadable, or gate error | `review_before_merge` | fail closed: auto-merge is never enabled |

Under `review_before_merge`, the owner first freezes the exact delivery at
handoff. The committed evidence manifest, current base SHA, and required
`MERGE` method become part of the canonical delivery binding. Handoff rejects
an armed auto-merge request or a head which does not contain the current base,
without changing task state:

```bash
AI_NAME=<owner> \
REVIEW_PR=<pr-number> \
REVIEW_HEAD_SHA=<40-hex-head-oid> \
REVIEW_FILE=<task-artifact-contract-relative-evidence-manifest> \
  "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" handoff \
  <TASK-ID> <reviewer> "<ready for exact-head review>"

AI_NAME=<reviewer> \
  "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" approve \
  <TASK-ID> "<review evidence>"
```

`handoff` records the PR number, exact head SHA, expected base (`REVIEW_BASE`,
default `dev`), head branch, current base SHA, `MERGE` requirement, and manifest
path/blob SHA. The path must be authorized by the task's `artifacts` contract
and the blob must be absent from or different on the exact base (or have an
exact matching PR-files change row). PR discovery uses `state=all`; a closed or
merged match is not an artifact-only delivery.

**Pre-review fast checks vs post-approval full CI (2026-12-27 decision, anti-deadlock rule):**
For `dev` pull requests, `.github/workflows/pr-fast-ci.yml` runs only the fast
checks (`Commit trailers`, `Runtime mirror guard`, `PR fast checks`) on every
push before review. Reviewers must verify **only** those fast checks before
calling `ai-status.sh approve` — they must **not** wait for `Smoke acceptance`
or `Service suites` before approving, because waiting on full checks creates a
circular dependency with post-approval CI dispatch. `Smoke acceptance` and
`Service suites` remain **unreported** (never skipped or failing placeholders)
while awaiting review, so GitHub keeps `mergeStateStatus=BLOCKED` and
`scripts/git/auto_integrator.py` keeps the PR in `waiting` (never `ci-red`).
Once `approve` (or `operator-accept`) records the exact-head proof tag,
`scripts/git/github_review_bridge.py` performs a bounded paginated tri-state
check (`dispatched` / `not_dispatched` / `unknown`, failing closed as `unknown`
immediately on truncation, duplicate/no-progress pages, or page cap before
accepting any active/success/cooldown match) and dispatches
`.github/workflows/branch-ci.yml` once per `(pr_number, expected_head_sha)`
(`base_ref=dev`). Lookup failures are treated as `unknown` (never blindly
re-dispatched), active matching runs (`queued`, `in_progress`, `requested`,
`waiting`, `pending`) continue to deduplicate unconditionally regardless of age
(no 90-minute expiry), runs whose terminal state cannot be confirmed fail closed
as `unknown` rather than re-dispatching, and duplicate `approve` replays or
repeated `labeled` events on `delivery:tooling` PRs never double-dispatch. Both
`auto_integrator.py` integration evaluation and its locked pre-merge
`revalidate_before_merge` check verify a confirmed succeeded PR+head-bound
`Branch CI Gate` `workflow_dispatch` run (`PR#<n> <head_sha>`) rather than
trusting commit-SHA status-rollup check names alone, because another PR or a
`push` run sharing the same SHA can leave identically named checks without
testing this PR merged into `dev`. Confirmed not-dispatched runs dispatch once
and wait; active/unknown runs wait without re-dispatching; a confirmed HTTP 422
legacy `branch-ci.yml` schema mismatch (`unexpected inputs provided`, required
legacy `promote_pr_number`, or missing `workflow_dispatch` trigger) returns a
deterministic `incompatible_head` error so `auto_integrator.py` reopens the
source task via `ci-red` (refresh from `dev`, push a new head, re-handoff)
instead of looping on invalid requests while transient errors remain retryable
in `waiting`; and a failed run for
this PR+head blocks via `ci-red`/`final-ci-red` even if another PR left green
rollup checks. On `dev` PR `workflow_dispatch` runs, the least-privilege
`publish-dispatch-status` (`Publish PR full CI status`) job in
`branch-ci.yml` (`permissions: { statuses: write }`, no `actions/checkout`,
gated on `prepare-merge == success`, exact SHA, numeric `pr_number`, and
`base_ref == dev`) posts `Smoke acceptance` and `Service suites` commit
statuses (`StatusContext`, `app_id: 15368`, never posting `success` for
`skipped`/`cancelled` or `failure` for `cancelled`) with 3-attempt retry so
both PR #9399 and the live command runtime observe both required checks in
`statusCheckRollup`. Whatever the rollup says (green, skipped or omitting
`Smoke acceptance` / `Service suites`), both `auto_integrator.py` evaluation
and locked `revalidate_before_merge` strictly verify the latest unique
same-PR/head/attempt `workflow_dispatch` run, required job success (never
`skipped` or `run.conclusion == "success"` alone), merge-tree step proof
(requiring `Classify docs-only change` with merge-tree proof if any core
aggregate leg is skipped), and GitHub mergeable `mergeStateStatus`
(`CLEAN`, `HAS_HOOKS`, or `UNSTABLE`, never `BLOCKED`/`UNKNOWN`/`BEHIND`/`DIRTY`).
A push run, or a dispatch naming another PR on another branch, is ignored when
picking the latest run for this head; any less explicit run keeps the gate
waiting.
Approvals, operator accepts and `delivery:tooling` labels only start the first
full run of a `(pr_number, head_sha)`; replaying them never re-runs a finished
one. Only the integrator retries, under the rules below. A `delivery:tooling` PR
the integrator does not manage is retried with `gh run rerun <run-id>`.
When a dispatched full CI run for the exact PR head completes
with a proven required-job failure on the latest attempt and proven merge tree
(while `Smoke acceptance` / `Service suites` remain unreported in the PR
rollup), `auto_integrator.py` returns the source task once via `ci-red` without
re-dispatching; unproven, running, unknown, other-head, or newer-attempt states
remain `waiting` and never merge. Recovery for a completed failed run is shared
by both gates (`classify_failed_full_ci_run`) and reads Actions jobs, not the PR
rollup. One verdict reads each endpoint once, so a failed read waits instead of
being mixed with a later one:

- **Workflow drift** (the Pin job failed and `branch-ci.yml`, or a path-matched
  `persona-owner-contract.yml`, differs between the head and what merging `dev`
  would produce): return the source task once via `ci-red`.
- **Publication failure only** (every required job passed with merge-tree proof
  and only `Publish PR full CI status` failed): re-run that one job after the
  10-minute cooldown, at most 3 times (run attempt 4), then report `blocked` for
  operator action. If GitHub already reports a mergeable state, the job proof is
  sufficient and nothing is re-run.
- **Unproven failure** (for example a transient Pin or setup error, or a
  `cancelled`, `startup_failure` or `stale` run): dispatch
  again after the cooldown while the head has used fewer than 3 attempts, then
  report `blocked` for operator action. No repair task is opened.
- **Unreadable or unbound evidence**: wait and re-read; no write.

Inside `branch-ci.yml`, the root
`prepare-merge` job validates the open `dev` PR binding (state, base ref, head
ref, head SHA), pins a single `base_sha` and `merge_tree` that all 12
downstream jobs and both docs-only classifiers share even if `dev` advances
mid-run, evaluates the exact 39-path filter migrated from
`.github/workflows/persona-owner-contract.yml` (`scripts/ci_fast_checks.py:PERSONA_OWNER_CONTRACT_PATHS`)
against the PR's merged-tree diff (`base_tip..HEAD`), and compares the git tree
entry `(mode, blob_oid)` of `.github/workflows/branch-ci.yml` (and, when
path-matched, `.github/workflows/persona-owner-contract.yml`) at `head_sha`
against the merged tree (`HEAD`).
When matched, `branch-ci.yml` invokes `.github/workflows/persona-owner-contract.yml`
via `workflow_call` on the exact same pinned merged tree, and `Service suites`
requires that job to succeed (failure, cancellation, or skip fails closed).
Because GitHub Actions loads the workflow definition from the dispatched PR head
ref, if `dev` updated `.github/workflows/branch-ci.yml` (or, for a matched PR,
`.github/workflows/persona-owner-contract.yml`) independently,
`prepare-merge` fails closed (causing downstream legs to skip and the required
`Service suites` aggregator to fail closed) so the stale head workflow cannot
turn green, and `auto_integrator.py` reopens the task via `ci-red` so the owner
refreshes from `origin/dev`, pushes a new head, and re-hands off for independent
review. If `dev` modified only other files, `head_blob == merged_blob` and the
full suite runs normally on the merged tree. PR dispatches run in isolated `pr-<pr_number>-<expected_head_sha>`
concurrency groups with `cancel-in-progress: false`, and `push` runs are
isolated by `github.event_name` so PR dispatches can never cancel a push run
sharing the same ref (such as `hotfix/**`). If dispatch fails genuinely, the
bridge surfaces `full_ci_dispatch_error` and `auto_integrator.py` retries
visibly while staying in `waiting`. Pushing a
new commit after approval invalidates the exact-head approval and requires a
fresh review and full CI run. To run full CI manually before review on an exact
head:

```bash
gh workflow run branch-ci.yml --ref <task-branch> \
  -f expected_head_sha=<40-hex-head-sha> \
  -f pr_number=<pr-number> \
  -f base_ref=dev
```

**First-introduction rollout note:** Before PR #9399 merges and the command
runtime is promoted past `4ae1b11f63`, the active command runtime's review
bridge only dispatches `canonical-review-gate.yml`. For PR #9399 itself, trigger
the full suite once on its exact approved head with the manual command above
after independent review approval. Once PR #9399 merges and the command runtime
is promoted, automatic post-approval dispatch and integrator retry are active
for all subsequent PRs.

`approve` consumes the frozen
binding and cannot replace it.
It also revalidates the current base: if `dev` advanced to a commit the exact
head does not already contain, the owner refreshes and re-hands off before a
review can be approved. Approval/reviewer-reopen GitHub writes run from a
canonical pending intent outside the TaskStore lock; the same nonce is replayed
after a crash, and every competing task mutation or dispatch remains fenced
until finalization. The approval bridge accepts only an `OPEN` second snapshot;
`MERGED` is handled only by explicit reconciliation. The gate compares the
approved identity against the PR standing at merge time.

No owner or reviewer merge command follows approval. The scheduled canonical
supervisor integration runner discovers the approved row and performs the
locked merge pass.

For a contract that genuinely permits `merge_then_review`, the same runner
discovers the active `in_progress`/`review` row without fabricating a
`review_approved` event. It resolves the canonical policy again against the
live PR before it can merge; assigning an independent reviewer converts the
row back to the gated review-before-merge path.

The integrator merges only the exact head the assigned reviewer approved
(synchronous `PUT /repos/<owner>/<repo>/pulls/<n>/merge` with `sha=<oid>`),
accepts only `merged: true`, never enables auto-merge, and
never force-pushes a rebase over the reviewed head. Reviewer rejection, a
head change after approval, a head *replaced* with an older commit, an
approval by anyone other than the assigned reviewer, missing canonical
state, and two open PRs on one task branch all fail closed.

Six further rules come from the 2026-07-26 live regressions on PRs #4201,
#4217, #4222, #4225, #4226, #4227 and #4230:

- **Every entry point, not just `--auto`.** #4217 landed through a plain
  `gh pr merge` with no auto-merge request at all. Merge authority is denied
  from canonical task state regardless of which GitHub call would perform
  the merge.
- **Green CI is not review.** #4230 merged with all three required checks
  `SUCCESS` and `reviewDecision` empty. CI proves the delivery builds; the
  canonical `review_approved` record from the assigned reviewer is the only
  thing that proves it was reviewed.
- **An auto-merge request is itself the grant.** #4222 enabled auto-merge
  and merged 67 seconds later. Enabling it is what the gate refuses; waiting
  until merge time is too late.
- **A stale base is not protection.** PR #4201 sat `BEHIND` with auto-merge
  armed and no approval; it would have merged the moment the base caught up.
  The integrator revokes a standing request on any gated PR immediately after
  the gate decision, before the CI and merge-state probes, so a PR that
  resolves to `blocked` or `waiting` cannot keep one.
- **An auto-merge request must never outlive its head.** #4227 enabled
  auto-merge at 23:10:54Z, the head moved at 23:13:21Z, and GitHub merged
  that newer head at 23:14:41Z. A gated PR therefore has any standing
  auto-merge request revoked before its exact-head merge, and an approved
  head is refused outright while a request that predates it is still armed.
- **Every revocation attempt is read back.** The
  `gh pr merge --disable-auto` exit status is not merge authority: zero can
  leave the server-side grant armed, while nonzero can race with another actor
  that already turned it off. The integrator re-reads `autoMergeRequest` after
  every attempted revocation and blocks before emitting any merge call when
  that read is unavailable or still armed — including on the approved path.
- **Risk and payload claims waive nothing.** #4227 was Stage-1
  docs-and-evidence only with the live swap still blocked. A `risk`,
  `payload`, `docs_only`, or `review_waived` field on the task row is
  recorded in the decision as an *ignored* claim; it never changes the
  policy.

All Pantheon agents push through one GitHub account, so a GitHub approving
review, the identity that pressed merge, and the identity that enabled
auto-merge prove nothing about independent review. Only the canonical
reviewer's `review_approved` record does. An explicit `do not merge` /
`changes required` note in the activity audit revokes a standing approval,
the same as a `reopen` or `blocker`.

`task_finalize.sh` and `safe_pr.sh` only push/open PRs and revoke stale grants;
`auto_integrator.py` is the sole task merge entry point. The gate covers its
merge and any auto-merge finalization. At the GitHub layer, branch protection on
both `pantheon` `dev` and `execute-plans` `dev` requires a green
`Pantheon canonical review gate` status check posted by the GitHub Actions
workflow (`app_id: 15368`), so GitHub refuses a merge into either `dev` branch
without that green gate; a holder of the shared `ajoe734` GitHub credential can
still deliberately push a proof tag or add the `delivery:tooling` label, and
only a separate review identity (`review_gate.github_review_identity: "independent"`)
closes that (see § 7.2). No Pantheon tooling grants merge authority without
canonical approval, and the canonical state at merge time stays auditable.

### 2.4 Lifetime guarantee

A `task/<TASK-ID>` PR should reach merge within 24 h. A task PR that
lingers > 24 h with no merge is a process violation and chair-review
surfaces it as a Finding.

### 2.5 Preemption anchors

Uncommitted worktree diffs are not durable collaboration state. Before a
worker is reassigned, interrupted, or asked to switch tasks, any
non-trivial diff must either be committed on its `task/<TASK-ID>` branch
or explicitly marked disposable in the handoff / activity note.

High-fragility surfaces must not live as session-only work:

- docs that change canonical process or product truth
- `.orchestrator/skills/*` and other skill instructions
- config and workflow files
- supervisor dispatch / routing contact points, especially
  `.orchestrator/supervisor.py`

For these surfaces, open a task branch first and create an anchor commit
as soon as the design intent is clear, even if a follow-up commit will
polish the wording or finish tests. The anchor commit must still obey
the normal subject, trailer, scope, and generated-file gates. Its commit
message should name the owned layer and any boundary it intentionally
does not change, for example:

```text
<TASK-ID>: anchor supervisor routing boundary

Touches .orchestrator/supervisor.py dispatch-slot routing only.
Does not change chair-review reassignment semantics.

LLM-Agent: Codex
Task-ID: <TASK-ID>
Reviewer: Claude
```

If `dev` advances before the work is ready to merge, rebase or merge the
task branch as a committed patch. `git stash pop` is a last-resort
recovery tool for disposable local state, not the normal path for
preserving design work across mainline movement.

Pantheon implementation:

- worker wakeup messages render the expected branch from
  `branch_workflow.task_branch_prefix` and `branch_workflow.dev_branch`
  rather than hard-coding lane-owned branch names
- `.orchestrator/skills/worker-anchor-commit.md` defines the mid-task
  anchor procedure and commit message shape
- `.orchestrator/skills/task-closeout-finalization.md` defines how
  final closeout handles prior anchor commits and unrelated dirty files
- `worker_worktrees` leases a separate git worktree per execution task
  and launches auto workers from that isolated cwd while routing
  `ai-status.sh` updates back to the supervisor root with
  `PANTHEON_STATUS_ROOT`
- `coordination.repositories.<id>.local_path` continues to own each worker
  source checkout. Promotion separately renders an explicit
  `integration_path` pointing at a versioned, clean, standalone writable clone
  used by the merge owner. Operator handoff admission also reads the Pantheon
  clone and may fetch one PR head by SHA, adding only the objects the clone
  lacks without moving any ref. Pantheon and `execute_plans` each receive their
  own clone; status/activity paths are never inferred as Git source roots
- before each dispatch cycle, Worker Manager fetches each selected
  repository's `origin/<default_branch>` once, resolves one exact SHA, and
  records that SHA on every worker lease created in the cycle. A reused task
  branch may only fast-forward to that pinned SHA; divergent work is preserved
  with its base relation recorded, while dirty work blocks dispatch rather
  than being merged or reset
- `worker_tree_guard` may be enabled in warn or block mode to detect
  dirty high-fragility surfaces inside the task worktree before
  dispatch; it is disabled by default and does not auto-restore state
  files

If a downstream repo keeps a separate `branch-strategy.md`, mirror this
section there. In Pantheon, this document is the canonical branch
strategy.

---

## 3. Hourly Publish

`nightly-publish-cut.yml` runs hourly at :00 UTC and:

1. Compares `origin/dev` HEAD against the latest `release/v*` tag.
2. If `dev` advanced (new task PRs merged since last cut):
   - Runs `scripts/release_branch_discipline.py version`.
   - Reads `.orchestrator/release-state.json`; in current `per_task` mode,
     `ai-status.json.wave_state` is legacy read-only state and does not gate
     publish cuts.
   - Creates `publish/v<YYYY>.<MM>.<DD>.<N>` from `origin/dev` HEAD.
   - Pushes the branch.
   - Tags `release/v<YYYY>.<MM>.<DD>.<N>` (annotated).
   - Does **not** dispatch a deployment. A publish snapshot is an immutable
     promotion input, not proof that the exact Pantheon/execute-plans pair is
     admitted for dev. The independent dev-pair job invokes the existing
     exact-pair deployment workflow only after both dev tips pass CI.
3. If `dev` has not advanced, the snapshot job no-ops. The dev-pair job still
   checks both repositories and hosted identities, so frontend-only updates do
   not depend on another backend publish cut. A pair whose latest deployment
   attempt failed is not dispatched again; the next merge on either tip is.
4. Dev releases are serialized, preserve the accepted persistent frontend
   profile, and finish their admitted pair even if newer commits arrive. See
   `docs/deployment/nonprod-ci-cd.md` for outcome and rollback semantics.

### 3.1 Version format `vYYYY.MM.DD.N`

| Segment | Meaning                                 | Example       |
|---------|-----------------------------------------|---------------|
| `YYYY`  | Calendar year                           | `2026`        |
| `MM`    | Month (zero-padded)                     | `06`          |
| `DD`    | Day of month (zero-padded)              | `09`          |
| `N`     | Same-day patch slot, starting at 0      | `0`           |

Examples:
- `v2026.06.09.0` — first publish cut on 2026-06-09
- `v2026.06.09.1` — second publish cut on 2026-06-09

### 3.2 Manual cut

```bash
./scripts/git/nightly_publish.sh now
```

Use only when a publish must happen between cron runs (e.g. hotfix
landed and you want a fresh release tag immediately).

### 3.3 Publish snapshots are immutable

After cut, **never push commits onto a `publish/v*` branch**. To patch,
merge the hotfix through the normal path, then cut a fresh daily publish
snapshot once release discipline passes (§ 6).

---

## 4. Promote to Master

The existing `publish-promote.yml` workflow runs hourly and on every
`release/v*` push. It:

1. Discovers `release/v*` tags older than `promote.soak_days` (default
   `1`) and not yet on master (via `merge-base --is-ancestor`).
2. For each eligible candidate, opens `promote/<v>` PR into master.
3. Calls `gh pr merge promote/<v> --auto --merge`.
4. Branch protection holds the PR until status checks (§ 7.1) turn
   green; GitHub auto-merges and tags `prod/<v>` via `master-release.yml`.

### 4.1 Soak window

`soak_days = 1`: each publish snapshot lives on the dev VM for at least
24 hours before its promote PR opens. This is the window in which
`regression/<v>` issue labels can block promotion.

If a release was cut at 03:00 UTC Monday, its promote PR opens earliest
03:00 UTC Tuesday (next hourly cron pickup after the soak passes).

### 4.2 Blocking a promote

Open a GitHub issue with label `regression/v<YYYY>.<MM>.<DD>.<N>` (or any
configured `block_labels`). `publish-promote.yml` skips that candidate
until the label is removed.

### 4.3 No direct push to master

Branch protection enforces PR + 3 required status checks. There is no
operator path that bypasses this — all master entries are PR merges.

---

## 5. Commit Conventions

### 5.1 Subject

Format: `<TASK-ID>: <imperative summary>`, ≤ 70 chars.

Examples:
- `EP5-FOO-001: implement adapter for foo service`
- `MGMT-BROKER-002: use Shioaji venv for supervisor restart`

Exempt subjects (trailer check skipped):
- `Merge ` / `Revert ` / `fixup!` / `squash!` / `Initial commit`
- `promote:` / `hotfix:` / `publish:` (system actors)
- `OPS-GIT-WORKFLOW-` / `OPS-GIT-REDESIGN-` / `OPS-DOC-` / `OPS-REBASE-`

### 5.2 Required trailers

Enforced by `.githooks/commit-msg` via `scripts/git/check_commit_trailers.py`:

```
LLM-Agent: <Claude | Claude2 | Codex | Codex2 | Gemini | Gemini2 | Copilot | Qwen>
Task-ID: <task-id>
Reviewer: <name, must differ from LLM-Agent>
```

Operator-authorized development-tooling delivery does not require the product
`Reviewer` trailer. It still requires a valid subject, `LLM-Agent`, `Task-ID`
and actual validation; a supplied reviewer must still be independent.

Branch CI uses `check_commit_trailers.py --delivery-class auto` for **both PR
and push** events. Each non-merge commit is classified using the single
`docs/02-architecture/component-boundary.yaml` manifest and
`scripts/component_boundary.py`. A tooling exemption requires nonempty,
fully mapped changes with no product-runtime path. Product, mixed, unknown or
empty changes retain the product trailer requirements. Renames include both
source and destination, and later reversions cannot hide earlier product
changes in the range. Missing/unreadable classification evidence fails closed.

The `delivery:tooling` PR label records the explicit tooling delivery intent;
it is not a substitute for source classification and cannot make a product
commit pass the tooling trailer rules. Existing canonical review and execution
authorization remain separate. For pre-commit message validation, use the
explicit `product` or operator-authorized `tooling` class; `auto` requires a
committed `--range` or `--rev` to inspect.

(The legacy `Wave:` trailer is **dropped** in the new model. The
trailer check tolerates legacy commits that carry it but does not
require it on new commits.)

For Pantheon pull-request delivery, owner handoff admission invokes the same
range checker on the frozen `base_sha..head_sha` range with merge commits
skipped and `--delivery-class auto`. When the frozen head commit is absent from
the resolved repository root (the operator integration clone never fetches task
branches), it is first fetched by SHA from `origin` (`git fetch --quiet origin
<head_sha>`), which adds objects and `FETCH_HEAD` and moves no ref, `HEAD` or
worktree; the range check itself is unchanged. Any failure rejects handoff before review
state changes and identifies the offending commit and rule; repair the commit
through `scripts/git/worker_commit.py` and submit a new exact-head handoff.
Cross-repository deliveries do not run Pantheon's local Git checker.

### 5.3 Optional trailers

- `Verified: <command summary>` — required when tests / checks ran.
- `Hotfix: yes` — required on hotfix-path commits.
- `Cross-Dir: yes` — required when a single commit intentionally spans
  more than 3 top-level directories. (See § 5.4 scope guard.)

### 5.4 Staging discipline (Shared-Index footgun)

Pantheon's autoworkers and chair share one worktree, hence one
`.git/index`. The 2026-05-16 sweep-in incident (`e06f5cf2`) showed that
a stalled `git commit` leaves files staged for the next process to
absorb. Defenses:

1. **`scripts/git/worker_commit.py`** is the mandatory commit path for
   autoworkers. It `git restore --staged --` first, stages only the
   declared `--scope`, verifies, then commits. With `--index-file` it
   uses a private staging index so workers cannot collide even on
   concurrent edits.
2. **`scripts/git/check_commit_scope.py`** runs from the `commit-msg`
   hook. It reads the `Task-ID` trailer, looks up
   `.orchestrator/task-briefs/<id>.md` for a `scope:` block, and aborts
   if any staged file is outside the declared scope. If no manifest
   exists it falls back to a heuristic: > 3 top-level directories
   without a `Cross-Dir: yes` trailer is rejected.

### 5.5 Forbidden

- `--amend` on a commit that has been pushed.
- `--no-verify` / `--no-gpg-sign` (unless explicit chair-review note).
- empty commits — they jam Pantheon's rebase loop.
- staging `ai-activity-log.jsonl`, `dashboard-bundle.json`, or
  `docs-site/*` — `.githooks/pre-commit` rejects them.
- routine `--force` / `--mirror` / `--all` / `--delete` push.

---

## 6. Hotfix Path

```
master      ← PR (auto-merge after CI) ←┐
                                         hotfix/<topic>
dev         ← PR (auto-merge after CI) ←┘
```

```bash
TOPIC=login-redirect
HOTFIX=hotfix/$TOPIC

git fetch origin master
git checkout -B $HOTFIX origin/master
# … fix … commit with `Hotfix: yes` trailer (use worker_commit.py)
git push -u origin $HOTFIX

# Open two PRs — one to master, one to dev
gh pr create --base master --head $HOTFIX --label auto-merge,hotfix \
  --title "hotfix: $TOPIC" --body-file /tmp/hotfix-body.md
gh pr merge $HOTFIX --auto --merge

gh pr create --base dev --head $HOTFIX --label auto-merge,hotfix \
  --title "hotfix: $TOPIC (dev sync)" --body-file /tmp/hotfix-dev-body.md
gh pr merge $HOTFIX --auto --merge
```

Once both PRs merge, the `hotfix/<topic>` branch is auto-deleted. The
next nightly publish cut picks up the dev side; if the hotfix must ship
immediately, manually `./scripts/git/nightly_publish.sh now` after the
master merge.

---

## 7. CI Gates and Branch Protection

### 7.1 Required status checks

Provided by `.github/workflows/pr-fast-ci.yml`, `.github/workflows/branch-ci.yml`, and `.github/workflows/canonical-review-gate.yml` (all bound to GitHub Actions `app_id: 15368` in branch protection; no branch protection change):

| Status check name                | Source workflow / job                               | Enforced on     | When it runs & what it does                                                                |
|----------------------------------|-----------------------------------------------------|-----------------|--------------------------------------------------------------------------------------------|
| `Commit trailers`                | `pr-fast-ci.yml` (`dev` PRs) / `branch-ci.yml` (`trailers`) | `dev`, `master` | Runs on every `dev` PR push (fast) and on `master`/push/full dispatch; enforce subject prefix + LLM-Agent / Task-ID / Reviewer |
| `Runtime mirror guard`           | `pr-fast-ci.yml` (`dev` PRs) / `branch-ci.yml` (`generated-files`) | `dev`, `master` | Runs on every `dev` PR push (fast) and on `master`/push/full dispatch; reject generated files / diff budget / embedded FE mirror |
| `PR fast checks` (advisory)      | `pr-fast-ci.yml` (`fast-checks`)                    | `dev` PRs (pre-review) | Syntax & duplicate-key checks on added/modified `.py`, `.yml`/`.yaml`, `.json`, and `.sh` files |
| `Smoke acceptance`               | `branch-ci.yml` (`smoke`)                           | `dev`, `master` | Runs once after approval on `dev` PRs (via `workflow_dispatch` merging into live `origin/dev`), on `master` PRs, and on every `dev`/`master`/`publish/**`/`hotfix/**` push; unreported before approval |
| `Service suites`                 | `branch-ci.yml` (`service-suites`)                  | `dev`           | Runs once after approval on `dev` PRs and on every push; aggregates all 8 legs (`service-suites-*`, `test-inventory-guard`, `test-sweep`, `packaging`, `research-suite`) plus `persona-owner-contract` (`workflow_call`) when any of its 39 paths match; unreported before approval |
| `Pantheon canonical review gate` | `canonical-review-gate.yml` (`gate`)                | `dev`           | Verify exact-head `approve` / `operator-accept` proof tag (`reopen` absent) or `delivery:tooling` |

### 7.2 Branch protection on origin

Verified via `gh api repos/ajoe734/{pantheon,execute-plans}/branches/{dev,master,main}/protection` on 2026-11-09 (`docs/deployment/evidence/OPS-REVIEW-GATE-PROTECTION-DOCS-20261109/evidence.json`):

| Branch     | Require PR (`required_pull_request_reviews`) | Required Approvals | Required status checks (all `app_id: 15368`)                                                                                      | Up-to-date base (`strict`) | Admin enforcement (`enforce_admins`) | Force push | Delete |
|------------|----------------------------------------------|--------------------|-----------------------------------------------------------------------------------------------------------------------------------|----------------------------|--------------------------------------|------------|--------|
| `master`   | Enforced (`required_pull_request_reviews` present) | `0`          | 3 (`Commit trailers`, `Runtime mirror guard`, `Smoke acceptance`)                                                                 | Enforced (`true`)          | Off (`false`)                        | blocked    | blocked|
| `dev`      | Not enforced (no pull-request review rule)   | `0`                | 5 (`Commit trailers`, `Runtime mirror guard`, `Smoke acceptance`, `Service suites`, `Pantheon canonical review gate`)             | Not enforced (`false`)     | On (`true`)                          | blocked    | blocked|
| `task/*`   | n/a                                          | `0`                | runs on PR but branch itself is unprotected                                                                                       | n/a                        | n/a                                  | allowed    | allowed (auto-deleted on merge) |
| `publish/*`| n/a                                          | `0`                | runs                                                                                                                              | n/a                        | n/a                                  | blocked    | blocked|
| `hotfix/*` | n/a                                          | `0`                | runs (enforced by target branch `dev` / `master`)                                                                                 | n/a                        | n/a                                  | allowed    | allowed (auto-deleted on merge) |

GitHub *branch protection* approvals required: **0** on both `master` and `dev` (`master` enforces a pull request rule with `required_approving_review_count: 0`, `strict: true`, and `enforce_admins.enabled: false`; `dev` has no `required_pull_request_reviews` rule, `strict: false`, and `enforce_admins.enabled: true`, with `Pantheon canonical review gate` added on `2026-11-09T13:26:52Z`). In `ajoe734/execute-plans`, `dev` requires 4 checks (`Commit trailers`, `Generated files guard`, `Component merge gate`, `Pantheon canonical review gate` — gate added `2026-11-09T23:36:52Z`) all bound to `app_id: 15368` (GitHub Actions) and `main` requires 3 checks (`Commit trailers`, `Generated files guard`, `Smoke acceptance`) all bound to `app_id: 15368`, both with `strict: true`, pull request required (`required_pull_request_reviews`) with `0` approvals, and `enforce_admins.enabled: false`. `master` (`ajoe734/pantheon`) and `main` (`ajoe734/execute-plans`) do not require `Pantheon canonical review gate` because promote pull requests do not run the gate workflow.

Independent review is enforced by the canonical review-before-merge gate (§ 2.3.1) together with the GitHub Actions review-proof gate: a task PR whose canonical row assigns an independent reviewer gets no auto-merge and is merged by `scripts/git/auto_integrator.py` only at the exact head that reviewer approved in TaskStore, after the `Pantheon canonical review gate` check posted by `canonical-review-gate.yml` turns green.

#### Operator Decisions (2026-09-08, 2026-11-07, 2026-11-08, & 2026-11-09), Shared Identity Mode, Rollback Order, and Residual Risk

- **Historical 2026-09-08 & 2026-11-07 context (`OPS-GITHUB-REVIEW-GATE-001` / `OPS-REVIEW-BRIDGE-POLICY-ALIGNMENT-001` / `OPS-REVIEW-GATE-QUIET-20261107`, superseded 2026-11-08)**: `OPS-REVIEW-PROOF-001` removed the fallback when GitHub refused self-approval (`422 Can not approve your own pull request`), so the operator temporarily disabled the bridge in `.orchestrator/config.json` while workers shared the `ajoe734` GitHub account, and `OPS-REVIEW-GATE-QUIET-20261107` updated `scripts/git/canonical_review_gate_ci.py` to emit a notice and exit `0` whenever the flag is `false`.
- **Live shared identity mode (`OPS-REVIEW-GATE-SHARED-IDENTITY-20261108`, live since runtime `30ae728a8` on `2026-11-08T12:50Z`)**: `.orchestrator/config.json` sets `review_gate.github_review_bridge_required: true`, sets `review_gate.github_review_identity: "shared"`, and includes `"Pantheon canonical review gate"` in `branch_workflow.task_pr.required_status_checks`. Under `github_review_identity: "shared"`, `scripts/git/github_review_bridge.py` records both `approve` and `reopen` decisions as a `COMMENT` pull request review (`event: "COMMENT"`, matched review state `"COMMENTED"`) on the exact PR head carrying the `<!-- pantheon-review-bridge ... -->` marker, never submits an `APPROVE` or `REQUEST_CHANGES` review, and then pushes the `refs/tags/pantheon-review/<decision>/<head_sha>` proof tag and dispatches `.github/workflows/canonical-review-gate.yml` (the sole issuer of the `Pantheon canonical review gate` commit status). When a PR is approved in TaskStore by an assigned reviewer distinct from the owner and no `approve`, `operator-accept`, or `reopen` tag exists yet for that exact head, `scripts/git/auto_integrator.py` self-heals by publishing the approve proof through the bridge, dispatching the workflow, and waiting instead of opening a `ci-red` unblock task.
- **Branch protection enforcement (`OPS-REVIEW-GATE-PROTECTION-DOCS-20261109`, live 2026-11-09)**: After verifying that every Pantheon merge since `2026-11-08T12:50Z` carried a `COMMENT` review, an `approve` tag, and a green gate from `github-actions[bot]`, the coordinator added `Pantheon canonical review gate` (bound to GitHub Actions `app_id: 15368`) to GitHub branch protection on `pantheon` `dev` (`2026-11-09T13:26:52Z`) and `execute-plans` `dev` (`2026-11-09T23:36:52Z`). `master` (`pantheon`) and `main` (`execute-plans`) do not require `Pantheon canonical review gate` because promote pull requests do not run the gate workflow.
- **Rollback order**: To roll back, remove `Pantheon canonical review gate` from branch protection in **both** repositories (`ajoe734/pantheon` `dev` and `ajoe734/execute-plans` `dev`) **before** setting `review_gate.github_review_bridge_required` to `false` (and removing `"Pantheon canonical review gate"` from `branch_workflow.task_pr.required_status_checks`) and promoting the runtime, because the verifier (`scripts/git/canonical_review_gate_ci.py`) stops publishing once the flag is `false` and every merge into `dev` would then be blocked.
- **Operator-directed direct deliveries**: Operator-directed direct deliveries require a `task/<TASK-ID>` branch with an operator acceptance proof tag (`refs/tags/pantheon-review/operator-accept/<head_sha>` via `operator-accept`, or a mechanical `delivery:tooling` PR for eligible tooling-only changes) because GitHub now rejects a merge into either `dev` branch without a green `Pantheon canonical review gate`.
- **Residual risk under the shared GitHub credential**: GitHub now refuses a merge into either `dev` branch (`pantheon` `dev` or `execute-plans` `dev`) without a green `Pantheon canonical review gate` status posted by the GitHub Actions workflow (`app_id: 15368`, `github-actions[bot]`). However, a holder of the shared `ajoe734` GitHub credential can still deliberately push a `refs/tags/pantheon-review/*` proof tag or add the `delivery:tooling` label directly on GitHub; only a separate review identity (`review_gate.github_review_identity: "independent"`) closes that.

### 7.3 Pull-Request Runner Load Budget and Job Triggers

To prevent pull-request CI from saturating GitHub-hosted runners and starving `dev` Root deployment jobs (without adding self-hosted runners or new branch-protection gates), CI jobs in `.github/workflows/branch-ci.yml` and `.github/workflows/stage-0-ci.yml` are split by trigger. A `dev` pull request runs the same Branch CI job set as a `dev` push apart from the docs-only skip (a markdown-only pull request that `scripts/ci_docs_only_change.py` answers `true` for).

| Trigger scope | Workflow / jobs | Why & where coverage stays visible |
|---|---|---|
| **Every `dev` pull request (required)** | `branch-ci.yml`: `Commit trailers`, `Runtime mirror guard`, `Smoke acceptance`, `Service suites` and all 8 of its legs (`service-suites-postgres`, `service-suites-heavy`, `service-suites-runtime`, `service-suites-misc`, `test-inventory-guard`, `test-sweep`, `packaging`, `research-suite`), plus `canonical-review-gate.yml` (`Pantheon canonical review gate`) | Enforced by `dev` branch protection with unchanged check names. `Python packaging provision` and `Research suite` (which builds an isolated QuantLib/mlflow/vectorbt venv, ~10 min per run) block the merge through `Service suites` and run in parallel with `Smoke acceptance`. `test-sweep` runs the exact same subtraction-selected test files (`scripts/ci_test_inventory.py`) across 2 shards using directory-grouped batching (`--batch-size 10`, `--jobs 4`), per-file isolation for stateful/heavy files, and automatic per-file fallback on batch failure or timeout. `service-suites-{postgres,heavy,runtime,misc}` and `smoke` standalone service suites run independent service-directory pytest processes concurrently with per-suite isolated `TMPDIR`, data-dir env vars, and dedicated Postgres databases (`-p no:cacheprovider`). |
| **Nightly schedule (`17 3 * * *` on `dev`), promote/manual `workflow_dispatch`, and non-dev PRs (`master`, `main`, `backend-dev-publish-20260429`)** | `stage-0-ci.yml`: `Discover changed stage-0 targets`, `Run baseline stage-0 gate`, `Plan in-image import smoke`, `Import smoke <image_id>`, plus the non-dev-only `Verify changed services`, `Docker build dry run`, and `Dependency review` | None of these jobs are required on `dev`. `discover` and `baseline` duplicate `branch-ci.yml:smoke` (`scripts/run-acceptance.sh smoke`), and the 41-image `Import smoke` matrix generated >18,000 PR jobs per week. Full 44-image coverage stays visible on the `dev` commit via the nightly `17 3 * * *` schedule and runs on every promote `workflow_dispatch` before `master`. |

- **7-day job inventory and runner-budget calculations:** `docs/deployment/evidence/CI-PR-RUNNER-LOAD-BUDGET-20261201/ci-job-inventory.json` and `docs/deployment/evidence/CI-PR-RUNNER-LOAD-BUDGET-20261201/evidence.json`
- **Workflow and sweep guard tests:** `scripts/test_branch_ci_gate_selection.py`, `scripts/test_ci_stage0.py`, and `scripts/test_ci_test_inventory.py`

#### 2026-12-27 Operator Decision: Fast Checks Before Review, Full Suite Once After Approval (`CI-FAST-BEFORE-REVIEW-FULL-AFTER-APPROVAL-20261227`)

The 2026-12-09 WP1.6 operator decision ("PR 跑全套＋merge queue", recorded above and in `docs/operations/problem-register.md`) remains preserved for history. Under the 2026-12-27 operator decision, **every `dev` PR still runs the exact same full suite before merge** (with unchanged tests, assertions, timeouts, and branch protection) — only the **timing** changes so pre-review pushes do not burn shared hosted-runner capacity:

1. **Before review (every `dev` PR push):** `.github/workflows/pr-fast-ci.yml` runs `Commit trailers`, `Runtime mirror guard`, and `PR fast checks` (`scripts/ci_fast_checks.py`). `Smoke acceptance` and `Service suites` are intentionally omitted (not skipped or failing placeholders) so GitHub blocks merging until full CI passes and `auto_integrator.py` waits instead of reopening approved PRs as `ci-red`. Reviewers check fast checks only before approving (§ 2.3.1).
2. **After approval (once per `(pr_number, head_sha)`):** `scripts/git/github_review_bridge.py` (`approve` / `operator-accept`) checks tri-state dispatch status and dispatches `.github/workflows/branch-ci.yml` (`expected_head_sha`, `pr_number`, `base_ref=dev`) once; `canonical-review-gate.yml` calls `github_review_bridge.py dispatch-full-ci` for `delivery:tooling` `dev` PRs so repeated `labeled` events never double-dispatch. Before merging, `auto_integrator.py` (in both `integrate_candidate` and the locked `revalidate_before_merge` check) requires a confirmed succeeded PR+head-bound `Branch CI Gate` `workflow_dispatch` run (`PR#<n> <head_sha>`) and never treats commit-SHA rollup checks from another PR or a `push` run as proof that this PR was tested merged into `dev`. The root `prepare-merge` job validates the open `dev` PR binding, pins a single `base_sha` and `merge_tree` shared by all 12 downstream jobs and both docs-only classifiers, matching GitHub's `pull_request` merge-ref semantics even if `dev` advances mid-run, checks the exact 39-path filter migrated from `.github/workflows/persona-owner-contract.yml` (`scripts/ci_fast_checks.py:PERSONA_OWNER_CONTRACT_PATHS`) against `base_tip..HEAD` so `branch-ci.yml` calls `persona-owner-contract.yml` via `workflow_call` on the pinned merged tree (required by `Service suites` when matched; manual `workflow_dispatch` preserved), and verifies `.github/workflows/branch-ci.yml` (and, when matched, `.github/workflows/persona-owner-contract.yml`) blob parity (`(mode, blob_oid)`) between `head_sha` and the merged tree. If `dev` changed only non-workflow files, the full suite runs normally; if `dev` modified `.github/workflows/branch-ci.yml` (or, for a matched PR, `.github/workflows/persona-owner-contract.yml`), `prepare-merge` and `Service suites` fail closed so the stale head workflow loaded by GitHub Actions cannot pass green, and `auto_integrator.py` reopens the task (`ci-red`) for branch refresh and re-review. PR dispatches use isolated `pr-<pr_number>-<expected_head_sha>` concurrency groups with `cancel-in-progress: false`, and `push` runs are isolated by `github.event_name`. If lookup fails or is truncated (`unknown`), callers wait without re-dispatching; active matching runs (`queued`, `in_progress`, `requested`, `waiting`, `pending`) continue to deduplicate unconditionally regardless of age (no 90-minute expiry), and runs whose terminal state cannot be confirmed fail closed as `unknown` rather than re-dispatching; if a dispatch returns a confirmed HTTP 422 legacy `branch-ci.yml` schema mismatch (`unexpected inputs provided`, required legacy `promote_pr_number`, or missing `workflow_dispatch` trigger), `auto_integrator.py` reopens the source task via `ci-red` to refresh from `dev` and re-handoff instead of looping; if a genuine transient POST fails, the bridge records `full_ci_dispatch_error` and `auto_integrator.py` retries visibly while staying in `waiting`. Both merge gates also wait (no `ci-red`, no new dispatch) when the only red checks are `Smoke acceptance` / `Service suites` commit statuses published by a dispatched run and the latest attempt for this PR head is running or cannot prove them (a passed run that only failed to publish still reruns the publication job), and they wait while `mergeStateStatus` is `UNKNOWN`.
3. **Unchanged paths:** `dev`, `master`, `publish/**`, and `hotfix/**` push CI (including the green-commit deploy trigger), `master` PR CI, promote `workflow_dispatch`, and all 5 required status checks in `dev` branch protection remain unchanged. Manual pre-review full CI remains available via `gh workflow run branch-ci.yml --ref <branch> -f expected_head_sha=<sha> -f pr_number=<n> -f base_ref=dev`.

**Inventory of all `.github/workflows/*.yml` with `pull_request` triggers (audited 2026-12-27):**

| Workflow | `pull_request` scope | Disposition |
|---|---|---|
| `pr-fast-ci.yml` | `branches: [dev]` (all paths) | New pre-review fast checks (`Commit trailers`, `Runtime mirror guard`, `PR fast checks`) |
| `branch-ci.yml` | `branches: [master]` (plus `push` on `dev`/`master`/`publish/**`/`hotfix/**` and `workflow_dispatch`) | Moved `dev` PRs to post-approval exact-head `workflow_dispatch` |
| `canonical-review-gate.yml` | `branches: [dev, master]` | Kept (lightweight 1-API-call gate; also dispatches `branch-ci.yml` for `delivery:tooling` `dev` PRs) |
| `persona-owner-contract.yml` | `workflow_call` (from `branch-ci.yml` on matched 39 paths) + `workflow_dispatch` | Moved `dev` `pull_request` trigger (39 path filters) to post-approval `workflow_call` on the pinned merged tree, gated by `Service suites`; manual `workflow_dispatch` preserved |
| `dependency-alert-reachability.yml` | all branches (7 path filters) | Unchanged (security reachability on research reqs/Dockerfile/compose changes) |
| `stage-0-ci.yml` | `branches: [backend-dev-publish-20260429, master, main]` | Unchanged (already off `dev` PRs; nightly `17 3 * * *`) |
| `bff-route-diff.yml`, `gh-actions.yml`, `regression-tests.yml`, `research-regression-tests.yml`, `syntax-tests.yml` | `branches: [backend-dev-publish-20260429, master, main]` | Unchanged (not triggered on `dev` PRs) |
| `p0-bridge-guards.yml` | `branches: [main]` | Unchanged (not triggered on `dev` PRs) |

---

## 8. Workflow Files

| File                                       | Trigger                                                                 | Purpose                                                  |
|--------------------------------------------|--------------------------------------------------------------------------|----------------------------------------------------------|
| `.github/workflows/pr-fast-ci.yml`         | PR (`dev`)                                                               | Pre-review fast checks (`Commit trailers`, `Runtime mirror guard`, `PR fast checks`) |
| `.github/workflows/branch-ci.yml`          | push (`hotfix/**`, `dev`, `publish/**`, `master`), PR (`master`), `workflow_dispatch` | Full required checks (`Commit trailers`, `Runtime mirror guard`, `Smoke acceptance`, `Service suites`, plus `workflow_call` to `persona-owner-contract.yml` on matched 39 paths); dispatched once after approval on `dev` PRs and on every push |
| `.github/workflows/persona-owner-contract.yml` | `workflow_call` (from `branch-ci.yml`) + `workflow_dispatch` | Owner contract PostgreSQL + Governance image + 30 pytest targets on pinned merged PR tree when any of its 39 paths match; manual `workflow_dispatch` preserved |
| `.github/workflows/stage-0-ci.yml`         | PR (`backend-dev-publish-20260429`, `master`, `main`), cron `17 3 * * *` (`dev`), `workflow_dispatch` | Nightly and promote in-image import smoke (44 compose images), stage-0 baseline/matrix validation, and manual hosted probes |
| `.github/workflows/nightly-publish-cut.yml`| cron `0 * * * *` + `workflow_dispatch`                                    | Cut immutable snapshots and independently reconcile the exact dev FE/BFF pair |
| `.github/workflows/publish-promote.yml`    | cron hourly + `release/v*` push + `workflow_dispatch`                    | Open `promote/<v>` PR after soak; auto-merge             |
| `.github/workflows/master-release.yml`     | push on `master`                                                         | Tag `prod/<v>` on promote merges; tag hotfix merges      |
| `.github/workflows/nonprod-deploy.yml`     | exact-pair `workflow_dispatch`                                  | Fail-closed nonprod deploy with exact-pair admission before dev switch |

---

## 9. Environment ↔ Ref Bindings

| Environment      | Tracks ref                              | Auto-deploy trigger                          | Operator role |
|------------------|------------------------------------------|----------------------------------------------|---------------|
| **dev**          | exact admitted Pantheon/execute-plans pair | separate governed deploy after pair admission | observe       |
| **staging-live** | none (job retired 2026-10-08) | none | unavailable until its future packet |
| **production**   | a chosen `prod/v<...>` tag (locked)      | never auto                                    | sign + manual workflow_dispatch |

dev is the **CI-gate environment**, but a nightly snapshot does not by itself
authorize a switch. The deploy lane must first admit the exact backend/frontend
pair; inadmissible snapshots remain promotion inputs without creating a deploy
dispatch. `publish-promote.yml` still opens promote PRs only after its publish
criteria pass. staging-live has no deploy lane: its `nonprod-deploy.yml` job and `master` push trigger were retired on 2026-10-08, and staging stays unavailable until its future packet ([§ 3.2](../deployment/vm-dev-staging-prod-management-plan.md)) is implemented. Production is operator-locked.

---

## 9.1 Shared Deploy Workflow Ownership (Fleet Infrastructure)

`.github/workflows/nonprod-deploy.yml` (pantheon, workflow id `269991390`)
and its execute-plans counterpart (`292028803`) are **fleet
infrastructure**: every task's deploy and proof runs go through them, not
just the task that last touched one. This is a hard rule, not a style
preference — a 2026-07-16 incident (`OPS-DEPLOY-WORKFLOW-GUARD-001`) found
worker-spawned local loops that repeatedly ran `gh workflow disable` on
both workflows and `gh run cancel` / `gh api .../force-cancel` on runs they
did not dispatch, in order to protect one task's own proof run. That froze
the deploy path for the entire fleet — including tasks strictly upstream of
the worker doing the freezing — and outlived the run it was meant to
protect.

**Forbidden, unconditionally:**

- `gh workflow disable` (or the equivalent `gh api --method PUT
  .../actions/workflows/<id>/disable`) against a shared deploy workflow.
  No task ever owns exclusivity over the workflow itself.
- `gh run cancel` / `gh run ... force-cancel` against a run your task did
  not itself dispatch. "Not the run I'm waiting on" is not the same as
  "mine to cancel."
- Any loop that keeps re-applying either of the above on a timer. A guard
  script that outlives its own protected run and re-disables/re-cancels
  every few seconds is exactly the pattern this section exists to stop.

**Sanctioned isolation, in order of preference:**

1. **The workflow's own `concurrency:` group.** `nonprod-deploy.yml` keys
   its group on `inputs.environment` with `cancel-in-progress: false`. A manual proof dispatch to `dev` therefore already queues behind (never cancels, is never cancelled by) any other `dev` dispatch. This is usually all a proof run needs: dispatch with the
   `environment` input that matches what you're proving and let the
   group serialize it.
2. **The dev environment lease** (`scripts/dev_environment_lease.py`,
   compare-and-swap state on the `ajoe734/execute-plans`
   `environment-coordination` branch). `nonprod-deploy.yml`'s `deploy-dev`
   job already acquires this lease, holds it with an identity-bound
   heartbeat, and releases it only after every protected step succeeds —
   a crashed or killed run's lease self-expires via TTL instead of
   blocking the fleet. If a task needs exclusivity stronger than the
   concurrency group (for example, excluding a differently-triggered run
   that lands in a different group), it must go through this lease, not a
   home-rolled disable/cancel loop.

Any helper that still needs to watch its own run must be scoped to runs it
dispatched itself and must exit as soon as that run reaches a terminal
state (`success` / `failure` / `cancelled`) — never a fixed-duration sleep
loop that keeps acting after the protected run is done.

**Detecting a stuck disabled workflow:** `scripts/check_shared_deploy_workflow_disabled.py`
reports (and, with `--enable`, restores) any watched workflow found in
`disabled_manually` state. Run it from the deployment-health monitor; it must
not mutate canonical task state or act as a second worker-recovery path.
Worker stalls are owned by the supervisor Worker Manager, which reconciles the
exact worker process, lease, task generation, and queue intent before retrying.

---

## 10. Recovery Recipes

### 10.1 Rebase stuck mid-pick

```bash
git tag recovery/$(date +%Y%m%d-%H%M%S)
git rebase --abort
git checkout -B <branch> recovery/<tag>
```

### 10.2 Empty commits jamming rebase

Pre-check:

```bash
git diff --cached --quiet && { echo "empty commit; aborting"; exit 1; }
```

### 10.3 Runtime mirrors stuck `M`

These files are orchestrator-regenerated and never committed:

- `ai-activity-log.jsonl`
- `ai-status.json`
- `dashboard-bundle.json`
- `current-work.md`
- `docs-site/{ai-status.json, current-work.md, dashboard-bundle.json}`

`.githooks/pre-commit` blocks them. To reset, regenerate via
`scripts/ai_status.py sync` or `git checkout -- <file>`.

### 10.4 Cross-branch checkout fights orchestrator

Use an isolated worktree:

```bash
git worktree add ../pantheon-isolated <ref>
cd ../pantheon-isolated
# … perform operation …
cd -
git worktree remove --force ../pantheon-isolated
```

---

## 11. Configuration

All workflow parameters live in `.orchestrator/config.json`:

```json
"branch_workflow": {
  "enabled": true,
  "task_branch_prefix": "task/",
  "publish_branch_prefix": "publish/",
  "release_tag_prefix": "release/",
  "prod_tag_prefix": "prod/",
  "archive_tag_prefix": "archive/",
  "dev_branch": "dev",
  "main_branch": "master",
  "nightly_publish": {
    "enabled": true,
    "cron_utc": "0 3 * * *",
    "version_format": "vYYYY.MM.DD.N",
    "release_state_file": ".orchestrator/release-state.json",
    "skip_if_no_new_commits": true
  },
  "promote": {
    "trigger": "publish_soak",
    "soak_days": 1,
    "regression_label_prefix": "regression/",
    "block_labels": ["hold-promote", "regression"],
    "promote_pr_label": "auto-promote",
    "auto_merge": true
  },
  "task_pr": {
    "auto_merge": true,
    "required_status_checks": [
      "Commit trailers",
      "Runtime mirror guard",
      "Smoke acceptance",
      "Service suites",
      "Pantheon canonical review gate"
    ],
    "max_open_hours": 24
  },
  "drift_alarms": {
    "task_pr_must_merge_within_hours": 24,
    "publish_must_promote_within_days": 7,
    "dev_must_not_diverge_from_master_more_than_days": 14
  },
  "orchestrator_sync_webhook": {
    "enabled": false,
    "url_env": "PANTHEON_ORCHESTRATOR_SYNC_URL",
    "secret_env": "PANTHEON_ORCHESTRATOR_SYNC_SECRET"
  }
}
```

---

## 12. Migration From the Wave Model (2026-05-17)

The wave-based model (`wave/<id>` + 8 permanent `worker/<name>` branches)
is retired by OPS-GIT-REDESIGN-001:

1. All wave_*, worker/*, and promote/* artifacts on `worker/claude`
   landed in `dev` via the final wave-close on 2026-05-17.
2. `worker/{claude,claude2,codex,codex2,gemini,gemini2,copilot,qwen}`
   on origin are tagged `archive/worker-<name>-2026-05-17` and deleted.
3. `wave_open.sh`, `wave_close.sh`, `wave_merge_worker.sh` removed.
4. `ai_status.py wave` subcommand removed; the `wave_state` field stays
   in `ai-status.json` as a legacy read-only record but is no longer
   written.
5. `.orchestrator/config.json wave_workflow` renamed to
   `branch_workflow` with the new nightly publish + task_pr keys.
6. Branch protection on `dev` upgraded from "block force/delete only"
   to "PR required + 3 required status checks + 0 approvals".
7. `wave-ci.yml` renamed to `branch-ci.yml`; triggers updated from
   `wave/**` / `worker/**` to `task/**` / `hotfix/**`.

---

## 13. References

- `.github/workflows/branch-ci.yml`
- `.github/workflows/nightly-publish-cut.yml`
- `.github/workflows/publish-promote.yml`
- `.github/workflows/master-release.yml`
- `.github/workflows/nonprod-deploy.yml`
- `.githooks/pre-commit`, `.githooks/commit-msg`
- `scripts/git/task_start.sh`, `scripts/git/task_finalize.sh`
- `scripts/git/nightly_publish.sh`
- `scripts/git/worker_commit.py`
- `scripts/git/check_commit_trailers.py`, `scripts/git/check_commit_scope.py`
- `scripts/git/publish_promote.py`, `scripts/git/notify_orchestrator.py`
- `scripts/dev_environment_lease.py`, `scripts/run_with_dev_environment_lease.sh`
- `scripts/check_shared_deploy_workflow_disabled.py`
- `.orchestrator/templates/wakeup.txt`
- `.orchestrator/skills/worker-anchor-commit.md`
- `.orchestrator/skills/task-closeout-finalization.md`
- `.orchestrator/skills/chairman-review.md`
- `AI_COLLABORATION_GUIDE.md` § 2 Multi-Branch Integration Policy
