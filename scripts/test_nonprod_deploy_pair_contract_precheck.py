"""The dev deploy checks the exact FE/BFF pair contract before it takes the lease.

Task: DEV-DEPLOY-PAIR-CONTRACT-PRECHECK-20261211 (register RC1 / WP1.6 step 2a).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_TEXT = (ROOT / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)
STEPS = WORKFLOW["jobs"]["deploy-dev"]["steps"]
STEP_NAME = "Check exact FE/BFF pair contract before any dev switch"
STEP = next(item for item in STEPS if item.get("name") == STEP_NAME)
BACKEND_SHA = "b" * 40


def test_order_is_resolve_then_check_then_admission_then_lease() -> None:
    names = [item.get("name") for item in STEPS]
    order = [
        names.index("Resolve exact execute-plans dev payload"),
        names.index(STEP_NAME),
        names.index("Generate immutable exact-pair admission before any dev switch"),
        names.index("Acquire shared dev environment lease"),
        names.index("Deploy dev VM stack under lease"),
    ]
    assert order == sorted(order)
    assert order[1] == order[0] + 1


def test_check_cannot_be_skipped_or_soft_failed() -> None:
    assert set(STEP) == {"name", "id", "shell", "run"}  # no if, env, continue-on-error
    assert "continue-on-error" not in WORKFLOW["jobs"]["deploy-dev"]
    assert "-euo pipefail" in STEP["shell"]
    run = STEP["run"]
    assert "inputs." not in run
    assert "${SKIP" not in run
    assert 'exit "${status}"' in run


def test_check_runs_read_only_without_install_or_network() -> None:
    run = STEP["run"]
    # The checker is invoked once, with no arguments (its default check mode).
    assert (
        'PANTHEON_CONTRACT_ROOT="${GITHUB_WORKSPACE}/.target" node scripts/contract-drift-check.mjs\n'
    ) in run
    assert run.count("contract-drift-check.mjs") == 1
    for forbidden in ("--write", "npm", "npx", "git fetch", "curl", "gh api", "checkout"):
        assert forbidden not in run, forbidden


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _run_step(tmp_path: Path, script: str):
    """Run the real step body against a frontend repo whose checker is `script`."""
    workspace = tmp_path / "workspace"
    frontend = workspace / ".agora-frontend"
    runner_temp = tmp_path / "runner-temp"
    (frontend / "scripts").mkdir(parents=True)
    (workspace / ".target").mkdir()
    runner_temp.mkdir()
    _git(frontend, "init", "--quiet")
    checker = frontend / "scripts/contract-drift-check.mjs"
    checker.write_text(script, encoding="utf-8")
    _git(frontend, "add", ".")
    _git(frontend, "commit", "--quiet", "-m", "requested")
    requested = _git(frontend, "rev-parse", "HEAD")
    # The ref tip moves on; the step must run the requested commit, not the tip.
    checker.write_text('console.error("ref tip checker ran"); process.exit(9);\n', encoding="utf-8")
    _git(frontend, "commit", "--quiet", "-am", "tip")
    tip = _git(frontend, "rev-parse", "HEAD")
    body = STEP["run"].replace("${{ steps.target.outputs.sha }}", BACKEND_SHA)
    body = body.replace("${{ steps.frontend.outputs.sha }}", requested)
    assert "${{" not in body
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", body],
        cwd=workspace,
        env={**os.environ, "GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(runner_temp)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    # No leftover worktree, and .agora-frontend did not move.
    assert list(runner_temp.iterdir()) == []
    assert len(_git(frontend, "worktree", "list").splitlines()) == 1
    assert _git(frontend, "rev-parse", "HEAD") == tip
    return result, requested, workspace


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@needs_node
def test_compatible_pair_passes_and_removes_the_worktree(tmp_path: Path) -> None:
    result, _, workspace = _run_step(
        tmp_path, 'console.log("[contract-drift] root " + process.env.PANTHEON_CONTRACT_ROOT);\n'
    )
    assert result.returncode == 0, result.stderr
    assert f"[contract-drift] root {workspace}/.target" in result.stdout


@needs_node
def test_incompatible_pair_fails_and_names_both_commits_and_message(tmp_path: Path) -> None:
    result, requested, _ = _run_step(
        tmp_path,
        'console.log("[contract-drift] earlier line");\n'
        'console.error("[contract-drift] bundle is not reproducible:\\nspecs/a.json: missing");\n'
        "process.exit(1);\n",
    )
    assert result.returncode == 1
    assert result.stderr.strip().splitlines()[-1] == (
        f"FE/BFF pair contract check failed (exit 1): backend {BACKEND_SHA} frontend {requested}: "
        "[contract-drift] bundle is not reproducible: specs/a.json: missing"
    )


@needs_node
def test_checker_crash_fails_closed(tmp_path: Path) -> None:
    result, requested, _ = _run_step(tmp_path, 'throw new Error("boom");\n')
    assert result.returncode != 0
    error = result.stderr.strip().splitlines()[-1]
    assert BACKEND_SHA in error and requested in error and "boom" in error
