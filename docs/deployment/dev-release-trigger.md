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
commit while tip is not green). `scripts/test_isolated_l12_provider_workflow.py` and
`scripts/test_release_gate_current_run.py` do not pin `branch-ci.yml` (they cover
`nonprod-deploy.yml` and a stage0 workflow), so they are unchanged.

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

## Lease controller pin match: hold older backends across a pin bump

Task: DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208 (register RC1 / WP1.4, instance Root 48039381445).

`nonprod-deploy.yml` runs from the moving `dev` tip and checks out its pinned lease controller
trust root, while the dispatched backend payload runs its own `scripts/compensate_cross_repo_release.sh`
and enforces its own `PINNED_LEASE_CONTROLLER_SHA`. When a lease controller pin change merges on
`dev` before a green backend commit carries the new pin, dispatching an older green backend stops
after the frontend switch in `Verify and seal admitted final candidate` and
`Compensate rejected release to exact hosted baseline` (exit 75: `lease controller is not the pinned trust root`).

Right before `backend.dispatch("nonprod-deploy.yml", ..., ref="dev")`, after pre-dispatch
re-selection against `now_backend` (`backend.get_ref("dev")`) and the pre-dispatch busy check,
`scripts/auto_deploy_dev_pair.py` reads:

- every `Checkout pinned lease controller` step `with.ref` in `.github/workflows/nonprod-deploy.yml`
  at `now_backend`;
- `PINNED_LEASE_CONTROLLER_SHA` in `scripts/compensate_cross_repo_release.sh` at the selected
  backend commit; and
- `PINNED_LEASE_CONTROLLER_SHA` in `scripts/compensate_cross_repo_release.sh` at `now_backend`
  (deduplicated when the selected backend equals `now_backend`).

Rules:
- **Fail closed (`held_lease_controller_pin_mismatch`).** When any of those pins differ, the
  workflow's `Checkout pinned lease controller` refs disagree with each other, or any file/pin
  cannot be read or parsed as a 40-hex commit SHA, the dispatcher dispatches nothing and returns
  state `held_lease_controller_pin_mismatch` (exit 0) carrying `candidate_pin`, `workflow_pin`,
  `workflow_pins`, `dev_tip_compensate_pin`, and `dev_tip_sha` (the dev tip read for pre-dispatch
  re-selection).
- **Summary.** Next to `held_quiet_window`, the step summary prints `- state: held_lease_controller_pin_mismatch`
  and one line naming the candidate pin, workflow pin, and dev tip, stating that the release is
  held until a green backend carries the workflow pin and that this is not a broken trigger.
- **Self-releasing.** Nothing is queued and no operator action is needed. While newer pushes keep
  cancelling dev Branch CI, the older green backend stays held and visible in the summary; on a
  later green-commit trigger or the `17 * * * *` hourly fallback, once a green backend carries
  the workflow pin, the dispatcher dispatches it automatically.
- **Unchanged behaviours and scope.** Existing busy (`deployment_in_progress`), quiet-window
  (`held_quiet_window`), `superseded_before_dispatch`, `report_only_no_deploy`, and frontend
  gate-skip behaviours are unchanged. `nonprod-deploy.yml`, `compensate_cross_repo_release.sh`,
  and the lease controller do not change; no new gate is added to the deploy path.
- **Runtime budget.** No new recurring job, writer, or persistent state. At most three extra
  GitHub Contents API reads (`GET /repos/ajoe734/pantheon/contents/<path>?ref=<sha>`) per tick,
  only on ticks that reach the pre-dispatch step (two when candidate equals dev tip; zero on
  non-dispatch exits).
- **Residuals.** (1) A narrow race remains if `dev` advances to a different lease controller pin
  between this pre-dispatch read and GitHub resolving `ref="dev"` on `workflow_dispatch`;
  (2) manual dispatches of `nonprod-deploy.yml` bypass the pair dispatcher.

Evidence: `docs/deployment/evidence/DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208/evidence.json`.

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
