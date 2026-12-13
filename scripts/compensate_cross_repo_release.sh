#!/usr/bin/env bash
# Restore the exact hosted FE/BFF baseline after a rejected cross-repo release.
#
# The frontend deploy workflow owns its atomic symlink switch and rollback.
# This helper proves that it returned to the pre-release frontend commit, then
# restores the retained prior BFF images under a fresh shared environment lease.
# Equal source commits never substitute for exact artifact readback.

set -euo pipefail
umask 077

die() {
  echo "[cross-repo-release-compensation] ERROR: $*" >&2
  exit 75
}

required() {
  local name="$1"
  [[ -n "${!name:-}" ]] || die "${name} is required"
}

for name in \
  PANTHEON_ENVIRONMENT_LEASE_TOKEN \
  PANTHEON_LEASE_CONTROLLER_ROOT \
  PANTHEON_LEASE_CONTROLLER_SHA \
  PANTHEON_LEASE_CLI_SHA256 \
  PANTHEON_LEASE_WRAPPER_SHA256 \
  PANTHEON_RELEASE_REPO_ROOT \
  PANTHEON_ROLLBACK_BACKEND_SHA \
  PANTHEON_ROLLBACK_FRONTEND_SHA \
  PANTHEON_FAILED_BACKEND_SHA \
  PANTHEON_FAILED_FRONTEND_SHA \
  PANTHEON_RELEASE_CANDIDATE_ID \
  PANTHEON_ROLLBACK_EVIDENCE_OUT \
  DEV_BFF_URL \
  DEV_FE_URL \
  REMOTE_USER \
  DEV_VM \
  DEV_ZONE \
  GCP_DEPLOY_PROJECT_ID \
  RUNNER_TEMP \
  GITHUB_REPOSITORY \
  GITHUB_RUN_ID \
  GITHUB_RUN_ATTEMPT \
  GITHUB_SERVER_URL; do
  required "${name}"
done

sha_pattern='^[0-9a-f]{40}$'
digest_pattern='^[0-9a-f]{64}$'
[[ "${PANTHEON_LEASE_CONTROLLER_SHA}" =~ ${sha_pattern} ]] \
  || die "lease controller SHA is invalid"
[[ "${PANTHEON_LEASE_CLI_SHA256}" =~ ${digest_pattern} ]] \
  || die "lease CLI SHA-256 is invalid"
[[ "${PANTHEON_LEASE_WRAPPER_SHA256}" =~ ${digest_pattern} ]] \
  || die "lease wrapper SHA-256 is invalid"
[[ "${PANTHEON_ROLLBACK_BACKEND_SHA}" =~ ${sha_pattern} ]] \
  || die "rollback backend SHA is invalid"
[[ "${PANTHEON_ROLLBACK_FRONTEND_SHA}" =~ ${sha_pattern} ]] \
  || die "rollback frontend SHA is invalid"
[[ "${PANTHEON_FAILED_BACKEND_SHA}" =~ ${sha_pattern} ]] \
  || die "failed backend SHA is invalid"
[[ "${PANTHEON_FAILED_FRONTEND_SHA}" =~ ${sha_pattern} ]] \
  || die "failed frontend SHA is invalid"
[[ "${PANTHEON_RELEASE_CANDIDATE_ID}" =~ ${digest_pattern} ]] \
  || die "release candidate ID is invalid"
if [[ -n "${PANTHEON_RELEASE_CONTROLLER_LOG:-}" ]]; then
  [[ -f "${PANTHEON_RELEASE_CONTROLLER_LOG}" && ! -L "${PANTHEON_RELEASE_CONTROLLER_LOG}" ]] \
    || die "release controller log is missing or unsafe"
fi

