#!/usr/bin/env bash
# Deploy Pantheon non-prod VM compose stacks from a verified git commit.
#
# This script is designed for GitHub Actions, but it can also be run by an
# operator from a workstation with the configured remote transport. The VM's human-facing checkout
# is used only as the git object source and snapshot target; deployment runs from
# a managed clean worktree under ~/pantheon-ci-deploy.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PANTHEON_DEPLOY_CONTROLLER_CONTRACT_VERSION="dev-root-isolation-v1"

# Large hosted dev datasets can make one lifecycle projection tick take
# 150-180 seconds. Keep the compose default fail-closed at 120 seconds, while
# managed dev deploys explicitly allow one slow tick plus scheduling headroom.
DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="${DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS:-300}"
# Strict by default. This script always passes an explicit value that overrides the
# compose default; opt in with DEV_BFF_AUTH_STUB=true DEV_BFF_AUTH_MODE=permissive.
DEV_BFF_AUTH_STUB="${DEV_BFF_AUTH_STUB:-false}"
DEV_BFF_AUTH_MODE="${DEV_BFF_AUTH_MODE:-strict}"
DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS="${DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS:-120}"
DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS="${DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS:-2}"
DEV_DEPLOY_DEADLINE_SECONDS="${DEV_DEPLOY_DEADLINE_SECONDS:-${DEV_DEPLOY_TIMEOUT_SECONDS:-7200}}"
DEV_ROLLBACK_BACKEND_SHA="${DEV_ROLLBACK_BACKEND_SHA:-${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-}}"
DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED="${DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED:-false}"
PANTHEON_DEV_PAPER_EXPRESSION_LAYER="${PANTHEON_DEV_PAPER_EXPRESSION_LAYER-${DEV_PAPER_EXPRESSION_LAYER-off}}"
DEV_EVOLUTION_AUTO_CONSUMER_ENABLED="${DEV_EVOLUTION_AUTO_CONSUMER_ENABLED:-${EVOLUTION_AUTO_CONSUMER_ENABLED:-false}}"
DEV_L2_EXTRACTION_ENABLED="${DEV_L2_EXTRACTION_ENABLED:-false}"
DEV_L2_EXTRACTION_DAILY_CALL_CAP="${DEV_L2_EXTRACTION_DAILY_CALL_CAP:-400}"
DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED="${DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED:-false}"
DEV_MEMORY_LLM_BRIDGE_ENABLED="${DEV_MEMORY_LLM_BRIDGE_ENABLED:-false}"
DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET="${DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET:-500}"
DEV_PERSONA_EVALUATOR_PAPER_POOL_ID="${DEV_PERSONA_EVALUATOR_PAPER_POOL_ID:-${PERSONA_EVALUATOR_PAPER_POOL_ID:-pool-paper-default}}"
DEV_PERSONA_RANKING_TOKEN_FILE="${DEV_PERSONA_RANKING_TOKEN_FILE:-${PERSONA_RANKING_TOKEN_FILE:-/run/pantheon-principals/PERSONA_RANKING_TOKEN}}"
DEV_PERSONA_ALLOCATION_TOKEN_FILE="${DEV_PERSONA_ALLOCATION_TOKEN_FILE:-${PERSONA_ALLOCATION_TOKEN_FILE:-/run/pantheon-principals/PERSONA_ALLOCATION_TOKEN}}"
DEV_SHADOW_REPLAY_AGENT_ID="${DEV_SHADOW_REPLAY_AGENT_ID:-${PANTHEON_SHADOW_REPLAY_AGENT_ID:-}}"
DEV_SHADOW_REPLAY_POLICY_URL="${DEV_SHADOW_REPLAY_POLICY_URL:-${PANTHEON_SHADOW_REPLAY_POLICY_URL:-}}"
# Verifier/dev-login credentials come from a secret source, never compose defaults.
# Strict mode without them is refused by the preflight gate.
DEV_BFF_JWT_SECRET="${DEV_BFF_JWT_SECRET:-}"
DEV_PAPER_PRINCIPALS_AUTHORIZED="${DEV_PAPER_PRINCIPALS_AUTHORIZED:-false}"
PANTHEON_DEV_CAPITAL_JWT_SECRET="${PANTHEON_DEV_CAPITAL_JWT_SECRET:-$DEV_BFF_JWT_SECRET}"
DEV_BFF_JWT_ISSUER="${DEV_BFF_JWT_ISSUER:-pantheon-dev}"
DEV_BFF_JWT_AUDIENCE="${DEV_BFF_JWT_AUDIENCE:-bff-operators}"
DEV_BFF_JWKS_URI="${DEV_BFF_JWKS_URI:-}"
DEV_BFF_OIDC_DISCOVERY_URL="${DEV_BFF_OIDC_DISCOVERY_URL:-}"
DEV_BFF_OIDC_ISSUER="${DEV_BFF_OIDC_ISSUER:-}"
DEV_BFF_OIDC_AUDIENCE="${DEV_BFF_OIDC_AUDIENCE:-}"
DEV_BFF_OIDC_CLIENT_ID="${DEV_BFF_OIDC_CLIENT_ID:-}"
DEV_BFF_OIDC_CLIENT_SECRET="${DEV_BFF_OIDC_CLIENT_SECRET:-}"
# Dedicated server-bound identities used by governed dev proofs. Client IDs
# are public identifiers with stable dev defaults; every secret must be
# supplied independently by the deploy environment. Keeping these pairs
# separate is what gives approval/apply evidence distinct immutable subjects.
DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID="${DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID:-pantheon-dev-viewer-v1}"
DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET:-}"
DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID="${DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID:-pantheon-dev-approver-v1}"
DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET:-}"
DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID="${DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID:-pantheon-dev-risk-owner-v1}"
DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET:-}"
DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID="${DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID:-pantheon-dev-operator-a-v1}"
DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET:-}"
DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID="${DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID:-pantheon-dev-operator-b-v1}"
DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET:-}"
DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID="${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID:-pantheon-dev-admin-test}"
DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET="${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET:-}"
DEV_BFF_MFA_REQUIRED="${DEV_BFF_MFA_REQUIRED:-false}"
DEV_BFF_MFA_CLAIMS="${DEV_BFF_MFA_CLAIMS:-amr,acr,mfa,mfa_verified,firebase.sign_in_second_factor}"
DEV_BFF_MFA_VALUES="${DEV_BFF_MFA_VALUES:-true,1,yes,mfa,otp,totp,webauthn}"
DEV_BFF_REQUIRE_EMAIL_VERIFIED="${DEV_BFF_REQUIRE_EMAIL_VERIFIED:-true}"
# Dev credentials keep distinct subjects and roles, without claiming MFA.
# Genuine second-factor policies are separate from this password-only login.
DEV_BFF_ROLE_CLAIMS="${DEV_BFF_ROLE_CLAIMS:-roles,role}"
DEV_BFF_ROLE_MAP="${DEV_BFF_ROLE_MAP:-}"
DEV_BFF_ROLE_MAP_MODE="${DEV_BFF_ROLE_MAP_MODE:-passthrough}"
DEV_BFF_DEFAULT_ROLE="${DEV_BFF_DEFAULT_ROLE:-viewer}"
# Human-provisioned service credential shared only by operator-bff and the
# OpenClaw adapter. There is intentionally no generated/local fallback.
DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN="${DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN:-}"
DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="${DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED:-true}"
# Human-provisioned credential of the Agora paper execution lane
# (AGORA-PAPER-INTENT-EXECUTION-20261127). Intentionally NOT a deploy gate: when
# unset, operator-bff rejects the lane and paper-signal-producer keeps its
# consumer off (not_configured), so a missing secret never rolls back a dev deploy.
DEV_AGORA_PAPER_EXECUTION_SERVICE_TOKEN="${DEV_AGORA_PAPER_EXECUTION_SERVICE_TOKEN:-}"
# Optional long-lived Claude CLI credential for the openclaw-gateway
# container's own `claude -p` calls. Empty means it stays on its persisted
# interactive-login session.
DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN="${DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN:-}"
DEV_OPENCLAW_ANTHROPIC_API_KEY="${DEV_OPENCLAW_ANTHROPIC_API_KEY:-}"
DEV_OPENCLAW_OPENAI_API_KEY="${DEV_OPENCLAW_OPENAI_API_KEY:-}"
DEV_OPENCLAW_OPENAI_API_KEY_2="${DEV_OPENCLAW_OPENAI_API_KEY_2:-}"
DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID="${DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}"
DEV_OPENCLAW_ANTHROPIC_API_KEY_2="${DEV_OPENCLAW_ANTHROPIC_API_KEY_2:-}"
DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2="${DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:-}"
DEV_BFF_TENANT_ID="${DEV_BFF_TENANT_ID:-tenant-dev}"
DEV_BFF_ALLOWED_TENANTS="${DEV_BFF_ALLOWED_TENANTS:-${DEV_BFF_TENANT_ID},pantheon-dev}"
DEV_ASSISTANT_KERNEL_ENABLED="${DEV_ASSISTANT_KERNEL_ENABLED:-true}"
DEV_ASSISTANT_CONTROL_MODE_STORE_PATH="${DEV_ASSISTANT_CONTROL_MODE_STORE_PATH:-/data/bff/assistant-control-mode.json}"
DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH="${DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH:-}"
DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS="${DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS:-300}"
DEV_BFF_STUB_CAPABILITIES="${DEV_BFF_STUB_CAPABILITIES:-assistant.kernel.debug,assistant.kernel.repair}"
DEV_MANAGEMENT_AI_STORE_BACKEND="${DEV_MANAGEMENT_AI_STORE_BACKEND:-postgres}"
DEV_MANAGEMENT_AI_STORE_SCHEMA="${DEV_MANAGEMENT_AI_STORE_SCHEMA-management_ai}"
DEV_MANAGEMENT_AI_DB_USER="${DEV_MANAGEMENT_AI_DB_USER:-pantheon_management_ai}"
DEV_MANAGEMENT_AI_DB_PASSWORD="${DEV_MANAGEMENT_AI_DB_PASSWORD:-pantheon_management_ai_dev}"
DEV_MANAGEMENT_AI_DB_NAME="${DEV_MANAGEMENT_AI_DB_NAME:-pantheon}"
DEV_MANAGEMENT_AI_DATABASE_URL="${DEV_MANAGEMENT_AI_DATABASE_URL:-}"
DEV_RECONCILIATION_DRIFT_STORE_BACKEND="${DEV_RECONCILIATION_DRIFT_STORE_BACKEND:-postgres}"
DEV_RECONCILIATION_DRIFT_STORE_DSN="${DEV_RECONCILIATION_DRIFT_STORE_DSN:-postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon}"
DEV_AGORA_PRIVATE_CONTENT_DEV_KEK="${DEV_AGORA_PRIVATE_CONTENT_DEV_KEK:-}"
DEV_MANAGEMENT_AI_ATTACH_BUCKET="${DEV_MANAGEMENT_AI_ATTACH_BUCKET:-}"
DEV_MANAGEMENT_AI_ATTACH_LOCATION="${DEV_MANAGEMENT_AI_ATTACH_LOCATION:-asia-east1}"
PANTHEON_DEV_DOCKER_PRUNE="${PANTHEON_DEV_DOCKER_PRUNE:-false}"
PANTHEON_DEV_DOCKER_BUILDER_PRUNE="${PANTHEON_DEV_DOCKER_BUILDER_PRUNE:-true}"
PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE="${PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE:-true}"
PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE="${PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE:-20GB}"
PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB="${PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB:-25}"
PANTHEON_DEV_ARTIFACT_KEEP_ACCEPTED="${PANTHEON_DEV_ARTIFACT_KEEP_ACCEPTED:-3}"
PANTHEON_DEV_ARTIFACT_RETENTION_DRY_RUN="${PANTHEON_DEV_ARTIFACT_RETENTION_DRY_RUN:-false}"
# Telemetry cleanup is maintenance, not a required deployment step.  A root
# deploy must stay bounded even when canonical telemetry has grown large.
# Enable it explicitly for a scheduled/one-off maintenance run.
PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE="${PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE:-false}"
DEV_COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-}"
SOURCE_REFRESH_EGRESS_MODE="${PANTHEON_EXTERNAL_EGRESS:-deny}"
SOURCE_REFRESH_ALLOWED_HOSTS="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}"
SOURCE_REFRESH_SELECTED="false"
case ",${DEV_COMPOSE_PROFILES}," in
  *,source-ingest-scheduler,*) SOURCE_REFRESH_SELECTED="true" ;;
esac
# PANTHEON_COLLECTOR_HOST must be exactly one valid hostname (no list, port, scheme).
if [[ -n "${PANTHEON_COLLECTOR_HOST:-}" ]] \
  && { [[ ${#PANTHEON_COLLECTOR_HOST} -gt 253 ]] \
    || ! [[ "${PANTHEON_COLLECTOR_HOST}" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$ ]]; }; then
  echo "[nonprod-deploy] ERROR: PANTHEON_COLLECTOR_HOST must be exactly one valid hostname" >&2
  exit 1
fi
# Steady state (outside bounded refresh): deny falls through to an allowlist
# of exactly PANTHEON_COLLECTOR_HOST when that named variable is configured.
if [[ "${SOURCE_REFRESH_SELECTED}" != "true" && "${SOURCE_REFRESH_EGRESS_MODE}" == "deny" \
  && -z "${SOURCE_REFRESH_ALLOWED_HOSTS}" && -n "${PANTHEON_COLLECTOR_HOST:-}" ]]; then
  SOURCE_REFRESH_EGRESS_MODE="allowlist"
  SOURCE_REFRESH_ALLOWED_HOSTS="${PANTHEON_COLLECTOR_HOST}"
fi
if [[ "${SOURCE_REFRESH_SELECTED}" == "true" ]]; then
  SOURCE_REFRESH_CONTROLLER_MODE="reconcile_and_pull"
  SOURCE_REFRESH_TRUTH_LEVEL="reconciled_live_proof"
  SOURCE_REFRESH_MAX_TICKS="${SOURCE_INGEST_CONTROLLER_MAX_TICKS:-1}"
  SOURCE_REFRESH_RESTART_POLICY="no"
else
  # The default owner is a durable internal reconciler. Provider egress stays
  # available only through the explicit bounded profile above, or, when
  # SOURCE_INGEST_STEADY_COLLECTOR_PULL=true is configured with exactly one
  # PANTHEON_COLLECTOR_HOST, the continuous Collector-only pull.
  if [[ "${SOURCE_INGEST_STEADY_COLLECTOR_PULL:-}" == "true" ]]; then
    if [[ -z "${PANTHEON_COLLECTOR_HOST:-}" ]]; then
      echo "[nonprod-deploy] ERROR: SOURCE_INGEST_STEADY_COLLECTOR_PULL=true requires PANTHEON_COLLECTOR_HOST" >&2
      exit 1
    fi
    SOURCE_REFRESH_CONTROLLER_MODE="collector_steady_pull"
  else
    SOURCE_REFRESH_CONTROLLER_MODE="reconcile_only"
  fi
  SOURCE_REFRESH_TRUTH_LEVEL="scheduled_tick"
  SOURCE_REFRESH_MAX_TICKS="0"
  SOURCE_REFRESH_RESTART_POLICY="unless-stopped"
fi
SOURCE_REFRESH_MAX_CONCURRENCY="${SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY:-1}"
SOURCE_REFRESH_MAX_RECORDS="${SOURCE_INGEST_MAX_RECORDS:-100}"
SOURCE_REFRESH_CONNECTOR_ID="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-tw-twse-tpex-official-market}"
SOURCE_REFRESH_DATASET="${SOURCE_INGEST_BOUNDED_DATASET:-}"
# TW-OFFICIAL-CHIP-FULL-MARKET-AND-SESSION-DATE-20261120: the three TWSE/TPEx official chip profiles store the whole
# session (~1310 rows) in one run; a smaller per-job cap would reject or cut it, so lift it to the profile budget.
case "${SOURCE_REFRESH_CONNECTOR_ID}" in
  tw-official-twse-margin-balances|tw-official-tpex-margin-balances|tw-official-tpex-institutional-flow)
    if [[ "${SOURCE_REFRESH_MAX_RECORDS}" =~ ^[0-9]+$ ]] && (( SOURCE_REFRESH_MAX_RECORDS < 3000 )); then
      SOURCE_REFRESH_MAX_RECORDS="3000"
    fi ;;
esac
SOURCE_REFRESH_TIMEOUT_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-1800}"
DEV_APP_DB_USER="${DEV_APP_DB_USER:-${PANTHEON_APP_DB_USER:-pantheon_app}}"

DEPLOY_ENV=""
COMPONENT="auto"
DEPLOY_SHA="${GITHUB_SHA:-}"
ALLOW_DIRTY="${PANTHEON_ALLOW_DIRTY_DEPLOY:-false}"
ALLOW_EXAMPLE_ENV="${PANTHEON_ALLOW_EXAMPLE_ENV:-false}"
DRY_RUN=false
ARTIFACT_RESTORE=false
ARTIFACT_VERIFY=false
ARTIFACT_READBACK_OUT=""
ARTIFACT_TARGET="${PANTHEON_DEV_ARTIFACT_TARGET:-baseline}"

validate_artifact_restore_request() {
  [[ "${ARTIFACT_TARGET:-baseline}" =~ ^(baseline|final)$ ]] || error "artifact target must be baseline or final"
  [[ "${ARTIFACT_RESTORE}" == true || "${ARTIFACT_VERIFY:-false}" == true ]] || return 0
  [[ "${ARTIFACT_RESTORE}" != true || "${ARTIFACT_VERIFY:-false}" != true ]] \
    || error "artifact restore and verify modes are mutually exclusive"
  [[ "${DEPLOY_ENV}:${COMPONENT}" == dev:bff && "${ALLOW_DIRTY}" != true ]] \
    || error "artifact restore requires a clean explicit dev:bff target"
  local expected_backend="${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA:-}"
  [[ "${ARTIFACT_TARGET:-baseline}" != "final" ]] || expected_backend="${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA:-}"
  [[ "${DEPLOY_SHA}" == "${expected_backend}" ]] || error "artifact restore SHA must match the admitted backend"
  local name sha256_names="MANIFEST_SHA256 DRIVER_SHA256 LIBRARY_SHA256 CANDIDATE_ID"
  if [[ "${ARTIFACT_TARGET:-baseline}" == "final" && "${ARTIFACT_RESTORE}" == true ]]; then
    sha256_names+=" FE_MANIFEST_SHA256 FE_DIST_SHA256"
  fi
  for name in ${sha256_names}; do
    local variable="PANTHEON_DEV_ARTIFACT_${name}"
    [[ "${!variable:-}" =~ ^[0-9a-f]{64}$ && "${!variable}" != "$(printf '%064d' 0)" ]] \
      || error "artifact restore requires ${variable}"
  done
  if [[ "${ARTIFACT_TARGET:-baseline}" == "final" && "${ARTIFACT_VERIFY:-false}" == true ]]; then
    for name in FE_MANIFEST_SHA256 FE_DIST_SHA256; do
      local variable="PANTHEON_DEV_ARTIFACT_${name}"
      if [[ -n "${!variable:-}" ]]; then
        [[ "${!variable}" =~ ^[0-9a-f]{64}$ && "${!variable}" != "$(printf '%064d' 0)" ]] \
          || error "artifact verify requires valid ${variable}"
      fi
    done
  fi
  for name in CONTROLLER_SHA CANDIDATE_BACKEND_SHA CANDIDATE_FRONTEND_SHA PREVIOUS_BACKEND_SHA PREVIOUS_FRONTEND_SHA; do
    local variable="PANTHEON_DEV_ARTIFACT_${name}"
    [[ "${!variable:-}" =~ ^[0-9a-f]{40}$ ]] \
      || error "artifact restore requires ${variable}"
  done
  if [[ -n "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" ]]; then
    [[ "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" =~ ^[0-9a-f]{40}$ ]] \
      || error "artifact restore requires valid PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"
  fi
  for name in MANIFEST_PATH DRIVER_PATH COMPOSE_FILE; do
    local variable="PANTHEON_DEV_ARTIFACT_${name}"
    [[ "${!variable:-}" == /* ]] || error "artifact restore requires absolute ${variable}"
  done
  [[ "${PANTHEON_DEV_ARTIFACT_RUN_ID:-}" =~ ^[0-9]{1,20}$ && "${PANTHEON_DEV_ARTIFACT_ATTEMPT:-}" =~ ^[0-9]{1,10}$ ]] \
    || error "artifact restore requires an exact run and attempt"
  if [[ "${ARTIFACT_RESTORE}" == true || "${ARTIFACT_TARGET:-baseline}" == "final" ]]; then
    [[ "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH:-}" == /* && \
       "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256:-}" =~ ^[0-9a-f]{64}$ && \
       "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256}" != "$(printf '%064d' 0)" ]] \
      || error "artifact restore requires the external candidate image receipt path and digest"
  fi
}

verify_dev_environment_lease_contract() {
  if [[ "${DEPLOY_ENV}" != "dev" ]]; then
    return
  fi

  local lease_state_file="${PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE:-}"
  local guarded_lease_id="${PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID:-}"
  local lease_expected_backend_sha="${PANTHEON_DEV_LEASE_EXPECTED_BACKEND_SHA:-${DEPLOY_SHA}}"

  # Sealed artifact compensation has its own narrow candidate-to-prior
  # exception. A fresh compensation lease bound directly to the prior SHA needs
  # no exception. Ordinary deploys cannot override the lease identity.
  if [[ "${lease_expected_backend_sha}" != "${DEPLOY_SHA}" ]]; then
    if [[ "${ARTIFACT_RESTORE}" == true || "${ARTIFACT_VERIFY:-false}" == true ]]; then
      validate_artifact_restore_request
      [[ "${lease_expected_backend_sha}" == "${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}" ]] \
        || error "artifact restore lease override must match the sealed candidate backend"
    else
      error "dev lease expected backend override is only permitted for sealed artifact restore or verify"
    fi
  fi

  [[ -n "${guarded_lease_id}" ]] \
    || error "dev deployment requires the pinned lease guard lease ID"
  [[ -f "${lease_state_file}" && ! -L "${lease_state_file}" ]] \
    || error "dev deployment requires a regular lease state file"

  python3 - "${lease_state_file}" "${guarded_lease_id}" "${lease_expected_backend_sha}" <<'PY'
import json
import re
import sys

state_path, guarded_lease_id, deploy_sha = sys.argv[1:]
with open(state_path, encoding="utf-8") as handle:
    state = json.load(handle)

expected = {
    "schemaVersion": 1,
    "repository": "ajoe734/execute-plans",
    "branch": "environment-coordination",
    "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
    "resource": "pantheon-dev-environment",
    "mode": "deployment",
    "leaseId": guarded_lease_id,
    "expectedBackendSha": deploy_sha,
}
for key, expected_value in expected.items():
    if state.get(key) != expected_value:
        actual = state.get(key)
        raise SystemExit(
            f"dev environment lease {key} mismatch: "
            f"expected {expected_value!r}, got {actual!r}"
        )
if not re.fullmatch(r"[0-9a-f]{40}", deploy_sha):
    raise SystemExit("dev deployment SHA must be a full lowercase commit SHA")
PY

  info "dev environment lease contract verified: ${guarded_lease_id} -> ${lease_expected_backend_sha} (deploy=${DEPLOY_SHA})"
}

validate_target_selection() {
  case "${PROJECT_ID:-}" in
    pantheon-benjamin-20260528|pantheon-lupin-dev-20260719)
      error "GCP project ${PROJECT_ID} is retired; refusing to deploy"
      ;;
  esac

  local check_vars=(
    PROJECT_ID
    REMOTE_USER
    DEV_VM
    DEV_ZONE
    DEV_REMOTE_DIR
    DEV_DEPLOY_SSH_HOST
    DEV_DEPLOY_SSH_USER
    DEV_BFF_PUBLIC_HOST
    DEV_FE_PUBLIC_HOST
    DEV_FE_STATIC_ROOT
    DEV_BFF_CORS_ORIGINS
    DEV_BFF_CANONICAL_CORS_ORIGIN
    DEV_BFF_REQUIRED_CORS_ORIGINS
    PANTHEON_DEPLOY_WORKTREE_ROOT
  )
  local var_name val
  local retired_pattern='sslip\.io|104\.155\.223\.192|35\.201\.204\.12|35\.201\.239\.38|34\.81\.75\.241|35\.236\.178\.81|pantheon-benjamin-20260528|pantheon-lupin-dev-20260719|pantheon-lupin-dev|/home/lupin|^lupin$'
  for var_name in "${check_vars[@]}"; do
    val="${!var_name:-}"
    if [[ -n "$val" && "$val" =~ ${retired_pattern} ]]; then
      error "${var_name} contains retired target identity (${val}); refusing to deploy"
    fi
  done

  case "${DEPLOY_ENV}" in
    dev)
      [[ "${COMPONENT:-}" == "refresh-only" ]] && return 0
      [[ -n "${PROJECT_ID:-}" ]] || error "dev deployment requires --project-id or PROJECT_ID to be set"
      [[ -n "${REMOTE_USER:-}" ]] || error "dev deployment requires REMOTE_USER to be set"
      local required_dev_vars=(
        DEV_VM
        DEV_ZONE
        DEV_REMOTE_DIR
        DEV_DEPLOY_SSH_HOST
        DEV_BFF_PUBLIC_HOST
        DEV_FE_PUBLIC_HOST
        DEV_FE_STATIC_ROOT
        DEV_BFF_CORS_ORIGINS
      )
      for var_name in "${required_dev_vars[@]}"; do
        if [[ -z "${!var_name:-}" ]]; then
          error "dev deployment requires ${var_name} to be set; refusing to deploy with missing target identity"
        fi
      done
      ;;
  esac
}

usage() {
  cat <<'EOF'
Usage:
  scripts/deploy_nonprod_vm.sh --environment dev --sha <commit> [options]

Options:
  --environment <name>   Required. dev.
  --component <name>     auto, root, or bff. Default: auto.
                         auto maps to root.
                         bff (dev only): rebuild operator-bff and its lifecycle
                         projector; paper fleet and all other services stay running.
  --sha <commit>         Required unless GITHUB_SHA is set. Commit to deploy.
  --project-id <id>      GCP project. Default: pantheon-dev-20260902 for dev.
  --allow-dirty          Emergency only: stash dirty managed deploy worktree
                         changes before checkout.
  --allow-example-env    Allow staging to use env/*.env.example if real env files
                         are absent. Intended for rehearsal only.
  --dry-run              Print the target plan without SSHing.
  --rollback-sha <commit>
                         Optional. Baseline BFF commit to restore if post-rollout
                         gates fail; restoration also requires sealed artifacts.
  --artifact-restore     dev:bff only. Restore retained exact images using the
                         sealed manifest; never rebuild or change owner services.
  --artifact-verify      dev:bff only. Verify the unchanged retained baseline.
  --artifact-readback-out <path>
                         New runner-private validated artifact readback file.
  --deadline-seconds <seconds>
                         Deploy command deadline in seconds. Default: 7200.
  --deploy-timeout-seconds <seconds>
                         Alias for --deadline-seconds.
  --refresh-only         dev only: run bounded Taiwan market refresh without redeploying.
  --force                With --refresh-only: force refresh even outside session or if fresh.
  --output <path>        With --refresh-only: write JSON execution outcome to path.
  --preflight-only       With --refresh-only: run only the Taiwan closed-session preflight (no
                         refresh, no stack change) and write its JSON outcome to --output.
  --help                 Show this message.

Environment overrides:
  REMOTE_USER
  DEV_ROLLBACK_BACKEND_SHA PANTHEON_DEV_ROLLBACK_BACKEND_SHA
  PANTHEON_DEV_ARTIFACT_MANIFEST_PATH PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256
  PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH
  PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256
  PANTHEON_DEV_ARTIFACT_RUNNER_EVIDENCE_DIR
  PANTHEON_DEV_ARTIFACT_DRIVER_PATH PANTHEON_DEV_ARTIFACT_DRIVER_SHA256
  PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256 PANTHEON_DEV_ARTIFACT_COMPOSE_FILE
  PANTHEON_DEV_ARTIFACT_CANDIDATE_ID PANTHEON_DEV_ARTIFACT_RUN_ID
  PANTHEON_DEV_ARTIFACT_ATTEMPT PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA
  PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA
  PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA
  PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA
  PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD (created by the VM transport watchdog)
  DEV_DEPLOY_DEADLINE_SECONDS DEV_DEPLOY_TIMEOUT_SECONDS
  PANTHEON_DEPLOY_WORKTREE_ROOT
  GITHUB_TOKEN
  DEV_VM DEV_ZONE DEV_REMOTE_DIR
  DEV_DEPLOY_SSH_HOST DEV_DEPLOY_SSH_USER DEV_DEPLOY_SSH_PORT
  DEV_DEPLOY_SSH_KEY_FILE DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE
  DEV_BFF_PUBLIC_HOST DEV_FE_PUBLIC_HOST DEV_FE_STATIC_ROOT
  DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS
  DEV_BFF_CANONICAL_CORS_ORIGIN DEV_BFF_CORS_ORIGINS
  DEV_BFF_REQUIRED_CORS_ORIGINS DEV_BFF_AUTH_STUB DEV_BFF_AUTH_MODE
  DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED
  PANTHEON_DEV_PAPER_EXPRESSION_LAYER DEV_PAPER_EXPRESSION_LAYER
  DEV_BFF_JWT_SECRET DEV_BFF_JWT_ISSUER DEV_BFF_JWT_AUDIENCE
  PANTHEON_COLLECTOR_HOST PANTHEON_COLLECTOR_BUNDLE_TOKEN FINMIND_API_TOKEN
  DEV_PAPER_PRINCIPALS_AUTHORIZED
  DEV_BFF_JWKS_URI DEV_BFF_OIDC_DISCOVERY_URL
  DEV_BFF_OIDC_ISSUER DEV_BFF_OIDC_AUDIENCE
  DEV_BFF_OIDC_CLIENT_ID DEV_BFF_OIDC_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET
  DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET
  DEV_BFF_MFA_REQUIRED DEV_BFF_MFA_CLAIMS DEV_BFF_MFA_VALUES
  DEV_BFF_REQUIRE_EMAIL_VERIFIED
  DEV_BFF_ROLE_CLAIMS DEV_BFF_ROLE_MAP DEV_BFF_ROLE_MAP_MODE DEV_BFF_DEFAULT_ROLE
  DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED
  DEV_AGORA_PAPER_EXECUTION_SERVICE_TOKEN
  DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN
  DEV_OPENCLAW_ANTHROPIC_API_KEY DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID
  DEV_OPENCLAW_ANTHROPIC_API_KEY_2 DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2
  DEV_OPENCLAW_OPENAI_API_KEY DEV_OPENCLAW_OPENAI_API_KEY_2
  DEV_BFF_TENANT_ID DEV_BFF_ALLOWED_TENANTS
  DEV_ASSISTANT_KERNEL_ENABLED DEV_ASSISTANT_CONTROL_MODE_STORE_PATH
  DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH
  DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS
  DEV_BFF_STUB_CAPABILITIES
  DEV_MANAGEMENT_AI_STORE_BACKEND DEV_MANAGEMENT_AI_STORE_SCHEMA
  DEV_MANAGEMENT_AI_DB_USER DEV_MANAGEMENT_AI_DB_PASSWORD DEV_MANAGEMENT_AI_DB_NAME
  DEV_MANAGEMENT_AI_DATABASE_URL
  DEV_RECONCILIATION_DRIFT_STORE_BACKEND DEV_RECONCILIATION_DRIFT_STORE_DSN
  DEV_AGORA_PRIVATE_CONTENT_DEV_KEK
  DEV_MANAGEMENT_AI_ATTACH_BUCKET DEV_MANAGEMENT_AI_ATTACH_LOCATION
  DEV_APP_DB_USER PANTHEON_APP_DB_USER
EOF
}

info() {
  echo "[nonprod-deploy] $*"
}

error() {
  echo "[nonprod-deploy] ERROR: $*" >&2
  exit 1
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || error "$1 is required"
}

is_placeholder_credential() {
  local normalized="${1,,}"
  case "$normalized" in
    replace-me*|changeme*|change-me*|example*|dummy*|placeholder*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

shell_quote() {
  printf "%q" "$1"
}

append_csv_unique() {
  local merged="$1"
  local extras="$2"
  local item

  IFS=',' read -r -a extra_items <<< "$extras"
  for item in "${extra_items[@]}"; do
    item="${item//[[:space:]]/}"
    [[ -z "$item" ]] && continue
    if [[ ",${merged}," != *",${item},"* ]]; then
      if [[ -n "$merged" ]]; then
        merged+=",${item}"
      else
        merged="$item"
      fi
    fi
  done

  printf "%s" "$merged"
}

configure_management_ai_dev_env() {
  if [[ "$DEPLOY_ENV" != "dev" ]]; then
    return
  fi

  if [[ -z "$DEV_MANAGEMENT_AI_DATABASE_URL" ]]; then
    DEV_MANAGEMENT_AI_DATABASE_URL="postgresql://${DEV_MANAGEMENT_AI_DB_USER}:${DEV_MANAGEMENT_AI_DB_PASSWORD}@postgres:5432/${DEV_MANAGEMENT_AI_DB_NAME}"
  fi

  MANAGEMENT_AI_STORE_BACKEND="${MANAGEMENT_AI_STORE_BACKEND:-$DEV_MANAGEMENT_AI_STORE_BACKEND}"
  MANAGEMENT_AI_STORE_SCHEMA="${MANAGEMENT_AI_STORE_SCHEMA-${DEV_MANAGEMENT_AI_STORE_SCHEMA}}"
  MANAGEMENT_AI_DATABASE_URL="${MANAGEMENT_AI_DATABASE_URL:-$DEV_MANAGEMENT_AI_DATABASE_URL}"
  RECONCILIATION_DRIFT_STORE_BACKEND="${RECONCILIATION_DRIFT_STORE_BACKEND:-$DEV_RECONCILIATION_DRIFT_STORE_BACKEND}"
  RECONCILIATION_DRIFT_STORE_DSN="${RECONCILIATION_DRIFT_STORE_DSN:-$DEV_RECONCILIATION_DRIFT_STORE_DSN}"
  # Dev compose has a durable local attachment store; use GCS only when configured.
  PANTHEON_MGMT_AI_ATTACH_BUCKET="${PANTHEON_MGMT_AI_ATTACH_BUCKET:-$DEV_MANAGEMENT_AI_ATTACH_BUCKET}"

  if [[ "${MANAGEMENT_AI_STORE_BACKEND:-}" == "postgres" && "${PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE:-false}" == "true" ]]; then
    if [[ -z "$MANAGEMENT_AI_STORE_SCHEMA" || ! "$MANAGEMENT_AI_STORE_SCHEMA" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
      error "MANAGEMENT_AI_STORE_SCHEMA is empty or invalid SQL identifier: '$MANAGEMENT_AI_STORE_SCHEMA'"
    fi
    if [[ "${MANAGEMENT_AI_STORE_SCHEMA,,}" == "public" ]]; then
      error "MANAGEMENT_AI_STORE_SCHEMA cannot be 'public'; refusing to target canonical telemetry schema"
    fi
  fi
}

configure_management_ai_dev_kernel_env() {
  : "${DEV_AGORA_PAPER_EXECUTION_SERVICE_TOKEN:=}" "${DEV_OPENCLAW_ANTHROPIC_API_KEY_2:=}" "${DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:=}"
  if [[ "$DEPLOY_ENV" != "dev" ]]; then
    return
  fi

  PANTHEON_ASSISTANT_KERNEL_ENABLED="${PANTHEON_ASSISTANT_KERNEL_ENABLED:-$DEV_ASSISTANT_KERNEL_ENABLED}"
  PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH="${PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH:-$DEV_ASSISTANT_CONTROL_MODE_STORE_PATH}"
  PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH="${PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH:-$DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH}"
  PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS="${PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS:-$DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS}"
  PANTHEON_BFF_STUB_CAPABILITIES="${PANTHEON_BFF_STUB_CAPABILITIES:-$DEV_BFF_STUB_CAPABILITIES}"
  PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN:-$DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN}"
  AGORA_PAPER_EXECUTION_SERVICE_TOKEN="${AGORA_PAPER_EXECUTION_SERVICE_TOKEN:-$DEV_AGORA_PAPER_EXECUTION_SERVICE_TOKEN}"
  PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED:-$DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED}"
  PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN="${PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN:-$DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN}"
  PANTHEON_OPENCLAW_ANTHROPIC_API_KEY="${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY:-$DEV_OPENCLAW_ANTHROPIC_API_KEY}"
  PANTHEON_OPENCLAW_OPENAI_API_KEY="${PANTHEON_OPENCLAW_OPENAI_API_KEY:-$DEV_OPENCLAW_OPENAI_API_KEY}"
  PANTHEON_OPENCLAW_OPENAI_API_KEY_2="${PANTHEON_OPENCLAW_OPENAI_API_KEY_2:-$DEV_OPENCLAW_OPENAI_API_KEY_2}"
  PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID="${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-$DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID}"
  PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2="${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2:-$DEV_OPENCLAW_ANTHROPIC_API_KEY_2}"
  PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2="${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:-$DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --environment)
      DEPLOY_ENV="${2:-}"
      shift 2
      ;;
    --component)
      COMPONENT="${2:-}"
      shift 2
      ;;
    --sha)
      DEPLOY_SHA="${2:-}"
      shift 2
      ;;
    --project-id)
      PROJECT_ID="${2:-}"
      shift 2
      ;;
    --allow-dirty)
      ALLOW_DIRTY=true
      shift
      ;;
    --allow-example-env)
      ALLOW_EXAMPLE_ENV=true
      shift
      ;;
    --deadline-seconds|--deploy-timeout-seconds)
      DEV_DEPLOY_DEADLINE_SECONDS="${2:-}"
      shift 2
      ;;
    --rollback-sha)
      DEV_ROLLBACK_BACKEND_SHA="${2:-}"
      shift 2
      ;;
    --artifact-restore)
      ARTIFACT_RESTORE=true
      shift
      ;;
    --artifact-restore-final)
      ARTIFACT_RESTORE=true; ARTIFACT_TARGET=final; shift ;;
    --artifact-target)
      ARTIFACT_TARGET="${2:-}"
      shift 2
      ;;
    --artifact-verify)
      ARTIFACT_VERIFY=true
      shift
      ;;
    --artifact-readback-out)
      ARTIFACT_READBACK_OUT="${2:-}"
      [[ "${ARTIFACT_READBACK_OUT}" == /* ]] || error "artifact readback output must be absolute"
      shift 2
      ;;
    --refresh-only) REFRESH_ONLY=true; shift ;;
    --non-blocking) NON_BLOCKING_REFRESH=true; shift ;;
    --force) FORCE_REFRESH=true; shift ;;
    --preflight-only) PREFLIGHT_ONLY=true; shift ;;
    --steady-check) STEADY_CHECK=true; shift ;;
    --broker-backfill) export BROKER_BACKFILL=true; shift ;;
    --broker-backfill-verify) export BROKER_BACKFILL=true; export BROKER_BACKFILL_VERIFY_ONLY=true; shift ;;
    --backfill-start) export BROKER_BACKFILL_START_DATE="${2:-}"; shift 2 ;;
    --backfill-end) export BROKER_BACKFILL_END_DATE="${2:-}"; shift 2 ;;
    --backfill-max-requests) export BROKER_BACKFILL_MAX_REQUESTS="${2:-}"; shift 2 ;;
    --backfill-max-wall-seconds) export BROKER_BACKFILL_MAX_WALL_SECONDS="${2:-}"; shift 2 ;;
    --backfill-min-interval-seconds) export BROKER_BACKFILL_MIN_INTERVAL_SECONDS="${2:-}"; shift 2 ;;
    --backfill-max-total-bytes) export BROKER_BACKFILL_MAX_TOTAL_BYTES="${2:-}"; shift 2 ;;
    --backfill-max-total-rows) export BROKER_BACKFILL_MAX_TOTAL_ROWS="${2:-}"; shift 2 ;;
    # One bounded runtime per run: every profile call of the run passes the same union of hosts.
    --bounded-runtime-run) export PANTHEON_BOUNDED_RUNTIME_RUN=true; shift ;;
    --run-hosts) export PANTHEON_BOUNDED_RUNTIME_HOSTS="${2:-}"; shift 2 ;;
    --run-finmind) export PANTHEON_BOUNDED_RUNTIME_FINMIND=true; shift ;;
    --run-max-records) export PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS="${2:-}"; shift 2 ;;
    --output) REFRESH_OUTPUT_PATH="${2:-}"; shift 2 ;;
    --connector-id) export SOURCE_INGEST_BOUNDED_CONNECTOR_ID="${2:-}"; SOURCE_REFRESH_CONNECTOR_ID="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}"; shift 2 ;;
    --allowed-hosts) export PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${2:-}"; SOURCE_REFRESH_ALLOWED_HOSTS="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS}"; shift 2 ;;
    --dataset) export SOURCE_INGEST_BOUNDED_DATASET="${2:-}"; SOURCE_REFRESH_DATASET="${SOURCE_INGEST_BOUNDED_DATASET}"; shift 2 ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      error "unknown option: $1"
      ;;
  esac
done

if [[ "${REFRESH_ONLY:-false}" != "true" ]]; then
  [[ "$DEV_DEPLOY_DEADLINE_SECONDS" =~ ^[0-9]+$ && "$DEV_DEPLOY_DEADLINE_SECONDS" -ge 1 ]] \
    || error "DEV_DEPLOY_DEADLINE_SECONDS must be a positive integer"

  [[ -n "$DEPLOY_ENV" ]] || error "--environment is required"
  [[ -n "$DEPLOY_SHA" ]] || error "--sha is required unless GITHUB_SHA is set"

case "$DEPLOY_ENV" in
  dev)
    [[ "$COMPONENT" == "auto" ]] && COMPONENT="root"
    case "$COMPONENT" in
      root|bff|refresh-only) ;;
      *) error "dev supports only --component root or --component bff" ;;
    esac
    # Documented dev defaults apply only when unset. If explicitly empty,
    # keep empty so validate_target_selection fails closed.
    if [[ -z "${PROJECT_ID+x}" ]]; then PROJECT_ID="pantheon-dev-20260902"; fi
    if [[ -z "${REMOTE_USER+x}" ]]; then REMOTE_USER="chloe_ong_dev_cctech_support_com"; fi
    if [[ -z "${DEV_VM+x}" ]]; then DEV_VM="pantheon-dev-deploy"; fi
    if [[ -z "${DEV_ZONE+x}" ]]; then DEV_ZONE="asia-east1-b"; fi
    if [[ -z "${DEV_REMOTE_DIR+x}" ]]; then DEV_REMOTE_DIR="/home/chloe_ong_dev_cctech_support_com/pantheon"; fi
    if [[ -z "${DEV_DEPLOY_SSH_HOST+x}" ]]; then DEV_DEPLOY_SSH_HOST="35.194.154.62"; fi
    if [[ -z "${DEV_BFF_CANONICAL_CORS_ORIGIN+x}" ]]; then DEV_BFF_CANONICAL_CORS_ORIGIN="https://app.dev.mvl-cap.tw"; fi
    if [[ -z "${DEV_BFF_REQUIRED_CORS_ORIGINS+x}" ]]; then DEV_BFF_REQUIRED_CORS_ORIGINS="https://preview--pantheon-dev.lovable.app,https://b75d3452-f667-4cf4-893a-1061de45b347.lovableproject.com,https://id-preview--b75d3452-f667-4cf4-893a-1061de45b347.lovable.app,https://140c41d5-9cd8-4d6b-ba02-66d5941d0dbe.lovableproject.com"; fi
    if [[ -z "${DEV_BFF_CORS_ORIGINS+x}" ]]; then
      DEV_BFF_CORS_ORIGINS="${DEV_BFF_CANONICAL_CORS_ORIGIN}"
      DEV_BFF_CORS_ORIGINS="$(append_csv_unique "$DEV_BFF_CORS_ORIGINS" "$DEV_BFF_REQUIRED_CORS_ORIGINS")"
    elif [[ -n "$DEV_BFF_CORS_ORIGINS" ]]; then
      DEV_BFF_CORS_ORIGINS="$(append_csv_unique "$DEV_BFF_CORS_ORIGINS" "${DEV_BFF_CANONICAL_CORS_ORIGIN:-}")"
      DEV_BFF_CORS_ORIGINS="$(append_csv_unique "$DEV_BFF_CORS_ORIGINS" "${DEV_BFF_REQUIRED_CORS_ORIGINS:-}")"
    fi
    if [[ -z "${DEV_BFF_PUBLIC_HOST+x}" ]]; then DEV_BFF_PUBLIC_HOST="api.dev.mvl-cap.tw"; fi
    if [[ -z "${DEV_FE_PUBLIC_HOST+x}" ]]; then DEV_FE_PUBLIC_HOST="app.dev.mvl-cap.tw"; fi
    if [[ -z "${DEV_FE_STATIC_ROOT+x}" ]]; then DEV_FE_STATIC_ROOT="/var/www/pantheon-dev-fe"; fi
    ;;
  *)
    error "--environment must be dev"
    ;;
esac

validate_target_selection
validate_artifact_restore_request
if [[ -n "${ARTIFACT_READBACK_OUT}" ]]; then
  [[ "${ARTIFACT_RESTORE}" == true || "${ARTIFACT_VERIFY}" == true ]] \
    || error "artifact readback output requires restore or verify mode"
fi

case "$DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED" in
  true|false) ;;
  *) error "DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED must be true or false" ;;
esac
if [[ "$DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED" == "true" && (
  "$DEPLOY_ENV" != "dev" ||
  "$COMPONENT" != "root" ||
  "$DEV_BFF_AUTH_MODE" != "strict" ||
  "$DEV_BFF_AUTH_STUB" == "true" ||
  "$ALLOW_DIRTY" == "true"
) ]]; then
  error "PPL-ALLOC-009 dev proof requires a clean dev/root deploy with strict non-stub auth"
fi

case "$PANTHEON_DEV_PAPER_EXPRESSION_LAYER" in
  on|off) ;;
  *) error "PANTHEON_DEV_PAPER_EXPRESSION_LAYER must be on or off (got: ${PANTHEON_DEV_PAPER_EXPRESSION_LAYER})" ;;
esac

case "$DEV_L2_EXTRACTION_ENABLED" in
  true|false) ;;
  *) error "DEV_L2_EXTRACTION_ENABLED must be true or false" ;;
esac
[[ "$DEV_L2_EXTRACTION_DAILY_CALL_CAP" =~ ^[1-9][0-9]*$ ]] \
  || error "DEV_L2_EXTRACTION_DAILY_CALL_CAP must be a positive integer"
case "$DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED" in
  true|false) ;;
  *) error "DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED must be true or false" ;;
esac

configure_management_ai_dev_env
configure_management_ai_dev_kernel_env

if [[ "$DRY_RUN" == "true" ]]; then
  info "dry run"
  info "project=${PROJECT_ID}"
  info "environment=${DEPLOY_ENV}"
  info "component=${COMPONENT}"
  info "artifact_restore=${ARTIFACT_RESTORE}"
  info "sha=${DEPLOY_SHA}"
  info "allow_dirty=${ALLOW_DIRTY}"
  info "allow_example_env=${ALLOW_EXAMPLE_ENV}"
  info "dev_deploy_deadline_seconds=${DEV_DEPLOY_DEADLINE_SECONDS}"
  info "dev_bff_cors_origins=${DEV_BFF_CORS_ORIGINS:-}"
  info "dev_bff_public_host=${DEV_BFF_PUBLIC_HOST:-}"
  info "dev_fe_public_host=${DEV_FE_PUBLIC_HOST:-}"
  info "dev_fe_static_root=${DEV_FE_STATIC_ROOT:-}"
  info "dev_bff_auth_stub=${DEV_BFF_AUTH_STUB}"
  info "dev_bff_auth_mode=${DEV_BFF_AUTH_MODE}"
  info "dev_ppl_alloc_009_dev_proof_enabled=${DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}"
  info "dev_paper_expression_layer=${PANTHEON_DEV_PAPER_EXPRESSION_LAYER}"
  info "dev_bff_mfa_required=${DEV_BFF_MFA_REQUIRED}"
  info "dev_bff_jwt_secret_configured=$([[ -n "$DEV_BFF_JWT_SECRET" ]] && echo true || echo false)"
  info "dev_bff_jwt_issuer_configured=$([[ -n "$DEV_BFF_JWT_ISSUER" ]] && echo true || echo false)"
  info "dev_bff_jwt_audience_configured=$([[ -n "$DEV_BFF_JWT_AUDIENCE" ]] && echo true || echo false)"
  info "dev_bff_jwks_configured=$([[ -n "$DEV_BFF_JWKS_URI" || -n "$DEV_BFF_OIDC_DISCOVERY_URL" ]] && echo true || echo false)"
  info "dev_bff_external_oidc_contract_configured=$([[ -n "$DEV_BFF_OIDC_ISSUER" && -n "$DEV_BFF_OIDC_AUDIENCE" ]] && echo true || echo false)"
  info "dev_bff_oidc_client_configured=$([[ -n "$DEV_BFF_OIDC_CLIENT_ID" && -n "$DEV_BFF_OIDC_CLIENT_SECRET" ]] && echo true || echo false)"
  for identity in VIEWER APPROVER RISK_OWNER OPERATOR_A OPERATOR_B; do
    id_var="DEV_BFF_DEV_LOGIN_${identity}_CLIENT_ID"
    secret_var="DEV_BFF_DEV_LOGIN_${identity}_CLIENT_SECRET"
    info "dev_bff_dev_login_${identity,,}_configured=$([[ -n "${!id_var}" && -n "${!secret_var}" ]] && echo true || echo false)"
  done
  info "dev_bff_dev_login_test_admin_configured=$([[ -n "${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID:-}" && -n "${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET:-}" ]] && echo true || echo false)"
  info "dev_bff_role_claims_configured=$([[ -n "$DEV_BFF_ROLE_CLAIMS" ]] && echo true || echo false)"
  info "dev_bff_role_map_configured=$([[ -n "$DEV_BFF_ROLE_MAP" ]] && echo true || echo false)"
  info "dev_bff_role_map_mode=${DEV_BFF_ROLE_MAP_MODE}"
  info "dev_bff_default_role=${DEV_BFF_DEFAULT_ROLE}"
  info "dev_openclaw_adapter_service_auth_required=${PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED:-}"
  info "dev_openclaw_adapter_service_token_configured=$([[ -n "${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN:-}" ]] && echo true || echo false)"
  info "dev_agora_paper_execution_service_token_configured=$([[ -n "${AGORA_PAPER_EXECUTION_SERVICE_TOKEN:-}" ]] && echo true || echo false)"
  info "dev_openclaw_claude_code_oauth_token_configured=$([[ -n "${PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN:-}" ]] && echo true || echo false)"
  info "dev_openclaw_anthropic_api_key_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY:-}" ]] && echo true || echo false)"
  info "dev_openclaw_openai_api_key_configured=$([[ -n "${PANTHEON_OPENCLAW_OPENAI_API_KEY:-}" ]] && echo true || echo false)"
  info "dev_openclaw_openai_api_key_2_configured=$([[ -n "${PANTHEON_OPENCLAW_OPENAI_API_KEY_2:-}" ]] && echo true || echo false)"
  info "dev_openclaw_anthropic_workspace_id_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}" ]] && echo true || echo false)"
  info "dev_openclaw_anthropic_api_key_2_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2:-}" ]] && echo true || echo false)"
  info "dev_openclaw_anthropic_workspace_id_2_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:-}" ]] && echo true || echo false)"
  info "dev_assistant_kernel_enabled=${PANTHEON_ASSISTANT_KERNEL_ENABLED:-}"
  info "dev_assistant_control_mode_store_path=${PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH:-}"
  info "dev_assistant_control_passphrase_hash_configured=$([[ -n "${PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH:-}" ]] && echo true || echo false)"
  info "dev_assistant_control_idle_ttl_seconds=${PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS:-}"
  info "dev_bff_stub_capabilities_configured=$([[ -n "${PANTHEON_BFF_STUB_CAPABILITIES:-}" ]] && echo true || echo false)"
  info "dev_docker_prune=${PANTHEON_DEV_DOCKER_PRUNE}"
  info "dev_docker_builder_keep_storage=${PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE}"
  info "dev_docker_dangling_image_prune=${PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE}"
  info "dev_deploy_min_free_disk_gb=${PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB}"
  info "dev_compose_profiles=${DEV_COMPOSE_PROFILES:-<default-safe>}"
  info "source_refresh_egress_mode=${SOURCE_REFRESH_EGRESS_MODE}"
  info "source_refresh_allowed_hosts_configured=$([[ -n "${SOURCE_REFRESH_ALLOWED_HOSTS}" ]] && echo true || echo false)"
  info "source_refresh_controller_mode=${SOURCE_REFRESH_CONTROLLER_MODE}"
  info "source_refresh_truth_level=${SOURCE_REFRESH_TRUTH_LEVEL}"
  info "source_refresh_max_ticks=${SOURCE_REFRESH_MAX_TICKS}"
  info "source_refresh_restart_policy=${SOURCE_REFRESH_RESTART_POLICY}"
  info "source_refresh_max_concurrency=${SOURCE_REFRESH_MAX_CONCURRENCY}"
  info "source_refresh_max_records=${SOURCE_REFRESH_MAX_RECORDS}"
  info "management_ai_store_backend=${MANAGEMENT_AI_STORE_BACKEND:-}"
  info "management_ai_store_schema=${MANAGEMENT_AI_STORE_SCHEMA:-}"
  info "management_ai_database_user=${DEV_MANAGEMENT_AI_DB_USER}"
  info "management_ai_database_url_configured=$([[ -n "${MANAGEMENT_AI_DATABASE_URL:-}" ]] && echo true || echo false)"
  info "management_ai_attach_bucket=${PANTHEON_MGMT_AI_ATTACH_BUCKET:-}"
  info "management_ai_attach_location=${DEV_MANAGEMENT_AI_ATTACH_LOCATION}"
  info "reconciliation_drift_store_backend=${RECONCILIATION_DRIFT_STORE_BACKEND:-}"
  info "reconciliation_drift_store_dsn_configured=$([[ -n "${RECONCILIATION_DRIFT_STORE_DSN:-}" ]] && echo true || echo false)"
  exit 0
fi

# The shared dev lease is verified before any other dev gate so a stale or
# mismatched lease is rejected first, before any dev bucket, SSH, checkout,
# compose, or smoke mutation.  Staging-live is an independent environment and must not
# depend on the shared dev lease.
verify_dev_environment_lease_contract

if [[ "${ARTIFACT_VERIFY:-false}" != "true" ]]; then
  if [[ "$DEPLOY_ENV" == "dev" && "$DEV_BFF_AUTH_MODE" == "strict" && "$DEV_BFF_AUTH_STUB" != "true" ]]; then
    if [[ -z "$DEV_BFF_JWT_SECRET" || -z "$DEV_BFF_OIDC_CLIENT_ID" || -z "$DEV_BFF_OIDC_CLIENT_SECRET" ]]; then
      error "strict auth cutover requested (DEV_BFF_AUTH_MODE=strict, DEV_BFF_AUTH_STUB=${DEV_BFF_AUTH_STUB}) but no governed verifier/dev-login credentials are configured (DEV_BFF_JWT_SECRET, DEV_BFF_OIDC_CLIENT_ID, DEV_BFF_OIDC_CLIENT_SECRET); refusing to deploy a BFF where every protected route would be unusable"
    fi
    for identity in VIEWER APPROVER RISK_OWNER OPERATOR_A OPERATOR_B; do
      id_var="DEV_BFF_DEV_LOGIN_${identity}_CLIENT_ID"
      secret_var="DEV_BFF_DEV_LOGIN_${identity}_CLIENT_SECRET"
      if [[ -z "${!id_var}" || -z "${!secret_var}" ]]; then
        error "strict auth cutover requires dedicated ${identity,,} dev-login credentials (${id_var}, ${secret_var}); refusing to deploy without distinct governed proof actors"
      fi
    done
  fi

  if [[ "$DEPLOY_ENV" == "dev" ]]; then
    case "${DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED,,}" in
      1|true|yes|on)
        if [[ -z "${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN:-}" ]] \
          || is_placeholder_credential "${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN:-}"; then
          error "strict OpenClaw adapter service auth requires a human-provisioned DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN; refusing to deploy with an empty or fabricated service credential"
        fi
        ;;
      0|false|no|off)
        ;;
      *)
        error "DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED must be true or false"
        ;;
    esac
  fi
fi

if [[ "$DEPLOY_ENV" == "dev" ]]; then
  require_cmd ssh
  [[ -x "$SCRIPT_DIR/dev_vm_ssh.sh" ]] \
    || error "dev direct-SSH transport is missing or not executable: $SCRIPT_DIR/dev_vm_ssh.sh"
else
  require_cmd gcloud
fi

prepare_dev_candidate_receipt_context() {
  # This runs inside the existing lease guard. It records that guard's actual
  # UUID and the externally sealed baseline digest, not an observed replacement.
  python3 - "${PANTHEON_DEV_ARTIFACT_RUNNER_EVIDENCE_DIR:-}" <<'CONTEXT_PY'
import json
import os
from pathlib import Path
import re
import stat
import uuid

directory = Path(__import__("sys").argv[1])
if not directory.is_absolute() or directory.resolve() != directory:
    raise SystemExit("candidate evidence directory must be canonical and absolute")
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
info = directory.lstat()
if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
    raise SystemExit("candidate evidence directory must be owner-private 0700")
identity = {}
for field in ("candidate_id", "run_id", "attempt", "controller_sha", "candidate_backend_sha",
              "candidate_frontend_sha", "previous_backend_sha", "previous_frontend_sha"):
    value = os.environ.get("PANTHEON_DEV_ARTIFACT_" + field.upper(), "")
    pattern = r"[0-9a-f]{64}" if field == "candidate_id" else r"[0-9a-f]{40}"
    if field == "run_id": pattern = r"[1-9][0-9]{0,19}"
    if field == "attempt": pattern = r"[1-9][0-9]{0,9}"
    if not re.fullmatch(pattern, value) or not value.strip("0"):
        raise SystemExit("candidate context identity is missing or invalid")
    identity[field] = value
digest = os.environ.get("PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256", "")
lease = os.environ.get("PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID", "")
if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest == "0" * 64 or str(uuid.UUID(lease)) != lease:
    raise SystemExit("candidate context external seal or guard differs")
context = {"schema_version": "pantheon.dev-candidate-receipt-context.v1", "identity": identity,
           "baseline_manifest_sha256": digest, "guard_lease_id": lease}
output = directory / "candidate-receipt.json"
if output.exists() or output.is_symlink():
    raise SystemExit("candidate receipt output already exists")
raw = (json.dumps(context, sort_keys=True, separators=(",", ":")) + "\n").encode()
fd = os.open(directory / "context.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as stream:
    stream.write(raw); stream.flush(); os.fsync(stream.fileno())
fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
try: os.fsync(fd)
finally: os.close(fd)
CONTEXT_PY
}
fi

if [[ "${REFRESH_ONLY:-false}" == "true" && -n "${DEV_DEPLOY_SSH_HOST:-}" ]]; then
  DEPLOY_ENV="dev"
  COMPONENT="refresh-only"
  PROJECT_ID="${PROJECT_ID:-pantheon-dev-20260902}"
  REMOTE_USER="${REMOTE_USER:-${DEV_DEPLOY_SSH_USER:-chloe_ong_dev_cctech_support_com}}"
  DEV_VM="${DEV_VM:-pantheon-dev-deploy}"
  DEV_ZONE="${DEV_ZONE:-asia-east1-b}"
fi

# A copied-back refresh outcome must carry the call id this call generated. An outcome
# that does not (another call, a left-over process, a stale file) is replaced by a failed
# record naming the mismatch. A missing or empty file is left to the existing handling.
verify_refresh_outcome_belongs_to_call() {
  local path="$1" call_id="$2"
  [[ -s "${path}" ]] || return 0
  python3 - "${path}" "${call_id}" <<'CALL_ID_PY' || true
import json, pathlib, sys
path, expected = pathlib.Path(sys.argv[1]), sys.argv[2]
try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    data = None
actual = data.get("call_id") if isinstance(data, dict) else None
if actual == expected:
    raise SystemExit(0)
payload = {
    "call_id_expected": expected,
    "call_id_found": actual if isinstance(actual, str) else "",
    "log": "",
    "reason": "outcome_call_mismatch: outcome file did not carry this call's id (expected %s, found %s)" % (expected, actual if isinstance(actual, str) and actual else "none"),
    "status": "failed",
}
if isinstance(data, dict):
    for key in ("connector_id", "dataset"):
        if isinstance(data.get(key), str):
            payload[key] = data[key]
path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
CALL_ID_PY
  return 0
}

ssh_bash() {
  local vm="$1"
  local zone="$2"
  local remote_dir="$3"
  local remote_component="$4"
  local command_prefix="" deadline_seconds="${DEV_DEPLOY_DEADLINE_SECONDS:-7200}" remote_command=() remote_output="" refresh_call_id=""
  if [[ "${remote_component}" == "refresh-only" ]]; then
    # Every call owns a unique remote outcome path. Steps of one run (and a refresh process
    # left running after its step timed out) can therefore never write the file another call
    # copies back. The run-id prefix lets the steady check of the same run clean leftovers.
    refresh_call_id="${GITHUB_RUN_ID:-$$}-$(date -u +%s)-$$-${RANDOM}${RANDOM}"
    [[ -z "${REFRESH_OUTPUT_PATH:-}" ]] || remote_output="/tmp/pantheon-refresh-outcome-${refresh_call_id}.json"
    command_prefix="PANTHEON_DEPLOY_ENV=$(shell_quote "$DEPLOY_ENV")"
    command_prefix+=" PANTHEON_DEPLOY_COMPONENT=refresh-only"
    command_prefix+=" PANTHEON_REMOTE_DIR=$(shell_quote "${PANTHEON_DEPLOY_WORKTREE_ROOT:+${PANTHEON_DEPLOY_WORKTREE_ROOT%/}/dev-root}")"
    command_prefix+=" PANTHEON_DEPLOY_WORKTREE_ROOT=$(shell_quote "${PANTHEON_DEPLOY_WORKTREE_ROOT:-}")"
    command_prefix+=" FORCE_REFRESH=$(shell_quote "${FORCE_REFRESH:-false}")"
    command_prefix+=" NON_BLOCKING_REFRESH=$(shell_quote "${NON_BLOCKING_REFRESH:-false}")"
    command_prefix+=" PREFLIGHT_ONLY=$(shell_quote "${PREFLIGHT_ONLY:-false}")"
    command_prefix+=" STEADY_CHECK=$(shell_quote "${STEADY_CHECK:-false}")"
    command_prefix+=" REFRESH_OUTPUT_PATH=$(shell_quote "${remote_output}")"
    command_prefix+=" PANTHEON_REFRESH_CALL_ID=$(shell_quote "${refresh_call_id}")"
    command_prefix+=" PANTHEON_REFRESH_RUN_ID=$(shell_quote "${GITHUB_RUN_ID:-}")"
    command_prefix+=" SOURCE_INGEST_BOUNDED_CONNECTOR_ID=$(shell_quote "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}")"
    command_prefix+=" PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=$(shell_quote "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}")"
    command_prefix+=" SOURCE_INGEST_BOUNDED_DATASET=$(shell_quote "${SOURCE_INGEST_BOUNDED_DATASET:-}")"
    command_prefix+=" SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS=$(shell_quote "${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-}")"
    command_prefix+=" SOURCE_INGEST_MAX_RECORDS=$(shell_quote "${SOURCE_INGEST_MAX_RECORDS:-}")"
    command_prefix+=" PANTHEON_COLLECTOR_HOST=$(shell_quote "${PANTHEON_COLLECTOR_HOST:-}")"
    command_prefix+=" PANTHEON_COLLECTOR_BUNDLE_TOKEN=$(shell_quote "${PANTHEON_COLLECTOR_BUNDLE_TOKEN:-}")"
    command_prefix+=" FINMIND_API_TOKEN=$(shell_quote "${FINMIND_API_TOKEN:-}")"
    command_prefix+=" PANTHEON_BOUNDED_RUNTIME_RUN=$(shell_quote "${PANTHEON_BOUNDED_RUNTIME_RUN:-false}")"
    command_prefix+=" PANTHEON_BOUNDED_RUNTIME_HOSTS=$(shell_quote "${PANTHEON_BOUNDED_RUNTIME_HOSTS:-}")"
    command_prefix+=" PANTHEON_BOUNDED_RUNTIME_FINMIND=$(shell_quote "${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}")"
    command_prefix+=" PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS=$(shell_quote "${PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS:-}")"
    command_prefix+=" BROKER_WHOLE_MARKET_MAX_WALL_SECONDS=$(shell_quote "${BROKER_WHOLE_MARKET_MAX_WALL_SECONDS:-480}")"
    command_prefix+=" SOURCE_INGEST_BOUNDED_READY_SECONDS=$(shell_quote "${SOURCE_INGEST_BOUNDED_READY_SECONDS:-600}")"
    command_prefix+=" PANTHEON_REFRESH_PROFILE_BUDGET_SECONDS=$(shell_quote "${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-900}")"
    command_prefix+=" FINMIND_BROKER_STORAGE_OBJECTS_ENABLED=$(shell_quote "${FINMIND_BROKER_STORAGE_OBJECTS_ENABLED:-false}")"
    command_prefix+=" BROKER_BACKFILL=$(shell_quote "${BROKER_BACKFILL:-false}")"
    command_prefix+=" BROKER_BACKFILL_VERIFY_ONLY=$(shell_quote "${BROKER_BACKFILL_VERIFY_ONLY:-false}")"
    command_prefix+=" BROKER_BACKFILL_START_DATE=$(shell_quote "${BROKER_BACKFILL_START_DATE:-}")"
    command_prefix+=" BROKER_BACKFILL_END_DATE=$(shell_quote "${BROKER_BACKFILL_END_DATE:-}")"
    command_prefix+=" BROKER_BACKFILL_MAX_REQUESTS=$(shell_quote "${BROKER_BACKFILL_MAX_REQUESTS:-}")"
    command_prefix+=" BROKER_BACKFILL_MAX_WALL_SECONDS=$(shell_quote "${BROKER_BACKFILL_MAX_WALL_SECONDS:-}")"
    command_prefix+=" BROKER_BACKFILL_MIN_INTERVAL_SECONDS=$(shell_quote "${BROKER_BACKFILL_MIN_INTERVAL_SECONDS:-}")"
    command_prefix+=" BROKER_BACKFILL_MAX_TOTAL_BYTES=$(shell_quote "${BROKER_BACKFILL_MAX_TOTAL_BYTES:-}")"
    command_prefix+=" BROKER_BACKFILL_MAX_TOTAL_ROWS=$(shell_quote "${BROKER_BACKFILL_MAX_TOTAL_ROWS:-}")"
    command_prefix+=" bash -s"
  else
    command_prefix="PANTHEON_DEPLOY_ENV=$(shell_quote "$DEPLOY_ENV")"
    command_prefix+=" PANTHEON_DEPLOY_COMPONENT=$(shell_quote "$remote_component")"
    command_prefix+=" PANTHEON_DEPLOY_SHA=$(shell_quote "$DEPLOY_SHA")"
    command_prefix+=" PANTHEON_DEPLOY_PROJECT_ID=$(shell_quote "$PROJECT_ID")"
    command_prefix+=" DEV_DEPLOY_DEADLINE_SECONDS=$(shell_quote "${deadline_seconds}")"
  command_prefix+=" PANTHEON_REMOTE_DIR=$(shell_quote "$remote_dir")"
  command_prefix+=" FINMIND_API_TOKEN=$(shell_quote "${FINMIND_API_TOKEN:-}")"
  command_prefix+=" PANTHEON_DEPLOY_WORKTREE_ROOT=$(shell_quote "${PANTHEON_DEPLOY_WORKTREE_ROOT:-}")"
  command_prefix+=" PANTHEON_DEPLOY_RECEIPT_ROOT=$(shell_quote "${PANTHEON_DEPLOY_RECEIPT_ROOT:-}")"
  command_prefix+=" PANTHEON_BACKEND_COMPONENTS_RECEIPT_PATH=$(shell_quote "${PANTHEON_BACKEND_COMPONENTS_RECEIPT_PATH:-}")"
  command_prefix+=" PANTHEON_DEV_FRONTEND_SHA=$(shell_quote "${PANTHEON_DEV_FRONTEND_SHA:-${FRONTEND_SHA:-}}")"
  command_prefix+=" PANTHEON_DEV_ROLLBACK_BACKEND_SHA=$(shell_quote "${DEV_ROLLBACK_BACKEND_SHA:-}")"
  command_prefix+=" PANTHEON_DEV_ARTIFACT_RESTORE=$(shell_quote "${ARTIFACT_RESTORE}")"
  command_prefix+=" PANTHEON_DEV_ARTIFACT_VERIFY=$(shell_quote "${ARTIFACT_VERIFY}")"
  command_prefix+=" PANTHEON_DEV_ARTIFACT_TARGET=$(shell_quote "${ARTIFACT_TARGET:-baseline}")"
  # Explicit nonsecret contract only. The remote watchdog creates the private
  # guard FD; a runner FD number is not a remotely inherited descriptor.
  local artifact_variable
  for artifact_variable in \
    PANTHEON_DEV_ARTIFACT_MANIFEST_PATH PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256 \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256 \
    PANTHEON_DEV_ARTIFACT_DRIVER_PATH PANTHEON_DEV_ARTIFACT_DRIVER_SHA256 \
    PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256 PANTHEON_DEV_ARTIFACT_COMPOSE_FILE \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPONENT \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_ID PANTHEON_DEV_ARTIFACT_RUN_ID \
    PANTHEON_DEV_ARTIFACT_ATTEMPT PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA \
    PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA \
    PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA \
    PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256 PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256 \
    PANTHEON_DEV_ARTIFACT_FE_TARGET PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID \
    PANTHEON_DEV_ARTIFACT_SEALED_FROM_JSON PANTHEON_DEV_ARTIFACT_SEALED_TO_JSON \
    PANTHEON_DEV_ARTIFACT_SCOPE \
    PANTHEON_DEV_ARTIFACT_ROUNDTRIP_STEADY \
    PANTHEON_DEV_FE_DEPLOY_SCRIPT PANTHEON_EXECUTE_PLANS_ROOT PANTHEON_DEV_FE_CONTROLLER_SHA \
    PANTHEON_DEV_FE_NODE_BIN_DIR \
    PANTHEON_DEV_FE_ROOT PANTHEON_DEV_FE_RELEASES_DIR \
    PANTHEON_DEPLOY_LEASE_OWNER PANTHEON_DEPLOY_LEASE_EPOCH \
    PANTHEON_DEPLOY_LEASE_RUN_ID PANTHEON_DEPLOY_LEASE_DELEGATED; do
    command_prefix+=" ${artifact_variable}=$(shell_quote "${!artifact_variable:-}")"
  done
  command_prefix+=" GITHUB_EVENT_NAME=$(shell_quote "${GITHUB_EVENT_NAME:-${PANTHEON_DEV_EVENT_NAME:-}}")"
  command_prefix+=" GITHUB_RUN_ID=$(shell_quote "${GITHUB_RUN_ID:-}")"
  command_prefix+=" GITHUB_RUN_ATTEMPT=$(shell_quote "${GITHUB_RUN_ATTEMPT:-}")"
  command_prefix+=" PANTHEON_GITHUB_TOKEN=$(shell_quote "${GITHUB_TOKEN:-}")"
  command_prefix+=" PANTHEON_ALLOW_DIRTY_DEPLOY=$(shell_quote "$ALLOW_DIRTY")"
  command_prefix+=" PANTHEON_ALLOW_EXAMPLE_ENV=$(shell_quote "$ALLOW_EXAMPLE_ENV")"
  command_prefix+=" PANTHEON_DEV_FE_PUBLIC_HOST=$(shell_quote "${DEV_FE_PUBLIC_HOST:-}")"
  command_prefix+=" PANTHEON_DEV_FE_STATIC_ROOT=$(shell_quote "${DEV_FE_STATIC_ROOT:-}")"
  command_prefix+=" PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS=$(shell_quote "$DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS")"
  command_prefix+=" PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED=$(shell_quote "$DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED")"
  command_prefix+=" PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED=$(shell_quote "$DEV_PAPER_PRINCIPALS_AUTHORIZED")"
  command_prefix+=" PANTHEON_DEV_CAPITAL_JWT_SECRET=$(shell_quote "$DEV_BFF_JWT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_CORS_ORIGINS=$(shell_quote "${DEV_BFF_CORS_ORIGINS:-}")"
  command_prefix+=" PANTHEON_DEV_PAPER_EXPRESSION_LAYER=$(shell_quote "$PANTHEON_DEV_PAPER_EXPRESSION_LAYER")"
  command_prefix+=" PANTHEON_DEV_EVOLUTION_AUTO_CONSUMER_ENABLED=$(shell_quote "$DEV_EVOLUTION_AUTO_CONSUMER_ENABLED")"
  if [[ "${DEPLOY_ENV}" == dev ]]; then
    # Keep missing read grants empty. Neither service can use the BFF or writer credential here.
    command_prefix+=" EVOLUTION_READ_AUTH_TOKEN=$(shell_quote "${EVOLUTION_READ_AUTH_TOKEN:-}")"
    command_prefix+=" PANTHEON_POSTMORTEMS_JWT_SECRET=$(shell_quote "${PANTHEON_POSTMORTEMS_JWT_SECRET:-}")"
    command_prefix+=" PANTHEON_POSTMORTEMS_JWT_ISSUER=$(shell_quote "${PANTHEON_POSTMORTEMS_JWT_ISSUER:-}")"
    command_prefix+=" PANTHEON_POSTMORTEMS_JWT_AUDIENCE=$(shell_quote "${PANTHEON_POSTMORTEMS_JWT_AUDIENCE:-}")"
    command_prefix+=" POSTMORTEMS_DEFAULT_TENANT_ID=$(shell_quote "${POSTMORTEMS_DEFAULT_TENANT_ID:-}")"
  fi
  command_prefix+=" PANTHEON_DEV_L2_EXTRACTION_ENABLED=$(shell_quote "$DEV_L2_EXTRACTION_ENABLED")"
  command_prefix+=" PANTHEON_DEV_L2_EXTRACTION_DAILY_CALL_CAP=$(shell_quote "$DEV_L2_EXTRACTION_DAILY_CALL_CAP")"
  command_prefix+=" PANTHEON_DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED=$(shell_quote "$DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED")"
  command_prefix+=" PANTHEON_DEV_MEMORY_LLM_BRIDGE_ENABLED=$(shell_quote "$DEV_MEMORY_LLM_BRIDGE_ENABLED")"
  command_prefix+=" PANTHEON_DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET=$(shell_quote "$DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET")"
  command_prefix+=" PANTHEON_DEV_PERSONA_EVALUATOR_PAPER_POOL_ID=$(shell_quote "$DEV_PERSONA_EVALUATOR_PAPER_POOL_ID")"
  command_prefix+=" PANTHEON_DEV_PERSONA_RANKING_TOKEN_FILE=$(shell_quote "$DEV_PERSONA_RANKING_TOKEN_FILE")"
  command_prefix+=" PANTHEON_DEV_PERSONA_ALLOCATION_TOKEN_FILE=$(shell_quote "$DEV_PERSONA_ALLOCATION_TOKEN_FILE")"
  command_prefix+=" PANTHEON_DEV_SHADOW_REPLAY_AGENT_ID=$(shell_quote "$DEV_SHADOW_REPLAY_AGENT_ID")"
  command_prefix+=" PANTHEON_DEV_SHADOW_REPLAY_POLICY_URL=$(shell_quote "$DEV_SHADOW_REPLAY_POLICY_URL")"
  command_prefix+=" PANTHEON_DEV_BFF_PUBLIC_HOST=$(shell_quote "${DEV_BFF_PUBLIC_HOST:-}")"
  command_prefix+=" PANTHEON_DEV_BFF_AUTH_STUB=$(shell_quote "$DEV_BFF_AUTH_STUB")"
  command_prefix+=" PANTHEON_DEV_BFF_AUTH_MODE=$(shell_quote "$DEV_BFF_AUTH_MODE")"
  command_prefix+=" PANTHEON_DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS=$(shell_quote "$DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS")"
  command_prefix+=" PANTHEON_DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS=$(shell_quote "$DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS")"
  command_prefix+=" PANTHEON_DEV_BFF_JWT_SECRET=$(shell_quote "$DEV_BFF_JWT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_JWT_ISSUER=$(shell_quote "$DEV_BFF_JWT_ISSUER")"
  command_prefix+=" PANTHEON_DEV_BFF_JWT_AUDIENCE=$(shell_quote "$DEV_BFF_JWT_AUDIENCE")"
  command_prefix+=" PANTHEON_DEV_BFF_JWKS_URI=$(shell_quote "$DEV_BFF_JWKS_URI")"
  command_prefix+=" PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL=$(shell_quote "$DEV_BFF_OIDC_DISCOVERY_URL")"
  command_prefix+=" PANTHEON_DEV_BFF_OIDC_ISSUER=$(shell_quote "$DEV_BFF_OIDC_ISSUER")"
  command_prefix+=" PANTHEON_DEV_BFF_OIDC_AUDIENCE=$(shell_quote "$DEV_BFF_OIDC_AUDIENCE")"
  command_prefix+=" PANTHEON_DEV_BFF_OIDC_CLIENT_ID=$(shell_quote "$DEV_BFF_OIDC_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET=$(shell_quote "$DEV_BFF_OIDC_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID=$(shell_quote "$DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET=$(shell_quote "$DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID=$(shell_quote "$DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET=$(shell_quote "$DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID=$(shell_quote "$DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET=$(shell_quote "$DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID=$(shell_quote "$DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET=$(shell_quote "$DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID=$(shell_quote "$DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET=$(shell_quote "$DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID=$(shell_quote "${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID:-}")"
  command_prefix+=" PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET=$(shell_quote "${DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET:-}")"
  command_prefix+=" PANTHEON_DEV_BFF_MFA_REQUIRED=$(shell_quote "$DEV_BFF_MFA_REQUIRED")"
  command_prefix+=" PANTHEON_DEV_BFF_MFA_CLAIMS=$(shell_quote "$DEV_BFF_MFA_CLAIMS")"
  command_prefix+=" PANTHEON_DEV_BFF_MFA_VALUES=$(shell_quote "$DEV_BFF_MFA_VALUES")"
  command_prefix+=" PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED=$(shell_quote "$DEV_BFF_REQUIRE_EMAIL_VERIFIED")"
  command_prefix+=" PANTHEON_DEV_BFF_ROLE_CLAIMS=$(shell_quote "$DEV_BFF_ROLE_CLAIMS")"
  command_prefix+=" PANTHEON_DEV_BFF_ROLE_MAP=$(shell_quote "$DEV_BFF_ROLE_MAP")"
  command_prefix+=" PANTHEON_DEV_BFF_ROLE_MAP_MODE=$(shell_quote "$DEV_BFF_ROLE_MAP_MODE")"
  command_prefix+=" PANTHEON_DEV_BFF_DEFAULT_ROLE=$(shell_quote "$DEV_BFF_DEFAULT_ROLE")"
  command_prefix+=" PANTHEON_DEV_BFF_TENANT_ID=$(shell_quote "$DEV_BFF_TENANT_ID")"
  command_prefix+=" PANTHEON_DEV_BFF_ALLOWED_TENANTS=$(shell_quote "$DEV_BFF_ALLOWED_TENANTS")"
  # Preserve an existing host .env when no override was supplied. Explicit
  # memory-index secrets/settings use the same private transport as BFF auth.
  local memory_index_env
  for memory_index_env in MEMORY_INDEX_POSTGRES_PASSWORD HINDSIGHT_API_KEY \
    HINDSIGHT_RETAIN_LLM_PROVIDER HINDSIGHT_RETAIN_LLM_MODEL HINDSIGHT_RETAIN_LLM_API_KEY \
    HINDSIGHT_CONSOLIDATION_LLM_PROVIDER HINDSIGHT_CONSOLIDATION_LLM_MODEL HINDSIGHT_CONSOLIDATION_LLM_API_KEY \
    HINDSIGHT_REFLECT_LLM_PROVIDER HINDSIGHT_REFLECT_LLM_MODEL HINDSIGHT_REFLECT_LLM_API_KEY \
    HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_PROVIDER HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_MODEL HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_API_KEY; do
    if [[ -v "$memory_index_env" ]]; then
      command_prefix+=" ${memory_index_env}=$(shell_quote "${!memory_index_env}")"
    fi
  done
  command_prefix+=" PANTHEON_ASSISTANT_KERNEL_ENABLED=$(shell_quote "${PANTHEON_ASSISTANT_KERNEL_ENABLED:-}")"
  command_prefix+=" PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH=$(shell_quote "${PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH:-}")"
  command_prefix+=" PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH=$(shell_quote "${PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH:-}")"
  command_prefix+=" PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS=$(shell_quote "${PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS:-}")"
  command_prefix+=" PANTHEON_BFF_STUB_CAPABILITIES=$(shell_quote "${PANTHEON_BFF_STUB_CAPABILITIES:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN=$(shell_quote "${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN:-}")"
  command_prefix+=" AGORA_PAPER_EXECUTION_SERVICE_TOKEN=$(shell_quote "${AGORA_PAPER_EXECUTION_SERVICE_TOKEN:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED=$(shell_quote "${PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN=$(shell_quote "${PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_API_KEY=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_OPENAI_API_KEY=$(shell_quote "${PANTHEON_OPENCLAW_OPENAI_API_KEY:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_OPENAI_API_KEY_2=$(shell_quote "${PANTHEON_OPENCLAW_OPENAI_API_KEY_2:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2:-}")"
  command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:-}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_PRUNE=$(shell_quote "${PANTHEON_DEV_DOCKER_PRUNE:-false}")"
  command_prefix+=" OPENCLAW_MODEL_CHAIN=$(shell_quote "${OPENCLAW_MODEL_CHAIN:-}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_BUILDER_PRUNE=$(shell_quote "${PANTHEON_DEV_DOCKER_BUILDER_PRUNE:-true}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE=$(shell_quote "${PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE:-true}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_BUDGET_SECONDS=$(shell_quote "${PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_BUDGET_SECONDS:-900}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_REMOVE=$(shell_quote "${PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_REMOVE:-true}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE=$(shell_quote "${PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE:-20GB}")"
  command_prefix+=" PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS=$(shell_quote "${PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS:-45}")"
  command_prefix+=" PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB=$(shell_quote "${PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB:-25}")"
  command_prefix+=" PANTHEON_DEV_ARTIFACT_KEEP_ACCEPTED=$(shell_quote "${PANTHEON_DEV_ARTIFACT_KEEP_ACCEPTED:-3}")"
  command_prefix+=" PANTHEON_DEV_ARTIFACT_RETENTION_DRY_RUN=$(shell_quote "${PANTHEON_DEV_ARTIFACT_RETENTION_DRY_RUN:-false}")"
  command_prefix+=" PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE=$(shell_quote "${PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE:-false}")"
  command_prefix+=" PANTHEON_DEV_COMPOSE_PROFILES=$(shell_quote "${DEV_COMPOSE_PROFILES}")"
  command_prefix+=" PANTHEON_COLLECTOR_HOST=$(shell_quote "${PANTHEON_COLLECTOR_HOST:-}")"
  command_prefix+=" PANTHEON_COLLECTOR_BUNDLE_TOKEN=$(shell_quote "${PANTHEON_COLLECTOR_BUNDLE_TOKEN:-}")"
  command_prefix+=" PANTHEON_EXTERNAL_EGRESS=$(shell_quote "${SOURCE_REFRESH_EGRESS_MODE}")"
  command_prefix+=" PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=$(shell_quote "${SOURCE_REFRESH_ALLOWED_HOSTS}")"
  command_prefix+=" SOURCE_INGEST_CONTROLLER_MODE=$(shell_quote "${SOURCE_REFRESH_CONTROLLER_MODE}")"
  command_prefix+=" SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL=$(shell_quote "${SOURCE_REFRESH_TRUTH_LEVEL}")"
  command_prefix+=" SOURCE_INGEST_CONTROLLER_MAX_TICKS=$(shell_quote "${SOURCE_REFRESH_MAX_TICKS}")"
  command_prefix+=" SOURCE_INGEST_CONTROLLER_RESTART_POLICY=$(shell_quote "${SOURCE_REFRESH_RESTART_POLICY}")"
  command_prefix+=" SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY=$(shell_quote "${SOURCE_REFRESH_MAX_CONCURRENCY}")"
  command_prefix+=" SOURCE_INGEST_MAX_RECORDS=$(shell_quote "${SOURCE_REFRESH_MAX_RECORDS}")"
  command_prefix+=" SOURCE_INGEST_BOUNDED_CONNECTOR_ID=$(shell_quote "${SOURCE_REFRESH_CONNECTOR_ID}")"
  command_prefix+=" SOURCE_INGEST_BOUNDED_DATASET=$(shell_quote "${SOURCE_REFRESH_DATASET}")"
  command_prefix+=" SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS=$(shell_quote "${SOURCE_REFRESH_TIMEOUT_SECONDS}")"
  command_prefix+=" MANAGEMENT_AI_STORE_BACKEND=$(shell_quote "${MANAGEMENT_AI_STORE_BACKEND:-}")"
  command_prefix+=" MANAGEMENT_AI_STORE_SCHEMA=$(shell_quote "${MANAGEMENT_AI_STORE_SCHEMA:-}")"
  command_prefix+=" MANAGEMENT_AI_STORE_DSN=$(shell_quote "${MANAGEMENT_AI_STORE_DSN:-}")"
  command_prefix+=" MANAGEMENT_AI_DATABASE_URL=$(shell_quote "${MANAGEMENT_AI_DATABASE_URL:-}")"
  command_prefix+=" AGORA_PRIVATE_CONTENT_DEV_KEK=$(shell_quote "${DEV_AGORA_PRIVATE_CONTENT_DEV_KEK:-}")"
  command_prefix+=" PANTHEON_MGMT_AI_ATTACH_BUCKET=$(shell_quote "${PANTHEON_MGMT_AI_ATTACH_BUCKET:-}")"
  command_prefix+=" PANTHEON_MGMT_AI_ATTACH_LOCATION=$(shell_quote "${DEV_MANAGEMENT_AI_ATTACH_LOCATION:-}")"
  command_prefix+=" PANTHEON_MANAGEMENT_AI_DB_USER=$(shell_quote "${DEV_MANAGEMENT_AI_DB_USER:-}")"
  command_prefix+=" PANTHEON_MANAGEMENT_AI_DB_PASSWORD=$(shell_quote "${DEV_MANAGEMENT_AI_DB_PASSWORD:-}")"
  command_prefix+=" PANTHEON_MANAGEMENT_AI_DB_NAME=$(shell_quote "${DEV_MANAGEMENT_AI_DB_NAME:-}")"
  command_prefix+=" PANTHEON_MANAGEMENT_AI_APP_DB_USER=$(shell_quote "${DEV_APP_DB_USER:-pantheon_app}")"
  command_prefix+=" RECONCILIATION_DRIFT_STORE_BACKEND=$(shell_quote "${RECONCILIATION_DRIFT_STORE_BACKEND:-}")"
  command_prefix+=" RECONCILIATION_DRIFT_STORE_DSN=$(shell_quote "${RECONCILIATION_DRIFT_STORE_DSN:-}")"
  command_prefix+=" bash -s"

  if [[ "${DEPLOY_ENV:-}" == "dev" ]]; then
    info "direct ssh ${REMOTE_USER}@${DEV_DEPLOY_SSH_HOST} component=${remote_component} sha=${DEPLOY_SHA} (deadline=${deadline_seconds}s)"
    export DEV_DEPLOY_SSH_HOST REMOTE_USER
    remote_command=("$SCRIPT_DIR/dev_vm_ssh.sh" exec "$command_prefix")
  else
    info "gcloud ssh ${vm} (${zone}) component=${remote_component} sha=${DEPLOY_SHA} (deadline=${deadline_seconds}s)"
    remote_command=(
      gcloud compute ssh "${REMOTE_USER}@${vm}"
      --project="${PROJECT_ID}"
      --zone="${zone}"
      --quiet
      --command="${command_prefix}"
    )
  fi
  fi

  run_remote_payload() {
    if [[ "${remote_component}" == "refresh-only" && -z "${DEV_DEPLOY_SSH_HOST:-}" ]]; then
      PANTHEON_DEPLOY_COMPONENT=refresh-only \
      FORCE_REFRESH="${FORCE_REFRESH:-false}" \
      NON_BLOCKING_REFRESH="${NON_BLOCKING_REFRESH:-false}" \
      PREFLIGHT_ONLY="${PREFLIGHT_ONLY:-false}" \
      STEADY_CHECK="${STEADY_CHECK:-false}" \
      REFRESH_OUTPUT_PATH="${REFRESH_OUTPUT_PATH:-}" \
      SOURCE_INGEST_BOUNDED_CONNECTOR_ID="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" \
      PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" \
      SOURCE_INGEST_BOUNDED_DATASET="${SOURCE_INGEST_BOUNDED_DATASET:-}" \
      SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-}" \
      SOURCE_INGEST_MAX_RECORDS="${SOURCE_INGEST_MAX_RECORDS:-}" \
      PANTHEON_BOUNDED_RUNTIME_RUN="${PANTHEON_BOUNDED_RUNTIME_RUN:-false}" \
      PANTHEON_BOUNDED_RUNTIME_HOSTS="${PANTHEON_BOUNDED_RUNTIME_HOSTS:-}" \
      PANTHEON_BOUNDED_RUNTIME_FINMIND="${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}" \
      PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS="${PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS:-}" \
      BROKER_WHOLE_MARKET_MAX_WALL_SECONDS="${BROKER_WHOLE_MARKET_MAX_WALL_SECONDS:-480}" \
      SOURCE_INGEST_BOUNDED_READY_SECONDS="${SOURCE_INGEST_BOUNDED_READY_SECONDS:-600}" \
      PANTHEON_REFRESH_PROFILE_BUDGET_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-900}" \
      FINMIND_BROKER_STORAGE_OBJECTS_ENABLED="${FINMIND_BROKER_STORAGE_OBJECTS_ENABLED:-false}" \
      BROKER_BACKFILL="${BROKER_BACKFILL:-false}" \
      BROKER_BACKFILL_VERIFY_ONLY="${BROKER_BACKFILL_VERIFY_ONLY:-false}" \
      BROKER_BACKFILL_START_DATE="${BROKER_BACKFILL_START_DATE:-}" \
      BROKER_BACKFILL_END_DATE="${BROKER_BACKFILL_END_DATE:-}" \
      BROKER_BACKFILL_MAX_REQUESTS="${BROKER_BACKFILL_MAX_REQUESTS:-}" \
      BROKER_BACKFILL_MAX_WALL_SECONDS="${BROKER_BACKFILL_MAX_WALL_SECONDS:-}" \
      BROKER_BACKFILL_MIN_INTERVAL_SECONDS="${BROKER_BACKFILL_MIN_INTERVAL_SECONDS:-}" \
      BROKER_BACKFILL_MAX_TOTAL_BYTES="${BROKER_BACKFILL_MAX_TOTAL_BYTES:-}" \
      BROKER_BACKFILL_MAX_TOTAL_ROWS="${BROKER_BACKFILL_MAX_TOTAL_ROWS:-}" \
      bash -s
      return $?
    fi
    if [[ "${DEPLOY_ENV}" == dev ]]; then
      [[ "${PROJECT_ID}" == pantheon-dev-20260902 && "${vm}" == pantheon-dev-deploy && \
         "${zone}" == asia-east1-b && "${DEV_DEPLOY_SSH_HOST}" == 35.194.154.62 && \
         "${DEV_DEPLOY_SSH_USER:-${REMOTE_USER}}" == chloe_ong_dev_cctech_support_com ]] \
        || { info "guarded artifact transport requires the explicit current dev target" >&2; return 75; }
      if [[ "${remote_component}" != "refresh-only" ]]; then
        [[ "${DEV_BFF_PUBLIC_HOST}" == api.dev.mvl-cap.tw && "${DEV_FE_PUBLIC_HOST}" == app.dev.mvl-cap.tw ]] \
          || { info "guarded artifact transport requires the explicit current dev target" >&2; return 75; }
      fi
      local -a observer_args=()
      if [[ "${remote_component}" != "refresh-only" && "${ARTIFACT_RESTORE}" != true && "${ARTIFACT_VERIFY}" != true ]]; then
        prepare_dev_candidate_receipt_context || return $?
        observer_args=(--candidate-receipt-context "${PANTHEON_DEV_ARTIFACT_RUNNER_EVIDENCE_DIR}/context.json"
          --candidate-receipt-output "${PANTHEON_DEV_ARTIFACT_RUNNER_EVIDENCE_DIR}/candidate-receipt.json")
      fi
      # Never put the secret-bearing deployment script in evidence or stdout.
      # Both materialized script and transient compensation log are private,
      # and the latter is accepted only by the shared strict typed validator.
      local private_dir remote_script transport_status=0
      private_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/pantheon-dev-transport.XXXXXXXX")" || return $?
      remote_script="${private_dir}/remote.sh"
      PANTHEON_DEV_TRANSPORT_EXPORT_PREFIX="${command_prefix% bash -s}" python3 -c '
import os, sys
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "wb") as stream:
    stream.write(b"#!/bin/bash\nset -euo pipefail\nexport " + os.environ.pop("PANTHEON_DEV_TRANSPORT_EXPORT_PREFIX").encode() + b"\n")
    stream.write(sys.stdin.buffer.read())
    stream.flush(); os.fsync(stream.fileno())
' "${remote_script}" || transport_status=$?
      if [[ "${transport_status}" == 0 ]]; then
        if [[ "${ARTIFACT_RESTORE}" == true || "${ARTIFACT_VERIFY}" == true ]]; then
          [[ -n "${ARTIFACT_READBACK_OUT}" ]] || transport_status=75
          if [[ "${transport_status}" == 0 ]]; then
            (umask 077; TARGET_ENV=dev DEV_DEPLOY_SSH_HOST="${DEV_DEPLOY_SSH_HOST}" \
              DEV_DEPLOY_SSH_USER="${DEV_DEPLOY_SSH_USER:-${REMOTE_USER}}" python3 "${SCRIPT_DIR}/dev_remote_guarded_exec.py" \
              --ssh-helper "${SCRIPT_DIR}/dev_vm_ssh.sh" --script-file "${remote_script}" \
              --deadline-seconds "${deadline_seconds}" >"${private_dir}/transport.log") || transport_status=$?
          fi
          if [[ "${transport_status}" != 0 ]]; then
            # Name mixed/unproven services in the log and job summary; the run
            # still fails with the original status.
            python3 "${SCRIPT_DIR}/dev_artifact_compensation_evidence.py" mixed-summary \
              --input-log "${private_dir}/transport.log" || true
          fi
          if [[ "${transport_status}" == 0 ]]; then
            local operation=verify
            [[ "${ARTIFACT_RESTORE}" != true ]] || operation=restore
            [[ "${ARTIFACT_TARGET:-baseline}" != "final" || "${operation}" != "restore" ]] || operation=restore-final
            python3 "${SCRIPT_DIR}/dev_artifact_compensation_evidence.py" readback \
              --input-log "${private_dir}/transport.log" --output "${ARTIFACT_READBACK_OUT}" \
              --operation "${operation}" --provenance "${PANTHEON_DEV_ARTIFACT_EVIDENCE_PROVENANCE:?missing evidence provenance}" || transport_status=$?
          fi
        else
          TARGET_ENV=dev DEV_DEPLOY_SSH_HOST="${DEV_DEPLOY_SSH_HOST}" \
            DEV_DEPLOY_SSH_USER="${DEV_DEPLOY_SSH_USER:-${REMOTE_USER}}" python3 "${SCRIPT_DIR}/dev_remote_guarded_exec.py" \
            --ssh-helper "${SCRIPT_DIR}/dev_vm_ssh.sh" --script-file "${remote_script}" \
            --deadline-seconds "${deadline_seconds}" "${observer_args[@]}" || transport_status=$?
        fi
      fi
      if [[ "${remote_component}" == "refresh-only" && -n "${remote_output:-}" && -n "${REFRESH_OUTPUT_PATH:-}" ]]; then
        "$SCRIPT_DIR/dev_vm_ssh.sh" copy-from "${remote_output}" "${REFRESH_OUTPUT_PATH}" || true
        verify_refresh_outcome_belongs_to_call "${REFRESH_OUTPUT_PATH}" "${refresh_call_id}"
        "$SCRIPT_DIR/dev_vm_ssh.sh" exec "rm -f $(shell_quote "${remote_output}")" >/dev/null 2>&1 || true
      fi
      if [[ "${remote_component}" == "refresh-only" && "${NON_BLOCKING_REFRESH:-false}" == "true" && "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ ]]; then
        if [[ -n "${REFRESH_OUTPUT_PATH:-}" && ! -s "${REFRESH_OUTPUT_PATH}" ]]; then
          printf '{"connector_id":"%s","dataset":"%s","log":"","reason":"transport_failed","status":"failed"}\n' "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" "${SOURCE_INGEST_BOUNDED_DATASET:-}" > "${REFRESH_OUTPUT_PATH}"
        fi
        transport_status=0
      fi
      # Only these locally-created, exact private paths are removed; never an
      # evidence directory, receipt, retained VM artifact, or caller path.
      python3 - "${private_dir}" <<'CLEAN_PRIVATE_PY'
from pathlib import Path
import sys
directory = Path(sys.argv[1])
for name in ("remote.sh", "transport.log"):
    (directory / name).unlink(missing_ok=True)
directory.rmdir()
CLEAN_PRIVATE_PY
      return "${transport_status}"
    fi
    # Staging retains its existing independent transport; no dev authority is
    # inferred or reused there.
    python3 -c '
import os
import signal
import subprocess
import sys
import time

deadline_seconds = float(sys.argv[1])
cmd = sys.argv[2:]
stdin_data = sys.stdin.buffer.read()

def terminate_pg(pgid):
    try:
        os.killpg(pgid, signal.SIGSTOP)
        os.killpg(pgid, signal.SIGTERM)
        os.killpg(pgid, signal.SIGCONT)
    except ProcessLookupError:
        return
    for _ in range(20):
        time.sleep(0.25)
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass

proc = subprocess.Popen(
    cmd,
    stdin=subprocess.PIPE,
    start_new_session=True,
)
pgid = proc.pid

def handle_sig(sig, frame):
    terminate_pg(pgid)
    sys.exit(128 + sig)

signal.signal(signal.SIGINT, handle_sig)
signal.signal(signal.SIGTERM, handle_sig)

try:
    proc.communicate(input=stdin_data, timeout=deadline_seconds)
    exit_code = proc.returncode
except subprocess.TimeoutExpired:
    terminate_pg(pgid)
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass
    print(
        f"[nonprod-deploy] ERROR: deploy command exceeded deadline of {int(deadline_seconds)}s; direct SSH process group terminated",
        file=sys.stderr,
    )
    sys.exit(75)
except Exception:
    terminate_pg(pgid)
    raise

sys.exit(exit_code)
' "${deadline_seconds}" "${remote_command[@]}"
  }
  run_remote_payload <<'REMOTE'
set -euo pipefail

info() {
  echo "[remote-deploy] $*"
}

error() {
  LAST_REMOTE_DEPLOY_ERROR="$*"
  echo "[remote-deploy] ERROR: $*" >&2
  exit 1
}

validate_source_refresh_profile() {
  local selected="false"
  case ",${PANTHEON_DEV_COMPOSE_PROFILES:-}," in
    *,source-ingest-scheduler,*) selected="true" ;;
  esac

  if [[ "$selected" != "true" ]]; then
    # Steady state (DEV-EGRESS-COLLECTOR-HOST-GATE-20261110): deny, or allowlist
    # with exactly the single collector host from PANTHEON_COLLECTOR_HOST.
    if [[ -n "${PANTHEON_COLLECTOR_HOST:-}" ]]; then
      [[ ${#PANTHEON_COLLECTOR_HOST} -le 253 \
        && "${PANTHEON_COLLECTOR_HOST}" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$ ]] \
        || error "PANTHEON_COLLECTOR_HOST must be exactly one valid hostname"
    fi
    if [[ "${PANTHEON_EXTERNAL_EGRESS:-deny}" == "allowlist" ]]; then
      [[ -n "${PANTHEON_COLLECTOR_HOST:-}" \
        && "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" == "${PANTHEON_COLLECTOR_HOST}" ]] \
        || error "steady source egress allowlist must be exactly PANTHEON_COLLECTOR_HOST"
    else
      [[ "${PANTHEON_EXTERNAL_EGRESS:-deny}" == "deny" ]] \
        || error "external egress must remain deny when source-ingest-scheduler is not selected"
      [[ -z "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" ]] \
        || error "external host allowlist requires the bounded source-ingest-scheduler profile"
    fi
    if [[ "${SOURCE_INGEST_CONTROLLER_MODE:-}" == "collector_steady_pull" ]]; then
      [[ -n "${PANTHEON_COLLECTOR_HOST:-}" \
        && "${PANTHEON_EXTERNAL_EGRESS:-deny}" == "allowlist" \
        && "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" == "${PANTHEON_COLLECTOR_HOST}" ]] \
        || error "collector_steady_pull requires egress allowlist of exactly PANTHEON_COLLECTOR_HOST"
    else
      [[ "${SOURCE_INGEST_CONTROLLER_MODE:-}" == "reconcile_only" ]] \
        || error "default source-ingest owner must use reconcile_only or collector_steady_pull mode"
    fi
    [[ "${SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL:-}" == "scheduled_tick" ]] \
      || error "default source-ingest owner must use scheduled_tick truth"
    [[ "${SOURCE_INGEST_CONTROLLER_MAX_TICKS:-}" == "0" ]] \
      || error "default source-ingest owner must remain unbounded"
    [[ "${SOURCE_INGEST_CONTROLLER_RESTART_POLICY:-}" == "unless-stopped" ]] \
      || error "default source-ingest owner must use unless-stopped restart policy"
    return 0
  fi

  [[ "${SOURCE_INGEST_CONTROLLER_MODE:-}" == "reconcile_and_pull" ]] \
    || error "bounded source refresh requires reconcile_and_pull mode"
  [[ "${SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL:-}" == "reconciled_live_proof" ]] \
    || error "bounded source refresh requires reconciled_live_proof truth"
  [[ "${SOURCE_INGEST_CONTROLLER_RESTART_POLICY:-}" == "no" ]] \
    || error "bounded source refresh must not restart after its finite tick budget"
  [[ "${PANTHEON_EXTERNAL_EGRESS:-deny}" == "allowlist" ]] \
    || error "source-ingest-scheduler requires PANTHEON_EXTERNAL_EGRESS=allowlist"
  [[ -n "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" ]] \
    || error "source-ingest-scheduler requires a reviewed exact host allowlist"
  [[ "${SOURCE_INGEST_CONTROLLER_MAX_TICKS:-}" =~ ^[0-9]+$ ]] \
    && (( SOURCE_INGEST_CONTROLLER_MAX_TICKS >= 1 && SOURCE_INGEST_CONTROLLER_MAX_TICKS <= 24 )) \
    || error "SOURCE_INGEST_CONTROLLER_MAX_TICKS must be between 1 and 24"
  [[ "${SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY:-}" =~ ^[0-9]+$ ]] \
    && (( SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY >= 1 && SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY <= 4 )) \
    || error "SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY must be between 1 and 4"
  [[ "${SOURCE_INGEST_MAX_RECORDS:-}" =~ ^[0-9]+$ ]] \
    && (( SOURCE_INGEST_MAX_RECORDS >= 1 && SOURCE_INGEST_MAX_RECORDS <= 5000 )) \
    || error "SOURCE_INGEST_MAX_RECORDS must be between 1 and 5000"
  [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
    || error "SOURCE_INGEST_BOUNDED_CONNECTOR_ID must contain one exact connector id"
  if [[ -n "${SOURCE_INGEST_BOUNDED_DATASET:-}" ]]; then
    [[ "${SOURCE_INGEST_BOUNDED_DATASET}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
      || error "SOURCE_INGEST_BOUNDED_DATASET must contain one exact dataset id"
  fi
  [[ "${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-}" =~ ^[0-9]+$ ]] \
    && (( SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS >= 30 && SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS <= 3600 )) \
    || error "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS must be between 30 and 3600"

  python3 - "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS}" "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" "${SOURCE_INGEST_BOUNDED_DATASET:-}" "${PANTHEON_COLLECTOR_HOST:-}" <<'PY'
import sys

from services.external_egress import allowed_hosts

hosts = allowed_hosts(
    {
        "PANTHEON_EXTERNAL_EGRESS": "allowlist",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": sys.argv[1],
    }
)
if not hosts:
    raise SystemExit("source refresh exact host allowlist is empty")
dataset = sys.argv[3] if len(sys.argv) > 3 else ""
if sys.argv[2] == "tw-twse-tpex-official-market":
    required = {"openapi.twse.com.tw", "www.tpex.org.tw"}
    if hosts != required:
        raise SystemExit("official TWSE/TPEx refresh requires exact hosts: " + ",".join(sorted(required)))
    if dataset and dataset != "tw_price_daily":
        raise SystemExit(f"official TWSE/TPEx refresh does not admit dataset: {dataset}")
elif sys.argv[2] == "tw-taifex-futures-options-chip":
    required = {"openapi.taifex.com.tw", "www.taifex.com.tw"}
    if hosts != required:
        raise SystemExit("official TAIFEX refresh requires exact hosts: " + ",".join(sorted(required)))
    if dataset and dataset != "taifex_ssf_contracts":
        raise SystemExit(f"official TAIFEX refresh requires dataset taifex_ssf_contracts, got: {dataset}")
elif sys.argv[2] == "tw-finmind-broker-daily-report":
    required = {"api.finmindtrade.com", "storage.googleapis.com"}
    if hosts != required:
        raise SystemExit("FinMind broker refresh requires exact hosts: " + ",".join(sorted(required)))
    if dataset and dataset != "tw_broker_top":
        raise SystemExit(f"FinMind broker refresh requires dataset tw_broker_top, got: {dataset}")
elif sys.argv[2] == "tw-finmind-kbar-1m":
    required = {"api.finmindtrade.com"}
    if hosts != required:
        raise SystemExit("FinMind KBar 1m refresh requires exact hosts: " + ",".join(sorted(required)))
    if dataset and dataset != "tw_price_1m":
        raise SystemExit(f"FinMind KBar 1m refresh requires dataset tw_price_1m, got: {dataset}")
elif sys.argv[2].startswith("collector-"):
    collector = (sys.argv[4] if len(sys.argv) > 4 else "").strip().lower()
    if not collector:
        raise SystemExit("collector bundle refresh requires PANTHEON_COLLECTOR_HOST")
    if hosts != {collector}:
        raise SystemExit("collector bundle refresh requires exact host: " + collector)
else:
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    p = TW_CHIP_REFRESH_PROFILES.get(sys.argv[2])
    if p is None:
        raise SystemExit(f"unsupported bounded source refresh connector: {sys.argv[2]}")
    required = ({"openapi.taifex.com.tw", "www.taifex.com.tw"} if p["base"] == "tw-taifex-futures-options-chip"
                else {"api.finmindtrade.com"} if p["base"] == "tw-finmind-fundamentals"
                else {"openapi.twse.com.tw", "www.tpex.org.tw"})
    if hosts != required:
        raise SystemExit("chip refresh requires exact hosts: " + ",".join(sorted(required)))
    if dataset != p["dataset"]:
        raise SystemExit(f"chip refresh dataset mismatch: {dataset!r} != {p['dataset']!r}")
print(f"validated {len(hosts)} exact source refresh hosts")
PY
  # Real official-source pulls plus durable/index readback can exceed the
  # controller's ordinary 30s RPC budget. Keep this dev proof finite and no
  # longer than its outer deadline; ordinary reconcile-only mode is unchanged.
  export SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS="$(( SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS < 300 ? SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS : 300 ))"
  export SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}"
  export SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}"
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" == "tw-taifex-futures-options-chip" && -z "${SOURCE_INGEST_BOUNDED_DATASET:-}" ]]; then
    export SOURCE_INGEST_BOUNDED_DATASET="taifex_ssf_contracts"
  elif [[ -n "${SOURCE_INGEST_BOUNDED_DATASET:-}" ]]; then
    export SOURCE_INGEST_BOUNDED_DATASET
  fi
}

# One required scheduled/async worker per twelve-loop lane; fail closed if omitted.
# source-ingest-scheduler and source-ingest-agora-projector stay opt-in.
REQUIRED_LOOP_WORKERS=(
  # source_ingestion
  source-ingest
  # strategy_distillation
  strategy-distillation-worker
  # alpha_replication
  alpha-replication-worker
  # persona_teaching
  training-session-svc
  training-session-preview-worker
  # agora_interaction_evidence
  policy-learning-svc
  agora-interaction-worker
  # human_imitation_shadow_evaluation
  policy-learning-shadow-eval-scheduler
  # consultation
  consultation-svc
  # promotion_deployment
  deployment
  deployment-outbox-consumer
  runtime-manager
  # capital_pool_execution
  broker
  capital
  paper-fleet-reconciler
  paper-signal-producer
  # telemetry_reconciliation
  reconciliation-drift-svc
  reconciliation-drift-consumer
  reconciliation-drift-scheduler
  reconciliation-drift-incident-listener
  # evolution
  evolution
  evolution-dispatch-worker
  evolution-daily-sweep-scheduler
  evolution-threshold-sweep-producer
  # bff_health_monitoring
  operator-bff
  loop-run-projector-scheduler
  # shared search index behind source + agora reads
  retrieval-postgres
  search-svc
  search-index-scheduler
  # Rebuildable memory index; gate both before accepting a root release.
  memory-index-postgres
  hindsight
)

validate_required_loop_workers() {
  local resolved missing=() worker

  resolved="$(
    COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-}" \
      docker compose -p pantheon -f docker-compose.yml config --services
  )" || error "unable to resolve compose services for the selected profiles"

  for worker in "${REQUIRED_LOOP_WORKERS[@]}"; do
    if ! grep -qxF -- "$worker" <<<"$resolved"; then
      missing+=("$worker")
    fi
  done

  if (( ${#missing[@]} > 0 )); then
    error "required loop workers not activated by the selected profiles: ${missing[*]}"
  fi

  info "required_loop_workers=${#REQUIRED_LOOP_WORKERS[@]} all activated"
}

curl_with_retry() {
  local url="$1"
  local attempts="${2:-12}"
  local delay="${3:-5}"
  local curl_options=("${@:4}")
  local i

  for ((i = 1; i <= attempts; i++)); do
    if curl -fsS "${curl_options[@]}" "$url" >/dev/null; then
      return 0
    fi
    sleep "$delay"
  done

  curl -fsS "${curl_options[@]}" "$url" >/dev/null
}

wait_for_exact_bff_lifecycle_readiness() {
  local url="$1"

  # Root replacement republishes the lifecycle bundle (about 8 minutes): allow 600s for
  # a pending exact SHA, plus 180s only for monotonic trusted recovery (780s total).
  # A briefly unavailable projector keeps exact evidence for at most 30s while /livez
  # or /bff/version proves the same target. Each invocation has its own budget.
  python3 scripts/wait_for_bff_lifecycle_readiness.py \
    --url "$url" \
    --expected-deployment-sha "${PANTHEON_DEPLOY_SHA}" \
    --initial-timeout-seconds 600 \
    --recovery-extension-seconds 180 \
    --stalled-timeout-seconds 45 \
    --poll-interval-seconds 2 \
    --request-timeout-seconds 2 \
    --exact-evidence-max-age-seconds 30
}

# Prints the last 200 log lines of a failed bounded refresh one-shot container
# with bearer values and JWT-like strings redacted. Must run before the
# container is removed, otherwise the worker's own error is lost.
redact_bounded_refresh_log() {
  sed -E \
    -e 's/([Bb]earer)[[:space:]]+[A-Za-z0-9._~+\/=-]+/\1 [REDACTED]/g' \
    -e 's/eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(\.[A-Za-z0-9_-]*)?/[REDACTED_JWT]/g'
}

dump_bounded_refresh_container_logs() {
  local service="$1" container_id="$2" redacted_log=""
  [[ -n "${container_id}" ]] || return 0
  printf '[remote-deploy] bounded source refresh service %s failed; last 200 log lines (redacted):\n' "${service}" >&2
  redacted_log="$({ docker logs --tail 200 "${container_id}" 2>&1 || true; } | redact_bounded_refresh_log || true)"
  [[ -z "${redacted_log}" ]] || printf '%s\n' "${redacted_log}" >&2 || true
  if [[ -n "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}" && -n "${redacted_log}" ]]; then
    printf '%s\n' "${redacted_log}" >> "${BOUNDED_REFRESH_CAPTURED_LOG_FILE}" || true
  fi
}

wait_for_bounded_source_refresh_service() {
  local service="$1"
  local container_name=""
  local timeout_seconds="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS}"
  local started_epoch
  local container_id=""
  local state=""
  local exit_code=""
  started_epoch="$(date +%s)"
  # Refresh-only runs use named one-shot containers so steady services stay untouched.
  [[ -z "${SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX:-}" ]] \
    || container_name="${SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX}-${service}"

  while (( $(date +%s) - started_epoch < timeout_seconds )); do
    if [[ -n "$container_name" ]]; then
      container_id="$(docker ps -a -q --filter "name=^${container_name}\$" 2>/dev/null || true)"
    else
      container_id="$(docker compose -p pantheon -f docker-compose.yml ps -a -q "$service" 2>/dev/null || true)"
    fi
    if [[ -z "$container_id" ]]; then
      sleep 5
      continue
    fi
    state="$(docker inspect --format '{{.State.Status}}' "$container_id")"
    case "$state" in
      exited)
        exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$container_id")"
        if [[ "$exit_code" != "0" ]]; then
          dump_bounded_refresh_container_logs "${service}" "${container_id}"
          error "bounded source refresh service ${service} exited with code ${exit_code}"
        fi
        printf '%s\n' "$container_id"
        return 0
        ;;
      dead)
        dump_bounded_refresh_container_logs "${service}" "${container_id}"
        error "bounded source refresh service ${service} entered dead state"
        ;;
      created|running|restarting)
        sleep 5
        ;;
      *)
        dump_bounded_refresh_container_logs "${service}" "${container_id}"
        error "bounded source refresh service ${service} has unexpected state ${state}"
        ;;
    esac
  done

  if [[ -z "${container_id}" ]]; then
    if [[ -n "${container_name}" ]]; then
      container_id="$(docker ps -a -q --filter "name=^${container_name}\$" 2>/dev/null || true)"
    else
      container_id="$(docker compose -p pantheon -f docker-compose.yml ps -a -q "$service" 2>/dev/null || true)"
    fi
  fi
  dump_bounded_refresh_container_logs "${service}" "${container_id}"
  error "bounded source refresh service ${service} did not reach terminal state within ${timeout_seconds}s"
}

resolve_bounded_source_refresh_active_symbols() {
  local priority_symbols=""

  case ",${PANTHEON_DEV_COMPOSE_PROFILES:-}," in
    *,source-ingest-scheduler,*) ;;
    *)
      export SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS=""
      return 0
      ;;
  esac

  local baseline_env=()
  if [[ -n "${PANTHEON_DEV_PAPER_BASELINE_SYMBOL+x}" ]]; then
    baseline_env=(-e "PANTHEON_DEV_PAPER_BASELINE_SYMBOL=${PANTHEON_DEV_PAPER_BASELINE_SYMBOL}")
  fi

  if ! priority_symbols="$(
    docker compose -p pantheon -f docker-compose.yml run --rm --no-deps -T \
      "${baseline_env[@]}" \
      --entrypoint python runtime-manager - <<'PY'
import json
import os
import re
import sys
from pathlib import Path


for candidate in (Path.cwd(), Path("/workspace"), Path(os.environ.get("PANTHEON_REMOTE_DIR", ""))):
    if (candidate / "scripts" / "bootstrap_dev_paper_baseline.py").exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))
try:
    from scripts.bootstrap_dev_paper_baseline import DEFAULT_MARKET_SYMBOL
except Exception:
    DEFAULT_MARKET_SYMBOL = ""
baseline_symbol = os.environ.get("PANTHEON_DEV_PAPER_BASELINE_SYMBOL")
if baseline_symbol is None:
    baseline_symbol = DEFAULT_MARKET_SYMBOL
baseline_symbol = baseline_symbol.strip().upper()

path = Path(os.environ.get("PANTHEON_RUNTIME_BINDING_STORE_PATH", "/data/runtime/runtime_bindings.json"))
bindings = []
if path.exists():
    try:
        bindings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"active RuntimeBinding store is unreadable: {exc}") from exc
    if not isinstance(bindings, list) or any(not isinstance(binding, dict) for binding in bindings):
        raise SystemExit("active RuntimeBinding store must contain a JSON list of objects")

_MARKET_INPUT_PAUSE_PREFIX = "market_input_"

symbols = []
for binding in bindings:
    mode = str(binding.get("deployment_mode") or binding.get("execution_mode") or "").strip().lower()
    status = str(binding.get("status") or "").strip().lower()
    if mode != "paper":
        continue
    if status == "active":
        is_priority = True
    elif status == "paused":
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        session_adm = metadata.get("session_admission")
        reason_code = str((session_adm or {}).get("reason_code") or "") if isinstance(session_adm, dict) else ""
        is_priority = reason_code.startswith(_MARKET_INPUT_PAUSE_PREFIX)
    else:
        continue
    if not is_priority:
        continue
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
    symbol = str(binding.get("symbol") or metadata.get("symbol") or "").strip().upper()
    policy = binding.get("market_data_policy") or metadata.get("market_data_policy")
    if not symbol:
        if policy:
            binding_id = str(binding.get("binding_id") or "<unknown>")
            raise SystemExit(f"active or market-input-paused paper RuntimeBinding {binding_id} requires market data but has no symbol")
        continue
    if re.fullmatch(r"[A-Z0-9_-]+\.(?:TW|TWSE|TWO|TPEX)", symbol) is None:
        continue
    if symbol not in symbols:
        symbols.append(symbol)

if baseline_symbol and re.fullmatch(r"[A-Z0-9_-]+\.(?:TW|TWSE|TWO|TPEX)", baseline_symbol) and baseline_symbol not in symbols:
    symbols.append(baseline_symbol)

print(",".join(symbols))
PY
  )"; then
    error "could not resolve active paper RuntimeBinding symbols for bounded source refresh"
  fi
  [[ -z "$priority_symbols" || "$priority_symbols" =~ ^[A-Z0-9_.-]+(,[A-Z0-9_.-]+)*$ ]] \
    || error "resolved active paper RuntimeBinding symbols are malformed"
  export SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="$priority_symbols"
  if [[ -n "$priority_symbols" ]]; then
    info "bounded source refresh prioritizing active paper symbols: ${priority_symbols}"
  else
    info "bounded source refresh found no active paper Taiwan market symbols"
  fi
}

verify_bounded_source_refresh_readback() {
  local deploy_started_at="$1"
  local scheduler_container_id=""
  local projector_container_id=""
  local evidence_dir=""

  case ",${PANTHEON_DEV_COMPOSE_PROFILES:-}," in
    *,source-ingest-scheduler,*) ;;
    *) return 0 ;;
  esac

  scheduler_container_id="$(wait_for_bounded_source_refresh_service source-ingest-scheduler)" \
    || return 1
  projector_container_id="$(wait_for_bounded_source_refresh_service source-ingest-agora-projector)" \
    || return 1
  evidence_dir="$(mktemp -d)"
  curl -fsS --get \
    --data-urlencode "connector_id=${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" \
    "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/api/source-ingest/receipts" \
    -o "${evidence_dir}/receipts.json" \
    || { rm -rf "${evidence_dir}"; return 1; }
  curl -fsS "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/api/source-ingest/controller/readback" \
    -o "${evidence_dir}/readback.json" \
    || { rm -rf "${evidence_dir}"; return 1; }
  docker cp \
    "${projector_container_id}:/data/bff/agora_watchlist.json" \
    "${evidence_dir}/agora_watchlist.json" \
    || { rm -rf "${evidence_dir}"; return 1; }
  docker logs "${scheduler_container_id}" > "${evidence_dir}/scheduler.log" 2>&1 || true

  local finmind_records_file=""
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" == "tw-finmind-broker-daily-report" ]]; then
    finmind_records_file="$(mktemp)"
    fetch_finmind_source_records "${finmind_records_file}" "${deploy_started_at}" || { rm -f "${finmind_records_file}"; finmind_records_file=""; }
  fi
  BOUNDED_REFRESH_READBACK_OUTCOME_JSON=""
  local readback_verdict_file="" readback_err_file="" readback_py_rc=0
  readback_verdict_file="$(mktemp)"
  readback_err_file="$(mktemp)"
  if ! FINMIND_SOURCE_RECORDS_PATH="${finmind_records_file}" \
    SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at:-${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-}}" \
    BOUNDED_REFRESH_VERDICT_PATH="${readback_verdict_file}" \
    BOUNDED_REFRESH_PENDING_OLDER_SESSION="${BOUNDED_REFRESH_PENDING_OLDER_SESSION:-false}" \
    BOUNDED_REFRESH_PENDING_RUN_DATE="${BOUNDED_REFRESH_PENDING_RUN_DATE:-}" \
    BOUNDED_REFRESH_PENDING_FRONTIER_ID="${BOUNDED_REFRESH_PENDING_FRONTIER_ID:-}" \
    BOUNDED_REFRESH_SELECTED_FRONTIER_IDS="${BOUNDED_REFRESH_SELECTED_FRONTIER_IDS:-}" \
    BOUNDED_REFRESH_SELECTED_RUN_DATE="${BOUNDED_REFRESH_SELECTED_RUN_DATE:-}" \
    BOUNDED_REFRESH_SCHEDULER_LOG_PATH="${evidence_dir}/scheduler.log" \
    BOUNDED_REFRESH_PREFLIGHT_REASON="${BOUNDED_REFRESH_PREFLIGHT_REASON:-}" \
    BOUNDED_REFRESH_PREFLIGHT_SESSION_DATE="${BOUNDED_REFRESH_PREFLIGHT_SESSION_DATE:-}" \
    BOUNDED_REFRESH_PREFLIGHT_SOURCE_ID="${BOUNDED_REFRESH_PREFLIGHT_SOURCE_ID:-}" \
    TW_REFRESH_SHARED_HELPERS_PY="$(emit_taiwan_refresh_shared_helpers)" \
    python3 - \
    "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" \
    "${deploy_started_at}" \
    "${evidence_dir}/receipts.json" \
    "${evidence_dir}/readback.json" \
    "${evidence_dir}/agora_watchlist.json" \
    "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" \
    "${SOURCE_INGEST_BOUNDED_DATASET:-}" 2>"${readback_err_file}" <<'PY'
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from services.execution.market_snapshot_admission import (
evaluate_taiwan_market_freshness,
is_taiwan_symbol,
)
exec(
compile(
os.environ["TW_REFRESH_SHARED_HELPERS_PY"],
"<deploy_nonprod_vm.sh:SHARED_TW_REFRESH_HELPERS>",
"exec",
),
globals(),
)
def load(path):
 return json.loads(Path(path).read_text(encoding="utf-8"))
def timestamp(value):
 parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
 if parsed.tzinfo is None:
  parsed = parsed.replace(tzinfo=timezone.utc)
 return parsed.astimezone(timezone.utc)
connector_id, deploy_started_at, receipts_path, readback_path, projection_path, priority_csv = sys.argv[1:7]
bounded_dataset = (
sys.argv[7] if len(sys.argv) > 7 else os.environ.get("SOURCE_INGEST_BOUNDED_DATASET", "")
).strip()
expected_dataset = bounded_dataset or (
"taifex_ssf_contracts" if connector_id == "tw-taifex-futures-options-chip" else ""
)
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
profile = TW_CHIP_REFRESH_PROFILES.get(connector_id)
is_company_profile = profile is not None and bool(profile.get("company_profile"))
if profile is not None and expected_dataset != profile["dataset"]:
 raise SystemExit(
 f"bounded chip dataset is outside the governed profile: "
 f"connector={connector_id!r} actual={expected_dataset!r} != expected={profile['dataset']!r}"
 )
started = timestamp(deploy_started_at)
_sel_raw = os.environ.get("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT", "").strip()
if _sel_raw:
 try:
  _sel_dt = datetime.fromisoformat(_sel_raw.replace("Z", "+00:00"))
 except ValueError as exc:
  raise SystemExit(f"invalid SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT: {_sel_raw!r}") from exc
 if _sel_dt.tzinfo is None or _sel_dt.utcoffset() is None:
  raise SystemExit(f"SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT must be timezone-aware: {_sel_raw!r}")
 session_now = _sel_dt.astimezone(timezone.utc)
 if session_now > started:
  raise SystemExit(f"SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT {_sel_raw!r} exceeds deploy_started_at {deploy_started_at!r}")
else:
 session_now = started
receipts = load(receipts_path).get("receipts") or []
candidates = [
receipt
for receipt in receipts
if (
isinstance(receipt, dict)
and receipt.get("connector_id") == connector_id
and receipt.get("status") == "completed"
and receipt.get("typed_failure") is None
and receipt.get("source_timestamp")
and receipt.get("source_timestamp_status") == "valid"
and timestamp(receipt.get("finished_at") or receipt.get("created_at")) >= started
)
]
if not candidates:
 raise SystemExit(
 f"bounded source refresh produced no new successful source-time-valid receipt: "
 f"connector={connector_id!r} deploy_started_at={started.isoformat()!r} total_receipts={len(receipts)}"
 )
receipt = max(candidates, key=lambda item: timestamp(item.get("finished_at") or item.get("created_at")))
run_id = str(receipt["ingest_run_id"])
readback_doc = load(readback_path)
connectors = readback_doc.get("connectors") or []
connector = next(
(item for item in connectors if isinstance(item, dict) and item.get("connector_id") == connector_id),
None,
)
if connector is None:
 present_ids = [item.get("connector_id") for item in connectors if isinstance(item, dict)]
 raise SystemExit(
 f"bounded source refresh connector is absent from controller readback: "
 f"expected={connector_id!r} present={present_ids!r}"
 )
freshness = connector.get("freshness") if isinstance(connector.get("freshness"), dict) else {}
latest_receipt = freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), dict) else {}
latest_record = connector.get("latest_source_record") if isinstance(connector.get("latest_source_record"), dict) else {}
provenance = latest_record.get("provenance") if isinstance(latest_record.get("provenance"), dict) else {}
record_metadata = latest_record.get("metadata") if isinstance(latest_record.get("metadata"), dict) else {}
source_id = str(latest_record.get("source_id") or "")
if latest_receipt.get("ingest_run_id") != run_id:
 raise SystemExit(
 f"controller freshness does not bind the new ingest receipt: "
 f"latest_receipt.ingest_run_id={latest_receipt.get('ingest_run_id')!r} != expected_run_id={run_id!r}"
 )
if freshness.get("source_timestamp_status") != "valid":
 raise SystemExit(
 f"controller freshness does not report valid provider source time: "
 f"source_timestamp_status={freshness.get('source_timestamp_status')!r} != 'valid'"
 )
if (provenance.get("source_ingest_run_id") != run_id and not is_company_profile) or not source_id:
 raise SystemExit(
 f"controller source record does not bind the new ingest run: "
 f"provenance.source_ingest_run_id={provenance.get('source_ingest_run_id')!r} expected_run_id={run_id!r} source_id={source_id!r}"
 )
import re as _re_id
_sel_fids={x.strip() for x in os.environ.get("BOUNDED_REFRESH_SELECTED_FRONTIER_IDS","").split(",") if x.strip()}
_rec_fid=str(receipt.get("frontier_id") or "").strip()
if _sel_fids and _rec_fid and _rec_fid not in _sel_fids:raise SystemExit(f"frontier_id {_rec_fid!r} not in {sorted(_sel_fids)!r}")
_sel_rd=os.environ.get("BOUNDED_REFRESH_SELECTED_RUN_DATE","").strip()
if _sel_rd:
 if not _re_id.fullmatch(r"\d{4}-\d{2}-\d{2}",_sel_rd):raise SystemExit(f"bad selected run_date {_sel_rd!r}")
 date.fromisoformat(_sel_rd)
_job_rd=str((record_metadata.get("ingest_job") or {}).get("run_date") or "").strip()
if _sel_rd and _job_rd and _job_rd!=_sel_rd:raise SystemExit(f"ingest_job.run_date {_job_rd!r}!={_sel_rd!r}")
_sched_rids,_seen_fids,_bound=set(),set(),{}
_slog=os.environ.get("BOUNDED_REFRESH_SCHEDULER_LOG_PATH","").strip()
if _slog and Path(_slog).is_file():
 for _ln in Path(_slog).read_text(encoding="utf-8",errors="replace").splitlines():
  _ln=_ln.strip()
  if not(_ln[:1]=="{" and _ln[-1:]=="}"):continue
  try:_td=json.loads(_ln)
  except ValueError:continue
  if not isinstance(_td,dict) or not("ran_frontier_runs" in _td or "ran_ingest_run_ids" in _td):continue
  for _e in _td.get("ran_frontier_runs") or []:
   if not isinstance(_e,dict) or str(_e.get("connector_id") or "").strip()!=connector_id:continue
   _ef,_er,_ei=str(_e.get("frontier_id") or "").strip(),str(_e.get("run_date") or "").strip(),str(_e.get("ingest_run_id") or "").strip()
   if not _ef or not _ei:raise SystemExit(f"bad ran_frontier_runs {_e!r}")
   if _sel_fids and _ef not in _sel_fids:raise SystemExit(f"frontier_id {_ef!r} not in {sorted(_sel_fids)!r}")
   if _sel_rd and _er!=_sel_rd:raise SystemExit(f"run_date {_er!r}!={_sel_rd!r}")
   if _bound.setdefault(_ei,(_ef,_er))!=(_ef,_er):raise SystemExit(f"run {_ei!r} has two frontiers")
   _seen_fids.add(_ef);_sched_rids.add(_ei)
  if not(_sel_fids or _sel_rd):_sched_rids|={str(x).strip() for x in _td.get("ran_ingest_run_ids") or [] if str(x or "").strip()}
if(_sel_fids or _sel_rd) and not _seen_fids:raise SystemExit("no ran_frontier_runs for selected frontier")
if not(_sel_fids<=_seen_fids):raise SystemExit(f"missed frontiers {sorted(_sel_fids-_seen_fids)!r}")
if _sched_rids:
 _cids={str(c.get("ingest_run_id") or "").strip() for c in candidates}
 if run_id not in _sched_rids:raise SystemExit(f"run_id {run_id!r} not in scheduled {sorted(_sched_rids)!r}")
 if _sched_rids-_cids:raise SystemExit(f"missing receipts {sorted(_sched_rids-_cids)!r}")
 for _c in candidates:
  _b,_cf=_bound.get(str(_c.get("ingest_run_id"))),_c.get("frontier_id")
  if _b and _cf and _cf!=_b[0]:raise SystemExit(f"receipt frontier {_cf!r}!={_b[0]!r}")
actual_dataset = str(provenance.get("dataset") or record_metadata.get("dataset") or "").strip()
if expected_dataset and (profile is not None or connector_id == "tw-taifex-futures-options-chip" or actual_dataset):
 if actual_dataset != expected_dataset:
  raise SystemExit(
  f"controller source record dataset mismatch for {connector_id}: "
  f"{actual_dataset!r} != {expected_dataset!r}"
  )
chip_verdict = None
pending_drain_verdict = None
if profile is not None:
 expected_schema = profile["schema_hash"]
 actual_schema = provenance.get("schema_hash") or record_metadata.get("schema_hash")
 if actual_schema != expected_schema:
  raise SystemExit(
  f"bounded chip schema mismatch: connector={connector_id!r} actual={actual_schema!r} != expected={expected_schema!r}"
  )
 if profile["base"] == "tw-finmind-fundamentals":
  allowed_prefixes = (f"finmind:{expected_dataset}:", f"tw-official:{expected_dataset}:")
  expected_prefix = allowed_prefixes[0]
 else:
  prefix = "tw-taifex" if profile["base"] == "tw-taifex-futures-options-chip" else "tw-official"
  expected_prefix = f"{prefix}:{expected_dataset}:"
  allowed_prefixes = (expected_prefix,)
 if not source_id.startswith(allowed_prefixes):
  raise SystemExit(
  f"bounded chip source identity does not bind the dataset: "
  f"source_id={source_id!r} expected_prefix={expected_prefix!r}"
  )
 if profile.get("venues") and record_metadata.get("venue") not in profile["venues"]:
  raise SystemExit(
  f"bounded chip venue is outside the governed profile: "
  f"venue={record_metadata.get('venue')!r} allowed={profile['venues']!r}"
  )
 row = record_metadata.get("normalized_row") if isinstance(record_metadata.get("normalized_row"), dict) else {}
 from datetime import time as _time, timedelta
 from services.source_ingestion.chip_publication_schedule import (
 CHIP_PUBLICATION_SCHEDULES,
 evaluate_chip_provider_session,
 expected_finmind_fundamental_period_ends,
 latest_published_chip_session,
 )
 from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
 _is_dl = connector_id in CHIP_PUBLICATION_SCHEDULES and CHIP_PUBLICATION_SCHEDULES[connector_id].body_date_field is None
 def _is_session_day(day):
  cal = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day.isoformat())
  if _is_dl and cal is None:
   raise SystemExit(f"bounded dateless chip readback for {connector_id} lacks governed calendar evidence for {day.isoformat()}")
  return is_governed_cal_session(day, cal)
 _is_session_day.authoritative_weekends = True
 record_session_date, session_err = derive_chip_record_provider_session(
 connector_id,
 record_metadata,
 provenance,
 latest_receipt,
 freshness,
 is_session_day=_is_session_day,
 )
 record_date = record_session_date.isoformat() if record_session_date is not None else ""
 if connector_id in CHIP_PUBLICATION_SCHEDULES:
  if record_session_date is None:
   raise SystemExit(session_err)
  chip_verdict = evaluate_chip_provider_session(
  connector_id,
  provider_session=record_date,
  now=session_now,
  is_session_day=_is_session_day,
  )
  verdict_path = os.environ.get("BOUNDED_REFRESH_VERDICT_PATH", "").strip()
  if verdict_path and chip_verdict.status in {"not_yet_published", "provider_publication_late", "future_session"}:
   Path(verdict_path).write_text(
   json.dumps(chip_verdict.to_dict(), sort_keys=True) + "\n",
   encoding="utf-8",
   )
  if chip_verdict.is_failure:
   raise SystemExit(chip_verdict.detail)
  if "normalized_count" in receipt and "normalized_count" in latest_receipt and receipt["normalized_count"] != latest_receipt["normalized_count"]:
   raise SystemExit(f"chip normalized_count mismatch for {connector_id}: {receipt['normalized_count']!r} != {latest_receipt['normalized_count']!r}")
  eff_count = receipt["normalized_count"] if "normalized_count" in receipt else latest_receipt.get("normalized_count")
  if type(eff_count) is not int or eff_count < 1:
   raise SystemExit(f"bounded chip run for {connector_id} has invalid normalized_count={eff_count!r}")
  coverage = (
  chip_row_coverage_outcome(
  connector_id,
  record_metadata,
  eff_count,
  record_session_date,
  record_session_date if chip_verdict.status == "published_early" else chip_verdict.expected_session,
  )
  if chip_verdict.status in {"published", "published_early"}
  else None
  )
  if coverage is not None:
   print("chip_coverage " + json.dumps(coverage, sort_keys=True))
   if coverage["is_failure"] or coverage["status"] != "complete":
    raise SystemExit(f"{coverage['status']}: {coverage['detail']}")
 elif is_company_profile:
  pass  # not a trading session; an unchanged venue keeps its stored record, the receipt above binds this run
 elif profile["base"] == "tw-finmind-fundamentals":
  from services.source_ingestion.connectors.finmind_taiwan import (
  latest_published_broker_session,
  )
  expected_session = latest_published_broker_session(session_now, is_session_day=_is_session_day)
  expected_period_ends = tuple(
  d.isoformat() for d in expected_finmind_fundamental_period_ends(expected_dataset, expected_session)
  )
  run_session_raw = (
  record_metadata.get("as_of_date")
  or (record_metadata.get("ingest_job") or {}).get("run_date")
  or (record_metadata.get("refresh_coverage") or {}).get("window_end")
  or provenance.get("trade_date")
  )
  run_session = str(run_session_raw or "").strip()[:10]
  pf_id = os.environ.get("BOUNDED_REFRESH_PENDING_FRONTIER_ID", "").strip()
  rf_id = str(receipt.get("frontier_id") or "").strip()
  if pf_id and rf_id and rf_id != pf_id:
   raise SystemExit(f"bounded FinMind fundamentals receipt frontier_id {rf_id!r} != pending frontier_id {pf_id!r} for {connector_id}")
  bmap = readback_doc.get("frontier_backlog_by_connector")
  b_ok, rem_bl = isinstance(bmap, dict), None
  if b_ok:
   raw_bl = bmap.get(connector_id)
   if raw_bl is None: rem_bl = 0
   elif isinstance(raw_bl, bool): b_ok = False
   else:
    try: rem_bl = int(raw_bl)
    except (TypeError, ValueError): b_ok = False
  if (os.environ.get("BOUNDED_REFRESH_PENDING_OLDER_SESSION", "").strip().lower() == "true"
  and connector_id in ("tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements")
  and expected_dataset in ("tw_monthly_revenue", "tw_financial_statement")):
   pr_raw = os.environ.get("BOUNDED_REFRESH_PENDING_RUN_DATE", "").strip()[:10]
   try: pr_day = date.fromisoformat(pr_raw)
   except ValueError as exc: raise SystemExit(f"invalid pending frontier run_date {pr_raw!r} for {connector_id}") from exc
   if pr_day >= expected_session:
    raise SystemExit(f"pending frontier run_date {pr_raw!r} is not older than expected session {expected_session.isoformat()!r} for {connector_id}")
   if run_session != pr_raw:
    raise SystemExit(f"bounded FinMind fundamentals drained pending session {run_session!r} != pending frontier run_date {pr_raw!r} for {connector_id}")
   p_ends = tuple(d.isoformat() for d in expected_finmind_fundamental_period_ends(expected_dataset, pr_day))
   if record_date not in p_ends:
    raise SystemExit(f"bounded FinMind fundamentals drained pending period_end {record_date!r} not in expected {p_ends!r} for pending session {pr_raw!r} ({connector_id})")
   pf_rsn = os.environ.get("BOUNDED_REFRESH_PREFLIGHT_REASON", "").strip()
   pf_day = os.environ.get("BOUNDED_REFRESH_PREFLIGHT_SESSION_DATE", "").strip()[:10]
   pf_src = os.environ.get("BOUNDED_REFRESH_PREFLIGHT_SOURCE_ID", "").strip()
   cur_fresh = pf_rsn == "pending_frontier_page" and pf_day == expected_session.isoformat() and bool(pf_src) and record_date in expected_period_ends
   vp = os.environ.get("BOUNDED_REFRESH_VERDICT_PATH", "").strip()
   v = dict(connector_id=connector_id, dataset=expected_dataset, drained_frontier_id=pf_id or None, drained_run_date=pr_raw, expected_session=expected_session.isoformat(), preflight_source_id=pf_src, current_period_already_fresh=cur_fresh, pending_page_drained=True, remaining_frontier_backlog=rem_bl, ingest_run_id=run_id, source_id=source_id)
   if cur_fresh and b_ok and rem_bl == 0:
    pending_drain_verdict = {**v, "status": "completed", "reason": "older_pending_page_drained_current_period_already_fresh"}
    if vp: Path(vp).write_text(json.dumps(pending_drain_verdict, sort_keys=True) + "\n", encoding="utf-8")
   else:
    if not b_ok: fr, fd = "older_pending_page_drained_backlog_unverified", f"post-run frontier_backlog_by_connector missing or invalid for {connector_id}"
    elif rem_bl != 0: fr, fd = "older_pending_page_drained_backlog_remaining", f"older pending page drained for {connector_id} but remaining_frontier_backlog={rem_bl} != 0"
    elif record_date not in expected_period_ends: fr, fd = "older_pending_page_drained_prior_period_current_session_incomplete", f"older pending page drained prior period_end {record_date!r} not in current expected {expected_period_ends!r} for {connector_id}; current session {expected_session.isoformat()!r} incomplete"
    else: fr, fd = "older_pending_page_drained_current_session_incomplete", f"older pending page drained for {connector_id} without verified fresh proof for current session {expected_session.isoformat()!r} (preflight_reason={pf_rsn!r}, preflight_session_date={pf_day!r})"
    if vp: Path(vp).write_text(json.dumps({**v, "status": "failed", "reason": fr, "preflight_reason": pf_rsn, "preflight_session_date": pf_day}, sort_keys=True) + "\n", encoding="utf-8")
    raise SystemExit(fd)
  else:
   if run_session and run_session != expected_session.isoformat():
    raise SystemExit(f"bounded FinMind fundamentals session {run_session!r} != requested session {expected_session.isoformat()!r} for {connector_id}")
   if expected_dataset == "tw_valuation_bwibbu":
    eff = record_date or run_session
    if eff != expected_session.isoformat():
     raise SystemExit(f"bounded FinMind fundamentals session {eff!r} != requested session {expected_session.isoformat()!r} for {connector_id}")
   elif record_date not in expected_period_ends:
    raise SystemExit(f"bounded FinMind fundamentals period_end {record_date!r} not in expected {expected_period_ends!r} for session {expected_session.isoformat()!r} ({connector_id})")
   if pf_id and connector_id in ("tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements") and (not b_ok or rem_bl != 0):
    raise SystemExit(f"bounded FinMind fundamentals same-session pending drain left unresolved backlog ({rem_bl!r}) for {connector_id}")
 else:
  taipei = session_now.astimezone(timezone(timedelta(hours=8)))
  cursor = taipei.date() if taipei.time() >= _time(13, 30) else taipei.date() - timedelta(days=1)
  for _ in range(20):
   if _is_session_day(cursor):
    break
   cursor -= timedelta(days=1)
  if record_date != cursor.isoformat():
   raise SystemExit(f"bounded chip provider session {record_date!r} != requested {cursor.isoformat()!r}")
if connector_id == "tw-taifex-futures-options-chip":
 req_ds = expected_dataset or "taifex_ssf_contracts"
 expected_source_prefix = f"tw-taifex:{req_ds}:"
 if not source_id.startswith(expected_source_prefix):
  raise SystemExit(
  f"controller source record {source_id!r} does not bind dataset {req_ds!r}"
  )
 schema_hash = str(provenance.get("schema_hash") or record_metadata.get("schema_hash") or "").strip()
 if req_ds == "taifex_ssf_contracts" and schema_hash != "tw_taifex_ssf_contracts.v1":
  raise SystemExit(
  f"controller source record schema_hash mismatch for {req_ds}: {schema_hash!r}"
  )
 if req_ds == "taifex_ssf_contracts":
  from services.source_ingestion.chip_publication_schedule import evaluate_chip_provider_session
  from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as _is_ssf_session_day
  _record_session, _record_err = derive_chip_record_provider_session(
  connector_id, record_metadata, provenance, latest_receipt, freshness, is_session_day=_is_ssf_session_day
  )
  if _record_session is None:
   raise SystemExit(_record_err)
  _record_date = _record_session.isoformat()
  chip_verdict = evaluate_chip_provider_session(
  connector_id,
  provider_session=_record_date,
  now=session_now,
  is_session_day=_is_ssf_session_day,
  )
  verdict_path = os.environ.get("BOUNDED_REFRESH_VERDICT_PATH", "").strip()
  if verdict_path and chip_verdict.status in {"not_yet_published", "provider_publication_late", "future_session"}:
   Path(verdict_path).write_text(
   json.dumps(chip_verdict.to_dict(), sort_keys=True) + "\n",
   encoding="utf-8",
   )
  if chip_verdict.is_failure:
   raise SystemExit(chip_verdict.detail)
  if "normalized_count" in receipt and "normalized_count" in latest_receipt and receipt["normalized_count"] != latest_receipt["normalized_count"]: raise SystemExit(f"SSF normalized_count mismatch: {receipt['normalized_count']!r}!={latest_receipt['normalized_count']!r}")
  _scope_error = chip_ssf_scope_error(record_metadata, priority_csv.split(","), {**latest_receipt, "normalized_count": receipt["normalized_count"]} if "normalized_count" in receipt else latest_receipt, provenance, _record_session, source_id)
  if _scope_error:
   raise SystemExit(_scope_error)
if chip_verdict is not None and chip_verdict.status in {"published", "published_early"}:
 _stored = receipt["normalized_count"] if "normalized_count" in receipt else latest_receipt.get("normalized_count")
 _storage_error = chip_receipt_storage_error(connector_id, expected_dataset, receipts, run_id, chip_verdict.provider_session, _stored, record_metadata, freshness.get("latest_run"))
 if _storage_error:
  raise SystemExit(_storage_error)
projection = load(projection_path)
rows = projection.values() if isinstance(projection, dict) else []
projected = next(
(
row
for row in rows
if (
isinstance(row, dict)
and row.get("connectorId") == connector_id
and row.get("ingestRunId") == run_id
and row.get("sourceId") == source_id
)
),
None,
)
if projected is None and connector_id == "tw-twse-tpex-official-market":
 raise SystemExit(
 f"Agora projection does not bind the new receipt/run/source: "
 f"connector={connector_id!r} expected_run={run_id!r} expected_source={source_id!r}"
 )
if projected is not None:
 projected_freshness = projected.get("freshness") if isinstance(projected.get("freshness"), dict) else {}
 if (
 not projected.get("asOf")
 or projected_freshness.get("sourceTimestamp") != projected.get("asOf")
 or projected_freshness.get("sourceTimeStatus") != "valid"
 or projected_freshness.get("status") not in {"fresh", "stale"}
 or not isinstance(projected_freshness.get("stale"), bool)
 ):
  raise SystemExit(
  f"Agora projection is missing explicit source-time/freshness truth: "
  f"asOf={projected.get('asOf')!r} freshness={projected_freshness!r}"
  )
else:
 projected_freshness = {"status": str(freshness.get("status") or "fresh")}
if connector_id == "tw-finmind-broker-daily-report":
 run_ids = {
 str(item["ingest_run_id"])
 for item in candidates
 if item.get("ingest_run_id")
 }
 if _sched_rids:
  run_ids &= _sched_rids
 expected_symbols = [item for item in priority_csv.split(",") if item.strip()]
 if not expected_symbols:
  raise SystemExit("FinMind coverage check requires the resolved active symbols")
 records_path = os.environ.get("FINMIND_SOURCE_RECORDS_PATH", "").strip()
 try:
  if not records_path:
   raise RuntimeError("authenticated source-records readback unavailable")
  all_records = json.loads(Path(records_path).read_text(encoding="utf-8")).get("source_records") or []
 except Exception as exc:
  raise SystemExit(f"FinMind coverage readback failed: {exc}") from exc
 from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as _is_fm_day
 from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
 _fm_expected_session = (
 os.environ.get("SOURCE_INGEST_BOUNDED_TRADE_DATE", "").strip()[:10]
 or latest_published_broker_session(session_now, is_session_day=_is_fm_day).isoformat()
 )
 seen, missing_syms, covered_syms, _ = finmind_coverage(
 all_records,
 expected_symbols,
 accept=lambda rec: rec.get("connector_id") == connector_id
 and finmind_record_run_id(rec) in run_ids,
 expected_date=_fm_expected_session,
 )
 if not seen or missing_syms:
  raise SystemExit(
  "FinMind bounded refresh status=partial: "
  f"covered={covered_syms} missing={missing_syms}; not accepted as fresh"
  )
def canonical_taiwan_symbol(value):
 symbol, suffix = value.upper().rsplit(".", 1)
 if suffix in {"TW", "TWSE"}:
  return f"{symbol}.TWSE"
 if suffix in {"TWO", "TPEX"}:
  return f"{symbol}.TPEX"
 raise SystemExit(f"unsupported active Taiwan paper symbol: {value}")
spot_symbols = [item for item in priority_csv.split(",") if item] if connector_id == "tw-twse-tpex-official-market" else []
for requested_symbol in spot_symbols:
 url = (
 "http://127.0.0.1:18097/api/source-ingest/snapshots/latest?symbol="
 + urllib.parse.quote(requested_symbol, safe="")
 )
 try:
  with urllib.request.urlopen(url, timeout=5) as response:
   snapshot = json.loads(response.read().decode("utf-8"))
 except Exception as exc:
  raise SystemExit(
  f"active paper snapshot is unavailable for {requested_symbol}: {exc}"
  ) from exc
 execution_symbol = requested_symbol.upper()
 canonical_symbol = canonical_taiwan_symbol(execution_symbol)
 if snapshot.get("symbol") != execution_symbol:
  raise SystemExit(
  f"active paper snapshot identity mismatch for {requested_symbol}: "
  f"{snapshot.get('symbol')!r} != {execution_symbol!r}"
  )
 closes = snapshot.get("closes")
 if (
 not isinstance(closes, list)
 or len(closes) < 2
 or any(
 isinstance(close, bool)
 or not isinstance(close, (int, float))
 or not math.isfinite(float(close))
 or float(close) <= 0
 for close in closes
 )
 ):
  raise SystemExit(
  f"active paper snapshot requires at least two finite official closes "
  f"for {requested_symbol}: closes={closes!r}"
  )
 event_time = timestamp(snapshot.get("event_time"))
 now_dt = datetime.now(timezone.utc)
 age_seconds = (now_dt - event_time).total_seconds()
 if age_seconds < 0:
  raise SystemExit(
  f"active paper snapshot event_time is in the future for {requested_symbol}: "
  f"event_time={snapshot.get('event_time')} age_seconds={age_seconds:.6f}"
  )
 lineage = snapshot.get("lineage") if isinstance(snapshot.get("lineage"), dict) else {}
 connector_ids = lineage.get("connector_ids") if isinstance(lineage.get("connector_ids"), list) else []
 source_ids = lineage.get("source_ids") if isinstance(lineage.get("source_ids"), list) else []
 source_venue = "TWSE" if canonical_symbol.endswith(".TWSE") else "TPEx"
 expected_prefix = f"tw-official:tw_price_daily:{source_venue}:"
 if connector_id not in connector_ids or not any(str(source_id).startswith(expected_prefix) for source_id in source_ids):
  raise SystemExit(f"active paper snapshot lacks official exchange lineage for {requested_symbol}")
 if is_taiwan_symbol(canonical_symbol):
  observed_at_raw = snapshot.get("observed_at")
  refresh_dt = timestamp(observed_at_raw) if observed_at_raw else None
  ev = snapshot.get("calendar_evidence")
  if ev is None and isinstance(lineage, dict):
   ev = lineage.get("calendar_evidence")
  tw_ok, tw_reason, tw_detail = evaluate_taiwan_market_freshness(
  event_time_dt=event_time,
  now_dt=now_dt,
  refresh_receipt_dt=refresh_dt,
  lineage=lineage,
  max_refresh_age_seconds=86400,
  calendar_evidence=ev,
  )
  if not tw_ok:
   raise SystemExit(
   f"active paper snapshot failed Taiwan market-session freshness for "
   f"{requested_symbol}: {tw_reason} {tw_detail}"
   )
 elif age_seconds > 86400:
  raise SystemExit(
  f"active paper snapshot is outside 24h for {requested_symbol}: "
  f"event_time={snapshot.get('event_time')} age_seconds={int(age_seconds)}"
  )
 print(
 "active paper snapshot accepted "
 f"execution={execution_symbol} official={canonical_symbol} "
 f"event_time={snapshot.get('event_time')} closes={len(closes)} "
 f"snapshot={snapshot.get('snapshot_id')}"
 )
if chip_verdict is not None and chip_verdict.status == "not_yet_published":
 print(chip_verdict.detail, file=sys.stderr)
 print("::notice::" + chip_verdict.detail)
 raise SystemExit(0)
if pending_drain_verdict is not None:
 print(
 "bounded source refresh drained older pending page within 1-page cap; current period verified fresh "
 f"connector={connector_id} run={run_id} drained_run_date={pending_drain_verdict['drained_run_date']} "
 f"expected_session={pending_drain_verdict['expected_session']} "
 f"remaining_backlog={pending_drain_verdict['remaining_frontier_backlog']}"
 )
 raise SystemExit(0)
print(
"bounded source refresh accepted "
f"connector={connector_id} run={run_id} source={source_id} "
f"freshness={projected_freshness['status']}"
)
PY
  then
    readback_py_rc=1
  fi
  if [[ -s "${readback_verdict_file}" ]]; then
    BOUNDED_REFRESH_READBACK_OUTCOME_JSON="$(cat "${readback_verdict_file}")"
  fi
  if [[ -s "${readback_err_file}" ]]; then
    cat "${readback_err_file}" >&2
    if [[ -n "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}" ]]; then
      redact_bounded_refresh_log < "${readback_err_file}" >> "${BOUNDED_REFRESH_CAPTURED_LOG_FILE}" || true
    fi
  fi
  if (( readback_py_rc != 0 )); then
    local readback_err_msg=""
    if [[ -s "${readback_err_file}" ]]; then
      readback_err_msg="$(tr '\n' ' ' < "${readback_err_file}" | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//')"
    fi
    rm -rf "${evidence_dir}"
    rm -f "${readback_verdict_file}" "${readback_err_file}"
    [[ -z "${finmind_records_file}" ]] || rm -f "${finmind_records_file}"
    if [[ -n "${readback_err_msg}" ]]; then
      LAST_REMOTE_DEPLOY_ERROR="bounded_source_refresh_readback_failed: ${readback_err_msg}"
      echo "[remote-deploy] ERROR: ${LAST_REMOTE_DEPLOY_ERROR}" >&2
    else
      LAST_REMOTE_DEPLOY_ERROR="bounded_source_refresh_readback_failed"
    fi
    return 1
  fi
  rm -rf "${evidence_dir}"
  rm -f "${readback_verdict_file}" "${readback_err_file}"
  [[ -z "${finmind_records_file}" ]] || rm -f "${finmind_records_file}"
  info "bounded source refresh services exited zero and receipt/projection readback advanced"
}

ensure_dev_caddy_ingress() (
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" ]]; then
    return
  fi

  local bff_host="${PANTHEON_DEV_BFF_PUBLIC_HOST}"
  local fe_host="${PANTHEON_DEV_FE_PUBLIC_HOST}"
  local fe_root="${PANTHEON_DEV_FE_STATIC_ROOT}"
  local template="deploy/caddy/dev.Caddyfile.tmpl"
  local rendered

  [[ "$bff_host" =~ ^[A-Za-z0-9.-]+$ ]] \
    || error "invalid dev BFF public host: ${bff_host}"
  [[ "$fe_host" =~ ^[A-Za-z0-9.-]+$ ]] \
    || error "invalid dev FE public host: ${fe_host}"
  [[ "$fe_root" =~ ^/[A-Za-z0-9._/-]+$ ]] \
    || error "invalid dev FE static root: ${fe_root}"
  [[ -f "$template" && ! -L "$template" ]] \
    || error "versioned dev Caddy template is missing or unsafe: ${template}"

  if ! command -v caddy >/dev/null 2>&1; then
    info "installing Caddy for dev HTTPS ingress"
    sudo -n apt-get update
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y caddy
  fi

  rendered="$(mktemp)"
  trap 'rm -f "$rendered"' EXIT
  sed \
    -e "s|__BFF_HOST__|${bff_host}|g" \
    -e "s|__FE_HOST__|${fe_host}|g" \
    -e "s|__FE_ROOT__|${fe_root}|g" \
    "$template" >"$rendered"
  sudo -n install -o root -g root -m 0644 "$rendered" /etc/caddy/Caddyfile
  sudo -n caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
  sudo -n systemctl enable --now caddy
  sudo -n systemctl reload caddy
  curl_with_retry "https://${bff_host}/health" 12 5 \
    || error "dev BFF HTTPS ingress did not become healthy: ${bff_host}"
  info "dev Caddy HTTPS ingress verified: ${bff_host}"
)

emit_taiwan_refresh_shared_helpers() {
  cat <<'SHARED_TW_REFRESH_HELPERS_PY'
# --- BEGIN_SHARED_TW_REFRESH_HELPERS ---
from datetime import date as _sd, datetime as _sdt, timedelta as _std, timezone as _stz
from services.source_ingestion.chip_publication_schedule import (
CHIP_PUBLICATION_SCHEDULES as _SCHEDS,
latest_published_chip_session as _slpcs,
)
CHIP_RECORD_DATE_FIELDS = ("metadata.date", "metadata.normalized_row.date", "provenance.trade_date")
CHIP_RECORD_EVENT_TIME_FIELDS = (
"provenance.event_time", "metadata.event_time", "provenance.available_time",
"metadata.available_time", "latest_receipt.source_timestamp", "freshness.source_timestamp",
)
def is_governed_cal_session(d, cal):
 s = d.isoformat()
 if isinstance(cal, dict):
  if s in (cal.get("holidays") or {}): return False
  td = cal.get("trading_days")
  if td:
   if s in {str(x)[:10] for x in td if str(x).strip()}: return True
   cs, ce = str(cal.get("coverage_start") or "")[:10], str(cal.get("coverage_end") or "")[:10]
   if cs and ce and cs <= s <= ce: return False
 return d.weekday() < 5
def derive_chip_record_provider_session(connector_id, metadata, provenance, latest_receipt=None, freshness=None, *, is_session_day):
 import re as _sre
 d, s = (lambda x: x if isinstance(x, dict) else {}), (lambda v: "" if v is None else str(v).strip())
 m, p, r, f = d(metadata), d(provenance), d(latest_receipt), d(freshness)
 row, sc, tz8 = d(m.get("normalized_row")), _SCHEDS.get(connector_id), _stz(_std(hours=8))
 dl = sc is not None and sc.body_date_field is None
 is_fm_br = connector_id == "tw-finmind-broker-daily-report"
 w = f"bounded chip record for {connector_id} "
 ep = f"bounded dateless chip record for {connector_id} " if dl else w
 ds = [m.get("date"), row.get("date"), p.get("trade_date"), m.get("trade_date"), row.get("trade_date"), m.get("price_date"), row.get("price_date")]
 if sc is not None or is_fm_br: ds += [m.get("as_of_date"), row.get("as_of_date")]
 dvals = [s(x) for x in ds if s(x)]
 dr, er = dvals[0] if dvals else "", next((s(x) for x in (p.get("event_time"), m.get("event_time"), p.get("available_time"), m.get("available_time"), r.get("source_timestamp"), f.get("source_timestamp")) if s(x)), "")
 if not dr and not er: return None, w + f"is missing both date ({', '.join(CHIP_RECORD_DATE_FIELDS)}) and event_time ({', '.join(CHIP_RECORD_EVENT_TIME_FIELDS)})"
 rebuilding = lambda t: (et := t.astimezone(tz8)) and is_session_day(et.date() - _std(days=sc.publication_day_offset)) and sc.earliest_observed_publication_time_taipei <= et.time() < sc.publication_time_taipei
 rsd = None
 if sc is not None or is_fm_br:
  try:pds={_sd.fromisoformat(x) if _sre.fullmatch(r"\d{4}-\d{2}-\d{2}",x) else(_ for _ in ()).throw(ValueError(x)) for x in dvals}
  except ValueError as exc:return None,w+f"has invalid date {str(exc)!r}"
  if len(pds)>1:return None,w+"has conflicting explicit dates"
  if pds:rsd=next(iter(pds))
 elif dr:
  try:rsd=_sd.fromisoformat(dr[:10])
  except ValueError:return None,w+f"has invalid date {dr!r}"
 if rsd is None and sc is not None and not dl:return None,w+f"missing trade date ({', '.join(CHIP_RECORD_DATE_FIELDS)})"
 if rsd is not None and sc is not None and not is_session_day(rsd):return None,w+f"non-session date {rsd.isoformat()!r}"
 if rsd is not None and(sc is not None or is_fm_br):
  for ev in(s(x) for x in(p.get("event_time"),m.get("event_time"),row.get("event_time")) if s(x)):
   try:
    if _sre.fullmatch(r"\d{4}-\d{2}-\d{2}",ev):ed=_sd.fromisoformat(ev)
    elif _sre.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?",ev) and("T" in ev or is_fm_br):
     t=_sdt.fromisoformat(ev.replace("Z","+00:00"));ed=(t if t.tzinfo else t.replace(tzinfo=_stz.utc))
     ed=ed.date() if is_fm_br else ed.astimezone(tz8).date()
    else:raise ValueError(ev)
   except ValueError:return None,ep+f"invalid event_time {ev!r}"
   if ed!=rsd:return None,ep+f"event_time {ev!r} conflicts with {rsd.isoformat()!r}"
 if rsd is None and er:
  try:
   if "T" not in er and len(er) >= 10:
    if dl: return None, ep + f"has date-only timestamp {er!r}"
    rsd = _sd.fromisoformat(er[:10])
   else:
    dt = _sdt.fromisoformat(er.replace("Z", "+00:00"))
    if dl and (dt.tzinfo is None or dt.utcoffset() is None): return None, ep + f"has timezone-naive timestamp {er!r}"
    if dt.tzinfo is None: dt = dt.replace(tzinfo=_stz.utc)
    if dl and rebuilding(dt): return None, ep + f"timestamp {er!r} in ambiguous provider rebuild window"
    rsd = _slpcs(connector_id, dt, is_session_day=is_session_day) if sc is not None else dt.astimezone(tz8).date()
  except ValueError: return None, w + f"has invalid event_time {er!r}"
 raw_vals = []
 if connector_id in _SCHEDS or connector_id in FULL_MARKET_CHIP_CONNECTOR_IDS or dl:
  dk, sq = {"date", "日期", "資料日期", "tradedate", "tradingdate", "publicationdate"}, lambda k: _sre.sub(r"[\s_-]+", "", str(k)).lower()
  mraw, rraw = m.get("raw_row"), row.get("raw_row")
  rsrcs = [x for x in (rraw, mraw, row.get("raw_market_row"), m.get("raw_market_row"), row.get("raw_margin_row"), m.get("raw_margin_row"), *(y.get(k) for y in (mraw, rraw) if isinstance(y, dict) for k in ("market", "margin"))) if isinstance(x, dict)]
  raw_vals = [s(v) for src in rsrcs for k, v in src.items() if sq(k) in dk and not isinstance(v, (dict, list)) and s(v)]
  raw_vals += [s(x.get("margin_date")) for x in (m, row) if s(x.get("margin_date"))]
  for src in (row.get("payload_raw_dates"), m.get("payload_raw_dates")):
   if src is None: continue
   if not isinstance(src, dict): return None, ep + f"invalid payload_raw_dates {src!r}"
   for k, v in src.items():
    if sq(k) not in dk or not s(v): return None, ep + f"invalid payload_raw_dates {k!r}={v!r}"
    raw_vals.append(s(v))
  for rv in raw_vals:
   g = _sre.fullmatch(r"(\d{3,4})(?:([-/])(\d{2})\2(\d{2})|(\d{2})(\d{2}))", rv)
   try:
    if not g: raise ValueError(rv)
    pd = _sd(int(g[1]) + (1911 if len(g[1]) == 3 else 0), int(g[3] or g[5]), int(g[4] or g[6]))
   except ValueError: return None, ep + f"has invalid raw date {rv!r}"
   if pd != rsd: return None, ep + f"raw date {rv!r} conflicts with session {rsd.isoformat()!r}"
 if dl:
  if not (dr and raw_vals):
   at_vals = [s(x) for x in (m.get("ingest_time"), row.get("ingest_time"), p.get("ingest_time"), r.get("finished_at"), r.get("created_at"), f.get("last_success_at")) if s(x)]
   if not at_vals: return None, ep + f"date {rsd.isoformat()!r} is missing acquisition time"
   for at_raw in at_vals:
    try:
     at = _sdt.fromisoformat(at_raw.replace("Z", "+00:00"))
     if at.tzinfo is None or at.utcoffset() is None: raise ValueError("naive")
     pub = None if rebuilding(at) else _slpcs(connector_id, at, is_session_day=is_session_day)
    except ValueError: pub = None
    if pub != rsd: return None, ep + f"date {rsd.isoformat()!r} mismatches acquisition time {at_raw!r}"
  for ch in (x["session_chain"] for x in (m, row) if x.get("session_chain") is not None):
   ok = isinstance(ch, dict) and ch.get("connector_id") == connector_id and s(ch.get("session"))[:10] == rsd.isoformat()
   if ok and ch.get("status") == "chain_verified":
    h, ms = ch.get("matched_count"), ch.get("mismatched_count")
    ok = type(h) is int and type(ms) is int and h > 0 and ms >= 0 and h >= 0.9 * (h + ms)
   elif ok: ok = ch.get("status") in {"first_load_accepted", "gap_bridged"}
   if not ok: return None, ep + f"has invalid session_chain evidence: {ch!r}"
 return rsd, None
FULL_MARKET_CHIP_CONNECTOR_IDS = frozenset({
"tw-official-twse-margin-balances",
"tw-official-tpex-margin-balances",
"tw-official-tpex-institutional-flow",
})
def chip_row_coverage_outcome(connector_id, record_metadata, stored_count, record_session, expected_session):
 if connector_id not in FULL_MARKET_CHIP_CONNECTOR_IDS:
  return None
 listed = (record_metadata or {}).get("provider_listed_count")
 stored = int(stored_count or 0)
 expected = str(expected_session)[:10]
 got = str(record_session or "")[:10]
 base = {"connector_id": connector_id, "expected_session": expected, "stored_session": got,
 "stored_count": stored, "provider_listed_count": listed}
 if not isinstance(listed, int) or isinstance(listed, bool) or listed < 1:
  return {**base, "status": "coverage_unverified_image_predates_full_market", "is_failure": False,
  "missing_count": None,
  "detail": f"{connector_id} record has no provider_listed_count (image predates full-market "
  f"chip storage); stored count {stored}; coverage not verified"}
 if got != expected:
  return {**base, "status": "session_mismatch", "is_failure": True, "missing_count": max(listed - stored, 0),
  "detail": f"{connector_id} stored session {got!r} != expected {expected!r}"}
 missing = max(listed - stored, 0)
 if missing:
  return {**base, "status": "partial", "is_failure": True, "missing_count": missing,
  "detail": f"{connector_id} stored {stored} of {listed} provider rows; missing {missing}"}
 return {**base, "status": "complete", "is_failure": False, "missing_count": 0,
 "detail": f"{connector_id} stored all {listed} provider rows for {expected}"}
def chip_ssf_scope_error(metadata, active, latest_receipt=None, provenance=None, record_session=None, source_id=""):
 d=lambda x:x if isinstance(x,dict) else {}
 m,row,lr,pv=d(metadata),d(d(metadata).get("normalized_row")),d(latest_receipt),d(provenance)
 b=lambda v:str(v or "").strip().upper().removeprefix("EQ:").strip().split(".")[0]
 w={b(x) for x in active}-{""}
 if not w:return None
 e=lambda msg:f"controller source record {msg} is outside active scope {sorted(w)}"
 rid,prid,st=str(lr.get("ingest_run_id") or "").strip(),str(pv.get("source_ingest_run_id") or "").strip(),lr.get("normalized_count")
 lr_st=str(lr.get("status") or "").strip().lower()
 if (lr_st and lr_st!="completed") or lr.get("typed_failure") is not None:return e(f"bad latest_receipt status={lr_st!r}")
 if not(rid and prid==rid and type(st) is int and st>=1):return e(f"bad normalized_count={st!r} run={rid!r}/{prid!r}")
 def gl(k,fn):
  vs=[fn(s[k]) for s in(m,row) if k in s]
  return(None,e(f"bad/missing {k}")) if not vs or any(v is None for v in vs) or len(vs)>1 and vs[0]!=vs[1] else(vs[0],None)
 bs=lambda r:{b(x) for x in r}-{""} if isinstance(r,(list,tuple)) else None
 sl=lambda r:set(t) if isinstance(r,(list,tuple)) and all(isinstance(x,str) and x.strip() for x in r) and len(t:=[x.strip() for x in r])==len(set(t)) else None
 cs={b(s["underlying_code"]) for s in(m,row) if "underlying_code" in s and b(s["underlying_code"])}
 ms={str(s["snapshot_scope_mode"] or "").strip().lower() for s in(m,row) if "snapshot_scope_mode" in s and str(s["snapshot_scope_mode"] or "").strip()}
 if len(cs)>1 or len(ms)>1:return e(f"conflicting underlying={sorted(cs)} mode={sorted(ms)}")
 c,md=next(iter(cs),""),next(iter(ms),"")
 if md!="scoped":return e(f"underlying {c!r} mode={md!r}")
 sc,er=gl("snapshot_scope",bs)
 if er or not sc or not w<=sc:return er or e(f"snapshot_scope={sorted(sc)}")
 emp,er=gl("snapshot_empty_underlyings",bs)
 if er:return er
 obs,er=gl("snapshot_observed_underlyings",bs) if any("snapshot_observed_underlyings" in s for s in(m,row)) else(sc-emp,None)
 if er or obs!=sc-emp:return er or e(f"observed={sorted(obs)} != scope-empty")
 cids,er=gl("snapshot_contract_ids",sl)
 if er:return er
 rcnt,er=gl("snapshot_record_count",lambda v:v if type(v) is int and v>=1 else None)
 if er or rcnt!=st:return er or e(f"snapshot_record_count {rcnt}!={st}")
 def pd(v):
  try:return v if isinstance(v,str) and len(v)==10 and _sd.fromisoformat(v).isoformat()==v else None
  except ValueError:return None
 mdi,er=gl("snapshot_market_date",pd)
 rs=record_session.isoformat() if hasattr(record_session,"isoformat") else str(record_session or "").strip()[:10]
 if er or(rs and mdi!=rs) or any(str(s.get(k) or "").strip()[:10] not in("",mdi) for s in(m,row) for k in("date","price_date","as_of_date")):return er or e(f"snapshot_market_date {mdi!r}!={rs!r}")
 tv=[s["tombstone"] for s in(m,row) if "tombstone" in s]
 kv={str(s["kind"]).strip().lower() for s in(m,row) if "kind" in s and str(s["kind"] or "").strip()}
 if any(type(v) is not bool for v in tv) or len(set(tv))>1 or len(kv)>1:return e(f"bad tombstone={tv!r} kind={sorted(kv)}")
 tb,kd=(tv[0] if tv else None),next(iter(kv),"")
 if(tb is True and kd not in("","stock_future_tombstone")) or(tb is False and kd=="stock_future_tombstone"):return e(f"tombstone={tb!r} kind={kd!r}")
 if(obs&emp) or not((obs|emp)<=sc) or not(w<=(obs|emp)):return e(f"incomplete obs={sorted(obs)} emp={sorted(emp)} scope={sorted(sc)}")
 sp=str(source_id or "").strip().split(":")
 hc=len(sp)>=5 and sp[0]=="tw-taifex" and sp[1]=="taifex_ssf_contracts" and bool(sp[2].strip() or sp[3].strip())
 if tb is True or kd=="stock_future_tombstone":
  if hc or any(str(s.get(k) or "").strip() for s in(m,row) for k in("contract","contract_family","contract_month","contract_id")):return e("tombstone has contract evidence")
  for s in(m,row):
   if("snapshot_contracts" in s and not(isinstance(s["snapshot_contracts"],(list,tuple)) and not s["snapshot_contracts"])) or("snapshot_contract_underlyings" in s and not(isinstance(s["snapshot_contract_underlyings"],dict) and not s["snapshot_contract_underlyings"])):return e("tombstone non-empty contracts")
  return None if(rcnt==1 and st==1 and not cids and not obs and w<=emp and(not c or(len(sc)==1 and c in sc))) else e("bad tombstone")
 if not(obs and len(cids)==rcnt and c and c in obs):return e(f"u={c!r} obs={sorted(obs)} cids={len(cids)} r={rcnt}")
 parts=[x.split(":") for x in cids]
 if any(len(p)!=3 or p[0]!="ssf" or not p[1] or not p[2] for p in parts):return e("bad cids")
 c_cts={p[1] for p in parts}
 if len(obs)>len(c_cts):return e(f"obs={len(obs)}>ct={len(c_cts)}")
 id_evs={str(s["contract_id"]).strip() for s in(m,row) if str(s.get("contract_id") or "").strip()}|{f"ssf:{str(s['contract']).strip()}:{str(s['contract_month']).strip()}" for s in(m,row) if str(s.get("contract") or "").strip() and str(s.get("contract_month") or "").strip()}
 if len(sp)>=5 and sp[0]=="tw-taifex" and sp[1]=="taifex_ssf_contracts" and sp[2] and sp[3]:id_evs.add(f"ssf:{sp[2]}:{sp[3]}")
 if len(id_evs)!=1 or next(iter(id_evs)) not in cids:return e(f"cid={sorted(id_evs)}")
 tc=next(iter(id_evs)).split(":")[1]
 sct,er=gl("snapshot_contracts",sl)
 if er or sct!=c_cts or tc not in sct:return er or e("snapshot_contracts mismatch")
 if any("snapshot_contract_underlyings" in s for s in(m,row)):
  scu,er=gl("snapshot_contract_underlyings",lambda v:{str(k).strip():b(x) for k,x in v.items()} if isinstance(v,dict) and v and all(isinstance(k,str) and k.strip() and b(x) for k,x in v.items()) else None)
  if er or set(scu)!=c_cts or set(scu.values())!=obs or scu.get(tc)!=c:return er or e("snapshot_contract_underlyings mismatch")
 return None
def chip_receipt_storage_error(connector_id, dataset, receipts, run_id, session, count, metadata=None, latest_run=None):
 # What the run really stored: its own receipt manifest (keyed refusals) and, for SSF, run/partition/date/count refs.
 import os as _os
 ssf = connector_id == "tw-taifex-futures-options-chip"
 e = lambda msg: f"{connector_id} storage evidence for run {run_id!r}: {msg}"
 found = [r for r in receipts or () if isinstance(r, dict) and r.get("ingest_run_id") == run_id and r.get("connector_id") == connector_id]
 refs = found[-1].get("storage_refs") if found else None
 if not isinstance(refs, dict) or not refs:
  return e("receipt has no storage manifest") if ssf else None
 refused = [r for r in refs.get("keyed_rejections") or () if not isinstance(r, dict) or r.get("dataset") == dataset]
 if refused:
  return e(f"keyed partition refused {refused!r}")
 if not ssf:
  return None
 if refs.get("ingest_run_id") != run_id or found[-1].get("normalized_count") != count:
  return e(f"manifest run={refs.get('ingest_run_id')!r} receipt count={found[-1].get('normalized_count')!r} != {count!r}")
 run = latest_run if isinstance(latest_run, dict) else {}
 if run.get("ingest_run_id") != run_id or run.get("normalized_count") != count or run.get("status") != "completed":
  return e(f"latest_run {run.get('ingest_run_id')!r}/{run.get('normalized_count')!r}/{run.get('status')!r} disagrees")
 meta = metadata if isinstance(metadata, dict) else {}
 row = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), dict) else {}
 if any(x.get("source_ingest_run_id") not in (None, run_id) for x in (meta, row)):
  return e("record names another source_ingest_run_id")
 day = str(session)[:10]
 job = meta.get("ingest_job") if isinstance(meta.get("ingest_job"), dict) else {}
 try:
  if _sd.fromisoformat(str(job.get("run_date") or "")).isoformat() < day: raise ValueError("older")
 except ValueError:
  return e(f"ingest_job.run_date {job.get('run_date')!r} is missing or before session {day}")
 if not (row.get("tombstone") or meta.get("tombstone")):
  contract, month = str(row.get("contract") or meta.get("contract") or ""), str(row.get("contract_month") or meta.get("contract_month") or "")
  raws = [x for x in (meta.get("raw_market_row"), row.get("raw_market_row")) if isinstance(x, dict)]
  if not raws or not contract:
   return e("record has no raw market row for its contract")
  for raw in raws + [x for x in (meta.get("raw_margin_row"), row.get("raw_margin_row")) if isinstance(x, dict)]:
   names = {str(raw[k]).strip() for k in ("Contract", "契約代號") if raw.get(k)}
   months = {str(raw[k]).strip() for k in ("ContractMonth(Week)", "ContractMonth", "到期月份(週別)") if raw.get(k)}
   days = {"".join(c for c in str(raw[k]) if c.isdigit()) for k in ("Date", "日期") if raw.get(k)}
   if names != {contract} or months - {month} or days - {day.replace("-", ""), f"{int(day[:4]) - 1911}{day[5:7]}{day[8:]}"}:
    return e(f"raw row {sorted(names)} {sorted(months)} {sorted(days)} != {contract} {month} {day}")
 if (_os.environ.get("PANTHEON_KEYED_DATASETS_WRITE") or "dual").strip().lower() == "keyed_only":
  return None  # the keyed store is the only store: a failed write fails the run, a refusal is checked above
 compact = "compact_schema" in refs
 if refs.get("unlisted_ref_count"):
  return e("manifest has unlisted refs")
 for label, entries in (("raw", None), ("normalized", None), ("record raw", meta.get("raw_storage_refs"))):
  if label != "record raw":
   if compact:
    entries = list((refs.get("stores") or {}).get(label) or ()) + list((refs.get("inline_refs") or {}).get(label) or ())
   else:
    entries = refs.get(f"{label}_refs")
  rows, mine = 0, [x for x in entries or () if isinstance(x, dict) and x.get("dataset") == dataset]
  for x in mine:
   uri = str(x.get("uri") or x.get("uri_pattern") or "").replace("{date}", day)
   dates = {x.get("first_date"), x.get("last_date")} if "uri_pattern" in x else {x.get("date")}
   if dates != {day} or f"date={day}/" not in uri or uri.rsplit("/", 1)[-1].split(".")[0] != run_id or type(x.get("row_count")) is not int:
    return e(f"{label} ref is not this run's {day} partition: {x!r}")
   rows += x["row_count"]
  if not mine or rows != count:
   return e(f"{label} refs hold {rows} rows, expected {count}")
 return None
def finmind_bare_symbol(value):
 text = str(value).strip().upper()
 for suffix in (".TWSE", ".TPEX", ".TWO", ".TW"):
  if text.endswith(suffix):
   return text[: -len(suffix)]
 return text
def finmind_record_run_id(record):
 if not isinstance(record, dict):
  return ""
 prov = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
 meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
 row = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), dict) else {}
 ids = {str(x.get("source_ingest_run_id") or "").strip() for x in (prov, meta, row)} - {""}
 return ids.pop() if len(ids) == 1 else ""
def finmind_coverage(records, expected, *, accept, expected_date=None):
 import re as _fre
 covd,pm,seen=set(),set(),False
 wanted=[finmind_bare_symbol(x) for x in expected]
 exp_d=""
 if expected_date is not None and str(expected_date).strip():
  _re_e=str(expected_date).strip()
  try:
   if not _fre.fullmatch(r"\d{4}-\d{2}-\d{2}",_re_e):raise ValueError(_re_e)
   exp_d=_sd.fromisoformat(_re_e).isoformat()
  except ValueError:return False,list(dict.fromkeys(wanted)),[],[]
 for rec in records:
  if not isinstance(rec,dict) or not accept(rec):continue
  m=rec.get("metadata") if isinstance(rec.get("metadata"),dict) else {}
  p=rec.get("provenance") if isinstance(rec.get("provenance"),dict) else {}
  rw=m.get("normalized_row") if isinstance(m.get("normalized_row"),dict) else {}
  cv=m.get("refresh_coverage")
  if cv is not None and not isinstance(cv,dict):continue
  sp=str(rec.get("source_id") or "").strip().split(":")
  ok_s=len(sp)>=4 and sp[0]=="finmind-broker-top"
  ss,sd=(sp[1].strip(),sp[2].strip()) if ok_s else("","")
  dr=[(x.get(k),k=="event_time") for x in(m,p,rw) for k in("trade_date","date","mdate","Date","as_of_date","event_time")]+[(sd,0)]
  if isinstance(cv,dict) and cv.get("trade_date") not in(None,""):dr.append((cv.get("trade_date"),0))
  ds,bad=set(),False
  for v,a in dr:
   if v is None:continue
   if not isinstance(v,str):bad=True;break
   t=v.strip()
   if not t:continue
   try:
    if _fre.fullmatch(r"\d{4}-\d{2}-\d{2}",t):ds.add(_sd.fromisoformat(t).isoformat())
    elif a and _fre.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?",t):ds.add(_sdt.fromisoformat(t.replace("Z","+00:00")).date().isoformat())
    else:raise ValueError(t)
   except ValueError:bad=True;break
  if bad or len(ds)!=1:continue
  rd=next(iter(ds))
  if exp_d and rd!=exp_d:continue
  if len({str(x.get("source_ingest_run_id") or "").strip() for x in(p,m,rw)}-{""})>1:continue
  sy={finmind_bare_symbol(v) for v in[x.get(k) for x in(m,p,rw) for k in("symbol","stock_id","data_id","stock_code")]+[ss] if str(v or "").strip()}
  if len(sy)!=1:continue
  rs=next(iter(sy))
  if isinstance(cv,dict):
   cc={finmind_bare_symbol(x) for x in(cv.get("covered_symbols") or []) if str(x or "").strip()}
   if cc and rs not in cc:continue
   pm.update(finmind_bare_symbol(x) for x in(cv.get("missing_symbols") or []))
  seen=True;covd.add(rs)
 return seen,[x for x in dict.fromkeys(wanted) if x not in covd],sorted(covd),sorted(pm)
def load_monitored_close_snapshots(snap_path_raw=None):
 # Read-only: SnapshotUniverse members only; no LatestMarketSnapshotStore, no recency writes.
 import fcntl
 import json as _json
 import os as _os
 import sqlite3 as _sqlite3
 from pathlib import Path as _Path
 from services.source_ingestion.requirement_state import (
 DAILY_SNAPSHOT_DATASET,
 MARKET_SNAPSHOT_STORE_ENV,
 _market_snapshots_from_lines,
 _snapshot_from_row,
 )
 from services.source_ingestion.snapshot_universe import STATE_SCHEMA_VERSION, member_key
 raw_path = (
 str(snap_path_raw or "").strip()
 or str(_os.environ.get("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH") or "").strip()
 or "/data/source-ingest/latest_market_snapshots.jsonl"
 )
 snap_path = _Path(raw_path)
 universe_path = snap_path.with_name(snap_path.name + ".universe.json")
 if not universe_path.is_file():
  return {"universe_state": "missing", "monitored_snapshots": {}}
 try:
  data = _json.loads(universe_path.read_text(encoding="utf-8"))
  members = data.get("members") if isinstance(data, dict) else None
  if data.get("schema_version") != STATE_SCHEMA_VERSION or not isinstance(members, dict):
   return {"universe_state": "unreadable", "monitored_snapshots": {}}
 except Exception:
  return {"universe_state": "unreadable", "monitored_snapshots": {}}
 member_keys = {str(k).strip().upper() for k in members if str(k).strip()}
 if not member_keys:
  return {"universe_state": "ready", "monitored_snapshots": {}}
 candidate_symbols = set()
 for raw_key, entry in members.items():
  key = str(raw_key).strip().upper()
  if not key:
   continue
  candidate_symbols.update((key, f"{key}.TWSE", f"{key}.TPEX", f"{key}.TW", f"{key}.TWO"))
  if isinstance(entry, dict):
   sym_val = str(entry.get("symbol") or "").strip().upper()
   if sym_val:
    candidate_symbols.add(sym_val)
 mode = str(_os.environ.get(MARKET_SNAPSHOT_STORE_ENV) or "journal").strip().lower()
 sqlite_path = _Path(str(snap_path) + ".current.sqlite3")
 matched = []
 try:
  if mode in ("sqlite", "dual") and sqlite_path.is_file():
   conn = _sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True, timeout=5.0)
   try:
    ordered_candidates = sorted(candidate_symbols)
    rows = []
    for idx in range(0, len(ordered_candidates), 200):
     chunk = ordered_candidates[idx : idx + 200]
     placeholders = ",".join("?" for _ in chunk)
     rows.extend(
     conn.execute(
     f"SELECT symbol, digest, record, observed_at FROM snapshot_current "
     f"WHERE dataset=? AND symbol IN ({placeholders})",
     (DAILY_SNAPSHOT_DATASET, *chunk),
     ).fetchall()
     )
   finally:
    conn.close()
   for sym, digest, blob, observed_at in rows:
    if member_key(sym) in member_keys:
     matched.append(
     _snapshot_from_row(
     (str(sym), DAILY_SNAPSHOT_DATASET),
     (str(digest), bytes(blob), str(observed_at)),
     )
     )
  elif snap_path.is_file():
   with snap_path.open("rb") as handle:
    fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
    try:
     lines = handle.read().decode("utf-8").splitlines()
    finally:
     fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
   loaded = _market_snapshots_from_lines(lines, path=snap_path)
   for (sym, ds), snap in loaded.items():
    if ds == DAILY_SNAPSHOT_DATASET and member_key(sym) in member_keys:
     matched.append(snap)
 except Exception:
  return {"universe_state": "unreadable", "monitored_snapshots": {}}
 monitored = {}
 for snap in matched:
  pub = snap.to_public_dict()
  cc = (pub.get("lineage") or {}).get("collector_close") or []
  if not cc:
   continue
  sym_key = str(pub.get("symbol") or snap.symbol).upper()
  monitored[sym_key] = {
  "symbol": sym_key,
  "event_time": pub.get("event_time"),
  "observed_at": pub.get("observed_at"),
  "lineage": {"collector_close": cc},
  }
 return {"universe_state": "ready", "monitored_snapshots": monitored}
SHARED_TW_REFRESH_HELPERS_PY
}

# Reads collector_close lineage only for already-governed SnapshotUniverse members inside the
# running source-ingest container (read-only: no broad scan, no _touch, no seeding, no writes).
fetch_tw_monitored_close_snapshots() {
  local out_path="$1" cid=""
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
  [[ -n "${cid}" ]] || return 1
  {
    emit_taiwan_refresh_shared_helpers
    cat <<'TW_MONITORED_CLOSE_PY'
import json
print(json.dumps(load_monitored_close_snapshots(), sort_keys=True))
TW_MONITORED_CLOSE_PY
  } | docker exec -i "${cid}" python3 - >"${out_path}" 2>/dev/null || return 1
}

# Bounded per-run FinMind broker coverage read via the strict JWT/tenant boundary.
# The short-lived HS256 token is minted in the container and never leaves it.
fetch_finmind_source_records() {
  local out_path="$1" since="${2:-}" cid=""
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
  [[ -n "${cid}" ]] || return 1
  docker exec -i "${cid}" python3 - "${since}" >"${out_path}" 2>/dev/null <<'FINMIND_RECORDS_PY' || return 1
import json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from services.runtime_auth_inbound import encode_jwt_hs256

secret = os.environ.get("PANTHEON_RUNTIME_JWT_SECRET", "").strip()
tenant = (os.environ.get("SOURCE_INGEST_DEFAULT_TENANT_ID") or os.environ.get("PANTHEON_TENANT_ID") or "").strip()
if not secret or not tenant:
    raise SystemExit(2)
now = int(time.time())
claims = {"sub": "deploy-finmind-coverage-readback", "roles": ["source_ingest_reader"], "tenant_id": tenant, "iat": now, "exp": now + 120}
if os.environ.get("PANTHEON_RUNTIME_JWT_ISSUER", "").strip():
    claims["iss"] = os.environ["PANTHEON_RUNTIME_JWT_ISSUER"].strip()
if os.environ.get("PANTHEON_RUNTIME_JWT_AUDIENCE", "").strip():
    claims["aud"] = os.environ["PANTHEON_RUNTIME_JWT_AUDIENCE"].strip()
headers = {"Accept": "application/json", "Authorization": "Bearer " + encode_jwt_hs256(claims, secret=secret), "X-Tenant-Id": tenant}
port = os.environ.get("PORT", "8097")

def get_json(path):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def ts(val):
    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

since_arg = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
first = get_json("/api/source-ingest/receipts?connector_id=tw-finmind-broker-daily-report")
completed = [
    r for r in (first.get("receipts") or [])
    if isinstance(r, dict)
    and r.get("connector_id") == "tw-finmind-broker-daily-report"
    and r.get("status") == "completed"
    and r.get("typed_failure") is None
    and r.get("source_timestamp")
    and r.get("source_timestamp_status") == "valid"
    and (r.get("finished_at") or r.get("created_at"))
    and ((r.get("evidence_refs") or {}).get("evidence_bundle_id"))
]
if since_arg:
    since_dt = ts(since_arg)
    completed = [r for r in completed if ts(r.get("finished_at") or r.get("created_at")) >= since_dt]
completed.sort(key=lambda r: ts(r.get("finished_at") or r.get("created_at")), reverse=True)
if completed:
    target_trace = completed[0].get("trace_id")
    if target_trace:
        completed = [r for r in completed if r.get("trace_id") == target_trace]
    else:
        completed = completed[:1]
records = []
seen_symbols = set()
for r in completed:
    bundle_id = str((r.get("evidence_refs") or {}).get("evidence_bundle_id") or "").strip()
    if not bundle_id:
        continue
    bundle = (get_json(f"/api/source-ingest/evidence/bundles/{urllib.parse.quote(bundle_id)}") or {}).get("bundle") or {}
    source_ids = [str(s).strip() for s in (bundle.get("source_ids") or []) if str(s).strip()]
    batch_sids = []
    batch_syms = set()
    for sid in source_ids:
        parts = sid.split(":")
        sym_key = parts[1] if len(parts) >= 3 and parts[0] == "finmind-broker-top" else sid
        if sym_key not in seen_symbols and sym_key not in batch_syms:
            batch_syms.add(sym_key)
            batch_sids.append(sid)
    if not batch_sids:
        continue
    seen_symbols.update(batch_syms)
    for sid in batch_sids:
        rec = (get_json(f"/api/source-ingest/source-records/{urllib.parse.quote(sid)}") or {}).get("source_record")
        if isinstance(rec, dict):
            records.append(rec)
print(json.dumps({"source_records": records}))
FINMIND_RECORDS_PY
}

# Whole-market tw_broker_top: per-symbol requests with a durable session cursor
# (whole-day parquet only with FINMIND_BROKER_STORAGE_OBJECTS_ENABLED=true), in the
# running source-ingest container. The token is passed by name and never printed.
# Sets BROKER_WHOLE_MARKET_JSON to the run receipt.
run_finmind_broker_whole_market() {
  local cid="" out="" rc=0 check_only="${1:-false}"
  BROKER_WHOLE_MARKET_JSON=""
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
  if [[ -z "${cid}" ]]; then
    BROKER_WHOLE_MARKET_JSON='{"status": "failed", "reason": "source_ingest_container_missing", "fallback_required": true, "requests_made": 0}'
    return 0
  fi
  out="$(docker exec -i \
    -e FINMIND_API_TOKEN \
    -e BROKER_WHOLE_MARKET_CHECK_ONLY="${check_only}" \
    -e PANTHEON_EXTERNAL_EGRESS=allowlist \
    -e PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=api.finmindtrade.com,storage.googleapis.com \
    -e SOURCE_INGEST_BOUNDED_TRADE_DATE="${SOURCE_INGEST_BOUNDED_TRADE_DATE:-}" \
    -e SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at:-${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-}}" \
    -e SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" \
    -e BROKER_WHOLE_MARKET_MAX_WALL_SECONDS="${BROKER_WHOLE_MARKET_MAX_WALL_SECONDS:-480}" \
    -e FINMIND_BROKER_STORAGE_OBJECTS_ENABLED="${FINMIND_BROKER_STORAGE_OBJECTS_ENABLED:-false}" \
    -e PANTHEON_REFRESH_RUN_ID="${PANTHEON_REFRESH_RUN_ID:-}" \
    "${cid}" python3 - 2>/dev/null <<'BROKER_WHOLE_MARKET_PY'
import json, os
from datetime import datetime, timezone
from pathlib import Path

from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
from services.source_ingestion.finmind_broker_backfill import run_whole_market_session, oldest_pending_broker_session, verify_whole_market_session


from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as session_day


now = datetime.now(timezone.utc)
selected = os.environ.get("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT", "").strip()
if selected:
    try:
        parsed = datetime.fromisoformat(selected.replace("Z", "+00:00"))
    except ValueError:
        print(json.dumps({"status": "failed", "reason": f"invalid session selection time: {selected!r}", "fallback_required": False, "requests_made": 0}))
        raise SystemExit(0)
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed > now:
        print(json.dumps({"status": "failed", "reason": f"session selection time must be aware and not future: {selected!r}", "fallback_required": False, "requests_made": 0}))
        raise SystemExit(0)
    now = parsed
trade_date = latest_published_broker_session(now, is_session_day=session_day).isoformat()
explicit = os.environ.get("SOURCE_INGEST_BOUNDED_TRADE_DATE", "").strip()
if explicit:
    if explicit > trade_date:
        print(json.dumps({"status": "failed", "reason": f"requested trade date {explicit} not yet published (latest {trade_date})",
                          "fallback_required": False, "requests_made": 0}))
        raise SystemExit(0)
    trade_date = explicit
data_dir = Path(os.environ.get("SOURCE_INGEST_DATA_DIR") or "/data/source-ingest")
root = Path(os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT") or (data_dir / "market_data_store"))
run_id = "broker-whole-market-" + (os.environ.get("PANTHEON_REFRESH_RUN_ID") or now.strftime("%Y%m%dT%H%M%SZ"))
trade_date = oldest_pending_broker_session(root, trade_date) if not explicit else trade_date
if os.environ.get("BROKER_WHOLE_MARKET_CHECK_ONLY") == "true":
    proof = verify_whole_market_session(root, trade_date)
    prior = proof.pop("receipt")
    print(json.dumps({**prior, **proof, "status": "already_complete" if proof["passed"] else "partial"}, sort_keys=True))
    raise SystemExit(0)
print(json.dumps(run_whole_market_session(market_data_root=root, trade_date=trade_date, run_id=run_id,
                 active_symbols=os.environ.get("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").split(","),
                 max_wall_seconds=float(os.environ.get("BROKER_WHOLE_MARKET_MAX_WALL_SECONDS") or "480"),
                 is_session_day=session_day),
                 ensure_ascii=False, sort_keys=True))
BROKER_WHOLE_MARKET_PY
  )" || rc=$?
  out="$(printf '%s\n' "${out}" | tail -n1)"
  if [[ -z "${out}" ]] || ! python3 -c 'import json,sys; json.loads(sys.argv[1])' "${out}" >/dev/null 2>&1; then
    BROKER_WHOLE_MARKET_JSON="{\"status\": \"failed\", \"reason\": \"whole_market_run_no_receipt_rc_${rc}\", \"fallback_required\": true, \"requests_made\": 0}"
    return 0
  fi
  BROKER_WHOLE_MARKET_JSON="${out}"
  return 0
}

check_taiwan_refresh_preflight() {
  local force="${1:-false}" finmind_records_file="" monitored_close_file=""
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-finmind-broker-daily-report" ]]; then
    finmind_records_file="$(mktemp)"
    fetch_finmind_source_records "${finmind_records_file}" || { rm -f "${finmind_records_file}"; finmind_records_file=""; }
  elif [[ ( -z "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" || "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-twse-tpex-official-market" ) && ( -z "${SOURCE_INGEST_BOUNDED_DATASET:-}" || "${SOURCE_INGEST_BOUNDED_DATASET:-}" == "tw_price_daily" ) ]]; then
    monitored_close_file="$(mktemp)"
    fetch_tw_monitored_close_snapshots "${monitored_close_file}" || { rm -f "${monitored_close_file}"; monitored_close_file=""; }
  fi
  FINMIND_SOURCE_RECORDS_PATH="${finmind_records_file}" \
    SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at:-${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-}}" \
    TW_MONITORED_CLOSE_SNAPSHOTS_PATH="${monitored_close_file}" \
    TW_REFRESH_SHARED_HELPERS_PY="$(emit_taiwan_refresh_shared_helpers)" \
    python3 - "${force}" <<'PREFLIGHT_PY'
import json, os, sys, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, time, timedelta, timezone
tz = timezone(timedelta(hours=8))
force = str(sys.argv[1]).lower() == "true"
pinned_now = (
os.environ.get("PANTHEON_REFRESH_PREFLIGHT_NOW", "").strip()
or os.environ.get("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT", "").strip()
)
try:
 now_u = datetime.fromisoformat(pinned_now.replace("Z", "+00:00")) if pinned_now else datetime.now(timezone.utc)
 if pinned_now and (now_u.tzinfo is None or now_u.utcoffset() is None):
  raise ValueError("must be timezone-aware")
except ValueError as exc:
 sys.exit(print(json.dumps({"status": "error", "reason": "invalid_session_selected_at", "detail": str(exc)}, sort_keys=True)))
now_t = now_u.astimezone(tz)
d_str = str(now_t.date())
def emit(status, **kw):
 sys.exit(print(json.dumps({"status": status, "taipei_date": d_str, **kw}, sort_keys=True)))
from services.execution.market_snapshot_admission import evaluate_taiwan_market_freshness, validate_taiwan_calendar_evidence
exec(
compile(
os.environ["TW_REFRESH_SHARED_HELPERS_PY"],
"<deploy_nonprod_vm.sh:SHARED_TW_REFRESH_HELPERS>",
"exec",
),
globals(),
)
raw_connector = os.environ.get("SOURCE_INGEST_BOUNDED_CONNECTOR_ID", "").strip()
raw_dataset = os.environ.get("SOURCE_INGEST_BOUNDED_DATASET", "").strip()
connector_id = raw_connector or (
"tw-taifex-futures-options-chip" if raw_dataset == "taifex_ssf_contracts" else "tw-twse-tpex-official-market"
)
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
CHIP_CONNECTORS = {"tw-taifex-futures-options-chip", "tw-finmind-broker-daily-report", *TW_CHIP_REFRESH_PROFILES}
bounded_dataset = raw_dataset or (
"taifex_ssf_contracts" if connector_id == "tw-taifex-futures-options-chip"
else "tw_broker_top" if connector_id == "tw-finmind-broker-daily-report"
else "tw_price_daily"
)
symbols = list(dict.fromkeys(s.strip().upper() for s in os.environ.get("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "").split(",") if s.strip()))
if not symbols:
 baseline = os.environ.get("PANTHEON_DEV_PAPER_BASELINE_SYMBOL")
 if baseline is None:
  try:
   from scripts.bootstrap_dev_paper_baseline import DEFAULT_MARKET_SYMBOL as baseline
  except Exception:
   baseline = "2330.TW"
 symbols = [baseline.strip().upper()] if baseline.strip() else []
if not symbols:
 symbols = ["2330.TW"]
api_url = os.environ.get("SOURCE_INGEST_API_URL", "http://127.0.0.1:18097")
def _urlopen_waiting_for_source_ingest(request):
 import http.client
 import time
 attempts = max(1, int(os.environ.get("PANTHEON_PREFLIGHT_API_ATTEMPTS") or "12"))
 pause = float(os.environ.get("PANTHEON_PREFLIGHT_API_PAUSE_SECONDS") or "5")
 for attempt in range(1, attempts + 1):
  try:
   return urllib.request.urlopen(request, timeout=10)
  except urllib.error.HTTPError:
   raise
  except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
   if attempt == attempts:
    raise
   time.sleep(pause)
snaps = []
for symbol in symbols:
 try:
  url = f"{api_url}/api/source-ingest/snapshots/latest?symbol={urllib.parse.quote(symbol)}"
  req = urllib.request.Request(url, headers={"Accept": "application/json"})
  with _urlopen_waiting_for_source_ingest(req) as resp:
   snaps.append((symbol, json.loads(resp.read().decode("utf-8"))))
 except urllib.error.HTTPError as exc:
  if exc.code != 404:
   emit("error", reason="snapshot_lookup_failed", detail=f"{symbol}: HTTP {exc.code}: {exc.reason}")
  snaps.append((symbol, None))
 except urllib.error.URLError as exc:
  emit("error", reason="source_ingest_unreachable", detail=str(exc.reason))
 except Exception as exc:
  emit("error", reason="preflight_failed", detail=str(exc))
is_official_cash = connector_id == "tw-twse-tpex-official-market" and bounded_dataset == "tw_price_daily"
OFFICIAL_PUBLISH_TIME = time(7, 0)  # Taipei, morning after the session; 07:30 refresh is past it
OFFICIAL_PENDING_LOOKBACK_DAYS = 7
def _load_monitored_close_snaps():
 if not is_official_cash:
  return {}
 monitored_path = os.environ.get("TW_MONITORED_CLOSE_SNAPSHOTS_PATH", "").strip()
 if monitored_path:
  try:
   with open(monitored_path, encoding="utf-8") as mf:
    payload = json.load(mf)
   if isinstance(payload, dict) and isinstance(payload.get("monitored_snapshots"), dict):
    return payload["monitored_snapshots"]
  except Exception:
   pass
 local_snap_path = os.environ.get("SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH", "").strip()
 if local_snap_path:
  try:
   payload = load_monitored_close_snapshots(local_snap_path)
   if isinstance(payload, dict) and isinstance(payload.get("monitored_snapshots"), dict):
    return payload["monitored_snapshots"]
  except Exception:
   pass
 return {}
def _canonical_pending_symbol(raw_symbol, collector_source_id=""):
 from services.source_ingestion.connectors.taiwan_official import canonical_taiwan_equity_symbol
 text = str(raw_symbol or "").strip().upper()
 if not text:
  return None
 if "." not in text:
  src = str(collector_source_id or "").upper()
  if ":TPEX:" in src or src.endswith(":TPEX") or "TPEX" in src:
   text = f"{text}.TPEX"
  elif ":TWSE:" in src or src.endswith(":TWSE") or "TWSE" in src:
   text = f"{text}.TWSE"
  else:
   return None
 try:
  return canonical_taiwan_equity_symbol(text)
 except Exception:
  return None
def _collect_pending_official(target_session):
 if not is_official_cash or target_session is None:
  return {}, [], {}
 pending_official = {}
 pending_session_symbols = set()
 prior_session_pending = {}
 active_canonical = set()
 for symbol, snap in snaps:
  if not isinstance(snap, dict):
   continue
  snap_sym = snap.get("symbol") or symbol
  canonical = _canonical_pending_symbol(snap_sym) or _canonical_pending_symbol(symbol)
  if canonical:
   active_canonical.add(canonical)
  for entry in ((snap.get("lineage") or {}).get("collector_close") or []):
   if not isinstance(entry, dict):
    continue
   try:
    entry_date = date.fromisoformat(str(entry.get("trade_date"))[:10])
   except (AttributeError, ValueError):
    continue
   published_at = datetime.combine(entry_date + timedelta(days=1), OFFICIAL_PUBLISH_TIME, tzinfo=tz)
   if (
   entry_date <= target_session
   and (target_session - entry_date).days <= OFFICIAL_PENDING_LOOKBACK_DAYS
   and now_u >= published_at.astimezone(timezone.utc)
   ):
    date_key = str(entry_date)
    pending_official.setdefault(date_key, set()).add(symbol)
    entry_canonical = canonical or _canonical_pending_symbol(
    snap_sym, entry.get("collector_source_id") or ""
    )
    if entry_canonical:
     if entry_date == target_session:
      pending_session_symbols.add(entry_canonical)
     else:
      prior_session_pending.setdefault(date_key, set()).add(entry_canonical)
 monitored_snaps = _load_monitored_close_snaps()
 for sym_key in sorted(monitored_snaps):
  snap = monitored_snaps.get(sym_key)
  if not isinstance(snap, dict):
   continue
  snap_sym = snap.get("symbol") or sym_key
  base_canonical = _canonical_pending_symbol(snap_sym) or _canonical_pending_symbol(sym_key)
  if base_canonical and base_canonical in active_canonical:
   continue
  for entry in ((snap.get("lineage") or {}).get("collector_close") or []):
   if not isinstance(entry, dict):
    continue
   try:
    entry_date = date.fromisoformat(str(entry.get("trade_date"))[:10])
   except (AttributeError, ValueError):
    continue
   published_at = datetime.combine(entry_date + timedelta(days=1), OFFICIAL_PUBLISH_TIME, tzinfo=tz)
   if (
   entry_date <= target_session
   and (target_session - entry_date).days <= OFFICIAL_PENDING_LOOKBACK_DAYS
   and now_u >= published_at.astimezone(timezone.utc)
   ):
    entry_canonical = base_canonical or _canonical_pending_symbol(
    snap_sym, entry.get("collector_source_id") or ""
    )
    if not entry_canonical or entry_canonical in active_canonical:
     continue
    date_key = str(entry_date)
    pending_official.setdefault(date_key, set()).add(entry_canonical)
    if entry_date == target_session:
     pending_session_symbols.add(entry_canonical)
    else:
     prior_session_pending.setdefault(date_key, set()).add(entry_canonical)
 return (
 pending_official,
 sorted(pending_session_symbols),
 {k: sorted(v) for k, v in sorted(prior_session_pending.items())},
 )
def _pending_official_extras(target_session):
 pending_official, pending_session_symbols, prior_session_pending = _collect_pending_official(target_session)
 if not pending_official:
  return {}
 extras = {
 "pending_trade_dates": sorted(pending_official),
 "pending_session_symbols": pending_session_symbols,
 }
 if prior_session_pending:
  extras["prior_session_pending"] = prior_session_pending
 return extras
def _latest_closed_session(is_day_fn):
 cursor = now_t.date() if now_t.time() >= time(13, 30) else now_t.date() - timedelta(days=1)
 for _ in range(20):
  if is_day_fn(cursor):
   break
  cursor -= timedelta(days=1)
 return cursor
def _governed_fallback_session(extra_holidays=None):
 from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
 known_holidays = dict(extra_holidays or {})
 def _is_governed_day(day):
  if day.weekday() >= 5:
   return False
  iso = day.isoformat()
  if iso in known_holidays:
   return False
  ev = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=iso)
  return not (isinstance(ev, dict) and iso in (ev.get("holidays") or {}))
 return _latest_closed_session(_is_governed_day)
def _official_cash_recovery_fields(extra_holidays=None):
 if not is_official_cash:
  return {}
 fallback_session = _governed_fallback_session(extra_holidays)
 return {
 "session_date": str(fallback_session),
 **_pending_official_extras(fallback_session),
 }
def _validated_snapshot_holidays():
 valid_holidays = {}
 for _, snap in snaps:
  if not isinstance(snap, dict):
   continue
  cal = snap.get("calendar_evidence") or (snap.get("lineage") or {}).get("calendar_evidence")
  if not cal:
   continue
  c_ok, _, c_norm = validate_taiwan_calendar_evidence(cal, now_dt=now_u)
  if c_ok and isinstance(c_norm, dict):
   valid_holidays.update(c_norm.get("holidays") or {})
 return valid_holidays
if connector_id not in CHIP_CONNECTORS and any(snap is None for _, snap in snaps):
 recovery_fields = _official_cash_recovery_fields(_validated_snapshot_holidays())
 if force:
  emit("proceed", **recovery_fields)
 emit(
 "proceed",
 reason="snapshot_missing",
 symbols=[sym for sym, snap in snaps if snap is None],
 **recovery_fields,
 )
from services.source_ingestion.chip_publication_schedule import (
CHIP_PUBLICATION_SCHEDULES, company_profile_collected_today, evaluate_chip_provider_session,
expected_finmind_fundamental_period_ends, latest_published_chip_session,
)
CATCHUP_CHIP_CONNECTORS = set(CHIP_PUBLICATION_SCHEDULES) | {"tw-finmind-broker-daily-report"}
is_dateless_chip = connector_id in CHIP_PUBLICATION_SCHEDULES and CHIP_PUBLICATION_SCHEDULES[connector_id].body_date_field is None
holidays, calendars = {}, {}
cd = dict(connector_id=connector_id, dataset=bounded_dataset)
def _cal_err(d): emit("error", reason="calendar_evidence_missing_for_dateless_chip" if is_dateless_chip else "calendar_evidence_missing", detail=str(d), **cd)
if connector_id not in CATCHUP_CHIP_CONNECTORS:
 if connector_id in CHIP_CONNECTORS and all(snap is None for _, snap in snaps):
  from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
  c_ok, c_err, c_norm = validate_taiwan_calendar_evidence(governed_taiwan_calendar_evidence(venue="TWSE", trade_date=d_str), now_dt=now_u)
  if not c_ok:
   emit("proceed", reason="calendar_evidence_refresh_needed", detail=str(c_err), **cd)
  holidays.update(c_norm.get("holidays") or {})
 else:
  first_calendar_err = None
  for symbol, snap in snaps:
   if snap is None: continue
   cal = snap.get("calendar_evidence") or (snap.get("lineage") or {}).get("calendar_evidence")
   c_ok, c_err, c_norm = validate_taiwan_calendar_evidence(cal, now_dt=now_u) if cal else (False, "snapshot missing calendar evidence", None)
   if not c_ok:
    if first_calendar_err is None: first_calendar_err = str(c_err)
    continue
   calendars[symbol] = cal
   holidays.update(c_norm.get("holidays") or {})
  if first_calendar_err is not None:
   print(f"refresh needed: existing snapshot calendar evidence unusable: {first_calendar_err}", file=sys.stderr)
   emit("proceed", reason="calendar_evidence_refresh_needed", detail=first_calendar_err, **_official_cash_recovery_fields(holidays))
def is_session_day(day):
 iso = day.isoformat()
 if connector_id not in CATCHUP_CHIP_CONNECTORS:
  return day.weekday() < 5 and iso not in holidays
 from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
 c_ok, c_err, c_norm = validate_taiwan_calendar_evidence(governed_taiwan_calendar_evidence(venue="TWSE", trade_date=iso), now_dt=now_u)
 if not c_ok:
  if (now_t.date() - day).days <= 20: _cal_err(f"calendar does not cover {iso}: {c_err}")
  return day.weekday() < 5
 holidays.update(c_norm.get("holidays") or {})
 return is_governed_cal_session(day, c_norm)
is_session_day.authoritative_weekends = True
if connector_id in CATCHUP_CHIP_CONNECTORS: is_session_day(now_t.date())
session_date = _latest_closed_session(is_session_day)
session_close = datetime(session_date.year, session_date.month, session_date.day, 13, 30, tzinfo=tz).astimezone(timezone.utc)
profile = TW_CHIP_REFRESH_PROFILES.get(connector_id)
is_finmind_fundamental = profile is not None and profile.get("base") == "tw-finmind-fundamentals"
is_company_profile = profile is not None and bool(profile.get("company_profile"))
if connector_id == "tw-finmind-broker-daily-report" or is_finmind_fundamental:
 from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
 session_date = latest_published_broker_session(now_u, is_session_day=is_session_day)
 session_close = datetime(session_date.year, session_date.month, session_date.day, 18, 0, tzinfo=tz).astimezone(timezone.utc)
elif connector_id in CHIP_PUBLICATION_SCHEDULES:
 session_date = latest_published_chip_session(connector_id, now_u, is_session_day=is_session_day)
 session_close = datetime(session_date.year, session_date.month, session_date.day, 13, 30, tzinfo=tz).astimezone(timezone.utc)
if is_dateless_chip:
 sch = CHIP_PUBLICATION_SCHEDULES[connector_id]
 if is_session_day(now_t.date() - timedelta(days=sch.publication_day_offset)) and sch.earliest_observed_publication_time_taipei <= now_t.time() < sch.publication_time_taipei:
  emit("skipped", reason="provider_rebuild_window", **cd, checked_at=now_u.isoformat())
if force:
 if d_str in holidays and connector_id not in CATCHUP_CHIP_CONNECTORS: emit("skipped", reason="holiday", checked_at=now_u.isoformat())
 if connector_id in CATCHUP_CHIP_CONNECTORS: emit("proceed", **cd, session_date=str(session_date))
 if is_official_cash: emit("proceed", session_date=str(session_date), **_pending_official_extras(session_date))
 emit("proceed")
if connector_id in CHIP_CONNECTORS:
 if connector_id not in CATCHUP_CHIP_CONNECTORS and not is_session_day(now_t.date()):
  emit("skipped", reason="holiday" if d_str in holidays else "weekend", **cd, checked_at=now_u.isoformat())
 readback_payload = None
 try:
  rb_url = (
  f"{api_url}/api/source-ingest/controller/readback?"
  f"connector_id={urllib.parse.quote(connector_id)}&dataset={urllib.parse.quote(bounded_dataset)}"
  )
  rb_req = urllib.request.Request(rb_url, headers={"Accept": "application/json"})
  with _urlopen_waiting_for_source_ingest(rb_req) as rb_resp:
   readback_payload = json.loads(rb_resp.read().decode("utf-8"))
  if not isinstance(readback_payload, dict) or not isinstance(readback_payload.get("connectors"), list):
   raise ValueError("readback has no connectors list")
 except urllib.error.HTTPError as exc:
  if exc.code != 404:
   emit("error", reason="readback_lookup_failed", detail=f"HTTP {exc.code}: {exc.reason}", **cd)
 except Exception as exc:
  emit("error", reason="readback_lookup_failed", detail=f"{type(exc).__name__}: {exc}", **cd)
 taifex_conn = next(
 (
 item
 for item in ((readback_payload or {}).get("connectors") or [])
 if isinstance(item, dict) and item.get("connector_id") == connector_id
 ),
 None,
 )
 if taifex_conn is None:
  emit("proceed", reason="dataset_missing", **cd, session_date=str(session_date))
 latest_record = taifex_conn.get("latest_source_record") if isinstance(taifex_conn.get("latest_source_record"), dict) else {}
 provenance = latest_record.get("provenance") if isinstance(latest_record.get("provenance"), dict) else {}
 metadata = latest_record.get("metadata") if isinstance(latest_record.get("metadata"), dict) else {}
 freshness = taifex_conn.get("freshness") if isinstance(taifex_conn.get("freshness"), dict) else {}
 latest_receipt = freshness.get("latest_receipt") if isinstance(freshness.get("latest_receipt"), dict) else {}
 _lrs,_lrr=str(latest_receipt.get("status") or "").strip().lower(),str((freshness.get("latest_run") or {}).get("status") or "").strip().lower() if isinstance(freshness.get("latest_run"),dict) else ""
 if (_lrs and _lrs!="completed") or latest_receipt.get("typed_failure") is not None or (_lrr and _lrr!="completed"):emit("proceed",reason="coverage_incomplete",**cd,session_date=str(session_date))
 source_id = str(latest_record.get("source_id") or "")
 record_dataset = str(provenance.get("dataset") or metadata.get("dataset") or "")
 schema_hash = str(provenance.get("schema_hash") or metadata.get("schema_hash") or "")
 if profile is not None:
  if is_finmind_fundamental:
   allowed_prefixes = (f"finmind:{bounded_dataset}:", f"tw-official:{bounded_dataset}:")
  else:
   prefix = "tw-taifex" if profile["base"] == "tw-taifex-futures-options-chip" else "tw-official"
   allowed_prefixes = (f"{prefix}:{bounded_dataset}:",)
  if (schema_hash != profile["schema_hash"]
  or not source_id.startswith(allowed_prefixes)
  or (profile.get("venues") and metadata.get("venue") not in profile["venues"])):
   emit("proceed", reason="dataset_missing", **cd, session_date=str(session_date))
 if (
 not latest_record
 or latest_record.get("status") not in (None, "", "normalized", "valid")
 or (connector_id == "tw-taifex-futures-options-chip" and not source_id.startswith(f"tw-taifex:{bounded_dataset}:"))
 or record_dataset != bounded_dataset
 or (bounded_dataset == "taifex_ssf_contracts" and schema_hash not in ("", "tw_taifex_ssf_contracts.v1"))
 ):
  emit("proceed", reason="dataset_missing", **cd, session_date=str(session_date))
 obs_raw = (
 freshness.get("last_success_at")
 or latest_receipt.get("finished_at")
 or latest_receipt.get("created_at")
 or provenance.get("ingest_time")
 or metadata.get("ingest_time")
 )
 record_session_date, _session_err = derive_chip_record_provider_session(
 connector_id,
 metadata,
 provenance,
 latest_receipt,
 freshness,
 is_session_day=is_session_day,
 )
 obs_dt = None
 if obs_raw:
  try:
   obs_dt = datetime.fromisoformat(str(obs_raw).replace("Z", "+00:00"))
  except ValueError:
   obs_dt = None
 if is_finmind_fundamental:
  expected_periods = set(expected_finmind_fundamental_period_ends(bounded_dataset, session_date))
  run_session_raw = (
  metadata.get("as_of_date")
  or (metadata.get("ingest_job") or {}).get("run_date")
  or (metadata.get("refresh_coverage") or {}).get("window_end")
  or provenance.get("trade_date")
  )
  run_session_date = None
  if run_session_raw:
   try:
    run_session_date = date.fromisoformat(str(run_session_raw)[:10])
   except ValueError:
    run_session_date = None
  if bounded_dataset == "tw_valuation_bwibbu":
   effective_session = record_session_date or run_session_date
   session_ok = (
   effective_session == session_date
   and (run_session_date is None or run_session_date == session_date)
   )
  else:
   session_ok = (
   record_session_date in expected_periods
   and (run_session_date is None or run_session_date == session_date)
   )
  if not session_ok or obs_dt is None or obs_dt < session_close:
   emit("proceed", reason="closed_session_missing", **cd, session_date=str(session_date))
 elif is_company_profile:
  if not company_profile_collected_today(obs_dt, now_u):
   emit("proceed", reason="company_profile_not_collected_today", **cd)
 elif connector_id in CHIP_PUBLICATION_SCHEDULES:
  verdict = evaluate_chip_provider_session(
  connector_id,
  provider_session=record_session_date,
  now=now_u,
  is_session_day=is_session_day,
  )
  effective_close = (
  datetime(record_session_date.year, record_session_date.month, record_session_date.day, 13, 30, tzinfo=tz).astimezone(timezone.utc)
  if record_session_date is not None and verdict.status == "published_early"
  else session_close
  )
  if verdict.status not in {"published", "published_early"} or obs_dt is None or obs_dt < effective_close:
   emit("proceed", reason="closed_session_missing", **cd, session_date=str(session_date))
  run_id, stored = str(latest_receipt.get("ingest_run_id") or "").strip(), latest_receipt.get("normalized_count")
  if not run_id or str(provenance.get("source_ingest_run_id") or "").strip() != run_id or type(stored) is not int or stored < 1:
   emit("proceed", reason="coverage_incomplete", **cd, session_date=str(session_date))
  if connector_id in FULL_MARKET_CHIP_CONNECTOR_IDS:
   if chip_row_coverage_outcome(connector_id, metadata, stored, record_session_date, record_session_date)["status"] != "complete":
    emit("proceed", reason="coverage_incomplete", **cd, session_date=str(session_date))
 elif record_session_date != session_date or obs_dt is None or obs_dt < session_close:
  emit("proceed", reason="closed_session_missing", **cd, session_date=str(session_date))
 if connector_id == "tw-taifex-futures-options-chip" and chip_ssf_scope_error(metadata, symbols, latest_receipt, provenance, record_session_date, source_id):
  emit("proceed", reason="coverage_incomplete", **cd, session_date=str(session_date))
 if connector_id in CHIP_PUBLICATION_SCHEDULES and connector_id != "tw-finmind-broker-daily-report":
  try:
   with _urlopen_waiting_for_source_ingest(urllib.request.Request(f"{api_url}/api/source-ingest/receipts?connector_id={urllib.parse.quote(connector_id)}", headers={"Accept": "application/json"})) as r:
    stored_receipts = json.loads(r.read().decode("utf-8"))["receipts"]
  except Exception:
   emit("proceed", reason="coverage_readback_unavailable", **cd, session_date=str(session_date))
  if chip_receipt_storage_error(connector_id, bounded_dataset, stored_receipts, run_id, record_session_date, stored, metadata, freshness.get("latest_run")):
   emit("proceed", reason="coverage_incomplete", **cd, session_date=str(session_date))
 if connector_id == "tw-finmind-broker-daily-report":
  records_path = os.environ.get("FINMIND_SOURCE_RECORDS_PATH", "").strip()
  try:
   if not records_path:
    raise RuntimeError("authenticated source-records readback unavailable")
   with open(records_path, encoding="utf-8") as rec_file:
    all_records = json.load(rec_file).get("source_records") or []
  except Exception:
   emit("proceed", reason="coverage_readback_unavailable", **cd, session_date=str(session_date))
  _seen, missing_syms, covered_syms, _pm = finmind_coverage(
  all_records, symbols,
  accept=lambda rec: rec.get("connector_id") == connector_id,
  expected_date=str(session_date),
  )
  if not _seen or missing_syms:
   emit(
   "proceed",
   reason="coverage_incomplete",
   connector_id=connector_id,
   dataset=bounded_dataset,
   session_date=str(session_date),
   covered_symbols=covered_syms,
   missing_symbols=missing_syms,
   )
 if {"tw-finmind-monthly-revenue":"tw_monthly_revenue","tw-finmind-quarterly-statements":"tw_financial_statement"}.get(connector_id) == bounded_dataset:
  bmap = (readback_payload or {}).get("frontier_backlog_by_connector")
  b_cnt = int(bmap.get(connector_id) or 0) if isinstance(bmap, dict) else 0
  if b_cnt > 0:
   try:
    f_items = []
    for fs in ("queued", "retry", "running"):
     with _urlopen_waiting_for_source_ingest(urllib.request.Request(f"{api_url}/api/source-ingest/frontier?status={fs}", headers={"Accept": "application/json"})) as r:
      fp = json.loads(r.read().decode("utf-8"))
     if not isinstance(fp, dict) or not isinstance(fp.get("frontier"), list): raise ValueError(f"frontier response missing list for status={fs}")
     f_items.extend(fp["frontier"])
   except Exception as exc:
    emit("error", reason="frontier_lookup_failed", detail=str(exc), **cd, session_date=str(session_date))
   due_ids, fut_ids, blk_ids = [], [], []
   for it in f_items:
    if not isinstance(it, dict) or it.get("connector_id") != connector_id: continue
    st = str(it.get("status") or "")
    if st not in {"queued", "retry", "running"}: continue
    jp = it.get("job_parameters") if isinstance(it.get("job_parameters"), dict) else {}
    if str(jp.get("dataset") or "").strip() not in ("", bounded_dataset): continue
    fid = str(it.get("frontier_id") or "")
    av_dt, av_ok = None, True
    av_raw = str(it.get("available_at") or "").strip()
    if av_raw:
     try:
      av_dt = datetime.fromisoformat(av_raw.replace("Z", "+00:00"))
      av_dt = (av_dt.replace(tzinfo=timezone.utc) if av_dt.tzinfo is None else av_dt).astimezone(timezone.utc)
     except ValueError: av_ok = False
    ir_d, ir_ok = None, True
    ir_raw = str(jp.get("run_date") or jp.get("date") or "").strip()[:10]
    if ir_raw:
     try: ir_d = date.fromisoformat(ir_raw)
     except ValueError: ir_ok = False
    if not av_ok or not ir_ok or st == "running": blk_ids.append(fid)
    elif st in {"queued", "retry"} and (av_dt is None or av_dt <= now_u) and (ir_d is None or ir_d <= session_date): due_ids.append(fid)
    elif st == "queued" and int(it.get("attempts") or 0) == 0 and not it.get("last_error") and ((av_dt is not None and av_dt > now_u) or (ir_d is not None and ir_d > session_date)): fut_ids.append(fid)
    else: blk_ids.append(fid)
   be = dict(**cd, session_date=str(session_date), checked_at=now_u.isoformat())
   if blk_ids: emit("error", reason="unresolved_frontier_not_runnable", unresolved_frontier_ids=blk_ids, backlog_count=b_cnt, **be)
   if due_ids: emit("proceed", reason="pending_frontier_page", pending_frontier_ids=due_ids, source_id=source_id, **be)
   if not fut_ids: emit("error", reason="unresolved_frontier_not_runnable", unresolved_frontier_ids=[], backlog_count=b_cnt, **be)
   emit("noop", reason="already_fresh", source_id=source_id, deferred_future_frontier_ids=fut_ids, **be)
 st, rsn = ("noop", "already_fresh") if is_session_day(now_t.date()) else ("skipped", "holiday" if d_str in holidays else "weekend")
 emit(st, reason=rsn, **cd, session_date=str(session_date), source_id=source_id, checked_at=now_u.isoformat())
missing = []
admission_failure = None
for symbol, snap in snaps:
 ev_dt = datetime.fromisoformat(snap["event_time"].replace("Z", "+00:00"))
 obs = snap.get("observed_at")
 obs_dt = datetime.fromisoformat(obs.replace("Z", "+00:00")) if obs else None
 if ev_dt.astimezone(tz).date() < session_date or not obs_dt or obs_dt < session_close:
  missing.append(symbol)
  continue
 ok, reason, detail = evaluate_taiwan_market_freshness(
 event_time_dt=ev_dt,
 now_dt=now_u,
 refresh_receipt_dt=obs_dt,
 lineage=snap.get("lineage") or {},
 max_refresh_age_seconds=86400,
 calendar_evidence=calendars[symbol],
 )
 if not ok:
  admission_failure = admission_failure or f"{symbol}: {reason}: {detail}"
if missing:
 missing_extras = _pending_official_extras(session_date)
 emit("proceed", reason="closed_session_missing", session_date=str(session_date), symbols=missing, **missing_extras)
if admission_failure:
 emit("error", reason="existing_snapshot_admission_failed", detail=admission_failure)
pending_official, pending_session_symbols, prior_session_pending = _collect_pending_official(session_date)
if pending_official:
 pending_kwargs = {
 "session_date": str(session_date),
 "pending_trade_dates": sorted(pending_official),
 "pending_session_symbols": pending_session_symbols,
 "symbols": sorted({sym for syms in pending_official.values() for sym in syms}),
 "checked_at": now_u.isoformat(),
 }
 if prior_session_pending:
  pending_kwargs["prior_session_pending"] = prior_session_pending
 emit(
 "proceed",
 reason="official_rows_missing_collector_only",
 **pending_kwargs,
 )
if now_t.weekday() >= 5:
 emit("skipped", reason="weekend", checked_at=now_u.isoformat())
if d_str in holidays:
 emit("skipped", reason="holiday", checked_at=now_u.isoformat())
if now_t.time() < time(13, 30):
 emit("skipped", reason="session_not_closed", checked_at=now_u.isoformat())
emit("noop", reason="already_fresh", session_date=str(session_date), snapshot_id=snaps[0][1].get("snapshot_id"), checked_at=now_u.isoformat())
PREFLIGHT_PY
  local preflight_rc=$?
  [[ -z "${finmind_records_file}" ]] || rm -f "${finmind_records_file}"
  [[ -z "${monitored_close_file}" ]] || rm -f "${monitored_close_file}"
  return "${preflight_rc}"
}

# Monotonic clock is a function so deadline tests advance a deterministic clock without sleeping.
source_ingest_restore_clock() {
  python3 -c 'import time; print(int(time.monotonic()))'
}

# Restore readiness can exceed 300s after a recreate. 420s + 5s diagnostic read, 120s
# posture recheck and 5s final read leave 50s within the 600s restore reserve.
# Curl time counts; calls are capped at 5s. 75 = readiness exhaustion only.
wait_for_source_ingest_restore_readiness() {
  local deadline now remaining call_bound pause started
  started="$(source_ingest_restore_clock)"
  deadline=$(( started + 420 ))
  while :; do
    now="$(source_ingest_restore_clock)"; remaining=$((deadline - now))
    if (( remaining > 0 )); then
      call_bound=5; (( remaining >= call_bound )) || call_bound="${remaining}"
      if curl -fsS --max-time "${call_bound}" --connect-timeout "${call_bound}" "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/readyz" >/dev/null; then
        info "source-ingest restore readiness after $(( $(source_ingest_restore_clock) - started ))s" >&2
        return 0
      fi
      now="$(source_ingest_restore_clock)"; remaining=$((deadline - now))
    fi
    if (( remaining <= 0 )); then
      # One diagnostic read so a failed restore names the failing /readyz dependency in the run log.
      info "source-ingest restore not ready after $(( now - started ))s: $(curl -sS --max-time 5 --connect-timeout 5 "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/readyz" 2>/dev/null | source_ingest_readyz_failure_summary)" >&2
      return 75
    fi
    pause=5; (( remaining >= pause )) || pause="${remaining}"
    sleep "${pause}"
  done
}

# TW-REFRESH-BOUNDED-ENTER-READINESS-20261130 (run 46323645365):
# A bounded runtime stops the steady controller, so the /readyz heartbeat goes stale
# (also during a cold start when restore had to recreate source-ingest): a 503 whose only failing
# dependency is source_freshness with controller_stale=true counts as ready; every
# other 503 or non-JSON answer fails. Prints "ready" or "controller_stale".
source_ingest_readyz_failure_summary() {
  python3 -c 'import json, sys
raw = sys.stdin.read()
try:
    payload = json.loads(raw)
except ValueError:
    print("no_answer" if not raw.strip() else "non_json_answer")
    sys.exit(0)
if not isinstance(payload, dict):
    print("non_json_answer")
    sys.exit(0)
parts = []
deps = payload.get("dependencies") if isinstance(payload.get("dependencies"), dict) else {}
statuses = {"ok", "degraded", "error", "unavailable", "failed", "stale", "degraded_data", "not_observed"}
reasons = {"controller_stale", "controller_readback_warming", "controller_state_missing", "controller_state_exceeds_readiness_budget"}
error_types = {"OSError", "FileNotFoundError", "PermissionError", "ValueError", "RuntimeError", "TypeError", "KeyError", "JSONDecodeError"}
known = {"source_search_posture", "source_freshness", "snapshot_lookup"}
for name in sorted(known & deps.keys()):
    dep = deps[name]
    dep = dep if isinstance(dep, dict) else {}
    status = str(dep.get("status") or "ok").lower()
    if status not in {"degraded", "error", "unavailable", "failed"}:
        continue
    facts = []
    if dep.get("reason") is not None:
        reason = dep["reason"]
        facts.append("reason=" + (reason if isinstance(reason, str) and reason in reasons else "other"))
    for key in ("controller_stale", "controller_heartbeat_age_seconds", "controller_readback_ready", "warm"):
        value = dep.get(key)
        if type(value) is bool or (key == "controller_heartbeat_age_seconds" and type(value) is int and 0 <= value <= 10**12):
            facts.append(f"{key}={value}")
    if dep.get("warm_error") is not None:
        kind = str(dep["warm_error"]).partition(":")[0]
        facts.append("warm_error_type=" + (kind if kind in error_types else "other"))
    extra = ",".join(facts)
    parts.append(f"{name}:{status}" + (f"({extra})" if extra else ""))
if deps.keys() - known:
    parts.append("unknown_dependencies=" + str(len(deps.keys() - known)))
status = payload.get("status")
status = status if isinstance(status, str) and status in statuses else "unknown"
live = str(payload["live"]) if type(payload.get("live")) is bool else "unknown"
print("status=" + status + " live=" + live + " failing=" + (";".join(parts) or "none"))'
}

source_ingest_bounded_ready_verdict() {
  python3 -c 'import json, sys
try:
    payload = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(1)
if not isinstance(payload, dict):
    sys.exit(1)
deps = payload.get("dependencies")
if not isinstance(deps, dict) or any(not isinstance(dep, dict) for dep in deps.values()):
    sys.exit(1)
failing = sorted(
    name for name, dep in deps.items()
    if str((dep if isinstance(dep, dict) else {}).get("status") or "ok").lower() in {"degraded", "error", "unavailable", "failed"}
)
if str(payload.get("status") or "").lower() == "ok" and payload.get("live") is True and not failing:
    print("ready")
    sys.exit(0)
freshness = deps.get("source_freshness") if isinstance(deps.get("source_freshness"), dict) else {}
if (
    payload.get("live") is True
    and str(payload.get("status") or "").lower() == "degraded"
    and failing == ["source_freshness"]
    and freshness.get("status") == "degraded"
    and freshness.get("controller_stale") is True
    and freshness.get("reason") == "controller_stale"
    and freshness.get("warm_error") is None
    and freshness.get("controller_readback_ready", True) is not False
):
    print("controller_stale")
    sys.exit(0)
sys.exit(1)'
}

# Waits on a monotonic deadline (SOURCE_INGEST_BOUNDED_READY_SECONDS, default 600s: more than twice
# the slowest cold start seen) for source-ingest inside a bounded window; status 75 when it ends.
wait_for_bounded_source_ingest_readiness() {
  local deadline now remaining call_bound pause answer code body="" verdict started
  started="$(source_ingest_restore_clock)"
  deadline=$(( started + ${SOURCE_INGEST_BOUNDED_READY_SECONDS:-600} ))
  while :; do
    now="$(source_ingest_restore_clock)"; remaining=$((deadline - now))
    if (( remaining <= 0 )); then
      info "source-ingest not ready for the bounded runtime after $(( now - started ))s: $(printf '%s' "${body}" | source_ingest_readyz_failure_summary)" >&2
      return 75
    fi
    call_bound=5; (( remaining >= call_bound )) || call_bound="${remaining}"
    code=""; body=""; verdict=""
    if answer="$(curl -sS -w '\n%{http_code}' --max-time "${call_bound}" --connect-timeout "${call_bound}" "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/readyz" 2>/dev/null)"; then
      code="${answer##*$'\n'}"; body="${answer%$'\n'*}"
      # Match the health contract in both directions; never accept an incomplete or non-JSON response.
      if [[ ( "${code}" == "200" || "${code}" == "503" ) && -n "${body}" ]]; then
        verdict="$(printf '%s' "${body}" | source_ingest_bounded_ready_verdict)" || verdict=""
        if [[ ! ( "${code}" == "200" && "${verdict}" == "ready" ) && ! ( "${code}" == "503" && "${verdict}" == "controller_stale" ) ]]; then
          verdict=""
        fi
      fi
    fi
    if [[ -n "${verdict}" ]]; then
      info "source-ingest ready for the bounded runtime after $(( $(source_ingest_restore_clock) - started ))s (${verdict})" >&2
      return 0
    fi
    now="$(source_ingest_restore_clock)"; remaining=$((deadline - now))
    if (( remaining <= 0 )); then
      info "source-ingest not ready for the bounded runtime after $(( now - started ))s: $(printf '%s' "${body}" | source_ingest_readyz_failure_summary)" >&2
      return 75
    fi
    pause=5; (( remaining >= pause )) || pause="${remaining}"
    sleep "${pause}"
  done
}

# Drops the bounded posture (status 3 = an image without one).
source_ingest_runtime_posture_clear() {
  local rc=0
  [[ -n "${1:-}" ]] || return 0
  docker exec -i "$1" sh -c 'test -e "${SOURCE_INGEST_RUNTIME_POSTURE_DIR:-/nonexistent}/applied.json" || exit 3; exec python3 -c "from services.source_ingestion.runtime import runtime_posture_client as c; raise SystemExit(c(\"$1\"))"' posture clear >/dev/null || rc=$?
  (( rc == 0 || rc == 3 ))
}

manage_source_ingest_refresh_runtime() {
  local env_path="$1" action="$2" img_id="$3" arg="${4:-}"
  python3 - "${env_path}" "${action}" "${img_id}" "${arg}" <<'PY'
import json, os, re, subprocess, sys
path, action, expected_img, arg = sys.argv[1:5]
with open(path, "r", encoding="utf-8") as f:
    pre_list = json.load(f)
env = dict(x.split("=", 1) for x in pre_list if "=" in x)
for k in ("PATH", "HOME", "USER", "DOCKER_HOST", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"):
    if k in os.environ and k not in env:
        env[k] = os.environ[k]
for k in ("SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS", "SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS", "SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS", "SOURCE_INGEST_BOUNDED_DATASET"):
    env.pop(k, None)
cmd = ["docker", "compose", "-p", "pantheon", "-f", "docker-compose.yml"]
if action == "bounded":
    allowed_hosts = os.environ.get("PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS") or "openapi.twse.com.tw,www.tpex.org.tw"
    max_records = (os.environ.get("SOURCE_INGEST_MAX_RECORDS") or env.get("SOURCE_INGEST_MAX_RECORDS") or "100").strip()
    env.update({"PANTHEON_EXTERNAL_EGRESS": "allowlist", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": allowed_hosts, "SOURCE_INGEST_CONTROLLER_MODE": "reconcile_and_pull", "SOURCE_INGEST_MAX_RECORDS": max_records})
    if arg:
        env["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] = arg
    bounded_dataset = os.environ.get("SOURCE_INGEST_BOUNDED_DATASET") or ""
    if bounded_dataset:
        env["SOURCE_INGEST_BOUNDED_DATASET"] = bounded_dataset
    # A supplied FINMIND_API_TOKEN overrides the recorded one for this window only;
    # restore rebuilds the recorded pre-environment.
    needs_finmind_token = os.environ.get("PANTHEON_BOUNDED_RUNTIME_FINMIND_TOKEN") == "true" or os.environ.get("SOURCE_INGEST_BOUNDED_CONNECTOR_ID") in ("tw-finmind-broker-daily-report", "tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements", "tw-finmind-valuation", "tw-finmind-kbar-1m")
    if needs_finmind_token:
        finmind_token = os.environ.get("FINMIND_API_TOKEN") or ""
        if not finmind_token:
            raise SystemExit("FINMIND_API_TOKEN is required for the FinMind bounded refresh")
        env["FINMIND_API_TOKEN"] = finmind_token
elif action == "restore":
    # Restore the steady posture: allowlist with exactly the collector host
    # (named deployment variable); deny only when no collector host is configured.
    steady_host = (env.get("PANTHEON_COLLECTOR_HOST") or os.environ.get("PANTHEON_COLLECTOR_HOST") or "").strip().lower()
    if steady_host and not (len(steady_host) <= 253 and re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*", steady_host)):
        raise SystemExit("PANTHEON_COLLECTOR_HOST must be exactly one valid hostname; not restoring")
    # Keep an explicitly configured continuous Collector pull; never reset it to
    # reconcile_only. It is only valid with the exact collector host egress.
    steady_mode = (os.environ.get("SOURCE_INGEST_RESTORE_CONTROLLER_MODE") or env.get("SOURCE_INGEST_CONTROLLER_MODE") or "").strip()
    if steady_mode != "collector_steady_pull" or not steady_host:
        steady_mode = "reconcile_only"
    env.update({
        "PANTHEON_EXTERNAL_EGRESS": "allowlist" if steady_host else "deny",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS": steady_host,
        "SOURCE_INGEST_CONTROLLER_MODE": steady_mode,
    })
    # Replace the Compose environment, rather than merge today's defaults into
    # yesterday's runtime. Keep host/process helper variables out of the container.
    controlled = ("PANTHEON_EXTERNAL_EGRESS", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", "SOURCE_INGEST_CONTROLLER_MODE")
    restored_env = dict(x.split("=", 1) for x in pre_list if "=" in x)
    restored_env.update({k: env[k] for k in controlled if k != "SOURCE_INGEST_CONTROLLER_MODE" or k in restored_env})
# "up --no-build" trusts image names and a stale tag can point at a rejected build:
# pin source-ingest to the recorded running image ID, which must exist locally.
POSTURE_SH = ('test -e "${SOURCE_INGEST_RUNTIME_POSTURE_DIR:-/nonexistent}/applied.json" || exit 3; '
              'exec python3 -c "from services.source_ingestion.runtime import runtime_posture_client as c; raise SystemExit(c(\\"$1\\"))"')

def running_container():
    cid = subprocess.check_output(cmd + ["ps", "-q", "source-ingest"], text=True).strip()
    if not cid:
        return "", ""
    image = subprocess.check_output(["docker", "inspect", "--format", "{{.Image}}", cid], text=True).strip()
    return cid, image

def posture(cid, operation, payload=""):
    return subprocess.run(["docker", "exec", "-i", cid, "sh", "-c", POSTURE_SH, "posture", operation],
                          input=payload, text=True, stdout=subprocess.DEVNULL).returncode

def container_env(cid):
    return json.loads(subprocess.check_output(["docker", "inspect", "--format", "{{json .Config.Env}}", cid], text=True).strip())

def intended_env():
    # Compare against the intended restored environment: pre env with only the
    # restore-controlled keys replaced; image/other env invariants stay strict.
    # SOURCE_INGEST_CONTROLLER_MODE is only passed to the scheduler service in
    # docker-compose.yml, never the source-ingest container, so it is expected
    # only when the recorded pre-environment carried it. Egress keys stay strict.
    pre_keys = {x.split("=", 1)[0] for x in pre_list}
    intended = {x for x in pre_list if x.split("=", 1)[0] not in controlled}
    return intended | {f"{k}={env[k]}" for k in controlled if k != "SOURCE_INGEST_CONTROLLER_MODE" or k in pre_keys}

# Never recreated or stopped: the serving process takes the run's posture.
if action == "bounded":
    cid, current_img = running_container()
    if not cid:
        raise SystemExit("source-ingest container not found")
    if current_img != expected_img:
        raise SystemExit(f"source-ingest container image ID {current_img} != expected {expected_img}")
    keys = ["PANTHEON_EXTERNAL_EGRESS", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", "SOURCE_INGEST_MAX_RECORDS"]
    if needs_finmind_token:
        keys.append("FINMIND_API_TOKEN")
    if arg:
        keys.append("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS")
    rc = posture(cid, "apply", json.dumps({k: env[k] for k in keys if k in env}))
    if rc != 0:
        raise SystemExit(f"source-ingest did not accept the bounded posture (status {rc}); not recreating it")
    raise SystemExit(0)

# Restore: drop the posture; recreate only a container that is not the steady one.
force = []
cid, current_img = running_container()
if cid:
    if posture(cid, "clear") not in (0, 3):
        force = ["--force-recreate"]
    elif current_img == expected_img and set(container_env(cid)) == intended_env():
        health = subprocess.check_output(["docker", "inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{end}}", cid], text=True).strip()
        if health != "unhealthy":
            raise SystemExit(0)
if expected_img:
    import atexit, shutil, tempfile
    pin_dir = tempfile.mkdtemp(prefix="source-ingest-pin-")
    atexit.register(shutil.rmtree, pin_dir, ignore_errors=True)
    pin_file = os.path.join(pin_dir, "source-ingest-pin.json")
    with open(pin_file, "w", encoding="utf-8") as f:
        os.chmod(pin_file, 0o600)
        json.dump({"services": {"source-ingest": {"image": expected_img, "pull_policy": "never"}}}, f)
    cmd += ["-f", pin_file]
    env_file = os.path.join(pin_dir, "source-ingest-env.yml")
    with open(env_file, "w", encoding="utf-8") as f:
        os.chmod(env_file, 0o600)
        # !override is already used by repository Compose files. $$ protects
        # captured literal dollars (including secrets) from interpolation.
        literal_env = {k: v.replace("$", "$$") for k, v in restored_env.items()}
        f.write("services:\n  source-ingest:\n    environment: !override " + json.dumps(literal_env) + "\n")
    cmd += ["-f", env_file]
    try:
        model = json.loads(subprocess.check_output(cmd + ["config", "--format", "json", "source-ingest"], env=env, text=True))
        ref = (model["services"]["source-ingest"].get("image") or "pantheon-source-ingest")
        resolved = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref],
                                  capture_output=True, text=True, check=True).stdout.strip()
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, AttributeError):
        raise SystemExit("source-ingest compose image reference could not be resolved; not recreating") from None
    if resolved != expected_img:
        raise SystemExit(f"source-ingest compose image {ref} resolves to {resolved} != recorded running image {expected_img}; not recreating")
subprocess.run(cmd + ["up", "-d", "--no-deps", "--no-build", *force, "source-ingest"], env=env, check=True)
cid = subprocess.check_output(cmd + ["ps", "-q", "source-ingest"], text=True).strip()
if not cid:
    raise SystemExit("source-ingest container not found")
current_img = subprocess.check_output(["docker", "inspect", "--format", "{{.Image}}", cid], text=True).strip()
if current_img != expected_img:
    raise SystemExit(f"source-ingest container image ID {current_img} != expected {expected_img}")
post_list = container_env(cid)
intended = intended_env()
if set(intended) != set(post_list):
    # Report only key names, including keys whose value changed; never values.
    added = sorted({x.split("=", 1)[0] for x in set(post_list) - intended})
    removed = sorted({x.split("=", 1)[0] for x in intended - set(post_list)})
    raise SystemExit(f"restored container env mismatch: added={added}, removed={removed}")
PY
  local runtime_rc=$?
  (( runtime_rc == 0 )) || return "${runtime_rc}"
  if [[ "${action}" == "restore" ]]; then
    # "defer_ready": the caller starts the recorded steady scheduler first, then waits itself.
    [[ "${arg}" == "defer_ready" ]] || wait_for_source_ingest_restore_readiness
  elif [[ "${action}" == "bounded" ]]; then
    wait_for_bounded_source_ingest_readiness
  fi
}

recover_bounded_source_refresh_dlq() {
  local force="${1:-false}"
  local connector_id="${2:-tw-twse-tpex-official-market}"
  local timeout_seconds="${3:-${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-1800}}"
  local api_url="${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}"

  if [[ "${force}" != "true" ]]; then
    return 0
  fi

  python3 - "${api_url}" "${connector_id}" "${timeout_seconds}" <<'RECOVER_DLQ_PY'
import json
import os
import sys
import time
import urllib.error
import urllib.request

api_url, connector_id = sys.argv[1:3]
api_url = api_url.rstrip("/")
timeout_arg = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else os.environ.get("SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS", "1800")
try:
    total_budget = float(timeout_arg)
except (ValueError, TypeError):
    total_budget = 1800.0

start_time = time.time()

def request_json(url, data=None, timeout=30):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def is_egress_denied(text):
    if not text or not isinstance(text, str):
        return False
    lower = text.lower()
    return "external egress denied" in lower or "host_not_allowlisted" in lower

try:
    dlq_data = request_json(f"{api_url}/api/source-ingest/dlq", timeout=30)
    frontier_data = request_json(f"{api_url}/api/source-ingest/frontier", timeout=30)
except Exception as exc:
    print(f"[remote-deploy] ERROR: DLQ recovery readback query failed: {exc}", file=sys.stderr)
    raise SystemExit(1) from exc

pending_entries = [
    e for e in (dlq_data.get("entries") or [])
    if isinstance(e, dict) and e.get("status") == "pending"
]
if not pending_entries:
    print("[remote-deploy] no pending DLQ entries; skipping DLQ recovery")
    sys.exit(0)

frontiers_by_id = {
    f.get("frontier_id"): f
    for f in (frontier_data.get("frontier") or [])
    if isinstance(f, dict) and f.get("frontier_id")
}

eligible_entry_ids = []
skipped_entries = []

for entry in pending_entries:
    entry_id = str(entry.get("entry_id") or "")
    event = entry.get("event")
    if not isinstance(event, dict):
        skipped_entries.append((entry_id, "missing nested event structure in DLQ entry"))
        continue
    event_type = event.get("event_type")
    payload = event.get("payload")
    if not isinstance(payload, dict):
        skipped_entries.append((entry_id, "missing payload dict in DLQ event"))
        continue
    entry_connector = str(payload.get("connector_id") or "")
    entry_reason = str(entry.get("reason") or "")
    entry_error = str(payload.get("error") or "")
    entry_frontier_id = str(payload.get("frontier_id") or "")

    if entry_connector != connector_id:
        skipped_entries.append((entry_id, f"different connector ({entry_connector} != {connector_id})"))
        continue
    if event_type != "source_ingestion.scheduled_run_failed":
        skipped_entries.append((entry_id, f"different event_type ({event_type})"))
        continue
    if not (is_egress_denied(entry_reason) or is_egress_denied(entry_error)):
        skipped_entries.append((entry_id, "failure reason is not external egress denial"))
        continue
    if not entry_frontier_id or entry_frontier_id not in frontiers_by_id:
        skipped_entries.append((entry_id, f"frontier {entry_frontier_id} not in frontier readback"))
        continue

    frontier = frontiers_by_id[entry_frontier_id]
    frontier_status = str(frontier.get("status") or "")
    frontier_connector = str(frontier.get("connector_id") or "")
    frontier_error = str(frontier.get("last_error") or "")

    if frontier_connector != connector_id:
        skipped_entries.append((entry_id, f"frontier connector ({frontier_connector} != {connector_id})"))
        continue
    if frontier_status != "failed":
        skipped_entries.append((entry_id, f"frontier status is {frontier_status}, not failed"))
        continue
    if not is_egress_denied(frontier_error):
        skipped_entries.append((entry_id, "frontier last_error is not external egress denial"))
        continue

    eligible_entry_ids.append(entry_id)

for entry_id, reason in skipped_entries:
    print(f"[remote-deploy] pending DLQ entry {entry_id} not eligible for bounded recovery: {reason}")

if not eligible_entry_ids:
    print("[remote-deploy] no eligible egress-denied DLQ entries found for recovery")
    sys.exit(0)

MAX_REPLAY_COUNT = 20
if len(eligible_entry_ids) > MAX_REPLAY_COUNT:
    print(f"[remote-deploy] ERROR: eligible DLQ entry count {len(eligible_entry_ids)} exceeds maximum limit {MAX_REPLAY_COUNT}; refusing replay before mutation", file=sys.stderr)
    raise SystemExit(1)

elapsed = time.time() - start_time
remaining_budget = total_budget - elapsed
if remaining_budget <= 0:
    print(f"[remote-deploy] ERROR: DLQ recovery timeout budget exhausted before replay (budget={total_budget}s, elapsed={elapsed:.2f}s)", file=sys.stderr)
    raise SystemExit(1)

print(f"[remote-deploy] recovering {len(eligible_entry_ids)} eligible egress-denied DLQ entries for {connector_id}: {eligible_entry_ids}")
replay_body = {
    "entry_ids": eligible_entry_ids,
    "reason": f"bounded Taiwan market refresh: recovering {len(eligible_entry_ids)} eligible egress-denied scheduled ingest DLQ entries",
    "actor_id": "bounded-source-refresh",
    "tag": "retry_exhausted",
}

try:
    replay_resp = request_json(f"{api_url}/api/source-ingest/dlq/replay", data=replay_body, timeout=remaining_budget)
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="replace")
    print(f"[remote-deploy] ERROR: DLQ replay API returned HTTP {exc.code}: {body}", file=sys.stderr)
    raise SystemExit(1) from exc
except Exception as exc:
    print(f"[remote-deploy] ERROR: DLQ replay API request failed: {exc}", file=sys.stderr)
    raise SystemExit(1) from exc

summary = replay_resp.get("summary") or {}
replayed_count = summary.get("applied", 0) or summary.get("total_replayed", 0)
correlated_count = summary.get("correlated_resolution_count", 0)
print(f"[remote-deploy] DLQ replay response: applied={replayed_count} correlated_resolutions={correlated_count}")

try:
    post_dlq = request_json(f"{api_url}/api/source-ingest/dlq", timeout=30)
except Exception as exc:
    print(f"[remote-deploy] ERROR: post-replay DLQ verification read failed: {exc}", file=sys.stderr)
    raise SystemExit(1) from exc

post_entries = {
    e.get("entry_id"): e
    for e in (post_dlq.get("entries") or [])
    if isinstance(e, dict) and e.get("entry_id")
}

SUCCESS_STATUSES = {"replayed", "duplicate_skipped"}
unsuccessful = []
for eid in eligible_entry_ids:
    if eid not in post_entries:
        unsuccessful.append((eid, "missing from post-replay DLQ readback"))
    else:
        st = post_entries[eid].get("status")
        if st not in SUCCESS_STATUSES:
            unsuccessful.append((eid, f"non-success status '{st}'"))

if unsuccessful:
    print(f"[remote-deploy] ERROR: DLQ recovery failed: selected entries not successfully terminalized: {unsuccessful}", file=sys.stderr)
    raise SystemExit(1)

print(f"[remote-deploy] DLQ recovery completed: all {len(eligible_entry_ids)} entries terminalized")
RECOVER_DLQ_PY
}

prepare_bounded_source_refresh_dataset() {
  local connector_id="${1:-}" dataset="${2:-}" active_symbols_csv="${3:-}" cid="${4:-}" pending_symbols_csv="${5:-}" pending_session_date="${6:-}"
  local official_cash_pending=false
  case "${connector_id}:${dataset}" in
    tw-twse-tpex-official-market:|tw-twse-tpex-official-market:tw_price_daily)
      if [[ -z "${pending_symbols_csv}" ]]; then
        return 0
      fi
      dataset="tw_price_daily"
      official_cash_pending=true
      ;;
    tw-official-twse-margin-balances:tw_margin_short_balance|tw-official-tpex-margin-balances:tw_margin_short_balance|tw-official-tpex-institutional-flow:tw_institutional_flow|tw-taifex-institutional-positions:taifex_futures_chip|tw-taifex-put-call:taifex_options_chip|tw-taifex-tx-daily:taifex_tx_daily)
      return 0 ;;
    tw-finmind-monthly-revenue:tw_monthly_revenue|tw-finmind-quarterly-statements:tw_financial_statement|tw-finmind-valuation:tw_valuation_bwibbu)
      ;;
    tw-finmind-monthly-revenue:*|tw-finmind-quarterly-statements:*|tw-finmind-valuation:*)
      error "FinMind fundamentals bounded refresh got unsupported dataset '${dataset:-missing}' for ${connector_id}" ;;
  esac
  if [[ "${official_cash_pending}" == "true" ]]; then
    :
  elif [[ "${connector_id}" == "tw-finmind-broker-daily-report" ]]; then
    [[ "${dataset}" == "tw_broker_top" ]] || error "FinMind bounded refresh requires dataset tw_broker_top, got '${dataset:-missing}'"
  elif [[ "${connector_id}" == tw-finmind-monthly-revenue || "${connector_id}" == tw-finmind-quarterly-statements || "${connector_id}" == tw-finmind-valuation ]]; then
    :
  elif [[ "${connector_id}" != "tw-taifex-futures-options-chip" ]]; then
    return 0
  elif [[ "${dataset}" != "taifex_ssf_contracts" ]]; then
    error "TAIFEX bounded refresh requires dataset taifex_ssf_contracts, got '${dataset:-missing}'"
  fi

  local live_cid=""
  live_cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null || true)"
  if [[ -n "${live_cid}" ]]; then
    cid="${live_cid}"
  fi
  [[ -n "${cid}" ]] || error "running source-ingest container not found for bounded dataset preparation"

  local controller_token="${SOURCE_INGEST_CONTROLLER_TOKEN:-}"
  local token_file="${SOURCE_INGEST_CONTROLLER_TOKEN_FILE:-}"
  if [[ -z "${controller_token}" && -n "${token_file}" ]]; then
    [[ -r "${token_file}" ]] || error "configured SOURCE_INGEST_CONTROLLER_TOKEN_FILE is not readable: ${token_file}"
    controller_token="$(tr -d '\r\n' < "${token_file}")"
  fi
  if [[ -z "${controller_token}" ]]; then
    local raw_token=""
    raw_token="$(docker exec "${cid}" sh -c 'cat /data/source-ingest/controller_token' 2>/dev/null)" \
      || error "failed to read controller_token from running source-ingest container ${cid}"
    controller_token="$(printf '%s' "${raw_token}" | tr -d '\r\n')"
  fi
  [[ -n "${controller_token}" ]] || error "empty controller_token for running source-ingest container ${cid}"

  local api_url="${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}"
  if [[ "${official_cash_pending}" == "true" ]]; then
    SOURCE_INGEST_API_URL="${api_url}" \
    SOURCE_INGEST_CONTROLLER_TOKEN="${controller_token}" \
    SOURCE_INGEST_MAX_RECORDS="${PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS:-${SOURCE_INGEST_MAX_RECORDS:-100}}" \
    SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at:-${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-${refresh_started_at:-}}}" \
    PYTHONPATH="${PANTHEON_REMOTE_DIR:-$(pwd)}:${PYTHONPATH:-}" \
      python3 - "${connector_id}" "${dataset}" "${pending_symbols_csv}" "${pending_session_date}" <<'PREPARE_OFFICIAL_CASH_PENDING_PY' \
      || error "failed to bind pending Taiwan cash symbols for ${connector_id}"
import json, os, re, sys, urllib.error, urllib.request
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, time, timedelta, timezone
from services.source_ingestion.active_universe import DEFAULT_SOURCE_UPDATE_RULES
from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as _cash_session_day
from services.source_ingestion.connectors.taiwan_official import canonical_taiwan_equity_symbol

api_url = (os.environ.get("SOURCE_INGEST_API_URL") or "http://127.0.0.1:18097").rstrip("/")
connector_id, dataset, pending_csv, pending_session_raw = ((sys.argv[i] if len(sys.argv) > i else "").strip() for i in range(1, 5))
controller_token = (os.environ.get("SOURCE_INGEST_CONTROLLER_TOKEN") or "").strip()
if connector_id != "tw-twse-tpex-official-market" or dataset != "tw_price_daily": raise SystemExit(f"Unsupported official cash pending binding profile: {connector_id}:{dataset}")
if not controller_token: raise SystemExit("Missing SOURCE_INGEST_CONTROLLER_TOKEN for official cash pending symbol binding")
pending_symbols = list(dict.fromkeys(canonical_taiwan_equity_symbol(raw) for raw in pending_csv.split(",") if raw.strip()))
if not pending_symbols: raise SystemExit("Empty pending Taiwan cash symbol list")
max_records = int(os.environ.get("SOURCE_INGEST_MAX_RECORDS") or "100")
if max_records < 1: raise SystemExit(f"Invalid SOURCE_INGEST_MAX_RECORDS={max_records}")
if len(pending_symbols) > max_records: raise SystemExit(f"Pending Taiwan cash symbols ({len(pending_symbols)}) exceed bounded max_records ({max_records})")
if pending_session_raw:
  try: run_date = date.fromisoformat(pending_session_raw[:10]).isoformat()
  except ValueError as exc: raise SystemExit(f"Invalid pending Taiwan cash session_date: {pending_session_raw!r}") from exc
else:
  _now, _selected_at = datetime.now(timezone.utc), os.environ.get("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT", "").strip()
  _session_now = _now
  if _selected_at:
    _parsed = datetime.fromisoformat(_selected_at.replace("Z", "+00:00"))
    if _parsed.tzinfo is None or _parsed > _now: raise SystemExit(f"Invalid bounded session selection time: {_selected_at!r}")
    _session_now = _parsed
  _taipei = _session_now.astimezone(timezone(timedelta(hours=8)))
  _cursor = _taipei.date() if _taipei.time() >= time(13, 30) else _taipei.date() - timedelta(days=1)
  for _ in range(20):
    if _cash_session_day(_cursor): break
    _cursor -= timedelta(days=1)
  run_date = _cursor.isoformat()
selected_rule = next((r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == connector_id and r.dataset == dataset), None)
if selected_rule is None: raise SystemExit(f"Missing DEFAULT_SOURCE_UPDATE_RULES entry for {connector_id}:{dataset}")
selected_rule = dataclass_replace(selected_rule, max_symbols_per_run=max_records)
payload = {"members": [{"symbol": sym, "tier": "core_universe", "market": "TW", "reason": "collector_close_pending_official", "metadata": {"mode": "paper", "status": "active"}} for sym in pending_symbols], "rules": [selected_rule.to_dict()], "run_date": run_date, "default_max_symbols_per_job": max_records, "enqueue": True}
headers = {"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {controller_token}"}
req = urllib.request.Request(f"{api_url}/api/source-ingest/active-universe/schedule", data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
try:
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        raw = resp.read().decode("utf-8")
        schedule_resp = json.loads(raw) if raw else {}
except urllib.error.HTTPError as exc: raise SystemExit(f"HTTP {exc.code} from POST {api_url}/api/source-ingest/active-universe/schedule: {exc.read().decode('utf-8', errors='replace')}") from exc
except Exception as exc: raise SystemExit(f"Request POST {api_url}/api/source-ingest/active-universe/schedule failed: {exc}") from exc
enqueued_items = schedule_resp.get("enqueued_items") or schedule_resp.get("enqueued") or []
matching = [it for it in enqueued_items if isinstance(it, dict) and it.get("connector_id") == connector_id and (it.get("job_parameters") or {}).get("dataset") == dataset]
if len(matching) != 1: raise SystemExit(f"Active-universe schedule must enqueue exactly 1 {dataset} item for {connector_id}, got {len(matching)}: {schedule_resp}")
job_params = matching[0].get("job_parameters") or {}
uncovered = [sym for sym in pending_symbols if sym not in {canonical_taiwan_equity_symbol(s) for s in (job_params.get("symbols") or []) if str(s).strip()}]
if uncovered: raise SystemExit(f"Active-universe schedule did not bind all pending Taiwan cash symbols; missing={uncovered}")
if str(job_params.get("run_date") or "").strip()[:10] != run_date: raise SystemExit(f"Active-universe schedule run_date mismatch: {job_params.get('run_date')!r} != {run_date!r}")
PREPARE_OFFICIAL_CASH_PENDING_PY
    info "bound pending Taiwan cash symbols for ${connector_id} (session=${pending_session_date:-auto} symbols=${pending_symbols_csv})"
    return 0
  fi

  BOUNDED_REFRESH_PENDING_OLDER_SESSION="false"
  BOUNDED_REFRESH_PENDING_RUN_DATE=""
  BOUNDED_REFRESH_PENDING_FRONTIER_ID=""
  BOUNDED_REFRESH_SELECTED_FRONTIER_IDS=""
  BOUNDED_REFRESH_SELECTED_RUN_DATE=""
  local schedule_meta_file="" prepare_rc=0 desired_state_json=""
  schedule_meta_file="$(mktemp)"
  desired_state_json="$(
    SOURCE_INGEST_API_URL="${api_url}" \
    SOURCE_INGEST_CONTROLLER_TOKEN="${controller_token}" \
    SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at:-${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-${refresh_started_at:-}}}" \
    BOUNDED_PREPARE_SCHEDULE_META_PATH="${schedule_meta_file}" \
    PYTHONPATH="${PANTHEON_REMOTE_DIR:-$(pwd)}:${PYTHONPATH:-}" \
      python3 - "${connector_id}" "${dataset}" "${active_symbols_csv}" <<'PREPARE_DATASET_PY'
import json, os, re, sys, urllib.error, urllib.request
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from services.source_ingestion.active_universe import DEFAULT_SOURCE_UPDATE_RULES, build_active_universe_job_fanout
from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as _twse_session_day, latest_published_chip_session
from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanBrokerDailyReportAdapter, latest_published_broker_session
from services.source_ingestion.connectors.taiwan_official import TAIFEX_SSF_MAX_RECORDS, TaifexDerivativesChipAdapter

api_url = (os.environ.get("SOURCE_INGEST_API_URL") or "http://127.0.0.1:18097").rstrip("/")
connector_id, dataset, active_symbols_csv = ((sys.argv[i] if len(sys.argv) > i else "").strip() for i in range(1, 4))
controller_token = (os.environ.get("SOURCE_INGEST_CONTROLLER_TOKEN") or "").strip()
FINMIND_FUNDAMENTAL_BOUNDED = {"tw-finmind-monthly-revenue": "tw_monthly_revenue", "tw-finmind-quarterly-statements": "tw_financial_statement", "tw-finmind-valuation": "tw_valuation_bwibbu"}
is_fund = FINMIND_FUNDAMENTAL_BOUNDED.get(connector_id) == dataset
is_finmind = is_fund or (connector_id == "tw-finmind-broker-daily-report" and dataset == "tw_broker_top")
if not is_finmind and (connector_id!="tw-taifex-futures-options-chip" or dataset!="taifex_ssf_contracts"):raise SystemExit(f"Unsupported profile: {connector_id}:{dataset}")
if not controller_token:raise SystemExit("Missing SOURCE_INGEST_CONTROLLER_TOKEN")
raw_symbols=[s.strip() for s in active_symbols_csv.split(",") if s.strip()]
if not raw_symbols:raise SystemExit("No active symbols")
_now,_sel=datetime.now(timezone.utc),os.environ.get("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT","").strip()
_session_now=_now
if _sel:
 try:_p=datetime.fromisoformat(_sel.replace("Z","+00:00"))
 except ValueError:raise SystemExit(f"Invalid session_selected_at: {_sel!r}")
 if _p.tzinfo is None or _p>_now:raise SystemExit(f"Bad session_selected_at: {_sel!r}")
 _session_now=_p
if is_finmind:
 run_date=latest_published_broker_session(_session_now,is_session_day=_twse_session_day).isoformat()
 _ex=os.environ.get("SOURCE_INGEST_BOUNDED_TRADE_DATE","").strip()
 if _ex:
  if _ex>run_date:raise SystemExit(f"Broker date {_ex} is not yet published (latest {run_date})")
  run_date=_ex
else:run_date=latest_published_chip_session(connector_id,_session_now,is_session_day=_twse_session_day).isoformat()
members=[{"symbol":s,"tier":"core_universe","market":"TW","mode":"paper","status":"active"} for s in raw_symbols]
FM_MAX,FM_CAP=25,1000
ssf_bs=max(len(members),50)
fr=[dataclass_replace(r,max_symbols_per_run=FM_MAX if is_finmind else ssf_bs) if not is_fund and r.connector_id==connector_id and r.dataset==dataset else r for r in DEFAULT_SOURCE_UPDATE_RULES]
fanout=build_active_universe_job_fanout(members=members,rules=fr,run_date=run_date,**({} if is_finmind else {"active_paper_symbols":raw_symbols}))
mj=[job for job in (fanout.get("jobs") or []) if isinstance(job,dict) and job.get("connector_id")==connector_id and job.get("dataset")==dataset]
if not mj or(not is_finmind and len(mj)!=1):raise SystemExit(f"Bad fanout jobs ({len(mj)}) for {connector_id}:{dataset}")
sr=next((r for r in fr if r.connector_id==connector_id and r.dataset==dataset),None)
if sr is None:raise SystemExit(f"Missing rule {connector_id}:{dataset}")
contracts=list(dict.fromkeys(str(x).strip() for j in mj for x in(j.get("symbols") or [] if is_finmind else j.get("contracts") or j.get("symbols") or []) if str(x).strip()))
if not is_finmind:
 _b=lambda s:s.strip().upper().removeprefix("EQ:").strip().split(".")[0]
 miss=[c for c in dict.fromkeys(_b(s) for s in raw_symbols if s.strip()) if c and c not in {_b(x) for x in contracts}]
 if miss:raise SystemExit(f"Omitted active symbols: {miss}")
if not contracts:raise SystemExit(f"Empty contracts for {raw_symbols}")
iv=86400
if is_fund:
 from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
 from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanFundamentalsAdapter
 adapter=FinMindTaiwanFundamentalsAdapter(connector_id=connector_id,max_records=500,connector_metadata={"definition_id":connector_id,"refresh_profile":TW_CHIP_REFRESH_PROFILES[connector_id]})
elif is_finmind:adapter=FinMindTaiwanBrokerDailyReportAdapter(connector_id=connector_id)
else:adapter=TaifexDerivativesChipAdapter(connector_id=connector_id,dataset=dataset,contracts=tuple(contracts),max_records=TAIFEX_SSF_MAX_RECORDS)
conn_dict=adapter.connector().to_dict();conn_dict.pop("schema_version",None);fetch_cfg=adapter.fetch_config()
if is_finmind:
 rps=1 if is_fund else int(adapter.max_rank)*2
 per_job_budget=500 if is_fund else rps*FM_MAX
 if per_job_budget>FM_CAP:raise SystemExit(f"FinMind budget {per_job_budget}>{FM_CAP}")
 finmind_batches=[[str(s).strip() for s in(j.get("symbols") or []) if str(s).strip()] for j in mj]
 if not is_fund and any(len(b)*rps>FM_CAP for b in finmind_batches):raise SystemExit("FinMind batch exceeds max_records")
 fetch_cfg={**{k:fetch_cfg[k] for k in("mode","adapter","adapter_config","next_watermark") if k in fetch_cfg},"request":{"dataset":dataset,"symbols": list(finmind_batches[0])},"max_records": per_job_budget}
 conn_dict["secret_ref_id"]="env://FINMIND_API_TOKEN"
else:
 ac,rc=fetch_cfg.get("adapter_config") or {},fetch_cfg.get("request") or {}
 if ac.get("dataset")!=dataset or rc.get("dataset")!=dataset or list(ac.get("contracts") or [])!=contracts or fetch_cfg.get("max_records")!=TAIFEX_SSF_MAX_RECORDS or ac.get("max_records")!=TAIFEX_SSF_MAX_RECORDS:raise SystemExit(f"Bad adapter fetch_config: {fetch_cfg!r}")
def request_json(url: str, *, method: str = "GET", payload: dict | None = None, timeout: float = 30.0) -> dict:
 h={"Accept":"application/json",**({"Authorization":f"Bearer {controller_token}"} if controller_token else {})}
 b=None if payload is None else json.dumps(payload).encode("utf-8")
 if b is not None:h["Content-Type"]="application/json"
 try:
  with urllib.request.urlopen(urllib.request.Request(url,data=b,headers=h,method=method),timeout=timeout) as r:
   raw=r.read().decode("utf-8");return json.loads(raw) if raw else {}
 except urllib.error.HTTPError as exc:raise SystemExit(f"HTTP {exc.code} {method} {url}: {exc.read().decode('utf-8',errors='replace')}") from exc
 except Exception as exc:raise SystemExit(f"{method} {url} failed: {exc}") from exc
dp=Path(os.environ.get("PANTHEON_REMOTE_DIR") or os.getcwd())/"services"/"source_ingestion"/"default_desired_state.json"
desired_payload=json.loads(dp.read_text(encoding="utf-8")) if dp.is_file() else {"authority":"deployment://source-ingest/default-public-market-requirement","personas":[{"created_at":"2026-07-14T00:00:00Z","lifecycle_state":"research_only","mandate":"Maintain a credential-free official Taiwan market reference feed for governed research.","name":"Source Ingest Public Market Baseline","persona_id":"persona-source-ingest-public-market","required_data_sources":[]}],"schema_version":"source_ingest_desired_state.v1"}
tr={"cadence":"daily","connector_candidates":[connector_id],"dataset":dataset,"market":"TW","policy_gates":["require_connector_approved","require_schedule_active","require_source_health_ok","no_live_capital"],"source_class":"live_pull"}
ps,rp=list(desired_payload.get("personas") or []),None
if ps and isinstance(ps[0],dict):
 ps[0]["required_data_sources"]=[r for r in(ps[0].get("required_data_sources") or []) if isinstance(r,dict) and connector_id not in(r.get("connector_candidates") or [])]+[tr]
 desired_payload["personas"]=ps;rp={**ps[0],"required_data_sources":[tr]}
if not is_fund and rp is not None:
 rr=request_json(f"{api_url}/api/source-ingest/persona-source-provisioning/reconcile",method="POST",payload={"persona":rp,"dry_run":False,"authoritative_snapshot":False})
 rs=rr.get("summary") if isinstance(rr,dict) else None
 if isinstance(rs,dict) and any(int(rs.get(k) or 0)>0 for k in("conflicts","unsupported","skipped")):raise SystemExit(f"Persona source reconciliation did not converge for {connector_id}: {rr}")
request_json(f"{api_url}/api/source-ingest/connectors",method="POST",payload={"connector":conn_dict,"fetch":fetch_cfg})
request_json(f"{api_url}/api/source-ingest/connectors/{connector_id}/schedule",method="PUT",payload={"interval_seconds":iv,"enabled":True})
schedule_payload={"members":[{"symbol":s,"tier":"core_universe","market":"TW","reason":"paper_active","metadata":{"mode":"paper","status":"active"}} for s in contracts],"rules":[sr.to_dict()],"run_date":run_date,"enqueue":True,**({} if is_finmind else {"default_max_symbols_per_job":ssf_bs})}
schedule_resp=request_json(f"{api_url}/api/source-ingest/active-universe/schedule",method="POST",payload=schedule_payload)
sm_path=os.environ.get("BOUNDED_PREPARE_SCHEDULE_META_PATH","").strip()
enq_st=str(schedule_resp.get("enqueue_status") or "").strip()
if enq_st=="pending_frontier_exists":
 if not(is_fund and connector_id in("tw-finmind-monthly-revenue","tw-finmind-quarterly-statements")):raise SystemExit(f"Unexpected pending_frontier_exists: {schedule_resp}")
 mp=next((it for it in(schedule_resp.get("pending_frontier") or []) if isinstance(it,dict) and it.get("connector_id")==connector_id and str((it.get("job_parameters") or {}).get("dataset") or "").strip() in("",dataset) and it.get("status") in("queued","retry")),None)
 if mp is None:raise SystemExit(f"Missing pending frontier: {schedule_resp}")
 ex_fid=str(mp.get("frontier_id") or "").strip()
 if not ex_fid:raise SystemExit(f"Missing frontier_id: {mp!r}")
 av=str(mp.get("available_at") or "").strip()
 if av:
  try:ad=datetime.fromisoformat(av.replace("Z","+00:00"))
  except ValueError as e:raise SystemExit(f"Bad available_at: {av!r}") from e
  if(ad if ad.tzinfo else ad.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)>_now:raise SystemExit(f"Not due: {av!r}")
 ex_rd=str((mp.get("job_parameters") or {}).get("run_date") or (mp.get("job_parameters") or {}).get("date") or "").strip()
 if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",ex_rd):raise SystemExit(f"Bad pending run_date: {ex_rd!r}")
 date.fromisoformat(ex_rd)
 if ex_rd>run_date:raise SystemExit(f"Future pending {ex_rd!r}>{run_date!r}")
 if sm_path:Path(sm_path).write_text(json.dumps({"enqueue_status":enq_st,"deferred_older_session":ex_rd<run_date,"existing_frontier_id":ex_fid,"existing_run_date":ex_rd,"requested_run_date":run_date,"selected_frontier_ids":[ex_fid],"selected_run_date":ex_rd},sort_keys=True),encoding="utf-8")
else:
 sk=[it for it in(schedule_resp.get("skipped") or []) if isinstance(it,dict) and it.get("connector_id")==connector_id]
 if sk:raise SystemExit(f"Schedule skipped {connector_id}:{dataset}: {sk}")
 enq=schedule_resp.get("enqueued_items") or schedule_resp.get("enqueued") or []
 if not enq:raise SystemExit(f"Schedule enqueued 0 items for {connector_id}:{dataset}: {schedule_resp}")
 me=[it for it in enq if isinstance(it,dict) and it.get("connector_id")==connector_id and (it.get("job_parameters") or {}).get("dataset")==dataset]
 if(not is_finmind and len(me)!=1) or(is_finmind and not me):raise SystemExit(f"Bad enqueued count ({len(me)}) for {connector_id}:{dataset}")
 if any(str((it.get("job_parameters") or {}).get("run_date") or "").strip()!=run_date for it in me):raise SystemExit(f"Enqueued run_date!={run_date!r}: {schedule_resp}")
 if not next((it for it in me if is_finmind or list((it.get("job_parameters") or {}).get("contracts") or [])==contracts),None):raise SystemExit(f"Enqueued contracts mismatch: {schedule_resp}")
 if is_finmind:
  unc=[s for s in contracts if s not in {str(x).strip() for it in me for x in((it.get("job_parameters") or {}).get("symbols") or (it.get("job_parameters") or {}).get("contracts") or [])}]
  if unc:raise SystemExit(f"Active-universe schedule did not cover full FinMind universe; missing={unc}")
 sel=[str(it.get("frontier_id") or "").strip() for it in me]
 if len(sel)!=len(me) or any(not x for x in sel) or len(set(sel))!=len(sel):raise SystemExit(f"Enqueued items missing/duplicate frontier_id: {me!r}")
 if sm_path:Path(sm_path).write_text(json.dumps({"enqueue_status":enq_st or "enqueued","deferred_older_session":False,"requested_run_date":run_date,"selected_frontier_ids":sel,"selected_run_date":run_date},sort_keys=True),encoding="utf-8")
print(json.dumps(desired_payload))
PREPARE_DATASET_PY
  )" || prepare_rc=$?
  if (( prepare_rc != 0 )); then
    rm -f "${schedule_meta_file}"
    error "failed to prepare bounded source refresh dataset ${dataset} for ${connector_id}"
  fi
  if [[ -s "${schedule_meta_file}" ]]; then
    local pending_meta="" p_def="" p_date="" p_fid="" p_sfids="" p_srd=""
    pending_meta="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("true" if d.get("deferred_older_session") else "false"); print(str(d.get("existing_run_date") or "").strip()); print(str(d.get("existing_frontier_id") or "").strip()); sf=d.get("selected_frontier_ids") or ([d["existing_frontier_id"]] if d.get("existing_frontier_id") else []); print(",".join(str(x).strip() for x in sf if str(x).strip())); print(str(d.get("selected_run_date") or d.get("existing_run_date") or d.get("requested_run_date") or "").strip())' "${schedule_meta_file}" 2>/dev/null || true)"
    { IFS= read -r p_def; IFS= read -r p_date; IFS= read -r p_fid; IFS= read -r p_sfids; IFS= read -r p_srd; } <<< "${pending_meta}" || true
    if [[ -n "${p_fid}" ]]; then
      BOUNDED_REFRESH_PENDING_FRONTIER_ID="${p_fid}"
    fi
    if [[ -n "${p_sfids}" ]]; then
      BOUNDED_REFRESH_SELECTED_FRONTIER_IDS="${p_sfids}"
    fi
    if [[ -n "${p_srd}" ]]; then
      BOUNDED_REFRESH_SELECTED_RUN_DATE="${p_srd}"
    fi
    if [[ "${p_def}" == "true" ]]; then
      BOUNDED_REFRESH_PENDING_OLDER_SESSION="true"
      BOUNDED_REFRESH_PENDING_RUN_DATE="${p_date}"
      info "draining older pending frontier ${p_fid} (run_date=${p_date}) within 1-page cap for ${connector_id}; current session deferred to next round"
    fi
  fi
  rm -f "${schedule_meta_file}"

  [[ -n "${desired_state_json}" ]] || error "bounded source refresh dataset preparation produced empty desired_state payload for ${connector_id}"
  printf '%s\n' "${desired_state_json}" \
    | docker exec -i "${cid}" sh -c 'mkdir -p /data/source-ingest/bounded-refresh && cat > /data/source-ingest/bounded-refresh/desired_state.json && test -s /data/source-ingest/bounded-refresh/desired_state.json' >/dev/null 2>&1 \
    || error "failed to write bounded desired_state.json into source-ingest container ${cid}"
  info "prepared bounded source refresh dataset ${dataset} for ${connector_id} (symbols=${active_symbols_csv})"
}

# tw-finmind-kbar-1m: post-close gate and owner-path run (non-blocking; receipts only).
_finmind_kbar_1m_guarded_exec() {
  local mode="${1:-preflight}" managed_dir="${2:-$(pwd)}"
  PYTHONPATH="${managed_dir}:${PYTHONPATH:-}" python3 - "${mode}" "${managed_dir}" "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}" <<'KBAR_GUARD_PY'
import errno, json, os, re, stat, subprocess, sys
from datetime import date

mode, managed_dir = sys.argv[1], os.path.abspath(sys.argv[2] or ".")
log_path = sys.argv[3] if len(sys.argv) > 3 else ""
cid, dataset = "tw-finmind-kbar-1m", "tw_price_1m"
is_preflight = mode == "preflight"
required = ("scripts/finmind_kbar_1m_preflight.py", "scripts/finmind_kbar_1m_run.py") if is_preflight else ("scripts/finmind_kbar_1m_run.py",)
expected_session_date = (os.environ.get("KBAR_SESSION_DATE") or "").strip()
base = {"connector_id": cid, "dataset": dataset, "managed_dir": managed_dir}
if is_preflight:
    base["requests_made"] = 0


def reject_non_finite(token):
    raise ValueError(f"non-finite JSON constant {token}")


def redact(text):
    if not text:
        return ""
    text = text.replace("\x00", "\\x00").encode("utf-8", errors="backslashreplace").decode("utf-8")
    for key in ("FINMIND_API_TOKEN", "SOURCE_INGEST_CONTROLLER_TOKEN"):
        secret = os.environ.get(key) or ""
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"([Bb]earer)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text)
    return re.sub(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?", "[REDACTED_JWT]", text)


def jlen(s):
    return len(json.dumps(s)) - 2


def clip(text, limit):
    s = redact(text)
    if len(s) <= limit and jlen(s) <= limit:
        return s
    suf = f"...[len={len(s)}]"
    cap = max(0, limit - len(suf))
    lo, hi = 0, min(len(s), cap)
    while lo < hi:
        m = (lo + hi + 1) // 2
        if jlen(s[:m]) <= cap:
            lo = m
        else:
            hi = m - 1
    return s[:lo] + suf


def preview(val, limit=80):
    return clip(repr(clip(val, limit)), limit + 20) if isinstance(val, str) else clip(repr(val), limit + 20)


def no_dups(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key {preview(k)}")
        out[k] = v
    return out


def check_utf8(obj):
    try:
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError(f"invalid UTF-8 ({e.reason})")
    return obj


def loads_strict(text):
    return check_utf8(json.loads(text, parse_constant=reject_non_finite, object_pairs_hook=no_dups))


def is_int(val, min_val=0):
    return isinstance(val, int) and not isinstance(val, bool) and val >= min_val


PRIORITY_KEYS = (
    "connector_id", "dataset", "managed_dir", "status", "reason", "detail", "error", "error_code",
    "exit_code", "session_date", "taipei_date", "checked_at", "symbols", "enqueued", "ran",
    "intraday_status", "requests_made", "missing_scripts",
)
PRIORITY_SET = frozenset(PRIORITY_KEYS)


def sanitize_obj(obj, depth=0):
    if depth >= 4:
        return clip(repr(obj), 240)
    if isinstance(obj, str):
        return clip(obj, 512)
    if isinstance(obj, list):
        return [sanitize_obj(item, depth + 1) for item in obj[:32]]
    if isinstance(obj, dict):
        out = {}
        if depth == 0:
            for k in PRIORITY_KEYS:
                if k in obj:
                    v = obj[k]
                    out[k] = v if k in ("connector_id", "dataset", "status") else clip(v, 240) if k == "reason" and isinstance(v, str) else clip(v, 120) if k == "error_code" and isinstance(v, str) else sanitize_obj(v, 1)
        for k, v in obj.items():
            if len(out) >= 32:
                break
            if depth == 0 and k in PRIORITY_SET:
                continue
            sk = clip(str(k), 120)
            if sk not in out and (depth > 0 or sk not in PRIORITY_SET):
                out[sk] = sanitize_obj(v, depth + 1)
        return out
    return obj


def append_log(text):
    cleaned = clip(text.strip(), 4095).strip()
    if not log_path or not cleaned:
        return
    try:
        with open(log_path, "a", encoding="utf-8", errors="backslashreplace") as handle:
            handle.write(cleaned + "\n")
    except OSError:
        pass


def log_failure(chunks, fallback):
    useful = [clip(c, 2040) for c in chunks if c and c.strip("\ufffd\r\n\t ")]
    append_log("\n".join(useful) if useful else clip(fallback, 2040))


def decode_stream(data, name):
    if not data:
        return ("", "")
    try:
        return (data.decode("utf-8"), "")
    except UnicodeDecodeError as exc:
        return (data.decode("utf-8", errors="replace"), f"{name} is not valid UTF-8 ({exc.reason} at byte {exc.start})")


def diag_line(primary, secondary, fallback):
    for chunk in (primary, secondary):
        lines = [ln.strip() for ln in redact(chunk).splitlines() if ln.strip("\ufffd\r\n\t ")]
        if lines:
            return clip(" ".join(lines[-1].split()), 240)
    return clip(fallback, 240)


def inspect_script(rel):
    oserr = lambda e: f"{errno.errorcode.get(e.errno, type(e).__name__)}: {e.strerror or e}"
    target = os.path.join(managed_dir, rel)
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        parent = os.path.dirname(target)
        try:
            if stat.S_ISLNK(os.lstat(parent).st_mode):
                os.stat(parent)
        except FileNotFoundError:
            if os.path.islink(parent):
                return ("unusable", f"{rel} (broken parent symlink)")
        except OSError as pexc:
            return ("unusable", f"{rel} (parent {oserr(pexc)})")
        return ("missing", rel)
    except OSError as exc:
        return ("unusable", f"{rel} ({oserr(exc)})")
    try:
        st = os.stat(target)
    except FileNotFoundError:
        return ("unusable", f"{rel} (broken symlink)") if stat.S_ISLNK(lst.st_mode) else ("missing", rel)
    except OSError as exc:
        return ("unusable", f"{rel} ({oserr(exc)})")
    if not stat.S_ISREG(st.st_mode):
        return ("unusable", f"{rel} (not a regular file)")
    try:
        with open(target, "rb"):
            pass
    except OSError as exc:
        return ("unusable", f"{rel} (not readable: {oserr(exc)})")
    return ("ok", "")


def emit(payload):
    check_utf8(payload)
    print(json.dumps(payload, sort_keys=True, allow_nan=False))
    raise SystemExit(0)


missing, unusable = [], []
for rel in required:
    kind, info = inspect_script(rel)
    if kind == "missing":
        missing.append(info)
    elif kind == "unusable":
        unusable.append(info)

if unusable:
    detail = clip("KBar script unusable in managed release: " + ", ".join(unusable), 512)
    append_log(detail)
    emit({**base, "status": "error" if is_preflight else "failed", "error_code": "kbar_script_unusable",
          "reason": "kbar_script_unusable", "requests_made": 0, "detail": detail})

if missing:
    emit({**base, "status": "skipped", "reason": "managed_release_missing_kbar_scripts",
          "missing_scripts": missing, "requests_made": 0,
          "detail": clip("managed release missing required KBar script(s): " + ", ".join(missing), 512)})

env = dict(os.environ)
prev_pp = env.get("PYTHONPATH", "")
env["PYTHONPATH"] = f"{managed_dir}:{prev_pp}" if prev_pp else managed_dir
try:
    proc = subprocess.run([sys.executable, os.path.join(managed_dir, required[0])], cwd=managed_dir, env=env, capture_output=True, check=False)
except OSError as exc:
    msg = clip(f"{type(exc).__name__}: {exc}", 240)
    append_log(msg)
    if is_preflight:
        emit({**base, "status": "error", "error_code": "kbar_preflight_execution_failed",
              "reason": "kbar_preflight_execution_failed", "detail": clip(f"KBar preflight execution failed: {msg}", 512)})
    emit({**base, "status": "failed", "reason": "kbar_1m_run_spawn_failed",
          "requests_made": 0, "detail": clip(f"KBar run spawn failed: {msg}", 512)})

raw, out_dec_err = decode_stream(proc.stdout or b"", "stdout")
err_text, err_dec_err = decode_stream(proc.stderr or b"", "stderr")
dec_notes = "; ".join(x for x in (err_dec_err, out_dec_err) if x)
if proc.returncode != 0:
    log_failure([dec_notes, err_text, raw], f"exit_code={proc.returncode}")
    diag = diag_line(err_text, raw, dec_notes or f"exit_code={proc.returncode}")
    if dec_notes and dec_notes not in diag:
        diag = clip(f"{diag} ({dec_notes})", 240)
    if is_preflight:
        emit({**base, "status": "error", "error_code": "kbar_preflight_execution_failed",
              "reason": "kbar_preflight_execution_failed", "exit_code": proc.returncode,
              "detail": clip(f"KBar preflight execution failed (rc={proc.returncode}): {diag}", 512)})
    reason = f"kbar_1m_run_failed_rc_{proc.returncode}"
    extra = {}
    if not out_dec_err and "\x00" not in raw and raw.strip(" \t\r\n"):
        lines = [ln for ln in raw.replace("\r\n", "\n").split("\n") if ln.strip(" \t\r\n")]
        for cand in ((raw, lines[-1]) if len(lines) > 1 else (raw,)):
            try:
                maybe = loads_strict(cand)
            except ValueError:
                continue
            if isinstance(maybe, dict):
                if (
                    maybe.get("connector_id") == cid
                    and maybe.get("dataset") == dataset
                    and str(maybe.get("status") or "").lower() == "failed"
                ):
                    if isinstance(maybe.get("reason"), str) and maybe["reason"].strip():
                        reason = clip(maybe["reason"].strip(), 240)
                    if is_int(maybe.get("requests_made"), 0):
                        extra["requests_made"] = maybe["requests_made"]
                break
    emit({**base, **extra, "status": "failed", "reason": reason, "exit_code": proc.returncode,
          "detail": clip(f"KBar run execution failed (rc={proc.returncode}): {diag}", 512)})

why = ""
parsed = None
if out_dec_err:
    why = out_dec_err
elif "\x00" in raw:
    why = "stdout contains NUL byte"
elif not raw.strip(" \t\r\n"):
    why = "empty stdout"
else:
    try:
        parsed = loads_strict(raw)
    except ValueError as exc:
        why = f"invalid JSON ({exc})"
if not why and not isinstance(parsed, dict):
    why = "expected JSON object"
if not why:
    st = parsed.get("status")
    allowed = ("proceed", "skipped", "noop", "error") if is_preflight else ("completed", "skipped", "failed")
    if not isinstance(st, str) or st not in allowed:
        why = f"invalid status {preview(st)}"
    elif is_preflight and st == "proceed":
        sd = parsed.get("session_date")
        try:
            if not isinstance(sd, str) or sd != sd.strip() or date.fromisoformat(sd).isoformat() != sd:
                why = f"invalid session_date {preview(sd)}"
        except ValueError:
            why = f"invalid session_date {preview(sd)}"
    elif st in ("skipped", "noop", "completed"):
        rs = parsed.get("reason")
        if not isinstance(rs, str) or not rs.strip():
            why = f"missing reason for {st}"
    elif is_preflight and st == "error":
        rs = parsed.get("detail") or parsed.get("reason")
        if not isinstance(rs, str) or not rs.strip():
            why = "missing detail/reason for error"
    elif not is_preflight and (not isinstance(parsed.get("reason"), str) or not parsed.get("reason", "").strip()):
        parsed = {**parsed, "reason": "kbar_1m_run_failed"}
if not why:
    bad_id = []
    if parsed.get("connector_id") != cid:
        bad_id.append(f"connector_id={preview(parsed.get('connector_id'))} (expected {cid!r})")
    if parsed.get("dataset") != dataset:
        bad_id.append(f"dataset={preview(parsed.get('dataset'))} (expected {dataset!r})")
    if bad_id:
        why = "invalid identity: " + ", ".join(bad_id)
if not why and "requests_made" in parsed and parsed["requests_made"] is not None and not is_int(parsed["requests_made"], 0):
    why = f"invalid requests_made {preview(parsed['requests_made'])}"
if not why:
    xc = parsed.get("exit_code")
    if xc is not None and (isinstance(xc, bool) or not isinstance(xc, int)):
        why = f"invalid exit_code {preview(xc)}"
if not why and st != ("error" if is_preflight else "failed"):
    kind = "preflight" if is_preflight else "receipt"
    for ef in ("error", "error_code"):
        ev = parsed.get(ef)
        if ev is not None and (not isinstance(ev, str) or ev.strip()):
            why = f"contradictory {ef} {preview(ev)} for {st} {kind}"
            break
    if not why and parsed.get("exit_code") not in (None, 0):
        why = f"contradictory exit_code {preview(parsed['exit_code'])} for {st} {kind}"
if not why and not is_preflight and st == "completed":
    sd = parsed.get("session_date")
    try:
        if not isinstance(sd, str) or sd != sd.strip() or date.fromisoformat(sd).isoformat() != sd:
            why = f"invalid completed session_date {preview(sd)}"
        elif expected_session_date and sd != expected_session_date:
            why = f"completed session_date {preview(sd)} does not match preflight {expected_session_date!r}"
    except ValueError:
        why = f"invalid completed session_date {preview(sd)}"
    if not why:
        bad_counts = [f"{k}={preview(parsed.get(k))}" for k in ("symbols", "enqueued", "ran") if not is_int(parsed.get(k), 1)]
        if bad_counts:
            why = "invalid completed count(s): " + ", ".join(bad_counts)
    if not why:
        ist = parsed.get("intraday_status")
        if ist is not None and not isinstance(ist, str):
            why = f"invalid intraday_status {preview(ist)}"
        elif isinstance(ist, str) and ist.strip().lower() in {"failed", "error", "dlq"}:
            why = f"contradictory intraday_status {preview(ist)} for completed receipt"
if not why and not is_preflight and st == "skipped":
    if "symbols" in parsed and parsed["symbols"] is not None and not is_int(parsed["symbols"], 0):
        why = f"invalid symbols {preview(parsed['symbols'])}"
    elif "intraday_status" in parsed and parsed["intraday_status"] is not None and not isinstance(parsed["intraday_status"], str):
        why = f"invalid intraday_status {preview(parsed['intraday_status'])}"
    elif "ran" in parsed and parsed["ran"] is not None and (not is_int(parsed["ran"], 0) or parsed["ran"] > 0):
        why = f"contradictory ran={preview(parsed['ran'])} for skipped receipt"
if not why:
    parsed = sanitize_obj(parsed)
    try:
        encoded = json.dumps(check_utf8(parsed), sort_keys=True, allow_nan=False).encode("utf-8")
    except ValueError as exc:
        why = f"invalid JSON ({exc})"
    else:
        if len(encoded) > 16384:
            if parsed.get("status") == ("error" if is_preflight else "failed"):
                parsed = {
                    k: (parsed[k] if isinstance(parsed[k], (str, int, float, bool, type(None))) else clip(repr(parsed[k]), 240))
                    for k in PRIORITY_KEYS if k in parsed
                }
            else:
                why = "preflight output exceeds size limit" if is_preflight else "receipt exceeds size limit"
if why:
    why = clip(why, 240)
    log_failure([why, out_dec_err, err_dec_err, err_text, raw], why)
    diag = diag_line(err_text, raw, why)
    prefix = "KBar preflight returned invalid output" if is_preflight else "KBar run returned invalid receipt"
    detail = clip(f"{prefix} ({why})" if diag == why else f"{prefix} ({why}): {diag}", 512)
    if is_preflight:
        emit({**base, "status": "error", "error_code": "kbar_preflight_invalid_output", "reason": "kbar_preflight_invalid_output", "detail": detail})
    emit({**base, "status": "failed", "reason": "kbar_1m_run_invalid_receipt", "detail": detail})

if parsed.get("status") == ("error" if is_preflight else "failed"):
    fallback = "kbar_preflight_error" if is_preflight else "kbar_1m_run_failed"
    log_failure([err_dec_err, err_text, str(parsed.get("detail") or ""), str(parsed.get("reason") or "")], fallback)
emit(parsed)
KBAR_GUARD_PY
}

check_finmind_kbar_1m_preflight() {
  _finmind_kbar_1m_guarded_exec preflight "${PANTHEON_REMOTE_DIR:-$(pwd)}"
}

run_finmind_kbar_1m_session() {
  local cid="${1:-}" controller_token="${SOURCE_INGEST_CONTROLLER_TOKEN:-}" token_file="${SOURCE_INGEST_CONTROLLER_TOKEN_FILE:-}" out=""
  local managed_dir="${PANTHEON_REMOTE_DIR:-$(pwd)}"
  KBAR_1M_JSON=""
  if [[ -z "${controller_token}" && -n "${token_file}" && -r "${token_file}" ]]; then
    controller_token="$(tr -d '\r\n' < "${token_file}")"
  fi
  if [[ -z "${controller_token}" && -n "${cid}" ]]; then
    controller_token="$(docker exec "${cid}" sh -c 'cat /data/source-ingest/controller_token' 2>/dev/null | tr -d '\r\n' || true)"
  fi
  if [[ -z "${controller_token}" ]]; then
    KBAR_1M_JSON='{"status":"failed","reason":"controller_token_unavailable","requests_made":0}'
    return 0
  fi
  out="$(SOURCE_INGEST_API_URL="${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}" \
    SOURCE_INGEST_CONTROLLER_TOKEN="${controller_token}" \
    SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-900}" \
    SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" \
    KBAR_SESSION_DATE="${KBAR_SESSION_DATE:-}" \
    KBAR_API_CONTAINER_ID="${cid}" \
    _finmind_kbar_1m_guarded_exec run "${managed_dir}"
  )" || true
  if [[ -z "${out}" ]] || ! printf '%s' "${out}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c))); assert isinstance(d, dict); json.dumps(d, ensure_ascii=False, allow_nan=False).encode("utf-8")' >/dev/null 2>&1; then
    KBAR_1M_JSON='{"status":"failed","reason":"kbar_1m_run_no_receipt"}'
    return 0
  fi
  KBAR_1M_JSON="${out}"
  return 0
}

# Records the call id of this invocation in an outcome file this call just wrote.
stamp_refresh_call_id() {
  local path="${1:-}"
  [[ -n "${path}" && -s "${path}" && -n "${PANTHEON_REFRESH_CALL_ID:-}" ]] || return 0
  python3 - "${path}" "${PANTHEON_REFRESH_CALL_ID}" <<'STAMP_PY' || true
import json, pathlib, sys
path, call_id = pathlib.Path(sys.argv[1]), sys.argv[2]
try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    raise SystemExit(0)
if isinstance(data, dict):
    data["call_id"] = call_id
    path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
STAMP_PY
  return 0
}

# Proves the latest closed Taiwan session without refreshing anything. The outcome is always
# written to the output path (exit 0) so the caller can name it; it never changes the stack.
execute_taiwan_refresh_preflight_only() {
  local output_path="${1:-}" preflight_output
  # Same profile as the refresh entrypoint, so the same active symbols are resolved and checked.
  PANTHEON_DEV_COMPOSE_PROFILES="root,source-ingest-scheduler" \
  PANTHEON_EXTERNAL_EGRESS="allowlist" \
  PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="openapi.twse.com.tw,www.tpex.org.tw" \
  SOURCE_INGEST_BOUNDED_CONNECTOR_ID="tw-twse-tpex-official-market" \
  SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-1800}" \
  SOURCE_INGEST_CONTROLLER_MODE="reconcile_and_pull" \
  SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL="reconciled_live_proof" \
  SOURCE_INGEST_CONTROLLER_RESTART_POLICY="no" \
  SOURCE_INGEST_CONTROLLER_MAX_TICKS="1" \
  SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY="1" \
  SOURCE_INGEST_MAX_RECORDS="100"
  validate_source_refresh_profile
  resolve_bounded_source_refresh_active_symbols
  if [[ -z "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" ]]; then
    preflight_output='{"status": "error", "reason": "no_active_taiwan_symbols"}'
  else
    preflight_output="$(check_taiwan_refresh_preflight false)" || error "preflight execution failed: ${preflight_output}"
  fi
  if [[ -n "${output_path}" ]]; then printf '%s\n' "${preflight_output}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
  info "taiwan refresh preflight-only outcome: ${preflight_output}"
  return 0
}

# SOURCE-BROKER-TWO-YEAR-BACKFILL-HOSTED-20261127:
# Resumable two-year FinMind broker-branch backfill into keyed/tw_broker_top, inside
# the bounded runtime (memory.peak capture, market-open guard, one steady restore).
# Token passed by name, never printed; BROKER_BACKFILL_VERIFY_ONLY=true is read-only.
run_finmind_broker_backfill() {
  local output_path="${1:-}" cid="" out="" rc=0 verify_only="${BROKER_BACKFILL_VERIFY_ONLY:-false}"
  local allowed_hosts="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-api.finmindtrade.com,storage.googleapis.com}"
  local br_dir=""
  BROKER_BACKFILL_JSON=""
  if [[ "${verify_only}" != "true" ]]; then
    if [[ "${allowed_hosts}" != "api.finmindtrade.com,storage.googleapis.com" && "${allowed_hosts}" != "storage.googleapis.com,api.finmindtrade.com" ]]; then
      BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "invalid_egress_host_allowlist", "requests_made": 0, "status": "failed"}'
      if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      return 1
    fi
    if [[ -z "${FINMIND_API_TOKEN:-}" ]]; then
      BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "missing_credential", "requests_made": 0, "status": "credential_unavailable"}'
      if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      return 1
    fi
    export PANTHEON_BOUNDED_RUNTIME_RUN=true
    export PANTHEON_BOUNDED_RUNTIME_HOSTS="${PANTHEON_BOUNDED_RUNTIME_HOSTS:-${allowed_hosts}}"
    export PANTHEON_BOUNDED_RUNTIME_FINMIND="${PANTHEON_BOUNDED_RUNTIME_FINMIND:-true}"
    export SOURCE_INGEST_BOUNDED_CONNECTOR_ID="tw-finmind-broker-daily-report"
    export SOURCE_INGEST_BOUNDED_DATASET="tw_broker_top"
    if [[ -z "${PANTHEON_REFRESH_RUN_ID:-}" || ! "${PANTHEON_REFRESH_RUN_ID}" =~ ^[0-9]+$ ]]; then
      export PANTHEON_REFRESH_RUN_ID="${GITHUB_RUN_ID:-$$}${GITHUB_RUN_ATTEMPT:-}"
      [[ "${PANTHEON_REFRESH_RUN_ID}" =~ ^[0-9]+$ ]] || export PANTHEON_REFRESH_RUN_ID="$$"
    fi
    steady_check_settle_refresh_orphans
    local guard_reason=""
    if guard_reason="$(bounded_runtime_market_open_guard)"; then
      info "FinMind two-year broker backfill not run: ${guard_reason}"
      local guard_restore_rc=0
      if [[ -n "$(bounded_runtime_list_state_dirs)" ]]; then bounded_runtime_restore_all_states || guard_restore_rc=$?; fi
      BROKER_BACKFILL_JSON="$(python3 -c 'import json,sys
reason, restore_rc = sys.argv[1], int(sys.argv[2])
status = "failed" if restore_rc != 0 else "not_run"
out_reason = f"steady_restore_failed_at_market_open: {reason}" if restore_rc != 0 else reason
print(json.dumps({"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": out_reason, "requests_made": 0, "status": status, "stopped_reason": "market_open_0055z"}, sort_keys=True))' "${guard_reason}" "${guard_restore_rc}")"
      if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      return 1
    fi
    local validate_err=""
    if ! validate_err="$(bounded_runtime_validate_profile 2>&1)"; then
      BROKER_BACKFILL_JSON="$(python3 -c 'import json,sys; print(json.dumps({"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "bounded_runtime_profile_rejected:" + sys.argv[1], "requests_made": 0, "status": "failed"}, sort_keys=True))' "${validate_err##*$'\n'}")"
      if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      return 1
    fi
  fi
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
  if [[ -z "${cid}" ]]; then
    BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "source_ingest_container_missing", "requests_made": 0, "status": "failed"}'
    if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
    return 1
  fi
  if [[ "${verify_only}" != "true" ]]; then
    local running_image_id="" compose_image_id="" steady_env="" steady_id="" bounded_service="" steady_scheduler_env="" deploy_key="" deploy_value="" steady_lease_seconds=0 steady_controller_mode="reconcile_only" br_entered="false"
    local -a steady_ids=()
    br_dir="$(bounded_runtime_state_dir)"
    if [[ -s "${br_dir}/state.env" ]]; then
      local BR_IMAGE_ID="" BR_STEADY_IDS="" BR_CONTROLLER_MODE="" BR_LEASE_SECONDS=0 BR_PHASE="" BR_HOSTS=""
      # shellcheck disable=SC1091
      source "${br_dir}/state.env"
      running_image_id="${BR_IMAGE_ID}"
      # shellcheck disable=SC2206
      steady_ids=(${BR_STEADY_IDS})
      steady_controller_mode="${BR_CONTROLLER_MODE:-reconcile_only}"
      steady_lease_seconds="${BR_LEASE_SECONDS:-0}"
      steady_env="${br_dir}/pre_env.json"
      [[ "${BR_PHASE}" != "entered" ]] || br_entered="true"
    else
      if [[ -n "$(bounded_runtime_list_state_dirs)" ]]; then
        if ! bounded_runtime_restore_all_states; then
          BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "bounded_runtime_stale_restore_failed", "requests_made": 0, "status": "failed"}'
          if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
          return 1
        fi
      fi
      running_image_id="$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)"
      compose_image_id="$(docker compose -p pantheon -f docker-compose.yml images -q source-ingest 2>/dev/null || true)"
      [[ "$compose_image_id" =~ ^[0-9a-f]{64}$ ]] && compose_image_id="sha256:${compose_image_id}"
      if [[ ! "$running_image_id" =~ ^sha256:[0-9a-f]{64}$ || "$running_image_id" != "$compose_image_id" ]]; then
        BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "source_ingest_image_mismatch", "requests_made": 0, "status": "failed"}'
        if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
        return 1
      fi
      ( umask 077; mkdir -p "${br_dir}" && docker inspect --format '{{json .Config.Env}}' "$cid" > "${br_dir}/pre_env.json" && : > "${br_dir}/state.env" )
      steady_env="${br_dir}/pre_env.json"
      for bounded_service in source-ingest-scheduler source-ingest-agora-projector; do
        steady_id="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q "${bounded_service}" 2>/dev/null || true)"
        [[ -n "${steady_id}" ]] && steady_ids+=("${steady_id}")
      done
      steady_scheduler_env="$(docker inspect --format '{{json .Config.Env}}' "${steady_ids[0]:-$cid}" 2>/dev/null || true)"
      for deploy_key in PANTHEON_TENANT_ID PANTHEON_ENV GIT_SHA IMAGE_DIGEST BUILD_TIME; do
        deploy_value="$(python3 -c 'import json,sys
for item in json.loads(sys.argv[1] or "[]"):
    key, _, value = item.partition("=")
    if key == sys.argv[2]:
        print(value)' "${steady_scheduler_env}" "${deploy_key}")"
        [[ -z "${deploy_value}" ]] || export "${deploy_key}=${deploy_value}"
      done
      if (( ${#steady_ids[@]} )); then
        steady_lease_seconds="$(python3 -c 'import json,sys
env = dict(item.partition("=")[::2] for item in json.loads(sys.argv[1] or "[]"))
lease = (env.get("SOURCE_INGEST_CONTROLLER_LEASE_SECONDS") or "").strip()
print(int(lease) if lease else 2 * int(env.get("SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS") or "60"))' "${steady_scheduler_env}")"
      fi
      steady_controller_mode="$(python3 -c 'import json,sys
env = dict(item.partition("=")[::2] for item in json.loads(sys.argv[1] or "[]"))
print((env.get("SOURCE_INGEST_CONTROLLER_MODE") or "").strip())' "${steady_scheduler_env}")"
      if [[ "${steady_controller_mode}" != "collector_steady_pull" || -z "${PANTHEON_COLLECTOR_HOST:-}" ]]; then
        steady_controller_mode="reconcile_only"
      fi
      export SOURCE_INGEST_RESTORE_CONTROLLER_MODE="${steady_controller_mode}"
      bounded_runtime_state_set "${br_dir}" BR_PHASE captured
      bounded_runtime_state_set "${br_dir}" BR_IMAGE_ID "${running_image_id}"
      bounded_runtime_state_set "${br_dir}" BR_STEADY_IDS "${steady_ids[*]:-}"
      bounded_runtime_state_set "${br_dir}" BR_CONTROLLER_MODE "${steady_controller_mode}"
      bounded_runtime_state_set "${br_dir}" BR_LEASE_SECONDS "${steady_lease_seconds}"
      bounded_runtime_state_set "${br_dir}" BR_HOSTS "${PANTHEON_BOUNDED_RUNTIME_HOSTS}"
      bounded_runtime_state_set "${br_dir}" BR_FINMIND "${PANTHEON_BOUNDED_RUNTIME_FINMIND:-true}"
      bounded_runtime_state_set "${br_dir}" BR_ENTER_COUNT 0
      bounded_runtime_state_set "${br_dir}" BR_TENANT "${PANTHEON_TENANT_ID:-}"
      bounded_runtime_state_set "${br_dir}" BR_ENV "${PANTHEON_ENV:-}"
      bounded_runtime_state_set "${br_dir}" BR_GIT_SHA "${GIT_SHA:-}"
      bounded_runtime_state_set "${br_dir}" BR_IMAGE_DIGEST "${IMAGE_DIGEST:-}"
      bounded_runtime_state_set "${br_dir}" BR_BUILD_TIME "${BUILD_TIME:-}"
    fi
    handle_broker_backfill_signal() {
      local sig_rc="$1"
      trap - INT TERM HUP PIPE
      trap '' HUP PIPE
      local cur_cid
      cur_cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
      bounded_runtime_record_memory "${br_dir}" "${cur_cid}" || true
      bounded_runtime_restore_all_states || true
      exit "${sig_rc}"
    }
    trap 'handle_broker_backfill_signal 130' INT
    trap 'handle_broker_backfill_signal 143' TERM
    trap 'handle_broker_backfill_signal 129' HUP
    trap 'handle_broker_backfill_signal 141' PIPE
    if [[ "${br_entered}" != "true" ]]; then
      (( ${#steady_ids[@]} )) && docker stop "${steady_ids[@]}" >/dev/null
      PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${PANTHEON_BOUNDED_RUNTIME_HOSTS}" \
      PANTHEON_BOUNDED_RUNTIME_FINMIND_TOKEN="${PANTHEON_BOUNDED_RUNTIME_FINMIND:-true}" \
      SOURCE_INGEST_MAX_RECORDS="${PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS:-${SOURCE_INGEST_MAX_RECORDS:-100}}" \
        manage_source_ingest_refresh_runtime "${steady_env}" "bounded" "${running_image_id}" ""
      cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
      if [[ -z "${cid}" ]]; then
        bounded_runtime_restore_all_states || true
        trap - INT TERM HUP PIPE
        BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "bounded_runtime_container_missing", "requests_made": 0, "status": "failed"}'
        if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
        return 1
      fi
      local enter_count
      enter_count="$(sed -n 's/^BR_ENTER_COUNT=//p' "${br_dir}/state.env" | tail -n1 | tr -dc '0-9')"
      bounded_runtime_state_set "${br_dir}" BR_ENTER_COUNT "$(( ${enter_count:-0} + 1 ))"
      bounded_runtime_state_set "${br_dir}" BR_PHASE entered
      info "bounded runtime of run ${PANTHEON_REFRESH_RUN_ID} entered once for broker backfill: hosts=${PANTHEON_BOUNDED_RUNTIME_HOSTS} finmind_token=true"
    fi
    if ! wait_for_bounded_source_ingest_readiness; then
      bounded_runtime_restore_all_states || true
      trap - INT TERM HUP PIPE
      BROKER_BACKFILL_JSON='{"connector_id": "tw-finmind-broker-daily-report", "dataset": "tw_broker_top", "mode": "two_year_backfill", "reason": "bounded_runtime_not_ready", "requests_made": 0, "status": "failed"}'
      if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      return 1
    fi
  fi
  local -a exec_env=(
    -e "BROKER_BACKFILL_VERIFY_ONLY=${verify_only}"
    -e "BROKER_BACKFILL_START_DATE=${BROKER_BACKFILL_START_DATE:-}"
    -e "BROKER_BACKFILL_END_DATE=${BROKER_BACKFILL_END_DATE:-}"
    -e "BROKER_BACKFILL_MAX_REQUESTS=${BROKER_BACKFILL_MAX_REQUESTS:-}"
    -e "BROKER_BACKFILL_MAX_WALL_SECONDS=${BROKER_BACKFILL_MAX_WALL_SECONDS:-}"
    -e "BROKER_BACKFILL_MIN_INTERVAL_SECONDS=${BROKER_BACKFILL_MIN_INTERVAL_SECONDS:-}"
    -e "BROKER_BACKFILL_MAX_TOTAL_BYTES=${BROKER_BACKFILL_MAX_TOTAL_BYTES:-}"
    -e "BROKER_BACKFILL_MAX_TOTAL_ROWS=${BROKER_BACKFILL_MAX_TOTAL_ROWS:-}"
    -e "PANTHEON_REFRESH_RUN_ID=${PANTHEON_REFRESH_RUN_ID:-}"
    -e "PANTHEON_REFRESH_NOW=${PANTHEON_REFRESH_NOW:-}"
    -e "PANTHEON_REFRESH_PROFILE_BUDGET_SECONDS=${PANTHEON_REFRESH_PROFILE_BUDGET_SECONDS:-}"
    -e "PANTHEON_REFRESH_RESTORE_BUDGET_SECONDS=${PANTHEON_REFRESH_RESTORE_BUDGET_SECONDS:-}"
    -e "PANTHEON_MARKET_OPEN_GUARD_FUNC=$(declare -f bounded_runtime_market_open_guard)"
  )
  if [[ "${verify_only}" == "true" ]]; then
    exec_env+=(-e PANTHEON_EXTERNAL_EGRESS=deny -e PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=)
  else
    exec_env+=(
      -e FINMIND_API_TOKEN
      -e PANTHEON_EXTERNAL_EGRESS=allowlist
      -e PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=api.finmindtrade.com,storage.googleapis.com
    )
  fi
  out="$(docker exec -i "${exec_env[@]}" "${cid}" python3 - <<'BROKER_BACKFILL_PY'
import json, os, sys, traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
from services.source_ingestion.finmind_broker_backfill import (
    BACKFILL_DEFAULT_MAX_REQUESTS,
    BACKFILL_DEFAULT_MAX_WALL_SECONDS,
    BACKFILL_MAX_TOTAL_BYTES,
    BACKFILL_MAX_TOTAL_ROWS,
    BACKFILL_YEARS,
    DEFAULT_MIN_INTERVAL_SECONDS,
    run_backfill,
    verify_two_year_backfill_coverage,
)


def _redact(text):
    tok = os.environ.get("FINMIND_API_TOKEN") or ""
    return text.replace(tok, "***") if tok else text


from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as session_day


try:
    now = datetime.now(timezone.utc)
    latest_session = latest_published_broker_session(now, is_session_day=session_day)
    data_dir = Path(os.environ.get("SOURCE_INGEST_DATA_DIR") or "/data/source-ingest")
    root = Path(os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT") or (data_dir / "market_data_store"))
    verify_only = os.environ.get("BROKER_BACKFILL_VERIFY_ONLY", "false").strip().lower() == "true"

    if verify_only:
        coverage = verify_two_year_backfill_coverage(root)
        print(json.dumps({
            "connector_id": "tw-finmind-broker-daily-report",
            "dataset": "tw_broker_top",
            "mode": "two_year_backfill_verify",
            "status": "ok" if coverage.get("passed") else "failed",
            "reason": coverage.get("reason"),
            "requests_made": 0,
            "coverage": coverage,
        }, ensure_ascii=False, sort_keys=True))
        raise SystemExit(0 if coverage.get("passed") else 1)

    raw_end = os.environ.get("BROKER_BACKFILL_END_DATE", "").strip()
    end_date = date.fromisoformat(raw_end) if raw_end else latest_session
    if end_date > latest_session:
        print(json.dumps({
            "connector_id": "tw-finmind-broker-daily-report",
            "dataset": "tw_broker_top",
            "mode": "two_year_backfill",
            "status": "failed",
            "reason": f"requested end_date {end_date.isoformat()} not yet published (latest {latest_session.isoformat()})",
            "requests_made": 0,
        }, ensure_ascii=False, sort_keys=True))
        raise SystemExit(1)

    raw_start = os.environ.get("BROKER_BACKFILL_START_DATE", "").strip()
    start_date = date.fromisoformat(raw_start) if raw_start else (end_date - timedelta(days=365 * BACKFILL_YEARS))
    if start_date > end_date:
        print(json.dumps({
            "connector_id": "tw-finmind-broker-daily-report",
            "dataset": "tw_broker_top",
            "mode": "two_year_backfill",
            "status": "failed",
            "reason": f"start_date {start_date.isoformat()} is after end_date {end_date.isoformat()}",
            "requests_made": 0,
        }, ensure_ascii=False, sort_keys=True))
        raise SystemExit(1)

    raw_max_req = os.environ.get("BROKER_BACKFILL_MAX_REQUESTS", "").strip()
    max_requests = int(raw_max_req) if raw_max_req else BACKFILL_DEFAULT_MAX_REQUESTS
    raw_max_wall = os.environ.get("BROKER_BACKFILL_MAX_WALL_SECONDS", "").strip()
    max_wall_seconds = float(raw_max_wall) if raw_max_wall else BACKFILL_DEFAULT_MAX_WALL_SECONDS
    raw_interval = os.environ.get("BROKER_BACKFILL_MIN_INTERVAL_SECONDS", "").strip()
    min_interval_seconds = float(raw_interval) if raw_interval else DEFAULT_MIN_INTERVAL_SECONDS
    raw_max_bytes = os.environ.get("BROKER_BACKFILL_MAX_TOTAL_BYTES", "").strip()
    max_total_bytes = int(raw_max_bytes) if raw_max_bytes else BACKFILL_MAX_TOTAL_BYTES
    raw_max_rows = os.environ.get("BROKER_BACKFILL_MAX_TOTAL_ROWS", "").strip()
    max_total_rows = int(raw_max_rows) if raw_max_rows else BACKFILL_MAX_TOTAL_ROWS
    run_id = "broker-backfill-" + (os.environ.get("PANTHEON_REFRESH_RUN_ID") or now.strftime("%Y%m%dT%H%M%SZ"))

    result = run_backfill(
        output_dir=root,
        start=start_date,
        end=end_date,
        min_interval_seconds=min_interval_seconds,
        max_requests=max_requests,
        max_wall_seconds=max_wall_seconds,
        max_total_bytes=max_total_bytes,
        max_total_rows=max_total_rows,
        run_id=run_id,
    )
    payload = {
        "connector_id": "tw-finmind-broker-daily-report",
        "dataset": "tw_broker_top",
        "mode": "two_year_backfill",
        **result.to_dict(),
        "coverage": verify_two_year_backfill_coverage(root),
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    raise SystemExit(0 if result.status == "ok" else 1)
except SystemExit:
    raise
except BaseException:
    print(_redact(traceback.format_exc()), file=sys.stderr, flush=True)
    raise SystemExit(1)
BROKER_BACKFILL_PY
  )" || rc=$?
  local br_restore_rc=0 br_summary_json=""
  if [[ "${verify_only}" != "true" ]]; then
    bounded_runtime_record_memory "${br_dir}" "${cid}"
    BOUNDED_RUNTIME_SUMMARY_JSON=""
    bounded_runtime_restore_all_states || br_restore_rc=$?
    br_summary_json="${BOUNDED_RUNTIME_SUMMARY_JSON:-}"
    trap - INT TERM HUP PIPE
  fi
  out="$(printf '%s\n' "${out}" | tail -n1)"
  if [[ -z "${out}" ]] || ! python3 -c 'import json,sys; json.loads(sys.argv[1])' "${out}" >/dev/null 2>&1; then
    out="{\"connector_id\": \"tw-finmind-broker-daily-report\", \"dataset\": \"tw_broker_top\", \"mode\": \"two_year_backfill\", \"reason\": \"broker_backfill_no_receipt_rc_${rc}\", \"requests_made\": 0, \"status\": \"failed\"}"
  fi
  if [[ "${verify_only}" != "true" ]]; then
    out="$(python3 -c 'import json,sys
payload = json.loads(sys.argv[1])
br_raw, restore_rc = sys.argv[2], int(sys.argv[3])
if br_raw:
    br = json.loads(br_raw)
    payload["bounded_runtime"] = br
    if br.get("oom_killed"):
        payload["status"] = "failed"
        payload["reason"] = "source_ingest_killed_for_memory"
if restore_rc != 0:
    payload["status"] = "failed"
    payload["reason"] = "steady_restore_failed:bounded_runtime"
print(json.dumps(payload, ensure_ascii=False, sort_keys=True))' "${out}" "${br_summary_json}" "${br_restore_rc}")"
  fi
  BROKER_BACKFILL_JSON="${out}"
  if [[ -n "${output_path}" ]]; then printf '%s\n' "${BROKER_BACKFILL_JSON}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
  local status
  status="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("status") or "failed")' "${BROKER_BACKFILL_JSON}")"
  [[ "${status}" == "ok" ]]
}

# Compose services of the source-ingest family. Exactly one container must exist
# for each after a restore.
source_ingest_family_services() {
  printf '%s\n' source-ingest source-ingest-scheduler source-ingest-agora-projector
}

# Removes only containers that were created and never started (the leftover of
# an interrupted Compose recreate/rename). Running and exited steady containers
# are never touched. Every removal is logged with its container id.
remove_source_ingest_compose_leftovers() {
  local service cid
  for service in $(source_ingest_family_services); do
    while read -r cid; do
      [[ -n "${cid}" ]] || continue
      info "removing never-started Compose leftover container ${cid} (service=${service}, status=created)"
      docker rm -f "${cid}" >/dev/null 2>&1 || info "could not remove Compose leftover container ${cid}" >&2
    done < <(docker ps -a -q --filter "label=com.docker.compose.project=pantheon" \
      --filter "label=com.docker.compose.service=${service}" --filter "status=created" 2>/dev/null || true)
  done
  return 0
}

verify_source_ingest_container_counts() {
  local service count rc=0
  for service in $(source_ingest_family_services); do
    count="$(docker ps -a -q --filter "label=com.docker.compose.project=pantheon" \
      --filter "label=com.docker.compose.service=${service}" 2>/dev/null | sed '/^$/d' | wc -l | tr -d ' ' || true)"
    if [[ "${count:-0}" =~ ^[0-9]+$ ]] && (( count > 1 )); then
      info "expected exactly one ${service} container after restore, found ${count}" >&2
      rc=1
    fi
  done
  return "${rc}"
}

# Live host PIDs of this run's refresh-only calls (run id and call markers); never the
# steady check or this shell. STEADY_CHECK_PROC_ROOT is for tests only.
steady_check_find_refresh_orphans() {
  local proc_root="${STEADY_CHECK_PROC_ROOT:-/proc}" run_id="${PANTHEON_REFRESH_RUN_ID:-}" d pid env_text
  [[ -n "${run_id}" ]] || return 0
  for d in "${proc_root}"/[0-9]*; do
    pid="${d##*/}"
    [[ "${pid}" != "$$" && "${pid}" != "${BASHPID:-$$}" && -r "${d}/environ" ]] || continue
    env_text="$(tr '\0' '\n' < "${d}/environ" 2>/dev/null || true)"
    grep -qx "PANTHEON_REFRESH_RUN_ID=${run_id}" <<< "${env_text}" || continue
    grep -qx "PANTHEON_DEPLOY_COMPONENT=refresh-only" <<< "${env_text}" || continue
    grep -qx "STEADY_CHECK=true" <<< "${env_text}" && continue
    grep -qx "PREFLIGHT_ONLY=true" <<< "${env_text}" && continue
    # Children of this very call carry its call id: only other calls of the run are left-overs.
    [[ -n "${PANTHEON_REFRESH_CALL_ID:-}" ]] && grep -qx "PANTHEON_REFRESH_CALL_ID=${PANTHEON_REFRESH_CALL_ID}" <<< "${env_text}" && continue
    printf '%s\n' "${pid}"
  done
  return 0
}

# Waits a bounded time for a left-over refresh of this run to end; stops it when it does not.
# Sets STEADY_ORPHAN_ACTION (none|ended|stopped) and STEADY_ORPHAN_SECONDS and logs both.
steady_check_settle_refresh_orphans() {
  local wait_max="${STEADY_CHECK_ORPHAN_WAIT_SECONDS:-180}" poll="${STEADY_CHECK_ORPHAN_POLL_SECONDS:-5}"
  local elapsed=0 pids pid
  STEADY_ORPHAN_ACTION="none"; STEADY_ORPHAN_SECONDS=0; STEADY_ORPHAN_PIDS=""
  pids="$(steady_check_find_refresh_orphans)"
  [[ -n "${pids}" ]] || return 0
  STEADY_ORPHAN_PIDS="$(tr '\n' ',' <<< "${pids}" | sed 's/,$//')"
  info "left-over refresh process(es) of this run found: pids=${STEADY_ORPHAN_PIDS}; waiting up to ${wait_max}s"
  while [[ -n "${pids}" ]] && (( elapsed < wait_max )); do
    sleep "${poll}"; elapsed=$((elapsed + poll)); pids="$(steady_check_find_refresh_orphans)"
  done
  if [[ -z "${pids}" ]]; then
    STEADY_ORPHAN_ACTION="ended"; STEADY_ORPHAN_SECONDS="${elapsed}"
  else
    info "left-over refresh still running after ${elapsed}s; stopping pids=$(tr '\n' ',' <<< "${pids}")"
    # Its own signal handler restores the steady services; give that time to finish.
    for pid in ${pids}; do kill -TERM "${pid}" 2>/dev/null || true; done
    local grace_stop=0
    while [[ -n "${pids}" ]] && (( grace_stop < ${STEADY_CHECK_ORPHAN_STOP_SECONDS:-60} )); do
      sleep "${poll}"; grace_stop=$((grace_stop + poll)); elapsed=$((elapsed + poll)); pids="$(steady_check_find_refresh_orphans)"
    done
    for pid in ${pids}; do kill -KILL "${pid}" 2>/dev/null || true; done
    STEADY_ORPHAN_ACTION="stopped"; STEADY_ORPHAN_SECONDS="${elapsed}"
  fi
  info "left-over refresh: action=${STEADY_ORPHAN_ACTION} seconds=${STEADY_ORPHAN_SECONDS}"
  return 0
}

# Removes the outcome (and lock/temp) files that calls of this run left in /tmp, except this
# call's own output. Sets STEADY_CLEANUP_COUNT and STEADY_CLEANUP_BYTES. STEADY_CHECK_TMP_DIR is for tests.
steady_check_cleanup_call_files() {
  local run_id="${PANTHEON_REFRESH_RUN_ID:-}" tmp="${STEADY_CHECK_TMP_DIR:-/tmp}" own="${1:-}" f size
  STEADY_CLEANUP_COUNT=0; STEADY_CLEANUP_BYTES=0
  [[ -n "${run_id}" && "${run_id}" =~ ^[0-9]+$ ]] || return 0
  for f in "${tmp}/pantheon-refresh-outcome-${run_id}-"* "${tmp}/.pantheon-refresh-outcome-${run_id}-"*; do
    [[ -f "${f}" && ! -L "${f}" && "${f}" != "${own}" ]] || continue
    size="$(stat -c %s "${f}" 2>/dev/null || echo 0)"
    rm -f "${f}" && { STEADY_CLEANUP_COUNT=$((STEADY_CLEANUP_COUNT + 1)); STEADY_CLEANUP_BYTES=$((STEADY_CLEANUP_BYTES + size)); }
  done
  info "removed ${STEADY_CLEANUP_COUNT} left-over refresh call file(s), ${STEADY_CLEANUP_BYTES} bytes"
  return 0
}

# Seconds a service may stay in health "starting": its healthcheck start period plus one
# interval (Docker defaults 0s/30s when unset; 90+30 when the container cannot be inspected).
steady_check_health_bound_seconds() {
  docker inspect --format '{{json .Config.Healthcheck}}' "$1" 2>/dev/null | python3 -c 'import json,sys
try:
    h=json.load(sys.stdin) or {}
    print(int((int(h.get("StartPeriod") or 0)+int(h.get("Interval") or 30000000000))/1000000000))
except Exception:
    print(120)' 2>/dev/null || echo 120
}

# ---------------------------------------------------------------------------------------------
# TW-REFRESH-ONE-BOUNDED-RUNTIME-PER-RUN-20261120:
# One bounded runtime per refresh run: the first profile records the steady posture,
# stops the steady controller and applies the posture to the serving source-ingest once
# (run-wide egress; token only with a FinMind profile). Later profiles reuse it; the steady check restores once.
# BOUNDED_RUNTIME_STATE_ROOT is for tests only.
# ---------------------------------------------------------------------------------------------
bounded_runtime_state_dir() {
  printf '%s/pantheon-bounded-runtime-%s' "${BOUNDED_RUNTIME_STATE_ROOT:-/tmp}" "${PANTHEON_REFRESH_RUN_ID:-}"
}

bounded_runtime_list_state_dirs() {
  local root="${BOUNDED_RUNTIME_STATE_ROOT:-/tmp}" d
  for d in "${root}"/pantheon-bounded-runtime-[0-9]*; do
    [[ -d "${d}" && ! -L "${d}" && -s "${d}/state.env" ]] && printf '%s\n' "${d}"
  done
  return 0
}

# Sets KEY=VALUE in the state file (values are shell-quoted; the file is only ever sourced by this script).
bounded_runtime_state_set() {
  local dir="$1" key="$2" value="$3" tmp
  tmp="$(mktemp "${dir}/.state.XXXXXX")" || return 1
  { grep -v "^${key}=" "${dir}/state.env" 2>/dev/null || true; printf '%s=%q\n' "${key}" "${value}"; } > "${tmp}" \
    && mv -f "${tmp}" "${dir}/state.env"
}

# Reads memory.peak of the running source-ingest container and keeps the maximum in the state.
# The limit is the container's own memory limit; a container killed for memory sets BR_OOM=true.
bounded_runtime_record_memory() {
  local dir="$1" cid="$2" peak limit oom old_peak breakdown
  [[ -n "${cid}" && -s "${dir}/state.env" ]] || return 0
  peak="$(docker exec "${cid}" cat /sys/fs/cgroup/memory.peak 2>/dev/null | tr -dc '0-9' || true)"
  limit="$(docker inspect --format '{{.HostConfig.Memory}}' "${cid}" 2>/dev/null | tr -dc '0-9' || true)"
  oom="$(docker inspect --format '{{.State.OOMKilled}}' "${cid}" 2>/dev/null | tr -dc 'a-z' || true)"
  old_peak="$(sed -n 's/^BR_PEAK_BYTES=//p' "${dir}/state.env" | tail -n1 | tr -dc '0-9')"
  [[ "${peak}" =~ ^[0-9]+$ ]] || peak=""
  if [[ -n "${peak}" ]] && (( peak > ${old_peak:-0} )); then bounded_runtime_state_set "${dir}" BR_PEAK_BYTES "${peak}"; fi
  [[ "${limit}" =~ ^[0-9]+$ ]] && (( limit > 0 )) && bounded_runtime_state_set "${dir}" BR_LIMIT_BYTES "${limit}"
  [[ "${oom}" == "true" ]] && bounded_runtime_state_set "${dir}" BR_OOM true
  info "source-ingest memory.peak=${peak:-unknown} bytes limit=${limit:-unknown} bytes oom_killed=${oom:-unknown}"
  # Sample before the bounded container is removed. memory.stat is current usage, not a
  # breakdown of the historical peak; keep that distinction explicit in the run log.
  breakdown="$(docker exec "${cid}" cat /sys/fs/cgroup/memory.stat 2>/dev/null | awk '$1 == "anon" || $1 == "file" {printf "%s=%s ", $1, $2}' || true)"
  info "source-ingest memory.stat at sample (not peak): ${breakdown:-unavailable}"
  return 0
}

# Exit 0 when profiles must NOT start any more: on a Taiwan weekday the market opens at 00:55Z, so a
# profile may only start while it (profile budget) and the restore (restore budget) still end before.
bounded_runtime_market_open_guard() {
  python3 - <<'GUARD_PY'
import datetime, os, sys
raw = os.environ.get("PANTHEON_REFRESH_NOW", "").strip()
now = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else datetime.datetime.now(datetime.timezone.utc)
now = now.astimezone(datetime.timezone.utc)
profile = int(os.environ.get("PANTHEON_REFRESH_PROFILE_BUDGET_SECONDS") or "900")
restore = int(os.environ.get("PANTHEON_REFRESH_RESTORE_BUDGET_SECONDS") or "600")
open_minute = 55  # market open 09:00 Taipei = 01:00Z; steady posture must be back by 00:55Z
close_minute = 5 * 60 + 30  # 13:30 Taipei close
start_minute = open_minute - (profile + restore + 59) // 60
minute = now.hour * 60 + now.minute
if now.weekday() < 5 and start_minute <= minute < close_minute:
    print(f"market_open_0055z: not run so the steady posture is restored before the Taiwan market opens at 00:55Z (now {now.strftime('%H:%MZ')}, last profile start {start_minute // 60:02d}:{start_minute % 60:02d}Z)")
    sys.exit(0)
sys.exit(1)
GUARD_PY
}

# A profile must belong to the run's bounded runtime: its hosts are inside the union and a FinMind
# profile only runs when the run carries the FinMind token.
bounded_runtime_validate_profile() {
  [[ -n "${PANTHEON_BOUNDED_RUNTIME_HOSTS:-}" ]] || { info "bounded runtime run needs the union of run hosts" >&2; return 1; }
  python3 - "${PANTHEON_BOUNDED_RUNTIME_HOSTS}" "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" "${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}" <<'VALIDATE_PY'
import sys
run_hosts = {h.strip().lower() for h in sys.argv[1].split(",") if h.strip()}
profile_hosts = {h.strip().lower() for h in sys.argv[2].split(",") if h.strip()}
connector, finmind = sys.argv[3], sys.argv[4] == "true"
extra = sorted(profile_hosts - run_hosts)
if extra:
    raise SystemExit("bounded_runtime_hosts_not_in_run_union: " + ",".join(extra))
if connector.startswith("tw-finmind-") and not finmind:
    raise SystemExit("bounded_runtime_has_no_finmind_token_for_" + connector)
VALIDATE_PY
}

# Exact pre-environment comparison never prints values (including credentials). Every recorded
# steady container must still be running; a healthy replacement does not satisfy this check.
bounded_runtime_matches_steady_record() {
  local dir="$1" cid="$2" current_image="$3" steady_id
  [[ -n "${cid}" && -n "${current_image}" && "${current_image}" == "${BR_IMAGE_ID:-}" ]] || return 1
  [[ "$(docker inspect --format '{{.State.Status}}' "${cid}" 2>/dev/null)" == running ]] || return 1
  for steady_id in ${BR_STEADY_IDS:-}; do
    [[ "$(docker inspect --format '{{.State.Status}}' "${steady_id}" 2>/dev/null)" == running ]] || return 1
  done
  docker inspect --format '{{json .Config.Env}}' "${cid}" 2>/dev/null | python3 -c 'import json,sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        before = json.load(f)
    after = json.load(sys.stdin)
    assert isinstance(before, list) and isinstance(after, list)
    assert all(isinstance(x, str) and "=" in x for x in before + after)
    sys.exit(0 if sorted(before) == sorted(after) else 1)
except Exception:
    sys.exit(1)' "${dir}/pre_env.json"
}

# Retire (restoring nothing) a record that was never entered or was superseded by a
# later release, only with no pantheon-bounded-refresh-* container and a healthy
# steady posture; an entered same-image record with exact pre-environment and running
# containers is restored_in_place. Leaves one receipt line in the capped
# BOUNDED_RUNTIME_RETIRED_LOG. Returns 0 when retired, 1 to restore as recorded.
# (TW-REFRESH-STALE-BOUNDED-RUNTIME-RECORD-BLOCKS-REFRESH-20261127: run 45985422058's
# never-entered record with a vanished image failed every later refresh.)
bounded_runtime_retire_if_not_in_place() {
  local dir="$1" current_image="$2" cid="${3:-}" retire_reason="" steady_id steady_left=0 reason="" waited_cids=" " receipt log cap
  [[ -z "$(docker ps -a -q --filter 'name=^pantheon-bounded-refresh-' 2>/dev/null || true)" ]] || return 1
  if [[ "${BR_PHASE:-}" != "entered" && "${BR_ENTER_COUNT:-0}" == "0" ]]; then
    retire_reason="never_entered"
  else
    for steady_id in ${BR_STEADY_IDS:-}; do
      docker inspect --format '{{.State.Status}}' "${steady_id}" >/dev/null 2>&1 && steady_left=$((steady_left + 1))
    done
    if [[ -n "${current_image}" && "${current_image}" != "${BR_IMAGE_ID:-}" ]]; then
      retire_reason="superseded_by_release"
    elif [[ -n "${BR_STEADY_IDS:-}" ]] && (( steady_left == 0 )); then
      retire_reason="superseded_by_release"
    fi
  fi
  if [[ -z "${retire_reason}" ]] && bounded_runtime_matches_steady_record "${dir}" "${cid}" "${current_image}"; then
    retire_reason="restored_in_place"
  fi
  [[ -n "${retire_reason}" ]] || return 1
  if ! source_ingest_runtime_posture_clear "${cid}"; then
    info "bounded runtime record ${dir} looks ${retire_reason} but the bounded posture could not be dropped; restoring it as recorded"
    return 1
  fi
  steady_posture_problem
  if [[ -n "${reason}" ]]; then
    info "bounded runtime record ${dir} looks ${retire_reason} but the steady posture is not healthy (${reason}); restoring it as recorded"
    return 1
  fi
  receipt="bounded runtime record retired: run=${dir##*-} phase=${BR_PHASE:-unknown} enter_count=${BR_ENTER_COUNT:-0} reason=${retire_reason} recorded_image=${BR_IMAGE_ID:-none} current_image=${current_image:-none} record=${dir}"
  info "${receipt}"
  log="${BOUNDED_RUNTIME_RETIRED_LOG:-${BOUNDED_RUNTIME_STATE_ROOT:-/tmp}/pantheon-bounded-runtime-retired.log}"
  cap="${BOUNDED_RUNTIME_RETIRED_LOG_LINES:-50}"
  if [[ ! -L "${log}" ]]; then
    { tail -n "$(( cap > 1 ? cap - 1 : 0 ))" "${log}" 2>/dev/null || true; printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${receipt}"; } > "${log}.tmp" \
      && mv -f "${log}.tmp" "${log}" || info "could not append the retirement receipt to ${log}" >&2
  fi
  BOUNDED_RUNTIME_RETIRE_REASON="${retire_reason}"
  BOUNDED_RUNTIME_SUMMARY_JSON="$(python3 -c 'import json,sys
a=sys.argv[1:]
print(json.dumps({"retired": {"current_image": a[3], "phase": a[1], "reason": a[2], "recorded_image": a[4], "run_id": a[0]}, "restore_recreates": 0}, sort_keys=True))' \
    "${dir##*-}" "${BR_PHASE:-unknown}" "${retire_reason}" "${current_image:-}" "${BR_IMAGE_ID:-}")"
  rm -rf "${dir}"
  return 0
}

# Restore ONE bounded runtime from its record (pre-environment, image, stopped
# services, leftovers, counts), or retire it if no longer in place. Sets
# BOUNDED_RUNTIME_SUMMARY_JSON and, on failure, BOUNDED_RUNTIME_RESTORE_FAILED_PART.
# The state directory is removed only on success.
bounded_runtime_restore_from_state() {
  local dir="$1" restore_rc=0 restore_recreates=0 cid current_image="" parts=() sched_cid sched_mode readiness_rc=0 reason="" waited_cids=" "
  BOUNDED_RUNTIME_SUMMARY_JSON=""; BOUNDED_RUNTIME_RETIRE_REASON=""; BOUNDED_RUNTIME_RESTORE_FAILED_PART=""
  [[ -s "${dir}/state.env" && -s "${dir}/pre_env.json" ]] || { info "bounded runtime state ${dir} is incomplete; refusing unverified restore" >&2; BOUNDED_RUNTIME_RESTORE_FAILED_PART="record_incomplete"; return 1; }
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
  [[ -z "${cid}" ]] || current_image="$(docker inspect --format '{{.Image}}' "${cid}" 2>/dev/null || true)"
  local BR_IMAGE_ID="" BR_STEADY_IDS="" BR_CONTROLLER_MODE="" BR_ENTER_COUNT=0 BR_PEAK_BYTES="" BR_LIMIT_BYTES="" BR_OOM="false" BR_HOSTS="" BR_FINMIND="false" BR_PHASE=""
  # shellcheck disable=SC1091
  source "${dir}/state.env" || { BOUNDED_RUNTIME_RESTORE_FAILED_PART="record_incomplete"; return 1; }
  bounded_runtime_retire_if_not_in_place "${dir}" "${current_image}" "${cid}" && return 0
  bounded_runtime_record_memory "${dir}" "${cid}"
  # shellcheck disable=SC1091
  source "${dir}/state.env" || true
  local bounded
  bounded="$(docker ps -a -q --filter 'name=^pantheon-bounded-refresh-' 2>/dev/null || true)"
  # shellcheck disable=SC2086
  [[ -z "${bounded}" ]] || docker rm -f ${bounded} >/dev/null 2>&1 || true
  remove_source_ingest_compose_leftovers
  unset SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS SOURCE_INGEST_BOUNDED_DATASET || true
  info "restoring steady collector-host egress posture and source controller to ${BR_CONTROLLER_MODE:-reconcile_only} (bounded runtime of run ${dir##*-}, once)"
  if [[ -n "${BR_IMAGE_ID}" ]] && ! docker image inspect --format '{{.Id}}' "${BR_IMAGE_ID}" >/dev/null 2>&1; then
    info "recorded source-ingest image ${BR_IMAGE_ID} of run ${dir##*-} no longer exists; source-ingest is not recreated" >&2
    restore_rc=1; parts+=("recorded_image_missing")
  else
    SOURCE_INGEST_RESTORE_CONTROLLER_MODE="${BR_CONTROLLER_MODE:-reconcile_only}" \
      manage_source_ingest_refresh_runtime "${dir}/pre_env.json" restore "${BR_IMAGE_ID}" defer_ready || readiness_rc=$?
    local restored_cid
    restored_cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
    [[ "${restored_cid}" == "${cid}" ]] || restore_recreates=1
    # Image/env/recreate failures are final; readiness is awaited only after the steady scheduler is up.
    if (( readiness_rc != 0 )); then restore_rc=1; parts+=("source_ingest_restore"); fi
  fi
  # shellcheck disable=SC2086
  if [[ -n "${BR_STEADY_IDS}" ]]; then docker start ${BR_STEADY_IDS} >/dev/null 2>&1 || { restore_rc=1; parts+=("steady_container_start"); }; fi
  # The steady scheduler is running now, so the API can become ready: wait for it (process liveness is not readiness).
  # Only after every prerequisite (image, env recreate, steady start) succeeded; otherwise the known failure stands.
  if (( restore_rc == 0 && readiness_rc == 0 )); then
    wait_for_source_ingest_restore_readiness || readiness_rc=$?
    # Deadline exit 75 gets one recheck below; any other nonzero wait exit fails closed with the record kept.
    if (( readiness_rc != 0 && readiness_rc != 75 )); then restore_rc=1; parts+=("source_ingest_restore"); fi
  fi
  remove_source_ingest_compose_leftovers
  verify_source_ingest_container_counts || { restore_rc=1; parts+=("container_counts"); LAST_REMOTE_DEPLOY_ERROR="source_ingest_container_count"; }
  if [[ "${BR_CONTROLLER_MODE}" == "collector_steady_pull" ]]; then
    sched_cid="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q source-ingest-scheduler 2>/dev/null | head -n1 || true)"
    sched_mode="$(docker inspect --format '{{json .Config.Env}}' "${sched_cid}" 2>/dev/null | python3 -c 'import json,sys
try:
    env=dict(x.split("=",1) for x in json.load(sys.stdin) if "=" in x)
except Exception:
    env={}
print((env.get("SOURCE_INGEST_CONTROLLER_MODE") or "").strip())' 2>/dev/null || true)"
    [[ "${sched_mode}" == "${BR_CONTROLLER_MODE}" ]] || { restore_rc=1; parts+=("controller_mode"); }
  fi
  if (( readiness_rc == 75 )); then
    cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
    reason="source_ingest_readiness_timeout"
    if [[ -n "${cid}" ]]; then
      info "restore readiness deadline ended; rechecking steady posture and API readiness once"
      STEADY_CHECK_HEALTH_BUDGET_SECONDS=120 steady_posture_problem
      # A healthy Docker liveness check alone does not establish application readiness.
      if [[ -z "${reason}" ]] && ! curl -fsS --max-time 5 --connect-timeout 5 "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/readyz" >/dev/null; then
        reason="source_ingest_readiness_timeout"
      fi
    fi
    if [[ -n "${reason}" ]]; then restore_rc=1; parts+=("source_ingest_restore"); fi
  fi
  BOUNDED_RUNTIME_SUMMARY_JSON="$(python3 -c 'import json,sys
a=sys.argv[1:]
print(json.dumps({"enter_count": int(a[0] or 0), "enter_recreates": 0, "restore_recreates": int(a[6]), "memory_peak_bytes": int(a[1]) if a[1].isdigit() else None, "memory_limit_bytes": int(a[2]) if a[2].isdigit() else None, "oom_killed": a[3] == "true", "hosts": a[4], "finmind_token": a[5] == "true"}, sort_keys=True))' \
    "${BR_ENTER_COUNT}" "${BR_PEAK_BYTES}" "${BR_LIMIT_BYTES}" "${BR_OOM}" "${BR_HOSTS}" "${BR_FINMIND}" "${restore_recreates}")"
  if (( restore_rc == 0 )); then
    rm -rf "${dir}"
  else
    BOUNDED_RUNTIME_RESTORE_FAILED_PART="$(IFS=,; printf '%s' "${parts[*]:-unknown}")"
    info "bounded runtime record ${dir} kept: restore failed at ${BOUNDED_RUNTIME_RESTORE_FAILED_PART}" >&2
  fi
  return "${restore_rc}"
}

# Restores every bounded runtime recorded on this host (this run's and any a dead run left); records that are
# no longer in place are retired instead. BOUNDED_RUNTIME_FAILED_PARTS names each failed record and its part.
bounded_runtime_restore_all_states() {
  local dir rc=0 own_dir own_summary=""
  own_dir="$(bounded_runtime_state_dir)"
  BOUNDED_RUNTIME_SUMMARY_JSON=""; BOUNDED_RUNTIME_RESTORED=0; BOUNDED_RUNTIME_RETIRED=0; BOUNDED_RUNTIME_FAILED_PARTS=""
  while read -r dir; do
    [[ -n "${dir}" ]] || continue
    if bounded_runtime_restore_from_state "${dir}"; then
      if [[ -n "${BOUNDED_RUNTIME_RETIRE_REASON}" ]]; then
        BOUNDED_RUNTIME_RETIRED=$((BOUNDED_RUNTIME_RETIRED + 1))
      else
        BOUNDED_RUNTIME_RESTORED=$((BOUNDED_RUNTIME_RESTORED + 1))
      fi
    else
      rc=1
      BOUNDED_RUNTIME_RESTORED=$((BOUNDED_RUNTIME_RESTORED + 1))
      BOUNDED_RUNTIME_FAILED_PARTS+="${BOUNDED_RUNTIME_FAILED_PARTS:+;}run_${dir##*-}:${BOUNDED_RUNTIME_RESTORE_FAILED_PART:-unknown}"
    fi
    [[ "${dir}" != "${own_dir}" ]] || own_summary="${BOUNDED_RUNTIME_SUMMARY_JSON}"
  done < <(bounded_runtime_list_state_dirs)
  [[ -z "${own_summary}" ]] || BOUNDED_RUNTIME_SUMMARY_JSON="${own_summary}"
  return "${rc}"
}

# Sets "reason" (dynamically scoped: the caller declares reason and waited_cids) to the first problem of the
# steady posture, or to empty when source-ingest and its scheduler run healthy in collector_steady_pull with no
# bounded one-shot container, no created leftover and one container per service.
steady_posture_problem() {
  reason=""
  local s c st md hl bound waited poll="${STEADY_CHECK_HEALTH_POLL_SECONDS:-5}"
  local health_deadline="" remaining pause
  if [[ -n "${STEADY_CHECK_HEALTH_BUDGET_SECONDS:-}" ]]; then
    health_deadline=$(( $(source_ingest_restore_clock) + STEADY_CHECK_HEALTH_BUDGET_SECONDS ))
  fi
  for s in source-ingest source-ingest-scheduler; do
    c="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q "${s}" 2>/dev/null | head -n1 || true)"
    [[ -n "${c}" ]] || { reason="${s}_not_running"; return 0; }
    hl="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "${c}" 2>/dev/null || true)"
    # A service that was just started or recreated is still in its start period: wait for
    # it to leave "starting" (at most start period + one interval) before judging it.
    # An already healthy service is judged at once. Waited once per container.
    if [[ "${hl}" == "starting" && "${waited_cids}" != *" ${c} "* ]]; then
      waited_cids+="${c} "
      bound="$(steady_check_health_bound_seconds "${c}")"; waited=0
      info "${s} health is starting; waiting up to ${bound}s (start period + one interval)"
      while [[ "${hl}" == "starting" ]] && (( waited < bound )); do
        pause="${poll}"
        if [[ -n "${health_deadline}" ]]; then
          remaining=$((health_deadline - $(source_ingest_restore_clock)))
          (( remaining > 0 )) || break
          (( remaining >= pause )) || pause="${remaining}"
        fi
        sleep "${pause}"; waited=$((waited + pause))
        hl="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "${c}" 2>/dev/null || true)"
      done
      info "${s} health=${hl:-none} after ${waited}s"
    fi
    if [[ -n "${hl}" && "${hl}" != "healthy" ]]; then reason="${s}_${hl}"; return 0; fi
  done
  c="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q source-ingest 2>/dev/null | head -n1 || true)"
  if [[ "$(docker exec "${c}" sh -c 'test -e "${SOURCE_INGEST_RUNTIME_POSTURE_DIR:-/nonexistent}/posture.json" && echo bounded_posture_present' 2>/dev/null || true)" == "bounded_posture_present" ]]; then
    reason="bounded_posture_present"; return 0
  fi
  c="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q source-ingest-scheduler 2>/dev/null | head -n1 || true)"
  md="$(docker inspect --format '{{json .Config.Env}}' "${c}" 2>/dev/null | python3 -c 'import json,sys
try:
  env=dict(x.split("=",1) for x in json.load(sys.stdin) if "=" in x)
except Exception:
  env={}
print((env.get("SOURCE_INGEST_CONTROLLER_MODE") or "").strip())' || true)"
  [[ "${md}" == "collector_steady_pull" ]] || { reason="scheduler_mode_${md:-unknown}"; return 0; }
  if [[ -n "$(docker ps -a -q --filter 'name=^pantheon-bounded-refresh-' 2>/dev/null || true)" ]]; then
    reason="bounded_refresh_containers_present"; return 0
  fi
  if [[ -n "$(docker ps -a -q --filter "label=com.docker.compose.project=pantheon" --filter "label=com.docker.compose.service=source-ingest" --filter status=created 2>/dev/null || true)" ]]; then
    reason="created_leftover_present"; return 0
  fi
  verify_source_ingest_container_counts >/dev/null 2>&1 || reason="source_ingest_container_count"
  return 0
}

# Probe and, when needed, repair the steady posture after a refresh run ended
# (including by timeout or cancellation). Writes a small JSON outcome.
# status: healthy | restored | failed.
execute_steady_posture_check() {
  local output_path="${1:-}" grace="${STEADY_CHECK_GRACE_SECONDS:-90}"
  local reason="" status="healthy" attempt=0 svc cid state mode health waited_cids=" "
  steady_check_settle_refresh_orphans
  steady_check_cleanup_call_files "${output_path}"
  # The one steady restore of the run: from the state the bounded runtime recorded when it was entered.
  local br_restore_rc=0 br_restored="false"
  BOUNDED_RUNTIME_SUMMARY_JSON=""; BOUNDED_RUNTIME_RESTORED=0
  if [[ -n "$(bounded_runtime_list_state_dirs)" ]]; then
    bounded_runtime_restore_all_states || br_restore_rc=$?
    # Only a record that was restored (or failed to) counts as the run's restore; a retired one restored nothing.
    (( BOUNDED_RUNTIME_RESTORED == 0 )) || br_restored="true"
  fi
  if (( br_restore_rc != 0 )); then
    reason="steady_restore_failed:bounded_runtime:${BOUNDED_RUNTIME_FAILED_PARTS:-unknown}"
  else
    steady_posture_problem
  fi
  # An orphaned remote refresh may still be finishing its own restore: give it time.
  while [[ -n "${reason}" ]] && (( br_restore_rc == 0 )) && (( attempt * 15 < grace )); do
    sleep 15; attempt=$((attempt + 1)); steady_posture_problem
  done
  if [[ -n "${reason}" && ${br_restore_rc} -ne 0 ]]; then
    status="failed"
  elif [[ -n "${reason}" ]]; then
    local first_reason="${reason}" restore_rc=0
    info "steady posture check failed: ${first_reason}; running the steady restore"
    local env_file; env_file="$(mktemp)"
    local src_cid running_image
    src_cid="$(docker compose -p pantheon -f docker-compose.yml ps -a -q source-ingest 2>/dev/null | head -n1 || true)"
    if [[ -z "${src_cid}" ]]; then
      restore_rc=1; reason="steady_service_missing"
    else
      docker inspect --format '{{json .Config.Env}}' "${src_cid}" 2>/dev/null | python3 -c 'import json,sys
drop=("SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS","SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS","SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS","SOURCE_INGEST_BOUNDED_DATASET")
env=[x for x in json.load(sys.stdin) if x.split("=",1)[0] not in drop]
json.dump(env,sys.stdout)' > "${env_file}" || restore_rc=1
      running_image="$(docker inspect --format '{{.Image}}' "${src_cid}" 2>/dev/null || true)"
      local bounded; bounded="$(docker ps -a -q --filter 'name=^pantheon-bounded-refresh-' 2>/dev/null || true)"
      # shellcheck disable=SC2086
      [[ -z "${bounded}" ]] || docker rm -f ${bounded} >/dev/null 2>&1 || true
      remove_source_ingest_compose_leftovers
      export SOURCE_INGEST_RESTORE_CONTROLLER_MODE="collector_steady_pull"
      if (( restore_rc == 0 )); then
        manage_source_ingest_refresh_runtime "${env_file}" restore "${running_image}" || restore_rc=$?
      fi
      for svc in source-ingest-scheduler source-ingest-agora-projector; do
        cid="$(docker compose -p pantheon -f docker-compose.yml ps -a -q "${svc}" 2>/dev/null | head -n1 || true)"
        [[ -n "${cid}" ]] && { docker start "${cid}" >/dev/null 2>&1 || restore_rc=1; }
      done
      remove_source_ingest_compose_leftovers
      if (( restore_rc != 0 )); then
        reason="steady_restore_failed:${first_reason}"
      else
        waited_cids=" "
        steady_posture_problem
        if [[ -n "${reason}" ]]; then restore_rc=1; reason="steady_restore_incomplete:${reason}"; fi
      fi
    fi
    rm -f "${env_file}"
    if (( restore_rc == 0 )); then status="restored"; reason="${first_reason}"; else status="failed"; fi
  fi
  if [[ "${br_restored}" == "true" && "${status}" == "healthy" ]]; then
    # Restoring the bounded runtime is the normal end of a run; a stopped left-over process or a
    # container killed for memory is not.
    if [[ "${STEADY_ORPHAN_ACTION:-none}" == "stopped" ]]; then
      status="restored"; reason="bounded_runtime_restored_after_left_over_process_stopped"
    elif [[ "${BOUNDED_RUNTIME_SUMMARY_JSON}" == *'"oom_killed": true'* ]]; then
      status="failed"; reason="source_ingest_killed_for_memory"
    else
      reason="bounded_runtime_restored_once"
    fi
  fi
  if [[ "${br_restored}" != "true" && "${status}" == "healthy" ]] && (( ${BOUNDED_RUNTIME_RETIRED:-0} > 0 )); then
    reason="bounded_runtime_record_retired"
  fi
  [[ -n "${output_path}" ]] && BOUNDED_RUNTIME_SUMMARY_JSON="${BOUNDED_RUNTIME_SUMMARY_JSON:-}" STEADY_ORPHAN_ACTION="${STEADY_ORPHAN_ACTION:-none}" STEADY_ORPHAN_PIDS="${STEADY_ORPHAN_PIDS:-}" STEADY_ORPHAN_SECONDS="${STEADY_ORPHAN_SECONDS:-0}" STEADY_CLEANUP_COUNT="${STEADY_CLEANUP_COUNT:-0}" STEADY_CLEANUP_BYTES="${STEADY_CLEANUP_BYTES:-0}" python3 - "${output_path}" "${status}" "${reason}" <<'STEADY_PY'
import json, os, sys
path, status, reason = sys.argv[1:4]
payload = {"mode": "collector_steady_pull", "reason": reason, "status": status}
if os.environ.get("STEADY_ORPHAN_ACTION", "none") != "none":
    payload["orphan"] = {"action": os.environ["STEADY_ORPHAN_ACTION"], "pids": os.environ.get("STEADY_ORPHAN_PIDS", ""), "seconds": int(os.environ.get("STEADY_ORPHAN_SECONDS") or 0)}
if int(os.environ.get("STEADY_CLEANUP_COUNT") or 0):
    payload["cleanup"] = {"bytes": int(os.environ.get("STEADY_CLEANUP_BYTES") or 0), "files": int(os.environ["STEADY_CLEANUP_COUNT"])}
if os.environ.get("PANTHEON_REFRESH_CALL_ID"):
    payload["call_id"] = os.environ["PANTHEON_REFRESH_CALL_ID"]
if os.environ.get("BOUNDED_RUNTIME_SUMMARY_JSON"):
    payload["bounded_runtime"] = json.loads(os.environ["BOUNDED_RUNTIME_SUMMARY_JSON"])
with open(path, "w", encoding="utf-8") as f:
    f.write(json.dumps(payload, sort_keys=True) + "\n")
STEADY_PY
  info "steady posture check: status=${status} reason=${reason:-none}"
  [[ "${status}" != "failed" ]]
}

execute_bounded_source_refresh_entrypoint() {
  local force="${1:-false}" output_path="${2:-}" preflight_output preflight_status default_allowed_hosts default_bounded_dataset
  default_allowed_hosts="openapi.twse.com.tw,www.tpex.org.tw"
  default_bounded_dataset=""
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-tw-twse-tpex-official-market}" == "tw-taifex-futures-options-chip" ]]; then
    default_allowed_hosts="openapi.taifex.com.tw,www.taifex.com.tw"
    default_bounded_dataset="taifex_ssf_contracts"
  elif [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-finmind-broker-daily-report" ]]; then
    default_allowed_hosts="api.finmindtrade.com,storage.googleapis.com"
    default_bounded_dataset="tw_broker_top"
  elif [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-finmind-kbar-1m" ]]; then
    default_allowed_hosts="api.finmindtrade.com"
    default_bounded_dataset="tw_price_1m"
  fi
  # Resolve active Taiwan paper symbols first so the preflight checks the same symbols as the refresh.
  PANTHEON_DEV_COMPOSE_PROFILES="root,source-ingest-scheduler" \
  PANTHEON_EXTERNAL_EGRESS="allowlist" \
  PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-${default_allowed_hosts}}" \
  SOURCE_INGEST_BOUNDED_CONNECTOR_ID="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-tw-twse-tpex-official-market}" \
  SOURCE_INGEST_BOUNDED_DATASET="${SOURCE_INGEST_BOUNDED_DATASET:-${default_bounded_dataset}}" \
  SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS:-1800}" \
  SOURCE_INGEST_CONTROLLER_MODE="reconcile_and_pull" \
  SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL="reconciled_live_proof" \
  SOURCE_INGEST_CONTROLLER_RESTART_POLICY="no" \
  SOURCE_INGEST_CONTROLLER_MAX_TICKS="1" \
  SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY="1" \
  SOURCE_INGEST_MAX_RECORDS="${SOURCE_INGEST_MAX_RECORDS:-100}"
  export PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS SOURCE_INGEST_BOUNDED_CONNECTOR_ID SOURCE_INGEST_BOUNDED_DATASET SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS SOURCE_INGEST_MAX_RECORDS
  validate_source_refresh_profile
  # Deliberately not local: the restore/cleanup traps can run after this function returns.
  BOUNDED_RUN_MODE=false
  [[ "${PANTHEON_BOUNDED_RUNTIME_RUN:-false}" != "true" ]] || BOUNDED_RUN_MODE=true
  BOUNDED_REFRESH_CAPTURED_LOG_FILE="$(mktemp)"
  BOUNDED_REFRESH_READBACK_OUTCOME_JSON=""
  write_bounded_refresh_outcome() {
    [[ -n "${output_path:-}" ]] || return 0
    local out_status="$1" out_reason="$2" base_json="${3:-${BOUNDED_REFRESH_READBACK_OUTCOME_JSON:-}}"
    PREVIOUS_PROFILE_ACTION="${PREVIOUS_PROFILE_ACTION:-none}" PREVIOUS_PROFILE_PIDS="${PREVIOUS_PROFILE_PIDS:-}" PREVIOUS_PROFILE_SECONDS="${PREVIOUS_PROFILE_SECONDS:-0}" \
    python3 - "${output_path}" "${out_status}" "${out_reason:0:2048}" "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}" "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" "${SOURCE_INGEST_BOUNDED_DATASET:-}" 3< <(printf '%s' "${base_json}") <<'OUTCOME_PY'
import json, os, pathlib, sys
out_path, status, reason, log_file, connector_id, dataset = sys.argv[1:7]
with os.fdopen(3, "r", encoding="utf-8", errors="replace") as base_fh:
    base_raw = base_fh.read()
payload = {}
if base_raw:
    try:
        parsed = json.loads(base_raw, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
        if isinstance(parsed, dict):
            payload.update(parsed)
    except Exception:
        pass
log_text = ""
if log_file and pathlib.Path(log_file).is_file():
    log_text = pathlib.Path(log_file).read_text(encoding="utf-8", errors="replace").strip()
payload["status"] = status or payload.get("status") or "failed"
payload["reason"] = reason or payload.get("reason") or ("refreshed" if payload["status"] == "completed" else "unknown")
payload["log"] = log_text
if connector_id and "connector_id" not in payload:
    payload["connector_id"] = connector_id
if dataset and "dataset" not in payload:
    payload["dataset"] = dataset
if os.environ.get("PANTHEON_REFRESH_CALL_ID"):
    payload["call_id"] = os.environ["PANTHEON_REFRESH_CALL_ID"]
if os.environ.get("BROKER_WHOLE_MARKET_JSON") and connector_id == "tw-finmind-broker-daily-report":
    # SOURCE-BROKER-WHOLE-MARKET-DAILY-20261127: the whole-market run receipt (counts, requests, bytes, coverage).
    try:
        wm = json.loads(os.environ["BROKER_WHOLE_MARKET_JSON"])
    except ValueError:
        wm = {"status": "failed", "reason": "unreadable whole-market receipt"}
    payload["broker_whole_market"] = wm
    if wm.get("fallback_required") or wm.get("status") == "failed":
        payload["coordinator_notice"] = ("FinMind whole-day broker file not stored (" + str(wm.get("status")) + ": "
                                         + str(wm.get("reason") or "") + "); per-symbol fallback for the active symbols")
if os.environ.get("PREVIOUS_PROFILE_ACTION", "none") != "none":
    payload["previous_profile_process"] = {"action": os.environ["PREVIOUS_PROFILE_ACTION"], "pids": os.environ.get("PREVIOUS_PROFILE_PIDS", ""), "seconds": int(os.environ.get("PREVIOUS_PROFILE_SECONDS") or 0)}
pathlib.Path(out_path).write_text(json.dumps(payload, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
OUTCOME_PY
  }
  handle_pre_mutation_refresh_exit() {
    local rc=$?
    trap - EXIT INT TERM
    if (( rc != 0 )); then
      local fail_reason="${LAST_REMOTE_DEPLOY_ERROR:-bounded_refresh_preflight_failed}"
      # Every connector records its failure outcome and captured log in the
      # requested output file (a no-op without --output), so a failed Taiwan
      # refresh keeps its own logs instead of an empty block.
      write_bounded_refresh_outcome "failed" "${fail_reason}" || true
      # In a run steady_env is the recorded pre-environment of the run's bounded runtime: never delete it here.
      [[ "${BOUNDED_RUN_MODE:-false}" == "true" ]] || rm -f "${steady_env:-}"
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      if [[ "${NON_BLOCKING_REFRESH:-false}" == "true" && "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ ]]; then
        info "non-blocking TAIFEX refresh failed before container mutation (rc=${rc}, reason=${fail_reason}); continuing without failing release"
        exit 0
      fi
      exit "${rc}"
    fi
    rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
  }
  trap handle_pre_mutation_refresh_exit EXIT INT TERM
  if [[ "${BOUNDED_RUN_MODE}" == "true" ]]; then
    [[ "${PANTHEON_REFRESH_RUN_ID:-}" =~ ^[0-9]+$ ]] || error "bounded runtime run needs the numeric PANTHEON_REFRESH_RUN_ID (bounded_runtime_run_id_missing)"
    local guard_reason
    # A previous profile of this run that timed out may still run on this host: wait a bounded time
    # for it to end or stop it, and record which, before this profile may touch the stack.
    steady_check_settle_refresh_orphans
    PREVIOUS_PROFILE_ACTION="${STEADY_ORPHAN_ACTION:-none}"; PREVIOUS_PROFILE_PIDS="${STEADY_ORPHAN_PIDS:-}"; PREVIOUS_PROFILE_SECONDS="${STEADY_ORPHAN_SECONDS:-0}"
    [[ "${PREVIOUS_PROFILE_ACTION}" == "none" ]] || printf 'previous profile process of this run: action=%s pids=%s seconds=%s\n' "${PREVIOUS_PROFILE_ACTION}" "${PREVIOUS_PROFILE_PIDS}" "${PREVIOUS_PROFILE_SECONDS}" >> "${BOUNDED_REFRESH_CAPTURED_LOG_FILE}"
    if guard_reason="$(bounded_runtime_market_open_guard)"; then
      info "bounded source refresh not run: ${guard_reason}"
      # Restore the steady posture now, even though profiles remain; the run ends failed through the summary step.
      local guard_restore_rc=0
      if [[ -n "$(bounded_runtime_list_state_dirs)" ]]; then bounded_runtime_restore_all_states || guard_restore_rc=$?; fi
      write_bounded_refresh_outcome "not_run" "${guard_reason}" '{"status": "not_run"}'
      (( guard_restore_rc == 0 )) || write_bounded_refresh_outcome "failed" "steady_restore_failed_at_market_open (${BOUNDED_RUNTIME_FAILED_PARTS:-unknown}): ${guard_reason}" '{"status": "failed"}'
      trap - EXIT INT TERM
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      return 1
    fi
    local validate_err
    validate_err="$(bounded_runtime_validate_profile 2>&1)" || error "bounded runtime profile rejected: ${validate_err##*$'\n'}"
  fi
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-finmind-broker-daily-report|tw-finmind-kbar-1m|tw-finmind-monthly-revenue|tw-finmind-quarterly-statements|tw-finmind-valuation)$ && -z "${FINMIND_API_TOKEN:-}" ]]; then
    # No credential: record the reason and leave the stack untouched.
    write_bounded_refresh_outcome "skipped" "missing_credential" '{"status": "skipped", "reason": "missing_credential"}'
    info "FinMind broker refresh skipped: missing_credential (no container mutation)"
    trap - EXIT INT TERM
    rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
    return 0
  fi
  if [[ "${BOUNDED_RUN_MODE}" == "true" && -n "$(bounded_runtime_list_state_dirs)" ]]; then
    # A bounded runtime record exists, so a refresh run stopped the steady controller: a stale
    # controller heartbeat is expected until that runtime is restored (run 46323645365).
    wait_for_bounded_source_ingest_readiness \
      || error "source-ingest /readyz did not become ready before bounded refresh preflight"
  else
    curl_with_retry "${SOURCE_INGEST_API_URL:-http://127.0.0.1:18097}/readyz" 36 5 --max-time 5 --connect-timeout 5 \
      || error "source-ingest /readyz did not become ready before bounded refresh preflight"
  fi
  local bounded_session_selected_at="${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-${PANTHEON_REFRESH_PREFLIGHT_NOW:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}}"
  resolve_bounded_source_refresh_active_symbols
  local broker_whole_market=false
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-finmind-broker-daily-report" && "${BROKER_WHOLE_MARKET_DISABLED:-false}" != "true" ]]; then
    broker_whole_market=true
    # Read-only fast path: no provider call and no factory repair from the steady runtime.
    # This keeps later resume windows from recreating the API after the session is complete.
    run_finmind_broker_whole_market true || true
    if [[ "${BROKER_WHOLE_MARKET_JSON}" == *'"status": "already_complete"'* ]]; then
      export BROKER_WHOLE_MARKET_JSON
      write_bounded_refresh_outcome "completed" "whole_market_already_complete" '{"path":"whole_market_per_symbol"}'
      trap - EXIT INT TERM
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      return 0
    fi
    preflight_output='{"status":"proceed","reason":"whole_market_per_symbol_cursor"}'
  elif [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-finmind-kbar-1m" ]]; then
    preflight_output="$(check_finmind_kbar_1m_preflight)" || error "KBar preflight execution failed: ${preflight_output:-no_output}"
    KBAR_SESSION_DATE="$(printf '%s' "${preflight_output}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print((d.get("session_date") if isinstance(d, dict) else None) or "")' 2>/dev/null || true)"
    export KBAR_SESSION_DATE
  else
    preflight_output="$(check_taiwan_refresh_preflight "${force}")" || error "preflight execution failed: ${preflight_output}"
  fi
  BOUNDED_REFRESH_PREFLIGHT_REASON=""
  BOUNDED_REFRESH_PREFLIGHT_SESSION_DATE=""
  BOUNDED_REFRESH_PREFLIGHT_SOURCE_ID=""
  preflight_status="$(printf '%s' "${preflight_output}" | python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("status") or "")')"

  case "${preflight_status}" in
    skipped|noop)
      local skip_reason
      skip_reason="$(printf '%s' "${preflight_output}" | python3 -c 'import json,sys; print(json.loads(sys.stdin.read()).get("reason") or "")')"
      write_bounded_refresh_outcome "${preflight_status}" "${skip_reason}" "${preflight_output}"
      info "bounded source refresh preflight: ${preflight_output}"
      trap - EXIT INT TERM
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      return 0
      ;;
    error)
      local err_reason
      err_reason="$(printf '%s' "${preflight_output}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(d.get("detail") or d.get("reason") or "preflight_error")')"
      if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ || "${NON_BLOCKING_REFRESH:-false}" == "true" ]]; then
        write_bounded_refresh_outcome "failed" "${err_reason}" "${preflight_output}"
      else
        if [[ -n "${output_path}" ]]; then printf '%s\n' "${preflight_output}" > "${output_path}"; stamp_refresh_call_id "${output_path}"; fi
      fi
      info "bounded source refresh preflight error: ${preflight_output}" >&2
      trap - EXIT INT TERM
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      if [[ "${NON_BLOCKING_REFRESH:-false}" == "true" && "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ ]]; then
        info "non-blocking TAIFEX refresh preflight error (${err_reason}); continuing without failing release"
        return 0
      fi
      return 1
      ;;
    proceed)
      local preflight_meta=""
      preflight_meta="$(printf '%s' "${preflight_output}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(str(d.get("reason") or "").strip()); print(str(d.get("session_date") or "").strip()); print(str(d.get("source_id") or "").strip())' 2>/dev/null || true)"
      { IFS= read -r BOUNDED_REFRESH_PREFLIGHT_REASON; IFS= read -r BOUNDED_REFRESH_PREFLIGHT_SESSION_DATE; IFS= read -r BOUNDED_REFRESH_PREFLIGHT_SOURCE_ID; } <<< "${preflight_meta}" || true
      info "bounded source refresh preflight passed; proceeding with refresh"
      ;;
    *)
      error "unexpected preflight status: ${preflight_output}"
      ;;
  esac

  local preflight_pending_symbols_csv="" preflight_session_date=""
  if [[ ( -z "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" || "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" == "tw-twse-tpex-official-market" ) && ( -z "${SOURCE_INGEST_BOUNDED_DATASET:-}" || "${SOURCE_INGEST_BOUNDED_DATASET:-}" == "tw_price_daily" ) ]]; then
    preflight_pending_symbols_csv="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(",".join(str(s).strip() for s in (d.get("pending_session_symbols") or []) if str(s).strip()))' "${preflight_output}" 2>/dev/null || true)"
    preflight_session_date="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(str(d.get("session_date") or "").strip())' "${preflight_output}" 2>/dev/null || true)"
  fi

  local refresh_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  steady_env="" running_image_id="" steady_ids=() bounded_containers=()
  # In a run, steady_env is the recorded pre-environment inside the state directory (never deleted here).
  [[ "${BOUNDED_RUN_MODE}" == "true" ]] || steady_env="$(mktemp)"
  if [[ -z "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" && "${broker_whole_market}" != "true" ]]; then
    info "bounded source refresh skipped: no_active_taiwan_symbols"
    write_bounded_refresh_outcome "skipped" "no_active_taiwan_symbols" '{"status": "skipped", "reason": "no_active_taiwan_symbols"}'
    trap - EXIT INT TERM
    rm -f "${steady_env}" "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
    return 0
  fi

  local bounded_services=(source-ingest-scheduler source-ingest-agora-projector) bounded_service
  SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX="pantheon-bounded-refresh"
  for bounded_service in "${bounded_services[@]}"; do
    bounded_containers+=("${SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX}-${bounded_service}")
  done

  local cid compose_image_id steady_id steady_scheduler_env deploy_key deploy_value steady_lease_seconds=0 br_dir="" br_entered=false br_loaded=false
  running_image_id=""
  if [[ "${BOUNDED_RUN_MODE}" == "true" ]]; then
    br_dir="$(bounded_runtime_state_dir)"
    if [[ -s "${br_dir}/state.env" ]]; then br_loaded=true; fi
  fi
  if [[ "${br_loaded}" == "true" ]]; then
    # The run's bounded runtime already exists: reuse what its first call recorded.
    local BR_IMAGE_ID="" BR_STEADY_IDS="" BR_CONTROLLER_MODE="" BR_LEASE_SECONDS=0 BR_PHASE="" BR_HOSTS="" BR_TENANT="" BR_ENV="" BR_GIT_SHA="" BR_IMAGE_DIGEST="" BR_BUILD_TIME=""
    # shellcheck disable=SC1091
    source "${br_dir}/state.env"
    [[ "${BR_HOSTS}" == "${PANTHEON_BOUNDED_RUNTIME_HOSTS:-}" ]] || error "bounded runtime hosts of this call differ from the run's runtime (bounded_runtime_hosts_changed_within_run)"
    steady_env="${br_dir}/pre_env.json"
    running_image_id="${BR_IMAGE_ID}"
    # shellcheck disable=SC2206
    steady_ids=(${BR_STEADY_IDS})
    steady_controller_mode="${BR_CONTROLLER_MODE}"
    steady_lease_seconds="${BR_LEASE_SECONDS}"
    export PANTHEON_TENANT_ID="${BR_TENANT}" PANTHEON_ENV="${BR_ENV}" GIT_SHA="${BR_GIT_SHA}"
    [[ -z "${BR_IMAGE_DIGEST}" ]] || export IMAGE_DIGEST="${BR_IMAGE_DIGEST}"
    [[ -z "${BR_BUILD_TIME}" ]] || export BUILD_TIME="${BR_BUILD_TIME}"
    [[ "${BR_PHASE}" != "entered" ]] || br_entered=true
    export SOURCE_INGEST_RESTORE_CONTROLLER_MODE="${steady_controller_mode}"
  else
    # A dead earlier run may have left its bounded runtime: restore it from its record first.
    if [[ "${BOUNDED_RUN_MODE}" == "true" && -n "$(bounded_runtime_list_state_dirs)" ]]; then
      bounded_runtime_restore_all_states || error "could not restore the bounded runtime a previous run left (bounded_runtime_stale_restore_failed: ${BOUNDED_RUNTIME_FAILED_PARTS:-unknown})"
    fi
  [[ -n "${steady_env}" ]] || steady_env="$(mktemp)"
  cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null || true)"
  [[ -n "$cid" ]] || error "running source-ingest container not found"
  running_image_id="$(docker inspect --format '{{.Image}}' "$cid" 2>/dev/null || true)"
  compose_image_id="$(docker compose -p pantheon -f docker-compose.yml images -q source-ingest 2>/dev/null || true)"
  [[ "$compose_image_id" =~ ^[0-9a-f]{64}$ ]] && compose_image_id="sha256:${compose_image_id}"
  [[ "$running_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || error "invalid running container image ID: ${running_image_id:-missing}"
  [[ "$compose_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || error "invalid compose image ID: ${compose_image_id:-missing}"
  [[ "$running_image_id" == "$compose_image_id" ]] || error "running image ID ${running_image_id} != compose image ID ${compose_image_id}"
  docker inspect --format '{{json .Config.Env}}' "$cid" > "${steady_env}"

  # Deploy-time values (tenant, GIT_SHA, ...) only exist on the steady scheduler container.
  steady_ids=()
  for bounded_service in "${bounded_services[@]}"; do
    steady_id="$(docker compose -p pantheon -f docker-compose.yml ps --status running -q "${bounded_service}" 2>/dev/null || true)"
    [[ -n "${steady_id}" ]] && steady_ids+=("${steady_id}")
  done
  steady_scheduler_env="$(docker inspect --format '{{json .Config.Env}}' "${steady_ids[0]:-}" 2>/dev/null || true)"
  for deploy_key in PANTHEON_TENANT_ID PANTHEON_ENV GIT_SHA IMAGE_DIGEST BUILD_TIME; do
    deploy_value="$(python3 -c 'import json,sys
for item in json.loads(sys.argv[1] or "[]"):
    key, _, value = item.partition("=")
    if key == sys.argv[2]:
        print(value)' "${steady_scheduler_env}" "${deploy_key}")"
    if [[ -z "${deploy_value}" ]]; then
      [[ "${deploy_key}" == "IMAGE_DIGEST" || "${deploy_key}" == "BUILD_TIME" ]] && continue
      error "steady source-ingest-scheduler is missing deploy-time value ${deploy_key}; refusing bounded refresh (steady_scheduler_deploy_values_missing)"
    fi
    export "${deploy_key}=${deploy_value}"
  done

  # A stopped steady controller keeps its loop-control lease until it expires,
  # and the store has no release, so a bounded controller started earlier is
  # rejected as a foreign writer (refresh run 37754747898).
  if (( ${#steady_ids[@]} )); then
    steady_lease_seconds="$(python3 -c 'import json,sys
env = dict(item.partition("=")[::2] for item in json.loads(sys.argv[1] or "[]"))
lease = (env.get("SOURCE_INGEST_CONTROLLER_LEASE_SECONDS") or "").strip()
print(int(lease) if lease else 2 * int(env.get("SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS") or "60"))' "${steady_scheduler_env}")"
  fi

  # Record the steady controller mode so every restore path (success, failure,
  # interruption) returns to it instead of silently forcing reconcile_only.
  # Deliberately not local: the EXIT trap can run after this function returns.
  steady_controller_mode="$(python3 -c 'import json,sys
env = dict(item.partition("=")[::2] for item in json.loads(sys.argv[1] or "[]"))
print((env.get("SOURCE_INGEST_CONTROLLER_MODE") or "").strip())' "${steady_scheduler_env}")"
  if [[ "${steady_controller_mode}" != "collector_steady_pull" || -z "${PANTHEON_COLLECTOR_HOST:-}" ]]; then
    steady_controller_mode="reconcile_only"
  fi
  export SOURCE_INGEST_RESTORE_CONTROLLER_MODE="${steady_controller_mode}"
    if [[ "${BOUNDED_RUN_MODE}" == "true" ]]; then
      # Record the steady posture BEFORE the first mutation so any interruption can be restored from it.
      ( umask 077; mkdir -p "${br_dir}" ) || error "could not create the bounded runtime state directory"
      ( umask 077; cp "${steady_env}" "${br_dir}/pre_env.json" ) || error "could not record the steady source-ingest environment"
      rm -f "${steady_env}"
      steady_env="${br_dir}/pre_env.json"
      ( umask 077; : > "${br_dir}/state.env" )
      bounded_runtime_state_set "${br_dir}" BR_PHASE captured
      bounded_runtime_state_set "${br_dir}" BR_IMAGE_ID "${running_image_id}"
      bounded_runtime_state_set "${br_dir}" BR_STEADY_IDS "${steady_ids[*]:-}"
      bounded_runtime_state_set "${br_dir}" BR_CONTROLLER_MODE "${steady_controller_mode}"
      bounded_runtime_state_set "${br_dir}" BR_LEASE_SECONDS "${steady_lease_seconds}"
      bounded_runtime_state_set "${br_dir}" BR_HOSTS "${PANTHEON_BOUNDED_RUNTIME_HOSTS}"
      bounded_runtime_state_set "${br_dir}" BR_FINMIND "${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}"
      bounded_runtime_state_set "${br_dir}" BR_ENTER_COUNT 0
      bounded_runtime_state_set "${br_dir}" BR_TENANT "${PANTHEON_TENANT_ID:-}"
      bounded_runtime_state_set "${br_dir}" BR_ENV "${PANTHEON_ENV:-}"
      bounded_runtime_state_set "${br_dir}" BR_GIT_SHA "${GIT_SHA:-}"
      bounded_runtime_state_set "${br_dir}" BR_IMAGE_DIGEST "${IMAGE_DIGEST:-}"
      bounded_runtime_state_set "${br_dir}" BR_BUILD_TIME "${BUILD_TIME:-}"
    fi
  fi

  restore_bounded_source_refresh() {
    local rc="${1:-$?}" invoked_from_trap="false" restore_rc=0
    (( $# == 0 )) && invoked_from_trap="true"
    trap - EXIT INT TERM HUP PIPE
    # A restore must finish even if the SSH session dies while it runs.
    trap '' HUP PIPE
    if (( rc != 0 )) && [[ -n "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}" && ! -s "${BOUNDED_REFRESH_CAPTURED_LOG_FILE}" ]]; then
      local sched_cid="" sched_log=""
      sched_cid="$(docker ps -a -q --filter "name=^${SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX:-pantheon-bounded-refresh}-source-ingest-scheduler\$" 2>/dev/null || true)"
      if [[ -n "${sched_cid}" ]]; then
        sched_log="$({ docker logs --tail 200 "${sched_cid}" 2>&1 || true; } | redact_bounded_refresh_log || true)"
        [[ -z "${sched_log}" ]] || printf '%s\n' "${sched_log}" >> "${BOUNDED_REFRESH_CAPTURED_LOG_FILE}" || true
      fi
    fi
    if [[ "${BOUNDED_RUN_MODE:-false}" == "true" ]]; then
      # One bounded runtime per run: the profile ends here and the bounded posture stays applied. Only its own
      # one-shot containers go; the single steady restore is the run's steady check.
      (( ${#bounded_containers[@]} )) && docker rm -f "${bounded_containers[@]}" >/dev/null 2>&1 || true
      remove_source_ingest_compose_leftovers
      local run_cid=""
      run_cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null | head -n1 || true)"
      bounded_runtime_record_memory "$(bounded_runtime_state_dir)" "${run_cid}"
      verify_source_ingest_container_counts || { restore_rc=1; LAST_REMOTE_DEPLOY_ERROR="source_ingest_container_count"; }
      (( restore_rc == 0 )) || rc="${restore_rc}"
      if (( rc != 0 )); then
        write_bounded_refresh_outcome "failed" "${LAST_REMOTE_DEPLOY_ERROR:-bounded_refresh_failed}" || true
        rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
        if (( restore_rc == 0 )) && [[ "${NON_BLOCKING_REFRESH:-false}" == "true" && "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ ]]; then
          info "non-blocking TAIFEX refresh failed (rc=${rc}); continuing without failing release"
          [[ "${invoked_from_trap}" == "true" ]] && exit 0
          return 0
        fi
      fi
      return "${rc}"
    fi
    info "restoring steady collector-host egress posture and source controller to ${steady_controller_mode:-reconcile_only}"
    # An interrupted Compose recreate leaves a Created rename leftover that
    # would make the recreate below (and later captures) see two containers.
    remove_source_ingest_compose_leftovers
    unset SOURCE_INGEST_CONTROLLER_TIMEOUT_SECONDS SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS SOURCE_INGEST_BOUNDED_DATASET || true
    if [[ -n "${steady_env:-}" && -s "${steady_env}" ]]; then
      manage_source_ingest_refresh_runtime "${steady_env}" "restore" "${running_image_id:-}" || restore_rc=$?
    else
      info "captured source-ingest environment is missing; refusing unverified restore" >&2
      restore_rc=1
    fi
    # Only the named one-shot containers are removed; steady scheduler/projector are never touched.
    (( ${#bounded_containers[@]} )) && docker rm -f "${bounded_containers[@]}" >/dev/null 2>&1 || true
    if (( ${#steady_ids[@]} )); then
      docker start "${steady_ids[@]}" >/dev/null 2>&1 || restore_rc=$?
    fi
    remove_source_ingest_compose_leftovers
    verify_source_ingest_container_counts || { restore_rc=1; LAST_REMOTE_DEPLOY_ERROR="source_ingest_container_count"; }
    (( restore_rc == 0 )) || rc="${restore_rc}"
    if (( rc != 0 )); then
      local fail_reason="${LAST_REMOTE_DEPLOY_ERROR:-bounded_refresh_failed}"
      # Every connector records its failure outcome and captured log in the
      # requested output file (a no-op without --output), so a failed Taiwan
      # refresh keeps its own logs instead of an empty block.
      write_bounded_refresh_outcome "failed" "${fail_reason}" || true
    fi
    rm -f "${steady_env:-}"
    if (( rc != 0 )); then
      rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
      if (( restore_rc == 0 )) && [[ "${NON_BLOCKING_REFRESH:-false}" == "true" && "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$ ]]; then
        info "non-blocking TAIFEX refresh failed (rc=${rc}); continuing without failing release"
        [[ "${invoked_from_trap}" == "true" ]] && exit 0
        return 0
      fi
    fi
    return "${rc}"
  }
  # A terminating signal must run the same restore, then really exit non-zero
  # (128+signal) so the script never resumes into the projector launch or a
  # later success outcome. restore clears the EXIT trap, so exit is not re-run.
  handle_bounded_refresh_signal() {
    local signal_rc="$1"
    if (( signal_rc == 129 || signal_rc == 141 )); then
      # The SSH peer is gone: a further write to it would raise SIGPIPE inside
      # the restore itself. Ignore both and keep the restore log on the host.
      trap '' HUP PIPE
      exec >>"${PANTHEON_BOUNDED_REFRESH_RESTORE_LOG:-/tmp/pantheon-bounded-refresh-restore.log}" 2>&1 || exec >/dev/null 2>&1
    fi
    restore_bounded_source_refresh "${signal_rc}" || true
    exit "${signal_rc}"
  }
  trap restore_bounded_source_refresh EXIT
  trap 'handle_bounded_refresh_signal 130' INT
  trap 'handle_bounded_refresh_signal 143' TERM
  # A dropped or timed-out SSH session reaches the remote shell as HUP or as a
  # broken pipe on its next write; both must run the same restore.
  trap 'handle_bounded_refresh_signal 129' HUP
  trap 'handle_bounded_refresh_signal 141' PIPE

  local steady_stopped_at lease_wait
  if [[ "${br_entered}" != "true" ]]; then
    # Stop (not remove) the steady controller/projector so only one controller owns the window.
    (( ${#steady_ids[@]} )) && docker stop "${steady_ids[@]}" >/dev/null
    steady_stopped_at="$(date +%s)"
    if [[ "${BOUNDED_RUN_MODE}" == "true" ]]; then
      # The one entry into the bounded runtime of this run (the serving container is not recreated): egress is exactly the union of the
      # hosts of the run's profiles and the FinMind token is carried only when the run has a FinMind profile.
      PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${PANTHEON_BOUNDED_RUNTIME_HOSTS}" \
      PANTHEON_BOUNDED_RUNTIME_FINMIND_TOKEN="${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}" \
      SOURCE_INGEST_MAX_RECORDS="${PANTHEON_BOUNDED_RUNTIME_MAX_RECORDS:-${SOURCE_INGEST_MAX_RECORDS:-100}}" \
        manage_source_ingest_refresh_runtime "${steady_env}" "bounded" "${running_image_id}" "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}"
    else
      manage_source_ingest_refresh_runtime "${steady_env}" "bounded" "${running_image_id}" "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}"
    fi
    cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null || true)"
    [[ -n "${cid}" ]] || error "running source-ingest container not found after entering the bounded runtime"
    lease_wait=$(( steady_lease_seconds + 1 - ($(date +%s) - steady_stopped_at) ))
    if (( steady_lease_seconds > 0 && lease_wait > 0 )); then
      info "waiting ${lease_wait}s for the stopped steady source controller lease to expire"
      sleep "${lease_wait}"
    fi
    if [[ "${BOUNDED_RUN_MODE}" == "true" ]]; then
      local enter_count
      enter_count="$(sed -n 's/^BR_ENTER_COUNT=//p' "${br_dir}/state.env" | tail -n1 | tr -dc '0-9')"
      bounded_runtime_state_set "${br_dir}" BR_ENTER_COUNT "$(( ${enter_count:-0} + 1 ))"
      bounded_runtime_state_set "${br_dir}" BR_PHASE entered
      info "bounded runtime of run ${PANTHEON_REFRESH_RUN_ID} entered once: hosts=${PANTHEON_BOUNDED_RUNTIME_HOSTS} finmind_token=${PANTHEON_BOUNDED_RUNTIME_FINMIND:-false}"
    fi
  else
    # Already inside the run's bounded runtime: no stop, no second entry, no lease wait. Wait for its health.
    wait_for_bounded_source_ingest_readiness \
      || error "source-ingest of the bounded runtime did not report ready (bounded_runtime_not_ready)"
    cid="$(docker compose -p pantheon -f docker-compose.yml ps -q source-ingest 2>/dev/null || true)"
    [[ -n "${cid}" ]] || error "running source-ingest container not found inside the bounded runtime"
    info "reusing the bounded runtime of run ${PANTHEON_REFRESH_RUN_ID}; source-ingest is not recreated"
  fi

  if [[ "${broker_whole_market}" == "true" ]]; then
    # Network I/O starts only after the bounded runtime has entered, with the steady controllers stopped.
    run_finmind_broker_whole_market || true
    [[ -n "${BROKER_WHOLE_MARKET_JSON:-}" ]] || BROKER_WHOLE_MARKET_JSON='{"status":"failed","reason":"whole_market_run_no_receipt"}'
    export BROKER_WHOLE_MARKET_JSON
    local wm_status wm_outcome_status="collecting" wm_reason
    wm_status="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("status") or "failed")' "${BROKER_WHOLE_MARKET_JSON}")"
    [[ "${wm_status}" == "complete" || "${wm_status}" == "already_complete" ]] && wm_outcome_status="completed"
    [[ "${wm_status}" != "failed" ]] || wm_outcome_status="failed"
    wm_reason="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(d.get("reason") or ("whole_market_" + str(d.get("status"))))' "${BROKER_WHOLE_MARKET_JSON}")"
    write_bounded_refresh_outcome "${wm_outcome_status}" "${wm_reason}" '{"path":"whole_market_per_symbol"}'
    restore_bounded_source_refresh 0
    trap - EXIT INT TERM HUP PIPE
    rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
    return 0
  fi

  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" == "tw-finmind-kbar-1m" ]]; then
    # INTRADAY-EXISTING-OWNER-WRITER-20261204 owner path only.
    local kbar_status="" kbar_reason=""
    run_finmind_kbar_1m_session "${cid}" || true
    [[ -n "${KBAR_1M_JSON:-}" ]] || KBAR_1M_JSON='{"status":"failed","reason":"kbar_1m_run_no_receipt"}'
    if ! { IFS= read -r kbar_status && IFS= read -r kbar_reason; } < <(printf '%s' "${KBAR_1M_JSON}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read(), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c))); assert isinstance(d, dict); json.dumps(d, ensure_ascii=False, allow_nan=False).encode("utf-8"); s=d.get("status"); r=d.get("reason"); assert isinstance(s,str) and s in ("completed","skipped","failed") and isinstance(r,str) and r.strip(); print(s); print(r.replace("\r"," ").replace("\n"," ").strip())' 2>/dev/null); then
      kbar_status="failed"
      kbar_reason="kbar_1m_run_invalid_receipt"
      KBAR_1M_JSON='{"status":"failed","reason":"kbar_1m_run_invalid_receipt"}'
    fi
    write_bounded_refresh_outcome "${kbar_status}" "${kbar_reason}" "${KBAR_1M_JSON}"
    restore_bounded_source_refresh 0
    trap - EXIT INT TERM HUP PIPE
    rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
    if [[ "${kbar_status}" == "failed" && "${NON_BLOCKING_REFRESH:-false}" != "true" ]]; then
      return 1
    fi
    return 0
  fi

  local BOUNDED_REFRESH_SELECTED_FRONTIER_IDS="" BOUNDED_REFRESH_SELECTED_RUN_DATE=""
  recover_bounded_source_refresh_dlq "${force}" "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" "${SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS}"
  prepare_bounded_source_refresh_dataset "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" "${SOURCE_INGEST_BOUNDED_DATASET:-}" "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" "${cid}" "${preflight_pending_symbols_csv:-}" "${preflight_session_date:-}"

  docker rm -f "${bounded_containers[@]}" >/dev/null 2>&1 || true

  COMPOSE_PROFILES="source-ingest-scheduler,workers" GIT_SHA="${GIT_SHA}" \
  BUILD_TIME="${BUILD_TIME:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" \
    docker compose -p pantheon -f docker-compose.yml build source-ingest-agora-projector \
    || error "failed to build source-ingest-agora-projector image"
  local projector_img_id projector_img_sha
  projector_img_id="$(docker inspect --format '{{.Id}}' pantheon-source-ingest-agora-projector:latest 2>/dev/null || true)"
  projector_img_sha="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${projector_img_id}" 2>/dev/null || true)"
  [[ -n "${projector_img_id}" && "${projector_img_sha}" == "${GIT_SHA}" ]] || error "source-ingest-agora-projector image revision ${projector_img_sha:-missing} != expected ${GIT_SHA} (stale_projector_image)"

  local extra_bounded_env_args=()
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" =~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report)$ ]]; then
    extra_bounded_env_args+=(-e SOURCE_INGEST_DESIRED_STATE_PATH=/data/source-ingest/bounded-refresh/desired_state.json)
  fi

  # Each 25-symbol batch is a frontier item and backlog is rejected: size concurrency
  # and ticks so every batch drains (hard cap 24 ticks).
  local bounded_max_ticks=1 bounded_concurrency=1
  if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" == "tw-finmind-broker-daily-report" ]]; then
    local finmind_symbol_count finmind_batch_count
    finmind_symbol_count="$(printf '%s' "${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" | tr ',' '\n' | sed '/^[[:space:]]*$/d' | sort -u | wc -l | tr -d ' ')"
    finmind_batch_count=$(( (finmind_symbol_count + 24) / 25 ))
    (( finmind_batch_count >= 1 )) || finmind_batch_count=1
    # Stay within the source-ingest API cap or the API rejects the run with HTTP 400;
    # read the real cap from the running container (Compose default 2).
    local api_cap
    api_cap="$(docker exec "${cid}" printenv SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY 2>/dev/null | tr -d '[:space:]' || true)"
    [[ "${api_cap}" =~ ^[0-9]+$ ]] && (( api_cap >= 1 )) || api_cap=2
    bounded_concurrency=$(( finmind_batch_count < api_cap ? finmind_batch_count : api_cap ))
    bounded_max_ticks=$(( (finmind_batch_count + bounded_concurrency - 1) / bounded_concurrency ))
    (( bounded_max_ticks <= 24 )) || error "FinMind bounded refresh needs ${bounded_max_ticks} ticks for ${finmind_symbol_count} symbols; exceeds the 24 tick bound"
    info "FinMind bounded refresh draining ${finmind_batch_count} batch(es) with concurrency=${bounded_concurrency} ticks=${bounded_max_ticks}"
  fi

  # A ten second interval keeps the one-shot lease (twice the interval) short,
  # so the restored steady scheduler is fenced for at most one tick.
  for bounded_service in "${bounded_services[@]}"; do
    COMPOSE_PROFILES="source-ingest-scheduler,workers" \
    SOURCE_INGEST_CONTROLLER_MODE=reconcile_and_pull \
    SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL=reconciled_live_proof \
    SOURCE_INGEST_CONTROLLER_MAX_TICKS="${bounded_max_ticks}" \
    SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=10 \
    SOURCE_INGEST_CONTROLLER_RESTART_POLICY=no \
    SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" \
    SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS="${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" \
    SOURCE_INGEST_BOUNDED_DATASET="${SOURCE_INGEST_BOUNDED_DATASET:-}" \
    SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY="${bounded_concurrency}" \
    SOURCE_INGEST_MAX_RECORDS="${SOURCE_INGEST_MAX_RECORDS:-100}" \
    SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" \
      docker compose -p pantheon -f docker-compose.yml run -d --no-deps \
        -e SOURCE_INGEST_CONTROLLER_ALIVE_PATH=/data/source-ingest/bounded-refresh/controller_alive \
        -e SOURCE_INGEST_BOUNDED_DATASET="${SOURCE_INGEST_BOUNDED_DATASET:-}" \
        -e SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at}" \
        -e SOURCE_INGEST_BOUNDED_FRONTIER_IDS="${BOUNDED_REFRESH_SELECTED_FRONTIER_IDS:-}" \
        -e SOURCE_INGEST_BOUNDED_RUN_DATE="${BOUNDED_REFRESH_SELECTED_RUN_DATE:-}" \
        "${extra_bounded_env_args[@]}" \
        --name "${SOURCE_INGEST_BOUNDED_CONTAINER_PREFIX}-${bounded_service}" "${bounded_service}"
    wait_for_bounded_source_refresh_service "${bounded_service}"
  done

  local refresh_rc=0 post_restore_rc=0
  verify_bounded_source_refresh_readback "${refresh_started_at}" || refresh_rc=$?
  restore_bounded_source_refresh "${refresh_rc}" || post_restore_rc=$?
  (( post_restore_rc == 0 )) || return "${post_restore_rc}"
  if (( refresh_rc != 0 )); then
    return 0
  fi
  if [[ -n "${BOUNDED_REFRESH_READBACK_OUTCOME_JSON:-}" ]]; then
    local outcome_status="not_yet_published" outcome_reason="not_yet_published"
    outcome_status="$(printf '%s' "${BOUNDED_REFRESH_READBACK_OUTCOME_JSON}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); s=str(d.get("status") or "").strip(); print(s if s in ("not_yet_published","completed") else "not_yet_published")' 2>/dev/null || echo not_yet_published)"
    outcome_reason="$(printf '%s' "${BOUNDED_REFRESH_READBACK_OUTCOME_JSON}" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print(str(d.get("reason") or d.get("status") or "not_yet_published").strip())' 2>/dev/null || echo not_yet_published)"
    write_bounded_refresh_outcome "${outcome_status}" "${outcome_reason}" "${BOUNDED_REFRESH_READBACK_OUTCOME_JSON}"
    rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
    return 0
  fi
  write_bounded_refresh_outcome "completed" "refreshed" "{\"status\": \"completed\", \"refreshed_at\": \"${refresh_started_at}\"}"
  rm -f "${BOUNDED_REFRESH_CAPTURED_LOG_FILE:-}"
}

assert_bff_source_sha() {
  local url="$1"
  local payload
  local actual

  payload="$(curl -fsS "$url")"
  actual="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("source_commit_sha") or "")' <<<"$payload")"
  if [[ "$actual" != "${PANTHEON_DEPLOY_SHA}" ]]; then
    error "BFF source SHA mismatch: expected ${PANTHEON_DEPLOY_SHA}, got ${actual:-missing}"
  fi
  info "BFF source SHA verified: ${actual}"
}

assert_ppl_alloc_009_dev_proof_gate() {
  local expected="PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED=${PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}"
  docker inspect pantheon-operator-bff-1 \
    --format '{{range .Config.Env}}{{println .}}{{end}}' \
    | grep -F -x "${expected}" >/dev/null \
    || error "operator-bff PPL-ALLOC-009 dev proof posture does not match ${expected}"
  info "operator-bff PPL-ALLOC-009 dev proof posture verified: ${PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}"
}

assert_dedicated_dev_login_identity() {
  local base_url="$1"
  local expected_identity="$2"
  local expected_role="$3"
  local client_id="$4"
  local client_secret="$5"
  local login_body
  local login_payload

  login_body="$(python3 -c 'import json,sys; print(json.dumps({"grant_type":"client_credentials","client_id":sys.argv[1],"client_secret":sys.argv[2]}))' \
    "$client_id" "$client_secret")"
  login_payload="$(curl -fsS -X POST "${base_url}/bff/auth/dev-login" \
    -H 'Content-Type: application/json' -d "$login_body")" \
    || return 1
  python3 -c '
import base64
import json
import sys

expected_identity, expected_role, raw = sys.argv[1:]
payload = json.loads(raw)
assert (payload.get("meta") or {}).get("identity") == expected_identity, payload.get("meta")
token = payload["access_token"]
encoded = token.split(".")[1]
claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
roles = set(claims.get("roles") or [])
allowed_roles = {expected_role}
if expected_identity == "approver":
    # Current dev approvers also use the existing Governance reader role.
    # The exact prior artifact may predate that capability and remain restorable.
    allowed_roles.add("governance_reviewer")
assert expected_role in roles and roles <= allowed_roles, claims.get("roles")
assert "mfa_verified" not in claims, "password-only dev login must not claim MFA verification"
subject = str(claims.get("sub") or "")
assert subject, "issued token is missing sub"
print(subject)
' "$expected_identity" "$expected_role" "$login_payload"
}

assert_bff_auth_gate() {
  local base_url="$1"

  if [[ "${PANTHEON_DEV_BFF_AUTH_MODE}" != "strict" || "${PANTHEON_DEV_BFF_AUTH_STUB}" == "true" ]]; then
    info "strict auth gate skipped (auth_mode=${PANTHEON_DEV_BFF_AUTH_MODE}, auth_stub=${PANTHEON_DEV_BFF_AUTH_STUB})"
    return 0
  fi

  info "asserting hosted BFF auth posture is strict (auth_stub=false, auth_mode=strict)"
  local version_payload
  version_payload="$(curl -fsS "${base_url}/bff/version")"
  python3 -c '
import json, sys

payload = json.loads(sys.argv[1])
posture = payload.get("config_posture")
if not isinstance(posture, dict):
    # Compatibility with deployment targets that predate the canonical
    # config_posture envelope. New BFF versions publish posture only there.
    posture = payload
auth_stub = posture.get("auth_stub")
auth_mode = posture.get("auth_mode")
assert auth_stub is False, f"auth_stub={auth_stub!r}, expected False"
assert auth_mode == "strict", f"auth_mode={auth_mode!r}, expected strict"
' "$version_payload" || error "hosted BFF auth posture is not strict: ${version_payload}"

  if [[ -z "${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID}" || -z "${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET}" ]]; then
    error "strict auth cutover requires dedicated operator A dev-login credentials on the deploy runner; none were provided"
  fi

  info "asserting authenticated dev-login round trip succeeds"
  local login_payload
  local login_body
  login_body="$(python3 -c 'import json,sys; print(json.dumps({"grant_type":"client_credentials","client_id":sys.argv[1],"client_secret":sys.argv[2]}))' \
    "${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID}" "${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET}")"
  login_payload="$(curl -fsS -X POST "${base_url}/bff/auth/dev-login" \
    -H 'Content-Type: application/json' \
    -d "${login_body}")" \
    || error "authenticated dev-login round trip failed against ${base_url}/bff/auth/dev-login"
  local access_token
  access_token="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])' <<<"$login_payload")"
  curl -fsS "${base_url}/bff/me" -H "Authorization: Bearer ${access_token}" >/dev/null \
    || error "authenticated /bff/me check failed with a freshly issued dev-login token"
  local readiness_timeout="${PANTHEON_DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS:-${DEV_BFF_AUTH_READINESS_TIMEOUT_SECONDS:-120}}"
  local readiness_poll_interval="${PANTHEON_DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS:-${DEV_BFF_AUTH_READINESS_POLL_INTERVAL_SECONDS:-2}}"
  local readiness_started
  readiness_started="$(date +%s)"
  local readiness_payload=""
  local readiness_error=""
  local readiness_rc=0

  info "asserting authenticated dev-login and strict browser readiness round trip succeed (bounded timeout=${readiness_timeout}s)"
  while true; do
    readiness_error=""
    if readiness_payload="$(curl -fsS "${base_url}/bff/auth/readiness" \
      -H "Authorization: Bearer ${access_token}" 2>&1)"; then
      if readiness_error="$(python3 -c '
import json
import sys

expected_sha = sys.argv[1]
try:
    payload = json.loads(sys.argv[2])
except Exception as exc:
    print(f"invalid JSON readiness payload: {exc}")
    sys.exit(1)

data = payload.get("data") or {}
auth = data.get("auth") or {}
source_sha = data.get("sourceCommitSha")
auth_ready = data.get("authReady")
provider_ready = data.get("providerReady")
overall_ready = data.get("ready")
provider_info = data.get("provider")
auth_mode = auth.get("mode")
auth_stub = auth.get("stub")
session_kind = auth.get("sessionKind")
operator_role_ready = auth.get("operatorRoleReady")
interaction_ready = auth.get("interactionCapabilityReady")
verifier_ready = auth.get("verifierReady")
try:
    assert data.get("sourceCommitSha") == expected_sha, f"sourceCommitSha={source_sha!r}, expected {expected_sha!r}"
    assert data.get("authReady") is True, f"authReady={auth_ready!r}"
    assert data.get("ready") is True, f"ready={overall_ready!r}"
    assert auth.get("mode") == "strict", f"auth.mode={auth_mode!r}"
    assert auth.get("stub") is False, f"auth.stub={auth_stub!r}"
    assert auth.get("sessionKind") in {"bearer", "cookie"}, f"auth.sessionKind={session_kind!r}"
    assert auth.get("operatorRoleReady") is True, f"auth.operatorRoleReady={operator_role_ready!r}"
    assert auth.get("interactionCapabilityReady") is True, f"auth.interactionCapabilityReady={interaction_ready!r}"
    assert auth.get("verifierReady") is True, f"auth.verifierReady={verifier_ready!r}"
except AssertionError as err:
    # Deployed configuration cannot change while polling: a posture violation fails
    # immediately (exit 2 = terminal) instead of timing out.
    terminal_markers = ("auth.mode=", "auth.stub=", "auth.sessionKind=")
    detail = str(err)
    if any(marker in detail for marker in terminal_markers):
        print(f"terminal contract violation (retrying cannot change deployed config): {detail}")
        sys.exit(2)
    print(f"contract assertion failed: {detail}")
    sys.exit(1)

# Assistant provider health is observability only, never a release gate.
if provider_ready is not True:
    print(f"advisory: assistant provider not ready (providerReady={provider_ready!r}, provider={provider_info!r})")
' "${PANTHEON_DEPLOY_SHA}" "${readiness_payload}" 2>&1)"; then
        if [[ -n "${readiness_error}" ]]; then
          info "${readiness_error}"
        fi
        break
      else
        readiness_rc=$?
        if (( readiness_rc == 2 )); then
          # Terminal: deployed configuration will not change by polling.
          error "strict browser readiness contract cannot be satisfied by retrying: ${readiness_error}"
        fi
      fi
    else
      readiness_error="strict browser readiness probe failed against ${base_url}/bff/auth/readiness: ${readiness_payload}"
    fi

    if (( $(date +%s) - readiness_started >= readiness_timeout )); then
      error "strict browser readiness contract is not satisfied within ${readiness_timeout}s timeout: ${readiness_error}"
    fi
    sleep "${readiness_poll_interval}"
  done
  info "authenticated dev-login and strict browser readiness round trip succeeded"

  info "asserting five dedicated dev-login identities and distinct subjects"
  local identity
  local identity_upper
  local id_var
  local secret_var
  local expected_role
  local subject
  local dedicated_subjects=()
  for identity in viewer approver risk_owner operator_a operator_b; do
    identity_upper="${identity^^}"
    id_var="PANTHEON_DEV_BFF_DEV_LOGIN_${identity_upper}_CLIENT_ID"
    secret_var="PANTHEON_DEV_BFF_DEV_LOGIN_${identity_upper}_CLIENT_SECRET"
    expected_role="$identity"
    [[ "$identity" == operator_a || "$identity" == operator_b ]] && expected_role="operator"
    subject="$(assert_dedicated_dev_login_identity \
      "$base_url" "$identity" "$expected_role" "${!id_var}" "${!secret_var}")" \
      || error "dedicated ${identity} dev-login round trip or server-bound claims check failed"
    dedicated_subjects+=("$subject")
  done
  python3 -c '
import sys
subjects = sys.argv[1:]
assert len(subjects) == 5, subjects
assert len(set(subjects)) == len(subjects), subjects
' "${dedicated_subjects[@]}" \
    || error "dedicated dev-login identities did not issue five distinct subjects"
  info "dedicated dev-login identities issued five valid distinct subjects"

  info "asserting a fixed/arbitrary bearer is rejected (fail-closed negative gate)"
  local fixed_bearer_status
  fixed_bearer_status="$(curl -s -o /dev/null -w '%{http_code}' "${base_url}/bff/me" -H 'Authorization: Bearer op-fixed:operator:mfa')"
  if [[ "$fixed_bearer_status" == "200" ]]; then
    error "hosted BFF accepted a fixed/arbitrary bearer token at ${base_url}/bff/me (strict auth cutover is not effective)"
  fi
  info "fixed bearer correctly rejected with HTTP ${fixed_bearer_status}"
}

snapshot_remote_state() {
  local project="$1"
  local compose_file="$2"
  local ts
  local dir
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  dir="${HOME}/pantheon-deploy-snapshots/${ts}-${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}"
  mkdir -p "$dir"
  git rev-parse HEAD >"${dir}/git-head.txt" 2>&1 || true
  git status --short >"${dir}/git-status.txt" 2>&1 || true
  git diff >"${dir}/git-diff.patch" 2>&1 || true
  docker compose -p "$project" -f "$compose_file" ps >"${dir}/compose-ps.txt" 2>&1 || true
  info "snapshot written: ${dir}"
}

preserve_known_deploy_runtime_state() {
  local known_paths=(
    ".orchestrator/metrics"
    ".orchestrator/task-briefs"
    ".orchestrator/watchdog-state.json"
    "trade_journey_events.json"
  )
  local planning_pointer_path=".orchestrator/planning-session-pointer.json"
  local planning_session_path=""
  local present_paths=()
  local path
  local runtime_status
  local stash_label
  local exclude_file

  if [[ -e "$planning_pointer_path" || -L "$planning_pointer_path" ]]; then
    # Resolve the session before stash/detach, with the validator from the target commit;
    # only canonical repo-relative session paths (no traversal or symlink escape).
    planning_session_path="$({
      git show "${PANTHEON_DEPLOY_SHA}:scripts/deploy_planning_runtime_paths.py" \
        || error "target commit is missing the planning runtime path validator"
    } | python3 - "$PWD" "$planning_pointer_path")" \
      || error "canonical planning runtime pointer failed path validation"
    known_paths+=("$planning_pointer_path" "$planning_session_path")
  fi

  for path in "${known_paths[@]}"; do
    if [[ ! -e "$path" ]]; then
      continue
    fi
    # Privately exclude runtime-owned untracked files first: an unreadable one makes
    # `git stash --include-untracked` abort with EACCES.
    if ! git ls-files --error-unmatch -- "$path" >/dev/null 2>&1; then
      exclude_file="$(git rev-parse --git-path info/exclude)"
      mkdir -p "$(dirname "$exclude_file")"
      if ! grep -Fqx "/${path}" "$exclude_file" 2>/dev/null; then
        printf '/%s\n' "$path" >>"$exclude_file"
      fi
      continue
    fi
    # Skip gitignored paths: checkout never touches them and `git stash push` on them
    # errors out, aborting the deploy. Only tracked paths need preserving.
    if git check-ignore -q -- "$path"; then
      continue
    fi
    present_paths+=("$path")
  done

  if [[ "${#present_paths[@]}" -eq 0 ]]; then
    return
  fi

  runtime_status="$(git status --porcelain -- "${present_paths[@]}")"
  if [[ -z "$runtime_status" ]]; then
    return
  fi

  stash_label="deploy-runtime-state-${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}-${PANTHEON_DEPLOY_SHA:0:12}-$(date -u +%Y%m%dT%H%M%SZ)"
  info "preserving known deploy runtime state before checkout (${stash_label})"
  git stash push --include-untracked -m "$stash_label" -- "${present_paths[@]}" >/dev/null
}

preserve_target_tracked_untracked_paths() {
  local target_tracked_paths=()
  local entry
  local status
  local path
  local stash_label

  while IFS= read -r -d '' entry; do
    status="${entry:0:2}"
    path="${entry:3}"
    if [[ "$status" != "??" || -z "$path" ]]; then
      continue
    fi
    if git cat-file -e "${PANTHEON_DEPLOY_SHA}:${path}" 2>/dev/null; then
      target_tracked_paths+=("$path")
    fi
  done < <(git status --porcelain -z)

  if [[ "${#target_tracked_paths[@]}" -eq 0 ]]; then
    return
  fi

  stash_label="deploy-target-tracked-untracked-${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}-${PANTHEON_DEPLOY_SHA:0:12}-$(date -u +%Y%m%dT%H%M%SZ)"
  info "preserving untracked paths that target commit tracks before checkout (${stash_label})"
  git stash push --include-untracked -m "$stash_label" -- "${target_tracked_paths[@]}" >/dev/null
}

require_clean_checkout() {
  local status
  local stash_label

  preserve_known_deploy_runtime_state
  preserve_target_tracked_untracked_paths

  status="$(git status --porcelain)"
  if [[ -n "$status" && "${PANTHEON_ALLOW_DIRTY_DEPLOY}" != "true" ]]; then
    git status --short >&2
    error "managed deploy worktree is dirty; refusing deploy without --allow-dirty"
  fi

  if [[ -n "$status" ]]; then
    stash_label="deploy-dirty-${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}-${PANTHEON_DEPLOY_SHA:0:12}-$(date -u +%Y%m%dT%H%M%SZ)"
    info "dirty managed deploy worktree allowed by explicit flag; stashing local changes before checkout (${stash_label})"
    git stash push --include-untracked -m "$stash_label" >/dev/null
  fi

  if [[ -n "$(git status --porcelain)" ]]; then
    git status --short >&2
    error "managed deploy worktree is still dirty after preserve step"
  fi
}

git_fetch_origin() {
  local prune_flag=()
  if [[ "${1:-}" == "--prune" ]]; then
    prune_flag=(--prune)
    shift
  fi

  if [[ -n "${PANTHEON_GITHUB_TOKEN:-}" ]]; then
    local github_basic_auth
    github_basic_auth="$(printf 'x-access-token:%s' "${PANTHEON_GITHUB_TOKEN}" | base64 | tr -d '\n')"
    info "fetch auth: github token present"
    git -c "http.extraheader=AUTHORIZATION: basic ${github_basic_auth}" \
      fetch --recurse-submodules=no "${prune_flag[@]}" origin "$@"
  else
    info "fetch auth: no github token"
    git fetch --recurse-submodules=no "${prune_flag[@]}" origin "$@"
  fi
}

git_fetch_origin_default_refs() {
  git_fetch_origin \
    --prune \
    '+refs/heads/*:refs/remotes/origin/*' \
    '+refs/tags/*:refs/tags/*'
}

prepare_deploy_worktree() {
  local sha="${PANTHEON_DEPLOY_SHA}"
  local source_dir="${PANTHEON_REMOTE_DIR}"
  local root
  if [[ -n "${PANTHEON_DEPLOY_WORKTREE_ROOT:-}" ]]; then
    root="${PANTHEON_DEPLOY_WORKTREE_ROOT}"
  else
    root="${HOME}/pantheon-ci-deploy/managed-deploy-worktrees"
  fi
  local deploy_dir="${root}/${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}"
  local marker="${root}/.${PANTHEON_DEPLOY_ENV}-${PANTHEON_DEPLOY_COMPONENT}.marker"

  if [[ "${PANTHEON_DEPLOY_ENV}" == "dev" ]]; then
    # BEGIN_DEV_DEPLOY_PATH_ISOLATION_PY
    python3 - "$root" "$deploy_dir" <<'PY'
from pathlib import Path
import sys


def lexical_absolute_path(value: str, label: str, *, must_exist: bool) -> Path:
    raw = Path(value)
    if not raw.is_absolute():
        raise SystemExit(f"{label} must be absolute: {raw}")
    if any(part in {".", ".."} for part in raw.parts):
        raise SystemExit(f"{label} must not contain dot traversal: {raw}")
    for candidate in (raw, *raw.parents):
        if candidate.is_symlink():
            raise SystemExit(
                f"{label} contains a symlink component: {candidate}"
            )
    if must_exist and not raw.is_dir():
        raise SystemExit(f"{label} must be an existing directory: {raw}")
    return raw.resolve(strict=must_exist)


deploy_root = lexical_absolute_path(
    sys.argv[1],
    "deploy worktree root",
    must_exist=False,
)
deploy_dir = lexical_absolute_path(
    sys.argv[2],
    "deploy worktree",
    must_exist=False,
)
deploy_root.mkdir(parents=True, exist_ok=True)
created_deploy_root = lexical_absolute_path(
    str(deploy_root),
    "deploy worktree root",
    must_exist=True,
)
if created_deploy_root != deploy_root:
    raise SystemExit(
        "deploy worktree root changed identity while being created: "
        f"before={deploy_root} after={created_deploy_root}"
    )
PY
    # END_DEV_DEPLOY_PATH_ISOLATION_PY
  else
    mkdir -p "$root"
  fi

  cd "$source_dir"
  info "fetching origin"
  git_fetch_origin_default_refs
  if ! git cat-file -e "${sha}^{commit}" 2>/dev/null; then
    git_fetch_origin "$sha"
  fi

  if [[ -e "$deploy_dir" ]]; then
    [[ -f "$marker" ]] || error "refusing to reuse unmarked deploy path: ${deploy_dir}"
    [[ "$(cat "$marker")" == "$deploy_dir" ]] || error "deploy marker does not match ${deploy_dir}"
    git -C "$deploy_dir" rev-parse --is-inside-work-tree >/dev/null
    cd "$deploy_dir"
    require_clean_checkout
    info "reusing managed deploy worktree ${deploy_dir}"
    git_fetch_origin_default_refs
    git checkout --detach "$sha"
  else
    info "creating managed deploy worktree ${deploy_dir}"
    git worktree add --detach "$deploy_dir" "$sha"
    printf '%s\n' "$deploy_dir" >"$marker"
    cd "$deploy_dir"
  fi

  git submodule update --init --recursive
  export PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE="${deploy_dir}/docker-compose.yml"
  info "prepared deploy worktree ${deploy_dir} at ${sha}"
}

bootstrap_dev_lifecycle_projection() {
  # One-shot migration from the sealed candidate, before starting its runtime.
  # Migration credentials exist only in this container, never in the projector.
  docker compose -p pantheon -f docker-compose.yml up -d --wait postgres || return
  # PostgreSQL is profile-gated. Render its explicit core service even when
  # COMPOSE_PROFILES is unset; do not pipe unrelated service credentials.
  docker compose -p pantheon -f docker-compose.yml --profile core config --format json postgres | \
    run_dev_candidate_compose run --rm --no-deps -T \
    --entrypoint python loop-run-projector-scheduler \
    -m scripts.lifecycle_projector_migrate --bootstrap-only --compose-config-stdin --reconcile-runtime-role
}

wait_for_dev_postgres() {
  local db="$1" i
  COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-}" \
    docker compose -p pantheon -f docker-compose.yml up -d postgres
  for ((i = 1; i <= 30; i++)); do
    if docker compose -p pantheon -f docker-compose.yml exec -T postgres \
      pg_isready -U "${POSTGRES_USER:-postgres}" -d "${db}" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

ensure_dev_management_ai_postgres_role() {
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" ]]; then
    return
  fi
  if [[ "${MANAGEMENT_AI_STORE_BACKEND:-}" != "postgres" ]]; then
    info "Management AI postgres bootstrap skipped: backend=${MANAGEMENT_AI_STORE_BACKEND:-}"
    return
  fi

  local mgmt_user="${PANTHEON_MANAGEMENT_AI_DB_USER:-pantheon_management_ai}"
  local mgmt_pass="${PANTHEON_MANAGEMENT_AI_DB_PASSWORD:-pantheon_management_ai_dev}"
  local mgmt_db="${PANTHEON_MANAGEMENT_AI_DB_NAME:-pantheon}"
  local mgmt_schema="${MANAGEMENT_AI_STORE_SCHEMA:-management_ai}"
  local app_user="${PANTHEON_MANAGEMENT_AI_APP_DB_USER:-${PANTHEON_APP_DB_USER:-pantheon_app}}"

  info "ensuring Management AI postgres owner role/schema: user=${mgmt_user} schema=${mgmt_schema} app_user=${app_user}"
  wait_for_dev_postgres "${mgmt_db}"

  docker compose -p pantheon -f docker-compose.yml exec -T \
    -e MGMT_AI_DB_USER="${mgmt_user}" \
    -e MGMT_AI_DB_PASSWORD="${mgmt_pass}" \
    -e MGMT_AI_DB_NAME="${mgmt_db}" \
    -e MGMT_AI_SCHEMA="${mgmt_schema}" \
    -e MGMT_AI_APP_USER="${app_user}" \
    postgres sh -s <<'REMOTE_DB'
set -euo pipefail

psql -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER:-postgres}" \
  --dbname "${MGMT_AI_DB_NAME}" \
  -v mgmt_user="${MGMT_AI_DB_USER}" \
  -v mgmt_pass="${MGMT_AI_DB_PASSWORD}" \
  -v mgmt_db="${MGMT_AI_DB_NAME}" \
  -v mgmt_schema="${MGMT_AI_SCHEMA}" \
  -v app_user="${MGMT_AI_APP_USER}" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mgmt_user', :'mgmt_pass')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mgmt_user')
\gexec

ALTER ROLE :"mgmt_user" LOGIN PASSWORD :'mgmt_pass';
GRANT CONNECT ON DATABASE :"mgmt_db" TO :"mgmt_user";
GRANT CREATE ON DATABASE :"mgmt_db" TO :"mgmt_user";
CREATE SCHEMA IF NOT EXISTS :"mgmt_schema" AUTHORIZATION :"mgmt_user";
ALTER SCHEMA :"mgmt_schema" OWNER TO :"mgmt_user";
GRANT USAGE, CREATE ON SCHEMA :"mgmt_schema" TO :"mgmt_user";
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA :"mgmt_schema" TO :"mgmt_user";
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA :"mgmt_schema" TO :"mgmt_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"mgmt_user" IN SCHEMA :"mgmt_schema" GRANT ALL PRIVILEGES ON TABLES TO :"mgmt_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"mgmt_user" IN SCHEMA :"mgmt_schema" GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"mgmt_user";

SELECT set_config('pantheon.mgmt_ai_schema', :'mgmt_schema', false);
SELECT set_config('pantheon.mgmt_ai_owner', :'mgmt_user', false);
SELECT set_config('pantheon.mgmt_ai_app_user', :'app_user', false);

DO $repair$
DECLARE
  mgmt_schema text := current_setting('pantheon.mgmt_ai_schema');
  owner_user text := current_setting('pantheon.mgmt_ai_owner');
  app_user text := current_setting('pantheon.mgmt_ai_app_user');
  item record;
BEGIN
  FOR item IN
    SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = mgmt_schema
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  LOOP
    EXECUTE format('ALTER TABLE %s OWNER TO %I', item.qualified_name, owner_user);
  END LOOP;

  FOR item IN
    SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = mgmt_schema
      AND c.relkind = 'S'
  LOOP
    EXECUTE format('ALTER SEQUENCE %s OWNER TO %I', item.qualified_name, owner_user);
  END LOOP;

  IF app_user <> owner_user AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_user) THEN
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO %I', mgmt_schema, app_user);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I TO %I', mgmt_schema, app_user);
    EXECUTE format('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I TO %I', mgmt_schema, app_user);
    EXECUTE format(
      'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %I',
      owner_user,
      mgmt_schema,
      app_user
    );
    EXECUTE format(
      'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %I',
      owner_user,
      mgmt_schema,
      app_user
    );
  END IF;
END
$repair$;
SQL
REMOTE_DB
}

prune_dev_management_ai_telemetry_for_disk() {
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" || "${PANTHEON_DEPLOY_COMPONENT}" != "root" ]]; then
    return
  fi
  if [[ "${MANAGEMENT_AI_STORE_BACKEND:-}" != "postgres" ]]; then
    info "Management AI telemetry prune skipped: backend=${MANAGEMENT_AI_STORE_BACKEND:-}"
    return
  fi
  if [[ "${PANTHEON_DEV_POSTGRES_TELEMETRY_PRUNE:-false}" != "true" ]]; then
    info "dev Postgres telemetry prune disabled before root deploy"
    return
  fi

  local mgmt_db="${PANTHEON_MANAGEMENT_AI_DB_NAME:-pantheon}"
  local mgmt_schema="${MANAGEMENT_AI_STORE_SCHEMA:-}"

  if [[ -z "$mgmt_schema" || ! "$mgmt_schema" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
    error "refusing to prune telemetry_events: MANAGEMENT_AI_STORE_SCHEMA is empty or invalid SQL identifier: '$mgmt_schema'"
  fi
  if [[ "${mgmt_schema,,}" == "public" ]]; then
    error "refusing to prune telemetry_events: MANAGEMENT_AI_STORE_SCHEMA resolves to canonical public schema"
  fi

  info "pruning dev Postgres telemetry_events before root deploy: db=${mgmt_db} schema=${mgmt_schema}"
  wait_for_dev_postgres "${mgmt_db}"

  # The expensive canonical-preservation sentinel is meaningful only when
  # there is an allow-listed derived telemetry table to truncate.  On the
  # normal dev layout only public.telemetry_events exists; hashing it twice
  # would consume deployment time without releasing any disk.
  local derived_telemetry_table_count
  derived_telemetry_table_count="$(
    docker compose -p pantheon -f docker-compose.yml exec -T \
      -e MGMT_AI_DB_NAME="${mgmt_db}" \
      -e MGMT_AI_SCHEMA="${mgmt_schema}" \
      postgres sh -s <<'REMOTE_DB'
set -euo pipefail
psql -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER:-postgres}" \
  --dbname "${MGMT_AI_DB_NAME}" \
  --tuples-only --no-align \
  -v mgmt_schema="${MGMT_AI_SCHEMA}" \
  -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :'mgmt_schema' AND c.relname = 'telemetry_events' AND c.relkind IN ('r', 'p');"
REMOTE_DB
  )"
  derived_telemetry_table_count="${derived_telemetry_table_count//[[:space:]]/}"
  if [[ ! "${derived_telemetry_table_count}" =~ ^[0-9]+$ ]]; then
    error "unable to determine whether ${mgmt_schema}.telemetry_events exists before dev telemetry prune"
  fi
  if [[ "${derived_telemetry_table_count}" == "0" ]]; then
    info "dev Postgres telemetry prune skipped: no derived ${mgmt_schema}.telemetry_events exists"
    return
  fi

  docker compose -p pantheon -f docker-compose.yml exec -T \
    -e MGMT_AI_DB_NAME="${mgmt_db}" \
    -e MGMT_AI_SCHEMA="${mgmt_schema}" \
    postgres sh -s <<'REMOTE_DB'
set -euo pipefail

psql -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER:-postgres}" \
  --dbname "${MGMT_AI_DB_NAME}" \
  -v mgmt_schema="${MGMT_AI_SCHEMA}" <<'SQL'
SELECT n.nspname AS schema,
       c.relname AS table,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname = 'telemetry_events'
  AND c.relkind IN ('r', 'p')
ORDER BY pg_total_relation_size(c.oid) DESC;

SELECT set_config('pantheon.mgmt_ai_schema', :'mgmt_schema', false);

DO $prune$
DECLARE
  item record;
  target_schema text := current_setting('pantheon.mgmt_ai_schema');
  target_schema_clean text := lower(trim(target_schema));

  canonical_exists boolean := false;
  canonical_count_before bigint := 0;
  canonical_count_after bigint := 0;
  canonical_min_created_before timestamptz := null;
  canonical_min_created_after timestamptz := null;
  canonical_checksum_before text := 'none';
  canonical_checksum_after text := 'none';

  canonical_matched_count bigint := 0;
  canonical_matched_checksum text := 'none';

  pruned_tables text[] := ARRAY[]::text[];
  sentinel_json jsonb;
BEGIN
  -- 1. Fail closed on empty, invalid identifier, or canonical public schema
  IF target_schema IS NULL OR trim(target_schema) = '' THEN
    RAISE EXCEPTION 'refusing to prune telemetry_events: target schema is empty';
  END IF;

  IF target_schema !~ '^[a-zA-Z_][a-zA-Z0-9_]*$' THEN
    RAISE EXCEPTION 'refusing to prune telemetry_events: target schema "%" is not a valid SQL identifier', target_schema;
  END IF;

  IF target_schema_clean = 'public' THEN
    RAISE EXCEPTION 'refusing to prune telemetry_events: MANAGEMENT_AI_STORE_SCHEMA resolves to canonical public schema';
  END IF;

  -- 2. Capture canonical public telemetry state before mutation
  SELECT EXISTS (
    SELECT 1 FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = 'telemetry_events' AND c.relkind IN ('r', 'p')
  ) INTO canonical_exists;

  IF canonical_exists THEN
    DROP TABLE IF EXISTS _pantheon_canonical_telemetry_pre;
    CREATE TEMP TABLE _pantheon_canonical_telemetry_pre ON COMMIT DROP AS
      SELECT r.event_id, r.created_at, md5(to_jsonb(r)::text) AS row_digest
      FROM public.telemetry_events r;

    SELECT COUNT(*), MIN(created_at),
           COALESCE(MD5(STRING_AGG(COALESCE(event_id::text, '') || ':' || COALESCE(row_digest, ''), ',' ORDER BY created_at ASC, event_id ASC)), 'empty')
      INTO canonical_count_before, canonical_min_created_before, canonical_checksum_before
      FROM _pantheon_canonical_telemetry_pre;
  END IF;

  -- 3. Discover and prune allow-listed derived tables in target_schema ONLY
  FOR item IN
    SELECT n.nspname AS schema_name, c.relname AS table_name
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relname = 'telemetry_events'
      AND c.relkind IN ('r', 'p')
      AND n.nspname = target_schema
  LOOP
    RAISE NOTICE 'truncating %.%', item.schema_name, item.table_name;
    EXECUTE format('TRUNCATE TABLE %I.%I', item.schema_name, item.table_name);
    pruned_tables := array_append(pruned_tables, format('%s.%s', item.schema_name, item.table_name));
  END LOOP;

  -- 4. Capture canonical post-state and enforce concurrency-safe preservation sentinel
  IF canonical_exists THEN
    SELECT COUNT(*), MIN(created_at),
           COALESCE(MD5(STRING_AGG(COALESCE(cur.event_id::text, '') || ':' || COALESCE(md5(to_jsonb(cur)::text), ''), ',' ORDER BY cur.created_at ASC, cur.event_id ASC)), 'empty')
      INTO canonical_count_after, canonical_min_created_after, canonical_checksum_after
      FROM public.telemetry_events cur;

    SELECT COUNT(*),
           COALESCE(MD5(STRING_AGG(COALESCE(cur.event_id::text, '') || ':' || COALESCE(md5(to_jsonb(cur)::text), ''), ',' ORDER BY pre.created_at ASC, pre.event_id ASC)), 'empty')
      INTO canonical_matched_count, canonical_matched_checksum
      FROM public.telemetry_events cur
      JOIN _pantheon_canonical_telemetry_pre pre ON cur.event_id = pre.event_id
      WHERE md5(to_jsonb(cur)::text) = pre.row_digest;

    IF canonical_matched_count != canonical_count_before
       OR canonical_matched_checksum != canonical_checksum_before
       OR canonical_count_after < canonical_count_before
       OR (canonical_count_before > 0 AND canonical_min_created_after > canonical_min_created_before) THEN
      RAISE EXCEPTION 'canonical telemetry drift detected: count before=% matched=% after=%, min_created before=% after=%, checksum before=% matched=% after=%',
        canonical_count_before, canonical_matched_count, canonical_count_after,
        canonical_min_created_before, canonical_min_created_after,
        canonical_checksum_before, canonical_matched_checksum, canonical_checksum_after;
    END IF;

    DROP TABLE IF EXISTS _pantheon_canonical_telemetry_pre;
  END IF;

  -- 5. Build and emit deterministic sentinel artifact
  sentinel_json := jsonb_build_object(
    'canonical_table', 'public.telemetry_events',
    'canonical_row_count_before', canonical_count_before,
    'canonical_row_count_after', canonical_count_after,
    'canonical_matched_count', canonical_matched_count,
    'canonical_min_created_at_before', canonical_min_created_before,
    'canonical_min_created_at_after', canonical_min_created_after,
    'canonical_checksum_before', canonical_checksum_before,
    'canonical_checksum_after', canonical_checksum_after,
    'canonical_matched_checksum', canonical_matched_checksum,
    'derived_schema', target_schema,
    'derived_tables_pruned', to_jsonb(pruned_tables),
    'result', 'preserved'
  );
  RAISE NOTICE 'TELEMETRY_PRUNE_SENTINEL: %', sentinel_json::text;
END
$prune$;

VACUUM;

SELECT n.nspname AS schema,
       c.relname AS table,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relname = 'telemetry_events'
  AND c.relkind IN ('r', 'p')
ORDER BY pg_total_relation_size(c.oid) DESC;
SQL
REMOTE_DB
  docker_storage_diagnostics "after dev Postgres telemetry prune"
}

dump_named_component_failure_diagnostics() {
  # Populated in memory by this invocation of the exact component check. Do
  # not read an older receipt: a pre-check failure must not name stale services.
  local service container_id count=0
  for service in "${DEV_FAILED_COMPONENTS[@]}"; do
    if (( count >= 8 )); then
      info "component failure diagnostics limit reached; name only: ${service}" || true
      continue
    fi
    count=$((count + 1))
    # Its fixed-list path below deliberately exports structure only. Neither
    # raw tick logs nor health output may bypass that business-payload filter.
    [[ "$service" != search-index-scheduler ]] || continue
    container_id="$(docker compose -p pantheon -f docker-compose.yml ps -a -q "$service" 2>/dev/null | head -n1 || true)"
    if [[ -z "$container_id" ]]; then
      info "named component ${service}: no container" || true
      continue
    fi
    info "named component ${service}: container state after failure (redacted)" || true
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} started_at={{.State.StartedAt}} finished_at={{.State.FinishedAt}}' \
      "$container_id" 2>/dev/null | redact_bounded_refresh_log || true
    info "named component ${service}: last five health results (redacted; output max 300 characters)" || true
    # Select only Health.Log, never State, Config or Env. Redact before cutting
    # output so truncation cannot expose a partial bearer value or JWT.
    docker inspect --format '{{if .State.Health}}{{json .State.Health.Log}}{{else}}[]{{end}}' \
      "$container_id" 2>/dev/null | redact_bounded_refresh_log | python3 -c '
import json
import sys

for result in (json.load(sys.stdin) or [])[-5:]:
    print(json.dumps({
        "start": result.get("Start"), "end": result.get("End"),
        "exit_code": result.get("ExitCode"),
        "output": str(result.get("Output", ""))[:300],
    }, sort_keys=True))
' 2>/dev/null || true
    info "named component ${service}: last 200 log lines (redacted)" || true
    { docker logs --tail 200 "$container_id" 2>&1 || true; } | redact_bounded_refresh_log || true
  done
  return 0
}

dump_dev_root_failure_diagnostics() {
  local source_ingest_container_id=""
  local search_container_id=""
  local search_scheduler_container_id=""
  local paper_signal_producer_container_id=""

  dump_named_component_failure_diagnostics || true
  info "dev root compose ps after failure"
  docker compose -p pantheon -f docker-compose.yml ps || true
  info "source-ingest service logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 source-ingest || true
  source_ingest_container_id="$(
    docker compose -p pantheon -f docker-compose.yml ps -a -q source-ingest 2>/dev/null || true
  )"
  if [[ -n "$source_ingest_container_id" ]]; then
    info "source-ingest container restart and health state after failure"
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} error={{json .State.Error}}' \
      "$source_ingest_container_id" || true
  fi
  info "search-svc service logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 search-svc || true
  search_container_id="$(
    docker compose -p pantheon -f docker-compose.yml ps -a -q search-svc 2>/dev/null || true
  )"
  if [[ -n "$search_container_id" ]]; then
    info "search-svc container restart and health state after failure"
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} error={{json .State.Error}}' \
      "$search_container_id" || true
  fi
  # The scheduler can fail while search-svc stays healthy. Capture its own
  # evidence before compensation removes the candidate container. Successful
  # ticks contain business snapshots: emit only failure structure, never their
  # result bodies, traceback source lines, or arbitrary exception messages.
  search_scheduler_container_id="$(
    docker compose -p pantheon -f docker-compose.yml ps -a -q search-index-scheduler 2>/dev/null || true
  )"
  if [[ -n "$search_scheduler_container_id" ]]; then
    info "search-index-scheduler failure structure from last 200 log lines (redacted)"
    # Non-TTY Docker logs preserves container stderr on CLI stderr. Merge both
    # streams before redaction/selection so worker tracebacks are retained too.
    { docker logs --tail 200 "$search_scheduler_container_id" 2>&1 || true; } \
      | redact_bounded_refresh_log \
      | python3 -c '
import json
import re
import sys

for line in sys.stdin:
    line = line.rstrip("\n")
    try:
        event = json.loads(line)
    except ValueError:
        event = None
    if isinstance(event, dict):
        if event.get("status") == "failed":
            failure = {"status": "failed"}
            tick = event.get("tick")
            if type(tick) is int and 0 < tick <= 2147483647:
                failure["tick"] = tick
            error_type = event.get("error_type", "")
            if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", error_type):
                failure["error_type"] = error_type
            print(json.dumps(failure, sort_keys=True))
        continue
    if line == "Traceback (most recent call last):":
        print(line)
        continue
    frame = re.fullmatch(r"  File \"[^\"\n]*/services/search/scheduler_worker.py\", line ([0-9]{1,7}), in (main|run_tick|_post_json|<module>)", line)
    if frame:
        print("  File \"scheduler_worker.py\", line {}, in {}".format(frame[1], frame[2]))
    elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,79}(?:Error|Exception|Interrupt|Exit)(?::.*)?", line):
        print(line.split(":", 1)[0] + ": [details omitted]")
' || true
    info "search-index-scheduler container restart and health state after failure"
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}}' \
      "$search_scheduler_container_id" 2>/dev/null | redact_bounded_refresh_log || true
  else
    info "search-index-scheduler container unavailable after failure"
  fi
  info "paper-signal-producer service logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 paper-signal-producer || true
  paper_signal_producer_container_id="$(
    docker compose -p pantheon -f docker-compose.yml ps -a -q paper-signal-producer 2>/dev/null || true
  )"
  if [[ -n "$paper_signal_producer_container_id" ]]; then
    info "paper-signal-producer container restart and health state after failure"
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} error={{json .State.Error}}' \
      "$paper_signal_producer_container_id" || true
  fi
  info "agora-interaction-worker service logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 agora-interaction-worker || true
  local agora_container_id=""
  agora_container_id="$(
    docker compose -p pantheon -f docker-compose.yml ps -a -q agora-interaction-worker 2>/dev/null || true
  )"
  if [[ -n "$agora_container_id" ]]; then
    info "agora-interaction-worker container restart and health state after failure"
    docker inspect --format \
      'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} error={{json .State.Error}}' \
      "$agora_container_id" || true
  fi
  info "evolution daily sweep scheduler logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=120 evolution-daily-sweep-scheduler || true
  info "operator-bff logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 operator-bff || true
  info "postgres logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=120 postgres || true
  info "loop-run-projector-scheduler logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=120 loop-run-projector-scheduler || true
  info "source-ingest-scheduler logs after failure"
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=120 source-ingest-scheduler || true
}

retire_dormant_and_one_off_profile_containers() {
  local active_profiles=",${PANTHEON_DEV_COMPOSE_PROFILES:-},"
  if [[ "${active_profiles}" != *",dormant-smoke,"* ]]; then
    info "retiring inactive dormant-smoke profile containers"
    COMPOSE_PROFILES="dormant-smoke" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s \
        mlflow-dormant-smoke \
        finrl-dormant-smoke \
        rllib-dormant-smoke \
        ray-tune-dormant-smoke \
        qlib-dormant-smoke \
        trl-dormant-smoke \
        experiments-dormant-smoke 2>/dev/null || true
  fi
  if [[ "${active_profiles}" != *",smoke,"* ]]; then
    info "retiring inactive smoke profile containers"
    COMPOSE_PROFILES="smoke" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s smoke-stack 2>/dev/null || true
  fi
  if [[ "${active_profiles}" != *",activation-ready-smoke,"* ]]; then
    info "retiring inactive activation-ready-smoke profile containers"
    COMPOSE_PROFILES="activation-ready-smoke" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s oss-activation-ready-smoke-matrix 2>/dev/null || true
  fi
  if [[ "${active_profiles}" != *",openclaw-activation-ready-e2e,"* ]]; then
    info "retiring inactive openclaw-activation-ready-e2e profile containers"
    COMPOSE_PROFILES="openclaw-activation-ready-e2e" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s openclaw-activation-ready-e2e 2>/dev/null || true
  fi
  if [[ "${active_profiles}" != *",source-search-bounded,"* ]]; then
    info "retiring inactive source-search-bounded profile containers"
    COMPOSE_PROFILES="source-search-bounded" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s source-search-bounded-smoke 2>/dev/null || true
  fi
  if [[ "${active_profiles}" != *",lifecycle-capacity-benchmark,"* ]]; then
    info "retiring inactive lifecycle-capacity-benchmark profile containers"
    COMPOSE_PROFILES="lifecycle-capacity-benchmark" \
      docker compose -p pantheon -f docker-compose.yml rm -f -s lifecycle-projector-capacity-benchmark 2>/dev/null || true
  fi
  retire_unselected_one_shot_service_containers
}

verify_dev_paper_fleet() {
  local attempt
  local status=""
  local summary=""

  for attempt in $(seq 1 30); do
    status="$(curl -fsS http://127.0.0.1:18011/readyz 2>/dev/null || true)"
    if summary="$(python3 -c '
import json
import sys

payload = json.load(sys.stdin)
workers = list(payload.get("workers") or [])
ready = payload.get("ready") is True
live = payload.get("live") is True
worker_count = int(payload.get("worker_count") or 0)
running_count = int(payload.get("running_count") or 0)
last_error = payload.get("last_error")
mon_error = payload.get("monitoring_last_error")

print(json.dumps({
    "last_error": str(last_error)[:256] if last_error is not None else None,
    "live": live,
    "monitoring_last_error": str(mon_error)[:256] if mon_error is not None else None,
    "ready": ready,
    "running_count": running_count,
    "worker_count": worker_count,
}, sort_keys=True))

assert ready
assert live
assert last_error in (None, "")
assert mon_error in (None, "")
assert int(payload.get("cycle_count") or 0) >= 1
assert worker_count == running_count
assert all(worker.get("status") == "running" for worker in workers)
assert all(worker.get("heartbeat_status") == "active" for worker in workers)
' <<< "$status" 2>/dev/null)"; then
      info "paper fleet reconciler is ready and all desired workers are active"
      printf '%s\n' "$summary"
      return 0
    fi
    sleep 2
  done

  info "paper fleet reconciler did not converge"
  docker compose -p pantheon -f docker-compose.yml ps -a paper-fleet-reconciler || true
  docker compose -p pantheon -f docker-compose.yml logs --no-color --tail=240 paper-fleet-reconciler || true
  printf '%s\n' "${summary:-{\"error\": \"paper fleet reconciler did not converge\", \"live\": false, \"ready\": false}}"
  return 1
}

verify_dev_evolution_daily_sweep() {
  local compose=(docker compose -p pantheon -f docker-compose.yml)
  local attempt
  local logs=""
  local status=""

  for attempt in $(seq 1 30); do
    logs="$("${compose[@]}" logs --no-color --since=10m evolution-daily-sweep-scheduler 2>&1 || true)"
    if printf '%s\n' "$logs" | grep -Fq '"tick":'; then
      # The Evolution API is authenticated in the default Compose topology.
      # Resolve its existing token and tenant inside the container so neither
      # credential is expanded into the host command line or deployment logs.
      status="$("${compose[@]}" exec -T evolution python -c '
import os
import urllib.request

token = os.environ.get("EVOLUTION_AUTH_TOKEN", "").strip()
tenant_id = os.environ.get("EVOLUTION_DEFAULT_TENANT_ID", "").strip()
headers = {}
if token:
    headers["Authorization"] = f"Bearer {token}"
if tenant_id:
    headers["X-Tenant-Id"] = tenant_id
request = urllib.request.Request(
    "http://127.0.0.1:8093/api/evolution/sweep-status",
    headers=headers,
)
with urllib.request.urlopen(request, timeout=5) as response:
    print(response.read().decode("utf-8"))
' 2>/dev/null || true)"
      if python3 -c '
import json
import sys

payload = json.loads(sys.argv[1])
assert payload.get("last_success_at")
assert int(payload.get("total_sweeps_run") or 0) >= 1
' "$status" 2>/dev/null; then
        info "evolution daily sweep scheduler emitted a successful tick"
        printf '%s\n' "$logs"
        info "evolution daily sweep status"
        printf '%s\n' "$status"
        return 0
      fi
    fi
    sleep 2
  done

  info "evolution daily sweep scheduler did not emit a successful tick"
  "${compose[@]}" ps -a evolution evolution-daily-sweep-scheduler || true
  printf '%s\n' "$logs"
  printf '%s\n' "$status"
  return 1
}

# Exact component check over the whole expected steady set of the selected
# profiles (plus the required loop workers), not only the loop workers: every
# service one container, running, healthy, on the compose image, revision label
# equal to the release SHA when the image carries one.
verify_steady_stack_complete() {
  local -a stack_services=()
  local service
  mapfile -t stack_services < <(
    { expected_steady_services; printf '%s\n' "${REQUIRED_LOOP_WORKERS[@]}"; } | sed '/^$/d' | sort -u
  )
  if (( ${#stack_services[@]} < ${#REQUIRED_LOOP_WORKERS[@]} )); then
    info "unable to derive the expected steady service set; stack completeness not proven" >&2
    return 1
  fi
  for service in "${REQUIRED_LOOP_WORKERS[@]}"; do
    printf '%s\n' "${stack_services[@]}" | grep -qxF -- "${service}" || {
      info "required loop worker ${service} is not in the expected steady set" >&2; return 1; }
  done
  verify_exact_component_deployment "${stack_services[@]}"
}

# Services this release builds and labels with the release SHA, derived from all
# compose profiles (GIT_SHA build arg or revision label). Prints nothing if Compose
# cannot render; callers then require the revision for every service.
release_labelled_services() {
  GIT_SHA="${GIT_SHA:-${PANTHEON_DEPLOY_SHA:-${DEPLOY_SHA:-}}}" \
    docker compose -p pantheon -f docker-compose.yml --profile '*' config --format json 2>/dev/null \
    | python3 -c '
import json, sys
try:
    services = json.load(sys.stdin).get("services") or {}
except Exception:
    raise SystemExit(0)
for name in sorted(services):
    build = services[name].get("build")
    if not isinstance(build, dict):
        continue
    args = build.get("args") or {}
    labels = build.get("labels") or {}
    if isinstance(labels, list):
        labels = dict(item.split("=", 1) for item in labels if "=" in item)
    if "GIT_SHA" in args or "org.opencontainers.image.revision" in labels:
        print(name)
' || true
}

verify_exact_component_deployment() {
  DEV_FAILED_COMPONENTS=()
  local target_services=("$@")
  local expected_sha="${GIT_SHA:-${PANTHEON_DEPLOY_SHA:-${DEPLOY_SHA:-}}}"
  local expected_frontend_sha="${PANTHEON_DEV_FRONTEND_SHA:-${PANTHEON_FE_SHA:-}}"
  local deploy_environment="${PANTHEON_DEPLOY_ENV:-dev}"
  local deploy_component="${PANTHEON_DEPLOY_COMPONENT:-root}"
  local bff_url="${PANTHEON_BFF_BASE_URL:-https://${PANTHEON_DEV_BFF_PUBLIC_HOST:-${DEV_BFF_PUBLIC_HOST:-api.dev.mvl-cap.tw}}}"
  local fe_url="${PANTHEON_FE_BASE_URL:-https://${PANTHEON_DEV_FE_PUBLIC_HOST:-${DEV_FE_PUBLIC_HOST:-app.dev.mvl-cap.tw}}}"
  local receipt_root="${PANTHEON_DEPLOY_RECEIPT_ROOT:-${HOME}/pantheon-ci-deploy/deployment-receipts}"
  local receipt_path="${PANTHEON_BACKEND_COMPONENTS_RECEIPT_PATH:-${receipt_root}/${deploy_environment}/${deploy_component}/backend-components-receipt.json}"
  local retired_url_pattern='sslip\.io|104\.155\.223\.192|35\.201\.204\.12|35\.201\.239\.38|34\.81\.75\.241|35\.236\.178\.81'
  if [[ "$bff_url" =~ ${retired_url_pattern} || "$fe_url" =~ ${retired_url_pattern} ]]; then
    printf '[remote-deploy] exact component verification rejects retired target identity in URLs\n' >&2
    return 1
  fi
  local missing=() restarting=() unhealthy=() wrong_sha=() duplicates=() identity_errors=()
  local still_starting=()
  local now deploy_checkout_sha
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  if (( ${#target_services[@]} == 0 )); then
    target_services=("${REQUIRED_LOOP_WORKERS[@]}")
  fi

  if [[ ! "$expected_sha" =~ ^[0-9a-f]{40}$ ]]; then
    printf '[remote-deploy] exact component verification requires a full backend SHA (got %s)\n' "${expected_sha:-empty}" >&2
    return 1
  fi
  if [[ ! "$expected_frontend_sha" =~ ^[0-9a-f]{40}$ ]]; then
    printf '[remote-deploy] exact component verification requires a full frontend SHA (got %s)\n' "${expected_frontend_sha:-empty}" >&2
    return 1
  fi
  deploy_checkout_sha="$(git rev-parse HEAD 2>/dev/null || true)"
  if [[ "$deploy_checkout_sha" != "$expected_sha" ]]; then
    printf '[remote-deploy] deploy checkout SHA %s does not match expected backend SHA %s\n' "${deploy_checkout_sha:-missing}" "$expected_sha" >&2
    return 1
  fi

  local service
  declare -A seen_target_services=()
  for service in "${target_services[@]}"; do
    if [[ -z "$service" || -n "${seen_target_services[$service]:-}" ]]; then
      printf '[remote-deploy] exact component verification received an empty or duplicate service name: %s\n' "${service:-<empty>}" >&2
      return 1
    fi
    seen_target_services["$service"]=1
  done

  # Revision equality applies only to images this release builds and labels.
  local revision_scope_derived=false
  declare -A release_labelled=()
  while IFS= read -r service; do
    [[ -n "$service" ]] || continue
    release_labelled["$service"]=1
    revision_scope_derived=true
  done < <(release_labelled_services)
  if [[ "$revision_scope_derived" != true ]]; then
    info "release-built service set not derivable; requiring the revision label for every component" >&2
  fi

  info "verifying exact deployment and running state for ${#target_services[@]} component(s); expected_sha=${expected_sha}"

  local container_ids container_id status restart_count health image image_id compose_image_id image_rev cmd entry_json
  local receipt_entries=()
  local started_at
  # Stability is judged against the first observation of each component and
  # that baseline is never refreshed, so a restart or replacement observed
  # mid-window (3 -> 4 -> 4) cannot be laundered into a stable 4 -> 4.
  local stability_errors=()
  declare -A baseline_container_id=() baseline_image_id=() baseline_started_at=() \
    baseline_restart_count=() baseline_health=() observation_count=() \
    service_bad_health=()

  # Bounded observation loop: at least two distinct observations, extended
  # while health is still starting, and an unresolved start fails.
  local attempt max_attempts=15 min_observations=2
  for attempt in $(seq 1 $max_attempts); do
    missing=()
    duplicates=()
    restarting=()
    unhealthy=()
    wrong_sha=()
    identity_errors=()
    receipt_entries=()
    still_starting=()
    local has_starting=false

    for service in "${target_services[@]}"; do
      container_ids="$(
        docker compose -p pantheon -f docker-compose.yml ps -a -q "$service" 2>/dev/null || true
      )"
      if [[ -z "$container_ids" ]]; then
        missing+=("$service")
        continue
      fi
      local count
      count="$(wc -w <<<"$container_ids")"
      if (( count > 1 )); then
        duplicates+=("$service (${count} containers)")
      fi
      container_id="$(head -n1 <<<"$container_ids" | tr -d ' ')"

      status="$(docker inspect --format '{{.State.Status}}' "$container_id" 2>/dev/null || true)"
      restart_count="$(docker inspect --format '{{.RestartCount}}' "$container_id" 2>/dev/null || true)"
      health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}}' "$container_id" 2>/dev/null || true)"
      image="$(docker inspect --format '{{.Config.Image}}' "$container_id" 2>/dev/null || true)"
      image_id="$(docker inspect --format '{{.Image}}' "$container_id" 2>/dev/null || true)"
      compose_image_id="$(docker compose -p pantheon -f docker-compose.yml images -q "$service" 2>/dev/null || true)"
      # Compose may print bare or sha256:-prefixed image IDs: normalize only a
      # well-formed bare digest; anything else fails the strict check below.
      if [[ "$compose_image_id" =~ ^[0-9a-f]{64}$ ]]; then
        compose_image_id="sha256:${compose_image_id}"
      fi
      image_rev="$(docker inspect --format '{{with .Config.Labels}}{{with index . "org.opencontainers.image.revision"}}{{.}}{{end}}{{end}}' "$container_id" 2>/dev/null || true)"
      cmd="$(docker inspect --format '{{json .Config.Cmd}}' "$container_id" 2>/dev/null || true)"
      if [[ -z "$cmd" || "$cmd" == "null" || "$cmd" == "[]" ]]; then
        # Images that declare only an ENTRYPOINT (e.g. third-party stack services)
        # still have a command identity.
        cmd="$(docker inspect --format '{{json .Config.Entrypoint}}' "$container_id" 2>/dev/null || true)"
      fi
      started_at="$(docker inspect --format '{{.State.StartedAt}}' "$container_id" 2>/dev/null || true)"

      if [[ "$status" != "running" ]]; then
        restarting+=("${service}: status=${status}, restart_count=${restart_count}")
      fi
      if [[ ! "$restart_count" =~ ^[0-9]+$ ]]; then
        restarting+=("${service}: restart_count=${restart_count:-unknown}")
      fi
      if [[ ! "$started_at" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T || "$started_at" == 0001-* ]]; then
        identity_errors+=("${service}: container StartedAt is invalid (${started_at:-missing})")
      fi
      if [[ -z "${observation_count[$service]:-}" ]]; then
        baseline_container_id["$service"]="$container_id"
        baseline_image_id["$service"]="$image_id"
        baseline_started_at["$service"]="$started_at"
        baseline_restart_count["$service"]="$restart_count"
        baseline_health["$service"]="$health"
        observation_count["$service"]=1
      else
        observation_count["$service"]=$(( ${observation_count[$service]} + 1 ))
        if [[ "$container_id" != "${baseline_container_id[$service]}" ]]; then
          stability_errors+=("${service}: container replaced (${baseline_container_id[$service]} -> ${container_id})")
        fi
        if [[ "$image_id" != "${baseline_image_id[$service]}" ]]; then
          stability_errors+=("${service}: image changed (${baseline_image_id[$service]} -> ${image_id})")
        fi
        if [[ "$started_at" != "${baseline_started_at[$service]}" ]]; then
          stability_errors+=("${service}: StartedAt changed (${baseline_started_at[$service]} -> ${started_at})")
        fi
        if [[ "$restart_count" != "${baseline_restart_count[$service]}" ]]; then
          stability_errors+=("${service}: restart_count changed during observation (${baseline_restart_count[$service]} -> ${restart_count})")
        fi
      fi
      if [[ "$health" == "starting" ]]; then
        has_starting=true
        still_starting+=("$service")
      elif [[ "$health" != "healthy" && "$health" != "not_configured" ]]; then
        service_bad_health["$service"]=1
        stability_errors+=("${service}: health is ${health:-unknown}")
        unhealthy+=("${service}: health=${health}")
      fi
      if [[ -z "$image" ]]; then
        identity_errors+=("${service}: image identity is missing")
      fi
      if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        identity_errors+=("${service}: container image ID is invalid (${image_id:-missing})")
      fi
      if [[ ! "$compose_image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        identity_errors+=("${service}: Compose image ID is invalid (${compose_image_id:-missing})")
      elif [[ "$image_id" != "$compose_image_id" ]]; then
        identity_errors+=("${service}: container image ID ${image_id:-missing} != Compose image ID ${compose_image_id}")
      fi
      if [[ -n "$image_rev" && "$image_rev" != "<no value>" && "$image_rev" != "unknown" && "$image_rev" != "$expected_sha" ]] \
        && { [[ "$revision_scope_derived" != true ]] || [[ -n "${release_labelled[$service]:-}" ]]; }; then
        wrong_sha+=("${service}: image_rev=${image_rev:-missing} != expected=${expected_sha}")
      fi

      # An image this release does not build carries no revision claim in the
      # receipt (same contract as an unlabelled image).
      local receipt_rev="$image_rev"
      if [[ "$revision_scope_derived" == true && -z "${release_labelled[$service]:-}" ]]; then
        receipt_rev=""
      fi

      if ! entry_json="$(python3 -c '
import json, sys
(
    service, cid, img, image_id, compose_image_id, rev, stat, rcount, hlth,
    cmd_json, exp_sha, started_at, obs_count, base_cid, base_image_id,
    base_started_at, base_rcount, base_hlth, bad_health,
) = sys.argv[1:20]
try:
    cmd_val = json.loads(cmd_json)
except Exception as exc:
    raise SystemExit(f"invalid command JSON for {service}: {exc}")
if not cmd_val:
    raise SystemExit(f"empty command identity for {service}")
if not rcount.isdigit():
    raise SystemExit(f"invalid restart count for {service}: {rcount!r}")
if not base_rcount.isdigit():
    raise SystemExit(f"invalid baseline restart count for {service}: {base_rcount!r}")
observations = int(obs_count)
stable = (
    observations >= 2
    and cid == base_cid
    and image_id == base_image_id
    and started_at == base_started_at
    and int(rcount) == int(base_rcount)
    and bad_health == "0"
)
print(json.dumps({
    "service": service,
    "container_id": cid,
    "image": img,
    "image_id": image_id,
    "compose_image_id": compose_image_id,
    "image_revision": rev if rev not in ("", "<no value>", "unknown") else None,
    "source_revision": exp_sha,
    "source_identity_method": "oci_revision" if rev == exp_sha else "deploy_checkout_and_compose_image_id",
    "status": stat,
    "restart_count": int(rcount),
    "health": hlth,
    "command": cmd_val,
    "matches_expected_sha": rev == exp_sha if rev not in ("", "<no value>", "unknown") else None,
    "matches_expected_image": image_id == compose_image_id,
    "started_at": started_at,
    "stability": {
        "observation_count": observations,
        "before": {
            "container_id": base_cid,
            "image_id": base_image_id,
            "started_at": base_started_at,
            "restart_count": int(base_rcount),
            "health": base_hlth,
        },
        "after": {
            "container_id": cid,
            "image_id": image_id,
            "started_at": started_at,
            "restart_count": int(rcount),
            "health": hlth,
        },
        "stable": stable,
    },
}))
' "$service" "$container_id" "$image" "$image_id" "$compose_image_id" "$receipt_rev" "$status" "$restart_count" "$health" "$cmd" "$expected_sha" \
    "$started_at" "${observation_count[$service]}" "${baseline_container_id[$service]}" \
    "${baseline_image_id[$service]}" "${baseline_started_at[$service]}" \
    "${baseline_restart_count[$service]}" "${baseline_health[$service]}" "${service_bad_health[$service]:-0}")"; then
        identity_errors+=("${service}: receipt identity serialization failed")
        continue
      fi
      receipt_entries+=("$entry_json")
    done

    if { [[ "$has_starting" == "true" ]] || (( attempt < min_observations )); } && (( attempt < max_attempts )); then
      sleep 2
      continue
    fi
    break
  done

  if [[ "$has_starting" == "true" ]]; then
    unhealthy+=("health still starting after ${attempt} observation(s)")
  fi
  for service in "${target_services[@]}"; do
    if [[ -n "${observation_count[$service]:-}" ]] && (( ${observation_count[$service]} < min_observations )); then
      stability_errors+=("${service}: only ${observation_count[$service]} observation(s); ${min_observations} required")
    fi
  done
  if (( ${#stability_errors[@]} > 0 )); then restarting+=("${stability_errors[@]}"); fi

  if (( ${#receipt_entries[@]} != ${#target_services[@]} )); then
    identity_errors+=("receipt entries=${#receipt_entries[@]} required=${#target_services[@]}")
  fi

  local verification_status="passed"
  if (( ${#missing[@]} > 0 || ${#duplicates[@]} > 0 || ${#restarting[@]} > 0 || ${#unhealthy[@]} > 0 || ${#wrong_sha[@]} > 0 || ${#identity_errors[@]} > 0 )); then
    verification_status="failed"
  fi

  # Preserve just the service names from this check before receipt I/O can
  # fail or compensation can replace containers. Iterate the requested set to
  # deduplicate names across failure categories and keep deterministic order.
  local failure
  for service in "${target_services[@]}"; do
    for failure in "${missing[@]}" "${duplicates[@]}" "${restarting[@]}" \
      "${unhealthy[@]}" "${wrong_sha[@]}" "${identity_errors[@]}" "${still_starting[@]}"; do
      if [[ "$failure" == "$service" || "$failure" == "$service:"* || "$failure" == "$service ("* ]]; then
        DEV_FAILED_COMPONENTS+=("$service")
        break
      fi
    done
  done

  local required_services_json receipt_entries_json failures_json
  required_services_json="$(printf '%s\n' "${target_services[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    || { printf '[remote-deploy] unable to serialize required service identities\n' >&2; return 1; }
  receipt_entries_json="$(printf '%s\n' "${receipt_entries[@]}" | python3 -c 'import json,sys; print(json.dumps([json.loads(line) for line in sys.stdin if line.strip()]))')" \
    || { printf '[remote-deploy] unable to serialize component receipt entries\n' >&2; return 1; }
  failures_json="$(python3 -c '
import json, sys
keys = ("missing", "duplicates", "not_running_or_restarted", "unhealthy", "wrong_sha", "identity_errors")
values = [json.loads(value) for value in sys.argv[1:]]
print(json.dumps(dict(zip(keys, values))))
' \
    "$(printf '%s\n' "${missing[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    "$(printf '%s\n' "${duplicates[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    "$(printf '%s\n' "${restarting[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    "$(printf '%s\n' "${unhealthy[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    "$(printf '%s\n' "${wrong_sha[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')" \
    "$(printf '%s\n' "${identity_errors[@]}" | python3 -c 'import json,sys; print(json.dumps([line.rstrip("\n") for line in sys.stdin if line.rstrip("\n")]))')")" \
    || { printf '[remote-deploy] unable to serialize component verification failures\n' >&2; return 1; }

  if ! mkdir -p -- "$(dirname "$receipt_path")"; then
    printf '[remote-deploy] unable to create backend component receipt directory: %s\n' "$(dirname "$receipt_path")" >&2
    return 1
  fi
  if ! python3 - \
    "$now" "$expected_sha" "$expected_frontend_sha" "$bff_url" "$fe_url" \
    "$deploy_environment" "$deploy_component" "$verification_status" "$receipt_path" \
    "$required_services_json" "$receipt_entries_json" "$failures_json" <<'PY'
import json
import os
import sys
from pathlib import Path

(
    now,
    backend_sha,
    frontend_sha,
    bff_url,
    fe_url,
    deploy_environment,
    deploy_component,
    verification_status,
    output_value,
    required_services_json,
    entries_json,
    failures_json,
) = sys.argv[1:]
required_services = json.loads(required_services_json)
entries = json.loads(entries_json)
failures = json.loads(failures_json)
services = {entry["service"]: entry for entry in entries}
if len(services) != len(entries):
    raise SystemExit("component receipt contains duplicate service entries")
complete = set(services) == set(required_services) and len(required_services) == len(entries)
all_passed = verification_status == "passed" and complete and not any(failures.values())
if verification_status == "passed" and not all_passed:
    raise SystemExit("component receipt cannot record passed status with incomplete evidence")
receipt = {
    "schema_version": "pantheon.deployment.backend_required_components_receipt.v1",
    "task": {
        "id": "ACG-DEPLOY-EXACT-GATES-20260828"
    },
    "task_id": "ACG-DEPLOY-EXACT-GATES-20260828",
    "status": verification_status,
    "result": verification_status,
    "mode": "hosted",
    "observed_at": now,
    "expected_sha": backend_sha,
    "deploy_source_sha": backend_sha,
    "deployment_environment": deploy_environment,
    "deployment_component": deploy_component,
    "unskipped_mandatory_cases": True,
    "skipped_mandatory_count": 0,
    "exact_pair": {
        "backend_sha": backend_sha,
        "frontend_sha": frontend_sha,
        "bff_url": bff_url,
        "fe_url": fe_url,
    },
    "required_services": required_services,
    "total_services": len(entries),
    "services": services,
    "verification_failures": failures,
    "all_passed": all_passed,
}
output_path = Path(output_value)
temporary_path = output_path.with_name(f".{output_path.name}.tmp.{os.getpid()}")
try:
    with temporary_path.open("x", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_path, output_path)
finally:
    temporary_path.unlink(missing_ok=True)
PY
  then
    printf '[remote-deploy] unable to atomically write backend component receipt: %s\n' "$receipt_path" >&2
    return 1
  fi
  info "backend component receipt written atomically outside the deploy worktree: ${receipt_path}"

  if (( ${#missing[@]} > 0 )); then
    printf '[remote-deploy] required component(s) missing: %s\n' "${missing[*]}" >&2
  fi
  if (( ${#duplicates[@]} > 0 )); then
    printf '[remote-deploy] duplicate containers found for required singleton service(s): %s\n' "${duplicates[*]}" >&2
  fi
  if (( ${#restarting[@]} > 0 )); then
    printf '[remote-deploy] required component(s) not in stable running state: %s\n' "${restarting[*]}" >&2
  fi
  if (( ${#unhealthy[@]} > 0 )); then
    printf '[remote-deploy] required component(s) unhealthy or unknown: %s\n' "${unhealthy[*]}" >&2
  fi
  if (( ${#wrong_sha[@]} > 0 )); then
    printf '[remote-deploy] required component(s) have missing or mismatched image revision: %s\n' "${wrong_sha[*]}" >&2
  fi
  if (( ${#identity_errors[@]} > 0 )); then
    printf '[remote-deploy] required component identity evidence is incomplete: %s\n' "${identity_errors[*]}" >&2
  fi
  if [[ "$verification_status" != "passed" ]]; then
    return 1
  fi

  info "exact component verification passed for ${#target_services[@]} service(s)"
  return 0
}

docker_storage_diagnostics() {
  local label="$1"

  info "docker storage diagnostics (${label}): filesystem usage"
  df -h . /var/lib/docker /var/lib/containerd 2>/dev/null || df -h . || true
  info "docker storage diagnostics (${label}): docker system df"
  if [[ "${PANTHEON_DEPLOY_ENV:-}" == "dev" ]]; then
    local raw_timeout="${PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS:-45}"
    local timeout_seconds=""
    if [[ "${raw_timeout}" =~ ^0*([1-9]|[1-9][0-9]|1[01][0-9]|120)$ ]]; then
      timeout_seconds="${BASH_REMATCH[1]}"
    else
      info "warning: invalid PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS=${raw_timeout}; skipping docker storage diagnostics (${label}): docker system df"
      return 0
    fi
    if ! command -v timeout >/dev/null 2>&1; then
      info "warning: timeout utility unavailable; skipping docker storage diagnostics (${label}): docker system df"
      return 0
    fi
    local status=0
    timeout --signal=TERM --kill-after=10s "${timeout_seconds}s" docker system df || status=$?
    if (( status == 124 || status == 137 )); then
      info "warning: docker storage diagnostics (${label}): docker system df timed out after ${timeout_seconds}s (status ${status}); continuing deployment"
    elif (( status != 0 )); then
      info "warning: docker storage diagnostics (${label}): docker system df exited with status ${status}; continuing deployment"
    fi
    return 0
  fi
  docker system df || true
}

run_bounded_docker_prune() {
  local label="$1"
  shift
  local raw_timeout="${PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS:-45}"
  local timeout_seconds=""

  if [[ "${raw_timeout}" =~ ^0*([1-9]|[1-9][0-9]|1[01][0-9]|120)$ ]]; then
    timeout_seconds="${BASH_REMATCH[1]}"
  else
    info "warning: invalid PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS=${raw_timeout}; skipping ${label}"
    return 0
  fi
  if ! command -v timeout >/dev/null 2>&1; then
    info "warning: timeout utility unavailable; skipping ${label}"
    return 0
  fi

  info "running bounded Docker maintenance: ${label} (timeout=${timeout_seconds}s)"
  local status=0
  timeout --signal=TERM --kill-after=10s "${timeout_seconds}s" "$@" || status=$?
  if (( status == 0 )); then
    return 0
  fi
  if (( status == 124 || status == 137 )); then
    info "warning: ${label} timed out after ${timeout_seconds}s (status ${status}); continuing deployment"
  else
    info "warning: ${label} exited with status ${status}; continuing deployment"
  fi
  return 0
}

# Removes images with no tag that no container (running or stopped) references,
# one at a time with a non-forced docker rmi so the daemon refuses in-use or
# parent images. Tagged images (including pantheon-protect/*) are never
# candidates. Each removal is persistent, so a budget cut keeps earlier progress.
remove_dev_untagged_unreferenced_images_for_build() {
  local raw_budget="${PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_BUDGET_SECONDS:-900}"
  local budget=""
  if [[ "${raw_budget}" =~ ^0*([1-9]|[1-9][0-9]{1,2}|[12][0-9]{3}|3[0-5][0-9]{2}|3600)$ ]]; then
    budget="${BASH_REMATCH[1]}"
  else
    info "warning: invalid PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_BUDGET_SECONDS=${raw_budget}; skipping untagged image removal"
    return 0
  fi
  local deadline_total="${DEV_DEPLOY_DEADLINE_SECONDS:-}"
  if [[ "${deadline_total}" =~ ^0*([1-9][0-9]{0,6})$ ]]; then
    local deadline_num="${BASH_REMATCH[1]}"
    if (( 10#${deadline_num} >= 4 && 10#${budget} > 10#${deadline_num} / 4 )); then
      budget=$(( 10#${deadline_num} / 4 ))
    fi
  fi
  if ! command -v timeout >/dev/null 2>&1; then
    info "warning: timeout utility unavailable; skipping untagged image removal"
    return 0
  fi

  # One elapsed-time budget covers discovery and removals. Every docker call is
  # bounded by the remaining budget minus the kill-after grace, so a hung
  # daemon cannot outlive the budget.
  local grace=5 started="${SECONDS}" remaining call_timeout
  local free_before="" free_after="" check_path="${PANTHEON_DEV_DEPLOY_DISK_CHECK_PATH:-$(pwd)}"
  free_before="$(df -PB1 "${check_path}" 2>/dev/null | awk 'NR==2 {print $4}' || true)"
  [[ "${free_before}" =~ ^[0-9]+$ ]] || free_before="unknown"

  local ids_out="" inspect_out="" rows=""
  remaining=$((budget - (SECONDS - started) - grace))
  if (( remaining <= 0 )) || ! ids_out="$(timeout --signal=TERM --kill-after="${grace}s" "${remaining}s" docker ps -a -q --no-trunc 2>/dev/null)"; then
    info "untagged image removal: candidates=0 removed=0 refused=0 not_attempted=0 free_bytes_before=${free_before} free_bytes_after=${free_before} budget_exhausted=true discovery=container_enumeration_failed_or_timed_out"
    return 0
  fi
  declare -A referenced=()
  local ref
  local -a cids=()
  mapfile -t cids <<< "${ids_out}"
  if (( ${#cids[@]} > 0 )) && [[ -n "${cids[0]}" ]]; then
    remaining=$((budget - (SECONDS - started) - grace))
    if (( remaining <= 0 )) || ! inspect_out="$(timeout --signal=TERM --kill-after="${grace}s" "${remaining}s" docker inspect --format '{{.Image}}' "${cids[@]}" 2>/dev/null)"; then
      info "untagged image removal: candidates=0 removed=0 refused=0 not_attempted=0 free_bytes_before=${free_before} free_bytes_after=${free_before} budget_exhausted=true discovery=container_inspect_failed_or_timed_out"
      return 0
    fi
    while IFS= read -r ref; do
      ref="${ref#sha256:}"
      [[ -n "${ref}" ]] && referenced["${ref:0:12}"]=1
    done <<< "${inspect_out}"
  fi

  local row tag_ref img_id
  local -a candidates=()
  declare -A seen=()
  remaining=$((budget - (SECONDS - started) - grace))
  if (( remaining <= 0 )) || ! rows="$(timeout --signal=TERM --kill-after="${grace}s" "${remaining}s" docker image ls --all --no-trunc --format '{{.Repository}}:{{.Tag}}|{{.ID}}' 2>/dev/null)"; then
    info "untagged image removal: candidates=0 removed=0 refused=0 not_attempted=0 free_bytes_before=${free_before} free_bytes_after=${free_before} budget_exhausted=true discovery=image_enumeration_failed_or_timed_out"
    return 0
  fi
  # An image id with any tag row is tagged and never a candidate.
  declare -A tagged=()
  while IFS= read -r row; do
    [[ -n "${row}" ]] || continue
    tag_ref="${row%%|*}"
    img_id="${row#*|}"
    img_id="${img_id#sha256:}"
    [[ "${tag_ref}" == "<none>:<none>" ]] || tagged["${img_id:0:12}"]=1
  done <<< "${rows}"
  while IFS= read -r row; do
    [[ -n "${row}" ]] || continue
    tag_ref="${row%%|*}"
    img_id="${row#*|}"
    img_id="${img_id#sha256:}"
    [[ "${tag_ref}" == "<none>:<none>" ]] || continue
    [[ -z "${tagged[${img_id:0:12}]:-}" && -z "${referenced[${img_id:0:12}]:-}" && -z "${seen[${img_id:0:12}]:-}" ]] || continue
    seen["${img_id:0:12}"]=1
    candidates+=("${img_id}")
  done <<< "${rows}"

  local removed=0 refused=0 skipped=0 per_call
  info "removing untagged unreferenced dev Docker images one at a time (candidates=${#candidates[@]} budget=${budget}s)"
  for img_id in "${candidates[@]}"; do
    remaining=$((budget - (SECONDS - started) - grace))
    if (( remaining <= 0 )); then
      skipped=$((skipped + 1))
      continue
    fi
    per_call=$((remaining < 60 ? remaining : 60))
    if timeout --signal=TERM --kill-after="${grace}s" "${per_call}s" docker rmi "${img_id}" >/dev/null 2>&1; then
      removed=$((removed + 1))
    else
      refused=$((refused + 1))
    fi
  done

  free_after="$(df -PB1 "${check_path}" 2>/dev/null | awk 'NR==2 {print $4}' || true)"
  [[ "${free_after}" =~ ^[0-9]+$ ]] || free_after="unknown"
  local budget_note=""
  if (( skipped > 0 )); then
    budget_note=" budget_exhausted=true"
  fi
  info "untagged image removal: candidates=${#candidates[@]} removed=${removed} refused=${refused} not_attempted=${skipped} free_bytes_before=${free_before} free_bytes_after=${free_after}${budget_note}"
  return 0
}

prune_dev_release_artifacts_for_build() {
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" || "${PANTHEON_DEPLOY_COMPONENT}" != "root" ]]; then
    return
  fi

  local artifact_root="${PANTHEON_DEV_ARTIFACT_ROOT:-/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts}"
  local fe_root="${PANTHEON_DEV_FE_ROOT:-${PANTHEON_DEV_FE_STATIC_ROOT:-/var/www/pantheon-dev-fe}}"
  local keep_accepted="${PANTHEON_DEV_ARTIFACT_KEEP_ACCEPTED:-3}"
  local retention_script=""
  if [[ -n "${PANTHEON_DEV_ARTIFACT_RETENTION_SCRIPT:-}" ]]; then
    retention_script="${PANTHEON_DEV_ARTIFACT_RETENTION_SCRIPT}"
  elif [[ -f "scripts/dev_release_artifact_retention.py" ]]; then
    retention_script="scripts/dev_release_artifact_retention.py"
  elif [[ -n "${PANTHEON_REMOTE_DIR:-}" && -f "${PANTHEON_REMOTE_DIR}/scripts/dev_release_artifact_retention.py" ]]; then
    retention_script="${PANTHEON_REMOTE_DIR}/scripts/dev_release_artifact_retention.py"
  fi

  if [[ -z "${retention_script}" || ! -f "${retention_script}" ]]; then
    info "warning: dev_release_artifact_retention.py not found in checkout; skipping release-artifacts retention"
    return 0
  fi

  local -a retention_args=(
    --artifact-root "${artifact_root}"
    --fe-live-link "${fe_root}"
    --keep-accepted "${keep_accepted}"
  )
  if [[ -n "${PANTHEON_DEV_ARTIFACT_MANIFEST_PATH:-}" ]]; then
    retention_args+=(--in-flight-manifest "${PANTHEON_DEV_ARTIFACT_MANIFEST_PATH}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_RUN_ID:-}" ]]; then
    retention_args+=(--in-flight-run-id "${PANTHEON_DEV_ARTIFACT_RUN_ID}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_ATTEMPT:-}" ]]; then
    retention_args+=(--in-flight-attempt "${PANTHEON_DEV_ARTIFACT_ATTEMPT}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_CANDIDATE_ID:-}" ]]; then
    retention_args+=(--in-flight-candidate-id "${PANTHEON_DEV_ARTIFACT_CANDIDATE_ID}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA:-${PANTHEON_DEPLOY_SHA:-}}" ]]; then
    retention_args+=(--in-flight-backend-sha "${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA:-${PANTHEON_DEPLOY_SHA:-}}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA:-${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-}}" ]]; then
    retention_args+=(--in-flight-previous-backend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA:-${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-}}")
  fi
  if [[ -n "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA:-}" ]]; then
    retention_args+=(--served-frontend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA}")
  fi
  if [[ "${PANTHEON_DEV_ARTIFACT_RETENTION_DRY_RUN:-false}" == "true" ]]; then
    retention_args+=(--dry-run)
  fi

  info "applying dev release-artifacts retention policy before root build (root=${artifact_root}, keep_accepted=${keep_accepted})"
  python3 "${retention_script}" "${retention_args[@]}"
}

protect_dev_compose_container_images_for_builder_prune() {
  if ! command -v docker >/dev/null 2>&1; then
    info "warning: skipping builder cache prune: docker command unavailable"
    return 1
  fi

  local compose_lines all_cids
  if ! compose_lines="$(docker ps -a --filter "label=com.docker.compose.project=pantheon" --format '{{.ID}}|{{.Label "com.docker.compose.service"}}|{{.Names}}' 2>/dev/null)"; then
    info "warning: skipping builder cache prune: failed to enumerate compose containers"
    return 1
  fi
  if ! all_cids="$(docker ps -a -q 2>/dev/null)"; then
    info "warning: skipping builder cache prune: failed to enumerate host containers"
    return 1
  fi
  if [[ -z "${compose_lines}" ]]; then
    info "warning: skipping builder cache prune: no compose containers found to protect"
    return 1
  fi

  declare -A active_image_ids=()
  declare -A active_protect_tags=()
  local line cid service cname image_id image_hex id12 safe_service protect_tag protected_count=0

  while IFS='|' read -r cid service cname; do
    [[ -z "${cid}" ]] && continue
    image_id="$(docker inspect --format '{{.Image}}' "${cid}" 2>/dev/null || true)"
    if [[ ! "${image_id}" =~ ^sha256:([0-9a-f]{64})$ ]]; then
      info "warning: skipping builder cache prune: cannot resolve image ID for compose container ${cid} (service=${service:-unknown}, image=${image_id:-missing})"
      return 1
    fi
    image_hex="${BASH_REMATCH[1]}"
    id12="${image_hex:0:12}"
    if ! docker image inspect "${image_id}" >/dev/null 2>&1; then
      info "warning: skipping builder cache prune: image ${image_id} for compose container ${cid} (service=${service:-unknown}) is not inspectable"
      return 1
    fi
    if [[ -z "${service}" ]]; then
      service="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "${cid}" 2>/dev/null || true)"
    fi
    safe_service="$(printf '%s' "${service:-${cname:-container}}" | tr -c 'a-zA-Z0-9_.-' '-' | sed 's/^-*//;s/-*$//')"
    [[ -n "${safe_service}" ]] || safe_service="container"
    protect_tag="pantheon-protect/${safe_service}:${id12}"
    if ! docker tag "${image_id}" "${protect_tag}" >/dev/null 2>&1; then
      info "warning: skipping builder cache prune: failed to tag ${image_id} as ${protect_tag} for container ${cid}"
      return 1
    fi
    active_image_ids["${image_id}"]=1
    active_image_ids["${image_hex}"]=1
    active_image_ids["${id12}"]=1
    active_protect_tags["${protect_tag}"]=1
    protected_count=$((protected_count + 1))
  done <<< "${compose_lines}"

  if (( protected_count == 0 )); then
    info "warning: skipping builder cache prune: zero compose container images protected"
    return 1
  fi

  local host_cid host_img host_hex
  while IFS= read -r host_cid; do
    [[ -z "${host_cid}" ]] && continue
    host_img="$(docker inspect --format '{{.Image}}' "${host_cid}" 2>/dev/null || true)"
    if [[ ! "${host_img}" =~ ^sha256:([0-9a-f]{64})$ ]]; then
      info "warning: skipping builder cache prune: cannot resolve image ID for host container ${host_cid}"
      return 1
    fi
    host_hex="${BASH_REMATCH[1]}"
    active_image_ids["${host_img}"]=1
    active_image_ids["${host_hex}"]=1
    active_image_ids["${host_hex:0:12}"]=1
  done <<< "${all_cids}"

  local protect_rows tag_ref raw_img_id norm_id full_img_id stale_removed=0
  if protect_rows="$(docker image ls --format '{{.Repository}}:{{.Tag}}|{{.ID}}' 2>/dev/null)"; then
    while IFS='|' read -r tag_ref raw_img_id; do
      [[ "${tag_ref}" == pantheon-protect/*:* ]] || continue
      [[ -n "${active_protect_tags[${tag_ref}]:-}" ]] && continue
      norm_id="${raw_img_id#sha256:}"
      full_img_id="$(docker image inspect --format '{{.Id}}' "${tag_ref}" 2>/dev/null || true)"
      if [[ -n "${active_image_ids[${raw_img_id}]:-}" || -n "${active_image_ids[${norm_id}]:-}" || -n "${active_image_ids[${norm_id:0:12}]:-}" || ( -n "${full_img_id}" && -n "${active_image_ids[${full_img_id}]:-}" ) ]]; then
        continue
      fi
      if docker image rm "${tag_ref}" >/dev/null 2>&1; then
        stale_removed=$((stale_removed + 1))
      fi
    done <<< "${protect_rows}"
  fi

  info "protected ${protected_count} compose container image(s) before builder cache prune (stale_protect_tags_removed=${stale_removed})"
  return 0
}

prune_dev_docker_storage_for_build() {
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" || "${PANTHEON_DEPLOY_COMPONENT}" != "root" ]]; then
    return
  fi

  local builder_keep_storage="${PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE:-20GB}"
  if [[ ! "${builder_keep_storage}" =~ ^[0-9]+([.][0-9]+)?([bBkKmMgGtT][bB]?|[kKmMgGtT][iI][bB])?$ ]] || [[ "${builder_keep_storage}" =~ ^0+([.][0]+)?([bBkKmMgGtT][bB]?|[kKmMgGtT][iI][bB])?$ ]]; then
    error "invalid PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE=${builder_keep_storage}; expected positive size such as 20GB (unbounded builder prune -a/-af is forbidden)"
  fi

  docker_storage_diagnostics "before prune"
  local builder_prune="${PANTHEON_DEV_DOCKER_BUILDER_PRUNE:-true}"
  local dangling_prune="${PANTHEON_DEV_DOCKER_DANGLING_IMAGE_PRUNE:-true}"
  local prune_ran=false
  if [[ "${builder_prune}" == "false" ]]; then
    info "dev Docker builder cache prune disabled before root build"
  fi
  if [[ "${dangling_prune}" == "false" ]]; then
    info "dev Docker dangling-image prune disabled before root build"
  fi
  if [[ "${builder_prune}" != "false" || "${dangling_prune}" != "false" ]]; then
    if protect_dev_compose_container_images_for_builder_prune; then
      if [[ "${builder_prune}" != "false" ]]; then
        info "bounding dev Docker build cache before root build (keep-storage=${builder_keep_storage})"
        run_bounded_docker_prune "builder cache" docker builder prune -f --keep-storage "${builder_keep_storage}"
        prune_ran=true
      fi
      if [[ "${dangling_prune}" != "false" ]]; then
        # Every root build moves the :latest tags, so the previous build's
        # images become untagged and nothing else reclaims them. Container
        # images were just tagged pantheon-protect/*, so they are not dangling;
        # rollback restores from release-artifacts tars, not from these images.
        info "removing dangling dev Docker images before root build"
        run_bounded_docker_prune "dangling images" docker image prune -f
        prune_ran=true
        if [[ "${PANTHEON_DEV_DOCKER_UNTAGGED_IMAGE_REMOVE:-true}" != "false" ]]; then
          remove_dev_untagged_unreferenced_images_for_build
        fi
      fi
    else
      info "skipped dev Docker builder cache and dangling-image prune because container image protection did not complete"
    fi
  fi

  if [[ "${PANTHEON_DEV_DOCKER_PRUNE:-false}" != "true" ]]; then
    info "dev Docker unused-image prune disabled before root build (PANTHEON_DEV_DOCKER_PRUNE=false)"
    if [[ "${prune_ran}" == "true" ]]; then
      docker_storage_diagnostics "after prune"
    fi
    return
  fi

  info "pruning dev Docker build cache and unused containers/images before root build"
  # Compose containers (including exited one-shot init containers) stay: their
  # images are the whole-stack compensation baseline and must remain in use.
  run_bounded_docker_prune "stopped containers" docker container prune -f --filter "label!=com.docker.compose.project=pantheon"
  run_bounded_docker_prune "unused images" docker image prune -af
  run_bounded_docker_prune "system cache" docker system prune -f --filter "label!=com.docker.compose.project=pantheon"
  docker_storage_diagnostics "after prune"
}

# Build cache bytes (or "unknown") via GET /system/df?type=build-cache only, so no
# image/container/volume walk can stall it; Dev has no buildx. The cap is parsed as
# binary like --keep-storage. Exit 65: daemon or builder identity unconfirmed.
# Bounded by PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS (default 45s, 1..120s).
dev_docker_builder_cache_bytes() {
  local raw_timeout="${PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS:-45}"
  if (( $# > 0 )); then
    raw_timeout="$1"
  fi
  local timeout_seconds=""
  if [[ "${raw_timeout}" =~ ^0*([1-9]|[1-9][0-9]|1[01][0-9]|120)$ ]]; then
    timeout_seconds="${BASH_REMATCH[1]}"
  else
    return 1
  fi
  if ! command -v timeout >/dev/null 2>&1; then
    return 127
  fi
  # Pipe raw bytes (variables drop NULs). A missing zero TotalSize counts as zero only
  # if complete records prove it; malformed or inconsistent usage is unknown.
  local usage="" rc=0
  usage="$(timeout --signal=TERM --kill-after=10s "${timeout_seconds}s" bash -c '
    context="$(docker context show)" || exit
    [[ -z "${BUILDX_BUILDER:-}" || "${BUILDX_BUILDER}" == "${context}" ]] || exit 65
    host="$(docker context inspect --format "{{.Endpoints.docker.Host}}")" || exit
    [[ "${host}" == unix:///* ]] || exit 65
    exec curl --fail --silent --unix-socket "${host#unix://}" "http://localhost/v1.52/system/df?type=build-cache"
  ' 2>/dev/null | python3 -c '
import json, sys
# The closed v1.52 shape, level by level (" Parents" is the upstream JSON tag).
top = {"BuildCacheUsage", "BuildCache"}
counts = ("TotalSize", "TotalCount", "ActiveCount", "Reclaimable")
record = {"ID", " Parents", "Type", "Description", "InUse", "Shared", "Size",
          "CreatedAt", "LastUsedAt", "UsageCount"}
def unique_keys(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("duplicate key")
    return d

try:
    r = json.load(sys.stdin, object_pairs_hook=unique_keys)
    u = r["BuildCacheUsage"]
    n = [u.get(k, 0) for k in counts]
    size, count, active, reclaimable = n
    details = [d for d in (u.get("Items"), r.get("BuildCache")) if d is not None]
    ok = (
        r.keys() <= top
        and u.keys() <= {*counts, "Items"}
        and all(type(v) is int and 0 <= v < 2**63 for v in n)
        and reclaimable <= size
        and active <= count
        and (count > 0 or size == 0)
        and ("TotalSize" in u or any(details) or not any(u.values()))
        and all(
            type(d) is list
            and len(d) == count
            and all(type(i) is dict and i.keys() <= record and type(i.get("Size")) is int and i["Size"] >= 0 for i in d)
            and sum(i["Size"] for i in d) == size
            for d in details
        )
    )
    print(size if ok else "unknown")
except Exception:
    print("unknown")
')" || rc=$?
  if (( rc != 0 )); then
    return "${rc}"
  fi
  printf '%s\n' "${usage}"
}

dev_docker_size_to_bytes() {
  python3 -c '
import re, sys
m = re.match(r"^([0-9.]+)\s*([kKmMgGtT]?)(?:[iI]?[bB])?$", sys.argv[1])
if not m:
    print("unknown"); raise SystemExit
units = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
print(int(float(m.group(1)) * units[m.group(2).lower()]))
' "$1"
}

# Cap the build cache after a build (root and bff). Requires protecting all compose
# container images; never uses -a/-af. Never fails the deploy, but reports a missed
# cap in the log and an ADVISORY_CHECK_RESULT line.
cap_dev_docker_builder_cache_after_build() {
  local phase="${1:-after_build}"
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" ]]; then
    return 0
  fi
  local keep="${PANTHEON_DEV_DOCKER_BUILDER_KEEP_STORAGE:-20GB}"
  local raw_timeout="${PANTHEON_DEV_DOCKER_PRUNE_TIMEOUT_SECONDS:-45}"
  local timeout_seconds="" timeout_valid=false
  local status="" reason="" flag="" before="unknown" after="unknown" cap_bytes="unknown" rc=0
  local before_rc=0 after_rc=0

  if [[ "${raw_timeout}" =~ ^0*([1-9]|[1-9][0-9]|1[01][0-9]|120)$ ]]; then
    timeout_seconds="${BASH_REMATCH[1]}"
    timeout_valid=true
  fi

  if [[ ! "${keep}" =~ ^[0-9]+([.][0-9]+)?([bBkKmMgGtT][bB]?|[kKmMgGtT][iI][bB])?$ ]] || [[ "${keep}" =~ ^0+([.][0]+)?([bBkKmMgGtT][bB]?|[kKmMgGtT][iI][bB])?$ ]]; then
    status="not_done"; reason="invalid_keep_storage"
  elif [[ "${PANTHEON_DEV_DOCKER_BUILDER_PRUNE:-true}" == "false" ]]; then
    status="not_done"; reason="builder_prune_disabled"
  elif [[ "${timeout_valid}" != "true" ]]; then
    status="not_done"; reason="invalid_timeout"
  elif ! command -v timeout >/dev/null 2>&1; then
    status="not_done"; reason="timeout_utility_unavailable"
  fi
  cap_bytes="$(dev_docker_size_to_bytes "${keep}" 2>/dev/null || echo unknown)"
  if [[ "${timeout_valid}" == "true" ]] && command -v timeout >/dev/null 2>&1; then
    before="$(dev_docker_builder_cache_bytes "${timeout_seconds}" 2>/dev/null)" || before_rc=$?
    [[ -n "${before}" ]] || before="unknown"
    if (( before_rc == 124 || before_rc == 137 )); then
      info "warning: dev_builder_cache_cap ${phase} before_read (build-cache query) timed out after ${timeout_seconds}s (status ${before_rc}); continuing with before_bytes=unknown"
    elif (( before_rc != 0 )); then
      info "warning: dev_builder_cache_cap ${phase} before_read (build-cache query) exited with status ${before_rc}; continuing with before_bytes=unknown"
    fi
  fi

  if [[ -z "${status}" ]]; then
    local help_text
    help_text="$(docker builder prune --help 2>&1 || true)"
    if grep -q -- '--reserved-space' <<<"${help_text}"; then
      flag="--reserved-space"
    elif grep -q -- '--keep-storage' <<<"${help_text}"; then
      flag="--keep-storage"
    else
      status="not_done"; reason="no_supported_cap_flag"
    fi
  fi
  if [[ -z "${status}" ]]; then
    if ! protect_dev_compose_container_images_for_builder_prune; then
      status="not_done"; reason="image_protection_incomplete"
    fi
  fi
  if [[ -z "${status}" ]]; then
    info "capping dev Docker build cache ${phase} (${flag}=${keep}, timeout=${timeout_seconds}s, before=${before}B)"
    timeout --signal=TERM --kill-after=10s "${timeout_seconds}s" docker builder prune -f "${flag}" "${keep}" || rc=$?
    if (( (before_rc == 124 || before_rc == 137) && (rc == 124 || rc == 137) )); then
      after="unknown"
      info "warning: dev_builder_cache_cap ${phase} skipping after_read after before_read and prune both timed out; reporting after_bytes=unknown"
    else
      after="$(dev_docker_builder_cache_bytes "${timeout_seconds}" 2>/dev/null)" || after_rc=$?
      [[ -n "${after}" ]] || after="unknown"
      if (( after_rc == 124 || after_rc == 137 )); then
        info "warning: dev_builder_cache_cap ${phase} after_read (build-cache query) timed out after ${timeout_seconds}s (status ${after_rc}); reporting after_bytes=unknown"
      elif (( after_rc != 0 )); then
        info "warning: dev_builder_cache_cap ${phase} after_read (build-cache query) exited with status ${after_rc}; reporting after_bytes=unknown"
      fi
    fi
    if (( rc == 124 || rc == 137 )); then
      status="not_done"; reason="prune_timeout_${timeout_seconds}s"
    elif (( rc != 0 )); then
      status="not_done"; reason="prune_exit_${rc}"
    elif [[ "${after}" == "unknown" || "${cap_bytes}" == "unknown" ]]; then
      status="not_done"; reason="cache_size_unverifiable"
    elif (( after > cap_bytes )); then
      status="not_done"; reason="still_over_cap"
    else
      status="done"
    fi
  else
    after="${before}"
  fi

  DEV_BUILDER_CACHE_CAP_STATUS="${status}"
  info "dev_builder_cache_cap phase=${phase} status=${status} reason=${reason:-none} cap=${keep} before_bytes=${before} after_bytes=${after}"
  python3 - "${status}" "${reason}" "${phase}" "${keep}" "${before}" "${after}" <<'CAP_PY' || true
import json, sys
status, reason, phase, cap, before, after = sys.argv[1:7]
print("ADVISORY_CHECK_RESULT " + json.dumps({
    "check": "docker_build_cache_cap",
    "status": "passed" if status == "done" else "failed",
    "reason": "" if status == "done" else f"{reason} cap={cap} before_bytes={before} after_bytes={after}",
    "mode": "advisory",
    "scope": "deploy_script",
    "phase": phase,
}, sort_keys=True), flush=True)
CAP_PY
  return 0
}

# One-shot compose services (restart: "no") whose profiles were not selected by
# this deploy: remove their non-running containers (e.g. a Created container
# left from an earlier attempt). Plain `docker rm` without -f so a running
# container is never removed; running/restarting states are also skipped.
# Entries: service:profile[,profile...]
DEV_ONE_SHOT_PROFILE_SERVICES=(
  "source-ingest-agora-projector:source-ingest-scheduler,workers"
)
retire_unselected_one_shot_service_containers() {
  local active_profiles=",${PANTHEON_DEV_COMPOSE_PROFILES:-},"
  local entry service profiles profile selected rows cid cstate cname
  for entry in "${DEV_ONE_SHOT_PROFILE_SERVICES[@]}"; do
    service="${entry%%:*}"
    profiles="${entry#*:}"
    selected=false
    for profile in ${profiles//,/ }; do
      [[ "${active_profiles}" == *",${profile},"* ]] && selected=true
    done
    [[ "${selected}" == "true" ]] && continue
    rows="$(docker ps -a --filter "label=com.docker.compose.project=pantheon" --filter "label=com.docker.compose.service=${service}" --format '{{.ID}}|{{.State}}|{{.Names}}' 2>/dev/null || true)"
    [[ -z "${rows}" ]] && continue
    while IFS='|' read -r cid cstate cname; do
      [[ -z "${cid}" ]] && continue
      if [[ "${cstate}" == "running" || "${cstate}" == "restarting" || "${cstate}" == "paused" ]]; then
        continue
      fi
      info "removing non-running container of unselected one-shot service ${service}: ${cname} (id=${cid}, state=${cstate})"
      docker rm "${cid}" >/dev/null 2>&1 || info "warning: failed to remove ${cname} (id=${cid})"
    done <<< "${rows}"
  done
  return 0
}

check_dev_deploy_disk_preflight() {
  if [[ "${PANTHEON_DEPLOY_ENV}" != "dev" || "${PANTHEON_DEPLOY_COMPONENT}" != "root" ]]; then
    return
  fi

  local check_path="${PANTHEON_DEV_DEPLOY_DISK_CHECK_PATH:-$(pwd)}"
  local min_free_gb="${PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB:-25}"
  local df_avail_bytes=""
  if [[ -z "${PANTHEON_DEV_DEPLOY_FREE_DISK_BYTES:-}" ]] && command -v df >/dev/null 2>&1; then
    df_avail_bytes="$(df -PB1 "${check_path}" 2>/dev/null | awk 'NR==2 {print $4}' || true)"
    [[ "${df_avail_bytes}" =~ ^[0-9]+$ ]] || df_avail_bytes=""
  fi

  python3 - "${check_path}" "${min_free_gb}" "${PANTHEON_DEV_DEPLOY_FREE_DISK_BYTES:-${df_avail_bytes}}" <<'DISK_PREFLIGHT_PY'
import os
from pathlib import Path
import re
import sys

check_path_raw, min_free_raw, avail_override_raw = sys.argv[1:4]
gib = 1024 * 1024 * 1024
text = min_free_raw.strip()
match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)?", text)
if not match:
    print(f"[remote-deploy] ERROR: invalid PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB={min_free_raw!r}", file=sys.stderr)
    raise SystemExit(1)
amount = float(match.group(1))
unit = (match.group(2) or "gb").lower()
multipliers = {
    "b": 1, "k": 1024, "kb": 1024, "kib": 1024,
    "m": 1024 * 1024, "mb": 1024 * 1024, "mib": 1024 * 1024,
    "g": gib, "gb": gib, "gib": gib,
    "t": 1024 * gib, "tb": 1024 * gib, "tib": 1024 * gib,
}
if unit not in multipliers or amount <= 0:
    print(f"[remote-deploy] ERROR: invalid PANTHEON_DEV_DEPLOY_MIN_FREE_DISK_GB={min_free_raw!r}", file=sys.stderr)
    raise SystemExit(1)
min_free_bytes = int(amount * multipliers[unit])
target = Path(check_path_raw)
if not target.exists():
    target = target.parent
resolved = target.resolve() if target.exists() else target
if avail_override_raw.strip():
    free_bytes = int(avail_override_raw.strip())
else:
    st = os.statvfs(resolved)
    free_bytes = int(st.f_bavail * st.f_frsize)
free_gb = free_bytes / gib
floor_gb = min_free_bytes / gib
if free_bytes < min_free_bytes:
    print(
        f"[remote-deploy] ERROR: insufficient disk space on deploy filesystem ({resolved}): "
        f"available={free_gb:.2f}GB ({free_bytes} bytes) is below required "
        f"floor={floor_gb:.2f}GB ({min_free_bytes} bytes); aborting deploy before docker build",
        file=sys.stderr,
    )
    raise SystemExit(1)
print(
    f"[remote-deploy] disk preflight passed on {resolved}: "
    f"available={free_gb:.2f}GB ({free_bytes} bytes) >= floor={floor_gb:.2f}GB ({min_free_bytes} bytes)"
)
DISK_PREFLIGHT_PY
}

cleanup_stale_compose_replacement_containers() {
  if ! command -v docker >/dev/null 2>&1; then
    info "docker command unavailable; skipping stale replacement container cleanup"
    return 0
  fi

  info "checking for stale Compose replacement containers (project=pantheon)"
  local raw_list
  raw_list="$(docker ps -a --filter "label=com.docker.compose.project=pantheon" --format '{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Status}}' 2>/dev/null || true)"

  if [[ -z "${raw_list}" ]]; then
    return 0
  fi

  local count=0
  while IFS=$'\t' read -r cid cname cstate cstatus; do
    [[ -z "${cid}" ]] && continue
    local clean_name="${cname#/}"

    # Never touch running or restarting containers
    if [[ "${cstate}" == "running" || "${cstate}" == "restarting" || "${cstatus}" =~ ^Up([[:space:]]|$) || "${cstatus}" =~ ^Restarting([[:space:]]|$) ]]; then
      continue
    fi

    # Detect only non-running containers with hash-prefixed pantheon names (e.g. 1234567890ab_pantheon-..., d20e73e97086_pantheon_postgres_1)
    if [[ "${clean_name}" =~ ^[0-9a-fA-F]+[-_]pantheon ]]; then
      info "removing stale Compose replacement container: ${clean_name} (id=${cid}, state=${cstate:-unknown})"
      if docker rm -f "${cid}" >/dev/null 2>&1; then
        count=$((count + 1))
      else
        info "warning: failed to remove stale container ${clean_name} (id=${cid})"
      fi
    fi
  done <<< "${raw_list}"

  if (( count > 0 )); then
    info "cleaned up ${count} stale Compose replacement container(s)"
  fi
}

# Host-side bridge token: created (mode 600) or read, exported to compose only,
# never echoed. Hindsight gets this token and nothing else; no provider key and
# no gateway token are ever passed to it.
memory_llm_bridge_env() {
  if [[ "${PANTHEON_DEV_MEMORY_LLM_BRIDGE_ENABLED:-false}" != "true" ]]; then
    printf '%s\n' "MEMORY_LLM_BRIDGE_ENABLED=false"
    return 0
  fi
  local token_file="${PANTHEON_MEMORY_LLM_BRIDGE_TOKEN_FILE:-${HOME}/.pantheon/memory-llm-bridge.token}"
  if [[ ! -s "${token_file}" ]]; then
    mkdir -p "$(dirname "${token_file}")"
    ( umask 077; python3 -c 'import secrets;print(secrets.token_urlsafe(48))' > "${token_file}" )
  fi
  chmod 600 "${token_file}"
  printf '%s\n' \
    "MEMORY_LLM_BRIDGE_ENABLED=true" \
    "MEMORY_LLM_BRIDGE_TOKEN=$(tr -d '\n' < "${token_file}")" \
    "MEMORY_LLM_BRIDGE_DAILY_BUDGET=${PANTHEON_DEV_MEMORY_LLM_BRIDGE_DAILY_BUDGET:-500}" \
    "HINDSIGHT_LLM_BRIDGE_BASE_URL=http://openclaw-gateway-adapter:8104/internal/memory-llm/v1" \
    "HINDSIGHT_LLM_PROVIDER=openai" "HINDSIGHT_LLM_MODEL=memory-index" \
    "HINDSIGHT_RETAIN_LLM_PROVIDER=openai" "HINDSIGHT_RETAIN_LLM_MODEL=memory-index" \
    "HINDSIGHT_CONSOLIDATION_LLM_PROVIDER=openai" "HINDSIGHT_CONSOLIDATION_LLM_MODEL=memory-index" \
    "HINDSIGHT_REFLECT_LLM_PROVIDER=openai" "HINDSIGHT_REFLECT_LLM_MODEL=memory-index" \
    "HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_PROVIDER=openai" "HINDSIGHT_MENTAL_MODEL_REFRESH_LLM_MODEL=memory-index"
}

with_dev_bff_runtime_env() {
  local target_sha="$1"
  local proof_flag="$2"
  shift 2
  local bridge_line
  while IFS= read -r bridge_line
  do
    export "${bridge_line}"
  done < <(memory_llm_bridge_env)
  # Preserve the caller's selection: root rollout supplies root profiles,
  # while the explicit BFF-only branch deliberately supplies an empty value.
  COMPOSE_BAKE=false \
  COMPOSE_PROFILES="${COMPOSE_PROFILES:-}" \
  GIT_SHA="${target_sha}" \
  BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  PANTHEON_ENV=dev \
  LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="${PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS}" \
  PANTHEON_CANARY_EXECUTION_ENABLED=false \
  PANTHEON_LIVE_BROKER_ENABLED=false \
  BROKER_PAPER_ENABLED=true \
  AGORA_WORKSHOP_STORE_BACKEND=postgres \
  AGORA_WORKSHOP_STORE_DSN=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon \
  AGORA_WORKSHOP_STORE_SCHEMA=agora \
  AGORA_GOVERNANCE_STORE_BACKEND=postgres \
  AGORA_GOVERNANCE_STORE_DSN=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon \
  AGORA_GOVERNANCE_STORE_SCHEMA=agora \
  AGORA_RESEARCH_STORE_BACKEND=postgres \
  AGORA_RESEARCH_STORE_DSN=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon \
  AGORA_RESEARCH_STORE_SCHEMA=agora_research \
  AGORA_TRADING_ROOM_STORE_BACKEND=postgres \
  AGORA_TRADING_ROOM_STORE_DSN=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon \
  AGORA_TRADING_ROOM_STORE_SCHEMA=agora \
  PANTHEON_BFF_CORS_ORIGINS="${PANTHEON_DEV_BFF_CORS_ORIGINS}" \
  PANTHEON_PAPER_EXPRESSION_LAYER="${PANTHEON_DEV_PAPER_EXPRESSION_LAYER}" \
  EVOLUTION_AUTO_CONSUMER_ENABLED="${PANTHEON_DEV_EVOLUTION_AUTO_CONSUMER_ENABLED:-false}" \
  EVOLUTION_READ_AUTH_TOKEN="${EVOLUTION_READ_AUTH_TOKEN:-}" \
  PANTHEON_POSTMORTEMS_JWT_SECRET="${PANTHEON_POSTMORTEMS_JWT_SECRET:-}" \
  PANTHEON_POSTMORTEMS_JWT_ISSUER="${PANTHEON_POSTMORTEMS_JWT_ISSUER:-}" \
  PANTHEON_POSTMORTEMS_JWT_AUDIENCE="${PANTHEON_POSTMORTEMS_JWT_AUDIENCE:-}" \
  POSTMORTEMS_DEFAULT_TENANT_ID="${POSTMORTEMS_DEFAULT_TENANT_ID:-}" \
  PANTHEON_L2_EXTRACTION_ENABLED="${PANTHEON_DEV_L2_EXTRACTION_ENABLED:-false}" \
  PANTHEON_L2_EXTRACTION_DAILY_CALL_CAP="${PANTHEON_DEV_L2_EXTRACTION_DAILY_CALL_CAP:-400}" \
  ALPHA_REPLICATION_CARD_ADMISSION_ENABLED="${PANTHEON_DEV_ALPHA_REPLICATION_CARD_ADMISSION_ENABLED:-false}" \
  PERSONA_EVALUATOR_PAPER_POOL_ID="${PANTHEON_DEV_PERSONA_EVALUATOR_PAPER_POOL_ID:-pool-paper-default}" \
  PERSONA_RANKING_TOKEN_FILE="${PANTHEON_DEV_PERSONA_RANKING_TOKEN_FILE:-/run/pantheon-principals/PERSONA_RANKING_TOKEN}" \
  PERSONA_ALLOCATION_TOKEN_FILE="${PANTHEON_DEV_PERSONA_ALLOCATION_TOKEN_FILE:-/run/pantheon-principals/PERSONA_ALLOCATION_TOKEN}" \
  PANTHEON_SHADOW_REPLAY_AGENT_ID="${PANTHEON_DEV_SHADOW_REPLAY_AGENT_ID:-}" \
  PANTHEON_SHADOW_REPLAY_POLICY_URL="${PANTHEON_DEV_SHADOW_REPLAY_POLICY_URL:-}" \
  PANTHEON_BFF_AUTH_STUB="${PANTHEON_DEV_BFF_AUTH_STUB}" \
  PANTHEON_BFF_AUTH_MODE="${PANTHEON_DEV_BFF_AUTH_MODE}" \
  PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED="${proof_flag}" \
  PANTHEON_BFF_JWT_SECRET="${PANTHEON_DEV_BFF_JWT_SECRET}" \
  CAPITAL_JWT_SECRET="${PANTHEON_DEV_CAPITAL_JWT_SECRET}" \
  PANTHEON_REGISTRY_JWT_SECRET="${PANTHEON_DEV_BFF_JWT_SECRET}" \
  PANTHEON_GOVERNANCE_JWT_SECRET="${PANTHEON_DEV_BFF_JWT_SECRET}" \
  PANTHEON_GOVERNANCE_JWT_ISSUER="${PANTHEON_DEV_BFF_JWT_ISSUER}" \
  PANTHEON_GOVERNANCE_JWT_AUDIENCE="${PANTHEON_DEV_BFF_JWT_AUDIENCE}" \
  PANTHEON_BFF_JWT_ISSUER="${PANTHEON_DEV_BFF_JWT_ISSUER}" \
  PANTHEON_BFF_JWT_AUDIENCE="${PANTHEON_DEV_BFF_JWT_AUDIENCE}" \
  PANTHEON_BFF_JWKS_URI="${PANTHEON_DEV_BFF_JWKS_URI}" \
  PANTHEON_BFF_OIDC_DISCOVERY_URL="${PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL}" \
  PANTHEON_BFF_OIDC_ISSUER="${PANTHEON_DEV_BFF_OIDC_ISSUER}" \
  PANTHEON_BFF_OIDC_AUDIENCE="${PANTHEON_DEV_BFF_OIDC_AUDIENCE}" \
  PANTHEON_BFF_OIDC_CLIENT_ID="${PANTHEON_DEV_BFF_OIDC_CLIENT_ID}" \
  PANTHEON_BFF_OIDC_CLIENT_SECRET="${PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID}" \
  PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_APPROVER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID}" \
  PANTHEON_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID}" \
  PANTHEON_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID}" \
  PANTHEON_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID}" \
  PANTHEON_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET}" \
  PANTHEON_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_ID:-}" \
  PANTHEON_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET:-}" \
  PANTHEON_BFF_MFA_REQUIRED="${PANTHEON_DEV_BFF_MFA_REQUIRED}" \
  PANTHEON_BFF_MFA_CLAIMS="${PANTHEON_DEV_BFF_MFA_CLAIMS}" \
  PANTHEON_BFF_MFA_VALUES="${PANTHEON_DEV_BFF_MFA_VALUES}" \
  PANTHEON_BFF_REQUIRE_EMAIL_VERIFIED="${PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED}" \
  PANTHEON_BFF_ROLE_CLAIMS="${PANTHEON_DEV_BFF_ROLE_CLAIMS}" \
  PANTHEON_BFF_ROLE_MAP="${PANTHEON_DEV_BFF_ROLE_MAP}" \
  PANTHEON_BFF_ROLE_MAP_MODE="${PANTHEON_DEV_BFF_ROLE_MAP_MODE}" \
  PANTHEON_BFF_DEFAULT_ROLE="${PANTHEON_DEV_BFF_DEFAULT_ROLE}" \
  PANTHEON_BFF_TENANT_ID="${PANTHEON_DEV_BFF_TENANT_ID}" \
  PANTHEON_BFF_ALLOWED_TENANTS="${PANTHEON_DEV_BFF_ALLOWED_TENANTS}" \
  PANTHEON_ASSISTANT_KERNEL_ENABLED="${PANTHEON_ASSISTANT_KERNEL_ENABLED}" \
  PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH="${PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH}" \
  PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH="${PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH}" \
  PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS="${PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS}" \
  PANTHEON_BFF_STUB_CAPABILITIES="${PANTHEON_BFF_STUB_CAPABILITIES}" \
  PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN}" \
  AGORA_PAPER_EXECUTION_SERVICE_TOKEN="${AGORA_PAPER_EXECUTION_SERVICE_TOKEN:-}" \
  AGORA_PAPER_EXECUTION_TOKEN_PROFILE=hosted \
  PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED}" \
  PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN="${PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN}" \
  PANTHEON_OPENCLAW_ANTHROPIC_API_KEY="${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY}" \
  PANTHEON_OPENCLAW_OPENAI_API_KEY="${PANTHEON_OPENCLAW_OPENAI_API_KEY:-}" \
  PANTHEON_OPENCLAW_OPENAI_API_KEY_2="${PANTHEON_OPENCLAW_OPENAI_API_KEY_2:-}" \
  PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID="${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID}" \
  PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2="${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2:-}" \
  PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2="${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2:-}" \
  MANAGEMENT_AI_STORE_BACKEND="${MANAGEMENT_AI_STORE_BACKEND}" \
  MANAGEMENT_AI_STORE_SCHEMA="${MANAGEMENT_AI_STORE_SCHEMA}" \
  MANAGEMENT_AI_DATABASE_URL="${MANAGEMENT_AI_DATABASE_URL}" \
  PANTHEON_MGMT_AI_ATTACH_BUCKET="${PANTHEON_MGMT_AI_ATTACH_BUCKET}" \
  PANTHEON_MGMT_AI_ATTACH_LOCATION="${PANTHEON_MGMT_AI_ATTACH_LOCATION:-asia-east1}" \
  PANTHEON_RECONCILIATION_DRIFT_API_URL="${PANTHEON_RECONCILIATION_DRIFT_API_URL:-${RECONCILIATION_DRIFT_URL:-http://reconciliation-drift-svc:8102}}" \
  RECONCILIATION_DRIFT_URL="${RECONCILIATION_DRIFT_URL:-http://reconciliation-drift-svc:8102}" \
  RECONCILIATION_DRIFT_AUTH_TOKEN="${RECONCILIATION_DRIFT_AUTH_TOKEN:-pantheon-local-reconciliation-drift-service}" \
  RECONCILIATION_DRIFT_STORE_BACKEND="${RECONCILIATION_DRIFT_STORE_BACKEND:-postgres}" \
  RECONCILIATION_DRIFT_STORE_DSN="${RECONCILIATION_DRIFT_STORE_DSN:-postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon}" \
    "$@"
}

resolve_dev_candidate_compose() {
  python3 - <<'RESOLVE_COMPOSE_PY'
import hashlib
import json
import os
import pathlib
import sys

env = os.environ
candidate_compose = env.get("PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE") or env.get("PANTHEON_DEV_ARTIFACT_COMPOSE_FILE")
if not candidate_compose and env.get("PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPONENT") in ("root", "bff"):
    # Same layout as prepare_deploy_worktree: <root>/dev-<component>, with its
    # existing remote HOME default when no worktree root is configured.
    worktree_root = env.get("PANTHEON_DEPLOY_WORKTREE_ROOT") or os.path.join(env.get("HOME", ""), "pantheon-ci-deploy", "managed-deploy-worktrees")
    candidate_compose = os.path.join(worktree_root, "dev-" + env["PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPONENT"], "docker-compose.yml")
if not candidate_compose:
    sys.exit("unable to resolve explicit candidate Compose path: missing path")

path = pathlib.Path(candidate_compose)
if not path.is_absolute() or path.is_symlink() or not path.is_file():
    sys.exit("unable to resolve explicit candidate Compose path: not regular file")

candidate_manifest_path = env.get("PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH", "")
if candidate_manifest_path and os.path.isfile(candidate_manifest_path):
    try:
        manifest_data = json.loads(pathlib.Path(candidate_manifest_path).read_bytes())
        expected_digest = manifest_data.get("candidate_compose_sha256")
        if expected_digest:
            actual_digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual_digest != expected_digest:
                sys.exit("unable to resolve explicit candidate Compose path: candidate Compose digest mismatch")
    except SystemExit:
        raise
    except Exception as exc:
        sys.exit(f"unable to resolve explicit candidate Compose path: {exc}")

print(str(path.resolve()))
RESOLVE_COMPOSE_PY
}

run_dev_artifact_driver() {
  local operation="$1"
  case "${PANTHEON_DEPLOY_ENV}:${PANTHEON_DEPLOY_COMPONENT}" in
    dev:root|dev:bff) ;;
    *) error "artifact operations are restricted to dev root/bff" ;;
  esac
  [[ "${operation}" == restore || "${operation}" == verify || "${operation}" == seal-candidate || "${operation}" == restore-final ]] \
    || error "unsupported sealed artifact operation"
  [[ "${PANTHEON_DEV_BFF_AUTH_MODE:-}" == strict && "${PANTHEON_DEV_BFF_AUTH_STUB:-}" == false ]] \
    || error "artifact operations require strict non-stub auth"
  local variable
  for variable in \
    PANTHEON_DEV_ARTIFACT_MANIFEST_PATH PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256 \
    PANTHEON_DEV_ARTIFACT_DRIVER_PATH PANTHEON_DEV_ARTIFACT_DRIVER_SHA256 \
    PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256 PANTHEON_DEV_ARTIFACT_COMPOSE_FILE \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_ID PANTHEON_DEV_ARTIFACT_RUN_ID \
    PANTHEON_DEV_ARTIFACT_ATTEMPT PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA \
    PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA \
    PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA \
    PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID; do
    [[ -n "${!variable:-}" ]] || error "sealed artifact operation requires ${variable}"
  done
  [[ "${PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD:-}" =~ ^[0-9]+$ && "${PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD}" -ge 3 ]] \
    || error "artifact operation requires the remote watchdog's private guard FD"
  [[ -z "${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-}" || "${PANTHEON_DEV_ROLLBACK_BACKEND_SHA}" == "${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}" ]] \
    || error "requested rollback SHA differs from the sealed previous backend"
  if [[ -n "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" ]]; then
    [[ "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" =~ ^[0-9a-f]{40}$ ]] \
      || error "sealed artifact operation requires valid PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"
  fi

  # Authenticate the stable driver and its sibling library before executing
  # either. Never import an unverified copy from a candidate or prior checkout.
  python3 - "${PANTHEON_DEV_ARTIFACT_DRIVER_PATH}" \
    "${PANTHEON_DEV_ARTIFACT_DRIVER_SHA256}" "${PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256}" \
    "${PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA}" <<'ARTIFACT_PY'
import hashlib
import os
import pathlib
import re
import stat
import sys

controller_root = pathlib.Path("/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts/controllers")
controller_sha = sys.argv[4]
if not re.fullmatch(r"[0-9a-f]{40}", controller_sha):
    raise SystemExit("invalid artifact controller identity")
driver = pathlib.Path(sys.argv[1])
if driver != controller_root / controller_sha / "dev_release_artifact_driver.py":
    raise SystemExit("artifact driver path differs from the pinned controller store")
expected_uid = os.geteuid()
for directory in (controller_root.parent, controller_root, driver.parent):
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or directory.resolve() != directory or
            info.st_uid != expected_uid or stat.S_IMODE(info.st_mode) != 0o700):
        raise SystemExit("artifact controller directories must be canonical owner-private 0700")
for path, expected in ((driver, sys.argv[2]), (driver.with_name("dev_release_artifacts.py"), sys.argv[3])):
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or expected == "0" * 64:
        raise SystemExit("invalid stable artifact implementation digest")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.resolve() != path or
            info.st_uid != expected_uid or stat.S_IMODE(info.st_mode) != 0o400):
        raise SystemExit("artifact implementation must be canonical owner-private 0400")
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit("stable artifact implementation digest mismatch")
ARTIFACT_PY
  local status=$?
  [[ "${status}" == 0 ]] || return "${status}"

  local compose_file="${PANTHEON_DEV_ARTIFACT_COMPOSE_FILE}"
  local runtime_sha="${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}"
  local -a candidate_args=()
  local is_final=false
  if [[ "${operation}" == restore-final || "${operation}" == seal-candidate || "${PANTHEON_DEV_ARTIFACT_TARGET:-baseline}" == final ]]; then
    is_final=true
  fi

  if [[ "${operation}" == seal-candidate ]]; then
    [[ "${PANTHEON_DEPLOY_SHA}" == "${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}" ]] \
      || { info "candidate source differs from artifact admission" >&2; return 75; }
    if [[ -n "${PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE:-}" && -f "${PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE}" && ! -L "${PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE}" ]]; then
      compose_file="${PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE}"
    else
      error "seal-candidate requires an existing non-symlink compose file"
    fi
    runtime_sha="${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}"
  elif [[ "${operation}" == restore || "${operation}" == restore-final || ( "${operation}" == verify && "${is_final}" == true ) ]]; then
    [[ "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH:-}" == /* && \
       "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256:-}" =~ ^[0-9a-f]{64}$ && \
       "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256}" != "$(printf '%064d' 0)" ]] \
      || { info "candidate operation requires the externally retained candidate image receipt" >&2; return 75; }
    candidate_args=(--candidate-image-manifest "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH}"
      --candidate-image-manifest-sha256 "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256}")
    if [[ "${is_final}" == true ]]; then
      compose_file="$(resolve_dev_candidate_compose)" || return $?
      runtime_sha="${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}"
      candidate_args+=(--target final)
      if [[ "${operation}" == restore-final ]]; then
        [[ "${PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256:-}" =~ ^[0-9a-f]{64}$ && "${PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256:-}" =~ ^[0-9a-f]{64}$ ]] \
          || { info "restore-final requires external FE manifest and dist digests" >&2; return 75; }
        candidate_args+=(--fe-manifest-sha256 "${PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256}" --fe-dist-sha256 "${PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256}")
      else
        if [[ "${PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256:-}" =~ ^[0-9a-f]{64}$ ]]; then
          candidate_args+=(--fe-manifest-sha256 "${PANTHEON_DEV_ARTIFACT_FE_MANIFEST_SHA256}")
        fi
        if [[ "${PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256:-}" =~ ^[0-9a-f]{64}$ ]]; then
          candidate_args+=(--fe-dist-sha256 "${PANTHEON_DEV_ARTIFACT_FE_DIST_SHA256}")
        fi
      fi
      if [[ -n "${PANTHEON_DEV_ARTIFACT_FE_TARGET:-}" ]]; then
        candidate_args+=(--fe-target "${PANTHEON_DEV_ARTIFACT_FE_TARGET}")
      fi
    fi
  fi

  # The trusted driver verifies the sealed manifest, identities and prior Compose bytes
  # and restores only sealed baseline values; no issuer, checkout, FE or Caddy writes.
  # auto = whole stack for a v2 baseline restore; the roundtrip passes images and keeps
  # the three-image scope. The driver enforces what is allowed.
  local artifact_scope="${PANTHEON_DEV_ARTIFACT_SCOPE:-auto}"
  [[ "${artifact_scope}" =~ ^(auto|images|stack)$ ]] || error "artifact scope must be auto, images or stack"
  # Explicit opt-in only (exact-artifact roundtrip); ordinary releases never pass the flag.
  local -a roundtrip_args=()
  [[ "${PANTHEON_DEV_ARTIFACT_ROUNDTRIP_STEADY:-}" == "true" ]] && roundtrip_args=(--roundtrip-steady)
  local -a fe_manifest_backend_args=()
  if [[ -n "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" && "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}" != "${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}" ]]; then
    fe_manifest_backend_args=(--previous-fe-manifest-backend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}")
  fi
  with_dev_bff_runtime_env "${runtime_sha}" false \
    python3 "${PANTHEON_DEV_ARTIFACT_DRIVER_PATH}" "${operation}" \
      --scope "${artifact_scope}" "${roundtrip_args[@]}" \
      --environment dev --project-id "${PANTHEON_DEPLOY_PROJECT_ID}" --vm pantheon-dev-deploy \
      --candidate-id "${PANTHEON_DEV_ARTIFACT_CANDIDATE_ID}" \
      --run-id "${PANTHEON_DEV_ARTIFACT_RUN_ID}" --attempt "${PANTHEON_DEV_ARTIFACT_ATTEMPT}" \
      --controller-sha "${PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA}" \
      --candidate-backend-sha "${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}" \
      --candidate-frontend-sha "${PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA}" \
      --previous-backend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}" \
      --previous-frontend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA}" \
      "${fe_manifest_backend_args[@]}" \
      --compose-file "${compose_file}" \
      --manifest "${PANTHEON_DEV_ARTIFACT_MANIFEST_PATH}" \
      --manifest-sha256 "${PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256}" \
      --bff-url "https://${PANTHEON_DEV_BFF_PUBLIC_HOST}" \
      --fe-url "https://${PANTHEON_DEV_FE_PUBLIC_HOST}" \
      --guard-channel-fd "${PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD}" \
      "${candidate_args[@]}"
}

validate_dev_candidate_override() {
  # Validate retained bytes each time before Compose consumes them. The path
  # cannot be selected by a caller or point into a mutable source checkout.
  python3 - "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH:-}" \
    "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256:-}" \
    "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH:-}" \
    "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_SHA256:-}" <<'CANDIDATE_PY'
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

root = Path("/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts")
env = os.environ
folder = root / ("baseline-" + env["PANTHEON_DEV_ARTIFACT_RUN_ID"] + "-" +
                 env["PANTHEON_DEV_ARTIFACT_ATTEMPT"] + "-" + env["PANTHEON_DEV_ARTIFACT_CANDIDATE_ID"])
for directory in (root, folder):
    info = directory.lstat()
    if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode) or
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
        raise SystemExit("candidate artifact directory is not owner-private")
documents = []
for name, path, expected in (("candidate-images.json", sys.argv[1], sys.argv[2]),
                             ("candidate-images.override.json", sys.argv[3], sys.argv[4])):
    if Path(path) != folder / name or not re.fullmatch(r"[0-9a-f]{64}", expected) or expected == "0" * 64:
        raise SystemExit("candidate artifact path or digest differs from admission")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SystemExit("candidate artifact is not an owner-private regular file")
        raw = stream.read(65537)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected:
        raise SystemExit("candidate artifact byte seal mismatch")
    documents.append(json.loads(raw))
record, override = documents
services = ("operator-bff", "agora-interaction-worker", "loop-run-projector-scheduler")
if set(record["services"]) != set(services) or record["image_override_sha256"] != sys.argv[4]:
    raise SystemExit("candidate service/override admission mismatch")
expected_override = {"services": {service: {"image": record["services"][service]["image_id"],
                                           "pull_policy": "never"} for service in services}}
expected_override["services"]["operator-bff"]["environment"] = {
    "BFF_IMAGE_DIGEST": record["services"]["operator-bff"]["image_id"]}
if override != expected_override or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", row["image"])
                                        for row in override["services"].values()):
    raise SystemExit("candidate override must use only the three sealed image IDs")
CANDIDATE_PY
}

await_dev_candidate_receipt_ack() {
  python3 - "${PANTHEON_DEV_ARTIFACT_RECEIPT_ACK_FD:-}" \
    "${PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD:-}" \
    "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256}" <<'ACK_PY'
import fcntl
import os
import re
import select
import stat
import sys
import time

def fail():
    raise SystemExit("candidate receipt ACK/guard failed closed")

try:
    ack_fd, guard_fd = (int(value) for value in sys.argv[1:3])
    if ack_fd == guard_fd or min(ack_fd, guard_fd) < 3:
        fail()
    for fd in (ack_fd, guard_fd):
        info = os.fstat(fd)
        if (not stat.S_ISFIFO(info.st_mode) or
                fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY):
            fail()
        os.set_blocking(fd, False)
    if not re.fullmatch(r"[0-9a-f]{64}", sys.argv[3]):
        fail()
    expected = sys.argv[3].encode() + b"\n"
    started = last_pulse = time.monotonic()
    pulse_seen = False
    ack = b""
    while True:
        # Drain before success, including EOF after queued data. The watchdog
        # alone owns both writers; inherited FD numbers are never authority.
        for fd in (guard_fd, ack_fd):
            count = 0
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    break
                if not chunk:
                    fail()
                count += len(chunk)
                if count > 4096:
                    fail()
                if fd == guard_fd:
                    pulse_seen = True
                    last_pulse = time.monotonic()
                else:
                    ack += chunk
                    if len(ack) > 65 or not expected.startswith(ack):
                        fail()
        now = time.monotonic()
        if now - started >= 60 or now - last_pulse >= 10:
            fail()
        if ack == expected and pulse_seen:
            break
        select.select([guard_fd, ack_fd], [], [], min(.1, 60 - (now - started), 10 - (now - last_pulse)))
except (ValueError, OSError):
    fail()
ACK_PY
}

seal_dev_candidate_images() {
  # A source build is not rollback evidence. Publish the actual producer result,
  # then wait until the runner has durably retained those exact bytes.
  DEV_CANDIDATE_RECEIPT_ACKED=false
  local result fields
  result="$(run_dev_artifact_driver seal-candidate)" || return $?
  fields="$(python3 - "${result}" <<'SEAL_PY'
import json
import re
import sys

def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SystemExit("duplicate candidate producer field")
        result[key] = value
    return result

if len(sys.argv[1]) > 60000 or "\n" in sys.argv[1]:
    raise SystemExit("candidate producer output is not one bounded JSON line")
result = json.loads(sys.argv[1], object_pairs_hook=unique)
keys = ("candidate_image_manifest_path", "candidate_image_manifest_sha256",
        "candidate_image_override_path", "candidate_image_override_sha256")
if set(result) != set(keys) | {"candidate_image_manifest"}:
    raise SystemExit("candidate producer result schema mismatch")
for key in keys:
    value = result[key]
    if not isinstance(value, str) or any(c in value for c in "\r\n\t"):
        raise SystemExit("invalid candidate producer field")
    if key.endswith("sha256") and not re.fullmatch(r"[0-9a-f]{64}", value):
        raise SystemExit("invalid candidate producer digest")
    print(value)
SEAL_PY
)" || return $?
  local -a admitted
  mapfile -t admitted <<<"${fields}"
  export PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_PATH="${admitted[0]}"
  export PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256="${admitted[1]}"
  export PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH="${admitted[2]}"
  export PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_SHA256="${admitted[3]}"
  validate_dev_candidate_override || return $?
  printf 'PANTHEON_ARTIFACT_CANDIDATE_SEAL_V1 %s\n' "${result}"
  await_dev_candidate_receipt_ack || return $?
  DEV_CANDIDATE_RECEIPT_ACKED=true
}

run_dev_candidate_compose() {
  [[ "${DEV_CANDIDATE_RECEIPT_ACKED:-false}" == true ]] \
    || { info "candidate mutation requires the runner's durable receipt ACK" >&2; return 75; }
  validate_dev_candidate_override || return $?
  docker compose -p pantheon -f docker-compose.yml \
    -f "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH}" "$@"
}

# Steady services (restart policy unless-stopped/always, non one-off) that run
# before a root rollout. A failed rollout's compensation must put each of them
# back to running on the same image, or report them as incomplete by name; a
# stopped steady service (e.g. source-ingest-scheduler) is never a success.
STEADY_SERVICE_FORMAT='{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.oneoff"}}|{{.HostConfig.RestartPolicy.Name}}|{{.State.Status}}|{{.Image}}|{{.Id}}'

steady_service_rows() {
  local id
  for id in $(docker ps -a -q --filter label=com.docker.compose.project=pantheon 2>/dev/null); do
    docker inspect --format "${STEADY_SERVICE_FORMAT}" "${id}" 2>/dev/null || true
  done
}

# Steady set = unless-stopped/always services of the selected profiles, derived from
# docker-compose.yml, never from what is running.
expected_steady_services() {
  env COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-}" \
    ${SOURCE_INGEST_CONTROLLER_RESTART_POLICY:+SOURCE_INGEST_CONTROLLER_RESTART_POLICY="${SOURCE_INGEST_CONTROLLER_RESTART_POLICY}"} \
    docker compose -p pantheon -f docker-compose.yml config --format json 2>/dev/null \
    | python3 -c '
import json, sys
services = json.load(sys.stdin).get("services") or {}
for name in sorted(services):
    if str(services[name].get("restart") or "no") in ("unless-stopped", "always"):
        print(name)
'
}

# Baseline file: "service|image" for every expected steady service. A service
# that was not running at capture is recorded with an empty image so a later
# check still requires it running (it is not silently absent from the baseline).
# Fails closed when the expected set cannot be derived.
capture_steady_service_baseline() {
  local out="$1" expected
  expected="$(expected_steady_services)" || expected=""
  [[ -n "${expected}" ]] || { info "unable to derive the expected steady service set from docker-compose.yml" >&2; return 1; }
  steady_service_rows | EXPECTED_STEADY="${expected}" python3 -c '
import os, sys
seen = {}
for line in sys.stdin:
    parts = line.rstrip("\n").split("|")
    if len(parts) != 6:
        continue
    service, oneoff, restart, state, image, _cid = parts
    if service and oneoff != "True" and restart in ("unless-stopped", "always") and state == "running":
        seen[service] = image
for service in os.environ["EXPECTED_STEADY"].split():
    seen.setdefault(service, "")
for service, image in sorted(seen.items()):
    print(service + "|" + image)
' > "${out}"
}

# Prints "service|container_id|problem" for each baseline steady service that is
# not running on its baseline image. problem is stopped (image matches, can be
# started), or missing/ambiguous/image-mismatch (needs a recreate).
steady_service_problems() {
  local baseline="$1"
  steady_service_rows | python3 -c '
import sys
expected = {}
for line in open(sys.argv[1]):
    service, _, image = line.rstrip("\n").partition("|")
    if service:
        expected[service] = image
live = {}
for line in sys.stdin:
    parts = line.rstrip("\n").split("|")
    if len(parts) == 6 and parts[1] != "True":
        live.setdefault(parts[0], []).append(parts)
for service, image in sorted(expected.items()):
    rows = live.get(service, [])
    if len(rows) != 1:
        print(service + "||" + ("missing" if not rows else "ambiguous"))
        continue
    _s, _o, _r, state, current, cid = rows[0]
    if image and current != image:
        print(service + "|" + cid + "|image-mismatch")
    elif state != "running":
        print(service + "|" + cid + "|stopped")
' "${baseline}"
}

# Recreate a steady service on its baseline image ID, re-pointing a Compose tag the
# candidate rebuilt, without building. Prints the reason and returns 1 on failure.
recreate_steady_service_on_baseline_image() {
  local service="$1" image_id="$2" ref
  [[ -n "${image_id}" ]] || { echo "no baseline image recorded"; return 1; }
  docker image inspect "${image_id}" >/dev/null 2>&1 || { echo "baseline image ${image_id} is not retained"; return 1; }
  # Keep config stderr in memory; redact before truncation so a clipped secret
  # cannot escape redaction. Never print resolved config (it contains secrets).
  ref="$(SERVICE="${service}" python3 - <<'COMPOSE_REF_PY'
import json
import os
import re
import subprocess
import sys

result = subprocess.run(
    ["docker", "compose", "-p", "pantheon", "-f", "docker-compose.yml",
     "--profile", "*", "config", "--format", "json"],
    capture_output=True, text=True, errors="replace")
ref = ""
if result.returncode == 0:
    try:
        ref = (json.loads(result.stdout).get("services") or {}).get(os.environ["SERVICE"], {}).get("image") or ""
    except (ValueError, AttributeError, TypeError):
        pass
if isinstance(ref, str) and ref:
    print(ref)
    sys.exit(0)
stderr = result.stderr
secret_name = r"(?:[\w-]*(?:token|secret|password|passwd|api[_-]?key|credential|authorization|private[_-]?key)[\w-]*)"
for name, value in os.environ.items():
    if value and re.fullmatch(secret_name, name, re.I):
        stderr = stderr.replace(value, "[REDACTED]")
stderr = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", stderr)
stderr = re.sub(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?", "[REDACTED_JWT]", stderr)
stderr = re.sub(r"(://)[^\s/@]+@", r"\1[REDACTED]@", stderr)
stderr = re.sub(r"(?i)(\b" + secret_name + r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
                r"\1[REDACTED]", stderr)
excerpt = " ".join(stderr.split())[:300]
print(f"compose image reference for {os.environ['SERVICE']} is unavailable "
      f"(compose config exit status={result.returncode}; stderr={excerpt})")
sys.exit(1)
COMPOSE_REF_PY
)" || { printf '%s\n' "${ref}"; return 1; }
  docker tag "${image_id}" "${ref}" >/dev/null 2>&1 || { echo "could not re-point ${ref} at the baseline image"; return 1; }
  docker compose -p pantheon -f docker-compose.yml --profile '*' \
    up -d --no-deps --force-recreate --no-build "${service}" >/dev/null 2>&1 \
    || { echo "recreate on the baseline image failed"; return 1; }
}

# DEV-COMPENSATION-RETAG-BASELINE-20261208:
# Per-run "service|reference|image_id" map in the release-artifacts baseline folder,
# readable by a separate compensation process. Never prints resolved Compose config.
dev_compose_image_refs_file() {
  [[ -n "${PANTHEON_DEV_ARTIFACT_RUN_ID:-}" && -n "${PANTHEON_DEV_ARTIFACT_ATTEMPT:-}" && -n "${PANTHEON_DEV_ARTIFACT_CANDIDATE_ID:-}" ]] || return 1
  printf '%s/baseline-%s-%s-%s/compose-image-refs.txt\n' \
    "${PANTHEON_DEV_ARTIFACT_ROOT:-/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts}" \
    "${PANTHEON_DEV_ARTIFACT_RUN_ID}" "${PANTHEON_DEV_ARTIFACT_ATTEMPT}" "${PANTHEON_DEV_ARTIFACT_CANDIDATE_ID}"
}

record_dev_compose_image_refs() {
  local baseline="${1:-}" out compose_json
  out="$(dev_compose_image_refs_file)" || { info "compose image reference map not recorded: no artifact identity"; return 0; }
  [[ -n "${baseline}" && -s "${baseline}" && -d "$(dirname "${out}")" ]] \
    || { info "compose image reference map not recorded: no steady baseline or baseline folder"; return 0; }
  # Compose output stays in memory; only service|reference|image_id leave python.
  compose_json="$(docker compose -p pantheon -f docker-compose.yml --profile '*' config --format json 2>/dev/null)" || compose_json=""
  [[ -n "${compose_json}" ]] || { info "compose image reference map not recorded: compose config unavailable"; return 0; }
  local tmp="${out}.tmp.$$" service image_id ref protect map="" refs_by_service
  # One python call; compose JSON goes through stdin (not argv/environ: it exceeds
  # MAX_ARG_STRLEN and would expose resolved config in the child environment).
  refs_by_service="$(printf '%s' "${compose_json}" | python3 -c '
import json, re, sys
services = json.load(sys.stdin).get("services") or {}
for name in sys.argv[1:]:
    row = services.get(name)
    if isinstance(row, dict):
        ref = row.get("image") or "pantheon-" + name + ":latest"
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:-]*", ref) and "@" not in ref:
            print(name + "|" + ref)
' $(cut -d'|' -f1 "${baseline}" | grep -E '^[A-Za-z0-9][A-Za-z0-9._-]*$' | sort -u) 2>/dev/null)" || refs_by_service=""
  while IFS='|' read -r service image_id; do
    [[ -n "${service}" ]] || continue
    if [[ -z "${image_id}" ]]; then
      # No container runs it: fall back to the retained pantheon-protect tag.
      protect="$(docker image ls --filter "reference=pantheon-protect/${service}" --format '{{.ID}}' 2>/dev/null | sed -n '1p')" || protect=""
      [[ -z "${protect}" ]] || image_id="$(docker image inspect --format '{{.Id}}' "${protect}" 2>/dev/null)" || image_id=""
    fi
    ref="$(awk -F'|' -v s="${service}" '$1==s{print $2; exit}' <<< "${refs_by_service}")"
    [[ -n "${ref}" && "${image_id}" =~ ^sha256:[0-9a-f]{64}$ ]] || continue
    map+="${service}|${ref}|${image_id}"$'\n'
  done < "${baseline}"
  [[ -n "${map}" ]] || { info "compose image reference map not recorded: no resolvable reference"; return 0; }
  ( umask 077; printf '%s' "${map}" > "${tmp}" && mv -f "${tmp}" "${out}" ) \
    || { rm -f "${tmp}"; info "compose image reference map write failed"; return 0; }
  info "recorded $(wc -l < "${out}") compose image references for compensation"
}

# Re-points every recorded reference at its recorded image ID. Only moves tags:
# nothing is removed here; the candidate images lose their tag and the next
# Root's untagged-image cleanup reclaims them. Names unrecoverable references.
repoint_dev_compose_image_refs() {
  local file service ref image_id current old_short detail="" count=0
  file="$(dev_compose_image_refs_file)" || return 0
  [[ -f "${file}" && ! -L "${file}" ]] || { info "compensation: no compose image reference map recorded; tags not re-pointed"; return 0; }
  while IFS='|' read -r service ref image_id; do
    [[ -n "${service}" && -n "${ref}" && -n "${image_id}" ]] || continue
    current="$(docker image inspect --format '{{.Id}}' "${ref}" 2>/dev/null)" || current=""
    [[ "${current}" != "${image_id}" ]] || continue
    if ! docker image inspect "${image_id}" >/dev/null 2>&1; then
      detail+="${detail:+;}${service}|${ref}|recorded image ${image_id:7:12} is not retained"
    elif docker tag "${image_id}" "${ref}" >/dev/null 2>&1; then
      count=$((count + 1))
      old_short="${current:7:12}"; old_short="${old_short:-no-tag}"
      info "compensation: re-pointed ${ref} from ${old_short} to ${image_id:7:12}"
    else
      detail+="${detail:+;}${service}|${ref}|could not re-point"
    fi
  done < "${file}"
  info "compensation: re-pointed ${count} compose image references"
  [[ -z "${detail}" ]] && return 0
  info "compose_image_retag_incomplete: ${detail}" >&2
  return 1
}

verify_steady_services_restored() {
  local baseline="${1:-}" problems line service cid problem attempt
  [[ -n "${baseline}" && -s "${baseline}" ]] || { info "no steady service baseline recorded; steady services not verified"; return 0; }
  problems="$(steady_service_problems "${baseline}")"
  if grep -q '|stopped$' <<<"${problems}"; then
    while IFS='|' read -r service cid problem; do
      [[ "${problem}" == stopped ]] || continue
      info "compensation: starting stopped steady service ${service} on its baseline image"
      docker start "${cid}" >/dev/null 2>&1 || true
    done <<<"${problems}"
    for attempt in $(seq 1 "${PANTHEON_STEADY_RESTORE_WAIT_SECONDS:-15}"); do
      problems="$(steady_service_problems "${baseline}")"
      [[ -z "${problems}" ]] && break
      sleep 1
    done
    problems="$(steady_service_problems "${baseline}")"
  fi
  [[ -z "${problems}" ]] && return 0
  # A service on a non-baseline image (or gone) is recreated on its baseline image.
  local base_image reason detail="" restored_any=false
  declare -A restore_failure=()
  while IFS='|' read -r service cid problem; do
    [[ "${problem}" == image-mismatch || "${problem}" == missing ]] || continue
    base_image="$(awk -F'|' -v s="${service}" '$1 == s { print $2; exit }' "${baseline}")"
    info "compensation: recreating steady service ${service} on its baseline image"
    if reason="$(recreate_steady_service_on_baseline_image "${service}" "${base_image}")"; then
      restored_any=true
    else
      restore_failure["${service}"]="${reason}"
    fi
  done <<<"${problems}"
  if [[ "${restored_any}" == true ]]; then
    for attempt in $(seq 1 "${PANTHEON_STEADY_RESTORE_WAIT_SECONDS:-15}"); do
      problems="$(steady_service_problems "${baseline}")"
      [[ -z "${problems}" ]] && break
      sleep 1
    done
    problems="$(steady_service_problems "${baseline}")"
    [[ -z "${problems}" ]] && return 0
  fi
  local names
  names="$(cut -d'|' -f1 <<<"${problems}" | paste -sd, -)"
  while IFS='|' read -r service cid problem; do
    [[ -n "${service}" ]] || continue
    detail+="${detail:+;}${service}|${cid}|${problem}"
    [[ -z "${restore_failure[${service}]:-}" ]] || detail+="|restore: ${restore_failure[${service}]}"
  done <<<"${problems}"
  info "steady_service_compensation_incomplete: ${names} (${detail})" >&2
  return 1
}

# Advisory functional check (DEV-DEPLOY-FUNCTIONAL-CHECKS-ADVISORY-20261117).
# Runs the check, prints one ADVISORY_CHECK_RESULT line with the real result for
# the workflow to collect, and returns 0 so a failed functional check neither
# rolls back nor makes the lease guard quarantine the lease.
run_dev_advisory_check() {
  local check="$1" rollback_stage="$2" rc=0
  shift 2
  "$@" || rc=$?
  python3 - "${check}" "${rc}" <<'ADVISORY_PY' || true
import json, sys
check, rc = sys.argv[1], int(sys.argv[2])
print("ADVISORY_CHECK_RESULT " + json.dumps({
    "check": check,
    "status": "passed" if rc == 0 else "failed",
    "reason": "" if rc == 0 else f"exit_{rc}",
    "mode": "advisory",
    "scope": "deploy_script",
}, sort_keys=True), flush=True)
ADVISORY_PY
  if (( rc != 0 )); then
    info "advisory check ${check} failed (exit ${rc}); recorded, deploy continues"
  fi
  return 0
}

# Fixed map from a post-up stage to the service(s) that stage acts on. Every
# stage name passed to rollback_dev_bff_on_failure/run_dev_advisory_check must
# appear here (enforced by the diagnostics contract test); "none" is explicit.
post_up_stage_services() {
  case "$1" in
    shared_model_pool) echo "openclaw-gateway" ;;
    projector_recreate) echo "loop-run-projector-scheduler" ;;
    projection_bootstrap) echo "postgres" ;;
    paper_principal_issuer) echo "dev-paper-principal-issuer" ;;
    bff_recreate|bff_lifecycle_readiness|bff_source_sha|bff_auth_gate|ppl_alloc_009_proof_gate) echo "operator-bff" ;;
    source_refresh_readback) echo "source-ingest" ;;
    steady_service_baseline|candidate_image_seal|source_refresh_active_symbols|docker_compose_up|retire_dormant_profiles|caddy_ingress|exact_component_deployment|bff_exact_component_deployment|evolution_daily_sweep|paper_fleet|trade_journey_residual) echo "" ;;
    *) echo "" ;;
  esac
}

# Append (deduplicated, after names the stack check already set) the stage's
# service(s) plus every pantheon service container that since this deploy began
# is unhealthy, restarting, OOM-killed, exited non-zero or restarted. Reads only
# the state fields the named dump already reads; never env or config.
add_post_up_failed_components() {
  local stage="$1" svc id line name seen existing
  declare -ga DEV_FAILED_COMPONENTS
  local -a candidates=()
  for svc in $(post_up_stage_services "$stage"); do candidates+=("$svc"); done
  local began="${DEV_DEPLOY_BEGAN_AT:-}"
  if [[ -n "$began" ]]; then
    while read -r id name; do
      [[ -n "$id" && -n "$name" ]] || continue
      line="$(docker inspect --format \
        'status={{.State.Status}} restart_count={{.RestartCount}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}not_configured{{end}} exit_code={{.State.ExitCode}} oom_killed={{.State.OOMKilled}} started_at={{.State.StartedAt}} finished_at={{.State.FinishedAt}}' \
        "$id" 2>/dev/null || true)"
      [[ -n "$line" ]] || continue
      python3 -c '
import re, sys
line, began = sys.argv[1], sys.argv[2]
f = dict(p.split("=", 1) for p in line.split() if "=" in p)
touched = max(f.get("started_at", "")[:19], f.get("finished_at", "")[:19])
bad = (f.get("status") == "restarting" or f.get("health") == "unhealthy"
       or f.get("oom_killed") == "true" or int(f.get("restart_count") or 0) > 0
       or (f.get("status") == "exited" and f.get("exit_code") not in ("0", "", None)))
sys.exit(0 if bad and touched >= began[:19] else 1)
' "$line" "$began" 2>/dev/null && candidates+=("$name")
    done < <(docker ps -a --filter label=com.docker.compose.project=pantheon \
      --format '{{.ID}} {{.Label "com.docker.compose.service"}}' 2>/dev/null || true)
  fi
  for svc in "${candidates[@]}"; do
    seen=false
    for existing in "${DEV_FAILED_COMPONENTS[@]}"; do
      [[ "$existing" == "$svc" ]] && seen=true
    done
    [[ "$seen" == true ]] || DEV_FAILED_COMPONENTS+=("$svc")
  done
  return 0
}

rollback_dev_bff_on_failure() {
  local failed_stage="$1"
  add_post_up_failed_components "$failed_stage" || true
  dump_dev_root_failure_diagnostics
  info "post-up failure at ${failed_stage}; attempting sealed exact-artifact BFF restore"
  # A rebuild may change image bytes without changing source SHA. Always let
  # the same trusted driver verify/restore the retained images, even for a
  # same-source candidate. Missing artifacts/guard/digests fail closed; never
  # checkout owner-mounted source or fall back to a source rebuild.
  if [[ "${DEV_CANDIDATE_RECEIPT_ACKED:-false}" != true ]]; then
    # No image switch was admitted. Verify the original baseline only; a local
    # producer file without a runner ACK is not authority to compensate.
    run_dev_artifact_driver verify || info "unchanged baseline verification failed"
  elif run_dev_artifact_driver restore; then
    if verify_steady_services_restored "${DEV_STEADY_SERVICE_BASELINE_FILE:-}"; then
      info "automatic BFF exact-artifact restore verified"
    else
      info "automatic BFF exact-artifact restore INCOMPLETE: baseline steady services are not running on their baseline image"
    fi
  else
    info "automatic BFF exact-artifact restore failed; no source-build fallback"
  fi
  # Tags only: put every Compose reference back on its recorded baseline image.
  repoint_dev_compose_image_refs || true
  # Successful compensation does not turn the original failed rollout green.
  exit 1
}

prepare_dev_paper_principals() {
  # Runs inside the existing exact-pair lease, after the candidate checkout and
  # before any replacement. Signing material stays on the approved deploy path.
  # No token output is logged or uploaded; only a private short-lived env file.
  local principal_dir principal_env principal_rc=0
  DEV_PAPER_PRINCIPALS_SUPPORTED=false
  DEV_PAPER_ISSUER_BUILD_TARGETS=()
  # An exact predecessor must remain restorable by a newer controller. Older
  # source cannot consume this grant and must not receive manufactured authority.
  if [[ ! -f scripts/issue_dev_paper_principals.py ]]; then
    # The FE/BFF rollback lane preserves upgraded owners. A full root downgrade
    # could interpret persisted scoped decisions with old scope-less consumers.
    # The fixed consumer volume is a conservative durable adoption floor, even
    # after containers are replaced or the grant itself is withdrawn.
    if [[ "${PANTHEON_DEPLOY_COMPONENT:-}" == root ]] && \
        docker volume inspect pantheon_dev-paper-governance-tokens >/dev/null 2>&1; then
      info "refusing scope-less owner downgrade; restore exact prior FE/BFF with component=bff"
      return 1
    fi
    info "exact target predates dev paper principals; preserving predecessor contract"
    return 0
  fi
  if [[ "${PANTHEON_DEPLOY_COMPONENT}" == bff && "${PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED}" == true ]]; then
    # First adoption changes owner contracts and mounts: BFF-only is insufficient.
    local owner owner_id
    for owner in governance registry deployment runtime-manager deployment-outbox-consumer persona-evaluator-agent paper-signal-producer paper-fleet-reconciler; do
      owner_id="$(docker compose -p pantheon -f docker-compose.yml ps -q "${owner}")"
      [[ -n "${owner_id}" ]] || { info "paper principal adoption requires root deploy"; return 1; }
      docker inspect "${owner_id}" | python3 -c '
import json,sys
c=json.load(sys.stdin)[0]
mounted=any(m.get("Destination")=="/run/pantheon-principals" and not m.get("RW") for m in c.get("Mounts",[]))
configured=any("_TOKEN_FILE=/run/pantheon-principals/" in e for e in c["Config"].get("Env",[]))
sys.exit(0 if mounted and configured else 1)
' || { info "paper principal adoption requires root deploy"; return 1; }
    done
  fi
  principal_dir="$(mktemp -d /tmp/pantheon-dev-principals.XXXXXX)"
  principal_env="${principal_dir}/principals.env"
  PANTHEON_ENV=dev python3 scripts/issue_dev_paper_principals.py \
    --output-env "${principal_env}" || principal_rc=$?
  if [[ "${principal_rc}" -eq 0 ]]; then
    # shellcheck disable=SC1090
    source "${principal_env}" || principal_rc=$?
  fi
  # Exact targets were just created in this private directory, never the repo.
  if [[ -f "${principal_env}" ]]; then rm -- "${principal_env}"; fi
  rmdir -- "${principal_dir}"
  if [[ "${principal_rc}" -eq 0 ]]; then
    if [[ "${PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED}" == true ]]; then
      DEV_PAPER_PRINCIPALS_SUPPORTED=true
      DEV_PAPER_ISSUER_BUILD_TARGETS=(dev-paper-principal-issuer)
    else
      # A withdrawn grant must not leave the old immutable container env
      # renewing forever. Stop the fixed issuer, then revoke its exact files.
      # Governance reads the shared grant marker on every approval admission.
      # This revokes access, not already committed business ApprovalDecisions.
      COMPOSE_PROFILES=dev-paper-principals docker compose -p pantheon -f docker-compose.yml \
        build dev-paper-principal-issuer || return 1
      COMPOSE_PROFILES=dev-paper-principals docker compose -p pantheon -f docker-compose.yml \
        stop dev-paper-principal-issuer || return 1
      COMPOSE_PROFILES=dev-paper-principals docker compose -p pantheon -f docker-compose.yml \
        run --rm --no-deps dev-paper-principal-issuer --revoke || return 1
    fi
  fi
  return "${principal_rc}"
}

start_dev_paper_principal_issuer() {
  [[ "${DEV_PAPER_PRINCIPALS_SUPPORTED:-false}" == true ]] || return 0
  COMPOSE_PROFILES=dev-paper-principals docker compose -p pantheon -f docker-compose.yml \
    up -d --no-deps --wait --wait-timeout 60 dev-paper-principal-issuer || return 1
  local issuer_id issuer_sha
  issuer_id="$(docker compose -p pantheon -f docker-compose.yml ps -q dev-paper-principal-issuer)"
  issuer_sha="$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${issuer_id}")"
  [[ "${issuer_sha}" == "${PANTHEON_DEPLOY_SHA}" ]] || { info "issuer exact source identity mismatch"; return 1; }
}

# The FE restore-sealed action exits before the FE controller's own expected
# HEAD and tracked-clean checks, so apply the same semantics here: the script
# and the helpers it resolves relative to its checkout must be tracked, clean,
# and at the admitted FE controller commit (never the FE candidate or BE SHA).
verify_fe_controller_checkout() {
  local script="$1" expected="$2" operation="$3"
  if [[ -z "${expected}" ]]; then
    [[ "${operation}" != restore-final ]] || error "admitted FE controller SHA is required for restore-final"
    return 0
  fi
  [[ "${expected}" =~ ^[0-9a-f]{40}$ ]] || error "admitted FE controller SHA is invalid"
  local root head helper
  root="$(git -C "$(dirname "${script}")" rev-parse --show-toplevel 2>/dev/null)" \
    || error "FE deploy script is not inside a git checkout: ${script}"
  [[ "$(readlink -f "${script}")" == "${root}/scripts/deploy-dev-vm.sh" ]] \
    || error "FE deploy script is not the checkout's scripts/deploy-dev-vm.sh"
  head="$(git -C "${root}" rev-parse HEAD 2>/dev/null)" || error "FE controller checkout HEAD unreadable"
  [[ "${head}" == "${expected}" ]] \
    || error "FE controller checkout HEAD ${head} differs from admitted controller ${expected}"
  for helper in scripts/deploy-dev-vm.sh scripts/atomic-symlink-cas.py scripts/atomic-release-manifest.py; do
    git -C "${root}" ls-files --error-unmatch -- "${helper}" >/dev/null 2>&1 \
      || error "FE controller helper is not tracked at the admitted commit: ${helper}"
    [[ -f "${root}/${helper}" && ! -L "${root}/${helper}" ]] \
      || error "FE controller helper missing or unsafe: ${helper}"
    git -C "${root}" diff --quiet HEAD -- "${helper}" \
      || error "FE controller helper differs from admitted commit: ${helper}"
  done
}

# Validate the provisioned Node 22 runtime required by the FE owner script
# across bare SSH. Requires explicit PANTHEON_DEV_FE_NODE_BIN_DIR.
validate_fe_node_runtime() {
  local bin_dir="${PANTHEON_DEV_FE_NODE_BIN_DIR:-}"

  if [[ -z "${bin_dir}" || ! -d "${bin_dir}" ]]; then
    error "FE owner Node runtime missing or unsafe: PANTHEON_DEV_FE_NODE_BIN_DIR must point to a valid directory"
  fi

  local node_bin="${bin_dir}/node"
  if [[ ! -f "${node_bin}" || ! -x "${node_bin}" ]]; then
    error "FE owner Node runtime missing or unsafe: '${node_bin}' is not executable"
  fi

  local node_version
  node_version="$("${node_bin}" -v 2>/dev/null || true)"
  if [[ ! "${node_version}" =~ ^v22\. ]]; then
    error "FE owner Node runtime missing or unsafe: '${node_bin}' returned invalid version '${node_version}' (expected v22.*)"
  fi
}

# Explicit external compensation exits before snapshots, worktree preparation,
# principal issuance/revocation, build, cleanup, owner rollout or ingress writes.
if [[ "${PANTHEON_DEV_ARTIFACT_RESTORE:-false}" == true || "${PANTHEON_DEV_ARTIFACT_VERIFY:-false}" == true ]]; then
  [[ "${PANTHEON_DEPLOY_ENV}:${PANTHEON_DEPLOY_COMPONENT}" == dev:bff ]] \
    || error "external artifact restore requires dev:bff"
  expected_sha="${PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA:-}"
  [[ "${PANTHEON_DEV_ARTIFACT_TARGET:-baseline}" != "final" ]] || expected_sha="${PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA:-}"
  [[ "${PANTHEON_DEPLOY_SHA}" == "${expected_sha}" ]] || error "external artifact restore target differs from admitted backend"
  [[ "${PANTHEON_DEV_ARTIFACT_RESTORE:-false}" != true || "${PANTHEON_DEV_ARTIFACT_VERIFY:-false}" != true ]] || error "artifact modes are mutually exclusive"
  artifact_operation=verify
  [[ "${PANTHEON_DEV_ARTIFACT_RESTORE:-false}" != true ]] || artifact_operation=restore
  [[ "${PANTHEON_DEV_ARTIFACT_TARGET:-baseline}" != "final" || "${artifact_operation}" != "restore" ]] || artifact_operation=restore-final

  if [[ "${artifact_operation}" == "restore" || "${artifact_operation}" == "restore-final" ]]; then
    if [[ "${artifact_operation}" == restore && -z "${PANTHEON_DEV_ARTIFACT_SEALED_FROM_JSON:-}" && -n "${PANTHEON_DEV_ARTIFACT_SEALED_TO_JSON:-}" ]]; then
      # Failed final gate: only the unqualified candidate capture retained by the
      # driver can name the live FE to leave. Absent capture keeps prior behavior.
      PANTHEON_DEV_ARTIFACT_SEALED_FROM_JSON="$(python3 - <<'CAPTURED_FE_PY'
import json
import os
from pathlib import Path
import re
import stat

env = os.environ
root = Path("/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts")
folder = root / ("baseline-" + env["PANTHEON_DEV_ARTIFACT_RUN_ID"] + "-" +
                 env["PANTHEON_DEV_ARTIFACT_ATTEMPT"] + "-" + env["PANTHEON_DEV_ARTIFACT_CANDIDATE_ID"])
path = folder / "candidate-frontend-captured.json"
if not path.is_symlink() and not path.exists():
    raise SystemExit(0)
for directory in (root, folder):
    info = directory.lstat()
    if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode) or
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
        raise SystemExit("captured FE directory is not owner-private")
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, "rb") as stream:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise SystemExit("captured FE is not an owner-private regular file")
    raw = stream.read(65537)
if len(raw) > 65536:
    raise SystemExit("captured FE exceeds its bound")
value = json.loads(raw)
keys = ("target", "dist_sha256", "manifest_sha256", "frontend_sha", "backend_sha")
if not isinstance(value, dict) or set(value) != set(keys) or not all(isinstance(value[k], str) for k in keys):
    raise SystemExit("captured FE must have exactly the five sealed fields")
if (value["frontend_sha"] != env["PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA"] or
        value["backend_sha"] != env["PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA"] or
        not re.fullmatch(r"[0-9a-f]{64}", value["dist_sha256"]) or
        not re.fullmatch(r"[0-9a-f]{64}", value["manifest_sha256"])):
    raise SystemExit("captured FE is not the admitted candidate")
for key, name in (("manifest_sha256", "FE_MANIFEST_SHA256"), ("dist_sha256", "FE_DIST_SHA256"), ("target", "FE_TARGET")):
    if env.get("PANTHEON_DEV_ARTIFACT_" + name) and value[key] != env["PANTHEON_DEV_ARTIFACT_" + name]:
        raise SystemExit("captured FE differs from the external seal")
print(json.dumps(value, sort_keys=True))
CAPTURED_FE_PY
)" || error "retained candidate FE capture rejected"
    fi
    if [[ -n "${PANTHEON_DEV_ARTIFACT_SEALED_FROM_JSON:-}" && -n "${PANTHEON_DEV_ARTIFACT_SEALED_TO_JSON:-}" ]]; then
      fe_script="${PANTHEON_DEV_FE_DEPLOY_SCRIPT:-${PANTHEON_EXECUTE_PLANS_ROOT:-${HOME:-/home/chloe_ong_dev_cctech_support_com}/actions-runner-execute-plans/_work/execute-plans/execute-plans}/scripts/deploy-dev-vm.sh}"
      if [[ ! -f "${fe_script}" || -L "${fe_script}" ]]; then
        error "FE deploy script missing or unsafe: ${fe_script}"
      fi

      to_target="$(python3 -c 'import json, sys; print(json.loads(sys.argv[1]).get("target", ""))' "${PANTHEON_DEV_ARTIFACT_SEALED_TO_JSON}" 2>/dev/null || true)"
      fe_root="${PANTHEON_DEV_FE_ROOT:-/var/www/pantheon-dev-fe}"
      fe_live="$(readlink -f "${fe_root}" 2>/dev/null || readlink "${fe_root}" 2>/dev/null || true)"

      if [[ -n "${to_target}" && -n "${fe_live}" && ( "${fe_live}" == "${to_target}" || "$(readlink "${fe_root}" 2>/dev/null || true)" == "${to_target}" ) ]]; then
        info "FE live symlink already matches target sealed release (${to_target}); skipping redundant FE switch"
      else
        verify_fe_controller_checkout "${fe_script}" "${PANTHEON_DEV_FE_CONTROLLER_SHA:-}" "${artifact_operation}"
        validate_fe_node_runtime
        info "invoking FE owner restore-sealed before BE ${artifact_operation}"
        fe_lease_owner="${PANTHEON_DEPLOY_LEASE_OWNER:-pantheon-dev-deploy}"
        fe_lease_epoch="${PANTHEON_DEPLOY_LEASE_EPOCH:-1}"
        fe_lease_run_id="${PANTHEON_DEPLOY_LEASE_RUN_ID:-${GITHUB_RUN_ID:-}}"
        fe_lease_delegated="${PANTHEON_DEPLOY_LEASE_DELEGATED:-true}"
        fe_event_name="${GITHUB_EVENT_NAME:-${PANTHEON_DEV_EVENT_NAME:-}}"

        PATH="${PANTHEON_DEV_FE_NODE_BIN_DIR}:${PATH}" \
        PANTHEON_DEV_FE_ROOT="${PANTHEON_DEV_FE_ROOT:-/var/www/pantheon-dev-fe}" \
        PANTHEON_DEV_FE_RELEASES_DIR="${PANTHEON_DEV_FE_RELEASES_DIR:-/var/www/pantheon-dev-fe-releases}" \
        GITHUB_EVENT_NAME="${fe_event_name}" \
        PANTHEON_DEPLOY_PROFILE=operator-live \
        PANTHEON_DEPLOY_PROOF_WINDOW_ACK=false \
        PANTHEON_DEPLOY_REAL_WRITES=true \
        PANTHEON_DEPLOY_ALLOW_DEV_STUB_WRITES=false \
        PANTHEON_DEPLOY_ACTION=restore-sealed \
        PANTHEON_DEPLOY_LEASE_DELEGATED="${fe_lease_delegated}" \
        PANTHEON_DEPLOY_LEASE_OWNER="${fe_lease_owner}" \
        PANTHEON_DEPLOY_LEASE_EPOCH="${fe_lease_epoch}" \
        PANTHEON_DEPLOY_LEASE_RUN_ID="${fe_lease_run_id}" \
        PANTHEON_DEPLOY_SEALED_FROM_JSON="${PANTHEON_DEV_ARTIFACT_SEALED_FROM_JSON}" \
        PANTHEON_DEPLOY_SEALED_TO_JSON="${PANTHEON_DEV_ARTIFACT_SEALED_TO_JSON}" \
          bash "${fe_script}" || error "FE owner restore-sealed failed with exit code $?"
      fi
    fi
  fi

  artifact_rc=0
  artifact_readback="$(run_dev_artifact_driver "${artifact_operation}")" || artifact_rc=$?
  retag_rc=0
  if [[ "${PANTHEON_DEV_ARTIFACT_TARGET:-baseline}" != final && ( "${artifact_operation}" == restore || "${artifact_operation}" == verify ) ]]; then
    repoint_dev_compose_image_refs || retag_rc=1
  fi
  (( artifact_rc == 0 )) || exit "${artifact_rc}"
  (( retag_rc == 0 )) || error "compose image references could not be re-pointed to their baseline images"
  printf 'PANTHEON_ARTIFACT_READBACK_V1 %s\n' "${artifact_readback}"
  info "component bff exact artifact ${artifact_operation} completed"
  exit 0
fi

if [[ "${PANTHEON_DEPLOY_COMPONENT}" == refresh-only ]]; then
  [[ -n "${PANTHEON_REMOTE_DIR:-}" && -f "${PANTHEON_REMOTE_DIR}/docker-compose.yml" ]] \
    || error "no managed deploy worktree containing docker-compose.yml at '${PANTHEON_REMOTE_DIR:-}' (set DEV_DEPLOY_WORKTREE_ROOT)"
fi
cd "${PANTHEON_REMOTE_DIR:-$(pwd)}"
if [[ "${PANTHEON_DEPLOY_COMPONENT}" != refresh-only ]]; then
  git rev-parse --is-inside-work-tree >/dev/null
fi

case "${PANTHEON_DEPLOY_COMPONENT}" in
  root)
    snapshot_remote_state pantheon docker-compose.yml
    prepare_deploy_worktree
    prepare_dev_paper_principals
    # Export the identity for every Compose call: a later recreate without it would
    # default GIT_SHA to "unknown" and fail the exact-SHA readiness gate.
    export GIT_SHA="${PANTHEON_DEPLOY_SHA}"
    # Same reasoning for the projector freshness budget: the forced projector
    # recreate below runs without the first `compose up` command prefix and
    # would otherwise fall back to the compose default (120s) instead of the
    # configured dev budget.
    export LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="${PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS}"
    # Runtime authority reads and the durable outbox consumer must use the
    # same tenant as the BFF that creates the dev DeploymentPlans. Otherwise
    # healthy workers poll the generic Compose tenant (default) indefinitely.
    export PANTHEON_DEPLOYMENT_TENANT_ID="${PANTHEON_DEV_BFF_TENANT_ID}"
    # Dev deploys only the required persistent root profile (openclaw); dormant, smoke
    # and optional profiles are excluded to avoid timeouts and memory exhaustion.
    # Override with PANTHEON_DEV_COMPOSE_PROFILES for bounded verifications.
    PANTHEON_DEV_COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-root}"
    [[ "${PANTHEON_DEV_COMPOSE_PROFILES}" == openclaw* ]] && PANTHEON_DEV_COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES/openclaw/root}"
    if [[ "${DEV_PAPER_PRINCIPALS_SUPPORTED}" == true ]]; then
      PANTHEON_DEV_COMPOSE_PROFILES+=",dev-paper-principals"
    fi
    validate_source_refresh_profile
    validate_required_loop_workers
    # Capture before any pre-rollout recreation (including bootstrap postgres
    # and the issuer). Compensation must use the images running before deploy,
    # never the candidate image installed by issuer startup below.
    # Marks "since this deploy began" for post-up failure component naming.
    DEV_DEPLOY_BEGAN_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    DEV_STEADY_SERVICE_BASELINE_FILE="$(mktemp)"
    capture_steady_service_baseline "${DEV_STEADY_SERVICE_BASELINE_FILE}" \
      || rollback_dev_bff_on_failure "steady_service_baseline"
    record_dev_compose_image_refs "${DEV_STEADY_SERVICE_BASELINE_FILE}" || true
    source_refresh_deploy_started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    ensure_dev_management_ai_postgres_role
    prune_dev_management_ai_telemetry_for_disk
    retire_dormant_and_one_off_profile_containers
    COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES}" \
    PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED="${PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}" \
    PANTHEON_PAPER_EXPRESSION_LAYER="${PANTHEON_DEV_PAPER_EXPRESSION_LAYER}" \
      LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="${PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS}" \
      docker compose -p pantheon -f docker-compose.yml config --quiet
    prune_dev_release_artifacts_for_build
    prune_dev_docker_storage_for_build
    check_dev_deploy_disk_preflight
    # Phase 2: Build candidate images before mutating the active runtime.
    COMPOSE_BAKE=false \
    COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES}" \
    GIT_SHA="${PANTHEON_DEPLOY_SHA}" \
    BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      docker compose -p pantheon -f docker-compose.yml build \
      || { dump_dev_root_failure_diagnostics; repoint_dev_compose_image_refs || true; exit 1; }
    seal_dev_candidate_images || rollback_dev_bff_on_failure "candidate_image_seal"
    cap_dev_docker_builder_cache_after_build "after_build"
    bootstrap_dev_lifecycle_projection || rollback_dev_bff_on_failure "projection_bootstrap"
    start_dev_paper_principal_issuer || rollback_dev_bff_on_failure "paper_principal_issuer"
    resolve_bounded_source_refresh_active_symbols \
      || rollback_dev_bff_on_failure "source_refresh_active_symbols"
    DEV_PRE_DEPLOY_BFF_SHA="$(curl -fsS http://127.0.0.1:18001/bff/version 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("source_commit_sha") or "")' 2>/dev/null || true)"
    PANTHEON_DEV_ROLLBACK_BACKEND_SHA="${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-${DEV_PRE_DEPLOY_BFF_SHA:-}}"
    # Phase 3: Rollout persistent root runtime.
    cleanup_stale_compose_replacement_containers
    COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES}" \
    PANTHEON_EXTERNAL_EGRESS="${PANTHEON_EXTERNAL_EGRESS:-deny}" \
    PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}" \
    SOURCE_INGEST_CONTROLLER_MODE="${SOURCE_INGEST_CONTROLLER_MODE}" \
    SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL="${SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL}" \
    SOURCE_INGEST_CONTROLLER_MAX_TICKS="${SOURCE_INGEST_CONTROLLER_MAX_TICKS}" \
    SOURCE_INGEST_CONTROLLER_RESTART_POLICY="${SOURCE_INGEST_CONTROLLER_RESTART_POLICY}" \
    SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS="${SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS:-}" \
    SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS="${SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS:-}" \
    SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY="${SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY:-1}" \
    SOURCE_INGEST_MAX_RECORDS="${SOURCE_INGEST_MAX_RECORDS:-100}" \
    SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="${SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS:-}" \
    PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED=true \
    with_dev_bff_runtime_env "${PANTHEON_DEPLOY_SHA}" "${PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}" \
      run_dev_candidate_compose up -d \
      || rollback_dev_bff_on_failure "docker_compose_up"
    # Force-recreate the lifecycle projector every root deploy: `up` and restart policies
    # leave a hung-but-running one in place, which blocks the exact-SHA readiness gate.
    run_dev_candidate_compose up -d --force-recreate --no-deps loop-run-projector-scheduler \
      || rollback_dev_bff_on_failure "projector_recreate"
    # Phase 4: Post-Deploy Bounded Verification
    run_dev_advisory_check bounded_source_refresh_readback source_refresh_readback \
      verify_bounded_source_refresh_readback "${source_refresh_deploy_started_at}"
    # Exit 3 = the requested OPENCLAW_MODEL_CHAIN was refused (unregistered or
    # CLI-runtime ref) and the previous chain was kept: advisory, never a
    # rollback. Any other non-zero exit keeps the existing rollback behaviour.
    model_pool_rc=0
    PANTHEON_DEV_REPO="$(pwd)" \
      bash scripts/openclaw-configure-shared-model-pool.sh || model_pool_rc=$?
    if [[ "${model_pool_rc}" -eq 3 ]]; then
      info "warning: advisory openclaw_model_chain_refused; previous chain kept (see configure output)"
    elif [[ "${model_pool_rc}" -ne 0 ]]; then
      rollback_dev_bff_on_failure "shared_model_pool"
    fi
    retire_dormant_and_one_off_profile_containers \
      || rollback_dev_bff_on_failure "retire_dormant_profiles"
    run_dev_advisory_check dev_paper_fleet paper_fleet verify_dev_paper_fleet
    # BFF can be HTTP-ready while /readyz reports the prior projector: use the same
    # exact-deployment bounded recovery gate as the residual restart smoke.
    wait_for_exact_bff_lifecycle_readiness \
      http://127.0.0.1:18001/readyz \
      || rollback_dev_bff_on_failure "bff_lifecycle_readiness"
    assert_bff_source_sha http://127.0.0.1:18001/bff/version \
      || rollback_dev_bff_on_failure "bff_source_sha"
    assert_bff_auth_gate http://127.0.0.1:18001 \
      || rollback_dev_bff_on_failure "bff_auth_gate"
    assert_ppl_alloc_009_dev_proof_gate \
      || rollback_dev_bff_on_failure "ppl_alloc_009_proof_gate"
    ensure_dev_caddy_ingress \
      || rollback_dev_bff_on_failure "caddy_ingress"
    run_dev_advisory_check evolution_daily_sweep evolution_daily_sweep verify_dev_evolution_daily_sweep
    # Prove the Trade Journey action ledger is genuinely durable on the dev
    # PostgreSQL instance and that clock-drift diagnostics survive the built
    # runtime image. This intentionally restarts operator-bff and verifies
    # receipt replay before the workflow's public smokes run.
    run_dev_advisory_check trade_journey_residual trade_journey_residual \
      env PANTHEON_DEV_REPO="$(pwd)" bash scripts/verify_trade_journey_residual_dev.sh
    verify_steady_stack_complete \
      || rollback_dev_bff_on_failure "exact_component_deployment"
    ;;

  bff)
    # Rebuild operator-bff and the lifecycle projector that owns the readiness
    # evidence it serves. All other compose services — including the paper
    # fleet and runtime-manager — are left running.
    # Use this component when deploying a BFF-only fix to avoid the OOM
    # pressure that a full root-stack rebuild causes on the dev VM.
    snapshot_remote_state pantheon docker-compose.yml
    prepare_deploy_worktree
    prepare_dev_paper_principals
    export GIT_SHA="${PANTHEON_DEPLOY_SHA}"
    # Phase 2: Build candidate operator-bff and loop-run-projector-scheduler images.
    COMPOSE_BAKE=false \
    COMPOSE_PROFILES="" \
    GIT_SHA="${PANTHEON_DEPLOY_SHA}" \
    BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      docker compose -p pantheon -f docker-compose.yml build operator-bff agora-interaction-worker loop-run-projector-scheduler "${DEV_PAPER_ISSUER_BUILD_TARGETS[@]}" \
      || { dump_dev_root_failure_diagnostics; repoint_dev_compose_image_refs || true; exit 1; }
    seal_dev_candidate_images || rollback_dev_bff_on_failure "candidate_image_seal"
    cap_dev_docker_builder_cache_after_build "after_build"
    bootstrap_dev_lifecycle_projection || rollback_dev_bff_on_failure "projection_bootstrap"
    start_dev_paper_principal_issuer || rollback_dev_bff_on_failure "paper_principal_issuer"
    DEV_PRE_DEPLOY_BFF_SHA="$(curl -fsS http://127.0.0.1:18001/bff/version 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("source_commit_sha") or "")' 2>/dev/null || true)"
    PANTHEON_DEV_ROLLBACK_BACKEND_SHA="${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-${DEV_PRE_DEPLOY_BFF_SHA:-}}"
    # Phase 3: Recreate operator-bff and loop-run-projector-scheduler.
    cleanup_stale_compose_replacement_containers
    retire_unselected_one_shot_service_containers
    with_dev_bff_runtime_env "${PANTHEON_DEPLOY_SHA}" "${PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED}" \
      run_dev_candidate_compose up -d --force-recreate --no-deps operator-bff agora-interaction-worker loop-run-projector-scheduler \
      || rollback_dev_bff_on_failure "bff_recreate"
    # Phase 4: Post-Deploy Verification Gates
    wait_for_exact_bff_lifecycle_readiness \
      http://127.0.0.1:18001/readyz \
      || rollback_dev_bff_on_failure "bff_lifecycle_readiness"
    assert_bff_source_sha http://127.0.0.1:18001/bff/version \
      || rollback_dev_bff_on_failure "bff_source_sha"
    assert_bff_auth_gate http://127.0.0.1:18001 \
      || rollback_dev_bff_on_failure "bff_auth_gate"
    assert_ppl_alloc_009_dev_proof_gate \
      || rollback_dev_bff_on_failure "ppl_alloc_009_proof_gate"
    ensure_dev_caddy_ingress \
      || rollback_dev_bff_on_failure "caddy_ingress"
    verify_exact_component_deployment operator-bff agora-interaction-worker loop-run-projector-scheduler \
      || rollback_dev_bff_on_failure "bff_exact_component_deployment"
    ;;

  refresh-only)
    if [[ "${STEADY_CHECK:-false}" == "true" ]]; then
      execute_steady_posture_check "${REFRESH_OUTPUT_PATH:-}"
    elif [[ "${PREFLIGHT_ONLY:-false}" == "true" ]]; then
      execute_taiwan_refresh_preflight_only "${REFRESH_OUTPUT_PATH:-}"
    elif [[ "${BROKER_BACKFILL:-false}" == "true" ]]; then
      run_finmind_broker_backfill "${REFRESH_OUTPUT_PATH:-}"
    else
      execute_bounded_source_refresh_entrypoint "${FORCE_REFRESH:-false}" "${REFRESH_OUTPUT_PATH:-}"
    fi
    exit $?
    ;;

  *)
    error "unsupported remote component: ${PANTHEON_DEPLOY_COMPONENT}"
    ;;
esac

info "component ${PANTHEON_DEPLOY_COMPONENT} deployed"
REMOTE
}

if [[ "${REFRESH_ONLY:-false}" == "true" ]]; then
  ssh_bash "${DEV_VM:-}" "${DEV_ZONE:-}" "${DEV_REMOTE_DIR:-}" refresh-only
  exit $?
fi

deploy_dev_root() {
  ssh_bash "$DEV_VM" "$DEV_ZONE" "$DEV_REMOTE_DIR" root
}

deploy_dev_bff() {
  ssh_bash "$DEV_VM" "$DEV_ZONE" "$DEV_REMOTE_DIR" bff
}

case "${DEPLOY_ENV}:${COMPONENT}" in
  dev:refresh-only)
    ssh_bash "$DEV_VM" "$DEV_ZONE" "$DEV_REMOTE_DIR" refresh-only
    exit $?
    ;;
  dev:root)
    deploy_dev_root
    ;;
  dev:bff)
    deploy_dev_bff
    ;;
  *)
    error "unsupported deployment target ${DEPLOY_ENV}:${COMPONENT}"
    ;;
esac

info "deployment complete: ${DEPLOY_ENV}/${COMPONENT} ${DEPLOY_SHA}"
