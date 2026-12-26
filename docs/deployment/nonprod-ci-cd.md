# Nonprod CI/CD

Status: current-state record of the nonprod deploy process. The current dev VM, GCP project, remote user, remote and worktree directories and FE/BFF origins are recorded only in [vm-dev-staging-prod-management-plan.md § 3.1](vm-dev-staging-prod-management-plan.md#31-dev), and a configured value there is not evidence of an accepted served pair. staging-live has no VM ([§ 3.2](vm-dev-staging-prod-management-plan.md)). The retired projects pantheon-lupin-dev-20260719 and pantheon-benjamin-20260528 and their VMs and hosts must not be deployed to or probed.

Status date: 2026-10-08

This is the repo-local CI/CD operating record for Pantheon dev and
staging-live.

The approved low-resource target plan for replacing unavailable staging,
adding production, and retaining VM/Compose as the primary runtime is
[`vm-dev-staging-prod-management-plan.md`](vm-dev-staging-prod-management-plan.md).
This file remains the current-state operating truth until each target-plan
phase has been implemented and accepted; the target plan must not be read as
proof that staging or production resources already exist.

The current implementation keeps the VM/Compose non-prod topology in the dev
GCP project and VM recorded in [§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev) and uses GitHub Actions for pinned VM
deployment:

- CI remains `Pantheon Stage 0 CI`.
- There is no image-publish workflow. `Publish images to Artifact Registry`
  (`.github/workflows/gcp-deploy.yml`) was retired by
  OPS-WORKFLOW-DEAD-HOST-DEFAULTS-20261007: its `GCP_*` variables named the
  retired `pantheon-benjamin-20260528` project, and no dev workflow or deploy
  script consumed its images.
- Dev deployment is an explicit exact-pair release from both repositories'
  protected `dev` tips. Publish snapshots never deploy.
- There is no staging-live deployment lane. The `deploy-staging-live` job and its `staging-live` dispatch choice and `master` push trigger were retired on 2026-10-08; staging stays unavailable until its future packet ([§ 3.2](vm-dev-staging-prod-management-plan.md)) is implemented.

## Workflows

| Workflow | File | Trigger | Role |
| --- | --- | --- | --- |
| Pantheon Stage 0 CI | `.github/workflows/stage-0-ci.yml` | PR, push, manual | changed target detection, baseline checks, focused verify, Docker build dry-run |
| Pantheon Nonprod Deploy | `.github/workflows/nonprod-deploy.yml` | hourly paired dev dispatch or manual dev | exact FE/BFF admission, VM checkout-to-commit, compensated FE/BFF switch, health/CORS smoke |
| Pantheon FE-BFF Integration Gate | `execute-plans:.github/workflows/pantheon-integration-gate.yml` | PR, push, controller dispatch | dev pushes publish a frontend candidate for 14 days. Dispatch builds the exact pair as a fallback. Neither path switches the frontend. |
| Pantheon Dev FE Deploy | `execute-plans:.github/workflows/pantheon-dev-fe-deploy.yml` | controller dispatch only | authenticate the exact gate artifact, probe the candidate, then atomically switch the hosted FE |
| Dev Taiwan Market Daily Refresh | `.github/workflows/dev-tw-market-refresh.yml` | daily `0 7 * * 1-5` (15:00 Asia/Taipei) or manual dispatch | execute bounded TWSE/TPEx market snapshot refresh on dev VM via `deploy_nonprod_vm.sh --refresh-only` |

## Lease recovery from transient GitHub failures

The dev deploy, cross-repository compensation, Agora acceptance and daily
market-refresh workflows use the same exact immutable lease-controller commit
and verify its script checksums. Updating `dev_environment_lease.py` alone
does not activate a fix: update those pins and the compensation fixture fetch
together. The deployment contract tests compare the pinned controller with the
shipped implementation so source-only fixes cannot silently remain inactive.

GitHub reads retry HTTP 500/502/503/504 and transport failures at most three
times, with 1s/2s backoff and a 5s timeout per request. A transient heartbeat
failure retries one complete renewal after at most 5s, rather than waiting
another normal 60s interval. An ambiguous write is never blindly replayed:
renewal re-reads the authoritative lease, revalidates its immutable ownership
and expiry, and uses the current blob SHA for compare-and-swap.

Authentication failures, malformed leases, changed owners, expired leases and
CAS conflicts remain terminal. Exhausted retries also fail closed and retain
the existing quarantine/compensation behavior. No retry extends local expiry
or uses the runner wall clock as ownership evidence; the GitHub `Date` header
remains authoritative. Guarded commands retain their periodic remote checks
and process-group termination on actual ownership or heartbeat loss.

### Primary GitHub quota exhaustion during an active lease

Each successful heartbeat renewal reads `x-ratelimit-remaining` and
`x-ratelimit-reset` from its own GitHub API responses without adding any lease
JSON field or extra write (still one lease file write per renewal). When
`x-ratelimit-remaining` is below `PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA`
(default `1500`), renewal writes `expiresAt` to at least `reset + 120s` and
never beyond the existing `3600s` TTL limit (`min(reset + 120s, now + 3600s)`).

If a later primary quota HTTP `403` (`x-ratelimit-remaining: 0` with
`x-ratelimit-reset` and authoritative `Date`) reaches the heartbeat or the
wrapper's remote `verify`, each waits for the reset only while server `now` and
the scheduled wakeup (`reset + bounded jitter`) stay strictly earlier than the
last verified `expiresAt` minus a `30s` safety margin. Each wait logs one
structured JSON line with `phase`, `rateLimitResetAt`, `waitSeconds`, and
`verifiedExpiresAt` (and `lease_cleanup` prints the heartbeat log into the Root
log on completion). After the reset, ownership is proved again with a fresh
authoritative read and a fresh CAS renewal before the Root continues. Resets
beyond the verified `expiresAt` minus the `30s` safety margin, secondary rate
limits (`429` or `Retry-After`), and `401`/`403` responses without rate-limit
evidence keep the fail-closed behavior unchanged.

Mutual exclusion is unchanged: `acquire` and stale takeover still treat any
lease with `expiresAt > now` as busy. Consequently, if a Root dies mid-run (or
is quarantined without releasing) after a low-quota renewal extended its
`expiresAt`, the extended lease can stay held until that written `expiresAt` —
up to `reset + 120s` and at most `3600s` (60 minutes) from the last successful
renewal (compared with `300s` for an unextended lease) — before another holder
can take it over.

## OpenClaw acceptance after deployment

The dev release deploys and verifies the exact FE/BFF pair before provider
authentication and AI functional acceptance. OpenClaw pairing, authentication,
provider quota, and live-answer failures are not deployment gates and do not
hold or quarantine the deployment lease. Basic BFF login/session validation,
tenant isolation, exact artifact checks, and rollback remain in force.

After the pair is served, use the existing
`scripts/openclaw-assistant-openclaw-live-smoke.sh` with the adapter's existing
service credential, then run the authenticated Management AI paper-action
journey. Record those results separately from deployment. The smoke still
returns nonzero on failure; a deployed pair does not mean AI is usable, and a
quota/auth failure is not an accepted AI journey. Do not repeat provider calls
when a known quota limit already explains the failure.

## Dev acceptance stage

`dev-acceptance-stage` runs after `coordinate-dev-release` succeeded, on every
dev release (automatic or manual). It runs
`scripts/dev_acceptance_stage.py`: the read-only `deployed-pair-identity` check,
the management crawl and the release probes in
`acceptance/probes/` (contract: `acceptance/README.md`). It is `continue-on-error`,
the script exits 0 on every outcome, nothing depends on the job, and it never rolls
back: the run conclusion measures deploys, the verdict measures acceptance.

- Verdict `acceptance`: `pending` (a required check such as the management crawl could
  not run), `passed`, or `failed` with `failed[]` listing each
  failing check or probe with its owning task or chain id, plus the evidence run.
- `deploymentState` and its five readers are unchanged. The run artifact
  `dev-acceptance-verdict-<run>-<attempt>` (30-day workflow retention) is the single
  record of a release verdict. The job holds no lease and writes nothing on the dev VM.
- Viewer identity: release probes receive the read-only viewer identity
  (`ACCEPTANCE_VIEWER_CLIENT_ID` from `vars.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID`, default
  `pantheon-dev-viewer-v1`, and `ACCEPTANCE_VIEWER_CLIENT_SECRET` from the existing
  `DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET`) as env of the `Run acceptance checks and probes`
  step only. Probes must never
  print it; captured output is redacted (`[redacted]`) for that secret and every
  `*_SECRET`/`*_TOKEN`/`*_PASSWORD` env value before clipping and writing the verdict.
  The job stays advisory.
- The release stage skips probes listed in `acceptance/state_probes.json`.
  The daily persona checks stay in `persona-day-acceptance.yml` and never decide a release verdict.
- Accepted baseline: the accepted baseline of record is the latest release whose verdict in
  its `dev-acceptance-verdict-<run>-<attempt>` artifact is `passed`; a `failed` or `pending` verdict leaves it where it was,
  and the next release whose stage passes advances it. No gate is added to the deploy path and
  nothing rolls back because of the acceptance stage.
- Reporting: a release is `deployed` after the deploy; it is `accepted` only when
  `acceptance=passed`. The run summary and the automatic checker report both separately.

### Dev state probes

`.github/workflows/dev-state-probes-acceptance.yml` runs after each successful
`Pantheon Nonprod Deploy` dispatch on `dev`, on weekdays at 11:30 UTC and on manual
dispatch. A failed release acceptance verdict still allows the probes to run when
deployment succeeded. A failed or cancelled deploy produces no state verdict.
The probes read the served pair without a lease or hosted writes and never block
or roll back a deploy.

The workflow conclusion carries no probe result. Read the
`acceptance-state-verdict-<run>-<attempt>` artifact (30 days) for each result and
compare `servedPair` with the deploy title in the run name. If the pair changes
during the checks, the verdict is `pending`.

#### Evolution and Research owner readback

For `probe:evolution-research-owner-readback`, run **Dev State Probes** on
`dev` with the existing pinned SSH transport. The runner checks the served
pair, probe owner and source revision. The served `operator-bff` container
builds the tenant's Research export, then runs its own probe and verifiers
after another pair check. Both invocations require the matching image
`GIT_SHA`. Only the viewer login uses POST. The probe reads BFF data on
`http://127.0.0.1:8001` and owner data with authenticated GETs on the Compose
network. No Caddy route, host port or additional principal file is required.

Set the following **GitHub Environment `dev`** variables and secrets. Use
separate read grants for the same single tenant. Leave
`RESEARCH_ALPHA_OWNER_CAPTURE` unset for live collection. A configured
protected capture file takes precedence over Research HTTP collection.

| Variable | Value | Dedicated secret |
| --- | --- | --- |
| `RESEARCH_ALPHA_OWNER_TENANT_ID` | Exact tenant claim of the existing viewer | — |
| `RESEARCH_OWNER_READ_URL` | `http://research-orchestrator-svc:8101` | `RESEARCH_OWNER_READ_TOKEN` |
| `EVOLUTION_RECOUNT_OWNER_URL` | `http://evolution:8093` | `EVOLUTION_RECOUNT_OWNER_TOKEN` |
| `EVOLUTION_RECOUNT_POSTMORTEMS_URL` | `http://postmortems:8091` | `EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN` |

Keep the existing viewer variable `DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID` and
secret `DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET`. The SSH settings are
`DEV_DEPLOY_SSH_HOST`, `NONPROD_REMOTE_USER`, `DEV_DEPLOY_SSH_KNOWN_HOSTS`
and secret `DEV_DEPLOY_SSH_PRIVATE_KEY`. Never substitute a BFF, scheduler,
worker or writer credential for an owner grant.

Configure the service side separately in the protected dev host Compose
environment before deploying the services. The state workflow only supplies
client credentials. Keep signing keys on the service side.

- **Research** requires a dedicated single-tenant `viewer` JWT for tasks,
  runs and alpha-replication entries. Verify with `PANTHEON_RESEARCH_AUTH_MODE=strict`,
  `PANTHEON_RESEARCH_JWT_SECRET`, `PANTHEON_RESEARCH_JWT_ISSUER` and
  `PANTHEON_RESEARCH_JWT_AUDIENCE`. Use a Research-specific audience.
- **Evolution** requires `EVOLUTION_AUTH_MODE=token` and
  `EVOLUTION_AUTH_ALLOWED_TENANTS` set to just that tenant. Set
  `EVOLUTION_READ_AUTH_TOKEN` to the dedicated recount bearer. It grants
  GET/HEAD only and must differ from `EVOLUTION_AUTH_TOKEN`.
- **Postmortems** requires a separate single-tenant `viewer` JWT verified
  with `PANTHEON_POSTMORTEMS_AUTH_MODE=strict`,
  `PANTHEON_POSTMORTEMS_JWT_SECRET`, `PANTHEON_POSTMORTEMS_JWT_ISSUER` and
  `PANTHEON_POSTMORTEMS_JWT_AUDIENCE`. Use a Postmortems-specific audience.
  The probe always requires a bearer even during the service's legacy
  anonymous-read transition. Keep `POSTMORTEMS_DEFAULT_TENANT_ID` aligned
  for drafts from resolved incidents.

The stage passes private inputs over SSH stdin. The reduced export stays in
memory. The probe receives the viewer login and the two recount bearers
without inheriting the BFF service environment. The stage rejects empty
or duplicate owner tokens, viewer secret reuse and unexpected origins.
Each service verifies its own grant. Tenant or revision mismatches and
incomplete reads cannot pass. Inspect the verdict
row for AC1, AC2, AC3, AC4 and AC6 on the served pair. Only five passes
establish this readback. No additional scheduled job or persistent storage
is introduced.

## Deployment Script

The workflow uses:

```bash
scripts/deploy_nonprod_vm.sh
```

For dev, the script SSHes directly to the fixed VM address through
`scripts/dev_vm_ssh.sh`, using the CI-only key and pinned host record from the
protected `dev` GitHub Environment. The script accepts only `--environment dev`;
the staging-live environment and its `control` and `exec` components were
deleted from it on 2026-12-09 (DEV-DEPLOY-SCRIPT-DEAD-PATH-DELETION-20261209).
The script snapshots the current human-facing remote checkout, prepares a managed clean deploy
worktree, starts the expected Compose stack from the pinned commit, and runs
health checks. Dev worktrees live under `DEV_DEPLOY_WORKTREE_ROOT` (script
default when unset: `~/pantheon-ci-deploy/managed-deploy-worktrees`). This
keeps CI deploys from overwriting operator or agent work in the human-facing
checkout (the `DEV_REMOTE_DIR` checkout of [§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev)).

The dev root deployment checkout is `DEV_DEPLOY_WORKTREE_ROOT/dev-root`
([§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev)). Inside `prepare_deploy_worktree` in `scripts/deploy_nonprod_vm.sh`,
the block between `BEGIN_DEV_DEPLOY_PATH_ISOLATION_PY` and
`END_DEV_DEPLOY_PATH_ISOLATION_PY` requires the root and the worktree to be
absolute paths with no dot traversal and no symlink component. Deployments
detach at the accepted backend runtime SHA.
Hosted probes derive their path from the same `DEV_DEPLOY_WORKTREE_ROOT`.

The workflow executes the deployment controller from its protected `dev`
controller checkout, not from the older accepted runtime payload. The
controller must advertise `dev-root-isolation-v1` before the workflow can
obtain the environment lease. Runtime source and images still come from the
exact compatibility-manifest-approved backend SHA.

For private repository fetches on the VM, GitHub Actions passes its short-lived
`GITHUB_TOKEN` only to the deploy SSH session. The token is used as a temporary
Git extra header for `git fetch`; it is not written into the VM git config.

Examples:

```bash
# Dev root stack
scripts/deploy_nonprod_vm.sh \
  --environment dev \
  --component root \
  --sha <commit-sha>

# Dev bounded Taiwan market refresh without redeploying
scripts/deploy_nonprod_vm.sh --refresh-only [--force] [--output <path>]

# Prove the latest closed Taiwan session only (no refresh, no stack change)
scripts/deploy_nonprod_vm.sh --refresh-only --preflight-only --output <path>
```

Emergency flags:

- `--allow-dirty`: permits a dirty remote checkout, but does not reset or
  discard files. Use only for an explicit hotfix.
- `--allow-example-env`: accepted and forwarded, but nothing reads it since the
  staging `exec` and `control` components were deleted; recorded as a residual
  finding for a later step.

## Dev Lane

The hourly workflow has two independent jobs: creating immutable `publish/v*`
snapshots and reconciling the dev FE/BFF pair. `scripts/auto_deploy_dev_pair.py`
checks both protected `dev` tips every tick, including frontend-only updates
and ticks with no new snapshot. For each repository it selects the newest commit
that has a successful dev-push Branch CI Gate run, is an ancestor of (or equal
to) the `dev` tip, and is ahead of the commit the host serves; the tip itself
need not be green, because `dev` merges every 5 to 10 minutes and cancels the
previous tip's run. A repository with no such commit keeps its served commit
while the other moves; `waiting_for_ci` is reported only when no green commit
ahead of the host exists. `up_to_date`, `report_only_no_deploy`,
`failed_pair_not_retried` and `superseded_before_dispatch` are evaluated against
the selected pair, not the tips. The Nonprod Deploy workflow accepts such an
older payload only if it is on `dev` and has a successful dev-push Branch CI run
(a commit off `dev` or without one is refused); the workflow definition comes
from the `dev` tip it was dispatched on, the deploy scripts from the payload
checkout, and the lease controller from its pinned revision. An active backend
or frontend deployment defers the check without cancelling it.

A pair whose latest completed Nonprod Deploy attempt failed or timed out is not
dispatched again; the tick reports `failed_pair_not_retried` with that run URL.
Attempts are matched by the exact `Dev release <backend> + <frontend>` run name,
so a later merge on either `dev` tip is a new pair and deploys normally. A
cancelled attempt does not block the pair, and neither does one whose
`Acquire shared dev environment lease` step failed: without the lease no later
step touches the VM, so the next tick retries that pair. The same holds when
`Refresh Taiwan market session under lease before stack mutation` failed (see
below); a failure in any later step still returns `failed_pair_not_retried`.
To retry the same pair after fixing the environment, dispatch Nonprod Deploy for it; a successful attempt makes the
pair `up_to_date`.

An already accepted hosted manifest and matching live BFF version produce
`up_to_date`. Otherwise the checker explicitly dispatches `nonprod-deploy.yml`
with both SHAs, strict auth, and the currently accepted persistent frontend
profile (`read-only` or `operator-live`). Temporary proof profiles are never
propagated. Releases are deploy-only: the deploy job runs build, switch and
stack health only, with no Taiwan market refresh, TAIFEX refresh, governed paper
baseline or canonical paper lifecycle probe (the dispatch inputs that used to
enable them were removed on 2026-12-09 after no run since 2026-12-01 used them).
Only an unhealthy stack rolls back. Their functional acceptance is the
verdict of the `dev-acceptance-stage` job (see "Dev acceptance stage").
Missing or unaccepted baseline evidence requires recovery through
the existing deployment flow. The checker can run without `--apply` to inspect
its decision without dispatching.

### Dev deploy: blocking set and advisory set

A dev deploy is build, switch and stack health
(`docs/deployment/SD_DEV_DEPLOY_ACCEPTANCE_SPLIT_2026-11-17.md` section 3.1).

**Blocking set** (a failure rolls back / compensates, as before): admission and
identity, the pre-lease FE/BFF pair contract check (see below), the environment lease, the prior-artifact baseline and candidate seal;
build, migration bootstrap, `compose up`, `/readyz` at the exact SHA, source SHA,
the auth gate, ingress, the exact component deployment check; the public BFF
smoke (health, exact version, CORS); frontend build, artifact authentication,
atomic switch and final verify.

**Pair contract check before the lease.** The `deploy-dev` step
`Check exact FE/BFF pair contract before any dev switch` runs after
`Resolve exact execute-plans dev payload` and before
`Generate immutable exact-pair admission before any dev switch`, so before the
lease and before any hosted change. It runs the requested frontend commit's own
`scripts/contract-drift-check.mjs` (default read-only check mode, Node built-ins
only: no install, no network) with `PANTHEON_CONTRACT_ROOT` set to the `.target`
checkout of the requested backend commit. The frontend files come from a detached
`git worktree` of `.agora-frontend` at the resolved frontend SHA under `RUNNER_TEMP`,
so `.agora-frontend` stays on the frontend ref for later steps; the step removes the
worktree whether the check passes or fails. A nonzero exit ends the job with one line
naming the backend SHA, the frontend SHA and the script's last message; later steps,
the lease and the `coordinate-dev-release` job do not run. There is no skip input,
flag, `if`, or `continue-on-error`. Manual and automatic dispatches share this one
check; the automatic pair selector does not carry a copy. Task:
DEV-DEPLOY-PAIR-CONTRACT-PRECHECK-20261211 (register RC1 WP1.6 step 2a); evidence:
`docs/deployment/evidence/DEV-DEPLOY-PAIR-CONTRACT-PRECHECK-20261211/evidence.json`.

**Advisory set** (runs after the switch; records its real result; never rolls
back, never fails the deploy job and is not part of `complete_success`):

- workflow steps: Agora restart persistence smoke;
- deploy-script checks: `verify_dev_paper_fleet`,
  `verify_dev_evolution_daily_sweep`, `verify_trade_journey_residual_dev.sh`,
  `verify_bounded_source_refresh_readback` (run through `run_dev_advisory_check`).

Lease-guarded steps cannot use `continue-on-error`: the pinned lease guard stops
the heartbeat and quarantines the lease whenever its command exits non-zero.
They therefore run the guarded child through `guarded_advisory`, which hands the
guard an exit 0 and returns the real exit code from a result file; the step
records the real result and exits 0. The deploy script prints one
`ADVISORY_CHECK_RESULT {json}` line per check. The step "Record advisory
functional check results" collects both into
`summary.json` (`deployment: deployed`, `acceptance: passed|failed|pending`,
failing checks) in the `pantheon-dev-advisory-checks-<run>-<attempt>` artifact
and in the run summary, so a release with failed checks is visible as deployed
with acceptance not passed.

Dev functional checks are always advisory. The strict mode that a repository
variable could switch on was removed on 2026-12-09 (the variable was never set),
and on the same date the `--strict-functional-checks` option and the
`PANTHEON_DEV_STRICT_FUNCTIONAL_CHECKS` remote variable were removed from
`scripts/deploy_nonprod_vm.sh`; advisory result files keep their fields and
record mode `advisory`. The empty-host `PANTHEON_DEV_BOOTSTRAP_PREDECESSOR`
lease override, the controller's `bootstrap_predecessor` admission, the
Management AI attachment bucket preflight and create path (no `nonprod-deploy`
run since 2026-12-01 had the bucket configured; the local attachment store is the
only path), and the `declare -F` guards around functions the same script always
defines were removed with it.

The existing release workflow admits the exact current pair before any switch.
Once admitted, new dev merges queue work for the next tick: the active release
keeps its source SHAs, compatibility manifest and authenticated artifacts. Child
workflows check protected-history ancestry rather than replacing the candidate
with a later branch tip. Completed controllers cannot replay superseded pairs;
the existing live-predecessor CAS and rollback remain mandatory.

The hourly job reports `waiting_for_ci`, `deployment_in_progress`, `ready`,
`dispatched`, `failed_pair_not_retried`, or `up_to_date`, with the deployment
run URL when applicable.
Dispatch success is not hosted acceptance. Follow Nonprod Deploy and verify the
served manifest, live version, candidate/post-switch probes and required product
journeys. A failed release must restore the exact previous FE/BFF artifacts.

Normal dev delivery enters through GitHub Actions, not through an operator
locally SSHing to the VM and running Compose by hand. Use `Pantheon Nonprod
Deploy` from the workflow's `dev` ref with:

```text
environment=dev
component=root
ref=<exact-current-pantheon-dev-sha>
frontend_sha=<exact-current-execute-plans-dev-sha>
dev_auth_profile=strict
```

The workflow rejects branch names, `main`, older ancestors, task-branch
commits, and any pair that is no longer the two repositories' exact `dev`
tips. The deploy script executes on the dev VM through the same direct-SSH
transport used by its VM-backed acceptance probes. It never falls back to
`gcloud compute ssh`, so a missing key or mismatched host record fails before
the remote Compose transaction starts.

Target:

- VM, GCP project and public BFF: the dev values recorded in [§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev)
- compose project: `pantheon`
- compose file: `docker-compose.yml`

Guardrails applied by the deploy script:

```env
PANTHEON_ENV=dev
PANTHEON_LIVE_BROKER_ENABLED=false
PANTHEON_BFF_CORS_ORIGINS=<DEV_BFF_CORS_ORIGINS list>
```

The deploy script starts from the workflow `DEV_BFF_CORS_ORIGINS` value, appends `DEV_BFF_CANONICAL_CORS_ORIGIN` and `DEV_BFF_REQUIRED_CORS_ORIGINS` (`append_csv_unique`), exports the result as `PANTHEON_DEV_BFF_CORS_ORIGINS` and passes it as `PANTHEON_BFF_CORS_ORIGINS`.

Agora frontend/BFF deploys generate and pass a candidate-specific compatibility
manifest before the VM stack is treated as deployable:

```bash
python3 scripts/agora_compat_manifest.py write \
  --output <candidate-dir>/release-compatibility-manifest.json \
  --frontend-root <execute-plans-checkout> \
  --backend-dev-ref refs/remotes/origin/dev \
  --frontend-dev-ref refs/remotes/origin/dev \
  --backend-runtime-commit <exact-pantheon-dev-sha> \
  --frontend-runtime-commit <exact-execute-plans-dev-sha> \
  --compatibility-status accepted

python3 scripts/agora_compat_manifest.py deployment-gate \
  --manifest <candidate-dir>/release-compatibility-manifest.json \
  --frontend-root <execute-plans-checkout> \
  --backend-dev-ref refs/remotes/origin/dev \
  --frontend-dev-ref refs/remotes/origin/dev \
  --backend-runtime-commit <exact-pantheon-dev-sha> \
  --frontend-runtime-commit <exact-execute-plans-dev-sha> \
  --evidence-out <candidate-dir>/release-candidate-ledger.json
```

Use `verify --allow-pending` only as a repo sanity check for a deliberately
non-accepted candidate. Actual dev deployment requires
`compatibility_status=accepted`, exact backend/frontend runtime and handoff
commits reachable from both protected `dev` branches, matching v1.13
bundle/OpenAPI/capability/generated-type hashes, exact handoff bytes, and the
full advertised Agora capability set. The dev workflow performs this check
from a clean protected-`dev` gate-controller checkout and compares the accepted
backend and frontend runtime identities to the resolved pair. The deterministic
`release_candidate_id` is the SHA-256 identity of the compatible pair and its
manifest. The workflow also records the currently hosted FE/BFF SHAs and
uploads the ledger, generated manifest, and rollback baseline as one immutable
GitHub artifact before the environment lease or any switch. A pending,
rejected, tampered, stale, `main`-only, or arbitrary payload cannot reach the
switch path.

The accepted release transaction is ordered:

1. Resolve the exact protected Pantheon `dev` tip and the exact FE candidate
   SHA. For a pre-merge FE candidate, `frontend_ref` identifies the candidate
   branch and is checked against its remote tip; workflow definitions are still
   dispatched from trusted `execute-plans/dev` code, so an unmerged branch
   cannot replace the controller itself.
2. Generate and seal the immutable compatibility ledger and hosted rollback
   baseline.
3. Deploy the exact BFF candidate under the shared environment lease and pass
   BFF health/version/CORS and existing governed smokes.
4. After checking the served BFF and predecessor manifest,
   `scripts/cross_repo_release_controller.py` verifies the Pantheon dev
   workflow dispatch named `Dev release <backend SHA> + <frontend SHA>`.
   For `read-only` and `operator-live`, it looks up the newest execute-plans
   dev push integration gate for the exact frontend SHA. Only a completed,
   successful run qualifies. A newer failure rules out an older success.
5. Starting with the latest attempt, find the most recent attempt that ran
   `integration-gate`. That job must have succeeded and have exactly one
   unexpired `pantheon-fe-frontend-candidate-<frontend SHA>-attempt-<n>`
   with a valid ID, SHA-256 digest and more than the deploy timeout left
   (default 5,400 seconds). Missing, ambiguous or incomplete results, lookup
   errors, ineligible controllers and other profiles or environments use the
   existing `Release candidate <id>` dispatch and its exact-pair artifact.
6. Dispatch `pantheon-dev-fe-deploy.yml` once with the selected gate run ID.
   The workflow authenticates the artifact and binds it to the admitted pair.
   Even an unchanged frontend must switch so `deployment.json` records the
   new `bffCommit`. The controller rereads the served FE, BFF and pair ID.
   A failed switch never triggers a second gate selection.
7. The existing failure policy applies to both sources. A failed gate or
   pre-switch deploy can leave a healthy backend deployed and unaccepted
   only when the unchanged frontend passes the compatibility and identity
   checks. Other rejections follow the existing compensation path.

In `release-controller-accepted.json`, `integration_gate` retains `run_id`,
`url` and `conclusion`. For `source=push`, `artifact_name` and
`artifact_expires_at` identify the reused candidate. For `source=dispatch`,
those fields are null and `fallback_reason` explains the decision. The
controller also logs the reason before dispatch in case the fallback fails.
The post-deploy acceptance verdict is separate from this controller receipt.

Historical pre-controller verified dev root deploy, 2026-06-11:

- GitHub Actions run `27357842338`
- ref `0d9fe5864a9b39b1775dcc94da91a54357cdeb9d`
- CI job `Nonprod deploy` completed in `10m17s` with `Deploy requested VM
  stack` and `Public BFF smoke` successful.
- public BFF health/CORS smoke passed

Post-deploy smoke:

- local VM BFF `/health`
- local VM BFF `/readyz`
- public HTTPS BFF `/health`
- CORS preflight for the Pantheon-owned dev FE origin

## Staging-Live Lane

Retired on 2026-10-08: `Pantheon Nonprod Deploy` has no `deploy-staging-live` job and no `staging-live` dispatch choice or `master` push trigger. Staging stays unavailable until its future packet ([§ 3.2](vm-dev-staging-prod-management-plan.md)) is implemented.

Target:

- none: staging-live has no VM ([§ 3.2](vm-dev-staging-prod-management-plan.md)). The former control and execution VMs
  and staging BFF host belonged to the retired `pantheon-benjamin-20260528`
  project, and its former staging IP now belongs to a third party; historical
  detail lives in [`staging-live-topology.md`](staging-live-topology.md).
- design intent once ephemeral staging exists:
  - VM1: compose project `pantheon-control`, `docker-compose.control.yml`
  - VM2: compose project `pantheon-exec`, `docker-compose.exec.yml`

Normal full deploy order:

1. VM2 execution stack
2. VM1 control stack
3. VM1 to VM2 runtime-manager reachability
4. public staging BFF health
5. staging Lovable CORS preflight

Staging should have real machine-local env files on the VMs:

```text
env/prod-exec.env
env/prod-control.env
```

Do not place broker/TWS/exchange secrets in GitHub variables, Lovable env vars,
or VM1 control env. VM2 remains the broker-secret boundary.

## Required GitHub Configuration

The repository variables that named the retired staging identities (`STAGING_BFF_URL` `GCP_DEPLOY_PROJECT_ID` `GCP_WIF_PROVIDER` `GCP_DEPLOY_SERVICE_ACCOUNT` `GCP_SERVICE_ACCOUNT` `STAGING_CONTROL_VM` `STAGING_EXEC_VM` `STAGING_CONTROL_REMOTE_DIR` `STAGING_EXEC_REMOTE_DIR` `STAGING_EXEC_HEALTH_URL` `GCP_PROJECT_ID` `GCP_PROJECT_NUMBER` `GCP_BUILD_STAGING_BUCKET`) were deleted on 2026-10-08; no workflow reads them.

Optional deploy-specific variable:

```text
DEV_GCP_DEPLOY_PROJECT_ID
DEV_GCP_WIF_PROVIDER
DEV_GCP_DEPLOY_SERVICE_ACCOUNT
```

The `DEV_GCP_*` variables override the workflow defaults in `nonprod-deploy.yml`. The
`DEV_GCP_DEPLOY_PROJECT_ID` and `DEV_GCP_DEPLOY_SERVICE_ACCOUNT` workflow
fallbacks name the dev project of [§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev). The `DEV_GCP_WIF_PROVIDER` fallback
names a workload identity pool that § 3.1 does not record, so
`DEV_GCP_WIF_PROVIDER` must be set; the dev release job reads it for its
rollback authentication. `validate_target_selection` in
`scripts/deploy_nonprod_vm.sh` refuses the retired projects.

`GCP_PROJECT_ID` and `GCP_BUILD_STAGING_BUCKET` were read only by the retired
image-publish workflow; no workflow reads them now. `GCP_BUILD_STAGING_BUCKET`
is the Cloud Build source staging path and has no current value; it must name a
bucket in the image-publishing project (`GCP_PROJECT_ID`) if that workflow is
ever restored, because the retired workflow's fallback named a bucket in the
retired `pantheon-benjamin-20260528` project.

Dev uses `DEV_GCP_DEPLOY_PROJECT_ID`; this prevents a suspended or stale staging project variable from silently redirecting dev deployment.

Dev VM transport is configured by the protected `dev` GitHub Environment:

- secret `DEV_DEPLOY_SSH_PRIVATE_KEY`: dedicated unencrypted CI private key;
- variable `DEV_DEPLOY_SSH_KNOWN_HOSTS`: pinned OpenSSH host entry for the
  fixed dev address; and
- variable `DEV_DEPLOY_SSH_HOST`: the dev address of § 3.1.

The matching public key is installed once in the `authorized_keys` of the
account named by `NONPROD_REMOTE_USER` in § 3.1. The workflow materializes both
files under `RUNNER_TEMP` with mode `0600`; neither file is written into a
checkout. GCP WIF remains only for the GCP API calls in `Pantheon Nonprod
Deploy` (the dev release rollback).

`COORDINATION_REPO_TOKEN` is required by the dev environment lease and by the
Pantheon controller's exact workflow dispatches into
`ajoe734/execute-plans`. Its repository access must be limited to the
coordination branch and the two named execute-plans workflows needed by this
transaction.

Recommended GitHub Environments:

- `dev`: no reviewer required; exact-pair admission and the shared environment
  lease remain mandatory before any switch.
- `staging-live`: no workflow references it since 2026-10-08 (the Stage 0 live-evidence choice was retired the same day); the empty GitHub Environment is removed.

## Remote deployment identity

Dev uses its dedicated public key on the dev VM of [§ 3.1](vm-dev-staging-prod-management-plan.md#31-dev); GitHub's deploy
identity does not need Compute Instance Admin or permission to add temporary
SSH metadata. Staging-live still requires its deploy identity to reach:

- the staging control VM
- the staging execution VM

These apply once ephemeral staging exists; staging-live has no VM today.

Use a separate deploy service account if possible.

Required staging permissions depend on its VM SSH posture:

- OS Login posture: grant Compute OS Login permissions for the deploy identity.
- Metadata SSH key posture: grant the deploy identity the Compute permissions
  needed by `gcloud compute ssh` to inspect instances and add temporary SSH
  keys.
- Default Compute service account posture: grant the deploy identity
  `roles/iam.serviceAccountUser` on
  `<project-number>-compute@developer.gserviceaccount.com`
  attached to each staging VM, because `gcloud compute
  ssh` checks access to the service account attached to the VM before adding
  temporary SSH metadata.
- Cloud Build submitter posture: grant `roles/serviceusage.serviceUsageConsumer`
  and write access to the configured build source staging bucket.

Keep this identity narrower than the runtime service accounts. It should deploy
VM compose stacks, not read broker secrets from Secret Manager.

## Promotion Contract

An immutable `publish/v*` snapshot is a promotion input and historical source
identity; it is not a dev deployment. Dev delivery is the explicit exact-pair
controller run described above. There is no staging-live promotion lane since the staging-live job was retired on 2026-10-08.

### Whole-stack dev compensation

Dev compensation restores every Compose service recorded in the pre-mutation
baseline, not only the three sealed BFF images, and proves it with a bounded
readback (900 s inside the 60 minute step). Design, scope flag, prune safety and evidence:
`docs/deployment/dev-exact-artifact-rollback.md` ("Whole-stack compensation").

## Rollback

The deploy script writes a pre-deploy snapshot on each VM under:

```text
~/pantheon-deploy-snapshots/
```

For a rejected paired dev release, rollback is automatic and fail-closed:

- execute-plans must leave or restore the recorded frontend symlink;
- Pantheon restores the recorded BFF SHA under a fresh environment lease;
- both hosted identities must equal the pre-switch baseline;
- the rejected run fails even when compensation succeeds, so it cannot be
  mistaken for an accepted release.

Do not manually dispatch an older dev SHA: the controller deliberately rejects
anything except the current protected `dev` tips. If an already accepted dev
pair must be reverted later, land the revert through normal PRs in both
repositories as needed, then release the new exact `dev` pair. Emergency VM
snapshot recovery remains an operator procedure and must be followed by a
controller release that restores repository/deployment identity agreement.

Pantheon dev frontend delivery does not use Lovable publish state.

## Dev steady-state restart-loop check

After the dev switch and after a restore, every steady Compose service is sampled
twice (>= 90 s apart, read-only `docker inspect`). Restart-count growth, OOMKilled
or a restarting state fails the deploy as `steady_service_restart_loop` and
triggers the normal compensation path. Healthcheck status and readiness contents
are deliberately not criteria. Details:
`docs/deployment/dev-exact-artifact-rollback.md`.
