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
def read(req, **_):
    result = {
        '/bff/auth/dev-login': {'access_token': 'offline'},
        '/deployment.json': {'bffCommit': os.environ['ACCEPTANCE_BACKEND_SHA'],
                             'frontendSha': os.environ['ACCEPTANCE_FRONTEND_SHA'],
                             'deployedAt': '2026-01-01T00:00:00Z'},
        '/bff/version': {'source_commit_sha': os.environ['ACCEPTANCE_BACKEND_SHA']},
        '/api/v1/runtime-bindings': [],
        '/api/v1/approval-decisions': [],
        **json.loads(os.environ.get('FIXTURE_RESPONSES', '{}')),
    }.get(urlsplit(req.full_url).path, {})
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


@pytest.mark.parametrize("ids,frontend,reason", [
    ("", "a", None), ("  ", "a", None), (",", "a", "invalid_isolated_personas"),
    ("p1,p1", "a", "invalid_isolated_personas"), ("p1,p2,p3,p4", "a", "invalid_isolated_personas"),
    ("isolated-paper", "b", "input_pair_mismatch"),
])
def test_no_valid_isolated_target_skips_without_login(repo, tmp_path, ids, frontend, reason):
    served = commit_pair(repo)
    env = {**VIEWER, "ACCEPTANCE_BACKEND_SHA": served, "ACCEPTANCE_FRONTEND_SHA": frontend * 40,
           "ACCEPTANCE_EXPECTED_PERSONA_IDS": ids}
    outcome = run(repo, served, tmp_path, runner=offline, env=env)
    row, = [r for r in outcome["results"] if r["id"] == stage.PROFILE_PROBE]
    assert (row["status"], row["exit_code"], row.get("reason")) == ("skipped", 77, reason)
    assert "must explicitly name isolated paper acceptance Personas" in row["detail"]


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
