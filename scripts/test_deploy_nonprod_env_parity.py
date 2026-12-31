from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy_nonprod_vm.sh"


def _read_deploy_script() -> str:
    return DEPLOY_SCRIPT.read_text(encoding="utf-8")


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    following = re.search(r"\n[A-Za-z_][A-Za-z_0-9]*\(\) \{", source[start:])
    assert following is not None, f"Could not find boundary after {name}()"
    chunk = source[start:start + following.start()]
    return chunk[:chunk.rindex("\n}\n") + 3]


def _extract_root_rollout_invocation(source: str) -> str:
    root_block = source.split("  root)\n", 1)[1].split("  bff)\n", 1)[0]
    marker = "# Phase 3: Rollout persistent root runtime."
    phase3 = root_block.split(marker, 1)[1]
    # Extract the block up to and including run_dev_candidate_compose up -d
    call_end = phase3.index("run_dev_candidate_compose up -d")
    call_end_line = phase3.index("\n", call_end)
    return phase3[:call_end_line].strip()


def _extract_bff_recreate_invocation(source: str) -> str:
    bff_block = source.split("  bff)\n", 1)[1].split("  refresh-only)\n", 1)[0]
    marker = "# Phase 3: Recreate operator-bff and loop-run-projector-scheduler."
    phase3 = bff_block.split(marker, 1)[1]
    call_end = phase3.index("run_dev_candidate_compose up -d")
    call_end_line = phase3.index("\n", call_end)
    return phase3[:call_end_line].strip()


def _setup_stub_bin(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    events_file = tmp_path / "stub_events.jsonl"

    docker_stub = f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

events_file = Path({repr(str(events_file))})

def log_event(cmd, args):
    with events_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({{
            "command": cmd,
            "argv": args,
            "env": dict(os.environ),
        }}) + "\\n")

args = sys.argv[1:]
if args and args[0] == "compose":
    log_event("docker_compose", args)
    sys.exit(0)
elif args and args[0] == "inspect":
    sys.exit(0)
log_event("docker", args)
sys.exit(0)
"""
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(docker_stub, encoding="utf-8")
    docker_bin.chmod(0o755)

    driver_stub = f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

events_file = Path({repr(str(events_file))})
with events_file.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{
        "command": "artifact_driver",
        "argv": sys.argv[1:],
        "env": dict(os.environ),
    }}) + "\\n")
sys.exit(0)
"""
    driver_bin = tmp_path / "mock_artifact_driver.py"
    driver_bin.write_text(driver_stub, encoding="utf-8")
    driver_bin.chmod(0o755)

    return bin_dir, events_file


def _read_recorded_events(events_file: Path) -> list[dict[str, Any]]:
    if not events_file.exists():
        return []
    lines = [line.strip() for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _build_test_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    # The stubs record their environment. Never inherit runner credentials.
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    env["PANTHEON_DEPLOY_SHA"] = "a" * 40
    env["PANTHEON_DEV_PPL_ALLOC_009_DEV_PROOF_ENABLED"] = "false"
    env["DEV_CANDIDATE_RECEIPT_ACKED"] = "true"
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH"] = str(tmp_path / "override.yml")
    env["PANTHEON_DEV_COMPOSE_PROFILES"] = "root"
    env["SOURCE_INGEST_CONTROLLER_MODE"] = "reconcile_only"
    env["SOURCE_INGEST_CONTROLLER_TRUTH_LEVEL"] = "l1"
    env["SOURCE_INGEST_CONTROLLER_MAX_TICKS"] = "10"
    env["SOURCE_INGEST_CONTROLLER_RESTART_POLICY"] = "unless-stopped"
    env["SOURCE_INGEST_CONTROLLER_FORCE_CONNECTOR_IDS"] = ""
    env["SOURCE_INGEST_CONTROLLER_EXCLUSIVE_CONNECTOR_IDS"] = ""
    env["SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY"] = "1"
    env["SOURCE_INGEST_MAX_RECORDS"] = "100"
    env["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] = ""
    env["PANTHEON_EXTERNAL_EGRESS"] = "deny"
    env["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] = ""
    env["PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS"] = "300"
    env["PANTHEON_DEV_BFF_CORS_ORIGINS"] = "https://app.dev.mvl-cap.tw"
    env["PANTHEON_DEV_PAPER_EXPRESSION_LAYER"] = "off"
    env["PANTHEON_DEV_BFF_AUTH_STUB"] = "false"
    env["PANTHEON_DEV_BFF_AUTH_MODE"] = "strict"
    env["PANTHEON_DEV_BFF_JWT_SECRET"] = "dev-secret-jwt"
    env["PANTHEON_DEV_CAPITAL_JWT_SECRET"] = "dev-secret-capital"
    env["PANTHEON_DEV_BFF_JWT_ISSUER"] = "pantheon-dev"
    env["PANTHEON_DEV_BFF_JWT_AUDIENCE"] = "bff-operators"
    env["PANTHEON_DEV_BFF_JWKS_URI"] = ""
    env["PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL"] = ""
    env["PANTHEON_DEV_BFF_OIDC_ISSUER"] = ""
    env["PANTHEON_DEV_BFF_OIDC_AUDIENCE"] = ""
    env["PANTHEON_DEV_BFF_OIDC_CLIENT_ID"] = ""
    env["PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET"] = ""
    env["PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID"] = "test-viewer"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET"] = "test-viewer-secret"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID"] = "test-approver"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET"] = "test-approver-secret"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID"] = "test-risk-owner"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET"] = "test-risk-owner-secret"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID"] = "test-op-a"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET"] = "test-op-a-secret"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID"] = "test-op-b"
    env["PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET"] = "test-op-b-secret"
    env["PANTHEON_DEV_BFF_MFA_REQUIRED"] = "false"
    env["PANTHEON_DEV_BFF_MFA_CLAIMS"] = "roles"
    env["PANTHEON_DEV_BFF_MFA_VALUES"] = "true"
    env["PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED"] = "true"
    env["PANTHEON_DEV_BFF_ROLE_CLAIMS"] = "roles"
    env["PANTHEON_DEV_BFF_ROLE_MAP"] = ""
    env["PANTHEON_DEV_BFF_ROLE_MAP_MODE"] = "passthrough"
    env["PANTHEON_DEV_BFF_DEFAULT_ROLE"] = "viewer"
    env["PANTHEON_DEV_BFF_TENANT_ID"] = "tenant-dev"
    env["PANTHEON_DEV_BFF_ALLOWED_TENANTS"] = "tenant-dev,pantheon-dev"
    env["PANTHEON_ASSISTANT_KERNEL_ENABLED"] = "true"
    env["PANTHEON_ASSISTANT_CONTROL_MODE_STORE_PATH"] = "/data/bff/mode.json"
    env["PANTHEON_ASSISTANT_CONTROL_PASSPHRASE_HASH"] = ""
    env["PANTHEON_ASSISTANT_CONTROL_IDLE_TTL_SECONDS"] = "300"
    env["PANTHEON_BFF_STUB_CAPABILITIES"] = "test"
    env["PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN"] = "token"
    env["PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED"] = "true"
    env["PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN"] = ""
    env["PANTHEON_OPENCLAW_ANTHROPIC_API_KEY"] = ""
    env["PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID"] = ""
    env["MANAGEMENT_AI_STORE_BACKEND"] = "postgres"
    env["MANAGEMENT_AI_STORE_SCHEMA"] = "management_ai"
    env["MANAGEMENT_AI_DATABASE_URL"] = "postgresql://localhost/test"
    env["PANTHEON_MGMT_AI_ATTACH_BUCKET"] = "bucket"
    env["PANTHEON_MGMT_AI_ATTACH_LOCATION"] = "asia-east1"
    env["PANTHEON_RECONCILIATION_DRIFT_API_URL"] = "http://recon:8102"
    env["RECONCILIATION_DRIFT_URL"] = "http://recon:8102"
    env["RECONCILIATION_DRIFT_AUTH_TOKEN"] = "recon-token"
    return env


