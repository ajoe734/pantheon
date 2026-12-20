"""Guard daily acceptance failures and keep advisory state verdicts separate."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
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
    triggers = _triggers(state)
    assert set(triggers) == {"schedule", "workflow_run", "workflow_dispatch"}
    assert triggers["schedule"] == daily["schedule"]
    assert triggers["workflow_run"] == {
        "workflows": [_deploy_workflow()["name"]],
        "types": ["completed"],
        "branches": ["dev"],
    }
    dispatch_inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(dispatch_inputs) == {"isolated_persona_ids", "expected_bff_sha", "expected_fe_sha"}
    for name, spec in dispatch_inputs.items():
        assert spec["required"] is False, name
        assert spec["default"] == "", name
        assert spec["type"] == "string", name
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


def test_state_workflow_isolated_profile_inputs_static_contract():
    text = STATE.read_text(encoding="utf-8")
    for forbidden in (
        "persona-2448c7053e33ea48da47",
        "persona-ee7112a829d38b9135ac",
        "persona-6507750312870d03a241",
        "fixture-persona",
        "isolated-paper",
    ):
        assert forbidden not in text, forbidden
    state = yaml.safe_load(text)
    assert state["permissions"] == {"contents": "read"}
    secrets = set(re.findall(r"secrets\.([A-Z0-9_]+)", text))
    assert secrets == {
        "DEV_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET",
        "DEV_DEPLOY_SSH_PRIVATE_KEY",
        "EVOLUTION_RECOUNT_OWNER_TOKEN",
        "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN",
    }
    job = state["jobs"]["state-probes"]
    step = next(s for s in job["steps"] if s.get("id") == "state")
    for key in (
        "ACCEPTANCE_EXPECTED_PERSONA_IDS",
        "isolated_persona_ids",
        "expected_bff_sha",
        "expected_fe_sha",
    ):
        assert key not in json_dump(job["env"])
        assert key not in str(state["run-name"])
        assert key not in json_dump(step["env"])
        assert all(key not in json_dump(s) for s in job["steps"] if s != step)
    assert not re.search(r"vars\.[A-Z0-9_]*PERSONA", text, flags=re.IGNORECASE)
    assert "GITHUB_SHA" not in step["run"]
    assert "GITHUB_ENV" not in step["run"]
    prefix = "${{ github.ref == 'refs/heads/dev' && vars."
    for key in (
        "RESEARCH_ALPHA_OWNER_CAPTURE",
        "RESEARCH_ALPHA_OWNER_TENANT_ID",
        "EVOLUTION_RECOUNT_OWNER_URL",
        "EVOLUTION_RECOUNT_POSTMORTEMS_URL",
    ):
        assert step["env"][key] == prefix + key + " || '' }}"
    for key in ("EVOLUTION_RECOUNT_OWNER_TOKEN", "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN"):
        assert step["env"][key] == prefix + key[:-6] + "_URL && secrets." + key + " || '' }}"
    upload = next(s for s in job["steps"] if "upload-artifact" in str(s.get("uses")))
    assert upload["with"]["path"] == "acceptance-state-verdict.json"


def _run_state_step(tmp_path, *, event_name, ref, event_payload, extra_env=None):
    state = yaml.safe_load(STATE.read_text(encoding="utf-8"))
    step = next(s for s in state["jobs"]["state-probes"]["steps"] if s.get("id") == "state")
    ws = tmp_path / "ws"
    (ws / "scripts").mkdir(parents=True)
    record_file = tmp_path / "recorded.json"
    (ws / "scripts" / "dev_acceptance_stage.py").write_text(
        "import json, os, sys\n"
        f"open({str(record_file)!r}, 'w', encoding='utf-8').write(json.dumps({{\n"
        "    'argv': sys.argv[1:],\n"
        "    'env': {k: os.environ[k] for k in (\n"
        "        'ACCEPTANCE_EXPECTED_PERSONA_IDS',\n"
        "        'ACCEPTANCE_BACKEND_SHA',\n"
        "        'ACCEPTANCE_FRONTEND_SHA',\n"
        "    ) if k in os.environ},\n"
        "    'has_event_path': 'GITHUB_EVENT_PATH' in os.environ,\n"
        "    'event_path': os.environ.get('GITHUB_EVENT_PATH'),\n"
        "}))\n",
        encoding="utf-8",
    )
    event_file = tmp_path / "event.json"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_RUN_ID": "1",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_EVENT_NAME": event_name,
        "GITHUB_REF": ref,
        "DEV_FE_URL": "https://fe.invalid",
        "DEV_BFF_URL": "https://bff.invalid",
        "STATE_VERDICT_FILE": str(tmp_path / "verdict.json"),
        **(extra_env or {}),
    }
    if event_payload is not None:
        if isinstance(event_payload, str):
            event_file.write_text(event_payload, encoding="utf-8")
        else:
            event_file.write_text(json.dumps(event_payload), encoding="utf-8")
        env["GITHUB_EVENT_PATH"] = str(event_file)
    done = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-uo", "pipefail", "-c", step["run"]],
        cwd=ws, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(record_file.read_text(encoding="utf-8")), done.stdout, done.stderr


def test_state_step_delivers_and_masks_explicit_dev_dispatch_inputs(tmp_path):
    recorded, stdout, stderr = _run_state_step(
        tmp_path,
        event_name="workflow_dispatch",
        ref="refs/heads/dev",
        event_payload={
            "inputs": {
                "isolated_persona_ids": "iso-alpha, iso-beta",
                "expected_bff_sha": "a" * 40,
                "expected_fe_sha": "b" * 40,
            }
        },
    )
    assert recorded["env"] == {
        "ACCEPTANCE_EXPECTED_PERSONA_IDS": "iso-alpha, iso-beta",
        "ACCEPTANCE_BACKEND_SHA": "a" * 40,
        "ACCEPTANCE_FRONTEND_SHA": "b" * 40,
    }
    assert recorded["has_event_path"] is False
    assert recorded["event_path"] is None
    assert "--pin-served-source" in recorded["argv"]
    assert "--prepare-owner-inputs" in recorded["argv"]
    mask_lines = [line for line in stdout.splitlines() if line.startswith("::add-mask::")]
    assert "::add-mask::iso-alpha, iso-beta" in mask_lines
    assert "::add-mask::iso-alpha" in mask_lines
    assert "::add-mask::iso-beta" in mask_lines
    unmasked = [line for line in (stdout + "\n" + stderr).splitlines() if not line.startswith("::add-mask::")]
    for token in ("iso-alpha", "iso-beta"):
        assert all(token not in line for line in unmasked)


@pytest.mark.parametrize("case,event_name,ref,payload", [
    ("workflow_run", "workflow_run", "refs/heads/dev", {"inputs": {"isolated_persona_ids": "iso-alpha", "expected_bff_sha": "a" * 40, "expected_fe_sha": "b" * 40}}),
    ("schedule", "schedule", "refs/heads/dev", {"inputs": {"isolated_persona_ids": "iso-alpha", "expected_bff_sha": "a" * 40, "expected_fe_sha": "b" * 40}}),
    ("non_dev_ref", "workflow_dispatch", "refs/heads/task/other", {"inputs": {"isolated_persona_ids": "iso-alpha", "expected_bff_sha": "a" * 40, "expected_fe_sha": "b" * 40}}),
    ("blank_inputs", "workflow_dispatch", "refs/heads/dev", {"inputs": {"isolated_persona_ids": "   ", "expected_bff_sha": "", "expected_fe_sha": "  "}}),
    ("malformed_json", "workflow_dispatch", "refs/heads/dev", "{not-json"),
    ("missing_event_path", "workflow_dispatch", "refs/heads/dev", None),
])
def test_state_step_clears_ambient_inputs_and_skips_unapproved_events(tmp_path, case, event_name, ref, payload):
    recorded, stdout, stderr = _run_state_step(
        tmp_path,
        event_name=event_name,
        ref=ref,
        event_payload=payload,
        extra_env={
            "ACCEPTANCE_EXPECTED_PERSONA_IDS": "stale-persona",
            "ACCEPTANCE_BACKEND_SHA": "c" * 40,
            "ACCEPTANCE_FRONTEND_SHA": "d" * 40,
        },
    )
    assert recorded["env"] == {}, case
    assert recorded["has_event_path"] is False, case
    assert recorded["event_path"] is None, case
    assert "::add-mask::" not in stdout + stderr, case


@pytest.mark.parametrize("inputs,expected_shas", [
    ({"isolated_persona_ids": "iso-only", "expected_bff_sha": "", "expected_fe_sha": ""}, {}),
    ({"isolated_persona_ids": "iso-only", "expected_bff_sha": "a" * 40, "expected_fe_sha": ""}, {"ACCEPTANCE_BACKEND_SHA": "a" * 40}),
    ({"isolated_persona_ids": "iso-only", "expected_bff_sha": "", "expected_fe_sha": "b" * 40}, {"ACCEPTANCE_FRONTEND_SHA": "b" * 40}),
])
def test_state_step_does_not_synthesize_missing_pair_shas(tmp_path, inputs, expected_shas):
    recorded, stdout, stderr = _run_state_step(
        tmp_path,
        event_name="workflow_dispatch",
        ref="refs/heads/dev",
        event_payload={"inputs": inputs},
    )
    assert recorded["env"] == {"ACCEPTANCE_EXPECTED_PERSONA_IDS": "iso-only", **expected_shas}
    assert recorded["has_event_path"] is False
    assert recorded["event_path"] is None
    assert "::add-mask::iso-only" in stdout.splitlines()
    assert all("iso-only" not in line for line in (stdout + "\n" + stderr).splitlines() if not line.startswith("::add-mask::"))


def test_state_step_masks_multiline_persona_tokens_safely(tmp_path):
    recorded, stdout, stderr = _run_state_step(
        tmp_path,
        event_name="workflow_dispatch",
        ref="refs/heads/dev",
        event_payload={
            "inputs": {
                "isolated_persona_ids": "iso-line1\niso-line2, iso-line3",
                "expected_bff_sha": "a" * 40,
                "expected_fe_sha": "b" * 40,
            }
        },
    )
    assert recorded["env"] == {
        "ACCEPTANCE_EXPECTED_PERSONA_IDS": "iso-line1\niso-line2, iso-line3",
        "ACCEPTANCE_BACKEND_SHA": "a" * 40,
        "ACCEPTANCE_FRONTEND_SHA": "b" * 40,
    }
    assert recorded["has_event_path"] is False
    assert recorded["event_path"] is None
    non_empty = [line for line in stdout.splitlines() if line]
    assert non_empty and all(line.startswith("::add-mask::") for line in non_empty)
    assert "::add-mask::iso-line1" in non_empty
    assert "::add-mask::iso-line2, iso-line3" in non_empty
    assert "::add-mask::iso-line2" in non_empty
    assert "::add-mask::iso-line3" in non_empty
    unmasked = [line for line in (stdout + "\n" + stderr).splitlines() if not line.startswith("::add-mask::")]
    for token in ("iso-line1", "iso-line2", "iso-line3"):
        assert all(token not in line for line in unmasked)
