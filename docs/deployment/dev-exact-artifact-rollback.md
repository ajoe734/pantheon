# Dev exact-artifact rollback design and acceptance boundary

`scripts/dev_release_artifacts.py` is the low-level byte-preserving library.
The driver and workflow integration described below do not constitute hosted
acceptance until an actual deployment and rollback readback complete. Targets are
`operator-bff`, `agora-interaction-worker`, and `loop-run-projector-scheduler`.
Rollback does not restart upgraded business owners, the principal issuer, or
databases. It does not undo migrations, issue credentials, or reopen a terminal
paper provisioning saga. The FE controller separately owns the FE symlink CAS.

`capture_images` resolves one healthy Compose container per service, records
each actual image ID and observed optional OCI/registry metadata, saves exact
IDs to private archives, hashes the bytes and rechecks running IDs. Archives
are outside Docker's image-prune domain. There is no automatic deletion.
Missing metadata stays missing; an image config ID is not a registry digest.

The caller must seal the returned component manifest into the authenticated
outer release admission and supply its separately trusted byte digest to
`validate_images`/`restore_images`. The outer admission must bind dev VM/project,
run/attempt, release candidate, source pair, baseline FE evidence and compatible
Compose configuration. The primitive does not authenticate source admission.

`restore_images` requires dev, a lease-check callback and byte-verified Compose
files. It validates all archives before loading any, reloads missing images
only from those archives, then uses exact image overrides and
`--no-build --pull never --no-deps` for the three fixed services. It does not
prepare principals or invoke the generic BFF deploy. The callback must be
backed by the existing pinned lease watchdog; a callback alone is not a new
authority. Readback returns image evidence only, not whole-release success.

`capture_frontend`/`verify_frontend` are read-only. They compare the qualified
managed symlink target, canonical dist digest and deployment.json byte digest
separately. The canonical dist algorithm follows FE asset-manifest v1, excluding
deployment.json; cross-repo parity can be checked by setting
`PANTHEON_FE_RELEASE_CANDIDATE_HELPER` to the real separate frontend
`scripts/release-candidate.mjs`. FE source admission, secret scanning, atomic CAS
switching and browser probes remain frontend/controller responsibilities.

## System analysis: source equality cannot prove rollback

An old source commit rebuilt today can produce different image bytes. A
successful `/bff/version` response with the prior SHA is therefore insufficient.
Likewise, a current GitHub tip, a passed build, and a historical browser fixture
do not prove which FE symlink or BFF image is serving requests.

| Identity | Meaning | Independent verification |
| --- | --- | --- |
| Source SHA | Exact admitted repository commit | Protected dev and release admission |
| Docker image ID | Actual image configuration/content identity | Private Docker inspect before/after |
| Registry digest | Registry manifest digest, when one exists | Observed metadata; absence stays absent |
| Archive digest | SHA-256 of retained Docker save bytes | Rehash before load; not an image ID |
| FE dist digest | Canonical FE asset manifest, excluding deployment.json | Independent FE helper parity and hosted files |
| FE manifest digest | Exact deployment.json bytes | Hosted file and HTTPS response |
| Actions artifact digest | ZIP bytes transported between jobs | Externally supplied upload-action digest |

## System design and execution sequence

The existing immutable lease controller remains the authority. Its commit and
both source checksums are unchanged; the new transport does not acquire,
transfer or renew a lease. All operations are restricted to the current dev VM
from `vm-dev-staging-prod-management-plan.md`, never a retired project or host.

1. Admit the current exact FE/BFF source pair and observed prior pair. Inside
   the pinned guard, capture the actual three prior images, qualified FE target,
   dist/manifest hashes, prior Compose blob and two allowlisted nonsecret BFF
   config values. Retain images in the VM's private artifact store, outside
   Docker pruning. Upload only the sealed metadata before candidate mutation.
   Capture admits only a live BFF equal to the admitted previous backend (the
   served BFF when the latest backend-switching Root ended `deployed_not_accepted`
   with the frontend unchanged; otherwise the FE manifest backend) so any
   unexplained drifted live BFF fails closed before the lease and before mutation;
   capture, seal-candidate and verify may record an image's literal dev_login_enabled false.
2. Build the candidate without changing running containers. The stable VM
   driver verifies the candidate Compose service/build ownership and each
   built image's exact source revision. It publishes `candidate-images.json`
   and an immutable three-service image-ID override.
