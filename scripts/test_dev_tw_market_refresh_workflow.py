from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "dev-tw-market-refresh.yml"


def _load_workflow() -> dict[str, Any]:
    assert WORKFLOW_PATH.exists(), f"Workflow file not found: {WORKFLOW_PATH}"
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_official_market_runs_first_and_steady_check_follows_every_refresh() -> None:
    # Run 45917069646: TAIFEX + broker delayed the 00:30Z backup's
    # official open until 00:39:29Z, past the 00:35Z last-start guard.
    steps = _load_workflow()["jobs"]["refresh"]["steps"]
    positions = {step.get("id"): i for i, step in enumerate(steps) if step.get("id")}
    execute = [i for i, step in enumerate(steps) if step.get("name", "").startswith("Execute ")]
    assert positions["plan"] + 1 == positions["refresh"]
    assert execute[0] == positions["refresh"]
    assert all(positions["refresh"] < i for i in execute[1:])
    assert all(i < positions["steady_check"] for i in execute)


def test_workflow_declares_environment_dev() -> None:
    wf = _load_workflow()
    jobs = wf.get("jobs", {})
    refresh_job = jobs.get("refresh", {})
    assert refresh_job.get("environment") == "dev", (
        "Refresh job must declare environment: dev so it accesses dev secrets and variables"
    )


def test_workflow_sources_ssh_inputs_strictly() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    wf = _load_workflow()
    refresh_job = wf.get("jobs", {}).get("refresh", {})
    refresh_steps = refresh_job.get("steps", [])

    job_env = refresh_job.get("env", {})
    assert job_env.get("DEV_DEPLOY_SSH_HOST") == "${{ vars.DEV_DEPLOY_SSH_HOST }}", (
        "DEV_DEPLOY_SSH_HOST must be declared at job level env from vars.DEV_DEPLOY_SSH_HOST"
    )
    assert job_env.get("DEV_DEPLOY_SSH_USER") == "${{ vars.NONPROD_REMOTE_USER }}", (
        "DEV_DEPLOY_SSH_USER must be declared at job level env from vars.NONPROD_REMOTE_USER"
    )

    # Check the step environment declarations
    env_vars: dict[str, str] = dict(job_env)
    for step in refresh_steps:
        if isinstance(step, dict) and "env" in step:
            env_vars.update(step["env"])

    # 1. DEV_DEPLOY_SSH_PRIVATE_KEY must come from secrets
    assert env_vars.get("DEV_DEPLOY_SSH_PRIVATE_KEY") == "${{ secrets.DEV_DEPLOY_SSH_PRIVATE_KEY }}", (
        "DEV_DEPLOY_SSH_PRIVATE_KEY must be read from environment secret secrets.DEV_DEPLOY_SSH_PRIVATE_KEY"
    )

    # 2. DEV_DEPLOY_SSH_KNOWN_HOSTS must come from vars (not secrets)
    assert env_vars.get("DEV_DEPLOY_SSH_KNOWN_HOSTS") == "${{ vars.DEV_DEPLOY_SSH_KNOWN_HOSTS }}", (
        "DEV_DEPLOY_SSH_KNOWN_HOSTS must be read from environment variable vars.DEV_DEPLOY_SSH_KNOWN_HOSTS"
    )

    # 3. DEV_DEPLOY_SSH_HOST must come from vars
    assert env_vars.get("DEV_DEPLOY_SSH_HOST") == "${{ vars.DEV_DEPLOY_SSH_HOST }}", (
        "DEV_DEPLOY_SSH_HOST must be read from environment variable vars.DEV_DEPLOY_SSH_HOST"
    )

    # 4. DEV_DEPLOY_SSH_USER must come from vars.NONPROD_REMOTE_USER
    assert env_vars.get("DEV_DEPLOY_SSH_USER") == "${{ vars.NONPROD_REMOTE_USER }}", (
        "DEV_DEPLOY_SSH_USER must be read from environment variable vars.NONPROD_REMOTE_USER"
    )

    # 5. PANTHEON_DEPLOY_WORKTREE_ROOT must come from vars.DEV_DEPLOY_WORKTREE_ROOT
    assert env_vars.get("PANTHEON_DEPLOY_WORKTREE_ROOT") == "${{ vars.DEV_DEPLOY_WORKTREE_ROOT }}", (
        "PANTHEON_DEPLOY_WORKTREE_ROOT must be read from environment variable vars.DEV_DEPLOY_WORKTREE_ROOT"
    )


def test_workflow_does_not_execute_in_dev_remote_dir() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    # Must NOT cd into DEV_REMOTE_DIR
    assert "cd '${DEV_REMOTE_DIR}'" not in content, (
        "Workflow must not cd into DEV_REMOTE_DIR on the VM; that directory is stale"
    )
    assert 'cd "${DEV_REMOTE_DIR}"' not in content
    assert "cd $DEV_REMOTE_DIR" not in content

    # The runner must invoke deploy_nonprod_vm.sh directly from runner checkout
    assert "./scripts/deploy_nonprod_vm.sh --refresh-only" in content, (
        "Runner must invoke ./scripts/deploy_nonprod_vm.sh --refresh-only directly from its own checkout"
    )


def test_workflow_runs_under_dev_environment_lease() -> None:
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "--acquire-refresh-lease" in content, (
        "Workflow must acquire the dev environment lease via --acquire-refresh-lease"
    )
    assert '--lease-cli "${CONTROLLER}/scripts/dev_environment_lease.py"' in content, (
        "Workflow must delegate lease acquisition to the pinned dev_environment_lease.py CLI"
    )
    assert "heartbeat-loop" in content, (
        "Workflow must run heartbeat-loop for the dev environment lease"
    )
    assert "run_with_dev_environment_lease.sh" in content, (
        "Execution step must be wrapped by run_with_dev_environment_lease.sh"
    )
    assert re.search(r"dev_environment_lease\.py[\"']?\s+release", content), (
        "Workflow must release the lease on completion"
    )


def test_workflow_uploads_outcome_artifact() -> None:
    wf = _load_workflow()
    refresh_steps = wf.get("jobs", {}).get("refresh", {}).get("steps", [])
    upload_step = next(
        (s for s in refresh_steps if isinstance(s, dict) and "upload-artifact" in s.get("uses", "")),
        None,
    )
    assert upload_step is not None, "Workflow must upload the refresh outcome JSON as an artifact"
    with_opts = upload_step.get("with", {})
    assert "tw-refresh-outcome.json" in with_opts.get("path", "")


def test_workflow_schedule_multiple_times_per_trading_day() -> None:
    wf = _load_workflow()
    on = wf.get("on") or wf.get(True)
    schedule = on.get("schedule", [])
    cron_exprs = [item.get("cron") for item in schedule if isinstance(item, dict)]
    assert len(cron_exprs) > 1, f"Workflow must be scheduled more than once per trading day, got: {cron_exprs}"
    assert "0 7 * * 1-5" in cron_exprs, f"Expected primary cron '0 7 * * 1-5' in {cron_exprs}"
    for cron in cron_exprs:
        assert cron.endswith("1-5"), f"Schedule must target trading days (1-5): {cron}"


DEPLOY_SCRIPT = ROOT / "scripts" / "deploy_nonprod_vm.sh"
REFRESH_CALL = 'execute_bounded_source_refresh_entrypoint "${FORCE_REFRESH:-false}" "${REFRESH_OUTPUT_PATH:-}"'


def _run_refresh_payload(tmp_path: Path, remote_dir: Path | None) -> subprocess.CompletedProcess[str]:
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    payload = script.split("run_remote_payload <<'REMOTE'\n", 1)[1].split("\nREMOTE\n", 1)[0]
    assert REFRESH_CALL in payload
    payload = payload.replace(REFRESH_CALL, 'echo "REFRESH_ENTRYPOINT cwd=$(pwd -P) force=${FORCE_REFRESH}"')
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PANTHEON_DEPLOY_ENV": "dev",
        "PANTHEON_DEPLOY_COMPONENT": "refresh-only",
        "FORCE_REFRESH": "false",
        "REFRESH_OUTPUT_PATH": "",
    }
    if remote_dir is not None:
        env["PANTHEON_REMOTE_DIR"] = str(remote_dir)
    return subprocess.run(
        ["bash", "-s"], input=payload, env=env, cwd=home, text=True, capture_output=True, check=False
    )


def test_refresh_only_payload_reaches_entrypoint_in_managed_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "managed" / "dev-root"
    worktree.mkdir(parents=True)
    (worktree / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    result = _run_refresh_payload(tmp_path, worktree)
    assert result.returncode == 0, result.stderr
    assert f"REFRESH_ENTRYPOINT cwd={worktree.resolve()} force=false" in result.stdout


def test_refresh_only_payload_fails_closed_without_managed_worktree(tmp_path: Path) -> None:
    for remote_dir in (None, tmp_path / "missing" / "dev-root"):
        result = _run_refresh_payload(tmp_path, remote_dir)
        assert result.returncode != 0
        assert "no managed deploy worktree containing docker-compose.yml" in result.stdout + result.stderr
        assert "REFRESH_ENTRYPOINT" not in result.stdout


STUB_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "${DOCKER_LOG}"
case "$*" in
  *"ps -q source-ingest"*) echo steady-api ;;
  *"images -q"*) echo "${COMPOSE_IMAGE_ID#sha256:}" ;;
  *"inspect --format {{.Image}}"*) echo "${IMAGE_ID}" ;;
  *"ps --status running -q source-ingest-scheduler") echo "${STEADY_SCHEDULER_ID}" ;;
  *"ps --status running -q source-ingest-agora-projector") echo "${STEADY_PROJECTOR_ID}" ;;
  *"inspect --format {{json .Config.Env}} ${STEADY_SCHEDULER_ID}")
    if [ -n "${NO_DEPLOY_VALUES:-}" ]; then echo '["A=1"]'; else echo "${STEADY_SCHEDULER_ENV}"; fi ;;
  *"inspect --format {{json .Config.Env}} ${STEADY_PROJECTOR_ID}") echo "${STEADY_PROJECTOR_ENV}" ;;
  *"inspect --format {{json .Config.Env}} steady-api") echo '["PANTHEON_EXTERNAL_EGRESS=deny"]' ;;
  *"inspect --format {{.Id}} pantheon-source-ingest-agora-projector:latest") echo "${PROJECTOR_IMAGE_ID}" ;;
  *"inspect --format {{index .Config.Labels \\"org.opencontainers.image.revision\\"}} ${PROJECTOR_IMAGE_ID}") echo "${PROJECTOR_REVISION}" ;;
  "ps -a -q --filter name=^pantheon-bounded-refresh-source-ingest-scheduler"*) echo bounded-scheduler ;;
  "ps -a -q --filter name=^pantheon-bounded-refresh-source-ingest-agora-projector"*) echo bounded-projector ;;
  *"inspect --format {{.State.Status}}"*) echo exited ;;
  *"inspect --format {{.State.ExitCode}} bounded-scheduler") echo 0 ;;
  *"inspect --format {{.State.ExitCode}} bounded-projector") echo "${BOUNDED_EXIT_CODE:-0}" ;;
  *" run -d "*)
    echo "run-env tenant=${PANTHEON_TENANT_ID} env=${PANTHEON_ENV} sha=${GIT_SHA}" >> "${DOCKER_LOG}" ;;
  "logs --tail 200 "*) echo 'bounded fixture log' ;;
  "stop "*|"start "*|"rm -f "*|*" build source-ingest-agora-projector") ;;
  *) echo "unexpected Docker fixture command: $*" >&2; exit 1 ;;
esac
"""


def _run_refresh_entrypoint(tmp_path: Path, symbols: str, exit_code: str, extra_env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    names = (
        "redact_bounded_refresh_log",
        "dump_bounded_refresh_container_logs",
        "wait_for_bounded_source_refresh_service",
        "prepare_bounded_source_refresh_dataset",
        "source_ingest_family_services",
        "remove_source_ingest_compose_leftovers",
        "verify_source_ingest_container_counts",
        "execute_bounded_source_refresh_entrypoint",
    )
    functions = []
    for name in names:
        # A Python heredoc can contain an unindented closing brace, so delimit
        # shell helpers by the next shell function rather than the first brace.
        match = re.search(rf"^{name}\(\) \{{\n.*?(?=^\w+\(\) \{{|\Z)", script, re.S | re.M)
        assert match, name
        functions.append(match.group(0))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(STUB_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    out = tmp_path / "out.json"
    harness = "\n".join(
        [
            "set -uo pipefail",
            "info() { echo \"$*\"; }",
            "error() { LAST_REMOTE_DEPLOY_ERROR=\"$*\"; echo \"ERROR: $*\" >&2; exit 1; }",
            "sleep() { :; }",
            "curl_with_retry() { [[ -n \"${CURL_RETRY_LOG:-}\" ]] && echo \"$*\" >> \"${CURL_RETRY_LOG}\"; return \"${CURL_RETRY_RC:-0}\"; }",
            "check_taiwan_refresh_preflight() { echo '{\"status\": \"proceed\"}'; }",
            "validate_source_refresh_profile() { :; }",
            f"resolve_bounded_source_refresh_active_symbols() {{ export SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS='{symbols}'; }}",
            "verify_bounded_source_refresh_readback() { :; }",
            # These cases exercise container lifecycle, not HTTP/DLQ recovery.
            "recover_bounded_source_refresh_dlq() { :; }",
            "manage_source_ingest_refresh_runtime() { echo \"manage $2\" >> \"${DOCKER_LOG}\"; }",
            *functions,
            f"execute_bounded_source_refresh_entrypoint true {out}",
        ]
    )
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DOCKER_LOG": str(log),
        "IMAGE_ID": "sha256:" + "a" * 64,
        "COMPOSE_IMAGE_ID": "sha256:" + "a" * 64,
        "PROJECTOR_IMAGE_ID": "sha256:" + "b" * 64,
        "PROJECTOR_REVISION": "abc123",
        "STEADY_SCHEDULER_ID": "steady-scheduler",
        "STEADY_PROJECTOR_ID": "steady-projector",
        "STEADY_SCHEDULER_ENV": json.dumps([
            "PANTHEON_TENANT_ID=tenant-dev", "PANTHEON_ENV=dev", "GIT_SHA=abc123",
            "SOURCE_INGEST_CONTROLLER_STATE_PATH=/data/source-ingest/controller_state.json",
        ]),
        "STEADY_PROJECTOR_ENV": json.dumps([
            "PANTHEON_TENANT_ID=tenant-dev", "PANTHEON_ENV=dev", "GIT_SHA=abc123",
            "SOURCE_INGEST_AGORA_PROJECTOR_STATE_PATH=/data/source-ingest/agora_projector_state.json",
        ]),
        "BOUNDED_EXIT_CODE": exit_code,
        **(extra_env or {}),
    }
    result = subprocess.run(["bash", "-c", harness], env=env, cwd=tmp_path, text=True, capture_output=True, check=False, timeout=20)
    assert "command not found" not in result.stderr, result.stderr
    assert "unexpected Docker fixture command" not in result.stderr, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls, out


def _steady_service_mutations(calls: list[str]) -> list[str]:
    steady = ("source-ingest-scheduler", "source-ingest-agora-projector")
    return [
        call
        for call in calls
        if any(re.search(rf"(^| ){verb}( |$)", call) for verb in ("up", "rm", "restart"))
        and any(re.search(rf"(^| ){service}( |$)", call) for service in steady)
    ]


def test_refresh_skips_without_touching_containers_when_no_taiwan_symbols(tmp_path: Path) -> None:
    result, calls, out = _run_refresh_entrypoint(tmp_path, "", "0")
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "status": "skipped", "reason": "no_active_taiwan_symbols",
        "connector_id": "tw-twse-tpex-official-market", "log": "",
    }
    assert calls == []


@pytest.mark.parametrize("exit_code,expected_rc", [("0", 0), ("1", 1)])
def test_refresh_never_replaces_steady_scheduler_or_projector(tmp_path: Path, exit_code: str, expected_rc: int) -> None:
    result, calls, out = _run_refresh_entrypoint(tmp_path, "0050.TW", exit_code)
    assert result.returncode == expected_rc, result.stderr
    assert _steady_service_mutations(calls) == []
    runs = [call for call in calls if " run -d " in call]
    assert len(runs) == 2
    assert all("--name pantheon-bounded-refresh-" in call for call in runs)
    assert calls.count("run-env tenant=tenant-dev env=dev sha=abc123") == 2
    assert not any("ps -a -q source-ingest-" in call for call in calls)
    assert "manage restore" in calls
    assert any(call.startswith("rm -f pantheon-bounded-refresh-") for call in calls)
    outcome = json.loads(out.read_text())
    assert outcome["status"] == ("completed" if expected_rc == 0 else "failed")
    assert outcome["log"] == ("" if expected_rc == 0 else "bounded fixture log")


@pytest.mark.parametrize("exit_code", ["0", "1"])
def test_refresh_pauses_and_restarts_same_steady_containers_with_own_state(tmp_path: Path, exit_code: str) -> None:
    result, calls, _ = _run_refresh_entrypoint(tmp_path, "0050.TW", exit_code)
    assert result.returncode == int(exit_code), result.stderr
    stop = calls.index("stop steady-scheduler steady-projector")
    assert calls.index("start steady-scheduler steady-projector") > max(
        i for i, call in enumerate(calls) if " run -d " in call
    ) > stop
    assert not any("rm" in call.split() and "steady-" in call for call in calls)
    runs = [call for call in calls if " run -d " in call]
    assert len(runs) == 2
    assert all("SOURCE_INGEST_CONTROLLER_ALIVE_PATH=/data/source-ingest/bounded-refresh/controller_alive" in c for c in runs)
    # Since DEV-TW-REFRESH-AUTHORITATIVE-STATE-20261008 the bounded writer must
    # share the API/steady journal; only liveness is isolated. An override to a
    # separate state file leaves authoritative readback stale.
    assert not any("SOURCE_INGEST_CONTROLLER_STATE_PATH=" in c for c in runs)
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    for service in ("source-ingest", "source-ingest-scheduler"):
        assert services[service]["environment"]["SOURCE_INGEST_CONTROLLER_STATE_PATH"] == "/data/source-ingest/controller_state.json"
        assert "source-ingest-data:/data/source-ingest" in services[service]["volumes"]


def test_refresh_fails_closed_without_steady_deploy_values(tmp_path: Path) -> None:
    baseline = tmp_path / "valid"
    baseline.mkdir()
    sibling_env = {
        "STEADY_SCHEDULER_ENV": json.dumps([
            "PANTHEON_TENANT_ID=tenant-sibling", "PANTHEON_ENV=dev", "GIT_SHA=sibling123",
        ]),
        "PROJECTOR_REVISION": "sibling123",
    }
    valid, valid_calls, _ = _run_refresh_entrypoint(baseline, "0050.TW", "0", sibling_env)
    assert valid.returncode == 0, valid.stderr
    assert valid_calls.count("run-env tenant=tenant-sibling env=dev sha=sibling123") == 2
    assert "start steady-scheduler steady-projector" in valid_calls

    missing = tmp_path / "missing"
    missing.mkdir()
    result, calls, out = _run_refresh_entrypoint(missing, "0050.TW", "0", {**sibling_env, "NO_DEPLOY_VALUES": "1"})
    assert result.returncode != 0
    assert "missing deploy-time value PANTHEON_TENANT_ID" in result.stderr
    assert "steady_scheduler_deploy_values_missing" in result.stderr
    assert "inspect --format {{json .Config.Env}} steady-scheduler" in calls
    assert json.loads(out.read_text())["status"] == "failed"
    assert not any(
        " run -d " in call or " build " in call or call.startswith(("stop ", "start ", "rm ", "manage "))
        for call in calls
    )


def test_chip_workflow_executes_every_profile_under_lease_and_preserves_failures(tmp_path):
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    wf = _load_workflow()
    assert wf['jobs']['refresh']['timeout-minutes'] == 210
    step = next(s for s in wf['jobs']['refresh']['steps'] if s.get('id') == 'chip_refresh')
    assert step['timeout-minutes'] == 90
    assert step['env']['SOURCE_INGEST_MAX_RECORDS'] == 500
    assert step['env']['SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS'] == 300
    assert step['continue-on-error'] is True  # a failed profile must not skip later steps
    assert step['run'].count('run_with_dev_environment_lease.sh') == 1
    wrapper = tmp_path / '.lease-controller/scripts/run_with_dev_environment_lease.sh'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('''#!/usr/bin/env bash
if [[ -f "${GUARD_FAILED:-}" ]]; then
  echo "lease heartbeat already quarantined" >&2
  exit 75
fi
printf '%s %s\\n' "$1" "$2" >> "${GUARD_CALLS}"
"$@"
rc=$?
if (( rc != 0 )) && [[ -n "${GUARD_FAILED:-}" ]]; then
  touch "${GUARD_FAILED}"
fi
exit "${rc}"
''')
    wrapper.chmod(0o755)
    deploy = tmp_path / 'scripts/deploy_nonprod_vm.sh'
    deploy.parent.mkdir()
    deploy.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
# One failure cannot suppress the remaining datasets' recorded outcomes.
code = 1 if 'tw-official-twse-margin-balances' in args else 0
with open(args[args.index('--output') + 1], 'w') as stream:
    json.dump({'status': 'failed' if code else 'completed', 'reason': 'fixture'}, stream)
sys.exit(code)
''')
    deploy.chmod(0o755)
    guard_calls = tmp_path / 'guard_calls'
    guard_failed = tmp_path / 'guard_failed'
    proc = subprocess.run(['bash', '-e', '-c', step['run']], cwd=tmp_path,
                          env={**os.environ, 'RUNNER_TEMP': str(tmp_path), 'FORCE_REFRESH': 'true',
                               'CALLS': str(tmp_path / 'calls'), 'GUARD_CALLS': str(guard_calls),
                               'GUARD_FAILED': str(guard_failed)}, text=True, capture_output=True, timeout=20)
    assert proc.returncode == 1, proc.stderr
    assert not guard_failed.exists(), 'guarded command must exit 0 so the guard does not quarantine the lease'
    assert guard_calls.read_text().splitlines() == ['bash -c']
    assert 'tw-official-twse-margin-balances exit 1' in (tmp_path / 'chip-refresh-failed-profiles.txt').read_text()
    calls = [json.loads(l) for l in (tmp_path / 'calls').read_text().splitlines()]
    chip_profiles = {k: v for k, v in TW_CHIP_REFRESH_PROFILES.items() if v['base'] != 'tw-finmind-fundamentals'}
    assert len(calls) == len(chip_profiles) == 8  # + TWSE and TPEx industry classification
    for call in calls:
        cid = call[call.index('--connector-id') + 1]
        assert call[call.index('--dataset') + 1] == chip_profiles[cid]['dataset']
        assert '--force' in call and '--refresh-only' in call
        assert (tmp_path / f'{cid}-refresh-outcome.json').is_file()
    assert "30 10" in step['if'] and "30 12" in step['if']


def test_workflow_requests_taifex_tx_daily_once_and_publishes_its_outcome():
    workflow = _load_workflow()
    step = next(s for s in workflow['jobs']['refresh']['steps'] if s.get('id') == 'chip_refresh')
    lines = [ln.split() for ln in re.split(r"<<'?PROFILES'?\n", step['run'], maxsplit=1)[1].split('\nPROFILES')[0].splitlines() if ln.strip()]
    assert [ln for ln in lines if ln[1] == 'taifex_tx_daily'] == [
        ['tw-taifex-tx-daily', 'taifex_tx_daily', 'openapi.taifex.com.tw,www.taifex.com.tw']
    ]
    upload = next(s for s in workflow['jobs']['refresh']['steps'] if s.get('name') == 'Upload refresh outcome artifact')
    assert 'tw-taifex-tx-daily-refresh-outcome.json' in upload['with']['path']



def test_workflow_requests_each_finmind_fundamental_dataset_once_after_publication_with_the_secret():
    workflow = _load_workflow()
    steps = workflow['jobs']['refresh']['steps']
    step = next(s for s in steps if s.get('id') == 'finmind_fundamentals_refresh')
    block = step['run'].split("PROFILES='", 1)[1].split("'\n", 1)[0]
    lines = [ln.split() for ln in block.splitlines() if ln.strip()]
    assert lines == [
        ['tw-finmind-monthly-revenue', 'tw_monthly_revenue', 'api.finmindtrade.com'],
        ['tw-finmind-quarterly-statements', 'tw_financial_statement', 'api.finmindtrade.com'],
        ['tw-finmind-valuation', 'tw_valuation_bwibbu', 'api.finmindtrade.com'],
    ]
    # FinMind publishes after the close: never on the early crons; the credential is the dev environment secret.
    assert "'0 7 * * 1-5'" in step['if'] and "'0 8 * * 1-5'" in step['if'] and '!=' in step['if']
    assert step['env']['FINMIND_API_TOKEN'] == '${{ secrets.FINMIND_API_TOKEN }}'
    assert int(step['env']['SOURCE_INGEST_MAX_RECORDS']) <= 500
    assert 'missing_credential' in step['run']
    upload = next(s for s in steps if s.get('name') == 'Upload refresh outcome artifact')
    for cid in ('tw-finmind-monthly-revenue', 'tw-finmind-quarterly-statements', 'tw-finmind-valuation'):
        assert f'{cid}-refresh-outcome.json' in upload['with']['path']
    # the early-cron chip profiles are unchanged: FinMind fundamentals are not among them
    chip = next(s for s in steps if s.get('id') == 'chip_refresh')
    assert 'tw-finmind' not in chip['run']


def test_refresh_entrypoint_waits_for_readyz_36x5_before_preflight_and_fails_closed(tmp_path: Path) -> None:
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    retry_log = ok_dir / "curl_retry.log"
    result, calls, _ = _run_refresh_entrypoint(
        ok_dir, "2330.TW", "0", {"CURL_RETRY_LOG": str(retry_log)}
    )
    assert result.returncode == 0, result.stderr
    assert retry_log.read_text(encoding="utf-8").splitlines() == [
        "http://127.0.0.1:18097/readyz 36 5 --max-time 5 --connect-timeout 5"
    ]
    assert "manage bounded" in calls and "manage restore" in calls

    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    fail_retry_log = fail_dir / "curl_retry.log"
    failed, fail_calls, fail_out = _run_refresh_entrypoint(
        fail_dir, "2330.TW", "0", {"CURL_RETRY_LOG": str(fail_retry_log), "CURL_RETRY_RC": "1"}
    )
    assert failed.returncode != 0
    assert "source-ingest /readyz did not become ready before bounded refresh preflight" in failed.stderr
    assert fail_calls == []
    outcome = json.loads(fail_out.read_text(encoding="utf-8"))
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "source-ingest /readyz did not become ready before bounded refresh preflight"


def test_non_blocking_taifex_and_finmind_steps_stay_exit_safe_under_lease(tmp_path: Path) -> None:
    steps = {s.get("id"): s for s in _load_workflow()["jobs"]["refresh"]["steps"] if s.get("id")}
    wrapper = tmp_path / ".lease-controller/scripts/run_with_dev_environment_lease.sh"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(
        """#!/usr/bin/env bash