lease_controller="$(realpath "${PANTHEON_LEASE_CONTROLLER_ROOT}")"
release_root="$(realpath "${PANTHEON_RELEASE_REPO_ROOT}")"
lease_cli="${lease_controller}/scripts/dev_environment_lease.py"
lease_wrapper="${lease_controller}/scripts/run_with_dev_environment_lease.sh"
deploy_script="${release_root}/scripts/deploy_nonprod_vm.sh"
evidence_helper="${release_root}/scripts/dev_artifact_compensation_evidence.py"
actual_lease_controller_sha="$(git -C "${lease_controller}" rev-parse HEAD)" \
  || die "lease controller HEAD could not be read"
[[ "${actual_lease_controller_sha}" == "${PANTHEON_LEASE_CONTROLLER_SHA}" ]] \
  || die "lease controller is not the pinned trust root (checked out ${actual_lease_controller_sha}, workflow pin ${PANTHEON_LEASE_CONTROLLER_SHA})"
[[ -f "${lease_cli}" && ! -L "${lease_cli}" ]] || die "lease CLI is unsafe"
[[ -f "${lease_wrapper}" && ! -L "${lease_wrapper}" ]] || die "lease wrapper is unsafe"
[[ -f "${deploy_script}" && ! -L "${deploy_script}" ]] || die "deploy script is unsafe"
[[ -f "${evidence_helper}" && ! -L "${evidence_helper}" ]] || die "artifact evidence helper is unsafe"
printf '%s  %s\n' \
  "${PANTHEON_LEASE_CLI_SHA256}" "${lease_cli}" \
  "${PANTHEON_LEASE_WRAPPER_SHA256}" "${lease_wrapper}" \
  | sha256sum --check --strict \
  || die "lease controller file hashes do not match the workflow-supplied trust root"
echo "[cross-repo-release-compensation] verified workflow-supplied lease controller trust root ${PANTHEON_LEASE_CONTROLLER_SHA}"

# Bounded GitHub rate-limit wait shared by the FE run lookup and the cleanup
# lease verify/release. Hard ceiling 65 minutes; same semantics as the lease
# CLI's --rate-limit-wait-seconds and the release controller.
rate_limit_wait_max="${PANTHEON_RELEASE_MAX_RATE_LIMIT_WAIT_SECONDS:-3900}"
[[ "${rate_limit_wait_max}" =~ ^[0-9]+$ ]] && (( rate_limit_wait_max <= 3900 )) \
  || die "PANTHEON_RELEASE_MAX_RATE_LIMIT_WAIT_SECONDS must be an integer within 0..3900"
export PANTHEON_RELEASE_MAX_RATE_LIMIT_WAIT_SECONDS="${rate_limit_wait_max}"

# Run a lease CLI command, retrying only while its stderr reports a GitHub
# rate limit, within the bounded wait. Any other failure returns immediately.
lease_cmd_with_rate_limit_wait() {
  local budget="${rate_limit_wait_max}" waited=0 step err rc
  err="$(mktemp "${RUNNER_TEMP%/}/lease-cmd-err-XXXXXX")"
  while true; do
    rc=0
    "$@" 2>"${err}" || rc=$?
    cat "${err}" >&2
    if (( rc == 0 )); then rm -f "${err}"; return 0; fi
    if grep -qi 'rate[ _-]limit' "${err}" && (( waited < budget )); then
      step="${PANTHEON_RELEASE_RATE_LIMIT_POLL_SECONDS:-30}"
      (( waited + step > budget )) && step=$((budget - waited))
      (( step > 0 )) || { rm -f "${err}"; return "${rc}"; }
      sleep "${step}"
      waited=$((waited + step))
      continue
    fi
    rm -f "${err}"
    return "${rc}"
  done
}

lease_token="${PANTHEON_ENVIRONMENT_LEASE_TOKEN}"
unset PANTHEON_ENVIRONMENT_LEASE_TOKEN
export -n lease_token 2>/dev/null || true

