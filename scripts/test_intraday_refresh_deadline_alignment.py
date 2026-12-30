"""Deterministic offline tests for intraday KBar 1m deadline alignment and receipt visibility."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
import yaml

from scripts import dev_remote_guarded_exec as sender


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "dev-tw-market-refresh.yml"


def _load_workflow() -> dict:
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _kbar_step() -> dict:
    steps = _load_workflow()["jobs"]["refresh"]["steps"]
    return next(step for step in steps if step.get("id") == "finmind_kbar_1m_refresh")


def _prepare_step_sandbox(
    tmp_path: Path,
    *,
    fake_hhmm: str = "1630",
    deploy_script_body: str,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    date_shim = bin_dir / "date"
    date_shim.write_text(
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "+%H%M" ]]; then
  echo "{fake_hhmm}"
  exit 0
fi
exec /bin/date "$@"
""",
        encoding="utf-8",
    )
    date_shim.chmod(0o755)

    wrapper = tmp_path / ".lease-controller" / "scripts" / "run_with_dev_environment_lease.sh"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(
        """#!/usr/bin/env bash
printf 'called\\n' >> "${GUARD_CALLS}"
"$@"
rc=$?
if (( rc != 0 )); then
  touch "${GUARD_FAILED}"
fi
exit "${rc}"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    deploy = tmp_path / "scripts" / "deploy_nonprod_vm.sh"
    deploy.parent.mkdir(parents=True, exist_ok=True)
    deploy.write_text(deploy_script_body, encoding="utf-8")
    deploy.chmod(0o755)

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    guard_calls = tmp_path / "guard-calls"
    guard_failed = tmp_path / "guard-failed"
    summary_file = tmp_path / "step-summary.md"
    return bin_dir, runner_temp, guard_calls, guard_failed, summary_file, runner_temp / "tw-finmind-kbar-1m-refresh-outcome.json"


def _run_kbar_step(
    tmp_path: Path,
    bin_dir: Path,
    runner_temp: Path,
    guard_calls: Path,
    guard_failed: Path,
    summary_file: Path,
    output_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    step = _kbar_step()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "RUNNER_TEMP": str(runner_temp),
        "REFRESH_OUTPUT_PATH": str(output_path),
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "FINMIND_API_TOKEN": "offline-test-token",
        "PANTHEON_RUN_FINMIND": "true",
        "PANTHEON_RUN_HOSTS": "api.finmindtrade.com",
        "PANTHEON_RUN_MAX_RECORDS": "500",
        "FORCE_REFRESH": "false",
        "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": str(step["env"]["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"]),
        "DEV_DEPLOY_DEADLINE_SECONDS": str(step["env"]["DEV_DEPLOY_DEADLINE_SECONDS"]),
        "GUARD_CALLS": str(guard_calls),
        "GUARD_FAILED": str(guard_failed),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def test_intraday_kbar_step_outer_deadline_exceeds_inner_timeout_with_receipt_headroom() -> None:
    wf = _load_workflow()
    on_block = wf.get("on") or wf.get(True)
    assert len(on_block["schedule"]) == 4
    assert list(wf["jobs"]) == ["refresh"]

    step = _kbar_step()
    inner = int(step["env"]["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"])
    outer = int(step["env"]["DEV_DEPLOY_DEADLINE_SECONDS"])
    step_timeout_s = int(step["timeout-minutes"]) * 60

    assert inner == 900
    assert outer == 1080
    assert step_timeout_s == 1200
    assert outer >= inner + sender.MIN_INNER_DEADLINE_HEADROOM_SECONDS
    assert outer - inner == 180
    assert step_timeout_s - outer == 120
    sender.validate_outer_inner_deadline(outer, inner)
    with pytest.raises(sender.TransportError):
        sender.validate_outer_inner_deadline(840, inner)

    assert step["continue-on-error"] is True
    assert "steps.finmind_kbar_1m_refresh.outcome" not in WORKFLOW_PATH.read_text(encoding="utf-8")
    upload = next(
        s for s in wf["jobs"]["refresh"]["steps"]
        if isinstance(s, dict) and "upload-artifact" in str(s.get("uses", ""))
    )
    assert "tw-finmind-kbar-1m-refresh-outcome.json" in upload["with"]["path"]


@pytest.mark.parametrize(
    ("raw_output", "deploy_rc"),
    [
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","log":"","reason":"transport_failed","status":"failed"}\n',
            0,
        ),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","reason":"kbar_run_failed","status":"failed"}\n',
            0,
        ),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","reason":"transport_failed","status":"completed"}\n',
            0,
        ),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"completed","reason":"refreshed","receipt":{"status":"failed","reason":"kbar_run_failed"}}\n',
            0,
        ),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"completed","reason":"refreshed","intraday_status":"failed"}\n',
            0,
        ),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"mystery","reason":"unexpected"}\n',
            0,
        ),
        ("{truncated", 0),
        (None, 75),
        (
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"completed","reason":"refreshed"}\n',
            1,
        ),
    ],
)
def test_intraday_kbar_step_fails_visibly_on_failed_and_transport_failed_zip_receipts(
    tmp_path: Path, raw_output: str | None, deploy_rc: int
) -> None:
    payload_repr = repr(raw_output)
    deploy_body = f"""#!{sys.executable}
import sys
args = sys.argv[1:]
out = args[args.index("--output") + 1]
payload = {payload_repr}
if payload is not None:
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(payload)
sys.exit({deploy_rc})
"""
    bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path = _prepare_step_sandbox(
        tmp_path, deploy_script_body=deploy_body
    )
    proc = _run_kbar_step(
        tmp_path, bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "::error::" in (proc.stdout + proc.stderr)
    assert not guard_failed.exists(), "KBar failure must not quarantine the dev lease heartbeat"
    assert out_path.is_file()


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("completed", "refreshed"),
        ("skipped", "broker_window_imminent"),
        ("noop", "already_fresh"),
        ("not_yet_published", "provider_pending"),
    ],
)
def test_intraday_kbar_step_passes_green_on_valid_non_failed_receipts(
    tmp_path: Path, status: str, reason: str
) -> None:
    deploy_body = f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
out = args[args.index("--output") + 1]
with open(out, "w", encoding="utf-8") as fh:
    json.dump({{
        "connector_id": "tw-finmind-kbar-1m",
        "dataset": "tw_price_1m",
        "status": {status!r},
        "reason": {reason!r},
        "intraday_status": "completed",
    }}, fh)
sys.exit(0)
"""
    bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path = _prepare_step_sandbox(
        tmp_path, deploy_script_body=deploy_body
    )
    proc = _run_kbar_step(
        tmp_path, bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "::error::" not in (proc.stdout + proc.stderr)
    assert not guard_failed.exists()
    summary = summary_file.read_text(encoding="utf-8")
    assert f"- FinMind KBar 1m (non-blocking): status={status} reason={reason}" in summary


@pytest.mark.parametrize(
    ("fake_hhmm", "extra_env", "expected_reason"),
    [
        ("1630", {"FINMIND_API_TOKEN": ""}, "missing_credential"),
        ("1630", {"PANTHEON_RUN_FINMIND": "false"}, "run_plan_has_no_finmind"),
        ("1549", {}, "not_yet_published_before_1550_taipei"),
    ],
)
def test_intraday_kbar_step_pre_ssh_skips_pass_green_without_touching_lease(
    tmp_path: Path, fake_hhmm: str, extra_env: dict[str, str], expected_reason: str
) -> None:
    deploy_body = f"#!{sys.executable}\nraise SystemExit(99)\n"
    bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path = _prepare_step_sandbox(
        tmp_path, fake_hhmm=fake_hhmm, deploy_script_body=deploy_body
    )
    proc = _run_kbar_step(
        tmp_path,
        bin_dir,
        runner_temp,
        guard_calls,
        guard_failed,
        summary_file,
        out_path,
        extra_env=extra_env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not guard_calls.exists()
    assert not guard_failed.exists()
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["status"] == "skipped"
    assert data["reason"] == expected_reason


@pytest.mark.parametrize(
    ("outer_deadline", "expected_rc", "expected_status", "expected_reason"),
    [
        (840, 1, "failed", "transport_failed"),
        (1080, 0, "completed", "refreshed"),
    ],
)
def test_intraday_end_to_end_sender_to_workflow_step_deadline_alignment(
    tmp_path: Path,
    outer_deadline: int,
    expected_rc: int,
    expected_status: str,
    expected_reason: str,
) -> None:
    work = tmp_path.resolve()
    fake_ssh = work / "dev_vm_ssh.sh"
    fake_ssh.write_text(
        f"""#!{sys.executable}
import shlex, subprocess, sys
assert sys.argv[1] == "exec"
proc = subprocess.Popen(shlex.split(sys.argv[2]), start_new_session=True)
raise SystemExit(proc.wait())
""",
        encoding="utf-8",
    )
    fake_ssh.chmod(0o700)

    guarded_exec = ROOT / "scripts" / "dev_remote_guarded_exec.py"
    deploy_template = f"#!{sys.executable}\n" + """import json, os, pathlib, shlex, subprocess, sys, tempfile, uuid
args = sys.argv[1:]
out = pathlib.Path(args[args.index("--output") + 1])
payload = json.dumps({
    "connector_id": "tw-finmind-kbar-1m",
    "dataset": "tw_price_1m",
    "status": "completed",
    "reason": "refreshed",
    "intraday_status": "completed",
})
with tempfile.TemporaryDirectory(dir=__WORK__) as td:
    script = pathlib.Path(td) / "remote.sh"
    script.write_text(f"printf '%s\\n' {shlex.quote(payload)} > {shlex.quote(str(out))}\\n", encoding="utf-8")
    script.chmod(0o600)
    env = {
        **os.environ,
        "TARGET_ENV": "dev",
        "PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID": __LEASE_ID__,
        "SOURCE_INGEST_BOUNDED_CONNECTOR_ID": "tw-finmind-kbar-1m",
    }
    res = subprocess.run(
        [
            sys.executable,
            __GUARDED_EXEC__,
            "--ssh-helper", __FAKE_SSH__,
            "--script-file", str(script),
            "--deadline-seconds", str(os.environ["DEV_DEPLOY_DEADLINE_SECONDS"]),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    sys.stderr.write(res.stderr)
    if not out.is_file() or out.stat().st_size == 0:
        out.write_text(
            json.dumps({
                "connector_id": "tw-finmind-kbar-1m",
                "dataset": "tw_price_1m",
                "log": "",
                "reason": "transport_failed",
                "status": "failed",
            }) + "\\n",
            encoding="utf-8",
        )
# Reproduces deploy_nonprod_vm.sh:1283-1287 non-blocking return 0.
raise SystemExit(0)
"""
    deploy_body = (
        deploy_template
        .replace("__WORK__", repr(str(work)))
        .replace("__LEASE_ID__", repr(str(uuid.uuid4())))
        .replace("__GUARDED_EXEC__", repr(str(guarded_exec)))
        .replace("__FAKE_SSH__", repr(str(fake_ssh)))
    )
    bin_dir, runner_temp, guard_calls, guard_failed, summary_file, out_path = _prepare_step_sandbox(
        work, deploy_script_body=deploy_body
    )
    proc = _run_kbar_step(
        work,
        bin_dir,
        runner_temp,
        guard_calls,
        guard_failed,
        summary_file,
        out_path,
        extra_env={
            "DEV_DEPLOY_DEADLINE_SECONDS": str(outer_deadline),
            "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "900",
        },
    )
    assert proc.returncode == expected_rc, proc.stdout + proc.stderr
    assert not guard_failed.exists()
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["status"] == expected_status
    assert data["reason"] == expected_reason
    if expected_rc != 0:
        assert "::error::" in (proc.stdout + proc.stderr)
        assert "outer deadline_seconds=840 required>=960" in proc.stderr
    else:
        assert "::error::" not in (proc.stdout + proc.stderr)
