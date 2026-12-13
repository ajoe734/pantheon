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

The allowlist binds the six IDs in `CASES` to the observed generation, roles
and Human/Ops hosted milestone. For dispatch the SHA-256 of the exact original
canonical `next` text and original waiting actor must match. A new decision
cannot be inferred from a similar message. A changed local evidence milestone
can inform observation only. Never restore an old decision to pass this check.
An active upstream, related owner, in-flight diagnosis or repair, ambiguous
archive, missing permission or changed generation stops materialization.
The original task stays held. No code here can approve, reopen, change a hosted
milestone or declare acceptance.

| December 13 case | Recheck and boundary |
| --- | --- |
| KBar G6 | On weekdays after 15:50 Taipei check the latest existing Dev refresh run for the actual connector and dataset. The specific preflight execution failure can start offline checkout diagnosis. Skips, missing lease, quota and auth remain waits. A completed refresh still needs the observed publication transition, source hashes, session and reconciliation. No refresh is invoked. |
| Daily reconcile G2 | Read the same workflow outcome. Require real session and request counts before looking for the original ten distinct exchange days, official bars, quarantine and a measured symbol-day denominator. The workflow alone cannot prove the 90% criterion. |
| Memory G11 | The original owner is already working. Check only canonical memory-log and memory-attribution receipts. Require stable observations and a versioned bridge. The supplied log has no bridge SHA. AC2 and AC5 need natural observations and retry deduplication after deployment. Never spawn another owner. |
| Member G12 | Track DEV-STATE-PROBE-SERVED-IMPORTS-20261213 through independent merge and served ancestry. Check the pinned state verdict against checkout and served pair. A recurring missing hypothesis_card import is diagnosable independently of AC9. Exit 77 still waits for active members, official bars and settlement. Empty books cannot pass. |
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
4. A repair requires the archived independent merge, the exact frozen evidence
   blob authorizing the one allowlisted file, plus a fresh reproduction after
   merge. The unique `DEV-FIX-<source>-G<n>` depends on that diagnosis and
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
