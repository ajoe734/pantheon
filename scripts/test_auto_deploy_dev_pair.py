from copy import deepcopy
import ast
import base64
import fnmatch
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from scripts.auto_deploy_dev_pair import (
    BACKEND,
    CLOSEOUT_REPORT_PATHS,
    FRONTEND,
    RETAINED_BUILD_INPUTS,
    ControllerError,
    drill_title,
    pair_title,
    reconcile,
)

B, F, OLD = "b" * 40, "f" * 40, "0" * 40
DEFAULT_LEASE_PIN = "09955f592202d0896ccc982fd76862184ee16859"


def _workflow_with_pins(*pins):
    blocks = []
    for idx, pin in enumerate(pins, 1):
        blocks.append(
            f"  job_{idx}:\n"
            f"    steps:\n"
            f"      - name: Checkout pinned lease controller\n"
            f"        uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5\n"
            f"        with:\n"
            f"          repository: ajoe734/pantheon\n"
            f"          ref: {pin}\n"
            f"          path: .lease-controller\n"
        )
    return "name: Nonprod Deploy\njobs:\n" + "\n".join(blocks)


def _workflow_with_single_pin(pin, *, step_count=3):
    blocks = []
    for idx in range(1, step_count + 1):
        blocks.append(
            f"  job_{idx}:\n"
            f"    steps:\n"
            f"      - name: Checkout pinned lease controller\n"
            f"        uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5\n"
            f"        with:\n"
            f"          repository: ajoe734/pantheon\n"
            f"          ref: ${{{{ env.DEV_LEASE_CONTROLLER_SHA }}}}\n"
            f"          path: .lease-controller\n"
        )
    return (
        "name: Nonprod Deploy\n"
        "env:\n"
        f'  DEV_LEASE_CONTROLLER_SHA: "{pin}"\n'
        "jobs:\n" + "\n".join(blocks)
    )


def _compensate_with_pin(pin):
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'PINNED_LEASE_CONTROLLER_SHA="{pin}"\n'
    )


def _compensate_without_pin():
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        '[[ -n "${PANTHEON_LEASE_CONTROLLER_SHA:-}" ]] || exit 75\n'
    )


def _contents_payload(text):
    raw = base64.b64encode(text.encode("utf-8")).decode("ascii")
    wrapped = "\n".join(raw[i:i + 60] for i in range(0, len(raw), 60)) + "\n"
    return {"type": "file", "encoding": "base64", "content": wrapped}


class Client:
    def __init__(self, repo, sha):
        self.repository, self.sha = repo, sha
        self.ci = "success"
        self.extra_ci = []  # (run_id, sha, conclusion) for non-tip commits
        self.active = False
        self.deploys = []
        self.failed_steps = {}
        self.comparisons = {}
        self.dispatches = []
        self.move_on_read = False
        self.reads = 0
        self.dispatch_head = None  # dev tip at dispatch time, as GitHub reports it
        # dev push runs of pantheon-integration-gate.yml: (run_id, sha, status, conclusion)
        self.gate = []
        self.gate_reads = 0
        # CI-READER-GUARD-ADVISORY-FAIL-OPEN-20261202: per-run Branch CI jobs and check-run
        # annotations for reader-audit verification. Unspecified Branch CI run ids default to
        # a matched Smoke acceptance job with empty annotations so existing tests keep their
        # contract; tests may override with explicit payloads or Exceptions.
        self.ci_jobs = {}
        self.annotations = {}
        # DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208: GitHub contents responses for lease
        # controller pin checks. Unspecified (path, ref) entries default to matching pins so
        # existing tests retain their contract; tests may override with text, dicts, or Exceptions.
        self.contents = {}
        self.contents_reads = []
        self.default_lease_pin = DEFAULT_LEASE_PIN

    def get_ref(self, ref):
        self.reads += 1
        return "c" * 40 if self.move_on_read and self.reads > 1 else self.sha

    def request(self, method, path):
        query = parse_qs(urlparse(path).query)
        if "/contents/" in path:
            parsed = urlparse(path)
            file_path = parsed.path.split("/contents/", 1)[1]
            ref = query.get("ref", [None])[0]
            self.contents_reads.append((file_path, ref))
            if (file_path, ref) in self.contents:
                entry = self.contents[(file_path, ref)]
            elif file_path in self.contents:
                entry = self.contents[file_path]
            elif file_path == ".github/workflows/nonprod-deploy.yml":
                entry = _workflow_with_single_pin(self.default_lease_pin)
            elif file_path == "scripts/compensate_cross_repo_release.sh":
                entry = _compensate_without_pin()
            else:
                raise ControllerError(f"404 not found: {file_path}@{ref}")
            if isinstance(entry, Exception):
                raise entry
            if isinstance(entry, dict):
                return entry
            return _contents_payload(entry)
        if "/compare/" in path:
            comparison = self.comparisons.get(path.rsplit("/", 1)[-1], {})
            if isinstance(comparison, Exception):
                raise comparison
            return comparison
        if "/check-runs/" in path and "/annotations" in path:
            job_id = int(urlparse(path).path.split("/")[-2])
            payload = self.annotations.get(job_id, [])
            if isinstance(payload, Exception):
                raise payload
            return payload
        if "/jobs" in path:
            run_id = int(urlparse(path).path.split("/")[-2])
            if run_id in self.ci_jobs:
                payload = self.ci_jobs[run_id]
                if isinstance(payload, Exception):
                    raise payload
                return payload
            ci_run_shas = {1: self.sha, **{rid: sha for rid, sha, _ in self.extra_ci}}
            deploy_ids = {run["id"] for run in self.deploys}
            if run_id in ci_run_shas and run_id not in deploy_ids and run_id not in self.failed_steps:
                return {"total_count": 1, "jobs": [{
                    "id": 1000 + run_id,
                    "run_id": run_id,
                    "head_sha": ci_run_shas[run_id],
                    "head_branch": "dev",
                    "name": "Smoke acceptance",
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [{"name": "Build-input reader inventory guard",
                               "status": "completed", "conclusion": "success"}],
                }]}
            step = self.failed_steps.get(run_id, "Deploy dev VM stack under lease")
            return {"jobs": [{"name": "Deploy dev under shared environment lease",
                "steps": [{"name": step, "conclusion": "failure"}]}]}
        if "status" in query:
            return {"workflow_runs": [{"html_url": "https://github.test/active"}] if self.active else []}
        if "pantheon-integration-gate.yml" in path:
            self.gate_reads += 1
            return {"workflow_runs": [{"id": rid, "head_sha": sha, "head_branch": "dev", "event": "push",
                "status": status, "conclusion": conclusion, "html_url": f"https://github.test/gate/{rid}"}
                for rid, sha, status, conclusion in self.gate]}
        if "branch-ci.yml" in path:
            ci_runs = [{"id": 1, "head_sha": self.sha, "head_branch": "dev",
                "event": "push", "status": "completed", "conclusion": self.ci}]
            ci_runs += [{"id": rid, "head_sha": sha, "head_branch": "dev", "event": "push",
                "status": "completed", "conclusion": conclusion} for rid, sha, conclusion in self.extra_ci]
            return {"workflow_runs": [item for item in ci_runs
                if query.get("head_sha", [item["head_sha"]])[0] == item["head_sha"]]}
        dispatched = [{"id": 99, "head_sha": self.dispatch_head or inputs["ref"], "status": "queued",
            "display_title": f"Dev release {inputs['ref']} + {inputs['frontend_sha']}",
            "html_url": "https://github.test/99"} for _, inputs, _ in self.dispatches[:1]]
        history = self.deploys + dispatched
        return {"workflow_runs": [run for run in history
            if query.get("head_sha", [run["head_sha"]])[0] == run["head_sha"]]}

    def dispatch(self, workflow, inputs, ref):
        self.dispatches.append((workflow, inputs, ref))


def deploy_run(run_id, conclusion, backend=B, frontend=F):
    return {"id": run_id, "head_sha": backend, "status": "completed", "conclusion": conclusion,
            "display_title": f"Dev release {backend} + {frontend}",
            "html_url": f"https://github.test/{run_id}"}


def setup_pair(host_b=OLD, host_f=OLD):
    backend, frontend = Client(BACKEND, B), Client(FRONTEND, F)
    # DEV-PAIR-FE-CANDIDATE-GATE-GREEN-20261130: the frontend tip's dev push integration gate is green.
    frontend.gate = [(1, F, "completed", "success")]
    manifest = {"app": "execute-plans", "repository": FRONTEND, "sourceBranch": "dev",
        "deploymentState": "accepted", "profile": "operator-live", "frontendSha": host_f,
        "bffCommit": host_b, "releaseAdmission": {
            "backend": {"commitSha": host_b}, "frontend": {"commitSha": host_f}}}
    manifest["buildMode"] = {"VITE_BFF_MODE": "live", "VITE_BFF_FALLBACK": "strict",
        "VITE_BFF_REAL_WRITES": "true", "VITE_BFF_ALLOW_DEV_STUB_WRITES": "false",
        "VITE_BFF_EMBEDDED_BEARER_TOKEN": "false"}
    version = {"source_commit_sha": host_b, "config_posture": {"auth_mode": "strict", "auth_stub": False}}
    def fetch(url):
        return deepcopy(manifest if url.endswith("deployment.json") else version)
    def run(**kwargs):
        return reconcile(backend, frontend, fe_url="https://fe.test", bff_url="https://bff.test",
                         fetch=fetch, sleep=lambda _: None, **kwargs)
    return backend, frontend, manifest, version, run


@pytest.mark.parametrize("host_b,host_f", [(OLD, F), (B, OLD), (OLD, OLD)])
def test_backend_frontend_and_combined_changes_dispatch_exact_pair(host_b, host_f):
    backend, _, _, _, run = setup_pair(host_b, host_f)
    result = run(apply=True)
    assert result["state"] == "dispatched"
    workflow, inputs, ref = backend.dispatches[0]
    assert workflow == "nonprod-deploy.yml" and ref == "dev"
    assert inputs["ref"] == B and inputs["frontend_sha"] == F
    assert inputs["frontend_profile"] == "operator-live"
    assert inputs["component"] == "root" and inputs["allow_dirty"] == "false"
    # Automatic dev releases are deploy-only: the full input set is pinned and
    # no functional-gate / PAPER_BOOTSTRAP_REQUESTED input may be sent.
    assert inputs == {
        "environment": "dev", "component": "root", "ref": B, "frontend_sha": F,
        "frontend_ref": "dev", "frontend_profile": "operator-live",
        "dev_auth_profile": "strict", "allow_dirty": "false",
    }


def test_accepted_pair_is_noop_but_live_bff_drift_is_not():
    backend, _, _, version, run = setup_pair(B, F)
    assert run(apply=True)["state"] == "up_to_date"
    assert not backend.dispatches
    version["source_commit_sha"] = OLD
    assert run(apply=True)["state"] == "dispatched"


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("conclusion", [None, "failure", "cancelled", "skipped"])
def test_both_exact_commits_need_successful_ci(which, conclusion):
    setup = setup_pair()
    setup[which].ci = conclusion
    assert setup[-1](apply=True)["state"] == "waiting_for_ci"
    assert not setup[0].dispatches


@pytest.mark.parametrize("which", [0, 1])
def test_running_backend_or_frontend_is_not_cancelled_or_redispatched(which):
    setup = setup_pair()
    setup[which].active = True
    assert setup[-1](apply=True)["state"] == "deployment_in_progress"
    assert not setup[0].dispatches


def test_inspection_does_not_consume_dispatch_or_require_new_publish_cut():
    backend, _, _, _, run = setup_pair()
    # No remembered publish watermark: both runs independently inspect hosting.
    assert run()["state"] == "ready"
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_failed_pair_is_reported_and_not_redispatched(conclusion):
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10, conclusion)]
    for apply in (False, True):
        result = run(apply=apply)
        assert result["state"] == "failed_pair_not_retried"
        assert result["run_url"] == "https://github.test/10"
    assert not backend.dispatches


def test_dispatch_is_correlated_by_title_when_dev_advanced_past_selected_backend():
    backend, _, _, _, run = setup_pair()
    backend.dispatch_head = "d" * 40  # workflow_dispatch head_sha is the dev tip, not the selected backend
    result = run(apply=True)
    assert result["state"] == "dispatched" and result["run_url"] == "https://github.test/99"


def test_failed_pair_whose_run_head_is_a_later_dev_tip_is_not_redispatched():
    backend, _, _, _, run = setup_pair()
    failed = deploy_run(10, "failure")
    failed["head_sha"] = "d" * 40
    backend.deploys = [failed]
    for apply in (False, True):
        result = run(apply=apply)
        assert result["state"] == "failed_pair_not_retried"
        assert result["run_url"] == "https://github.test/10"
    assert not backend.dispatches


def test_correlation_refuses_preexisting_or_other_pair_runs():
    backend, _, _, _, run = setup_pair()
    backend.dispatch_head = "d" * 40
    backend.deploys = [{**deploy_run(10, "success", OLD, F), "status": "queued"}]
    other = backend.request
    backend.request = lambda m, path: ({"workflow_runs": backend.deploys}
        if "/actions/workflows/" in path and "nonprod-deploy" in path and "status" not in path else other(m, path))
    backend.dispatch = lambda *a, **k: backend.dispatches.append(a)
    with pytest.raises(ControllerError, match="could not be correlated"):
        run(apply=True)


def test_attempt_that_never_acquired_the_dev_lease_does_not_fail_the_pair():
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10, "failure")]
    backend.failed_steps[10] = "Acquire shared dev environment lease"
    assert run(apply=True)["state"] == "dispatched"
    backend.failed_steps[10] = "Start identity-bound lease heartbeat"
    backend.dispatches.clear()
    assert run(apply=True)["state"] == "failed_pair_not_retried"


def test_market_session_refresh_failure_is_post_switch_and_not_retried():
    # The refresh now runs after the candidate stack deploy, so a failure is compensated
    # like other post-switch failures and the same pair is not retried automatically.
    from scripts.auto_deploy_dev_pair import MARKET_REFRESH_STEP, LEASE_STEP, PRE_MUTATION_STEPS
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    # The workflow no longer has the refresh step; the checker still classifies it.
    assert f"- name: {MARKET_REFRESH_STEP}\n" not in workflow and MARKET_REFRESH_STEP != LEASE_STEP
    assert MARKET_REFRESH_STEP not in PRE_MUTATION_STEPS
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10, "failure")]
    for step in (MARKET_REFRESH_STEP, "Capture actual prior artifacts under pinned dev lease",
                 "Deploy dev VM stack under lease", "Ensure governed dev paper baseline under lease"):
        backend.failed_steps[10] = step
        backend.dispatches.clear()
        for apply in (False, True):
            assert run(apply=apply)["state"] == "failed_pair_not_retried", step
        assert not backend.dispatches


@pytest.mark.parametrize("failed_backend,failed_frontend", [(OLD, F), (B, OLD)])
def test_new_merge_on_either_dev_tip_after_failure_dispatches(failed_backend, failed_frontend):
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10, "failure", failed_backend, failed_frontend)]
    assert run(apply=True)["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == B and backend.dispatches[0][1]["frontend_sha"] == F


@pytest.mark.parametrize("history,expected", [
    (["failure", "cancelled"], "dispatched"),
    (["cancelled"], "dispatched"),
    (["failure", "success"], "dispatched"),
    (["success", "failure"], "failed_pair_not_retried"),
])
def test_only_latest_completed_attempt_of_the_pair_decides(history, expected):
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10 + index, conclusion) for index, conclusion in enumerate(history)]
    assert run(apply=True)["state"] == expected


def test_pair_title_matches_nonprod_deploy_run_name():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text()
    assert "format('Dev release {0} + {1}', inputs.ref || github.sha, inputs.frontend_sha)" in workflow
    assert pair_title(B, F) == f"Dev release {B} + {F}"


def test_new_merge_during_inspection_defers_without_dispatch():
    backend, _, _, _, run = setup_pair()
    backend.move_on_read = True
    assert run(apply=True)["state"] == "superseded_before_dispatch"
    assert not backend.dispatches


def test_unaccepted_or_incomplete_baseline_does_not_trigger_blind_deploy():
    backend, _, manifest, _, run = setup_pair()
    manifest["deploymentState"] = "candidate"
    with pytest.raises(ControllerError, match="baseline"):
        run(apply=True)
    assert not backend.dispatches


def test_temporary_proof_profile_is_never_automatically_propagated():
    backend, _, manifest, _, run = setup_pair()
    manifest["profile"] = "write-proof"
    assert run(apply=True)["state"] == "waiting_for_persistent_profile"
    assert not backend.dispatches


def test_read_only_profile_is_preserved():
    backend, _, manifest, _, run = setup_pair()
    manifest["profile"] = "read-only"
    manifest["buildMode"]["VITE_BFF_REAL_WRITES"] = "false"
    run(apply=True)
    assert backend.dispatches[0][1]["frontend_profile"] == "read-only"


def test_conflicting_profile_flags_cannot_enable_writes():
    backend, _, manifest, _, run = setup_pair()
    manifest["buildMode"]["VITE_BFF_REAL_WRITES"] = "false"
    with pytest.raises(ControllerError, match="posture"):
        run(apply=True)
    assert not backend.dispatches


def report_compare(files=None, **overrides):
    if files is None:
        files = [{"filename": path, "status": "modified"} for path in sorted(CLOSEOUT_REPORT_PATHS)]
    payload = {
        "status": "ahead",
        "ahead_by": 1,
        "behind_by": 0,
        "total_commits": 1,
        "commits": [{"sha": B}],
        "files": files,
    }
    payload.update(overrides)
    return payload


def test_three_closeout_reports_only_with_unchanged_fe_and_coherent_served_be_never_dispatches():
    backend, _, manifest, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = report_compare()
    for apply in (False, True):
        result = run(apply=apply)
        assert result["state"] == "report_only_no_deploy"
        assert result["state"] != "up_to_date"
        assert result["backend_sha"] == B
        assert result["served_backend_sha"] == OLD
        assert result["frontend_sha"] == F
        assert result["frontend_profile"] == "operator-live"
    manifest["profile"] = "read-only"
    manifest["buildMode"]["VITE_BFF_REAL_WRITES"] = "false"
    readonly = run(apply=True)
    assert readonly["state"] == "report_only_no_deploy"
    assert readonly["frontend_profile"] == "read-only"
    assert not backend.dispatches


@pytest.mark.parametrize("extra_path", [
    "scripts/auto_deploy_dev_pair.py",
    "tests/integration/l12/test_stimulus_cross_loop_deployed_e2e.py",
    "docs/deployment/evidence/ep5-human-gate-input/evidence.json",
])
def test_closeout_reports_plus_other_backend_path_still_dispatches(extra_path):
    backend, _, _, _, run = setup_pair(OLD, F)
    files = [{"filename": path, "status": "modified"} for path in sorted(CLOSEOUT_REPORT_PATHS)]
    files.append({"filename": extra_path, "status": "modified"})
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=files)
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