if [[ -f "${GUARD_FAILED:-}" ]]; then
  echo "lease heartbeat already quarantined" >&2
  exit 75
fi
printf '%s %s\\n' "$1" "$2" >> "${GUARD_CALLS}"
"$@"
rc=$?
if (( rc != 0 )) && [[ -n "${GUARD_FAILED:-}" ]]; then
  touch "${GUARD_FAILED}"
fi
exit "${rc}"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    deploy = tmp_path / "scripts/deploy_nonprod_vm.sh"
    deploy.parent.mkdir(parents=True)
    deploy.write_text(
        """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")
out_path = args[args.index("--output") + 1]
with open(out_path, "w", encoding="utf-8") as stream:
    json.dump({"status": "failed", "reason": "simulated_nonblocking_failure", "log": "redacted log"}, stream)
sys.exit(1)
""",
        encoding="utf-8",
    )
    deploy.chmod(0o755)
    _install_fixed_clock_summary_shim(tmp_path / "scripts", "2026-12-01T11:30:00Z")
    guard_calls = tmp_path / "guard_calls"
    guard_failed = tmp_path / "guard_failed"
    calls_file = tmp_path / "calls"
    taifex_out = tmp_path / "taifex-ssf-refresh-outcome.json"
    finmind_out = tmp_path / "finmind-broker-refresh-outcome.json"

    base_env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "FORCE_REFRESH": "true",
        "CALLS": str(calls_file),
        "GUARD_CALLS": str(guard_calls),
        "GUARD_FAILED": str(guard_failed),
    }
    taifex_proc = subprocess.run(
        ["bash", "-e", "-c", steps["taifex_refresh"]["run"]],
        cwd=tmp_path,
        env={**base_env, "REFRESH_OUTPUT_PATH": str(taifex_out)},
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert taifex_proc.returncode == 0, taifex_proc.stderr
    assert not guard_failed.exists(), "Non-blocking TAIFEX failure must not quarantine the lease heartbeat"
    taifex_payload = json.loads(taifex_out.read_text(encoding="utf-8"))
    assert taifex_payload["status"] == "failed"
    assert taifex_payload["reason"] == "simulated_nonblocking_failure"

    finmind_proc = subprocess.run(
        ["bash", "-e", "-c", steps["finmind_refresh"]["run"]],
        cwd=tmp_path,
        env={**base_env, "REFRESH_OUTPUT_PATH": str(finmind_out), "FINMIND_API_TOKEN": "secret-token"},
        text=True,
        capture_output=True,
        timeout=20,
    )
    assert finmind_proc.returncode == 0, finmind_proc.stderr
    assert not guard_failed.exists(), "Non-blocking FinMind failure must not quarantine the lease heartbeat"
    assert guard_calls.read_text(encoding="utf-8").splitlines() == ["bash -c", "bash -c"]
    recorded_calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
    assert len(recorded_calls) == 2
    assert "--non-blocking" in recorded_calls[0] and "--force" in recorded_calls[0]
    assert "--non-blocking" in recorded_calls[1] and "--force" in recorded_calls[1]



# --- TW-REFRESH-STEADY-RESTORE-ON-INTERRUPT-20261118 -------------------------


def _steps() -> list[dict[str, Any]]:
    return _load_workflow()["jobs"]["refresh"]["steps"]


def _step(name_part: str) -> dict[str, Any]:
    return next(s for s in _steps() if name_part in s.get("name", ""))


def test_steady_check_step_runs_after_refresh_steps_and_before_upload_and_release() -> None:
    names = [s.get("name", "") for s in _steps()]
    check = next(i for i, n in enumerate(names) if "steady source-ingest posture" in n)
    for refresh in ("Taiwan chip refresh", "FinMind fundamentals refresh", "bounded Taiwan market refresh"):
        assert names.index(next(n for n in names if refresh in n)) < check
    assert check < next(i for i, n in enumerate(names) if "Upload refresh outcome" in n)
    assert check < next(i for i, n in enumerate(names) if "Stop heartbeat" in n)
    # always() is what makes a step run after failure, timeout and cancellation.
    assert _step("steady source-ingest posture")["if"] == "${{ always() && steps.lease.outcome == 'success' }}"
    assert "always()" in _step("Upload refresh outcome")["if"]
    assert "cancelled" not in _step("Upload refresh outcome")["if"]


def test_chip_step_budget_covers_every_profile_at_measured_time() -> None:
    chip = _step("Taiwan chip refresh")
    profiles = [ln for ln in chip["run"].splitlines() if ln.startswith("tw-") or ln.strip().startswith("tw-")]
    assert len(profiles) == 8  # six chip profiles + TWSE/TPEx industry classification (a noop on an already collected day)
    per_profile_minutes = 9.5  # measured in run 44273374890
    assert chip["timeout-minutes"] >= len(profiles) * per_profile_minutes
    assert "timeout --kill-after=60 900 ./scripts/deploy_nonprod_vm.sh" in chip["run"]
    job = _load_workflow()["jobs"]["refresh"]
    assert job["timeout-minutes"] > chip["timeout-minutes"] + 15 + 10


def _run_check_step(tmp_path: Path, deploy_body: str, existing_outcome: str | None) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run the real step script in the job checkout layout against fake scripts."""
    step = _step("steady source-ingest posture")
    (tmp_path / ".lease-controller" / "scripts").mkdir(parents=True)
    wrapper = tmp_path / ".lease-controller" / "scripts" / "run_with_dev_environment_lease.sh"
    wrapper.write_text('#!/usr/bin/env bash\nexec "$@"\n', encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    deploy = tmp_path / "scripts" / "deploy_nonprod_vm.sh"
    deploy.write_text("#!/usr/bin/env bash\n" + deploy_body, encoding="utf-8")
    for f in (wrapper, deploy):
        f.chmod(0o755)
    runner_temp = tmp_path / "temp"
    runner_temp.mkdir()
    outcome = runner_temp / "tw-refresh-outcome.json"
    if existing_outcome is not None:
        outcome.write_text(existing_outcome, encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "STEADY_CHECK_OUTPUT_PATH": str(runner_temp / "steady-restore-check.json"),
        "REFRESH_OUTCOME_PATH": str(outcome),
    }
    proc = subprocess.run(["bash", "--noprofile", "--norc", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    return proc, json.loads(outcome.read_text(encoding="utf-8"))


WRITE = 'out=""; while [[ $# -gt 0 ]]; do [[ "$1" == --output ]] && out="$2"; shift; done\n'


def test_steady_check_step_passes_and_records_probe_when_healthy(tmp_path: Path) -> None:
    body = WRITE + 'echo \'{"mode":"collector_steady_pull","reason":"","status":"healthy"}\' > "$out"\n'
    proc, outcome = _run_check_step(tmp_path, body, '{"status":"failed","reason":"timeout"}')
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert outcome["steady_restore_check"] == {"reason": "", "status": "healthy"}
    assert outcome["status"] == "failed"  # existing fields preserved


def test_steady_check_step_fails_with_named_reason_after_restore(tmp_path: Path) -> None:
    body = WRITE + 'echo \'{"mode":"collector_steady_pull","reason":"source-ingest_not_running","status":"restored"}\' > "$out"\n'
    proc, outcome = _run_check_step(tmp_path, body, None)
    assert proc.returncode == 1
    assert "::error::steady_restore_check_restored: source-ingest_not_running" in proc.stdout
    assert outcome["steady_restore_check"] == {"reason": "source-ingest_not_running", "status": "restored"}


def test_steady_check_step_fails_closed_when_transport_produces_nothing(tmp_path: Path) -> None:
    proc, outcome = _run_check_step(tmp_path, "exit 255\n", "not json")
    assert proc.returncode == 1
    assert outcome["steady_restore_check"] == {"reason": "steady_check_transport_exit_255", "status": "failed"}


# --- non-blocking step failure visibility (TW-REFRESH-NON-BLOCKING-STEP-FAILURE-VISIBLE-20261118) ---

import importlib.util
import sys as _sys

_SUMMARY_PATH = ROOT / "scripts" / "tw_refresh_outcome_summary.py"
_spec = importlib.util.spec_from_file_location("tw_refresh_outcome_summary", _SUMMARY_PATH)
summary_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(summary_mod)

_FUNDAMENTALS = ("tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements", "tw-finmind-valuation")
_CHIPS = (
    "tw-official-twse-margin-balances", "tw-official-tpex-margin-balances", "tw-official-tpex-institutional-flow",
    "tw-official-twse-industry-classification", "tw-official-tpex-industry-classification",
    "tw-taifex-institutional-positions", "tw-taifex-put-call", "tw-taifex-tx-daily",
)


def _write(d: Path, name: str, **payload: Any) -> None:
    (d / name).write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")


def _real_run(d: Path, overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, str]:
    """Write outcome files shaped like a healthy full run; return all step outcomes."""
    overrides = overrides or {}
    files = {"taifex-ssf-refresh-outcome.json": "tw-taifex-futures-options-chip", "finmind-broker-refresh-outcome.json": "tw-finmind-broker-daily-report"}
    files.update({f"{c}-refresh-outcome.json": c for c in _CHIPS + _FUNDAMENTALS})
    for fname, connector in files.items():
        payload = {"connector_id": connector, "log": "", "reason": "refreshed", "status": "completed"}
        payload.update(overrides.get(connector, {}))
        _write(d, fname, **payload)
    _write(d, "tw-refresh-outcome.json", status="completed", reason="refreshed",
           steady_restore_check={"reason": "", "status": "healthy"})
    return {k: "success" for k in ("taifex_refresh", "finmind_refresh", "refresh", "chip_refresh", "finmind_fundamentals_refresh", "steady_check")}


def _run_summary(tmp_path: Path, steps: dict[str, str]) -> tuple[int, str, str]:
    summary = tmp_path / "summary.md"
    args = ["--outcomes-dir", str(tmp_path), "--summary-file", str(summary)]
    for k, v in steps.items():
        args += ["--step", f"{k}={v}"]
    proc = subprocess.run([_sys.executable, str(_SUMMARY_PATH), *args], capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout, summary.read_text(encoding="utf-8")


def test_summary_all_passing_run_stays_green(tmp_path: Path) -> None:
    steps = _real_run(tmp_path)
    rc, out, table = _run_summary(tmp_path, steps)
    assert rc == 0, out
    assert "tw-finmind-valuation" in table and "steady_restore_check" in table
    assert "FAILED" not in table


def test_summary_failed_fundamentals_step_fails_run_and_names_it(tmp_path: Path) -> None:
    steps = _real_run(tmp_path, {c: {"status": "failed", "reason": "exit_1"} for c in _FUNDAMENTALS})
    steps["finmind_fundamentals_refresh"] = "failure"
    rc, out, table = _run_summary(tmp_path, steps)
    assert rc == 1
    assert "Execute bounded FinMind fundamentals refresh" in out
    for c in _FUNDAMENTALS:
        assert c in out and c in table


def test_summary_failed_step_outcome_alone_fails_run(tmp_path: Path) -> None:
    steps = _real_run(tmp_path)
    steps["finmind_fundamentals_refresh"] = "failure"
    rc, out, _ = _run_summary(tmp_path, steps)
    assert rc == 1 and "FinMind fundamentals refresh" in out


def test_summary_not_yet_published_missing_credential_and_skipped_do_not_fail(tmp_path: Path) -> None:
    steps = _real_run(tmp_path, {
        "tw-taifex-tx-daily": {"status": "not_yet_published", "reason": "not_yet_published"},
        "tw-finmind-valuation": {"status": "skipped", "reason": "missing_credential"},
        "tw-finmind-broker-daily-report": {"status": "noop", "reason": "already_fresh"},
    })
    rc, out, _ = _run_summary(tmp_path, steps)
    assert rc == 0, out


def test_summary_unknown_or_missing_status_fails_run(tmp_path: Path) -> None:
    steps = _real_run(tmp_path, {"tw-taifex-put-call": {"status": "weird"}})
    rc, out, _ = _run_summary(tmp_path, steps)
    assert rc == 1 and "tw-taifex-put-call" in out
    (tmp_path / "tw-taifex-tx-daily-refresh-outcome.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "tw-finmind-valuation-refresh-outcome.json").unlink()
    rc, out, _ = _run_summary(tmp_path, _real_run_steps_only())
    assert rc == 1 and "tw-taifex-tx-daily" in out and "tw-finmind-valuation" in out


def _real_run_steps_only() -> dict[str, str]:
    return {k: "success" for k in ("taifex_refresh", "finmind_refresh", "refresh", "chip_refresh", "finmind_fundamentals_refresh", "steady_check")}


def test_summary_failing_steady_restore_check_fails_run(tmp_path: Path) -> None:
    steps = _real_run(tmp_path)
    _write(tmp_path, "tw-refresh-outcome.json", status="completed", steady_restore_check={"reason": "scheduler_mode_x", "status": "failed"})
    rc, out, _ = _run_summary(tmp_path, steps)
    assert rc == 1 and "steady_restore_check" in out


def test_summary_schedule_skipped_steps_do_not_fail(tmp_path: Path) -> None:
    # 07:00/08:00 UTC cron: broker and fundamentals skipped, no files for them.
    _write(tmp_path, "tw-refresh-outcome.json", status="completed", steady_restore_check={"reason": "", "status": "healthy"})
    steps = {"taifex_refresh": "skipped", "finmind_refresh": "skipped", "refresh": "success", "chip_refresh": "skipped",
             "finmind_fundamentals_refresh": "skipped", "steady_check": "success"}
    rc, out, _ = _run_summary(tmp_path, steps)
    assert rc == 0, out


def test_summary_step_is_last_always_and_keeps_continue_on_error() -> None:
    steps = _steps()
    final = steps[-1]
    assert "Summarize refresh outcomes" in final["name"]
    expected_if = "${{ always() && (steps.lease.outcome == 'success' || steps.lease.outcome == 'failure') }}"
    assert final["if"] == expected_if
    assert "tw_refresh_outcome_summary.py" in final["run"]
    assert final["env"]["LEASE_OUTCOME"] == "${{ steps.lease.outcome }}"
    assert "ssh" not in final["run"].lower() and "deploy_nonprod_vm" not in final["run"]
    for name in ("TAIFEX contract refresh", "FinMind broker branch refresh", "FinMind fundamentals refresh"):
        assert _step(name)["continue-on-error"] is True
    upload = next(i for i, s in enumerate(steps) if "Upload refresh outcome" in s.get("name", ""))
    assert steps[upload]["if"] == expected_if
    assert upload < len(steps) - 1
    for step_id in ("heartbeat", "plan", "rearm", "steady_check"):
        assert _step_by_id(step_id)["if"].endswith("steps.lease.outcome == 'success' }}")
    assert _step("Stop heartbeat and release lease")["if"] == "${{ always() && steps.lease.outcome == 'success' }}"
    for step in steps:
        if str(step.get("name", "")).startswith("Execute "):
            cond = str(step.get("if") or "")
            assert "always()" not in cond and "failure()" not in cond


def _step_by_id(step_id: str) -> dict[str, Any]:
    return next(s for s in _steps() if s.get("id") == step_id)


# --- TW-REFRESH-STEADY-CHECK-AFTER-LEASE-QUARANTINE-20261119 -----------------
# Reproduces run 44421268724: one chip profile fails its readback, the lease guard
# records guarded_command_failed + stops the heartbeat, and every later guarded
# command is refused with exit 75.

_QUARANTINING_WRAPPER = """#!/usr/bin/env bash
if [[ -e "${GUARD_FAILURE_FILE}" ]]; then
  echo "[dev-environment-lease-guard] ERROR: lease heartbeat is not healthy before command start" >&2
  exit 75
fi
printf '%s\\n' "$*" >> "${GUARD_CALLS}"
"$@"; rc=$?
if (( rc != 0 )); then echo '{"status":"guarded_command_failed"}' > "${GUARD_FAILURE_FILE}"; exit 75; fi
exit 0
"""


def _layout(tmp_path: Path, deploy_py: str) -> dict[str, str]:
    wrapper = tmp_path / ".lease-controller/scripts/run_with_dev_environment_lease.sh"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(_QUARANTINING_WRAPPER)
    deploy = tmp_path / "scripts/deploy_nonprod_vm.sh"
    deploy.parent.mkdir()
    deploy.write_text("#!/usr/bin/env python3\n" + deploy_py)
    for f in (wrapper, deploy):
        f.chmod(0o755)
    (tmp_path / "temp").mkdir()
    return {**os.environ, "RUNNER_TEMP": str(tmp_path / "temp"), "FORCE_REFRESH": "false",
            "GUARD_FAILURE_FILE": str(tmp_path / "heartbeat-failure.json"), "GUARD_CALLS": str(tmp_path / "guard_calls"),
            "CALLS": str(tmp_path / "calls")}


_DEPLOY_FAIL_FIRST = """import json, os, sys
a = sys.argv[1:]
open(os.environ['CALLS'], 'a').write(a[a.index('--connector-id') + 1] + '\\n' if '--connector-id' in a else 'steady\\n')
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(a[a.index('--output') + 1], 'w'))
    sys.exit(0)
