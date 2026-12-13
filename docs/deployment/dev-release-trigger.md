# Dev release trigger: green commits start the deployer

Task: DEV-GREEN-COMMIT-DEPLOY-TRIGGER-20261117 (register RC1 / WP1.4).

## Behaviour

1. **Branch CI on dev push never cancels a started run.** `branch-ci.yml` keeps the
   concurrency group `branch-ci-<workflow>-<ref>` but sets
   `cancel-in-progress: ${{ !(github.event_name == 'push' && github.ref == 'refs/heads/dev') }}`.
   For a dev push GitHub therefore allows at most one run in progress and one
   pending run per group; a newer push replaces only the pending one. Pull requests
   and every other ref keep `cancel-in-progress: true`.
2. **A green dev push run triggers the publish cut.** `nightly-publish-cut.yml` has a
   `workflow_run` trigger on `Branch CI Gate` (`completed`, branch `dev`). Jobs `cut`
   and `dev-pair` run for that event only when the conclusion is `success` and the
   run was a `push` on `dev`.
3. **The deployer guard is unchanged.** `dev-pair` still calls
   `scripts/auto_deploy_dev_pair.py --apply`, which selects the newest green commit
   on dev, skips when hosted already serves it, and skips when a deploy is in
   progress. A triggered run for a commit that is no longer newest green, or that
   hosted already serves, ends successfully without dispatching.
4. **The schedule is a fallback**, moved from `0 * * * *` to `17 * * * *`. GitHub does
   not guarantee scheduled runs. Measured scheduled runs: 11/13 02:17 10:19 18:17;
   11/14 00:02 07:11 14:37 19:35 23:29; 11/15 03:47 11:38; then none until 11/17
   08:48, a 45 hour gap (11/15 11:38Z to 11/17 08:48Z). Every deploy on 11/17 before
   this change came from a manual dispatch.

No workflow gains a `workflow_dispatch` input. `nonprod-deploy.yml` is untouched.

## Runner bound

Dev push CI: at most 1 in progress + 1 pending, the same occupancy ceiling as before
(1 in progress); cancelled work is no longer wasted, since a started run finishes
(17 to 26 min). Publish cut: one run per completed green dev CI. At the measured
rate (6 green commits in ~6 h on 11/17, a green run needing 17 to 26 min, at most
one finishing per run slot) the ceiling is about 56 to 85 CI completions per day and
the expected number of publish cut runs is roughly 6 to 24 per day, each short
(the `cut` job and the 5 minute `dev-pair` job), versus 24 scheduled runs today.
Publish cut concurrency (`nightly-publish-cut`, no cancel) serialises them. Hosted
has no new writer: only the existing `dev-pair` deployer dispatches Nonprod Deploy.

## Tests

`scripts/test_dev_green_commit_deploy_trigger.py` pins the concurrency expression,
the `workflow_run` trigger and job conditions, the cron offset, unchanged dispatch
inputs, and the decision fixtures (served commit, superseded green commit, served
commit while tip is not green). `scripts/test_release_gate_current_run.py` does not pin `branch-ci.yml` (it covers
a stage0 workflow), so it is unchanged.

## Unchanged frontend: a gate or pre-switch deploy failure keeps the backend

Task: DEV-RELEASE-UNCHANGED-FE-OPERATOR-LIVE-NO-ROLLBACK-20261205 (extends DEV-RELEASE-UNCHANGED-FE-GATE-FAILURE-NO-ROLLBACK-20261119).

On dev, when the frontend commit equals the one served, the compatibility manifest
states the pair is compatible, and the served frontend `deployment.json` profile equals
the candidate profile (read-only or operator-live alike; a profile change is never
tolerated), the controller records `deployed_not_accepted` and keeps the backend if

- the integration gate fails, or
- the gate passes but `pantheon-dev-fe-deploy.yml` fails before its switch, proven by
  re-reading the served pair through `verify_served_identity` (served frontend and pair
  still the predecessor, served backend the candidate).

The record carries the failed frontend deploy run id and failed job names. A failure
during or after the switch, a moved served frontend/pair, or a backend that is not the
candidate takes the existing reject and compensation path. Staging and production are
unchanged. Register: RC1 WP1.2; instance Root 47410287609.

## Commits that change no build input are not released

Task: DEV-DEPLOY-SKIP-NON-RUNTIME-CHANGES-20261117.