3. The remote shell emits one typed candidate receipt. The runner validates the
   eight-field identity, baseline seal, current guard identity, source/image
   map and override bytes. Only after exclusive creation, file fsync and parent
   directory fsync does it send the matching digest ACK. No ACK means no up.
   Candidate start/recreate commands use the admitted image-ID override.
4. Save/upload the candidate receipt even when subsequent deployment fails.
   A successful FE gate/switch requires both artifact uploads, candidate receipt
   validation, BFF deployment and exact public source smoke. Cross-job download
   verifies the exact Actions artifact ID, run/attempt name, expiry, authenticated
   metadata digest and actual ZIP digest before accepting fixed regular files.
5. All three compensation entrances use the stable artifact driver: the VM's
   internal failure path, same-run workflow compensation, and cross-repository
   FE rejection compensation. Same-run local evidence and Actions-download
   evidence have distinct validated provenance; an upload failure must not
   erase a valid runner-local rollback receipt. No source-only success or
   image-rebuild fallback is permitted.
6. Before loading/replacing anything, verify the already-restored prior FE
   target/bytes and require every current scoped container image to be its
   admitted prior or candidate image. Recheck the container snapshot immediately
   before mutating Docker requests. A failed candidate's typed unavailable
   HTTP/connection observation can permit recovery; TLS failures, malformed
   successful responses and known source conflicts cannot. Docker does not
   provide atomic conditional Compose up, so the outer guard remains necessary.
7. Verify exact prior image IDs, exact FE target/dist/manifest, the two nonsecret
   config fields and unchanged protected-owner identities during restore.
   Restore always requires the server-bound viewer readback.
8. Return to the same admitted final sealed candidate bytes (`restore-final` or
   `restore --target final`). Rollback recovery or drill closeout must
   authenticate the retained `candidate-bundle.json` and its immutable archives
   in the private artifact root before switching. The live FE symlink must
   already point to the admitted candidate frontend target and pass dist/manifest
   checks. Strict runtime auth posture, CAS check over admitted prior/candidate
   images, and unchanged protected-owner identities are required before any
   recreate. Docker recreate uses exact image overrides with
   `--no-build --pull never --no-deps`, without rebuilding, pulling, or
   resealing. Readback verifies the exact candidate image IDs, candidate backend
   version, and authenticated viewer readback.
   Require HTTPS source/health, anonymous/invalid-token denial, and server-bound
   authenticated viewer/tenant/session readback. Release/quarantine decisions
   use this complete evidence, never the source SHA alone.

### Supported invocations for final verify and same-final return

Final verification and same-final return (`restore-final`) reuse the existing guarded remote transport and driver without ambient PWD assumptions or rebuilding:

1. **Final verify and candidate seal creation**:
   ```bash
   bash scripts/deploy_nonprod_vm.sh \
     --environment dev \
     --component bff \
     --sha "${CANDIDATE_BACKEND_SHA}" \
     --project-id "${GCP_DEPLOY_PROJECT_ID}" \
     --artifact-verify \
     --artifact-target final \
     --artifact-readback-out "${RELEASE_EVIDENCE_DIR}/candidate/candidate-frontend.json"
   ```
   This passes `--target final` to the remote artifact driver, selects the explicit candidate Compose configuration via `resolve_dev_candidate_compose`, verifies the FE distribution and deployment manifest against their sealed digests, and records the validated candidate frontend seal to `candidate/candidate-frontend.json`.

2. **Same-final return (`restore-final`)**:
   ```bash
   bash scripts/deploy_nonprod_vm.sh \
     --environment dev \
     --component bff \
     --sha "${CANDIDATE_BACKEND_SHA}" \
     --project-id "${GCP_DEPLOY_PROJECT_ID}" \
     --artifact-restore-final \
     --artifact-readback-out "${RELEASE_EVIDENCE_DIR}/candidate-readback.json"
   ```
   Or via the release compensation helper:
   ```bash
   PANTHEON_DEV_ARTIFACT_TARGET=final \
   PANTHEON_DEV_ARTIFACT_OPERATION=restore-final \
     bash scripts/compensate_cross_repo_release.sh
   ```
   This binds `DEPLOY_SHA` and `lease.expectedBackendSha` to the candidate backend SHA, verifies that `candidate-frontend.json` and candidate image receipts exist and match their admitted digests, and performs an exact Compose recreate using `--no-build --pull never --no-deps`.

