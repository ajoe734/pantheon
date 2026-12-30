"""CI-RUNTIME-SUITE-HANG-DIAGNOSIS-20261202: runtime suites are bounded and name a hang.

"Run runtime service tests (parallel per service)" runs four suites in the
background and prints their logs afterwards. Before this change a hung suite
used up the 15-minute step limit, the logs were never printed, and the hung
suite could not be identified (3 of 37 runs on 2026-12-01/02). These tests pin
the bounds and run the real runtime and misc steps against throwaway suites.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BRANCH_CI = ROOT / ".github" / "workflows" / "branch-ci.yml"
STEP_NAME = "Run runtime service tests (parallel per service)"
SUITES = ("telemetry", "openclaw-gateway-adapter", "capital", "pantheon-persona-tools")
# The telemetry files that each run as their own bounded group.
POOL_RISK_FILES = ("services/telemetry/test_pool_risk_snapshot.py",
                   "services/telemetry/test_pool_risk_ladder_event_reader.py")
KILL_AFTER_SECONDS = 30


def runtime_step() -> dict:
    workflow = yaml.safe_load(BRANCH_CI.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["service-suites-runtime"]["steps"]
    (step,) = [s for s in steps if s.get("name") == STEP_NAME]
    return step


def test_each_suite_is_bounded_below_the_step_limit():
    step = runtime_step()
    limit = int(step["env"]["SUITE_LIMIT_SECONDS"])
    dump = int(step["env"]["TEST_STACK_DUMP_SECONDS"])
    # Room after the kill for the step to print four logs.
    assert limit + KILL_AFTER_SECONDS + 60 <= int(step["timeout-minutes"]) * 60
    assert 0 < dump < limit
    # The pool-risk ladder file alone takes about 11.5 minutes run serially.
    assert limit >= 690 * 4 / 3
    script = step["run"]
    assert f"-k {KILL_AFTER_SECONDS} \"$SUITE_LIMIT_SECONDS\"" in script
    # Every suite starts through the bounded wrapper, and nothing else runs tests.
    # The commands stay literal so ci_test_inventory.py sees what the job covers.
    assert script.count("-m pytest") == 5
    ignored = "".join(f" --ignore={path}" for path in POOL_RISK_FILES)
    targets = {"telemetry": f"services/telemetry{ignored}", **dict(zip(("telemetry-pool-risk", "telemetry-pool-risk-ladder"), POOL_RISK_FILES)),
               **{name: f"services/{name}" for name in SUITES[1:3]}}
    for name, target in targets.items():
        assert (f"suite {name} ABRT python3 -X faulthandler -m pytest -q -p no:cacheprovider "
                f"-o \"$dump\" {target} &") in script
    assert script.count("npm ") == 2
    assert "suite pantheon-persona-tools TERM sh -c 'npm ci && npm test'" in script


def _fixture_repo(tmp_path: Path) -> tuple[Path, dict]:
    repo = tmp_path / "repo"
    for name in SUITES[:3]:
        (repo / "services" / name).mkdir(parents=True)
    (repo / "services/telemetry/test_ok.py").write_text("def test_ok():\n    assert True\n")
    for index, path in enumerate(POOL_RISK_FILES):
        (repo / path).write_text(f"def test_pool_risk_{index}():\n    assert True\n")
    (repo / "services/capital/test_fail.py").write_text(
        "def test_fail():\n    assert False, 'capital boom'\n")
    (repo / "services/openclaw-gateway-adapter/test_hang.py").write_text(
        "import threading\n\n\ndef test_waits_forever():\n"
        "    lock = threading.Lock()\n    lock.acquire()\n    lock.acquire()\n")
    (repo / "integrations/openclaw/plugins/pantheon-persona-tools").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python3 = bin_dir / "python3"  # keeps this interpreter's packages, pytest included
    python3.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n")
    python3.chmod(0o755)
    npm = bin_dir / "npm"
    npm.write_text("#!/bin/sh\necho \"npm $*\"\n")
    npm.chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "RUNNER_TEMP": str(runner_temp), "SUITE_LIMIT_SECONDS": "6",
           "TEST_STACK_DUMP_SECONDS": "2"}
    return repo, env


def test_a_hung_suite_is_named_with_its_stack_and_every_log_is_printed(tmp_path):
    repo, env = _fixture_repo(tmp_path)
    script = tmp_path / "step.sh"
    script.write_text(runtime_step()["run"])
    # GitHub runs `run:` blocks with `bash -e {0}`.
    done = subprocess.run(["bash", "-e", str(script)], cwd=repo, env=env, text=True,
                          capture_output=True, timeout=120)
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "::error title=Runtime suite hung::openclaw-gateway-adapter ran past 6s" in out
    assert "test_waits_forever" in out  # faulthandler stack of the hung test
    assert "::group::openclaw-gateway-adapter (exit 124," in out
    assert "::error title=Runtime suite failed::capital exited 1" in out
    assert "capital boom" in out
    assert "::group::telemetry (exit 0," in out and "1 passed" in out
    assert "::group::telemetry-pool-risk (exit 0," in out
    assert "::group::telemetry-pool-risk-ladder (exit 0," in out
    assert "::group::pantheon-persona-tools (exit 0," in out and "npm test" in out


@pytest.mark.parametrize("body, code, title", [
    ("def test_pool_risk_0():\n    assert False, 'pool risk boom'\n", 1, "failed::telemetry-pool-risk exited 1"),
    ("import time\n\n\ndef test_pool_risk_0():\n    time.sleep(60)\n", 124, "hung::telemetry-pool-risk ran past 6s"),
])
def test_the_pool_risk_group_reports_its_own_failure_and_timeout(tmp_path, body, code, title):
    repo, env = _fixture_repo(tmp_path)
    (repo / POOL_RISK_FILES[0]).write_text(body)
    (repo / "services/openclaw-gateway-adapter/test_hang.py").write_text("def test_ok():\n    assert True\n")
    (repo / "services/capital/test_fail.py").write_text("def test_ok():\n    assert True\n")
    done = subprocess.run(["bash", "-e", "-c", runtime_step()["run"]], cwd=repo, env=env, text=True,
                          capture_output=True, timeout=120)
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert f"::error title=Runtime suite {title}" in out
    assert f"::group::telemetry-pool-risk (exit {code}," in out
    assert "::group::telemetry (exit 0," in out  # the other group is judged on its own


def test_each_telemetry_file_runs_in_exactly_one_group():
    from scripts import ci_test_inventory

    coverage = ci_test_inventory.covered_files(ROOT, with_sweep=False)
    telemetry = [f for f in ci_test_inventory.tracked_test_files(ROOT) if f.startswith("services/telemetry/")]
    assert set(POOL_RISK_FILES) <= set(telemetry)
    assert all(coverage.get(f) == "whole" for f in telemetry)


def test_the_test_sweep_does_not_run_these_suites_again():
    """The inventory reads the literal pytest lines; a wrapper it cannot read
    would push about 64 test files into the sweep and run them twice."""
    from scripts import ci_test_inventory

    swept = ci_test_inventory.sweep_files(ROOT)
    doubled = [f for f in swept if f.startswith(tuple(f"services/{n}/" for n in SUITES[:3]))]
    assert doubled == []


MISC = ("persona", "execution", "registry", "evolution", "policy-learning")


def misc_step() -> dict:
    workflow = yaml.safe_load(BRANCH_CI.read_text(encoding="utf-8"))
    job = workflow["jobs"]["service-suites-misc"]
    (step,) = [s for s in job["steps"] if s.get("name") == "Run misc service tests (parallel per service)"]
    assert job["timeout-minutes"] == 20
    assert "MISC_JOB_STARTED=$EPOCHSECONDS" in job["steps"][0]["run"]
    return step


def test_misc_budget_and_inventory():
    from scripts import ci_test_inventory

    step = misc_step()
    limit = int(step["env"]["SUITE_LIMIT_SECONDS"])
    assert 0 < int(step["env"]["TEST_STACK_DUMP_SECONDS"]) < limit
    assert limit + KILL_AFTER_SECONDS + 60 <= step["timeout-minutes"] * 60 == 900
    script = step["run"]
    assert f'timeout -s ABRT -k {KILL_AFTER_SECONDS} "$remaining"' in script
    assert script.count("-m pytest") == len(MISC)
    coverage = ci_test_inventory.covered_files(ROOT, with_sweep=False)
    tracked = ci_test_inventory.tracked_test_files(ROOT)
    for name in MISC:
        assert (f'suite {name} python3 -X faulthandler -m pytest -q -p no:cacheprovider '
                f'-o "$dump" services/{name}') in script
        files = [f for f in tracked if f.startswith(f"services/{name}/")]
        assert files and all(coverage.get(f) == "whole" for f in files)


# Each file runs in its own real pytest process. The barrier fails if the
# four slots become sequential. The marker checks the order within slot four.
MISC_TEST = """
import os, subprocess, sys, time
from pathlib import Path