def test_changed_frontend_still_dispatches_even_when_backend_is_closeout_reports_only():
    backend, _, _, _, run = setup_pair(OLD, OLD)
    backend.comparisons[f"{OLD}...{B}"] = report_compare()
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


@pytest.mark.parametrize("comparison", [
    ControllerError("compare unavailable"),
    {},
    report_compare(status="diverged"),
    report_compare(behind_by=1),
    report_compare(files=[]),
    report_compare(truncated=True),
    report_compare(ahead_by=2, total_commits=2, commits=[{"sha": B}]),
    report_compare(total_files=4),
    report_compare(files=[{
        "filename": "docs/deployment/latest-dev-six-area-closure.md",
        "status": "modified",
        "truncated": True,
    }]),
    report_compare(files=[{
        "filename": "docs/deployment/latest-dev-six-area-closure.md",
        "status": "renamed",
        "previous_filename": "scripts/auto_deploy_dev_pair.py",
    }]),
    report_compare(files=[{
        "filename": "scripts/auto_deploy_dev_pair.py",
        "status": "renamed",
        "previous_filename": "docs/deployment/latest-dev-six-area-closure.md",
    }]),
    report_compare(files=[{
        "filename": "docs/deployment/latest-dev-six-area-closure.md",
        "status": "renamed",
    }]),
    report_compare(files=[{
        "filename": "scripts/auto_deploy_dev_pair.py",
        "status": "removed",
    }]),
])
def test_unknown_truncated_or_rename_outside_report_paths_cannot_suppress_real_change(comparison):
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = comparison
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


@pytest.mark.parametrize("drift", ["bff_version", "backend_admission", "frontend_admission"])
def test_inconsistent_served_identity_cannot_masquerade_as_report_only(drift):
    other = "1" * 40
    backend, _, manifest, version, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = report_compare()
    backend.comparisons[f"{other}...{B}"] = report_compare()
    if drift == "bff_version":
        version["source_commit_sha"] = other
    elif drift == "backend_admission":
        manifest["releaseAdmission"]["backend"]["commitSha"] = other
    else:
        manifest["releaseAdmission"]["frontend"]["commitSha"] = OLD
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


def drill_run(run_id, conclusion, backend=B, frontend=F):
    return {**deploy_run(run_id, conclusion, backend, frontend),
            "display_title": drill_title(backend, frontend)}


def test_drill_run_name_is_distinct_and_matches_workflow():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text()
    # The drill dispatch input and its run name were removed from the workflow
    # (no run ever used them); only the checker's recognition stays.
    assert "Dev compensation drill" not in workflow
    assert drill_title(B, F) == f"Dev compensation drill {B} + {F}"
    assert drill_title(B, F) != pair_title(B, F)


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_failed_drill_never_counts_as_a_failed_attempt_of_the_pair(conclusion):
    backend, _, _, _, run = setup_pair()
    backend.deploys = [drill_run(10, conclusion)]
    assert run(apply=False)["state"] != "failed_pair_not_retried"
    assert run(apply=True)["state"] == "dispatched"


def test_failed_drill_does_not_mask_or_clear_a_failed_normal_run():
    backend, _, _, _, run = setup_pair()
    backend.deploys = [deploy_run(10, "failure"), drill_run(11, "failure")]
    result = run(apply=True)
    assert result["state"] == "failed_pair_not_retried"
    assert result["run_url"] == "https://github.test/10"
    backend.deploys = [drill_run(10, "failure"), deploy_run(11, "failure")]
    assert run(apply=True)["state"] == "failed_pair_not_retried"


A1 = "a" * 40  # aeb227ff3 in the 2026-11-17 replay: green, on dev, not the tip


def ahead(**overrides):
    return {"status": "ahead", "ahead_by": 1, "behind_by": 0, **overrides}


def test_selects_newest_green_ancestor_when_tip_ci_is_cancelled_replay_20261117():
    # 00:10Z-00:55Z: six consecutive tip runs were cancelled while aeb227ff3 was green.
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(0, A1, "success"), (2, "d" * 40, "cancelled"), (3, "e" * 40, "cancelled")]
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{A1}"] = ahead()
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == A1 and backend.dispatches[0][1]["frontend_sha"] == F
    assert result["tip_backend_sha"] == B


def test_green_commit_off_dev_or_not_ahead_of_served_is_never_selected():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(5, A1, "success")]
    backend.comparisons[f"{A1}...{B}"] = {"status": "diverged"}  # not on dev
    assert run(apply=True)["state"] == "waiting_for_ci"
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{A1}"] = {"status": "behind"}  # older than served
    assert run(apply=True)["state"] == "waiting_for_ci"
    assert not backend.dispatches


def test_served_green_commit_is_up_to_date_while_tip_waits_not_redeployed():
    backend, _, _, _, run = setup_pair(A1, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(0, A1, "success")]
    backend.comparisons[f"{A1}...{B}"] = ahead()
    assert run(apply=True)["state"] == "waiting_for_ci"
    assert not backend.dispatches


def test_failed_pair_is_evaluated_for_the_selected_candidate_not_the_tip():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(0, A1, "success")]
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{A1}"] = ahead()
    backend.deploys = [deploy_run(10, "failure", B, F)]  # tip pair failed earlier: irrelevant
    assert run(apply=True)["state"] == "dispatched"
    backend.deploys = [deploy_run(11, "failure", A1, F)]
    backend.dispatches.clear()
    assert run(apply=True)["state"] == "failed_pair_not_retried"


def test_tip_moving_past_an_unchanged_candidate_does_not_supersede():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(0, A1, "success")]
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{A1}"] = ahead()
    backend.comparisons[f"{A1}...{'c' * 40}"] = ahead()
    backend.move_on_read = True
    assert run(apply=True)["state"] == "dispatched"


def test_workflow_accepts_older_green_payload_on_dev_and_names_script_source():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/nonprod-deploy.yml").read_text()
    assert 'git merge-base --is-ancestor "${sha}" "${trusted_ref}"' in workflow
    assert 'git merge-base --is-ancestor "${requested}" "${ref_tip}"' in workflow
    assert "has no successful dev push Branch CI run" in workflow
    assert '"${sha}" != "${trusted_ref}"' not in workflow.split("- name: Resolve and validate dev payload")[1].split("docker compose")[0]
    # Older payload: deploy scripts run from .target (the payload), workflow from dev tip.
    assert "Deploy scripts under .target/ come from that payload" in workflow


def test_summary_reports_deployed_and_acceptance_separately():
    from scripts.auto_deploy_dev_pair import summary_lines
    text = summary_lines({"state": "dispatched", "run_url": "u"})
    assert "- deployed: pending" in text and "- acceptance: pending" in text
    assert summary_lines({"state": "up_to_date"}) == ""


from scripts.auto_deploy_dev_pair import is_non_build_input, summary_lines


# Inventory/guard discovery uses source only: never import a service or execute a walk.
BUILD_INPUT_INVENTORY = (
    "docs/deployment/evidence/DEV-DEPLOY-SKIP-TEST-EVIDENCE-ONLY-20261201/"
    "build-input-inventory.json"
)
_WALK_METHODS = {"glob", "rglob", "walk", "iglob", "iterdir", "listdir", "scandir"}
_CANDIDATE_REF = re.compile(
    r"docs/deployment/evidence(?:/[^\s\"'`,;()\[\]]*)?"
    r"|(?:services|acceptance)/[^\s\"'`,;()\[\]]*(?:/tests/[^\s\"'`,;()\[\]]*|/test_[^\s\"'`,;()\[\]]*|/conftest\.py)"
    r"|(?:services|acceptance)\.[\w.]*\btest_[\w.]*"
)


def _candidate_class(path):
    parts = Path(path).parts
    if path.startswith("docs/deployment/evidence/"):
        return "evidence"
    if len(parts) == 2 and parts[0] == "acceptance" and parts[-1].startswith("test_") and path.endswith(".py"):
        return "acceptance_pytest"
    if parts and parts[0] == "services" and (
        "tests" in parts[1:-1] or parts[-1] == "conftest.py"
        or (parts[-1].startswith("test_") and path.endswith(".py"))
    ):
        return "service_test"
    return None


def _guard_source_paths(root):
    # COPY . brings these sources into the image. Respect the repository's actual
    # dockerignore; tests and the candidate evidence corpus are data being classified.
    ignored = [s.strip().rstrip("/") for s in (root / ".dockerignore").read_text().splitlines()
               if s.strip() and not s.startswith("#")]
    tracked = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                             capture_output=True, text=True).stdout.split("\0")
    for path in sorted(filter(None, tracked)):
        parts = Path(path).parts
        if any(fnmatch.fnmatchcase(path, pattern) or path.startswith(pattern + "/")
               or ("/" not in pattern and any(fnmatch.fnmatchcase(p, pattern) for p in parts))
               for pattern in ignored):
            continue
        if "tests" in parts or Path(path).name.startswith("test_") or Path(path).name == "conftest.py":
            continue
        if _candidate_class(path) or not (root / path).is_file():
            continue
        # Documentation JSON is a record, not executable code/configuration. Python
        # and shell examples are still audited because COPY . includes them.
        if parts[0] == "docs" and Path(path).suffix not in {".py", ".sh"}:
            continue
        if Path(path).suffix in {".py", ".sh", ".json", ".yaml", ".yml"} or "Dockerfile" in Path(path).name:
            yield path


_BLOCK_ITEMS = (ast.stmt, ast.excepthandler, ast.match_case)
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _is_block(item):
    return isinstance(item, _BLOCK_ITEMS)


def _header_nodes(node):
    """Child nodes of a statement that are not nested blocks: a ``for``/``if``/``with``/``def``
    contributes its header only, a simple statement contributes everything."""
    return [item for _, value in ast.iter_fields(node)
            for item in (value if isinstance(value, list) else [value])
            if isinstance(item, ast.AST) and not _is_block(item)]


def _header_dump(node):
    parts = [type(node).__name__]
    for name, value in ast.iter_fields(node):
        items = value if isinstance(value, list) else [value]
        if any(_is_block(i) for i in items):
            continue
        parts.append(name + "=" + ",".join(
            ast.dump(i, include_attributes=False) if isinstance(i, ast.AST) else repr(i) for i in items))
    return ";".join(parts)


def _uses(nodes):
    """Free names read and ``self.attr`` reads in the given nodes. Names bound by a comprehension
    target or lambda parameter are local to it and are not dependencies of the enclosing scope; the
    outermost iterable and lambda defaults are evaluated outside and stay dependencies."""
    names = set()

    def targets(node):
        return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}

    def walk(n, bound):
        if isinstance(n, ast.Name):
            if isinstance(n.ctx, ast.Load) and n.id not in bound:
                names.add(n.id)
            return
        if (isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load)
                and isinstance(n.value, ast.Name) and n.value.id == "self" and "self" not in bound):
            names.add("self." + n.attr)
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            inner = set(bound)
            for index, gen in enumerate(n.generators):
                walk(gen.iter, bound if index == 0 else inner)
                inner |= targets(gen.target)
                for cond in gen.ifs:
                    walk(cond, inner)
            for part in ([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]):
                walk(part, inner)
            return
        if isinstance(n, ast.Lambda):
            a = n.args
            params = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs + [y for y in (a.vararg, a.kwarg) if y]}
            for default in [*a.defaults, *(d for d in a.kw_defaults if d is not None)]:
                walk(default, bound)
            walk(n.body, set(bound) | params)
            return
        for child in ast.iter_child_nodes(n):
            walk(child, bound)

    for top in nodes:
        walk(top, frozenset())
    return names


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)


def _stores(node):
    """Names bound in the enclosing scope by ``node``: comprehension and lambda targets are lexically
    scoped to the comprehension and do not bind here (a walrus inside one does)."""
    if isinstance(node, _COMPREHENSIONS):
        for n in ast.walk(node):
            if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                yield n.target.id
        return
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        yield node.id
    for child in ast.iter_child_nodes(node):
        yield from _stores(child)


def _arm_guards(node, parents):
    """Control-flow edges from the enclosing scope down to ``node``: for every enclosing block
    statement/handler/case its header plus the arm (body/orelse/handlers/finalbody/...) taken."""
    chain = []
    while node in parents:
        parent = parents[node]
        if isinstance(parent, _SCOPES) or isinstance(parent, ast.Module):
            break
        if _is_block(node) and _is_block(parent):
            arm = next(f for f, v in ast.iter_fields(parent)
                       if node is v or (isinstance(v, list) and any(node is i for i in v)))
            chain.append((_header_dump(parent) + "@" + arm, _uses(_header_nodes(parent))))
        node = parent
    return tuple(reversed(chain))


def _pos(node):
    """Source order of a node: line and column, so statements sharing a line keep their order."""
    return (node.lineno, node.col_offset)


def _scope_definitions(scope, parents):
    """name -> [(definition text, names it uses)] for every binding made directly in this scope:
    parameters, assignment/for/with/walrus targets, imports (the alias binding the name only) and,
    for a class, ``self.attr = ...`` stores in its methods."""
    definitions = {}

    def add(name, text, used, line=(0, 0), guards=(), outer=0, via=None):
        # Control dependencies: the headers of enclosing if/for/while/with/try statements.
        text = "\n".join([*(g[0] for g in guards), text])
        used = set(used).union(*(g[1] for g in guards)) if guards else used
        definitions.setdefault(name, []).append((line, text, used, outer, via))

    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = scope.args
        positional = args.posonlyargs + args.args
        defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
        pairs = list(zip(positional, defaults)) + list(zip(args.kwonlyargs, args.kw_defaults))
        pairs += [(a, None) for a in (args.vararg, args.kwarg) if a]
        for arg, default in pairs:
            parts = [n for n in (arg.annotation, default) if n is not None]
            add(arg.arg, "param " + arg.arg + ":" + ",".join(ast.dump(n) for n in parts), _uses(parts), _pos(scope), outer=1)

    def visit(node):
        for child in ast.iter_child_nodes(node):
            guards = _arm_guards(child, parents) if isinstance(child, ast.stmt) else ()
            if isinstance(child, _SCOPES):
                if isinstance(scope, ast.ClassDef):
                    # Methods of the class assign self.attr; everything else is its own scope.
                    for n in ast.walk(child):
                        if isinstance(n, ast.stmt):
                            for top in _header_nodes(n):
                                for t in ast.walk(top):
                                    if (isinstance(t, ast.Attribute) and isinstance(t.ctx, ast.Store)
                                            and isinstance(t.value, ast.Name) and t.value.id == "self"):
                                        add("self." + t.attr, _header_dump(n), _uses(_header_nodes(n)), _pos(n), outer=1, via=child)
                continue
            if isinstance(child, ast.stmt):
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    for alias in child.names:
                        add(alias.asname or alias.name.split(".")[0],
                            f"import {'.' * getattr(child, 'level', 0)}{getattr(child, 'module', None) or ''}"
                            f":{alias.name} as {alias.asname}", set(), _pos(child), guards)
                else:
                    text, header = _header_dump(child), _header_nodes(child)
                    stored = {name for top in header for name in _stores(top)}
                    for name in stored:
                        add(name, text, _uses(header), _pos(child), guards)
                visit(child)
            else:
                visit(child)

    visit(scope)
    return definitions


def _fingerprinter(tree, parents):
    """fingerprint(node): the statement containing ``node`` plus the definitions of the names it
    uses, closed over the names those definitions use. Names resolve innermost scope first
    (function, enclosing functions/class, module); ``self.attr`` reads resolve to the
    ``self.attr = ...`` stores in the enclosing class. Other statements of the function or
    module, the rest of the file and line numbers are not part of the fingerprint."""
    cache, definitions = {}, {}

    def defs_of(scope):
        if scope not in definitions:
            definitions[scope] = _scope_definitions(scope, parents)
        return definitions[scope]

    def fingerprint(node):
        statement = node
        while statement in parents and not (isinstance(statement, _BLOCK_ITEMS)):
            statement = parents[statement]
        if statement in cache:
            return cache[statement]
        scopes, up = [], statement
        while up in parents:
            up = parents[up]
            if isinstance(up, _SCOPES):
                scopes.append(up)
        scopes.append(tree)
        texts, seen = set(), set()
        queue = [(name, tuple(scopes), 0, _pos(statement)) for name in _uses(_header_nodes(statement))]
        while queue:
            name, chain, start, ref = queue.pop()
            if (name, chain, start, ref) in seen:
                continue
            seen.add((name, chain, start, ref))
            for index in range(start, len(chain)):
                if index > start and isinstance(chain[index], ast.ClassDef) and not name.startswith("self."):
                    continue  # class locals are not visible to nested function bodies
                found = defs_of(chain[index]).get(name)
                if found:
                    for line, text, used, outer, via in found:
                        # Same-scope definitions are tagged with their position relative to the reader.
                        place = ("before " if line < ref else "after ") if index == 0 and line != (0, 0) else ""
                        texts.add((chain[index].lineno if index < len(chain) - 1 else 0, line, place + text))
                        if via is not None:
                            # self.attr store: its right-hand names resolve in the defining method.
                            sub = (via,) + chain[index:]
                            queue.extend((n, sub, 0, line) for n in used)
                        else:
                            queue.extend((n, chain, min(index + outer, len(chain) - 1), ref) for n in used)
                    break
        own = "\n".join(g[0] for g in _arm_guards(statement, parents))
        payload = own + "\n" + _header_dump(statement) + "\n--\n" + "\n".join(t[2] for t in sorted(texts, key=lambda t: (t[0], t[1], t[2])))
        cache[statement] = sha256(payload.encode()).hexdigest()
        return cache[statement]

    return fingerprint


def _line_fingerprint(text, lines, at):
    """Configuration/shell site: the line plus the assignments of the variables it expands."""
    pending, seen, picked = set(re.findall(r"\$\{?(\w+)", text)), set(), {}
    while pending:
        v = pending.pop()
        seen.add(v)
        for number, l in enumerate(lines):
            if not l.lstrip().startswith("#") and re.match(rf"\s*(?:export\s+)?{re.escape(v)}\s*[=:]", l):
                picked[number] = ("before " if number < at else "after ") + l.strip()
                pending |= set(re.findall(r"\$\{?(\w+)", l)) - seen
    definitions = [picked[n] for n in sorted(picked)]  # source order is part of the fingerprint
    return sha256("\n".join([text.strip(), "--", *definitions]).encode()).hexdigest()