### FE Owner restore-sealed and Helper Reuse

1. **FE Owner Delegation**:
   When restoring artifacts (`restore` or `restore-final`), `deploy_nonprod_vm.sh` invokes the frontend owner script (`scripts/deploy-dev-vm.sh`) with:
   - `PANTHEON_DEPLOY_ACTION=restore-sealed`
   - `PANTHEON_DEPLOY_PROFILE=operator-live`
   - `PANTHEON_DEPLOY_LEASE_DELEGATED=true`
   - `PANTHEON_DEPLOY_LEASE_OWNER=pantheon-dev-deploy`
   - `PANTHEON_DEPLOY_SEALED_FROM_JSON` and `PANTHEON_DEPLOY_SEALED_TO_JSON` (carrying the reversed seals)
   This restores the hosted FE symlink via the authoritative frontend deploy owner under the active delegated lease before the BFF containers are started. If the live symlink already matches the target release, the switch is safely identified as redundant and skipped without error.

2. **Deduplicated Release Verification**:
   The workflow step `final_artifact_verify` reuses `scripts/compensate_cross_repo_release.sh` with `PANTHEON_DEV_ARTIFACT_OPERATION=verify` and `PANTHEON_DEV_ARTIFACT_TARGET=final`. This deduplicates the lease lifecycle (acquire, heartbeat, verify, release) and error handling, ensuring identical lease ownership semantics between compensation rollback and candidate admission verification.

3. **Credential Preflight Isolation**:
   `deploy_nonprod_vm.sh` enforces full actor credential checks (`VIEWER`, `APPROVER`, `RISK_OWNER`, `OPERATOR_A`, `OPERATOR_B`) and human-provisioned OpenClaw tokens for normal VM deployment routines. During `--artifact-verify`, deploy-time runtime credential preflights are bypassed because verification probes already-deployed containers without recreating services. Conversely, during `--artifact-restore` and `--artifact-restore-final`, full runtime credential checks are retained because restoration recreates container services via docker-compose; missing credentials fail closed before any FE or container mutation is attempted.

4. **FE Controller Version Binding**:
   `compensate_cross_repo_release.sh` reads the run ID retained in `release-controller-accepted.json` and resolves that run's immutable `head_sha` through the existing `GitHubClient.get_run`; that is the admitted FE controller commit (not the FE candidate SHA or the BE controller SHA). It is exported as `PANTHEON_DEV_FE_CONTROLLER_SHA` and forwarded to the VM. FE `restore-sealed` exits before the FE controller's own expected-HEAD and tracked-clean checks, so `deploy_nonprod_vm.sh` applies the same semantics before executing the script: the script must be the checkout's `scripts/deploy-dev-vm.sh`, the checkout HEAD must equal the admitted commit, and the script plus `scripts/atomic-symlink-cas.py` and `scripts/atomic-release-manifest.py` must be tracked and unmodified. `restore-final` fails closed when no admitted identity is supplied. No controller service, lock, or copy of FE code is added.

5. **Candidate Compose Context and Retirement**:
   The final verify receives `PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE` as `<DEV_DEPLOY_WORKTREE_ROOT>/dev-<root|bff>/docker-compose.yml` (the layout of `prepare_deploy_worktree`; `component=bff` selects `dev-bff`) plus `PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPONENT`. The direct deploy remote resolver keeps its existing `$HOME/pantheon-ci-deploy/managed-deploy-worktrees` default, but compensation and the workflow's local prepare do not: final compensation requires an explicitly configured `DEV_DEPLOY_WORKTREE_ROOT` containing the candidate Compose for the actual component and the sealed digest, and a missing or unconfigured path is rejected (fail closed) rather than falling back to the VM `$HOME`. The receipt compose digest is still verified; there is no alias or directory search. Release-case retirement is `accepted` only for a successful frontend release, final verify and (when opted in) both roundtrip legs; otherwise it runs only after a successful compensation, as `compensated`. A failed roundtrip leg with failed compensation never retires.

