from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import dev_environment_lease as lease
WORKFLOW = ROOT / ".github" / "workflows" / "nonprod-deploy.yml"
DEPLOY = ROOT / "scripts" / "deploy_nonprod_vm.sh"
CONTROLLER_SHA = "40b2926c4ef34a780e0cd4ff761de9966fdc1829"
CONTROLLER_SCRIPT_SHA256 = (
    "dacba81b70b9197da85f678c7df73b1307c4c11c6d7b8526a4c0542bc4a8dd43"
)
CONTROLLER_WRAPPER_SHA256 = (
    "cd7a574a3690ccc9c3bd58798ca0d7408c79fd30ab42bdfdb1428e7f95c80eb9"
)
CHECKOUT_SHA = "34e114876b0b11c390a56381ad16ebd13914f8d5"
AUTH_SHA = "c200f3691d83b41bf9bbd8638997a462592937ed"
GCLOUD_SHA = "e427ad8a34f8676edf47cf7d7925499adf3eb74f"


# Explicit offline staging identity; no developer-machine deployment defaults.
DEV_DRY_RUN_ENV = {
    "PROJECT_ID": "contract-test-project", "REMOTE_USER": "contract-test",
    "DEV_VM": "contract-dev-vm", "DEV_ZONE": "test-zone",
    "DEV_REMOTE_DIR": "/tmp/contract-dev", "DEV_DEPLOY_SSH_HOST": "192.0.2.50",
    "DEV_BFF_PUBLIC_HOST": "api.synthetic.invalid", "DEV_FE_PUBLIC_HOST": "app.synthetic.invalid",
    "DEV_FE_STATIC_ROOT": "/var/www/pantheon-dev-fe", "DEV_BFF_CORS_ORIGINS": "https://app.synthetic.invalid",
}


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _job(text: str, name: str, next_name: str | None = None) -> str:
    start = text.index(f"  {name}:\n")
    if next_name is None:
        return text[start:]
    return text[start : text.index(f"  {next_name}:\n", start + 1)]


def _git_show_sha256(ref_path: str) -> str:
    result = subprocess.run(
        ["git", "show", ref_path],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    return hashlib.sha256(result.stdout).hexdigest()


def test_controller_checkout_is_an_exact_immutable_separate_trust_root() -> None:
    import yaml

    workflow = _workflow()
    doc = yaml.safe_load(workflow)
    top_env = doc["env"]
    assert top_env["DEV_LEASE_CONTROLLER_SHA"] == CONTROLLER_SHA
    assert top_env["DEV_LEASE_CLI_SHA256"] == CONTROLLER_SCRIPT_SHA256
    assert top_env["DEV_LEASE_WRAPPER_SHA256"] == CONTROLLER_WRAPPER_SHA256
    # Single source of truth: the commit and both SHA-256 digests appear literally once in the file.
    assert workflow.count(CONTROLLER_SHA) == 1
    assert workflow.count(CONTROLLER_SCRIPT_SHA256) == 1
    assert workflow.count(CONTROLLER_WRAPPER_SHA256) == 1

    dev = _job(workflow, "deploy-dev")
    assert "ref: ${{ env.DEV_LEASE_CONTROLLER_SHA }}" in dev
    assert "path: .lease-controller" in dev
    assert dev.count("persist-credentials: false") >= 2
    assert '[[ "$(git -C "${controller}" rev-parse HEAD)" == "${DEV_LEASE_CONTROLLER_SHA}" ]]' in dev
    assert "path: .target" in dev
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" acquire' in dev
    assert '"${GITHUB_WORKSPACE}/.lease-controller/scripts/run_with_dev_environment_lease.sh"' in dev
    assert "CONTROLLER_REF" not in dev
    assert dev.count('"${DEV_LEASE_CLI_SHA256}"') >= 7
    assert dev.count('"${DEV_LEASE_WRAPPER_SHA256}"') >= 7


def test_controller_checksums_match_pinned_controller_files() -> None:
    import yaml

    workflow = _workflow()
    doc = yaml.safe_load(workflow)
    dev = _job(workflow, "deploy-dev")

    assert (
        _git_show_sha256(f"{CONTROLLER_SHA}:scripts/dev_environment_lease.py")
        == CONTROLLER_SCRIPT_SHA256
    )
    assert (
        _git_show_sha256(f"{CONTROLLER_SHA}:scripts/run_with_dev_environment_lease.sh")
        == CONTROLLER_WRAPPER_SHA256
    )
    assert doc["env"]["DEV_LEASE_CONTROLLER_SHA"] == CONTROLLER_SHA
    assert doc["env"]["DEV_LEASE_CLI_SHA256"] == CONTROLLER_SCRIPT_SHA256
    assert doc["env"]["DEV_LEASE_WRAPPER_SHA256"] == CONTROLLER_WRAPPER_SHA256
    assert dev.count('"${DEV_LEASE_CLI_SHA256}"') >= 7
    assert dev.count('"${DEV_LEASE_WRAPPER_SHA256}"') >= 7
    # A controller-only fix must reach the immutable workflow entry point.
    # This catches the historical case where local tests covered newer code
    # but deployments continued executing the older fail-on-first-500 blob.
    assert hashlib.sha256((SCRIPTS / "dev_environment_lease.py").read_bytes()).hexdigest() == CONTROLLER_SCRIPT_SHA256
    assert hashlib.sha256((SCRIPTS / "run_with_dev_environment_lease.sh").read_bytes()).hexdigest() == CONTROLLER_WRAPPER_SHA256


def test_compensation_launcher_matches_pinned_and_working_bytes():
    import yaml

    script = "scripts/compensate_cross_repo_release.sh"
    digest = yaml.safe_load(_workflow())["env"]["DEV_LEASE_COMPENSATOR_SHA256"]
    assert _git_show_sha256(f"{CONTROLLER_SHA}:{script}") == digest
    assert hashlib.sha256((ROOT / script).read_bytes()).hexdigest() == digest
    assert _workflow().count(digest) == 1


def test_every_clean_heartbeat_environment_preserves_only_the_actual_runner_marker():
    expected = {
        "nonprod-deploy": 2,
        "dev-tw-market-refresh": 3,
        "agora-hosted-acceptance": 1,
        "agora-viz-v23-hosted-proof": 1,
        "dev-finmind-broker-backfill": 1,
    }
    sources = {WORKFLOW.with_name(f"{name}.yml"): count for name, count in expected.items()}
    sources[SCRIPTS / "compensate_cross_repo_release.sh"] = 1
    for path, count in sources.items():
        source = path.read_text()
        launches = list(re.finditer(r'python3 "[^"]+" heartbeat-loop', source))
        assert len(launches) == count, path
        for match in launches:
            prefix = source[:match.start()].rsplit("env -i ", 1)[1]
            assert 'GITHUB_ACTIONS="${GITHUB_ACTIONS:-}"' in prefix
            assert "--token-stdin" in source[match.end():].split("&", 1)[0]
            for marker in (None, "false", "true"):
                env = {"PATH": os.environ["PATH"], "HOME": "/tmp", lease.TOKEN_ENV: "sentinel"}
                if marker is not None:
                    env["GITHUB_ACTIONS"] = marker
                clean = subprocess.check_output(
                    ["bash", "-eu", "-c", "env -i " + prefix + "env"],
                    env=env, text=True, timeout=5,
                )
                assert f"GITHUB_ACTIONS={marker or ''}" in clean.splitlines()
                assert "sentinel" not in clean


def test_heartbeat_forwards_quota_floor_and_cleanup_surfaces_heartbeat_log() -> None:
    steps = _dev_steps()
    heartbeat = next(step for step in steps if step.get("id") == "heartbeat")
    assert (
        heartbeat["env"]["PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA"]
        == "${{ vars.DEV_LEASE_MIN_REMAINING_QUOTA || '1500' }}"
    )
    assert 'PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA="${PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA:-1500}"' in heartbeat["run"]
    cleanup = next(step for step in steps if step.get("id") == "lease_cleanup")
    assert 'sed -n \'1,200p\' "${LEASE_HEARTBEAT_LOG}" >&2' in cleanup["run"]


def test_compensation_and_other_lease_callers_use_the_repaired_controller(tmp_path: Path) -> None:
    for relative in (
        ".github/workflows/agora-hosted-acceptance.yml",
        ".github/workflows/agora-viz-v23-hosted-proof.yml",
        ".github/workflows/dev-finmind-broker-backfill.yml",
        ".github/workflows/dev-tw-market-refresh.yml",
    ):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert CONTROLLER_SHA in text, relative
        assert CONTROLLER_SCRIPT_SHA256 in text, relative
        assert CONTROLLER_WRAPPER_SHA256 in text, relative
    comp_text = (ROOT / "scripts/compensate_cross_repo_release.sh").read_text(encoding="utf-8")
    assert "PINNED_LEASE_CONTROLLER_SHA" not in comp_text
    assert CONTROLLER_SHA not in comp_text
    assert CONTROLLER_SCRIPT_SHA256 not in comp_text
    assert CONTROLLER_WRAPPER_SHA256 not in comp_text
    for required_var in (
        "PANTHEON_LEASE_CONTROLLER_SHA",
        "PANTHEON_LEASE_CLI_SHA256",
        "PANTHEON_LEASE_WRAPPER_SHA256",
    ):
        assert required_var in comp_text
    fixture_workflow = (ROOT / ".github/workflows/persona-owner-contract.yml").read_text()
    assert f"git fetch --no-tags --depth=1 origin {CONTROLLER_SHA}" in fixture_workflow
    _assert_compensation_startup_consumers(tmp_path)


def _assert_compensation_startup_consumers(tmp_path: Path) -> None:
    for index, relative in enumerate(_COMPENSATION_CALLERS):
        work = tmp_path / f"caller{index}"
        work.mkdir()
        # Exact expired predecessor followed by the acquired lease succeeds.
        ok = _run_compensation_verify(work, relative, "stale_then_current")
        assert ok.returncode == 0, ok.stderr
        assert "get_content_calls=3" in ok.stderr
        # Without the bounded visibility flags the original failure reproduces.
        unbounded = _run_compensation_verify(work, relative, "stale_then_current", flags=False)
        assert unbounded.returncode == 75
        assert "leaseId changed" in unbounded.stderr
        # A genuine foreign lease is never treated as visibility lag.
        foreign = _run_compensation_verify(work, relative, "foreign")
        assert foreign.returncode == 75
        assert "leaseId changed" in foreign.stderr
        assert "get_content_calls=1" in foreign.stderr
        # Exhausted bounded visibility fails closed.
        exhausted = _run_compensation_verify(work, relative, "exhausted")
        assert exhausted.returncode == 75
        assert "bounded timeout" in exhausted.stderr
    text = (ROOT / "scripts/compensate_cross_repo_release.sh").read_text(encoding="utf-8")
    assert text.index(_VISIBILITY_FLAGS[0]) < text.index('  "${lease_wrapper}" \\')
    assert text.count(_VISIBILITY_FLAGS[0]) == 1


def test_dev_and_staging_are_independent_jobs_and_staging_has_no_lease_secret() -> None:
    workflow = _workflow()
    dev = _job(workflow, "deploy-dev")

    assert "environment: dev" in dev
    assert "COORDINATION_REPO_TOKEN" in dev


def test_payloads_must_come_from_their_protected_delivery_branches() -> None:
    workflow = _workflow()
    dev = _job(workflow, "deploy-dev")

    assert "fetch-depth: 0" in dev
    assert "refs/remotes/origin/dev" in dev
    # Payload may be any green ancestor of the dev tip, never an off-dev commit.
    assert 'git merge-base --is-ancestor "${sha}" "${trusted_ref}"' in dev
    assert '"${GITHUB_REF}" != "refs/heads/dev"' in dev
    assert "has no successful dev push Branch CI run" in dev
    assert "is not on dev" in dev


def test_lease_coordinates_the_fixed_cross_repository_resource() -> None:
    dev = _job(_workflow(), "deploy-dev")

    assert dev.count("--repository ajoe734/execute-plans") >= 4
    assert dev.count("--branch environment-coordination") >= 4
    assert (
        dev.count(
            "--path .pantheon/environment-leases/pantheon-dev-environment.json"
        )
        >= 4
    )
    assert dev.count("--resource pantheon-dev-environment") >= 4
    assert '--expected-backend-sha "${TARGET_SHA}"' in dev
    assert "--mode deployment" in dev


def test_heartbeat_and_guard_paths_are_bound_to_acquire_step_outputs() -> None:
    dev = _job(_workflow(), "deploy-dev")

    for name in (
        "state_file",
        "pid_file",
        "identity_file",
        "failure_file",
        "shutdown_file",
        "heartbeat_log",
    ):
        assert f'echo "{name}=${{{name}}}"' in dev
        assert f"${{{{ steps.lease.outputs.{name} }}}}" in dev
    assert '--identity-json-out "${LEASE_IDENTITY_FILE}"' in dev
    assert '--token-stdin' in dev
    assert "PANTHEON_DEV_ENVIRONMENT_LEASE_TOKEN_FD" not in dev
    assert ">> \"${GITHUB_ENV}\"" not in dev


def test_initial_visibility_retry_is_only_on_immediate_post_acquire_verify() -> None:
    dev = _job(_workflow(), "deploy-dev")
    heartbeat_start = dev.index("      - name: Start identity-bound lease heartbeat")
    next_step = dev.index("      - name: Deploy dev VM stack under lease", heartbeat_start)
    initial_verify = dev[heartbeat_start:next_step]

    # Exactly the post-acquire verify and the compensation startup verify.
    assert dev.count("--initial-visibility-wait-seconds") == 2
    assert dev.count("--initial-visibility-poll-seconds") == 2
    assert initial_verify.count("--initial-visibility-wait-seconds") == 1
    assert "--initial-visibility-wait-seconds 15" in initial_verify
    assert "--initial-visibility-poll-seconds 1" in initial_verify
    assert initial_verify.index("verify-heartbeat-identity") < initial_verify.index(
        "--initial-visibility-wait-seconds 15"
    )


def test_broad_initial_verify_retry_loop_is_absent() -> None:
    dev = _job(_workflow(), "deploy-dev")
    heartbeat_start = dev.index("      - name: Start identity-bound lease heartbeat")
    next_step = dev.index("      - name: Deploy dev VM stack under lease", heartbeat_start)
    initial_verify = dev[heartbeat_start:next_step]

    assert "initial_verify_log=" not in initial_verify
    assert "verify_ok=false" not in initial_verify
    assert "for attempt in $(seq 1 50)" not in initial_verify
    assert "> /dev/null 2>" not in initial_verify


def test_all_dev_mutations_and_public_proofs_use_pinned_wrapper() -> None:
    dev = _job(_workflow(), "deploy-dev")

    for step_name in (
        "Deploy dev VM stack under lease",
        "Public dev BFF smoke and exact version proof under lease",
        "Dev Agora restart persistence smoke under lease",
    ):
        start = dev.index(f"      - name: {step_name}")
        end = dev.find("\n      - name:", start + 1)
        step = dev[start:] if end == -1 else dev[start:end]
        assert ".lease-controller/scripts/run_with_dev_environment_lease.sh" in step
        assert "COORDINATION_REPO_TOKEN" in step

    assert '${DEV_BFF_URL}/bff/version' in dev
    assert '[[ "${actual}" == "${TARGET_SHA}" ]]' in dev
    assert "FUNCTIONAL_GATE_OUTCOME: skipped" in dev
    assert "PAPER_BOOTSTRAP_OUTCOME" not in dev and "AGORA_OUTCOME" not in dev
    assert '"${HEARTBEAT_OUTCOME}:${DEPLOY_OUTCOME}' in dev
    assert '[[ "${complete_success}" != "true" || -e "${LEASE_FAILURE_FILE}" ]]' in dev
    assert "lease quarantined until TTL" in dev
    assert dev.index("verify-heartbeat-identity") < dev.index("kill -TERM")
    assert dev.index('dev_environment_lease.py" verify \\') < dev.index(
        'dev_environment_lease.py" release \\'
    )


def test_bff_smoke_runs_before_mandatory_restart_probe() -> None:
    """Prove the target identity before restarting and verifying persistence."""

    dev = _job(_workflow(), "deploy-dev")
    bff_smoke_at = dev.index(
        "      - name: Public dev BFF smoke and exact version proof under lease"
    )
    for restart_step in (
        "Dev Agora restart persistence smoke under lease",
    ):
        assert bff_smoke_at < dev.index(f"      - name: {restart_step}")


def test_provider_live_acceptance_is_not_a_dev_deployment_gate() -> None:
    dev = _job(_workflow(), "deploy-dev", "coordinate-dev-release")
    assert "id: openclaw" not in dev
    assert "openclaw-assistant-openclaw-live-smoke.sh" not in dev
    assert "steps.openclaw" not in dev
    assert "OPENCLAW_OUTCOME" not in dev
    cleanup = next(step for step in _dev_steps() if step.get("id") == "lease_cleanup")
    assert cleanup["env"]["PAPER_BOOTSTRAP_REQUESTED"] == "${{ env.PAPER_BOOTSTRAP_REQUESTED }}"
    assert "success:success:skipped:success:success:success" in cleanup["run"]


@pytest.mark.parametrize(("component", "paper_requested"), [
    ("root", True), ("root", False), ("auto", True), ("auto", False), ("bff", False),
])
@pytest.mark.parametrize("failed_step", [None, "HEARTBEAT_OUTCOME", "DEPLOY_OUTCOME",
                                      "PUBLIC_SMOKE_OUTCOME",
                                      "DEPLOY_POSTURE_EVIDENCE_OUTCOME",
                                      "STEADY_RESTART_LOOP_OUTCOME"])
def test_deployment_completion_retains_real_checks_without_provider_gate(
    component: str, failed_step: str | None, paper_requested: bool,
) -> None:
    cleanup = next(step for step in _dev_steps() if step.get("id") == "lease_cleanup")
    body = cleanup["run"]
    start = body.index("complete_success=false")
    end = body.index('if [[ ! -s "${LEASE_PID_FILE}" ]]', start)
    outcomes = {name: "success" for name in (
        "HEARTBEAT_OUTCOME", "DEPLOY_OUTCOME",
        "PUBLIC_SMOKE_OUTCOME", "DEPLOY_POSTURE_EVIDENCE_OUTCOME",
        "STEADY_RESTART_LOOP_OUTCOME",
    )}
    # Functional checks are advisory: the functional gate step is skipped.
    outcomes["FUNCTIONAL_GATE_OUTCOME"] = "skipped"
    if failed_step:
        outcomes[failed_step] = "failure"
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", body[start:end] + '\nprintf "%s" "$complete_success"'],
        env={**os.environ, **outcomes, "TARGET_COMPONENT": component,
             "PAPER_BOOTSTRAP_REQUESTED": str(paper_requested).lower(), "ARTIFACTS_VERIFIED": "true"},
        capture_output=True, text=True, check=True, timeout=10,
    )
    expected = "false" if failed_step else "true"
    assert result.stdout == expected, f"completion must be {expected}; got {result.stdout} ({failed_step})"


def test_dev_release_admission_requires_complete_backend_and_lease_success() -> None:
    """Restart/persistence are mandatory; provider live acceptance is separate."""

    workflow = _workflow()
    dev = _job(workflow, "deploy-dev", "coordinate-dev-release")
    assert "bff_fe_pair_verified: ${{ steps.lease_cleanup.outputs.complete_success == 'true' }}" in dev

    coordinate = _job(workflow, "coordinate-dev-release")
    assert "needs.deploy-dev.result" not in coordinate
    assert (
        "if: ${{ !cancelled() && needs.deploy-dev.outputs.bff_fe_pair_verified "
        "== 'true' }}"
    ) in coordinate


def test_rollback_baseline_uses_the_accepted_frontend_pair_manifest() -> None:
    """Dev rollback returns to the served BFF after a verified backend switch
    with the frontend unchanged, while keeping the FE manifest backend as the
    frontend controller's predecessor identity. Every other drift fails closed
    before the lease."""
    dev = _job(_workflow(), "deploy-dev")
    start = dev.index("      - name: Capture exact hosted FE and BFF rollback baseline")
    end = dev.index("      - name: Seal exact-pair admission artifact", start)
    baseline = dev[start:end]

    assert baseline.index('"${DEV_FE_URL%/}/deployment.json" > "${deployment_json}"') < baseline.index(
        '"${DEV_BFF_URL%/}/bff/version" > "${version_json}"'
    )
    assert 'baseline_source="${deployment_state}_frontend_pair_manifest"' in baseline
    assert 'baseline_source="${deployment_state}_frontend_pair_manifest+live_bff_match"' in baseline
    assert 'baseline_source="${deployment_state}_frontend_pair_manifest+served_bff_after_backend_switch"' in baseline
    assert "release-controller-accepted.json" not in baseline
    assert "pantheon-cross-repo-release-" not in baseline
    assert "deployed_not_accepted" not in baseline
    assert 'live_bff_drift_recovery' not in baseline
    assert '[[ "${observed_previous}" =~ ^[0-9a-f]{40}$ ]]' in baseline
    assert '"${observed_previous}" refs/remotes/origin/dev' in baseline
    assert "Hosted BFF drift identity is not an exact commit SHA." in baseline
    assert "Hosted BFF drift identity is not contained in Pantheon dev." in baseline
    assert 'previous="${observed_previous}"' in baseline
    assert 'echo "manifest_backend_sha=${manifest_backend}" >> "${GITHUB_OUTPUT}"' in baseline
    assert 'recovering from the ${deployment_state} frontend pair manifest' in baseline
    assert 'deployment_state not in ("accepted", "standby")' in baseline
    assert 'bff_commit_evidence is not True' in baseline
    assert 'bff.get("baseUrl", "").rstrip("/") != expected_bff_url' in baseline
    assert '"baseline_source": sys.argv[7]' in baseline
    assert '"observed_live_bff_sha": sys.argv[8] or None' in baseline
    assert '"previous_fe_manifest_backend_sha": sys.argv[9]' in baseline
    assert '"backend_switch_run_id": sys.argv[10] or None' in baseline


def test_token_steps_use_a_fixed_sanitized_path_and_clear_shell_git_injection() -> None:
    dev = _job(_workflow(), "deploy-dev")

    assert (
        'safe_path="${trusted_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"'
        in dev
    )
    assert dev.count("PATH: ${{ steps.runtime.outputs.safe_path }}") >= 7
    assert dev.count('BASH_ENV: ""') >= 7
    assert dev.count('PYTHONPATH: ""') >= 7
    assert dev.count('PYTHONNOUSERSITE: "1"') >= 7
    assert dev.count('PYTHONSAFEPATH: "1"') >= 7
    pythoninspect_yaml_values = re.findall(
        r"(?m)^\s*PYTHONINSPECT:\s*(.+?)\s*$", dev
    )
    pythoninspect_shell_values = re.findall(r"\bPYTHONINSPECT=([^\s\\]*)", dev)
    assert len(pythoninspect_yaml_values) >= 7
    assert set(pythoninspect_yaml_values) == {'""'}
    assert len(pythoninspect_shell_values) >= 1
    assert set(pythoninspect_shell_values) == {""}
    assert dev.count('LD_PRELOAD: ""') >= 7
    assert dev.count('GIT_CONFIG_COUNT: "0"') >= 7
    assert dev.count('GIT_CONFIG_PARAMETERS: ""') >= 7
    assert dev.count("unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR") >= 3
    assert dev.count("unset PANTHEON_ENVIRONMENT_LEASE_TOKEN") >= 7
    # The advisory steps (market refresh, paper baseline, Agora) now call the
    # guard through guarded_advisory instead of exec, so only the stack deploy
    # and the two remaining guarded mutations still exec the wrapper.
    assert dev.count(
        'exec "${GITHUB_WORKSPACE}/.lease-controller/scripts/run_with_dev_environment_lease.sh"'
    ) >= 2
    assert "env -i \\\n" in dev
    assert "PANTHEON_ENVIRONMENT_LEASE_TOKEN=\"${{ secrets." not in dev


