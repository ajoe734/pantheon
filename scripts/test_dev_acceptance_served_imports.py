"""Offline served-source regression for Persona Day 49120881650 (real entry points, no hosted I/O)."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_acceptance_stage as stage  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CALLERS = ("persona-pool-refill", "discovery-pipeline", "paper-risk-journey", "persona-risk-profile-change")
CARD = "services/source_ingestion/hypothesis_card.py"
POLICY = "services/capital/risk_policy.py"
IMPORTS = {
    "services/__init__.py", CARD, POLICY, "services/capital/__init__.py",
    "services/governance/__init__.py", "services/governance/write_authority.py",
    "services/governance/paper_approval_scope.py",
}


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "dev")
    git(repo, "remote", "add", "origin", repo.as_uri())
    for path in [*IMPORTS, "acceptance/state_probes.json", "acceptance/persona_pool_refill_day.py",
                 "acceptance/discovery_pipeline_day.py", "acceptance/probes/paper-risk-policy-binding",
                 *("acceptance/probes/" + name for name in CALLERS)]:
        (repo / path).parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(ROOT / path, repo / path)
    (repo / "services/unrelated.py").write_text("raise AssertionError('unrelated')\n")
    (repo / "services/source_ingestion/__init__.py").write_text("raise AssertionError('scheduler stack')\n")
    return repo


def commit_pair(repo):
    git(repo, "add", "--", "acceptance", "services")
    git(repo, "commit", "-qm", "served")
    served = git(repo, "rev-parse", "HEAD")
    # A different checkout contains all imports, including any missing from served.
    for path in [*IMPORTS, "acceptance/__init__.py", "sitecustomize.py"]:
        target = repo / path
        target.unlink(missing_ok=True)
        target.write_text("raise SystemExit('checkout leaked')\n")
    git(repo, "add", "--", "acceptance", "services", "sitecustomize.py")
    git(repo, "commit", "-qm", "different checkout")
    return served


def run(repo, served, dest, *, runner=stage._run, env=None, source_runner=stage._run):
    return stage.run_state(
        state_probes=[], fe_url="https://fe.invalid", bff_url="https://bff.invalid",
        base_env={"PATH": os.defpath, "PYTHONPATH": str(repo), **(env or {})}, runner=runner,
        fetch=lambda _: {"bffCommit": served, "source_commit_sha": served, "frontendSha": "a" * 40},
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=dest, runner=source_runner),
    )


def test_four_entry_points_use_only_served_files(repo, tmp_path):
    served = commit_pair(repo)
    fetches = []

    def record(argv, env, timeout):
        if "fetch" in argv:
            fetches.append(argv)
        return stage._run(argv, env, timeout)

    outcome = run(repo, served, tmp_path, source_runner=record)
    assert outcome["probeRevision"] == served and outcome["probeSource"] == "served-revision"
    assert len(fetches) == 1 and "--depth=1000" in fetches[0]
    tree = tmp_path / "tree"
    assert {str(p.relative_to(tree)) for p in (tree / "services").rglob("*") if p.is_file()} == IMPORTS
    for name in IMPORTS:
        assert (tree / name).read_bytes() == (ROOT / name).read_bytes()
    results = outcome["results"][1:]
    assert {p["id"] for p in results} == {"probe:" + name for name in CALLERS}
    for p in results:
        assert (p["status"], p["exit_code"]) == ("skipped", 77), p
        assert p["detail"].startswith("skipped:")


# Replace only HTTP inside each fresh interpreter. Empty reads should reach the actual
# domain verdict, not fail at import, configuration, authentication or network access.
OFFLINE_HTTP = """
import io, json, os, runpy, sys, urllib.request
from urllib.parse import urlsplit
log_path = os.environ.get('FIXTURE_REQUEST_LOG')
def read(req, **_):
    path = urlsplit(req.full_url).path
    method = req.get_method()
    if log_path:
        with open(log_path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps([method, path]) + '\\n')
    result = {
        '/bff/auth/dev-login': {'access_token': 'offline'},
        '/deployment.json': {'bffCommit': os.environ['ACCEPTANCE_BACKEND_SHA'],
                             'frontendSha': os.environ['ACCEPTANCE_FRONTEND_SHA'],
                             'deployedAt': '2026-01-01T00:00:00Z'},
        '/bff/version': {'source_commit_sha': os.environ['ACCEPTANCE_BACKEND_SHA']},
        '/api/v1/runtime-bindings': [],
        '/api/v1/approval-decisions': [],
        **json.loads(os.environ.get('FIXTURE_RESPONSES', '{}')),
    }.get(path, {})
    return io.BytesIO(json.dumps(result).encode())
