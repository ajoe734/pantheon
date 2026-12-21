# Task Closeout Finalization Spec

Status: active operating rule for execution tasks
Last updated: 2026-08-28 (review-admission delivery binding)

This spec applies when a task is in `review_approved` or a worker is
dispatched with `owned_finalize_dispatch`.

## Closeout Owner Rule

Only the task owner may move a `review_approved` task to `done`. The
owner is responsible for making the approved state durable, auditable,
and publish-ready before running `scripts/ai-status.sh done`.

### Declared Hosted Completion

`done` and `reconcile_merged_done` reject terminal completion when a declared
`completion_tracks.hosted` is pending, in progress, externally held, malformed,
or lacks a `done` status with a nonempty list of evidence references. Source-only
tasks without a hosted track retain their existing closeout rules. Source review
and merge do not satisfy hosted proof, and archived delivery recovery cannot
override an outstanding hosted track.

Record verified source completion with the existing `milestone functional done`
command and `TASK_MILESTONE_EVIDENCE`, then use `blocker` for outstanding hosted
proof (`external` when dependencies are declared). Preserve review/merge evidence;
functional-track descendants may proceed while hosted/terminal descendants wait.
After genuine hosted evidence is recorded through `milestone hosted done`, use
the existing authorized lifecycle to finish closeout; owner/reviewer and exact-head
delivery checks still apply. Never manufacture evidence or hand-edit task JSON.

This guard is source tooling. Enforcement by an already-running command root
requires the existing governed runtime promotion process; local tests or a source
merge alone do not prove live activation. Do not patch command runtimes in place.

## Review Evidence Manifest Rule

Before substantial coding and again before handoff, follow the owner
[artifact scope preflight](worker-artifact-scope-preflight.md). Compare
`git diff --name-only origin/dev` and new files with canonical artifacts.
Request missing paths immediately via `requested_artifacts`. Parallel tasks
whose initial scope omits `docs/operations/storage-manifest.json` must leave
it untouched. For writer changes, commit the full runtime budget, proposed
entry and `manifest_sync_required=true` in task evidence before review.
Identify the outstanding serialized registration in the handoff.

Product-level and loop tasks fail closed at `done` unless the canonical task
row records a task-scoped review evidence manifest in `review_file`. Chat
feedback, a green PR, and a reviewer approval message do not replace this
field.

**This is now a hard precondition, not a preference** (tightened
2026-08-04, SUP-REVIEW-PIPELINE-INTEGRITY-20260804): the review evidence
manifest must already be committed at the exact PR head *before* the task may
enter `review`. The owner binds it during handoff together with the exact PR
and head:

```bash
AI_NAME=<Owner> \
REVIEW_PR=<pr-number> \
REVIEW_HEAD_SHA=<40-hex-head-oid> \
REVIEW_FILE=<repo-relative-task-evidence-path> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" handoff \
  "$TASK" <Reviewer> "<delivery ready for independent review>"
```

Handoff fails without changing task state unless the manifest is a committed
file at that exact head, its repository-relative path is declared by (or below
a directory declared by) the task's `artifacts` contract, and its blob is new
or different from the exact base. If base contents are unavailable, only the
exact path/blob in the PR-files response can substitute for that comparison.
The head must contain the current base, no GitHub
auto-merge request is armed, and the required merge method is `MERGE`. The
canonical delivery binding freezes the base SHA, merge method, manifest path,
and manifest blob SHA. A reopened task must repeat this handoff for its new
delivery; no supervisor recovery path may synthesize a `review` row.

Discovery is `state=all`: a matching open, merged, or closed PR prevents an
artifact-only downgrade. A legacy `review`/`review_approved` row without one
current frozen binding is unknown and must be reopened/re-handed off.

The reviewer approves the frozen delivery. `REVIEW_FILE` may be omitted or may
repeat the exact frozen path; it cannot replace it:

```bash
AI_NAME=<Reviewer> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" approve \
  "$TASK" "<specific independent review evidence>"
```

Approval revalidates the frozen manifest and current base. If the base moved
to a commit the immutable head does not already contain, approval fails closed;
the owner must refresh the branch, update the exact-head evidence, reopen when
needed, and hand off again.

