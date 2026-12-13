"""Cross-job artifact seams, not evidence of a hosted deployment or rollback."""
from pathlib import Path
import os
import re
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/nonprod-deploy.yml").read_text())
DEPLOY = WORKFLOW["jobs"]["deploy-dev"]
COORDINATE = WORKFLOW["jobs"]["coordinate-dev-release"]


def step(job, identity):
    return next(item for item in job["steps"] if item.get("id") == identity)


def test_quota_preflight_precedes_candidate_mutation_and_logs_with_configurable_budget():
    acquisition = step(DEPLOY, "lease")
    assert acquisition["env"]["PANTHEON_DEV_LEASE_MIN_REMAINING_QUOTA"] == "${{ vars.DEV_LEASE_MIN_REMAINING_QUOTA || '1500' }}"
    body = acquisition["run"]
    assert body.index("sha256sum --check --strict") < body.index("wait-for-quota") < body.index('dev_environment_lease.py" acquire')
    assert "|| true" not in body
    assert DEPLOY["timeout-minutes"] == 360


def test_compensation_waits_before_heartbeat_and_cannot_be_displayed_as_success_on_failure():
    for job, identity in ((DEPLOY, "deploy_compensation"), (COORDINATE, "compensation")):
        compensation = step(job, identity)
        assert compensation.get("continue-on-error", False) is False
        assert compensation["timeout-minutes"] * 60 >= 3900 + 1500 + 180
    for body in (step(DEPLOY, "deploy_compensation")["run"],
                 (ROOT / "scripts/compensate_cross_repo_release.sh").read_text()):
        start = body.index("rollback_lease_deadline=$((SECONDS + 3900))")
        startup = body[start:]
        assert startup.index("acquire") < startup.index("--rate-limit-wait-seconds") < startup.index("heartbeat-loop")
        assert '--rate-limit-wait-seconds "${rollback_rate_wait}"' in startup
        assert '--wait-seconds 3900' in startup
        assert 'rollback_rate_wait=$((rollback_lease_deadline - SECONDS))' in startup
        assert "rate_limited_rollback_pending" in body
        assert '"${status}" -eq 79' in body


def test_baseline_is_guarded_and_uploaded_before_candidate_mutation():
    order = [item.get("id") for item in DEPLOY["steps"]]
    required = ["release_admission", "rollback_baseline", "lease", "artifact_baseline",
                "artifact_baseline_upload", "deploy", "artifact_candidate_seal",
                "artifact_candidate_upload", "public_smoke"]
    assert sorted(required, key=order.index) == required
    capture = step(DEPLOY, "artifact_baseline")
    assert "run_with_dev_environment_lease.sh" in capture["run"]
    assert '"${DEV_LEASE_CLI_SHA256}"' in capture["run"]
    assert '"${DEV_LEASE_WRAPPER_SHA256}"' in capture["run"]
    assert WORKFLOW["env"]["DEV_LEASE_CLI_SHA256"] == "dacba81b70b9197da85f678c7df73b1307c4c11c6d7b8526a4c0542bc4a8dd43"
    assert WORKFLOW["env"]["DEV_LEASE_WRAPPER_SHA256"] == "cd7a574a3690ccc9c3bd58798ca0d7408c79fd30ab42bdfdb1428e7f95c80eb9"
    assert "capture_dev_artifact_baseline.py" in capture["run"]
    assert "acquire" not in capture["run"]  # no replacement lease authority
    assert "CLIENT_SECRET" not in step(DEPLOY, "artifact_baseline_upload")["with"]["path"]
    assert "*.tar" not in step(DEPLOY, "artifact_baseline_upload")["with"]["path"]


@pytest.mark.parametrize("field,source", [
    ("CANDIDATE_ID", "steps.release_admission.outputs.release_candidate_id"),
    ("RUN_ID", "github.run_id"), ("ATTEMPT", "github.run_attempt"),
    ("CONTROLLER_SHA", "steps.target.outputs.sha"),
    ("CANDIDATE_BACKEND_SHA", "steps.target.outputs.sha"),
    ("CANDIDATE_FRONTEND_SHA", "steps.frontend.outputs.sha"),
    ("PREVIOUS_BACKEND_SHA", "steps.rollback_baseline.outputs.sha"),
    ("PREVIOUS_FRONTEND_SHA", "steps.rollback_baseline.outputs.frontend_sha"),
])
def test_capture_and_candidate_have_the_same_admitted_eight_field_identity(field, source):
    expected = "${{ " + source + " }}"
    for name in ("artifact_baseline", "deploy"):
        assert step(DEPLOY, name)["env"]["PANTHEON_DEV_ARTIFACT_" + field] == expected


def test_candidate_receipt_upload_survives_deploy_failure_but_not_missing_seal():
    finalize = step(DEPLOY, "artifact_candidate_seal")
    assert "always()" in finalize["if"]
    assert finalize["continue-on-error"] is True
    assert "dev_candidate_receipt.py" in finalize["run"]
    assert "--context" in finalize["run"] and "--receipt" in finalize["run"]
    upload = step(DEPLOY, "artifact_candidate_upload")
    assert "always()" in upload["if"]
    assert "steps.artifact_candidate_seal.outcome == 'success'" in upload["if"]
    assert upload["with"]["path"] == "${{ steps.artifact_candidate_seal.outputs.receipt_file }}"
    artifacts = step(DEPLOY, "lease_cleanup")["env"]["ARTIFACTS_VERIFIED"]
    for name in ("artifact_baseline", "artifact_baseline_upload", "artifact_candidate_seal", "artifact_candidate_upload"):
        assert f"steps.{name}.outcome == 'success'" in artifacts