def _assert_expected_env_parity(
    recorded_env: dict[str, str],
    expected_vars: dict[str, str],
    absent_vars: tuple[str, ...],
    path_name: str,
) -> None:
    for var_name, expected_val in expected_vars.items():
        if var_name not in recorded_env:
            raise AssertionError(f"[{path_name}] Missing expected environment variable: {var_name}")
        actual_val = recorded_env[var_name]
        if actual_val != expected_val:
            raise AssertionError(
                f"[{path_name}] Variable {var_name} value mismatch: expected {expected_val!r}, got {actual_val!r}"
            )
    for var_name in absent_vars:
        if var_name in recorded_env and recorded_env[var_name] != "":
            raise AssertionError(f"[{path_name}] Variable {var_name} should not be present, but got {recorded_env[var_name]!r}")


def test_root_rollout_passes_tj_fixture_and_profiles(tmp_path: Path) -> None:
    """AC1, AC3, AC5: The root rollout passes PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED=true
    and preserves configured COMPOSE_PROFILES."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    root_invocation = _extract_root_rollout_invocation(source)

    script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
prepare_dev_root_bff_dependencies() {{ :; }}
cutover_dev_root_operator_bff() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

{with_env_func}
{run_candidate_func}

{root_invocation}
"""
    result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
    assert result.returncode == 0, f"Root rollout execution failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    compose_events = [e for e in events if e.get("command") == "docker_compose"]
    assert len(compose_events) == 1, f"Expected exactly 1 docker compose invocation, got {len(compose_events)}"

    rec_env = compose_events[0]["env"]
    expected_vars = {
        "PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED": "true",
        "COMPOSE_PROFILES": "root",
        "COMPOSE_BAKE": "false",
        "GIT_SHA": env["PANTHEON_DEPLOY_SHA"],
        "PANTHEON_ENV": "dev",
        "PANTHEON_CANARY_EXECUTION_ENABLED": "false",
        "PANTHEON_LIVE_BROKER_ENABLED": "false",
        "BROKER_PAPER_ENABLED": "true",
        "AGORA_WORKSHOP_STORE_BACKEND": "postgres",
        "AGORA_WORKSHOP_STORE_SCHEMA": "agora",
        "PANTHEON_BFF_AUTH_MODE": "strict",
        "PANTHEON_BFF_AUTH_STUB": "false",
        "PANTHEON_PAPER_EXPRESSION_LAYER": "off",
        "MANAGEMENT_AI_STORE_BACKEND": "postgres",
        "RECONCILIATION_DRIFT_URL": "http://recon:8102",
        "PANTHEON_RECONCILIATION_DRIFT_API_URL": "http://recon:8102",
        "PANTHEON_EXTERNAL_EGRESS": "deny",
        "SOURCE_INGEST_CONTROLLER_MODE": "reconcile_only",
    }
    _assert_expected_env_parity(rec_env, expected_vars, (), "root_rollout")


def test_root_rollout_preserves_custom_profiles(tmp_path: Path) -> None:
    """AC5: Root rollout keeps custom configured COMPOSE_PROFILES."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    env["PANTHEON_DEV_COMPOSE_PROFILES"] = "root,dev-paper-principals"

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    root_invocation = _extract_root_rollout_invocation(source)

    script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
prepare_dev_root_bff_dependencies() {{ :; }}
cutover_dev_root_operator_bff() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

{with_env_func}
{run_candidate_func}

{root_invocation}
"""
    result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
    assert result.returncode == 0, f"Root rollout execution failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    rec_env = events[0]["env"]
    assert rec_env["COMPOSE_PROFILES"] == "root,dev-paper-principals"
    assert rec_env["PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED"] == "true"