bad = a[a.index('--connector-id') + 1] in ('tw-official-twse-margin-balances', 'tw-finmind-monthly-revenue')
json.dump({'status': 'failed' if bad else 'completed', 'reason': 'readback_failed' if bad else 'refreshed'}, open(a[a.index('--output') + 1], 'w'))
sys.exit(1 if bad else 0)
"""


def _run(step_run: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "--noprofile", "--norc", "-c", step_run], cwd=cwd, env=env, text=True, capture_output=True, timeout=30)


def test_failed_chip_profile_does_not_quarantine_lease_or_stop_fundamentals_and_probe_runs(tmp_path: Path) -> None:
    env = _layout(tmp_path, _DEPLOY_FAIL_FIRST)
    env["FINMIND_API_TOKEN"] = "x"
    chip = _run(_step("Taiwan chip refresh")["run"], tmp_path, env)
    assert chip.returncode == 1, chip.stdout + chip.stderr  # step fails -> summary turns the run red
    assert not (tmp_path / "heartbeat-failure.json").exists()
    fund = _run(_step("FinMind fundamentals refresh")["run"], tmp_path, env)
    assert fund.returncode == 1, fund.stdout + fund.stderr
    assert not (tmp_path / "heartbeat-failure.json").exists()
    calls = (tmp_path / "calls").read_text().split()
    for c in _CHIPS + _FUNDAMENTALS:
        assert c in calls, c  # every profile ran, none skipped after the failure
    check = _run(_step("steady source-ingest posture")["run"], tmp_path, {**env, "STEADY_CHECK_OUTPUT_PATH": str(tmp_path / "temp/steady.json"), "REFRESH_OUTCOME_PATH": str(tmp_path / "temp/tw-refresh-outcome.json")})
    assert check.returncode == 0, check.stdout + check.stderr
    assert json.loads((tmp_path / "temp/tw-refresh-outcome.json").read_text())["steady_restore_check"]["status"] == "healthy"
    # Summary names the failed profiles with their own reason.
    rc, out, _ = _run_summary(tmp_path / "temp", {"chip_refresh": "failure", "finmind_fundamentals_refresh": "failure", "steady_check": "success"})
    assert rc == 1
    assert "tw-official-twse-margin-balances" in out and "readback_failed" in out
    assert "tw-finmind-monthly-revenue" in out


def test_steady_probe_never_records_lease_quarantine_as_probe_result(tmp_path: Path) -> None:
    env = _layout(tmp_path, _DEPLOY_FAIL_FIRST)
    (tmp_path / "heartbeat-failure.json").write_text("{}")  # e.g. step timeout / cancellation quarantine
    env.update(STEADY_CHECK_OUTPUT_PATH=str(tmp_path / "temp/steady.json"), REFRESH_OUTCOME_PATH=str(tmp_path / "temp/o.json"))
    proc = _run(_step("steady source-ingest posture")["run"], tmp_path, env)
    assert proc.returncode == 1
    reason = json.loads((tmp_path / "temp/o.json").read_text())["steady_restore_check"]["reason"]
    assert reason == "probe_not_run_lease_guard_refused_exit_75"
    assert "transport" not in reason


_FAKE_LEASE_CLI = """#!/usr/bin/env python3
import json, os, sys, time
cmd = sys.argv[1]
args = sys.argv[2:]
def opt(n): return args[args.index(n) + 1] if n in args else ''
def atomic_write(path, text):
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
        f.flush()
    os.replace(tmp, path)
if cmd == 'verify':
    sys.exit(75 if os.environ.get('FAKE_LEASE_LOST') else 0)
if cmd == 'verify-heartbeat-identity':
    sys.exit(0 if os.path.exists(opt('--identity-file')) else 1)
if cmd == 'heartbeat-loop':
    if opt('--identity-json-out'):
        atomic_write(opt('--identity-json-out'), '{"pid": %d}' % os.getpid())
    # Like the real loop: sleep one interval BEFORE the first renewal, then rewrite state.json.
    time.sleep(float(opt('--interval-seconds')))
    if os.path.exists(opt('--state-file') + '.renew-fails'):
        sys.exit(1)
    # Record the renewal counter before atomically replacing state.json: the re-arm step
    # polls sha256sum(state.json) and sends SIGTERM to the 1s heartbeat-loop as soon as
    # state.json changes (matching dev_environment_lease.py, where atomic_write_json(state_file)
    # is the final step of a completed renewal).
    with open(opt('--state-file') + '.renewals', 'a', encoding='utf-8') as f:
        f.write(opt('--interval-seconds') + '\\n')
        f.flush()
    atomic_write(opt('--state-file'), '{"leaseId":"x","heartbeatAt":"%f"}' % time.time())
    time.sleep(30)
    sys.exit(0)
sys.exit(2)
"""


def _rearm(tmp_path: Path, lost: bool, quarantined: bool = True, renew_fails: bool = False) -> tuple[subprocess.CompletedProcess[str], Path]:
    ctrl = tmp_path / ".lease-controller/scripts"
    ctrl.mkdir(parents=True)
    cli = ctrl / "dev_environment_lease.py"
    cli.write_text(_FAKE_LEASE_CLI)
    cli.chmod(0o755)
    ld = tmp_path / "ld"
    ld.mkdir()
    (ld / "state.json").write_text('{"leaseId":"x"}')
    (ld / "heartbeat.pid").write_text("999999\n")
    (ld / "heartbeat-identity.json").write_text("{}")
    (ld / "heartbeat-stop.json").write_text("{}")
    if quarantined:
        (ld / "heartbeat-failure.json").write_text('{"status":"guarded_command_failed"}')
    gh = tmp_path / "gh_output"
    env = {**os.environ, "CONTROLLER": str(tmp_path / ".lease-controller"), "LD": str(ld), "GITHUB_OUTPUT": str(gh),
           "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "t"}
    if renew_fails:
        (ld / "state.json.renew-fails").write_text("1")
    if lost:
        env["FAKE_LEASE_LOST"] = "1"
    step = _step("Re-arm lease heartbeat")
    assert step["if"] == "${{ always() && steps.lease.outcome == 'success' }}"
    return _run(step["run"], tmp_path, env), ld


def test_rearm_renews_same_lease_after_quarantine_without_release(tmp_path: Path) -> None:
    proc, ld = _rearm(tmp_path, lost=False)
    pid = int((ld / "heartbeat.pid").read_text())
    try:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "rearm=done" in (tmp_path / "gh_output").read_text()
        assert not (ld / "heartbeat-failure.json").exists()
        assert (ld / "heartbeat-failure.quarantine.json").is_file()  # evidence kept
        assert not (ld / "heartbeat-stop.json").exists()  # stale stop marker would allow early release
        assert pid != 999999 and (ld / "heartbeat-identity.json").read_text().strip() == '{"pid": %d}' % pid
        assert "release" not in _step("Re-arm lease heartbeat")["run"].replace("never released", "")
    finally:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def test_rearm_does_not_touch_lease_when_ownership_is_lost(tmp_path: Path) -> None:
    proc, ld = _rearm(tmp_path, lost=True)
    assert proc.returncode == 0
    assert "rearm=failed" in (tmp_path / "gh_output").read_text()
    assert (ld / "heartbeat-failure.json").is_file()  # still quarantined; probe will not run


def test_rearm_is_noop_without_quarantine(tmp_path: Path) -> None:
    proc, ld = _rearm(tmp_path, lost=False, quarantined=False)
    assert proc.returncode == 0 and (ld / "heartbeat.pid").read_text().strip() == "999999"


def test_rearm_sits_between_refresh_steps_and_probe_and_release_needs_healthy_probe() -> None:
    names = [s.get("name", "") for s in _steps()]
    rearm = next(i for i, n in enumerate(names) if "Re-arm lease heartbeat" in n)
    assert rearm + 1 == next(i for i, n in enumerate(names) if "steady source-ingest posture" in n)
    assert "STEADY_CHECK_OUTCOME}\" == success" in _step("Stop heartbeat")["run"]
    for name in ("bounded Taiwan market refresh", "Taiwan chip refresh"):
        assert _step(name)["continue-on-error"] is True


def test_rearm_renews_synchronously_before_first_interval_of_the_long_heartbeat(tmp_path: Path) -> None:
    proc, ld = _rearm(tmp_path, lost=False)
    pid = int((ld / "heartbeat.pid").read_text())
    try:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        # state.json was renewed (by the 1s one-shot) before the step returned; the 60s loop has not renewed yet.
        assert (ld / "state.json.renewals").read_text().split() == ["1"]
        assert "heartbeatAt" in (ld / "state.json").read_text()
        assert "rearm=done" in (tmp_path / "gh_output").read_text()
    finally:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def test_rearm_fails_closed_and_keeps_quarantine_when_renewal_does_not_happen(tmp_path: Path) -> None:
    proc, ld = _rearm(tmp_path, lost=False, renew_fails=True)
    assert proc.returncode == 0
    assert "rearm=failed" in (tmp_path / "gh_output").read_text()
    assert (ld / "heartbeat-failure.json").is_file()


_DEPLOY_REFRESH_FAILS = """import json, os, sys
a = sys.argv[1:]
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
    sys.exit(0)
json.dump({'status': 'failed', 'reason': 'readback_failed'}, open(out, 'w'))
sys.exit(3)
"""


def test_refresh_failure_does_not_quarantine_lease_and_probe_still_runs(tmp_path: Path) -> None:
    env = _layout(tmp_path, _DEPLOY_REFRESH_FAILS)
    env["REFRESH_OUTPUT_PATH"] = str(tmp_path / "temp/tw-refresh-outcome.json")
    refresh = _run(_step("Execute bounded Taiwan market refresh")["run"], tmp_path, env)
    assert refresh.returncode == 3, refresh.stdout + refresh.stderr  # own exit code, reported after the guard
    assert not (tmp_path / "heartbeat-failure.json").exists()  # guard did not quarantine
    check = _run(_step("steady source-ingest posture")["run"], tmp_path, {**env, "STEADY_CHECK_OUTPUT_PATH": str(tmp_path / "temp/steady.json"), "REFRESH_OUTCOME_PATH": str(tmp_path / "temp/tw-refresh-outcome.json")})
    assert check.returncode == 0, check.stdout + check.stderr
    assert json.loads((tmp_path / "temp/tw-refresh-outcome.json").read_text())["steady_restore_check"]["status"] == "healthy"


def test_quarantine_then_rearm_then_probe_records_probe_own_result(tmp_path: Path) -> None:
    """Timeout/cancel style quarantine: guard file present -> re-arm -> probe runs and records its own result."""
    proc, ld = _rearm(tmp_path, lost=False)
    pid = int((ld / "heartbeat.pid").read_text())
    try:
        assert "rearm=done" in (tmp_path / "gh_output").read_text(), proc.stdout + proc.stderr
        wrapper = tmp_path / ".lease-controller/scripts/run_with_dev_environment_lease.sh"
        deploy = tmp_path / "scripts/deploy_nonprod_vm.sh"
        wrapper.write_text(_QUARANTINING_WRAPPER)
        deploy.parent.mkdir()
        deploy.write_text("#!/usr/bin/env python3\n" + _DEPLOY_FAIL_FIRST)
        for f in (wrapper, deploy):
            f.chmod(0o755)
        (tmp_path / "temp").mkdir()
        env = {**os.environ, "RUNNER_TEMP": str(tmp_path / "temp"), "GUARD_FAILURE_FILE": str(ld / "heartbeat-failure.json"),
               "GUARD_CALLS": str(tmp_path / "guard_calls"), "CALLS": str(tmp_path / "calls"),
               "STEADY_CHECK_OUTPUT_PATH": str(tmp_path / "temp/steady.json"), "REFRESH_OUTCOME_PATH": str(tmp_path / "temp/o.json")}
        check = _run(_step("steady source-ingest posture")["run"], tmp_path, env)
        assert check.returncode == 0, check.stdout + check.stderr
        rec = json.loads((tmp_path / "temp/o.json").read_text())["steady_restore_check"]
        assert rec == {"reason": "", "status": "healthy"}
    finally:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


# ---------------------------------------------------------------------------------------------
# TW-REFRESH-ONE-BOUNDED-RUNTIME-PER-RUN-20261120
# ---------------------------------------------------------------------------------------------
FULL_RUN_UNION = {
    "openapi.taifex.com.tw", "www.taifex.com.tw", "openapi.twse.com.tw", "www.tpex.org.tw",
    "api.finmindtrade.com", "storage.googleapis.com",
}


def _install_fixed_clock_summary_shim(
    scripts_dir: Path,
    now_iso: str,
    *,
    sleep_log: Path | None = None,
) -> None:
    """Test-only CLI wrapper that patches summary.datetime (and virtual clock sleep) before production main()."""
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shim = scripts_dir / "tw_refresh_outcome_summary.py"
    if shim.is_symlink() or shim.exists():
        shim.unlink()
    shim.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from datetime import datetime, timedelta\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from scripts import tw_refresh_outcome_summary as summary\n"
        f"_BASE = datetime.fromisoformat({now_iso.replace('Z', '+00:00')!r})\n"
        "_ELAPSED = [0.0]\n"
        f"_SLEEP_LOG = {(str(sleep_log) if sleep_log is not None else None)!r}\n"
        "class _FixedDateTime(datetime):\n"
        "    @classmethod\n"
        "    def now(cls, tz=None):\n"
        "        cur = _BASE + timedelta(seconds=_ELAPSED[0])\n"
        "        return cur.astimezone(tz) if tz is not None else cur.replace(tzinfo=None)\n"
        "def _vmonotonic():\n"
        "    return _ELAPSED[0]\n"
        "def _vsleep(sec):\n"
        "    _ELAPSED[0] += float(sec)\n"
        "    if _SLEEP_LOG:\n"
        "        with open(_SLEEP_LOG, 'a', encoding='utf-8') as f:\n"
        "            f.write(f'{float(sec):.1f}\\n')\n"
        "summary.datetime = _FixedDateTime\n"
        "if hasattr(summary, 'time'):\n"
        "    summary.time.monotonic = _vmonotonic\n"
        "    summary.time.sleep = _vsleep\n"
        "raise SystemExit(summary.main())\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)


def _plan(schedule: str, token: bool, now: str | None = None) -> dict[str, str]:
    args = ["--plan", schedule]
    if token:
        args.append("--finmind-token-present")
    if now is None:
        cmd = [_sys.executable, str(ROOT / "scripts/tw_refresh_outcome_summary.py"), *args]
    else:
        code = (
            "import sys\n"
            "from datetime import datetime\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from scripts import tw_refresh_outcome_summary as summary\n"
            f"_FIXED = datetime.fromisoformat({now.replace('Z', '+00:00')!r})\n"
            "class _FixedDateTime(datetime):\n"
            "    @classmethod\n"
            "    def now(cls, tz=None):\n"
            "        return _FIXED.astimezone(tz) if tz is not None else _FIXED.replace(tzinfo=None)\n"
            "summary.datetime = _FixedDateTime\n"
            "raise SystemExit(summary.main(sys.argv[1:]))\n"
        )
        cmd = [_sys.executable, "-c", code, *args]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


def test_run_plan_names_the_egress_union_for_the_full_profile_set_and_each_schedule() -> None:
    full = _plan("", True, now="2026-12-01T11:30:00Z")  # manual dispatch in allowed broker window runs every profile
    assert set(full["hosts"].split(",")) == FULL_RUN_UNION and len(full["hosts"].split(",")) == len(FULL_RUN_UNION)
    assert full["finmind"] == "true"
    assert full["broker_window_open"] == "true"
    # Manual dispatch inside protected window (Taipei 07:30) omits broker host while keeping normal refresh + fundamentals.
    preopen = _plan("", True, now="2026-12-01T23:30:35Z")
    assert set(preopen["hosts"].split(",")) == FULL_RUN_UNION - {"storage.googleapis.com"}
    assert preopen["finmind"] == "true"
    assert preopen["broker_window_open"] == "false"
    morning = _plan("0 7 * * 1-5", True, now="2026-12-01T07:00:00Z")
    assert set(morning["hosts"].split(",")) == {"openapi.taifex.com.tw", "www.taifex.com.tw", "openapi.twse.com.tw", "www.tpex.org.tw"}
    assert morning["finmind"] == "false"  # no FinMind profile in the run: the token never reaches the container
    afternoon = _plan("30 10 * * 1-5", True, now="2026-12-01T10:30:00Z")
    assert set(afternoon["hosts"].split(",")) == {"api.finmindtrade.com", "storage.googleapis.com"} and afternoon["finmind"] == "true"
    # Without the secret the FinMind steps skip with missing_credential and add neither hosts nor the token.
    assert _plan("", False, now="2026-12-01T11:30:00Z")["finmind"] == "false"
    assert set(_plan("", False, now="2026-12-01T11:30:00Z")["hosts"].split(",")) == FULL_RUN_UNION - {"api.finmindtrade.com", "storage.googleapis.com"}


def test_every_profile_of_the_workflow_is_inside_the_planned_union_and_runs_in_the_one_runtime() -> None:
    wf_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    steps = _load_workflow()["jobs"]["refresh"]["steps"]
    plan_step = next(s for s in steps if s.get("id") == "plan")
    assert "--plan" in plan_step["run"] and "GITHUB_OUTPUT" in plan_step["run"]
    union = FULL_RUN_UNION
    seen_hosts: set[str] = set()
    refresh_steps = [s for s in steps if s.get("id") in {"taifex_refresh", "finmind_refresh", "refresh", "chip_refresh", "finmind_fundamentals_refresh"}]
    assert len(refresh_steps) == 5
    for step in refresh_steps:
        run = step["run"]
        # every call carries the run's bounded runtime arguments from the plan step
        assert '"${run_args[@]}"' in run and "--bounded-runtime-run" in run and '--run-hosts "${PANTHEON_RUN_HOSTS}"' in run, step["id"]
        assert step["env"]["PANTHEON_RUN_HOSTS"] == "${{ steps.plan.outputs.hosts }}"
        assert step["env"]["PANTHEON_RUN_FINMIND"] == "${{ steps.plan.outputs.finmind }}"
        # the token is available to whichever step enters the runtime; it is only used when the plan says FinMind
        assert step["env"]["FINMIND_API_TOKEN"] == "${{ secrets.FINMIND_API_TOKEN }}", step["id"]
    for hosts in re.findall(r"--allowed-hosts ([A-Za-z0-9.,-]+)", wf_text) + re.findall(r"^\s+\S+ \S+ ((?:[a-z0-9.-]+,?)+)$", wf_text, flags=re.M):
        if "." in hosts:
            seen_hosts |= set(hosts.split(","))
    assert seen_hosts and seen_hosts <= union, seen_hosts - union
    # no step restores the steady posture except the steady check (the single restore of the run)
    for step in refresh_steps:
        assert "--steady-check" not in step["run"]
    check = next(s for s in steps if s.get("id") == "steady_check")
    assert "--steady-check" in check["run"] and 'bounded_runtime' in check["run"]


def test_chip_and_fundamentals_profile_hosts_match_the_plan_table() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("tw_refresh_outcome_summary", ROOT / "scripts/tw_refresh_outcome_summary.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    rows = re.findall(r"(?:^|[\s'=])(tw-[a-z0-9-]+) ([a-z_]+) ((?:[a-z0-9.-]+,?)+)(?=\s*(?:'|$))", text, flags=re.M)
    assert len(rows) == 11, rows  # eight chip profiles (incl. two industry classification) and three fundamentals profiles
    for connector, _dataset, hosts in rows:
        assert module.PROFILE_HOSTS[connector] == hosts, connector
    for connector in module.PROFILE_HOSTS:
        assert connector in text


def test_morning_run_cap_covers_full_market_chip_profile_budget() -> None:
    """The one bounded runtime caps MAX_RECORDS_PER_JOB for the whole run: it must be the maximum over the
    profiles of the run, so the 3000-record full-market chip profiles are not 413'd by a 500 cap."""
    import sys

    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.tw_refresh_outcome_summary import MORNING_SCHEDULES, plan_run
    from services.source_ingestion.connector_definitions import (
        TW_CHIP_REFRESH_PROFILES,
        TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS,
    )

    for schedule in sorted(MORNING_SCHEDULES) + [""]:
        plan = plan_run(schedule, finmind_token_present=True)
        assert plan["max_records"] >= TW_OFFICIAL_CHIP_FULL_MARKET_MAX_RECORDS, schedule
        assert plan["max_records"] >= max(
            TW_CHIP_REFRESH_PROFILES[c].get("max_records", 0) for c in plan["profiles"] if c in TW_CHIP_REFRESH_PROFILES
        )
    # An afternoon (FinMind-only) run has no chip profile and keeps the default cap.
    assert plan_run("30 10 * * 1-5", True)["max_records"] == 500