def test_download_binds_external_ids_digests_and_run_before_fe_gate():
    ids = [item.get("id") for item in COORDINATE["steps"]]
    assert ids.index("artifact_download") < ids.index("frontend_release")
    download = step(COORDINATE, "artifact_download")
    assert COORDINATE["permissions"]["actions"] == "read"
    for name in ("BASELINE", "CANDIDATE"):
        lower = name.lower()
        assert download["env"][name + "_ARTIFACT_ID"] == "${{ needs.deploy-dev.outputs.artifact_" + lower + "_id }}"
        assert download["env"][name + "_ARTIFACT_SHA256"] == "${{ needs.deploy-dev.outputs.artifact_" + lower + "_digest }}"
    assert download["run"].count("fetch_dev_artifact_evidence.py") == 2
    assert download["run"].count('--run-id "${GITHUB_RUN_ID}" --attempt "${GITHUB_RUN_ATTEMPT}"') == 2
    assert "download-artifact@" not in download.get("uses", "")


def test_inline_compensation_never_uses_source_equality_as_artifact_proof():
    rollback = step(DEPLOY, "deploy_compensation")
    assert "steps.artifact_baseline.outcome == 'success'" in rollback["if"]
    assert "steps.artifact_candidate_upload.outcome != 'success'" in rollback["if"]
    body = rollback["run"]
    assert "prepare --provenance runner-local" in body
    assert '"--artifact-${PANTHEON_DEV_ARTIFACT_OPERATION}"' in body
    assert "--artifact-readback-out" in body
    assert "skipping rollback deploy" not in body
    assert 'current_bff=' not in body
    assert "run_with_dev_environment_lease.sh" in body
    assert body.index("prepare --provenance runner-local") < body.index("acquire \\")


def test_inline_compensation_readback_directory_is_bound_in_its_own_step(tmp_path):
    rollback = step(DEPLOY, "deploy_compensation")
    assert rollback["env"]["EVIDENCE_DIR"] == "${{ steps.release_admission.outputs.evidence_dir }}"
    # Exercise the real shell expansion under nounset without running a deploy.
    argument = re.search(r'--artifact-readback-out\s+("[^"\n]+")', rollback["run"])
    assert argument is not None
    result = subprocess.run(
        ["bash", "-u", "-c", "printf '%s' " + argument.group(1)],
        env={"EVIDENCE_DIR": str(tmp_path)},
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == str(tmp_path / "dev-compensation-artifact-readback.json")


@pytest.mark.parametrize("job_name", ["deploy-dev", "coordinate-dev-release"])
def test_dev_workflow_embedded_shell_is_syntactically_executable(job_name):
    for item in WORKFLOW["jobs"][job_name]["steps"]:
        if "run" not in item:
            continue
        # Parse, never execute a workflow or interpolate real secrets.
        rendered = re.sub(r"\$\{\{.*?\}\}", "validated-placeholder", item["run"])
        result = subprocess.run(["bash", "-n"], input=rendered, text=True, capture_output=True)
        assert result.returncode == 0, (item.get("id", item.get("name")), result.stderr)


def evaluate(expression, values, cancelled=False):
    """Evaluate the boolean/string subset used by these loaded Actions gates."""
    expression = expression.removeprefix("${{").removesuffix("}}").strip()
    expression = re.sub(r"(?:steps|env|needs)\.[\w.-]+",
                        lambda match: repr(values.get(match[0], "")), expression)
    expression = expression.replace("always()", "True").replace("cancelled()", repr(cancelled))
    expression = expression.replace("job.status", repr("cancelled" if cancelled else "success"))
    expression = expression.replace("&&", " and ").replace("||", " or ")
    expression = re.sub(r"!(?!=)", " not ", expression)
    return eval(expression.strip(), {"__builtins__": {}}, {})


# The stack-safety set. Functional checks (Agora smoke) are advisory and deliberately absent: see ADVISORY.
MANDATORY = ("heartbeat", "deploy", "public_smoke", "steady_restart_loop",
             "deploy-posture-evidence", "artifact_baseline_upload",
             "artifact_candidate_seal", "artifact_candidate_upload")
ADVISORY = ("agora",)


def run_completion(tmp_path, component, outcomes, cancelled=False, fault=None, requested=None):
    """Run the production cleanup tail with only lease transport/stop stubbed."""
    cleanup = step(DEPLOY, "lease_cleanup")
    if requested is None:  # explicit paper request on auto/root unless a test says otherwise
        requested = component in ("auto", "root")
    values = {"env.TARGET_COMPONENT": component,
              "env.PAPER_BOOTSTRAP_REQUESTED": str(requested).lower(),
              "steps.functional_gate.outcome": "skipped",
              **{f"steps.{key}.outcome": value for key, value in outcomes.items()}}
    env = {**os.environ, "TARGET_COMPONENT": component,
           "PAPER_BOOTSTRAP_REQUESTED": values["env.PAPER_BOOTSTRAP_REQUESTED"]}
    for key, expression in cleanup["env"].items():
        if key.endswith("_OUTCOME"):
            env[key] = values.get(expression[4:-3], "") if expression.startswith("${{ ") else expression
    env["ARTIFACTS_VERIFIED"] = str(evaluate(cleanup["env"]["ARTIFACTS_VERIFIED"], values, cancelled)).lower()
    for key in ("LEASE_PID_FILE", "LEASE_FAILURE_FILE", "LEASE_SHUTDOWN_FILE", "LEASE_STATE_FILE", "GITHUB_OUTPUT"):
        env[key] = str(tmp_path / key)
    if fault != "missing_heartbeat":
        Path(env["LEASE_PID_FILE"]).write_text("12345")
    Path(env["LEASE_SHUTDOWN_FILE"]).write_text(
        '{"status":"stopped","resource":"pantheon-dev-environment"}' if fault != "shutdown" else '{}')
    if fault == "heartbeat_failure":
        Path(env["LEASE_FAILURE_FILE"]).write_text("guarded_command_failed")
    controller = tmp_path / "scripts"
    controller.mkdir()
    (controller / "dev_environment_lease.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"with Path({str(tmp_path / 'calls')!r}).open('a') as log: log.write(sys.argv[1] + '\\n')\n"
        f"sys.exit(75 if sys.argv[1] == {fault!r} else 0)\n")
    body = cleanup["run"][cleanup["run"].index("complete_success=false"):]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c",
         f'controller="{tmp_path}"; lease_token=fixture; stop_heartbeat() {{ return {75 if fault == "stop" else 0}; }}\n' + body],
        env=env, text=True, capture_output=True, timeout=10)
    output = Path(env["GITHUB_OUTPUT"])
    values["steps.lease_cleanup.outputs.complete_success"] = (
        "true" if output.exists() and "complete_success=true" in output.read_text() else "")
    verified = evaluate(DEPLOY["outputs"]["bff_fe_pair_verified"], values, cancelled)
    values["needs.deploy-dev.outputs.bff_fe_pair_verified"] = str(verified).lower()
    admitted = evaluate(COORDINATE["if"], values, cancelled)
    compensated = evaluate(step(DEPLOY, "deploy_compensation")["if"], values, cancelled)
    calls = tmp_path / "calls"
    return result, admitted, compensated, calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize("component", ["auto", "root", "bff"])