def test_root_bff_dependency_prestart_and_cutover_env_parity_and_rollback(tmp_path: Path) -> None:
    """Real prepare_dev_root_bff_dependencies and cutover_dev_root_operator_bff run before full root up
    with identical runtime env, and roll back cleanly at bff_dependency_prestart / bff_cutover."""
    dep_bin = tmp_path / "dep_bin"
    dep_bin.mkdir(parents=True, exist_ok=True)
    events_file = tmp_path / "dep_stub_events.jsonl"
    compose_json = {
        "services": {
            "operator-bff": {
                "depends_on": {
                    "search-svc": {"condition": "service_healthy", "required": True},
                    "init-job": {"condition": "service_completed_successfully", "required": True},
                    "loop-run-projector-scheduler": {"condition": "service_started", "required": True},
                    "reconciliation-drift-svc": {"condition": "service_healthy", "required": False},
                }
            },
            "search-svc": {},
            "init-job": {},
            "loop-run-projector-scheduler": {},
            "reconciliation-drift-svc": {},
        }
    }
    docker_stub = f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

events_file = Path({repr(str(events_file))})
compose_json = {repr(json.dumps(compose_json))}
args = sys.argv[1:]
if args and args[0] == "compose":
    with events_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({{
            "command": "docker_compose",
            "argv": args,
            "env": dict(os.environ),
        }}) + "\\n")
    if "config" in args and "--format" in args and "json" in args:
        sys.stdout.write(compose_json)
        sys.exit(0)
    if "ps" in args and "-a" in args and "-q" in args:
        sys.stdout.write("cid-init-job\\n")
        sys.exit(0)
    if "up" in args and os.environ.get("STUB_DEP_WAIT_FAIL") == "1" and "search-svc" in args:
        sys.exit(1)
    if "up" in args and os.environ.get("STUB_CUTOVER_WAIT_FAIL") == "1" and "--no-recreate" in args and "operator-bff" in args:
        sys.exit(1)
    sys.exit(0)
if args and args[0] == "inspect":
    sys.stdout.write("exited 0\\n")
    sys.exit(0)
sys.exit(0)
"""
    docker_bin = dep_bin / "docker"
    docker_bin.write_text(docker_stub, encoding="utf-8")
    docker_bin.chmod(0o755)

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    wait_completed_func = _extract_function(source, "wait_for_dev_compose_completed_successfully")
    prepare_deps_func = _extract_function(source, "prepare_dev_root_bff_dependencies")
    cutover_bff_func = _extract_function(source, "cutover_dev_root_operator_bff")
    root_invocation = _extract_root_rollout_invocation(source)

    script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}
memory_llm_bridge_env() {{ :; }}

{with_env_func}
{run_candidate_func}
{wait_completed_func}
{prepare_deps_func}
{cutover_bff_func}

{root_invocation}
"""

    env = _build_test_env(tmp_path, dep_bin)
    env["PANTHEON_DEV_COMPOSE_PROFILES"] = "root,dev-paper-principals"
    env["PANTHEON_DEV_PAPER_EXPRESSION_LAYER"] = "on"
    env["PANTHEON_DEV_COMPOSE_COMPLETED_POLL_SECONDS"] = "0.1"

    # Positive case: config -> req_h -> req_c (+ps) -> req_s -> opt_h -> bff up -> bff wait -> full root up
    result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
    assert result.returncode == 0, f"Root BFF dep pre-start rollout failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    up_events = [e for e in events if e.get("command") == "docker_compose" and "up" in e["argv"]]
    assert [e["argv"][-2:] if e["argv"][-2:] == ["up", "-d"] else e["argv"][-1] for e in up_events] == [
        "search-svc",
        "init-job",
        "loop-run-projector-scheduler",
        "reconciliation-drift-svc",
        "operator-bff",
        "operator-bff",
        ["up", "-d"],
    ]
    assert "--wait" in up_events[0]["argv"]
    assert "--wait" not in up_events[2]["argv"]
    assert "--no-recreate" in up_events[5]["argv"]

    expected_vars = {
        "PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED": "true",
        "COMPOSE_PROFILES": "root,dev-paper-principals",
        "PANTHEON_PAPER_EXPRESSION_LAYER": "on",
        "PANTHEON_BFF_CORS_ORIGINS": "https://app.dev.mvl-cap.tw",
        "PANTHEON_BFF_AUTH_MODE": "strict",
        "PANTHEON_BFF_AUTH_STUB": "false",
        "PANTHEON_EXTERNAL_EGRESS": "deny",
        "SOURCE_INGEST_CONTROLLER_MODE": "reconcile_only",
        "GIT_SHA": env["PANTHEON_DEPLOY_SHA"],
        "PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED": "false",
    }
    for idx, ev in enumerate(up_events):
        _assert_expected_env_parity(ev["env"], expected_vars, (), f"phase3_up_{idx}")

    # Failure 1: required dep fails -> rollback: bff_dependency_prestart without touching BFF or full up
    events_file.unlink()
    fail_res = subprocess.run(
        ["bash", "-s"], input=script_payload, env=dict(env, STUB_DEP_WAIT_FAIL="1"), text=True, capture_output=True
    )
    assert fail_res.returncode != 0
    assert "rollback: bff_dependency_prestart" in fail_res.stderr
    fail_ups = [e for e in _read_recorded_events(events_file) if e.get("command") == "docker_compose" and "up" in e["argv"]]
    assert len(fail_ups) == 1
    assert fail_ups[0]["argv"][-1] == "search-svc"

    # Failure 2: BFF cutover wait fails -> rollback: bff_cutover without invoking full up -d
    events_file.unlink()
    cut_res = subprocess.run(
        ["bash", "-s"], input=script_payload, env=dict(env, STUB_CUTOVER_WAIT_FAIL="1"), text=True, capture_output=True
    )
    assert cut_res.returncode != 0
    assert "rollback: bff_cutover" in cut_res.stderr
    cut_ups = [e for e in _read_recorded_events(events_file) if e.get("command") == "docker_compose" and "up" in e["argv"]]
    assert cut_ups[-1]["argv"][-1] == "operator-bff"
    assert "--no-recreate" in cut_ups[-1]["argv"]


