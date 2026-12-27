"""Replay the gap between PR approval and the canonical integration receipt."""

from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".orchestrator"))

import supervisor
from test_supervisor import config_fixture, planner_decision
from scripts.git import auto_integrator
from scripts.git.test_auto_integrator import APPROVED_HEAD, FakeRunner, approved_gate, green_pr


# The original dev workflow runs on pull_request and only accepts promotion
# inputs. Once PR Fast CI lands, the same board needs a PR-bound full run.
SPLIT_CI = (ROOT / ".github/workflows/pr-fast-ci.yml").is_file()


@pytest.fixture
def board(tmp_path):
    config = config_fixture(tmp_path)
    policy = json.loads((ROOT / ".orchestrator/config.json").read_text())
    config["review_gate"] = policy["review_gate"]
    config["branch_workflow"] = policy["branch_workflow"]
    gate = approved_gate()
    task = gate.state["tasks"][0]
    binding = gate.events[0]["review_binding"]
    task.update(
        target_repo="pantheon",
        generation=1,
        review_binding=dict(binding),
        delivery_binding={"kind": "pull_request", **binding},
    )
    return config, gate, task


@pytest.mark.parametrize(
    "run",
    ["absent", "queued", "in_progress"] + (["unknown", "success"] if SPLIT_CI else []),
)
def test_unreported_full_checks_across_integration_passes(board, run):
    config, gate, task = board
    original = deepcopy(gate.state)
    pr = green_pr()
    pr["url"] = f"https://github.com/ajoe734/pantheon/pull/{pr['number']}"
    pr["mergeStateStatus"] = "BLOCKED"
    pr["statusCheckRollup"] = [
        check for check in pr["statusCheckRollup"]
        if check["name"] not in {"Smoke acceptance", "Service suites"}
    ]
    if run in {"queued", "in_progress"}:
        pr["statusCheckRollup"].append(
            {"name": "Smoke acceptance", "status": run.upper(), "conclusion": None}
        )
    runs = []
    if run in {"queued", "in_progress", "success"}:
        runs.append({
            "id": 101,
            "event": "workflow_dispatch",
            "head_sha": APPROVED_HEAD,
            "head_branch": pr["headRefName"],
            "display_title": f"Branch CI Gate PR#{pr['number']} {APPROVED_HEAD}",
            "status": "completed" if run == "success" else run,
            "conclusion": "success" if run == "success" else None,
        })
    # Use the workflow API fixture shipped with the split. Reuse the runner
    # across passes so a successful POST is visible as queued on the next GET.
    options = {
        "branch_ci_runs": runs,
        "branch_ci_runs_query_error": "HTTP 503" if run == "unknown" else "",
    } if SPLIT_CI else {}
    runner = FakeRunner(pr=pr, **options)

    for attempt in range(3):
        assert not planner_decision(config, task)["eligible"]
        assert supervisor.task_execution_dispatch_candidate(
            config, task, task["owner"], {task["id"]: task}
        ) is None
        candidate, = auto_integrator.integration_candidates(gate.state, config=config)
        result = auto_integrator.integrate_candidate(
            candidate, auto_integrator.Settings(), runner, execute=True,
            open_unblock=False, gate=gate, config=config,
        )
        assert result.action == "waiting", result.detail
        assert "checks are pending" in result.detail
        if SPLIT_CI:
            assert len(runner.branch_ci_dispatches) == int(run == "absent")
            if run == "unknown":
                assert "unknown" in result.detail
            if run == "absent" and attempt > 0:
                assert "queued" in result.detail
        assert gate.state == original

    assert not runner.dispatches  # No second canonical review.
    if SPLIT_CI:
        expected = {
            "ref": pr["headRefName"],
            "inputs": {
                "expected_head_sha": APPROVED_HEAD,
                "pr_number": str(pr["number"]),
                "base_ref": "dev",
            },
        }
        assert runner.branch_ci_dispatches == ([expected] if run == "absent" else [])
    else:
        assert not any("/dispatches" in " ".join(cmd) for cmd in runner.commands)


@pytest.mark.parametrize("failed_check", ["Service suites", "Test sweep (shard 1)"])
def test_reported_failure_prevents_missing_check_recovery(board, failed_check):
    config, gate, task = board
    pr = green_pr()
    pr["mergeStateStatus"] = "BLOCKED"
    checks = pr["statusCheckRollup"]
    suites = next(check for check in checks if check["name"] == "Service suites")
    if failed_check == "Service suites":
        suites["conclusion"] = "FAILURE"
    else:
        # PR #9435 had a failed shard before the aggregate job ran.
        suites.update(status="QUEUED", conclusion=None)
        checks.append(
            {"name": failed_check, "status": "COMPLETED", "conclusion": "FAILURE"}
        )
    runner = FakeRunner(pr=pr)
    candidate, = auto_integrator.integration_candidates(gate.state, config=config)
    result = auto_integrator.integrate_candidate(
        candidate, auto_integrator.Settings(), runner, execute=True,
        open_unblock=False, gate=gate, config=config,
    )
    assert result.action == "blocked"
    assert f"failing checks: {failed_check}." in result.detail
    assert not any("/dispatches" in " ".join(cmd) for cmd in runner.commands)
    assert not planner_decision(config, task)["eligible"]


def test_only_current_receipt_releases_owner_closeout(board):
    config, gate, task = board
    task["integration_receipt"] = {
        "version": 1,
        "result": "landed",
        "observation": "performed_merge",
        "task_generation": task["generation"],
        "repository": "ajoe734/pantheon",
        "target_branch": "dev",
        "pr": task["review_binding"]["pr"],
        "head_sha": "b" * 40,
        "merge_commit_sha": "c" * 40,
        "observed_at": "2026-12-27T00:00:00Z",
        "source": "canonical_auto_integrator",
    }
    assert not planner_decision(config, task)["eligible"]
    assert len(auto_integrator.integration_candidates(gate.state, config=config)) == 1

    task["integration_receipt"]["head_sha"] = APPROVED_HEAD
    assert not auto_integrator.integration_candidates(gate.state, config=config)
    decision = planner_decision(config, task)
    assert decision["eligible"]
    assert decision["reason"] == supervisor.REASON_OWNED_FINALIZE
    assert supervisor.stale_dispatch_skip_message(
        config, decision["event"], {task["id"]: task}
    ) is None
