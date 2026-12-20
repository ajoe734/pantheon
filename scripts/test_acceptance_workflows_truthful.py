"""Guard daily acceptance failures and keep advisory state verdicts separate."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
PERSONA = WORKFLOWS / "persona-day-acceptance.yml"
STATE = WORKFLOWS / "dev-state-probes-acceptance.yml"
PIPEFAIL = re.compile(r"pipefail|-[a-z]*e[a-z]*o\s+pipefail")


def _acceptance_workflows():
    return sorted(p for p in WORKFLOWS.glob("*acceptance*.yml"))


def _steps(text: str):
    """Split a workflow into step blocks on '- name:' / '- uses:' list items."""
    return re.split(r"(?m)^\s*-\s+(?=name:|uses:)", text)


def test_acceptance_workflows_exist():
    assert any(p.name == "persona-day-acceptance.yml" for p in _acceptance_workflows())
    assert STATE in _acceptance_workflows()


def test_piped_probe_steps_enable_pipefail():
    offenders = []
    for path in _acceptance_workflows():
        for step in _steps(path.read_text()):
            has_pipe = re.search(r"(?m)^[^#\n]*\bpython3?\b[^#\n]*\|\s*tee\b", step) or \
                re.search(r"(?m)^[^#\n]*acceptance/[^\n#]*\|\s*\w+", step)
            if has_pipe and not PIPEFAIL.search(step):
                offenders.append(f"{path.name}: {step.strip().splitlines()[0]}")
    assert not offenders, offenders


def test_persona_day_uses_existing_viewer_identity_only():
    text = PERSONA.read_text()
    assert "DEV_ACCEPTANCE_READ_TOKEN" not in text
    assert "secrets.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET" in text
    secrets = set(re.findall(r"secrets\.([A-Z0-9_]+)", text))
    assert secrets == {"DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET"}
    assert "cron:" in text and '"30 11 * * 1-5"' in text
    assert "--lease-held" not in text and "persist-credentials" not in text


# --- post-switch management crawl in the dev acceptance stage (ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126) ---

def _deploy_workflow():
    return yaml.safe_load((WORKFLOWS / "nonprod-deploy.yml").read_text())


def _named(job, name):
    return next(step for step in job["steps"] if step.get("name") == name)


def test_acceptance_stage_runs_existing_crawl_after_probes_without_failing_the_deploy():
    workflow = _deploy_workflow()
    job = workflow["jobs"]["dev-acceptance-stage"]
    assert job["continue-on-error"] is True
    assert set(job["needs"]) == {"deploy-dev", "coordinate-dev-release"}  # after the switch and stack check
    names = [step.get("name") for step in job["steps"]]
    checkout = _named(job, "Checkout deployed frontend for the management crawl")
    prepare = _named(job, "Prepare management crawl dependencies (no credentials)")
    stage = _named(job, "Run acceptance checks and probes")
    # checkout and install precede the stage step; the crawl itself runs inside it, after the probes
    assert names.index(checkout["name"]) < names.index(prepare["name"]) < names.index(stage["name"])
    assert checkout["with"]["repository"] == "ajoe734/execute-plans"
    assert checkout["with"]["ref"] == "${{ needs.coordinate-dev-release.outputs.frontend_sha }}"
    assert checkout["with"]["persist-credentials"] is False
    for step in (checkout, prepare, stage):
        assert step.get("continue-on-error") is True
    assert "secrets." not in json_dump(checkout) + json_dump(prepare)  # no credential before the crawl
    assert prepare["timeout-minutes"] == 20
    assert "--crawl-frontend-dir" in stage["run"] and '--crawl-prepared "${CRAWL_PREPARED}"' in stage["run"]
    assert stage["env"]["CRAWL_PREPARED"] == "${{ steps.crawl_prepare.outcome }}"
    assert stage["run"].rstrip().endswith("exit 0")
    upload = _named(job, "Upload acceptance verdict")
    assert "acceptance-crawl.json" in upload["with"]["path"] and upload["with"]["retention-days"] == 30


def test_pre_switch_gate_and_release_probes_are_unchanged():
    text = (WORKFLOWS / "nonprod-deploy.yml").read_text()
    coordinate = text.split("\n  coordinate-dev-release:\n", 1)[1].split("\n  dev-acceptance-stage:\n", 1)[0]
    assert "accept-management-hosted-production" not in coordinate and "crawl" not in coordinate.lower()
    stage = _deploy_workflow()["jobs"]["dev-acceptance-stage"]
    run = _named(stage, "Run acceptance checks and probes")["run"]
    assert "python3 scripts/dev_acceptance_stage.py run" in run and "lease" not in run
    assert text.count("ACCEPTANCE_VIEWER_CLIENT_SECRET") == 1  # viewer identity stays in the one stage step


def json_dump(value):
    import json
    return json.dumps(value, sort_keys=True)


def _triggers(workflow):
    # PyYAML parses an unquoted 'on' key as True.
    return workflow.get("on", workflow.get(True))


def test_state_probes_have_their_own_triggers_and_concurrency():
    persona = yaml.safe_load(PERSONA.read_text())
    state = yaml.safe_load(STATE.read_text())
    daily = {"schedule": [{"cron": "30 11 * * 1-5"}], "workflow_dispatch": None}
    assert set(persona["jobs"]) == {"persona-day"}
    assert _triggers(persona) == daily
    assert set(state["jobs"]) == {"state-probes"}
    assert _triggers(state) == {
        **daily,
        "workflow_run": {
            "workflows": [_deploy_workflow()["name"]],
            "types": ["completed"],
            "branches": ["dev"],
        },
    }
    assert persona["concurrency"]["group"] == "persona-day-acceptance-dev"
    assert state["concurrency"]["group"].lower() != persona["concurrency"]["group"]
    assert state["concurrency"]["cancel-in-progress"] is False


def test_state_probes_only_follow_successful_dev_dispatches_and_show_the_pair():
    state = yaml.safe_load(STATE.read_text())
    assert state["jobs"]["state-probes"]["if"] == (
        "github.event_name != 'workflow_run' || "
        "(github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'workflow_dispatch' && "
        "github.event.workflow_run.head_branch == 'dev')"
    )
    assert state["run-name"] == (
        "${{ github.event_name == 'workflow_run' && "
        "format('State probes for {0}', github.event.workflow_run.display_title) || github.workflow }}"
    )


def test_state_probe_job_is_read_only_same_stage_state_mode():
    text = STATE.read_text()
    assert "DEV_ACCEPTANCE_READ_TOKEN" not in text
    secrets = set(re.findall(r"secrets\.([A-Z0-9_]+)", text))
    assert secrets == {"DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET", "DEV_DEPLOY_SSH_PRIVATE_KEY",
                       "EVOLUTION_RECOUNT_OWNER_TOKEN", "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN"}
    state = yaml.safe_load(text)
    assert state["permissions"] == {"contents": "read"}
    job = state["jobs"]["state-probes"]
    run = next(s for s in job["steps"] if s.get("id") == "state")
    assert "python3 scripts/dev_acceptance_stage.py state" in run["run"] and run["run"].rstrip().endswith("exit 0")
    assert run["env"]["ACCEPTANCE_VIEWER_CLIENT_SECRET"] == "${{ secrets.DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET }}"
    assert job["environment"] == "dev" and job["timeout-minutes"] <= 60
    upload = next(s for s in job["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["with"]["name"] == "acceptance-state-verdict-${{ github.run_id }}-${{ github.run_attempt }}"
    assert upload["with"]["retention-days"] == 30
    assert "--lease-held" not in text and "persist-credentials" not in text


def test_state_job_pins_probes_to_served_revision():
    job = yaml.safe_load(STATE.read_text())["jobs"]["state-probes"]
    run = next(s for s in job["steps"] if s.get("id") == "state")
    assert '--pin-served-source "${GITHUB_WORKSPACE}"' in run["run"]
    assert job["timeout-minutes"] <= 60