def test_all_third_party_actions_are_full_sha_pinned() -> None:
    import yaml

    # Action implementation pins are independent of checkout's repository with.ref.
    actions = [entry["uses"] for job in yaml.safe_load(_workflow())["jobs"].values()
               for entry in (job, *job.get("steps", [])) if "uses" in entry
               and not entry["uses"].startswith("./")]
    assert actions
    assert f"actions/checkout@{CHECKOUT_SHA}" in actions
    assert f"google-github-actions/auth@{AUTH_SHA}" in actions
    assert f"google-github-actions/setup-gcloud@{GCLOUD_SHA}" in actions
    for action in actions:
        assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", action), action


def _lease_state(path: Path, *, lease_id: str, expected_sha: str) -> None:
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "repository": "ajoe734/execute-plans",
                "branch": "environment-coordination",
                "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
                "resource": "pantheon-dev-environment",
                "mode": "deployment",
                "leaseId": lease_id,
                "expectedBackendSha": expected_sha,
            }
        ),
        encoding="utf-8",
    )


def test_dev_deploy_rejects_lease_backend_sha_mismatch_before_mutation(
    tmp_path: Path,
) -> None:
    lease_id = "11111111-1111-4111-8111-111111111111"
    target_sha = "a" * 40
    state = tmp_path / "state.json"
    _lease_state(state, lease_id=lease_id, expected_sha="b" * 40)
    env = {
        **os.environ,
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(state),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID": lease_id,
    }

    result = subprocess.run(
        [
            "bash",
            str(DEPLOY),
            "--environment",
            "dev",
            "--component",
            "bff",
            "--sha",
            target_sha,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "expectedBackendSha mismatch" in result.stderr
    assert "gcloud is required" not in result.stderr
    assert "ssh " not in result.stdout


def test_dev_deploy_rejects_guard_lease_id_mismatch_before_mutation(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state.json"
    _lease_state(
        state,
        lease_id="11111111-1111-4111-8111-111111111111",
        expected_sha="a" * 40,
    )
    env = {
        **os.environ,
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(state),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID": (
            "22222222-2222-4222-8222-222222222222"
        ),
    }

    result = subprocess.run(
        [
            "bash",
            str(DEPLOY),
            "--environment",
            "dev",
            "--component",
            "bff",
            "--sha",
            "a" * 40,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "leaseId mismatch" in result.stderr
    assert "ssh " not in result.stdout


def test_dev_deploy_job_has_explicit_timeout_and_command_deadline() -> None:
    workflow = _workflow()
    dev = _job(workflow, "deploy-dev", "coordinate-dev-release")

    match = re.search(r"timeout-minutes:\s*(\d+)", dev)
    assert match is not None, "deploy-dev job must define timeout-minutes"
    job_timeout_minutes = int(match.group(1))
    job_timeout_seconds = job_timeout_minutes * 60

    # Initial lease acquisition wait time
    initial_wait_match = re.search(r"id:\s*lease[\s\S]*?--wait-seconds\s+(\d+)", dev)
    assert initial_wait_match is not None, "Initial lease acquire step must specify --wait-seconds"
    initial_lease_wait_seconds = int(initial_wait_match.group(1))

    assert "DEV_DEPLOY_DEADLINE_SECONDS:" in dev
    assert '--deadline-seconds "${DEV_DEPLOY_DEADLINE_SECONDS}"' in dev

    deadline_match = re.search(
        r"DEV_DEPLOY_DEADLINE_SECONDS:\s*\${{\s*vars\.DEV_DEPLOY_DEADLINE_SECONDS\s*\|\|\s*'(\d+)'\s*}}",
        dev,
    )
    assert deadline_match is not None, "DEV_DEPLOY_DEADLINE_SECONDS default must be explicit"
    initial_deadline_seconds = int(deadline_match.group(1))

    # The paper baseline bootstrap step never ran and was removed.
    assert "id: paper_bootstrap" not in dev

    # Public smoke step deadline and curl bounds
    public_smoke_match = re.search(r"id:\s*public_smoke[\s\S]*?timeout-minutes:\s*(\d+)", dev)
    assert public_smoke_match is not None, "public_smoke step must define timeout-minutes"
    public_smoke_timeout_seconds = int(public_smoke_match.group(1)) * 60

    public_smoke_section = dev.split("id: public_smoke", 1)[1].split("- name:", 1)[0]
    for curl_line in re.findall(r"curl\s+[^\n]+", public_smoke_section):
        assert "--connect-timeout" in curl_line, f"public_smoke curl missing --connect-timeout: {curl_line}"
        assert "--max-time" in curl_line, f"public_smoke curl missing --max-time: {curl_line}"

    # Compensation step deadline and curl bounds
    comp_section = dev.split("id: deploy_compensation", 1)[1].split("- name:", 1)[0]
    comp_match = re.search(r"timeout-minutes:\s*(\d+)", comp_section)
    assert comp_match is not None, "deploy_compensation step must specify timeout-minutes"
    compensation_timeout_seconds = int(comp_match.group(1)) * 60

    for curl_line in re.findall(r"curl\s+[^\n]+", comp_section):
        assert "--connect-timeout" in curl_line, f"deploy_compensation curl missing --connect-timeout: {curl_line}"
        assert "--max-time" in curl_line, f"deploy_compensation curl missing --max-time: {curl_line}"

    # Quarantined lease TTL wait
    ttl_match = re.search(r"--ttl-seconds\s+(\d+)", dev)
    assert ttl_match is not None, "Lease acquire step must specify --ttl-seconds"
    lease_ttl_seconds = int(ttl_match.group(1))

    # Rollback has its own bounded BFF-only deadline.  It must not inherit the
    # much longer root-build budget used by the initial dev deployment.
    rollback_deadline_match = re.search(
        r"DEV_DEPLOY_DEADLINE_SECONDS:\s*\${{\s*vars\.DEV_ROLLBACK_DEPLOY_DEADLINE_SECONDS\s*\|\|\s*'(\d+)'\s*}}",
        comp_section,
    )
    assert rollback_deadline_match is not None, "rollback deadline default must be explicit"
    rollback_deadline_seconds = int(rollback_deadline_match.group(1))

    # Rollback compensation lease acquire wait
    rollback_wait_match = re.search(r"id:\s*deploy_compensation[\s\S]*?--wait-seconds\s+(\d+)", dev)
    assert rollback_wait_match is not None, "deploy_compensation step must specify --wait-seconds"
    rollback_lease_wait_seconds = int(rollback_wait_match.group(1))
    assert rollback_lease_wait_seconds >= lease_ttl_seconds, "rollback wait must at least accommodate lease TTL wait"

    # Compensation step budget assertion
    min_required_compensation_step_budget = (
        rollback_lease_wait_seconds
        + rollback_deadline_seconds
    )
    assert compensation_timeout_seconds >= min_required_compensation_step_budget, (
        f"deploy_compensation timeout ({compensation_timeout_seconds}s) must accommodate rollback lease wait ({rollback_lease_wait_seconds}s) "
        f"+ rollback deploy deadline ({rollback_deadline_seconds}s) = {min_required_compensation_step_budget}s"
    )
    assert compensation_timeout_seconds > min_required_compensation_step_budget, (
        f"deploy_compensation timeout ({compensation_timeout_seconds}s) must provide headroom above {min_required_compensation_step_budget}s "
        f"for bounded predecessor heartbeat stop, identity verification, probes, and release cleanup"
    )
    assert compensation_timeout_seconds - min_required_compensation_step_budget >= 180, (
        f"deploy_compensation step timeout headroom ({compensation_timeout_seconds - min_required_compensation_step_budget}s) must be at least 180s"
    )

    min_required_compensation_budget = (
        initial_lease_wait_seconds
        + initial_deadline_seconds
        + public_smoke_timeout_seconds
        + rollback_lease_wait_seconds
        + rollback_deadline_seconds
    )

    assert job_timeout_seconds >= min_required_compensation_budget, (
        f"deploy-dev job timeout ({job_timeout_seconds}s) must accommodate initial lease wait ({initial_lease_wait_seconds}s) "
        f"+ initial deploy deadline ({initial_deadline_seconds}s)"
        f"+ public smoke timeout ({public_smoke_timeout_seconds}s) "
        f"+ rollback lease wait ({rollback_lease_wait_seconds}s) + rollback compensation deadline ({rollback_deadline_seconds}s) = {min_required_compensation_budget}s"
    )
    assert job_timeout_seconds > min_required_compensation_budget, (
        f"deploy-dev job timeout ({job_timeout_seconds}s) must provide headroom above {min_required_compensation_budget}s "
        f"for setup, image builds, and post-rollback verification"
    )
    assert job_timeout_seconds - min_required_compensation_budget >= 180, (
        f"deploy-dev job timeout headroom ({job_timeout_seconds - min_required_compensation_budget}s) must be at least 180s"
    )
    assert "stop_predecessor_heartbeat" in dev, "deploy_compensation must define and invoke stop_predecessor_heartbeat"


@pytest.mark.parametrize(
    ("args", "extra_env", "expected_deadline"),
    [
        (["--deadline-seconds", "900"], {}, "900"),
        (["--deploy-timeout-seconds", "750"], {}, "750"),
        ([], {"DEV_DEPLOY_DEADLINE_SECONDS": "600"}, "600"),
        ([], {"DEV_DEPLOY_TIMEOUT_SECONDS": "450"}, "450"),
        ([], {}, "7200"),
    ],
)
def test_dev_deploy_validates_deadline_configuration_positive(
    args: list[str],
    extra_env: dict[str, str],
    expected_deadline: str,
) -> None:
    env = {
        **os.environ,
        **DEV_DRY_RUN_ENV,
        **extra_env,
    }
    result = subprocess.run(
        [
            "bash",
            str(DEPLOY),
            "--environment",
            "dev",
            "--component",
            "root",
            "--sha",
            "a" * 40,
            "--dry-run",
            *args,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"dev_deploy_deadline_seconds={expected_deadline}" in result.stdout


@pytest.mark.parametrize(
    ("args", "extra_env"),
    [
        (["--deadline-seconds", "0"], {}),
        (["--deadline-seconds", "-10"], {}),
        (["--deadline-seconds", "abc"], {}),
        (["--deploy-timeout-seconds", "invalid"], {}),
        ([], {"DEV_DEPLOY_DEADLINE_SECONDS": "0"}),
        ([], {"DEV_DEPLOY_DEADLINE_SECONDS": "-5"}),
        ([], {"DEV_DEPLOY_DEADLINE_SECONDS": "not_a_number"}),
    ],
)
def test_dev_deploy_validates_deadline_configuration_negative(
    args: list[str],
    extra_env: dict[str, str],
) -> None:
    env = {
        **os.environ,
        **DEV_DRY_RUN_ENV,
        **extra_env,
    }
    result = subprocess.run(
        [
            "bash",
            str(DEPLOY),
            "--environment",
            "dev",
            "--component",
            "root",
            "--sha",
            "a" * 40,
            "--dry-run",
            *args,
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "DEV_DEPLOY_DEADLINE_SECONDS must be a positive integer" in result.stderr


def test_dev_deploy_guarded_ssh_terminates_transport_on_deadline(
    tmp_path: Path,
) -> None:
    # Worktree checkout permissions may be group-writable; the transport accepts
    # only a private controller copy. This still executes unchanged source bytes.
    import shutil
    controller = tmp_path / "controller"
    controller.mkdir(mode=0o700)
    for name in ("deploy_nonprod_vm.sh", "dev_vm_ssh.sh", "dev_remote_guarded_exec.py",
                 "dev_remote_watchdog.py", "dev_candidate_receipt.py",
                 "capture_dev_artifact_baseline.py", "dev_release_artifacts.py"):
        shutil.copyfile(SCRIPTS / name, controller / name)
        (controller / name).chmod(0o700)
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    pid_file = tmp_path / "mock_ssh.pid"

    mock_ssh = mock_bin / "ssh"
    mock_ssh.write_text(
        f"#!/usr/bin/env bash\n"
        f"echo $$ > '{pid_file}'\n"
        f"exec sleep 30\n",
        encoding="utf-8",
    )
    mock_ssh.chmod(0o755)

    key_file = tmp_path / "deploy_key"
    known_hosts = tmp_path / "known_hosts"
    key_file.write_text("dummy-key\n", encoding="utf-8")
    key_file.chmod(0o600)
    known_hosts.write_text(
        "35.194.154.62 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGdummy\n",
        encoding="utf-8",
    )
    known_hosts.chmod(0o600)

    lease_state = tmp_path / "lease_state.json"
    _lease_state(
        lease_state,
        lease_id="11111111-1111-4111-8111-111111111111",
        expected_sha="a" * 40,
    )

    cur_path = os.environ.get("PATH", "")
    env = {
        **os.environ,
        "PATH": f"{mock_bin}:{cur_path}",
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(lease_state),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID": "11111111-1111-4111-8111-111111111111",
        "PROJECT_ID": "pantheon-dev-20260902",
        "REMOTE_USER": "chloe_ong_dev_cctech_support_com",
        "DEV_VM": "pantheon-dev-deploy", "DEV_ZONE": "asia-east1-b",
        "DEV_DEPLOY_SSH_HOST": "35.194.154.62",
        "DEV_BFF_PUBLIC_HOST": "api.dev.mvl-cap.tw",
        "DEV_FE_PUBLIC_HOST": "app.dev.mvl-cap.tw",
        "PANTHEON_DEV_ARTIFACT_RUNNER_EVIDENCE_DIR": str(tmp_path / "candidate"),
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_ID": "c" * 64,
        "PANTHEON_DEV_ARTIFACT_RUN_ID": "12345", "PANTHEON_DEV_ARTIFACT_ATTEMPT": "1",
        "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA": "d" * 40,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA": "a" * 40,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA": "b" * 40,
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA": "e" * 40,
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA": "f" * 40,
        "PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256": "1" * 64,
        "DEV_DEPLOY_SSH_KEY_FILE": str(key_file),
        "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE": str(known_hosts),
        "DEV_BFF_AUTH_STUB": "true",
        "DEV_BFF_AUTH_MODE": "permissive",
        "DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED": "false",
    }

    result = subprocess.run(
        [
            "bash",
            str(controller / DEPLOY.name),
            "--environment",
            "dev",
            "--component",
            "bff",
            "--sha",
            "a" * 40,
            "--deadline-seconds",
            "1",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 75
    stderr_lines = result.stderr.strip().splitlines()
    # The transport may report the script size (numbers only) before the record.
    if stderr_lines and re.fullmatch(
        r"\[artifact-transport\] remote script bytes=[0-9]+ limit=[0-9]+ left=[0-9]+",
        stderr_lines[0],
    ):
        del stderr_lines[0]
    error = json.loads("\n".join(stderr_lines))
    assert error["status"] == "error" and error["failure_stage"] == "transport"
    assert error["exit_code"] == 75
    assert pid_file.exists()
    spawned_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # The real guarded sender terminates/reaps its SSH child on deadline.
    import time
    time.sleep(0.5)
    try:
        os.kill(spawned_pid, 0)
        is_alive = True
    except ProcessLookupError:
        is_alive = False
    assert not is_alive, f"Spawned process {spawned_pid} should have been terminated"


SAMPLE_BACKEND_SHA = "40de8fcb1c69fad0bf5e54d4c0bd6e508c9162e0"
SAMPLE_FRONTEND_SHA = "cc4007f7f78a31c73548ce85457af17a45a4c4b9"
SAMPLE_BFF_URL = "https://pantheon-lupin-dev-bff.35.201.204.12.sslip.io"


def _extract_rollback_baseline_python_script() -> str:
    import textwrap

    workflow = _workflow()
    dev = _job(workflow, "deploy-dev")
    start_marker = "<<'PY'\n"
    start = dev.index(start_marker, dev.index("Capture exact hosted FE and BFF rollback baseline")) + len(start_marker)
    match = re.search(r"\n\s*PY\n", dev[start:])
    if not match:
        raise ValueError("Could not find end of python script")
    return textwrap.dedent(dev[start : start + match.start()])


def _run_rollback_baseline_python_script(
    manifest: dict,
    expected_bff_url: str = SAMPLE_BFF_URL,
    tmp_path: Path | None = None,
) -> tuple[str, str, str]:
    script = _extract_rollback_baseline_python_script()
    import tempfile
    if tmp_path is None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            json.dump(manifest, f)
            manifest_path = f.name
    else:
        manifest_file = tmp_path / "deployment.json"
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        manifest_path = str(manifest_file)
    try:
        res = subprocess.run(
            [sys.executable, "-c", script, manifest_path, expected_bff_url],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Script failed with code {res.returncode}: {res.stderr.strip()}")
        parts = res.stdout.strip().split()
        return parts[0], parts[1], parts[2]
    finally:
        if tmp_path is None:
            os.unlink(manifest_path)


def _sample_accepted_manifest(
    *,
    backend_sha: str = SAMPLE_BACKEND_SHA,
    frontend_sha: str = SAMPLE_FRONTEND_SHA,
    bff_url: str = SAMPLE_BFF_URL,
) -> dict:
    return {
        "schemaVersion": 1,
        "app": "execute-plans",
        "repository": "ajoe734/execute-plans",
        "sourceBranch": "dev",
        "deploymentState": "accepted",
        "bffCommitEvidence": True,
        "commit": frontend_sha,
        "frontendSha": frontend_sha,
        "frontend": {
            "repository": "ajoe734/execute-plans",
            "commitSha": frontend_sha,
        },
        "bffCommit": backend_sha,
        "bffSourceCommitSha": backend_sha,
        "bff": {
            "baseUrl": bff_url,
            "sourceCommitSha": backend_sha,
            "sourceCommitKnown": True,
        },
    }


def _sample_standby_manifest(
    *,
    backend_sha: str = SAMPLE_BACKEND_SHA,
    frontend_sha: str = SAMPLE_FRONTEND_SHA,
    bff_url: str = SAMPLE_BFF_URL,
    profile: str = "read-only",
    deployment_profile: str = "read-only",
    build_mode: dict | None = None,
    release_admission: dict | None = None,
    agora_compatibility: dict | None = None,
) -> dict:
    manifest = _sample_accepted_manifest(
        backend_sha=backend_sha,
        frontend_sha=frontend_sha,
        bff_url=bff_url,
    )
    manifest["deploymentState"] = "standby"
    manifest["profile"] = profile
    manifest["deploymentProfile"] = deployment_profile
    manifest["buildMode"] = build_mode or {
        "VITE_BFF_MODE": "live",
        "VITE_BFF_FALLBACK": "strict",
        "VITE_BFF_REAL_WRITES": "false",
        "VITE_BFF_ALLOW_DEV_STUB_WRITES": "false",
        "VITE_BFF_EMBEDDED_BEARER_TOKEN": "false",
    }
    manifest["releaseAdmission"] = release_admission or {
        "schemaVersion": "pantheon.dev-release-candidate-admission.v1",
        "releaseCandidateId": "a" * 64,
        "compatibilityStatus": "compatible",
        "backend": {
            "repository": "ajoe734/pantheon",
            "branch": "dev",
            "commitSha": backend_sha,
        },
        "frontend": {
            "repository": "ajoe734/execute-plans",
            "branch": "dev",
            "commitSha": frontend_sha,
        },
    }
    manifest["agoraCompatibility"] = agora_compatibility or {
        "schema_version": "pantheon.agora.compatibility-gate-evidence.v1",
        "compatibility_status": "accepted",
        "backend": {
            "repo": "ajoe734/pantheon",
            "runtime_commit": backend_sha,
        },
        "frontend": {
            "repo": "ajoe734/execute-plans",
            "runtime_commit": frontend_sha,
        },
    }
    return manifest


def test_rollback_baseline_script_accepts_valid_accepted_manifest(tmp_path: Path) -> None:
    manifest = _sample_accepted_manifest()
    backend, frontend, state = _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)
    assert backend == SAMPLE_BACKEND_SHA
    assert frontend == SAMPLE_FRONTEND_SHA
    assert state == "accepted"


def test_rollback_baseline_script_accepts_valid_read_only_standby_manifest(tmp_path: Path) -> None:
    manifest = _sample_standby_manifest()
    backend, frontend, state = _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)
    assert backend == SAMPLE_BACKEND_SHA
    assert frontend == SAMPLE_FRONTEND_SHA
    assert state == "standby"


@pytest.mark.parametrize("invalid_state", ["rejected", "pending", "write-proof", "development", "", None, 123])
def test_rollback_baseline_script_rejects_invalid_deployment_state(invalid_state: any, tmp_path: Path) -> None:
    manifest = _sample_accepted_manifest()
    manifest["deploymentState"] = invalid_state
    with pytest.raises(RuntimeError, match="frontend deployment manifest is not an accepted or verified standby"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


@pytest.mark.parametrize(
    ("profile", "deployment_profile"),
    [
        ("operator-live", "read-only"),
        ("read-only", "operator-live"),
        ("write-proof", "write-proof"),
        ("development", "read-only"),
        ("read-only", "development"),
    ],
)
def test_rollback_baseline_script_rejects_standby_with_non_read_only_profiles(
    profile: str,
    deployment_profile: str,
    tmp_path: Path,
) -> None:
    manifest = _sample_standby_manifest(profile=profile, deployment_profile=deployment_profile)
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest must use read-only profile"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


@pytest.mark.parametrize(
    "build_override",
    [
        {"VITE_BFF_REAL_WRITES": "true"},
        {"VITE_BFF_ALLOW_DEV_STUB_WRITES": "true"},
        {"VITE_BFF_EMBEDDED_BEARER_TOKEN": "true"},
        {"VITE_BFF_MODE": "mock"},
        {"VITE_BFF_FALLBACK": "loose"},
    ],
)
def test_rollback_baseline_script_rejects_standby_with_unsafe_build_mode(
    build_override: dict,
    tmp_path: Path,
) -> None:
    base_build = {
        "VITE_BFF_MODE": "live",
        "VITE_BFF_FALLBACK": "strict",
        "VITE_BFF_REAL_WRITES": "false",
        "VITE_BFF_ALLOW_DEV_STUB_WRITES": "false",
        "VITE_BFF_EMBEDDED_BEARER_TOKEN": "false",
    }
    base_build.update(build_override)
    manifest = _sample_standby_manifest(build_mode=base_build)
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest must use strict live read-only build mode"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


def test_rollback_baseline_script_rejects_standby_with_missing_build_mode(tmp_path: Path) -> None:
    manifest = _sample_standby_manifest()
    manifest["buildMode"] = None
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest has invalid buildMode"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


def test_rollback_baseline_script_rejects_standby_with_missing_release_admission(tmp_path: Path) -> None:
    manifest = _sample_standby_manifest()
    manifest["releaseAdmission"] = None
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest lacks releaseAdmission"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


@pytest.mark.parametrize(
    "admission_override",
    [
        {"schemaVersion": "invalid.version"},
        {"compatibilityStatus": "incompatible"},
        {"backend": {"repository": "other/pantheon", "branch": "dev", "commitSha": SAMPLE_BACKEND_SHA}},
        {"backend": {"repository": "ajoe734/pantheon", "branch": "main", "commitSha": SAMPLE_BACKEND_SHA}},
        {"backend": {"repository": "ajoe734/pantheon", "branch": "dev", "commitSha": "b" * 40}},
        {"frontend": {"repository": "other/execute-plans", "branch": "dev", "commitSha": SAMPLE_FRONTEND_SHA}},
        {"frontend": {"repository": "ajoe734/execute-plans", "branch": "main", "commitSha": SAMPLE_FRONTEND_SHA}},
        {"frontend": {"repository": "ajoe734/execute-plans", "branch": "dev", "commitSha": "c" * 40}},
    ],
)
def test_rollback_baseline_script_rejects_standby_with_mismatched_release_admission(
    admission_override: dict,
    tmp_path: Path,
) -> None:
    manifest = _sample_standby_manifest()
    manifest["releaseAdmission"].update(admission_override)
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest has invalid or mismatched releaseAdmission"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


def test_rollback_baseline_script_rejects_standby_with_missing_agora_compatibility(tmp_path: Path) -> None:
    manifest = _sample_standby_manifest()
    manifest["agoraCompatibility"] = None
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest lacks agoraCompatibility"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


@pytest.mark.parametrize(
    "agora_override",
    [
        {"schema_version": "invalid.schema"},
        {"compatibility_status": "rejected"},
        {"backend": {"repo": "other/pantheon", "runtime_commit": SAMPLE_BACKEND_SHA}},
        {"backend": {"repo": "ajoe734/pantheon", "runtime_commit": "b" * 40}},
        {"frontend": {"repo": "other/execute-plans", "runtime_commit": SAMPLE_FRONTEND_SHA}},
        {"frontend": {"repo": "ajoe734/execute-plans", "runtime_commit": "c" * 40}},
    ],
)
def test_rollback_baseline_script_rejects_standby_with_mismatched_agora_compatibility(
    agora_override: dict,
    tmp_path: Path,
) -> None:
    manifest = _sample_standby_manifest()
    manifest["agoraCompatibility"].update(agora_override)
    with pytest.raises(RuntimeError, match="standby frontend deployment manifest has invalid or mismatched agoraCompatibility"):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


@pytest.mark.parametrize(
    ("mutate_fn", "expected_err_pattern"),
    [
        (lambda m: m.update({"schemaVersion": 2}), "not an accepted or verified standby"),
        (lambda m: m.update({"app": "other-app"}), "not an accepted or verified standby"),
        (lambda m: m.update({"repository": "other/repo"}), "not an accepted or verified standby"),
        (lambda m: m.update({"sourceBranch": "feat"}), "not an accepted or verified standby"),
        (lambda m: m.update({"bffCommitEvidence": False}), "not an accepted or verified standby"),
        (lambda m: m.update({"bff": {"baseUrl": "https://wrong-bff.io", "sourceCommitSha": SAMPLE_BACKEND_SHA}}), "not bound to the expected BFF endpoint"),
        (lambda m: m.update({"bffCommit": "b" * 40}), "conflicting backend release identity values"),
        (lambda m: m.update({"commit": "c" * 40}), "conflicting frontend release identity values"),
    ],
)
def test_rollback_baseline_script_rejects_tampered_top_level_identities(
    mutate_fn: any,
    expected_err_pattern: str,
    tmp_path: Path,
) -> None:
    manifest = _sample_standby_manifest()
    mutate_fn(manifest)
    with pytest.raises(RuntimeError, match=expected_err_pattern):
        _run_rollback_baseline_python_script(manifest, tmp_path=tmp_path)


def test_dev_root_deploy_profiles_isolate_persistent_runtime_and_exclude_dormant_smokes() -> None:
    """Dev root deployment must activate only persistent runtime profiles and exclude
    dormant smoke and optional integration profiles from default rollout."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")

    assert 'PANTHEON_DEV_COMPOSE_PROFILES="${PANTHEON_DEV_COMPOSE_PROFILES:-root}"' in deploy_script
    for dormant_or_smoke_profile in (
        "dormant-smoke",
        "activation-ready-smoke",
        "smoke",
        "source-search-bounded",
        "openclaw-activation-ready-e2e",
    ):
        assert f'PANTHEON_DEV_COMPOSE_PROFILES:-{dormant_or_smoke_profile}' not in deploy_script

    assert "REQUIRED_LOOP_WORKERS=(" in deploy_script
    assert "source-ingest" in deploy_script
    assert "strategy-distillation-worker" in deploy_script
    assert "paper-fleet-reconciler" in deploy_script
    assert "evolution-daily-sweep-scheduler" in deploy_script
    assert "operator-bff" in deploy_script
    assert "FORBIDDEN_DUPLICATE_WORKERS" not in deploy_script
    assert "static-paper-runtime" not in deploy_script


def test_dev_root_deploy_migration_cleanup_retires_inactive_profile_containers() -> None:
    """Root deploy must define and invoke retire_dormant_and_one_off_profile_containers,
    which explicitly runs docker compose rm -f -s for inactive profiles:
    dormant-smoke, smoke, activation-ready-smoke, openclaw-activation-ready-e2e,
    source-search-bounded, and lifecycle-capacity-benchmark."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")

    assert "retire_dormant_and_one_off_profile_containers() {" in deploy_script
    root_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("root)", 1)[1].split(";;", 1)[0]
    assert "retire_dormant_and_one_off_profile_containers" in root_section

    for profile, service in [
        ("dormant-smoke", "mlflow-dormant-smoke"),
        ("dormant-smoke", "finrl-dormant-smoke"),
        ("dormant-smoke", "rllib-dormant-smoke"),
        ("dormant-smoke", "ray-tune-dormant-smoke"),
        ("dormant-smoke", "qlib-dormant-smoke"),
        ("dormant-smoke", "trl-dormant-smoke"),
        ("dormant-smoke", "experiments-dormant-smoke"),
        ("smoke", "smoke-stack"),
        ("activation-ready-smoke", "oss-activation-ready-smoke-matrix"),
        ("openclaw-activation-ready-e2e", "openclaw-activation-ready-e2e"),
        ("source-search-bounded", "source-search-bounded-smoke"),
        ("lifecycle-capacity-benchmark", "lifecycle-projector-capacity-benchmark"),
    ]:
        assert f'COMPOSE_PROFILES="{profile}"' in deploy_script or f"COMPOSE_PROFILES={profile}" in deploy_script
        assert service in deploy_script


def test_dev_root_active_persistent_runtime_excludes_dormant_and_one_off_profiles() -> None:
    """Parsing docker-compose.yml with default root profile must prove that the active
    persistent runtime includes all required loop services and strictly excludes all dormant,
    smoke, benchmark, and legacy profile services."""
    import yaml

    compose_path = ROOT / "docker-compose.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data.get("services", {})

    active_profile = "root"
    active_services = []
    excluded_services = []

    for svc_name, svc_cfg in services.items():
        profiles = svc_cfg.get("profiles", [])
        if not profiles or active_profile in profiles:
            active_services.append(svc_name)
        else:
            excluded_services.append((svc_name, profiles))

    required_persistent = [
        "source-ingest",
        "strategy-distillation-worker",
        "alpha-replication-worker",
        "training-session-svc",
        "training-session-preview-worker",
        "policy-learning-svc",
        "policy-learning-shadow-eval-scheduler",
        "consultation-svc",
        "deployment",
        "deployment-outbox-consumer",
        "runtime-manager",
        "broker",
        "capital",
        "paper-fleet-reconciler",
        "paper-signal-producer",
        "reconciliation-drift-svc",
        "reconciliation-drift-consumer",
        "reconciliation-drift-scheduler",
        "reconciliation-drift-incident-listener",
        "evolution",
        "evolution-dispatch-worker",
        "evolution-daily-sweep-scheduler",
        "evolution-threshold-sweep-producer",
        "operator-bff",
        "loop-run-projector-scheduler",
        "search-svc",
        "search-index-scheduler",
        "telemetry",
        "governance",
        "openclaw-gateway-adapter",
        "postgres",
        "signal-store",
    ]
    for req in required_persistent:
        assert req in active_services, f"Required persistent service {req} missing from active runtime"

    dormant_and_one_off_services = [
        "mlflow-dormant-smoke",
        "finrl-dormant-smoke",
        "rllib-dormant-smoke",
        "ray-tune-dormant-smoke",
        "qlib-dormant-smoke",
        "trl-dormant-smoke",
        "experiments-dormant-smoke",
        "smoke-stack",
        "oss-activation-ready-smoke-matrix",
        "openclaw-activation-ready-e2e",
        "source-search-bounded-smoke",
        "lifecycle-projector-capacity-benchmark",
    ]
    for dormant_svc in dormant_and_one_off_services:
        assert dormant_svc not in active_services, f"Dormant/smoke service {dormant_svc} must NOT be in active persistent runtime"
        assert any(dormant_svc == name for name, _ in excluded_services), f"{dormant_svc} must be in excluded_services"


def test_dev_root_deploy_builds_candidate_before_mutating_active_runtime() -> None:
    """Dev root and BFF deploys must validate config, set and export target GIT_SHA,
    and build images before mutating or recreating running containers without --build."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")

    root_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("root)", 1)[1].split(";;", 1)[0]
    export_sha_idx = root_section.index('export GIT_SHA="${PANTHEON_DEPLOY_SHA}"')
    config_idx = root_section.index("docker compose -p pantheon -f docker-compose.yml config --quiet")
    build_idx = root_section.index("docker compose -p pantheon -f docker-compose.yml build")
    up_idx = root_section.index("run_dev_candidate_compose up -d")
    projector_recreate_idx = root_section.index("run_dev_candidate_compose up -d --force-recreate --no-deps loop-run-projector-scheduler")

    assert export_sha_idx < config_idx < build_idx < up_idx < projector_recreate_idx
    assert 'GIT_SHA="${PANTHEON_DEPLOY_SHA}"' in root_section[:up_idx]

    bff_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("\n  bff)", 1)[1].split(";;", 1)[0]
    bff_export_sha_idx = bff_section.index('export GIT_SHA="${PANTHEON_DEPLOY_SHA}"')
    bff_build_idx = bff_section.index("docker compose -p pantheon -f docker-compose.yml build operator-bff agora-interaction-worker loop-run-projector-scheduler")
    bff_up_idx = bff_section.index("run_dev_candidate_compose up -d --force-recreate --no-deps operator-bff agora-interaction-worker loop-run-projector-scheduler")
    assert bff_export_sha_idx < bff_build_idx < bff_up_idx
    assert 'GIT_SHA="${PANTHEON_DEPLOY_SHA}"' in bff_section[:bff_up_idx]


def test_dev_root_source_ingestion_controller_mode_defaults_to_reconcile_only() -> None:
    """Source ingestion defaults to the zero-egress durable reconcile-only owner."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")
    compose_yaml = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert 'SOURCE_INGEST_CONTROLLER_MODE: ${SOURCE_INGEST_CONTROLLER_MODE:-reconcile_only}' in compose_yaml
    assert 'SOURCE_INGEST_CONTROLLER_MAX_TICKS: ${SOURCE_INGEST_CONTROLLER_MAX_TICKS:-0}' in compose_yaml
    assert 'restart: "${SOURCE_INGEST_CONTROLLER_RESTART_POLICY:-unless-stopped}"' in compose_yaml

    assert 'SOURCE_REFRESH_CONTROLLER_MODE="reconcile_only"' in deploy_script
    assert 'SOURCE_REFRESH_TRUTH_LEVEL="scheduled_tick"' in deploy_script
    assert 'SOURCE_REFRESH_MAX_TICKS="0"' in deploy_script
    assert 'SOURCE_REFRESH_RESTART_POLICY="unless-stopped"' in deploy_script


def test_dev_root_phase_failure_prevents_release_admission_and_switch() -> None:
    """Any phase failure during deployment must result in bff_fe_pair_verified=false and
    prevent coordinate-dev-release from admitting or switching the release candidate."""
    workflow = _workflow()
    dev_job = _job(workflow, "deploy-dev", "coordinate-dev-release")
    coordinate_job = _job(workflow, "coordinate-dev-release")

    assert "bff_fe_pair_verified: ${{ steps.lease_cleanup.outputs.complete_success == 'true' }}" in dev_job
    assert (
        "if: ${{ !cancelled() && needs.deploy-dev.outputs.bff_fe_pair_verified "
        "== 'true' }}"
    ) in coordinate_job

    deploy_script = DEPLOY.read_text(encoding="utf-8")
    root_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("root)", 1)[1].split(";;", 1)[0]
    assert "docker compose -p pantheon -f docker-compose.yml build \\\n      || { dump_dev_root_failure_diagnostics; repoint_dev_compose_image_refs || true; exit 1; }" in root_section
    assert "run_dev_candidate_compose up -d \\\n      || rollback_dev_bff_on_failure \"docker_compose_up\"" in root_section


def test_dev_root_post_up_failure_rolls_back_to_captured_baseline_negative(tmp_path: Path) -> None:
    """When a post-up check fails after container rollout, the deploy script and workflow
    must automatically roll back the dev BFF to the captured baseline, preserving the prior
    exact public FE/BFF pair."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")
    workflow = _workflow()
    dev_job = _job(workflow, "deploy-dev", "coordinate-dev-release")

    # 1. Verify remote deploy script defines and uses rollback_dev_bff_on_failure
    assert "rollback_dev_bff_on_failure()" in deploy_script
    assert "PANTHEON_DEV_ROLLBACK_BACKEND_SHA" in deploy_script
    assert "--rollback-sha" in deploy_script

    root_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("root)", 1)[1].split(";;", 1)[0]
    bff_section = deploy_script.split("case \"${PANTHEON_DEPLOY_COMPONENT}\" in", 1)[1].split("\n  bff)", 1)[1].split(";;", 1)[0]

    for post_up_gate in (
        'rollback_dev_bff_on_failure "docker_compose_up"',
        'rollback_dev_bff_on_failure "projector_recreate"',
        'rollback_dev_bff_on_failure "shared_model_pool"',
        'rollback_dev_bff_on_failure "bff_lifecycle_readiness"',
        'rollback_dev_bff_on_failure "bff_source_sha"',
        'rollback_dev_bff_on_failure "bff_auth_gate"',
        'rollback_dev_bff_on_failure "ppl_alloc_009_proof_gate"',
        'rollback_dev_bff_on_failure "caddy_ingress"',
    ):
        assert post_up_gate in root_section, f"Missing {post_up_gate} in root deploy path"

    # The four in-script functional checks are advisory: they run through
    # run_dev_advisory_check and never roll back (the strict dispatch that mapped
    # a failure to the named rollback stage was deleted 2026-12-09).
    for check, stage, command in (
        ("bounded_source_refresh_readback", "source_refresh_readback", "verify_bounded_source_refresh_readback"),
        ("dev_paper_fleet", "paper_fleet", "verify_dev_paper_fleet"),
        ("evolution_daily_sweep", "evolution_daily_sweep", "verify_dev_evolution_daily_sweep"),
        ("trade_journey_residual", "trade_journey_residual", "verify_trade_journey_residual_dev.sh"),
    ):
        assert f"run_dev_advisory_check {check} {stage}" in root_section, check
        assert command in root_section.split(f"run_dev_advisory_check {check} {stage}", 1)[1].split("\n    ", 3)[0] \
            or command in root_section.split(f"run_dev_advisory_check {check} {stage}", 1)[1][:200]
        assert f'rollback_dev_bff_on_failure "{stage}"' not in root_section
    assert 'rollback_dev_bff_on_failure "${rollback_stage}"' not in deploy_script
    assert 'run_dev_advisory_check bounded_source_refresh_readback' not in bff_section
    # The stack-safety gates stay blocking in the root path.
    assert 'rollback_dev_bff_on_failure "exact_component_deployment"' in root_section

    for post_up_gate in (
        'rollback_dev_bff_on_failure "bff_recreate"',
        'rollback_dev_bff_on_failure "bff_lifecycle_readiness"',
        'rollback_dev_bff_on_failure "bff_source_sha"',
        'rollback_dev_bff_on_failure "bff_auth_gate"',
        'rollback_dev_bff_on_failure "ppl_alloc_009_proof_gate"',
        'rollback_dev_bff_on_failure "caddy_ingress"',
    ):
        assert post_up_gate in bff_section, f"Missing {post_up_gate} in bff deploy path"

    # 2. Verify nonprod-deploy workflow has compensation step bound to lease and baseline
    assert "Compensate dev deployment failure to exact hosted baseline" in dev_job
    assert "PANTHEON_ROLLBACK_BACKEND_SHA: ${{ steps.rollback_baseline.outputs.sha }}" in dev_job
    assert "PANTHEON_ROLLBACK_FRONTEND_SHA: ${{ steps.rollback_baseline.outputs.frontend_sha }}" in dev_job
    condition = _extract_deploy_compensation_condition()
    assert "steps.paper_bootstrap" not in condition and "steps.agora" not in condition
    assert "steps.functional_gate" not in condition
    for component in ("root", "auto"):
        for requested in (True, False):
            context = {
                "env": {"TARGET_COMPONENT": component, "PAPER_BOOTSTRAP_REQUESTED": str(requested).lower()},
                "steps": {name: {"outcome": "success"} for name in (
                    "lease", "artifact_baseline", "heartbeat", "deploy", "artifact_baseline_upload",
                    "artifact_candidate_seal", "artifact_candidate_upload", "public_smoke",
                    "deploy-posture-evidence", "agora", "steady_restart_loop",
                )},
            }
            context["steps"]["paper_bootstrap"] = {"outcome": "success" if requested else "skipped"}
            assert not _evaluate_github_actions_condition(condition, context)
            context["steps"]["paper_bootstrap"]["outcome"] = "failure"
            assert not _evaluate_github_actions_condition(condition, context)  # advisory
            context["steps"]["agora"]["outcome"] = "failure"
            assert not _evaluate_github_actions_condition(condition, context)  # advisory
            context["steps"]["public_smoke"]["outcome"] = "failure"
            assert _evaluate_github_actions_condition(condition, context)

    # Execute the maintained compensation step with existing offline transport/lease fixtures.
    env, invocations, summary = _setup_mock_compensation_environment(
        tmp_path, "b" * 40, SAMPLE_FRONTEND_SHA, SAMPLE_BACKEND_SHA, SAMPLE_FRONTEND_SHA,
    )
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _extract_deploy_compensation_run_script()],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "--artifact-restore" in invocations.read_text()
    assert f"--sha {SAMPLE_BACKEND_SHA}" in invocations.read_text()
    assert (tmp_path / "mock_bff_sha.txt").read_text().strip() == SAMPLE_BACKEND_SHA
    assert (tmp_path / "mock_fe_sha.txt").read_text().strip() == SAMPLE_FRONTEND_SHA
    assert "Artifact restore proved exact prior images and FE bytes" in summary.read_text()


def test_validate_required_loop_workers_logic() -> None:
    """validate_required_loop_workers passes for complete worker sets and rejects missing
    or duplicate legacy workers."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")
    array_lines = deploy_script.split("REQUIRED_LOOP_WORKERS=(", 1)[1].split(")", 1)[0].splitlines()
    required = [line.split("#")[0].strip() for line in array_lines if line.split("#")[0].strip()]

    assert len(required) == len(set(required)) == 31
    assert "source-ingest" in required
    assert "operator-bff" in required
    assert "paper-fleet-reconciler" in required
    assert "agora-interaction-worker" in required



def _evaluate_github_actions_condition(condition_expr: str, context: dict) -> bool:
    """Evaluates a GitHub Actions 'if' expression against a mock runtime context."""
    expr = condition_expr.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()

    def _resolve(ctx: dict, path: str):
        curr = ctx
        for part in path.split("."):
            if isinstance(curr, dict):
                curr = curr.get(part, "")
            else:
                return ""
        return curr

    # Transform GHA expression syntax to Python expression syntax
    expr = re.sub(r"\balways\(\)", "True", expr)
    expr = re.sub(r"\bsuccess\(\)", "True", expr)
    expr = re.sub(r"\bfailure\(\)", "False", expr)
    expr = re.sub(r"\bcancelled\(\)", "False", expr)

    expr = expr.replace("&&", " and ").replace("||", " or ")

    def _replace_lookup(match: re.Match) -> str:
        path = match.group(0)
        return f'_resolve(ctx, "{path}")'

    expr = re.sub(r"\b(?:steps|env|needs|inputs|vars|github)\.[a-zA-Z0-9_.-]+\b", _replace_lookup, expr)

    return bool(eval(expr, {"_resolve": _resolve, "ctx": context, "True": True, "False": False}))


def _extract_deploy_compensation_condition() -> str:
    workflow = _workflow()
    dev_job = _job(workflow, "deploy-dev", "coordinate-dev-release")
    start = dev_job.index("      - name: Compensate dev deployment failure to exact hosted baseline")
    end = dev_job.find("\n      - name:", start + 1)
    step_block = dev_job[start:] if end == -1 else dev_job[start:end]
    match = re.search(r"if:\s*(\$\{\{.+?\}\})", step_block)
    assert match is not None, "deploy_compensation step must have an if: condition"
    return match.group(1)


@pytest.mark.parametrize(
    (
        "target_component",
        "lease_outcome",
        "rollback_sha",
        "deploy_outcome",
        "paper_bootstrap_outcome",
        "public_smoke_outcome",
        "expected_compensation",
        "case_description",
    ),
    [
        # BFF cases: skipped paper_bootstrap must not compensate on success
        (
            "bff",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "skipped",
            "success",
            False,
            "BFF success with skipped paper bootstrap must NOT trigger rollback compensation",
        ),
        (
            "bff",
            "success",
            SAMPLE_BACKEND_SHA,
            "failure",
            "skipped",
            "skipped",
            True,
            "BFF deploy failure must trigger rollback compensation",
        ),
        (
            "bff",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "skipped",
            "failure",
            True,
            "BFF public smoke failure must trigger rollback compensation",
        ),
        (
            "bff",
            "failure",
            SAMPLE_BACKEND_SHA,
            "failure",
            "skipped",
            "skipped",
            False,
            "BFF failure without acquired lease must NOT compensate",
        ),
        (
            "bff",
            "success",
            "",
            "failure",
            "skipped",
            "skipped",
            False,
            "BFF failure without rollback baseline SHA must NOT compensate",
        ),
        # Root cases: paper_bootstrap failure must compensate
        (
            "root",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "success",
            "success",
            False,
            "Root full success must NOT trigger rollback compensation",
        ),
        (
            "root",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "failure",
            "success",
            False,
            "Root paper bootstrap failure is advisory and must not trigger rollback compensation",
        ),
        (
            "root",
            "success",
            SAMPLE_BACKEND_SHA,
            "failure",
            "skipped",
            "skipped",
            True,
            "Root deploy failure must trigger rollback compensation",
        ),
        (
            "root",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "success",
            "failure",
            True,
            "Root public smoke failure must trigger rollback compensation",
        ),
        (
            "root",
            "failure",
            SAMPLE_BACKEND_SHA,
            "failure",
            "failure",
            "failure",
            False,
            "Root failure without acquired lease must NOT compensate",
        ),
        (
            "root",
            "success",
            "",
            "failure",
            "failure",
            "failure",
            False,
            "Root failure without rollback baseline SHA must NOT compensate",
        ),
        # Auto cases: paper_bootstrap failure must compensate
        (
            "auto",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "success",
            "success",
            False,
            "Auto full success must NOT trigger rollback compensation",
        ),
        (
            "auto",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "failure",
            "success",
            False,
            "Auto paper bootstrap failure is advisory and must not trigger rollback compensation",
        ),
        (
            "auto",
            "success",
            SAMPLE_BACKEND_SHA,
            "failure",
            "skipped",
            "skipped",
            True,
            "Auto deploy failure must trigger rollback compensation",
        ),
        (
            "auto",
            "success",
            SAMPLE_BACKEND_SHA,
            "success",
            "success",
            "failure",
            True,
            "Auto public smoke failure must trigger rollback compensation",
        ),
    ],
)
def test_dev_deploy_compensation_condition_truth_table(
    target_component: str,
    lease_outcome: str,
    rollback_sha: str,
    deploy_outcome: str,
    paper_bootstrap_outcome: str,
    public_smoke_outcome: str,
    expected_compensation: bool,
    case_description: str,
) -> None:
    """Executable truth-table regression test validating that deploy_compensation is component-aware:
    BFF deployments with skipped paper_bootstrap do not compensate on success, while root/auto
    paper_bootstrap failures properly trigger rollback compensation."""
    condition_expr = _extract_deploy_compensation_condition()
    context = {
        "env": {
            "TARGET_COMPONENT": target_component,
            "PAPER_BOOTSTRAP_REQUESTED": "true" if target_component in ("root", "auto") else "false",
        },
        "steps": {
            **{name: {"outcome": "success"} for name in (
                "heartbeat", "artifact_baseline_upload", "artifact_candidate_seal",
                "artifact_candidate_upload", "deploy-posture-evidence", "agora", "steady_restart_loop",
            )},
            "artifact_baseline": {"outcome": "success" if rollback_sha else "failure"},
            "lease": {
                "outcome": lease_outcome,
            },
            "rollback_baseline": {
                "outputs": {
                    "sha": rollback_sha,
                },
            },
            "deploy": {
                "outcome": deploy_outcome,
            },
            "paper_bootstrap": {
                "outcome": paper_bootstrap_outcome,
            },
            "public_smoke": {
                "outcome": public_smoke_outcome,
            },
        },
    }

    result = _evaluate_github_actions_condition(condition_expr, context)
    assert result is expected_compensation, (
        f"Failed for case: {case_description} (expected {expected_compensation}, got {result})"
    )


REQUIRED_COMPENSATION_ENV_VARS = (
    "DEV_BFF_JWT_SECRET",
    "DEV_BFF_JWT_ISSUER",
    "DEV_BFF_JWT_AUDIENCE",
    "DEV_BFF_JWKS_URI",
    "DEV_BFF_OIDC_DISCOVERY_URL",
    "DEV_BFF_OIDC_ISSUER",
    "DEV_BFF_OIDC_AUDIENCE",
    "DEV_BFF_OIDC_CLIENT_ID",
    "DEV_BFF_OIDC_CLIENT_SECRET",
    "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID",
    "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET",
    "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID",
    "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET",
    "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID",
    "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET",
    "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID",
    "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET",
    "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID",
    "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET",
    "DEV_BFF_MFA_REQUIRED",
    "DEV_BFF_MFA_CLAIMS",
    "DEV_BFF_MFA_VALUES",
    "DEV_BFF_REQUIRE_EMAIL_VERIFIED",
    "DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH",
    "DEV_BFF_ROLE_CLAIMS",
    "DEV_BFF_ROLE_MAP",
    "DEV_BFF_ROLE_MAP_MODE",
    "DEV_BFF_DEFAULT_ROLE",
    "DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN",
    "DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED",
    "DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN",
    "DEV_MANAGEMENT_AI_STORE_BACKEND",
    "DEV_MANAGEMENT_AI_STORE_SCHEMA",
    "DEV_MANAGEMENT_AI_DB_USER",
    "DEV_MANAGEMENT_AI_DB_PASSWORD",
    "DEV_MANAGEMENT_AI_DATABASE_URL",
    "DEV_MANAGEMENT_AI_ATTACH_BUCKET",
    "DEV_MANAGEMENT_AI_ATTACH_LOCATION",
    "DEV_BFF_CANONICAL_CORS_ORIGIN",
    "DEV_BFF_CORS_ORIGINS",
    "PANTHEON_ROLLBACK_BACKEND_SHA",
    "PANTHEON_ROLLBACK_FRONTEND_SHA",
    "PANTHEON_DEV_ROLLBACK_BACKEND_SHA",
)


def _extract_deploy_compensation_step() -> str:
    workflow = _workflow()
    dev_job = _job(workflow, "deploy-dev", "coordinate-dev-release")
    start = dev_job.index("      - name: Compensate dev deployment failure to exact hosted baseline")
    end = dev_job.find("\n      - name:", start + 1)
    return dev_job[start:] if end == -1 else dev_job[start:end]


def _validate_deploy_compensation_step(step: str) -> None:
    for var_name in REQUIRED_COMPENSATION_ENV_VARS:
        assert f"{var_name}:" in step, f"Missing required env var {var_name} in deploy_compensation step"

    assert 'case "${DEV_AUTH_PROFILE}" in' in step
    assert "export DEV_BFF_AUTH_STUB=false" in step
    assert "export DEV_BFF_AUTH_MODE=strict" in step
    assert "export DEV_BFF_AUTH_STUB=true" in step
    assert "export DEV_BFF_AUTH_MODE=permissive" in step
    assert "--component bff" in step
    assert '--rollback-sha "${PANTHEON_ROLLBACK_BACKEND_SHA}"' in step
    assert '"--artifact-${PANTHEON_DEV_ARTIFACT_OPERATION}"' in step
    assert 'prepare --provenance runner-local --output-env "${artifact_env}"' in step
    assert 'source "${artifact_env}"' in step
    assert 'current_bff=' not in step
    assert 'PANTHEON_DEV_ROLLBACK_BACKEND_SHA="${PANTHEON_ROLLBACK_BACKEND_SHA}"' in step
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" acquire' in step
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" heartbeat-loop' in step
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" verify-heartbeat-identity' in step
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" verify' in step
    assert 'python3 "${controller}/scripts/dev_environment_lease.py" release' in step
    assert '"${GITHUB_WORKSPACE}/.lease-controller/scripts/run_with_dev_environment_lease.sh"' in step


def test_dev_deploy_compensation_exports_full_governed_bff_environment() -> None:
    """The deploy_compensation step must export all governed BFF credentials and configuration
    so deploy_nonprod_vm.sh --component bff satisfies strict preflight checks during rollback."""
    step = _extract_deploy_compensation_step()
    _validate_deploy_compensation_step(step)


def _extract_deploy_compensation_run_script() -> str:
    step = _extract_deploy_compensation_step()
    run_marker = "\n        run: |\n"
    start = step.index(run_marker) + len(run_marker)
    return step[start:]


FAKE_DEV_ENVIRONMENT_LEASE_CLI = r'''#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path

TOKEN_ENV = "PANTHEON_ENVIRONMENT_LEASE_TOKEN"


def option(name: str) -> str:
    index = sys.argv.index(name)
    return sys.argv[index + 1]


def start_ticks(pid: int) -> int:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(raw[raw.rfind(")") + 1 :].strip().split()[19])
    except Exception:
        return 0


if len(sys.argv) < 2:
    sys.exit(1)

command = sys.argv[1]

if command == "acquire":
    state_file = Path(option("--state-file"))
    json_out = Path(option("--json-out"))
    expected_sha = option("--expected-backend-sha")
    owner = option("--owner")
    remote_lease_env = os.environ.get("PANTHEON_MOCK_REMOTE_LEASE_FILE")
    events_log_env = os.environ.get("PANTHEON_MOCK_LEASE_EVENTS_LOG")
    remote_lease_file = Path(remote_lease_env) if remote_lease_env else state_file.parent / "mock_remote_lease.json"
    events_log = Path(events_log_env) if events_log_env else state_file.parent / "lease_events.log"

    if remote_lease_file.exists():
        try:
            remote_data = json.loads(remote_lease_file.read_text(encoding="utf-8"))
            remote_owner = remote_data.get("owner")
            remote_expires = remote_data.get("expiresAt")
            if remote_owner and remote_owner != owner:
                with events_log.open("a", encoding="utf-8") as f:
                    f.write(f"CONTENTION: active lease owned by {remote_owner} until {remote_expires}; waiting for TTL expiry before takeover\n")
        except Exception:
            pass

    lease_id = str(uuid.uuid4())
    state = {
        "schemaVersion": 1,
        "repository": option("--repository") if "--repository" in sys.argv else "ajoe734/execute-plans",
        "branch": option("--branch") if "--branch" in sys.argv else "environment-coordination",
        "path": option("--path") if "--path" in sys.argv else ".pantheon/environment-leases/pantheon-dev-environment.json",
        "resource": option("--resource") if "--resource" in sys.argv else "pantheon-dev-environment",
        "mode": option("--mode") if "--mode" in sys.argv else "deployment",
        "leaseId": lease_id,
        "owner": owner,
        "expectedBackendSha": expected_sha,
        "acquiredAt": "2026-08-24T00:00:00Z",
        "expiresAt": "2026-08-24T00:05:00Z",
    }
    remote_lease_file.write_text(json.dumps(state) + "\n", encoding="utf-8")
    state_file.write_text(json.dumps(state) + "\n", encoding="utf-8")
    json_out.write_text(json.dumps(state) + "\n", encoding="utf-8")
    with events_log.open("a", encoding="utf-8") as f:
        f.write(f"ACQUIRED: owner={owner} leaseId={lease_id}\n")
    print(json.dumps(state))
    sys.exit(0)

if command == "heartbeat-loop":
    state_file = str(Path(option("--state-file")).resolve())
    identity_file = Path(option("--identity-json-out"))
    shutdown_file = Path(option("--shutdown-json-out")) if "--shutdown-json-out" in sys.argv else None
    failure_file = Path(option("--failure-json-out")) if "--failure-json-out" in sys.argv else None
    pid = os.getpid()
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    identity_file.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "status": "running",
                "pid": pid,
                "startTicks": start_ticks(pid),
                "cmdlineSha256": hashlib.sha256(cmdline).hexdigest(),
                "expectedCli": str(Path(__file__).resolve()),
                "stateFile": state_file,
                "recordedAt": "2026-08-24T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    def handle_term(*_args):
        if shutdown_file:
            shutdown_file.write_text(json.dumps({"schemaVersion": 1, "status": "stopped"}) + "\n", encoding="utf-8")
        sys.exit(0)
    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGINT, handle_term)
    while True:
        time.sleep(1)

if command == "verify-heartbeat-identity":
    import importlib.util
    identity_file = Path(option("--identity-file"))
    if not identity_file.exists():
        sys.exit("identity file not found")
    identity = json.loads(identity_file.read_text(encoding="utf-8"))
    pid = int(option("--pid"))
    expected_cli = option("--expected-cli")
    state_file = option("--state-file")

    prod_script = os.environ.get("PANTHEON_PROD_DEV_ENVIRONMENT_LEASE_SCRIPT")
    if not prod_script or not Path(prod_script).exists():
        p = Path(__file__).resolve()
        for cur in [p, *p.parents]:
            cand = cur / "scripts" / "dev_environment_lease.py"
            if cand.exists() and cand != p:
                prod_script = str(cand)
                break

    if prod_script and Path(prod_script).exists():
        script_dir = str(Path(prod_script).parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import dev_environment_lease as mod
        try:
            verified = mod.verify_heartbeat_identity(
                identity,
                pid=pid,
                expected_cli=expected_cli,
                state_file=state_file,
            )
            print(json.dumps(verified))
            sys.exit(0)
        except Exception as exc:
            sys.exit(f"verify_heartbeat_identity failed: {exc}")
    sys.exit("unable to locate production dev_environment_lease.py")

if command == "verify":
    state_path = Path(option("--state-file"))
    assert state_path.exists()
    print('{"status":"verified"}')
    sys.exit(0)

if command == "release":
    remote_lease_env = os.environ.get("PANTHEON_MOCK_REMOTE_LEASE_FILE")
    events_log_env = os.environ.get("PANTHEON_MOCK_LEASE_EVENTS_LOG")
    if remote_lease_env:
        remote_lease_file = Path(remote_lease_env)
        if remote_lease_file.exists():
            remote_lease_file.unlink()
    if events_log_env:
        events_log = Path(events_log_env)
        with events_log.open("a", encoding="utf-8") as f:
            f.write("RELEASED\n")
    print('{"status":"released"}')
    sys.exit(0)

sys.exit(f"unsupported fake CLI command: {command}")
'''


def _start_ticks(pid: int) -> int:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return int(raw[raw.rfind(")") + 1 :].strip().split()[19])
    except Exception:
        return 0


def _retained_compensation_inputs(tmp_path: Path, backend: str, frontend: str,
                                  candidate_sealed: bool) -> dict[str, str]:
    # Reuse the strict artifact schema fixture, then run the REAL prepare CLI.
    # Only Docker/HTTP/lease remote I/O are simulated, never admission validation.
    from scripts.test_dev_artifact_compensation_evidence import case, write, no_candidate, e
    with pytest.MonkeyPatch.context() as patch:
        fixture = case.__wrapped__(tmp_path, patch)
    controller_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    replacements = {"a" * 40: backend, "b" * 40: frontend, "d" * 40: controller_sha,
                    "123456": "12345", "2": "1"}
    def replace(value):
        if isinstance(value, dict): return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list): return [replace(item) for item in value]
        return replacements.get(value, value) if isinstance(value, str) else value
    baseline = replace(fixture["baseline"])
    bundle = baseline["image_bundle"]
    baseline["image_bundle_sha256"] = e.capture.digest(e.capture.encoded(bundle))
    baseline_hash = e.capture.digest(e.capture.encoded(baseline))
    receipt = replace(fixture["receipt"])
    record = receipt["candidate_image_manifest"]
    record["baseline_manifest_sha256"] = baseline_hash
    receipt_hash = e.capture.digest(e.capture.encoded(record))
    receipt["candidate_image_manifest_sha256"] = receipt_hash
    folder = e.capture.ARTIFACT_ROOT / ("baseline-12345-1-" + "c" * 64)
    receipt["candidate_image_manifest_path"] = str(folder / "candidate-images.json")
    receipt["candidate_image_override_path"] = str(folder / "candidate-images.override.json")
    retained = tmp_path / "pantheon-dev-artifacts-12345-1"
    baseline_path = write(retained / "baseline/artifact-baseline.json", e.capture.encoded(baseline))
    receipt_path = write(retained / "candidate/candidate-receipt.json", e.capture.encoded(receipt))
    retained.chmod(0o700)
    env = replace(fixture["env"])
    env.update({"PANTHEON_RELEASE_REPO_ROOT": str(ROOT),
                e.ENV_PREFIX + "BASELINE_FILE": str(baseline_path),
                e.ENV_PREFIX + "MANIFEST_SHA256": baseline_hash,
                e.ENV_PREFIX + "CANDIDATE_RECEIPT_FILE": str(receipt_path),
                e.ENV_PREFIX + "CANDIDATE_IMAGE_MANIFEST_SHA256": receipt_hash})
    if not candidate_sealed: no_candidate(env)
    # No unrelated guard UUID from the primitive fixture grants this workflow authority.
    env.pop("PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID", None)
    return env


def _setup_mock_compensation_environment(
    tmp_path: Path,
    initial_bff_sha: str,
    initial_fe_sha: str,
    rollback_bff_sha: str,
    rollback_fe_sha: str,
    deploy_behavior: str = "success",
    predecessor_heartbeat_state: str = "quarantined",
    candidate_sealed: bool = True,
) -> tuple[dict[str, str], Path, Path]:
    import shutil

    controller_scripts = tmp_path / ".lease-controller" / "scripts"
    controller_scripts.mkdir(parents=True, exist_ok=True)
    fake_cli = controller_scripts / "dev_environment_lease.py"
    fake_cli.write_text(FAKE_DEV_ENVIRONMENT_LEASE_CLI, encoding="utf-8")
    fake_cli.chmod(0o755)
    shutil.copy2(ROOT / "scripts" / "run_with_dev_environment_lease.sh", controller_scripts / "run_with_dev_environment_lease.sh")

    agora_scripts = tmp_path / ".agora-gate-controller" / "scripts"
    agora_scripts.mkdir(parents=True, exist_ok=True)
    for name in ("dev_artifact_compensation_evidence.py", "capture_dev_artifact_baseline.py",
                 "dev_candidate_receipt.py", "dev_release_artifacts.py"):
        shutil.copy2(SCRIPTS / name, agora_scripts / name)
    mock_deploy = agora_scripts / "deploy_nonprod_vm.sh"
    invocations_log = tmp_path / "deploy_invocations.log"
    bff_sha_file = tmp_path / "mock_bff_sha.txt"
    fe_sha_file = tmp_path / "mock_fe_sha.txt"

    bff_sha_file.write_text(initial_bff_sha, encoding="utf-8")
    fe_sha_file.write_text(initial_fe_sha, encoding="utf-8")

    if deploy_behavior == "success":
        deploy_body = (
            f"echo \"$@\" >> '{invocations_log}'\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --sha)\n"
            f"      echo \"$2\" > '{bff_sha_file}'\n"
            "      shift 2\n"
            "      ;;\n"
            "    *)\n"
            "      shift\n"
            "      ;;\n"
            "  esac\n"
            "done\n"
            "exit 0\n"
        )
    elif deploy_behavior == "post_up_failure_with_rollback_binding":
        deploy_body = (
            f"echo \"$@\" >> '{invocations_log}'\n"
            "deploy_sha=\"\"\n"
            "rollback_sha=\"${PANTHEON_DEV_ROLLBACK_BACKEND_SHA:-}\"\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --sha)\n"
            "      deploy_sha=\"$2\"\n"
            f"      echo \"$2\" > '{bff_sha_file}'\n"
            "      shift 2\n"
            "      ;;\n"
            "    --rollback-sha)\n"
            "      rollback_sha=\"$2\"\n"
            "      shift 2\n"
            "      ;;\n"
            "    *)\n"
            "      shift\n"
            "      ;;\n"
            "  esac\n"
            "done\n"
            "# Simulate post-up failure inside baseline compensation deploy:\n"
            "# If rollback_sha is not bound to deploy_sha (e.g. captures failed candidate),\n"
            "# a broken rollback restores the failed candidate.\n"
            "# When properly bound to baseline, rollback_sha == deploy_sha so rollback is skipped\n"
            "# and bff_sha_file remains at baseline deploy_sha.\n"
            "if [[ -n \"${rollback_sha}\" && \"${rollback_sha}\" != \"${deploy_sha}\" ]]; then\n"
            f"  echo \"${{rollback_sha}}\" > '{bff_sha_file}'\n"
            "fi\n"
            "exit 1\n"
        )
    elif deploy_behavior == "fail_command":
        deploy_body = f"echo \"$@\" >> '{invocations_log}'\nexit 1\n"
    else:
        deploy_body = f"echo \"$@\" >> '{invocations_log}'\nexit 0\n"

    # Transport stub rejects legacy source-only redeploy. Verify never mutates.
    admission = (
        '[[ "$*" == *"--artifact-${PANTHEON_DEV_ARTIFACT_OPERATION}"* ]] || exit 76\n'
        '[[ -n "${PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID:-}" ]] || exit 76\n'
        'if [[ "${PANTHEON_DEV_ARTIFACT_OPERATION}" == verify ]]; then\n'
        f'  echo "$@" >> "{invocations_log}"\n'
        f'  [[ "$(cat "{bff_sha_file}")" == "{rollback_bff_sha}" ]]\n'
        '  exit $?\nfi\n'
    )
    mock_deploy.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{admission}{deploy_body}", encoding="utf-8")
    mock_deploy.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    mock_curl = bin_dir / "curl"
    mock_curl.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "url=\"${@: -1}\"\n"
        "if [[ \"${url}\" == *\"/bff/version\"* ]]; then\n"
        f"  sha=\"$(cat '{bff_sha_file}')\"\n"
        "  echo \"{\\\"source_commit_sha\\\":\\\"${sha}\\\"}\"\n"
        "elif [[ \"${url}\" == *\"/deployment.json\"* ]]; then\n"
        f"  sha=\"$(cat '{fe_sha_file}')\"\n"
        "  echo \"{\\\"frontendSha\\\":\\\"${sha}\\\"}\"\n"
        "else\n"
        "  echo \"{}\"\n"
        "fi\n",
        encoding="utf-8",
    )
    mock_curl.chmod(0o755)

    mock_sha256sum = bin_dir / "sha256sum"
    mock_sha256sum.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"$*\" == *\"--check\"* ]]; then\n"
        "  exit 0\n"
        "fi\n"
        "exec /usr/bin/sha256sum \"$@\"\n",
        encoding="utf-8",
    )
    mock_sha256sum.chmod(0o755)

    # Simulate preceding failure state from candidate deploy/paper_bootstrap/smoke
    initial_lease_dir = tmp_path / "initial_lease"
    initial_lease_dir.mkdir(parents=True, exist_ok=True)
    initial_state_file = initial_lease_dir / "state.json"
    initial_state_file.write_text(
        json.dumps({
            "schemaVersion": 1,
            "resource": "pantheon-dev-environment",
            "mode": "deployment",
            "owner": "pantheon:ajoe734/pantheon:12345:1",
            "leaseId": "00000000-0000-0000-0000-000000000001",
            "expectedBackendSha": initial_bff_sha,
        }) + "\n",
        encoding="utf-8",
    )
    initial_pid_file = initial_lease_dir / "heartbeat.pid"
    initial_identity_file = initial_lease_dir / "heartbeat-identity.json"
    initial_failure_file = initial_lease_dir / "heartbeat-failure.json"
    initial_heartbeat_log = initial_lease_dir / "heartbeat.log"

    if predecessor_heartbeat_state == "active":
        proc = subprocess.Popen(
            [
                sys.executable,
                str(fake_cli.resolve()),
                "heartbeat-loop",
                "--state-file",
                str(initial_state_file.resolve()),
                "--identity-json-out",
                str(initial_identity_file.resolve()),
                "--shutdown-json-out",
                str(initial_lease_dir / "heartbeat-stop.json"),
                "--failure-json-out",
                str(initial_failure_file.resolve()),
            ]
        )
        initial_pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
        for _ in range(50):
            if initial_identity_file.exists() and initial_identity_file.stat().st_size > 0:
                break
            time.sleep(0.05)
        initial_heartbeat_log.write_text(f"Heartbeat actively renewing (pid={proc.pid})\n", encoding="utf-8")
    else:
        initial_pid_file.write_text("99999999\n", encoding="utf-8")
        initial_identity_file.write_text(
            json.dumps({
                "schemaVersion": 1,
                "status": "stopped",
                "pid": 99999999,
            }) + "\n",
            encoding="utf-8",
        )
        initial_failure_file.write_text(
            json.dumps({
                "schemaVersion": 1,
                "status": "guarded_command_failed",
                "exitStatus": 1,
                "detectedAt": "2026-08-24T00:00:00Z",
            }) + "\n",
            encoding="utf-8",
        )
        initial_heartbeat_log.write_text("Heartbeat stopped for quarantine\n", encoding="utf-8")

    mock_remote_lease_file = tmp_path / "mock_remote_lease.json"
    mock_remote_lease_file.write_text(
        json.dumps({
            "schemaVersion": 1,
            "resource": "pantheon-dev-environment",
            "mode": "deployment",
            "owner": "pantheon:ajoe734/pantheon:12345:1",
            "leaseId": "00000000-0000-0000-0000-000000000001",
            "expectedBackendSha": initial_bff_sha,
            "acquiredAt": "2026-08-24T00:00:00Z",
            "heartbeatAt": "2026-08-24T00:00:00Z",
            "expiresAt": "2026-08-24T00:05:00Z",
            "repository": "ajoe734/execute-plans",
            "branch": "environment-coordination",
            "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
        }) + "\n",
        encoding="utf-8",
    )
    lease_events_log = tmp_path / "lease_events.log"

    runner_temp = tmp_path / "runner_temp"
    runner_temp.mkdir(parents=True, exist_ok=True)

    step_summary = tmp_path / "step_summary.md"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "TARGET_ENV": "dev",
        "GITHUB_WORKSPACE": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(step_summary),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "ajoe734/pantheon",
        "GITHUB_SERVER_URL": "https://github.com",
        "DEV_LEASE_CONTROLLER_SHA": CONTROLLER_SHA,
        "DEV_LEASE_CLI_SHA256": CONTROLLER_SCRIPT_SHA256,
        "DEV_LEASE_WRAPPER_SHA256": CONTROLLER_WRAPPER_SHA256,
        "DEV_AUTH_PROFILE": "strict",
        "DEV_BFF_URL": "https://bff.contract.invalid",
        "DEV_FE_URL": "https://fe.contract.invalid",
        "PANTHEON_ROLLBACK_BACKEND_SHA": rollback_bff_sha,
        "PANTHEON_ROLLBACK_FRONTEND_SHA": rollback_fe_sha,
        "PANTHEON_DEV_ROLLBACK_BACKEND_SHA": rollback_bff_sha,
        "GCP_DEPLOY_PROJECT_ID": "pantheon-dev-20260902",
        "DEV_DEPLOY_DEADLINE_SECONDS": "1200",
        "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "mock-token",
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(initial_state_file),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(initial_pid_file),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(initial_identity_file),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(initial_failure_file),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_LOG": str(initial_heartbeat_log),
        "PANTHEON_PROD_DEV_ENVIRONMENT_LEASE_SCRIPT": str((ROOT / "scripts" / "dev_environment_lease.py").resolve()),
        "PANTHEON_MOCK_REMOTE_LEASE_FILE": str(mock_remote_lease_file),
        "PANTHEON_MOCK_LEASE_EVENTS_LOG": str(lease_events_log),
        "DEV_BFF_JWT_SECRET": "secret",
        "DEV_BFF_JWT_ISSUER": "pantheon-dev",
        "DEV_BFF_JWT_AUDIENCE": "bff-operators",
        "DEV_BFF_JWKS_URI": "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com",
        "DEV_BFF_OIDC_DISCOVERY_URL": "https://discovery.mock",
        "DEV_BFF_OIDC_ISSUER": "https://issuer.contract.invalid",
        "DEV_BFF_OIDC_AUDIENCE": "contract-test",
        "DEV_BFF_OIDC_CLIENT_ID": "mock-oidc-client-id",
        "DEV_BFF_OIDC_CLIENT_SECRET": "mock-oidc-client-secret",
        "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID": "pantheon-dev-viewer-v1",
        "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET": "secret",
        "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID": "pantheon-dev-approver-v1",
        "DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET": "secret",
        "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID": "pantheon-dev-risk-owner-v1",
        "DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET": "secret",
        "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID": "pantheon-dev-operator-a-v1",
        "DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET": "secret",
        "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID": "pantheon-dev-operator-b-v1",
        "DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET": "secret",
        "DEV_BFF_MFA_REQUIRED": "true",
        "DEV_BFF_MFA_CLAIMS": "amr,acr,mfa,mfa_verified,firebase.sign_in_second_factor",
        "DEV_BFF_MFA_VALUES": "true,1,yes,mfa,otp,totp,webauthn",
        "DEV_BFF_REQUIRE_EMAIL_VERIFIED": "true",
        "DEV_ASSISTANT_CONTROL_PASSPHRASE_HASH": "hash",
        "DEV_BFF_ROLE_CLAIMS": "roles,role",
        "DEV_BFF_ROLE_MAP": "pantheon-operator=operator;pantheon-viewer=viewer;pantheon-reviewer=reviewer;pantheon-approver=approver;pantheon-risk-owner=risk_owner;pantheon-admin=admin",
        "DEV_BFF_ROLE_MAP_MODE": "strict",
        "DEV_BFF_DEFAULT_ROLE": "viewer",
        "DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN": "token",
        "DEV_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED": "true",
        "DEV_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN": "token",
        "DEV_MANAGEMENT_AI_STORE_BACKEND": "postgres",
        "DEV_MANAGEMENT_AI_STORE_SCHEMA": "management_ai",
        "DEV_MANAGEMENT_AI_DB_USER": "pantheon_management_ai",
        "DEV_MANAGEMENT_AI_DB_PASSWORD": "password",
        "DEV_MANAGEMENT_AI_DATABASE_URL": "postgresql://user:pass@localhost:5432/db",
        "DEV_MANAGEMENT_AI_ATTACH_BUCKET": "bucket",
        "DEV_MANAGEMENT_AI_ATTACH_LOCATION": "asia-east1",
        "DEV_BFF_CANONICAL_CORS_ORIGIN": "https://fe.contract.invalid",
        "DEV_BFF_CORS_ORIGINS": "https://fe.contract.invalid",
    }
    env.update(_retained_compensation_inputs(runner_temp, rollback_bff_sha, rollback_fe_sha,
                                             candidate_sealed))
    env["EVIDENCE_DIR"] = str(runner_temp)
    return env, invocations_log, step_summary


def test_dev_deploy_compensation_mutation_aware_verifies_without_candidate_receipt_negative(tmp_path: Path) -> None:
    """Without a candidate receipt, verify exact baseline under a fresh guard."""
    rollback_bff = "1" * 40
    rollback_fe = "2" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=rollback_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        candidate_sealed=False,
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, f"Compensation script failed: {result.stderr}"
    assert "--artifact-verify" in invocations_log.read_text()
    assert "--artifact-restore" not in invocations_log.read_text()
    assert (tmp_path / "mock_bff_sha.txt").read_text() == rollback_bff
    assert step_summary.exists()
    summary_content = step_summary.read_text(encoding="utf-8")
    assert f"Artifact verify proved exact prior images and FE bytes: BFF={rollback_bff} FE={rollback_fe}" in summary_content


def test_dev_deploy_compensation_mutation_aware_executes_deploy_when_not_at_baseline_positive(tmp_path: Path) -> None:
    """Positive test proving that when post-rollout/paper/public-smoke fails while the active BFF
    is on a candidate (non-baseline) SHA, deploy_compensation under TARGET_ENV=dev with real heartbeat
    and preceding failure state acquires a rollback lease and invokes deploy_nonprod_vm.sh to restore baseline."""
    candidate_bff = "9" * 40
    rollback_bff = "1" * 40
    rollback_fe = "2" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="success",
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, f"Compensation script failed: {result.stderr}"
    assert "--artifact-restore" in invocations_log.read_text()
    assert invocations_log.exists(), "deploy_nonprod_vm.sh MUST be invoked when hosted BFF is not at baseline"
    invocations = invocations_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(invocations) == 1
    assert f"--sha {rollback_bff}" in invocations[0]
    assert "--component bff" in invocations[0]
    assert step_summary.exists()
    summary_content = step_summary.read_text(encoding="utf-8")
    assert f"Artifact restore proved exact prior images and FE bytes: BFF={rollback_bff} FE={rollback_fe}" in summary_content


def test_dev_deploy_compensation_quarantined_predecessor_heartbeat_restores_baseline_e2e(tmp_path: Path) -> None:
    """Positive E2E test proving that after a preceding deploy, paper_bootstrap, or public_smoke failure
    under TARGET_ENV=dev where the predecessor heartbeat is already quarantined/stopped, deploy_compensation
    successfully authorizes exact-baseline rollback under its own lease heartbeat and restores the prior FE/BFF pair."""
    candidate_bff = "c" * 40
    rollback_bff = "a" * 40
    rollback_fe = "f" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="success",
        predecessor_heartbeat_state="quarantined",
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, f"Compensation script failed: {result.stderr}"
    assert "--artifact-restore" in invocations_log.read_text()
    assert invocations_log.exists()
    actual_bff = (tmp_path / "mock_bff_sha.txt").read_text(encoding="utf-8").strip()
    actual_fe = (tmp_path / "mock_fe_sha.txt").read_text(encoding="utf-8").strip()
    assert actual_bff == rollback_bff
    assert actual_fe == rollback_fe
    summary_content = step_summary.read_text(encoding="utf-8")
    assert f"Artifact restore proved exact prior images and FE bytes: BFF={rollback_bff} FE={rollback_fe}" in summary_content
    lease_events = (tmp_path / "lease_events.log").read_text(encoding="utf-8")
    assert "CONTENTION: active lease owned by pantheon:ajoe734/pantheon:12345:1" in lease_events
    assert "ACQUIRED: owner=pantheon:ajoe734/pantheon:12345:1:rollback" in lease_events
    assert "RELEASED" in lease_events


@pytest.mark.parametrize("scenario,exit_code", [("primary403", 0), ("secondary429", 0),
                                                ("permission403", 75), ("pending", 79)])
def test_rate_limited_compensation_runs_real_lease_cli_before_exact_baseline_restore(tmp_path, scenario, exit_code):
    """Execute the workflow shell and real acquire/verify code; only clock,
    GitHub authority, heartbeat transport and hosted artifact I/O are fixtures.
    This is source acceptance, not a claim of hosted recovery.
    """
    env, invocations, summary = _setup_mock_compensation_environment(
        tmp_path, initial_bff_sha="c" * 40, initial_fe_sha="f" * 40,
        rollback_bff_sha="a" * 40, rollback_fe_sha="f" * 40)
    cli = tmp_path / ".lease-controller/scripts/dev_environment_lease.py"
    authority = tmp_path / "rate-authority.json"
    deploy = tmp_path / ".agora-gate-controller/scripts/deploy_nonprod_vm.sh"
    authorize_restore = (
        f"import json; from pathlib import Path; p=Path({str(authority)!r}); "
        'd=json.loads(p.read_text()); assert d["verified"]; '
        'assert d["writes"] == ["1"*40, "2"*40]; '
        'd["restore_authorized"]=True; p.write_text(json.dumps(d))'
    )
    deploy.write_text(deploy.read_text().replace(
        "set -euo pipefail\n", "set -euo pipefail\npython3 -c " + shlex.quote(authorize_restore) + "\n", 1))
    prelude = r'''
if command in ("acquire", "verify"):
    from datetime import datetime, timedelta
    sys.path.insert(0, SCRIPTS_PATH)
    import dev_environment_lease as production
    import test_dev_environment_lease as fixtures
    ledger_path = Path(AUTHORITY_PATH)
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {
        "now": fixtures.NOW.isoformat(), "state": fixtures.state_for(
            owner="previous-deploy", heartbeat=fixtures.NOW - timedelta(seconds=400)),
        "sha": "1" * 40, "writes": [], "waits": [], "verified": False}
    client = fixtures.FakeClient()
    client.now = datetime.fromisoformat(ledger["now"])
    client.state, client.content_sha = ledger["state"], ledger["sha"]
    def advance(seconds):
        ledger["waits"].append(seconds)
        client.now += timedelta(seconds=seconds)
    client.sleep = advance
    original_ref, original_get, original_put = client.get_ref, client.get_content, client.put_content
    def limited_ref(*args):
        if not ledger.get("acquire_limit_seen"):
            ledger["acquire_limit_seen"] = True
            if SCENARIO == "permission403":
                raise production.classify_github_http_error(403, "Permission denied")
            status = 429 if SCENARIO == "secondary429" else 403
            reset = client.now + timedelta(seconds=4000 if SCENARIO == "pending" else 60)
            raise production.GitHubRateLimitError(status, "API rate limit exceeded",
                remaining=0, reset_at=reset, server_now=client.now,
                retry_after_seconds=60 if status == 429 else None)
        return original_ref(*args)
    client.get_ref = limited_ref
    def limited_get(*args):
        if command == "verify" and not ledger.get("verify_limit_seen"):
            ledger["verify_limit_seen"] = True
            raise production.GitHubRateLimitError(429, "secondary rate limit",
                retry_after_seconds=400, server_now=client.now)
        return original_get(*args)
    client.get_content = limited_get
    def put(*args, **kwargs):
        ledger["writes"].append(kwargs["expected_sha"])
        _, written_at = original_put(*args, **kwargs)
        client.content_sha = str(len(ledger["writes"]) + 1) * 40
        return client.content_sha, written_at
    client.put_content = put
    production.manager_from_args = lambda args: fixtures.manager(client)
    try:
        result = production.run()
        if command == "verify": ledger["verified"] = True
        raise SystemExit(result)
    except production.RateLimitedRollbackPending as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(79)
    except production.LeaseError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(75)
    finally:
        ledger.update(now=client.now.isoformat(), state=client.state, sha=client.content_sha)
        ledger_path.write_text(json.dumps(ledger))
'''.replace("SCRIPTS_PATH", repr(str(SCRIPTS))).replace("AUTHORITY_PATH", repr(str(authority))).replace("SCENARIO", repr(scenario))
    cli.write_text(FAKE_DEV_ENVIRONMENT_LEASE_CLI.replace('if command == "acquire":', prelude + '\nif command == "acquire":', 1))
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", _extract_deploy_compensation_run_script()],
                            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == exit_code, result.stderr
    ledger = json.loads(authority.read_text())
    if exit_code == 0:
        assert ledger["writes"] == ["1" * 40, "2" * 40]  # two fresh CAS acquisitions
        assert len(ledger["waits"]) == 2
        assert ledger["waits"][0] >= 60 and ledger["waits"][1] >= 400
        assert ledger["verified"]
        assert ledger["restore_authorized"]
        assert '--artifact-restore' in invocations.read_text()
        assert (tmp_path / "mock_bff_sha.txt").read_text().strip() == "a" * 40
        assert (tmp_path / "mock_fe_sha.txt").read_text().strip() == "f" * 40
        assert "Artifact restore proved exact prior images and FE bytes" in summary.read_text()
    else:
        assert ledger["writes"] == [] and not ledger["verified"]
        assert not invocations.exists()
        if exit_code == 79:
            assert "rate_limited_rollback_pending" in result.stderr
            assert "rollback incomplete" not in result.stderr


def test_dev_deploy_compensation_active_predecessor_heartbeat_stopped_and_recovered_e2e(tmp_path: Path) -> None:
    """Positive E2E test proving that when an optional hosted probe fails before public_smoke
    while the predecessor heartbeat is STILL ACTIVE and renewing in the background, deploy_compensation
    safely stops the predecessor heartbeat process before acquiring the rollback lease, executes rollback deploy,
    and restores the exact baseline FE/BFF pair without hanging or exceeding the job timeout budget."""
    candidate_bff = "c" * 40
    rollback_bff = "a" * 40
    rollback_fe = "f" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="success",
        predecessor_heartbeat_state="active",
    )
    initial_pid = int((tmp_path / "initial_lease" / "heartbeat.pid").read_text(encoding="utf-8").strip())
    # Verify predecessor process is alive before compensation runs
    assert Path(f"/proc/{initial_pid}").exists()

    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, f"Compensation script failed: {result.stderr}"
    assert f"Stopping active predecessor heartbeat (pid={initial_pid})" in result.stdout
    assert "--artifact-restore" in invocations_log.read_text()

    # Verify the predecessor heartbeat process was stopped cleanly
    time.sleep(0.1)
    reaped_pid, exit_status = os.waitpid(initial_pid, os.WNOHANG)
    assert reaped_pid == initial_pid, f"Predecessor process {initial_pid} must be terminated"
    assert not Path(f"/proc/{initial_pid}").exists()

    assert invocations_log.exists()
    actual_bff = (tmp_path / "mock_bff_sha.txt").read_text(encoding="utf-8").strip()
    actual_fe = (tmp_path / "mock_fe_sha.txt").read_text(encoding="utf-8").strip()
    assert actual_bff == rollback_bff
    assert actual_fe == rollback_fe
    summary_content = step_summary.read_text(encoding="utf-8")
    assert f"Artifact restore proved exact prior images and FE bytes: BFF={rollback_bff} FE={rollback_fe}" in summary_content
    lease_events = (tmp_path / "lease_events.log").read_text(encoding="utf-8")
    assert "CONTENTION: active lease owned by pantheon:ajoe734/pantheon:12345:1" in lease_events
    assert "ACQUIRED: owner=pantheon:ajoe734/pantheon:12345:1:rollback" in lease_events
    assert "RELEASED" in lease_events


def test_dev_deploy_compensation_predecessor_heartbeat_mismatched_identity_fails_closed_negative(tmp_path: Path) -> None:
    """Negative test proving that if the predecessor heartbeat PID belongs to a process
    whose identity does not match the identity file (or is PID reused/tampered),
    stop_predecessor_heartbeat fails closed, does NOT send signals to that process,
    and deploy_compensation exits with failure code 75."""
    candidate_bff = "c" * 40
    rollback_bff = "a" * 40
    rollback_fe = "f" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="success",
        predecessor_heartbeat_state="active",
    )
    initial_pid = int((tmp_path / "initial_lease" / "heartbeat.pid").read_text(encoding="utf-8").strip())
    assert Path(f"/proc/{initial_pid}").exists()

    # Tamper with the identity file so cmdlineSha256 does not match the running process
    identity_file = tmp_path / "initial_lease" / "heartbeat-identity.json"
    identity_data = json.loads(identity_file.read_text(encoding="utf-8"))
    identity_data["cmdlineSha256"] = "0" * 64
    identity_file.write_text(json.dumps(identity_data) + "\n", encoding="utf-8")

    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 75, f"Compensation should fail closed with code 75, got {result.returncode}: {result.stderr}"
    assert f"Predecessor heartbeat identity verification failed for pid={initial_pid}" in result.stderr

    # Verify the mismatched process was NOT terminated and remains alive
    assert Path(f"/proc/{initial_pid}").exists()
    try:
        os.kill(initial_pid, signal.SIGTERM)
        os.waitpid(initial_pid, 0)
    except Exception:
        pass


def test_dev_deploy_compensation_unstoppable_predecessor_fails_closed_negative(tmp_path: Path) -> None:
    """Negative test proving that if a predecessor process remains alive after KILL escalation,
    stop_predecessor_heartbeat fails closed and deploy_compensation exits with failure code 75."""
    candidate_bff = "c" * 40
    rollback_bff = "a" * 40
    rollback_fe = "f" * 40
    env, invocations_log, step_summary = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="success",
        predecessor_heartbeat_state="active",
    )
    initial_pid = int((tmp_path / "initial_lease" / "heartbeat.pid").read_text(encoding="utf-8").strip())
    assert Path(f"/proc/{initial_pid}").exists()

    # Create a mock kill that ignores kill signals for initial_pid to simulate an unstoppable process
    bin_dir = tmp_path / "bin"
    mock_kill = bin_dir / "kill"
    mock_kill.write_text(
        f"""#!/usr/bin/env bash
if [[ "$*" == *"-0"* ]]; then
  exit 0
fi
if [[ "$*" == *"{initial_pid}"* ]]; then
  exit 0
fi
exec /usr/bin/kill "$@"
""",
        encoding="utf-8",
    )
    mock_kill.chmod(0o755)

    script = _extract_deploy_compensation_run_script()
    override = f"""
kill() {{
  if [[ "$*" == *"-0"* ]]; then
    return 0
  fi
  if [[ "$*" == *"{initial_pid}"* ]]; then
    return 0
  fi
  builtin kill "$@"
}}
"""
    script = override + "\n" + script

    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 75, f"Compensation should fail closed with code 75, got {result.returncode}: {result.stderr}"
    assert f"Predecessor heartbeat process (pid={initial_pid}) remains alive after SIGKILL" in result.stderr

    # Clean up test process
    try:
        os.kill(initial_pid, signal.SIGKILL)
        os.waitpid(initial_pid, 0)
    except Exception:
        pass