@pytest.mark.parametrize("outcome", ["failure", "skipped", "cancelled", ""])
@pytest.mark.parametrize("failed", MANDATORY)
def test_mandatory_failure_cannot_admit_or_release_and_requires_compensation(tmp_path, component, outcome, failed):
    outcomes = dict.fromkeys((*MANDATORY, "lease", "artifact_baseline"), "success")
    outcomes[failed] = outcome
    result, admitted, compensate, calls = run_completion(tmp_path, component, outcomes)
    assert result.returncode == 0, result.stderr
    assert admitted is False
    assert compensate is True
    assert "release" not in calls


@pytest.mark.parametrize("component", ["auto", "root", "bff", "sidecar"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_success_and_cancellation_follow_loaded_admission_and_compensation(tmp_path, component, cancelled):
    outcomes = dict.fromkeys((*MANDATORY, "lease", "artifact_baseline"), "success")
    result, admitted, compensate, calls = run_completion(tmp_path, component, outcomes, cancelled)
    assert result.returncode == 0, result.stderr
    assert admitted is (not cancelled and component != "sidecar")
    assert compensate is cancelled
    assert ("release" in calls) is admitted


@pytest.mark.parametrize("fault", ["missing_heartbeat", "heartbeat_failure", "stop", "shutdown", "verify", "release"])
def test_cleanup_cannot_publish_verification_before_identity_bound_release(tmp_path, fault):
    outcomes = dict.fromkeys((*MANDATORY, "lease", "artifact_baseline"), "success")
    result, admitted, _, calls = run_completion(tmp_path, "root", outcomes, fault=fault)
    assert not admitted
    assert result.returncode == (0 if fault in {"missing_heartbeat", "heartbeat_failure"} else 75 if fault in {"stop", "verify", "release"} else 1)
    assert ("release" in calls) is (fault == "release")


@pytest.mark.parametrize("prerequisite", ["lease", "artifact_baseline"])
@pytest.mark.parametrize("outcome", ["failure", "skipped", "cancelled", ""])
def test_compensation_needs_acquired_lease_and_captured_predecessor(prerequisite, outcome):
    values = {f"steps.{name}.outcome": "success" for name in (*MANDATORY, "lease", "artifact_baseline")}
    values.update({"env.TARGET_COMPONENT": "root", "steps.public_smoke.outcome": "failure",
                   f"steps.{prerequisite}.outcome": outcome})
    assert not evaluate(step(DEPLOY, "deploy_compensation")["if"], values)
    assert not evaluate(DEPLOY["outputs"]["bff_fe_pair_verified"], values)


PAPER_FLAGS = ("ppl_alloc_009_dev_proof_enabled", "run_loop_prod_tel_002_probe",
               "run_evolution_dispatch_probe", "run_bounded_source_refresh", "bootstrap_empty_host")
@pytest.mark.parametrize("failed", ADVISORY)
@pytest.mark.parametrize("outcome", ["failure", "cancelled", "skipped", ""])
@pytest.mark.parametrize("component", ["auto", "root", "bff"])
def test_advisory_failure_leaves_deploy_successful_and_does_not_compensate(tmp_path, component, failed, outcome):
    outcomes = dict.fromkeys((*MANDATORY, "lease", "artifact_baseline"), "success")
    outcomes[failed] = outcome
    result, admitted, compensate, calls = run_completion(tmp_path, component, outcomes, requested=True)
    assert result.returncode == 0, result.stderr
    assert admitted and not compensate and "release" in calls


@pytest.mark.parametrize("name", ADVISORY)
def test_compensation_and_completion_conditions_do_not_name_advisory_steps(name):
    cleanup = step(DEPLOY, "lease_cleanup")
    for text in (step(DEPLOY, "deploy_compensation")["if"],
                 "".join(cleanup["env"].values()), cleanup["run"]):
        assert f"steps.{name}." not in text
    assert "AGORA_OUTCOME" not in cleanup["run"] and "PAPER_BOOTSTRAP_OUTCOME" not in cleanup["run"]
def test_no_workflow_exceeds_the_github_dispatch_input_limit():
    # GitHub accepts at most 25 workflow_dispatch inputs; one more invalidates
    # the workflow file for every trigger, including the automatic deployer.
    import yaml

    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        triggers = document.get(True) or document.get("on") or {}
        dispatch = triggers.get("workflow_dispatch") if isinstance(triggers, dict) else None
        inputs = (dispatch or {}).get("inputs") or {}
        assert len(inputs) <= 25, f"{path.name} declares {len(inputs)} workflow_dispatch inputs (limit 25)"


def test_advisory_results_are_recorded_and_uploaded_without_failing_the_job():
    order = [item.get("id") for item in DEPLOY["steps"]]
    assert order.index("agora") < order.index("advisory_summary") < order.index("advisory_upload") \
        < order.index("deploy_compensation")
    summary = step(DEPLOY, "advisory_summary")
    assert "always()" in summary["if"] and "summary.json" in summary["run"]
    assert "ADVISORY_CHECK_RESULT" in summary["run"] and "GITHUB_STEP_SUMMARY" in summary["run"]
    assert '"advisoryStatus"' in summary["run"] and '"acceptance"' not in summary["run"]
    assert step(DEPLOY, "advisory_upload")["with"]["name"].startswith("pantheon-dev-advisory-checks-")
    for name in ("agora",):
        # Lease-guarded: continue-on-error is not enough, so the guarded child
        # must be wrapped to exit 0 (design finding 2).
        assert "guarded_advisory" in step(DEPLOY, name)["run"]
        assert "continue-on-error" not in step(DEPLOY, name)
    assert "run_with_dev_environment_lease.sh" not in step(DEPLOY, "advisory_summary")["run"]
STATUS_FUNCTIONS = re.compile(r"\b(?:cancelled|success|failure|always)\(\)")


def test_status_functions_appear_only_in_if_conditions():
    """GitHub rejects the whole workflow file when a status-check function is
    used outside an ``if``; every push then records a "workflow file issue"
    failure and dispatches cannot start."""
    misplaced = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, path + (str(key),))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, path + (str(index),))
        elif isinstance(node, str) and path[-1] != "if" and "${{" in node and STATUS_FUNCTIONS.search(node):
            misplaced.append(".".join(path))

    walk(WORKFLOW, ())
    assert misplaced == []