For a PR, `approve` and reviewer `reopen` are two-phase. The first canonical
commit reserves `review_decision_intent` with a nonce, actor, exact binding, and
task digest; GitHub I/O happens with no canonical/runtime lock; the final commit
CAS-checks the same intent, records evidence and transition, then clears it.
After a crash or partial GitHub failure, rerun the exact same actor/command/
message so the nonce is replayed. While pending, all other task mutations and
supervisor dispatch are blocked. A review/status/proof tag without the matching
canonical intent is not merge authority. A read-only second admission failure
before any GitHub write safely clears the reservation. Only `approve` repeats
that admission check in phase two; a reviewer `reopen` of a conflicted, moved or
closed PR skips it and returns the task to the owner, who rebases and hands off
again. Normal approval accepts
only an `OPEN` live PR; use `reconcile_merged_done` for an accepted merged PR.

Before owner closeout, inspect the canonical row through the governed command
root, not the worktree's possibly stale `ai-status.json`:

```bash
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" show "$TASK"
```

Do not write, edit, or add the evidence manifest as a new commit *after*
approval to satisfy this rule at `done` time. A commit added post-approval
changes the PR head SHA, which invalidates the exact-head approval binding in
`scripts/git/task_review_merge_gate.py` and forces a full new independent
review cycle for a change that only added bookkeeping -- this is precisely
the livelock diagnosed in SUP-REVIEW-PIPELINE-INTEGRITY-20260804. For PR
deliveries, a missing `review_file` after handoff is an invalid legacy row,
not a closeout input. Reopen and hand off a fresh exact-head delivery; do not
bind or replace the manifest at `done`. If no evidence manifest was committed
before review started, stop and get a fresh review of a commit that includes
one.

## Non-Retryable Governance Gate Rule

If the governed `done` command rejects finalization because a review,
reassignment, evidence, identity, or policy binding is missing or invalid,
that is a canonical governance hold, not an implementation invitation. Do
not edit `$PANTHEON_COMMAND_ROOT`, its scripts, or its imported modules; do not
patch the guard that rejected the transition; and do not repeatedly invoke
`done` with the same evidence.

Record the existing canonical blocker and stop the worker cleanly:

```bash
AI_NAME=<Owner> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" blocker \
  "$TASK" "<exact failed gate and required corrective evidence>" "<required actor>"
```

Use the actor named by the failed gate. Use `Human/Ops` only when operator
evidence or a policy decision is genuinely required. The canonical `blocker`
transition sets `status=blocked`, `waiting_for`, and an open blocker record;
Supervisor boot reconciliation treats that existing explicit hold as the
worker's durable outcome and must not reconstruct or retry the same finalize
request. Reopen the task only after the named corrective evidence exists.

## Generated Task-Brief Rule

The task brief is generated execution context, not a git-backed approval
ledger. Once a task is `review_approved`, do not edit or commit its task brief
just to copy the current status, `next` message, review decision, or closeout
note. `ai_status.py approve` has already recorded the canonical approval and
the immutable activity event. A task-brief-only commit after approval moves the
PR head and can invalidate the review it merely repeats.

If a task brief appears changed during an owner-finalize dispatch, leave that
generated state out of the closeout commit and inspect the canonical row with
the governed `show` command instead. A task-specific artifact that genuinely
needs review must be added before review begins and approved as part of the
same PR head.

For the twelve-loop delivery, the normal manifest is
`docs/deployment/evidence/twelve-loop-gap/<TASK-ID>/evidence.json`. Confirm the
selected file is present in the merged task PR and contains the independent
review decision before using it.

## Required Closeout Checklist

1. Re-read the task brief, reviewer approval, and touched artifacts.
   - Run the governed `show` command above and confirm `review_file` names the
     committed, reviewed task evidence manifest.
   - For a PR delivery, if `review_file` is absent, reopen and repeat the owner
     handoff with the exact PR, head, and manifest. Do not repair it at `done`.