6. **Source-Level CLI Integration Test Coverage (AC5)**:
   `test_full_cli_restore_final_executes_original_bff_chain` runs `deploy_nonprod_vm.sh --artifact-restore-final` from a hostile working directory through the original guarded sender, original bootstrap and remote watchdog (real pulses, guard FD and exit status), the deploy payload, the ORIGINAL driver and library bytes taken from the admitted controller commit, and the external `dev_artifact_compensation_evidence.py readback` validator, which consumes the driver-generated readback. Baseline manifest, candidate receipt and final FE seal are produced by the original driver in-process beforehand. Synthetic boundaries (not hosted evidence): a PATH `ssh` runs the remote command locally and substitutes the fixed `/home/...` artifact-store constants in the transported payload; a PATH `python3` shim patches only the driver/validator path and hostname constants and swaps Docker/HTTP for the driver test models; the FE deploy command is an explicit mock that records its env and switches the live link (the real FE controller/CAS is covered by the independent FE tests and the parent hosted roundtrip). Negative cases reject a tampered final FE seal after the driver readback and an unadmitted FE controller commit before any FE or driver action. Hosted environment execution and parent business data acceptance remain separate boundaries.


The eight identity fields are `candidate_id`, `run_id`, `attempt`,
`controller_sha`, `candidate_backend_sha`, `candidate_frontend_sha`,
`previous_backend_sha`, and `previous_frontend_sha`. Controller Python bytes
are matched against the exact committed blobs before installation. The prior
Compose checkout is a new retained worktree; an owner-mounted source checkout
is never switched for rollback.

## Whole-stack compensation (baseline restore)

The sealed three-image bundle (`pantheon.dev-bff-image-bundle.v1`: operator-bff,
agora-interaction-worker, loop-run-projector-scheduler, with archives) is
unchanged. Compensating only those three left the other ~50 containers on the
rejected candidate while `deployment.json` still showed the old pair accepted.

* **Baseline.** The outer manifest is now `pantheon.dev-release-artifact-baseline.v2`,
  which adds exactly one field, `stack_baseline` (`pantheon.dev-stack-image-baseline.v2`):
  for every running Compose service (and every one-shot that exited 0, e.g.
  `minio-init`, `source-ingest-controller-migrate`) the image id, whether it has a
  healthcheck and one `env_sha256` of its whole `Config.Env` (see "Whole container
  env" below; no name list, no value). v1 manifests are still accepted for `verify`
  but cannot be used for whole-stack scope.
* **No new archives.** Other services add no tar (hosted: 54 images, 7.8 GB
  with shared layers, disk 111/193 GB, release-artifacts 3.1 GB; see
  DEV-RELEASE-ARTIFACT-RETENTION-20261103). Capture tags each recorded image
  `pantheon-protect/<service>:<id12>` (idempotent; the same tag the deploy prune
  step writes) and fails by service name if an image is not inspectable.
* **Prune safety.** `deploy_nonprod_vm.sh` tags every compose container image
  with `pantheon-protect/*` before builder/dangling prune; stale protect tags are
  removed only for images no container uses, i.e. on a later deploy. The opt-in
  `PANTHEON_DEV_DOCKER_PRUNE=true` branch now excludes the Compose project
  (`--filter label!=com.docker.compose.project=pantheon`) from container/system
  prune, so exited one-shot containers keep their images in use. All pruning
  precedes candidate mutation.
* **Scope.** `--scope auto|images|stack` (`PANTHEON_DEV_ARTIFACT_SCOPE`). `auto` is
  whole-stack for a baseline `restore` of a v2 baseline: the deploy job compensation
  (`rollback_dev_bff_on_failure` and the `deploy_compensation` step) and
  `compensate_cross_repo_release.sh`. `restore-final` and `verify`
  keep the three-image scope.
* **Restore** extends `restore_images` (no second path). It first checks every
  recorded image is held and names missing services before any mutation; then runs
  the unchanged three-service `up --force-recreate --wait --wait-timeout 120`; stops
  candidate-only services (`docker stop`); starts a stopped service already on its
  recorded image; recreates only services whose image differs, via the same
  compose override (`image`, `pull_policy: never`) plus the recorded
  `PANTHEON_TENANT_ID`/`GIT_SHA` so Compose defaults cannot reset them. Services
  already on their recorded image are not recreated. The three sealed services are
  always recreated (their configuration is restored from the seal). One-shot
  containers are recreated without `--wait` and pass when `exited 0`.
* **Readback and budget.** Every recorded service must run the recorded image id
  (wrong image, missing container or a still-running candidate-only service fail
  immediately); services with a healthcheck must be `healthy` and one-shots
  `exited 0`, polled every 5 s for at most 900 s (`STACK_READBACK_SECONDS`), then
  the environment of recreated services is compared with the baseline. The
  compensation deadline default is 1500 s inside the 60 minute step.
* **Evidence.** The readback gains `stack` (`scope`, per service
  `baseline_image_id` / `observed_image_id`, `candidate_only_stopped`), validated
  against the sealed baseline. On failure the driver prints
  `PANTHEON_ARTIFACT_STACK_MIXED_V1 {"kind","services"}` (validated service names
  only); the deploy shell turns it into an `::error::` line and a job-summary
  section: "the stack is mixed" for mismatches or "compensation NOT proven" for
  missing images. The run fails; database migrations are not rolled back.

## Whole container env (DEV-RESTORE-WHOLE-CONTAINER-ENV-20261212)

Root 110 (proposer id empty) and Root 113 (2026-12-11 11:43Z, id token and token file empty) restored
`operator-bff` from a baseline that recorded only a few env names, so every value set at deploy time fell back
to its Compose default and the 12-11 paper risk renewals stopped. The restore now keeps each container's whole
`Config.Env` and applies it back; there is one env path.

* **Capture** reads `{{json .Config.Env}}` of every running container into memory only. The baseline keeps one
  `env_sha256` per service (sha256 of the sorted name/value pairs); the values go to ONE host file,
  `release-artifacts/restore-env.json`, created through a private temporary file with mode 0600, fsynced and
  renamed over the fixed path (a previous run's file is replaced whole). It is never uploaded, printed or put
  in evidence; capture also removes override stages and temporary files a dead runner left.
* **Restore** (whole-stack scope only; `restore-final` and the roundtrip drill keep the three-image scope)
  loads the file (regular, owner-owned, no group/other access, at most 512 KiB, at most 20 h old) and refuses to
  start unless every service's captured env hashes to its baseline `env_sha256` (so another run's file is never
  applied). It then recreates a service when its image differs, or when its whole-env hash or restart policy
  differs; an unchanged image is skipped only when the env hash also equals the baseline. Every recreated
  service gets its whole captured env as the Compose `environment` override: a dollar sign is written as `$$`
  (Compose interpolates the file), values are otherwise exact. A key Compose still renders for the service that
  the baseline container lacked is reset with `!reset null`, so a Compose-set default cannot reappear.
* **Readback** compares the env hash of every service with its baseline hash. A mismatch fails as "stack is
  mixed" naming the service and, from the captured file, only the differing key NAMES (`env_keys` in the failure
  record); never a value.