urllib.request.urlopen = read
runpy.run_path(sys.argv[1], run_name='__main__')
"""


def offline(argv, env, timeout):
    return stage._run_probe([*argv[:-1], "-c", OFFLINE_HTTP, argv[-1]], env, timeout)


VIEWER = {"ACCEPTANCE_VIEWER_CLIENT_ID": "fixture", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "unused-fixture",
          "ACCEPTANCE_EXPECTED_PERSONA_IDS": "isolated-paper"}


def test_empty_reads_reach_real_verdicts(repo, tmp_path):
    served = commit_pair(repo)
    outcome = run(repo, served, tmp_path, runner=offline,
                  env={**VIEWER, "ACCEPTANCE_BACKEND_SHA": served, "ACCEPTANCE_FRONTEND_SHA": "a" * 40})
    assert outcome["status"] == "failed"
    assert VIEWER["ACCEPTANCE_EXPECTED_PERSONA_IDS"] not in json.dumps(outcome)
    findings = {
        "probe:discovery-pipeline": "VERDICT failed",
        "probe:persona-pool-refill": "unreadable:surface_missing:ooda_packets",
        "probe:paper-risk-journey": "historical_identity_mismatch",
        "probe:persona-risk-profile-change": "persona_scope_invalid",
    }
    for p in outcome["results"][1:]:
        assert (p["status"], p["exit_code"]) == ("failed", 1)
        assert findings.pop(p["id"]) in p["detail"], p
        if p["id"] == "probe:discovery-pipeline":
            assert "external_records:surface_missing:alpha_factory" in p["reasonCodes"]
        if p["id"] == "probe:paper-risk-journey":
            assert "historical_identity_mismatch" in p["reasonCodes"]
    assert not findings


@pytest.mark.parametrize("ids,backend,frontend,reason", [
    ("", "served", "a", None),
    ("  ", "served", "a", None),
    (",", "served", "a", "invalid_isolated_personas"),
    ("p1,p1", "served", "a", "invalid_isolated_personas"),
    ("p1,p2,p3,p4", "served", "a", "invalid_isolated_personas"),
    ("isolated-paper", None, None, "input_pair_missing"),
    ("isolated-paper", "served", None, "input_pair_missing"),
    ("isolated-paper", None, "a", "input_pair_missing"),
    ("isolated-paper", "b", "a", "input_pair_mismatch"),
    ("isolated-paper", "served", "b", "input_pair_mismatch"),
])
def test_no_valid_isolated_target_skips_without_login(repo, tmp_path, ids, backend, frontend, reason):
    served = commit_pair(repo)
    req_log = tmp_path / "requests.jsonl"
    env = {**VIEWER, "ACCEPTANCE_EXPECTED_PERSONA_IDS": ids}
    if backend is not None:
        env["ACCEPTANCE_BACKEND_SHA"] = served if backend == "served" else backend * 40
    if frontend is not None:
        env["ACCEPTANCE_FRONTEND_SHA"] = frontend * 40

    def record_offline(argv, probe_env, timeout):
        if Path(argv[-1]).name == "persona-risk-profile-change":
            probe_env = {**probe_env, "FIXTURE_REQUEST_LOG": str(req_log)}
        return offline(argv, probe_env, timeout)

    outcome = run(repo, served, tmp_path, runner=record_offline, env=env)
    row, = [r for r in outcome["results"] if r["id"] == stage.PROFILE_PROBE]
    assert (row["status"], row["exit_code"], row.get("reason")) == ("skipped", 77, reason)
    assert "must explicitly name isolated paper acceptance Personas" in row["detail"]
    requests = [json.loads(line) for line in req_log.read_text().splitlines()] if req_log.exists() else []
    assert requests == []


def _profile_fixture(persona_id, *, capital_mode="paper", approval_decision="approved"):
    from acceptance.test_paper_risk_policy_binding import evidence

    payload = evidence()
    persona = payload["/bff/personas/fixture-persona"]["data"]
    pool_id = f"pool-{persona_id}"
    approval_id = f"approval-{persona_id}"
    persona.update(
        id=persona_id,
        capitalMode=capital_mode,
        legacyPaperCapitalPoolId=pool_id,
        risk="low",
        riskPolicyChange={
            "requestedRisk": "low",
            "effectiveRisk": "low",
            "status": "effective",
            "policyVersion": "fixture-v1",
            "approvalId": approval_id,
        },
    )
    pool = payload["/bff/capital-pools/fixture-pool"]["data"]
    pool.update(pool_id=pool_id, single_runtime_enforced=True)
    pool["metadata"].update(
        persona_id=persona_id,
        execution_context="paper",
        requested_risk_profile="low",
        risk_profile_change={
            "requested_profile": "low",
            "request_id": f"req-{persona_id}",
            "requested_by": "fixture-operator",
            "revision": 1,
        },
    )
    approval = payload["/api/v1/approval-decisions"]["data"][0]
    approval.update(
        decision_id=approval_id,
        target_id=pool_id,
        decision=approval_decision,
        expires_at="2099-12-31T00:00:00Z",
    )
    approval["metadata"]["subject"]["pool_id"] = pool_id
    return persona, pool, approval


@pytest.mark.parametrize("case,capital_mode,approval_decision,expected_status,expected_exit,expected_code", [
    ("passed", "paper", "approved", "passed", 0, None),
    ("unverified_receipt", "paper", "rejected", "failed", 1, "effective_tier_or_approval_not_verified"),
    ("live_account", "live", "approved", "failed", 1, "persona_scope_invalid"),
])
def test_isolated_profile_served_inputs_are_scoped_redacted_and_read_only(
    repo, tmp_path, case, capital_mode, approval_decision, expected_status, expected_exit, expected_code
):
    served = commit_pair(repo)
    persona_ids = ("iso-one", "iso-two")
    responses = {"/api/v1/approval-decisions": {"data": []}}
    for pid in persona_ids:
        persona, pool, approval = _profile_fixture(
            pid, capital_mode=capital_mode, approval_decision=approval_decision
        )
        responses[f"/bff/personas/{pid}"] = {"data": persona}
        responses[f"/bff/capital-pools/{pool['pool_id']}"] = {"data": pool}
        responses["/api/v1/approval-decisions"]["data"].append(approval)
    seen_env = {}
    req_log = tmp_path / "requests.jsonl"

    def record_offline(argv, env, timeout):
        name = Path(argv[-1]).name
        seen_env[name] = dict(env)
        if name == "persona-risk-profile-change":
            env = {
                **env,
                "FIXTURE_RESPONSES": json.dumps(responses),
                "FIXTURE_REQUEST_LOG": str(req_log),
            }
        return offline(argv, env, timeout)

    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe.invalid", bff_url="https://bff.invalid",
        base_env={
            "PATH": os.defpath,
            "PYTHONPATH": str(repo),
            "ACCEPTANCE_VIEWER_CLIENT_ID": "fixture",
            "ACCEPTANCE_VIEWER_CLIENT_SECRET": "unused-fixture",
            "ACCEPTANCE_EXPECTED_PERSONA_IDS": ",".join(persona_ids),
            "ACCEPTANCE_BACKEND_SHA": served,
            "ACCEPTANCE_FRONTEND_SHA": "a" * 40,
        },
        runner=record_offline,
        prepare_owner_inputs=True,
        fetch=lambda _: {"bffCommit": served, "source_commit_sha": served, "frontendSha": "a" * 40},
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path),
    )
    verdict = stage.build_state_verdict(outcome, state={}, run={})
    serialized = json.dumps(verdict)
    for pid in persona_ids:
        assert pid not in serialized
    assert seen_env["persona-risk-profile-change"].get(stage.PERSONA_IDS) == ",".join(persona_ids)
    for other in ("persona-pool-refill", "discovery-pipeline", "paper-risk-journey"):
        assert seen_env[other].get(stage.PERSONA_IDS) is None
        assert "FIXTURE_RESPONSES" not in seen_env[other]
        for pid in persona_ids:
            assert all(pid not in val for val in seen_env[other].values())
    row, = [r for r in verdict["probes"] if r["id"] == stage.PROFILE_PROBE]
    assert (row["status"], row["exit_code"]) == (expected_status, expected_exit), row
    if expected_code is None:
        assert json.loads(row["detail"]) == {"status": "passed", "codes": []}
        assert "reasonCodes" not in row
    else:
        assert expected_code in row["reasonCodes"]
    requests = [tuple(json.loads(line)) for line in req_log.read_text().splitlines()]
    assert requests
    for method, path in requests:
        assert method == "GET" or (method == "POST" and path == "/bff/auth/dev-login"), (method, path)


def test_empty_isolated_profile_input_keeps_prepare_owner_autobinding(repo, tmp_path):
    owner_script = repo / "scripts/acceptance/evolution-research-owner-readback"
    owner_script.parent.mkdir(parents=True, exist_ok=True)
    owner_script.write_text(
        "#!/usr/bin/env python3\n"
        "# acceptance-owner: EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104\n"
        "print('owner-stub')\n",
        encoding="utf-8",
    )
    owner_script.chmod(0o755)
    git(repo, "add", "--", "scripts")
    served = commit_pair(repo)
    seen = {}

    def record(argv, env, timeout):
        name = Path(argv[-1]).name
        seen[name] = {
            "persona_ids": env.get(stage.PERSONA_IDS),
            "backend": env.get("ACCEPTANCE_BACKEND_SHA"),
            "frontend": env.get("ACCEPTANCE_FRONTEND_SHA"),
        }
        if name == "persona-risk-profile-change":
            return offline(argv, env, timeout)
        return 77, "skipped: stub"

    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe.invalid", bff_url="https://bff.invalid",
        base_env={
            "PATH": os.defpath,
            "PYTHONPATH": str(repo),
            "ACCEPTANCE_VIEWER_CLIENT_ID": "fixture",
            "ACCEPTANCE_VIEWER_CLIENT_SECRET": "unused-fixture",
        },
        runner=record,
        prepare_owner_inputs=True,
        fetch=lambda _: {"bffCommit": served, "source_commit_sha": served, "frontendSha": "a" * 40},
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path),
    )
    by_id = {r["id"]: r for r in outcome["results"]}
    profile_row = by_id[stage.PROFILE_PROBE]
    assert (profile_row["status"], profile_row["exit_code"], profile_row.get("reason")) == ("skipped", 77, None)
    assert seen["persona-risk-profile-change"]["persona_ids"] is None
    assert seen["evolution-research-owner-readback"]["backend"] == served
    assert seen["evolution-research-owner-readback"]["frontend"] == "a" * 40
    assert by_id[stage.OWNER_PROBE]["reason"] == "owner_capture_unconfigured"


@pytest.mark.parametrize(
    "case,event_name,ref,bff_sha,fe_sha,expected_status,expected_exit,expected_reason",
    [
        ("matched_dev_dispatch", "workflow_dispatch", "refs/heads/dev", "served", "a", "passed", 0, None),
        ("mismatched_bff_sha", "workflow_dispatch", "refs/heads/dev", "b", "a", "skipped", 77, "input_pair_mismatch"),
        ("mismatched_fe_sha", "workflow_dispatch", "refs/heads/dev", "served", "b", "skipped", 77, "input_pair_mismatch"),
        ("missing_sha", "workflow_dispatch", "refs/heads/dev", "served", "", "skipped", 77, "input_pair_missing"),
        ("non_dev_ref", "workflow_dispatch", "refs/heads/task/other", "served", "a", "skipped", 77, None),
        ("workflow_run", "workflow_run", "refs/heads/dev", "served", "a", "skipped", 77, None),
        ("schedule", "schedule", "refs/heads/dev", "served", "a", "skipped", 77, None),
    ],
)
def test_workflow_state_step_strips_event_path_and_scopes_isolated_inputs_to_served_target(
    repo, tmp_path, case, event_name, ref, bff_sha, fe_sha, expected_status, expected_exit, expected_reason
):
    import yaml

    owner_script = repo / "scripts/acceptance/evolution-research-owner-readback"
    owner_script.parent.mkdir(parents=True, exist_ok=True)
    owner_script.write_text(
        "#!/usr/bin/env python3\n"
        "# acceptance-owner: EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104\n"
        "print('owner-stub')\n",
        encoding="utf-8",
    )
    owner_script.chmod(0o755)
    git(repo, "add", "--", "scripts")
    served = commit_pair(repo)

    workflow = yaml.safe_load((ROOT / ".github/workflows/dev-state-probes-acceptance.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["state-probes"]["steps"] if s.get("id") == "state")
    ws = tmp_path / "ws"
    (ws / "scripts").mkdir(parents=True)
    stage_env_file = tmp_path / "stage_env.json"
    (ws / "scripts" / "dev_acceptance_stage.py").write_text(
        "import json, os\n"
        f"open({str(stage_env_file)!r}, 'w', encoding='utf-8').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    event_file = tmp_path / "event.json"
    bff_input = served if bff_sha == "served" else (bff_sha * 40 if bff_sha else "")
    fe_input = fe_sha * 40 if fe_sha else ""
    event_file.write_text(
        json.dumps({
            "inputs": {
                "isolated_persona_ids": "iso-e2e",
                "expected_bff_sha": bff_input,
                "expected_fe_sha": fe_input,
            }
        }),
        encoding="utf-8",
    )
    bash_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_RUN_ID": "1",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKSPACE": str(ws),
        "GITHUB_EVENT_NAME": event_name,
        "GITHUB_REF": ref,
        "GITHUB_EVENT_PATH": str(event_file),
        "DEV_FE_URL": "https://fe.invalid",
        "DEV_BFF_URL": "https://bff.invalid",
        "STATE_VERDICT_FILE": str(tmp_path / "verdict.json"),
    }
    done = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-uo", "pipefail", "-c", step["run"]],
        cwd=ws, env=bash_env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    stage_env = json.loads(stage_env_file.read_text(encoding="utf-8"))
    assert "GITHUB_EVENT_PATH" not in stage_env, case
    assert all(str(event_file) not in val for val in stage_env.values()), case

    seen_env = {}
    req_log = tmp_path / "requests.jsonl"
    responses = {}
    if case == "matched_dev_dispatch":
        persona, pool, approval = _profile_fixture("iso-e2e")
        responses = {
            "/bff/personas/iso-e2e": {"data": persona},
            f"/bff/capital-pools/{pool['pool_id']}": {"data": pool},
            "/api/v1/approval-decisions": {"data": [approval]},
        }

    def record(argv, env, timeout):
        name = Path(argv[-1]).name
        seen_env[name] = dict(env)
        if name == "persona-risk-profile-change":
            env = {**env, "FIXTURE_REQUEST_LOG": str(req_log)}
            if responses:
                env["FIXTURE_RESPONSES"] = json.dumps(responses)
            return offline(argv, env, timeout)
        return 77, "skipped: stub"

    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe.invalid", bff_url="https://bff.invalid",
        base_env={
            **stage_env,
            "PATH": os.defpath,
            "PYTHONPATH": str(repo),
            "ACCEPTANCE_VIEWER_CLIENT_ID": "fixture",
            "ACCEPTANCE_VIEWER_CLIENT_SECRET": "unused-fixture",
        },
        runner=record,
        prepare_owner_inputs=True,
        fetch=lambda _: {"bffCommit": served, "source_commit_sha": served, "frontendSha": "a" * 40},
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path),
    )
    assert set(seen_env) == {"evolution-research-owner-readback", *CALLERS}, case
    for name, env in seen_env.items():
        assert "GITHUB_EVENT_PATH" not in env, (case, name)
        assert all(str(event_file) not in val for val in env.values()), (case, name)

    profile_row, = [r for r in outcome["results"] if r["id"] == stage.PROFILE_PROBE]
    assert (profile_row["status"], profile_row["exit_code"], profile_row.get("reason")) == (
        expected_status, expected_exit, expected_reason
    ), (case, profile_row)
    requests = [tuple(json.loads(line)) for line in req_log.read_text().splitlines()] if req_log.exists() else []
    if case == "matched_dev_dispatch":
        assert seen_env["persona-risk-profile-change"].get(stage.PERSONA_IDS) == "iso-e2e"
        for name, env in seen_env.items():
            if name != "persona-risk-profile-change":
                assert env.get(stage.PERSONA_IDS) is None, name
                assert all("iso-e2e" not in val for val in env.values()), name
        verdict = stage.build_state_verdict(outcome, state={}, run={})
        assert "iso-e2e" not in json.dumps(verdict)
        assert requests
        for method, path in requests:
            assert method == "GET" or (method == "POST" and path == "/bff/auth/dev-login"), (method, path)
    else:
        for name, env in seen_env.items():
            assert env.get(stage.PERSONA_IDS) is None, (case, name)
            assert all("iso-e2e" not in val for val in env.values()), (case, name)
        assert requests == [], (case, requests)


def test_refill_alone_passes_with_running_member_and_no_risk_modules(repo, tmp_path):
    from acceptance.test_persona_pool_refill_day import bindings_body, body, candidate_cycles

    for name in CALLERS:
        if name != "persona-pool-refill":
            (repo / "acceptance/probes" / name).unlink()
    for path in IMPORTS - {"services/__init__.py", CARD}:
        (repo / path).unlink()
    packets, history = candidate_cycles()
    responses = {
        "/bff/ooda/packets": body(packets),
        "/bff/personas/p1/strategy-pool/publish-history": history,
        "/api/v1/runtime-bindings": bindings_body([{
            "runtime_id": "rt-1", "status": "active", "artifact_id": "env-1", "artifact_version": "v7",
            "capital_pool_id": "cp-1", "deployment_mode": "paper",
        }]),
    }
    outcome = run(repo, commit_pair(repo), tmp_path, runner=offline,
                  env={**VIEWER, "FIXTURE_RESPONSES": json.dumps(responses)})
    _, result = outcome["results"]
    assert result["id"] == "probe:persona-pool-refill"
    assert (result["status"], result["exit_code"]) == ("passed", 0), result
    assert "member_running_in_published_envelope" in result["detail"]


@pytest.mark.parametrize("missing", sorted(IMPORTS))
def test_missing_served_dependency_cannot_fall_back_to_checkout(repo, tmp_path, missing):
    (repo / missing).unlink()
    outcome = run(repo, commit_pair(repo), tmp_path)
    assert outcome["status"] == "pending" and outcome["reason"] == "probe_source_unavailable"
    assert missing in outcome["detail"] and outcome["results"] == []


@pytest.mark.parametrize("bad", ["symlink", "directory", "oversized", "export-ignore"])
def test_reject_unsafe_or_omitted_blob(repo, tmp_path, bad):
    path = repo / POLICY
    if bad == "symlink":
        path.unlink()
        path.symlink_to(ROOT / POLICY)
    elif bad == "directory":
        path.unlink()
        path.mkdir()
        (path / "unexpected.py").touch()
    elif bad == "oversized":
        path.write_bytes(b"x" * stage.MAX_PROBE_SERVICE_BYTES)
    else:
        (repo / "services/.gitattributes").write_text("capital/risk_policy.py export-ignore\n")
    git(repo, "add", "--", "acceptance", "services")
    git(repo, "commit", "-qm", "invalid served")
    served = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "--allow-empty", "-qm", "checkout")
    with pytest.raises(stage.ProbeSourceUnavailable, match="risk_policy.py|byte limit"):
        stage.materialize_probe_source(served, repo=repo, dest=tmp_path)
    if bad != "export-ignore":
        assert not (tmp_path / "source.tar").exists()