def test_misc_suite():
    name = Path(__file__).parent.name
    data = Path(os.environ["RUNNER_TEMP"]) / "misc-data" / name
    assert Path(os.environ["TMPDIR"]) == data / "tmp"
    if name in ("persona", "evolution"):
        assert Path(os.environ["EVOLUTION_DATA_DIR"]) == data / "evo"
        assert Path(os.environ["INCIDENT_DATA_DIR"]) == data / "inc"
    if name == "persona":
        assert os.environ["COMPOSE_PROFILES"] == "core"
    if name == "registry":
        assert Path(os.environ["WANDB_LOCAL_STORE_DIR"]) == data / "data"
    if name == "policy-learning":
        assert Path(os.environ["POLICY_LEARNING_DATA_DIR"]) == data / "data"
        assert Path("evolution.finished").exists()
    Path(name + ".pid").write_text(str(os.getpid()))
    while len(list(Path(".").glob("*.pid"))) < 4:
        time.sleep(0.02)
    if name == "evolution" and os.environ["HANG"] == "policy-learning":
        time.sleep(1)
    if name == os.environ["HANG"]:
        # A child ignoring ABRT would keep the log pipe open after pytest dies.
        child = subprocess.Popen([sys.executable, "-c",
            "import signal,time; signal.signal(signal.SIGABRT, signal.SIG_IGN); time.sleep(60)"])
        Path("child.pid").write_text(str(child.pid))
        time.sleep(60)
    Path(name + ".finished").touch()
    assert name != os.environ["FAIL"], "misc assertion failure"