def test_coordinate_dev_release_verifies_and_seals_final_candidate():
    ids = [item.get("id") for item in COORDINATE["steps"]]
    assert "final_artifact_verify" in ids
    assert ids.index("frontend_release") < ids.index("final_artifact_verify") < ids.index("release_evidence_upload")
    verify_step = step(COORDINATE, "final_artifact_verify")
    assert "steps.frontend_release.outcome == 'success'" in verify_step["if"]
    assert "compensate_cross_repo_release.sh" in verify_step["run"]
    assert verify_step["env"]["PANTHEON_DEV_ARTIFACT_OPERATION"] == "verify"
    assert verify_step["env"]["PANTHEON_DEV_ARTIFACT_TARGET"] == "final"
    assert verify_step["env"]["PANTHEON_ROLLBACK_EVIDENCE_OUT"] == "${{ env.RELEASE_EVIDENCE_DIR }}/candidate/candidate-frontend.json"
    assert verify_step["env"]["PANTHEON_ENVIRONMENT_LEASE_TOKEN"] == "${{ secrets.COORDINATION_REPO_TOKEN }}"

    assert verify_step["env"]["PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPOSE_FILE"] == "${{ vars.DEV_DEPLOY_WORKTREE_ROOT && format('{0}/dev-{1}/docker-compose.yml', vars.DEV_DEPLOY_WORKTREE_ROOT, inputs.component == 'bff' && 'bff' || 'root') || '' }}"
    assert verify_step["env"]["PANTHEON_DEV_ARTIFACT_CANDIDATE_COMPONENT"] == "${{ inputs.component == 'bff' && 'bff' || 'root' }}"
    assert verify_step["env"]["DEV_BFF_AUTH_MODE"] == "strict"
    assert verify_step["env"]["DEV_BFF_JWT_SECRET"] == "${{ secrets.DEV_BFF_JWT_SECRET }}"
    assert verify_step["env"]["DEV_BFF_OIDC_CLIENT_ID"] == "${{ secrets.DEV_BFF_OIDC_CLIENT_ID }}"
    assert verify_step["env"]["DEV_BFF_OIDC_CLIENT_SECRET"] == "${{ secrets.DEV_BFF_OIDC_CLIENT_SECRET }}"
    assert verify_step["env"]["DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID"] == "${{ vars.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID || 'pantheon-dev-viewer-v1' }}"
    assert verify_step["env"]["DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET"] in (
        "${{ secrets.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET }}",
        "${{ secrets['DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET'] }}",
    )
    assert verify_step["env"]["DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN"] == "${{ secrets.DEV_OPENCLAW_ADAPTER_SERVICE_TOKEN }}"
    assert "PANTHEON_EXECUTE_PLANS_ROOT" in verify_step["env"]
    assert "PANTHEON_DEV_FE_DEPLOY_SCRIPT" in verify_step["env"]
def test_all_four_compensate_script_callers_pass_workflow_lease_pin_and_hashes():
    expected_env = {
        "PANTHEON_LEASE_CONTROLLER_SHA": "${{ env.DEV_LEASE_CONTROLLER_SHA }}",
        "PANTHEON_LEASE_CLI_SHA256": "${{ env.DEV_LEASE_CLI_SHA256 }}",
        "PANTHEON_LEASE_WRAPPER_SHA256": "${{ env.DEV_LEASE_WRAPPER_SHA256 }}",
    }
    calling_steps = [
        item for item in COORDINATE["steps"]
        if "compensate_cross_repo_release.sh" in str(item.get("run") or "")
    ]
    assert [item["id"] for item in calling_steps] == [
        "final_artifact_verify",
        "compensation",
    ]
    for item in calling_steps:
        step_env = item.get("env") or {}
        for key, value in expected_env.items():
            assert step_env.get(key) == value, f"{item['id']} must pass {key}={value}"
def test_compensation_helper_binds_fe_controller_to_admitted_frontend_run():
    text = (ROOT / "scripts/compensate_cross_repo_release.sh").read_text()
    assert "release-controller-accepted.json" in text
    assert 'receipt["frontend_deploy"]["run_id"]' in text
    assert "client.get_run(run_id)" in text
    assert 'export PANTHEON_DEV_FE_CONTROLLER_SHA="${fe_controller_sha}"' in text
    assert "CROSS_REPO_RELEASE_TOKEN=\"${lease_token}\"" in text
    assert "${PANTHEON_ENVIRONMENT_LEASE_TOKEN}" not in text.split("fe_controller_sha=\"\"", 1)[1].split("extra_deploy_args", 1)[0]
    # Neither the BE controller SHA nor the FE candidate SHA is a fallback.
    assert "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA" not in text.split("fe_controller_sha=\"\"", 1)[1].split("extra_deploy_args", 1)[0]
    assert "PANTHEON_DEV_FE_CONTROLLER_SHA" in (ROOT / "scripts/deploy_nonprod_vm.sh").read_text()