def test_bff_only_recreate_runs_without_profiles_and_without_tj_fixture(tmp_path: Path) -> None:
    """AC2, AC3, AC5: BFF-only recreate runs without compose profiles and does not have TJ fixture."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    bff_invocation = _extract_bff_recreate_invocation(source)

    script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

{with_env_func}
{run_candidate_func}

{bff_invocation}
"""
    result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
    assert result.returncode == 0, f"BFF recreate execution failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    compose_events = [e for e in events if e.get("command") == "docker_compose"]
    assert len(compose_events) == 1, f"Expected exactly 1 docker compose invocation, got {len(compose_events)}"

    rec_env = compose_events[0]["env"]
    expected_vars = {
        "COMPOSE_PROFILES": "",
        "COMPOSE_BAKE": "false",
        "GIT_SHA": env["PANTHEON_DEPLOY_SHA"],
        "PANTHEON_ENV": "dev",
        "PANTHEON_CANARY_EXECUTION_ENABLED": "false",
        "PANTHEON_LIVE_BROKER_ENABLED": "false",
        "BROKER_PAPER_ENABLED": "true",
        "AGORA_WORKSHOP_STORE_BACKEND": "postgres",
        "AGORA_WORKSHOP_STORE_SCHEMA": "agora",
        "PANTHEON_BFF_AUTH_MODE": "strict",
        "PANTHEON_BFF_AUTH_STUB": "false",
        "PANTHEON_PAPER_EXPRESSION_LAYER": "off",
        "MANAGEMENT_AI_STORE_BACKEND": "postgres",
        "RECONCILIATION_DRIFT_URL": "http://recon:8102",
        "PANTHEON_RECONCILIATION_DRIFT_API_URL": "http://recon:8102",
    }
    absent_vars = (
        "PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED",
        "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS",
    )
    _assert_expected_env_parity(rec_env, expected_vars, absent_vars, "bff_recreate")


def test_artifact_driver_path_under_with_dev_bff_runtime_env(tmp_path: Path) -> None:
    """AC2, AC3: The artifact driver call runs through with_dev_bff_runtime_env
    and has expected environment without TJ fixture."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    mock_driver = tmp_path / "mock_artifact_driver.py"
    env["PANTHEON_DEV_ARTIFACT_DRIVER_PATH"] = str(mock_driver)
    env["PANTHEON_DEPLOY_PROJECT_ID"] = "pantheon-dev-20260902"
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_ID"] = "candidate-1"
    env["PANTHEON_DEV_ARTIFACT_RUN_ID"] = "1"
    env["PANTHEON_DEV_ARTIFACT_ATTEMPT"] = "1"
    env["PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA"] = "b" * 40
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA"] = "c" * 40
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA"] = "d" * 40
    env["PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA"] = "e" * 40
    env["PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA"] = "f" * 40
    env["PANTHEON_DEV_ARTIFACT_MANIFEST_PATH"] = str(tmp_path / "manifest.json")
    env["PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256"] = "1" * 64
    env["PANTHEON_DEV_BFF_PUBLIC_HOST"] = "api.dev.mvl-cap.tw"
    env["PANTHEON_DEV_FE_PUBLIC_HOST"] = "app.dev.mvl-cap.tw"
    env["PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD"] = "3"

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    driver_func = _extract_function(source, "run_dev_artifact_driver")

    # In driver_func, bypass preflight loops to focus on with_dev_bff_runtime_env execution
    script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}

{with_env_func}

runtime_sha="{env['PANTHEON_DEPLOY_SHA']}"
compose_file="{tmp_path}/docker-compose.yml"
operation="verify"
candidate_args=()

with_dev_bff_runtime_env "${{runtime_sha}}" false \
  python3 "${{PANTHEON_DEV_ARTIFACT_DRIVER_PATH}}" "${{operation}}" \
    --environment dev --project-id "${{PANTHEON_DEPLOY_PROJECT_ID}}" --vm pantheon-dev-deploy \
    --candidate-id "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_ID}}" \
    --run-id "${{PANTHEON_DEV_ARTIFACT_RUN_ID}}" --attempt "${{PANTHEON_DEV_ARTIFACT_ATTEMPT}}" \
    --controller-sha "${{PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA}}" \
    --candidate-backend-sha "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}}" \
    --candidate-frontend-sha "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA}}" \
    --previous-backend-sha "${{PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}}" \
    --previous-frontend-sha "${{PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA}}" \
    --compose-file "${{compose_file}}" \
    --manifest "${{PANTHEON_DEV_ARTIFACT_MANIFEST_PATH}}" \
    --manifest-sha256 "${{PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256}}" \
    --bff-url "https://${{PANTHEON_DEV_BFF_PUBLIC_HOST}}" \
    --fe-url "https://${{PANTHEON_DEV_FE_PUBLIC_HOST}}" \
    --guard-channel-fd "${{PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD}}" \
    "${{candidate_args[@]}}"
"""
    result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
    assert result.returncode == 0, f"Artifact driver invocation failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    driver_events = [e for e in events if e.get("command") == "artifact_driver"]
    assert len(driver_events) == 1, f"Expected 1 driver invocation, got {len(driver_events)}"

    rec_env = driver_events[0]["env"]
    assert rec_env["PANTHEON_PPL_ALLOC_009_DEV_PROOF_ENABLED"] == "false"
    assert rec_env["PANTHEON_PAPER_EXPRESSION_LAYER"] == "off"
    assert rec_env["COMPOSE_PROFILES"] == ""
    assert "PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED" not in rec_env or rec_env["PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED"] == ""


def test_parity_assertion_fails_on_missing_or_changed_var() -> None:
    """AC3: Parity validation fails if any expected variable is missing or changed."""
    recorded = {"A": "1", "B": "2"}

    # Missing variable fails
    with pytest.raises(AssertionError, match="Missing expected environment variable: C"):
        _assert_expected_env_parity(recorded, {"A": "1", "C": "3"}, (), "test_missing")

    # Changed value fails
    with pytest.raises(AssertionError, match="value mismatch"):
        _assert_expected_env_parity(recorded, {"A": "wrong"}, (), "test_changed")

    # Forbidden variable present fails
    with pytest.raises(AssertionError, match="should not be present"):
        _assert_expected_env_parity(recorded, {"A": "1"}, ("B",), "test_forbidden")