"""


def run_misc(tmp_path, *, fail="", hang="", empty_receipt=False, job_remaining=None):
    step = misc_step()
    for name in MISC:
        directory = tmp_path / "services" / name
        directory.mkdir(parents=True)
        (directory / "test_case.py").write_text(MISC_TEST)
    logs = tmp_path / "misc-logs"
    logs.mkdir()
    if empty_receipt:
        (logs / "registry.result").symlink_to(os.devnull)
    # Use this interpreter's pytest, without unrelated host plugins.
    python3 = tmp_path / "python3"
    python3.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python3.chmod(0o755)
    started = int(time.time())
    if job_remaining is not None:
        started -= 20 * 60 - job_remaining
    env = {**os.environ, **step["env"], "RUNNER_TEMP": str(tmp_path),
           "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "SUITE_LIMIT_SECONDS": "5",
           "TEST_STACK_DUMP_SECONDS": "1", "MISC_JOB_STARTED": str(started),
           "FAIL": fail, "HANG": hang}
    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env,
                          text=True, capture_output=True, timeout=12)
    out = done.stdout + done.stderr
    assert out.count("::group::services/") == len(MISC), out
    for marker in tmp_path.glob("*.pid"):
        # Linux may still have an already-dead orphan waiting for init to reap it.
        stat = Path("/proc") / marker.read_text() / "stat"
        try:
            assert stat.read_text().split()[2] == "Z", marker
        except FileNotFoundError:
            pass
    return done.returncode, out


def test_misc_passes_only_after_all_five_suites_run(tmp_path):
    code, out = run_misc(tmp_path)
    assert code == 0, out
    assert out.count("1 passed") == 5
    for name in MISC:
        assert f"::group::services/{name} (exit 0," in out
        assert (tmp_path / f"{name}.finished").exists()


def test_misc_assertion_failure_preserves_output_and_runs_next_suite(tmp_path):
    code, out = run_misc(tmp_path, fail="evolution")
    assert code == 1, out
    assert "::error title=Misc suite failed::evolution exited 1" in out
    assert "misc assertion failure" in out
    assert "::group::services/policy-learning (exit 0," in out
    assert out.count("1 passed") == 4


@pytest.mark.parametrize("name", ["registry", "evolution", "policy-learning"])
def test_misc_hang_reports_stack_and_respects_shared_deadline(tmp_path, name):
    code, out = run_misc(tmp_path, hang=name)
    assert code == 1, out
    assert f"::error title=Misc suite hung::{name} ran past" in out
    assert f"::group::services/{name} (exit 124," in out
    assert "in test_misc_suite" in out and (tmp_path / "child.pid").exists()
    if name == "evolution":
        assert not (tmp_path / "policy-learning.pid").exists()
        assert "::group::services/policy-learning (exit not-started," in out
        assert out.count("1 passed") == 3
    else:
        assert out.count("1 passed") == 4
    if name == "policy-learning":
        logs = tmp_path / "misc-logs"
        first = (logs / "evolution.result").read_text().split()
        second = (logs / "policy-learning.result").read_text().split()
        assert 0 < int(second[2]) <= int(first[2]) - int(first[1]) < 5


def test_misc_empty_receipt_fails_even_if_pytest_passed(tmp_path):
    code, out = run_misc(tmp_path, empty_receipt=True)
    assert code == 1 and out.count("1 passed") == 5, out
    assert "::error title=Misc suite failed::registry exited missing" in out


def test_misc_exhausted_job_budget_never_launches_unbounded_timeout_zero(tmp_path):
    code, out = run_misc(tmp_path, job_remaining=90)
    assert code == 1 and out.count("exit not-started") == 5, out
    assert not list(tmp_path.glob("*.pid"))