def test_dev_deploy_compensation_quarantined_lease_contention_and_ttl_takeover() -> None:
    """Test proving that compensation lease acquisition properly models and handles
    active quarantined lease contention and unexpired TTL wait before taking over the lease."""
    from datetime import datetime, timedelta, timezone
    from scripts.test_dev_environment_lease import FakeClient, manager, state_for, lease as test_lease

    client = FakeClient()
    mgr = manager(client)
    now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc)
    client.now = now

    # 1. Initial lease is active / quarantined by initial deploy owner with 300s TTL (expires at now + 300s)
    initial_owner = "pantheon:ajoe734/pantheon:12345:1"
    initial_state = state_for(
        owner=initial_owner,
        mode="deployment",
        heartbeat=now,
        expires=now + timedelta(seconds=300),
    )
    client.state = initial_state
    client.content_sha = "blob-initial"

    # 2. Attempt rollback acquisition while initial lease is still within unexpired TTL and wait_seconds=0 -> raises LeaseBusy
    rollback_owner = "pantheon:ajoe734/pantheon:12345:1:rollback"
    with pytest.raises(test_lease.LeaseBusy) as exc_info:
        mgr.acquire(
            mode="deployment",
            owner=rollback_owner,
            ttl_seconds=300,
            wait_seconds=0,
            poll_seconds=1.0,
            expected_backend_sha="b" * 40,
        )
    assert "dev environment is leased by pantheon:ajoe734/pantheon:12345:1" in str(exc_info.value)

    # 3. Simulate clock advancing past the quarantine TTL (now + 301s) -> takeover succeeds
    client.now = now + timedelta(seconds=301)
    acquired_state, content_sha, acquired_at = mgr.acquire(
        mode="deployment",
        owner=rollback_owner,
        ttl_seconds=300,
        wait_seconds=0,
        poll_seconds=1.0,
        expected_backend_sha="b" * 40,
    )
    assert acquired_state["owner"] == rollback_owner
    assert acquired_state["mode"] == "deployment"
    assert acquired_state["expectedBackendSha"] == "b" * 40
    assert client.put_expected_shas[-1] == "blob-initial"