def _reader_sites(path, source):
    """Find imports, candidate path expressions and *all* directory enumeration sites.

    Unknown sites fail the guard. Every site carries a fingerprint of the statement that
    contains it plus the definitions of the names that statement uses (assignments,
    parameters and imports in the same function or module): retargeting the site, including
    when an unchanged glob now points at a different root, requires re-auditing it, while an
    unrelated edit in the same function or module does not.
    """
    if not path.endswith(".py"):
        lines = source.splitlines()
        for line, text in enumerate(lines, 1):
            if text.lstrip().startswith("#"):
                continue
            if _CANDIDATE_REF.search(text) or re.search(r"\bfind\s+[^\n]*-(?:name|type)|\b(?:rglob|glob|walk|iterdir|listdir|scandir)\(", text):
                yield {"file": path, "line": line, "kind": "configuration_or_shell",
                       "expression": text.strip(),
                       "fingerprint": _line_fingerprint(text, lines, line - 1)}
        return
    tree = ast.parse(source, filename=path)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    walk_names = _WALK_METHODS | {
        alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for alias in node.names if alias.name in _WALK_METHODS and alias.asname
    }
    path_names = {"Path", "PurePath", "PosixPath", "PurePosixPath"} | {
        alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "pathlib"
        for alias in node.names if alias.asname
    }
    fingerprint = _fingerprinter(tree, parents)

    def site(node, kind, expression):
        return {"file": path, "line": node.lineno, "kind": kind,
                "expression": expression, "fingerprint": fingerprint(node)}

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                modules = [n.name for n in node.names]
            else:
                package = Path(path).with_suffix("").parts[:-1]
                prefix = ".".join(package[:len(package) - node.level + 1]) if node.level else ""
                module = ".".join(filter(None, (prefix, node.module)))
                modules = [module] + [module + "." + n.name for n in node.names]
            for module in modules:
                base = module.replace(".", "/")
                if module.split(".")[0].startswith("test_") or module == "conftest":
                    base = (Path(path).parent / base).as_posix()
                for target in (base + ".py", base + "/__init__.py"):
                    if _candidate_class(target):
                        yield site(node, "import", target)
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else (
                node.func.id if isinstance(node.func, ast.Name) else "")
            if name in walk_names:
                yield site(node, "walk", ast.unparse(node))
            if name in path_names | {"join", "joinpath"}:
                joined = "/".join(n.value.strip("/") for n in _flatten_path(node)
                                  if isinstance(n, ast.Constant) and isinstance(n.value, str))
                for match in _CANDIDATE_REF.finditer(joined):
                    yield site(node, "path_reference", match.group(0).rstrip("/"))
        # Include joined paths (ROOT / 'docs' / 'deployment' / 'evidence'),
        # adjacent literals and f-strings, as well as dynamic-import module strings.
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            if isinstance(parents.get(node), (ast.JoinedStr, ast.BinOp)):
                continue
            if isinstance(node, ast.Constant) and not isinstance(node.value, str):
                continue
            if isinstance(node, ast.Constant) and isinstance(parents.get(node), ast.Expr):
                continue  # docstrings/comments do not read paths
            expression = node.value if isinstance(node, ast.Constant) else ast.unparse(node)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                expression = "/".join(n.value for n in _flatten_path(node)
                                      if isinstance(n, ast.Constant) and isinstance(n.value, str))
            for match in _CANDIDATE_REF.finditer(expression):
                yield site(node, "path_reference", match.group(0).rstrip("/"))


def _flatten_path(node):
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _flatten_path(node.left) + _flatten_path(node.right)
    if isinstance(node, ast.Call):
        base = _flatten_path(node.func.value) if isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath" else []
        return base + [part for arg in node.args for part in _flatten_path(arg)]
    return [node]


def _repository_reader_sites(root):
    return [site for path in _guard_source_paths(root)
            for site in _reader_sites(path, (root / path).read_text())]


@lru_cache(maxsize=1)
def _live_repository_reader_sites():
    # One scan (~40 s) per pytest process, shared by the guard and its replay.
    return tuple(_repository_reader_sites(Path(__file__).resolve().parents[1]))


def _inventory_candidates(root):
    return [p for p in subprocess.run(["git", "ls-files"], cwd=root, check=True,
            capture_output=True, text=True).stdout.splitlines() if _candidate_class(p)]


def _reader_site_key(site):
    return tuple(site[k] for k in ("file", "kind", "expression", "fingerprint"))


def _reader_audit_digest(sites):
    # Legacy compact format (one count and one digest over every non-reader), still accepted by
    # _reader_guard_errors when an inventory carries "non_reader_audit". The committed inventory
    # stores one "non_reader_sites" row per site instead, so concurrent edits do not collide.
    keys = sorted(_reader_site_key(site) for site in sites)
    payload = json.dumps(keys, separators=(",", ":"), ensure_ascii=True).encode()
    return {"count": len(keys), "sha256": sha256(payload).hexdigest()}


def _reader_guard_errors(sites, inventory, candidates):
    audited = {_reader_site_key(r): r
               for r in inventory["directory_walks_and_references"]}
    # One reviewed non-reader row per site: a new or retargeted site has no row and is reported
    # below as unaudited. A row whose site no longer exists is inert and never an error, so
    # removing or moving code needs no inventory edit.
    audited.update((_reader_site_key(r), r) for r in inventory.get("non_reader_sites", []))
    remaining = [s for s in sites if _reader_site_key(s) not in audited and not (
        s["file"] == "scripts/auto_deploy_dev_pair.py" and s["kind"] == "path_reference")]
    errors = []
    # Only the exact previously reviewed set may bypass candidate coverage.
    # Never accept a changed set or treat its new members as reviewed non-readers.
    if "non_reader_audit" in inventory and _reader_audit_digest(remaining) == inventory["non_reader_audit"]:
        audited.update((_reader_site_key(s), {"disposition": "audited_non_reader"}) for s in remaining)
    elif "non_reader_audit" in inventory:
        errors.append("reviewed non-reader set changed; rerun and review the inventory audit")
    for site in sites:
        # The selector's path constants declare policy; they do not load evidence.
        # List/inventory equality is enforced separately, never exempt imports/walks.
        if site["file"] == "scripts/auto_deploy_dev_pair.py" and site["kind"] == "path_reference":
            continue
        key = _reader_site_key(site)
        row = audited.get(key)
        label = f"{site['file']}:{site['line']}: {site['expression']}"
        if site["kind"] == "import":
            if is_non_build_input(site["expression"]):
                errors.append("import of excluded build input: " + label)
            continue
        if row is None:
            if site["kind"] == "path_reference" and any(
                site["expression"].startswith(p) if p.endswith("/") else site["expression"] == p
                for p in RETAINED_BUILD_INPUTS
            ):
                continue
            errors.append("unaudited reader or changed reader scope: " + label)
            continue
        if row["disposition"] != "retained_reader":
            continue  # reviewed text-only/unused config/external data/offline tooling
        for path in candidates:
            if not any(path.startswith(p) if p.endswith("/") else path == p
                       for p in row["candidate_roots"]):
                continue
            selection = row.get("candidate_filter")
            if selection in {"python", "scanner_python"} and not path.endswith(".py"):
                continue
            if selection == "scanner_python" and (
                Path(path).name.startswith("test_") or path.endswith("_test.py")
                or any(p in {"examples", "node_modules", "__pycache__", ".git", ".mypy_cache", ".pytest_cache"}
                       for p in Path(path).parts)
            ):
                continue
            if is_non_build_input(path):
                errors.append(f"reader covers excluded build input {path}: {label}")
    return errors


def test_repository_readers_are_covered_by_build_input_inventory():
    root = Path(__file__).resolve().parents[1]
    inventory = json.loads((root / BUILD_INPUT_INVENTORY).read_text())
    assert list(RETAINED_BUILD_INPUTS) == inventory["retained_build_inputs"]
    candidates = _inventory_candidates(root)
    errors = _reader_guard_errors(list(_live_repository_reader_sites()), inventory, candidates)
    assert not errors, "Update reader inventory and explicit retained inputs:\n" + "\n".join(errors)


# CI-READER-GUARD-ADVISORY-FAIL-OPEN-20261202: the guard scans every non-test source
# file and runs unconditionally on every pull request to dev and every dev push,
# advisory (continue-on-error: true) on every event while still writing its error
# annotation and step summary when the audit does not match.
BRANCH_CI = ".github/workflows/branch-ci.yml"
READER_GUARD_NODE = (
    "scripts/test_auto_deploy_dev_pair.py::test_repository_readers_are_covered_by_build_input_inventory"
)
READER_GUARD_CONTINUE_ON_ERROR = True
_SKIP_SIGNALS = ("steps.boundary", "delivery_touched", "product_touched", "tooling_only",
                 "development_tooling_touched", "component_boundary", "git diff", "exit 0",
                 "docs_only", "--name-only")


def _load_branch_ci():
    return yaml.safe_load((Path(__file__).resolve().parents[1] / BRANCH_CI).read_text())


def _runs_reader_guard(step):
    run = step.get("run") or ""
    return run.count(READER_GUARD_NODE) > run.count("--deselect " + READER_GUARD_NODE)


def _reader_guard_placement_errors(workflow):
    """Errors unless the guard runs, advisory, in Smoke acceptance on every PR to dev and every dev push."""
    errors = []
    triggers = workflow.get("on", workflow.get(True)) or {}
    pull_request = triggers.get("pull_request") if isinstance(triggers, dict) else None
    if not isinstance(pull_request, dict) or "dev" not in (pull_request.get("branches") or []):
        errors.append("workflow does not run on pull requests to dev")
    elif set(pull_request) - {"branches"}:
        errors.append(f"pull_request trigger is narrowed by {sorted(set(pull_request) - {'branches'})}")
    push = triggers.get("push") if isinstance(triggers, dict) else None
    if not isinstance(push, dict) or "dev" not in (push.get("branches") or []):
        errors.append("workflow does not run on push to dev")
    elif set(push) - {"branches"}:
        errors.append(f"push trigger is narrowed by {sorted(set(push) - {'branches'})}")
    jobs = workflow.get("jobs") or {}
    placed = [(job_id, step) for job_id, job in jobs.items()
              for step in job.get("steps") or [] if _runs_reader_guard(step)]
    if len(placed) != 1:
        return errors + [f"reader guard must run in exactly one step, found {len(placed)}"]
    job_id, step = placed[0]
    job = jobs[job_id]
    if job.get("name") != "Smoke acceptance":
        errors.append(f"reader guard moved to job {job_id!r}, not the required Smoke acceptance job")
    if "if" in step:
        errors.append(f"reader guard step has a condition: {step['if']}")
    # Advisory on every event (pull_request and push): never changes the job or run
    # conclusion; writes ::error annotation and step summary, and the dev pair selector
    # reads the Smoke acceptance check-run annotations to fail open when the audit fails.
    if step.get("continue-on-error") is not READER_GUARD_CONTINUE_ON_ERROR:
        errors.append(f"reader guard must be advisory on every event (pull_request and push): "
                      f"continue-on-error={step.get('continue-on-error')!r}")
    text = json.dumps({"run": step.get("run"), "env": step.get("env"), "with": step.get("with")})
    errors += [f"reader guard step reads {signal!r}" for signal in _SKIP_SIGNALS if signal in text]
    pending, seen = [job_id], set()
    while pending:  # the job and every job it needs must start on every pull request and dev push
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        needed = jobs.get(current) or {}
        if "if" in needed:
            errors.append(f"job {current!r} running the reader guard has a condition: {needed['if']}")
        if "strategy" in needed and current == job_id:
            errors.append(f"job {current!r} running the reader guard is a matrix")
        requires = needed.get("needs") or []
        pending += [requires] if isinstance(requires, str) else list(requires)
    return errors


def test_reader_guard_runs_unconditionally_on_every_pull_request():
    workflow = _load_branch_ci()
    assert _reader_guard_placement_errors(workflow) == []
    step = next(s for s in workflow["jobs"]["smoke"]["steps"] if _runs_reader_guard(s))
    assert step.get("continue-on-error") is True
    assert "::error title=Build-input reader inventory guard::" in step["run"]
    assert "$GITHUB_STEP_SUMMARY" in step["run"]
    assert 'exit "$status"' in step["run"]
    for node in ("test_scope_edit_outside_delivery_paths_is_guarded_replay_20261201",
                 "test_reader_guard_runs_unconditionally_on_every_pull_request"):
        assert f"scripts/test_auto_deploy_dev_pair.py::{node}" in step["run"]
    # The rest of the delivery diagnostics step keeps its condition and file list.
    delivery = next(s for s in workflow["jobs"]["smoke"]["steps"]
                    if s.get("name") == "Run delivery diagnostics and exit-status regressions")
    assert delivery["if"] == "steps.boundary.outputs.delivery_touched == 'true'"
    assert "scripts/test_auto_deploy_dev_pair.py \\" in delivery["run"]


def _move_guard_to_misc(w):
    smoke = w["jobs"]["smoke"]["steps"]
    step = next(s for s in smoke if _runs_reader_guard(s))
    smoke.remove(step)
    w["jobs"]["service-suites-misc"]["steps"].append(step)


def _guard(w):
    return next(s for s in w["jobs"]["smoke"]["steps"] if _runs_reader_guard(s))


@pytest.mark.parametrize("mutate", [
    lambda w: _guard(w).update({"if": "steps.boundary.outputs.delivery_touched == 'true'"}),
    lambda w: _guard(w).update({"if": "steps.boundary.outputs.product_touched == 'true'"}),
    lambda w: _guard(w).update({"if": "github.event_name == 'push'"}),
    lambda w: _guard(w).update({"if": "${{ !cancelled() && needs.docs-only.outputs.docs_only != 'true' }}"}),
    lambda w: _guard(w).update({"continue-on-error": "${{ github.event_name == 'push' }}"}),
    lambda w: _guard(w).update({"continue-on-error": False}),
    lambda w: _guard(w).pop("continue-on-error"),
    lambda w: _guard(w).update({"continue-on-error": "${{ github.event_name == 'pull_request' }}"}),
    lambda w: _guard(w).update({"run": "if [[ \"${{ steps.boundary.outputs.delivery_touched }}\" != true ]]; then exit 0; fi\n"
                                       + _guard(w)["run"]}),
    lambda w: _guard(w).update({"run": "git diff --name-only origin/dev | grep -q '^services/' || exit 0\n"
                                       + _guard(w)["run"]}),
    lambda w: w["jobs"]["smoke"].update({"if": "needs.docs-only.outputs.docs_only != 'true'"}),
    lambda w: w["jobs"]["trailers"].update({"if": "github.event_name == 'push'"}),
    lambda w: w.get("on", w.get(True))["pull_request"].update({"paths": ["services/**"]}),
    lambda w: w.get("on", w.get(True))["pull_request"].update({"paths-ignore": ["docs/**"]}),
    lambda w: w.get("on", w.get(True))["pull_request"].update({"branches": ["master"]}),
    lambda w: w.get("on", w.get(True))["push"].update({"paths": ["services/**"]}),
    lambda w: w.get("on", w.get(True))["push"].update({"paths-ignore": ["docs/**"]}),
    lambda w: w.get("on", w.get(True))["push"].update({"branches": ["master"]}),
    _move_guard_to_misc,
    lambda w: w["jobs"]["smoke"]["steps"].remove(_guard(w)),
], ids=["delivery_touched", "product_touched", "event_condition", "docs_only_step",
        "blocks_pull_requests", "explicit_false", "blocks_all_events", "blocks_only_on_push",
        "shell_boundary_skip", "shell_path_skip", "docs_only_job", "needed_job_condition",
        "pr_paths", "pr_paths_ignore", "pr_not_dev",
        "push_paths", "push_paths_ignore", "push_not_dev",
        "moved_to_other_job", "removed"])
def test_reader_guard_placement_check_rejects_narrowed_trigger(mutate):
    workflow = _load_branch_ci()
    mutate(workflow)
    assert _reader_guard_placement_errors(workflow)


def _scope_edit(source, line):
    """Insert a no-op assignment into the innermost function enclosing line, or the module."""
    tree = ast.parse(source)
    scopes = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.lineno <= line <= node.end_lineno]
    lines = source.splitlines(keepends=True)
    if not scopes:
        return source + "\n_CI_READER_GUARD_REPLAY = None\n"
    first = max(scopes, key=lambda node: node.lineno).body[0]
    lines.insert(first.lineno - 1, " " * first.col_offset + "_ci_reader_guard_replay = None\n")
    return "".join(lines)


def test_scope_edit_outside_delivery_paths_is_guarded_replay_20261201():
    """Replay of 2026-12-01 (#8157/#8158/#8161): enclosing-scope edits outside every delivery
    path used to change the audited whole-function/module hash. Now such an edit leaves every
    site fingerprint alone, while retargeting the site's own names still changes it.
    (CI-READER-AUDIT-SITE-FINGERPRINT-20261202: the two ``replay(...)`` assertions that used to
    expect an error for an unrelated scope edit now expect none; the retarget cases are added.)"""
    from scripts.component_boundary import classify_paths, load_manifest

    root = Path(__file__).resolve().parents[1]
    inventory = json.loads((root / BUILD_INPUT_INVENTORY).read_text())
    candidates = _inventory_candidates(root)
    live = list(_live_repository_reader_sites())
    capacity = "services/trade_journey/lifecycle_projector_capacity.py"
    managed_runs = "docs/deployment/evidence/lifecycle-projector/LIFECYCLE-PROJ-CAPACITY-001/managed-runs"
    status = "scripts/ai_status.py"
    # The real audited rows: a retained_reader row and an ai_status.py non-reader site row.
    retained = [r for r in inventory["directory_walks_and_references"]
                if r["file"] == capacity and r["expression"] == managed_runs]
    assert [(r["kind"], r["disposition"]) for r in retained] == [("path_reference", "retained_reader")]
    assert all("line" not in r for r in inventory["directory_walks_and_references"] + inventory["non_reader_sites"])
    reader = next(s for s in live if _reader_site_key(s) == _reader_site_key(retained[0]))
    walk = next(s for s in live if s["file"] == status and s["kind"] == "walk"
                and s["expression"] == "os.walk(directory)")
    assert _reader_site_key(walk) in {_reader_site_key(r) for r in inventory["non_reader_sites"]}
    assert "non_reader_audit" not in inventory

    # Selection: the diff touches no delivery path, and the guard step has no condition.
    classification = classify_paths(load_manifest(), [capacity, status])
    assert classification["delivery_touched"] is False
    assert _reader_guard_placement_errors(_load_branch_ci()) == []

    def replay(*edits):
        sites = list(live)
        for site, edit in edits:
            edited = edit((root / site["file"]).read_text(), site["line"])
            sites = [s for s in sites if s["file"] != site["file"]] + list(_reader_sites(site["file"], edited))
        return _reader_guard_errors(sites, inventory, candidates)

    def retarget_walk(source, line):  # the walked directory is now a repository tree
        lines = source.splitlines(keepends=True)
        lines.insert(line - 1, " " * (len(lines[line - 1]) - len(lines[line - 1].lstrip())) + "directory = Path('services')\n")
        return "".join(lines)

    def retarget_root(source, line):  # Path now resolves to another class
        assert source.count("from pathlib import Path\n") == 1
        return source.replace("from pathlib import Path\n", "from pathlib import PurePosixPath as Path\n")

    assert replay() == []
    assert replay((reader, _scope_edit), (walk, _scope_edit)) == []
    assert any(e.startswith(f"unaudited reader or changed reader scope: {status}:")
               for e in replay((walk, retarget_walk)))
    assert any(e.startswith(f"unaudited reader or changed reader scope: {capacity}:")
               for e in replay((reader, retarget_root)))
    both = replay((reader, retarget_root), (walk, retarget_walk))
    assert any(e.startswith(f"unaudited reader or changed reader scope: {capacity}:") for e in both)
    assert any(e.startswith(f"unaudited reader or changed reader scope: {status}:") for e in both)