def _guarded_advisory_source(step_id):
    body = step(DEPLOY, step_id)["run"]
    start = body.index("guarded_advisory() {")
    marker = 'return "${child_rc}"\n}\n'
    return body[start:body.index(marker, start) + len(marker)]


@pytest.mark.parametrize("step_id", ["agora"])
@pytest.mark.parametrize("child_rc", [0, 7])
def test_guarded_advisory_never_makes_the_lease_guard_see_a_failure(tmp_path, step_id, child_rc):
    """The pinned guard quarantines the lease when its command exits non-zero, so
    advisory mode must hand the guard an exit 0 and still report the real code."""
    guard_dir = tmp_path / "ws/.lease-controller/scripts"
    guard_dir.mkdir(parents=True)
    guard = guard_dir / "run_with_dev_environment_lease.sh"
    guard.write_text(
        '#!/bin/bash\n"$@"\nrc=$?\n'
        f'echo "$rc" > {tmp_path}/guard_saw\n'
        f'[[ $rc -eq 0 ]] || echo quarantined > {tmp_path}/quarantine\n'
        "exit $rc\n")
    guard.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f'controller="{tmp_path}/ws/.lease-controller"; lease_token=x\n'
        + _guarded_advisory_source(step_id)
        + f'rc=0\nguarded_advisory "{tmp_path}/child.rc" bash -c "exit {child_rc}" || rc=$?\necho "$rc"\n')
    result = subprocess.run(
        ["bash", "-c", script], text=True, capture_output=True, timeout=30,
        env={**os.environ, "GITHUB_WORKSPACE": str(tmp_path / "ws")})
    assert result.stdout.strip() == str(child_rc), result.stderr
    guard_saw = int((tmp_path / "guard_saw").read_text())
    assert guard_saw == 0 and not (tmp_path / "quarantine").exists()


def test_steady_restart_loop_step_gates_compensation_and_release():
    import re
    body = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    assert "id: steady_restart_loop" in body
    assert body.count("steps.steady_restart_loop.outcome != 'success'") == 1  # compensation condition (the retire step that also named it was removed)
    assert "STEADY_RESTART_LOOP_OUTCOME" in body
    step = body[body.index("id: steady_restart_loop\n"):body.index("Upload steady restart-loop evidence")]
    assert "sleep 90" in step and "--mode verify-restart-loop" in step
    assert ".State.Health" not in step and "readiness" not in step.split("run: |")[1].lower()


def test_job_script_paths_have_a_matching_checkout():
    """A job that checks out only into sub-directories has no scripts/ at the
    workspace root. Root 44172901470 passed the stack check and was rolled back
    because the restart-loop step ran ${GITHUB_WORKSPACE}/scripts/... in the
    deploy-dev job, which checks out only .target, .agora-gate-controller,
    .agora-frontend and .lease-controller."""
    workflow = ROOT / ".github" / "workflows" / "nonprod-deploy.yml"
    document = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    reference = re.compile(r"\$\{?GITHUB_WORKSPACE\}?/((?:\.[A-Za-z0-9_-]+/)?)scripts\b")
    problems = []
    for job_name, job in document["jobs"].items():
        steps = job.get("steps") or []
        checkout_paths = {
            str((step.get("with") or {}).get("path") or "")
            for step in steps
            if str(step.get("uses") or "").startswith("actions/checkout@")
        }
        if not checkout_paths:
            continue  # the job fetches the repository itself with git
        for step in steps:
            for match in reference.finditer(str(step.get("run") or "")):
                if match.group(1).rstrip("/") not in checkout_paths:
                    problems.append(f"{job_name} / {step.get('name')}: {match.group(0)}")
    assert not problems, "script path without a matching checkout in the same job: " + "; ".join(problems)


def _run_enforce_step(tmp_path, values, with_candidate_frontend=True):
    """Run the real outcome-enforcing step in a bare checkout layout of its own job."""
    enforce = next(
        item for item in COORDINATE["steps"]
        if item.get("name") == "Enforce accepted or proven compensated outcome"
    )
    rendered = re.sub(
        r"\$\{\{\s*(.*?)\s*\}\}", lambda match: values.get(match.group(1), ""), enforce["run"]
    )
    workspace = tmp_path / "workspace"
    evidence = workspace / "evidence"
    (evidence / "candidate").mkdir(parents=True)
    if with_candidate_frontend:
        (evidence / "candidate" / "candidate-frontend.json").write_text("{}")
    (workspace / ".target").mkdir()  # the coordinator's own checkout layout
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", rendered],
        cwd=workspace, text=True, capture_output=True,
        env={"PATH": os.environ["PATH"], "RELEASE_EVIDENCE_DIR": str(evidence),
             "GITHUB_STEP_SUMMARY": str(summary)},
    )
    return result, summary.read_text() if summary.exists() else ""


def _enforce_values(**overrides):
    values = {
        "inputs.run_exact_artifact_roundtrip": "false",
        "steps.frontend_release.outcome": "success",
        "steps.final_artifact_verify.outcome": "success",
        "steps.frontend_release.outputs.release_outcome": "",
        "steps.frontend_release.outputs.gate_run_id": "44470794822",
        "steps.frontend_release.outputs.failed_gates": "Gate 1 - npm run test",
        "steps.compensation.outcome": "skipped",
    }
    values.update(overrides)
    return values


def test_deployed_not_accepted_release_exits_zero_and_names_gate_and_owner(tmp_path):
    result, summary = _run_enforce_step(
        tmp_path,
        _enforce_values(**{
            "steps.frontend_release.outputs.release_outcome": "deployed_not_accepted",
            "steps.final_artifact_verify.outcome": "skipped",
        }),
        with_candidate_frontend=False,
    )
    assert result.returncode == 0, result.stderr
    assert "deployed, NOT accepted" in summary
    assert "44470794822" in summary and "Gate 1 - npm run test" in summary
    assert "owning chain: frontend" in summary


