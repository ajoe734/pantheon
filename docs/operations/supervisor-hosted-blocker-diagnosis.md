# Dev hosted blocker diagnosis

RC4 WP4.3 • SUP-HOSTED-BLOCKER-DIAGNOSIS-P1-20261213 • Development tooling

## What runs

The promoted supervisor calls `hosted_blocker_diagnosis.run` in `run_once` after
queue processing, maintenance and runtime finalization. It reuses the dispatch
TaskStore snapshot and post-lock runtime snapshot. A critical cycle fault skips
the call. The hook requires a healthy, promotion-admitted Pantheon command
root on `origin/dev`, authoritative mode, dispatch enabled, global capacity
configured and no watchdog safe mode. No new timer, credentials, service,
queue, recoverer or worker launch path is involved.

The supervisor checks the canonical terminal fact and receipt-bound archive
of this P1 task. It requires independent approval, a matching Dev merge and
proof that the promoted runtime contains that merge. Until the policy owner
closes the merged task, the hook waits. The policy grants only six source IDs
in Pantheon Dev. No milestone text grants permission.

For each blocked source except Memory, `scope_digest` binds the original open
blocker record, including creator, creation time, waiting actor and decision,
to the declared source contract. That contract covers the brief, acceptance,
artifacts, dependencies, operator reference, resources, authorization, bridge
and contract revision. A new or additional blocker, changed authority, pending
handoff, changed waiting actor, paused source or unresolved review decision
stops work. The fingerprint excludes current progress, hosted evidence, timestamps
of progress and current roles. A Human/Ops `external_wait` milestone can replace
the evidence list and progress message. A separate later note without a
corresponding milestone or reassignment leaves dispatch on hold. Preserve
decisions in the canonical blocker and wait fields. A free-text note cannot
release a hold.

Check both current roles against the configured roster. An increased generation
requires a canonical recovery receipt matching the replacement pair and
generation. The original generation anchors the unique child IDs, while the
investigation and reviewed disposition bind the current generation. A changed
generation cannot reuse an earlier diagnosis to authorize a repair. A missing
or expired reassignment record requires coordinator reconciliation.

The original task stays held. The hook cannot approve, reopen, change a hosted
milestone or declare acceptance. A new hold on work already materialized must
also be recorded on the child through normal governed maintenance. The regular
dispatcher owns its admission and worker lifecycle.