When the frontend commit is unchanged and every file changed between the served
backend commit and the candidate is outside the release build inputs, the deployer
returns `report_only_no_deploy` and dispatches nothing. The rule is
`is_non_build_input` in `scripts/auto_deploy_dev_pair.py` (one place):

- `.orchestrator/` and `ai-task-archive/` (both in `.dockerignore`);
- Markdown files in the repository root, and `*.md` under `docs/operations/` and `docs/reviews/`;
- the three closeout report paths already skipped before.

DEV-DEPLOY-SKIP-TEST-EVIDENCE-ONLY-20261201 extends the rule after a
[reader inventory](evidence/DEV-DEPLOY-SKIP-TEST-EVIDENCE-ONLY-20261201/build-input-inventory.json):
service `test_*.py`, service `conftest.py`, files under service `tests/` directories,
direct `acceptance/test_*.py` files, and deployment evidence files are skipped unless
an actual reader covers them. Coverage is per file or package subtree. Source Ingest's
runtime identity digest still reads its tests; Registry's smoke utility imports a
Governance test; the OODA seed validator opens a Source Ingest test. Those remain inputs.

`RETAINED_BUILD_INPUTS` is the single explicit list in the selector. A trailing slash
means a prefix; other entries are exact files. The current list is:

- `services/source_ingestion/`
- `services/governance/test_approval_authority.py`
- Under `docs/deployment/evidence/`, the prefixes:
  - `ep5-broker-tw-002/`
  - `RANKING-PNL-NORMALISATION-20261112/`
  - `lifecycle-projector/LIFECYCLE-PROJ-CAPACITY-001/managed-runs/`
  - `ep5-human-gate-input/`
  - `execution-sandbox-canary-activation-ready/`
  - `PAPER-DRAWDOWN-CURRENT0040-CONFIG-20261021/`
  - `H12-DRAWDOWN-POLICY-CONFIG-20261025/`
  - `H12-4923-DRAWDOWN-POLICY-CONFIG-20261101/`
  - `PAPER-PERSONA-BASELINES-20261105/`
  - `PAPER-DRAWDOWN-REBASELINE-INSTRUMENT-CLASS-20261107/`
  - `PAPER-SUCCESSOR-BASELINES-20261108/`
  - `mgmt-ops-003-gap/gap-002/`

All other files in those candidate classes are skipped. Runtime modules such as
`acceptance/persona_day.py`, `acceptance/probes/**`, and
`services/runtime-manager/smoke_test.py` remain build inputs. `docs/` as a whole
remains an input: services read contracts, the loop catalog, research notes and more.
The inventory distinguishes files opened/imported from paths merely reported as text
(for example, the imitation test named by the research disclosure report). It also
records retained directory walks, the two changed test packages in the December 1
incident, Dockerfile instruction locations and Root readers. Raw search output is
referenced by SHA-256 with exact commands to regenerate it; the committed summary
keeps every retained reader and one reader location for each retained prefix.

`test_repository_readers_are_covered_by_build_input_inventory` in
[`scripts/test_auto_deploy_dev_pair.py`](../../scripts/test_auto_deploy_dev_pair.py)
scans copied non-test code and configuration. New imports, candidate path references,
or directory walks, changed audited reader scopes, and a covered candidate absent
from the explicit list fail the existing required test job. When adding a reader,
update its inventory and retained coverage together. Reviewed non-reader sites use
a count and SHA-256 of their sorted file/kind/expression/scope keys. Any addition,
removal or changed scope invalidates that audit; imports still check excluded
targets independently. This adds no deploy gate or step.

Fail open: a truncated or diverged comparison, 300 or more files, any other path, or a
rename that crosses the boundary dispatches the release as before. The served commit is
the comparison base, so the next release that changes a build input carries the skipped
commits. Skipped commits stay merged on dev; they never become deployed by themselves.
The publish cut summary prints the skip with the changed file count and the served commit.
Evidence: `docs/deployment/evidence/DEV-DEPLOY-SKIP-NON-RUNTIME-CHANGES-20261117/evidence.json`.
The six-file `d1a21275a...974ba2921` regression now skips with count 6: neither changed
service test is inside the runtime-read Source Ingest package. Local replay is source
evidence. Hosted acceptance requires a later reconciler summary showing
`report_only_no_deploy` for an eligible served-to-candidate pair and no Root dispatch;
until that evidence exists, a merged selector change is reported as **merged**.
Selection cadence and the one compare call per candidate are unchanged; there is no
new runtime writer, recurring job, or storage growth.

## Quiet windows: no dispatch during trading or the persona daily cycle