def test_accepted_release_summary_is_unchanged_by_the_new_outcome(tmp_path):
    result, summary = _run_enforce_step(tmp_path, _enforce_values())
    assert result.returncode == 0, result.stderr
    assert "Exact FE/BFF release accepted" in summary


def test_failed_frontend_release_still_requires_compensation(tmp_path):
    result, summary = _run_enforce_step(
        tmp_path, _enforce_values(**{"steps.frontend_release.outcome": "failure"})
    )
    assert result.returncode == 75
    assert "rollback NOT proven" in summary


def test_controller_gets_manifest_and_target_environment_without_new_dispatch_inputs():
    run = step(COORDINATE, "frontend_release")["run"]
    assert '--compatibility-manifest-file "${manifest_file}"' in run
    assert '--environment "${TARGET_ENV}"' in run
    inputs = set(WORKFLOW[True]["workflow_dispatch"]["inputs"])
    assert not {name for name in inputs if "unchanged" in name or "tolerate" in name or "gate_failure" in name}


def test_gate_failure_marks_acceptance_verdict_failed_and_frontend_owned(tmp_path):
    acceptance = WORKFLOW["jobs"]["dev-acceptance-stage"]
    record = next(
        item for item in acceptance["steps"]
        if item.get("name") == "Record frontend gate failure for the unchanged served frontend"
    )
    assert "deployed_not_accepted" in record["if"]
    verdict = tmp_path / "acceptance-verdict.json"
    verdict.write_text('{"acceptance": "pending", "failed": [], "checks": []}')
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", record["run"]],
        check=True, cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "VERDICT_FILE": str(verdict),
             "GATE_RUN_ID": "44470794822", "FAILED_GATES": "Gate 1 - npm run test"},
    )
    import json
    result = json.loads(verdict.read_text())
    assert result["acceptance"] == "failed"
    assert result["failed"][0]["owner"] == "frontend"
    assert result["deployed"] is True and result["accepted"] is False
    assert result["owning_chain"] == "frontend"
    assert result["gate_run_id"] == "44470794822"
    assert result["failed_gates"] == ["Gate 1 - npm run test"]
    assert "44470794822" in result["failed"][0]["detail"]
    assert "Gate 1 - npm run test" in result["failed"][0]["detail"]


def test_final_artifact_verify_and_compensation_skip_deployed_not_accepted():
    verify = step(COORDINATE, "final_artifact_verify")
    assert "release_outcome != 'deployed_not_accepted'" in verify["if"]
    comp = step(COORDINATE, "compensation")
    # compensation keys off final_artifact_verify being non-skipped, so a skipped verify never compensates
    assert "final_artifact_verify.conclusion != 'skipped'" in comp["if"]


def test_acceptance_viewer_credentials_only_in_probe_step_env():
    text = (ROOT / ".github/workflows/nonprod-deploy.yml").read_text()
    acceptance = WORKFLOW["jobs"]["dev-acceptance-stage"]
    assert acceptance["continue-on-error"] is True
    holders = []
    for name, job in WORKFLOW["jobs"].items():
        for key in ("env",):
            if any(k.startswith("ACCEPTANCE_VIEWER_") for k in job.get(key, {})):
                holders.append((name, "<job>"))
        for item in job.get("steps", []):
            if any(k.startswith("ACCEPTANCE_VIEWER_") for k in item.get("env", {})):
                holders.append((name, item.get("name")))
    assert holders == [("dev-acceptance-stage", "Run acceptance checks and probes")]
    env = step(acceptance, "stage")["env"]
    assert set(k for k in env if k.startswith("ACCEPTANCE_VIEWER_")) == {
        "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET"}
    assert "secrets.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET" in env["ACCEPTANCE_VIEWER_CLIENT_SECRET"]
    assert "vars.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_ID || 'pantheon-dev-viewer-v1'" in env["ACCEPTANCE_VIEWER_CLIENT_ID"]
    assert "steps.plan" not in env["ACCEPTANCE_VIEWER_CLIENT_SECRET"] + env["ACCEPTANCE_VIEWER_CLIENT_ID"]
    assert text.count("ACCEPTANCE_VIEWER_CLIENT_SECRET") == 1
    assert "ACCEPTANCE_VIEWER" not in "".join(WORKFLOW[True]["workflow_dispatch"]["inputs"])


