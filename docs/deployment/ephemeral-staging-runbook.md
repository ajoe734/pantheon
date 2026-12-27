# Ephemeral Staging Runbook (`ENV-STG-EPHEMERAL-IMPL-001`)

- Status: Source implementation & local controller/host-bootstrap/gate-collector validation complete; hosted execution `external_wait`
- Canonical Design: [`docs/deployment/vm-dev-staging-prod-management-plan.md`](vm-dev-staging-prod-management-plan.md) § 9 & [`docs/04/pantheon_environment_closure_sa_sd_2026-09/SD.md`](../04/pantheon_environment_closure_sa_sd_2026-09/SD.md)
- Readiness Baseline: [`docs/deployment/first-production-release-readiness.md`](first-production-release-readiness.md)

> [!IMPORTANT]
> **Functional vs. Hosted Boundary**: Merging these scripts, schemas, templates, and GitHub Actions workflows does **not** mutate any cloud resource or GitHub Environment, and local/simulated controller tests do **not** count as hosted staging drill evidence. Historical PRs `#6758` (`5dc101e9d1b943d9411a2c5156f7163f0f36bf01`) and `#6764` (`e15d6390b7d72638641fc314bc48a105a4be1a0e`) are preserved as source history only. Hosted acceptance (`completion_tracks.hosted`) remains `external_wait` until an accepted `dev_verified` release manifest from `Root01a11`, refreshed GCP operator authentication, and two consecutive zero-to-zero live staging drills pass.

---

## 1. Architecture & Safety Invariants

1. **Zero Idle Staging VMs**: Staging exists only during release validation. Every GCE resource (`address`, `disk`, `instance`) carries valid GCP cloud labels (`^[a-z0-9_-]{1,63}$`: `environment=staging`, `release_id`, `owner`, `workflow_run_id`, compact UTC `created_at`/`expires_at`, `created_at_epoch`, `expires_at_epoch`, `cleanup_policy=automatic`) and a bounded 2-hour TTL (`7200s` default, `86400s` absolute cap). Standard Debian 12 `e2-standard-8` non-Spot VM sizing (`STAGING_MACHINE_TYPE=e2-standard-8` passed via `--machine-type` on the provisioned instance template `pantheon-stg-template-20261024`, whose template baseline remains `e2-standard-2`; `debian-12-bookworm-v20261023`, `application_installed=false`).
2. **IAP-Only SSH/SCP & Safe Remote Staging**: The staging VPC (`pantheon-staging` / `pantheon-staging-asia-east1`) permits SSH (`tcp:22`) exclusively from Google IAP (`35.235.240.0/20`) to target tag `pantheon-iap`. [`scripts/deploy/staging_ops.sh`](../../scripts/deploy/staging_ops.sh) passes `--tunnel-through-iap` on every `gcloud compute ssh` and `gcloud compute scp` invocation, and creates `/tmp/pantheon-staging-bundle` (`0700`) over IAP SSH before transferring the release bundle via IAP SCP.
3. **Separate WIF Deploy Identity vs. VM Runtime Identity (Zero Project-IAM Mutation)**:
   - GitHub Actions Workload Identity Federation authenticates as the deployer service account `pantheon-stg-github-deploy@pantheon-stg-20260902.iam.gserviceaccount.com` (`STAGING_GCP_DEPLOY_SERVICE_ACCOUNT` / `STAGING_DEPLOY_SERVICE_ACCOUNT`).
   - Ephemeral staging VMs run as the least-privilege runtime service account `pantheon-stg-runtime@pantheon-stg-20260902.iam.gserviceaccount.com` (`STAGING_RUNTIME_SERVICE_ACCOUNT` / `STAGING_SERVICE_ACCOUNT`).
   - [`scripts/deploy/staging_provision.sh`](../../scripts/deploy/staging_provision.sh) rejects attaching any deployer identity to the VM (`DEPLOYER_SA_FORBIDDEN_ON_VM`), verifies `serviceAccounts` on the created VM, and performs zero project-level IAM mutations (`projects add-iam-policy-binding` is never called).