Task: DEV-DEPLOY-QUIET-WINDOWS-20261118 (register RC1 / WP1.4; operator decision 2026-11-18).

`scripts/auto_deploy_dev_pair.py` holds the dispatch while the current UTC time is inside
a quiet window and returns state `held_quiet_window` with the window, `window_ends_at`
and `dispatch_allowed_from`. Windows are read from the single repository variable
`DEV_DEPLOY_QUIET_WINDOWS` by the `dev-pair` job of `nightly-publish-cut.yml` (no new
`workflow_dispatch` input). Syntax, UTC: `<days> HH:MM-HH:MM; <days> HH:MM-HH:MM`, where
days is `daily`, a range `mon-fri`, or a list `sat,sun`; a window does not cross midnight.

Default when the variable is unset or blank:
`mon-fri 00:30-05:30; daily 09:05-10:45` (Taiwan session Monday to Friday; persona
daily cycle every day). A malformed value fails closed to the defaults and the run
summary prints a WARNING naming the parse error.

**Operator change:** edit the repository variable (Settings, Variables, or
`gh variable set DEV_DEPLOY_QUIET_WINDOWS --body '...'`); it applies from the next run.

Rules:
- A window also holds a dispatch whose backend switch would fall inside it. Lead time
  used: 17 minutes (measured: backend containers recreated about 17 minutes after
  dispatch; a rollback follows about 12 minutes later, 29 minutes after dispatch, and is
  not predicted). So 00:13Z is held for the 00:30Z window; 00:12Z is not.
- A release already running when a window starts is never cancelled (`deployment_in_progress`
  is decided before the window check).
- Nothing is queued. After the window the next green-commit trigger or the `17 * * * *`
  fallback dispatches the newest green commit; greens that arrived inside the window
  collapse into that one release.
- The `cut` (publish snapshot) job is unaffected; only the dispatch is held. Newest-green
  selection and the failed-pair rule are unchanged.
- Every run summary shows `- state: <state>`; a held release prints the window and the
  time it ends, so it is not mistaken for a broken trigger.
- No new writer, no new recurring job.

**Remove after this is merged** (coordinator, on the development host): the temporary
systemd user timers and scripts that disable the whole workflow with `gh workflow disable`:
`claude-deploy-hold-pause-20261118` and `claude-deploy-hold-resume-20261118` (script
`~/claude-evidence/persona-day-deploy-hold-20261118/hold.sh`) and
`claude-trading-hold-resume-20261118` (script
`~/claude-evidence/trading-hours-deploy-hold-20261118/hold.sh`). Confirm the workflow is
enabled (`gh workflow list`) afterwards.

Evidence: `docs/deployment/evidence/DEV-DEPLOY-QUIET-WINDOWS-20261118/evidence.json`.

## Manual qualification on Linux

1. Use a private, per-run directory. Run `acquire --mode qualification --owner "$run_id"
   --state-file "$state"` with the short-lived lease credential. Keep the guarded command
   waiting for heartbeat readiness and capture its PID in the same Linux PID namespace.
2. Start `heartbeat-loop --owner-pid "$guarded_pid" --state-file "$state" --token-stdin
   --identity-json-out "$identity" --shutdown-json-out "$shutdown"`. Pass the credential
   only through a closed stdin pipe, with token variables removed from the heartbeat
   environment. Verify heartbeat identity before allowing work. The owner must live through
   the actual operation, including remote work. A launcher that exits early is unsafe.
   `--parent-pid` only signals failure. Outside Actions, omitting `--owner-pid` exits 64.
3. On command exit, wait for `reason=owner_exited` and `releaseStatus=released`. The loop
   checks Linux start ticks, treats zombies and PID reuse as exits, and releases only the
   original acquisition. If startup failed or release was not confirmed, use
   `release --state-file "$state"` with the original private state after work has stopped.
   Respect ownership loss and quarantine. Never force an unlock. Remove private run files
   after reviewing the result.

## Lease controller pin: single workflow source and legacy payload transition

Tasks: DEV-LEASE-CONTROLLER-PIN-SINGLE-SOURCE-20261209 (extends DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208; register RC1 / WP1.4, instances Root 48039381445 and Root 48095284903).