def test_deploy_script_syntax_and_shared_function_contract() -> None:
    """AC1, AC4, AC5, AC6: Structural inspection of deploy_nonprod_vm.sh."""
    source = _read_deploy_script()

    # AC1: Root rollout passes PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED=true
    root_case = source.split("  root)\n", 1)[1].split("  bff)\n", 1)[0]
    assert "PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED=true" in root_case

    # AC5: with_dev_bff_runtime_env preserves COMPOSE_PROFILES
    with_env = _extract_function(source, "with_dev_bff_runtime_env")
    assert 'COMPOSE_PROFILES="${COMPOSE_PROFILES:-}"' in with_env

    # AC6: No compressed assignments in with_dev_bff_runtime_env
    for line in with_env.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("#") or not trimmed:
            continue
        # Ensure no multiple assignments on a single line via semicolon
        assert ";" not in trimmed or trimmed.startswith("local ") or trimmed.startswith("shift "), (
            f"Found compressed assignment line: {line}"
        )


def test_openclaw_anthropic_env_parity_across_root_and_bff_compose_paths(tmp_path: Path) -> None:
    """Verify DEV_OPENCLAW_ANTHROPIC_API_KEY and DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID
    wire into PANTHEON_OPENCLAW_ANTHROPIC_API_KEY and PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID
    identically across both formal root rollout and bff recreate Compose paths."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    env.pop("PANTHEON_OPENCLAW_ANTHROPIC_API_KEY", None)
    env.pop("PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID", None)

    synthetic_api_key = "sk-ant-synthetic-test-key-0001"
    synthetic_workspace_id = "wrk_synthetic_test_0001"

    source = _read_deploy_script()
    configure_kernel_func = _extract_function(source, "configure_management_ai_dev_kernel_env")
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    root_invocation = _extract_root_rollout_invocation(source)
    bff_invocation = _extract_bff_recreate_invocation(source)

    for invocation in (root_invocation, bff_invocation):
        script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
prepare_dev_root_bff_dependencies() {{ :; }}
cutover_dev_root_operator_bff() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

DEPLOY_ENV="dev"
DEV_ASSISTANT_KERNEL_ENABLED="true"
DEV_ASSISTANT_CONTROL_MODE_STORE_PATH="/data/bff/mode.json"
DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH=""
DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS="300"
DEV_BFF_STUB_CAPABILITIES="test"
DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN="token"
DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="true"
DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN=""
DEV_OPENCLAW_ANTHROPIC_API_KEY="{synthetic_api_key}"
DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID="{synthetic_workspace_id}"
DEV_OPENCLAW_OPENAI_API_KEY=""
DEV_OPENCLAW_OPENAI_API_KEY_2=""

{configure_kernel_func}
{with_env_func}
{run_candidate_func}

configure_management_ai_dev_kernel_env
{invocation}
"""
        result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
        assert result.returncode == 0, f"Compose invocation failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    compose_events = [e for e in events if e.get("command") == "docker_compose"]
    assert len(compose_events) == 2, f"Expected 2 docker compose invocations, got {len(compose_events)}"

    root_env = compose_events[0]["env"]
    bff_env = compose_events[1]["env"]
    expected_openclaw_vars = {
        "PANTHEON_OPENCLAW_ANTHROPIC_API_KEY": synthetic_api_key,
        "PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID": synthetic_workspace_id,
    }
    _assert_expected_env_parity(root_env, expected_openclaw_vars, (), "root_rollout_openclaw_anthropic")
    _assert_expected_env_parity(bff_env, expected_openclaw_vars, (), "bff_recreate_openclaw_anthropic")
    assert root_env["PANTHEON_OPENCLAW_ANTHROPIC_API_KEY"] == bff_env["PANTHEON_OPENCLAW_ANTHROPIC_API_KEY"]
    assert root_env["PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID"] == bff_env["PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID"]


def test_openclaw_anthropic_env_optional_omission_and_transport_contracts(tmp_path: Path) -> None:
    """Verify optional omission defaults both Anthropic variables to empty strings without
    new auth gates, ssh_bash shell-quotes them, and dry-run logs only boolean configured status."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    env.pop("PANTHEON_OPENCLAW_ANTHROPIC_API_KEY", None)
    env.pop("PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID", None)
    env.pop("DEV_OPENCLAW_ANTHROPIC_API_KEY", None)
    env.pop("DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID", None)

    source = _read_deploy_script()
    configure_kernel_func = _extract_function(source, "configure_management_ai_dev_kernel_env")
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    root_invocation = _extract_root_rollout_invocation(source)
    bff_invocation = _extract_bff_recreate_invocation(source)

    for invocation in (root_invocation, bff_invocation):
        script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
prepare_dev_root_bff_dependencies() {{ :; }}
cutover_dev_root_operator_bff() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

DEPLOY_ENV="dev"
DEV_ASSISTANT_KERNEL_ENABLED="true"
DEV_ASSISTANT_CONTROL_MODE_STORE_PATH="/data/bff/mode.json"
DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH=""
DEV_ASSISTANT_CONTROL_IDLE_TTL_SECONDS="300"
DEV_BFF_STUB_CAPABILITIES="test"
DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN="token"
DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="true"
DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN=""
DEV_OPENCLAW_ANTHROPIC_API_KEY="${{DEV_OPENCLAW_ANTHROPIC_API_KEY:-}}"
DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID="${{DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}}"
DEV_OPENCLAW_OPENAI_API_KEY=""
DEV_OPENCLAW_OPENAI_API_KEY_2=""

{configure_kernel_func}
{with_env_func}
{run_candidate_func}

configure_management_ai_dev_kernel_env
{invocation}
"""
        result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
        assert result.returncode == 0, f"Optional omission execution failed: {result.stderr}"

    events = _read_recorded_events(events_file)
    compose_events = [e for e in events if e.get("command") == "docker_compose"]
    assert len(compose_events) == 2
    for idx, path_name in enumerate(("root_rollout_omitted", "bff_recreate_omitted")):
        _assert_expected_env_parity(
            compose_events[idx]["env"],
            {
                "PANTHEON_OPENCLAW_ANTHROPIC_API_KEY": "",
                "PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID": "",
            },
            (),
            path_name,
        )

    # Structural check for initial defaults, usage(), dry-run boolean redaction, and ssh_bash transport
    assert 'DEV_OPENCLAW_ANTHROPIC_API_KEY="${DEV_OPENCLAW_ANTHROPIC_API_KEY:-}"' in source
    assert 'DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID="${DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}"' in source
    usage_func = _extract_function(source, "usage")
    assert "DEV_OPENCLAW_ANTHROPIC_API_KEY" in usage_func
    assert "DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID" in usage_func
    assert (
        'info "dev_openclaw_anthropic_api_key_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY:-}" ]] && echo true || echo false)"'
        in source
    )
    assert (
        'info "dev_openclaw_anthropic_workspace_id_configured=$([[ -n "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}" ]] && echo true || echo false)"'
        in source
    )
    ssh_bash_prefix = source.split("ssh_bash() {\n", 1)[1].split("  run_remote_payload() {\n", 1)[0]
    assert 'command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_API_KEY=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_API_KEY:-}")"' in ssh_bash_prefix
    assert 'command_prefix+=" PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID=$(shell_quote "${PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID:-}")"' in ssh_bash_prefix