def test_rollback_baseline_consumer_split_between_served_bff_and_fe_manifest():
    """Served backend feeds capture/seal/compensation/rollback; FE manifest backend
    stays the predecessor identity for cross_repo_release_controller.py."""
    assert DEPLOY["permissions"]["actions"] == "read"
    assert DEPLOY["outputs"]["previous_backend_sha"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert DEPLOY["outputs"]["previous_fe_manifest_backend_sha"] == "${{ steps.rollback_baseline.outputs.manifest_backend_sha }}"
    assert DEPLOY["outputs"]["previous_frontend_sha"] == "${{ steps.rollback_baseline.outputs.frontend_sha }}"

    # Capture, deploy (seal), and deploy-job compensation take served backend + FE manifest backend.
    assert step(DEPLOY, "artifact_baseline")["env"]["PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert step(DEPLOY, "artifact_baseline")["env"]["PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.manifest_backend_sha }}"
    assert step(DEPLOY, "deploy")["env"]["PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert step(DEPLOY, "deploy")["env"]["PANTHEON_DEV_ROLLBACK_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert step(DEPLOY, "deploy")["env"]["PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.manifest_backend_sha }}"
    assert step(DEPLOY, "deploy_compensation")["env"]["PANTHEON_ROLLBACK_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert step(DEPLOY, "deploy_compensation")["env"]["PANTHEON_DEV_ROLLBACK_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.sha }}"
    assert step(DEPLOY, "deploy_compensation")["env"]["PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"] == "${{ steps.rollback_baseline.outputs.manifest_backend_sha }}"

    # Coordinate job: frontend_release keeps FE manifest backend for --predecessor-bff-sha,
    # while final_artifact_verify and compensation use served backend + FE manifest backend.
    fe_step = step(COORDINATE, "frontend_release")
    assert fe_step["env"]["PREVIOUS_BACKEND_SHA"] == "${{ needs.deploy-dev.outputs.previous_fe_manifest_backend_sha }}"
    assert '--predecessor-bff-sha "${PREVIOUS_BACKEND_SHA}"' in fe_step["run"]
    for name in ("final_artifact_verify", "compensation"):
        env = step(COORDINATE, name)["env"]
        assert env["PANTHEON_ROLLBACK_BACKEND_SHA"] == "${{ needs.deploy-dev.outputs.previous_backend_sha }}"
        assert env["PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"] == "${{ needs.deploy-dev.outputs.previous_fe_manifest_backend_sha }}"


def test_deploy_nonprod_vm_forwards_and_validates_previous_fe_manifest_backend_sha():
    deploy_script = ROOT / "scripts/deploy_nonprod_vm.sh"
    text = deploy_script.read_text(encoding="utf-8")
    assert subprocess.run(["bash", "-n", str(deploy_script)], capture_output=True).returncode == 0
    assert "PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA" in text
    assert '--previous-fe-manifest-backend-sha "${PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA:-}"' in text
    assert 'artifact restore requires valid PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA' in text
    assert 'sealed artifact operation requires valid PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA' in text

    # Malformed PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA fails closed in CLI preflight.
    env = {
        **os.environ,
        "PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256": "1" * 64,
        "PANTHEON_DEV_ARTIFACT_DRIVER_SHA256": "2" * 64,
        "PANTHEON_DEV_ARTIFACT_LIBRARY_SHA256": "3" * 64,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_ID": "4" * 64,
        "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA": "a" * 40,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_BACKEND_SHA": "b" * 40,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_FRONTEND_SHA": "c" * 40,
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_BACKEND_SHA": "d" * 40,
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_FRONTEND_SHA": "e" * 40,
        "PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA": "not-a-sha",
        "PANTHEON_DEV_ARTIFACT_MANIFEST_PATH": "/tmp/manifest.json",
        "PANTHEON_DEV_ARTIFACT_DRIVER_PATH": "/tmp/driver.py",
        "PANTHEON_DEV_ARTIFACT_COMPOSE_FILE": "/tmp/docker-compose.yml",
        "PANTHEON_DEV_ARTIFACT_RUN_ID": "12345",
        "PANTHEON_DEV_ARTIFACT_ATTEMPT": "1",
    }
    res = subprocess.run(
        [
            "bash",
            str(deploy_script),
            "--environment",
            "dev",
            "--component",
            "bff",
            "--sha",
            "d" * 40,
            "--artifact-verify",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode != 0
    assert "artifact restore requires valid PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA" in res.stderr

    # Valid mixed SHA passes CLI preflight --dry-run.
    env["PANTHEON_DEV_ARTIFACT_PREVIOUS_FE_MANIFEST_BACKEND_SHA"] = "f" * 40
    ok = subprocess.run(
        [
            "bash",
            str(deploy_script),
            "--environment",
            "dev",
            "--component",
            "bff",
            "--sha",
            "d" * 40,
            "--artifact-verify",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok.returncode == 0, ok.stderr


def test_restore_has_one_env_path_and_no_interim_broker_env_helper():
    """AC4: replaces the two tests of ``prepare_dev_restore_runtime_env`` (a host-file broker env reload
    sourced into the shell before restore). The restore now applies the captured whole container env
    from the private host file inside the pinned driver, so the shell must neither source an env
    helper nor call the issuer in any mode before the driver runs; the broker/P2 values themselves
    are proven by the whole-stack restore tests."""
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text()
    assert "prepare_dev_restore_runtime_env" not in script and "--output-runtime-env" not in script
    driver = script[script.index("run_dev_artifact_driver() {"):]
    driver = driver[:driver.index("\nvalidate_dev_candidate_override()")]
    assert "issue_dev_paper_principals.py" not in driver
    assert re.search(r"^\s*(source|\.)\s", driver, re.M) is None      # nothing is sourced into the restore shell
    assert driver.index('with_dev_bff_runtime_env "${runtime_sha}" false') > driver.index("artifact_scope=")
    # The driver, not the shell, owns the env file: it is read only by the whole-stack restore.
    source = (ROOT / "scripts/dev_release_artifact_driver.py").read_text()
    assert source.count("load_restore_env(ROOT)") == 1 and 'if scope == "stack" else None' in source


# --- End-of-switch cleanup of the whole-env host file (DEV-RESTORE-WHOLE-CONTAINER-ENV-20261212) ----

def test_env_file_cleanup_steps_sit_after_every_possible_restore_and_are_never_skipped_by_their_outcome():
    deploy_ids = [item.get("id") for item in DEPLOY["steps"]]
    # deploy-dev: after in-job compensation and the lease release, so compensation keeps its access.
    assert deploy_ids.index("deploy_compensation") < deploy_ids.index("lease_cleanup") < deploy_ids.index("restore_env_cleanup")
    switch_ids = [item.get("id") for item in COORDINATE["steps"]]
    # switch job: after the final verify and the rejected-release compensation, before the outcome is enforced.
    assert switch_ids.index("final_artifact_verify") < switch_ids.index("compensation") < switch_ids.index("restore_env_cleanup")
    names = [item.get("name") for item in COORDINATE["steps"]]
    assert switch_ids.index("restore_env_cleanup") < names.index("Enforce accepted or proven compensated outcome")
    assert step(COORDINATE, "restore_env_cleanup")["if"] == "${{ always() }}"
    for job in (DEPLOY, COORDINATE):
        cleanup = step(job, "restore_env_cleanup")
        assert cleanup["continue-on-error"] is True      # a failed cleanup is loud but never changes the release outcome
        assert "restore_env_cleanup" not in str(job["outputs"])


def _cleanup_condition(values):
    return evaluate(step(DEPLOY, "restore_env_cleanup")["if"], values)


@pytest.mark.parametrize("baseline", ["success", "failure", "cancelled"])
@pytest.mark.parametrize("complete", ["true", "", "false"])
def test_deploy_job_keeps_the_env_file_exactly_while_a_switch_job_can_still_need_it(baseline, complete):
    """The switch job starts only when lease_cleanup recorded complete_success; then it owns the cleanup."""
    values = {"steps.artifact_baseline.outcome": baseline, "steps.lease_cleanup.outputs.complete_success": complete}
    switch_follows = evaluate(DEPLOY["outputs"]["bff_fe_pair_verified"], values)
    assert _cleanup_condition(values) is (not switch_follows)
    # No baseline was ever captured: no file exists, nothing to remove.
    assert _cleanup_condition({**values, "steps.artifact_baseline.outcome": "skipped"}) is False


FAKE_TRANSPORT = r"""#!/bin/bash
# Runs the remote command locally against a scratch release-artifacts root, as the real transport would on the VM.
set -euo pipefail
case "$1" in
  prepare) install -d -m 0700 "$2" ;;
  exec)
    [[ "${FAKE_TRANSPORT_FAIL:-}" == "1" ]] && { echo "ssh: connection refused" >&2; exit 255; }
    library="$(mktemp)"
    sed "s#/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts#${FAKE_ARTIFACT_ROOT}#" > "${library}"
    command="${2/python3 -/python3 ${library}}"
    bash -c "${command}"
    rm -f "${library}" ;;
esac
"""


def _run_cleanup(tmp_path, job, run_id, attempt, candidate, *, root, fail=False):
    cleanup = step(job, "restore_env_cleanup")
    workspace = tmp_path / "workspace"
    checkout = ".agora-gate-controller" if job is DEPLOY else ".target"
    scripts = workspace / checkout / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    transport = scripts / "dev_vm_ssh.sh"
    transport.write_text(FAKE_TRANSPORT)
    transport.chmod(0o755)
    (scripts / "dev_release_artifacts.py").write_text((ROOT / "scripts/dev_release_artifacts.py").read_text())
    rendered = re.sub(r"\$\{\{.*?\}\}", "validated-placeholder", cleanup["run"])
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", rendered], text=True, capture_output=True, timeout=60,
        env={"PATH": os.environ["PATH"], "GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(tmp_path / "runner"),
             "GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": attempt, "RESTORE_ENV_CANDIDATE_ID": candidate,
             "FAKE_ARTIFACT_ROOT": str(root), "FAKE_TRANSPORT_FAIL": "1" if fail else ""})


@pytest.mark.parametrize("job", [DEPLOY, COORDINATE])
def test_cleanup_step_removes_this_runs_file_and_leaves_another_runs_file_alone(tmp_path, job):
    import importlib.util
    spec = importlib.util.spec_from_file_location("artifacts_under_test", ROOT / "scripts/dev_release_artifacts.py")
    library = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(library)
    root = tmp_path / "release-artifacts"
    root.mkdir(mode=0o700)
    mine = {"run_id": "7001", "attempt": "2", "candidate_id": "a" * 64}
    path = root / library.RESTORE_ENV_NAME
    library.write_restore_env(root, {"operator-bff": {"PANTHEON_PERSONA_ENROLLMENT_PROPOSER_ID": "pantheon-dev-persona-enrollment-proposer"}},
                              identity=mine)
    original = path.read_bytes()
    # A different run (or another attempt of the same run, or another candidate) must not delete it.
    for other in (("7002", "2", "a" * 64), ("7001", "1", "a" * 64), ("7001", "2", "b" * 64)):
        result = _run_cleanup(tmp_path, job, *other, root=root)
        assert result.returncode == 0, result.stderr
        assert "restore environment file: foreign" in result.stdout and path.read_bytes() == original
    result = _run_cleanup(tmp_path, job, "7001", "2", "a" * 64, root=root)
    assert result.returncode == 0, result.stderr
    assert "restore environment file: removed" in result.stdout and not path.exists()
    assert "pantheon-dev-persona-enrollment-proposer" not in result.stdout + result.stderr
    again = _run_cleanup(tmp_path, job, "7001", "2", "a" * 64, root=root)
    assert again.returncode == 0 and "restore environment file: absent" in again.stdout


@pytest.mark.parametrize("job", [DEPLOY, COORDINATE])
def test_cleanup_step_reports_a_failed_removal_loudly_without_claiming_success(tmp_path, job):
    root = tmp_path / "release-artifacts"
    root.mkdir(mode=0o700)
    result = _run_cleanup(tmp_path, job, "7001", "2", "a" * 64, root=root, fail=True)
    assert result.returncode == 1
    assert "::error::restore environment file could not be removed" in result.stderr
    assert "restore environment file:" not in result.stdout


def test_cleanup_step_rejects_a_malformed_candidate_identity_before_any_transport(tmp_path):
    root = tmp_path / "release-artifacts"
    root.mkdir(mode=0o700)
    result = _run_cleanup(tmp_path, COORDINATE, "7001", "2", "$(touch /tmp/pwned)", root=root)
    assert result.returncode != 0 and not Path("/tmp/pwned").exists()


def test_workflow_change_leaves_the_lease_controller_pins_and_checksums_intact():
    assert WORKFLOW["env"]["DEV_LEASE_CLI_SHA256"] == "dacba81b70b9197da85f678c7df73b1307c4c11c6d7b8526a4c0542bc4a8dd43"
    assert WORKFLOW["env"]["DEV_LEASE_WRAPPER_SHA256"] == "cd7a574a3690ccc9c3bd58798ca0d7408c79fd30ab42bdfdb1428e7f95c80eb9"
    for job in (DEPLOY, COORDINATE):
        run_text = step(job, "restore_env_cleanup")["run"]
        assert "dev_environment_lease" not in run_text and "PANTHEON_ENVIRONMENT_LEASE_TOKEN" not in run_text