# --- SOURCE-BROKER-WHOLE-MARKET-DAILY-20261127: whole-market broker receipt in the run summary ---

_WM_COMPLETE = {"status": "complete", "trade_date": "2026-11-26", "stored_symbol_count": 1985, "rows": 79400,
                "requests_made": 1, "bytes_compressed": 2100000, "fallback_required": False,
                "coverage": {"missing_count": 3, "expected_symbols": 1820}}


def test_summary_whole_market_complete_passes_with_counts(tmp_path: Path) -> None:
    steps = _real_run(tmp_path, {"tw-finmind-broker-daily-report": {"broker_whole_market": _WM_COMPLETE}})
    rc, out, table = _run_summary(tmp_path, steps)
    assert rc == 0, out
    assert "tw_broker_top whole market" in table and "symbols=1985" in table and "requests=1" in table


@pytest.mark.parametrize("wm", [
    {**_WM_COMPLETE, "status": "partial", "reason": "coverage 1700/1820 expected symbols, 1700 stored"},
    {"status": "provider_refused", "reason": "FinMindFetchError: FinMind API status 400: need sponsorpro",
     "fallback_required": True, "requests_made": 1},
])
def test_summary_whole_market_partial_or_refused_fails_the_run(tmp_path: Path, wm: dict[str, Any]) -> None:
    steps = _real_run(tmp_path, {"tw-finmind-broker-daily-report": {"broker_whole_market": wm}})
    rc, out, table = _run_summary(tmp_path, steps)
    assert rc == 1
    assert f"check tw_broker_top whole market ({wm['status']}" in out
    if wm.get("fallback_required"):
        assert "per-symbol fallback" in table and "sponsorpro" in table


# --- SOURCE-BROKER-REFRESH-DISPATCH-WINDOW-20261202 -------------------------
# End-to-end workflow execution proofs for run 46770364252 (Taipei 07:30/08:30
# workflow_dispatch with empty schedule) and dedicated broker cron boundaries.


def _run_lease_step(
    tmp_path: Path,
    schedule: str,
    now_iso: str,
    *,
    extra_env: dict[str, str] | None = None,
    acquire_busy_holder: str | None = None,
    acquire_busy_until: str = "2026-12-08T11:06:00Z",
    acquire_busy_attempts: int | None = None,
    deploy_responder: Any = None,
    record_details: dict[str, Any] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    lease_run = steps["lease"]["run"]
    assert "6619ff9c08273afc72fbf1984106b488ba9b2741" in lease_run
    assert "sha256sum --check --strict" in lease_run
    # Execute the exact post-pin lease admission lines from the workflow YAML.
    body = lease_run.split("sha256sum --check --strict\n", 1)[1]
    ctrl_dir = tmp_path / ".lease-controller/scripts"
    ctrl_dir.mkdir(parents=True, exist_ok=True)
    acquire_log = tmp_path / "lease_acquire.log"
    acquire_env_log = tmp_path / "lease_acquire_env.log"
    sleep_log = tmp_path / "lease_sleep.log"
    cli = ctrl_dir / "dev_environment_lease.py"
    busy_block = ""
    if acquire_busy_holder:
        limit_expr = "True" if acquire_busy_attempts is None else f"attempt <= {int(acquire_busy_attempts)}"
        busy_block = (
            f"if {limit_expr}:\n"
            f"    sys.stderr.write('environment lease busy: dev environment is leased by "
            f"{acquire_busy_holder} (deployment) until {acquire_busy_until}\\n')\n"
            "    sys.exit(75)\n"
        )
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "log_path = os.environ['ACQUIRE_LOG']\n"
        "attempt = (len(open(log_path, encoding='utf-8').read().splitlines()) if os.path.exists(log_path) else 0) + 1\n"
        "with open(log_path, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "with open(os.environ['ACQUIRE_ENV_LOG'], 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'has_github_token': 'GITHUB_TOKEN' in os.environ, 'has_lease_token': bool(os.environ.get('PANTHEON_ENVIRONMENT_LEASE_TOKEN'))}) + '\\n')\n"
        + busy_block,
        encoding="utf-8",
    )
    cli.chmod(0o755)
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso, sleep_log=sleep_log)

    deploy_requests: list[dict[str, Any]] = []

    class _DeployApiHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            req_index = len(deploy_requests)
            rec = {
                "index": req_index,
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "accept": self.headers.get("Accept", ""),
            }
            deploy_requests.append(rec)
            if deploy_responder is not None:
                status_code, headers, raw_body = deploy_responder(req_index, rec)
            else:
                status_code = 200
                headers = {"Content-Type": "application/json"}
                raw_body = json.dumps({
                    "workflow_runs": [
                        {
                            "id": 1,
                            "status": "completed",
                            "html_url": "https://github.com/ajoe734/pantheon/actions/runs/1",
                        }
                    ]
                }).encode("utf-8")
            self.send_response(status_code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw_body if isinstance(raw_body, bytes) else raw_body.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), _DeployApiHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner_temp = tmp_path / "runner_temp"
        runner_temp.mkdir(exist_ok=True)
        gh_out = tmp_path / "gh_output"
        summary_file = tmp_path / "step_summary.md"
        env = {
            **os.environ,
            "CONTROLLER": str(tmp_path / ".lease-controller"),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_RUN_ID": "46770364252",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": "ajoe734/pantheon",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_API_URL": f"http://127.0.0.1:{port}",
            "GITHUB_TOKEN": "ghs_test_job_token",
            "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "pat_test_coordination_token",
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_STEP_SUMMARY": str(summary_file),
            "SCHEDULE": schedule,
            "ACQUIRE_LOG": str(acquire_log),
            "ACQUIRE_ENV_LOG": str(acquire_env_log),
            **(extra_env or {}),
        }
        proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", body],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    acquires = acquire_log.read_text(encoding="utf-8").splitlines() if acquire_log.exists() else []
    if record_details is not None:
        record_details["deploy_requests"] = deploy_requests
        record_details["sleeps"] = [
            float(x) for x in sleep_log.read_text(encoding="utf-8").splitlines() if x.strip()
        ] if sleep_log.exists() else []
        record_details["acquire_envs"] = [
            json.loads(x) for x in acquire_env_log.read_text(encoding="utf-8").splitlines() if x.strip()
        ] if acquire_env_log.exists() else []
    return proc, acquires