* **Cleanup.** Compose reads the 0600 override at `release-artifacts/images/.restore-*/images.json`.
  The driver unlinks it in a `finally` after success, failure or timeout. If the process dies, the matching
  switch cleanup or the next capture sweeps the stage and any `release-artifacts/.restoreenv-tmp-*` partials.
  The workflow keeps the capture for compensation until the switch ends. The `restore_env_cleanup` step
  runs at the end of `deploy-dev` if no switch job follows, otherwise in `coordinate-dev-release` even if
  verification and compensation were skipped. The writer and both sweeps take an exclusive lock on the
  private artifact directory. Switch cleanup holds it from the identity check through unlink, so a new
  capture cannot replace the file in between. A different run, attempt or candidate returns `foreign` and
  leaves both the capture and its stages intact. A cleanup error is reported and leaves the release outcome
  unchanged. The next capture replaces any surviving file.
* **Removed.** `STACK_ENV_KEYS`, the `CONTROL_POSTURE` env name lists (scheduler, source-ingest API, paper
  producer, dev paper principal issuer) and the interim `prepare_dev_restore_runtime_env` /
  `issue_dev_paper_principals.py --output-runtime-env` broker env reload. The restart policy of those four
  services is not env, so it stays recorded as `restart`.
* **Token lifetime.** The 20 h limit measures elapsed time since capture. A JWT in the environment
  can already be expired when captured. The dev issuer signs JWTs for 24 h and refreshes mounted copies
  hourly. For enrollment, `operator-bff` reads the configured proposer token file first and fails closed
  if it is unavailable. With no file configured it uses the inline value, which restore preserves exactly.
  The issuer passes through `EVOLUTION_AUTH_TOKEN`, `CONSULTATION_SERVICE_TOKEN` and `CONSULTATION_API_TOKEN`.
  Their shared-secret checks have no JWT lifetime. Rotation can invalidate them. The evidence lists the
  environment readers and file-aware paths. Hash equality establishes configuration fidelity only.