lease_dir="$(mktemp -d "${RUNNER_TEMP%/}/pantheon-release-rollback-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-XXXXXX")"
chmod 0700 "${lease_dir}"
export TARGET_ENV=dev
artifact_env="${lease_dir}/artifact-compensation.env"
artifact_readback="${lease_dir}/artifact-readback.json"
# Inputs were fetched by exact Actions IDs and externally sealed ZIP digests.
# Validate the complete admission before acquiring a compensation lease.
python3 "${evidence_helper}" prepare --provenance actions-download --output-env "${artifact_env}"
# Only the helper's fixed-schema, shell-quoted nonsecret exports are executable.
source "${artifact_env}"
target_backend_sha="${PANTHEON_ROLLBACK_BACKEND_SHA}"
if [[ "${PANTHEON_DEV_ARTIFACT_OPERATION:-}" == "restore-final" || "${PANTHEON_DEV_ARTIFACT_TARGET:-}" == "final" ]]; then
  target_backend_sha="${PANTHEON_FAILED_BACKEND_SHA}"
fi
state_file="${lease_dir}/state.json"
acquisition_file="${lease_dir}/acquisition.json"
pid_file="${lease_dir}/heartbeat.pid"
identity_file="${lease_dir}/heartbeat-identity.json"
failure_file="${lease_dir}/heartbeat-failure.json"
shutdown_file="${lease_dir}/heartbeat-stop.json"
heartbeat_log="${lease_dir}/heartbeat.log"
heartbeat_pid=""
rollback_succeeded=false

heartbeat_stopped() {
  local state
  [[ -n "${heartbeat_pid}" ]] || return 0
  state="$(ps -o stat= -p "${heartbeat_pid}" 2>/dev/null | tr -d '[:space:]')"
  case "${state}" in
    ""|Z*|X*|x*) return 0 ;;
  esac
  return 1
}

stop_heartbeat() {
  heartbeat_stopped && return 0
  python3 "${lease_cli}" verify-heartbeat-identity \
    --identity-file "${identity_file}" \
    --pid "${heartbeat_pid}" \
    --expected-cli "${lease_cli}" \
    --state-file "${state_file}" >/dev/null || return 1
  kill -TERM "${heartbeat_pid}" 2>/dev/null || {
    heartbeat_stopped && return 0
    return 1
  }
  kill -CONT "${heartbeat_pid}" 2>/dev/null || true
  for _ in $(seq 1 40); do
    heartbeat_stopped && return 0
    sleep 0.25
  done
  return 1
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ -n "${heartbeat_pid}" ]]; then
    if ! stop_heartbeat; then
      echo "[cross-repo-release-compensation] heartbeat identity could not be stopped safely" >&2
      status=75
    fi
  fi
  if [[ "${rollback_succeeded}" == "true" ]]; then
    [[ ! -e "${failure_file}" ]] || status=75
    [[ -s "${shutdown_file}" ]] || status=75
    if [[ "${status}" -eq 0 ]]; then
      PANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}" \
        python3 "${lease_cli}" verify \
          --repository ajoe734/execute-plans \
          --branch environment-coordination \
          --path .pantheon/environment-leases/pantheon-dev-environment.json \
          --resource pantheon-dev-environment \
          --state-file "${state_file}" \
          --max-heartbeat-age-seconds 120 \
          --rate-limit-wait-seconds "${rate_limit_wait_max}" >/dev/null || status=75
    fi
    if [[ "${status}" -eq 0 ]]; then
      PANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}" \
        lease_cmd_with_rate_limit_wait python3 "${lease_cli}" release \
          --repository ajoe734/execute-plans \
          --branch environment-coordination \
          --path .pantheon/environment-leases/pantheon-dev-environment.json \
          --resource pantheon-dev-environment \
          --state-file "${state_file}" >/dev/null || status=75
    fi
  elif [[ "${status}" -eq 79 ]]; then
    echo "[cross-repo-release-compensation] rate_limited_rollback_pending; no restore authorized" >&2
  else
    echo "[cross-repo-release-compensation] rollback incomplete; lease remains quarantined until TTL" >&2
  fi
  lease_token=""
  exit "${status}"
}
trap cleanup EXIT INT TERM