def test_source_refresh_taifex_and_twse_env_transport_and_unmerged_host_parity() -> None:
    source = _read_deploy_script()
    ssh_bash_body = source.split("ssh_bash() {\n", 1)[1].split("}\n\ncurl_with_retry()", 1)[0]
    ssh_prefix = ssh_bash_body.split("  run_remote_payload() {\n", 1)[0]

    assert 'command_prefix+=" PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=$(shell_quote "${SOURCE_REFRESH_ALLOWED_HOSTS}")"' in ssh_prefix
    assert 'command_prefix+=" SOURCE_INGEST_BOUNDED_CONNECTOR_ID=$(shell_quote "${SOURCE_REFRESH_CONNECTOR_ID}")"' in ssh_prefix
    assert 'command_prefix+=" SOURCE_INGEST_BOUNDED_DATASET=$(shell_quote "${SOURCE_REFRESH_DATASET}")"' in ssh_prefix
    assert 'PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=$(shell_quote "${PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS:-}")' in ssh_bash_body
    assert 'SOURCE_INGEST_BOUNDED_CONNECTOR_ID=$(shell_quote "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID:-}")' in ssh_bash_body
    assert 'SOURCE_INGEST_BOUNDED_DATASET=$(shell_quote "${SOURCE_INGEST_BOUNDED_DATASET:-}")' in ssh_bash_body

    # Egress-host init (from the egress mode through DEV_APP_DB_USER) must never auto-append a
    # direct-provider host: hosts come only from the explicit allowlist or the single Collector host.
    init_block = source.split('SOURCE_REFRESH_EGRESS_MODE="', 1)[1].split("DEV_APP_DB_USER=", 1)[0]
    assert 'SOURCE_REFRESH_ALLOWED_HOSTS="${PANTHEON_COLLECTOR_HOST}"' in init_block
    assert "twse.com.tw" not in init_block
    assert "tpex.org.tw" not in init_block
    assert "taifex.com.tw" not in init_block


@pytest.mark.parametrize("flag_value", ["off", "on"])
def test_paper_expression_layer_env_parity_across_root_bff_and_compensation_paths(
    tmp_path: Path, flag_value: str
) -> None:
    """Verify PANTHEON_DEV_PAPER_EXPRESSION_LAYER passes PANTHEON_PAPER_EXPRESSION_LAYER
    into every dev compose environment path that receives PANTHEON_BFF_CORS_ORIGINS
    (root rollout, bff-only recreate, and compensation/artifact driver)."""
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    env["PANTHEON_DEV_PAPER_EXPRESSION_LAYER"] = flag_value

    driver_stub = tmp_path / "stub_driver.py"
    driver_stub.write_text(
        f"""#!/usr/bin/env python3
import json, os, sys
events_file = {repr(str(events_file))}
with open(events_file, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"command": "artifact_driver", "argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
""",
        encoding="utf-8",
    )
    driver_stub.chmod(0o755)
    env["PANTHEON_DEV_ARTIFACT_DRIVER_PATH"] = str(driver_stub)
    env["PANTHEON_DEPLOY_PROJECT_ID"] = "pantheon-dev-20260902"
    env["PANTHEON_DEV_BFF_PUBLIC_HOST"] = "api.dev.mvl-cap.tw"
    env["PANTHEON_DEV_FE_PUBLIC_HOST"] = "app.dev.mvl-cap.tw"
    env["PANTHEON_DEV_ARTIFACT_COMPOSE_FILE"] = str(tmp_path / "docker-compose.yml")
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_ID"] = "cand-1"
    env["PANTHEON_DEV_ARTIFACT_RUN_ID"] = "100"
    env["PANTHEON_DEV_ARTIFACT_ATTEMPT"] = "1"
    env["PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA"] = "c" * 40
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA"] = "a" * 40
    env["PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA"] = "b" * 40
    env["PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA"] = "d" * 40
    env["PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA"] = "e" * 40
    env["PANTHEON_DEV_ARTIFACT_MANIFEST_PATH"] = str(tmp_path / "manifest.json")
    env["PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256"] = "0" * 64
    env["PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD"] = "3"

    source = _read_deploy_script()
    with_env_func = _extract_function(source, "with_dev_bff_runtime_env")
    run_candidate_func = _extract_function(source, "run_dev_candidate_compose")
    root_invocation = _extract_root_rollout_invocation(source)
    bff_invocation = _extract_bff_recreate_invocation(source)

    for invocation in (root_invocation, bff_invocation):
        script_payload = f"""#!/bin/bash
set -euo pipefail
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
rollback_dev_bff_on_failure() {{ echo "rollback: $*" >&2; exit 1; }}
validate_dev_candidate_override() {{ return 0; }}
cleanup_stale_compose_replacement_containers() {{ :; }}
prepare_dev_root_bff_dependencies() {{ :; }}
cutover_dev_root_operator_bff() {{ :; }}
retire_unselected_one_shot_service_containers() {{ :; }}
cap_dev_docker_builder_cache_after_build() {{ :; }}

{with_env_func}
{run_candidate_func}

{invocation}
"""
        result = subprocess.run(["bash", "-s"], input=script_payload, env=env, text=True, capture_output=True)
        assert result.returncode == 0, f"Compose invocation failed: {result.stderr}"

    driver_payload = f"""#!/bin/bash
set -euo pipefail
{with_env_func}

runtime_sha="${{PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}}"
compose_file="${{PANTHEON_DEV_ARTIFACT_COMPOSE_FILE}}"
artifact_scope="auto"
operation="restore"
candidate_args=()

with_dev_bff_runtime_env "${{runtime_sha}}" false \
  python3 "${{PANTHEON_DEV_ARTIFACT_DRIVER_PATH}}" "${{operation}}" \
    --scope "${{artifact_scope}}" \
    --environment dev --project-id "${{PANTHEON_DEPLOY_PROJECT_ID}}" --vm pantheon-dev-deploy \
    --candidate-id "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_ID}}" \
    --run-id "${{PANTHEON_DEV_ARTIFACT_RUN_ID}}" --attempt "${{PANTHEON_DEV_ARTIFACT_ATTEMPT}}" \
    --controller-sha "${{PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA}}" \
    --candidate-backend-sha "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA}}" \
    --candidate-frontend-sha "${{PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA}}" \
    --previous-backend-sha "${{PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA}}" \
    --previous-frontend-sha "${{PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA}}" \
    --compose-file "${{compose_file}}" \
    --manifest "${{PANTHEON_DEV_ARTIFACT_MANIFEST_PATH}}" \
    --manifest-sha256 "${{PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256}}" \
    --bff-url "https://${{PANTHEON_DEV_BFF_PUBLIC_HOST}}" \
    --fe-url "https://${{PANTHEON_DEV_FE_PUBLIC_HOST}}" \
    --guard-channel-fd "${{PANTHEON_DEV_ARTIFACT_GUARD_CHANNEL_FD}}" \
    "${{candidate_args[@]}}"
"""
    driver_res = subprocess.run(["bash", "-s"], input=driver_payload, env=env, text=True, capture_output=True)
    assert driver_res.returncode == 0, f"Compensation driver invocation failed: {driver_res.stderr}"

    events = _read_recorded_events(events_file)
    assert len(events) == 3
    for idx, label in enumerate(("root_rollout", "bff_recreate", "compensation_driver")):
        _assert_expected_env_parity(
            events[idx]["env"],
            {
                "PANTHEON_BFF_CORS_ORIGINS": "https://app.dev.mvl-cap.tw",
                "PANTHEON_PAPER_EXPRESSION_LAYER": flag_value,
            },
            (),
            f"{label}_{flag_value}",
        )

    ssh_bash_prefix = source.split("ssh_bash() {\n", 1)[1].split("  run_remote_payload() {\n", 1)[0]
    assert (
        'command_prefix+=" PANTHEON_DEV_PAPER_EXPRESSION_LAYER=$(shell_quote "$PANTHEON_DEV_PAPER_EXPRESSION_LAYER")"'
        in ssh_bash_prefix
    )