@pytest.mark.parametrize(
    "now_iso",
    [
        "2026-12-01T23:30:35Z",  # Taipei Wed 07:30:35 (run 46770364252)
        "2026-12-02T00:30:00Z",  # Taipei Wed 08:30:00
    ],
)
def test_workflow_dispatch_at_taipei_0730_and_0830_reaches_lease_runs_ordinary_profiles_and_suppresses_broker(
    tmp_path: Path, now_iso: str
) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}

    # 1. Pre-lease step reaches dev_environment_lease.py acquire for workflow_dispatch (empty schedule).
    lease_proc, acquires = _run_lease_step(tmp_path, "", now_iso)
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert len(acquires) == 1 and json.loads(acquires[0])[0] == "acquire"

    # 2. Plan step suppresses broker while preserving ordinary market, TAIFEX, chip, and fundamentals.
    plan_out = tmp_path / "plan_output"
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {
            **os.environ,
            "SCHEDULE": "",
            "HAS_FINMIND_TOKEN": "true",
            "GITHUB_OUTPUT": str(plan_out),
        },
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan["broker_window_open"] == "false"
    assert "storage.googleapis.com" not in plan["hosts"].split(",")
    assert int(plan["max_records"]) >= 3000

    # 3. Ordinary market, TAIFEX, and chip steps run unchanged under the shared lease, and broker is suppressed
    #    even when FORCE_REFRESH=true (force cannot bypass broker protection).
    deploy_ok = """import json, os, sys
a = sys.argv[1:]
cid = a[a.index('--connector-id') + 1] if '--connector-id' in a else ('steady' if '--steady-check' in a else 'tw-twse-tpex-official-market')
open(os.environ['CALLS'], 'a').write(cid + '\\n')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
sys.exit(0)
"""
    work = tmp_path / "exec"
    env = _layout(work, deploy_ok)
    _install_fixed_clock_summary_shim(work / "scripts", now_iso)
    env.update(
        FORCE_REFRESH="true",
        SCHEDULE="",
        FINMIND_API_TOKEN="secret-token",
        PANTHEON_RUN_HOSTS=plan["hosts"],
        PANTHEON_RUN_FINMIND=plan["finmind"],
        PANTHEON_RUN_MAX_RECORDS=plan["max_records"],
    )
    market_proc = _run(steps["refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/tw-refresh-outcome.json")})
    assert market_proc.returncode == 0, market_proc.stdout + market_proc.stderr
    taifex_proc = _run(steps["taifex_refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/taifex-ssf-refresh-outcome.json")})
    assert taifex_proc.returncode == 0, taifex_proc.stdout + taifex_proc.stderr
    chip_proc = _run(steps["chip_refresh"]["run"], work, env)
    assert chip_proc.returncode == 0, chip_proc.stdout + chip_proc.stderr

    # Even if finmind_refresh's run script were entered directly with FORCE_REFRESH=true, it skips before any lease/deploy call.
    finmind_out = work / "temp/finmind-broker-refresh-outcome.json"
    finmind_proc = _run(steps["finmind_refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(finmind_out)})
    assert finmind_proc.returncode == 0, finmind_proc.stdout + finmind_proc.stderr
    finmind_payload = json.loads(finmind_out.read_text(encoding="utf-8"))
    assert finmind_payload["status"] == "skipped" and finmind_payload["reason"] == "broker window closed: quiet or market window"

    calls = (work / "calls").read_text(encoding="utf-8").splitlines()
    assert "tw-twse-tpex-official-market" in calls
    assert "tw-taifex-futures-options-chip" in calls
    for chip_cid in _CHIPS:
        assert chip_cid in calls
    assert "tw-finmind-broker-daily-report" not in calls

    steady_proc = _run(
        steps["steady_check"]["run"],
        work,
        {
            **env,
            "STEADY_CHECK_OUTPUT_PATH": str(work / "temp/steady-restore-check.json"),
            "REFRESH_OUTCOME_PATH": str(work / "temp/tw-refresh-outcome.json"),
        },
    )
    assert steady_proc.returncode == 0, steady_proc.stdout + steady_proc.stderr

    # 4. Summary passes both when finmind_refresh is skipped by workflow `if:` and when skipped at step boundary.
    rc_if_skip, out_if_skip, _ = _run_summary(
        work / "temp",
        {
            "taifex_refresh": "success",
            "finmind_refresh": "skipped",
            "refresh": "success",
            "chip_refresh": "success",
            "finmind_fundamentals_refresh": "skipped",
            "steady_check": "success",
        },
    )
    assert rc_if_skip == 0, out_if_skip
    rc_step_skip, out_step_skip, _ = _run_summary(
        work / "temp",
        {
            "taifex_refresh": "success",
            "finmind_refresh": "success",
            "refresh": "success",
            "chip_refresh": "success",
            "finmind_fundamentals_refresh": "skipped",
            "steady_check": "success",
        },
    )
    assert rc_step_skip == 0, out_step_skip


def test_dedicated_broker_cron_lease_step_refuses_protected_and_allows_permitted_windows(tmp_path: Path) -> None:
    for idx, now_iso in enumerate(("2026-12-01T22:20:00Z", "2026-12-01T23:30:35Z", "2026-12-08T00:43:00Z", "2026-12-02T00:30:00Z")):
        case_dir = tmp_path / f"blocked-{idx}"
        details: dict[str, Any] = {}
        proc, acquires = _run_lease_step(case_dir, "broker_window", now_iso, record_details=details)
        assert proc.returncode == 75
        assert "Broker collection lease not acquired" in proc.stdout
        assert "Broker collection lease not acquired: quiet or market window" in (case_dir / "step_summary.md").read_text(encoding="utf-8")
        assert acquires == []
        assert details["deploy_requests"] == []
    for idx, now_iso in enumerate((
        "2026-12-08T11:30:00Z",
        "2026-12-08T13:30:00Z",
        "2026-12-08T22:10:00Z",
        "2026-12-01T22:19:59Z",
    )):
        details = {}
        proc, acquires = _run_lease_step(tmp_path / f"allowed-{idx}", "broker_window", now_iso, record_details=details)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert len(details["deploy_requests"]) == 1
        assert len(acquires) == 1
        argv = json.loads(acquires[0])
        assert argv[0] == "acquire"
        # Dedicated broker window delegates zero-wait acquire to the pinned lease CLI.
        assert argv[argv.index("--wait-seconds") + 1] == "0"
        assert argv[argv.index("--poll-seconds") + 1] == "5"


@pytest.mark.parametrize("env_value", ["2026-12-01T11:30:00Z", "not-a-timestamp"])
def test_workflow_steps_ignore_pantheon_refresh_now_env_override(tmp_path: Path, env_value: str) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    protected_now = "2026-12-01T23:30:35Z"  # Taipei 07:30:35

    lease_proc, acquires = _run_lease_step(
        tmp_path / "lease",
        "broker_window",
        protected_now,
        extra_env={"PANTHEON_REFRESH_NOW": env_value},
    )
    assert lease_proc.returncode == 75
    assert acquires == []

    plan_out = tmp_path / "plan_output"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", protected_now)
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {
            **os.environ,
            "SCHEDULE": "",
            "HAS_FINMIND_TOKEN": "true",
            "GITHUB_OUTPUT": str(plan_out),
            "PANTHEON_REFRESH_NOW": env_value,
        },
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan["broker_window_open"] == "false"

    work = tmp_path / "step"
    env = _layout(work, "import sys\nsys.exit(99)\n")
    _install_fixed_clock_summary_shim(work / "scripts", protected_now)
    finmind_out = work / "temp/finmind-broker-refresh-outcome.json"
    finmind_proc = _run(
        steps["finmind_refresh"]["run"],
        work,
        {
            **env,
            "SCHEDULE": "",
            "FORCE_REFRESH": "true",
            "FINMIND_API_TOKEN": "secret-token",
            "PANTHEON_REFRESH_NOW": env_value,
            "PANTHEON_RUN_HOSTS": plan["hosts"],
            "PANTHEON_RUN_FINMIND": plan["finmind"],
            "PANTHEON_RUN_MAX_RECORDS": plan["max_records"],
            "REFRESH_OUTPUT_PATH": str(finmind_out),
        },
    )
    assert finmind_proc.returncode == 0, finmind_proc.stdout + finmind_proc.stderr
    payload = json.loads(finmind_out.read_text(encoding="utf-8"))
    assert payload["status"] == "skipped" and payload["reason"] == "broker window closed: quiet or market window"
    assert not (work / "calls").exists()


def test_workflow_dispatch_manual_short_broker_leg_runs_when_window_allows(tmp_path: Path) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    deploy_ok = """import json, os, sys
a = sys.argv[1:]
open(os.environ['CALLS'], 'a').write(json.dumps(a) + '\\n')
json.dump({'connector_id': 'tw-finmind-broker-daily-report', 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(a[a.index('--output') + 1], 'w'))
sys.exit(0)
"""
    env = _layout(tmp_path, deploy_ok)
    now_iso = "2026-12-01T11:30:00Z"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso)
    plan = _plan("", True, now=now_iso)
    assert plan["broker_window_open"] == "true"
    assert "storage.googleapis.com" in plan["hosts"].split(",")
    finmind_out = tmp_path / "temp/finmind-broker-refresh-outcome.json"
    proc = _run(
        steps["finmind_refresh"]["run"],
        tmp_path,
        {
            **env,
            "SCHEDULE": "",
            "FINMIND_API_TOKEN": "secret-token",
            "PANTHEON_RUN_HOSTS": plan["hosts"],
            "PANTHEON_RUN_FINMIND": plan["finmind"],
            "PANTHEON_RUN_MAX_RECORDS": plan["max_records"],
            "REFRESH_OUTPUT_PATH": str(finmind_out),
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1 and "--connector-id" in calls[0] and "tw-finmind-broker-daily-report" in calls[0]
    assert json.loads(finmind_out.read_text(encoding="utf-8"))["status"] == "completed"


# --- TW-REFRESH-DISPATCH-BROKER-WINDOW-SKIPS-BROKER-ONLY-20261202 -----------
# Exact dev-host timer slots (23:30Z, 00:25Z, 10:50Z), real workflow summary
# step reason surfacing, and fail-closed probe error handling.


@pytest.mark.parametrize(
    ("now_iso", "collect"),
    [
        ("2026-12-01T23:30:00Z", False),
        ("2026-12-02T00:25:00Z", False),
        ("2026-12-02T10:50:00Z", True),
    ],
)
def test_dispatch_timer_slots_2330_0025_1050_and_summary_step_reason(
    tmp_path: Path, now_iso: str, collect: bool
) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    summary_step = _step("Summarize refresh outcomes")

    lease_proc, acquires = _run_lease_step(tmp_path / "lease", "", now_iso)
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert len(acquires) == 1 and json.loads(acquires[0])[0] == "acquire"

    plan_out = tmp_path / "plan_output"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso)
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {
            **os.environ,
            "SCHEDULE": "",
            "HAS_FINMIND_TOKEN": "true",
            "GITHUB_OUTPUT": str(plan_out),
        },
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan["broker_window_open"] == ("true" if collect else "false")

    deploy_ok = """import json, os, sys
a = sys.argv[1:]
cid = a[a.index('--connector-id') + 1] if '--connector-id' in a else ('steady' if '--steady-check' in a else 'tw-twse-tpex-official-market')
open(os.environ['CALLS'], 'a').write(cid + '\\n')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
sys.exit(0)
"""
    work = tmp_path / "exec"
    env = _layout(work, deploy_ok)
    _install_fixed_clock_summary_shim(work / "scripts", now_iso)
    env.update(
        SCHEDULE="",
        FINMIND_API_TOKEN="secret-token",
        PANTHEON_RUN_HOSTS=plan["hosts"],
        PANTHEON_RUN_FINMIND=plan["finmind"],
        PANTHEON_RUN_MAX_RECORDS=plan["max_records"],
    )
    for step_id, out_name in (
        ("refresh", "tw-refresh-outcome.json"),
        ("taifex_refresh", "taifex-ssf-refresh-outcome.json"),
        ("chip_refresh", None),
    ):
        step_env = {**env, "REFRESH_OUTPUT_PATH": str(work / "temp" / out_name)} if out_name else env
        proc = _run(steps[step_id]["run"], work, step_env)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    finmind_outcome = "skipped"
    if collect:
        finmind_proc = _run(
            steps["finmind_refresh"]["run"],
            work,
            {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/finmind-broker-refresh-outcome.json")},
        )
        assert finmind_proc.returncode == 0, finmind_proc.stdout + finmind_proc.stderr
        finmind_outcome = "success"

    steady_proc = _run(
        steps["steady_check"]["run"],
        work,
        {
            **env,
            "STEADY_CHECK_OUTPUT_PATH": str(work / "temp/steady-restore-check.json"),
            "REFRESH_OUTCOME_PATH": str(work / "temp/tw-refresh-outcome.json"),
        },
    )
    assert steady_proc.returncode == 0, steady_proc.stdout + steady_proc.stderr

    calls = (work / "calls").read_text(encoding="utf-8").splitlines()
    assert "tw-twse-tpex-official-market" in calls
    assert "tw-taifex-futures-options-chip" in calls
    assert set(_CHIPS) <= set(calls)
    assert ("tw-finmind-broker-daily-report" in calls) is collect

    summary_file = work / "summary.md"
    summary_env = {
        **os.environ,
        "OUTCOMES_DIR": str(work / "temp"),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "TAIFEX_REFRESH_OUTCOME": "success",
        "FINMIND_REFRESH_OUTCOME": finmind_outcome,
        "REFRESH_OUTCOME": "success",
        "CHIP_REFRESH_OUTCOME": "success",
        "FUNDAMENTALS_REFRESH_OUTCOME": "skipped",
        "STEADY_CHECK_OUTCOME": "success",
        "BROKER_WINDOW_OPEN": plan["broker_window_open"],
        "BROKER_PREFLIGHT_COMPLETE": "",
        "SCHEDULE": "",
    }
    sum_proc = _run(summary_step["run"], work, summary_env)
    assert sum_proc.returncode == 0, sum_proc.stdout + sum_proc.stderr
    table = summary_file.read_text(encoding="utf-8")
    assert "**Result: all statuses passing**" in table
    if not collect:
        assert "| Execute bounded FinMind broker branch refresh | step | skipped | broker window closed: quiet or market window | yes |" in table
        # Also verify the in-step re-check path records the same reason in the job summary.
        finmind_out = work / "temp/finmind-broker-refresh-outcome.json"
        recheck_proc = _run(steps["finmind_refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(finmind_out)})
        assert recheck_proc.returncode == 0, recheck_proc.stdout + recheck_proc.stderr
        step_summary_file = work / "summary-step-recheck.md"
        step_sum_proc = _run(
            summary_step["run"],
            work,
            {
                **summary_env,
                "GITHUB_STEP_SUMMARY": str(step_summary_file),
                "FINMIND_REFRESH_OUTCOME": "success",
                "BROKER_WINDOW_OPEN": "true",
            },
        )
        assert step_sum_proc.returncode == 0, step_sum_proc.stdout + step_sum_proc.stderr
        step_table = step_summary_file.read_text(encoding="utf-8")
        assert "| tw-finmind-broker-daily-report | connector | skipped | broker window closed: quiet or market window | yes |" in step_table
    else:
        assert "| tw-finmind-broker-daily-report | connector | completed | refreshed | yes |" in table


def test_summary_step_does_not_label_morning_cron_broker_skip_as_window_closed(tmp_path: Path) -> None:
    summary_step = _step("Summarize refresh outcomes")
    _install_fixed_clock_summary_shim(tmp_path / "scripts", "2026-12-01T07:00:00Z")
    outcomes = tmp_path / "temp"
    outcomes.mkdir()
    _write(outcomes, "tw-refresh-outcome.json", status="completed", steady_restore_check={"reason": "", "status": "healthy"})
    summary_file = tmp_path / "summary.md"
    proc = _run(
        summary_step["run"],
        tmp_path,
        {
            **os.environ,
            "OUTCOMES_DIR": str(outcomes),
            "GITHUB_STEP_SUMMARY": str(summary_file),
            "TAIFEX_REFRESH_OUTCOME": "skipped",
            "FINMIND_REFRESH_OUTCOME": "skipped",
            "REFRESH_OUTCOME": "success",
            "CHIP_REFRESH_OUTCOME": "skipped",
            "FUNDAMENTALS_REFRESH_OUTCOME": "skipped",
            "STEADY_CHECK_OUTCOME": "success",
            "BROKER_WINDOW_OPEN": "false",
            "BROKER_PREFLIGHT_COMPLETE": "",
            "SCHEDULE": "0 7 * * 1-5",
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    table = summary_file.read_text(encoding="utf-8")
    assert "| Execute bounded FinMind broker branch refresh | step | skipped |  | yes |" in table
    assert "broker window closed" not in table


def test_dispatch_window_probe_error_fails_instead_of_skipping(tmp_path: Path) -> None:
    broker_out = tmp_path / "broker.json"
    env = {**os.environ, "SCHEDULE": "", "REFRESH_OUTPUT_PATH": str(broker_out)}
    step = _step("Execute bounded FinMind broker branch refresh")
    proc = _run("python3() { return 2; }\nset -e\n" + step["run"], tmp_path, env)
    assert proc.returncode == 2
    payload = json.loads(broker_out.read_text(encoding="utf-8"))
    assert payload["status"] == "failed" and payload["reason"] == "broker_window_check_exit_2"


# --- TW-REFRESH-BROKER-WINDOW-DEV-HOST-DISPATCH-20261208 --------------------
# Dedicated broker_window workflow_dispatch path, lease busy wait/summary,
# unchanged ordinary timer dispatches (including force), and dev-host units.


def test_dedicated_broker_window_dispatch_lease_busy_waits_and_names_holder(tmp_path: Path) -> None:
    # Reproduce 2026-12-04 19:52Z (late busy lease), 2026-12-08 11:30Z, and 22:10Z clamp:
    # dedicated broker window polls at fixed 60 s intervals using zero-wait pinned CLI acquire
    # inside the admission clamp and writes holder summary on exit 75.
    holder = "pantheon:ajoe734/pantheon:99900001:1"
    for idx, (now_iso, expected_wait, expected_sleeps) in enumerate((
        ("2026-12-08T11:30:00Z", 3600, 60),
        ("2026-12-04T19:52:00Z", 3600, 60),
        ("2026-12-08T22:10:00Z", 539, 8),
    )):
        case_dir = tmp_path / f"busy-{idx}"
        details: dict[str, Any] = {}
        proc, acquires = _run_lease_step(
            case_dir,
            "broker_window",
            now_iso,
            acquire_busy_holder=holder,
            acquire_busy_until="2026-12-08T11:35:00Z",
            record_details=details,
        )
        assert proc.returncode == 75
        assert len(details["sleeps"]) == expected_sleeps
        assert all(s == 60.0 for s in details["sleeps"])
        assert sum(details["sleeps"]) <= expected_wait
        assert len(details["deploy_requests"]) == expected_sleeps + 1
        assert len(acquires) == expected_sleeps + 1
        for raw_argv in acquires:
            argv = json.loads(raw_argv)
            assert argv[argv.index("--wait-seconds") + 1] == "0"
            assert argv[argv.index("--poll-seconds") + 1] == "5"
        summary = (case_dir / "step_summary.md").read_text(encoding="utf-8")
        assert holder in summary
        assert f"waited up to {expected_wait}s" in summary
        assert "exit 75" in summary
        assert "durable cursor" in summary
        assert holder in proc.stderr


def test_dedicated_broker_window_dispatch_runs_broker_only_path_and_budgets(tmp_path: Path) -> None:
    wf = _load_workflow()
    job = wf["jobs"]["refresh"]
    steps = {s.get("id"): s for s in job["steps"] if s.get("id")}

    # Verify all workflow expressions evaluate consistently for workflow_dispatch + broker_window=true.
    from scripts.test_dev_tw_market_refresh import _eval_gha_expr

    slot = _eval_gha_expr(job["env"]["REFRESH_SLOT"], event_name="workflow_dispatch", schedule=None, broker_window=True)
    assert slot == "broker_window"
    assert _eval_gha_expr(steps["broker_preflight"]["if"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) is True
    for skipped_id in ("refresh", "taifex_refresh", "chip_refresh", "finmind_fundamentals_refresh"):
        assert _eval_gha_expr(steps[skipped_id]["if"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) is False
    fm = steps["finmind_refresh"]
    assert _eval_gha_expr(fm["if"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot, broker_window_open="true") is True
    assert _eval_gha_expr(fm["timeout-minutes"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) == 48
    assert _eval_gha_expr(fm["env"]["BROKER_WHOLE_MARKET_MAX_WALL_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) == 2400
    assert _eval_gha_expr(fm["env"]["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) == 2820
    assert _eval_gha_expr(fm["env"]["DEV_DEPLOY_DEADLINE_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) == 2820
    assert _eval_gha_expr(fm["env"]["SOURCE_INGEST_BOUNDED_READY_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot=slot) == 300
    assert steps["steady_check"]["timeout-minutes"] == 10

    # Ordinary dispatch without broker_window gets the short 480s / 900s / 15m profile even with force=true.
    ordinary_slot = _eval_gha_expr(job["env"]["REFRESH_SLOT"], event_name="workflow_dispatch", schedule=None, broker_window=False)
    assert ordinary_slot == ""
    assert _eval_gha_expr(steps["broker_preflight"]["if"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=ordinary_slot) is False
    for ordinary_id in ("refresh", "taifex_refresh", "chip_refresh", "finmind_fundamentals_refresh"):
        assert _eval_gha_expr(steps[ordinary_id]["if"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=ordinary_slot) is True
    assert _eval_gha_expr(fm["timeout-minutes"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=ordinary_slot) == 15
    assert _eval_gha_expr(fm["env"]["BROKER_WHOLE_MARKET_MAX_WALL_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=ordinary_slot) == 480
    assert _eval_gha_expr(fm["env"]["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=ordinary_slot) == 900

    # Plan step for broker_window produces broker-only egress and max_records=500.
    now_iso = "2026-12-08T11:30:00Z"
    plan_out = tmp_path / "plan_out"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso)
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {**os.environ, "SCHEDULE": "broker_window", "HAS_FINMIND_TOKEN": "true", "GITHUB_OUTPUT": str(plan_out)},
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan == {
        "hosts": "api.finmindtrade.com,storage.googleapis.com",
        "finmind": "true",
        "broker_window_open": "true",
        "max_records": "500",
    }


@pytest.mark.parametrize(
    ("now_iso", "collect", "force"),
    [
        ("2026-12-08T06:40:00Z", True, "false"),
        ("2026-12-08T07:40:00Z", True, "true"),
        ("2026-12-08T10:50:00Z", True, "true"),
        ("2026-12-07T23:30:00Z", False, "true"),
        ("2026-12-08T00:25:00Z", False, "true"),
    ],
)
def test_ordinary_dispatch_at_all_five_timer_slots_and_force_preserves_behavior(
    tmp_path: Path, now_iso: str, collect: bool, force: str
) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    details: dict[str, Any] = {}
    lease_proc, acquires = _run_lease_step(tmp_path / "lease", "", now_iso, record_details=details)
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert len(details["deploy_requests"]) == 1
    assert details["acquire_envs"] == [{"has_github_token": False, "has_lease_token": True}]
    argv = json.loads(acquires[0])
    assert argv[argv.index("--wait-seconds") + 1] == "0"
    assert argv[argv.index("--poll-seconds") + 1] == "5"

    plan_out = tmp_path / "plan_out"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso)
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {**os.environ, "SCHEDULE": "", "HAS_FINMIND_TOKEN": "true", "GITHUB_OUTPUT": str(plan_out)},
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan["broker_window_open"] == ("true" if collect else "false")
    assert ("storage.googleapis.com" in plan["hosts"].split(",")) is collect
    assert int(plan["max_records"]) >= 3000

    # Verify FORCE_REFRESH=true cannot bypass closed window in finmind_refresh step.
    if not collect:
        work = tmp_path / "closed"
        env = _layout(work, "import sys\nsys.exit(99)\n")
        _install_fixed_clock_summary_shim(work / "scripts", now_iso)
        out = work / "temp/finmind-broker-refresh-outcome.json"
        proc = _run(
            steps["finmind_refresh"]["run"],
            work,
            {
                **env,
                "SCHEDULE": "",
                "FORCE_REFRESH": force,
                "FINMIND_API_TOKEN": "secret-token",
                "REFRESH_OUTPUT_PATH": str(out),
            },
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert json.loads(out.read_text(encoding="utf-8"))["reason"] == "broker window closed: quiet or market window"
        assert not (work / "calls").exists()


def test_dev_host_systemd_units_and_readme_contract() -> None:
    timer_path = ROOT / "deploy" / "dev-host" / "systemd" / "pantheon-tw-broker-window-dispatch.timer"
    service_path = ROOT / "deploy" / "dev-host" / "systemd" / "pantheon-tw-broker-window-dispatch.service"
    readme_path = ROOT / "deploy" / "dev-host" / "README.md"
    for path in (timer_path, service_path, readme_path):
        assert path.is_file(), f"Missing dev-host dispatch artifact: {path}"

    timer_text = timer_path.read_text(encoding="utf-8")
    assert "OnCalendar=Mon..Fri 11:30 UTC" in timer_text
    assert "OnCalendar=Mon..Fri 13:30 UTC" in timer_text
    assert "Persistent=false" in timer_text
    assert "Unit=pantheon-tw-broker-window-dispatch.service" in timer_text
    assert "WantedBy=timers.target" in timer_text

    service_text = service_path.read_text(encoding="utf-8")
    assert "Type=oneshot" in service_text
    assert "Environment=GH_PROMPT_DISABLED=1" in service_text
    assert (
        "ExecStart=/usr/bin/gh workflow run dev-tw-market-refresh.yml "
        "--repo ajoe734/pantheon --ref dev -f broker_window=true"
    ) in service_text

    readme_text = readme_path.read_text(encoding="utf-8")
    for required in (
        "pantheon-tw-refresh-dispatch.timer",
        "pantheon-tw-broker-window-dispatch.timer",
        "Mon..Fri 06:40 UTC",
        "Mon..Fri 07:40 UTC",
        "Mon..Fri 10:50 UTC",
        "Mon..Sat 07:30 Asia/Taipei",
        "Mon..Sat 08:25 Asia/Taipei",
        "Mon..Fri 11:30 UTC",
        "Mon..Fri 13:30 UTC",
        "Persistent=false",
        "systemctl --user daemon-reload",
        "systemctl --user enable --now pantheon-tw-broker-window-dispatch.timer",
        "systemctl --user disable --now pantheon-tw-broker-window-dispatch.timer",
    ):
        assert required in readme_text, f"Missing expected entry in deploy/dev-host/README.md: {required}"


# --- TW-REFRESH-BROKER-WINDOW-ROOT-LEASE-GAP-20261208 -----------------------
# Dedicated broker window must not take the shared lease while any nonprod-deploy.yml
# run is queued/waiting/in_progress (including between deploy-dev release and admit/acceptance).


def test_root_48039381445_gap_between_deploy_and_admit_does_not_acquire_until_completed(tmp_path: Path) -> None:
    # Exact 2026-12-08 Root 48039381445 timeline:
    # - deploy-dev ran 10:39:02Z..11:28:54Z and released the shared lease at 11:28:54Z
    # - coordinate-dev-release ("Admit and switch") started 11:30:55Z..12:28:17Z (no lease of its own)
    # - 11:30:00Z broker_window dispatches into the 11:28:54Z..11:30:55Z gap while the lease is FREE
    #   and Root 48039381445 is still in_progress until 12:28:17Z.
    from datetime import datetime, timedelta, timezone

    dispatch_start = datetime(2026, 12, 8, 11, 30, 0, tzinfo=timezone.utc)
    root_completed_at = datetime(2026, 12, 8, 12, 28, 17, tzinfo=timezone.utc)
    root_url = "https://github.com/ajoe734/pantheon/actions/runs/48039381445"

    def responder(req_index: int, rec: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        assert rec["path"] == "/repos/ajoe734/pantheon/actions/workflows/nonprod-deploy.yml/runs?per_page=100"
        assert rec["authorization"] == "Bearer ghs_test_job_token"
        sim_now = dispatch_start + timedelta(seconds=60 * req_index)
        status = "in_progress" if sim_now < root_completed_at else "completed"
        payload = {
            "total_count": 1,
            "workflow_runs": [
                {"id": 48039381445, "status": status, "html_url": root_url},
            ],
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(payload)

    details: dict[str, Any] = {}
    # Fake lease CLI models a FREE lease throughout the gap (returns exit 0 whenever called).
    proc, acquires = _run_lease_step(
        tmp_path,
        "broker_window",
        "2026-12-08T11:30:00Z",
        deploy_responder=responder,
        record_details=details,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # Polls at 11:30..12:28 (59 polls while Root 48039381445 is in_progress), then acquires on poll #60 at 12:29:00Z.
    assert len(details["deploy_requests"]) == 60
    assert len(details["sleeps"]) == 59
    assert all(s == 60.0 for s in details["sleeps"])
    assert sum(details["sleeps"]) == 3540.0 <= 3600.0
    # Zero acquire calls during the 11:28:54Z..11:30:55Z gap or while Root 48039381445 ran; 1 acquire after completion.
    assert len(acquires) == 1
    argv = json.loads(acquires[0])
    assert argv[0] == "acquire"
    assert argv[argv.index("--wait-seconds") + 1] == "0"
    assert root_url in proc.stderr


@pytest.mark.parametrize("active_status", ["queued", "waiting", "in_progress"])
def test_dedicated_broker_window_blocks_on_active_deploy_statuses_then_acquires(
    tmp_path: Path, active_status: str
) -> None:
    run_url = "https://github.com/ajoe734/pantheon/actions/runs/48099999001"

    def responder(req_index: int, _rec: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        status = active_status if req_index < 2 else "completed"
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"workflow_runs": [{"id": 48099999001, "status": status, "html_url": run_url}]}),
        )

    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        tmp_path,
        "broker_window",
        "2026-12-08T13:30:00Z",
        deploy_responder=responder,
        record_details=details,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(details["deploy_requests"]) == 3
    assert details["sleeps"] == [60.0, 60.0]
    assert len(acquires) == 1
    argv = json.loads(acquires[0])
    assert argv[argv.index("--wait-seconds") + 1] == "0"


def test_dedicated_broker_window_waits_for_non_deploy_lease_holder_release_and_acquires(tmp_path: Path) -> None:
    holder = "pantheon:ajoe734/pantheon:48077777001:1"
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        tmp_path,
        "broker_window",
        "2026-12-08T13:30:00Z",
        acquire_busy_holder=holder,
        acquire_busy_until="2026-12-08T13:33:00Z",
        acquire_busy_attempts=2,
        record_details=details,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(details["deploy_requests"]) == 3
    assert details["sleeps"] == [60.0, 60.0]
    assert len(acquires) == 3
    assert all(json.loads(a)[json.loads(a).index("--wait-seconds") + 1] == "0" for a in acquires)


@pytest.mark.parametrize(
    ("now_iso", "expected_wait", "expected_sleeps", "status"),
    [
        ("2026-12-08T11:30:00Z", 3600, 60, "in_progress"),
        ("2026-12-08T22:10:00Z", 539, 8, "waiting"),
    ],
)
def test_dedicated_broker_window_clamp_exhaustion_names_blocking_deploy_run_url(
    tmp_path: Path, now_iso: str, expected_wait: int, expected_sleeps: int, status: str
) -> None:
    run_url = "https://github.com/ajoe734/pantheon/actions/runs/48039381445"

    def responder(_req_index: int, _rec: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"workflow_runs": [{"id": 48039381445, "status": status, "html_url": run_url}]}),
        )

    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        tmp_path,
        "broker_window",
        now_iso,
        deploy_responder=responder,
        record_details=details,
    )
    assert proc.returncode == 75
    assert acquires == []
    assert len(details["sleeps"]) == expected_sleeps
    assert all(s == 60.0 for s in details["sleeps"])
    assert sum(details["sleeps"]) <= expected_wait
    assert len(details["deploy_requests"]) == expected_sleeps + 1
    summary = (tmp_path / "step_summary.md").read_text(encoding="utf-8")
    assert run_url in summary
    assert f"({status})" in summary
    assert f"waited up to {expected_wait}s" in summary
    assert "exit 75" in summary
    assert "durable cursor" in summary


@pytest.mark.parametrize(
    ("case_name", "status_code", "headers", "body", "extra_env", "expected_fragment"),
    [
        ("http_500", 500, {"Content-Type": "application/json"}, '{"message":"Internal Server Error"}', {}, "HTTP 500"),
        (
            "rate_limit_403",
            403,
            {"Content-Type": "application/json", "X-RateLimit-Remaining": "0", "Retry-After": "90"},
            '{"message":"API rate limit exceeded"}',
            {},
            "HTTP 403 rate limit",
        ),
        (
            "rate_limit_429",
            429,
            {"Content-Type": "application/json", "Retry-After": "60"},
            '{"message":"secondary rate limit"}',
            {},
            "HTTP 429 rate limit",
        ),
        ("malformed_json", 200, {"Content-Type": "application/json"}, "{truncated", {}, "malformed JSON"),
        ("missing_workflow_runs", 200, {"Content-Type": "application/json"}, '{"total_count": 0}', {}, "missing workflow_runs"),
        ("missing_token", 200, {"Content-Type": "application/json"}, '{"workflow_runs": []}', {"GITHUB_TOKEN": ""}, "missing GITHUB_TOKEN"),
    ],
)
def test_dedicated_broker_window_deploy_run_state_read_failures_fail_closed_exit_75(
    tmp_path: Path,
    case_name: str,
    status_code: int,
    headers: dict[str, str],
    body: str,
    extra_env: dict[str, str],
    expected_fragment: str,
) -> None:
    case_dir = tmp_path / case_name
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        case_dir,
        "broker_window",
        "2026-12-08T11:30:00Z",
        extra_env=extra_env,
        deploy_responder=lambda _i, _r: (status_code, headers, body),
        record_details=details,
    )
    assert proc.returncode == 75
    assert acquires == [], f"Must never acquire lease on deploy run-state read failure ({case_name})"
    assert details["sleeps"] == []
    summary = (case_dir / "step_summary.md").read_text(encoding="utf-8")
    assert "exit 75" in summary
    assert "deploy run-state read failed" in summary
    assert expected_fragment in summary
    assert "durable cursor" in summary


@pytest.mark.parametrize(
    ("schedule", "now_iso", "force"),
    [
        ("", "2026-12-08T06:40:00Z", "false"),
        ("", "2026-12-08T07:40:00Z", "true"),
        ("", "2026-12-08T10:50:00Z", "true"),
        ("", "2026-12-07T23:30:00Z", "true"),
        ("", "2026-12-08T00:25:00Z", "true"),
        ("0 7 * * 1-5", "2026-12-08T07:00:00Z", "false"),
        ("0 8 * * 1-5", "2026-12-08T08:00:00Z", "false"),
        ("30 10 * * 1-5", "2026-12-08T10:30:00Z", "false"),
        ("30 12 * * 1-5", "2026-12-08T12:30:00Z", "false"),
    ],
)
def test_ordinary_slots_and_force_check_deploy_run_state_and_delegate_zero_wait_acquire(
    tmp_path: Path, schedule: str, now_iso: str, force: str
) -> None:
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        tmp_path,
        schedule,
        now_iso,
        extra_env={"FORCE_REFRESH": force},
        record_details=details,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(details["deploy_requests"]) == 1, "Non-broker slots must check deploy run state before acquiring"
    assert details["sleeps"] == []
    assert len(acquires) == 1
    assert details["acquire_envs"] == [{"has_github_token": False, "has_lease_token": True}]
    argv = json.loads(acquires[0])
    assert argv[0] == "acquire"
    assert argv[argv.index("--wait-seconds") + 1] == "0"
    assert argv[argv.index("--poll-seconds") + 1] == "5"


def test_lease_step_uses_job_token_no_new_secret_and_isolates_token_from_pinned_lease_cli(tmp_path: Path) -> None:
    wf_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    lease_step = steps["lease"]
    assert lease_step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert lease_step["env"]["PANTHEON_ENVIRONMENT_LEASE_TOKEN"] == "${{ secrets.COORDINATION_REPO_TOKEN }}"
    # Confirm no new secrets were added to the workflow.
    secrets_used = set(re.findall(r"secrets\.([A-Z0-9_]+)", wf_text))
    assert secrets_used == {
        "DEV_DEPLOY_SSH_PRIVATE_KEY",
        "COORDINATION_REPO_TOKEN",
        "FINMIND_API_TOKEN",
        "PANTHEON_COLLECTOR_BUNDLE_TOKEN",
    }
    # Confirm pinned lease controller commit and SHA256 verification remain untouched.
    assert "6619ff9c08273afc72fbf1984106b488ba9b2741" in lease_step["run"]
    assert "81dcaf21c3c0751aed5569ce172e2956c5717a625717f5513df22c04ea8f35c6" in lease_step["run"]
    assert "cd7a574a3690ccc9c3bd58798ca0d7408c79fd30ab42bdfdb1428e7f95c80eb9" in lease_step["run"]
    # Confirm GITHUB_TOKEN is stripped from the pinned lease CLI subprocess environment.
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(tmp_path, "broker_window", "2026-12-08T11:30:00Z", record_details=details)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(acquires) == 1
    assert details["acquire_envs"] == [{"has_github_token": False, "has_lease_token": True}]


def test_kbar_1m_step_is_non_blocking_post_close_and_reuses_the_bounded_lane():
    steps = _load_workflow()["jobs"]["refresh"]["steps"]
    ids = [s.get("id") for s in steps]
    step = next(s for s in steps if s.get("id") == "finmind_kbar_1m_refresh")
    assert step["continue-on-error"] is True
    env = step["env"]
    # connector id / dataset come from --connector-id / --dataset (deploy script exports them); the
    # fixed-env contract only allows a closed set of SOURCE_INGEST_BOUNDED_CONNECTOR_ID values.
    assert "SOURCE_INGEST_BOUNDED_CONNECTOR_ID" not in env
    assert env["PANTHEON_COLLECTOR_HOST"] == "${{ vars.PANTHEON_COLLECTOR_HOST }}"
    assert env["PANTHEON_COLLECTOR_BUNDLE_TOKEN"] == "${{ secrets.PANTHEON_COLLECTOR_BUNDLE_TOKEN }}"
    assert env["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "api.finmindtrade.com"
    assert env["FINMIND_API_TOKEN"] == "${{ secrets.FINMIND_API_TOKEN }}"
    run = step["run"]
    assert "--non-blocking" in run and "--connector-id tw-finmind-kbar-1m" in run
    assert "--allowed-hosts api.finmindtrade.com --dataset tw_price_1m" in run
    assert "missing_credential" in run and run.rstrip().endswith("exit 0")
    assert 'echo "${FINMIND_API_TOKEN}"' not in run
    # post-close slots only: never the 07:00Z / 08:00Z morning crons or the dedicated broker window
    cond = step["if"]
    for slot in ("'0 7 * * 1-5'", "'0 8 * * 1-5'", "'broker_window'"):
        assert f"env.REFRESH_SLOT != {slot}" in cond
    # layout: after the official refresh and the fundamentals step, before re-arm and the steady restore
    assert ids.index("refresh") < ids.index("taifex_refresh") < ids.index("finmind_kbar_1m_refresh")
    assert ids.index("finmind_kbar_1m_refresh") < ids.index("finmind_refresh") < ids.index("finmind_fundamentals_refresh")
    assert ids.index("finmind_kbar_1m_refresh") < ids.index("steady_check")
    # 0 new cron schedules, 0 new jobs
    wf = _load_workflow()
    assert len(wf[True]["schedule"]) == 4 and list(wf["jobs"]) == ["refresh"]
    # the official close refresh and the lease release do not depend on the KBar outcome
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "steps.finmind_kbar_1m_refresh.outcome" not in text
    assert "tw-finmind-kbar-1m-refresh-outcome.json" in text


def test_kbar_1m_step_distinguishes_skip_reasons_and_writes_summary_line():
    wf = yaml.safe_load((ROOT / ".github/workflows/dev-tw-market-refresh.yml").read_text())
    step = next(st for st in next(iter(wf["jobs"].values()))["steps"] if st.get("id") == "finmind_kbar_1m_refresh")
    run = step["run"]
    assert "run_plan_has_no_finmind" in run and "missing_credential" in run
    assert run.index('skip_reason="missing_credential"') < run.index('skip_reason="run_plan_has_no_finmind"')
    assert run.count("GITHUB_STEP_SUMMARY") >= 2 and "FinMind KBar 1m (non-blocking)" in run
    assert step["continue-on-error"] is True and run.rstrip().endswith("exit 0")


def test_kbar_1m_step_pre_ssh_clock_skip_and_rc_file_lease_isolation():
    wf = _load_workflow()
    step = next(st for st in wf["jobs"]["refresh"]["steps"] if st.get("id") == "finmind_kbar_1m_refresh")
    run = step["run"]
    guard = run.index(".lease-controller/scripts/run_with_dev_environment_lease.sh")
    # cheap local Taipei clock skip happens before any SSH/lease work
    clock = run.index("TZ=Asia/Taipei date +%H%M")
    assert clock < guard and 'skip_reason="not_yet_published_before_1550_taipei"' in run
    assert run.index('skip_reason="not_yet_published_before_1550_taipei"') < guard
    # RC_FILE pattern: the guarded bash -c always exits 0 so a KBar failure never quarantines the lease
    assert 'export RC_FILE="${rc_file}"' in run
    inner = run[guard:]
    assert 'echo "${rc}" > "${RC_FILE}"' in inner
    assert inner.index('echo "${rc}" > "${RC_FILE}"') < inner.index("exit 0\n  '")
    assert "|| rc=$?" in inner and '< "${rc_file}"' in run


def test_kbar_1m_runs_before_the_broker_window_imminent_guard():
    import subprocess
    # routine 10:50Z dispatch: preflight starts ~10:56Z after taifex_refresh -> proceeds; 11:09Z -> skip
    py = (ROOT / "scripts/finmind_kbar_1m_preflight.py").read_text(encoding="utf-8")
    assert "broker_window_imminent" in py
    def verdict(now):
        env = {**os.environ, "PANTHEON_REFRESH_PREFLIGHT_NOW": now, "PYTHONPATH": str(ROOT)}
        out = subprocess.run([sys.executable, "-c", py], env=env, capture_output=True, text=True, cwd=ROOT).stdout
        return json.loads(out.strip().splitlines()[-1])
    assert verdict("2026-12-09T10:56:00Z")["status"] == "proceed"
    late = verdict("2026-12-09T11:09:00Z")
    assert (late["status"], late["reason"]) == ("skipped", "broker_window_imminent")


# --- TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221 -------------------------
# End-to-end controllable-clock workflow proofs for non-broker lease contention,
# Root Deploy->Admit gap guarding, timeout safety (zero writes / unverified
# freshness), continuation recovery, and broker cutoff clamping after waiting.


@pytest.mark.parametrize(
    ("schedule", "now_iso"),
    [
        ("0 7 * * 1-5", "2026-12-18T13:44:50Z"),
        ("", "2026-12-11T10:50:00Z"),
    ],
)
def test_non_broker_root_deploy_gap_waits_within_budget_and_fetches_once(
    tmp_path: Path, schedule: str, now_iso: str
) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    root_url = "https://github.com/ajoe734/pantheon/actions/runs/50303849844"

    def responder(req_index: int, rec: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        assert rec["path"] == "/repos/ajoe734/pantheon/actions/workflows/nonprod-deploy.yml/runs?per_page=100"
        status = "in_progress" if req_index < 5 else "completed"
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"workflow_runs": [{"id": 50303849844, "status": status, "html_url": root_url}]}),
        )

    details: dict[str, Any] = {}
    lease_proc, acquires = _run_lease_step(
        tmp_path / "lease",
        schedule,
        now_iso,
        deploy_responder=responder,
        record_details=details,
    )
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert details["sleeps"] == [60.0] * 5
    assert len(details["deploy_requests"]) == 6
    assert len(acquires) == 1
    assert json.loads(acquires[0])[json.loads(acquires[0]).index("--wait-seconds") + 1] == "0"
    assert root_url in lease_proc.stderr

    # Downstream plan -> refresh -> steady_check -> summarize fetches official market exactly once.
    plan_out = tmp_path / "plan_out"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", now_iso)
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {**os.environ, "SCHEDULE": schedule, "HAS_FINMIND_TOKEN": "true", "GITHUB_OUTPUT": str(plan_out)},
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)

    deploy_ok = """import json, os, sys
a = sys.argv[1:]
cid = a[a.index('--connector-id') + 1] if '--connector-id' in a else ('steady' if '--steady-check' in a else 'tw-twse-tpex-official-market')
open(os.environ['CALLS'], 'a').write(cid + '\\n')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
sys.exit(0)
"""
    work = tmp_path / "exec"
    env = _layout(work, deploy_ok)
    _install_fixed_clock_summary_shim(work / "scripts", now_iso)
    env.update(
        SCHEDULE=schedule,
        PANTHEON_RUN_HOSTS=plan["hosts"],
        PANTHEON_RUN_FINMIND=plan["finmind"],
        PANTHEON_RUN_MAX_RECORDS=plan["max_records"],
    )
    refresh_proc = _run(steps["refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/tw-refresh-outcome.json")})
    assert refresh_proc.returncode == 0, refresh_proc.stdout + refresh_proc.stderr
    steady_proc = _run(
        steps["steady_check"]["run"],
        work,
        {
            **env,
            "STEADY_CHECK_OUTPUT_PATH": str(work / "temp/steady-restore-check.json"),
            "REFRESH_OUTCOME_PATH": str(work / "temp/tw-refresh-outcome.json"),
        },
    )
    assert steady_proc.returncode == 0, steady_proc.stdout + steady_proc.stderr
    calls = (work / "calls").read_text(encoding="utf-8").splitlines()
    assert calls.count("tw-twse-tpex-official-market") == 1
    assert calls.count("steady") == 1
    rc_sum, out_sum, table = _run_summary(work / "temp", {"refresh": "success", "steady_check": "success"})
    assert rc_sum == 0, out_sum
    assert "**Result: all statuses passing**" in table


def test_non_broker_holder_release_within_budget_acquires_and_fetches_once(tmp_path: Path) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    holder = "pantheon:ajoe734/pantheon:50305375311:1"
    details: dict[str, Any] = {}
    lease_proc, acquires = _run_lease_step(
        tmp_path / "lease",
        "0 8 * * 1-5",
        "2026-12-18T14:29:33Z",
        acquire_busy_holder=holder,
        acquire_busy_until="2026-12-18T14:34:23Z",
        acquire_busy_attempts=3,
        record_details=details,
    )
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert details["sleeps"] == [60.0, 60.0, 60.0]
    assert len(acquires) == 4
    assert all(json.loads(a)[json.loads(a).index("--wait-seconds") + 1] == "0" for a in acquires)

    deploy_ok = """import json, os, sys
a = sys.argv[1:]
cid = 'steady' if '--steady-check' in a else 'tw-twse-tpex-official-market'
open(os.environ['CALLS'], 'a').write(cid + '\\n')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
sys.exit(0)
"""
    work = tmp_path / "exec"
    env = _layout(work, deploy_ok)
    _install_fixed_clock_summary_shim(work / "scripts", "2026-12-18T14:32:33Z")
    env.update(
        SCHEDULE="0 8 * * 1-5",
        PANTHEON_RUN_HOSTS="openapi.twse.com.tw,www.tpex.org.tw",
        PANTHEON_RUN_FINMIND="false",
        PANTHEON_RUN_MAX_RECORDS="3000",
    )
    assert _run(steps["refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/tw-refresh-outcome.json")}).returncode == 0
    assert (work / "calls").read_text(encoding="utf-8").splitlines() == ["tw-twse-tpex-official-market"]


@pytest.mark.parametrize("blocker_kind", ["active_deploy", "busy_holder"])
def test_non_broker_lease_timeout_writes_nothing_does_not_claim_freshness_and_continuation_succeeds(
    tmp_path: Path, blocker_kind: str
) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    # Every downstream step after lease requires steps.lease.outcome == 'success'.
    for step_id in ("heartbeat", "plan", "steady_check"):
        assert "steps.lease.outcome == 'success'" in steps[step_id]["if"]

    root_url = "https://github.com/ajoe734/pantheon/actions/runs/50303849844"
    holder = "pantheon:ajoe734/pantheon:50305375311:1"
    run1_dir = tmp_path / "run1"
    details1: dict[str, Any] = {}
    if blocker_kind == "active_deploy":
        proc1, acquires1 = _run_lease_step(
            run1_dir,
            "0 7 * * 1-5",
            "2026-12-18T13:44:50Z",
            deploy_responder=lambda _i, _r: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"workflow_runs": [{"id": 50303849844, "status": "in_progress", "html_url": root_url}]}),
            ),
            record_details=details1,
        )
        assert acquires1 == []
    else:
        proc1, acquires1 = _run_lease_step(
            run1_dir,
            "0 8 * * 1-5",
            "2026-12-18T14:29:33Z",
            acquire_busy_holder=holder,
            acquire_busy_until="2026-12-18T15:10:00Z",
            record_details=details1,
        )
        assert len(acquires1) == 31

    assert proc1.returncode == 75
    assert len(details1["sleeps"]) == 30 and sum(details1["sleeps"]) == 1800.0
    gh_out = (run1_dir / "gh_output").read_text(encoding="utf-8") if (run1_dir / "gh_output").exists() else ""
    assert "ld=" not in gh_out
    summary1 = (run1_dir / "step_summary.md").read_text(encoding="utf-8")
    assert "exit 75" in summary1
    assert "waited up to 1800s" in summary1
    assert (root_url if blocker_kind == "active_deploy" else holder) in summary1
    assert "no data written, source freshness unverified" in summary1
    assert "all statuses passing" not in summary1
    assert "completed" not in summary1

    outcome_file1 = run1_dir / "runner_temp" / "tw-refresh-outcome.json"
    assert outcome_file1.is_file()
    raw_bytes1 = outcome_file1.read_bytes()
    assert len(raw_bytes1) <= 4096
    receipt1 = json.loads(raw_bytes1.decode("utf-8"))
    assert receipt1["schema_version"] == "tw_refresh_lease_outcome.v1"
    assert receipt1["outcome_kind"] == "lease_admission"
    assert receipt1["status"] == "not_run"
    assert receipt1["exit_code"] == 75
    assert receipt1["lease_acquired"] is False
    assert receipt1["data_written"] is False
    assert receipt1["source_freshness_verified"] is False
    assert receipt1["current_run"]["run_id"] == "46770364252"
    assert receipt1["current_run"]["run_attempt"] == "1"
    if blocker_kind == "active_deploy":
        assert receipt1["reason"] == "lease_blocked_by_active_deploy"
        assert receipt1["blocker"]["deploy_run_id"] == "50303849844"
        assert receipt1["blocker"]["deploy_run_url"] == root_url
        assert receipt1["blocker"]["deploy_run_status"] == "in_progress"
    else:
        assert receipt1["reason"] == "lease_busy"
        assert receipt1["blocker"]["holder_verified"] is True
        assert receipt1["blocker"]["holder_owner"] == holder
        assert receipt1["blocker"]["holder_mode"] == "deployment"
        assert receipt1["blocker"]["holder_expires_at"] == "2026-12-18T15:10:00Z"

    # Run the real Summarize refresh outcomes step with LEASE_OUTCOME=failure and all downstream steps skipped.
    summary_step = _step("Summarize refresh outcomes")
    sum1_file = run1_dir / "job_summary_after_lease_fail.md"
    sum1_proc = _run(
        summary_step["run"],
        run1_dir,
        {
            **os.environ,
            "OUTCOMES_DIR": str(run1_dir / "runner_temp"),
            "GITHUB_STEP_SUMMARY": str(sum1_file),
            "LEASE_OUTCOME": "failure",
            "TAIFEX_REFRESH_OUTCOME": "skipped",
            "FINMIND_REFRESH_OUTCOME": "skipped",
            "REFRESH_OUTCOME": "skipped",
            "CHIP_REFRESH_OUTCOME": "skipped",
            "FUNDAMENTALS_REFRESH_OUTCOME": "skipped",
            "STEADY_CHECK_OUTCOME": "skipped",
            "BROKER_WINDOW_OPEN": "",
            "BROKER_PREFLIGHT_COMPLETE": "",
            "SCHEDULE": "0 7 * * 1-5" if blocker_kind == "active_deploy" else "0 8 * * 1-5",
        },
    )
    assert sum1_proc.returncode == 1
    sum1_table = sum1_file.read_text(encoding="utf-8")
    assert "**Result: FAILED**" in sum1_table
    assert "**Result: all statuses passing**" not in sum1_table
    assert "| refresh_execution | check | not_run |" in sum1_table
    assert "| Acquire shared dev environment lease | step | failure | lease not acquired (exit 75) | no |" in sum1_table
    assert sum1_table.count(receipt1["reason"]) == 2
    assert sum(1 for line in sum1_table.splitlines() if line.startswith("| ") and receipt1["reason"] in line) == 1
    assert "no data written, source freshness unverified" in sum1_table
    assert receipt1["reason"] in sum1_table
    assert ("50303849844" if blocker_kind == "active_deploy" else holder) in sum1_table
    assert "run=46770364252/1" in sum1_table
    assert "| connector |" not in sum1_table

    # Run #2: continuation after blocker clears acquires immediately and fetches once.
    run2_dir = tmp_path / "run2"
    details2: dict[str, Any] = {}
    proc2, acquires2 = _run_lease_step(
        run2_dir,
        "0 7 * * 1-5" if blocker_kind == "active_deploy" else "0 8 * * 1-5",
        "2026-12-18T14:20:00Z",
        record_details=details2,
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert details2["sleeps"] == []
    assert len(acquires2) == 1
    assert "ld=" in (run2_dir / "gh_output").read_text(encoding="utf-8")
    assert not (run2_dir / "runner_temp" / "tw-refresh-outcome.json").exists()

    deploy_ok = """import json, os, sys
a = sys.argv[1:]
cid = 'steady' if '--steady-check' in a else 'tw-twse-tpex-official-market'
open(os.environ['CALLS'], 'a').write(cid + '\\n')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
sys.exit(0)
"""
    work = tmp_path / "exec2"
    env = _layout(work, deploy_ok)
    _install_fixed_clock_summary_shim(work / "scripts", "2026-12-18T14:20:00Z")
    env.update(
        SCHEDULE="0 7 * * 1-5",
        PANTHEON_RUN_HOSTS="openapi.twse.com.tw,www.tpex.org.tw",
        PANTHEON_RUN_FINMIND="false",
        PANTHEON_RUN_MAX_RECORDS="3000",
    )
    assert _run(steps["refresh"]["run"], work, {**env, "REFRESH_OUTPUT_PATH": str(work / "temp/tw-refresh-outcome.json")}).returncode == 0
    assert _run(
        steps["steady_check"]["run"],
        work,
        {
            **env,
            "STEADY_CHECK_OUTPUT_PATH": str(work / "temp/steady-restore-check.json"),
            "REFRESH_OUTCOME_PATH": str(work / "temp/tw-refresh-outcome.json"),
        },
    ).returncode == 0
    calls2 = (work / "calls").read_text(encoding="utf-8").splitlines()
    assert calls2.count("tw-twse-tpex-official-market") == 1
    rc_sum2, out_sum2, table2 = _run_summary(work / "temp", {"refresh": "success", "steady_check": "success"})
    assert rc_sum2 == 0, out_sum2
    assert "**Result: all statuses passing**" in table2


@pytest.mark.parametrize(
    ("case_name", "status_code", "headers", "body", "extra_env", "expected_fragment"),
    [
        ("http_500", 500, {"Content-Type": "application/json"}, '{"message":"Internal Server Error"}', {}, "HTTP 500"),
        (
            "rate_limit_403",
            403,
            {"Content-Type": "application/json", "X-RateLimit-Remaining": "0", "Retry-After": "90"},
            '{"message":"API rate limit exceeded"}',
            {},
            "HTTP 403 rate limit",
        ),
        (
            "rate_limit_429",
            429,
            {"Content-Type": "application/json", "Retry-After": "60"},
            '{"message":"secondary rate limit"}',
            {},
            "HTTP 429 rate limit",
        ),
        ("malformed_json", 200, {"Content-Type": "application/json"}, "{truncated", {}, "malformed JSON"),
        ("missing_token", 200, {"Content-Type": "application/json"}, '{"workflow_runs": []}', {"GITHUB_TOKEN": ""}, "missing GITHUB_TOKEN"),
    ],
)
def test_non_broker_deploy_run_state_read_failures_fail_closed_exit_75(
    tmp_path: Path,
    case_name: str,
    status_code: int,
    headers: dict[str, str],
    body: str,
    extra_env: dict[str, str],
    expected_fragment: str,
) -> None:
    case_dir = tmp_path / case_name
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        case_dir,
        "0 7 * * 1-5",
        "2026-12-18T13:44:50Z",
        extra_env=extra_env,
        deploy_responder=lambda _i, _r: (status_code, headers, body),
        record_details=details,
    )
    assert proc.returncode == 75
    assert acquires == []
    assert details["sleeps"] == []
    summary = (case_dir / "step_summary.md").read_text(encoding="utf-8")
    assert "exit 75" in summary
    assert "deploy run-state read failed" in summary
    assert expected_fragment in summary
    assert "no data written, source freshness unverified" in summary


def test_ordinary_dispatch_waiting_across_broker_cutoff_suppresses_broker_in_plan(tmp_path: Path) -> None:
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    root_url = "https://github.com/ajoe734/pantheon/actions/runs/50303849844"

    def responder(req_index: int, _rec: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        status = "in_progress" if req_index < 10 else "completed"
        return (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"workflow_runs": [{"id": 50303849844, "status": status, "html_url": root_url}]}),
        )

    details: dict[str, Any] = {}
    lease_proc, acquires = _run_lease_step(
        tmp_path / "lease",
        "",
        "2026-12-18T22:55:00Z",
        deploy_responder=responder,
        record_details=details,
    )
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert details["sleeps"] == [60.0] * 10
    assert len(acquires) == 1

    # After 10 min wait, clock is 23:05:00Z -> broker window closed (1500s crosses 23:25Z quiet cutoff).
    plan_out = tmp_path / "plan_out"
    _install_fixed_clock_summary_shim(tmp_path / "scripts", "2026-12-18T23:05:00Z")
    plan_proc = _run(
        steps["plan"]["run"],
        tmp_path,
        {**os.environ, "SCHEDULE": "", "HAS_FINMIND_TOKEN": "true", "GITHUB_OUTPUT": str(plan_out)},
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = dict(line.split("=", 1) for line in plan_out.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert plan["broker_window_open"] == "false"
    hosts = set(plan["hosts"].split(","))
    assert "storage.googleapis.com" not in hosts
    assert {"openapi.twse.com.tw", "www.tpex.org.tw", "openapi.taifex.com.tw", "www.taifex.com.tw"} <= hosts


def test_workflow_job_timeout_preserves_steady_restore_headroom_after_contention() -> None:
    from scripts import tw_refresh_outcome_summary as summary
    from scripts.test_dev_tw_market_refresh import _eval_gha_expr

    wf = _load_workflow()
    job_timeout = wf["jobs"]["refresh"]["timeout-minutes"]
    steps = {s.get("id"): s for s in wf["jobs"]["refresh"]["steps"] if s.get("id")}
    fm = steps["finmind_refresh"]
    non_broker_wait_min = summary.NON_BROKER_LEASE_MAX_WAIT_SECONDS // 60
    dedicated_wait_min = summary.DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS // 60
    preflight_min = steps["broker_preflight"]["timeout-minutes"]
    kbar_min = steps["finmind_kbar_1m_refresh"]["timeout-minutes"]
    ordinary_broker_min = _eval_gha_expr(
        fm["timeout-minutes"], event_name="workflow_dispatch", schedule=None, broker_window=False, refresh_slot=""
    )
    dedicated_broker_min = _eval_gha_expr(
        fm["timeout-minutes"], event_name="workflow_dispatch", schedule=None, broker_window=True, refresh_slot="broker_window"
    )
    chip_min = steps["chip_refresh"]["timeout-minutes"]
    fundamentals_min = steps["finmind_fundamentals_refresh"]["timeout-minutes"]
    steady_min = steps["steady_check"]["timeout-minutes"]

    assert (non_broker_wait_min, kbar_min, ordinary_broker_min, dedicated_broker_min, chip_min, fundamentals_min, steady_min, preflight_min) == (
        30, 20, 15, 48, 90, 15, 10, 2
    )
    ordinary_combined = non_broker_wait_min + kbar_min + ordinary_broker_min + chip_min + fundamentals_min + steady_min
    assert ordinary_combined == 180
    assert job_timeout >= ordinary_combined + 15
    assert job_timeout - ordinary_combined == 30

    morning_combined = non_broker_wait_min + chip_min + steady_min
    afternoon_combined = non_broker_wait_min + kbar_min + fundamentals_min + steady_min
    dedicated_combined = preflight_min + dedicated_wait_min + dedicated_broker_min + steady_min
    dedicated_admission_combined = preflight_min + (
        summary.DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS + summary.DEDICATED_BROKER_LEASE_BUDGET_SECONDS
    ) / 60
    assert morning_combined == 130 < job_timeout
    assert afternoon_combined == 75 < job_timeout
    assert dedicated_combined == 120 < job_timeout
    assert dedicated_admission_combined == 127 < job_timeout


@pytest.mark.parametrize("skip_reason", ["holiday", "weekend"])
def test_mixed_nontrading_day_catchup_and_skip_outcomes_pass_without_new_schedules(
    tmp_path: Path, skip_reason: str
) -> None:
    """TW-CHIP-REFRESH-NONTRADING-DAY-CATCHUP-20261227: existing schedules stay unchanged (4 crons, 1 job)
    and mixed catchup (completed) + already-complete (skipped/holiday|weekend) chip outcomes stay green."""
    wf = _load_workflow()
    on = wf.get("on") or wf[True]
    assert len(on["schedule"]) == 4
    assert list(wf["jobs"]) == ["refresh"]

    env = _layout(
        tmp_path,
        """import json, os, sys
a = sys.argv[1:]
cid = a[a.index('--connector-id') + 1] if '--connector-id' in a else ('steady' if '--steady-check' in a else 'tw-twse-tpex-official-market')
out = a[a.index('--output') + 1]
if '--steady-check' in a:
    json.dump({'mode': 'collector_steady_pull', 'reason': '', 'status': 'healthy'}, open(out, 'w'))
elif cid == 'tw-official-twse-margin-balances':
    json.dump({'connector_id': cid, 'log': '', 'reason': 'refreshed', 'status': 'completed'}, open(out, 'w'))
else:
    json.dump({'connector_id': cid, 'log': '', 'reason': os.environ['SKIP_REASON'], 'status': 'skipped'}, open(out, 'w'))
sys.exit(0)
""",
    )
    env["SKIP_REASON"] = skip_reason
    env["PANTHEON_RUN_HOSTS"] = "openapi.twse.com.tw,www.tpex.org.tw,openapi.taifex.com.tw,www.taifex.com.tw"
    env["PANTHEON_RUN_FINMIND"] = "false"
    env["PANTHEON_RUN_MAX_RECORDS"] = "3000"

    chip_proc = _run(_step("Taiwan chip refresh")["run"], tmp_path, env)
    assert chip_proc.returncode == 0, chip_proc.stdout + chip_proc.stderr
    assert not (tmp_path / "heartbeat-failure.json").exists()
    check_proc = _run(
        _step("steady source-ingest posture")["run"],
        tmp_path,
        {
            **env,
            "STEADY_CHECK_OUTPUT_PATH": str(tmp_path / "temp/steady-restore-check.json"),
            "REFRESH_OUTCOME_PATH": str(tmp_path / "temp/tw-refresh-outcome.json"),
        },
    )
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr
    rc, out, table = _run_summary(tmp_path / "temp", {"chip_refresh": "success", "steady_check": "success"})
    assert rc == 0, out
    assert "tw-official-twse-margin-balances" in table and "completed" in table
    assert "skipped" in table and skip_reason in table


# --- TW-MARKET-REFRESH-LEASE-NOT-RUN-L09-20261230 ---------------------------
# Offline workflow replays for 2026-12-30 active deploy contention timeouts,
# 120s release / 2026-12-31 wait-then-acquire control, read/CLI failures with
# secret redaction, broker quiet-window refusal, and lease-failure step gating.


def _run_summary_step_with_lease(
    work_dir: Path,
    outcomes_dir: Path,
    *,
    lease_outcome: str,
    schedule: str,
    downstream: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    summary_step = _step("Summarize refresh outcomes")
    summary_file = work_dir / "job_summary.md"
    down = downstream or {
        "TAIFEX_REFRESH_OUTCOME": "skipped",
        "FINMIND_REFRESH_OUTCOME": "skipped",
        "REFRESH_OUTCOME": "skipped",
        "CHIP_REFRESH_OUTCOME": "skipped",
        "FUNDAMENTALS_REFRESH_OUTCOME": "skipped",
        "STEADY_CHECK_OUTCOME": "skipped",
    }
    proc = _run(
        summary_step["run"],
        work_dir,
        {
            **os.environ,
            "OUTCOMES_DIR": str(outcomes_dir),
            "GITHUB_STEP_SUMMARY": str(summary_file),
            "LEASE_OUTCOME": lease_outcome,
            "BROKER_WINDOW_OPEN": "",
            "BROKER_PREFLIGHT_COMPLETE": "",
            "SCHEDULE": schedule,
            **down,
        },
    )
    return proc, summary_file.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("run_id", "run_attempt", "schedule", "start_iso", "expected_recorded_at", "deploy_run_id"),
    [
        ("52782647346", "1", "0 8 * * 1-5", "2026-12-30T15:37:56Z", "2026-12-30T16:07:56Z", "52780879579"),
        ("52807110931", "1", "30 10 * * 1-5", "2026-12-30T17:53:54Z", "2026-12-30T18:23:54Z", "52805380193"),
    ],
)
def test_20261230_active_deploy_contention_replays_record_actual_run_and_not_run_outcome(
    tmp_path: Path,
    run_id: str,
    run_attempt: str,
    schedule: str,
    start_iso: str,
    expected_recorded_at: str,
    deploy_run_id: str,
) -> None:
    deploy_url = f"https://github.com/ajoe734/pantheon/actions/runs/{deploy_run_id}"
    details: dict[str, Any] = {}
    proc, acquires = _run_lease_step(
        tmp_path,
        schedule,
        start_iso,
        extra_env={"GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": run_attempt},
        deploy_responder=lambda _i, _r: (
            200,
            {"Content-Type": "application/json"},
            json.dumps({"workflow_runs": [{"id": int(deploy_run_id), "status": "in_progress", "html_url": deploy_url}]}),
        ),
        record_details=details,
    )
    assert proc.returncode == 75
    assert acquires == []
    assert len(details["sleeps"]) == 30 and sum(details["sleeps"]) == 1800.0
    outcome_path = tmp_path / "runner_temp" / "tw-refresh-outcome.json"
    assert outcome_path.is_file()
    raw = outcome_path.read_bytes()
    assert len(raw) <= 4096
    receipt = json.loads(raw.decode("utf-8"))
    assert receipt["status"] == "not_run"
    assert receipt["reason"] == "lease_blocked_by_active_deploy"
    assert receipt["exit_code"] == 75
    assert receipt["recorded_at"] == expected_recorded_at
    assert receipt["schedule_slot"] == schedule
    assert receipt["wait_seconds_budget"] == 1800
    assert receipt["poll_seconds"] == 60
    assert receipt["elapsed_wait_seconds"] == 1800
    assert receipt["poll_count"] == 31
    assert receipt["sleep_count"] == 30
    assert receipt["acquire_attempts"] == 0
    assert receipt["lease_acquired"] is False
    assert receipt["data_written"] is False
    assert receipt["source_freshness_verified"] is False
    assert receipt["current_run"]["run_id"] == run_id
    assert receipt["current_run"]["run_attempt"] == run_attempt
    assert receipt["current_run"]["run_url"] == f"https://github.com/ajoe734/pantheon/actions/runs/{run_id}"
    assert receipt["blocker"] == {
        "kind": "active_deploy",
        "deploy_workflow": "nonprod-deploy.yml",
        "deploy_run_id": deploy_run_id,
        "deploy_run_status": "in_progress",
        "deploy_run_url": deploy_url,
    }
    sum_proc, table = _run_summary_step_with_lease(
        tmp_path, tmp_path / "runner_temp", lease_outcome="failure", schedule=schedule
    )
    assert sum_proc.returncode == 1
    assert "| refresh_execution | check | not_run |" in table
    assert f"deploy_run={deploy_run_id} (in_progress)" in table
    assert f"run={run_id}/{run_attempt}" in table
    assert "**Result: all statuses passing**" not in table


@pytest.mark.parametrize(
    ("run_id", "schedule", "start_iso", "busy_polls", "deploy_run_id"),
    [
        ("52917462054", "", "2026-12-31T06:40:35Z", 26, "52913564215"),
        ("52999000120", "0 7 * * 1-5", "2026-12-31T07:00:00Z", 2, "52913564215"),
    ],
)
def test_120s_release_and_20261231_wait_then_acquire_control_emit_no_not_run_receipt(
    tmp_path: Path, run_id: str, schedule: str, start_iso: str, busy_polls: int, deploy_run_id: str
) -> None:
    deploy_url = f"https://github.com/ajoe734/pantheon/actions/runs/{deploy_run_id}"
    details: dict[str, Any] = {}
    lease_proc, acquires = _run_lease_step(
        tmp_path / "lease",
        schedule,
        start_iso,
        extra_env={"GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": "1"},
        deploy_responder=lambda idx, _r: (
            200,
            {"Content-Type": "application/json"},
            json.dumps({
                "workflow_runs": [{
                    "id": int(deploy_run_id),
                    "status": "in_progress" if idx < busy_polls else "completed",
                    "html_url": deploy_url,
                }]
            }),
        ),
        record_details=details,
    )
    assert lease_proc.returncode == 0, lease_proc.stdout + lease_proc.stderr
    assert details["sleeps"] == [60.0] * busy_polls
    assert len(details["deploy_requests"]) == busy_polls + 1
    assert len(acquires) == 1
    assert not (tmp_path / "lease" / "runner_temp" / "tw-refresh-outcome.json").exists()

    outcomes_dir = tmp_path / "outcomes"
    outcomes_dir.mkdir()
    _write(
        outcomes_dir,
        "tw-refresh-outcome.json",
        status="noop",
        reason="already_fresh",
        steady_restore_check={"status": "healthy", "reason": ""},
    )
    sum_proc, table = _run_summary_step_with_lease(
        tmp_path / "lease",
        outcomes_dir,
        lease_outcome="success",
        schedule=schedule,
        downstream={
            "TAIFEX_REFRESH_OUTCOME": "skipped",
            "FINMIND_REFRESH_OUTCOME": "skipped",
            "REFRESH_OUTCOME": "success",
            "CHIP_REFRESH_OUTCOME": "skipped",
            "FUNDAMENTALS_REFRESH_OUTCOME": "skipped",
            "STEADY_CHECK_OUTCOME": "success",
        },
    )
    assert sum_proc.returncode == 0, sum_proc.stdout + sum_proc.stderr
    assert "**Result: all statuses passing**" in table
    assert "not_run" not in table


def test_deploy_read_failures_and_lease_cli_error_record_failed_without_leaking_secrets(tmp_path: Path) -> None:
    sentinel = "secret_leak_sentinel_9f8a7b"
    cases = [
        ("http_500", 500, {"Content-Type": "application/json"}, f'{{"message":"FINMIND_API_TOKEN={sentinel}"}}', {}, "http_status", 500),
        (
            "rate_limit_403",
            403,
            {"Content-Type": "application/json", "X-RateLimit-Remaining": "0", "Retry-After": "90"},
            f'{{"message":"API rate limit exceeded {sentinel}"}}',
            {},
            "http_rate_limit",
            403,
        ),
        (
            "rate_limit_429",
            429,
            {"Content-Type": "application/json", "Retry-After": "60"},
            f'{{"message":"secondary rate limit {sentinel}"}}',
            {},
            "http_rate_limit",
            429,
        ),
        ("malformed_json", 200, {"Content-Type": "application/json"}, f"{{bad {sentinel}", {}, "malformed_response", None),
        ("missing_token", 200, {"Content-Type": "application/json"}, '{"workflow_runs": []}', {"GITHUB_TOKEN": ""}, "missing_token", None),
    ]
    for name, status_code, headers, body, extra_env, expected_kind, expected_http in cases:
        case_dir = tmp_path / name
        proc, acquires = _run_lease_step(
            case_dir,
            "0 7 * * 1-5",
            "2026-12-30T07:00:00Z",
            extra_env={"GITHUB_RUN_ID": "52900000001", "GITHUB_RUN_ATTEMPT": "2", **extra_env},
            deploy_responder=lambda _i, _r, sc=status_code, h=headers, b=body: (sc, h, b),
        )
        assert proc.returncode == 75
        assert acquires == []
        step_summary_text = (case_dir / "step_summary.md").read_text(encoding="utf-8")
        assert sentinel not in proc.stdout
        assert sentinel not in proc.stderr
        assert sentinel not in step_summary_text
        outcome_path = case_dir / "runner_temp" / "tw-refresh-outcome.json"
        raw_text = outcome_path.read_text(encoding="utf-8")
        assert len(raw_text.encode("utf-8")) <= 4096
        assert sentinel not in raw_text
        receipt = json.loads(raw_text)
        assert receipt["status"] == "failed"
        assert receipt["reason"] == "deploy_run_state_read_failed"
        assert receipt["exit_code"] == 75
        assert receipt["blocker"]["error_kind"] == expected_kind
        if expected_http is not None:
            assert receipt["blocker"]["http_status"] == expected_http
        sum_proc, table = _run_summary_step_with_lease(
            case_dir, case_dir / "runner_temp", lease_outcome="failure", schedule="0 7 * * 1-5"
        )
        assert sum_proc.returncode == 1
        assert sentinel not in sum_proc.stdout
        assert sentinel not in sum_proc.stderr
        assert sentinel not in table
        assert "lease_busy" not in table
        assert "| refresh_execution | check | failed |" in table
        assert "**Result: all statuses passing**" not in table

    # Non-75 lease CLI error (exit 2) records failed / lease_cli_error without echoing stderr secrets.
    cli_dir2 = tmp_path / "cli_exit_2_real"
    steps = {s.get("id"): s for s in _steps() if s.get("id")}
    lease_body = steps["lease"]["run"].split("sha256sum --check --strict\n", 1)[1]
    ctrl_dir = cli_dir2 / ".lease-controller/scripts"
    ctrl_dir.mkdir(parents=True)
    cli = ctrl_dir / "dev_environment_lease.py"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        f"import sys\nsys.stderr.write('FINMIND_API_TOKEN={sentinel}\\n')\nsys.exit(2)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    _install_fixed_clock_summary_shim(cli_dir2 / "scripts", "2026-12-30T08:00:00Z")
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"workflow_runs": []}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    srv = HTTPServer(("127.0.0.1", 0), _OkHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        rt = cli_dir2 / "runner_temp"
        rt.mkdir()
        proc2 = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", lease_body],
            cwd=cli_dir2,
            env={
                **os.environ,
                "CONTROLLER": str(cli_dir2 / ".lease-controller"),
                "RUNNER_TEMP": str(rt),
                "GITHUB_RUN_ID": "52900000002",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "ajoe734/pantheon",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_API_URL": f"http://127.0.0.1:{srv.server_address[1]}",
                "GITHUB_TOKEN": "ghs_test",
                "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "pat_test",
                "GITHUB_OUTPUT": str(cli_dir2 / "gh_output"),
                "GITHUB_STEP_SUMMARY": str(cli_dir2 / "step_summary.md"),
                "SCHEDULE": "0 8 * * 1-5",
            },
            text=True,
            capture_output=True,
            timeout=20,
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)
    assert proc2.returncode == 2
    step_sum2 = (cli_dir2 / "step_summary.md").read_text(encoding="utf-8")
    assert sentinel not in proc2.stdout
    assert sentinel not in proc2.stderr
    assert sentinel not in step_sum2
    assert "cli_exit_code=2" in step_sum2
    raw2 = (rt / "tw-refresh-outcome.json").read_text(encoding="utf-8")
    assert sentinel not in raw2
    rec2 = json.loads(raw2)
    assert rec2["status"] == "failed"
    assert rec2["reason"] == "lease_cli_error"
    assert rec2["exit_code"] == 2
    assert rec2["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": 2}
    sum2_proc, table2 = _run_summary_step_with_lease(
        cli_dir2, rt, lease_outcome="failure", schedule="0 8 * * 1-5"
    )
    assert sum2_proc.returncode == 1
    assert sentinel not in sum2_proc.stdout
    assert sentinel not in sum2_proc.stderr
    assert sentinel not in table2
    assert "| refresh_execution | check | failed |" in table2
    assert "cli_exit_code=2" in table2

    # Unparsed CLI exit 75 stderr carrying a sentinel must never leak into stdout/stderr/summaries/receipt.
    cli_dir75 = tmp_path / "cli_exit_75_unparsed"
    ctrl_dir75 = cli_dir75 / ".lease-controller/scripts"
    ctrl_dir75.mkdir(parents=True)
    cli75 = ctrl_dir75 / "dev_environment_lease.py"
    cli75.write_text(
        "#!/usr/bin/env python3\n"
        f"import sys\nsys.stdout.write('stdout_leak={sentinel}\\n')\n"
        f"sys.stderr.write('stderr_leak={sentinel}\\n')\nsys.exit(75)\n",
        encoding="utf-8",
    )
    cli75.chmod(0o755)
    sleep_log75 = cli_dir75 / "sleep.log"
    _install_fixed_clock_summary_shim(cli_dir75 / "scripts", "2026-12-30T08:00:00Z", sleep_log=sleep_log75)
    srv75 = HTTPServer(("127.0.0.1", 0), _OkHandler)
    th75 = threading.Thread(target=srv75.serve_forever, daemon=True)
    th75.start()
    try:
        rt75 = cli_dir75 / "runner_temp"
        rt75.mkdir()
        proc75 = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", lease_body],
            cwd=cli_dir75,
            env={
                **os.environ,
                "CONTROLLER": str(cli_dir75 / ".lease-controller"),
                "RUNNER_TEMP": str(rt75),
                "GITHUB_RUN_ID": "52900000009",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "ajoe734/pantheon",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_API_URL": f"http://127.0.0.1:{srv75.server_address[1]}",
                "GITHUB_TOKEN": "ghs_test",
                "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "pat_test",
                "GITHUB_OUTPUT": str(cli_dir75 / "gh_output"),
                "GITHUB_STEP_SUMMARY": str(cli_dir75 / "step_summary.md"),
                "SCHEDULE": "0 8 * * 1-5",
            },
            text=True,
            capture_output=True,
            timeout=20,
        )
    finally:
        srv75.shutdown()
        srv75.server_close()
        th75.join(timeout=5)
    assert proc75.returncode == 75
    sleeps75 = [float(x) for x in sleep_log75.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(sleeps75) == 30 and sum(sleeps75) == 1800.0
    step_sum75 = (cli_dir75 / "step_summary.md").read_text(encoding="utf-8")
    raw75 = (rt75 / "tw-refresh-outcome.json").read_text(encoding="utf-8")
    assert sentinel not in proc75.stdout
    assert sentinel not in proc75.stderr
    assert sentinel not in step_sum75
    assert sentinel not in raw75
    assert "holder unverified" in step_sum75
    rec75 = json.loads(raw75)
    assert rec75["status"] == "not_run"
    assert rec75["reason"] == "lease_busy"
    assert rec75["blocker"] == {"kind": "lease_holder", "holder_verified": False}
    sum75_proc, table75 = _run_summary_step_with_lease(
        cli_dir75, rt75, lease_outcome="failure", schedule="0 8 * * 1-5"
    )
    assert sum75_proc.returncode == 1
    assert sentinel not in sum75_proc.stdout
    assert sentinel not in sum75_proc.stderr
    assert sentinel not in table75
    assert "holder=unverified" in table75

    # HTTP 200 truncated body (IncompleteRead) maps to restricted failed/deploy_run_state_read_failed (exit 75, 0 acquires).
    trunc_dir = tmp_path / "http_incomplete_read"
    trunc_details: dict[str, Any] = {}
    trunc_proc, trunc_acquires = _run_lease_step(
        trunc_dir,
        "0 7 * * 1-5",
        "2026-12-30T07:00:00Z",
        extra_env={"GITHUB_RUN_ID": "52900000010", "GITHUB_RUN_ATTEMPT": "1"},
        deploy_responder=lambda _i, _r: (
            200,
            {"Content-Type": "application/json", "Content-Length": "100"},
            '{"workflow_runs":',
        ),
        record_details=trunc_details,
    )
    assert trunc_proc.returncode == 75
    assert trunc_acquires == []
    assert trunc_details["sleeps"] == []
    trunc_step_sum = (trunc_dir / "step_summary.md").read_text(encoding="utf-8")
    trunc_raw = (trunc_dir / "runner_temp" / "tw-refresh-outcome.json").read_text(encoding="utf-8")
    for text in (trunc_proc.stdout, trunc_proc.stderr, trunc_step_sum, trunc_raw):
        assert '{"workflow_runs":' not in text
        assert "IncompleteRead" not in text
        assert "Traceback" not in text
    trunc_rec = json.loads(trunc_raw)
    assert trunc_rec["status"] == "failed"
    assert trunc_rec["reason"] == "deploy_run_state_read_failed"
    assert trunc_rec["exit_code"] == 75
    assert trunc_rec["blocker"]["error_kind"] == "network_error"
    trunc_sum_proc, trunc_table = _run_summary_step_with_lease(
        trunc_dir, trunc_dir / "runner_temp", lease_outcome="failure", schedule="0 7 * * 1-5"
    )
    assert trunc_sum_proc.returncode == 1
    for text in (trunc_sum_proc.stdout, trunc_sum_proc.stderr, trunc_table):
        assert '{"workflow_runs":' not in text
        assert "IncompleteRead" not in text
        assert "Traceback" not in text
    assert "| refresh_execution | check | failed |" in trunc_table
    assert "error_kind=network_error" in trunc_table

    # Malformed HTTP status line (real BadStatusLine via loopback raw TCP socket) stays redacted and exits 75.
    import socket

    bad_dir = tmp_path / "http_bad_status_line"
    bad_ctrl_dir = bad_dir / ".lease-controller/scripts"
    bad_ctrl_dir.mkdir(parents=True)
    bad_acquire_log = bad_dir / "acquire.log"
    bad_cli = bad_ctrl_dir / "dev_environment_lease.py"
    bad_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\nopen(os.environ['ACQUIRE_LOG'], 'a').write('acquire\\n')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    bad_cli.chmod(0o755)
    bad_sleep_log = bad_dir / "sleep.log"
    _install_fixed_clock_summary_shim(bad_dir / "scripts", "2026-12-30T07:00:00Z", sleep_log=bad_sleep_log)
    sock_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock_srv.bind(("127.0.0.1", 0))
    sock_srv.listen(4)
    sock_port = sock_srv.getsockname()[1]
    stop_sock = threading.Event()

    def _serve_bad_status() -> None:
        sock_srv.settimeout(0.2)
        while not stop_sock.is_set():
            try:
                conn, _addr = sock_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.recv(4096)
                    conn.sendall(b"offline_marker_bad_status\r\n\r\n")
                except OSError:
                    pass

    sock_thread = threading.Thread(target=_serve_bad_status, daemon=True)
    sock_thread.start()
    try:
        bad_rt = bad_dir / "runner_temp"
        bad_rt.mkdir()
        bad_proc = subprocess.run(
            ["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", lease_body],
            cwd=bad_dir,
            env={
                **os.environ,
                "CONTROLLER": str(bad_dir / ".lease-controller"),
                "RUNNER_TEMP": str(bad_rt),
                "GITHUB_RUN_ID": "52900000011",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "ajoe734/pantheon",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_API_URL": f"http://127.0.0.1:{sock_port}",
                "GITHUB_TOKEN": "ghs_test",
                "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "pat_test",
                "GITHUB_OUTPUT": str(bad_dir / "gh_output"),
                "GITHUB_STEP_SUMMARY": str(bad_dir / "step_summary.md"),
                "SCHEDULE": "0 7 * * 1-5",
                "ACQUIRE_LOG": str(bad_acquire_log),
            },
            text=True,
            capture_output=True,
            timeout=20,
        )
    finally:
        stop_sock.set()
        sock_srv.close()
        sock_thread.join(timeout=5)
    assert bad_proc.returncode == 75
    assert not bad_acquire_log.exists()
    assert not bad_sleep_log.exists() or bad_sleep_log.read_text(encoding="utf-8").strip() == ""
    bad_step_sum = (bad_dir / "step_summary.md").read_text(encoding="utf-8")
    bad_raw = (bad_rt / "tw-refresh-outcome.json").read_text(encoding="utf-8")
    for text in (bad_proc.stdout, bad_proc.stderr, bad_step_sum, bad_raw):
        assert "offline_marker" not in text
        assert "BadStatusLine" not in text
        assert "Traceback" not in text
    bad_rec = json.loads(bad_raw)
    assert bad_rec["status"] == "failed"
    assert bad_rec["reason"] == "deploy_run_state_read_failed"
    assert bad_rec["blocker"]["error_kind"] == "network_error"
    bad_sum_proc, bad_table = _run_summary_step_with_lease(
        bad_dir, bad_rt, lease_outcome="failure", schedule="0 7 * * 1-5"
    )
    assert bad_sum_proc.returncode == 1
    for text in (bad_sum_proc.stdout, bad_sum_proc.stderr, bad_table):
        assert "offline_marker" not in text
        assert "BadStatusLine" not in text
        assert "Traceback" not in text
    assert "| refresh_execution | check | failed |" in bad_table
    assert "error_kind=network_error" in bad_table


def test_unknown_holder_and_contradictory_deploy_identity_are_not_verified_or_echoed(tmp_path: Path) -> None:
    # 1. Arbitrary or mismatched/untrusted holder strings stay unverified and are never echoed.
    for idx, untrusted_holder in enumerate((
        "review_fixture_20261231",
        "execute-plans:ajoe734/pantheon:123:1",
        "pantheon:unrelated/pantheon:123:1",
    )):
        holder_dir = tmp_path / f"unknown_holder_{idx}"
        holder_details: dict[str, Any] = {}
        proc, acquires = _run_lease_step(
            holder_dir,
            "0 8 * * 1-5",
            "2026-12-30T15:37:56Z",
            acquire_busy_holder=untrusted_holder,
            acquire_busy_until="2026-12-30T16:30:00Z",
            record_details=holder_details,
        )
        assert proc.returncode == 75
        assert len(acquires) == 31
        assert len(holder_details["sleeps"]) == 30 and sum(holder_details["sleeps"]) == 1800.0
        step_sum = (holder_dir / "step_summary.md").read_text(encoding="utf-8")
        raw = (holder_dir / "runner_temp" / "tw-refresh-outcome.json").read_text(encoding="utf-8")
        assert untrusted_holder not in proc.stdout
        assert untrusted_holder not in proc.stderr
        assert untrusted_holder not in step_sum
        assert untrusted_holder not in raw
        assert "holder unverified" in step_sum
        receipt = json.loads(raw)
        assert receipt["status"] == "not_run"
        assert receipt["reason"] == "lease_busy"
        assert receipt["blocker"] == {"kind": "lease_holder", "holder_verified": False}
        sum_proc, table = _run_summary_step_with_lease(
            holder_dir, holder_dir / "runner_temp", lease_outcome="failure", schedule="0 8 * * 1-5"
        )
        assert sum_proc.returncode == 1
        assert untrusted_holder not in sum_proc.stdout
        assert untrusted_holder not in sum_proc.stderr
        assert untrusted_holder not in table
        assert "| refresh_execution | check | not_run |" in table
        assert "holder=unverified" in table

    # 2. Tampered receipts re-read by the Summarize step must fail validation and never echo untrusted identities.
    tamper_base_dir = tmp_path / "tamper_source"
    tamper_proc, _ = _run_lease_step(
        tamper_base_dir,
        "0 7 * * 1-5",
        "2026-12-30T15:37:56Z",
        deploy_responder=lambda _i, _r: (
            200,
            {"Content-Type": "application/json"},
            json.dumps({
                "workflow_runs": [{
                    "id": 52780879579,
                    "status": "in_progress",
                    "html_url": "https://github.com/ajoe734/pantheon/actions/runs/52780879579",
                }]
            }),
        ),
    )
    assert tamper_proc.returncode == 75
    valid_deploy_receipt = json.loads(
        (tamper_base_dir / "runner_temp" / "tw-refresh-outcome.json").read_text(encoding="utf-8")
    )

    tamper_cases = [
        (
            "tamper_deploy_origin",
            {
                **valid_deploy_receipt,
                "blocker": {
                    **valid_deploy_receipt["blocker"],
                    "deploy_run_url": "https://example.invalid/ajoe734/pantheon/actions/runs/52780879579",
                },
            },
            "example.invalid",
        ),
        (
            "tamper_holder_unrelated_repo",
            {
                **valid_deploy_receipt,
                "reason": "lease_busy",
                "blocker": {
                    "kind": "lease_holder",
                    "holder_verified": True,
                    "holder_owner": "pantheon:unrelated/pantheon:123:1",
                    "holder_mode": "deployment",
                    "holder_expires_at": "2026-12-30T16:30:00Z",
                },
            },
            "unrelated/pantheon",
        ),
        (
            "tamper_holder_prefix_mismatch",
            {
                **valid_deploy_receipt,
                "reason": "lease_busy",
                "blocker": {
                    "kind": "lease_holder",
                    "holder_verified": True,
                    "holder_owner": "execute-plans:ajoe734/pantheon:123:1",
                    "holder_mode": "deployment",
                    "holder_expires_at": "2026-12-30T16:30:00Z",
                },
            },
            "execute-plans:ajoe734/pantheon:123:1",
        ),
    ]
    for case_name, tampered, forbidden in tamper_cases:
        t_dir = tmp_path / case_name
        t_rt = t_dir / "runner_temp"
        t_rt.mkdir(parents=True)
        _install_fixed_clock_summary_shim(t_dir / "scripts", "2026-12-30T16:07:56Z")
        (t_rt / "tw-refresh-outcome.json").write_text(json.dumps(tampered) + "\n", encoding="utf-8")
        t_sum_proc, t_table = _run_summary_step_with_lease(
            t_dir, t_rt, lease_outcome="failure", schedule="0 7 * * 1-5"
        )
        assert t_sum_proc.returncode == 1
        assert forbidden not in t_sum_proc.stdout
        assert forbidden not in t_sum_proc.stderr
        assert forbidden not in t_table
        assert "| refresh_execution | check | not_run |" in t_table
        assert "all refresh steps and steady check were skipped; source freshness unverified" in t_table

    # 3. Contradictory active deploy id vs html_url and wrong repository fail closed as read failure.
    for case_name, entry, forbidden in (
        (
            "contradictory_id_url",
            {"id": 123, "status": "in_progress", "html_url": "https://github.com/ajoe734/pantheon/actions/runs/456"},
            "456",
        ),
        (
            "wrong_repo_url",
            {"id": 123, "status": "in_progress", "html_url": "https://github.com/evil/other/actions/runs/123"},
            "evil/other",
        ),
    ):
        case_dir = tmp_path / case_name
        details: dict[str, Any] = {}
        d_proc, d_acquires = _run_lease_step(
            case_dir,
            "0 7 * * 1-5",
            "2026-12-30T07:00:00Z",
            deploy_responder=lambda _i, _r, e=entry: (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"workflow_runs": [e]}),
            ),
            record_details=details,
        )
        assert d_proc.returncode == 75
        assert d_acquires == []
        assert details["sleeps"] == []
        d_step_sum = (case_dir / "step_summary.md").read_text(encoding="utf-8")
        d_raw = (case_dir / "runner_temp" / "tw-refresh-outcome.json").read_text(encoding="utf-8")
        assert forbidden not in d_proc.stdout
        assert forbidden not in d_proc.stderr
        assert forbidden not in d_step_sum
        assert forbidden not in d_raw
        d_rec = json.loads(d_raw)
        assert d_rec["status"] == "failed"
        assert d_rec["reason"] == "deploy_run_state_read_failed"
        assert d_rec["blocker"]["error_kind"] == "malformed_response"
        assert d_rec["blocker"]["detail_code"] == "invalid_deploy_identity"
        d_sum_proc, d_table = _run_summary_step_with_lease(
            case_dir, case_dir / "runner_temp", lease_outcome="failure", schedule="0 7 * * 1-5"
        )
        assert d_sum_proc.returncode == 1
        assert forbidden not in d_sum_proc.stdout
        assert forbidden not in d_sum_proc.stderr
        assert forbidden not in d_table
        assert "| refresh_execution | check | failed |" in d_table


def test_broker_window_closed_records_not_run_receipt_and_summary(tmp_path: Path) -> None:
    proc, acquires = _run_lease_step(
        tmp_path,
        "broker_window",
        "2026-12-30T23:30:35Z",
        extra_env={"GITHUB_RUN_ID": "52900000003", "GITHUB_RUN_ATTEMPT": "2"},
    )
    assert proc.returncode == 75
    assert acquires == []
    outcome_path = tmp_path / "runner_temp" / "tw-refresh-outcome.json"
    assert outcome_path.is_file()
    raw = outcome_path.read_bytes()
    assert len(raw) <= 4096
    receipt = json.loads(raw.decode("utf-8"))
    assert receipt["status"] == "not_run"
    assert receipt["reason"] == "broker_window_closed"
    assert receipt["exit_code"] == 75
    assert receipt["recorded_at"] == "2026-12-30T23:30:35Z"
    assert receipt["current_run"]["run_id"] == "52900000003"
    assert receipt["current_run"]["run_attempt"] == "2"
    assert receipt["blocker"] == {"kind": "broker_window_closed"}
    sum_proc, table = _run_summary_step_with_lease(
        tmp_path, tmp_path / "runner_temp", lease_outcome="failure", schedule="broker_window"
    )
    assert sum_proc.returncode == 1
    assert "| refresh_execution | check | not_run |" in table
    assert "broker_window_closed" in table


def test_only_upload_and_summary_run_when_lease_fails() -> None:
    steps = _steps()
    lease_idx = next(i for i, s in enumerate(steps) if s.get("id") == "lease")
    allowed_on_failure = {
        "Upload refresh outcome artifact",
        "Summarize refresh outcomes and fail on any failed step",
    }
    for step in steps[lease_idx + 1:]:
        name = str(step.get("name") or "")
        cond = str(step.get("if") or "")
        if name in allowed_on_failure:
            assert cond == "${{ always() && (steps.lease.outcome == 'success' || steps.lease.outcome == 'failure') }}", name
        else:
            assert "steps.lease.outcome == 'failure'" not in cond, name
            assert "failure()" not in cond, name
            if "always()" in cond:
                assert "steps.lease.outcome == 'success'" in cond, name