`.github/workflows/nonprod-deploy.yml` runs from the moving `dev` tip and is the trust root for
every dev environment lease operation (intentionally separate from the requested deployment
payload under `.target/`). Historically, `scripts/compensate_cross_repo_release.sh` inside the
payload also carried a hardcoded copy of `PINNED_LEASE_CONTROLLER_SHA`, `LEASE_CLI_SHA256`, and
`LEASE_WRAPPER_SHA256` (from `OPS-CROSS-REPO-RELEASE-CONTROLLER-001`, when only the current dev
tip could be deployed). Whenever the workflow bumped its lease controller pin, any older green
backend payload stopped after the frontend switch in `Verify and seal admitted final candidate`
and `Compensate rejected release to exact hosted baseline` with exit 75 (`lease controller is not
the pinned trust root`, Root 48039381445). Holding only in `scripts/auto_deploy_dev_pair.py`
(`DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208`) did not cover manual dispatches.

The workflow defines `DEV_LEASE_CONTROLLER_SHA`, `DEV_LEASE_CLI_SHA256`,
`DEV_LEASE_WRAPPER_SHA256` and `DEV_LEASE_COMPENSATOR_SHA256` once. The following rules
apply to DEV-LEASE-HEARTBEAT-ENDS-WITH-OWNER-R2-20261213.

- **Checked compensation launcher.** Final candidate verification and rollback both
  check the controller HEAD and launcher digest before running
  `.lease-controller/scripts/compensate_cross_repo_release.sh`. The launcher checks
  the workflow-supplied controller SHA and CLI and wrapper digests. It still uses
  `.target` for deployment and evidence helpers. This preserves the runner's actual
  `GITHUB_ACTIONS` value through `env -i` even for older payloads that dropped it.
- **Pre-lease transition guard for legacy payloads.** Payloads merged before this change still
  carry their own `PINNED_LEASE_CONTROLLER_SHA`. `Resolve and validate dev payload` (before the
  lease, build, and switch) checks `.target/scripts/compensate_cross_repo_release.sh`: if it still
  defines `PINNED_LEASE_CONTROLLER_SHA` and that commit differs from `DEV_LEASE_CONTROLLER_SHA`
  (or is malformed), the step fails closed and names both commits. This check
  covers manual and automated dispatches. The launcher digest must
  also match the current controller or the single previous unpinned script from
  `c4a92200e`. Those scripts differ only by the runner marker. Review compatibility
  and update the digest fixtures on future launcher changes.
- **No pin check in `scripts/auto_deploy_dev_pair.py`.** The dispatcher reads no workflow or
  payload pin and has no `held_lease_controller_pin_mismatch` state
  (`DEV-PAIR-LEGACY-PIN-HOLD-DELETION-20261210`): the selector only returns the served backend or a
  newer dev commit, all of which are after `DEV-LEASE-CONTROLLER-PIN-SINGLE-SOURCE-20261209`, so
  the hold could never trigger. The `Resolve and validate dev payload` check above is the single
  pin check.
- **Runner lifecycle.** Deploy, rollback, Agora, Taiwan market refresh and FinMind
  keep their existing runner-owned heartbeat and cleanup. The persona contract suite
  fetches the same immutable controller. Preserve the anchor commit when merging.
  No additional job, persistent file or credential is required.

See [owner-bound heartbeat evidence](evidence/DEV-LEASE-HEARTBEAT-ENDS-WITH-OWNER-R2-20261213/evidence.json)
and `docs/deployment/evidence/DEV-LEASE-CONTROLLER-PIN-SINGLE-SOURCE-20261209/evidence.json`
(previous dispatcher-only hold: `docs/deployment/evidence/DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208/evidence.json`).

## A frontend candidate also needs a green dev push integration gate