def _dev_deploy_step_env_block() -> str:
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    step = workflow.split("      - name: Deploy dev VM stack under lease\n", 1)[1]
    return step.split("        shell: /bin/bash", 1)[0]


def test_dev_deploy_step_maps_steady_collector_pull_var_to_env() -> None:
    # vars.* is not shell env: the deploy step must map the existing flag explicitly,
    # alongside the existing single PANTHEON_COLLECTOR_HOST mapping, with no new names.
    block = _dev_deploy_step_env_block()
    assert (
        "SOURCE_INGEST_STEADY_COLLECTOR_PULL: ${{ vars.SOURCE_INGEST_STEADY_COLLECTOR_PULL == 'true' && 'true' || 'false' }}"
        in block
    )
    assert "PANTHEON_COLLECTOR_HOST: ${{ vars.PANTHEON_COLLECTOR_HOST }}" in block
    # Bounded profile, egress allowlist and quotas stay untouched.
    assert "SOURCE_INGEST_CONTROLLER_MAX_TICKS: \"1\"" in block
    assert block.count("SOURCE_INGEST_STEADY_COLLECTOR_PULL") == 2  # comment + mapping


def test_model_chain_variable_reaches_every_deploy_path_and_refusal_is_advisory() -> None:
    """One repo/environment variable feeds deploy, restore, return and compensation."""
    workflow = (REPO_ROOT / ".github" / "workflows" / "nonprod-deploy.yml").read_text(encoding="utf-8")
    assert workflow.count("OPENCLAW_MODEL_CHAIN: ${{ vars.OPENCLAW_MODEL_CHAIN }}") == 2
    assert "inputs.OPENCLAW_MODEL_CHAIN" not in workflow  # a variable, never a dispatch input
    source = _read_deploy_script()
    assert 'OPENCLAW_MODEL_CHAIN=$(shell_quote "${OPENCLAW_MODEL_CHAIN:-}")' in source
    root_case = source.split("  root)\n", 1)[1].split("  bff)\n", 1)[0]
    # Exit 3 (chain refused, previous chain kept) is advisory; other failures still roll back.
    assert 'model_pool_rc}" -eq 3' in root_case
    assert 'rollback_dev_bff_on_failure "shared_model_pool"' in root_case