* **Budget.** One file, about 104 KB raw / about 125 KB as the file on hosted dev, cap 512 KiB, no growth per
  day (`storage-manifest.json` `runtime_budgets`, `release-artifacts/restore-env.json`).
* **Acceptance** is hosted and separate: at the next natural restore every restored service env hash equals its
  baseline hash and `PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID` is present on `operator-bff`.

## Remote cancellation and limitations

The runner and SSH sender stay in the pinned guard's process group. A remote
watchdog owns the child group and separate inherited pulse/receipt-ACK pipes.
It pauses the entire remote group after three seconds of runner silence and
terminates it on EOF, invalid frames, cancellation or deadline. Fresh pulses
precede continuation. Docker CLI children must not create a new session that
would escape that group. This is a bounded loss-detection window, not instant
propagation. A Docker daemon request already accepted cannot be recalled;
after cancellation no subsequent guarded Docker request is permitted.

No candidate receipt means verification of an unchanged baseline only, never
an observed-current-image admission or invented restore authority. A damaged
or missing retained archive fails closed. There is no automatic archive prune.
FE retention beyond the immediate current/previous release window requires a
separate retention pin; this change does not claim long-lived FE retention.

## Acceptance evidence still required

Tests use isolated synthetic Docker fixtures, not hosted images or lifecycle
receipts. No exact historical artifact can be recreated by rebuilding its
source SHA. Unit tests cover byte integrity, cancellation, durable-before-ACK,
partial prior/candidate image CAS, unavailable-candidate recovery, strict auth
and failure rejection. They do not prove a live rollback drill or candidate
restore. Acceptance must include the actual run ID, release ID, artifact IDs
and digests, admitted source pair, served identities, prior/candidate images,
complete restore readback and safe return to the accepted candidate.

The broader product goal additionally requires one fresh stimulus through
Loops 1–12 with trigger/terminal/next-consumer/worker/reload evidence, Loop 5
provenance, executable Loop 8 RuntimeBinding, Loop 9 paper lifecycle, and the
authenticated Management, Agora and Management-AI journeys. None is inferred
from supervisor health, library tests, source proof or this deployment design.

## Compose image names after a stack restore

`restore_images` recreates containers through an override that pins image IDs.
That alone left the Compose image names (for example
`pantheon-source-ingest`) on the rejected candidate build, so the next plain
`docker compose up --no-build` started the candidate. After the existing
restore, each restored service's Compose image name (resolved from the base
Compose file only, never the candidate override) is now re-tagged to its
restored image ID. The stack readback fails with
`compose-image-mismatch`, naming the service, if a name still resolves to a
different image. `pantheon-protect/*` tags and the three sealed archives are
unchanged and nothing is pruned.

Digest-pinned Compose references (`nats`, `postgres`, `redis` and `busybox`
use `name:tag@sha256:...`) cannot be re-tagged and cannot drift to a candidate
without a Compose change, which the restore already rejects through its Compose
digest checks. They are therefore skipped when tagging, but they stay in the
readback: the running container must use the recorded image and the pinned
reference must resolve to that same image, else `compose-image-mismatch` names
the service. Any reference that is neither a plain tag nor a
`[name[:tag]]@sha256:<64 hex>` pin still fails closed with `StackError`.

The bounded and restore source-ingest refresh in `deploy_nonprod_vm.sh` also
resolves the Compose image name before `compose up` and stops, without
recreating, if it differs from the image running when the refresh began.

Evidence is functional (fake Docker at 57 services, shell fixture); hosted
verification is performed separately by the coordinator.

## Steady stack completeness (DEV-DEPLOY-STACK-COMPLETENESS-20261117)

Recorded incident: on 2026-11-16 19:19Z a failed deploy's compensation left
`source-ingest-scheduler` stopped for six hours while every check was green,
because restore compared only the BFF version and the baseline listed only
services that were running at capture.

- **Expected set is derived, not observed.** `expected_steady_services` in
  `scripts/deploy_nonprod_vm.sh` resolves `docker compose config --format json`
  for the selected profiles and keeps every service whose restart policy is
  `unless-stopped` or `always`. One-shot services (`no`/`on-failure`, e.g. exit 0
  migrations), services outside the selected profiles, and the bounded source
  refresh scheduler (restart `no`) are not expected and never reported as drift.