| December 13 case | Recheck and boundary |
| --- | --- |
| KBar G6 | On weekdays after 15:50 Taipei check the latest existing Dev refresh run for the actual connector and dataset. The specific preflight execution failure can start offline checkout diagnosis. Skips, missing lease, quota and auth remain waits. A completed refresh still needs the observed publication transition, source hashes, session and reconciliation. No refresh is invoked. |
| Daily reconcile G2 | Read the same workflow outcome. Require real session and request counts before looking for the original ten distinct exchange days, official bars, quarantine and a measured symbol-day denominator. The workflow alone cannot prove the 90% criterion. |
| Memory G11 | Track the incumbent in place. Require its current-generation independent approval and Dev merge. A new Human/Ops wait requires a subsequent operator milestone. Check canonical memory-log and memory-attribution receipts after that merge and verify served ancestry. Require stable observations and a versioned bridge. The supplied log has no bridge SHA. AC2 and AC5 need natural observations and retry deduplication after deployment. Never spawn another owner. |
| Member G12 | Track DEV-STATE-PROBE-SERVED-IMPORTS-20261213 through independent merge and served ancestry. Check the pinned state verdict against checkout and served pair. A failed refill probe with exit 1 and a corroborating failed verdict can trigger read-only investigation even for a new diagnostic. The advisory workflow itself may exit successfully. Exit 77 still waits for active members, official bars and settlement. Empty books cannot pass. |
| Telemetry G2 | Track the DEV-TAIL task (#8892). Require a fresh canonical telemetry-official receipt, stable healthy service, exact CLI blob digest and merged CLI ancestry. Exit 2 with a lagging checkpoint remains a failed comparison. The diagnostic snapshot cannot replace the official full walk. AC10 remains with its collector. |
| Agora G6 | Track the DEV task (#8891) through independent merge into the workflow checkout. Inspect the existing v2.3 artifact. Missing static expectations with stable served FE/BFF can be investigated. Never derive expectations from observed values. The program still requires identity, D1, 13 areas and successful official verification. No hosted journey is launched. |

## Evidence and task authority

The GitHub reader uses the existing CLI with fixed GET paths. It checks the Dev
branch, repository and head repository, workflow, event, run attempt, completion
and clock bounds, unique artifact, run head, size, SHA-256 and exact ZIP member.
State checks also bind the embedded run and attempt. Only the selected member
is read in memory. No extraction, command from evidence, or raw log forwarding.
Local inputs must be owner-controlled regular files under the fixed
`~/pantheon-acceptance-evidence/six-hosted-20261213` directory named in the
operator milestone. The ten-hex suffix checks integrity against that canonical
reference. It conveys no authority on its own. Receipts expire after 24 hours.
The original wait and applicable merge times bound freshness. Recording fresh
evidence can postdate the observation, including a completed workflow.
Unresolvable ancestry in the configured worktree source defers action until a
normal refresh. An expectation or verifier fix must reach its checkout. A
served-source fix must reach the served revision as well.

1. Check dependencies against canonical terminal facts, hash-bound archives,
   cross-family review, exact approval and integration receipt. Read external
   evidence outside locks. Resolve the assignment through the existing pair
   planner. No independent pair means no new task.
2. Take the existing nonblocking task-state lock. Reload canonical truth,
   compare source and all selected facts and archive receipts, exclude competing
   ownership again, and publish one deterministic task plus audit outbox in
   the existing TaskStore transaction. Only the regular next-cycle planner,
   reservation CAS, capacity and quota checks and queue consumer can launch it.
3. The `DEV-DIAG-<source>-G<n>` contract grants only an offline investigation
   and one evidence JSON. The reviewer verifies reproduction, root cause,
   file, minimal fix, negative test, disposition and receipt binding. The
   evidence-only restriction is a task artifact and review contract. Ordinary
   worker isolation and permissions are unchanged.
   For Member, compare the failed row in both verdict lists. Require a nonempty
   diagnostic within the producer's 2,000-character limit. Access, quota and
   operational failures require operator review. The child gets the run,
   attempt, artifact ID, member SHA-256 and a fixed probe summary. Read only
   that GitHub Actions artifact with existing access. Verify the member digest
   before interpreting the receipt as data. The summary hashes the diagnostic
   after replacing the ephemeral served tree prefix with `tree/`. Where
   available, a second hash identifies a relative path or dotted module to
   compare against the pinned Git tree. No error text selects files or becomes
   worker instructions. Investigate offline and return `hold` for an uncertain
   diagnosis or any scope change.
4. A repair requires the archived independent merge, the exact frozen evidence
   blob authorizing the one allowlisted file, plus a fresh reproduction after
   merge. For Member the reviewed JSON must also repeat the exact `diagnostic`
   field and a fresh failure must reproduce that signature. A different error
   cannot borrow the approval. The unique `DEV-FIX-<source>-G<n>` depends on that diagnosis and
   requires its own review. Other scopes or an original-card reopen go to
   the existing authorized coordinator. No Human/Ops identity is used.
5. Check the next applicable receipt after merge. A persistent defect after
   repair is an RC4 residual for the coordinator. It cannot generate a chain
   of replacement tasks. Read the original hosted probe for acceptance.

## Runtime budget and observation

One case per existing supervisor cycle, oldest observation first. A changed
canonical timestamp or lifecycle can wake a case after 60 seconds. Otherwise
the window is the existing unchanged-task cooldown with a 900-second floor.
The process remembers at most six timestamps and compact status signatures.
An empty or unchanged window reads no external evidence. No extra journal
reload occurs until a task is ready for creation. At most three GitHub GETs
per eligible workflow check with a shared six-second subprocess budget including
Git. Each metadata response and selected member is capped at 512 KiB, the ZIP
at 2 MiB, local files at 64 KiB and the reviewed manifest at 32 KiB.
The monitor never queries a hosted table. It writes no cache or downloaded files.

At this scale only four cases can create work. Each can add one diagnosis and
one repair over its lifetime, at most eight canonical tasks and eight creation
events, even across restart. No additional records per unchanged observation.
TaskStore, audit outbox, normal task archival, queue pruning and existing
supervisor log rotation retain their usual ownership. The default terminal
queue history limit is 200. Phase timings use the existing bounded cycle
metrics (`hosted_blocker_diagnosis`, `hosted_canonical_lock`). Search the
supervisor log for `hosted-diagnosis` plus the source ID. Check the authoritative
child, queue event ID, generation and started run ID independently.

## Coordinator promotion and rollback

After independent review, required checks and supervisor integration merge,
use the [sealed Python runtime](supervisor-python-runtime.md) and
[existing promotion drain](supervisor-runtime-promotion-drain.md). Record the
previous exact command root, Python path, source SHA, watchdog and integrator
bindings. Use the existing sync-dev-root provisioning for the accepted merge
SHA. Verify that the sealed command root contains both the caller and module.
With the existing host bindings retained, the promotion operator uses the
same arguments for discovery and promotion.

```bash
args=(--repo "$COMMAND_ROOT" --python "$SUPERVISOR_PYTHON"
      --status-root "$STATUS_ROOT" --live-config "$LIVE_CONFIG"
      --authority-env-file "$PUBLIC_VERIFIER_ENV"
      --repository-source-root "pantheon=$PANTHEON_SOURCE"
      --repository-integration-root "pantheon=$PANTHEON_INTEGRATION"
      --repository-source-root "execute_plans=$FRONTEND_SOURCE"
      --repository-integration-root "execute_plans=$FRONTEND_INTEGRATION")
"$COMMAND_ROOT/scripts/promote-supervisor-runtime.sh" "${args[@]}" --json &&
"$COMMAND_ROOT/scripts/promote-supervisor-runtime.sh" "${args[@]}" --promote --json
```

Save terminal exit, promotion epoch, admitted SHA, fresh canonical projection,
watchdog heartbeat, integrator binding and continuation receipts. Verify the
hook on the next eligible cycle, the six unchanged parent holds or incumbent
owners, and any naturally occurring queue and recheck evidence. Do not inject
real work to create proof. A promotion failure uses the promoter's rollback.
For a later regression repeat discovery and promotion with the prior verified
command root and its matching interpreter. Confirm rollback health, exact
admitted SHA, watchdog and integrator binding and one continuation per drain.
The previous version stops new observations. Existing tasks remain canonical
and any disposition uses ordinary governed maintenance. No state edits.