def test_openai_api_route_secrets_reach_every_deploy_path_without_dispatch_input() -> None:
    import yaml

    deploy = (Path(__file__).resolve().parents[1] / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    wf_text = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    for var in ("PANTHEON_OPENCLAW_OPENAI_API_KEY", "PANTHEON_OPENCLAW_OPENAI_API_KEY_2"):
        assert f'command_prefix+=" {var}=$(shell_quote "${{{var}:-}}")"' in deploy
        assert f'{var}="${{{var}:-}}" \\' in deploy  # exported to the compose invocation
    for n, suffix in ((1, ""), (2, "_2")):
        assert f'DEV_OPENCLAW_OPENAI_API_KEY{suffix}="${{DEV_OPENCLAW_OPENAI_API_KEY{suffix}:-}}"' in deploy
        # deploy, compensation and the dev-artifact steps all pass both secrets
        assert wf_text.count(f"DEV_OPENCLAW_OPENAI_API_KEY{suffix}: ${{{{ secrets.DEV_OPENCLAW_OPENAI_API_KEY{suffix} }}}}") >= 4
    inputs = yaml.safe_load(wf_text)[True]["workflow_dispatch"]["inputs"]
    assert len(inputs) <= 25
    assert not any("openai_api" in name.lower() for name in inputs)


def test_anthropic_second_key_reaches_every_deploy_path() -> None:
    root = Path(__file__).resolve().parents[1]
    deploy = (root / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    wf_text = (root / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    for var in ("PANTHEON_OPENCLAW_ANTHROPIC_API_KEY_2", "PANTHEON_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2"):
        assert f'command_prefix+=" {var}=$(shell_quote "${{{var}:-}}")"' in deploy
        assert f'{var}="${{{var}:-}}" \\' in deploy
    assert wf_text.count("DEV_OPENCLAW_ANTHROPIC_API_KEY_2: ${{ secrets.DEV_OPENCLAW_ANTHROPIC_API_KEY_2 }}") >= 4
    assert wf_text.count("DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2: ${{ vars.DEV_OPENCLAW_ANTHROPIC_WORKSPACE_ID_2 }}") >= 4
    assert "dev_openclaw_anthropic_api_key_2_configured=" in deploy


def _compose_service_block(name: str) -> str:
    text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    body = text.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"\n  [a-z0-9_-]+:\n", body, maxsplit=1)[0]


READ_GRANTS = {
    "EVOLUTION_READ_AUTH_TOKEN": "secrets",
    "PANTHEON_POSTMORTEMS_JWT_SECRET": "secrets",
    "PANTHEON_POSTMORTEMS_JWT_ISSUER": "vars",
    "PANTHEON_POSTMORTEMS_JWT_AUDIENCE": "vars",
    "POSTMORTEMS_DEFAULT_TENANT_ID": "vars",
}


def test_read_grants_use_dedicated_dev_inputs_and_preserve_compose_defaults() -> None:
    import yaml

    workflow_text = (REPO_ROOT / ".github/workflows/nonprod-deploy.yml").read_text()
    workflow = yaml.safe_load(workflow_text)
    deploy = _read_deploy_script()
    expected = {
        ("deploy-dev", "deploy"),
        ("deploy-dev", "deploy_compensation"),
        ("coordinate-dev-release", "final_artifact_verify"),
        ("coordinate-dev-release", "compensation"),
    }
    for name, context in READ_GRANTS.items():
        mapped = set()
        for job_id, job in workflow["jobs"].items():
            for step in job["steps"]:
                assert name not in step.get("run", "")
                if name in step.get("env", {}):
                    assert job["environment"] == "dev"
                    assert step["env"][name] == "${{ " + context + "." + name + " }}"
                    mapped.add((job_id, step["id"]))
        assert mapped == expected, name
        # Also guard diagnostics outside the executable transport harness.
        assert [line.strip() for line in deploy.splitlines() if name in line] == [
            f'command_prefix+=" {name}=$(shell_quote "${{{name}:-}}")"',
            f'{name}="${{{name}:-}}" \\',
        ]
        service = "evolution" if name == "EVOLUTION_READ_AUTH_TOKEN" else "postmortems"
        assert f"{name}: ${{{name}:-}}" in _compose_service_block(service)

    assert "POSTMORTEMS_READ_AUTH: ${POSTMORTEMS_READ_AUTH:-legacy_anonymous}" in _compose_service_block("postmortems")
    assert "POSTMORTEMS_READ_AUTH" not in deploy + workflow_text


@pytest.mark.parametrize("configured", [True, False])
def test_read_grants_cross_ssh_prefix_and_compose_without_log_or_fallback(
    tmp_path: Path, configured: bool
) -> None:
    bin_dir, events_file = _setup_stub_bin(tmp_path)
    env = _build_test_env(tmp_path, bin_dir)
    env.update(DEPLOY_ENV="dev", EVOLUTION_AUTH_TOKEN="writer-only", DEV_BFF_JWT_SECRET="bff-only")
    grants = {name: f"fixture-{i} '$ with spaces" for i, name in enumerate(READ_GRANTS)}
    if configured:
        env.update(grants)

    # Run only the real prefix builder, stopping before any SSH or payload.
    # Clear the runner inputs before replaying its shell-quoted assignments.
    # Keep them unexported so the Compose wrapper must forward each one.
    source = _read_deploy_script()
    prefix = source[source.index("ssh_bash() {"):source.index("  run_remote_payload() {")]
    payload = f"""
set -eo pipefail
{_extract_function(source, "info")}
{_extract_function(source, "shell_quote")}
{prefix}
  unset {" ".join(READ_GRANTS)}
  eval "${{command_prefix% bash -s}}"
}}
ssh_bash fixture zone dir root
set -u
validate_dev_candidate_override() {{ return 0; }}
{_extract_function(source, "memory_llm_bridge_env")}
{_extract_function(source, "with_dev_bff_runtime_env")}
{_extract_function(source, "run_dev_candidate_compose")}
with_dev_bff_runtime_env "$PANTHEON_DEPLOY_SHA" false run_dev_candidate_compose up -d
"""
    result = subprocess.run(["bash", "-s"], input=payload, env=env, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0
    events = _read_recorded_events(events_file)
    assert [e["command"] for e in events] == ["docker_compose"]
    for name, value in grants.items():
        assert events[0]["env"][name] == (value if configured else ""), name
        marker = value.split()[0]
        assert marker not in result.stdout + result.stderr
        assert marker not in " ".join(events[0]["argv"])
    assert "POSTMORTEMS_READ_AUTH" not in events[0]["env"]


def test_model_chain_variable_reaches_every_service_that_computes_routing() -> None:
    """Adapter, persona and operator-bff read the one variable; none falls back to the built-in default."""
    for service in ("openclaw-gateway-adapter", "persona", "operator-bff"):
        assert "OPENCLAW_MODEL_CHAIN: ${OPENCLAW_MODEL_CHAIN:-}" in _compose_service_block(service), service