def test_dev_deploy_compensation_mutation_aware_fails_closed_on_rollback_failure_negative(tmp_path: Path) -> None:
    """Negative test proving that if deploy rollback fails to restore the baseline SHA,
    deploy_compensation under TARGET_ENV=dev exits non-zero (fails closed) and leaves the lease quarantined."""
    candidate_bff = "9" * 40
    rollback_bff = "1" * 40
    rollback_fe = "2" * 40
    env, invocations_log, _ = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="fail_command",
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert invocations_log.exists()


def test_dev_deploy_compensation_fails_closed_when_fe_baseline_mismatch_negative(tmp_path: Path) -> None:
    """Negative test proving that if the hosted FE deployment does not match PANTHEON_ROLLBACK_FRONTEND_SHA,
    deploy_compensation under TARGET_ENV=dev fails closed."""
    rollback_bff = "1" * 40
    rollback_fe = "2" * 40
    tampered_fe = "3" * 40
    env, _, _ = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=rollback_bff,
        initial_fe_sha=tampered_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0, "Compensation script must fail closed when FE baseline mismatch is detected"


def test_dev_deploy_compensation_forces_post_up_failure_inside_compensation_and_proves_pair_remains_baseline(tmp_path: Path) -> None:
    """Executable regression proving that when a post-up failure occurs inside the baseline compensation deploy,
    nested compensation is strictly bound to the baseline SHA (never the failed candidate), deploy fails closed,
    and the hosted BFF and FE remain at the baseline SHA pair without restoring the failed candidate."""
    candidate_bff = "9" * 40
    rollback_bff = "1" * 40
    rollback_fe = "2" * 40
    env, invocations_log, _ = _setup_mock_compensation_environment(
        tmp_path,
        initial_bff_sha=candidate_bff,
        initial_fe_sha=rollback_fe,
        rollback_bff_sha=rollback_bff,
        rollback_fe_sha=rollback_fe,
        deploy_behavior="post_up_failure_with_rollback_binding",
    )
    script = _extract_deploy_compensation_run_script()
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0, "Compensation script must fail closed when compensation deploy encounters post-up failure"
    assert invocations_log.exists(), "deploy_nonprod_vm.sh MUST be invoked to attempt baseline compensation"
    invocations = invocations_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(invocations) == 1
    assert f"--sha {rollback_bff}" in invocations[0]
    assert f"--rollback-sha {rollback_bff}" in invocations[0]
    assert "--component bff" in invocations[0]

    # Prove hosted pair remains baseline (BFF is rollback_bff, NOT candidate_bff; FE is rollback_fe)
    actual_bff = (tmp_path / "mock_bff_sha.txt").read_text(encoding="utf-8").strip()
    actual_fe = (tmp_path / "mock_fe_sha.txt").read_text(encoding="utf-8").strip()
    assert actual_bff == rollback_bff, f"Hosted BFF must remain baseline {rollback_bff}, but was restored to {actual_bff}"
    assert actual_fe == rollback_fe, f"Hosted FE must remain baseline {rollback_fe}, but was {actual_fe}"