def _git_source(rev, path):
    shown = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=Path(__file__).resolve().parents[1],
                           capture_output=True, text=True)
    return shown.stdout if shown.returncode == 0 else None


# Real 2026-12-01 merges that changed the audit under whole-scope hashing. Each edit left every
# audited site's own statement and the definitions it uses alone, so no fingerprint changes.
REPLAYED_MERGES = [
    ("#8158", "8d01aaeb3", ["services/trade_journey/lifecycle_projector_capacity.py"]),
    ("#8161", "2de60b769", ["services/control-plane/bff/personas/service.py"]),
    ("#8157", "e2ea916a1", [".orchestrator/supervisor.py", "scripts/ai_status.py"]),
    ("#8184", "6a7c1b22b", ["deploy/collector/collector_stack/bundle.py", "deploy/collector/collector_stack/pollers.py"]),
    ("#8169 BFF-RISK-RUNTIME-CAPABILITY", "efd3bd5ee", ["services/control-plane/bff/personas/service.py"]),
]


@pytest.mark.parametrize("name,merge,files", REPLAYED_MERGES, ids=[m[0] for m in REPLAYED_MERGES])
def test_real_20261201_merges_no_longer_change_site_fingerprints(name, merge, files):
    before = [_git_source(merge + "^1", f) for f in files]
    after = [_git_source(merge, f) for f in files]
    if None in before + after:
        pytest.skip(f"{merge} is not in this checkout's history")
    assert before != after
    for path, old, new in zip(files, before, after):
        old_keys, new_keys = _site_keys_in_fresh_process(path, old), _site_keys_in_fresh_process(path, new)
        assert old_keys, "the file carries audited sites"
        assert new_keys - old_keys == set(), f"{name} added or retargeted a site in {path}"


# Parsing an 800 KB module peaks at tens of MiB. Done in this pytest process the high-water
# mark is inherited by every later forked child and breaks the memory bound that
# test_dev_release_artifacts measures through resource.RUSAGE_CHILDREN, so each parse runs in
# its own short-lived interpreter.
_SITE_KEYS_CHILD = (
    "import importlib.util, json, sys\n"
    "spec = importlib.util.spec_from_file_location('_site_keys_child', sys.argv[1])\n"
    "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
    "src = sys.stdin.read()\n"
    "print(json.dumps(sorted(m._reader_site_key(x) for x in m._reader_sites(sys.argv[2], src))))\n"
)


def _site_keys_in_fresh_process(path, source):
    done = subprocess.run([sys.executable, "-c", _SITE_KEYS_CHILD, str(Path(__file__).resolve()), path],
                          input=source, capture_output=True, text=True, check=True)
    return {tuple(k) for k in json.loads(done.stdout.strip().splitlines()[-1])}


def test_site_fingerprint_binds_statement_and_names_it_uses_only():
    base = (
        "from pathlib import Path\nimport os\nOTHER = Path('/srv')\n\n"
        "def read(label, root: Path):\n    unrelated = 1\n    base = root / 'data'\n"
        "    return [p for p in base.rglob('*.py')]\n\n"
        "def elsewhere():\n    return 1\n"
    )
    def prints(source):
        return {(s["expression"], s["fingerprint"]) for s in _reader_sites("services/example/runtime.py", source)}
    reference = prints(base)
    assert len(reference) == 1
    # Unrelated edits: another statement in the function, another function, another module binding,
    # line shifts and an unused import.
    for unrelated in (
        base.replace("unrelated = 1", "unrelated = 2\n    extra = []"),
        base.replace("return 1", "return 2"),
        base.replace("OTHER = Path('/srv')", "OTHER = Path('/opt')"),
        "# header\n\n" + base,
        base.replace("import os\n", "import os\nimport sys\n"),
    ):
        assert prints(unrelated) == reference
    # Retargets: the root, the parameter's meaning, the import the walk's names come from.
    for retargeted in (
        base.replace("root / 'data'", "root / 'services'"),
        base.replace("root: Path", "root: Path = Path('services')"),
        base.replace("from pathlib import Path", "from pathlib import PurePath as Path"),
        base.replace("rglob('*.py')", "rglob('*')"),
    ):
        assert prints(retargeted) != reference
    # Module-level site: bound to its own names, not the whole module.
    module = "from pathlib import Path\nROOT = Path('/data')\nUNRELATED = 1\nFILES = list(ROOT.glob('*.json'))\n"
    original = {(s["expression"], s["fingerprint"]) for s in _reader_sites("services/example/m.py", module)}
    edited = {(s["expression"], s["fingerprint"]) for s in _reader_sites("services/example/m.py", module.replace("UNRELATED = 1", "UNRELATED = 2\nMORE = 3"))}
    moved = {(s["expression"], s["fingerprint"]) for s in _reader_sites("services/example/m.py", module.replace("/data", "services"))}
    assert original == edited and original != moved
    # self.attr reads are bound to the class's stores.
    klass = "from pathlib import Path\nclass C:\n    def __init__(self):\n        self.root = Path('/data')\n    def run(self):\n        return self.root.glob('*.json')\n"
    assert prints(klass) != prints(klass.replace("/data", "services"))
    # Configuration/shell site: the line and the variables it expands.
    shell = "DIR=/data\nfind $DIR -name '*.py'\n"
    shell_prints = lambda src: {s["fingerprint"] for s in _reader_sites("deploy/x.sh", src)}
    assert shell_prints(shell) == shell_prints(shell + "echo unrelated\n")
    assert shell_prints(shell) != shell_prints(shell.replace("/data", "services"))


def test_non_reader_rows_are_per_site_and_unrelated_rows_are_independent():
    root = Path(__file__).resolve().parents[1]
    inventory = json.loads((root / BUILD_INPUT_INVENTORY).read_text())
    rows = inventory["non_reader_sites"]
    keys = [_reader_site_key(r) for r in rows]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    assert all(set(r) == {"file", "kind", "expression", "fingerprint", "disposition"} for r in rows)
    retained_keys = [_reader_site_key(r) for r in inventory["directory_walks_and_references"]]
    assert retained_keys == sorted(retained_keys) and len(set(retained_keys)) == len(retained_keys)
    # Apply removal, retention, and addition assertions to fixed independent fixture
    # sites and rows (never _live_repository_reader_sites() or real catalog ordering)
    # so unrelated advisory drift or catalog rows (including RETAINED_BUILD_INPUTS
    # path references sorted last) cannot fail this required regression.
    alpha_sites = list(_reader_sites(
        "services/alpha/runtime.py",
        "from pathlib import Path\ndef load():\n    return list(Path('/data/alpha').glob('*.json'))\n",
    ))
    beta_sites = list(_reader_sites(
        "tools/beta_collector.py",
        "from pathlib import Path\ndef collect():\n    return list(Path('/data/beta').rglob('*.json'))\n",
    ))
    assert len(alpha_sites) == 1 and len(beta_sites) == 1
    fixture_sites = alpha_sites + beta_sites
    row_a = {
        "file": alpha_sites[0]["file"],
        "kind": alpha_sites[0]["kind"],
        "expression": alpha_sites[0]["expression"],
        "fingerprint": alpha_sites[0]["fingerprint"],
        "disposition": "audited_non_reader",
    }
    row_b = {
        "file": beta_sites[0]["file"],
        "kind": beta_sites[0]["kind"],
        "expression": beta_sites[0]["expression"],
        "fingerprint": beta_sites[0]["fingerprint"],
        "disposition": "audited_non_reader",
    }
    fixture_rows = sorted([row_a, row_b], key=_reader_site_key)
    fixture_inventory = {"directory_walks_and_references": [], "non_reader_sites": fixture_rows}
    assert _reader_guard_errors(fixture_sites, fixture_inventory, []) == []
    # Two pull requests changing different sites add rows in different files, each independently
    # accepted; dropping one exact reviewed row reports only that site's violation.
    expected_a = (
        f"unaudited reader or changed reader scope: "
        f"{alpha_sites[0]['file']}:{alpha_sites[0]['line']}: {alpha_sites[0]['expression']}"
    )
    expected_b = (
        f"unaudited reader or changed reader scope: "
        f"{beta_sites[0]['file']}:{beta_sites[0]['line']}: {beta_sites[0]['expression']}"
    )
    assert _reader_guard_errors(fixture_sites, dict(fixture_inventory, non_reader_sites=[row_a]), []) == [expected_b]
    assert _reader_guard_errors(fixture_sites, dict(fixture_inventory, non_reader_sites=[row_b]), []) == [expected_a]
    # Retaining or adding an unrelated/inert row is accepted when all sites are covered,
    # and never hides a removed reviewed row's violation (even if sorted last or covered
    # by RETAINED_BUILD_INPUTS).
    unrelated_row = dict(row_a, file="services/gone/runtime.py", expression="gone.glob('*.json')")
    retained_ref_sites = list(_reader_sites(
        "tools/zz_readiness_example.py",
        "p = 'services/source_ingestion/test_example.py'\n",
    ))
    assert len(retained_ref_sites) == 1
    retained_ref_row = {
        "file": retained_ref_sites[0]["file"],
        "kind": retained_ref_sites[0]["kind"],
        "expression": retained_ref_sites[0]["expression"],
        "fingerprint": retained_ref_sites[0]["fingerprint"],
        "disposition": "audited_non_reader",
    }
    with_unrelated = dict(
        fixture_inventory,
        non_reader_sites=sorted([row_a, row_b, unrelated_row, retained_ref_row], key=_reader_site_key),
    )
    assert _reader_guard_errors(fixture_sites, with_unrelated, []) == []
    without_b_with_unrelated = dict(
        fixture_inventory,
        non_reader_sites=sorted([row_a, unrelated_row, retained_ref_row], key=_reader_site_key),
    )
    assert _reader_guard_errors(fixture_sites, without_b_with_unrelated, []) == [expected_b]


def test_per_site_isolation_with_unrelated_advisory_drift_replay_8274():
    """Replay of PR #8274 (11f585899a45ec38dfecac840353451afe1bc627, CI 46957742506 /
    job 143737428870): changing one audited site's scope produces its own real audit error
    (1 as-is candidate, 2 with an unrelated row removed, vs 0 as-is base and 1 removed base),
    while the incremental effect of removing one reviewed row stays isolated and retaining or
    adding unrelated rows cannot hide either violation."""
    paper_path = "services/execution/lean_runtime/paper_runtime.py"
    tool_path = "tools/final_go_no_go_assembler.py"
    paper_base_src = (
        "from pathlib import Path\n"
        "def load_books():\n"
        "    books_dir = Path('/data/paper-books')\n"
        "    return list(books_dir.glob('*.member-books.json'))\n"
    )
    paper_cand_src = paper_base_src.replace("/data/paper-books", "/data/paper-accounts")
    tool_src = (
        "from pathlib import Path\n"
        "def assemble():\n"
        "    evidence_root = Path('/data/evidence')\n"
        "    return list(evidence_root.rglob('*.json'))\n"
    )
    paper_base_sites = list(_reader_sites(paper_path, paper_base_src))
    paper_cand_sites = list(_reader_sites(paper_path, paper_cand_src))
    tool_sites = list(_reader_sites(tool_path, tool_src))
    assert len(paper_base_sites) == 1 and len(paper_cand_sites) == 1 and len(tool_sites) == 1
    assert _reader_site_key(paper_cand_sites[0]) != _reader_site_key(paper_base_sites[0])

    def _row(site):
        return {
            "file": site["file"],
            "kind": site["kind"],
            "expression": site["expression"],
            "fingerprint": site["fingerprint"],
            "disposition": "audited_non_reader",
        }

    paper_base_row, tool_row = _row(paper_base_sites[0]), _row(tool_sites[0])
    extra_row = dict(paper_base_row, file="services/gone/runtime.py", expression="gone.glob('*.json')")
    base_inventory = {
        "directory_walks_and_references": [],
        "non_reader_sites": sorted([paper_base_row, tool_row], key=_reader_site_key),
    }
    without_tool = dict(base_inventory, non_reader_sites=[paper_base_row])
    without_tool_plus_extra = dict(
        base_inventory,
        non_reader_sites=sorted([paper_base_row, extra_row], key=_reader_site_key),
    )
    with_extra = dict(
        base_inventory,
        non_reader_sites=sorted([paper_base_row, tool_row, extra_row], key=_reader_site_key),
    )

    base_sites = paper_base_sites + tool_sites
    cand_sites = paper_cand_sites + tool_sites

    as_is_base = _reader_guard_errors(base_sites, base_inventory, [])
    removed_base = _reader_guard_errors(base_sites, without_tool, [])
    as_is_cand = _reader_guard_errors(cand_sites, base_inventory, [])
    removed_cand = _reader_guard_errors(cand_sites, without_tool, [])

    expected_tool = (
        f"unaudited reader or changed reader scope: "
        f"{tool_path}:{tool_sites[0]['line']}: {tool_sites[0]['expression']}"
    )
    expected_paper = (
        f"unaudited reader or changed reader scope: "
        f"{paper_path}:{paper_cand_sites[0]['line']}: {paper_cand_sites[0]['expression']}"
    )
    # Exact 0 / 1 / 1 / 2 split reproducing PR #8274 on job 143737428870.
    assert as_is_base == []
    assert removed_base == [expected_tool]
    assert as_is_cand == [expected_paper]
    assert removed_cand == [expected_paper, expected_tool]
    # Incremental effect of removing the exact reviewed tool row is identical with or without drift.
    assert [e for e in removed_cand if e not in as_is_cand] == removed_base
    # Retaining or adding an unrelated row cannot hide either the removed row or the unaudited candidate.
    assert _reader_guard_errors(base_sites, without_tool_plus_extra, []) == [expected_tool]
    assert _reader_guard_errors(cand_sites, without_tool_plus_extra, []) == [expected_paper, expected_tool]
    assert _reader_guard_errors(cand_sites, with_extra, []) == [expected_paper]


@pytest.mark.parametrize("source", [
    "import services.consultation.tests.test_meeting_outputs",
    "import services.consultation.tests",
    "from services.execution.lean_runtime import test_paper_runtime",
    "from .tests.test_meeting_outputs import helper",
    "from acceptance.test_paper_risk_journey_day import helper",
    "import importlib\nimportlib.import_module('services.consultation.tests.test_meeting_outputs')",
    "from pathlib import Path\np = Path('docs') / 'deployment' / 'evidence' / 'NEW-READER' / 'evidence.json'\np.read_text()",
    "from pathlib import Path as P\np = P('docs') / 'deployment' / 'evidence' / 'NEW-READER' / 'evidence.json'\np.read_text()",
    "from pathlib import Path\np = Path('docs').joinpath('deployment', 'evidence', 'NEW-READER', 'evidence.json')\np.read_text()",
    "import os\np = os.path.join('docs', 'deployment', 'evidence', 'NEW-READER', 'evidence.json')\nopen(p)",
    "p = 'docs/deployment/evidence/NEW-READER/evidence.json'",
    "from pathlib import Path\nfor p in Path('services/consultation').rglob('*.py'): p.read_bytes()",
    "from pathlib import Path\nfor p in Path(__file__).parent.rglob('*.py'): p.read_bytes()",
    "from os import walk as enumerate_files\nfor d in enumerate_files('services'): pass",
])
def test_guard_rejects_new_import_path_or_walk_reader(source):
    rows = list(_reader_sites("services/consultation/runtime.py", source))
    assert rows, "reader discovery must not silently omit this syntax"
    assert _reader_guard_errors(rows, {"directory_walks_and_references": []}, [])


def test_guard_rejects_changed_walk_root_and_future_candidate_in_scanned_subtree():
    source = "from pathlib import Path\ndef read():\n    base = Path('/data')\n    return [p.read_text() for p in base.rglob('*.py')]\n"
    sites = list(_reader_sites("services/example/runtime.py", source))
    audited = dict(sites[0], disposition="outside_candidates", candidate_roots=[])
    inventory = {"directory_walks_and_references": [audited]}
    assert not _reader_guard_errors(sites, inventory, [])
    changed = source.replace("Path('/data')", "Path('services/consultation')")
    assert _reader_guard_errors(list(_reader_sites("services/example/runtime.py", changed)), inventory, [])
    # The existing no-order scanner filters test_*.py but reads new conftest/helpers.
    audited.update(disposition="retained_reader", candidate_roots=["services/research/imitation/"],
                   candidate_filter="scanner_python")
    candidates = ["services/research/imitation/test_bc_trainer.py"]
    assert not _reader_guard_errors(sites, inventory, candidates)
    candidates.append("services/research/imitation/conftest.py")
    assert _reader_guard_errors(sites, inventory, candidates)


def test_compact_non_reader_audit_rejects_new_removed_or_changed_sites():
    source = "from pathlib import Path\ndef read():\n    return list(Path('/data').glob('*.json'))\n"
    sites = list(_reader_sites("services/example/runtime.py", source))
    inventory = {"directory_walks_and_references": [], "non_reader_audit": _reader_audit_digest(sites)}
    assert not _reader_guard_errors(sites, inventory, [])
    assert _reader_guard_errors([], inventory, [])
    assert _reader_audit_digest(sites) == _reader_audit_digest(list(reversed(sites)))
    changed = list(_reader_sites("services/example/runtime.py", source.replace("/data", "services")))
    assert _reader_guard_errors(changed, inventory, [])
    added = list(_reader_sites("services/example/other.py", "p = 'docs/deployment/evidence/NEW/evidence.json'"))
    assert _reader_guard_errors(sites + added, inventory, [])
    # Removing a reviewed site must not silently bless the remaining subset.
    assert _reader_guard_errors(sites + added, {
        "directory_walks_and_references": [], "non_reader_audit": _reader_audit_digest(sites + added + changed)
    }, [])
    imports = list(_reader_sites("services/example/runtime.py", "import acceptance.test_paper_risk_journey_day"))
    assert _reader_guard_errors(imports, {
        "directory_walks_and_references": [], "non_reader_audit": _reader_audit_digest(imports)
    }, [])


@pytest.mark.parametrize("path", [
    "docs/operations/problem-register.md",
    "docs/reviews/2026-05-12-x.md",
    "README.md",
    ".orchestrator/skills/a.md",
    "ai-task-archive/2026/x.json",
    "docs/deployment/latest-dev-six-area-closure.md",
])
def test_non_build_input_paths(path):
    assert is_non_build_input(path)


@pytest.mark.parametrize("path", [
    "docs/contracts/research_demand.v1.schema.json",  # read by services at runtime
    "docs/deployment/loop-catalog.registry.json",
    "docs/deployment/evidence/ep5-broker-tw-002/other/evidence.json",
    "docs/04/x.md",
    "docs/operations/x.json",
    "services/research/README.md",  # services read *.md
    ".orchestrator.py", "ai-task-archive", "scripts/x.py", "", "../README.md", "docs/operations/../../x.py",
])
def test_build_input_or_unproven_paths_are_not_skipped(path):
    assert not is_non_build_input(path)