2. Confirm the approved scope is still true in the current worktree.
3. Update task-specific records when needed: review notes, acceptance
   packet, handoff packet, evidence note, or narrow docs that describe
   the delivered behavior.
4. Do not broaden canonical architecture docs unless the task
   explicitly changes canonical truth.
5. Run focused verification appropriate to the task and record the
   exact commands in the finalization message or task artifact.
6. Inspect `git status --short` and separate task-owned changes from
   unrelated dirty worktree changes.
   - If this task produced anchor commits, either keep or squash them
     according to review needs; the final task commit still needs the
     required `LLM-Agent`, `Task-ID`, `Reviewer`, and verification
     trailers.
   - If `git status --short` shows files from another task or lane
     (for example generated state mirrors, cross-sidecar docs, or
     unrelated task artifacts), record a blocker and stop. Do not fold
     those files into the closeout commit.
7. Create the task PR (see § Per-Task PR Flow below) whenever the task
   changed repo files, then wait for it to merge into the target branch.
8. Run
   `AI_NAME=<Owner> "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" done <task-id> "<checkpoint message>"`
   only after the supervisor integrator merged the exact approved head. The
   handoff-bound `review_file` must already be present. An open PR, an armed
   auto-merge request, or green checks are not sufficient.

## Per-Task PR Flow (mandatory)

Pantheon's branch model is **per-task ephemeral branches** with PR delivery
into `dev`. Permanent `worker/<name>` branches are retired. For ordinary
independently reviewed tasks, only the supervisor integration runner merges.

The full safe sequence for any task that produces commits:

```bash
TASK=<task-id>

# 1. Open a fresh task branch from dev tip.
./scripts/git/task_start.sh "$TASK"

# 2. Edit files. Stage and commit via worker_commit.py — never raw
#    `git add` / `git commit` for task work.
python3 scripts/git/worker_commit.py \
  --task-id "$TASK" \
  --message-file /tmp/${TASK}-msg.txt \
  --scope <path1> <path2> ... \
  --index-file /tmp/git-index-task-$TASK

# 3. Push and open the PR. Review-before-merge keeps auto-merge off.
./scripts/git/task_finalize.sh "$TASK"

# 4. Owner freezes the exact PR/head/manifest and hands off to the assigned
#    reviewer. Obtain PR and full head oid from GitHub after finalize.
AI_NAME=<Owner> \
REVIEW_PR=<pr-number> \
REVIEW_HEAD_SHA=<40-hex-head-oid> \
REVIEW_FILE=<repo-relative-task-evidence-path> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" handoff \
  "$TASK" <Reviewer> "Ready for exact-head review"

# 5. Reviewer approves the already-frozen delivery. The supervisor integration
#    runner performs the MERGE after approval; no worker arms auto-merge.
AI_NAME=<Reviewer> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" approve \
  "$TASK" "<specific independent review evidence>"

# 6. After GitHub reports that exact head merged into dev, inspect canonical
#    state and close out without replacing the frozen manifest.
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" show "$TASK"
AI_NAME=<Owner> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" done \
  "$TASK" "<checkpoint message>"
```

On an authoritative Phase-6 deployment, Supervisor-issued commands receive the
journal binding automatically. A direct Human/Ops invocation must export the
same absolute, git-external binding from the provisioned live config first:

```bash
export PANTHEON_TASK_STATE_STORE_MODE=authoritative
export PANTHEON_TASK_STATE_EVENT_LOG="$(jq -r '.task_state_store.event_log' "$LIVE_CONFIG")"
```

The wrapper rejects the command if either value is missing; do not point it at
the relative repository template.

When a product checkpoint is owned by `Human/Ops` (`owner: "Human/Ops"`) and has
already reached canonical `review_approved` with an assigned independent peer
`reviewer`, a handoff-frozen PR `delivery_binding` (including
`evidence_manifest`), a matching `review_binding`, and any declared
`completion_tracks.hosted` marked `done` with evidence, local `Human/Ops` does
not use `done` (which requires a worker lease) and does not manufacture a
Markdown Task Brief (`RECONCILE_EVIDENCE_FILE`), `operator_accept`, or
`RECONCILE_DELIVERY_CLASS=development_tooling`. Close out the merged delivery
via `scripts/human-ops-status.sh reconcile_merged_done`:

```bash
RECONCILE_DELIVERY_REPOSITORY=<owner/repo> \
RECONCILE_DELIVERY_ROOT=<local-git-checkout> \
RECONCILE_DELIVERY_COMMIT=<exact-reviewed-pr-head-sha> \
RECONCILE_DELIVERY_TARGET_REF=origin/dev \
./scripts/human-ops-status.sh reconcile_merged_done \
  "$TASK" "<checkpoint message>"
```

The same `scripts/human-ops-status.sh reconcile_merged_done` closeout also
applies when a `Human/Ops`-owned read-only hosted acceptance task has reached
canonical `review_approved` under a current `artifact_contract`
`delivery_binding` (restricted to task-scoped evidence under
`docs/deployment/evidence/<TASK-ID>/`), with `completion_tracks.hosted` marked
`done` citing `docs/deployment/evidence/<TASK-ID>/evidence.json`, an unrevoked
audited `handoff` and current-generation `review_approved` from the assigned
independent `reviewer` binding the exact published evidence SHA-256 and
accepted release identity, and a separate completed publication task whose
merged PR published those exact unchanged immutable bytes on `origin/dev`
(without borrowing the publication PR as a PR/review binding on the acceptance
task).

Lost-review-state recovery for tasks that lost their `review_approved`
transition continues to require `RECONCILE_EVIDENCE_FILE` and
`RECONCILE_EVIDENCE_COMMIT`.

### Background Worker Restrictions

Auto workers run without a human-attended terminal. Forbidden:

- Interactive git commands (`git add -p`, `git add -i`,
  `git commit --interactive`, `git rebase -i`).
- Direct push to `dev` or `master` — both are branch-protected, push
  will be rejected.
- Raw `git add .` or `git add -A` — `check_commit_scope.py` will reject
  any commit whose staged files leak outside the declared task scope.

### Preemption Anchor Rule

Before a background worker is reassigned, suspended, or dispatched to a
different task, any non-trivial design diff must be made durable:

1. stay on the current `task/<TASK-ID>` branch
2. write a narrow commit message that says which layer is owned and what
   boundary is intentionally left alone
3. run `worker_commit.py` with explicit `--scope` and the private
   `--index-file`
4. only then allow reassignment or task switching

This rule is mandatory for docs, `.orchestrator/skills/*`,
config/workflow files, and supervisor dispatch or routing contact
points. These surfaces go through task PRs, not session-only diffs. If a
remaining diff is genuinely disposable, record that explicitly in the
handoff note; otherwise, do not rely on stash as the preservation path.

## Shared-Index Footgun (Why worker_commit.py is mandatory)

All workers share one worktree, hence one `.git/index`. If a previous
worker left files staged (interrupted commit, crash) and you run
`git commit`, your commit silently absorbs the leftover. This is the
2026-05-16 sweep-in incident (commit `e06f5cf2`) where a FinRL worker's
narrow `git add` was followed by a `git commit` that captured 8
unrelated foreground files left in the index.

`scripts/git/worker_commit.py` mitigates this in three layers:

1. `git restore --staged --` clears any stale staging before adding.
2. Stages only what was passed via `--scope`; aborts if the resulting
   set leaks outside scope.
3. With `--index-file <path>` uses a private `GIT_INDEX_FILE` so a
   concurrent worker's staging cannot leak into yours even if both run
   simultaneously.

If you must commit outside `worker_commit.py` (foreground human flow):

```bash
git restore --staged --                       # MANDATORY: clear stale staging
git add <explicit list of task files>         # never `git add .` or `-A`
git diff --cached --name-only                 # eyeball the staged set
git commit -F /tmp/${TASK}-msg.txt            # use -F (heredoc is fragile)
```

## Commit Requirements

Task closeout commits must be narrow and traceable.

Subject:

```
<TASK-ID>: <imperative summary>
```