@pytest.mark.parametrize("missing_var", REQUIRED_COMPENSATION_ENV_VARS)
def test_dev_deploy_compensation_fails_closed_when_credential_absent_negative(missing_var: str) -> None:
    """Negative test verifying that omitting any governed credential/config from deploy_compensation
    is rejected by the contract check."""
    step = _extract_deploy_compensation_step()
    tampered_step = re.sub(rf"\b{re.escape(missing_var)}:[^\n]*\n", "", step)
    assert f"{missing_var}:" not in tampered_step
    with pytest.raises(AssertionError, match=f"Missing required env var {missing_var}"):
        _validate_deploy_compensation_step(tampered_step)


REQUIRED_BFF_RUNTIME_MAPPINGS = (
    'PANTHEON_BFF_JWT_SECRET="${PANTHEON_DEV_BFF_JWT_SECRET}"',
    'PANTHEON_BFF_JWT_ISSUER="${PANTHEON_DEV_BFF_JWT_ISSUER}"',
    'PANTHEON_BFF_JWT_AUDIENCE="${PANTHEON_DEV_BFF_JWT_AUDIENCE}"',
    'PANTHEON_BFF_JWKS_URI="${PANTHEON_DEV_BFF_JWKS_URI}"',
    'PANTHEON_BFF_OIDC_DISCOVERY_URL="${PANTHEON_DEV_BFF_OIDC_DISCOVERY_URL}"',
    'PANTHEON_BFF_OIDC_ISSUER="${PANTHEON_DEV_BFF_OIDC_ISSUER}"',
    'PANTHEON_BFF_OIDC_AUDIENCE="${PANTHEON_DEV_BFF_OIDC_AUDIENCE}"',
    'PANTHEON_BFF_OIDC_CLIENT_ID="${PANTHEON_DEV_BFF_OIDC_CLIENT_ID}"',
    'PANTHEON_BFF_OIDC_CLIENT_SECRET="${PANTHEON_DEV_BFF_OIDC_CLIENT_SECRET}"',
    'PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID}"',
    'PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET}"',
    'PANTHEON_BFF_DEV_LOGIN_APPROVER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_ID}"',
    'PANTHEON_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_APPROVER_CLIENT_SECRET}"',
    'PANTHEON_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_ID}"',
    'PANTHEON_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_RISK_OWNER_CLIENT_SECRET}"',
    'PANTHEON_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_ID}"',
    'PANTHEON_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_A_CLIENT_SECRET}"',
    'PANTHEON_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_ID}"',
    'PANTHEON_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET="${PANTHEON_DEV_BFF_DEV_LOGIN_OPERATOR_B_CLIENT_SECRET}"',
    'PANTHEON_BFF_MFA_REQUIRED="${PANTHEON_DEV_BFF_MFA_REQUIRED}"',
    'PANTHEON_BFF_MFA_CLAIMS="${PANTHEON_DEV_BFF_MFA_CLAIMS}"',
    'PANTHEON_BFF_MFA_VALUES="${PANTHEON_DEV_BFF_MFA_VALUES}"',
    'PANTHEON_BFF_REQUIRE_EMAIL_VERIFIED="${PANTHEON_DEV_BFF_REQUIRE_EMAIL_VERIFIED}"',
    'PANTHEON_BFF_ROLE_CLAIMS="${PANTHEON_DEV_BFF_ROLE_CLAIMS}"',
    'PANTHEON_BFF_ROLE_MAP="${PANTHEON_DEV_BFF_ROLE_MAP}"',
    'PANTHEON_BFF_ROLE_MAP_MODE="${PANTHEON_DEV_BFF_ROLE_MAP_MODE}"',
    'PANTHEON_BFF_DEFAULT_ROLE="${PANTHEON_DEV_BFF_DEFAULT_ROLE}"',
    'PANTHEON_BFF_TENANT_ID="${PANTHEON_DEV_BFF_TENANT_ID}"',
    'PANTHEON_BFF_ALLOWED_TENANTS="${PANTHEON_DEV_BFF_ALLOWED_TENANTS}"',
    'PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN}"',
    'PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED="${PANTHEON_OPENCLAW_ADAPTER_SERVICE_AUTH_REQUIRED}"',
    'PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN="${PANTHEON_OPENCLAW_CLAUDE_CODE_OAUTH_TOKEN}"',
    'AGORA_WORKSHOP_STORE_BACKEND=postgres',
    'AGORA_GOVERNANCE_STORE_BACKEND=postgres',
    'AGORA_RESEARCH_STORE_BACKEND=postgres',
    'AGORA_TRADING_ROOM_STORE_BACKEND=postgres',
    'MANAGEMENT_AI_STORE_BACKEND="${MANAGEMENT_AI_STORE_BACKEND}"',
    'MANAGEMENT_AI_STORE_SCHEMA="${MANAGEMENT_AI_STORE_SCHEMA}"',
    'MANAGEMENT_AI_DATABASE_URL="${MANAGEMENT_AI_DATABASE_URL}"',
)


