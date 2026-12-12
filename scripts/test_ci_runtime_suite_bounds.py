"""CI-RUNTIME-SUITE-HANG-DIAGNOSIS-20261202: runtime suites are bounded and name a hang.

"Run runtime service tests (parallel per service)" runs four suites in the
background and prints their logs afterwards. Before this change a hung suite
used up the 15-minute step limit, the logs were never printed, and the hung
suite could not be identified (3 of 37 runs on 2026-12-01/02). These tests pin
the bounds and run the real step script against throwaway suites.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BRANCH_CI = ROOT / ".github" / "workflows" / "branch-ci.yml"
STEP_NAME = "Run runtime service tests (parallel per service)"
SUITES = ("telemetry", "openclaw-gateway-adapter", "capital", "pantheon-persona-tools")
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
    # Passing suites take at most about 3 minutes in total.
    assert limit >= 2 * 180
    script = step["run"]
    assert f"-k {KILL_AFTER_SECONDS} \"$SUITE_LIMIT_SECONDS\"" in script
    # Every suite starts through the bounded wrapper, and nothing else runs tests.
    # The commands stay literal so ci_test_inventory.py sees what the job covers.
    assert script.count("-m pytest") == 3
    for name in SUITES[:3]:
        assert (f"suite {name} ABRT python3 -X faulthandler -m pytest -q -p no:cacheprovider "
                f"-o \"$dump\" services/{name} &") in script
    assert script.count("npm ") == 2
    assert "suite pantheon-persona-tools TERM sh -c 'npm ci && npm test'" in script


def _fixture_repo(tmp_path: Path) -> tuple[Path, dict]:
    repo = tmp_path / "repo"
    for name in SUITES[:3]:
        (repo / "services" / name).mkdir(parents=True)
    (repo / "services/telemetry/test_ok.py").write_text("def test_ok():\n    assert True\n")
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
    assert "::group::pantheon-persona-tools (exit 0," in out and "npm test" in out


def test_the_test_sweep_does_not_run_these_suites_again():
    """The inventory reads the literal pytest lines; a wrapper it cannot read
    would push about 64 test files into the sweep and run them twice."""
    from scripts import ci_test_inventory

    swept = ci_test_inventory.sweep_files(ROOT)
    doubled = [f for f in swept if f.startswith(tuple(f"services/{n}/" for n in SUITES[:3]))]
    assert doubled == []