≤ 70 chars. Subjects starting with `Merge `, `Revert `, `promote:`,
`hotfix:`, `publish:`, `OPS-GIT-{WORKFLOW,REDESIGN}-` or
`OPS-{DOC,REBASE}-` skip the trailer check.

Required trailers (enforced by `.githooks/commit-msg`):

```
LLM-Agent: <Owner>
Task-ID: <task-id>
Reviewer: <reviewer, != owner>
```

Optional:

- `Verified: <command summary>` — required when tests / checks ran.
- `Hotfix: yes` — required on hotfix-path commits.
- `Cross-Dir: yes` — required when the commit intentionally spans
  more than 3 top-level directories.

Forbidden:

- Stage files outside the declared task scope.
- Commit unrelated user or worker changes to "clean the worktree".
- `--amend` a commit that has been pushed.
- Empty commits (they jam the rebase loop).

If unrelated dirty files prevent an isolated task commit, the owner may
still finalize **only when** the reviewed deliverable is already
durable and the `done` message clearly states why no isolated commit
was created. This is an exception, not the default.

## Status And Archive Effects

`scripts/ai-status.sh done` is the canonical closeout command. It updates:

- `ai-status.json`
- `current-work.md`
- `docs-site/*` mirrors
- `ai-task-archive/tasks/<task-id>.json`
- delivery metadata, including branch, HEAD commit, worktree dirtiness,
  remote/upstream, and push status.

Do not edit these generated state files by hand during closeout.

## Operator Recovery For Already-Merged Work

If the canonical task row lost its approval state but an immutable task brief
already records the independent `review_approved` decision and the delivery is
already merged, `Human/Ops` may use `reconcile_merged_done`. This is a recovery
path, not a substitute for normal review or owner closeout.

The command fails closed unless all of the following are true:

- the actor is `Human/Ops`;
- the evidence file is tracked, byte-identical to the supplied Pantheon commit,
  and that commit is an ancestor of Pantheon `origin/dev`;
- the evidence binds the exact task id, owner, reviewer, and
`review_approved` status from the canonical row;
- if the canonical reviewer changed after approval, the activity audit contains
  an exact `task_reassigned` event whose timestamp and message still match the
  task row and whose owner did not change;
- the task resolves to one delivery repository;
- the supplied delivery checkout has the expected GitHub origin, and the full
  delivery commit is an ancestor of its `origin/dev`;
- the merged evidence file cites that repository and full delivery commit.

Example:

```bash
AI_NAME=Human/Ops \
RECONCILE_EVIDENCE_FILE=.orchestrator/task-briefs/<task>.md \
RECONCILE_EVIDENCE_COMMIT=<pantheon-merged-evidence-commit> \
RECONCILE_DELIVERY_REPOSITORY=<owner/repo> \
RECONCILE_DELIVERY_ROOT=</absolute/clean/repo/root> \
RECONCILE_DELIVERY_COMMIT=<full-delivery-commit> \
./scripts/ai-status.sh reconcile_merged_done <task-id> "<recovery reason>"
```

The command records both merge targets and commits in delivery metadata,
resolves stale blockers/handoffs, and archives the task through the same
canonical transaction as `done`. Never use it with a draft, unmerged review
file, inferred reviewer identity, or a commit that is not already on `dev`.

For an operator-authorized task whose canonical `task_class` is exactly
`development_tooling`, the same command has a separate direct-delivery mode.
It does not manufacture product review evidence: local `Human/Ops` must set
`RECONCILE_DELIVERY_CLASS=development_tooling` and supply the delivery
repository/root/commit variables above, while omitting the review-evidence
variables. The command still verifies the repository identity, exact task id
in the commit message, and that the supplied commit is merged into the target
dev ref. Product tasks and non-Human/Ops actors cannot use this mode.

## Reviewer Recovery When A Reject Verdict Cannot Be Recorded