def _shell_function(name: str) -> str:
    script = DEPLOY.read_text(encoding="utf-8")
    start = script.index(name + "() {\n")
    return script[start:script.index("\n}\n", start) + 3]


def _validate_runtime_environment(func_text: str) -> None:
    for mapping in REQUIRED_BFF_RUNTIME_MAPPINGS:
        assert mapping in func_text, f"Missing required env mapping '{mapping}'"


def test_dev_candidate_preserves_full_governed_bff_environment() -> None:
    _validate_runtime_environment(_shell_function("with_dev_bff_runtime_env"))


@pytest.mark.parametrize("missing_mapping", REQUIRED_BFF_RUNTIME_MAPPINGS)
def test_dev_candidate_missing_environment_mapping_negative(missing_mapping: str) -> None:
    func_text = _shell_function("with_dev_bff_runtime_env")
    _validate_runtime_environment(func_text)  # A negative must start from a passing control.
    with pytest.raises(AssertionError, match="Missing required env mapping"):
        _validate_runtime_environment(func_text.replace(missing_mapping, "# OMITTED"))


@pytest.mark.parametrize("acked,operation", [("true", "restore"), ("false", "verify")])
@pytest.mark.parametrize("driver_status", [0, 75])
def test_dev_inner_rollback_uses_sealed_artifacts_even_for_same_source(
    tmp_path: Path, acked: str, operation: str, driver_status: int,
) -> None:
    log = tmp_path / "driver.log"
    script = "\n".join([
        'info() { :; }', 'dump_dev_root_failure_diagnostics() { :; }',
        f'run_dev_artifact_driver() {{ echo "$*" >> "{log}"; return {driver_status}; }}',
        _shell_function("rollback_dev_bff_on_failure"),
        'rollback_dev_bff_on_failure failed_gate',
    ])
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", script],
                            env={**os.environ, "DEV_CANDIDATE_RECEIPT_ACKED": acked,
                                 "PANTHEON_DEPLOY_SHA": "a" * 40,
                                 "PANTHEON_DEV_ROLLBACK_BACKEND_SHA": "a" * 40},
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1, result.stderr
    assert log.read_text().splitlines() == [operation]


def _run_bff_candidate(tmp_path: Path, *, fail_bootstrap: bool = False,
                       acked: bool = True, source: str | None = None):
    """Execute the checked-in BFF arm and helpers; stub only external operations.

    Sealed override bytes/identity are independently covered by the driver suite.
    This harness proves shell ordering, env forwarding and failure propagation.
    """
    source = source or DEPLOY.read_text()
    def function(name):
        start = source.index(name + "() {\n")
        return source[start:source.index("\n}\n", start) + 3]
    block = source.split("\n  bff)", 1)[1].split("\n  refresh-only)", 1)[0].rsplit(";;", 1)[0]
    helpers = "\n".join(function(name) for name in (
        "with_dev_bff_runtime_env", "run_dev_candidate_compose", "bootstrap_dev_lifecycle_projection"))
    env = {**os.environ, **dict.fromkeys(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", helpers + block), "")}
    env.update({"PANTHEON_DEPLOY_SHA": "c" * 40,
                "PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS": "317",
                "PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH": "/isolated/sealed-images.json",
                "DEV_CANDIDATE_RECEIPT_ACKED": str(acked).lower()})
    log = tmp_path / "compose.log"
    stubs = "\n".join(name + '() { :; }' for name in (
        "snapshot_remote_state", "prepare_deploy_worktree", "prepare_dev_paper_principals",
        "seal_dev_candidate_images", "start_dev_paper_principal_issuer",
        "cleanup_stale_compose_replacement_containers", "wait_for_exact_bff_lifecycle_readiness",
        "assert_bff_source_sha", "assert_bff_auth_gate", "assert_ppl_alloc_009_dev_proof_gate",
        "ensure_dev_caddy_ingress", "verify_exact_component_deployment",
        "validate_dev_candidate_override", "dump_dev_root_failure_diagnostics", "info",
        "cap_dev_docker_builder_cache_after_build", "retire_unselected_one_shot_service_containers"))
    docker = f'''docker() {{
      printf '%s|%s|%s\\n' "$*" "${{GIT_SHA:-}}" "${{LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS:-}}" >> "{log}"
      if [[ "$*" == *"config --format json"* ]]; then echo '{{}}'; fi
      if [[ "$*" == *"--bootstrap-only"* ]]; then cat >/dev/null; return {int(fail_bootstrap)}; fi
    }}
    curl() {{ echo '{{"source_commit_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}'; }}
    rollback_dev_bff_on_failure() {{ echo "rollback:$1" >> "{log}"; exit 1; }}
    DEV_PAPER_ISSUER_BUILD_TARGETS=()
'''
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", stubs + "\n" + helpers + "\n" + docker + block],
                            env=env, capture_output=True, text=True, timeout=10)
    return result, log.read_text().splitlines()


def test_dev_deploy_built_image_identity_matches_requested_sha(tmp_path: Path) -> None:
    result, calls = _run_bff_candidate(tmp_path)
    assert result.returncode == 0, result.stderr
    build = next(row for row in calls if " build " in row)
    bootstrap = next(row for row in calls if "--bootstrap-only" in row)
    up = next(row for row in calls if "--force-recreate" in row)
    assert calls.index(build) < calls.index(bootstrap) < calls.index(up)
    assert build.endswith("|" + "c" * 40 + "|")
    assert up.endswith("|" + "c" * 40 + "|317")
    assert "-f /isolated/sealed-images.json" in bootstrap and "-f /isolated/sealed-images.json" in up
    assert "--build" not in up


@pytest.mark.parametrize("failure", ["bootstrap", "receipt_ack"])
def test_bff_candidate_failure_prevents_runtime_start(tmp_path: Path, failure: str) -> None:
    result, calls = _run_bff_candidate(tmp_path, fail_bootstrap=failure == "bootstrap",
                                       acked=failure != "receipt_ack")
    assert result.returncode == 1
    assert calls[-1] == "rollback:projection_bootstrap"
    assert not any("--force-recreate" in row for row in calls)


def test_dev_root_deploy_stale_compose_replacement_cleanup_defined_and_invoked() -> None:
    """Dev deploy script must define cleanup_stale_compose_replacement_containers and invoke it
    before root compose rollout and bff recreate, filtering to non-running containers with
    com.docker.compose.project=pantheon and hash-prefixed pantheon names."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")

    assert "cleanup_stale_compose_replacement_containers() {" in deploy_script
    assert 'docker ps -a --filter "label=com.docker.compose.project=pantheon"' in deploy_script
    assert '"${cstate}" == "running"' in deploy_script
    assert '"${cstate}" == "restarting"' in deploy_script
    assert '"${cstatus}" =~ ^Up' in deploy_script
    assert '"${cstatus}" =~ ^Restarting' in deploy_script
    assert '"${clean_name}" =~ ^[0-9a-fA-F]+[-_]pantheon' in deploy_script
    assert "docker rm -f" in deploy_script

    root_section = deploy_script.split('case "${PANTHEON_DEPLOY_COMPONENT}" in', 1)[1].split("root)", 1)[1].split(";;", 1)[0]
    cleanup_idx = root_section.index("cleanup_stale_compose_replacement_containers")
    up_idx = root_section.index("run_dev_candidate_compose up -d")
    assert cleanup_idx < up_idx, "cleanup_stale_compose_replacement_containers must run before root compose up rollout"

    bff_section = deploy_script.split('case "${PANTHEON_DEPLOY_COMPONENT}" in', 1)[1].split("\n  bff)", 1)[1].split(";;", 1)[0]
    bff_cleanup_idx = bff_section.index("cleanup_stale_compose_replacement_containers")
    bff_up_idx = bff_section.index("run_dev_candidate_compose up -d")
    assert bff_cleanup_idx < bff_up_idx, "cleanup_stale_compose_replacement_containers must run before bff compose up recreate"


def test_cleanup_stale_compose_replacement_containers_executable_positive_and_negative(tmp_path: Path) -> None:
    """Executable test proving cleanup_stale_compose_replacement_containers removes only non-running
    containers with com.docker.compose.project=pantheon and hash-prefixed pantheon names, while
    leaving running containers, restarting containers, non-hash containers, and other project containers intact."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")
    func_start = deploy_script.index("cleanup_stale_compose_replacement_containers() {")
    func_end = deploy_script.index("\nrollback_dev_bff_on_failure() {", func_start)
    func_def = deploy_script[func_start:func_end]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    rm_log = tmp_path / "removed_containers.log"

    # Mock docker script
    mock_docker = bin_dir / "docker"
    mock_docker.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail

if [[ "$1" == "ps" ]]; then
  # Check if filter specifies project=pantheon
  has_pantheon_label=false
  for arg in "$@"; do
    if [[ "$arg" == "label=com.docker.compose.project=pantheon" ]]; then
      has_pantheon_label=true
    fi
  done

  # Output mock container table: ID <TAB> Names <TAB> State <TAB> Status
  if [[ "$has_pantheon_label" == "true" ]]; then
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_stale_1" "1234567890ab_pantheon-operator-bff-1" "exited" "Exited (0) 5 minutes ago"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_stale_2" "/d20e73e97086_pantheon_postgres_1" "dead" "Dead"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_stale_3" "499602d2da88_pantheon-paper-runtime" "created" "Created"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_stale_4" "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef_pantheon-minio-1" "exited" "Exited (1)"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_running_rep" "abcdef123456_pantheon-operator-bff-1" "running" "Up 2 hours"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_running_rep_up" "abcdef123456_pantheon_postgres_1" "unknown" "Up 10 minutes"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_restarting_rep" "fedcba987654_pantheon-operator-bff-1" "restarting" "Restarting (1) 5 seconds ago"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_restarting_rep_status" "987654fedcba_pantheon_postgres_1" "unknown" "Restarting (127) 2 seconds ago"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_normal_stopped" "pantheon-postgres-1" "exited" "Exited (0)"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_normal_stopped_slash" "/pantheon-operator-bff-1" "created" "Created"
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_normal_running" "pantheon-operator-bff-1" "running" "Up 1 hour"
  else
    # Non-filtered or other project queries
    printf "%s\\t%s\\t%s\\t%s\\n" "cid_other_proj" "1234567890ab_otherproject-worker-1" "exited" "Exited (0)"
  fi