def test_documentation_and_tooling_commit_is_not_released_and_is_reported():
    backend, _, _, _, run = setup_pair(OLD, F)
    files = [{"filename": "docs/operations/problem-register.md", "status": "modified"},
             {"filename": ".orchestrator/skills/x.md", "status": "added"}]
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=files)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    assert result["changed_file_count"] == 2 and result["served_backend_sha"] == OLD
    assert not backend.dispatches
    text = summary_lines(result)
    assert "skipped" in text and OLD in text and "2 file" in text


def test_later_build_input_candidate_releases_and_carries_skipped_commits():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = report_compare(
        files=[{"filename": "docs/operations/a.md", "status": "modified"}])
    assert run(apply=True)["state"] == "report_only_no_deploy"
    assert not backend.dispatches
    # the next candidate still compares against the served commit (OLD), so it covers the skipped one
    backend.comparisons[f"{OLD}...{B}"] = report_compare(
        ahead_by=2, total_commits=2, commits=[{"sha": "1"}, {"sha": B}],
        files=[{"filename": "docs/operations/a.md", "status": "modified"},
               {"filename": "services/x/main.py", "status": "modified"}])
    assert run(apply=True)["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == B


def test_over_300_files_and_boundary_rename_fail_open():
    backend, _, _, _, run = setup_pair(OLD, F)
    many = [{"filename": f"docs/operations/{i}.md", "status": "modified"} for i in range(300)]
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=many)
    assert run(apply=True)["state"] == "dispatched"
    backend.dispatches.clear()
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=[{
        "filename": "docs/operations/a.md", "status": "renamed", "previous_filename": "docs/contracts/a.md"}])
    assert run(apply=True)["state"] == "dispatched"


@pytest.mark.parametrize("path", [
    "services/consultation/tests/test_meeting_outputs.py",
    "services/execution/lean_runtime/test_paper_runtime.py",
    "services/example/conftest.py",
    "services/conftest.py",
    "services/test_guard_fixture.py",
    "services/example/tests/fixtures/recording.json",
    "acceptance/test_paper_risk_journey_day.py",
    "docs/deployment/evidence/other/evidence.json",
    "docs/deployment/evidence/HOSTED-ALL12-E-BASELINE-20261025/evidence.json",
])
def test_inventoried_unread_candidate_files_skip_the_root(path):
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=[{"filename": path, "status": "added"}])
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy" and result["changed_file_count"] == 1
    assert not backend.dispatches


@pytest.mark.parametrize("path", [
    "acceptance/persona_day.py", "acceptance/probes/new_probe.py",
    "services/runtime-manager/smoke_test.py", "services/example/runtime.py",
    "services/example/tests_support.py", "acceptance/test_support/data.json",
    "docs/deployment/evidence-sibling/evidence.json",
    "services/source_ingestion/tests/test_new_reader.py",
    "services/source_ingestion/conftest.py",
    *[p + "test_guard.py" if p.startswith("services/") and p.endswith("/")
      else p + "evidence.json" if p.endswith("/") else p for p in RETAINED_BUILD_INPUTS],
])
def test_runtime_modules_and_every_retained_reader_dispatch_the_root(path):
    assert not is_non_build_input(path)
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=[{"filename": path, "status": "added"}])
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


def test_exact_december_first_six_file_incident_skips_and_keeps_served_identity():
    evidence = json.loads((Path(__file__).resolve().parents[1] / BUILD_INPUT_INVENTORY)
                          .with_name("evidence.json").read_text())["functional_probe"]
    base, head = evidence["base_sha"], evidence["candidate_sha"]
    assert base == "d1a21275ae3acb8ab38feac63a91d67623f09136"
    assert head == "974ba2921ae1b8c8d31388fd7a7fdd74c26a23d4"
    files = [{k: row[k] for k in ("filename", "status", "previous_filename") if k in row}
             for row in evidence["files"]]
    assert {row["filename"] for row in files} == {
        "acceptance/test_paper_risk_journey_day.py",
        "docs/deployment/evidence/CI-PAPER-RUNTIME-LIFECYCLE-FIXTURE-CLOCK-20261201/evidence.json",
        "docs/deployment/evidence/CI-REQUIRED-WALL-CLOCK-FIXTURES-20261201/evidence.json",
        "docs/operations/problem-register.md",
        "services/consultation/tests/test_meeting_outputs.py",
        "services/execution/lean_runtime/test_paper_runtime.py",
    }
    backend, _, manifest, version, run = setup_pair(base, F)
    backend.sha = head
    backend.comparisons[f"{base}...{head}"] = dict(evidence["compare"], files=files)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy" and result["changed_file_count"] == 6
    assert result["served_backend_sha"] == base
    assert manifest["bffCommit"] == version["source_commit_sha"] == base
    assert not backend.dispatches
    assert "6 file(s)" in summary_lines(result)


@pytest.mark.parametrize("comparison", [
    ControllerError("compare unavailable"),
    report_compare(files=[{"filename": "acceptance/test_day.py", "status": "modified"}], truncated=True),
    report_compare(files=[{"filename": f"acceptance/test_day_{i}.py", "status": "modified"} for i in range(300)]),
    report_compare(files=[{"filename": "acceptance/test_day.py", "status": "modified"},
                          {"filename": "acceptance/persona_day.py", "status": "modified"}]),
    report_compare(files=[{"filename": "acceptance/test_day.py", "previous_filename": "acceptance/persona_day.py", "status": "renamed"}]),
    report_compare(files=[{"filename": "acceptance/persona_day.py", "previous_filename": "acceptance/test_day.py", "status": "renamed"}]),
    report_compare(files=[{"filename": "docs/deployment/evidence/other/evidence.json", "previous_filename": "docs/deployment/evidence/ep5-human-gate-input/evidence.json", "status": "renamed"}]),
    report_compare(files=[{"filename": "docs/deployment/evidence/ep5-human-gate-input/evidence.json", "previous_filename": "docs/deployment/evidence/other/evidence.json", "status": "renamed"}]),
])
def test_candidate_exclusions_preserve_compare_failure_and_boundary_fail_open(comparison):
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.comparisons[f"{OLD}...{B}"] = comparison
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.dispatches) == 1


@pytest.mark.parametrize("path", [
    "services/example/../runtime.py", "services/example//test_day.py",
    "services/example/./test_day.py", "services/example\\test_day.py",
    "docs/deployment/evidence/../runtime.json", "acceptance//test_day.py",
])
def test_noncanonical_candidate_paths_fail_open(path):
    assert not is_non_build_input(path)


# ---- quiet windows (DEV-DEPLOY-QUIET-WINDOWS-20261118) ----
from datetime import datetime, timezone

from scripts.auto_deploy_dev_pair import (
    DEFAULT_QUIET_WINDOWS, load_quiet_windows, parse_quiet_windows, quiet_window_hold)


def utc(day, hh, mm):
    return datetime(2026, 11, day, hh, mm, tzinfo=timezone.utc)  # 11/16 is a Monday, 11/21 Saturday


DEFAULTS = parse_quiet_windows(DEFAULT_QUIET_WINDOWS)


def test_dispatch_inside_window_is_held_and_names_window_and_end():
    backend, _, _, _, run = setup_pair(OLD, F)
    result = run(apply=True, quiet_windows=DEFAULTS, now=utc(18, 3, 0))  # Wednesday
    assert result["state"] == "held_quiet_window" and result["reason"] == "dispatch_inside_window"
    assert result["window_ends_at"] == "2026-11-18T05:30Z" and "00:30-05:30" in result["window"]
    assert not backend.dispatches


def test_outside_windows_and_no_windows_dispatch_as_before():
    for kwargs in ({"quiet_windows": DEFAULTS, "now": utc(18, 6, 0)}, {}):
        backend, _, _, _, run = setup_pair(OLD, F)
        assert run(apply=True, **kwargs)["state"] == "dispatched"
        assert len(backend.dispatches) == 1


def test_dispatch_just_before_window_is_held_by_backend_switch_lead():
    hold = quiet_window_hold(DEFAULTS, utc(18, 0, 13))  # switch at 00:30
    assert hold["reason"] == "backend_switch_inside_window" and hold["backend_switch_lead_minutes"] == 17
    assert quiet_window_hold(DEFAULTS, utc(18, 0, 12)) is None
    # persona window: 08:48 + 17 = 09:05
    assert quiet_window_hold(DEFAULTS, utc(18, 8, 48))["window"].endswith("09:05-10:45")
    assert quiet_window_hold(DEFAULTS, utc(18, 8, 47)) is None
    # leaving a window: switch must also be outside, so allowed from the window end
    assert quiet_window_hold(DEFAULTS, utc(18, 5, 30)) is None


def test_weekend_trading_window_does_not_apply_but_persona_window_is_daily():
    assert quiet_window_hold(DEFAULTS, utc(21, 3, 0)) is None  # Saturday
    assert quiet_window_hold(DEFAULTS, utc(21, 9, 30)) is not None


def test_dispatch_resumes_after_window_with_newest_green_and_no_backlog():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.extra_ci = [(0, A1, "success")]  # greens arrived during the window
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{B}"] = ahead()
    for minute in (0, 1, 2):
        assert run(apply=True, quiet_windows=DEFAULTS, now=utc(18, 3, minute))["state"] == "held_quiet_window"
    assert not backend.dispatches
    assert run(apply=True, quiet_windows=DEFAULTS, now=utc(18, 5, 30))["state"] == "dispatched"
    assert [d[1]["ref"] for d in backend.dispatches] == [B]


def test_running_release_is_not_cancelled_when_window_starts():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.active = True  # release started before the window
    result = run(apply=True, quiet_windows=DEFAULTS, now=utc(18, 3, 0))
    assert result["state"] == "deployment_in_progress"
    assert not backend.dispatches and not hasattr(backend, "cancelled")


def test_malformed_variable_fails_closed_to_defaults_and_says_so():
    for bad in ("garbage", "mon-fri 25:00-26:00", "mon-fri 05:00-04:00", "xyz 01:00-02:00", ";"):
        windows, source = load_quiet_windows(bad)
        assert windows == DEFAULTS and source.startswith("malformed_defaults_used")
    assert load_quiet_windows(None) == (DEFAULTS, "default")
    assert load_quiet_windows("  ") == (DEFAULTS, "default")
    windows, source = load_quiet_windows("sat,sun 01:00-02:00")
    assert source == "variable" and quiet_window_hold(windows, utc(21, 1, 30)) is not None


def test_summary_shows_held_state():
    text = summary_lines(quiet_window_hold(DEFAULTS, utc(18, 3, 0)) | {"state": "held_quiet_window"})
    assert "held: quiet window" in text and "05:30" in text and "not a broken trigger" in text


# ---- Root span (DEV-DEPLOY-QUIET-WINDOW-HOLD-COVERS-ROOT-SPAN-20261127) ----
from scripts.auto_deploy_dev_pair import ROOT_SPAN_FALLBACK_MINUTES, ROOT_SPAN_RECORDS, root_span

SPAN_WINDOWS = parse_quiet_windows("mon-fri 00:30-06:50; daily 09:05-10:45")


