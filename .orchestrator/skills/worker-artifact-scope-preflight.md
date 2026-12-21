# Worker artifact scope preflight

## Before opening a task

Coordinators should run `git grep -l -F -e "$module_name" origin/dev --` in
the target repository. Inspect direct imports, assertions, adjacent tests
and sibling routes such as `router.py`. Include the files that need edits,
direct tests and the task evidence path in the initial `TASK_ARTIFACTS`.
Preserve real prerequisites and source-writer ordering. A shared file alone
does not imply a data dependency. Assign shared registration to one writer.

## Owner checks before substantial coding and again before handoff

Use the dispatched owner as `AI_NAME` and set `TASK` to the task ID. Run
both checks from the leased repository root against current `origin/dev`.

```bash
AI_NAME="$AI_NAME" "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" show "$TASK"
git diff --name-only origin/dev
git ls-files --others --exclude-standard
git status --short
```

Compare planned edits, changed paths (including anchor commits) and untracked
files with the current canonical `task["artifacts"]`. Match exact files or
children of declared directories. Strip a repository prefix only for the
task's target repository. Include both sides of renames and the review
manifest. If dev advanced, distinguish upstream changes from your work with
`git diff --name-only origin/dev...HEAD` and refresh the base before handoff.
Stop and report unrelated dirty work separately. Never claim it as your own.

## Request missing files immediately

As soon as a required path is missing, stop before editing it or running
CI. Preserve only in-scope work under [the anchor rules](worker-anchor-commit.md).
Use the owner blocker command below with a specific reason and one argument
per distinct, exact repository-relative path. Replace the example paths.

```bash
AI_NAME="$AI_NAME" "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" blocker "$TASK" \
  "The renamed field changes both reader test assertions" Human/Ops artifact-contract \
  tests/test_reader.py tests/test_reader_api.py
```

This records `requested_artifacts` and `task_generation` on the open blocker.
Use no globs, directories, repository prefixes or dependency suffixes here.
The request grants no permission. Never edit task JSON or run the Human/Ops
contract mutation yourself. Resume only after governed approval and reopening,
then recheck the canonical scope. Keep genuine external and dependency waits
on their own blocker paths.

## Shared storage manifest

If a parallel task's **initial** contract omitted
`docs/operations/storage-manifest.json`, never edit it or request it as an
extra file. For a new or changed job, emitter or persistent writer, record
the full runtime budget in acceptance and
`docs/deployment/evidence/<TASK-ID>/evidence.json` before
[review handoff](task-closeout-finalization.md). Request that evidence path
first if missing. Set `"manifest_sync_required": true` and include, per writer,

- cadence or trigger and hosted count and bytes,
- growth per day, enforced cap, retention and cleanup mechanism,
- the proposed manifest entry, including owner, kind, pattern and bound proof.

Flag the pending registration in the handoff. One authorized, serialized
manifest sync task or an authorized integration step after its dependencies
must register the entries. Evidence preserves the obligation until then.
Keep approved heads frozen. A task that already owns the manifest follows
the normal registration rules.