- **Baseline.** `capture_steady_service_baseline` records every expected service;
  one that was not running at capture is recorded with an empty image, so it is
  still required to be running later. Failing to derive the set fails closed.
- **After compose up** `verify_steady_stack_complete` runs the exact component
  check over the whole expected set (plus the required loop workers): one
  container per service, running, healthy, on the Compose image, revision label
  equal to the release SHA when the image carries one.
- **After the in-script rollback** `verify_steady_services_restored` uses the same
  baseline; a stopped service is started, a missing or wrong-image one is
  reported as `steady_service_compensation_incomplete` and the rollback is not
  reported as verified.

### Steady-state restart-loop check (DEV-DEPLOY-STEADY-STATE-RESTART-LOOP-20261117)

Recorded incident: deploy run 44097697049 concluded success while
`pantheon-openclaw-gateway-adapter-1` was OOM-killed about every 45 seconds
(54 restarts); each sampled instant showed `running`. A restart loop is an
unhealthy stack.

- **When.** Step `steady_restart_loop` after the deploy switch (before
  compensation is decided) and, in the restore job, after the restored stack is
  verified.
- **How.** Two read-only `docker inspect` samples of every non-one-off Compose
  container at least 90 s apart (`--mode verify-restart-loop`, which refuses a
  gap under 90 s). A service is restart-looping when its restart count grew
  between the samples, either sample reports `OOMKilled`, or either state is
  `restarting`. One restart during start-up that ended before the first sample
  (same count in both) is not a failure. Services that are neither running nor
  restarting (exited one-shots) are ignored.
- **Outcome.** `steady_service_restart_loop: <service,...>` (exit 76), the same
  path as a steady service that is not running: rollback after a switch;
  incomplete after a restore. The release-completion gate also requires the step
  to have succeeded.
- **Not criteria.** No functional gate: container healthcheck status and readiness
  contents are not inputs. The source-ingest scheduler healthcheck reports
  functional tick failures and must not roll a release back through this check.
- **Evidence and budget.** `steady-restart/sample-{1,2}.json` and `result.json`
  (restart count and OOMKilled per service, both samples) are uploaded as
  `pantheon-dev-steady-restart-<run>-<attempt>`; about 1-2 KB per sample on the
  current stack (~4 KB per release). Nothing is written on the host. Added
  runtime about 92 s per deploy and per restore (limit 100 s). No recurring job;
  no new workflow_dispatch input.

### Stack check revision scope and full restore (DEV-DEPLOY-STACK-CHECK-REVISION-SCOPE-20261117)

Recorded incident: run 44144749607 (candidate 9ab80dd25) verified 57 components
and failed on `openclaw-gateway: image_rev=2d2ddc43d0dcf71f31283d780f9fe9ff4cc04fe4
!= expected=9ab80dd2528e4bbb15f3947fdcb61c6828f2ef03` and on
`source-ingest-scheduler: health is unhealthy`; the restore then left
`dev-paper-principal-issuer` on a candidate image
(`steady_service_compensation_incomplete`, exit 75, lease quarantined).

- **Revision equality only where the release labels the image.**
  `release_labelled_services` renders `docker compose config` (all profiles) and
  lists the services whose `build` section passes `GIT_SHA` as a build arg or sets
  `org.opencontainers.image.revision`. The set is derived from the Compose file,
  not a hand-kept list; a test compares it with an independent parse of
  `docker-compose.yml` and fails when a built, labelled service is missing.
  `openclaw-gateway` builds under a fixed tag with no `GIT_SHA`, so it is not in
  the set. If the set cannot be derived, the check fails closed and requires the
  revision for every component (previous behaviour).
- **Every steady service keeps the other criteria:** one container, running, not
  restarting, health `healthy` (or no healthcheck), on the image Compose resolves.
  A built service on another revision still fails, named with its revision.
  Receipt entries for images the release does not build carry no revision claim.
- **Healthcheck rule.** The healthcheck of a steady service must report liveness
  of the container, not functional tick results. `source-ingest-scheduler` is the
  case that failed the 18:09Z release (fixed separately by PR 7532); the stack
  check still treats `unhealthy` as failing for every steady service.