rollback_lease_deadline=$((SECONDS + 3900))
PANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}" \
  python3 "${lease_cli}" acquire \
    --repository ajoe734/execute-plans \
    --branch environment-coordination \
    --path .pantheon/environment-leases/pantheon-dev-environment.json \
    --resource pantheon-dev-environment \
    --mode deployment \
    --owner "pantheon:${GITHUB_REPOSITORY}:${GITHUB_RUN_ID}:${GITHUB_RUN_ATTEMPT}:${PANTHEON_DEV_ARTIFACT_OPERATION:-rollback}" \
    --ttl-seconds 300 \
    --wait-seconds 3900 \
    --poll-seconds 5 \
    --state-file "${state_file}" \
    --expected-backend-sha "${target_backend_sha}" \
    --run-url "${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}" \
    --json-out "${acquisition_file}"

rollback_rate_wait=$((rollback_lease_deadline - SECONDS))
if (( rollback_rate_wait <= 0 )); then
  echo "rate_limited_rollback_pending: rollback lease budget exhausted before verification" >&2
  exit 79
fi
PANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}" \
  python3 "${lease_cli}" verify \
    --repository ajoe734/execute-plans --branch environment-coordination \
    --path .pantheon/environment-leases/pantheon-dev-environment.json \
    --resource pantheon-dev-environment --state-file "${state_file}" \
    --max-heartbeat-age-seconds 120 --initial-visibility-wait-seconds 15 \
    --initial-visibility-poll-seconds 1 \
    --rate-limit-wait-seconds "${rollback_rate_wait}" >/dev/null

exec {token_fd}<<<"${lease_token}"
env -i \
  PATH="${PATH}" HOME="${HOME}" LANG=C.UTF-8 \
  PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1 PYTHONSTARTUP= PYTHONINSPECT= \
  GITHUB_ACTIONS="${GITHUB_ACTIONS:-}" \
  python3 "${lease_cli}" heartbeat-loop \
    --repository ajoe734/execute-plans \
    --branch environment-coordination \
    --path .pantheon/environment-leases/pantheon-dev-environment.json \
    --resource pantheon-dev-environment \
    --state-file "${state_file}" \
    --ttl-seconds 300 \
    --interval-seconds 60 \
    --failure-json-out "${failure_file}" \
    --shutdown-json-out "${shutdown_file}" \
    --identity-json-out "${identity_file}" \
    --token-stdin \
    <&"${token_fd}" >"${heartbeat_log}" 2>&1 &
heartbeat_pid=$!
exec {token_fd}<&-
printf '%s\n' "${heartbeat_pid}" > "${pid_file}"

for _ in $(seq 1 100); do
  [[ -s "${identity_file}" ]] && break
  kill -0 "${heartbeat_pid}" 2>/dev/null || {
    sed -n '1,200p' "${heartbeat_log}" >&2 || true
    die "lease heartbeat exited before becoming identity-bound"
  }
  sleep 0.1
done
[[ -s "${identity_file}" ]] || die "lease heartbeat identity was not recorded"


export TARGET_ENV=dev
export PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE="${state_file}"
export PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE="${pid_file}"
export PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE="${identity_file}"
export PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE="${failure_file}"
export PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_LOG="${heartbeat_log}"
export PANTHEON_DEV_ENVIRONMENT_LEASE_MAX_HEARTBEAT_AGE_SECONDS=120
export PANTHEON_DEV_ENVIRONMENT_LEASE_VERIFY_INTERVAL_SECONDS=30

# Bind the FE controller to the admitted frontend deploy run: the accepted
# release receipt keeps only run_id, so read that run's immutable head_sha
# (the FE controller commit, distinct from the FE candidate and BE controller
# SHAs) through the original GitHubClient.get_run. No receipt -> no binding
# (failed-release compensation); an unreadable or invalid one is fatal.
fe_controller_sha=""
accepted_receipt="${RELEASE_EVIDENCE_DIR:-}/release-controller-accepted.json"
if [[ -n "${RELEASE_EVIDENCE_DIR:-}" && -f "${accepted_receipt}" && ! -L "${accepted_receipt}" ]]; then
  fe_controller_sha="$(CROSS_REPO_RELEASE_TOKEN="${lease_token}" \
    python3 - "${release_root}" "${accepted_receipt}" <<'PY' || true
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
import cross_repo_release_controller as controller