def root_record(run_id, minutes, *, title=None, status="completed", attempt=1, created=None):
    start = created or datetime(2026, 11, 27, 1, 0, tzinfo=timezone.utc)
    return {"id": run_id, "head_sha": B, "status": status, "conclusion": "success", "run_attempt": attempt,
            "display_title": title or f"Dev release {B} + {F}", "html_url": f"https://github.test/{run_id}",
            "created_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_at": (start + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")}


from datetime import timedelta


def recorded(minutes):
    return minutes, "recorded: test"


def test_recorded_165_minute_span_holds_until_the_last_window_it_would_reach():
    # 11/16 is a Monday. 07:30 + 165 min = 10:15, inside 09:05-10:45.
    hold = quiet_window_hold(SPAN_WINDOWS, utc(16, 7, 30), 165, "recorded: test")
    assert hold["reason"] == "root_span_inside_window" and hold["window"] == "daily 09:05-10:45"
    assert hold["dispatch_allowed_from"] == "2026-11-16T10:45Z"
    assert hold["root_span_minutes"] == 165 and hold["root_span_source"] == "recorded: test"
    # 06:10 is inside the first window; leaving it at 06:50 still reaches 09:05, so 10:45.
    hold = quiet_window_hold(SPAN_WINDOWS, utc(16, 6, 10), 165, "recorded: test")
    assert hold["reason"] == "dispatch_inside_window" and hold["window"] == "mon-fri 00:30-06:50"
    assert hold["dispatch_allowed_from"] == "2026-11-16T10:45Z"
    assert quiet_window_hold(SPAN_WINDOWS, utc(16, 10, 45), 165, "recorded: test") is None
    # 06:19 + 165 = 09:04 would be fine if 06:19 were not inside the first window.
    assert quiet_window_hold(SPAN_WINDOWS, utc(17, 6, 50), 134, "recorded: test") is None
    assert quiet_window_hold(SPAN_WINDOWS, utc(17, 6, 50), 135, "recorded: test") is not None


def test_span_hold_crosses_day_boundaries_and_adjacent_windows():
    # Sunday 22:00 + 165 = Monday 00:45 (weekday window); leaving it at 06:50 reaches 09:05.
    hold = quiet_window_hold(SPAN_WINDOWS, utc(15, 22, 0), 165, "recorded: test")
    assert hold["window"] == "mon-fri 00:30-06:50" and hold["dispatch_allowed_from"] == "2026-11-16T10:45Z"
    # Friday 22:00 reaches Saturday 00:45, but the trading window is weekdays only.
    assert quiet_window_hold(SPAN_WINDOWS, utc(20, 22, 0), 165, "recorded: test") is None
    # Monday 21:50 + 165 = Tuesday 00:35.
    hold = quiet_window_hold(SPAN_WINDOWS, utc(16, 21, 50), 165, "recorded: test")
    assert hold["window_ends_at"] == "2026-11-17T06:50Z" and hold["dispatch_allowed_from"] == "2026-11-17T10:45Z"
    # A span that can never fit names no allowed minute instead of inventing one.
    assert quiet_window_hold(SPAN_WINDOWS, utc(16, 12, 0), 24 * 60, "recorded: test")["dispatch_allowed_from"] is None


def test_root_span_is_slowest_of_last_n_completed_first_attempt_dev_roots():
    backend = Client(BACKEND, B)
    backend.deploys = [root_record(run_id, 60 + run_id) for run_id in range(1, ROOT_SPAN_RECORDS + 3)]
    backend.deploys += [
        root_record(500, 400, status="in_progress"),
        root_record(501, 400, attempt=2),  # rerun: updated_at no longer measures one Root
        root_record(502, 400, title=drill_title(B, F)),
        root_record(503, 400, title="Dev restore accepted baseline run 1 attempt 1"),
    ]
    minutes, source = root_span(backend)
    assert minutes == 60 + ROOT_SPAN_RECORDS + 2  # newest N are runs 3..N+2
    assert source.startswith(f"recorded: slowest of last {ROOT_SPAN_RECORDS} completed dev Roots (run {ROOT_SPAN_RECORDS + 2})")
    # Queue time counts: the span starts at created_at; partial minutes round up.
    backend.deploys = [dict(root_record(1, 0), updated_at="2026-11-27T03:45:01Z")]
    assert root_span(backend)[0] == 166


def test_root_span_fallback_and_unreadable_records():
    backend = Client(BACKEND, B)
    minutes, source = root_span(backend)
    assert minutes == ROOT_SPAN_FALLBACK_MINUTES and source.startswith("fallback:")
    # A malformed record is skipped; the readable ones still measure the span.
    backend.deploys = [root_record(1, 30), dict(root_record(2, 30), updated_at=None)]
    minutes, source = root_span(backend)
    assert minutes == 30 and "1 record(s) with unreadable timestamps skipped" in source
    # Records exist but none is readable: no measured span, so no fallback either.
    for bad in ({"created_at": None, "updated_at": None},
                {"created_at": "not-a-time", "updated_at": "2026-11-27T03:00:00Z"},
                {"updated_at": "2026-11-27T00:00:00Z", "created_at": "2026-11-27T03:00:00Z"}):
        backend.deploys = [dict(root_record(1, 30), **bad), dict(root_record(2, 30), created_at=None)]
        minutes, source = root_span(backend)
        assert minutes is None and source.startswith("unavailable:")


def test_unreadable_root_timestamps_hold_fail_closed_in_the_deployer():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.deploys = [dict(root_record(7, 30), created_at=None, updated_at=None)]
    result = run(apply=True, quiet_windows=SPAN_WINDOWS, now=utc(16, 12, 0))
    assert result["state"] == "held_quiet_window" and result["reason"] == "root_span_unavailable"
    assert result["root_span_minutes"] is None and result["dispatch_allowed_from"] is None
    assert not backend.dispatches


def test_span_source_failure_holds_fail_closed():
    backend, _, _, _, run = setup_pair(OLD, F)
    original, dispatch_reads = backend.request, []
    def request(method, path):
        if "event=workflow_dispatch" in path:
            dispatch_reads.append(path)
            if len(dispatch_reads) == 2:  # 1st: failed-pair check; 2nd: the Root span read
                raise ControllerError("GitHub 502")
        return original(method, path)
    backend.request = request
    result = run(apply=True, quiet_windows=SPAN_WINDOWS, now=utc(16, 12, 0))
    assert result["state"] == "held_quiet_window" and result["reason"] == "root_span_unavailable"
    assert result["root_span_minutes"] is None and "GitHub 502" in result["root_span_source"]
    assert not backend.dispatches
    assert "fail closed" in summary_lines(result)


def test_recorded_span_drives_the_deployer_decision_and_is_reported():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.deploys = [root_record(7, 165, created=datetime(2026, 11, 13, 1, 0, tzinfo=timezone.utc))]
    result = run(apply=True, quiet_windows=SPAN_WINDOWS, now=utc(16, 7, 30))
    assert result["state"] == "held_quiet_window" and result["dispatch_allowed_from"] == "2026-11-16T10:45Z"
    assert result["root_span_minutes"] == 165 and "(run 7)" in result["root_span_source"]
    assert "Root span 165 min" in summary_lines(result)
    assert not backend.dispatches
    result = run(apply=True, quiet_windows=SPAN_WINDOWS, now=utc(16, 10, 45))
    assert result["state"] == "dispatched" and result["root_span_minutes"] == 165


# ---- frontend integration gate (DEV-PAIR-FE-CANDIDATE-GATE-GREEN-20261130) ----
from scripts.auto_deploy_dev_pair import FRONTEND_GATE

F446 = "4" * 40  # 446f2c974 (2026-11-30): Branch CI green, push gate 46484194606 failed
F87 = "8" * 40   # 87b5571f: older, Branch CI and gate both green
GATE_446 = 46484194606


def frontend_case(host_f=OLD, gate_446=("completed", "failure")):
    """Frontend tip 446f2c974 (Branch CI green, gate as given) over an older commit with both green."""
    backend, frontend, manifest, version, run = setup_pair(OLD, host_f)
    frontend.sha = F446
    frontend.extra_ci = [(0, F87, "success")]
    frontend.gate = [(10, F87, "completed", "success")]
    if gate_446:
        frontend.gate.append((GATE_446, F446, *gate_446))
    frontend.comparisons[f"{F87}...{F446}"] = ahead()
    frontend.comparisons[f"{host_f}...{F87}"] = ahead()
    return backend, frontend, run


def test_gate_failed_frontend_is_skipped_and_older_both_green_is_picked_replay_20261130():
    backend, frontend, run = frontend_case()
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["frontend_sha"] == F87 and backend.dispatches[0][1]["ref"] == B
    assert result["tip_frontend_sha"] == F446
    [skip] = result["frontend_gate_skips"]
    assert skip["frontend_sha"] == F446 and skip["gate_run_id"] == GATE_446
    assert (skip["gate_status"], skip["gate_conclusion"]) == ("completed", "failure")
    assert skip["selected_instead"] == F87 and skip["selected_instead_is_served"] is False
    text = summary_lines(result)
    assert F446 in text and str(GATE_446) in text and "completed/failure" in text
    assert f"older frontend {F87} used" in text and "- deployed: pending" in text


def test_d5951851_shape_gate_failed_at_bff_identity_step_is_skipped_like_any_failure():
    # Gate 46509484250 failed at release_identity_final after a Root restored another BFF.
    # The selector reads only the run conclusion, never job or step names.
    backend, frontend, run = frontend_case()
    frontend.gate[-1] = (46509484250, F446, "completed", "failure")
    paths, original = [], frontend.request
    frontend.request = lambda method, path: paths.append(path) or original(method, path)
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F87
    assert result["frontend_gate_skips"][0]["gate_run_id"] == 46509484250
    assert any(FRONTEND_GATE in path for path in paths)
    assert not any("/jobs" in path or "/attempts/" in path for path in paths)


@pytest.mark.parametrize("status,conclusion", [
    ("in_progress", None), ("queued", None), ("completed", "cancelled"), ("completed", "timed_out"),
    ("completed", "skipped"), ("completed", "neutral"), ("completed", "action_required")])
def test_gate_not_completed_or_not_success_is_skipped(status, conclusion):
    backend, _, run = frontend_case(gate_446=(status, conclusion))
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F87
    skip = result["frontend_gate_skips"][0]
    assert (skip["gate_status"], skip["gate_conclusion"]) == (status, conclusion)
    assert f"{status}/{conclusion}" in summary_lines(result)


def test_missing_gate_run_is_skipped():
    backend, _, run = frontend_case(gate_446=None)
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F87
    skip = result["frontend_gate_skips"][0]
    assert skip["gate_run_id"] is None and skip["gate_status"] == "missing"
    assert f"no dev push `{FRONTEND_GATE}` run" in summary_lines(result)


def test_both_green_frontend_tip_is_picked_without_skips():
    backend, _, run = frontend_case(gate_446=("completed", "success"))
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F446
    assert "frontend_gate_skips" not in result
    assert "frontend gate skip" not in summary_lines(result)


def test_gate_rerun_latest_attempt_success_is_picked():
    # A rerun keeps the run id and GitHub reports the latest attempt; first attempt failed.
    backend, frontend, run = frontend_case()
    assert run()["frontend_sha"] == F87
    frontend.gate[-1] = (GATE_446, F446, "completed", "success")  # rerun attempt 2 succeeded
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F446 and "frontend_gate_skips" not in result


def test_only_newest_gate_run_for_the_commit_decides():
    backend, frontend, run = frontend_case(gate_446=("completed", "success"))
    frontend.gate.append((GATE_446 + 1, F446, "completed", "failure"))  # newer run for the same commit
    assert run(apply=True)["frontend_gate_skips"][0]["gate_run_id"] == GATE_446 + 1
    assert backend.dispatches[0][1]["frontend_sha"] == F87


def test_backend_path_never_reads_the_gate():
    backend, frontend, run = frontend_case()
    backend.ci = "cancelled"
    backend.extra_ci = [(0, A1, "success")]
    backend.comparisons[f"{A1}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{A1}"] = ahead()
    assert run(apply=True)["state"] == "dispatched"
    assert backend.gate_reads == 0
    # one list read per selection: inspection plus the pre-dispatch re-selection
    assert frontend.gate_reads == 2


def test_served_frontend_fallback_still_applies_so_backend_moves_alone():
    # Only the gate-failed tip is ahead of the served frontend: the served one is used.
    backend, frontend, run = frontend_case(host_f=F87)
    frontend.comparisons.pop(f"{F87}...{F87}")
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == B and backend.dispatches[0][1]["frontend_sha"] == F87
    skip = result["frontend_gate_skips"][0]
    assert skip["selected_instead"] == F87 and skip["selected_instead_is_served"] is True
    assert f"served frontend {F87} used" in summary_lines(result)


def test_skip_is_reported_even_when_nothing_is_dispatched():
    backend, frontend, run = frontend_case(host_f=F87)
    backend.sha = OLD  # backend already served: the pair is the served pair
    result = run(apply=True)
    assert result["state"] == "waiting_for_ci" and not backend.dispatches
    assert F446 in summary_lines(result) and "frontend gate skip" in summary_lines(result)


def test_gate_turning_red_between_inspection_and_pre_dispatch_is_reported_when_superseded():
    # Reviewer reproduction: the tip gate is green at inspection, then reads in_progress on the
    # pre-dispatch re-selection; the selection changes (no dispatch) and the skip must be reported.
    backend, frontend, run = frontend_case(gate_446=("completed", "success"))
    original = frontend.request
    def request(method, path):
        payload = original(method, path)
        if FRONTEND_GATE in path and frontend.gate_reads == 1:
            frontend.gate[-1] = (GATE_446, F446, "in_progress", None)
        return payload
    frontend.request = request
    result = run(apply=True)
    assert result["state"] == "superseded_before_dispatch" and not backend.dispatches
    assert frontend.gate_reads == 2
    [skip] = result["frontend_gate_skips"]
    assert skip["frontend_sha"] == F446 and skip["gate_run_id"] == GATE_446
    assert (skip["gate_status"], skip["gate_conclusion"]) == ("in_progress", None)
    assert skip["selected_instead"] == F87 and skip["selection"] == "pre_dispatch"
    text = summary_lines(result)
    assert f"frontend gate skip: frontend {F446}" in text and "in_progress/None" in text
    assert f"older frontend {F87} used at pre-dispatch re-selection" in text


def test_new_skipped_tip_with_unchanged_selected_pair_is_reported_on_dispatch():
    # Inspection sees tip F87 (both green); before dispatch dev moves to F446 whose gate failed.
    # The re-selection still picks F87, so the pair is unchanged and dispatched with the skip.
    backend, frontend, run = frontend_case()
    tips = iter([F87, F446])
    frontend.get_ref = lambda ref: next(tips)
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["frontend_sha"] == F87
    [skip] = result["frontend_gate_skips"]
    assert skip["frontend_sha"] == F446 and skip["gate_run_id"] == GATE_446
    assert skip["selected_instead"] == F87 and skip["selection"] == "pre_dispatch"
    assert f"frontend gate skip: frontend {F446}" in summary_lines(result)


def test_skip_seen_by_both_selections_is_reported_once_with_the_fresher_record():
    backend, frontend, run = frontend_case()
    original = frontend.request
    def request(method, path):
        payload = original(method, path)
        if FRONTEND_GATE in path and frontend.gate_reads == 1:
            frontend.gate[-1] = (GATE_446, F446, "completed", "cancelled")
        return payload
    frontend.request = request
    result = run(apply=True)
    assert result["state"] == "dispatched" and backend.dispatches[0][1]["frontend_sha"] == F87
    [skip] = result["frontend_gate_skips"]
    assert (skip["gate_status"], skip["gate_conclusion"]) == ("completed", "cancelled")
    assert skip["selection"] == "pre_dispatch"


def test_frontend_newest_branch_ci_failed_is_skipped_even_with_older_success_and_green_gate():
    # 12-01 review (AC1): F446's newest dev push Branch CI run failed after an older run of the
    # same commit succeeded; its gate is green. The older commit with both green is picked.
    backend, frontend, run = frontend_case(gate_446=("completed", "success"))
    frontend.extra_ci.append((3, F446, "failure"))
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["frontend_sha"] == F87 and backend.dispatches[0][1]["ref"] == B
    assert "frontend_gate_skips" not in result  # held back by Branch CI, not by the gate


def test_frontend_newest_branch_ci_green_after_older_failure_picks_the_tip():
    # Control: the tip's newest Branch CI run is green (an older run of it failed) and its gate is green.
    backend, frontend, run = frontend_case(gate_446=("completed", "success"))
    frontend.ci = "failure"  # run 1 for the tip
    frontend.extra_ci.append((3, F446, "success"))
    result = run(apply=True)
    assert backend.dispatches[0][1]["frontend_sha"] == F446 and "frontend_gate_skips" not in result


def test_backend_branch_ci_selection_is_unchanged_by_the_frontend_newest_run_rule():
    # Acceptance 2: the backend still reads any successful dev push Branch CI run as before.
    backend, frontend, _, _, run = setup_pair()
    backend.extra_ci = [(2, B, "failure")]
    result = run(apply=True)
    assert result["state"] == "dispatched" and backend.dispatches[0][1]["ref"] == B


# ---- advisory reader guard fail-open skip (CI-READER-GUARD-ADVISORY-FAIL-OPEN-20261202) ----
from scripts.auto_deploy_dev_pair import (
    MAX_CHECK_RUN_ANNOTATIONS,
    READER_GUARD_JOB,
    READER_GUARD_STEP,
    candidate_reader_audit,
)

# Real 2026-12-01 / 2026-12-02 dev push Branch CI rows from ajoe734/pantheon:
# - 2b8a2d249 (#8199): Smoke acceptance job 142877870852 (run 46700524089 attempt 1)
#   reported job=success and guard step=success under continue-on-error, while its
#   check-run annotations carried the two failure annotations below.
# - 3c769d958: run 46719397382 (conclusion=success), Smoke acceptance job 142953611796
#   (job=success, guard step=success) with the exact same two failure annotations.
# - e5cdd3421 (#8197): run 46731994933 (conclusion=success), Smoke acceptance job
#   143004025547 (job=success, guard step=success) with annotations=[].
# - ead5e9ca3: run 46790382883 (conclusion=success), Smoke acceptance job 143154990236
#   with benign notice/warning annotations (apt mirror fallback) and no failure annotation.
SHA_8199 = "2b8a2d249f10ccd176b664873ee0696d4c558986"
RUN_8199 = 46700524089
JOB_8199 = 142877870852

SHA_3C76 = "3c769d958718d5a1fdd1bed1535aa5d251840a2a"
RUN_3C76 = 46719397382
JOB_3C76 = 142953611796

SHA_8197 = "e5cdd342124bcc2928c28eba8b0b8d94007c5204"
RUN_8197 = 46731994933
JOB_8197 = 143004025547

SHA_APT_WARN = "ead5e9ca3e71ea4c39a6c278b035789bd7cd3092"
RUN_APT_WARN = 46790382883
JOB_APT_WARN = 143154990236


def _smoke_jobs_payload(run_id, job_id, sha, *, job_status="completed", job_conclusion="success",
                        step_status="completed", step_conclusion="success",
                        include_guard_step=True, total_count=23, head_branch="dev"):
    steps = []
    if include_guard_step:
        steps.append({
            "name": READER_GUARD_STEP,
            "status": step_status,
            "conclusion": step_conclusion,
            "number": 11,
        })
    return {
        "total_count": total_count,
        "jobs": [
            {
                "id": job_id,
                "run_id": run_id,
                "head_sha": sha,
                "head_branch": head_branch,
                "name": READER_GUARD_JOB,
                "status": job_status,
                "conclusion": job_conclusion,
                "steps": steps,
            }
        ],
    }


def _real_failed_guard_annotations(sha):
    return [
        {
            "path": ".github",
            "blob_href": f"https://github.com/ajoe734/pantheon/blob/{sha}/.github",
            "start_line": 2269,
            "end_line": 2269,
            "annotation_level": "failure",
            "title": "",
            "message": "Process completed with exit code 1.",
            "raw_details": "",
        },
        {
            "path": ".github",
            "blob_href": f"https://github.com/ajoe734/pantheon/blob/{sha}/.github",
            "start_line": 2268,
            "end_line": 2268,
            "annotation_level": "failure",
            "title": READER_GUARD_STEP,
            "message": (
                "Build-input reader inventory guard failed on push; "
                "refresh docs/deployment/evidence/DEV-DEPLOY-SKIP-TEST-EVIDENCE-ONLY-20261201/"
                "build-input-inventory.json"
            ),
            "raw_details": "",
        },
    ]


def _setup_audit_case(sha, run_id, job_id, annotations, files=None, *, run_conclusion="success"):
    backend, frontend, manifest, version, run = setup_pair(OLD, F)
    backend.sha = sha
    backend.ci = "cancelled"  # ignore synthetic id=1 run; use the exact real run_id below
    backend.extra_ci = [(run_id, sha, run_conclusion)]
    backend.ci_jobs[run_id] = _smoke_jobs_payload(run_id, job_id, sha, total_count=1)
    backend.annotations[job_id] = annotations
    if files is None:
        files = [{"filename": "services/foo/tests/test_register.py", "status": "modified"}]
    backend.comparisons[f"{OLD}...{sha}"] = report_compare(files=files, commits=[{"sha": sha}])
    return backend, frontend, run


def test_real_20261201_e5cdd3421_matched_audit_skips_non_build_input_only_change():
    backend, _, run = _setup_audit_case(SHA_8197, RUN_8197, JOB_8197, [])
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    assert result["changed_file_count"] == 1
    assert result["reader_audit"] == {
        "matched": True,
        "reason": "matched",
        "commit_sha": SHA_8197,
        "run_id": RUN_8197,
        "job_id": JOB_8197,
        "detail": None,
    }
    assert not backend.dispatches
    text = summary_lines(result)
    assert "skipped" in text and "reader audit matched" in text
    assert str(RUN_8197) in text and str(JOB_8197) in text


def test_real_20261201_2b8a2d249_failed_audit_never_skips_even_when_run_and_step_report_success():
    # Replay the real Smoke acceptance job 142877870852 and its two failure annotations:
    # GitHub reports job conclusion=success and guard step conclusion=success under
    # continue-on-error: true; only the check-run annotations expose the guard failure.
    backend, _, run = _setup_audit_case(
        SHA_8199, RUN_8199, JOB_8199, _real_failed_guard_annotations(SHA_8199)
    )
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == SHA_8199
    audit = result["reader_audit"]
    assert audit["matched"] is False and audit["reason"] == "guard_failed"
    assert audit["commit_sha"] == SHA_8199
    assert audit["run_id"] == RUN_8199 and audit["job_id"] == JOB_8199
    assert "Build-input reader inventory guard failed on push" in audit["detail"]
    assert result["non_build_input_changed_file_count"] == 1
    text = summary_lines(result)
    assert "reader audit did not match" in text and "guard_failed" in text
    assert str(RUN_8199) in text and str(JOB_8199) in text and "- deployed: pending" in text


def test_real_20261201_2b8a2d249_cancelled_attempt_fails_open_in_candidate_reader_audit():
    # Actual latest state of run 46700524089 (attempt 2 cancelled): candidate_reader_audit
    # refuses any non-green newest run for the commit.
    backend = Client(BACKEND, SHA_8199)
    backend.ci = "cancelled"
    backend.extra_ci = [(RUN_8199, SHA_8199, "cancelled")]
    audit = candidate_reader_audit(backend, SHA_8199)
    assert audit["matched"] is False and audit["reason"] == "branch_ci_run_not_green"
    assert audit["run_id"] == RUN_8199


def test_real_20261201_3c769d958_green_run_with_failed_guard_annotation_dispatches():
    # Real 2026-12-01 18:50Z dev push run 46719397382 actually finished conclusion=success
    # with Smoke acceptance job 142953611796 and guard step conclusion=success, while the
    # check-run annotations carried the two failure annotations.
    backend, _, run = _setup_audit_case(
        SHA_3C76, RUN_3C76, JOB_3C76, _real_failed_guard_annotations(SHA_3C76)
    )
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == SHA_3C76
    assert result["reader_audit"]["matched"] is False
    assert result["reader_audit"]["reason"] == "guard_failed"
    assert result["reader_audit"]["run_id"] == RUN_3C76 and result["reader_audit"]["job_id"] == JOB_3C76


def test_real_20261202_benign_notice_and_warning_annotations_still_skip():
    # Real run 46790382883 job 143154990236: apt mirror fallback emitted notice+warning
    # annotations on a passing Smoke acceptance run; those are not failure annotations.
    benign = [
        {
            "annotation_level": "notice",
            "title": "",
            "message": "falling back to registered Ubuntu mirror mirrors.mit.edu (noble), signed-by /usr/share/keyrings/ubuntu-archive-keyring.gpg",
        },
        {
            "annotation_level": "warning",
            "title": "",
            "message": "primary apt update failed (exit 124)",
        },
    ]
    backend, _, run = _setup_audit_case(SHA_APT_WARN, RUN_APT_WARN, JOB_APT_WARN, benign)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    assert result["reader_audit"]["matched"] is True
    assert not backend.dispatches


def test_real_20261202_8274_unaudited_candidate_cannot_receive_audit_deploy_skip():
    # Replay of PR #8274 (11f585899a45ec38dfecac840353451afe1bc627, run 46957742506,
    # Smoke acceptance job 143737428870): even after decoupling the required per-site
    # regression from live drift, an unaudited candidate's Smoke acceptance job still
    # carries the advisory Build-input reader inventory guard failure annotation, so
    # candidate_reader_audit fails open and never grants an audit-based deploy skip.
    sha_8274 = "11f585899a45ec38dfecac840353451afe1bc627"
    run_8274 = 46957742506
    job_8274 = 143737428870
    backend, _, run = _setup_audit_case(
        sha_8274, run_8274, job_8274, _real_failed_guard_annotations(sha_8274)
    )
    audit = candidate_reader_audit(backend, sha_8274)
    assert audit["matched"] is False and audit["reason"] == "guard_failed"
    assert audit["commit_sha"] == sha_8274
    assert audit["run_id"] == run_8274 and audit["job_id"] == job_8274
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == sha_8274
    assert result["reader_audit"]["matched"] is False
    assert result["reader_audit"]["reason"] == "guard_failed"
    assert "reader audit did not match" in summary_lines(result)


def test_build_input_change_never_skips_and_makes_zero_reader_audit_reads():
    files = [
        {"filename": "docs/operations/problem-register.md", "status": "modified"},
        {"filename": "services/control-plane/bff/main.py", "status": "modified"},
    ]
    backend, _, run = _setup_audit_case(SHA_8197, RUN_8197, JOB_8197, [], files=files)
    paths, original = [], backend.request
    backend.request = lambda method, path: paths.append(path) or original(method, path)
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert "reader_audit" not in result
    assert not any("/check-runs/" in p or f"/actions/runs/{RUN_8197}/jobs" in p for p in paths)


def test_reader_audit_checks_exact_selected_ancestor_not_dev_tip():
    # Dev tip B has cancelled CI; older green ancestor SHA_8197 is selected.
    # Its audit (not tip B's) decides whether the non-build-input-only release skips.
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.ci = "cancelled"
    backend.extra_ci = [(RUN_8197, SHA_8197, "success")]
    backend.ci_jobs[1] = _smoke_jobs_payload(1, 1001, B, total_count=1)
    backend.annotations[1001] = _real_failed_guard_annotations(B)  # tip would fail
    backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(RUN_8197, JOB_8197, SHA_8197, total_count=1)
    backend.annotations[JOB_8197] = []  # selected ancestor matched
    backend.comparisons[f"{SHA_8197}...{B}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_8197}"] = report_compare(
        files=[{"filename": "services/foo/tests/test_register.py", "status": "modified"}],
        commits=[{"sha": SHA_8197}],
    )
    skipped = run(apply=True)
    assert skipped["state"] == "report_only_no_deploy"
    assert skipped["reader_audit"]["commit_sha"] == SHA_8197 and skipped["reader_audit"]["matched"] is True
    assert not backend.dispatches

    # Flip: selected ancestor's audit failed while tip's matched -> must dispatch ancestor, never skip.
    backend.annotations[1001] = []
    backend.annotations[JOB_8197] = _real_failed_guard_annotations(SHA_8197)
    dispatched = run(apply=True)
    assert dispatched["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == SHA_8197
    assert dispatched["reader_audit"]["commit_sha"] == SHA_8197
    assert dispatched["reader_audit"]["matched"] is False


def test_reader_audit_rejects_smoke_job_bound_to_different_commit():
    backend, _, run = _setup_audit_case(SHA_8197, RUN_8197, JOB_8197, [])
    backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(RUN_8197, JOB_8197, SHA_8199, total_count=1)
    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert result["reader_audit"]["matched"] is False
    assert result["reader_audit"]["reason"] == "smoke_job_commit_mismatch"


@pytest.mark.parametrize("failure_mode,expected_reason", [
    ("runs_api_error", "unreadable_runs"),
    ("jobs_api_error", "unreadable_jobs"),
    ("annotations_api_error", "unreadable_annotations"),
    ("missing_smoke_job", "smoke_job_missing"),
    ("missing_guard_step", "guard_step_missing"),
    ("guard_step_skipped", "guard_step_not_success"),
    ("guard_step_failure", "guard_step_not_success"),
    ("untitled_failure_annotation", "smoke_job_failure_annotation"),
    ("annotations_truncated", "annotations_possibly_truncated"),
    ("jobs_truncated", "jobs_list_truncated"),
    ("malformed_annotations", "unreadable_annotations"),
    ("newer_non_green_run", "branch_ci_run_not_green"),
])
def test_missing_failed_unknown_or_unreadable_reader_audit_never_skips(failure_mode, expected_reason):
    backend, _, run = _setup_audit_case(SHA_8197, RUN_8197, JOB_8197, [])
    if failure_mode == "runs_api_error":
        original = backend.request
        def fail_head_sha(method, path):
            if "branch-ci.yml" in path and f"head_sha={SHA_8197}" in path:
                raise ControllerError("GitHub 503")
            return original(method, path)
        backend.request = fail_head_sha
    elif failure_mode == "jobs_api_error":
        backend.ci_jobs[RUN_8197] = ControllerError("GitHub 502")
    elif failure_mode == "annotations_api_error":
        backend.annotations[JOB_8197] = ControllerError("GitHub 403 checks:read missing")
    elif failure_mode == "missing_smoke_job":
        backend.ci_jobs[RUN_8197] = {"total_count": 1, "jobs": [{"id": 1, "name": "Commit trailers"}]}
    elif failure_mode == "missing_guard_step":
        backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(
            RUN_8197, JOB_8197, SHA_8197, include_guard_step=False, total_count=1
        )
    elif failure_mode == "guard_step_skipped":
        backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(
            RUN_8197, JOB_8197, SHA_8197, step_conclusion="skipped", total_count=1
        )
    elif failure_mode == "guard_step_failure":
        backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(
            RUN_8197, JOB_8197, SHA_8197, step_conclusion="failure", total_count=1
        )
    elif failure_mode == "untitled_failure_annotation":
        backend.annotations[JOB_8197] = [{
            "annotation_level": "failure", "title": "", "message": "Process completed with exit code 137.",
        }]
    elif failure_mode == "annotations_truncated":
        backend.annotations[JOB_8197] = [
            {"annotation_level": "notice", "title": "", "message": f"note {i}"}
            for i in range(MAX_CHECK_RUN_ANNOTATIONS)
        ]
    elif failure_mode == "jobs_truncated":
        backend.ci_jobs[RUN_8197] = _smoke_jobs_payload(RUN_8197, JOB_8197, SHA_8197, total_count=200)
    elif failure_mode == "malformed_annotations":
        backend.annotations[JOB_8197] = {"not": "a list"}
    elif failure_mode == "newer_non_green_run":
        backend.extra_ci.append((RUN_8197 + 1, SHA_8197, "failure"))

    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == SHA_8197
    assert result["reader_audit"]["matched"] is False
    assert result["reader_audit"]["reason"] == expected_reason
    assert "reader audit did not match" in summary_lines(result)


def test_reader_audit_adds_at_most_three_reads_on_non_build_input_only_candidate():
    backend, _, run = _setup_audit_case(SHA_8197, RUN_8197, JOB_8197, [])
    paths, original = [], backend.request
    backend.request = lambda method, path: paths.append(path) or original(method, path)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    audit_paths = [
        p for p in paths
        if f"head_sha={SHA_8197}" in p
        or f"/actions/runs/{RUN_8197}/jobs" in p
        or f"/check-runs/{JOB_8197}/annotations" in p
    ]
    assert len(audit_paths) == 3


def test_site_fingerprint_preserves_binding_order_and_control_dependencies():
    def prints(path, source):
        return {s["fingerprint"] for s in _reader_sites(path, source)}
    swapped_a = "from pathlib import Path\ndef read():\n    root = Path('services')\n    root = Path('/data')\n    return list(root.glob('*.py'))\n"
    swapped_b = "from pathlib import Path\ndef read():\n    root = Path('/data')\n    root = Path('services')\n    return list(root.glob('*.py'))\n"
    assert prints("services/x/r.py", swapped_a) != prints("services/x/r.py", swapped_b)
    guard_false = "from pathlib import Path\ndef read():\n    root = Path('/data')\n    if False:\n        root = Path('services')\n    return list(root.glob('*.py'))\n"
    assert prints("services/x/r.py", guard_false) != prints("services/x/r.py", guard_false.replace("if False", "if True"))
    shell_a = "BASE=/data\nDIR=$BASE\nfind $DIR -name '*.py'\n"
    shell_b = shell_a.replace("/data", "services")
    assert prints("scripts/x.sh", shell_a) != prints("scripts/x.sh", shell_b)
    shell_c = "DIR=$BASE\nBASE=/data\nfind $DIR -name '*.py'\n"
    assert prints("scripts/x.sh", shell_a) != prints("scripts/x.sh", shell_c)


def test_site_fingerprint_binds_reader_position_arm_and_comprehension_scope():
    def prints(source):
        return {s["fingerprint"] for s in _reader_sites("services/x/r.py", source)}
    head = "from pathlib import Path\n"
    # R1: the walk's root is reassigned after the reader instead of before it.
    before = head + "def f():\n    root = Path('/data')\n    files = list(root.glob('*.py'))\n    root = Path('/app/services')\n    return files\n"
    after = head + "def f():\n    root = Path('/data')\n    root = Path('/app/services')\n    files = list(root.glob('*.py'))\n    return files\n"
    assert prints(before) != prints(after)
    # R2: the retargeting assignment moves from the taken arm to the other arm.
    body = head + "def f():\n    root = Path('/data')\n    if True:\n        root = Path('/app/services')\n    else:\n        pass\n    return list(root.glob('*.py'))\n"
    orelse = head + "def f():\n    root = Path('/data')\n    if True:\n        pass\n    else:\n        root = Path('/app/services')\n    return list(root.glob('*.py'))\n"
    assert prints(body) != prints(orelse)
    # R3: a comprehension target does not shadow the module binding.
    module = head + "root = Path('/data')\ndef read():\n    unused = [root for root in []]\n    return list(root.glob('*.py'))\n"
    assert prints(module) != prints(module.replace("/data", "/app/services"))


def test_comprehension_and_lambda_locals_are_not_enclosing_dependencies():
    def keys(source):
        return {_reader_site_key(s) for s in _reader_sites("services/x/r.py", source)}
    head = "from pathlib import Path\n"
    comp = head + "def f():\n    root = Path('/data')\n    roots = [Path('/data')]\n    return [list(root.glob('*.py')) for root in roots]\n"
    # the outer ``root`` is shadowed by the comprehension target: editing it is unrelated
    assert keys(comp) == keys(comp.replace("root = Path('/data')", "root = Path('/unrelated')"))
    # the outermost iterable is evaluated in the enclosing scope: retargeting it still changes the key
    assert keys(comp) != keys(comp.replace("roots = [Path('/data')]", "roots = [Path('/app/services')]"))
    lam = head + "def f():\n    root = Path('/data')\n    return (lambda root: list(root.glob('*.py')))(Path('/x'))\n"
    assert keys(lam) == keys(lam.replace("root = Path('/data')", "root = Path('/unrelated')"))
    # a free name inside the comprehension body still binds to the enclosing definition
    free = head + "def f():\n    base = Path('/data')\n    return [list(base.glob('*.py')) for _ in range(2)]\n"
    assert keys(free) != keys(free.replace("/data", "/app/services"))


def test_site_fingerprint_keeps_statement_order_on_one_line():
    def prints(source):
        return {s["fingerprint"] for s in _reader_sites("services/x/r.py", source)}
    head = "from pathlib import Path\n"
    external = head + "def f():\n    root = Path('/data')\n    files = list(root.glob('*.py')); root = Path('/app/services')\n    return files\n"
    retarget = head + "def f():\n    root = Path('/data')\n    root = Path('/app/services'); files = list(root.glob('*.py'))\n    return files\n"
    assert prints(external) != prints(retarget)
    ab = head + "def f():\n    root = Path('/a'); root = Path('/b'); return list(root.glob('*.py'))\n"
    ba = head + "def f():\n    root = Path('/b'); root = Path('/a'); return list(root.glob('*.py'))\n"
    assert prints(ab) != prints(ba)
    # absolute source locations are not part of the fingerprint
    assert prints(ab) == prints(head + "\n\n" + ab[len(head):])


def _keys(path, source):
    return {_reader_site_key(s) for s in _reader_sites(path, source)}


@pytest.mark.parametrize("before, after", [
    # R1: an assignment moving across an unchanged shell reader changes the root it reads.
    ("DIR=/data\nfind $DIR -name '*.py'\nDIR=/app/services\n",
     "DIR=/data\nDIR=/app/services\nfind $DIR -name '*.py'\n"),
])
def test_shell_assignment_crossing_unchanged_reader_changes_fingerprint(before, after):
    assert _keys("scripts/example.sh", before) != _keys("scripts/example.sh", after)


def test_shell_unrelated_line_shift_keeps_fingerprint():
    base = "DIR=/data\nfind $DIR -name '*.py'\n"
    assert _keys("scripts/example.sh", base) == _keys("scripts/example.sh", "# x\necho hi\n" + base + "echo bye\n")


@pytest.mark.parametrize("old, new", [
    # R2: parameter defaults evaluate outside the function's own locals.
    ("from pathlib import Path\nROOT=Path('/data')\ndef read(root=ROOT):\n    ROOT='unused'\n    return list(root.glob('*.py'))\n",
     "from pathlib import Path\nROOT=Path('/app/services')\ndef read(root=ROOT):\n    ROOT='unused'\n    return list(root.glob('*.py'))\n"),
    # R2: a bare name in a method skips class locals and reads the module global.
    ("from pathlib import Path\nROOT=Path('/data')\nclass C:\n    ROOT='unused'\n    def read(self):\n        return list(ROOT.glob('*.py'))\n",
     "from pathlib import Path\nROOT=Path('/app/services')\nclass C:\n    ROOT='unused'\n    def read(self):\n        return list(ROOT.glob('*.py'))\n"),
])
def test_definition_dependencies_resolve_in_python_lexical_environment(old, new):
    assert _keys("scripts/example.py", old) != _keys("scripts/example.py", new)


def test_self_attr_store_rhs_names_resolve_in_defining_method():
    def prints(source):
        return {s["fingerprint"] for s in _reader_sites("services/example/m.py", source)}
    base = (
        "from pathlib import Path\nclass C:\n    def read(self):\n        root = Path('/data')\n"
        "        self.root = root\n        return list(self.root.glob('*.py'))\n"
    )
    # Same-method retarget of the root changes the fingerprint.
    assert prints(base) != prints(base.replace("/data", "/app/services"))
    # An unrelated local edit in the method keeps it stable.
    assert prints(base) == prints(base.replace("self.root = root\n", "self.root = root\n        unrelated = 1\n"))


# DEV-DEPLOY-SKIP-DOCS-TOOLING-WITHOUT-READER-AUDIT-20261205
from scripts import auto_deploy_dev_pair as _selector
from scripts.auto_deploy_dev_pair import is_audit_free_input


def _no_audit(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("candidate_reader_audit must not be called")
    monkeypatch.setattr(_selector, "candidate_reader_audit", boom)


@pytest.mark.parametrize("paths", [
    [".orchestrator/state/x.json"],
    ["ai-task-archive/2026/t.md", ".orchestrator/skills/a.md"],
    ["docs/operations/problem-register.md"],
    ["docs/reviews/r.md", "docs/operations/sub/x.md", "ai-task-archive/a.json"],
])
def test_audit_free_changes_skip_without_calling_reader_audit(monkeypatch, paths):
    _no_audit(monkeypatch)
    backend, _, _, _, run = setup_pair(OLD, F)
    files = [{"filename": p, "status": "modified"} for p in paths]
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=files)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    assert result["skip_basis"] == "audit_free_tooling_or_operations_markdown"
    assert "reader_audit" not in result
    assert not backend.dispatches
    assert "audit_free_tooling_or_operations_markdown" in summary_lines(result)


@pytest.mark.parametrize("extra", [
    "README.md",
    "docs/deployment/evidence/X/evidence.json",
    "services/foo/tests/test_a.py",
    "acceptance/test_a.py",
])
def test_mixed_change_keeps_reader_audit_rule(monkeypatch, extra):
    calls = []
    def audit(backend, sha):
        calls.append(sha)
        return {"matched": False, "reason": "guard_failed", "commit_sha": sha,
                "run_id": None, "job_id": None, "detail": None}
    monkeypatch.setattr(_selector, "candidate_reader_audit", audit)
    backend, _, _, _, run = setup_pair(OLD, F)
    files = [{"filename": "docs/operations/problem-register.md", "status": "modified"},
             {"filename": extra, "status": "modified"}]
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=files)
    assert run(apply=True)["state"] == "dispatched"
    assert calls == [B]


def test_mixed_change_with_matching_audit_records_audit_basis(monkeypatch):
    monkeypatch.setattr(_selector, "candidate_reader_audit", lambda b, sha: {
        "matched": True, "reason": "matched", "commit_sha": sha, "run_id": 1, "job_id": 2, "detail": None})
    backend, _, _, _, run = setup_pair(OLD, F)
    files = [{"filename": "services/foo/tests/test_a.py", "status": "modified"}]
    backend.comparisons[f"{OLD}...{B}"] = report_compare(files=files)
    result = run(apply=True)
    assert result["state"] == "report_only_no_deploy"
    assert result["skip_basis"] == "reader_audit_matched"


def test_renames_across_the_audit_free_boundary_need_the_audit():
    assert is_audit_free_input("docs/operations/a.md")
    assert not is_audit_free_input("docs/deployment/latest-dev-six-area-closure.md")
    assert not is_audit_free_input("docs/operations/a.json")
    assert not is_audit_free_input("docs/operations/../x.md")
    assert not is_audit_free_input("README.md")


def test_retained_build_inputs_never_reach_audit_free_path():
    from scripts.auto_deploy_dev_pair import RETAINED_BUILD_INPUTS
    for item in RETAINED_BUILD_INPUTS:
        sample = item + ("x.md" if item.endswith("/") else "")
        assert not is_audit_free_input(sample)
    for prefix in (".orchestrator/", "ai-task-archive/", "docs/operations/", "docs/reviews/"):
        for item in RETAINED_BUILD_INPUTS:
            assert not item.startswith(prefix) and not prefix.startswith(item)


def test_audit_free_tooling_dirs_stay_dockerignored():
    root = Path(__file__).resolve().parents[1]
    lines = [s.strip() for s in (root / ".dockerignore").read_text().splitlines()]
    assert ".orchestrator/*" in lines or ".orchestrator" in lines or ".orchestrator/" in lines
    assert "ai-task-archive" in lines or "ai-task-archive/" in lines


def test_no_inventoried_reader_reads_operations_or_reviews_docs():
    root = Path(__file__).resolve().parents[1]
    inventory = json.loads((root / BUILD_INPUT_INVENTORY).read_text())
    targets = ("docs/operations/", "docs/reviews/")

    def covers(entry):
        entry = entry if entry.endswith("/") else entry + "/"
        return any(t.startswith(entry) or entry.startswith(t) for t in targets)

    for row in inventory["retained_prefix_readers"]:
        assert not covers(row["path"]), row
    for row in inventory["directory_walks_and_references"]:
        if row.get("disposition") == "retained_reader":
            assert not any(covers(r) for r in row.get("candidate_roots", [])), row


# ---- lease controller pin mismatch hold (DEV-PAIR-HOLD-LEASE-PIN-MISMATCH-20261208) ----
from scripts.auto_deploy_dev_pair import (
    COMPENSATE_SCRIPT_PATH,
    DEPLOY_WORKFLOW_PATH,
    LEASE_CONTROLLER_CHECKOUT_STEP,
    lease_controller_pin_hold,
    parse_compensate_lease_controller_pin,
    parse_workflow_lease_controller_pins,
)

# Real 2026-12-08 commits from Root 48039381445 (mismatch) and Root 48064342422 (match):
SHA_4682 = "468294c346e43efaa19beb8d00b2954da4873487"
SHA_BCD1 = "bcd14adef4c5f5e75ae6ebd8bc66266642af17e8"
SHA_8C4E = "8c4e02f690000000000000000000000000000000"
SHA_CD5E = "cd5e5a44dc97501fe388bbf7eb134012a356a8e4"
SHA_AA9D = "aa9d88d2858fa1d063f2ff24e04d9f0cf9b9bf4a"
PIN_A4B0 = "a4b0cdca261b714c386341534b07fc43badd1a7e"
PIN_0995 = "09955f592202d0896ccc982fd76862184ee16859"


def test_root_48039381445_replay_holds_when_candidate_pin_differs_from_workflow_pin():
    # Root 48039381445: dev tip bcd14adef workflow checks out 09955f592 while newest green
    # legacy backend 468294c34 still pins a4b0cdca2 in scripts/compensate_cross_repo_release.sh.
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_BCD1
    backend.ci = "cancelled"
    backend.extra_ci = [(10, SHA_4682, "success")]
    backend.comparisons[f"{SHA_4682}...{SHA_BCD1}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_4682}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_BCD1)] = _workflow_with_single_pin(PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_4682)] = _compensate_with_pin(PIN_A4B0)

    result = run(apply=True)
    assert result["state"] == "held_lease_controller_pin_mismatch"
    assert result["reason"] == "candidate_workflow_pin_mismatch"
    assert result["backend_sha"] == SHA_4682
    assert result["candidate_pin"] == PIN_A4B0
    assert result["workflow_pin"] == PIN_0995
    assert result["workflow_pins"] == [PIN_0995, PIN_0995, PIN_0995]
    assert result["dev_tip_sha"] == SHA_BCD1
    assert not backend.dispatches
    assert backend.contents_reads == [
        (DEPLOY_WORKFLOW_PATH, SHA_BCD1),
        (COMPENSATE_SCRIPT_PATH, SHA_4682),
    ]

    summary = summary_lines(result)
    lines = summary.splitlines()
    assert len(lines) == 1
    assert PIN_A4B0 in lines[0] and PIN_0995 in lines[0] and SHA_BCD1 in lines[0]
    assert "release is held until a green backend carries the workflow pin" in lines[0]
    assert "this is not a broken trigger" in lines[0]


def test_root_48064342422_replay_dispatches_when_candidate_and_dev_tip_pins_match():
    # Root 48064342422: legacy backend cd5e5a44d under dev tip aa9d88d28 where both pin 09955f592
    # dispatches unchanged with exact inputs.
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_AA9D
    backend.ci = "cancelled"
    backend.extra_ci = [(20, SHA_CD5E, "success")]
    backend.comparisons[f"{SHA_CD5E}...{SHA_AA9D}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_CD5E}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_single_pin(PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = _compensate_with_pin(PIN_0995)

    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert len(backend.dispatches) == 1
    workflow, inputs, ref = backend.dispatches[0]
    assert workflow == "nonprod-deploy.yml" and ref == "dev"
    assert inputs == {
        "environment": "dev", "component": "root", "ref": SHA_CD5E, "frontend_sha": F,
        "frontend_ref": "dev", "frontend_profile": "operator-live",
        "dev_auth_profile": "strict", "allow_dirty": "false",
    }
    assert len(backend.contents_reads) == 2


def test_modern_payload_without_own_pin_is_never_held_across_workflow_pin_bump():
    # A payload without PINNED_LEASE_CONTROLLER_SHA inherits the workflow-supplied pin and
    # hashes, so it dispatches immediately even after dev bumps DEV_LEASE_CONTROLLER_SHA.
    bumped_pin = "e" * 40
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_AA9D
    backend.ci = "cancelled"
    backend.extra_ci = [(20, SHA_CD5E, "success")]
    backend.comparisons[f"{SHA_CD5E}...{SHA_AA9D}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_CD5E}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_single_pin(bumped_pin)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = _compensate_without_pin()

    result = run(apply=True)
    assert result["state"] == "dispatched"
    assert len(backend.dispatches) == 1
    assert backend.dispatches[0][1]["ref"] == SHA_CD5E
    assert backend.contents_reads == [
        (DEPLOY_WORKFLOW_PATH, SHA_AA9D),
        (COMPENSATE_SCRIPT_PATH, SHA_CD5E),
    ]


def test_pin_hold_releases_itself_when_green_backend_carries_workflow_pin_while_cancelled_pushes_stay_held():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_BCD1
    backend.ci = "cancelled"
    backend.extra_ci = [(10, SHA_4682, "success")]
    backend.comparisons[f"{SHA_4682}...{SHA_BCD1}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_4682}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_BCD1)] = _workflow_with_single_pin(PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_4682)] = _compensate_with_pin(PIN_A4B0)

    first = run(apply=True)
    assert first["state"] == "held_lease_controller_pin_mismatch"
    assert first["dev_tip_sha"] == SHA_BCD1
    assert "release is held until a green backend carries the workflow pin" in summary_lines(first)
    assert not backend.dispatches

    # Newer push cancels Branch CI again; 468294c34 stays newest green and remains held & visible.
    backend.sha = SHA_8C4E
    backend.ci = "cancelled"
    backend.comparisons[f"{SHA_4682}...{SHA_8C4E}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_8C4E)] = _workflow_with_single_pin(PIN_0995)
    second = run(apply=True)
    assert second["state"] == "held_lease_controller_pin_mismatch"
    assert second["dev_tip_sha"] == SHA_8C4E and second["backend_sha"] == SHA_4682
    assert SHA_8C4E in summary_lines(second)
    assert not backend.dispatches

    # Later trigger / hourly fallback: cd5e5a44d turns green without a hardcoded pin under tip aa9d88d28.
    backend.sha = SHA_AA9D
    backend.ci = "cancelled"
    backend.extra_ci.append((20, SHA_CD5E, "success"))
    backend.comparisons[f"{SHA_CD5E}...{SHA_AA9D}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_CD5E}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_single_pin(PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = _compensate_without_pin()
    third = run(apply=True)
    assert third["state"] == "dispatched"
    assert backend.dispatches[0][1]["ref"] == SHA_CD5E


def test_pin_check_compares_pre_dispatch_reselection_dev_tip_when_tip_advances_past_candidate():
    # At inspection dev tip is SHA_4682 (green, legacy PIN_A4B0). Before dispatch dev advances to
    # SHA_BCD1 (cancelled CI, PIN_0995), leaving SHA_4682 as the selected candidate; the pin
    # check must compare against SHA_BCD1 (the pre-dispatch re-selection tip), not SHA_4682.
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_4682
    backend.ci = "cancelled"
    backend.extra_ci = [(10, SHA_4682, "success")]
    backend.comparisons[f"{SHA_4682}...{SHA_BCD1}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_4682}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_4682)] = _workflow_with_single_pin(PIN_A4B0)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_4682)] = _compensate_with_pin(PIN_A4B0)
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_BCD1)] = _workflow_with_single_pin(PIN_0995)

    tips = iter([SHA_4682, SHA_BCD1])
    backend.get_ref = lambda ref: next(tips)

    result = run(apply=True)
    assert result["state"] == "held_lease_controller_pin_mismatch"
    assert result["tip_backend_sha"] == SHA_4682
    assert result["dev_tip_sha"] == SHA_BCD1
    assert result["candidate_pin"] == PIN_A4B0
    assert result["workflow_pin"] == PIN_0995
    assert not backend.dispatches


def test_pin_hold_on_disagreeing_workflow_refs():
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.contents[(DEPLOY_WORKFLOW_PATH, B)] = _workflow_with_pins(PIN_0995, PIN_A4B0, PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, B)] = _compensate_with_pin(PIN_0995)

    result = run(apply=True)
    assert result["state"] == "held_lease_controller_pin_mismatch"
    assert result["reason"] == "disagreeing_workflow_refs"
    assert result["workflow_pin"] is None
    assert result["workflow_pins"] == [PIN_0995, PIN_A4B0, PIN_0995]
    assert result["candidate_pin"] == PIN_0995
    assert result["dev_tip_sha"] == B
    assert "disagree" in result["pin_check_error"]
    assert not backend.dispatches
    summary = summary_lines(result)
    assert len(summary.splitlines()) == 1
    assert "disagreeing" in summary and PIN_0995 in summary and PIN_A4B0 in summary
    assert "this is not a broken trigger" in summary


@pytest.mark.parametrize("mode", [
    "workflow_api_error",
    "candidate_compensate_api_error",
    "workflow_missing_step",
    "workflow_non_sha_ref",
    "workflow_missing_ref",
    "workflow_unresolved_env_ref",
    "workflow_invalid_top_env_pin",
    "workflow_duplicate_top_env_pin",
    "workflow_non_base64",
    "workflow_corrupt_base64",
    "compensate_empty",
    "compensate_non_sha_var",
    "compensate_duplicate_var",
])
def test_pin_hold_on_unreadable_pins(mode):
    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_AA9D
    backend.ci = "cancelled"
    backend.extra_ci = [(20, SHA_CD5E, "success")]
    backend.comparisons[f"{SHA_CD5E}...{SHA_AA9D}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_CD5E}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_single_pin(PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = _compensate_without_pin()

    if mode == "workflow_api_error":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = ControllerError("GitHub 502")
    elif mode == "candidate_compensate_api_error":
        backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = ControllerError("GitHub 404")
    elif mode == "workflow_missing_step":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = "name: Nonprod Deploy\njobs:\n  j:\n    steps:\n      - name: Other\n        run: echo hi\n"
    elif mode == "workflow_non_sha_ref":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_pins("dev", PIN_0995, PIN_0995)
    elif mode == "workflow_missing_ref":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = (
            "name: Nonprod Deploy\njobs:\n  j:\n    steps:\n"
            f"      - name: {LEASE_CONTROLLER_CHECKOUT_STEP}\n"
            "        with:\n          path: .lease-controller\n"
        )
    elif mode == "workflow_unresolved_env_ref":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_pins(
            "${{ env.DEV_LEASE_CONTROLLER_SHA }}"
        )
    elif mode == "workflow_invalid_top_env_pin":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = _workflow_with_single_pin("dev")
    elif mode == "workflow_duplicate_top_env_pin":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = (
            "name: Nonprod Deploy\nenv:\n"
            f'  DEV_LEASE_CONTROLLER_SHA: "{PIN_0995}"\n'
            f'  DEV_LEASE_CONTROLLER_SHA: "{PIN_A4B0}"\n'
            "jobs:\n  j:\n    steps:\n"
            f"      - name: {LEASE_CONTROLLER_CHECKOUT_STEP}\n"
            "        with:\n          ref: ${{ env.DEV_LEASE_CONTROLLER_SHA }}\n"
        )
    elif mode == "workflow_non_base64":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = {"type": "file", "encoding": "none", "content": ""}
    elif mode == "workflow_corrupt_base64":
        backend.contents[(DEPLOY_WORKFLOW_PATH, SHA_AA9D)] = {"type": "file", "encoding": "base64", "content": "!!!not-base64!!!"}
    elif mode == "compensate_empty":
        backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = ""
    elif mode == "compensate_non_sha_var":
        backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = _compensate_with_pin("not-a-40-char-sha")
    elif mode == "compensate_duplicate_var":
        backend.contents[(COMPENSATE_SCRIPT_PATH, SHA_CD5E)] = (
            f'PINNED_LEASE_CONTROLLER_SHA="{PIN_0995}"\nPINNED_LEASE_CONTROLLER_SHA="{PIN_A4B0}"\n'
        )

    result = run(apply=True)
    assert result["state"] == "held_lease_controller_pin_mismatch"
    assert result["reason"] == "unreadable_lease_controller_pin"
    assert result["dev_tip_sha"] == SHA_AA9D
    assert result.get("pin_check_error")
    assert not backend.dispatches
    summary = summary_lines(result)
    lines = summary.splitlines()
    assert len(lines) == 1
    assert "release is held until a green backend carries the workflow pin" in lines[0]
    assert "this is not a broken trigger" in lines[0]


def test_pin_check_runtime_budget_read_counts_and_non_dispatch_ticks():
    # Always 2 contents reads per pre-dispatch tick (workflow at dev tip + compensate at candidate).
    backend, _, _, _, run = setup_pair(OLD, F)
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.contents_reads) == 2

    backend, _, _, _, run = setup_pair(OLD, F)
    backend.sha = SHA_AA9D
    backend.ci = "cancelled"
    backend.extra_ci = [(20, SHA_CD5E, "success")]
    backend.comparisons[f"{SHA_CD5E}...{SHA_AA9D}"] = ahead()
    backend.comparisons[f"{OLD}...{SHA_CD5E}"] = ahead()
    assert run(apply=True)["state"] == "dispatched"
    assert len(backend.contents_reads) == 2

    # Non-pre-dispatch exits make 0 contents reads.
    b_up, _, _, _, r_up = setup_pair(B, F)
    assert r_up(apply=True)["state"] == "up_to_date"
    assert b_up.contents_reads == []

    for label, configure in [
        ("inspect_only", lambda b, f, r: r(apply=False)),
        ("waiting_for_ci", lambda b, f, r: (setattr(b, "ci", "cancelled"), r(apply=True))[-1]),
        ("busy_initial", lambda b, f, r: (setattr(b, "active", True), r(apply=True))[-1]),
        ("quiet_window", lambda b, f, r: r(apply=True, quiet_windows=DEFAULTS, now=utc(18, 3, 0))),
        ("superseded", lambda b, f, r: (setattr(b, "move_on_read", True), r(apply=True))[-1]),
        ("failed_pair", lambda b, f, r: (setattr(b, "deploys", [deploy_run(10, "failure")]), r(apply=True))[-1]),
    ]:
        b, fe, _, _, r = setup_pair(OLD, F)
        res = configure(b, fe, r)
        assert res["state"] != "dispatched", label
        assert b.contents_reads == [], label

    # Pre-dispatch busy (becomes active after inspection) also runs before pin check -> 0 contents reads.
    b_busy, _, _, _, r_busy = setup_pair(OLD, F)
    orig_get_ref = b_busy.get_ref
    def flip_active_on_reselect(ref):
        sha = orig_get_ref(ref)
        if b_busy.reads == 2:
            b_busy.active = True
        return sha
    b_busy.get_ref = flip_active_on_reselect
    assert r_busy(apply=True)["state"] == "deployment_in_progress"
    assert b_busy.contents_reads == []

    # Report-only skip makes 0 contents reads.
    b, _, _, _, r = setup_pair(OLD, F)
    b.comparisons[f"{OLD}...{B}"] = report_compare(
        files=[{"filename": "docs/operations/problem-register.md", "status": "modified"}]
    )
    assert r(apply=True)["state"] == "report_only_no_deploy"
    assert b.contents_reads == []


def test_pin_parsers_match_live_workflow_and_compensate_script_and_ignore_block_scalars():
    root = Path(__file__).resolve().parents[1]
    workflow_text = (root / DEPLOY_WORKFLOW_PATH).read_text(encoding="utf-8")
    compensate_text = (root / COMPENSATE_SCRIPT_PATH).read_text(encoding="utf-8")

    workflow_pins = parse_workflow_lease_controller_pins(workflow_text)
    compensate_pin = parse_compensate_lease_controller_pin(compensate_text)

    # Cross-check against full YAML parse of the live workflow's single top-level env definition.
    parsed = yaml.safe_load(workflow_text)
    single_pin = parsed["env"]["DEV_LEASE_CONTROLLER_SHA"]
    yaml_refs = [
        step["with"]["ref"]
        for job in parsed["jobs"].values()
        for step in (job.get("steps") or [])
        if isinstance(step, dict) and step.get("name") == LEASE_CONTROLLER_CHECKOUT_STEP
    ]
    assert len(workflow_pins) == 3
    assert yaml_refs == ["${{ env.DEV_LEASE_CONTROLLER_SHA }}"] * 3
    assert workflow_pins == [single_pin] * 3
    # Live payload script carries no hardcoded PINNED_LEASE_CONTROLLER_SHA.
    assert compensate_pin is None

    # Block scalars (`run: |`) cannot spoof top-level env or a Checkout pinned lease controller step,
    # and quoted/commented refs and legacy shell assignments parse cleanly.
    tricky_workflow = (
        "env:\n"
        f"  DEV_LEASE_CONTROLLER_SHA: '{PIN_0995}' # single source\n"
        "jobs:\n"
        "  a:\n"
        "    steps:\n"
        "      - name: Script containing decoy\n"
        "        run: |\n"
        "          cat <<'EOF'\n"
        "          env:\n"
        f"            DEV_LEASE_CONTROLLER_SHA: {PIN_A4B0}\n"
        "          - name: Checkout pinned lease controller\n"
        "            with:\n"
        f"              ref: {PIN_A4B0}\n"
        "          EOF\n"
        "      - name: \"Checkout pinned lease controller\" # real step\n"
        "        uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5\n"
        "        with:\n"
        "          ref: '${{ env.DEV_LEASE_CONTROLLER_SHA }}' # pinned trust root\n"
    )
    assert parse_workflow_lease_controller_pins(tricky_workflow) == [PIN_0995]
    tricky_compensate = (
        "#!/usr/bin/env bash\n"
        f"# PINNED_LEASE_CONTROLLER_SHA=\"{PIN_A4B0}\"\n"
        f"PINNED_LEASE_CONTROLLER_SHA='{PIN_0995}' # legacy trust root\n"
    )
    assert parse_compensate_lease_controller_pin(tricky_compensate) == PIN_0995
    assert parse_compensate_lease_controller_pin(
        f"#!/usr/bin/env bash\n# PINNED_LEASE_CONTROLLER_SHA=\"{PIN_A4B0}\"\n"
    ) is None


def test_pin_hold_preserves_frontend_gate_skips(tmp_path, monkeypatch):
    # A skipped frontend commit plus a backend pin mismatch keeps the skip line alongside
    # the pin hold line and dispatches nothing.
    backend, frontend, _, _, run = setup_pair(OLD, OLD)
    f_bad, f_good = "e" * 40, "d" * 40
    frontend.sha = f_bad
    frontend.extra_ci = [(0, f_good, "success")]  # older than tip f_bad (id=1)
    frontend.gate = [(10, f_bad, "completed", "failure"), (9, f_good, "completed", "success")]
    frontend.comparisons[f"{f_good}...{f_bad}"] = ahead()
    frontend.comparisons[f"{OLD}...{f_good}"] = ahead()
    backend.contents[(DEPLOY_WORKFLOW_PATH, B)] = _workflow_with_pins(PIN_0995, PIN_0995, PIN_0995)
    backend.contents[(COMPENSATE_SCRIPT_PATH, B)] = _compensate_with_pin(PIN_A4B0)

    result = run(apply=True)
    assert result["state"] == "held_lease_controller_pin_mismatch"
    assert result["frontend_sha"] == f_good
    assert result["frontend_gate_skips"][0]["frontend_sha"] == f_bad
    assert not backend.dispatches
    text = summary_lines(result)
    assert "frontend gate skip" in text
    assert "lease controller pin mismatch" in text
    assert "this is not a broken trigger" in text

    # main() writes the held state + one-line summary and exits 0 (not a broken trigger).
    summary_file = tmp_path / "step-summary.md"
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    monkeypatch.delenv("DEV_DEPLOY_QUIET_WINDOWS", raising=False)
    monkeypatch.setattr(_selector, "reconcile", lambda *a, **kw: dict(result))
    monkeypatch.setattr(sys, "argv", ["auto_deploy_dev_pair.py", "--fe-url", "https://fe.test",
                                      "--bff-url", "https://bff.test", "--apply"])
    assert _selector.main() == 0
    written = summary_file.read_text(encoding="utf-8")
    assert "- state: held_lease_controller_pin_mismatch\n" in written
    assert "release is held until a green backend carries the workflow pin" in written
    assert "this is not a broken trigger" in written