`reconcile_merged_done` above only covers a task that was already merged and
whose independent review already **passed**. A different, harder case: the
task's PR merged before the assigned reviewer finished an independent review
(for example the delivery repository's required-status-check for Pantheon
review was never actually satisfiable, or the PR was merged by an identity
that bypasses branch protection), and the reviewer's real verdict is
**reject**. When the review bridge is required, the GitHub reject write needs
the bound PR to remain open; if the exact binding is already merged/closed,
`reopen` may use its definitive identity-mismatch recovery to remove canonical
review/merge authority and return the row to implementation, but it records no
GitHub reject evidence. In canonical task review mode a reviewer `reopen` makes
no GitHub call and returns the row to implementation.
Do not treat the absent GitHub write as proof that the stray merge was undone,
or as permission to hand-edit state or silently drop the review findings.

The task's own pure lifecycle already has the correct exit for this:
`supersede` is legal directly from `review` (`.orchestrator/rewrite/task_machine.py`)
and, unlike `approve`, carries no GitHub PR-liveness check.

```bash
AI_NAME=<Reviewer or Owner or Human/Ops> \
"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" supersede \
  <task-id> "<independent review verdict: reject, with the specific defects>" \
  [<replacement-task-id>]
```

Use `supersede` when the lane itself is obsolete and should terminate rather
than return to implementation; otherwise use the governed `reopen` mismatch
recovery. Record the actual defects found in either message (they are real
review evidence, not discarded) and, when the fix is nontrivial, open a
replacement task so the defects have somewhere to land. Neither path
retroactively fixes the stray merge -- if the merged head shipped a real
defect, that is a separate closeout/rollback decision for the owner or
Human/Ops, not something this command resolves. It only unblocks the
stranded canonical row so the fleet dispatcher stops treating it as pending
review forever: the `review_ready_dispatch` binding is keyed to the PR's
head SHA, which does not change after merge, so a stuck `review` row with no
`supersede` is otherwise undispatchable indefinitely.

## Push and Merge Policy

Closeout is not complete until the finished work has merged into the
target branch (`dev` for Pantheon task PRs). `scripts/ai-status.sh done`
enforces this by verifying the task branch HEAD is an ancestor of the
target branch before it updates `ai-status.json` or archives the task.

- Default: after the task-scoped commit, push the `task/<TASK-ID>`
  branch and open a PR via `task_finalize.sh`. Complete owner admission and
  reviewer approval, wait for the supervisor integrator to merge that PR,
  then run `scripts/ai-status.sh done`.
- `dev` and `master` are branch-protected: a direct `git push` to
  either will be rejected by GitHub. Workers must always go through PR
  delivery; they do not arm auto-merge for an independently reviewed task.
- `task/<TASK-ID>` branches are auto-deleted by GitHub when the PR
  merges. If a PR fails CI, the task branch stays for the worker (or
  chair-review) to push a fix commit; do **not** force-push to recover
  unless explicitly authorized.
- Before the owner hands off to `review`, a `BEHIND` PR must be refreshed and
  admitted again. This owner-side rule ends once the handoff freezes its
  delivery binding: a reviewer must run canonical `ai-status.sh approve` and
  must not reopen solely because current `dev` advanced linearly. Canonical
  approval accepts that linear advance, but still rejects conflicts, changed
  head/branch/manifest, and a base rewind or divergence. If checks fail after
  approval, leave the task in `review_approved` while the approved head remains
  immutable and repair only through a reopen/new-head review cycle.
- For owner finalization, an unchanged frozen approved head already has its
  independent test evidence. Do not rerun those suites: verify the exact
  approval, merged ancestry, and a clean task worktree, then issue `done`.
  Rerun validation only when the head or its bound evidence changes.
- Never use `--force`, `--mirror`, `--delete`, `--all`, or `--tags`
  pushes as routine closeout.

## Chair Man Oversight

Chair man should flag any completed task with one of these closeout gaps:

- `review_approved` remains idle while its owner is available.
- `done` was recorded without a task-scoped commit and no exception note.
- A `task/<id>` PR is open > 24 h without merging (status check failing,
  unresolved review conversation, or stale base).
- `task/<id>` branches that exist on origin without a corresponding
  open PR (zombie task branch — recommend deletion).
- finalization that skipped required review, acceptance, or evidence
  artifacts.

Chair man should recommend owner re-dispatch, a small closeout
follow-up, or approve the scoped normal push depending on the gap.