Task: DEV-PAIR-FE-CANDIDATE-GATE-GREEN-20261130 (register row "A Root is dispatched with a
frontend commit whose own dev integration gate already failed"; deploy pipeline, coordinator f4c32790).

For the frontend repository (`ajoe734/execute-plans`) a commit is a candidate only when its
newest dev push Branch CI run succeeded **and** its newest dev push run of
`pantheon-integration-gate.yml` for the same commit is `completed` with conclusion `success`.
A commit whose gate run is missing, not completed, or has any other conclusion is skipped and
the selection continues with the next older commit, exactly as for Branch CI. The conclusion
is read as GitHub reports it on the run (the latest attempt); job and step names are never read.
"Newest" is the highest run id for that commit in each workflow: an older successful Branch CI
run of a frontend commit does not outvote a newer failed one.

- **The backend rule is unchanged.** Backend commits are selected on Branch CI alone; the
  backend path never reads the gate. When no newer frontend commit qualifies, the existing
  fallback to the served frontend commit applies, so the backend can still move alone.
- **The gate includes a hosted BFF identity stability check** (steps *Resolve exact live BFF
  release identity* and *Verify live BFF release identity remained stable*,
  `release_identity_final`). A gate run that overlapped a deploy, so the hosted BFF changed
  while it ran, fails and is skipped like any other failure. This is deliberate: a false skip
  only holds that frontend commit back, while a false pick spends a Root slot and rolls back.
- **Recovery for a false skip: rerun that gate run.** Its conclusion becomes the latest
  attempt's, so the next selection picks the commit.
- **Summary.** Every skipped frontend commit prints one line in the publish cut summary,
  whatever the state: `- frontend gate skip: frontend <sha> held back (<gate run id>
  <status>/<conclusion> | no dev push run); older frontend <sha> used | served frontend <sha>
  used | no frontend commit selected; rerun that gate run to make the commit eligible`. The
  JSON result carries the same records under `frontend_gate_skips`. Skips seen by the
  pre-dispatch re-selection are kept too (marked `selection: pre_dispatch`, line suffix
  `at pre-dispatch re-selection`), including when the gate changed after inspection and the
  run ends `superseded_before_dispatch`, or when a new gate-red tip leaves the pair unchanged.
- **Budget.** No workflow file, deploy script, workflow input or recurring job changes. Per
  selection at most one extra GitHub list read (dev push runs of the gate), only when a
  frontend commit reaches the gate check; selection cadence is unchanged.

Evidence: `docs/deployment/evidence/DEV-PAIR-FE-CANDIDATE-GATE-GREEN-20261130/evidence.json`.

### Audit-free skip basis (DEV-DEPLOY-SKIP-DOCS-TOOLING-WITHOUT-READER-AUDIT-20261205)

Operator decision 2026-12-05: when every changed file between the served backend and the
candidate is under `.orchestrator/` or `ai-task-archive/` (both `.dockerignore`d) or is a
Markdown file under `docs/operations/` or `docs/reviews/` (referenced as strings only), the
selector reports `report_only_no_deploy` without calling `candidate_reader_audit`, even while
the reader guard is red. Root Markdown, every `docs/deployment` path and every
`RETAINED_BUILD_INPUTS` path are excluded. Any other file (service tests, acceptance tests,
`docs/deployment/evidence`, root Markdown, build inputs) keeps the 2026-12-02 rule: skip only
when the audit matches that exact candidate, otherwise deploy. The result carries `skip_basis`
(`audit_free_tooling_or_operations_markdown` or `reader_audit_matched`), printed in the
Hourly Publish Cut summary. Deterministic tests pin the `.dockerignore` entries and that no
inventoried reader covers `docs/operations/` or `docs/reviews/`. The reader guard, inventory,
required checks, workflows and failed-pair rule are unchanged; no new job or writer.
Hosted acceptance (first docs/operations-only candidate skips with the audit-free basis and
dispatches no Root; next code change still dispatches) is pending and recorded in evidence.

## An incompatible pair ends the Root before the lease

Task: DEV-DEPLOY-PAIR-CONTRACT-PRECHECK-20261211 (register RC1 / WP1.6 step 2a;
operator decision 2026-12-09T04:03:01Z: compare before deploy, dispatch no incompatible pair).

`deploy-dev` in `nonprod-deploy.yml` runs the requested frontend commit's own
`contract-drift-check.mjs` against the requested backend source before
`Generate immutable exact-pair admission before any dev switch`, the lease and every
hosted change. A nonzero exit fails the Root with `FE/BFF pair contract check failed
(exit N): backend <sha> frontend <sha>: <script message>`. The workflow comes from the
dev tip at dispatch, so the next dispatch after the merge carries it. The check sits in
the Root, not in `scripts/auto_deploy_dev_pair.py`, so manual and automatic dispatches
pass through the same step. The selector's existing rule that a failed pair is not
retried waits for a new commit on either side; no older backend is substituted and
there is no skip flag. Roots that failed this way: Root 48490847004 (`dced98806` +
`a3a7e322b`) and Root 94 / 48203338889 (`9e2fdd15d` + `0568a17c4`) are both rejected
by the check. Out of scope (step 2b and later): the `agora_compat_manifest.py` runs and
their exceptions, the v1_13 handoff binding, and the frontend gate's own contract check.

Evidence: `docs/deployment/evidence/DEV-DEPLOY-PAIR-CONTRACT-PRECHECK-20261211/evidence.json`.