4. **Bare-Debian Bootstrap, Non-Root OS Login Privilege Elevation, Digest-Pinned Image Acquisition, & Full `/bff/readyz` Owner Closure**:
   - [`deploy/staging/bootstrap.sh`](../../deploy/staging/bootstrap.sh) runs safely over IAP SSH under non-root OS Login (`run_priv` / `sudo -n`), stages rendered configuration files in a user-owned local work directory before installing them into root-owned paths (`/var/lib/pantheon-staging-root`, `/var/www/pantheon-staging-fe`, `/etc/caddy/Caddyfile`, `/usr/local/bin/pantheon-staging-collect-gates`), bootstraps bare Debian 12 (`docker.io`, `docker-compose-plugin` with `docker-compose` fallback, `caddy`, `postgresql-client`, `curl`, `util-linux`), mounts the sanitized data disk, and validates `0400`/`0600` isolated secrets (`STAGING_SECRETS_ENV_FILE` and `STAGING_POSTGRES_PASSWORD_FILE` via Secret Manager CLI or GCE metadata-token REST API fallback).
   - `bootstrap.sh` acquires an OAuth2 access token from the GCE metadata server (`http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token`, `Metadata-Flavor: Google`) for the attached runtime SA (`pantheon-stg-runtime@...`), authenticates `docker login -u oauth2accesstoken --password-stdin https://asia-east1-docker.pkg.dev`, pre-pulls all digest-pinned (`@sha256:...`) candidate and `rollback_baseline` owner-closure images (`operator-bff`, `runtime-manager`, `governance`, `deployment`, `lifecycle-projector`, `postgres`, `nats`), and verifies each via `docker image inspect` before starting [`deploy/staging/docker-compose.staging.yml`](../../deploy/staging/docker-compose.staging.yml) with `--no-build` and `pull_policy: never`.
   - Both the candidate FE archive (`fe-dist.tar.gz`) and the retained baseline FE archive (`fe-baseline-dist.tar.gz`, verified against `rollback_baseline.frontend_artifact_sha256`) are transferred over IAP SCP, checksum-verified on-host, preserved under `/var/lib/pantheon-staging-root/state/`, and unpacked into `/var/www/pantheon-staging-fe/releases/<release_id>` and `/var/www/pantheon-staging-fe/releases/<previous_release_id>`. No placeholder `index.html` is ever fabricated.
   - External `/runtime-config.js` (`runtime-config.candidate.js` and `runtime-config.baseline.js`) is rendered to `/var/lib/pantheon-staging-root/config/runtime-config.js` outside the sealed FE release directory (`/var/www/pantheon-staging-fe/current`) and served by [`deploy/staging/Caddyfile.staging.tmpl`](../../deploy/staging/Caddyfile.staging.tmpl) with `Cache-Control: no-store, no-cache, must-revalidate, max-age=0`.
   - Before starting the full `core` profile (`--profile core up -d --no-build`), `bootstrap.sh` starts only the pinned `postgres` service (`--profile core up -d --no-build postgres`), waits until PostgreSQL accepts connections, and invokes `/usr/local/bin/pantheon-staging-collect-gates verify-pre-start --release-id <release_id>`. That sub-command runs the shared live catalog SQL (`information_schema.columns`), per-table `row_to_json` readback across every owned relation, on-disk `sanitized/snapshot-metadata.json` check, and `staging_sanitize.verify_sanitized_dataset` **before** any product owner container starts (and fails closed if any product owner is already running or if seed verification fails). On success, it atomically writes a root-only `0600` record at `/var/lib/pantheon-staging-root/state/pre-start-sanitized-dataset.json` recording `snapshot_name`, `metadata_dataset_sha256`, `live_dataset_sha256` (computed with the sanitizer's canonical SHA-256 algorithm), `table_count`, `row_counts`, `verified=true`, `observed_at`, and `observed_phase=pre_owner_start`. Only after this pre-start seed record is verified does `bootstrap.sh` start the full `core` profile (`--profile core up -d --no-build`), poll `/bff/readyz` (`200`), and execute real on-host queries (`docker inspect`, `curl /bff/readyz`, `curl /bff/version`, `deployment.json`, `.artifact_sha256`, `mountpoint`) to emit the observed deploy identity JSON on stdout.
5. **Fail-Closed Safe Defaults**:
   - `PANTHEON_PROVIDER_ENABLED=false`
   - `PANTHEON_LIVE_BROKER_ENABLED=false`
   - `PANTHEON_REAL_WRITES_ENABLED=false`
   - `PANTHEON_DEV_STUB_WRITES_ENABLED=false`
   - `PANTHEON_CONTROL_VM_BROKER_CREDENTIALS_PRESENT=false`
   - `PANTHEON_MANAGEMENT_NL_ASSISTANT_PROVIDER_ENABLED=false`
   - `PANTHEON_MGMT_NL_ASSISTANT_PROVIDER_ENABLED=false`
   - `PANTHEON_ASSISTANT_PROVIDER=disabled`
   - `PANTHEON_BFF_AUTH_MODE=strict`, `PANTHEON_BFF_AUTH_STUB=false`
   - `VITE_BFF_MODE=live`, `VITE_BFF_FALLBACK=strict`

---

## 2. Five-Stage Lifecycle Controller

Orchestrated by [`.github/workflows/staging-ephemeral-deploy.yml`](../../.github/workflows/staging-ephemeral-deploy.yml) under the `staging` GitHub Environment with Workload Identity Federation (`google-github-actions/auth` + `google-github-actions/setup-gcloud`):

| Stage | Script / Entry Point | Responsibility |
| --- | --- | --- |
| **1. PROVISION** | `scripts/deploy/staging_provision.sh` + `scripts/deploy/staging_ops.sh verify-artifacts` | Validates explicit GCP inputs, enforces deployer/runtime SA separation (`DEPLOYER_SA_FORBIDDEN_ON_VM`), verifies `dev_verified` manifest plus both candidate (`STAGING_FE_ARTIFACT_PATH` / `STAGING_FE_ARTIFACT_URI`) and `rollback_baseline` (`STAGING_FE_BASELINE_ARTIFACT_PATH` / `STAGING_FE_BASELINE_ARTIFACT_URI`) FE archives and Artifact Registry digests, checks global cloud + local lease conflict/idempotency, allocates labeled regional external IP (`--address`), restored sanitized data disk (`device-name=staging-data,auto-delete=no`), labeled Debian 12 boot disk (`boot=yes,auto-delete=no`), and VM (`e2-standard-8` standard non-Spot via `STAGING_MACHINE_TYPE` `--machine-type` override on template `pantheon-stg-template-20261024`, with runtime SA `pantheon-stg-runtime@...`). |
| **2. DEPLOY** | `scripts/deploy/staging_ops.sh deploy-host` + `deploy/staging/bootstrap.sh` | Fetches `manifest["backend"]["commit"]` when needed (`git fetch --no-tags --depth=1 origin <backend_commit>`), materializes only `services/trade_journey/migrations` from `manifest["backend"]["commit"]` into a temporary directory under `STATE_DIR` via `git archive` (never reading migrations from the workflow checkout), renders and verifies versioned migration material (`migration-spec.json` + `migrations/*.sql`) against `manifest["migration_set_sha256"]` via `prod_preflight.py migration render` (failing closed with `MIGRATION_RENDER_FAILED` and a structure-only reason if the commit cannot be fetched, the path is missing, or the digest mismatches), creates `/tmp/pantheon-staging-bundle` over IAP SSH (`--tunnel-through-iap`), transfers both verified FE tarballs (`fe-dist.tar.gz` and `fe-baseline-dist.tar.gz`), `migration-material.tar.gz`, manifest, Compose overlay, Caddy template, `bootstrap.sh`, and `pantheon-staging-collect-gates` over IAP SCP (`--tunnel-through-iap`), executes `bootstrap.sh` over IAP SSH (with `sudo -n` under non-root OS Login) to bootstrap bare Debian, authenticate `docker login` to Artifact Registry via GCE metadata token, `docker pull` all digest-pinned candidate and baseline owner-closure images, unpack both FE releases and install migration material under `/var/lib/pantheon-staging-root/state/migration-material/`, render external `/runtime-config.js` (`no-store`), start `postgres` alone (`--no-build postgres`), verify the restored sanitized seed before product owners start via `pantheon-staging-collect-gates verify-pre-start` (writing root-only `0600` `/var/lib/pantheon-staging-root/state/pre-start-sanitized-dataset.json`), start full Compose `--no-build`, and emit live on-host deploy identity readbacks captured into a `0600` state file (`${STAGING_STATE_DIR}/artifacts/<release_id>-ssh-deploy.out`) and parsed by file path in `python3` (never passed via environment variables or `argv`). Compensates partial-create/deploy failures via `staging_destroy.sh --reason partial_create_failure`. |
| **3. VERIFY** | `scripts/deploy/staging_verify.sh` + `scripts/deploy/staging_ops.sh collect-verify-gates` + `deploy/staging/pantheon-staging-collect-gates` + `scripts/deploy/staging_sanitize.py` | Invokes `/usr/local/bin/pantheon-staging-collect-gates` on the live VM over IAP SSH (`--tunnel-through-iap`, auto-elevating via `sudo -E`) and streams the collector output directly into a `0600` runner state file (`${STAGING_STATE_DIR}/artifacts/<release_id>-ssh-verify.out`) read by file path in `python3` (avoiding `MAX_ARG_STRLEN` `E2BIG` on large `migration_plan` schemas) to consume and validate the root-only `0600` pre-owner-start sanitized seed record (`/var/lib/pantheon-staging-root/state/pre-start-sanitized-dataset.json`), verify the baseline FE release directory against `fe-baseline-dist.tar.gz` (excluding only bootstrap-rewritten `deployment.json` from archive byte comparison while verifying `deployment.json` against `rollback_baseline` identity and safety flags), execute `psql`/`pg_dump`/`pg_restore` inside the pinned `postgres:16` container, apply versioned SQL from `/var/lib/pantheon-staging-root/state/migration-material/` with live `information_schema.columns` pre/post migration catalog diffs, run old-app (`rollback_baseline.backend_operator_bff_image`) compatibility against the migrated schema with clean `--env-file` environment and bounded `/bff/readyz` polling, verify backup creation & restore from a single consistent frozen owner-store snapshot with safe tar extraction (`_safe_extract_tar`), execute live exact-pair rollback (`<= 120s` RTO, recording per-phase `phase_timings_seconds` for `drain`, `baseline_up`, `owners_healthy`, `readyz_200`, and `readback`) and candidate restore with `--profile core --profile singleton` drains and bounded readiness checks, and run real HS256-authenticated positive (`200`) and negative (`401 AUTH_REQUIRED`, `403 FORBIDDEN tenant_scope`, `403 FORBIDDEN role_check`) probes with freshly minted 300s tokens before Section 3 and Section 6. On collector failure, redacts `message` (stripping secret/JWT/token patterns and any `[A-Za-z0-9_-]{41,}` run, capped at 600 chars), includes `error_code` and `message` in `LIVE_GATE_COLLECTION_FAILED`, and writes a redacted summary (`${STAGING_STATE_DIR}/evidence/<release_id>-gate-failure-summary.json`) without uploading raw SSH output. Emits `staging_verified` evidence aligned with `scripts/deploy/prod_preflight.py`. |
| **4. COLLECT** | `scripts/deploy/staging_destroy.sh` | Preserves bounded evidence (`<release_id>-teardown-evidence.json` and verification summary) before any resource deletion, with retry recovery on delayed upload. |
| **5. DESTROY** | `scripts/deploy/staging_destroy.sh --mode teardown` | Queries live cloud + local inventory, deletes owned VM -> boot/data disks -> regional IP on success (or retains up to 2h TTL on test failure, capped at 24h), and performs post-delete cloud readback to verify `lingering_owned_resources == 0`. |

---

### Retained-resource cleanup path

Resources kept by `retained_for_debug` (or left by a lost runner) may have no journal in `STAGING_STATE_DIR`. Teardown then rebuilds the inventory from the cloud by `release_id` label and deletes by type (VM, then disks, then address; IAM keeps its preexisting/owned rules), the same order as `orphan-sweep`. With `GCLOUD_BIN` set, `--mode teardown --dry-run` queries the cloud and prints that ordered plan without deleting; without `GCLOUD_BIN` it keeps reporting `already_absent`.

## 3. Local Validation Commands

```bash
PANTHEON_PY="$(python3 scripts/dev/provision_python_distribution.py --print-python)"
"$PANTHEON_PY" -m pytest -q tests/deployment/test_staging_release.py tests/deployment/test_production_release.py
/tmp/pantheon-env-current-20261024/tools/actionlint .github/workflows/staging-ephemeral-deploy.yml .github/workflows/staging-orphan-cleanup.yml
bash -n scripts/deploy/staging_provision.sh scripts/deploy/staging_ops.sh scripts/deploy/staging_verify.sh scripts/deploy/staging_destroy.sh deploy/staging/bootstrap.sh
```

---

## 4. Current Cloud/Project Baseline & Remaining Hosted Prerequisites (`external_wait`)

1. **Provisioned GCP Staging Foundation & GitHub `staging` Environment (2026-10-25)**:
   - Project `pantheon-stg-20260902` (`58603439583`, billing `017011-E5B441-28904B` active) has VPC `pantheon-staging`, subnet `pantheon-staging-asia-east1` (`10.71.0.0/24`), firewall rules `pantheon-staging-iap-ssh` (`35.235.240.0/20` -> `pantheon-iap`) and `pantheon-staging-https` (`tcp:80,443` -> `pantheon-https`), WIF pool/provider `pantheon-github-pool`/`pantheon-github-provider`, deployer SA `pantheon-stg-github-deploy@pantheon-stg-20260902.iam.gserviceaccount.com`, runtime SA `pantheon-stg-runtime@pantheon-stg-20260902.iam.gserviceaccount.com`, Artifact Registry `pantheon-releases`, private regional GCS artifact store `gs://pantheon-stg-20260902-release-artifacts` (`ASIA-EAST1`, public access prevention `enforced`, uniform bucket-level access `true`, versioning `true`, bucket-only `roles/storage.objectViewer` for staging + prod CI deployers, zero objects/secrets uploaded), instance template `pantheon-stg-template-20261024`, and GitHub `staging` Environment variables including `STAGING_RUNTIME_SERVICE_ACCOUNT` configured (evidence `/tmp/pantheon-launch-resume-20261025/cloud-1554/summary.json`, `/tmp/pantheon-launch-resume-20261025/cloud-1554/artifact-store/summary.json`, and `/tmp/pantheon-launch-resume-20261025/cloud-1554/github-environment-variables-full-after.json`).
2. **Remaining Hosted Prerequisites (`external_wait`)**:
   - Use a genuinely `dev_verified` release manifest and a freshly verified seed from the procedure below.
   - Execute two consecutive live ephemeral staging releases starting from zero staging resources, passing all live verification gates, and destroying all owned VM/disks/IP resources with verified zero lingering inventory.

### Refresh the sanitized seed before a rehearsal

Use [the seed builder](../../scripts/deploy/staging_build_sanitized_seed.py) on demand.
The snapshot name uses the build date in UTC and a new positive revision. Never
extend an old seed by changing its metadata. Treat the interval from `created_at`
to `created_at + retention_days` as half-open. Choose 1 through 7 days and leave
time for the entire rehearsal. The shared metadata validator checks the range
only. Check age before every dispatch, including reuse.

**Offline rehearsal** needs Python 3 and no credentials. It uses a built-in
fixture and creates a new private directory. Keep the three files only for
inspection and remove them with the scratch workspace. Live mode cannot import
this fixture.

```bash
set -euo pipefail
builder=scripts/deploy/staging_build_sanitized_seed.py
name="pantheon-stg-sanitized-seed-$(date -u +%Y%m%d)-v1"
scratch=$(mktemp -d)
python3 "$builder" --dry-run --snapshot-name "$name" --retention-days 7 --output "$scratch/seed"
cat "$scratch/seed/sanitized/snapshot-metadata.json"
```

**Authorized refresh only.** Live commands read Dev and create billable staging
resources. Use an isolated operator session with IAP access on Dev and Staging,
OS Login on Staging, noninteractive sudo, permission to read the staging Postgres
secret, and scoped staging GCE create/list/delete permissions. Do not enable OS
Login on Dev, and do not grant the builder VM a service account.
Do not run during a staging release. Confirm the [current Dev identity](vm-dev-staging-prod-management-plan.md#31-dev),
the staging project `pantheon-stg-20260902` and zone `asia-east1-b`. The source
is fixed to the pinned Dev instance, `pantheon-postgres-1`, local Unix socket,
database `pantheon` and read-only transactions. No DSN, arbitrary host, file
or source snapshot can be supplied.

The builder creates its temporary Staging VM with `enable-oslogin=TRUE` and
`block-project-ssh-keys=TRUE`, reads back the VM identity and metadata before
its first SSH connection (stopping and cleaning up on any missing or mismatched
value, or unexpected `ssh-keys`/`sshKeys` VM metadata), passes
`--tunnel-through-iap` and `--ssh-key-expire-after=30m` on every Staging
`gcloud compute ssh` call, and compares `pantheon-stg-20260902`
`commonInstanceMetadata` before and after every run (including failure and
exception paths) without modifying project metadata.

On Dev (`pantheon-dev-20260902` / `pantheon-dev-deploy`), the builder **never**
calls `gcloud compute ssh` and **never** passes `--ssh-key-expire-after`,
because either can register or update keys in metadata. Every Dev connection
(`dev_schema` preview, schema digest verification, and read-only sample export)
uses the same single hardened path: system `ssh` with `-F /dev/null`,
`BatchMode=yes`, `IdentitiesOnly=yes`, `StrictHostKeyChecking=yes`,
`GlobalKnownHostsFile=/dev/null`, `HostKeyAlias=35.194.154.62`, `CheckHostIP=no`,
`ForwardAgent=no`, `ForwardX11=no`, `PermitLocalCommand=no`, `ControlMaster=no`,
`ControlPath=none`, a transient `0600` pinned `known_hosts` file (written inside
a temporary directory and removed on exit), and
`ProxyCommand="gcloud --project=pantheon-dev-20260902 --quiet compute start-iap-tunnel pantheon-dev-deploy 22 --listen-on-stdin --zone=asia-east1-b"`.
Host identity is verified twice: against the caller-supplied pinned public host
key(s) matching GitHub variable `DEV_DEPLOY_SSH_KNOWN_HOSTS` (never
`ssh-keyscan`) and inside the SSH session via GCE metadata (`project/project-id`,
`instance/name`, and `instance/id`). Immediately before and after **each** Dev
SSH call (including failure paths), the builder snapshots and compares Dev VM
metadata (`fingerprint` and items) and Dev project `commonInstanceMetadata`
(`fingerprint` and items) and fails closed if either changes.

Caller-supplied Dev SSH inputs (via environment variables or matching CLI flags
for `--live`):
- `DEV_DEPLOY_SSH_USER` (`--dev-ssh-user`): required when Dev OS Login is
  disabled; when Dev OS Login is enabled, must match a Linux POSIX account if
  supplied (otherwise the primary Linux account is used).
- `DEV_DEPLOY_SSH_KEY_FILE` (`--dev-ssh-key-file`): absolute path to a regular,
  non-symlink, owner-only (`0600`/`0400`) private key file whose public key is
  **already registered and unexpired** on Dev. Missing, expired, or mismatched
  keys stop immediately; the builder never auto-registers keys.
- `DEV_DEPLOY_SSH_KNOWN_HOSTS` or `DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE`
  (`--dev-known-hosts-file`): pinned OpenSSH public host key(s) for
  `35.194.154.62` (exact entries matching GitHub variable
  `DEV_DEPLOY_SSH_KNOWN_HOSTS`; wildcards, negated patterns, `@revoked`, and
  `@cert-authority` lines are rejected; when both env text and file are
  supplied, their extracted pinned entries must match).

How the builder verifies the existing Dev SSH key before calling `ssh`:
- Before **each** Dev SSH connection, the builder re-validates the key file
  (`O_NOFOLLOW`, regular, non-empty, owner-only permissions), stages a
  transient `0600` private copy inside a temporary directory (removed on exit)
  that is passed directly to `ssh -i`, and verifies the derived public key
  still matches the initially resolved key so mid-run key replacement stops
  immediately. Expiration checks use full-precision UTC sampled after reading
  the remote metadata or OS Login profile and immediately before connecting.
- When effective Dev OS Login is **disabled** or unset (`enable-oslogin` on VM
  takes precedence; otherwise project `commonInstanceMetadata`, defaulting to
  disabled): checks effective `ssh-keys` metadata (VM `ssh-keys`, plus project
  `ssh-keys` unless VM `block-project-ssh-keys` is `true`) for the exact
  `DEV_DEPLOY_SSH_USER` and public key blob. For `google-ssh` entries, parses
  `expireOn` and requires it to be strictly in the future; stops without
  connecting if missing, malformed, or expired.
- When effective Dev OS Login is **enabled**: calls read-only
  `gcloud compute os-login describe-profile --project=pantheon-dev-20260902 --format=json`
  and requires the exact public key blob to be present and unexpired
  (`expirationTimeUsec` absent or strictly in the future) plus a matching Linux
  POSIX account, still connecting via `start-iap-tunnel` + system `ssh` with
  zero key registration or metadata writes.

Required operator permissions (no credentials stored in this repository):
- **Staging (`pantheon-stg-20260902`)**: IAP tunnel access
  (`roles/iap.tunnelResourceAccessor`), OS Login admin
  (`roles/compute.osAdminLogin`, required for noninteractive `sudo -n`), scoped
  GCE create/list/delete/describe for instances, disks, and snapshots plus
  read-only `compute.projects.get` (`gcloud compute project-info describe`;
  do not grant `compute.projects.setCommonInstanceMetadata`), and Secret Manager
  accessor (`roles/secretmanager.secretAccessor`) for
  `pantheon-stg-postgres-password` or `pantheon-staging-postgres-password`.
  No `iam.serviceAccounts.actAs` is required because the builder VM uses
  `--no-service-account`.
- **Dev (`pantheon-dev-20260902`)**: read-only `compute.instances.get`
  (`gcloud compute instances describe`), read-only `compute.projects.get`
  (`gcloud compute project-info describe`), IAP tunnel access
  (`roles/iap.tunnelResourceAccessor`), an existing registered unexpired SSH key
  with `sudo -n docker exec` for read-only `pg_dump`/`psql`, and (only if Dev
  OS Login is enabled) read-only `compute.os-login describe-profile` access. Do
  not grant `compute.projects.setCommonInstanceMetadata` or
  `compute.instances.setMetadata`. The builder never writes Dev metadata and
  never enables OS Login on Dev.

On Staging, OS Login stores ephemeral SSH keys on the operator's personal OS
Login profile (not in staging project metadata) with a 30-minute expiry
(`--ssh-key-expire-after=30m`) refreshed on each Staging SSH call. Isolate the
SSH key used for Staging builds (use a dedicated isolated key/session rather
than reusing a shared operator key): if the same public key is already
registered on the OS Login profile, `gcloud` updates that existing key's
expiration timestamp, which can shorten a shared key's lifetime. Expired keys
are rejected automatically; to inspect or remove residual Staging OS Login keys
early, check `gcloud compute os-login ssh-keys list` and match the exact
isolated key fingerprint before deleting so no shared key is removed, then
verify staging project metadata remained clean:

```bash
gcloud compute os-login ssh-keys list
gcloud compute os-login ssh-keys remove --key=<fingerprint-or-key-file>
gcloud compute project-info describe --project=pantheon-stg-20260902 --format='yaml(commonInstanceMetadata)'
```

1. Read the GitHub `staging` Environment image and the pinned Dev host keys
   before exporting the schema. The builder defaults to
   `postgres:16@sha256:cf78e76683b9ca8c5733cbbdce6c9262b45b6767934dd0a95e671f9a0fc20685`
   (Debian/glibc). Both `STAGING_POSTGRES_IMAGE` and `--postgres-image`, when
   supplied, must match this exact pin. Neither overrides the other. Stop if
   the variable is missing, empty or different. Bootstrap falls back to Alpine
   when the variable is absent or empty. Restoring a physical PostgreSQL data
   directory across musl and glibc risks a collation mismatch.

   ```bash
   STAGING_POSTGRES_IMAGE=$(gh api repos/ajoe734/pantheon/environments/staging/variables/STAGING_POSTGRES_IMAGE --jq '.value')
   DEV_DEPLOY_SSH_KNOWN_HOSTS=$(gh api repos/ajoe734/pantheon/environments/dev/variables/DEV_DEPLOY_SSH_KNOWN_HOSTS --jq '.value')
   export STAGING_POSTGRES_IMAGE DEV_DEPLOY_SSH_KNOWN_HOSTS
   export DEV_DEPLOY_SSH_USER="<existing-registered-dev-ssh-user>"
   export DEV_DEPLOY_SSH_KEY_FILE="<absolute-path-to-existing-0600-key-file>"
   ```

   Review the schema-only SQL on a protected workstation before authorizing its
   SHA-256. The following read-only export uses the builder's Dev IAP+SSH path,
   pinned host key, key registration/expiry check, before/after Dev metadata
   fingerprint checks, and normalizes the random pg_dump restrict key. Inspect
   for executable code, foreign references, sensitive defaults and credentials.
   Reject unsafe SQL. Keep the reviewed digest independently and discard the
   protected scratch copy after review. Do not derive approval from the live
   build's own output.

   ```bash
   umask 077
   python3 -c 'from scripts.deploy.staging_build_sanitized_seed import dev_schema; import sys; sys.stdout.buffer.write(dev_schema())' > "$scratch/dev-schema.sql"
   sha256sum "$scratch/dev-schema.sql"
   ```

2. Set `REVIEWED_SCHEMA_SHA256` to the approved `sha256:<64 lowercase hex>`.
   Use the exact `STAGING_POSTGRES_PASSWORD_GSM_NAME` and Postgres image from
   the GitHub `staging` Environment. The allowed secret names are
   `pantheon-stg-postgres-password` and `pantheon-staging-postgres-password`.
   Postgres reads the isolated password from VM tmpfs at initialization.
   The disk contains the PostgreSQL authentication verifier. Refresh the seed
   after any rotation. No raw password goes into the snapshot or command line.

   ```bash
   python3 "$builder" --live --snapshot-name "$name" --retention-days 7 \
     --postgres-image "${STAGING_POSTGRES_IMAGE:?}" \
     --schema-sha256 "${REVIEWED_SCHEMA_SHA256:?}" \
     --password-secret "${STAGING_POSTGRES_PASSWORD_GSM_NAME:?}" \
     --dev-ssh-user "${DEV_DEPLOY_SSH_USER:?}" \
     --dev-ssh-key-file "${DEV_DEPLOY_SSH_KEY_FILE:?}"
   gcloud compute snapshots describe "$name" --project=pantheon-stg-20260902 \
     --format='yaml(id,name,status,sourceDiskId,creationTimestamp,labels)'
   ```

   The only row sample is up to 20 Dev telemetry cursors and timestamps.
   Event identifiers are derived from the cursor, the event type is fixed,
   and payloads are empty. Every other application relation must read back
   empty. The builder checks the pinned DDL bytes, restores that DDL, compares
   the full catalog and recomputes the canonical table digest from Postgres.
   `schema_migration_sha256` identifies the seed DDL. The release manifest's
   `migration_set_sha256` independently identifies the forward migration set.
   The cleanly stopped 100 GB ext4 disk has `postgres/` and
   `sanitized/snapshot-metadata.json` at its root, as expected by
   the `--source-snapshot` restore in `staging_provision.sh`, bootstrap and the pre-start collector.

3. Only after exit 0, `dry_run=false`, matching name, `READY`, fresh expiry and
   verified temporary cleanup, update and read back the **staging Environment**
   variable. Keep the previous name for rollback only while still valid.
   This does not dispatch a release.

   ```bash
   gh variable set STAGING_SANITIZED_SNAPSHOT --repo ajoe734/pantheon --env staging --body "$name"
   gh variable get STAGING_SANITIZED_SNAPSHOT --repo ajoe734/pantheon --env staging
   ```

**Limits and recovery.** Each invocation uses one e2-standard-2 VM, one ephemeral
IP and two pd-balanced disks (20 GB boot and 100 GB data). The boot disk
serializes builds. Exit cleanup checks the build label and resource IDs before
deleting temporary resources. The existing orphan sweeper can discover them
after two hours. On failure, leave the variable unchanged. Use the printed
`seed_build` token with `gcloud compute instances list`, `disks list` and
`snapshots list` in the staging project (`--filter=labels.seed_build=TOKEN`).
Check IDs and ownership before recovering failed cleanup. Never delete by
name alone. A collision requires a new revision or resolution of the prior build.

At rest allow at most two seed snapshots including the predecessor, each from
a 100 GB disk. Growth is zero on idle days and at most one such snapshot per
successful refresh. **Expiry labels do not delete snapshots.** After cutover
and when no release uses the old snapshot, the operator must remove the
superseded snapshot, and remove every retained seed by its expiry. Confirm the
exact ID, name, staging project and release references before deletion. Recheck
inventory afterwards. The builder never prunes prior snapshots.

## Accepted image runtime wiring

Compose matches the accepted images' native ports: operator-bff 8001 (host 18001 unchanged), runtime-manager 8080, governance 8082, deployment 8095. `lifecycle-projector` reuses the existing loop-run-projector-scheduler telemetry image with command `python -m services.trade_journey.lifecycle_projector run` and `GIT_SHA=${PANTHEON_BACKEND_COMMIT}`. The isolated secrets env must also contain `TELEMETRY_DB_DSN` and `LIFECYCLE_PROJECTOR_PROJECTION_DSN` (postgres DSNs for the isolated staging database); `bootstrap.sh` fails closed otherwise.

## Product owner packaging contract extension (full-product closure)

Contract extension (narrow, packaging/wiring only; no product code, `nonprod-deploy.yml` or `deploy_nonprod_vm.sh` change): the original accepted readbacks used 15 service owners plus the request-driven `agora-interaction-worker`, so the isolated staging release now packages that existing closure in addition to the five `/bff/readyz` owners. It does **not** deploy every Dev service (Dev's 28 configured HTTP targets / 24 owners / 54 services are monitoring counts, not a deploy list).

- Single source: `staging_sanitize.CORE_OWNER_IMAGE_KEYS` + `PRODUCT_OWNER_IMAGE_KEYS` (`REQUIRED_OWNER_IMAGE_KEYS`). Key `x_y` maps to compose service `x-y` and env `PANTHEON_X_Y_IMAGE`. Product keys: `registry`, `telemetry`, `incidents`, `postmortems`, `evolution`, `lineage_read` (hard dependency of reconciliation-drift), `reconciliation_drift_svc`, `persona`, `consultation_svc`, `source_ingest`, `training_session_svc`, `policy_learning_svc`, `research_orchestrator_svc`, `agora_interaction_worker`, plus the existing `memory`, `capital` and `openclaw_gateway_adapter` owners consumed by BFF persona-memory, capital-read and OpenClaw ops routes (BFF `PANTHEON_MEMORY_API_URL` / `PANTHEON_CAPITAL_API_URL` / `PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL`; native Postgres stores, strict auth, adapter has no gateway/credentials and all adapter/broker/capital-binding writes off).
- The manifest `backend.images` **and** `rollback_baseline.backend_images` must carry every key as an immutable `@sha256:` digest (`OWNER_IMAGES` / `ROLLBACK_BASELINE_INCOMPLETE` otherwise). The Agora worker uses its own exact digest (original candidate `8c5c1181…` / restored baseline `94483319…`); nothing is inferred from newer images or rebuilt.
- Compose runs them under the `core` profile with `--no-build`, `pull_policy: never`, the same safe-off flags, isolated Postgres/NATS and per-owner native stores under `${STAGING_DATA_MOUNT}/product` (included in backup/restore via `OWNER_STORE_PATHS`). The BFF is wired to the owner URLs it uses for Management/Agora/Persona/Research/approval routes.
- Exact required-owner rollback: the collector rehearsal switches every required owner to the baseline digest and back, and `verify_exact_pair_rollback` rejects a readback that omits or mismatches any owner. `governance` (`http://127.0.0.1:8082/health`) and `deployment` (`http://127.0.0.1:8095/health`) also carry standard urllib `/health` healthchecks (`interval: 10s`, `timeout: 5s`, `retries: 10`, `start_period: 15s`) in `deploy/staging/docker-compose.staging.yml`. Collection fails (`CORE_OWNER_UNSERVED` / `PRODUCT_OWNER_UNSERVED` on initial gate, `ROLLBACK_BASELINE_UNHEALTHY` on rollback leg, `RESTORE_CANDIDATE_UNHEALTHY` on restore leg) unless every required owner (`REQUIRED_OWNER_IMAGE_KEYS`, honoring the baseline skip set) is running, healthy where a healthcheck exists, has continuous uptime (`now` minus `State.StartedAt`) of at least `STAGING_OWNER_MIN_UPTIME_SECONDS` (default `15`), and has an unchanged `(cid, RestartCount)` compared against the immediately preceding sample in the wait window (failing fast only when every unserved owner has increased `RestartCount` on at least 3 consecutive samples, so a single early startup restart that stabilizes with sufficient uptime is served); unserved core owners are reported with structure-only diagnostics (container state, `/workspace/services/...` traceback frames, and public exception types). Every staging compose owner that calls `persistence_posture` (`governance`, `operator-bff`, and the 11 postgres-backed product owners) explicitly sets its non-dev `postgres` store/audit backend variables in `deploy/staging/docker-compose.staging.yml`.
- Not shipped: `dev-paper-principal-issuer`, periodic producers/dispatchers/schedulers, OpenClaw adapter, search-svc, broker, FinRL/Dev smoke services.
- New required hosted inputs (fail closed, never defaulted): `STAGING_TENANT_ID` (GitHub `staging` Environment variable; bootstrap `TENANT_ID_MISSING`) and, in the isolated secrets env, `DATABASE_URL`, `PERSONA_STORE_DSN`, `PERSONA_CAPABILITY_STORE_DSN`, `AGORA_{WORKSHOP,DATASET,GOVERNANCE,RESEARCH}_STORE_DSN` (isolated staging DB DSNs without routing overrides) plus `PANTHEON_RUNTIME_MANAGER_TOKEN`, `CONSULTATION_SERVICE_TOKEN`, `CONSULTATION_HANDOFF_TOKEN`, `PANTHEON_TELEMETRY_SERVICE_TOKEN`, `EVOLUTION_AUTH_TOKEN`, `RECONCILIATION_DRIFT_AUTH_TOKEN`, `POLICY_LEARNING_SERVICE_TOKEN`, `PANTHEON_PERSONA_SERVICE_TOKEN` and the JWT secrets `PANTHEON_RESEARCH_JWT_SECRET`, `PANTHEON_REGISTRY_JWT_SECRET`, `PANTHEON_TELEMETRY_JWT_SECRET`, `PERSONA_JWT_SECRET`, `TRAINING_SESSION_JWT_SECRET`, `CAPITAL_JWT_SECRET` and `PANTHEON_CAPITAL_JWT_SECRET` (same value; Capital verifier and BFF-minted service JWT) and `PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN`. Well-known Dev defaults (`pantheon-local-*`, `*-internal`) are rejected (`SECRET_CONTENT_INVALID`).
- Local tests prove controller/wiring behavior only; they are not hosted evidence.

## Public runtime config (`/runtime-config.js`)

Bootstrap renders only the accepted FE `pantheon.fe.public-runtime-config.v1` fields (`schemaVersion`, `environment`, `configRef` = release ID, `bffBaseUrl`, `gcpIdentity{apiKey,projectId,authDomain,issuer,audience}`, truthful `configSha256`) outside the sealed FE release. Deployment identity metadata, safe flags and secrets stay in `deployment.json` and never enter the public config.

Required hosted inputs (public isolated Identity config, supplied by the operator after GCP auth; no fallback, bootstrap fails closed with `PUBLIC_IDENTITY_CONFIG_MISSING`): `STAGING_PUBLIC_GCP_IDENTITY_API_KEY`, `STAGING_PUBLIC_GCP_IDENTITY_PROJECT_ID`, `STAGING_PUBLIC_GCP_IDENTITY_AUTH_DOMAIN`; optional `STAGING_PUBLIC_GCP_IDENTITY_ISSUER`, `STAGING_PUBLIC_GCP_IDENTITY_AUDIENCE`.

Collector image contract: `pantheon-staging-collect-gates` does not require custom `org.pantheon.*` image labels. Migration/compatibility identity is proven from the exact manifest, `migration-spec.json` hash match, live catalog (every non-system app schema, schema-qualified) before/after, and old-app-new-schema and backup-restore observations. The product has no `schema_migrations` table: forward migration applies the versioned SQL from the release manifest's `backend.commit` (`services/trade_journey/migrations/*.sql`, fetched/archived from `manifest["backend"]["commit"]`, rendered and verified against `manifest["migration_set_sha256"]` by `prod_preflight.py migration render` during bundle assembly, and installed at `/var/lib/pantheon-staging-root/state/migration-material/`); the set digest is sha256 of sorted `<file-sha256>  <name>\n` lines and must equal the manifest `migration_set_sha256`. Seed validation covers all catalog relations including empty tables; backup/restore also archives the durable owner stores `bff`, `runtime`, `governance`, `product` from a single consistent frozen copy and compares catalog hash, row counts and file manifest. Acknowledged owner state is proven through each owner's native store, whatever backend it selects: the collector writes `stg-ack-<release_id>` via the governance approval-decision store (PostgreSQL or JSON per `GOVERNANCE_STORE_BACKEND`, at the container's configured path) and the BFF session-lifecycle store inside the running containers, recreates the owner, reads the record back, and checks the restored owner-store archive for file-backed records. An unused JSON directory of a PG-backed owner may be empty; runtime-manager state files, when present at their configured `/data/runtime` paths, must be valid JSON.
