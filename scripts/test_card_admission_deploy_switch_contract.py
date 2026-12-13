"""Contract for CARD-ADMISSION-DEV-DEPLOY-SWITCH-20261210."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from services.research.alpha_replication import replication_controller

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
DEPLOY = (ROOT / "scripts" / "deploy_nonprod_vm.sh").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "nonprod-deploy.yml").read_text(encoding="utf-8")
EVIDENCE_FETCH = (ROOT / "scripts" / "fetch_dev_artifact_evidence.py").read_text(encoding="utf-8")
ENABLED = "ALPHA_REPLICATION_CARD_ADMISSION_ENABLED"
DEV = f"DEV_{ENABLED}"
REMOTE = f"PANTHEON_{DEV}"


def test_compose_only_replication_worker_receives_variable_with_off_default() -> None:
    holders = [name for name, svc in COMPOSE["services"].items() if ENABLED in (svc.get("environment") or {})]
    assert holders == ["alpha-replication-worker"]
    assert COMPOSE["services"]["alpha-replication-worker"]["environment"][ENABLED] == f"${{{ENABLED}:-0}}"


def test_workflow_and_script_pass_through_with_off_default() -> None:
    assert f"{DEV}: ${{{{ vars.{DEV} || 'false' }}}}" in WORKFLOW
    assert WORKFLOW.count(f"{DEV}:") == 1  # the dev deploy step only
    assert f'{DEV}="${{{DEV}:-false}}"' in DEPLOY
    assert f'{REMOTE}=$(shell_quote "${DEV}")' in DEPLOY
    assert f'  {ENABLED}="${{{REMOTE}:-false}}" \\\n' in DEPLOY
    assert f'"{REMOTE}": _env_or("{REMOTE}", "{DEV}", default="false"),' in EVIDENCE_FETCH


def test_validation_precedes_service_changes() -> None:
    validation = DEPLOY.index(f'error "{DEV} must be true or false"')
    assert validation < DEPLOY.index("\nconfigure_management_ai_dev_env\n")


def test_validation_snippet_behaviour() -> None:
    match = re.search(rf'case "\${DEV}" in.*?\nesac\n', DEPLOY, re.S)
    assert match
    snippet = 'error(){ echo "$1" >&2; exit 1; }\n' + match.group(0)

    def run(value: str) -> int:
        return subprocess.run(
            ["bash", "-c", snippet], env={DEV: value, "PATH": "/usr/bin:/bin"}, capture_output=True
        ).returncode

    assert run("true") == 0
    assert run("false") == 0
    for value in ["", "1", "0", "yes", "on", "TRUE", "false "]:
        assert run(value) != 0, value


@pytest.mark.parametrize(("passed", "expected"), [(None, False), ("false", False), ("true", True)])
def test_worker_reads_the_value_the_deploy_script_passes(passed: str | None, expected: bool) -> None:
    line = re.search(rf'^  {ENABLED}="\$\{{{REMOTE}:-false\}}" \\$', DEPLOY, re.M)
    assert line
    env = {"PATH": "/usr/bin:/bin"}
    if passed is not None:
        env[REMOTE] = passed
    command = line.group(0).rstrip("\\").strip() + f' bash -c \'printf %s "${ENABLED}"\''
    value = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=True).stdout
    assert replication_controller.card_admission_enabled({ENABLED: value}) is expected


def test_registry_read_budget_per_tick_with_switch_on() -> None:
    assert replication_controller.CARD_ADMISSION_PAGE_SIZE == 20
    assert replication_controller.CARD_ADMISSION_MAX_PAGES_PER_TICK == 3