- **Restore brings every steady service back.** After the sealed restore,
  `verify_steady_services_restored` starts stopped services and, for a service
  that is on a non-baseline image or missing, re-points its Compose tag at the
  baseline image ID recorded in the baseline file and recreates it with
  `up -d --no-deps --force-recreate --no-build`. When it cannot (baseline image
  not retained, no Compose image reference, recreate failed) it still reports
  `steady_service_compensation_incomplete: <service> (<service>|<id>|<problem>|restore: <reason>)`.
- **Rollback.** Deploy script only; the previously accepted release is untouched.
  A release run on the old script verifies 57 components with revision equality
  for all; a release run on the new script verifies the same components with
  revision equality for the release-labelled subset only. No functional gate is
  added; `nonprod-deploy.yml` is unchanged.

## Served-BFF rollback baseline after `deployed_not_accepted` (DEV-ROLLBACK-BASELINE-SERVED-BFF-20261209)

**One rule:** Dev rollback always returns to what was actually served before the
Root (the running BFF and stack images captured before mutation), while the FE
`deployment.json` pair stays the frontend controller's predecessor identity
(`cross_repo_release_controller.py --predecessor-bff-sha`) because that
controller verifies the served FE manifest.

- **Why the two values can legitimately differ.** Under Remediation Plan
  2026-11-17 D1 (dev deployed vs accepted), a Root whose backend switches
  healthily while the frontend gate fails for the unchanged served frontend ends
  `deployed_not_accepted` without rolling back. For example, Root `48203338889`
  switched the dev backend to `9e2fdd15d` while `/var/www/pantheon-dev-fe/deployment.json`
  kept its previously accepted pair (`frontendSha` `0568a17c4`, `bffCommit`
  `e0ac8851c`). Root `48282927391` then failed at `Capture actual prior artifacts`
  (exit 75, `dev_release_artifact_driver.py:451`) because `rollback_baseline`
  handed the manifest's `e0ac8851c` to capture while `/bff/version` served
  `9e2fdd15d`.
- **History of the earlier flip-flop.** Commit `283234579`
  (`OPS-DEV-RELEASE-CAPTURE-DRIFT-CONTRACT-001`, 2026-09-17) previously allowed
  capture to accept a drifted live BFF via `--baseline-source` /
  `--observed-live-bff-sha`, and commit `074ce3376`
  (`OPS-DEPLOY-DRIFT-RECOVERY-REMOVAL-20261007`, 2026-10-08) removed that
  driver path while leaving `rollback_baseline` logging
  `live_bff_drift_recovery` and still emitting the FE manifest backend as
  `previous_backend_sha`. That left the workflow and driver contradicting each
  other once D1 made `deployed_not_accepted` a normal dev state.
- **Admission gate (fail closed before the lease).** `rollback_baseline` reads
  both `/deployment.json` (`manifest_backend_sha`) and `/bff/version`
  (`observed_live_bff_sha`). When they agree, `previous_backend_sha` and
  `previous_fe_manifest_backend_sha` are equal and the Root runs identically to
  before. When they differ, `rollback_baseline` promotes the served BFF to
  `previous_backend_sha` **only if**:
  1. the served SHA is an exact 40-hex commit contained in Pantheon `origin/dev`; and
  2. the latest completed `nonprod-deploy.yml` Root on `dev` that actually ran
     `Deploy dev VM stack under lease` succeeded in both deploy and admit and
     recorded `outcome == "deployed_not_accepted"` with `frontend_deploy.run_id == null`
     (frontend unchanged), `backend.commit == observed_live_bff_sha`, and
     `pre_dispatch_verification.served_manifest` matching the current FE
     manifest pair (`manifest_backend_sha` / `previous_frontend_sha`).
  Every other drift (unexplained live change, off-`dev` SHA, missing or
  non-matching Root evidence, or a newer failed backend deploy) fails closed
  before the dev environment lease is acquired.
- **Consumer split.**
  - **Served backend (`previous_backend_sha`)**: artifact baseline capture,
    candidate image seal, deploy-job compensation, final artifact verify, and
    admit-job rollback (the images and Compose actually running on the VM).
  - **FE manifest backend (`previous_fe_manifest_backend_sha`)**:
    `cross_repo_release_controller.py --predecessor-bff-sha` and the FE
    manifest verification input (`--previous-fe-manifest-backend-sha`) inside
    the artifact capture/seal/verify/restore chain so the served unchanged
    `deployment.json` is verified without forging its `bffCommit`.