try:
    receipt = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    run_id = int(receipt["frontend_deploy"]["run_id"])
    client = controller.GitHubClient(
        api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        token=os.environ["CROSS_REPO_RELEASE_TOKEN"],
        repository=controller.FRONTEND_REPOSITORY,
        max_rate_limit_wait_seconds=float(
            os.environ.get("PANTHEON_RELEASE_MAX_RATE_LIMIT_WAIT_SECONDS", "3900")
        ),
    )
    run = client.get_run(run_id)
    path = str(run.get("path") or "").split("@", 1)[0]
    head_sha = controller.exact_sha(str(run.get("head_sha") or "").lower(), "FE controller SHA")
    if (
        run.get("id") != run_id
        or path != f".github/workflows/{controller.DEPLOY_WORKFLOW}"
        or run.get("event") != "workflow_dispatch"
        or run.get("head_branch") != controller.FRONTEND_BRANCH
    ):
        raise ValueError("admitted FE deploy run identity mismatch")
    print(head_sha)
except Exception:
    raise SystemExit(1)
PY
  )"
  [[ "${fe_controller_sha}" =~ ${sha_pattern} ]] \
    || die "admitted FE controller identity could not be resolved from the accepted frontend deploy run"
fi
export PANTHEON_DEV_FE_CONTROLLER_SHA="${fe_controller_sha}"

extra_deploy_args=()
if [[ -n "${PANTHEON_DEV_ARTIFACT_TARGET:-}" ]]; then
  extra_deploy_args+=(--artifact-target "${PANTHEON_DEV_ARTIFACT_TARGET}")
fi

PANTHEON_DEV_ROLLBACK_BACKEND_SHA="${PANTHEON_ROLLBACK_BACKEND_SHA}" \
PANTHEON_ENVIRONMENT_LEASE_TOKEN="${lease_token}" \
  "${lease_wrapper}" \
    bash "${deploy_script}" \
      --environment dev \
      --component bff \
      --sha "${target_backend_sha}" \
      --project-id "${GCP_DEPLOY_PROJECT_ID}" \
      "--artifact-${PANTHEON_DEV_ARTIFACT_OPERATION}" \
      --artifact-readback-out "${artifact_readback}" \
      --deadline-seconds "${DEV_ROLLBACK_DEPLOY_DEADLINE_SECONDS:-1500}" \
      "${extra_deploy_args[@]}"

python3 - \
  "${release_root}" \
  "${artifact_readback}" \
  "${PANTHEON_ROLLBACK_EVIDENCE_OUT}" \
  "${PANTHEON_RELEASE_CONTROLLER_LOG:-}" <<'PY'
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
import dev_artifact_compensation_evidence as artifact

try:
    readback_path = Path(sys.argv[2])
    output_path = Path(sys.argv[3])
    log_arg = sys.argv[4] if len(sys.argv) > 4 else ""
    failure_log = Path(log_arg) if log_arg and log_arg != "None" and Path(log_arg).is_file() else None
    operation = os.environ.get("PANTHEON_DEV_ARTIFACT_OPERATION", "restore")

    if operation == "verify":
        output_path.parent.mkdir(parents=True, exist_ok=True)
        raw_readback = artifact.private_bytes(readback_path, limit=65536)
        artifact.private_write(output_path, raw_readback)
    else:
        evidence = artifact.compensation_evidence(dict(os.environ), "actions-download", readback_path, failure_log)
        artifact.private_write(output_path, artifact.capture.encoded(evidence))
except (artifact.capture.CaptureError, OSError, ValueError, TypeError, AttributeError, KeyError):
    raise SystemExit("artifact compensation evidence rejected") from None
PY

rollback_succeeded=true