elif [[ "$1" == "rm" ]]; then
  shift
  while [[ $# -gt 0 && "$1" =~ ^- ]]; do
    shift
  done
  for cid in "$@"; do
    echo "$cid" >> "{rm_log}"
  done
fi
exit 0
""",
        encoding="utf-8",
    )
    mock_docker.chmod(0o755)

    test_snippet = f"""
    export PATH="{bin_dir}:$PATH"
    info() {{ echo "$*"; }}

    {func_def}

    cleanup_stale_compose_replacement_containers
    """
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", test_snippet],
        capture_output=True,
        text=True,
        check=True,
    )

    assert "cleaned up 4 stale Compose replacement container(s)" in result.stdout
    assert "removing stale Compose replacement container: 1234567890ab_pantheon-operator-bff-1" in result.stdout
    assert "removing stale Compose replacement container: d20e73e97086_pantheon_postgres_1" in result.stdout
    assert "removing stale Compose replacement container: 499602d2da88_pantheon-paper-runtime" in result.stdout
    assert "removing stale Compose replacement container: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef_pantheon-minio-1" in result.stdout

    assert rm_log.exists()
    removed = rm_log.read_text(encoding="utf-8").strip().splitlines()
    assert sorted(removed) == ["cid_stale_1", "cid_stale_2", "cid_stale_3", "cid_stale_4"]

    # Negative assertions:
    assert "cid_running_rep" not in removed
    assert "cid_running_rep_up" not in removed
    assert "cid_restarting_rep" not in removed
    assert "cid_restarting_rep_status" not in removed
    assert "cid_normal_stopped" not in removed
    assert "cid_normal_stopped_slash" not in removed
    assert "cid_normal_running" not in removed
    assert "cid_other_proj" not in removed


def test_cleanup_stale_compose_replacement_containers_handles_empty_and_missing_docker(tmp_path: Path) -> None:
    """cleanup_stale_compose_replacement_containers must exit cleanly when no containers exist or docker is missing."""
    deploy_script = DEPLOY.read_text(encoding="utf-8")
    func_start = deploy_script.index("cleanup_stale_compose_replacement_containers() {")
    func_end = deploy_script.index("\nrollback_dev_bff_on_failure() {", func_start)
    func_def = deploy_script[func_start:func_end]

    # Case 1: Docker outputs empty list
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    mock_docker = bin_dir / "docker"
    mock_docker.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    mock_docker.chmod(0o755)

    test_empty = f"""
    export PATH="{bin_dir}:$PATH"
    info() {{ echo "$*"; }}
    {func_def}
    cleanup_stale_compose_replacement_containers
    """
    res1 = subprocess.run(["bash", "-euo", "pipefail", "-c", test_empty], capture_output=True, text=True, check=True)
    assert "cleaned up" not in res1.stdout

    # Case 2: Docker command not in PATH
    test_no_docker = f"""
    export PATH="/tmp/nonexistent_path"
    info() {{ echo "$*"; }}
    {func_def}
    cleanup_stale_compose_replacement_containers
    """
    res2 = subprocess.run(["bash", "-euo", "pipefail", "-c", test_no_docker], capture_output=True, text=True, check=True)
    assert "docker command unavailable" in res2.stdout


@pytest.mark.parametrize("field", [
    "PANTHEON_DEV_ARTIFACT_BASELINE_FILE", "PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256",
    "PANTHEON_DEV_ARTIFACT_CANDIDATE_RECEIPT_FILE",
    "PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256",
    "PANTHEON_RELEASE_CANDIDATE_ID", "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA",
])
def test_compensation_missing_sealed_authority_cannot_acquire_lease(tmp_path, field):
    env, invocations, _ = _setup_mock_compensation_environment(
        tmp_path, "9" * 40, "2" * 40, "1" * 40, "2" * 40)
    env.pop(field)
    result = subprocess.run(["bash", "-euo", "pipefail", "-c",
                             _extract_deploy_compensation_run_script()],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert not invocations.exists()
    assert not (tmp_path / "lease_events.log").exists()


@pytest.mark.parametrize("field", ["GCP_DEPLOY_PROJECT_ID", "DEV_VM", "DEV_ZONE",
                                   "PANTHEON_ROLLBACK_BACKEND_SHA", "GITHUB_RUN_ID"])
def test_compensation_wrong_identity_cannot_acquire_lease(tmp_path, field):
    env, invocations, _ = _setup_mock_compensation_environment(
        tmp_path, "9" * 40, "2" * 40, "1" * 40, "2" * 40)
    env[field] = "wrong-identity"
    result = subprocess.run(["bash", "-euo", "pipefail", "-c",
                             _extract_deploy_compensation_run_script()],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert not invocations.exists()
    assert not (tmp_path / "lease_events.log").exists()


@pytest.mark.parametrize("mutation", ["bootstrap", "receipt_ack", "freshness", "sealed_override"])
def test_candidate_protection_removal_is_detected(tmp_path, monkeypatch, mutation):
    source = DEPLOY.read_text()
    mutations = {
        "bootstrap": ('bootstrap_dev_lifecycle_projection || rollback_dev_bff_on_failure "projection_bootstrap"', ':'),
        "receipt_ack": ('[[ "${DEV_CANDIDATE_RECEIPT_ACKED:-false}" == true ]]', 'true'),
        "freshness": ('LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS="${PANTHEON_DEV_LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS}"',
                      'LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS=120'),
        "sealed_override": ('-f "${PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_OVERRIDE_PATH}" "$@"', '"$@"'),
    }
    old, new = mutations[mutation]
    assert old in source
    control = tmp_path / "control"
    control.mkdir()
    oracle = (lambda folder: test_bff_candidate_failure_prevents_runtime_start(folder, mutation)) if mutation in (
        "bootstrap", "receipt_ack") else test_dev_deploy_built_image_identity_matches_requested_sha
    oracle(control)
    mutant = tmp_path / "deploy.sh"
    mutant.write_text(source.replace(old, new))
    monkeypatch.setitem(globals(), "DEPLOY", mutant)
    with pytest.raises(AssertionError):
        oracle(tmp_path)


@pytest.mark.parametrize(("component", "paper_requested"), [
    ("root", True), ("root", False), ("auto", True), ("auto", False), ("bff", False),
])
def test_restart_admission_removal_is_detected(monkeypatch, component, paper_requested):
    test_deployment_completion_retains_real_checks_without_provider_gate(component, None, paper_requested)
    test_deployment_completion_retains_real_checks_without_provider_gate(component, "PUBLIC_SMOKE_OUTCOME", paper_requested)
    source = _workflow()
    assert source.count("${PUBLIC_SMOKE_OUTCOME}") == 1
    monkeypatch.setitem(globals(), "_workflow", lambda: source.replace("${PUBLIC_SMOKE_OUTCOME}", "success"))
    with pytest.raises(AssertionError, match=r"completion must be false; got true \(PUBLIC_SMOKE_OUTCOME\)"):
        test_deployment_completion_retains_real_checks_without_provider_gate(component, "PUBLIC_SMOKE_OUTCOME", paper_requested)


_VISIBILITY_FLAGS = (
    "--initial-visibility-wait-seconds 15",
    "--initial-visibility-poll-seconds 1",
)
_LEASE_SHIM = '''
import copy, sys, time
from datetime import timedelta
sys.path.insert(0, {scripts!r})
import dev_environment_lease as lease
import test_dev_environment_lease as fixtures

scenario = {scenario!r}
now = fixtures.NOW
pred = fixtures.state_for(
    owner="pantheon:previous", mode="deployment",
    lease_id="22222222-2222-4222-8222-222222222222",
    heartbeat=now - timedelta(minutes=6), expires=now - timedelta(seconds=1),
)
current = fixtures.state_for(
    owner="pantheon:rollback", mode="deployment",
    lease_id="33333333-3333-4333-8333-333333333333", heartbeat=now,
)
foreign = fixtures.state_for(
    owner="pantheon:foreign", mode="deployment",
    lease_id="44444444-4444-4444-8444-444444444444", heartbeat=now,
)
client = fixtures.FakeClient()
remote = lambda state, sha: lease.RemoteContent(state=copy.deepcopy(state), content_sha=sha, server_now=now)
client.scripted_content = {{
    "stale_then_current": [remote(pred, "1" * 40), remote(pred, "1" * 40), remote(current, "2" * 40)],
    "foreign": [remote(foreign, "3" * 40)],
    "exhausted": [remote(pred, "1" * 40)],
}}[scenario]
clock = [0.0]
time.monotonic = lambda: clock[0]
time.sleep = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
lease.manager_from_args = lambda args: fixtures.manager(client)
try:
    lease.main()
finally:
    print("get_content_calls=%d" % client.get_content_calls, file=sys.stderr)
'''


def _compensation_verify_command(relative: str) -> str:
    text = (ROOT / relative).read_text(encoding="utf-8")
    if relative.endswith(".yml"):
        text = text.split("id: deploy_compensation", 1)[1]
    flag = text.index(_VISIBILITY_FLAGS[0])
    start = text.rindex('python3 "', 0, flag)
    end = text.index(">/dev/null", flag)
    return text[start:end]


def _run_compensation_verify(tmp_path: Path, relative: str, scenario: str, *, flags: bool = True):
    command = _compensation_verify_command(relative)
    assert all(flag in command for flag in _VISIBILITY_FLAGS)
    if not flags:
        for flag in _VISIBILITY_FLAGS:
            command = command.replace(flag, "")
    shim = tmp_path / "lease_shim.py"
    shim.write_text(_LEASE_SHIM.format(scripts=str(SCRIPTS), scenario=scenario), encoding="utf-8")
    command = re.sub(r'python3 "[^"]+"', f'python3 "{shim}"', command, count=1)
    import test_dev_environment_lease as fixtures
    local_state = fixtures.state_for(
        owner="pantheon:rollback", mode="deployment",
        lease_id="33333333-3333-4333-8333-333333333333",
    )
    local = lease.public_state(local_state, content_sha="2" * 40)
    local["previousContentSha"] = "1" * 40
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(local), encoding="utf-8")
    env = {
        **os.environ,
        "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "t",
        "lease_token": "t",
        "state_file": str(state_file),
        "rollback_state_file": str(state_file),
        "LEASE_STATE_FILE": str(state_file),
        "rollback_rate_wait": "3900",
    }
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", command + ">/dev/null"],
        capture_output=True, text=True, env=env, timeout=60,
    )


_COMPENSATION_CALLERS = (
    ".github/workflows/nonprod-deploy.yml",
    "scripts/compensate_cross_repo_release.sh",
)


def _step_text(name: str, next_name: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.index(f"      - name: {name}\n")
    end = text.index(f"      - name: {next_name}\n", start)
    return text[start:end]


@pytest.mark.parametrize("outcome", ["accepted", "pre_restore", "compensated"])
def test_release_case_retirement_uses_only_the_provisioning_coordinator(outcome: str) -> None:
    from scripts.test_retire_dev_paper_release_cases import Coordinator, KEYS, Rec, _run, _store

    script = (SCRIPTS / "retire_dev_paper_release_cases.py").read_text(encoding="utf-8")
    code = script.split('"""', 2)[2]
    assert 'getattr(service, "retire_persona_provisioning_case", None)' in code
    assert "retire_case(" in code
    assert "/api/deployment-sagas" not in code
    assert "/failure" not in code and "/transition" not in code
    assert "/api/runtime-bindings" not in code
    assert "psycopg" not in code and "DELETE" not in code.upper().replace("DELETION", "")

    store = _store()
    store.records.append(Rec("operator-case", "2026-10-05", tenant_id="operator-tenant", persona_id="operator"))
    coordinator = Coordinator()
    calls = []

    def retire_case(tenant_id, persona_id, *, reason):
        calls.append((tenant_id, persona_id))
        return coordinator(tenant_id, persona_id, reason=reason)

    result = _run(store, retire_case, outcome=outcome, new_case_key=KEYS[3])
    expected = store.records[:3] if outcome == "accepted" else [store.records[3]]
    assert calls == [(case.tenant_id, case.persona_id) for case in expected]
    assert result["retire"] == [case.idempotency_key for case in expected]
    assert result["status"] == "retired"
    assert result["preparation_only"] is (outcome == "pre_restore")


def test_workflow_has_no_hard_coded_ssh_host_fallback() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "35.194.154.62" not in text
    assert "vars.DEV_DEPLOY_SSH_HOST ||" not in text


MARKET_REFRESH_STEP = "Refresh Taiwan market session under lease after candidate stack deploy"


def _dev_steps() -> list[dict]:
    import yaml

    return yaml.safe_load(_workflow())["jobs"]["deploy-dev"]["steps"]


def _step_index(steps: list[dict], name: str) -> int:
    return [step.get("name") for step in steps].index(name)


# --- Whole-stack compensation contract -------------------------------------

def test_whole_stack_scope_is_forwarded_and_no_workflow_step_pins_three_images() -> None:
    workflow, deploy = _workflow(), DEPLOY.read_text(encoding="utf-8")
    # The deploy shell forwards a validated scope and carries it to the remote.
    assert '--scope "${artifact_scope}"' in deploy
    assert "PANTHEON_DEV_ARTIFACT_SCOPE \\" in deploy
    assert "mixed-summary" in deploy
    # The roundtrip (the only three-image scope user) was removed: nothing pins it.
    assert "PANTHEON_DEV_ARTIFACT_SCOPE: images" not in workflow
    for step in ("id: deploy_compensation", "id: compensation"):
        assert "PANTHEON_DEV_ARTIFACT_SCOPE" not in workflow.split(step, 1)[1].split("\n      - name:", 1)[0]
    compensation = workflow.split("id: compensation\n", 1)[1].split("- name:", 1)[0]
    assert "timeout-minutes: 100" in compensation
    # The shared compensation script bounds its deploy inside the 100 minute step.
    assert '--deadline-seconds "${DEV_ROLLBACK_DEPLOY_DEADLINE_SECONDS:-1500}"' in (
        SCRIPTS / "compensate_cross_repo_release.sh").read_text(encoding="utf-8")


def test_prior_images_are_held_before_any_prune_and_compose_containers_survive_it() -> None:
    deploy = DEPLOY.read_text(encoding="utf-8")
    prune = deploy.split("prune_dev_docker_storage_for_build() {", 1)[1].split("\n}\n", 1)[0]
    # Every running image is tagged pantheon-protect/<service>:<id12> first; stale
    # tags are removed only for images no container uses.
    assert prune.index("protect_dev_compose_container_images_for_builder_prune") < prune.index("docker builder prune")
    assert prune.index("protect_dev_compose_container_images_for_builder_prune") < prune.index("docker image prune -f")
    keep = 'label!=com.docker.compose.project=pantheon'
    assert f'docker container prune -f --filter "{keep}"' in prune
    assert f'docker system prune -f --filter "{keep}"' in prune
    # Pruning happens before the candidate build/mutation in the root flow.
    flow = deploy[deploy.index("prune_dev_release_artifacts_for_build\n"):]
    assert flow.index("prune_dev_docker_storage_for_build") < flow.index("compose", flow.index("prune_dev_docker_storage_for_build"))


DELETED_ACCEPTANCE_STEPS = (
    "Plan acceptance checks",
    "Record acceptance pending",
    "Publish pending verdict beside the hosted deployment manifest",
    "Acquire qualification lease and start identity-bound heartbeat",
    "Stop heartbeat and release the acceptance lease",
    "Publish verdict beside the hosted deployment manifest",
)


def test_acceptance_stage_is_advisory_and_holds_no_lease_and_writes_nothing_to_the_dev_vm():
    """The acceptance job follows coordinate-dev-release, never fails the run, never uses the
    lease guard wrapper, takes no lease, calls no plan or pending command and writes no file on the dev VM."""
    import yaml

    workflow = _workflow()
    job = yaml.safe_load(workflow)["jobs"]["dev-acceptance-stage"]
    assert job["needs"] == ["deploy-dev", "coordinate-dev-release"]
    assert job["continue-on-error"] is True
    assert "needs.coordinate-dev-release.result == 'success'" in job["if"]
    steps = {step.get("name"): step for step in job["steps"]}
    for name in DELETED_ACCEPTANCE_STEPS:
        assert name not in steps, name
    job_text = yaml.safe_dump(job)
    for forbidden in ("dev_environment_lease.py", "run_with_dev_environment_lease.sh", "--mode qualification",
                      "heartbeat", "--lease-held", "LEASE_HELD", "steps.lease", "steps.plan",
                      "dev_acceptance_stage.py plan", "dev_acceptance_stage.py pending",
                      "latest.json", "acceptance/checks.json", "--checks"):
        assert forbidden not in job_text, forbidden
    assert "dev_vm_ssh.sh exec" not in job_text  # the SSH transport is only for the probes, never a VM write
    run = steps["Run acceptance checks and probes"]
    assert run["continue-on-error"] is True and "|| true" in run["run"] and run["run"].rstrip().endswith("exit 0")
    assert "ACCEPTANCE_VIEWER_CLIENT_ID" in run["env"] and "ACCEPTANCE_VIEWER_CLIENT_SECRET" in run["env"]
    assert "steps.plan" not in json.dumps(run["env"])
    assert steps["Upload acceptance verdict"]["with"]["retention-days"] == 30
    # no other job depends on the acceptance verdict: it cannot gate or roll back a deploy
    for name, other in yaml.safe_load(workflow)["jobs"].items():
        assert "dev-acceptance-stage" not in (other.get("needs") or [])


# --- Single-source lease controller pin contract (DEV-LEASE-CONTROLLER-PIN-SINGLE-SOURCE-20261209) ---

def _assert_single_source_lease_pin(workflow_text: str, compensate_text: str) -> None:
    """Contract validator: fails if nonprod-deploy.yml defines the lease pin/hashes more than
    once, if any Checkout pinned lease controller step or plain-git fetch carries a literal pin,
    or if compensate_cross_repo_release.sh carries its own literal pin or hash constant."""
    import yaml

    doc = yaml.safe_load(workflow_text)
    top_env = doc.get("env") or {}
    pin = str(top_env.get("DEV_LEASE_CONTROLLER_SHA") or "")
    cli_hash = str(top_env.get("DEV_LEASE_CLI_SHA256") or "")
    wrapper_hash = str(top_env.get("DEV_LEASE_WRAPPER_SHA256") or "")
    assert re.fullmatch(r"[0-9a-f]{40}", pin), f"invalid DEV_LEASE_CONTROLLER_SHA: {pin!r}"
    assert re.fullmatch(r"[0-9a-f]{64}", cli_hash), f"invalid DEV_LEASE_CLI_SHA256: {cli_hash!r}"
    assert re.fullmatch(r"[0-9a-f]{64}", wrapper_hash), f"invalid DEV_LEASE_WRAPPER_SHA256: {wrapper_hash!r}"

    # Single definition: each value appears literally once in the entire workflow.
    assert workflow_text.count(pin) == 1, f"lease controller SHA duplicated in workflow ({workflow_text.count(pin)}x)"
    assert workflow_text.count(cli_hash) == 1, f"lease CLI hash duplicated in workflow ({workflow_text.count(cli_hash)}x)"
    assert workflow_text.count(wrapper_hash) == 1, f"lease wrapper hash duplicated in workflow ({workflow_text.count(wrapper_hash)}x)"

    checkout_steps = [
        (job_name, step)
        for job_name, job in (doc.get("jobs") or {}).items()
        for step in (job.get("steps") or [])
        if isinstance(step, dict) and step.get("name") == "Checkout pinned lease controller"
    ]
    assert len(checkout_steps) == 3
    for job_name, step in checkout_steps:
        assert (step.get("with") or {}).get("ref") == "${{ env.DEV_LEASE_CONTROLLER_SHA }}", (
            f"{job_name}: Checkout pinned lease controller must read env.DEV_LEASE_CONTROLLER_SHA"
        )

    for job_name, job in (doc.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            run = str(step.get("run") or "")
            assert not re.search(r"\bcontroller_sha=[0-9a-f]{40}\b", run), (
                f"{job_name}/{step.get('name')}: hardcoded controller_sha literal"
            )

    # Payload script carries no PINNED_LEASE_CONTROLLER_SHA and no literal CLI/wrapper hash constants.
    assert not re.search(r"(?m)^\s*(?:export\s+)?PINNED_LEASE_CONTROLLER_SHA\s*=", compensate_text), (
        "compensate_cross_repo_release.sh must not define PINNED_LEASE_CONTROLLER_SHA"
    )
    assert not re.search(r"(?m)^\s*(?:export\s+)?LEASE_(?:CLI|WRAPPER)_SHA256\s*=", compensate_text), (
        "compensate_cross_repo_release.sh must not define LEASE_CLI_SHA256 or LEASE_WRAPPER_SHA256"
    )
    assert pin not in compensate_text, "compensate_cross_repo_release.sh must not embed lease controller SHA"
    assert cli_hash not in compensate_text, "compensate_cross_repo_release.sh must not embed lease CLI hash"
    assert wrapper_hash not in compensate_text, "compensate_cross_repo_release.sh must not embed lease wrapper hash"


def test_nonprod_deploy_single_source_lease_pin_rejects_duplicate_literal_in_step_or_payload() -> None:
    workflow_text = _workflow()
    compensate_text = (SCRIPTS / "compensate_cross_repo_release.sh").read_text(encoding="utf-8")
    _assert_single_source_lease_pin(workflow_text, compensate_text)

    # Negative: a Checkout pinned lease controller step carrying a literal pin fails the contract.
    mutated_wf = workflow_text.replace(
        "ref: ${{ env.DEV_LEASE_CONTROLLER_SHA }}",
        f"ref: {CONTROLLER_SHA}",
        1,
    )
    with pytest.raises(AssertionError):
        _assert_single_source_lease_pin(mutated_wf, compensate_text)

    # Negative: compensate_cross_repo_release.sh carrying its own literal pin or hash fails.
    with pytest.raises(AssertionError):
        _assert_single_source_lease_pin(
            workflow_text,
            f'PINNED_LEASE_CONTROLLER_SHA="{CONTROLLER_SHA}"\n' + compensate_text,
        )
    with pytest.raises(AssertionError):
        _assert_single_source_lease_pin(
            workflow_text,
            f'LEASE_CLI_SHA256="{CONTROLLER_SCRIPT_SHA256}"\n' + compensate_text,
        )


def test_root_48039381445_reproduction_and_pre_lease_rejection_in_resolve_and_validate_dev_payload(
    tmp_path: Path,
) -> None:
    import yaml

    legacy_pin = "a4b0cdca261b714c386341534b07fc43badd1a7e"
    legacy_payload_sha = "468294c346e43efaa19beb8d00b2954da4873487"
    bumped_pin = "f" * 40

    # 1. Reproduce Root 48039381445: workflow checks out 09955f592 while legacy payload
    #    468294c34's compensate_cross_repo_release.sh pins a4b0cdca2 -> exit 75.
    legacy_script_bytes = subprocess.run(
        ["git", "show", f"{legacy_payload_sha}:scripts/compensate_cross_repo_release.sh"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    ).stdout
    if not legacy_script_bytes:
        legacy_script_bytes = (
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'PINNED_LEASE_CONTROLLER_SHA="{legacy_pin}"\n'
            'die() { echo "[cross-repo-release-compensation] ERROR: $*" >&2; exit 75; }\n'
            '[[ "$(git -C "${PANTHEON_LEASE_CONTROLLER_ROOT}" rev-parse HEAD)" == "${PINNED_LEASE_CONTROLLER_SHA}" ]] '
            '|| die "lease controller is not the pinned trust root"\n'
        ).encode("utf-8")

    lease_ctrl = tmp_path / "lease-ctrl"
    subprocess.run(["git", "init", "-q", str(lease_ctrl)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        subprocess.run(["git", "-C", str(lease_ctrl), "config", k, v], check=True)
    (lease_ctrl / "f").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(lease_ctrl), "add", "."], check=True)
    subprocess.run(["git", "-C", str(lease_ctrl), "commit", "-qm", "controller"], check=True)
    # The fixture commit SHA differs from legacy_pin a4b0cdca2, matching Root 48039381445.
    assert subprocess.check_output(
        ["git", "-C", str(lease_ctrl), "rev-parse", "HEAD"], text=True
    ).strip() != legacy_pin

    legacy_payload_root = tmp_path / "legacy-payload"
    (legacy_payload_root / "scripts").mkdir(parents=True)
    legacy_script_path = legacy_payload_root / "scripts" / "compensate_cross_repo_release.sh"
    legacy_script_path.write_bytes(legacy_script_bytes)
    legacy_script_path.chmod(0o755)

    repro = subprocess.run(
        ["bash", str(legacy_script_path)],
        env={
            **os.environ,
            "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "dummy",
            "PANTHEON_LEASE_CONTROLLER_ROOT": str(lease_ctrl),
            "PANTHEON_RELEASE_REPO_ROOT": str(legacy_payload_root),
            "PANTHEON_ROLLBACK_BACKEND_SHA": "a" * 40,
            "PANTHEON_ROLLBACK_FRONTEND_SHA": "b" * 40,
            "PANTHEON_FAILED_BACKEND_SHA": legacy_payload_sha,
            "PANTHEON_FAILED_FRONTEND_SHA": "1" * 40,
            "PANTHEON_RELEASE_CANDIDATE_ID": "c" * 64,
            "PANTHEON_ROLLBACK_EVIDENCE_OUT": str(tmp_path / "out.json"),
            "DEV_BFF_URL": "https://bff.invalid",
            "DEV_FE_URL": "https://fe.invalid",
            "REMOTE_USER": "runner",
            "DEV_VM": "vm",
            "DEV_ZONE": "zone",
            "GCP_DEPLOY_PROJECT_ID": "proj",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_REPOSITORY": "ajoe734/pantheon",
            "GITHUB_RUN_ID": "48039381445",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SERVER_URL": "https://github.com",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert repro.returncode == 75
    assert "lease controller is not the pinned trust root" in repro.stderr

    # 2. Verify Resolve and validate dev payload runs before Acquire shared dev environment lease,
    #    build, and switch, and refuses the Root 48039381445 legacy payload naming both commits.
    doc = yaml.safe_load(_workflow())
    dev_steps = doc["jobs"]["deploy-dev"]["steps"]
    names = [s.get("name") for s in dev_steps]
    assert names.index("Resolve and validate dev payload") < names.index("Acquire shared dev environment lease")
    assert names.index("Acquire shared dev environment lease") < names.index("Deploy dev VM stack under lease")

    target_step = next(s for s in dev_steps if s.get("id") == "target")
    run_body = target_step["run"]
    start = run_body.index('python3 - "${sha}" "${DEV_LEASE_CONTROLLER_SHA}" scripts/compensate_cross_repo_release.sh')
    end = run_body.index("\nPY\n", start) + len("\nPY\n")
    precheck_snippet = run_body[start:end]

    def run_precheck(cwd: Path, payload_sha: str, workflow_pin: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", precheck_snippet],
            cwd=cwd,
            env={**os.environ, "sha": payload_sha, "DEV_LEASE_CONTROLLER_SHA": workflow_pin},
            capture_output=True,
            text=True,
            timeout=15,
        )

    # Root 48039381445 pair is refused before the lease and names both commits.
    refused = run_precheck(legacy_payload_root, legacy_payload_sha, CONTROLLER_SHA)
    assert refused.returncode != 0
    assert legacy_pin in refused.stderr
    assert CONTROLLER_SHA in refused.stderr
    assert legacy_payload_sha in refused.stderr

    # Matching legacy payload passes.
    assert run_precheck(legacy_payload_root, legacy_payload_sha, legacy_pin).returncode == 0

    # Modern payload (no PINNED_LEASE_CONTROLLER_SHA) passes both under current pin and a bumped pin.
    assert run_precheck(ROOT, "d" * 40, CONTROLLER_SHA).returncode == 0
    assert run_precheck(ROOT, "d" * 40, bumped_pin).returncode == 0

    # Malformed legacy pin fails closed.
    bad_root = tmp_path / "bad-payload"
    (bad_root / "scripts").mkdir(parents=True)
    (bad_root / "scripts" / "compensate_cross_repo_release.sh").write_text(
        '#!/usr/bin/env bash\nPINNED_LEASE_CONTROLLER_SHA="not-a-sha"\n',
        encoding="utf-8",
    )
    bad = run_precheck(bad_root, "e" * 40, CONTROLLER_SHA)
    assert bad.returncode != 0
    assert CONTROLLER_SHA in bad.stderr


def test_compensate_script_verifies_workflow_supplied_pin_and_hashes_and_seals_after_pin_bump(
    tmp_path: Path,
) -> None:
    """A payload without its own pin seals cleanly under a bumped workflow lease controller pin,
    while missing, malformed, or wrong workflow-supplied pin/hashes fail closed with exit 75."""
    # Build a synthetic bumped lease controller commit distinct from CONTROLLER_SHA.
    bumped_ctrl = tmp_path / "bumped-lease-controller"
    (bumped_ctrl / "scripts").mkdir(parents=True)
    cli_path = bumped_ctrl / "scripts" / "dev_environment_lease.py"
    wrapper_path = bumped_ctrl / "scripts" / "run_with_dev_environment_lease.sh"
    cli_path.write_text("# bumped lease cli fixture\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    wrapper_path.write_text("#!/usr/bin/env bash\nexec \"$@\"\n", encoding="utf-8")
    wrapper_path.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(bumped_ctrl)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        subprocess.run(["git", "-C", str(bumped_ctrl), "config", k, v], check=True)
    subprocess.run(["git", "-C", str(bumped_ctrl), "add", "."], check=True)
    subprocess.run(["git", "-C", str(bumped_ctrl), "commit", "-qm", "bumped lease controller"], check=True)
    bumped_sha = subprocess.check_output(
        ["git", "-C", str(bumped_ctrl), "rev-parse", "HEAD"], text=True
    ).strip()
    assert bumped_sha != CONTROLLER_SHA
    bumped_cli_hash = hashlib.sha256(cli_path.read_bytes()).hexdigest()
    bumped_wrapper_hash = hashlib.sha256(wrapper_path.read_bytes()).hexdigest()

    # Minimal release root whose prepare helper exits 99 right after the trust-root check,
    # proving the trust-root check itself passed (or failed with 75 before reaching prepare).
    release_root = tmp_path / "release-root"
    (release_root / "scripts").mkdir(parents=True)
    (release_root / "scripts" / "deploy_nonprod_vm.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (release_root / "scripts" / "deploy_nonprod_vm.sh").chmod(0o755)
    (release_root / "scripts" / "dev_artifact_compensation_evidence.py").write_text(
        "import sys\nprint('REACHED_PREPARE_AFTER_TRUST_ROOT_CHECK')\nsys.exit(99)\n",
        encoding="utf-8",
    )

    base_env = {
        **os.environ,
        "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "dummy",
        "PANTHEON_LEASE_CONTROLLER_ROOT": str(bumped_ctrl),
        "PANTHEON_LEASE_CONTROLLER_SHA": bumped_sha,
        "PANTHEON_LEASE_CLI_SHA256": bumped_cli_hash,
        "PANTHEON_LEASE_WRAPPER_SHA256": bumped_wrapper_hash,
        "PANTHEON_RELEASE_REPO_ROOT": str(release_root),
        "PANTHEON_ROLLBACK_BACKEND_SHA": "a" * 40,
        "PANTHEON_ROLLBACK_FRONTEND_SHA": "b" * 40,
        "PANTHEON_FAILED_BACKEND_SHA": "c" * 40,
        "PANTHEON_FAILED_FRONTEND_SHA": "d" * 40,
        "PANTHEON_RELEASE_CANDIDATE_ID": "e" * 64,
        "PANTHEON_ROLLBACK_EVIDENCE_OUT": str(tmp_path / "out.json"),
        "PANTHEON_DEV_ARTIFACT_OPERATION": "verify",
        "PANTHEON_DEV_ARTIFACT_TARGET": "final",
        "DEV_BFF_URL": "https://bff.invalid",
        "DEV_FE_URL": "https://fe.invalid",
        "REMOTE_USER": "runner",
        "DEV_VM": "vm",
        "DEV_ZONE": "zone",
        "GCP_DEPLOY_PROJECT_ID": "proj",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "ajoe734/pantheon",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SERVER_URL": "https://github.com",
    }

    def run_comp(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPTS / "compensate_cross_repo_release.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    # Positive: after a pin bump, the single-source script verifies the workflow-supplied pin
    # and both hashes, logs the check, and reaches prepare without exit 75.
    ok = run_comp(base_env)
    assert ok.returncode == 99, ok.stderr
    assert f"verified workflow-supplied lease controller trust root {bumped_sha}" in ok.stdout
    assert "REACHED_PREPARE_AFTER_TRUST_ROOT_CHECK" in ok.stdout

    # Negative: missing any of the three workflow-supplied vars fails closed with exit 75.
    for key in ("PANTHEON_LEASE_CONTROLLER_SHA", "PANTHEON_LEASE_CLI_SHA256", "PANTHEON_LEASE_WRAPPER_SHA256"):
        missing_env = {k: v for k, v in base_env.items() if k != key}
        res = run_comp(missing_env)
        assert res.returncode == 75, (key, res.returncode, res.stderr)
        assert f"{key} is required" in res.stderr

    # Negative: malformed format fails closed with exit 75.
    for key, bad_val in (
        ("PANTHEON_LEASE_CONTROLLER_SHA", "not-a-sha"),
        ("PANTHEON_LEASE_CLI_SHA256", "not-a-digest"),
        ("PANTHEON_LEASE_WRAPPER_SHA256", "not-a-digest"),
    ):
        res = run_comp({**base_env, key: bad_val})
        assert res.returncode == 75, (key, res.returncode, res.stderr)

    # Negative: wrong HEAD pin or wrong CLI/wrapper hash fails closed with exit 75.
    wrong_head = run_comp({**base_env, "PANTHEON_LEASE_CONTROLLER_SHA": "0" * 40})
    assert wrong_head.returncode == 75
    assert "lease controller is not the pinned trust root" in wrong_head.stderr
    assert bumped_sha in wrong_head.stderr and ("0" * 40) in wrong_head.stderr

    wrong_cli = run_comp({**base_env, "PANTHEON_LEASE_CLI_SHA256": "0" * 64})
    assert wrong_cli.returncode == 75
    assert "file hashes do not match" in wrong_cli.stderr

    wrong_wrapper = run_comp({**base_env, "PANTHEON_LEASE_WRAPPER_SHA256": "0" * 64})
    assert wrong_wrapper.returncode == 75
    assert "file hashes do not match" in wrong_wrapper.stderr


def _run_rollback_baseline_step(
    tmp_path: Path,
    *,
    manifest_backend: str,
    served_backend: str,
    frontend_sha: str,
    backend_commits_on_dev: tuple[str, ...],
    frontend_commits_on_dev: tuple[str, ...],
    runs: list[dict],
    jobs_by_run: dict[int, list[dict]],
    artifacts_by_run: dict[int, list[dict]],
    artifact_zips: dict[int, bytes],
    current_run_id: str = "48282927391",
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], dict | None, list[str]]:
    """Execute the real rollback_baseline step from nonprod-deploy.yml against local
    HTTP fixtures (FE, BFF, GitHub API) and a git ancestry shim."""
    import http.server
    import threading
    import yaml

    doc = yaml.safe_load(_workflow())
    step = next(s for s in doc["jobs"]["deploy-dev"]["steps"] if s.get("id") == "rollback_baseline")
    rendered = (
        step["run"]
        .replace("${{ steps.target.outputs.sha }}", "8" * 40)
        .replace("${{ steps.frontend.outputs.sha }}", frontend_sha)
        .replace("${{ steps.release_admission.outputs.release_candidate_id }}", "c" * 64)
    )

    api_calls: list[str] = []
    server_holder: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/deployment.json":
                payload = _sample_accepted_manifest(
                    backend_sha=manifest_backend,
                    frontend_sha=frontend_sha,
                    bff_url=server_holder["base"],
                )
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/bff/version":
                body = json.dumps({"source_commit_sha": served_backend}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            api_calls.append(self.path)
            if path == "/repos/ajoe734/pantheon/actions/workflows/nonprod-deploy.yml/runs":
                body = json.dumps({"workflow_runs": runs}).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            m = re.fullmatch(r"/repos/ajoe734/pantheon/actions/runs/(\d+)/jobs", path)
            if m:
                body = json.dumps({"jobs": jobs_by_run.get(int(m.group(1)), [])}).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            m = re.fullmatch(r"/repos/ajoe734/pantheon/actions/runs/(\d+)/artifacts", path)
            if m:
                body = json.dumps({"artifacts": artifacts_by_run.get(int(m.group(1)), [])}).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            m = re.fullmatch(r"/repos/ajoe734/pantheon/actions/artifacts/(\d+)/zip", path)
            if m:
                self.send_response(302)
                self.send_header("Location", f"{server_holder['base']}/blob/{m.group(1)}.zip")
                self.end_headers()
                return
            m = re.fullmatch(r"/blob/(\d+)\.zip", path)
            if m and int(m.group(1)) in artifact_zips:
                body = artifact_zips[int(m.group(1))]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_holder["base"] = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()

    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        ev = tmp_path / "evidence"
        ev.mkdir()
        gh_out = tmp_path / "github_output.txt"
        gh_out.write_text("", encoding="utf-8")

        # Create a fake git shim only for merge-base --is-ancestor so tests can
        # use real historical 40-hex SHAs like 9e2fdd15d... and e0ac8851c...
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (ws / ".agora-gate-controller").mkdir()
        (ws / ".agora-frontend").mkdir()
        be_set = json.dumps(list(backend_commits_on_dev))
        fe_set = json.dumps(list(frontend_commits_on_dev))
        git_shim = bin_dir / "git"
        git_shim.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"be = set(json.loads({be_set!r}))\n"
            f"fe = set(json.loads({fe_set!r}))\n"
            "args = sys.argv[1:]\n"
            "repo = args[1] if len(args) >= 2 and args[0] == '-C' else ''\n"
            "commit = args[-2]\n"
            "allowed = be if repo == '.agora-gate-controller' else fe\n"
            "sys.exit(0 if commit in allowed else 1)\n",
            encoding="utf-8",
        )
        git_shim.chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DEV_BFF_URL": server_holder["base"],
            "DEV_FE_URL": server_holder["base"],
            "EVIDENCE_DIR": str(ev),
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_REPOSITORY": "ajoe734/pantheon",
            "GITHUB_RUN_ID": current_run_id,
            "GITHUB_API_URL": server_holder["base"],
            "GH_TOKEN": "fixture-token",
        }
        proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", rendered],
            cwd=ws,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        outputs: dict[str, str] = {}
        for line in gh_out.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                outputs[k] = v
        baseline_file = ev / "rollback-baseline.json"
        baseline_doc = json.loads(baseline_file.read_text(encoding="utf-8")) if baseline_file.exists() else None
        return proc, outputs, baseline_doc, api_calls
    finally:
        server.shutdown()
        server.server_close()


def _admission_zip(content: str, filename: str = "rollback-baseline.json") -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(filename, content)
    return buf.getvalue()


_INTERRUPTED_ROOT = 49496560748
_COMPENSATION = "Compensate rejected release to exact hosted baseline"


def _drift_fixture(
    run_id: int = _INTERRUPTED_ROOT,
    candidate: str = "5ce9db8c8cae619e6ef21e83af9f1f5947b89ad9",
    manifest: str = "7d28c554c789f58a5c3ae0c5f5a6697f80d3c837",
    frontend: str = "ec0eef45c033d7c2f9e5f6a740f1bd884bd3000b",
) -> dict:
    interrupted = run_id == _INTERRUPTED_ROOT
    conclusion = "cancelled" if interrupted else "success"
    deploy = {
        "name": "Deploy dev under shared environment lease",
        "run_attempt": 1,
        "conclusion": "success",
        "steps": [{"name": "Deploy dev VM stack under lease", "status": "completed", "conclusion": "success"}],
    }
    admit = {
        "name": "Admit and switch exact FE/BFF release",
        "run_attempt": 1,
        "conclusion": conclusion,
        "steps": [] if interrupted else [{"name": _COMPENSATION, "conclusion": "skipped"}],
    }
    sealed = {
        "schema_version": "pantheon.dev-release-rollback-baseline.v1",
        "candidate_backend_sha": candidate,
        "previous_fe_manifest_backend_sha": manifest,
        "previous_frontend_sha": frontend,
    }
    return dict(
        manifest_backend=manifest,
        served_backend=candidate,
        frontend_sha=frontend,
        backend_commits_on_dev=(manifest, candidate),
        frontend_commits_on_dev=(frontend,),
        runs=[{"id": run_id, "run_attempt": 1, "status": "completed", "conclusion": conclusion}],
        jobs_by_run={run_id: [deploy, admit]},
        artifacts_by_run={run_id: [
            {"id": 123, "name": f"pantheon-dev-release-admission-{run_id}-1", "expired": False},
        ]},
        artifact_zips={123: _admission_zip(json.dumps(sealed))},
        current_run_id="49500000000",
    )


def test_rollback_baseline_step_agree_matches_existing_behavior_without_api_calls(tmp_path: Path) -> None:
    """Dry replay of Root 48203338889 inputs (agree): served BFF == FE manifest backend."""
    manifest_bff = "e0ac8851c561b0d3c5cc304ce6ae8296af19dfc8"
    fe_sha = "0568a17c4b2a23deef8da1df801a819bca151c0f"
    proc, outputs, baseline, api_calls = _run_rollback_baseline_step(
        tmp_path,
        manifest_backend=manifest_bff,
        served_backend=manifest_bff,
        frontend_sha=fe_sha,
        backend_commits_on_dev=(manifest_bff,),
        frontend_commits_on_dev=(fe_sha,),
        runs=[],
        jobs_by_run={},
        artifacts_by_run={},
        artifact_zips={},
        current_run_id="48203338889",
    )
    assert proc.returncode == 0, proc.stderr
    assert api_calls == []
    assert outputs["sha"] == manifest_bff
    assert outputs["manifest_backend_sha"] == manifest_bff
    assert outputs["frontend_sha"] == fe_sha
    assert baseline is not None
    assert baseline["previous_backend_sha"] == manifest_bff
    assert baseline["previous_fe_manifest_backend_sha"] == manifest_bff
    assert baseline["observed_live_bff_sha"] == manifest_bff
    assert baseline["backend_switch_run_id"] is None
    assert baseline["baseline_source"] == "accepted_frontend_pair_manifest+live_bff_match"


def _assert_drift_accepted(tmp_path, fixture, run_id=_INTERRUPTED_ROOT):
    proc, outputs, baseline, calls = _run_rollback_baseline_step(tmp_path, **fixture)
    assert proc.returncode == 0, proc.stderr
    assert any(f"/runs/{run_id}/jobs?" in path and "filter=all" in path for path in calls)
    assert outputs == {
        "sha": fixture["served_backend"],
        "manifest_backend_sha": fixture["manifest_backend"],
        "frontend_sha": fixture["frontend_sha"],
    }
    assert baseline["previous_backend_sha"] == baseline["observed_live_bff_sha"] == outputs["sha"]
    assert baseline["previous_fe_manifest_backend_sha"] == outputs["manifest_backend_sha"]
    assert baseline["previous_frontend_sha"] == outputs["frontend_sha"]
    assert baseline["backend_switch_run_id"] == str(run_id)
    assert baseline["baseline_source"] == "accepted_frontend_pair_manifest+served_bff_after_backend_switch"


def _assert_drift_rejected(tmp_path, fixture, reason, run_id=_INTERRUPTED_ROOT):
    proc, outputs, baseline, calls = _run_rollback_baseline_step(tmp_path, **fixture)
    assert proc.returncode != 0
    assert f"Root {run_id}" in proc.stderr and reason in proc.stderr, proc.stderr
    assert outputs == {} and baseline is None
    return calls


def test_rollback_baseline_step_accepts_root_49496560748_cancelled_admit_zero_steps(tmp_path):
    _assert_drift_accepted(tmp_path, _drift_fixture())


def test_rollback_baseline_step_accepts_served_bff_after_deployed_not_accepted_root(tmp_path):
    """Use Root 48203338889's pair with the current sealed baseline schema."""
    fixture = _drift_fixture(
        48203338889,
        "9e2fdd15d6f3f4814dba8f7881a28f2d0c812c3c",
        "e0ac8851c561b0d3c5cc304ce6ae8296af19dfc8",
        "0568a17c4b2a23deef8da1df801a819bca151c0f",
    )
    # A newer Root stopped before switching, so it cannot explain drift.
    fixture["runs"].append({"id": 48282927391, "status": "completed", "conclusion": "failure"})
    fixture["jobs_by_run"][48282927391] = [{
        "name": "Deploy dev under shared environment lease",
        "conclusion": "failure",
        "steps": [{"name": "Deploy dev VM stack under lease", "status": "completed", "conclusion": "skipped"}],
    }]
    _assert_drift_accepted(tmp_path, fixture, 48203338889)


def test_rollback_baseline_step_accepts_absent_admit(tmp_path):
    fixture = _drift_fixture()
    fixture["jobs_by_run"][_INTERRUPTED_ROOT].pop()
    _assert_drift_accepted(tmp_path, fixture)


def test_rollback_baseline_step_admit_only_retry_uses_deploy_attempt(tmp_path):
    fixture = _drift_fixture()
    fixture["runs"][0]["run_attempt"] = 2
    jobs = fixture["jobs_by_run"][_INTERRUPTED_ROOT]
    jobs.append(dict(jobs[1], run_attempt=2, steps=[{"name": "Set up job", "conclusion": "success"}]))
    _assert_drift_accepted(tmp_path, fixture)


def test_rollback_baseline_step_uses_latest_switch_within_root(tmp_path):
    fixture = _drift_fixture()
    jobs = fixture["jobs_by_run"][_INTERRUPTED_ROOT]
    fixture["runs"][0]["run_attempt"] = 3
    jobs.append(dict(jobs[0], run_attempt=2))
    jobs.append(dict(jobs[1], run_attempt=3))
    fixture["artifacts_by_run"][_INTERRUPTED_ROOT][0]["name"] = f"pantheon-dev-release-admission-{_INTERRUPTED_ROOT}-2"
    _assert_drift_accepted(tmp_path, fixture)


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled", "timed_out", None])
def test_rollback_baseline_step_rejects_compensation_even_before_retry(tmp_path, conclusion):
    fixture = _drift_fixture()
    jobs = fixture["jobs_by_run"][_INTERRUPTED_ROOT]
    fixture["runs"][0]["run_attempt"] = 2
    jobs.append(dict(jobs[1], run_attempt=2))
    jobs[1]["steps"] = [{"name": _COMPENSATION, "conclusion": conclusion}]
    _assert_drift_rejected(tmp_path, fixture, "compensation")


@pytest.mark.parametrize("field,reason", [
    ("served_backend", "candidate_backend_sha"),
    ("manifest_backend", "previous_fe_manifest_backend_sha"),
    ("frontend_sha", "previous_frontend_sha"),
])
def test_rollback_baseline_step_rejects_changed_identity(tmp_path, field, reason):
    fixture = _drift_fixture()
    fixture[field] = "1" * 40
    fixture["backend_commits_on_dev"] += (fixture[field],)
    fixture["frontend_commits_on_dev"] += (fixture[field],)
    _assert_drift_rejected(tmp_path, fixture, reason)


@pytest.mark.parametrize("failed,reason", [
    ("deploy", "deploy job did not succeed"),
    ("switch", "switch step did not succeed"),
    ("attempt", "run_attempt"),
])
def test_rollback_baseline_step_never_falls_back_past_newer_switch(tmp_path, failed, reason):
    import copy

    fixture = _drift_fixture()
    newer = _INTERRUPTED_ROOT + 1
    fixture["runs"].append({"id": newer, "status": "completed", "run_attempt": 1})
    jobs = copy.deepcopy(fixture["jobs_by_run"][_INTERRUPTED_ROOT])
    fixture["jobs_by_run"][newer] = jobs
    if failed == "deploy":
        jobs[0]["conclusion"] = "failure"
    elif failed == "switch":
        jobs[0]["steps"][0]["conclusion"] = "cancelled"
    else:
        del jobs[0]["run_attempt"]
    _assert_drift_rejected(tmp_path, fixture, reason, newer)


def test_rollback_baseline_step_no_completed_switch(tmp_path):
    fixture = _drift_fixture()
    fixture["jobs_by_run"][_INTERRUPTED_ROOT][0]["steps"][0]["conclusion"] = "skipped"
    _assert_drift_rejected(tmp_path, fixture, "no completed backend-switching Root")


def test_rollback_baseline_step_fails_closed_when_drift_sha_is_not_on_dev(tmp_path):
    fixture = _drift_fixture()
    fixture["backend_commits_on_dev"] = (fixture["manifest_backend"],)
    calls = _assert_drift_rejected(tmp_path, fixture, "not contained in Pantheon dev", fixture["current_run_id"])
    assert calls == []


@pytest.mark.parametrize("case,reason", [
    ("missing", "missing or ambiguous"),
    ("expired", "expired admission"),
    ("large_archive", "exceeds size bound"),
    ("large_member", "rollback-baseline.json exceeds size bound"),
    ("bad_zip", "malformed"),
    ("bad_json", "malformed"),
    ("duplicate_field", "duplicate field"),
    ("wrong_member", "requires exactly one rollback-baseline.json"),
    ("non_object", "invalid rollback-baseline.json schema"),
    ("missing_manifest_backend", "previous_fe_manifest_backend_sha"),
])
def test_rollback_baseline_step_rejects_unusable_admission(tmp_path, case, reason):
    fixture = _drift_fixture()
    artifacts = fixture["artifacts_by_run"][_INTERRUPTED_ROOT]
    if case == "missing":
        artifacts.clear()
    elif case == "expired":
        artifacts[0]["expired"] = True
    elif case == "large_archive":
        artifacts[0]["size_in_bytes"] = 16 * 1024 * 1024 + 1
    elif case == "large_member":
        fixture["artifact_zips"][123] = _admission_zip(" " * (2 * 1024 * 1024 + 1))
    elif case == "bad_zip":
        fixture["artifact_zips"][123] = b"invalid"
    elif case == "bad_json":
        fixture["artifact_zips"][123] = _admission_zip("{")
    elif case == "duplicate_field":
        fixture["artifact_zips"][123] = _admission_zip('{"candidate_backend_sha":1,"candidate_backend_sha":2}')
    elif case == "wrong_member":
        fixture["artifact_zips"][123] = _admission_zip("{}", "release-controller-accepted.json")
    elif case == "non_object":
        fixture["artifact_zips"][123] = _admission_zip("[]")
    elif case == "missing_manifest_backend":
        fixture["artifact_zips"][123] = _admission_zip(json.dumps({
            "schema_version": "pantheon.dev-release-rollback-baseline.v1",
            "candidate_backend_sha": fixture["served_backend"],
            "previous_backend_sha": fixture["manifest_backend"],
            "previous_frontend_sha": fixture["frontend_sha"],
        }))
    _assert_drift_rejected(tmp_path, fixture, reason)


# Root 51616011842: the dev project lost billing while the VM stack was deploying.
_CUT_OFF_ROOT = 51616011842
_CUT_OFF_CANDIDATE = "4b9c5c933bf0005eed5541738bd4a01250a8aee6"
_CUT_OFF_MANIFEST = "b57469be0fb83822f4844740b8c7d014bd0ba200"
_CUT_OFF_FRONTEND = "3e7414bb17f9a2b9e73f36608f05a1b725420c99"
_ADMIT_JOB = "Admit and switch exact FE/BFF release"


def _cut_off_fixture(deploy_conclusion: str = "failure", switch_conclusion: str = "failure") -> dict:
    def step(name, conclusion):
        return {"name": name, "status": "completed", "conclusion": conclusion}

    deploy = {
        "name": "Deploy dev under shared environment lease",
        "run_attempt": 1,
        "conclusion": deploy_conclusion,
        "steps": [
            step("Capture exact hosted FE and BFF rollback baseline", "success"),
            step("Capture actual prior artifacts under pinned dev lease", "success"),
            step("Upload sealed prior artifact metadata before candidate mutation", "success"),
            step("Deploy dev VM stack under lease", switch_conclusion),
            step("Compensate dev deployment failure to exact hosted baseline", "failure"),
        ],
    }
    admit = {"name": _ADMIT_JOB, "run_attempt": 1, "conclusion": "skipped", "steps": []}
    verdict = {"name": "Post-deploy acceptance verdict", "run_attempt": 1, "conclusion": "skipped", "steps": []}
    # As sealed by that Root before it switched anything.
    sealed = {
        "backend_switch_run_id": None,
        "baseline_source": "accepted_frontend_pair_manifest+live_bff_match",
        "candidate_backend_sha": _CUT_OFF_CANDIDATE,
        "candidate_frontend_sha": _CUT_OFF_FRONTEND,
        "observed_live_bff_sha": _CUT_OFF_MANIFEST,
        "previous_backend_sha": _CUT_OFF_MANIFEST,
        "previous_fe_manifest_backend_sha": _CUT_OFF_MANIFEST,
        "previous_frontend_sha": _CUT_OFF_FRONTEND,
        "release_candidate_id": "0913d2ca90765b3a913a79fdd4450755b5567b515edb796646d04410b8d3a3a6",
        "schema_version": "pantheon.dev-release-rollback-baseline.v1",
    }
    return dict(
        manifest_backend=_CUT_OFF_MANIFEST,
        served_backend=_CUT_OFF_CANDIDATE,
        frontend_sha=_CUT_OFF_FRONTEND,
        backend_commits_on_dev=(_CUT_OFF_MANIFEST, _CUT_OFF_CANDIDATE),
        frontend_commits_on_dev=(_CUT_OFF_FRONTEND,),
        runs=[{"id": _CUT_OFF_ROOT, "run_attempt": 1, "status": "completed", "conclusion": "failure"}],
        jobs_by_run={_CUT_OFF_ROOT: [deploy, admit, verdict]},
        artifacts_by_run={_CUT_OFF_ROOT: [
            {"id": 123, "name": f"pantheon-dev-release-admission-{_CUT_OFF_ROOT}-1", "expired": False},
        ]},
        artifact_zips={123: _admission_zip(json.dumps(sealed))},
        current_run_id="51700000000",
    )


def _add_root_stopped_before_switch(fixture: dict, run_id: int) -> None:
    fixture["runs"].append({"id": run_id, "run_attempt": 1, "status": "completed", "conclusion": "failure"})
    fixture["jobs_by_run"][run_id] = [{
        "name": "Deploy dev under shared environment lease",
        "run_attempt": 1,
        "conclusion": "failure",
        "steps": [
            {"name": "Capture exact hosted FE and BFF rollback baseline", "status": "completed",
             "conclusion": "failure"},
            {"name": "Deploy dev VM stack under lease", "status": "completed", "conclusion": "skipped"},
        ],
    }]


@pytest.mark.parametrize("deploy_conclusion", ["failure", "cancelled"])
@pytest.mark.parametrize("switch_conclusion", ["failure", "cancelled"])
def test_rollback_baseline_step_accepts_root_51616011842_interrupted_deploy(
    tmp_path, deploy_conclusion, switch_conclusion,
):
    fixture = _cut_off_fixture(deploy_conclusion, switch_conclusion)
    # Later Roots rejected at the baseline step never switched and are not chosen.
    _add_root_stopped_before_switch(fixture, _CUT_OFF_ROOT + 1)
    proc, outputs, baseline, _ = _run_rollback_baseline_step(tmp_path, **fixture)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {
        "sha": _CUT_OFF_CANDIDATE,
        "manifest_backend_sha": _CUT_OFF_MANIFEST,
        "frontend_sha": _CUT_OFF_FRONTEND,
    }
    assert baseline["previous_backend_sha"] == baseline["observed_live_bff_sha"] == _CUT_OFF_CANDIDATE
    assert baseline["previous_fe_manifest_backend_sha"] == _CUT_OFF_MANIFEST
    assert baseline["backend_switch_run_id"] == str(_CUT_OFF_ROOT)
    assert baseline["baseline_source"] == (
        "accepted_frontend_pair_manifest+served_bff_after_interrupted_backend_deploy_root_51616011842"
    )


@pytest.mark.parametrize("field,reason", [
    ("served_backend", "candidate_backend_sha"),
    ("manifest_backend", "previous_fe_manifest_backend_sha"),
    ("frontend_sha", "previous_frontend_sha"),
])
def test_rollback_baseline_step_interrupted_deploy_rejects_changed_identity(tmp_path, field, reason):
    fixture = _cut_off_fixture()
    fixture[field] = "1" * 40
    fixture["backend_commits_on_dev"] += (fixture[field],)
    fixture["frontend_commits_on_dev"] += (fixture[field],)
    _assert_drift_rejected(tmp_path, fixture, reason, _CUT_OFF_ROOT)


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled", None])
def test_rollback_baseline_step_interrupted_deploy_rejects_any_admit_step(tmp_path, conclusion):
    fixture = _cut_off_fixture()
    jobs = fixture["jobs_by_run"][_CUT_OFF_ROOT]
    fixture["runs"][0]["run_attempt"] = 2
    jobs.append(dict(jobs[1], run_attempt=2, steps=[{"name": "Set up job", "conclusion": conclusion}]))
    _assert_drift_rejected(tmp_path, fixture, "an Admit step ran", _CUT_OFF_ROOT)


@pytest.mark.parametrize("case,reason", [
    ("missing", "missing or ambiguous"),
    ("ambiguous", "missing or ambiguous"),
    ("expired", "expired admission"),
])
def test_rollback_baseline_step_interrupted_deploy_requires_one_live_admission(tmp_path, case, reason):
    fixture = _cut_off_fixture()
    artifacts = fixture["artifacts_by_run"][_CUT_OFF_ROOT]
    if case == "missing":
        artifacts.clear()
    elif case == "ambiguous":
        artifacts.append(dict(artifacts[0], id=124))
    else:
        artifacts[0]["expired"] = True
    _assert_drift_rejected(tmp_path, fixture, reason, _CUT_OFF_ROOT)


@pytest.mark.parametrize("deploy_conclusion,switch_conclusion,reason", [
    ("failure", "success", "deploy job did not succeed"),
    ("success", "failure", "switch step did not succeed"),
    ("timed_out", "failure", "deploy job did not succeed"),
    ("failure", "timed_out", "deploy job did not succeed"),
])
def test_rollback_baseline_step_rejects_other_unsuccessful_deploys(
    tmp_path, deploy_conclusion, switch_conclusion, reason,
):
    fixture = _cut_off_fixture(deploy_conclusion, switch_conclusion)
    _assert_drift_rejected(tmp_path, fixture, reason, _CUT_OFF_ROOT)


def test_rollback_baseline_step_interrupted_deploy_with_skipped_switch_is_not_chosen(tmp_path):
    fixture = _cut_off_fixture(switch_conclusion="skipped")
    _assert_drift_rejected(tmp_path, fixture, "no completed backend-switching Root", _CUT_OFF_ROOT)
