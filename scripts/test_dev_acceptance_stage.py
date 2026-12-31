import contextlib
import functools
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import traceback
import warnings
from pathlib import Path

import pytest

from scripts.test_evolution_research_owner_readback import served as owner_server  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev_acceptance_stage as stage  # noqa: E402

SHA_A, SHA_B = "a" * 40, "b" * 40
IDENT = {"backend_sha": SHA_A, "frontend_sha": SHA_B, "fe_url": "https://fe", "bff_url": "https://bff"}
OK = lambda **_: {"status": "passed", "detail": ""}  # noqa: E731


def probe(directory, name, body, mode=0o755):
    path = directory / name
    path.write_text(body)
    path.chmod(mode)
    return path


def test_discover_probes_rules(tmp_path):
    probe(tmp_path, "a", "#!/bin/sh\n# acceptance-owner: TASK-1\n")
    probe(tmp_path, "noexec", "#!/bin/sh\n", mode=0o644)
    probe(tmp_path, ".hidden", "x")
    probe(tmp_path, "notes.md", "x")
    (tmp_path / "sub").mkdir()
    found = {p["id"]: p for p in stage.discover_probes(tmp_path)}
    assert set(found) == {"probe:a", "probe:noexec"}
    assert found["probe:a"]["owner"] == "TASK-1" and found["probe:a"]["executable"]
    assert not found["probe:noexec"]["executable"] and found["probe:noexec"]["owner"] is None
    assert stage.discover_probes(tmp_path / "missing") == []


def test_real_probe_exit_codes_and_verdict(tmp_path):
    for name, code in (("ok", 0), ("skip", 77), ("bad", 3)):
        probe(tmp_path, name, f"#!/bin/sh\n# acceptance-owner: OWN-{name}\necho out-{name}\nexit {code}\n")
    probe(tmp_path, "noowner", "#!/bin/sh\nexit 0\n")
    results = stage.run_stage(probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=dict(os.environ), identity_fn=OK)
    by_id = {r["id"]: r for r in results}
    assert by_id["probe:ok"]["status"] == "passed"
    assert by_id["probe:skip"]["status"] == "skipped"
    assert by_id["probe:bad"]["status"] == "failed" and "out-bad" in by_id["probe:bad"]["detail"]
    assert by_id["probe:noowner"]["status"] == "failed"
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=IDENT, run={})
    assert verdict["acceptance"] == "failed"
    assert {(f["id"], f["owner"]) for f in verdict["failed"]} == {("probe:bad", "OWN-bad"), ("probe:noowner", "UNDECLARED")}


def test_probe_receives_pair_environment(tmp_path):
    probe(tmp_path, "env", "#!/bin/sh\n# acceptance-owner: OWN\n[ \"$ACCEPTANCE_BACKEND_SHA\" = " + SHA_A + " ] && [ \"$ACCEPTANCE_BFF_URL\" = https://bff ]\n")
    results = stage.run_stage(probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=dict(os.environ), identity_fn=OK)
    assert results[-1]["status"] == "passed"


def test_identity_check_detects_drift_and_unreachable():
    good = {"https://fe/deployment.json": {"deploymentState": "accepted", "bffCommit": SHA_A, "frontendSha": SHA_B},
            "https://bff/bff/version": {"source_commit_sha": SHA_A}}
    ok = stage.identity_check(fe_url="https://fe", bff_url="https://bff", backend_sha=SHA_A, frontend_sha=SHA_B,
                              fetch=good.__getitem__)
    assert ok["status"] == "passed"
    bad = {**good, "https://bff/bff/version": {"source_commit_sha": SHA_B}}
    assert stage.identity_check(fe_url="https://fe", bff_url="https://bff", backend_sha=SHA_A, frontend_sha=SHA_B,
                                fetch=bad.__getitem__)["status"] == "failed"

    def boom(**_):
        raise OSError("down")
    res = stage.run_stage(probes=[], identity=IDENT, base_env={}, identity_fn=boom)
    assert res[0]["status"] == "failed" and "down" in res[0]["detail"]


def test_cli_never_fails_and_bounds_growth(tmp_path, monkeypatch):
    out = tmp_path / "v.json"
    monkeypatch.setattr(stage, "identity_check", OK)
    argv = ["run", "--probes-dir", str(tmp_path / "none"), "--backend-sha", SHA_A,
            "--frontend-sha", SHA_B, "--fe-url", "https://fe", "--bff-url", "https://bff", "--verdict-out", str(out)]
    assert stage.main(argv) == 0
    assert json.loads(out.read_text())["schemaVersion"] == stage.SCHEMA
    assert stage.main(argv) == 0
    assert out.read_text().count("schemaVersion") == 1  # replaced, not appended


def test_detail_is_truncated_and_checks_capped(tmp_path):
    big = stage._result({"id": "c", "kind": "check", "owner": "O"}, "failed", detail="x" * 10000)
    assert len(big["detail"]) == stage.DETAIL_LIMIT
    probes = [{"id": f"probe:{i}", "kind": "probe", "path": tmp_path / "p", "owner": "O", "executable": True}
              for i in range(300)]
    res = stage.run_stage(probes=probes, identity=IDENT, base_env={},
                          runner=lambda *a: (0, ""), identity_fn=OK)
    assert len(res) == stage.MAX_CHECKS


def test_probe_directory_holds_only_owned_executable_probes():
    root = Path(__file__).resolve().parent.parent / "acceptance"
    assert stage.discover_probes(root / "probes") == [] or all(p["owner"] and p["executable"] for p in stage.discover_probes(root / "probes"))


def test_readme_example_probe_satisfies_contract(tmp_path):
    readme = (Path(__file__).resolve().parent.parent / "acceptance" / "README.md").read_text()
    body = readme.split("```bash\n", 1)[1].split("```", 1)[0]
    probe(tmp_path, "example", body)
    found = stage.discover_probes(tmp_path)
    assert found[0]["owner"] and found[0]["executable"]


def test_repo_probes_dir_has_no_daily_state_probe():
    repo_probes = Path(__file__).resolve().parent.parent / "acceptance" / "probes"
    assert "probe:persona-day" not in {p["id"] for p in stage.discover_probes(repo_probes)}


REPO_ACCEPTANCE = Path(__file__).resolve().parent.parent / "acceptance"

# Every probe the repository had when it was pinned. Only a state probe may be added without editing this.
PINNED_PROBE_IDS = (
    "probe:case-file-research-demand-evidence",
    "probe:case-file-research-evidence",
    "probe:cockpit-roster-under-concurrent-reads",
    "probe:daily-bars-volume",
    "probe:discovery-pipeline",
    "probe:meeting-action-followthrough",
    "probe:meeting-review-disposition",
    "probe:mgmt-evolution-pages-readable",
    "probe:mgmt-registry-pages-readable",
    "probe:mgmt-strategy-meeting-research-readable",
    "probe:paper-corporate-action-quantity",
    "probe:paper-ledger-carry-across-bindings",
    "probe:paper-ledger-published-positions",
    "probe:paper-parked-decision-superseded",
    "probe:paper-parked-operator-pause",
    "probe:paper-pool-drawdown-ladder",
    "probe:paper-producer-functional",
    "probe:paper-risk-facts-available",
    "probe:paper-risk-journey",
    "probe:paper-risk-policy-binding",
    "probe:persona-member-book-admission",
    "probe:persona-member-book-official-open",
    "probe:persona-pool-member-rules",
    "probe:persona-pool-refill",
    "probe:persona-research-authority-readback",
    "probe:persona-risk-profile-change",
    "probe:persona-tool-capability-request-readback",
    "probe:persona-tool-gap-intake-readback",
    "probe:persona-tool-mcp-registration-readback",
    "probe:persona-tool-profile-revision-readback",
    "probe:source-retention-dry-run",
    "probe:trade-journey-parked-expired",
    "probe:trade-journey-quantity-adjustment",
    "probe:trade-journey-readable",
    "probe:trading-pulse-operator",
)
PINNED_CONTAINER_PROBES = {
    "probe:paper-corporate-action-quantity": "paper-fleet-reconciler",
    "probe:paper-ledger-carry-across-bindings": "paper-fleet-reconciler",
    "probe:paper-ledger-published-positions": "paper-fleet-reconciler",
    "probe:paper-parked-decision-superseded": "paper-signal-producer",
    "probe:paper-parked-operator-pause": "paper-signal-producer",
    "probe:paper-pool-drawdown-ladder": "paper-signal-producer",
    "probe:paper-risk-facts-available": "paper-signal-producer",
    "probe:daily-bars-volume": "persona",
    "probe:source-retention-dry-run": "persona",
    # PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208: hosted-internal persona tool probes.
    "probe:persona-tool-capability-request-readback": "persona",
    "probe:persona-tool-profile-revision-readback": "persona",
    "probe:persona-tool-gap-intake-readback": "persona",
    "probe:persona-tool-mcp-registration-readback": "persona",
    "probe:persona-research-authority-readback": "research-orchestrator-svc",
}


def _new_state_probes(probes, state):
    """``{probe id: compose service}`` of state probes added beyond the pinned ones, each checked for legality.

    An addition missing from ``state`` is a release probe: it is not returned, so the exact comparisons fail.
    """
    import yaml

    services = yaml.safe_load((REPO_ACCEPTANCE.parent / "docker-compose.yml").read_text())["services"]
    added = {}
    for item in probes:
        name = item["id"].removeprefix("probe:")
        if item["id"] in PINNED_PROBE_IDS or name not in state:
            continue
        assert item["executable"] and item["owner"] == state[name]["owner"], item
        assert item["compose_service"] in services, item
        added[item["id"]] = item["compose_service"]
    return added


def _repo_probes():
    return stage.discover_probes(REPO_ACCEPTANCE / "probes"), stage.load_state_probes(REPO_ACCEPTANCE / "state_probes.json")


def test_replay_root_44247825979_daily_probe_failure_does_not_fail_release():
    _assert_release_replay(*_repo_probes())


def _assert_release_replay(probes, state):
    # identity passed; the persona-day daily probe is not a release probe, so it is not run at all.
    repo_root = Path(__file__).resolve().parent.parent
    stripped_env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("ACCEPTANCE_") and k not in {
            "PANTHEON_PERFORMANCE_STATE_ROOT", "PANTHEON_RUNTIME_MANAGER_URL",
            "PANTHEON_TELEMETRY_URL", "PANTHEON_TELEMETRY_API_URL",
            "PANTHEON_TELEMETRY_SERVICE_TOKEN", "SIGNAL_STORE_URL",
            "SOURCE_INGEST_API_URL",
            "PANTHEON_PERSONA_API_URL", "PANTHEON_PERSONA_READ_TOKEN",
            "PANTHEON_GOVERNANCE_API_URL", "PANTHEON_GOVERNANCE_READ_TOKEN",
            "PANTHEON_PROBE_TENANT_ID", "PANTHEON_PROBE_PERSONA_ID",
            "PANTHEON_PROBE_REQUEST_ID",
        }
    }
    container_services_seen = []

    def local_container_transport(remote_command, *, stdin_text, env, timeout):
        container_services_seen.extend(re.findall(r"com\.docker\.compose\.service=([A-Za-z0-9_.-]+)", remote_command))
        done = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=stdin_text, env=stripped_env, cwd=repo_root,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return done.returncode, done.stdout, done.stderr

    results = stage.run_stage(probes=probes, identity=IDENT,
        base_env=stripped_env,
        container_transport=local_container_transport, identity_fn=OK)
    # Feature probes shipped in acceptance/probes skip without viewer credentials (exit 77).
    added = _new_state_probes(probes, state)
    assert [r["id"] for r in results] == ["check:deployed-pair-identity", *sorted([*PINNED_PROBE_IDS, *added])]
    # One transport call per container probe, in probe order, each to its declared service.
    assert container_services_seen == [svc for _, svc in sorted({**PINNED_CONTAINER_PROBES, **added}.items())]
    for item in results:
        if item["id"] in added:  # without container inputs a new state probe skips, never passes
            assert item["status"] == "skipped" and item["exit_code"] == 77, item
    for probe_id in ("probe:cockpit-roster-under-concurrent-reads",
                     "probe:daily-bars-volume",
                     "probe:source-retention-dry-run",
                     "probe:paper-corporate-action-quantity",
                     "probe:paper-ledger-carry-across-bindings",
                     "probe:paper-ledger-published-positions",
                     "probe:paper-parked-decision-superseded", "probe:paper-parked-operator-pause",
                     "probe:paper-pool-drawdown-ladder", "probe:paper-producer-functional",
                     "probe:paper-risk-facts-available", "probe:paper-risk-journey", "probe:paper-risk-policy-binding",
                     "probe:persona-member-book-official-open",
                     "probe:persona-risk-profile-change",
                     "probe:persona-tool-capability-request-readback",
                     "probe:persona-tool-gap-intake-readback",
                     "probe:persona-tool-mcp-registration-readback",
                     "probe:persona-tool-profile-revision-readback",
                     "probe:persona-research-authority-readback",
                     "probe:trade-journey-parked-expired",
                     "probe:trade-journey-quantity-adjustment"):
        risk_probe = next(r for r in results if r["id"] == probe_id)
        assert risk_probe["status"] == "skipped" and risk_probe["exit_code"] == 77
    tcr_probe = next(r for r in results if r["id"] == "probe:persona-tool-capability-request-readback")
    assert tcr_probe["owner"] == "PERSONA-TOOL-P1-A-20261201"
    assert "probe_env_incomplete" in tcr_probe["detail"]
    # PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208: the persona-tool probes now run in their hosted
    # compose container and must skip (never pass) when the container inputs are absent.
    for pid, owner, svc in (
        ("persona-tool-capability-request-readback", "PERSONA-TOOL-P1-A-20261201", "persona"),
        ("persona-tool-profile-revision-readback", "PERSONA-TOOL-P1-B-20261201", "persona"),
        ("persona-tool-gap-intake-readback", "PERSONA-TOOL-DEV-A-20261202", "persona"),
        ("persona-tool-mcp-registration-readback", "PERSONA-TOOL-DEV-B-20261202", "persona"),
        ("persona-research-authority-readback", "PERSONA-TOOL-P2-C-20261201", "research-orchestrator-svc"),
    ):
        item = next(r for r in results if r["id"] == f"probe:{pid}")
        assert item["owner"] == owner and item["status"] == "skipped", item
        assert svc in container_services_seen
    ca_probe = next(r for r in results if r["id"] == "probe:paper-corporate-action-quantity")
    assert ca_probe["owner"] == "PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202"
    ledger_probe = next(r for r in results if r["id"] == "probe:paper-ledger-carry-across-bindings")
    assert ledger_probe["owner"] == "PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202"
    pause_probe = next(r for r in results if r["id"] == "probe:paper-parked-operator-pause")
    assert pause_probe["owner"] == "PAPER-PAUSED-PARKED-RETENTION-20261203"
    assert "paper_account_read_only_inputs_unavailable" in ledger_probe["detail"]
    assert "probe:persona-day" not in {r["id"] for r in results}
    assert stage.verdict_status(results) == "passed"


def test_probe_output_is_redacted_before_verdict(tmp_path):
    secret = "s3cr3t-viewer-value"
    other = "tok-abc-123"
    probe(tmp_path, "leak", "#!/bin/sh\n# acceptance-owner: OWN\necho \"$ACCEPTANCE_VIEWER_CLIENT_SECRET $SOME_TOKEN\"\nexit 3\n")
    env = {**os.environ, "ACCEPTANCE_VIEWER_CLIENT_SECRET": secret, "SOME_TOKEN": other,
           "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer-id"}
    results = stage.run_stage(probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=env, identity_fn=OK)
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=IDENT, run={})
    text = json.dumps(verdict)
    assert secret not in text and other not in text
    assert "[redacted]" in results[-1]["detail"]


def test_redaction_applies_to_custom_runner_output(tmp_path):
    env = {"ACCEPTANCE_VIEWER_CLIENT_SECRET": "abc-secret-9", "X_PASSWORD": "pw-77", "EMPTY_TOKEN": ""}
    runner = lambda argv, e, t: (1, "got abc-secret-9 and pw-77")  # noqa: E731
    probe(tmp_path, "leak", "#!/bin/sh\n# acceptance-owner: OWN-x\nexit 1\n")
    results = stage.run_stage(probes=stage.discover_probes(tmp_path), identity=IDENT, base_env=env,
                              runner=runner, identity_fn=OK)
    assert "abc-secret-9" not in results[-1]["detail"] and "pw-77" not in results[-1]["detail"]


def test_probe_environment_carries_viewer_identity(tmp_path):
    probe(tmp_path, "viewer", "#!/bin/sh\n# acceptance-owner: OWN\n[ \"$ACCEPTANCE_VIEWER_CLIENT_ID\" = vid ] && [ \"$ACCEPTANCE_VIEWER_CLIENT_SECRET\" = vsec ]\n")
    env = {**os.environ, "ACCEPTANCE_VIEWER_CLIENT_ID": "vid", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "vsec"}
    results = stage.run_stage(probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=env, identity_fn=OK)
    assert results[-1]["status"] == "passed"


# --- post-switch management crawl (ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126) ---------------------

VIEWER_ENV = {"PATH": os.environ.get("PATH", ""), "ACCEPTANCE_VIEWER_CLIENT_ID": "pantheon-dev-viewer-v1",
              "ACCEPTANCE_VIEWER_CLIENT_SECRET": "viewer-secret-xyz"}
TOKEN = "hdr.payload-token-123.sig"
CRAWL_IDENT = {**IDENT, "fe_url": "https://app.dev.mvl-cap.tw", "bff_url": "https://api.dev.mvl-cap.tw"}


def _route(path, status="ok", console=(), **extra):
    return {"path": path, "kind": "nav", "status": status, "navError": "", "alias": None,
            "dataCheck": {"pass": status == "ok", "reasons": [] if status == "ok" else ["render_error"]},
            "bffRequests": [{"method": "GET", "url": f"https://api.dev.mvl-cap.tw/bff{path}?page_size=20",
                             "status": 200}],
            "consoleErrors": [{"text": t, "kind": k} for t, k in console],
            "consoleErrorCounts": {k: sum(1 for _, kk in console if kk == k) for _, k in console},
            "mockFindings": [], "detailHonestyViolations": [], **extra}


def _manifest(routes, passed):
    failures = [] if passed else ["No route crashes, is blank, or fails to navigate.", "No render-crash console errors."]
    return {"schemaVersion": 1, "taskId": "MGMT-GAP-006", "routes": routes,
            "result": {"pass": passed, "overall": "pass" if passed else "fail", "failures": failures}}


# Root 45684275970 (BFF b3f93d448 + FE 38e5337d1, verdict `passed` with 12 checks and no crawl):
# /management/evolution-journal rendered the full-page error boundary because #7832 made
# pool_version target.version a number (18 of the first 50 rows).
REPLAY_45684275970 = _manifest([
    _route("/management/cockpit"),
    _route("/management/evolution-journal", status="crash",
           console=[("TypeError: L.target.version.toLowerCase is not a function", "render_crash")]),
    _route("/management/evolution"),
], passed=False)


def _writer(manifest, code=1, record=None):
    def runner(argv, *, env, cwd, deadline):
        if record is not None:
            record.update(argv=argv, env=env, cwd=cwd, deadline=deadline)
        out = Path(argv[argv.index("--out-dir") + 1])
        (out / "management-hosted-acceptance-2026-11-25.json").write_text(json.dumps(manifest))
        return code, f"crawled with {env['BFF_AUTH_TOKEN']}"
    return runner


def _frontend(tmp_path):
    root = tmp_path / "fe"
    (root / "scripts").mkdir(parents=True)
    (root / stage.CRAWL_SCRIPT).write_text("// crawl\n")
    return root


def _crawl(tmp_path, *, runner, prepared="success", identity_passed=True, env=None, minter=None):
    return stage.crawl_check(frontend_dir=_frontend(tmp_path), prepared=prepared, identity=CRAWL_IDENT,
                             identity_passed=identity_passed, base_env=VIEWER_ENV if env is None else env,
                             work_dir=tmp_path / "work", deadline=stage.CRAWL_DEADLINE_SECONDS,
                             minter=minter or (lambda *a: TOKEN), runner=runner)


def _passing_probe_results():
    return [stage._result({"id": "check:deployed-pair-identity", "kind": "check", "owner": stage.SELF_OWNER},
                          "passed"),
            stage._result({"id": "probe:x", "kind": "probe", "owner": "OWN"}, "passed", exit_code=0)]


def test_replay_45684275970_journal_error_boundary_makes_verdict_failed(tmp_path):
    record = {}
    check, artifact = _crawl(tmp_path, runner=_writer(REPLAY_45684275970, record=record))
    assert check["id"] == stage.CRAWL_ID and check["status"] == "failed"
    assert "/management/evolution-journal" in check["detail"]
    assert "L.target.version.toLowerCase is not a function" in check["detail"]
    assert [r["path"] for r in check["failedRoutes"]] == ["/management/evolution-journal"]
    results = _passing_probe_results() + [check]
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=CRAWL_IDENT, run={})
    assert verdict["acceptance"] == "failed"
    assert verdict["failed"][0]["id"] == stage.CRAWL_ID
    assert "/management/evolution-journal" in stage.summary_markdown(verdict, "success")
    # the existing crawl at the deployed frontend commit, viewer token, write CTAs off, stated deadline
    assert record["argv"][:2] == ["node", stage.CRAWL_SCRIPT]
    assert record["env"]["BFF_AUTH_TOKEN"] == TOKEN and record["env"]["PANTHEON_ACCEPT_CLICK_WRITE_CTAS"] == "0"
    assert record["env"]["PANTHEON_FE_BASE_URL"] == "https://app.dev.mvl-cap.tw"
    assert "ACCEPTANCE_VIEWER_CLIENT_SECRET" not in record["env"]
    assert record["deadline"] == stage.CRAWL_DEADLINE_SECONDS == 720
    assert artifact["status"] == "failed" and artifact["routeCount"] == 3


def test_crawl_artifact_and_verdict_carry_no_token_or_body(tmp_path):
    leaky = _manifest([_route("/management/jobs", status="crash",
                              console=[(f"TypeError: x is not a function {TOKEN}", "render_crash")],
                              textSample="SECRET-BODY-TEXT")], passed=False)
    leaky["routes"][0]["bffRequests"].append({"method": "POST", "url": "https://api.dev.mvl-cap.tw/bff/x?q=1"})
    check, artifact = _crawl(tmp_path, runner=_writer(leaky))
    text = json.dumps([check, artifact])
    assert TOKEN not in text and "viewer-secret-xyz" not in text
    assert "SECRET-BODY-TEXT" not in text and "page_size=20" not in text  # no body, no request query
    assert artifact["nonGetRequests"] == ["POST /bff/x"]
    assert set(artifact["routes"][0]) <= {"path", "kind", "status", "dataPass", "problems"}


def test_passed_crawl_keeps_verdict_passed(tmp_path):
    check, artifact = _crawl(tmp_path, runner=_writer(_manifest([_route("/management/cockpit")], True), code=0))
    assert check["status"] == "passed" and artifact["status"] == "passed"
    results = _passing_probe_results() + [check]
    assert stage.verdict_status(results) == "passed"


@pytest.mark.parametrize("kwargs, reason", [
    ({"prepared": "failure"}, "frontend_not_prepared"),
    ({"prepared": ""}, "frontend_not_prepared"),
    ({"identity_passed": False}, "stack_not_verified"),
    ({"env": {"PATH": "/usr/bin"}}, "viewer_credential_missing"),
])
def test_crawl_that_cannot_start_is_skipped_and_never_passed(tmp_path, kwargs, reason):
    calls = []
    check, artifact = _crawl(tmp_path, runner=lambda *a, **k: calls.append(1) or (0, ""), **kwargs)
    assert calls == []  # nothing ran on hosted
    assert check["status"] == "skipped" and check["reason"] == reason and artifact["reason"] == reason
    results = _passing_probe_results() + [check]
    assert stage.verdict_status(results) == "pending"


def test_viewer_login_failure_and_no_report_and_deadline_are_skipped(tmp_path):
    def refuse(*_):
        raise RuntimeError("http_401")
    check, _ = _crawl(tmp_path / "a", runner=lambda *a, **k: (0, ""), minter=refuse)
    assert check["reason"] == "viewer_login_failed" and "http_401" in check["detail"]
    check, _ = _crawl(tmp_path / "b", runner=lambda *a, **k: (2, "Missing @playwright/test"))
    assert check["status"] == "skipped" and check["reason"] == "crawl_no_report"
    check, _ = _crawl(tmp_path / "c", runner=lambda *a, **k: (None, ""))
    assert check["status"] == "skipped" and check["reason"] == "crawl_deadline"
    assert stage.verdict_status(_passing_probe_results() + [check]) == "pending"


def test_failed_probe_with_skipped_crawl_stays_failed():
    results = [stage._result({"id": "probe:bad", "kind": "probe", "owner": "OWN"}, "failed", exit_code=1),
               stage._crawl_result("skipped", reason="crawl_deadline")]
    assert stage.verdict_status(results) == "failed"


def test_deadline_kills_the_whole_crawl_process_group(tmp_path):
    marker = tmp_path / "child.pid"
    script = f"sleep 30 & echo $! > {marker}; wait"
    code, _ = stage.run_crawl_process(["bash", "-c", script], env=dict(os.environ), cwd=tmp_path, deadline=1)
    assert code is None
    pid = int(marker.read_text())
    import time as _time
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        _time.sleep(0.05)
    else:
        pytest.fail("crawl child survived the deadline")


def _identity_ok(monkeypatch):
    original = stage.run_stage
    monkeypatch.setattr(stage, "run_stage", lambda **kw: original(**kw, identity_fn=OK))


def _cli_argv(tmp_path, out, extra):
    return ["run", "--probes-dir", str(tmp_path / "none"),
            "--backend-sha", SHA_A, "--frontend-sha", SHA_B, "--fe-url", "https://app.dev.mvl-cap.tw",
            "--bff-url", "https://api.dev.mvl-cap.tw", "--verdict-out", str(out), *extra]


@pytest.mark.parametrize("case, expected", [("passed", "passed"), ("failed", "failed"), ("skipped", "pending")])
def test_cli_exit_code_is_unchanged_in_all_three_crawl_cases(tmp_path, monkeypatch, case, expected):
    _identity_ok(monkeypatch)
    for key, value in VIEWER_ENV.items():
        monkeypatch.setenv(key, value)
    manifest = REPLAY_45684275970 if case == "failed" else _manifest([_route("/management/cockpit")], True)
    monkeypatch.setattr(stage, "_cross_page_check", lambda *a: stage._result(
        {"id": stage.CROSS_PAGE_ID, "kind": "check", "owner": stage.CROSS_PAGE_OWNER}, "passed"))
    monkeypatch.setattr(stage, "mint_viewer_token", lambda *a, **kw: TOKEN)
    original = stage.crawl_check
    monkeypatch.setattr(stage, "crawl_check", lambda **kw: original(
        **kw, runner=_writer(manifest, code=0 if case == "passed" else 1)))
    out, crawl_out = tmp_path / "v.json", tmp_path / "crawl.json"
    prepared = "failure" if case == "skipped" else "success"
    argv = _cli_argv(tmp_path, out, ["--crawl-frontend-dir", str(_frontend(tmp_path)),
                                     "--crawl-prepared", prepared, "--crawl-out", str(crawl_out)])
    assert stage.main(argv) == 0  # the deploy job result never depends on the crawl
    verdict = json.loads(out.read_text())
    assert verdict["acceptance"] == expected
    assert [c["id"] for c in verdict["checks"]][-1] == stage.CRAWL_ID
    assert json.loads(crawl_out.read_text())["status"] == case
    assert TOKEN not in out.read_text() + crawl_out.read_text()


def test_cli_internal_crawl_error_is_skipped_not_passed(tmp_path, monkeypatch):
    _identity_ok(monkeypatch)

    def boom(**_):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(stage, "crawl_check", boom)
    out = tmp_path / "v.json"
    argv = _cli_argv(tmp_path, out, ["--crawl-frontend-dir", str(tmp_path), "--crawl-prepared", "success",
                                     "--crawl-out", str(tmp_path / "c.json")])
    assert stage.main(argv) == 0
    verdict = json.loads(out.read_text())
    assert verdict["acceptance"] == "pending" and verdict["checks"][-1]["reason"] == "crawl_internal_error"


def test_cross_page_missing_viewer_without_crawl_is_pending(tmp_path, monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", raising=False)
    _identity_ok(monkeypatch)
    out = tmp_path / "v.json"
    assert stage.main(_cli_argv(tmp_path, out, [])) == 0
    verdict = json.loads(out.read_text())
    assert verdict["acceptance"] == "pending"
    assert [c["id"] for c in verdict["checks"]] == ["check:deployed-pair-identity", stage.CROSS_PAGE_ID]
    assert verdict["checks"][-1]["detail"] == "viewer_config_missing"


@pytest.mark.parametrize("mismatch", [False, True])
def test_cross_page_post_switch_http_verdict_never_rolls_back(tmp_path, monkeypatch, capsys, mismatch):
    from scripts.test_probe_management_cross_page_invariants import ENV, TOKEN, PRIVATE, sample, serve

    pages = sample()
    if mismatch:
        pages["exposure"]["data"]["summary"]["currency"] = PRIVATE
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    original = stage.crawl_check
    record = {}
    monkeypatch.setattr(stage, "crawl_check", lambda **kw: original(
        **kw, runner=_writer(_manifest([_route("/management/cockpit")], True), record=record)))
    out, crawl = tmp_path / "verdict.json", tmp_path / "crawl.json"
    with serve(pages) as (url, calls):
        args = _cli_argv(tmp_path, out, ["--crawl-frontend-dir", str(_frontend(tmp_path)),
                                       "--crawl-prepared", "success", "--crawl-out", str(crawl)])
        for flag in ("--fe-url", "--bff-url"):
            args[args.index(flag) + 1] = url
        assert stage.main(args) == 0
        assert [c for c in calls if c[0] != "GET"] == [("POST", "/bff/auth/dev-login")]
    assert record["env"]["BFF_AUTH_TOKEN"] == TOKEN
    verdict = json.loads(out.read_text())
    cross = verdict["checks"][-2]
    assert cross["id"] == stage.CROSS_PAGE_ID and "risk" in cross["endpointSeconds"]
    assert verdict["acceptance"] == cross["status"] == ("failed" if mismatch else "passed")
    assert verdict["checks"][-1]["status"] == "passed"
    assert "deployed: `success`" in summary.read_text()
    if mismatch:
        assert verdict["failed"][0]["id"] == stage.CROSS_PAGE_ID and "pnl" in summary.read_text()
    captured = capsys.readouterr()
    combined = captured.out + captured.err + out.read_text() + summary.read_text() + crawl.read_text()
    assert all(secret not in combined for secret in (TOKEN, PRIVATE, *ENV.values()))


def test_cross_page_identity_failure_prevents_login(monkeypatch):
    check = stage._cross_page_check(IDENT, [{"id": "check:deployed-pair-identity", "status": "failed"}],
                                    lambda *a: pytest.fail("login before identity"))
    assert check["status"] == "skipped" and check["detail"] == "stack_not_verified"


@pytest.mark.parametrize("wrapped", [False, True])
def test_cross_page_stage_login_timeout_before_shared_deadline(tmp_path, monkeypatch, wrapped):
    _identity_ok(monkeypatch)
    for key, value in VIEWER_ENV.items():
        monkeypatch.setenv(key, value)
    timeouts = []

    def timeout_login(request, *, timeout):
        timeouts.append(timeout)
        error = TimeoutError(VIEWER_ENV["ACCEPTANCE_VIEWER_CLIENT_SECRET"])
        if wrapped:
            raise stage.urllib.error.URLError(error)
        raise error

    monkeypatch.setattr(stage.urllib.request, "urlopen", timeout_login)
    out = tmp_path / "v.json"
    assert stage.main(_cli_argv(tmp_path, out, [])) == 0
    assert timeouts == [10]
    cross = json.loads(out.read_text())["checks"][-1]
    assert cross["status"] == "failed" and cross["detail"] == "login.timeout"
    assert VIEWER_ENV["ACCEPTANCE_VIEWER_CLIENT_SECRET"] not in out.read_text()


@pytest.mark.parametrize("payload", [{}, {"access_token": None}])
def test_cross_page_missing_viewer_token_preserves_crawl_error(monkeypatch, payload):
    monkeypatch.setattr(stage.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(json.dumps(payload).encode()))
    with pytest.raises(RuntimeError, match="^no_access_token$"):
        stage.mint_viewer_token(IDENT["bff_url"], "viewer", "secret")


def test_cross_page_warning_alone_has_clean_detail(monkeypatch):
    import probe_management_cross_page_invariants as cross_page
    from scripts.test_probe_management_cross_page_invariants import ENV, sample, serve, simulate_read_times

    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    simulate_read_times(monkeypatch, cross_page, risk=5.1)
    with serve(sample()) as (url, _):
        check = stage._cross_page_check({"bff_url": url}, _passing_probe_results(), stage.mint_viewer_token)
    assert check["status"] == "passed" and check["detail"] == ">5s warning: risk"


# --- failed-read detail (ACCEPTANCE-CRAWL-CARRY-FAILED-READS-20261126) ----------------------------

def _read(path, status=503, counted=True, **extra):
    return {"method": "GET", "path": path, "status": status, "error": None, "elapsedMs": 812.4,
            "pending": False, "reason": "http_status", "honestNotFound": False, "streamRule": None,
            "counted": counted, **extra}


def _data_fail(path, reads, omitted=0):
    return _route(path, status="data_fail", failedReads=reads, failedReadsOmitted=omitted)


def test_failed_reads_are_carried_bounded_per_route_and_run(tmp_path):
    many = [_read(f"/bff/management/r{i}?page=1", counted=False) for i in range(20)] + \
        [_read("/bff/management/jobs/summary?cursor=abc", status=503)]
    routes = [_route("/management/cockpit", failedReads=[], failedReadsOmitted=0)] + \
        [_data_fail(f"/management/p{i}", many, omitted=3) for i in range(12)]
    check, artifact = _crawl(tmp_path, runner=_writer(_manifest(routes, False)))
    failed = artifact["failedRoutes"]
    assert [r["path"] for r in failed] == [f"/management/p{i}" for i in range(12)]  # ok route carries nothing
    assert "failedReads" not in artifact["routes"][0]
    first = failed[0]
    assert len(first["failedReads"]) == stage.FAILED_READ_CAP_PER_ROUTE == 12
    assert first["failedReads"][0] == {"method": "GET", "path": "/bff/management/jobs/summary", "status": 503,
                                       "counted": True, "reason": "http_status", "elapsedMs": 812}
    assert first["failedReadsOmitted"] == 21 - 12 + 3
    assert sum(len(r["failedReads"]) for r in failed) == stage.FAILED_READ_CAP_PER_RUN == 100
    assert failed[-1]["failedReads"] == [] and failed[-1]["failedReadsOmitted"] == 21 + 3
    # the verdict check names the first counted failed read per route
    assert "first failed read GET /bff/management/jobs/summary 503 812ms" in check["detail"]


def test_failed_reads_strip_query_values_and_header_like_fields(tmp_path):
    reads = [_read("/bff/events/stream?token=QUERYSECRET&since=9", status=409, counted=False,
                   streamRule="stream_reconnect", headers={"authorization": "Bearer HDRSECRET"},
                   cookie="sid=COOKIESECRET", body="BODYSECRET", url="https://api/x?k=URLSECRET"),
             _read("https://api.dev.mvl-cap.tw/bff/management/pools?q=QSECRET#frag", status=None,
                   error="net::ERR_CONNECTION_RESET at https://api/x?k=ERRSECRET", reason="network_error"),
             _read("/bff/management/x", status=True, elapsedMs="12", reason="made_up")]
    check, artifact = _crawl(tmp_path, runner=_writer(_manifest([_data_fail("/management/pools", reads)], False)))
    text = json.dumps([check, artifact])
    for secret in ("QUERYSECRET", "HDRSECRET", "COOKIESECRET", "BODYSECRET", "URLSECRET", "QSECRET", "ERRSECRET",
                   "since=", "frag", "streamRule", "authorization"):
        assert secret not in text
    kept = artifact["failedRoutes"][0]["failedReads"]
    assert kept[0] == {"method": "GET", "path": "/bff/management/pools", "status": None, "counted": True,
                       "error": "net::ERR_CONNECTION_RESET", "reason": "network_error", "elapsedMs": 812}
    assert kept[2]["path"] == "/bff/events/stream" and kept[2]["counted"] is False  # counted reads first
    assert kept[1] == {"method": "GET", "path": "/bff/management/x", "status": None, "counted": True,
                       "error": "request_failed"}
    for read in kept:
        assert set(read) <= {"method", "path", "status", "error", "counted", "reason", "elapsedMs"}
    assert "first failed read GET /bff/management/pools net::ERR_CONNECTION_RESET 812ms" in check["detail"]


def test_manifest_without_failed_reads_summarizes_as_before():
    summary = stage.summarize_crawl(REPLAY_45684275970)
    assert summary["failedRoutes"] == [{"path": "/management/evolution-journal", "status": "crash",
                                        "problems": ["crash", "render_crash_console"],
                                        "error": "TypeError: L.target.version.toLowerCase is not a function"}]
    assert all("failedReads" not in r for r in summary["routes"])


# --- pinned transport diagnostics (ACCEPT-CRAWL-TRANSPORT-ERRORS-20261127) ----------------------

def _transport_manifest(passed=False, errors=None):
    # Contract at execute-plans 619891d5e, accept-management-hosted-production.mjs:1103.
    manifest = _manifest([_route("/management/human-inbox")], passed)
    manifest["result"]["failures"] = [] if passed else ["Pinned BFF transport failed."]
    manifest["pinnedTransport"] = {
        "pass": passed,
        "errors": ["GET /bff/management/human-inbox: net::ERR_ABORTED"] if errors is None else errors,
        "terminatedBeforeSend": [],
    }
    return manifest


@pytest.mark.parametrize("passed", [False, True])
def test_pinned_transport_errors_reach_artifact_and_failed_verdict_without_changing_outcome(tmp_path, passed):
    manifest = _transport_manifest(passed)
    check, artifact = _crawl(tmp_path, runner=_writer(manifest, code=0 if passed else 1))
    assert artifact["pinnedTransport"] == {
        "errors": ["GET /bff/management/human-inbox: net::ERR_ABORTED"],
        "terminatedBeforeSendCount": 0,
    }
    expected = "passed" if passed else "failed"
    assert artifact["status"] == check["status"] == expected
    results = _passing_probe_results() + [check]
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=CRAWL_IDENT, run={})
    assert verdict["acceptance"] == expected
    if not passed:
        assert "Pinned BFF transport failed." in verdict["failed"][0]["detail"]
        assert "GET /bff/management/human-inbox: net::ERR_ABORTED" in verdict["failed"][0]["detail"]


def test_pinned_transport_counts_terminated_before_send_without_copying_rows(tmp_path):
    manifest = _transport_manifest(errors=[])
    # Row fields from pinned-browser-bff-bearer.mjs:279; only the count is retained.
    row = {"outcome": "terminated_before_send", "interceptionId": "interception-job.1",
           "networkId": "123.1", "path": "/bff/management/human-inbox", "requestStage": "Request",
           "pausePhase": "active", "phase": "active", "reason": "target_closed_before_continuation"}
    manifest["pinnedTransport"]["terminatedBeforeSend"] = [row, {**row, "networkId": None}]
    check, artifact = _crawl(tmp_path, runner=_writer(manifest))
    assert artifact["pinnedTransport"] == {"errors": [], "terminatedBeforeSendCount": 2}
    assert "interception-job.1" not in json.dumps([check, artifact])


def test_pinned_transport_bounds_errors_redacts_secrets_and_strips_request_query(tmp_path):
    errors = [f"GET /bff/management/human-inbox?token=QUERYSECRET&cursor=9#fragment: net::ERR_ABORTED {TOKEN}",
              "GET /bff/management/human-inbox: net::ERR_ABORTED viewer-secret-xyz",
              "GET /bff/management/human-inbox: net::ERR_ABORTED [REDACTED]"]
    # A short environment secret expands during redaction; the final cap must still hold.
    errors += ["GET /bff/management/human-inbox: " + "z" * 190] * 22
    check, artifact = _crawl(tmp_path, runner=_writer(_transport_manifest(errors=errors)),
                             env={**VIEWER_ENV, "EXTRA_TOKEN": "zz"})
    kept = artifact["pinnedTransport"]["errors"]
    assert len(kept) == 20 and all(len(error) <= 200 for error in kept)
    assert len(kept[3]) == 200
    assert kept[:3] == ["GET /bff/management/human-inbox: net::ERR_ABORTED [redacted]",
                        "GET /bff/management/human-inbox: net::ERR_ABORTED [redacted]",
                        "GET /bff/management/human-inbox: net::ERR_ABORTED [REDACTED]"]
    text = json.dumps([check, artifact])
    for secret in (TOKEN, "viewer-secret-xyz", "QUERYSECRET", "cursor=", "fragment", "?", "zz"):
        assert secret not in text
    assert "; pinned transport errors: " + "; ".join(kept[:3]) in check["detail"]
    assert kept[3] not in check["detail"]  # only the first three errors enter the verdict


def test_pinned_transport_redacts_secrets_that_cross_the_entry_cap(tmp_path):
    prefix = "GET /bff/management/human-inbox: "
    error = prefix + "x" * (195 - len(prefix)) + TOKEN
    check, artifact = _crawl(tmp_path, runner=_writer(_transport_manifest(errors=[error])))
    kept = artifact["pinnedTransport"]["errors"][0]
    assert kept == error[:195] + "[reda"
    assert TOKEN[:5] not in json.dumps([check, artifact])


@pytest.mark.parametrize("passed", [False, True])
def test_manifest_without_pinned_transport_keeps_exact_artifact_and_verdict_shape(tmp_path, passed, monkeypatch):
    monkeypatch.setattr(stage, "_now", lambda: "2026-11-27T00:00:00Z")
    original = stage.crawl_check
    monkeypatch.setattr(stage, "crawl_check", lambda **kw: original(**kw, clock=lambda: 0.0))
    manifest = _manifest([_route("/management/human-inbox")], passed)
    expected = "passed" if passed else "failed"
    code = 0 if passed else 1
    check, artifact = _crawl(tmp_path, runner=_writer(manifest, code=code))
    summary = stage.summarize_crawl(manifest)
    assert set(summary) == {"pass", "overall", "failures", "routeCount", "routes", "failedRoutes", "nonGetRequests"}
    assert artifact == {
        "schemaVersion": stage.CRAWL_SCHEMA, "generatedAt": "2026-11-27T00:00:00Z",
        "deadlineSeconds": 720, "frontendSha": SHA_B, "backendSha": SHA_A,
        "feUrl": CRAWL_IDENT["fe_url"], "bffUrl": CRAWL_IDENT["bff_url"], "script": stage.CRAWL_SCRIPT,
        "identity": "viewer", "readOnly": True, "seconds": 0.0, "exitCode": code,
        "crawlOverall": "pass" if passed else "fail", "crawlFailures": manifest["result"]["failures"],
        "routeCount": 1, "routes": [{"path": "/management/human-inbox", "kind": "nav", "status": "ok", "dataPass": True}],
        "failedRoutes": [], "nonGetRequests": [], "status": expected,
    }
    detail = "1 routes crawled; overall pass" if passed else (
        "no failing route; crawl failures: No route crashes, is blank, or fails to navigate., No render-crash console errors.")
    assert check == {"id": stage.CRAWL_ID, "kind": "check", "owner": stage.CRAWL_OWNER,
                     "status": expected, "exit_code": code, "detail": detail, "seconds": 0.0,
                     "required": True, "failedRoutes": []}


# --- probe:persona-member-book-official-open (MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201) ---------
_OO_PATH = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "persona-member-book-official-open"


def _official_open_probe(shipped=False):
    """Load the probe; scenarios pin MIN_WATERMARK to the recorded 2026-11 sessions they use (the shipped
    2026-12-03 floor is read with shipped=True)."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    loader = SourceFileLoader("persona_member_book_official_open_probe", str(_OO_PATH))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    if not shipped:
        module.MIN_WATERMARK = "2026-11-27"
    return module

def _oo_dt(value):
    from datetime import datetime
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# The recorded hosted journey tj_e6eb7d82: persona-6507750312870d03a241 bought 45 x 2317.TWSE in the
# delayed_simulated paper settlement at the 2026-11-27 official open, 217.5.
_OO_PID = "persona-6507750312870d03a241"
_OO_OTHER = "persona-ee7112a829d38b9135ac"
_OO_REF = "artifact-persona-paper-6507750312870d03a241-v1"
_OO_BUILD = "2026-11-26T13:00:00Z"  # 2026-11-26 21:00 Asia/Taipei


def _oo_book(latest, fills, mismatch=(), unresolved=None):
    """A served member book; ``unresolved`` defaults to the null-open fills without a named reason."""
    if unresolved is None:
        unresolved = [{"symbol": f["symbol"], "event_time": f["fill_time"], "session": f["fill_time"][:10]}
                      for f in fills if not f["filled"] and not f.get("no_official_open_reason")]
    return {"official_open": {"completed": 2, "no_official_open": [], "latest_official_bar": latest,
                              "unresolved": unresolved,
                              "observations": [{"symbol": "2317.TW", "count": len(fills) + 1,
                                                "first_session": "2026-11-26"}]},
            "open_mismatch": list(mismatch), "fills": fills}


def _oo_fill(day, price, filled=True, reason=None, symbol="2317.TW"):
    fill = {"symbol": symbol, "decision_time": "2026-11-26T05:30:00Z", "fill_time": f"{day}T05:30:00Z",
            "price": price, "filled": filled, "reason": None if filled else "no_open_price",
            "decided_exposure": 1.0, "exposure_after": 1.0 if filled else 0.0}
    if reason:
        fill["no_official_open_reason"] = reason
    return fill


def _oo_detail(books, *, lifecycle="paper_running", surfaces=None, members=None, observed_at="fresh"):
    """GET /bff/personas/{id} body: ``books`` is {artifact_ref: book | None (unavailable row)}.
    ``observed_at`` defaults to an hour ago; None omits it."""
    from datetime import datetime, timedelta, timezone
    if observed_at == "fresh":
        observed_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    members = members if members is not None else list(books)
    rows = [{"artifact_ref": ref, "status": "ok" if book is not None else "unavailable",
             "reason": None if book is not None else "member_book_missing_incomplete_or_mismatched", "book": book}
            for ref, book in books.items()]
    if surfaces is None:
        mvb = {"status": "ok" if all(b is not None for b in books.values()) else "unavailable"}
        if observed_at is not None:
            mvb["observed_at"] = observed_at
        surfaces = {"strategy_pool": {"status": "ok"}, "member_virtual_books": mvb}
    return {"meta": {"surfaces": surfaces},
            "data": {"ownerLifecycleState": lifecycle, "strategyPool": {
                "current": {"members": [{"artifact_ref": ref, "stage": "active"} for ref in members]},
                "memberVirtualBooks": rows}}}

def _oo_hosted_bff():
    """The real BFF trade-journey routes serving the recorded hosted projection."""
    from services.control_plane.bff.tests.test_trade_journey_quantity_adjustment import projection
    from services.control_plane.bff.tests.test_trade_journey_readable import HEADERS, Reader, client

    http = client(Reader([projection()]))
    return lambda path: http.get(path, headers=HEADERS).json()


def _oo_fetch(details, journeys=None):
    """``details`` is {persona_id: detail body}; ``journeys`` serves /bff/management/trade-journeys*."""
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/personas?"):
            return {"data": {"items": [{"id": pid, "lifecycle_state": "paper_running"} for pid in details]}}
        if path.startswith("/bff/personas/"):
            return details[path.rsplit("/", 1)[1]]
        assert path.startswith("/bff/management/trade-journeys") and "/timeline" not in path
        if journeys is None:
            return {"data": {"items": []}, "page_info": {"next_page_token": None}, "meta": {"read_state": "formal"}}
        return journeys(path)

    return fetch, seen

def test_official_open_probe_reads_the_settlement_price_from_the_real_bff_journey_detail():
    from services.control_plane.bff import trade_journeys as tj
    from services.control_plane.bff.tests.test_trade_journey_quantity_adjustment import projection

    # The journey timeline DTO strips price/metadata, so it can never prove a settlement price.
    assert not any(k in tj._timeline_event(e) for e in projection().timeline
                   for k in ("price", "metadata", "market_data", "settlement_mode"))
    probe_module = _official_open_probe()
    hosted = _oo_hosted_bff()
    book = _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.5)])
    fetch, seen = _oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, hosted)
    report = probe_module.run(fetch)
    assert report["passed"] is True and report["books_checked"] == 1 and report["failed"] == {}
    assert any(p.startswith("/bff/management/trade-journeys/tj_e6eb7d82") for p in seen)
    assert all(p.startswith("/bff/") for p in seen)
    book["fills"][0]["price"] = 217.0
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, hosted)[0])
    assert report["passed"] is False and report["failed"][_OO_PID] == [
        f"fill_price_not_settlement:{_OO_REF}:2317.TW:2026-11-27:member=217.0:settlement=217.5"]


def test_official_open_probe_compares_a_fill_on_the_latest_official_session_with_the_settlement():
    probe_module = _official_open_probe()
    hosted = _oo_hosted_bff()
    # latest official bar == the settled day 2026-11-27: the fill is on the newest session, still compared.
    book = _oo_book("2026-11-27", [_oo_fill("2026-11-27", 217.5)])
    fetch, seen = _oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, hosted)
    report = probe_module.run(fetch)
    assert report["passed"] is True and report["books_checked"] == 1 and report["failed"] == {}
    assert any(p.startswith("/bff/management/trade-journeys/tj_e6eb7d82") for p in seen)
    book["fills"][0]["price"] = 217.0
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, hosted)[0])
    assert report["passed"] is False and report["failed"][_OO_PID] == [
        f"fill_price_not_settlement:{_OO_REF}:2317.TW:2026-11-27:member=217.0:settlement=217.5"]


def test_official_open_probe_does_not_fail_an_unfilled_latest_session_fill_without_a_reason():
    probe_module = _official_open_probe()
    book = _oo_book("2026-11-27", [_oo_fill("2026-11-27", None, False)], unresolved=[])
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
    assert report["failed"] == {}


def test_official_open_probe_requires_a_completed_open_or_a_named_reason():
    probe_module = _official_open_probe()
    book = _oo_book("2026-12-02", [_oo_fill("2026-12-01", None, False), _oo_fill("2026-12-02", None, False)])
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
    # 12-02 is the latest official bar (not older): its null open is not judged yet; 12-01 is older and
    # unfilled with no named reason, so it fails.
    assert report["passed"] is False and report["failed"][_OO_PID] == [
        f"open_not_completed:{_OO_REF}:2317.TW:2026-12-01:reason=no_open_price"]
    book = _oo_book("2026-12-02", [_oo_fill("2026-12-01", None, False, reason="not_traded"), book["fills"][1]])
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
    assert report["passed"] is True and report["books_checked"] == 1


def test_official_open_probe_reports_open_mismatch_without_failing_on_it():
    probe_module = _official_open_probe()
    book = _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.5)],
                    mismatch=[{"symbol": "2317.TW", "event_time": "2026-11-27T05:30:00Z",
                               "recorded_open": 217.0, "official_open": 217.5}])
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, _oo_hosted_bff())[0])
    assert report["passed"] is True
    assert report["open_mismatch"] == [f"{_OO_REF}:2317.TW:2026-11-27T05:30:00Z:recorded=217.0:official=217.5"]


def test_official_open_probe_fails_every_trading_member_without_a_ready_book():
    probe_module = _official_open_probe()
    good = _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.5)])
    stale = {"fills": [_oo_fill("2026-11-27", None, False)]}  # old null-open fill, no official_open summary
    details = {_OO_PID: _oo_detail({_OO_REF: good}), _OO_OTHER: _oo_detail({"artifact-b": stale})}
    report = probe_module.run(_oo_fetch(details, _oo_hosted_bff())[0])
    assert report["trading_personas"] == 2 and report["personas_read"] == 2
    assert report["passed"] is False and report["skipped"] is False
    assert report["failed"] == {_OO_OTHER: ["official_open_summary_missing:artifact-b"]}
    assert report["results"] == {_OO_PID: "ok", _OO_OTHER: "failed"}

    cases = {
        "unavailable": (_oo_detail({"artifact-b": None}),
                        ["member_virtual_books_unavailable:unavailable",
                         "member_book_unavailable:artifact-b:member_book_missing_incomplete_or_mismatched"]),
        "missing": (_oo_detail({}, members=["artifact-b"]), ["member_book_missing:artifact-b"]),
        "surface": (_oo_detail({}, surfaces={"strategy_pool": {"status": "unavailable", "reason": "owner_http_503"},
                                             "member_virtual_books": {"status": "unavailable",
                                                                      "reason": "current_pool_unavailable"}}),
                    ["strategy_pool_unavailable:owner_http_503",
                     "member_virtual_books_unavailable:current_pool_unavailable"]),
    }
    for name, (detail, expected) in cases.items():
        report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: good}), _OO_OTHER: detail},
                                            _oo_hosted_bff())[0])
        assert report["passed"] is False and report["failed"] == {_OO_OTHER: expected}, name
    # A persona that is not trading is read but never judged.
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: good}),
                                         _OO_OTHER: _oo_detail({"artifact-b": stale}, lifecycle="draft")},
                                        _oo_hosted_bff())[0])
    assert report["passed"] is True and report["trading_personas"] == 1 and report["personas_read"] == 2


def test_official_open_probe_never_proves_equality_from_an_incomplete_settlement_read():
    probe_module = _official_open_probe()
    hosted = _oo_hosted_bff()
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.0)])})}

    def truncated(path):
        body = hosted(path)
        if "/trade-journeys?" in path:
            body["page_info"]["next_page_token"] = "more"
        return body

    def partial(path):
        body = hosted(path)
        if "/trade-journeys/" in path:
            body["data"]["read_state"] = "partial"
        return body

    def conflicting(path):
        body = hosted(path)
        if "/trade-journeys?" in path:
            body["data"]["items"] = body["data"]["items"] * 2
        elif "/trade-journeys/" in path:
            conflicting.calls += 1
            body["data"]["stage_events"]["fill_management"]["price"] = 217.5 + conflicting.calls
        return body
    conflicting.calls = 0

    for journeys, reason in ((truncated, "journey_list_truncated"),
                             (partial, "read_state_partial:tj_e6eb7d82-395e-5d0d-95af-6c3b11db53b2"),
                             (conflicting, "settlement_price_conflict:2026-11-27")):
        report = probe_module.run(_oo_fetch(details, journeys)[0])
        assert report["passed"] is False
        assert report["failed"][_OO_PID] == [f"settlement_unverified:{_OO_REF}:2317.TW:2026-11-27:{reason}"]


def _oo_real_book(tmp_path, first_open, *, named=None):
    """The real MemberVirtualBooks snapshot, served as the BFF memberVirtualBooks book (review P2 repro).

    2330.TW is observed on 2026-11-27 (the book's first observation, which no fill covers) and 2026-11-30;
    the official store has the 2026-11-30 open (2225.0), ``first_open`` for 2026-11-27 (None: not stored
    or, with ``named``, a session without an official open) and its latest bar is 2026-12-02."""
    from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks
    from services.execution.lean_runtime.test_member_virtual_book import _mark, _official_ref, _OfficialOpens

    source = _OfficialOpens()
    books = MemberVirtualBooks(tmp_path / "persona.json", official_open_source=source)
    _mark(books, "2330.TW", "2026-11-27", 2200.0)
    _mark(books, "2330.TW", "2026-11-30", 2230.0)
    source.official("2330.TW", "2026-11-30", 2225.0)
    if first_open is not None:
        source.official("2330.TW", "2026-11-27", first_open)
    elif named:
        source.bars[("2330.TW", "2026-11-27")] = {"no_official_open": named,
                                                  "source_ref": _official_ref("2026-11-27")}
    source.bars[("0050.TW", "2026-12-02")] = {"open": 96.0, "source_ref": _official_ref("2026-12-02", "0050.TW")}
    books.complete_official_opens()
    [book] = books.snapshot()
    assert book["official_open"]["latest_official_bar"] == "2026-12-02"
    return book


def test_official_open_probe_fails_an_older_unresolved_first_observation_of_the_real_snapshot(tmp_path):
    """Review P2 (AC8): next_open_fills omits observation 0, so a null first open older than the latest
    official bar used to pass with books_checked=1.  The snapshot's per-observation coverage now fails it."""
    probe_module = _official_open_probe()
    book = _oo_real_book(tmp_path, None)
    assert [(f["fill_time"][:10], f["filled"], f["price"]) for f in book["fills"]] == [("2026-11-30", True, 2225.0)]
    assert book["official_open"]["unresolved"] == [
        {"symbol": "2330.TW", "event_time": "2026-11-27T05:30:00Z", "session": "2026-11-27"}]
    assert book["official_open"]["observations"] == [
        {"symbol": "2330.TW", "count": 2, "first_session": "2026-11-27"}]
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
    assert report["passed"] is False and report["books_checked"] == 1
    assert report["failed"] == {_OO_PID: [
        f"open_not_completed:{_OO_REF}:2330.TW:2026-11-27:reason=unresolved_null_open"]}
    # A served book without the per-observation coverage never passes either.
    stripped = {**book, "official_open": {k: v for k, v in book["official_open"].items() if k != "unresolved"}}
    report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: stripped})})[0])
    assert report["passed"] is False
    assert report["failed"] == {_OO_PID: [f"official_open_coverage_missing:{_OO_REF}"]}


def test_official_open_probe_passes_a_completed_or_named_first_observation_of_the_real_snapshot(tmp_path):
    probe_module = _official_open_probe()
    for book in (_oo_real_book(tmp_path / "completed", 2190.0),
                 _oo_real_book(tmp_path / "named", None, named="not_traded")):
        assert book["official_open"]["unresolved"] == []
        report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
        assert report["passed"] is True and report["failed"] == {} and report["books_checked"] == 1


def _oo_main(monkeypatch, capsys, probe_module, details, *, journeys=None):
    """Run probe_module.main() with mocked BFF responses and return (exit_code, report)."""
    fetch, _ = _oo_fetch(details, journeys)
    base = "https://bff.example"
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", base)
    monkeypatch.setenv("ACCEPTANCE_FE_URL", "https://fe.example")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")

    def fake_request(req):
        url = req.full_url
        assert url.startswith(base)
        path = url[len(base):]
        if path == "/bff/auth/dev-login":
            return {"access_token": "tok"}
        return fetch(path)

    monkeypatch.setattr(probe_module, "_request", fake_request)
    rc = probe_module.main()
    out = capsys.readouterr().out
    return rc, json.loads(out)

def test_official_open_probe_fails_structural_errors_and_pends_unread_watermarks(monkeypatch, capsys):
    """Structural failures exit 1 whatever the watermark of other books; an unread watermark alone is 77."""
    probe_module = _official_open_probe()
    third = "persona-2448c7053e33ea48da47"
    stale = {"fills": [_oo_fill("2026-12-02", None, False)]}
    root_details = {
        third: _oo_detail({"artifact-persona-paper-06d4775a9b6a8f63b311": stale}),
        _OO_PID: _oo_detail({"artifact-persona-paper-039ad01f8bcd2b4aa466": stale}),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, root_details)
    assert rc == 1
    assert report["skipped"] is False and report["passed"] is False and "reason" not in report
    assert report["latest_official_bar"] is None and report["books_checked"] == 0
    assert report["failed"] == {
        third: ["official_open_summary_missing:artifact-persona-paper-06d4775a9b6a8f63b311"],
        _OO_PID: ["official_open_summary_missing:artifact-persona-paper-039ad01f8bcd2b4aa466"]}

    waiting = _oo_detail({_OO_REF: _oo_book("2026-12-03", [])})
    no_coverage = {"official_open": {"completed": 0, "no_official_open": [], "latest_official_bar": "2026-12-03"},
                   "open_mismatch": [], "fills": []}
    current_missing = {
        "meta": {"surfaces": {"strategy_pool": {"status": "ok"}, "member_virtual_books": {"status": "ok"}}},
        "data": {"ownerLifecycleState": "paper_running", "strategyPool": {"current": None, "memberVirtualBooks": []}},
    }
    cases = {
        "summary_missing": (_oo_detail({"artifact-b": stale}), ["official_open_summary_missing:artifact-b"]),
        "coverage_missing": (_oo_detail({"artifact-b": no_coverage}), ["official_open_coverage_missing:artifact-b"]),
        "book_missing": (_oo_detail({}, members=["artifact-b"]), ["member_book_missing:artifact-b"]),
        "book_unavailable": (_oo_detail({"artifact-b": None}),
                             ["member_virtual_books_unavailable:unavailable",
                              "member_book_unavailable:artifact-b:member_book_missing_incomplete_or_mismatched"]),
        "surface_unavailable": (_oo_detail({}, surfaces={"strategy_pool": {"status": "unavailable", "reason": "owner_http_503"},
                                                         "member_virtual_books": {"status": "unavailable",
                                                                                  "reason": "current_pool_unavailable"}}),
                                ["strategy_pool_unavailable:owner_http_503",
                                 "member_virtual_books_unavailable:current_pool_unavailable"]),
        "current_missing": (current_missing, ["strategy_pool_current_missing"]),
    }
    for name, (bad_detail, expected) in cases.items():
        rc, report = _oo_main(monkeypatch, capsys, probe_module, {_OO_PID: waiting, _OO_OTHER: bad_detail})
        assert rc == 1, name
        assert report["skipped"] is False and report["passed"] is False and "reason" not in report, name
        assert report["failed"] == {_OO_OTHER: expected}, name
        assert report["results"] == {_OO_PID: "ok", _OO_OTHER: "failed"}, name

    # Only unread watermarks: exit 77, named; a ready book beside them passes exit 0 only when none is pending.
    pending_only = {_OO_PID: _oo_detail({_OO_REF: _oo_book(None, [])})}
    rc, report = _oo_main(monkeypatch, capsys, probe_module, pending_only)
    assert rc == 77 and report["reason"] == probe_module.PENDING and report["failed"] == {}
    ready = {_OO_PID: waiting, _OO_OTHER: _oo_detail({"artifact-c": _oo_book("2026-12-04", [])})}
    rc, report = _oo_main(monkeypatch, capsys, probe_module, ready)
    assert rc == 0 and report["books_checked"] == 2 and "official_receipt" not in report

def test_official_open_probe_without_credentials_exits_77():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    done = subprocess.run([sys.executable, str(_OO_PATH)], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 77 and "skipped" in done.stdout


# --- hosted-container probe dispatch (DEV-ACCEPT-HOSTED-INPUT-PROBES-20261203) ---------------------

_SSH_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "/home/runner",
    "DEV_DEPLOY_SSH_HOST": "203.0.113.10",
    "DEV_DEPLOY_SSH_USER": "deploy",
    "DEV_DEPLOY_SSH_KEY_FILE": "/tmp/fake/deploy_key",
    "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE": "/tmp/fake/known_hosts",
    "ACCEPTANCE_VIEWER_CLIENT_ID": "pantheon-dev-viewer-v1",
    "ACCEPTANCE_VIEWER_CLIENT_SECRET": "runner-viewer-secret-xyz",
    "EXTRA_TOKEN": "runner-extra-token-999",
}


def test_compose_service_header_parsing_and_repo_declarations(tmp_path):
    """First of the two head-regression tests: parses # and // headers within 20 lines and rejects bad values."""
    probe(tmp_path, "p_hash", "#!/usr/bin/env python3\n# acceptance-owner: OWN-1\n# acceptance-compose-service: paper-fleet-reconciler\n")
    probe(tmp_path, "p_slash", "#!/usr/bin/env python3\n// acceptance-owner: OWN-2\n// acceptance-compose-service: source-ingest-scheduler\n")
    probe(tmp_path, "p_runner", "#!/usr/bin/env python3\n# acceptance-owner: OWN-3\nprint('runner')\n")
    probe(tmp_path, "p_late", "#!/usr/bin/env python3\n# acceptance-owner: OWN-4\n" + ("\n" * 20) + "# acceptance-compose-service: late-svc\n")
    probe(tmp_path, "p_bad", "#!/usr/bin/env python3\n# acceptance-owner: OWN-5\n# acceptance-compose-service: ../bad;rm\n")
    probe(tmp_path, "p_conflict", "#!/usr/bin/env python3\n# acceptance-owner: OWN-6\n"
          "# acceptance-compose-service: svc-a\n# acceptance-compose-service: svc-b\n")

    found = {p["id"]: p for p in stage.discover_probes(tmp_path)}
    assert found["probe:p_hash"]["compose_service"] == "paper-fleet-reconciler"
    assert found["probe:p_slash"]["compose_service"] == "source-ingest-scheduler"
    assert found["probe:p_runner"]["compose_service"] is None
    assert found["probe:p_late"]["compose_service"] is None
    assert found["probe:p_bad"]["compose_service"] is None and found["probe:p_bad"]["compose_service_error"]
    assert found["probe:p_conflict"]["compose_service"] is None and found["probe:p_conflict"]["compose_service_error"]
    # Invalid/conflicting compose headers fail closed and never silently fall back to the runner.
    runner_calls = []
    results = stage.run_stage(
        probes=[found["probe:p_bad"], found["probe:p_conflict"]],
        identity=IDENT, base_env=_SSH_ENV,
        runner=lambda argv, env, timeout: runner_calls.append(argv) or (0, ""),
        identity_fn=OK,
    )
    assert runner_calls == []
    assert all(r["status"] == "failed" for r in results[1:])

    _assert_repo_declarations(*_repo_probes())


def _assert_repo_declarations(probes, state):
    # The hosted-input probes in the repository declare their exact compose services; all others stay runner-side.
    found = {p["id"]: p for p in probes}
    added = _new_state_probes(probes, state)
    assert sorted(found) == sorted([*PINNED_PROBE_IDS, *added])
    declared = {pid: p["compose_service"] for pid, p in found.items() if p["compose_service"]}
    assert declared == {**PINNED_CONTAINER_PROBES, **added}


def _with_added_probe(tmp_path, *, service="source-ingest-scheduler", classified=True):
    """The repository's probes plus one isolated new probe, and the matching classification."""
    header = f"# acceptance-compose-service: {service}\n" if service else ""
    probe(tmp_path, "source-new-state", "#!/usr/bin/env python3\n# acceptance-owner: OWN-NEW\n"
          + header + "raise SystemExit(77)\n")
    probes, state = _repo_probes()
    if classified:
        state = {**state, "source-new-state": {"id": "source-new-state", "owner": "OWN-NEW", "reason": "daily"}}
    return sorted([*probes, *stage.discover_probes(tmp_path)], key=lambda p: p["id"]), state


def test_new_state_probe_with_a_real_compose_service_is_accepted(tmp_path):
    probes, state = _with_added_probe(tmp_path)
    _assert_repo_declarations(probes, state)
    _assert_release_replay(probes, state)


@pytest.mark.parametrize("kwargs", [
    {"service": None},
    {"service": "no-such-service"},
    {"service": "../bad"},
    {"classified": False},  # a new release probe needs the pinned list edited
])
def test_illegal_new_probe_is_rejected(tmp_path, kwargs):
    with pytest.raises(AssertionError):
        _assert_repo_declarations(*_with_added_probe(tmp_path, **kwargs))


@pytest.mark.parametrize("probe_id", PINNED_PROBE_IDS)
def test_removing_or_changing_a_pinned_probe_is_rejected(probe_id):
    probes, state = _repo_probes()
    with pytest.raises(AssertionError):
        _assert_repo_declarations([p for p in probes if p["id"] != probe_id], state)
    with pytest.raises(AssertionError):
        _assert_repo_declarations(
            [{**p, "compose_service": "operator-bff"} if p["id"] == probe_id else p for p in probes], state)


def test_runner_versus_container_dispatch_streams_probe_and_acceptance_helpers_without_secrets(tmp_path):
    """Second of the two head-regression tests: runner probes stay local; container probes stream over fake transport."""
    acc_dir = tmp_path / "acceptance"
    probes_dir = acc_dir / "probes"
    probes_dir.mkdir(parents=True)
    (acc_dir / "sample_helper.py").write_text(
        "import os\n"
        "def helper_value():\n"
        "    return os.environ.get('CONTAINER_ONLY_INPUT', 'missing')\n",
        encoding="utf-8",
    )
    probe(probes_dir, "local_probe", "#!/bin/sh\n# acceptance-owner: OWN-LOCAL\necho local-ok\n")
    probe(probes_dir, "container_probe", (
        "#!/usr/bin/env python3\n"
        "# acceptance-owner: OWN-CONT\n"
        "# acceptance-compose-service: source-ingest-scheduler\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[2]))\n"
        "from acceptance.sample_helper import helper_value\n"
        "from services.service_token_file import configured_service_token\n"
        "assert 'ACCEPTANCE_VIEWER_CLIENT_SECRET' not in os.environ\n"
        "assert 'EXTRA_TOKEN' not in os.environ\n"
        "print(f'ok:{helper_value()}:{configured_service_token(\"CONTAINER_SVC_TOKEN\")}')\n"
    ))

    runner_calls = []
    transport_calls = []

    # Simulated container filesystem: ONLY services/ exists (no acceptance/ directory on disk),
    # proving acceptance.* comes from stdin while services.* comes from the deployed image, with zero writes.
    fake_container_fs = tmp_path / "container_workspace"
    fake_container_fs.mkdir()
    os.symlink(Path(__file__).resolve().parent.parent / "services", fake_container_fs / "services")
    before_entries = sorted(p.name for p in fake_container_fs.iterdir())

    def fake_runner(argv, env, timeout):
        runner_calls.append(argv)
        return 0, "local-ok"

    def fake_transport(remote_command, *, stdin_text, env, timeout):
        transport_calls.append({"cmd": remote_command, "stdin": stdin_text, "env": dict(env), "timeout": timeout})
        container_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CONTAINER_ONLY_INPUT": "from-container",
            "CONTAINER_SVC_TOKEN": "in-container-secret-777",
        }
        done = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=stdin_text, env=container_env, cwd=fake_container_fs,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return done.returncode, done.stdout, done.stderr

    results = stage.run_stage(
        probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV,
        runner=fake_runner, container_transport=fake_transport, identity_fn=OK,
    )
    by_id = {r["id"]: r for r in results}
    assert len(runner_calls) == 1 and runner_calls[0][0].endswith("local_probe")
    assert len(transport_calls) == 1

    call = transport_calls[0]
    assert "com.docker.compose.project=pantheon" in call["cmd"]
    assert "com.docker.compose.service=source-ingest-scheduler" in call["cmd"]
    assert "docker exec -i" in call["cmd"]
    assert " -e " not in call["cmd"]
    assert "runner-viewer-secret-xyz" not in call["cmd"] and "runner-extra-token-999" not in call["cmd"]
    assert "ACCEPTANCE_VIEWER_CLIENT_SECRET" not in call["env"]
    assert "ACCEPTANCE_VIEWER_CLIENT_ID" not in call["env"]
    assert "EXTRA_TOKEN" not in call["env"]
    assert call["env"]["DEV_DEPLOY_SSH_HOST"] == "203.0.113.10"

    streamed = json.loads(call["stdin"])
    assert set(streamed["modules"]) == {"acceptance.sample_helper"}
    assert "services" not in " ".join(streamed["modules"])
    assert sorted(p.name for p in fake_container_fs.iterdir()) == before_entries  # nothing written to container disk

    assert by_id["probe:local_probe"]["status"] == "passed"
    assert by_id["probe:container_probe"]["status"] == "passed"
    # Container-side secret was redacted before leaving the container while non-secret output stayed intact.
    assert by_id["probe:container_probe"]["detail"] == "ok:from-container:[redacted]"
    assert "in-container-secret-777" not in json.dumps(results)


def test_container_probe_exit_mapping_timeout_and_verdict(tmp_path):
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    for name in ("p_ok", "p_skip", "p_fail", "p_timeout"):
        probe(probes_dir, name, f"#!/usr/bin/env python3\n# acceptance-owner: OWN-{name}\n# acceptance-compose-service: paper-signal-producer\n")

    outcomes = {
        "p_ok": (0, '{"status": "passed"}\n', ""),
        "p_skip": (77, '{"exit_code": 77, "waiting": ["natural_sample_pending"]}\n', ""),
        "p_fail": (3, "", "assertion failed\n"),
        "p_timeout": (124, "", ""),
    }

    def fake_transport(remote_command, *, stdin_text, env, timeout):
        payload = json.loads(stdin_text)
        name = Path(payload["probe_rel_path"]).name
        return outcomes[name]

    results = stage.run_stage(
        probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV, container_transport=fake_transport, identity_fn=OK,
    )
    by_id = {r["id"]: r for r in results}
    assert by_id["probe:p_ok"]["status"] == "passed" and by_id["probe:p_ok"]["exit_code"] == 0
    assert by_id["probe:p_skip"]["status"] == "skipped" and by_id["probe:p_skip"]["exit_code"] == 77
    assert by_id["probe:p_fail"]["status"] == "failed" and by_id["probe:p_fail"]["exit_code"] == 3
    assert by_id["probe:p_timeout"]["status"] == "failed" and by_id["probe:p_timeout"]["exit_code"] == 124
    assert "timed out after" in by_id["probe:p_timeout"]["detail"]

    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=IDENT, run={})
    assert verdict["acceptance"] == "failed"
    assert {(f["id"], f["owner"]) for f in verdict["failed"]} == {("probe:p_fail", "OWN-p_fail"), ("probe:p_timeout", "OWN-p_timeout")}


@pytest.mark.parametrize("case, transport_result, expected_reason", [
    ("missing_container_marker",
     (253, "", "__PANTHEON_STAGE_CONTAINER_UNAVAILABLE__:paper-signal-producer\n"),
     "probe_container_unavailable"),
    ("docker_exec_not_running",
     (125, "", "Error response from daemon: Container deadbeef is not running\n"),
     "probe_container_unavailable"),
    ("docker_ps_failed",
     (254, "", "__PANTHEON_STAGE_TRANSPORT_FAILED__:docker_ps_failed\n"),
     "probe_transport_failed"),
    ("ssh_helper_error",
     (2, "", "[dev-vm-ssh] ERROR: DEV_DEPLOY_SSH_KEY_FILE is required\n"),
     "probe_transport_failed"),
    ("ssh_exit_255",
     (255, "", "ssh: connect to host 203.0.113.10 port 22: Connection timed out\n"),
     "probe_transport_failed"),
    ("docker_exec_daemon_error",
     (125, "", "Cannot connect to the Docker daemon\n"),
     "probe_transport_failed"),
])
def test_container_unavailable_and_transport_failures_are_failed_never_skipped(tmp_path, case, transport_result, expected_reason):
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    probe(probes_dir, "p", "#!/usr/bin/env python3\n# acceptance-owner: OWN-P\n# acceptance-compose-service: paper-signal-producer\n")

    results = stage.run_stage(
        probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV,
        container_transport=lambda *a, **k: transport_result, identity_fn=OK,
    )
    entry = results[-1]
    assert entry["status"] == "failed", case
    assert entry["reason"] == expected_reason, case
    assert expected_reason in entry["detail"], case
    assert stage.verdict_status(results) == "failed", case


def test_container_probe_without_configured_ssh_transport_fails_closed_never_skips(tmp_path):
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    probe(probes_dir, "p", "#!/usr/bin/env python3\n# acceptance-owner: OWN-P\n# acceptance-compose-service: paper-fleet-reconciler\n")

    results = stage.run_stage(
        probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, identity_fn=OK,
    )
    entry = results[-1]
    assert entry["status"] == "failed"
    assert entry["reason"] == "probe_transport_failed"
    assert "DEV_DEPLOY_SSH_HOST" in entry["detail"]
    assert stage.verdict_status(results) == "failed"


def test_container_probe_output_is_redacted_and_clipped(tmp_path):
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    probe(probes_dir, "p", "#!/usr/bin/env python3\n# acceptance-owner: OWN-P\n# acceptance-compose-service: paper-fleet-reconciler\n")

    huge = ("a" * 2500) + " leak runner-viewer-secret-xyz and runner-extra-token-999"
    results = stage.run_stage(
        probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV,
        container_transport=lambda *a, **k: (1, huge, ""), identity_fn=OK,
    )
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=IDENT, run={})
    text = json.dumps(verdict)
    assert "runner-viewer-secret-xyz" not in text
    assert "runner-extra-token-999" not in text
    assert "[redacted]" in results[-1]["detail"]
    assert len(results[-1]["detail"]) == stage.DETAIL_LIMIT


def test_remote_shell_command_skips_oneoff_and_reports_unavailable_and_docker_error(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker_shim = fake_bin / "docker"
    docker_shim.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = ps ]; then\n"
        "  case \"$FAKE_DOCKER_MODE\" in\n"
        "    steady) printf 'oneoff111|True\\nsteady222|False\\n'; exit 0 ;;\n"
        "    oneoff_only) printf 'oneoff111|True\\n'; exit 0 ;;\n"
        "    empty) exit 0 ;;\n"
        "    error) echo 'daemon unreachable' >&2; exit 1 ;;\n"
        "  esac\n"
        "fi\n"
        "if [ \"$1\" = exec ]; then\n"
        "  shift\n"
        "  [ \"$1\" = -i ] && shift\n"
        "  cid=\"$1\"; shift\n"
        "  printf 'cid=%s ' \"$cid\"\n"
        "  exec \"$@\"\n"
        "fi\n"
        "exit 99\n",
        encoding="utf-8",
    )
    docker_shim.chmod(0o755)
    cmd = stage.build_container_remote_command(
        "paper-signal-producer", exec_argv=[sys.executable, "-c", "import sys; print('stdin=' + sys.stdin.read().strip())"], timeout=15,
    )
    base = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    steady = subprocess.run(["/bin/sh", "-c", cmd], input="hello\n", env={**base, "FAKE_DOCKER_MODE": "steady"},
                            capture_output=True, text=True, timeout=15, check=False)
    assert steady.returncode == 0 and steady.stdout.strip() == "cid=steady222 stdin=hello"

    for mode in ("oneoff_only", "empty"):
        unavail = subprocess.run(["/bin/sh", "-c", cmd], input="", env={**base, "FAKE_DOCKER_MODE": mode},
                                 capture_output=True, text=True, timeout=15, check=False)
        assert unavail.returncode == stage.CONTAINER_UNAVAILABLE_EXIT
        assert f"{stage.CONTAINER_UNAVAILABLE_MARKER}paper-signal-producer" in unavail.stderr

    err = subprocess.run(["/bin/sh", "-c", cmd], input="", env={**base, "FAKE_DOCKER_MODE": "error"},
                         capture_output=True, text=True, timeout=15, check=False)
    assert err.returncode == stage.CONTAINER_TRANSPORT_EXIT
    assert f"{stage.CONTAINER_TRANSPORT_MARKER}docker_ps_failed" in err.stderr


def _assert_pid_gone(pid: int, *, wait_seconds: float = 1.0) -> None:
    import time as _time
    deadline = _time.monotonic() + wait_seconds
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if _time.monotonic() >= deadline:
            pytest.fail(f"in-container probe process {pid} survived timeout")
        _time.sleep(0.05)


def test_container_timeout_terminates_in_container_probe_and_children_without_disk_writes(tmp_path):
    """Regression for PR #8381 P2: timeout must terminate the probe and its process group inside the container
    (not only the VM docker exec client), leave no timer process behind, and write nothing to container disk."""
    import signal as _signal
    import time as _time

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    container_dir = tmp_path / "container_fs"
    container_dir.mkdir()
    docker_shim = fake_bin / "docker"
    docker_shim.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'ps':\n"
        "    sys.stdout.write('steady222|False\\n')\n"
        "    sys.exit(0)\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'exec':\n"
        "    args = sys.argv[2:]\n"
        "    if args and args[0] == '-i':\n"
        "        args = args[1:]\n"
        "    _cid, cmd = args[0], args[1:]\n"
        "    # Real docker exec does not forward client signals into the container.\n"
        "    signal.signal(signal.SIGTERM, lambda *_: os._exit(143))\n"
        "    signal.signal(signal.SIGINT, lambda *_: os._exit(130))\n"
        "    proc = subprocess.Popen(cmd, start_new_session=True, cwd=os.environ['FAKE_CONTAINER_DIR'])\n"
        "    sys.exit(proc.wait())\n"
        "sys.exit(99)\n",
        encoding="utf-8",
    )
    docker_shim.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "FAKE_CONTAINER_DIR": str(container_dir),
        "TMPDIR": str(container_dir),
    }
    tracked_pids: list[int] = []
    try:
        # 1. Hanging probe (same shape as real-Docker repro): must exit 124 and kill the probe process.
        cmd_hang = stage.build_container_remote_command(
            "paper-signal-producer",
            exec_argv=["sh", "-c", "echo probe_pid=$$; exec sleep 20 >/dev/null 2>&1"],
            timeout=1,
        )
        res_hang = subprocess.run(["/bin/sh", "-c", cmd_hang], input="", env=env,
                                  capture_output=True, text=True, timeout=12, check=False)
        assert res_hang.returncode == 124, res_hang.stderr
        probe_pid = int(res_hang.stdout.strip().split("probe_pid=", 1)[1].splitlines()[0])
        tracked_pids.append(probe_pid)
        _assert_pid_gone(probe_pid)

        # 2. SIGTERM-ignoring grandchild: grace expires and SIGKILL terminates the entire process group.
        cmd_stubborn = stage.build_container_remote_command(
            "paper-signal-producer",
            exec_argv=["sh", "-c", "(trap '' TERM; exec sleep 20 >/dev/null 2>&1) & echo child_pid=$!; wait"],
            timeout=1,
        )
        res_stubborn = subprocess.run(["/bin/sh", "-c", cmd_stubborn], input="", env=env,
                                      capture_output=True, text=True, timeout=12, check=False)
        assert res_stubborn.returncode == 124, res_stubborn.stderr
        child_pid = int(res_stubborn.stdout.strip().split("child_pid=", 1)[1].splitlines()[0])
        tracked_pids.append(child_pid)
        _assert_pid_gone(child_pid)

        # 3. Streamed Python probe (CONTAINER_PYTHON_BOOTSTRAP) hanging past timeout: killed, mapped to
        # failed/124, and partial output is redacted before reaching the verdict.
        probes_dir = tmp_path / "probes"
        probes_dir.mkdir()
        py_probe = probe(probes_dir, "hang_py", (
            "#!/usr/bin/env python3\n"
            "# acceptance-owner: OWN-HANG\n"
            "# acceptance-compose-service: paper-signal-producer\n"
            "import os, time\n"
            "os.write(1, f'py_pid={os.getpid()} leak=runner-viewer-secret-xyz\\n'.encode())\n"
            "time.sleep(20)\n"
        ))
        py_stdout_holder: list[str] = []

        def detached_transport(remote_command, *, stdin_text, env, timeout):
            done = subprocess.run(["/bin/sh", "-c", remote_command], input=stdin_text, env={**env, **transport_base},
                                  capture_output=True, text=True, timeout=timeout + 15, check=False)
            py_stdout_holder.append(done.stdout)
            return done.returncode, done.stdout, done.stderr

        transport_base = env
        status, code, detail, reason = stage._run_container_probe(
            {"id": "probe:hang_py", "kind": "probe", "path": py_probe, "owner": "OWN-HANG",
             "executable": True, "compose_service": "paper-signal-producer"},
            base_env=_SSH_ENV, probe_env=_SSH_ENV, timeout=1, transport=detached_transport,
        )
        assert status == "failed" and code == 124 and reason == ""
        assert "timed out after 1s" in detail
        assert "runner-viewer-secret-xyz" not in detail and "[redacted]" in detail
        py_pid = int(py_stdout_holder[0].strip().split("py_pid=", 1)[1].split()[0])
        tracked_pids.append(py_pid)
        _assert_pid_gone(py_pid)

        # 4. Fast exit with stdin streaming + long timeout: preserves exit code/stdin, exits quickly,
        # kills its timer immediately, and writes nothing to the container filesystem.
        cmd_fast = stage.build_container_remote_command(
            "paper-signal-producer", exec_argv=["sh", "-c", "cat; exit 77"], timeout=47,
        )
        # A timer that was not killed would keep the pipe open for the 47s timeout, so the
        # subprocess ``timeout=10`` below fails the test; elapsed time is not asserted.
        res_fast = subprocess.run(["/bin/sh", "-c", cmd_fast], input="stream-ok\n", env=env,
                                  capture_output=True, text=True, timeout=10, check=False)
        assert res_fast.returncode == 77 and res_fast.stdout == "stream-ok\n"
        # Verify no lingering 'sleep 47' timer process owned by our uid survived.
        proc_root = Path("/proc")
        if proc_root.is_dir():
            my_uid = os.getuid()
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    if entry.stat().st_uid != my_uid:
                        continue
                    cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
                except OSError:
                    continue
                assert cmdline != "sleep 47", f"watchdog timer survived fast exit: pid={entry.name}"

        assert list(container_dir.iterdir()) == []
    finally:
        for pid in tracked_pids:
            try:
                os.kill(pid, _signal.SIGKILL)
            except ProcessLookupError:
                pass


_LEDGER_SIGNING_KEY = "test-only-ledger-probe-key"


def _assert_ledger_viewer(authorization, tenant):
    from services.runtime_auth_inbound import validate_request_auth

    context = validate_request_auth(
        authorization=authorization, required_roles=("viewer",), allow_shared_secret=True,
        env={"PANTHEON_RUNTIME_AUTH_MODE": "strict", "PANTHEON_RUNTIME_JWT_SECRET": _LEDGER_SIGNING_KEY},
    )
    assert context.roles == {"viewer"}
    assert context.claims["tenant_id"] == tenant == "tenant-dev"
    assert context.claims["allowed_tenants"] == [tenant]
    assert context.claims["exp"] - context.claims["iat"] == 120


def test_persona_has_source_url_for_state_probes():
    import yaml

    services = yaml.safe_load((REPO_ACCEPTANCE.parent / "docker-compose.yml").read_text())["services"]
    assert services["persona"]["environment"]["SOURCE_INGEST_API_URL"] == "${SOURCE_INGEST_API_URL:-http://source-ingest:8097}"


@pytest.mark.parametrize("case, status, code", [
    ("scheduler_paused", "passed", 0),
    ("persona_absent", "failed", 253),
    ("no_source_url", "skipped", 77),
    ("unreadable", "failed", 1),
    ("malformed", "failed", 1),
    ("bad_state", "failed", 1),
])
def test_source_state_probes_use_steady_persona(tmp_path, case, status, code):
    """Replay the market refresh pause with real state dispatch, shell selection and stdin bootstrap."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    probes, state = _repo_probes()
    release, listed = stage.split_probes(probes, state)
    owners = {
        "probe:daily-bars-volume": "DAILY-BARS-COLLECTOR-VOLUME-VALUE-20261125",
        "probe:source-retention-dry-run": "SOURCE-RETENTION-PINS-WIRED-20261224",
    }
    assert not any(p["id"] in owners for p in release)
    targets = [p for p in listed if p["id"] in owners]
    assert {p["id"]: p["owner"] for p in targets} == owners

    # Only the selected steady service is running. A live scheduler must not rescue a missing persona.
    running = "source-ingest-scheduler" if case == "persona_absent" else "persona"
    probe(tmp_path, "docker", """#!/bin/sh
case "$1" in
    ps)
        for arg in "$@"; do
            if [ "$arg" = "label=com.docker.compose.service=$RUNNING" ]; then
                echo 'reader|False'
            fi
        done ;;
    exec)
        [ "$2" = -i ] && [ "$3" = reader ] || exit 99
        shift 3
        exec "$@" ;;
    *) exit 99 ;;
esac
""")
    volume = {"days_over_threshold": 0, "days": [], "examined_days": 60, "stored_days": 60,
              "unretained_days": 0, "completion_failed": case == "bad_state"}
    retention = {
        "last_run_date": "2026-12-28", "last_run_status": "dry_run", "last_run_mode": "dry_run",
        "mode": "dry_run", "warrant_step": {"status": "ok"},
        "stores": {name: {"would_delete_rows": 0, "would_delete_partitions": 0, "would_delete_bytes": 0}
                   for name in ("daily_bars", "lineage", "snapshot_current", "keyed", "volume_components")},
    }
    if case == "malformed":
        volume = {}
        retention["last_run_date"] = "invalid"
    reports = {
        "/api/source-ingest/health": {"daily_bars": {"volume": volume}},
        "/api/source-ingest/retention": retention,
        "/health": {"market_snapshot_store": "dual", "latest_market_snapshot_journal": {
            "store_mode": "dual", "snapshot_current": {"mismatch_count": int(case == "bad_state")}}},
    }
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_request(self, *args):
            requests.append((self.command, self.path, self.headers.get("Authorization")))

        def do_GET(self):
            self.send_response(503 if case == "unreadable" else 200)
            self.end_headers()
            self.wfile.write(json.dumps(reports.get(self.path)).encode())

    calls = []

    def transport(command, *, stdin_text, env, timeout):
        calls.append((json.loads(stdin_text)["probe_rel_path"], env, timeout))
        done = subprocess.run(["/bin/sh", "-c", command], input=stdin_text, cwd=tmp_path, env=container_env,
                              capture_output=True, text=True, timeout=30)
        return done.returncode, done.stdout, done.stderr

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        container_env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "RUNNING": running}
        if case != "no_source_url":
            container_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            outcome = stage.run_state(state_probes=targets, fe_url="fe", bff_url="bff", fetch=_served(),
                                      base_env={}, container_transport=transport)
        finally:
            server.shutdown()
            thread.join()

    assert calls == [(f"acceptance/probes/{p['id'].removeprefix('probe:')}", {}, 300) for p in targets]
    rows = outcome["results"][1:]
    assert [(r["id"], r["status"], r["exit_code"]) for r in rows] == [(pid, status, code) for pid in owners], rows
    assert outcome["status"] == ("pending" if code == 77 else status)
    if case == "persona_absent":
        assert all(r["reason"] == "probe_container_unavailable" for r in rows)
    if case == "bad_state":
        assert "completion FAILED" in rows[0]["detail"]
        assert "mismatch_count is 1" in rows[1]["detail"]
    paths = [] if case in ("persona_absent", "no_source_url") else list(reports)
    if case == "unreadable":
        paths.remove("/health")
    assert requests == [("GET", path, None) for path in paths]


def test_real_hosted_input_probes_execute_via_stdin_bootstrap_with_compose_env_names(tmp_path):
    """End-to-end proof that daily-bars-volume and paper-parked-decision-superseded work with their real
    compose container env names (SOURCE_INGEST_API_URL; PANTHEON_TELEMETRY_API_URL + PANTHEON_TELEMETRY_SERVICE_TOKEN
    + PANTHEON_TENANT_ID) when streamed on stdin into a workspace without acceptance/ on disk."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    repo_root = Path(__file__).resolve().parent.parent
    fake_ws = tmp_path / "ws"
    fake_ws.mkdir()
    os.symlink(repo_root / "services", fake_ws / "services")

    seen_requests = []

    class FixtureHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_requests.append((self.path, self.headers.get("Authorization"), self.headers.get("X-Tenant-Id")))
            if self.path == "/api/source-ingest/health":
                body = json.dumps({
                    "daily_bars": {
                        "volume": {
                            "days_over_threshold": 0, "days": [],
                            "examined_days": 60, "stored_days": 484,
                            "unretained_days": 0, "completion_failed": False,
                        }
                    }
                }).encode("utf-8")
            elif self.path.startswith("/api/runtime-fleet/desired-state"):
                body = json.dumps({"bindings": [], "excluded": []}).encode("utf-8")
            elif self.path == "/api/runtime-bindings":
                body = json.dumps({"bindings": []}).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            return

    server = HTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        # 1. daily-bars-volume streamed on stdin with persona's SOURCE_INGEST_API_URL
        dbv_path = repo_root / "acceptance" / "probes" / "daily-bars-volume"
        _, dbv_stdin = stage._probe_exec_plan(dbv_path, dbv_path.read_text(encoding="utf-8"))
        dbv_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=dbv_stdin, cwd=fake_ws,
            env={"PATH": os.environ.get("PATH", ""), "SOURCE_INGEST_API_URL": base_url},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert dbv_run.returncode == 0, dbv_run.stdout + dbv_run.stderr
        assert "passed: days over 5% null traded value: 0" in dbv_run.stdout

        # 2. paper-parked-decision-superseded streamed on stdin with paper-signal-producer's env vars
        sup_path = repo_root / "acceptance" / "probes" / "paper-parked-decision-superseded"
        _, sup_stdin = stage._probe_exec_plan(sup_path, sup_path.read_text(encoding="utf-8"))
        sup_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=sup_stdin, cwd=fake_ws,
            env={
                "PATH": os.environ.get("PATH", ""),
                "SIGNAL_STORE_URL": "redis://signal-store:6379",
                "PANTHEON_RUNTIME_MANAGER_URL": base_url,
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                "PANTHEON_TELEMETRY_API_URL": base_url,
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-internal",
                "PANTHEON_TENANT_ID": "tenant-dev",
            },
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert sup_run.returncode == 77, sup_run.stdout + sup_run.stderr
        sup_report = json.loads(sup_run.stdout)
        # Natural wait (no retired bindings), NOT "missing read-only probe configuration".
        assert sup_report["retired_bindings"] == [] and sup_report["waiting"] == []
        assert "missing read-only probe configuration" not in sup_run.stdout

        # 3. paper-parked-operator-pause streamed on stdin with paper-signal-producer's env vars
        pause_path = repo_root / "acceptance" / "probes" / "paper-parked-operator-pause"
        _, pause_stdin = stage._probe_exec_plan(pause_path, pause_path.read_text(encoding="utf-8"))
        pause_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=pause_stdin, cwd=fake_ws,
            env={
                "PATH": os.environ.get("PATH", ""),
                "SIGNAL_STORE_URL": "redis://signal-store:6379",
                "PANTHEON_RUNTIME_MANAGER_URL": base_url,
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                "PANTHEON_TENANT_ID": "tenant-dev",
            },
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert pause_run.returncode == 77, pause_run.stdout + pause_run.stderr
        pause_report = json.loads(pause_run.stdout)
        assert pause_report["decisions"] == [] and pause_report["waiting"] == []
        assert "missing read-only probe configuration" not in pause_run.stdout

        # 4. paper-ledger-carry-across-bindings streamed on stdin with paper-fleet-reconciler's env vars:
        # verifies stdin streaming preserves len(sys.argv)==1 and reads PANTHEON_PERFORMANCE_STATE_ROOT / URLs.
        led_path = repo_root / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"
        _, led_stdin = stage._probe_exec_plan(led_path, led_path.read_text(encoding="utf-8"))
        seen_requests.clear()
        led_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=led_stdin, cwd=fake_ws,
            env={
                "PATH": os.environ.get("PATH", ""),
                "PANTHEON_PERFORMANCE_STATE_ROOT": str(tmp_path),
                "PANTHEON_RUNTIME_MANAGER_URL": base_url,
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                "PANTHEON_RUNTIME_JWT_SECRET": _LEDGER_SIGNING_KEY,
                "PANTHEON_TELEMETRY_URL": base_url,
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-internal",
                "PANTHEON_TENANT_ID": "tenant-dev",
            },
            capture_output=True, text=True, timeout=30, check=False,
        )
        # With empty bindings catalog, the probe reaches owner_snapshot() and fails audit cleanly (exit 1),
        # NOT exit 77 "paper_account_read_only_inputs_unavailable".
        assert led_run.returncode == 1, led_run.stdout + led_run.stderr
        assert json.loads(led_run.stdout) == {"status": "failed", "code": "paper_account_ledger_audit_failed"}
        [(path, auth, tenant)] = seen_requests
        assert path == "/api/runtime-bindings"
        _assert_ledger_viewer(auth, tenant)
    finally:
        server.shutdown()
        server.server_close()


def test_superseded_probe_resolves_producer_telemetry_env_and_sends_tenant_header(monkeypatch):
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-parked-decision-superseded"
    loader = SourceFileLoader("paper_parked_decision_superseded_probe", str(probe_path))
    mod = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(mod)

    # Exact paper-signal-producer env vars from docker-compose.yml (lines 3096, 3099, 3111):
    monkeypatch.delenv("PANTHEON_TELEMETRY_URL", raising=False)
    monkeypatch.delenv("ACCEPTANCE_TELEMETRY_READ_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_TELEMETRY_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("PANTHEON_TELEMETRY_API_URL", "http://telemetry:8083")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "svc-tok-1")
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    assert mod._telemetry_config() == ("http://telemetry:8083", "svc-tok-1", "tenant-dev")

    # Explicit acceptance overrides take precedence when supplied.
    monkeypatch.setenv("PANTHEON_TELEMETRY_URL", "http://override:8083")
    monkeypatch.setenv("ACCEPTANCE_TELEMETRY_READ_TOKEN", "acc-tok-2")
    assert mod._telemetry_config() == ("http://override:8083", "acc-tok-2", "tenant-dev")

    # Missing telemetry inputs still yield empty values so main() skips cleanly with its own reason.
    for key in ("PANTHEON_TELEMETRY_URL", "PANTHEON_TELEMETRY_API_URL",
                "ACCEPTANCE_TELEMETRY_READ_TOKEN", "PANTHEON_TELEMETRY_SERVICE_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    url, token, _ = mod._telemetry_config()
    assert url == "" and token == ""


# --- paused current binding ledger audit (PAPER-LEDGER-PROBE-AUDITS-PAUSED-CURRENT-BINDING-20261204) ---


def _load_paper_ledger_probe():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"
    loader = SourceFileLoader("paper_ledger_carry_across_bindings_probe", str(probe_path))
    mod = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def _build_paper_ledger_fixture(state_root: Path, *, runtime_id: str, pool_id: str, persona_id: str,
                                binding_ids: list[str], current_status: str, tenant_id: str = "tenant-dev"):
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm, paper_account_state_filename,
    )

    bindings = []
    for idx, bid in enumerate(binding_ids):
        meta = {"tenant_id": tenant_id, "persona_id": persona_id}
        if idx > 0:
            meta.update(replacement_kind="forward", replacement_parent_binding_id=binding_ids[idx - 1])
        bindings.append({
            "binding_id": bid,
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "deployment_mode": "paper",
            "status": current_status if idx == len(binding_ids) - 1 else "retired",
            "effective_at": f"2026-11-{10 + idx * 10:02d}T01:00:00Z",
            "metadata": meta,
        })
    events = [
        {
            "event_id": f"{runtime_id}-fill-1",
            "event_type": "paper_fill_simulated",
            "binding_id": binding_ids[0],
            "tenant_id": tenant_id,
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "created_at": "2026-11-20T02:00:00Z",
            "metadata": {
                "symbol": "2330.TWSE", "kind": "cash_share", "ledger_committed": True,
                "ledger_fill_count": 1, "fee": 14.25, "tax": 0.0, "ledger_initial_cash": 100000.0,
            },
            "metrics": {"fill_quantity": 10.0, "fill_price": 1000.0},
        },
        {
            "event_id": f"{runtime_id}-fill-2",
            "event_type": "paper_fill_simulated",
            "binding_id": binding_ids[-1],
            "tenant_id": tenant_id,
            "runtime_id": runtime_id,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "created_at": "2026-12-03T02:00:00Z",
            "metadata": {
                "symbol": "2330.TWSE", "kind": "cash_share", "ledger_committed": True,
                "ledger_fill_count": 1, "fee": 15.0, "tax": 0.0, "ledger_initial_cash": 100000.0,
            },
            "metrics": {"fill_quantity": 5.0, "fill_price": 1020.0},
        },
    ]
    history = {"complete": True, "initial_cash": 100000.0, "events": events}
    ledger_path = state_root / paper_account_state_filename(bindings[-1])
    algo = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(ledger_path))
    assert algo.BindPerformanceAccount(bindings[-1], bindings, history=history)
    return bindings, history, ledger_path


def test_paper_ledger_probe_terminal_statuses_match_runtime_manager():
    from services.runtime_manager.runtime_binding import RuntimeBinding, RuntimeBindingStatus

    mod = _load_paper_ledger_probe()
    rm_terminal = {
        status.value for status in RuntimeBindingStatus
        if RuntimeBinding(
            binding_id="rb-1", runtime_id="rt-1", capital_pool_id="pool-1",
            artifact_id="art-1", artifact_version="1.0.0", deployment_mode="paper",
            effective_at="2026-12-04T00:00:00Z", status=status.value,
            plan_id="plan-1", persona_capital_binding_id="pcb-1",
        ).is_terminal()
    }
    assert mod.TERMINAL_BINDING_STATUSES == frozenset(rm_terminal) == frozenset({"retired", "failed"})
    assert mod.CURRENT_BINDING_STATUSES == frozenset({"active", "paused"})


def test_paper_ledger_probe_audits_active_and_paused_current_bindings_and_rejects_ambiguous_catalogs(tmp_path):
    """Covers active current binding, paused current binding with retired predecessors, paused+active,
    only retired, non-terminal sibling, failed terminal sibling, and tampered ledger on a paused binding."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from urllib.parse import parse_qs, urlparse

    mod = _load_paper_ledger_probe()
    repo_root = Path(__file__).resolve().parent.parent
    probe_path = repo_root / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"
    fake_ws = tmp_path / "container_ws"
    fake_ws.mkdir()
    os.symlink(repo_root / "services", fake_ws / "services")

    state_root = tmp_path / "paper_performance"
    state_root.mkdir()

    # Build the three hosted default runtimes in post-close paused state with retired predecessors.
    hosted_specs = [
        ("rt-3b65a843", "pool-hengyue", "persona-hengyue", ["rb-3516fc86", "rb-2b0df305", "rb-d2ad01c5"]),
        ("rt-3252fa75", "pool-chengchuan", "persona-chengchuan", ["rb-7f3c1be5", "rb-a2cb762c", "rb-8d0d3156"]),
        ("rt-ad81501b", "pool-qinghe", "persona-qinghe", ["rb-3823397e", "rb-eb74118d", "rb-4da67abc"]),
    ]
    paused_catalog = []
    histories_by_key = {}
    ledger_paths = {}
    for runtime_id, pool_id, persona_id, bids in hosted_specs:
        bindings, history, ledger_path = _build_paper_ledger_fixture(
            state_root, runtime_id=runtime_id, pool_id=pool_id, persona_id=persona_id,
            binding_ids=bids, current_status="paused",
        )
        paused_catalog.extend(bindings)
        histories_by_key[(runtime_id, bids[-1])] = history
        ledger_paths[runtime_id] = ledger_path

    # Single active current binding fixture (also verifies failed terminal non-account sibling is accepted).
    active_state_root = tmp_path / "active_state"
    active_state_root.mkdir()
    active_bindings, active_history, _ = _build_paper_ledger_fixture(
        active_state_root, runtime_id="rt-active", pool_id="pool-active", persona_id="persona-active",
        binding_ids=["rb-act-old", "rb-act-cur"], current_status="active",
    )
    active_failed_sibling = {
        "binding_id": "rb-act-failed-canary",
        "runtime_id": "rt-active",
        "capital_pool_id": "pool-other",
        "deployment_mode": "canary",
        "status": "failed",
        "metadata": {"tenant_id": "tenant-dev"},
    }
    histories_by_key[("rt-active", "rb-act-cur")] = active_history

    server_state = {"catalog": list(paused_catalog)}
    seen_requests = []

    class FakeOwnerHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            seen_requests.append((
                self.command, parsed.path, parsed.query,
                self.headers.get("Authorization"), self.headers.get("X-Tenant-Id"),
            ))
            if parsed.path == "/api/runtime-bindings":
                body = json.dumps({"bindings": server_state["catalog"]}).encode("utf-8")
            elif parsed.path.startswith("/api/telemetry/paper-accounts/") and parsed.path.endswith("/history"):
                runtime_id = parsed.path.split("/")[4]
                binding_id = (parse_qs(parsed.query).get("binding_id") or [""])[0]
                history = histories_by_key.get((runtime_id, binding_id))
                if history is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(history).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            return

    server = HTTPServer(("127.0.0.1", 0), FakeOwnerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    rm_token = "rm-secret-tok-991"
    tel_token = "tel-secret-tok-882"
    base_env = {
        "PATH": os.environ.get("PATH", ""),
        "PANTHEON_RUNTIME_MANAGER_URL": base_url,
        "PANTHEON_RUNTIME_MANAGER_TOKEN": rm_token,
        "PANTHEON_RUNTIME_JWT_SECRET": _LEDGER_SIGNING_KEY,
        "PANTHEON_TELEMETRY_URL": base_url,
        "PANTHEON_TELEMETRY_SERVICE_TOKEN": tel_token,
        "PANTHEON_TENANT_ID": "tenant-dev",
    }

    try:
        # 1. One paused current binding per default runtime with retired predecessors via stdin bootstrap
        #    and no arguments (exact hosted reconciler acceptance path): exits 0, reports binding_status=paused,
        #    leaves state files untouched, and leaks no tokens or paths.
        before_bytes = {p.name: p.read_bytes() for p in state_root.iterdir()}
        _, probe_stdin = stage._probe_exec_plan(probe_path, probe_path.read_text(encoding="utf-8"))
        paused_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=probe_stdin, cwd=fake_ws,
            env={**base_env, "PANTHEON_PERFORMANCE_STATE_ROOT": str(state_root)},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert paused_run.returncode == 0, paused_run.stdout + paused_run.stderr
        assert paused_run.stderr == ""
        payload = json.loads(paused_run.stdout)
        assert payload == {
            "status": "passed",
            "scope": "ledger_invariants",
            "accounts": [
                {"runtime_id": "rt-3b65a843", "binding_id": "rb-d2ad01c5", "binding_status": "paused", "fill_count": 2, "status": "passed"},
                {"runtime_id": "rt-3252fa75", "binding_id": "rb-8d0d3156", "binding_status": "paused", "fill_count": 2, "status": "passed"},
                {"runtime_id": "rt-ad81501b", "binding_id": "rb-4da67abc", "binding_status": "paused", "fill_count": 2, "status": "passed"},
            ],
        }
        assert {p.name: p.read_bytes() for p in state_root.iterdir()} == before_bytes
        for forbidden in (rm_token, tel_token, str(state_root)):
            assert forbidden not in paused_run.stdout
        assert [(m, p, q) for m, p, q, _, _ in seen_requests] == [
            ("GET", "/api/runtime-bindings", ""),
            ("GET", "/api/telemetry/paper-accounts/rt-3b65a843/history", "binding_id=rb-d2ad01c5"),
            ("GET", "/api/telemetry/paper-accounts/rt-3252fa75/history", "binding_id=rb-8d0d3156"),
            ("GET", "/api/telemetry/paper-accounts/rt-ad81501b/history", "binding_id=rb-4da67abc"),
        ]
        _assert_ledger_viewer(*seen_requests[0][3:])
        assert [request[3:] for request in seen_requests[1:]] == [(f"Bearer {tel_token}", "tenant-dev")] * 3

        # 2. One active current binding with retired predecessor and failed terminal sibling passes and reports active.
        server_state["catalog"] = list(active_bindings) + [active_failed_sibling]
        active_run = subprocess.run(
            [sys.executable, str(probe_path), "--runtime-id", "rt-active"],
            cwd=repo_root,
            env={**base_env, "PANTHEON_PERFORMANCE_STATE_ROOT": str(active_state_root)},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert active_run.returncode == 0, active_run.stdout + active_run.stderr
        assert json.loads(active_run.stdout) == {
            "status": "passed",
            "scope": "ledger_invariants",
            "accounts": [
                {"runtime_id": "rt-active", "binding_id": "rb-act-cur", "binding_status": "active", "fill_count": 2, "status": "passed"},
            ],
        }

        # 3. Ambiguous / invalid catalogs fail closed in both owner_snapshot() and audit() with
        #    paper_account_probe_active_binding_ambiguous, and CLI exits 1 without leaking payloads/tokens/paths.
        paused_plus_active = list(active_bindings) + [{**active_bindings[-1], "binding_id": "rb-act-paused", "status": "paused"}]
        two_paused = [
            {**active_bindings[0]},
            {**active_bindings[-1], "status": "paused"},
            {**active_bindings[-1], "binding_id": "rb-act-paused-2", "status": "paused"},
        ]
        only_retired = [{**b, "status": "retired"} for b in active_bindings]
        pending_pause_sibling = list(active_bindings) + [{
            "binding_id": "rb-act-pending", "runtime_id": "rt-active", "capital_pool_id": "pool-other",
            "deployment_mode": "paper", "status": "pending_pause", "metadata": {"tenant_id": "tenant-dev"},
        }]
        non_paper_active_sibling = list(active_bindings) + [{
            "binding_id": "rb-act-live", "runtime_id": "rt-active", "capital_pool_id": "pool-other",
            "deployment_mode": "live", "status": "active", "metadata": {"tenant_id": "tenant-dev"},
        }]
        unknown_status_sibling = list(active_bindings) + [{
            "binding_id": "rb-act-unknown", "runtime_id": "rt-active", "capital_pool_id": "pool-other",
            "deployment_mode": "canary", "status": "draining", "metadata": {"tenant_id": "tenant-dev"},
        }]

        for case_name, bad_catalog in (
            ("paused_plus_active", paused_plus_active),
            ("two_paused", two_paused),
            ("only_retired", only_retired),
            ("pending_pause_sibling", pending_pause_sibling),
            ("non_paper_active_sibling", non_paper_active_sibling),
            ("unknown_status_sibling", unknown_status_sibling),
        ):
            server_state["catalog"] = bad_catalog
            with pytest.raises(ValueError, match="^paper_account_probe_active_binding_ambiguous$"):
                mod.select_current_paper_binding(bad_catalog, "rt-active")
            with pytest.raises(ValueError, match="^paper_account_probe_active_binding_ambiguous$"):
                mod.audit({"bindings": bad_catalog, "histories": {"rt-active": active_history}},
                          str(active_state_root), ["rt-active"])
            seen_before = len(seen_requests)
            bad_run = subprocess.run(
                [sys.executable, str(probe_path), "--runtime-id", "rt-active"],
                cwd=repo_root,
                env={**base_env, "PANTHEON_PERFORMANCE_STATE_ROOT": str(active_state_root)},
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert bad_run.returncode == 1, (case_name, bad_run.stdout, bad_run.stderr)
            assert bad_run.stderr == "", case_name
            assert json.loads(bad_run.stdout) == {"status": "failed", "code": "paper_account_ledger_audit_failed"}, case_name
            # owner_snapshot refused before requesting telemetry history for an ambiguous catalog.
            assert [p for _, p, _, _, _ in seen_requests[seen_before:]] == ["/api/runtime-bindings"], case_name
            for forbidden in (rm_token, tel_token, str(active_state_root), "paper_account_probe_active_binding_ambiguous"):
                assert forbidden not in bad_run.stdout + bad_run.stderr, case_name

        # 4. Paused current binding is NEVER treated as passing when its ledger invariants fail.
        server_state["catalog"] = list(paused_catalog)
        tampered_path = ledger_paths["rt-3b65a843"]
        tampered = json.loads(tampered_path.read_text(encoding="utf-8"))
        tampered["cash"] = 100000.0
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        fail_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=probe_stdin, cwd=fake_ws,
            env={**base_env, "PANTHEON_PERFORMANCE_STATE_ROOT": str(state_root)},
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert fail_run.returncode == 1, fail_run.stdout + fail_run.stderr
        assert fail_run.stderr == ""
        assert json.loads(fail_run.stdout) == {"status": "failed", "code": "paper_account_ledger_audit_failed"}
        for forbidden in (rm_token, tel_token, str(state_root), "paper_account_probe_cash_mismatch"):
            assert forbidden not in fail_run.stdout + fail_run.stderr
    finally:
        server.shutdown()
        server.server_close()


_CF_PATH = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "case-file-research-evidence"


def _case_file_probe():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    loader = SourceFileLoader("case_file_research_evidence_probe", str(_CF_PATH))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _cf_meeting_detail(meeting_id, case_file):
    """The real /bff/meetings/{id} shape: no case_file, only evidence_search (question, reason, items)."""
    group = case_file["groups"]["evidence"]
    return {"meeting_id": meeting_id, "evidence_search": {
        "status": group["status"], "query": None, "request_ref": None, "result_count": len(group["items"]),
        "unavailable": group["unavailable"], "reason": group.get("reason"), "question": group["question"],
        "items": group["items"]}}


def _cf_fetch(meetings, packets):
    """Fake read-only BFF: lists plus per-id details (whole case files); records every path asked."""
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/meetings?"):
            return {"items": [{"meeting_id": m["id"]} for m in meetings]}
        if path.startswith("/bff/ooda/packets?"):
            return {"items": [{"packet_id": p["id"]} for p in packets]}
        if path.startswith("/bff/meetings/"):
            m = next(x for x in meetings if x["id"] == path.rsplit("/", 1)[1])
            return {"data": _cf_meeting_detail(m["id"], m["case_file"])}
        p = next(x for x in packets if x["id"] == path.rsplit("/", 1)[1])
        return {"data": {"case_file_view": {"case_files": [p["case_file"]]}}}
    fetch.seen = seen
    return fetch


def _cf_excerpt(n, text, page=None, kind="search_excerpt"):
    return {"item_id": f"evidence:search_excerpt:ko-{n}", "kind": kind, "source_id": f"ko-{n}", "excerpt": text,
            "page_ref": page or f"https://news.example/{n}", "citations": [f"doc:ko-{n}"]}


def _cf_file(items=(), *, terms=("鴻海", "2317"), mechanism=("momentum",), status=None, reason=None,
             unavailable=(), query="Recent news, filings and research about 鴻海 (2317)", version="evidence_question.v1",
             cid="casefile-1"):
    question = {"version": version, "keyword_terms": list(terms), "mechanism_terms": list(mechanism),
                "underlyings": ["2317"], "underlying_source": "registry", "search_query": query}
    if reason == "no_question":
        question = {"version": version, "keyword_terms": [], "mechanism_terms": [], "underlyings": [],
                    "underlying_source": "", "missing": ["underlying", "mechanism"]}
    return {"case_file_id": cid, "groups": {"evidence": {
        "status": status or ("ok" if items else "empty"), "items": list(items), "truncated": False,
        "unavailable": list(unavailable), **({"reason": reason} if reason else {}), "question": question}}}


GOOD = [_cf_excerpt(1, "鴻海 reports record AI server shipments"), _cf_excerpt(2, "Hon Hai 2317 shares rise"),
        _cf_excerpt(3, "Taiwan index closes flat")]


def _cf_run(*case_files):
    probe_module = _case_file_probe()
    packets = [{"id": f"pk-{i}", "case_file": cf} for i, cf in enumerate(case_files)]
    fetch = _cf_fetch([], packets)
    return probe_module.run(fetch), fetch


def test_case_file_research_probe_passes_on_relevant_distinct_pages_and_names_matched_terms():
    report, fetch = _cf_run(_cf_file(GOOD), _cf_file((), reason="no_question", cid="casefile-2"))
    assert report["passed"] and not report["skipped"]
    assert (report["relevant"], report["no_question"], report["not_relevant"], report["failed"]) == (1, 1, 0, 0)
    rel = next(j for j in report["case_files"] if j["verdict"] == "relevant")
    assert rel["case_file_id"] == "casefile-1" and rel["terms"] == ["鴻海", "2317", "momentum"]
    assert [c["matched_term"] for c in rel["counted"]] == ["鴻海", "2317", None]
    assert "record AI server shipments" not in json.dumps(report, ensure_ascii=False)  # never prints excerpt text
    assert all(not p.startswith("/api/search") for p in fetch.seen)  # no Search query is ever sent


def test_case_file_research_probe_fails_on_eight_copies_of_one_forum_page():
    copies = [_cf_excerpt(n, "鴻海 2317 forum thread", page="https://forum.example/stock/2317") for n in range(8)]
    report, _ = _cf_run(_cf_file(copies))
    assert not report["passed"] and report["not_relevant"] == 1 and report["case_files"][0]["distinct_pages"] == 1
    same_text = [_cf_excerpt(n, "鴻海 2317 forum thread") for n in range(8)]  # distinct refs, one text
    assert not _cf_run(_cf_file(same_text))[0]["passed"]


def test_case_file_research_probe_fails_on_eight_unrelated_papers():
    papers = [_cf_excerpt(n, f"A study of protein folding method {n}") for n in range(8)]
    report, _ = _cf_run(_cf_file(papers))
    assert not report["passed"] and report["not_relevant"] == 1 and report["case_files"][0]["term_matches"] == 0


def test_case_file_research_probe_fails_when_every_case_file_records_no_question():
    report, _ = _cf_run(_cf_file((), reason="no_question"), _cf_file((), reason="no_question", cid="c2"))
    assert not report["passed"] and not report["skipped"] and report["relevant"] == 0 and report["no_question"] == 2


def test_case_file_research_probe_fails_on_timeout_internal_id_and_a_mixed_irrelevant_case_file():
    timeout = _cf_file((), status="unavailable",
                       unavailable=[{"owner": "search_gateway", "reason": "timeout"}])
    assert _cf_run(_cf_file(GOOD), timeout)[0]["failed"] == 1
    leaky = _cf_file(GOOD, query="Pool evolution review for persona-2448c7053e33ea48da47 (2026-W50)")
    report, _ = _cf_run(leaky)
    assert not report["passed"] and report["case_files"][0]["why"] == "internal_id_in_query"
    assert _cf_run(_cf_file(GOOD, terms=("weight_change", "2317")))[0]["failed"] == 1
    mixed = _cf_run(_cf_file(GOOD), _cf_file([_cf_excerpt(9, "unrelated")], cid="c2"))[0]
    assert not mixed["passed"] and mixed["relevant"] == 1 and mixed["not_relevant"] == 1


def test_case_file_research_probe_ignores_old_case_files_and_skips_until_the_new_composer_wrote_one():
    old = {"case_file_id": "casefile-old", "groups": {"evidence": {"status": "ok", "items": GOOD}}}
    wrong_version = _cf_file(GOOD, version="evidence_question.v0")
    report, _ = _cf_run(old, wrong_version)
    assert report["skipped"] and report["reason"] == "no_case_file_from_question_aware_composer"
    assert not report["passed"]


def test_case_file_research_probe_skips_test_excerpts_and_reads_meetings_too():
    probe_module = _case_file_probe()
    tests_only = [_cf_excerpt(n, "鴻海 2317 urn:pantheon:l12-e2e:h12-1") for n in range(3)]
    fetch = _cf_fetch([{"id": "mt-1", "case_file": _cf_file(tests_only)}], [])
    report = probe_module.run(fetch)
    assert report["not_relevant"] == 1 and report["case_files"][0]["kind"] == "meeting"


def test_case_file_research_probe_paginates_page_info_and_fails_closed_on_unavailable():
    probe_module = _case_file_probe()
    pages = {
        None: {"items": [{"meeting_id": "mt-old"}], "page_info": {"next_page_token": "tok2", "has_more": True}},
        "tok2": {"items": [{"meeting_id": "mt-new"}], "page_info": {"next_page_token": None, "has_more": False}},
    }

    def fetch(path):
        if path.startswith("/bff/meetings?"):
            token = path.split("page_token=")[1] if "page_token=" in path else None
            return pages[token]
        if path.startswith("/bff/meetings/"):
            return {"data": _cf_meeting_detail(path.rsplit("/", 1)[1], _cf_file(GOOD))}
        return {"items": []}
    report = probe_module.run(fetch)
    assert report["passed"] and report["case_files_from_new_composer"] == 2

    for body in ({"items": [], "status": "unavailable"},
                 {"items": [], "meta": {"surfaces": {"meetings": {"status": "unavailable"}}}}):
        try:
            probe_module.run(lambda path, b=body: b)
        except RuntimeError as exc:
            assert str(exc).startswith("bff_surface_unavailable:")
        else:
            raise AssertionError("unavailable surface must fail, not skip")


def test_case_file_research_probe_is_executable_owned_and_skips_without_variables(tmp_path):
    found = {p["id"]: p for p in stage.discover_probes(_CF_PATH.parent)}
    entry = found["probe:case-file-research-evidence"]
    assert entry["owner"] == "CASE-FILE-EVIDENCE-REAL-QUESTION-20261210" and entry["executable"]
    run = subprocess.run([str(_CF_PATH)], capture_output=True, text=True, timeout=30, check=False,
                         env={"PATH": os.environ["PATH"]})
    assert run.returncode == 77 and "ACCEPTANCE_BFF_URL" in run.stdout


def test_case_file_probe_main_exits_77_while_no_new_case_file_exists(monkeypatch, capsys):
    module = _case_file_probe()
    for k, v in (("ACCEPTANCE_BFF_URL", "http://bff.invalid"), ("ACCEPTANCE_VIEWER_CLIENT_ID", "id"),
                 ("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(module, "_request", lambda request: (
        {"access_token": "t"} if request.full_url.endswith("/bff/auth/dev-login") else {"items": []}))
    code = module.main()
    report = json.loads(capsys.readouterr().out)
    assert code == 77 and report["reason"] == module.NO_CASE_FILE


# --- unobserved pool changes are pending (PROBE-MEMBER-BOOK-UNOBSERVED-MEMBER-PENDING-20261207) -----
def _oo_pool(version, members):
    return {"pool_version": version, "members": [
        {"artifact_ref": ref, "checksum": f"sha-{ref}", "stage": stage, "risk_weight": weight}
        for ref, stage, weight in members]}


def _oo_pool_detail(current, versions, *, mvb, books=None, rows=None, lifecycle="paper_running"):
    detail = _oo_detail(books or {}, lifecycle=lifecycle, members=[])
    pool = detail["data"]["strategyPool"]
    pool["current"] = current
    pool["versions"] = versions
    if rows is not None:
        pool["memberVirtualBooks"] = rows
    from datetime import datetime, timedelta, timezone
    mvb = {"observed_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), **mvb}
    detail["meta"]["surfaces"]["member_virtual_books"] = mvb
    return detail


def _oo_ok_row(ref, latest="2026-11-30"):
    return {"artifact_ref": ref, "status": "ok", "reason": None,
            "book": _oo_book(latest, [_oo_fill("2026-11-27", 217.5)])}


def _oo_mismatch_surface(observed):
    return {"status": "unavailable", "reason": "cycle_pool_snapshot_mismatch", "observed_pool_version": observed}


def _oo_run(details):
    return _official_open_probe().run(_oo_fetch(details, _oo_hosted_bff())[0])

def _oo_changed(current_members, observed_members, observed=15, current_version=16):
    return _oo_pool_detail(_oo_pool(current_version, current_members),
                           [_oo_pool(observed, observed_members), _oo_pool(current_version, current_members)],
                           mvb=_oo_mismatch_surface(observed))


def test_official_open_probe_removal_only_change_is_pending_and_exits_77_without_other_failures():
    detail = _oo_changed([("a", "removed", 0.1)], [("a", "active", 0.1)])
    report = _oo_run({_OO_PID: detail})
    assert report["pending"] == {_OO_PID: ["pool_changed_after_observation:observed_v15:current_v16"]}
    assert report["failed"] == {} and report["results"][_OO_PID] == "pending"
    assert report["books_expected"] == 0 and report["books_checked"] == 0
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == "member_books_pending_the_latest_official_bar"


def test_official_open_probe_weight_only_change_is_pending():
    detail = _oo_changed([("a", "active", 0.2)], [("a", "active", 0.1)])
    report = _oo_run({_OO_PID: detail})
    assert report["pending"] == {_OO_PID: ["pool_changed_after_observation:observed_v15:current_v16"]}
    assert report["failed"] == {} and report["skipped"] is True


def test_official_open_probe_false_mismatch_and_bad_observed_versions_fail():
    same = [("a", "active", 0.1)]
    report = _oo_run({_OO_PID: _oo_changed(same, same)})
    assert report["failed"] == {_OO_PID: ["member_virtual_books_false_mismatch:observed_v15"]}
    changed = ([("a", "removed", 0.1)], [("a", "active", 0.1)])
    missing = _oo_changed(*changed)
    del missing["meta"]["surfaces"]["member_virtual_books"]["observed_pool_version"]
    unknown = _oo_changed(*changed, observed=9)
    unknown["data"]["strategyPool"]["versions"] = [_oo_pool(16, changed[0])]
    for detail in (missing, unknown, _oo_changed(*changed, observed=16), _oo_changed(*changed, observed=17)):
        report = _oo_run({_OO_PID: detail})
        assert report["passed"] is False and report["skipped"] is False and _OO_PID in report["failed"]
        assert report["pending"] == {}


def test_official_open_probe_member_admitted_after_observation_is_pending_while_other_rows_are_judged():
    current = _oo_pool(16, [("a", "active", 0.1), ("b", "active", 0.1)])
    rows = [_oo_ok_row("a"), {"artifact_ref": "b", "status": "unavailable",
                              "reason": "member_not_in_latest_observation", "book": None}]
    mvb = {"status": "unavailable", "reason": "member_books_incomplete", "observed_pool_version": 15}
    detail = _oo_pool_detail(current, [_oo_pool(15, [("a", "active", 0.1)]), current], mvb=mvb, rows=rows)
    report = _oo_run({_OO_PID: detail})
    assert report["failed"] == {}
    assert report["pending"] == {_OO_PID: ["b:not_in_latest_observation:observed_v15:current_v16"]}
    assert report["books_checked"] == 1 and report["skipped"] is True and report["passed"] is False
    # the ok row is still judged: a null open without a reason fails it
    bad = _oo_book("2026-11-30", [_oo_fill("2026-11-27", None, False)])
    rows[0] = {"artifact_ref": "a", "status": "ok", "reason": None, "book": bad}
    report = _oo_run({_OO_PID: _oo_pool_detail(current, [_oo_pool(15, [("a", "active", 0.1)]), current],
                                               mvb=mvb, rows=rows)})
    assert report["passed"] is False and _OO_PID in report["failed"]


def test_official_open_probe_not_in_latest_observation_row_for_an_observed_member_fails():
    current = _oo_pool(16, [("a", "active", 0.1), ("b", "active", 0.1)])
    rows = [_oo_ok_row("a"), {"artifact_ref": "b", "status": "unavailable",
                              "reason": "member_not_in_latest_observation", "book": None}]
    mvb = {"status": "unavailable", "reason": "member_books_incomplete", "observed_pool_version": 15}
    observed = _oo_pool(15, [("a", "active", 0.1), ("b", "active", 0.1)])
    report = _oo_run({_OO_PID: _oo_pool_detail(current, [observed, current], mvb=mvb, rows=rows)})
    assert report["passed"] is False and report["skipped"] is False
    assert "member_book_unavailable:b:member_not_in_latest_observation" in report["failed"][_OO_PID]
    assert report["pending"] == {}


def test_official_open_probe_empty_current_pool_is_no_active_members_and_exits_77_when_alone():
    empty = _oo_pool(3, [("a", "removed", 0.1)])
    detail = _oo_pool_detail(empty, [empty], mvb={"status": "ok"}, rows=[])
    report = _oo_run({_OO_PID: detail})
    assert report["results"][_OO_PID] == "no_active_members" and report["no_active_members"] == [_OO_PID]
    assert report["failed"] == {} and report["pending"] == {} and report["books_expected"] == 0
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == "no_member_books_to_check"
    # a book-bearing persona beside it still passes and the empty one is not counted
    both = {_OO_PID: detail, _OO_OTHER: _oo_detail({_OO_REF: _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.5)])})}
    report = _oo_run(both)
    assert report["passed"] is True and report["books_checked"] == 1 and report["no_active_members"] == [_OO_PID]


def test_official_open_probe_pending_persona_beside_a_failing_book_still_exits_1():
    pending = _oo_changed([("a", "removed", 0.1)], [("a", "active", 0.1)])
    bad = _oo_detail({_OO_REF: _oo_book("2026-11-30", [_oo_fill("2026-11-27", None, False)])})
    report = _oo_run({_OO_PID: pending, _OO_OTHER: bad})
    assert report["passed"] is False and report["skipped"] is False
    assert _OO_OTHER in report["failed"] and _OO_PID in report["pending"]


def test_official_open_probe_docstring_describes_the_new_states():
    doc = _official_open_probe().__doc__
    for text in ("pool_changed_after_observation", "not_in_latest_observation", "no_active_members",
                 "no_member_books_to_check", "official_watermark_stale", "observation_stale"):
        assert text in doc


# --- own-watermark judging (PROBE-MEMBER-BOOK-OFFICIAL-OPEN-OWN-WATERMARK-20261210) ---------------------
_OO_NOW = "2026-12-10T11:00:00+00:00"


def _oo_own_run(book, *, observed_at="2026-12-10T10:09:36Z", journeys=None, personas=None, shipped=True):
    from datetime import datetime
    details = {_OO_PID: _oo_detail({_OO_REF: book}, observed_at=observed_at)}
    details.update(personas or {})
    probe_module = _official_open_probe(shipped=shipped)
    fetch, seen = _oo_fetch(details, journeys)
    return probe_module.run(fetch, now=datetime.fromisoformat(_OO_NOW)), seen


def _oo_1210_book(fills=None, **kw):
    return _oo_book("2026-12-09", fills if fills is not None else [_oo_fill("2026-12-08", 97.0, symbol="0050.TWSE"),
                                                                 _oo_fill("2026-12-09", 98.0, symbol="0050.TWSE")], **kw)


def test_official_open_probe_judges_the_1210_book_by_its_own_watermark_without_a_receipt():
    """2026-12-10: watermark 2026-12-09, newest fill 2026-12-09, observed 10:09:36Z; the 10:54Z receipt of the
    source (1 TPEx row of the day) is no longer read at all."""
    report, seen = _oo_own_run(_oo_1210_book())
    assert report["passed"] is True and report["books_checked"] == 1 and report["pending"] == {}
    assert report["failed"] == {} and "official_receipt" not in report and "target_official_bar" not in report
    assert all(path.startswith(("/bff/personas", "/bff/management/trade-journeys")) for path in seen)


def test_official_open_probe_fails_a_null_open_older_than_the_watermark_of_the_1210_book():
    bad = _oo_1210_book([_oo_fill("2026-12-08", None, False, symbol="0050.TWSE"),
                         _oo_fill("2026-12-09", 98.0, symbol="0050.TWSE")])
    report, _ = _oo_own_run(bad)
    assert report["passed"] is False and report["failed"][_OO_PID] == [
        f"open_not_completed:{_OO_REF}:0050.TWSE:2026-12-08:reason=no_open_price"]


def test_official_open_probe_pends_a_watermark_two_sessions_behind_its_fills():
    book = _oo_book("2026-12-07", [_oo_fill("2026-12-08", 97.0), _oo_fill("2026-12-09", 98.0),
                                   _oo_fill("2026-12-10", 99.0)])
    report, _ = _oo_own_run(book)
    assert report["skipped"] is True and report["reason"] == "member_books_pending_the_latest_official_bar"
    assert report["pending"] == {_OO_PID: [
        f"{_OO_REF}:official_watermark_behind_fills:latest_official_bar=2026-12-07:second_newest_fill_session=2026-12-09"]}
    # one session behind (the newest session still waits for its bar) is judged
    book = _oo_book("2026-12-09", [_oo_fill("2026-12-08", 97.0), _oo_fill("2026-12-09", 98.0),
                                   _oo_fill("2026-12-10", None, False)], unresolved=[])
    report, _ = _oo_own_run(book)
    assert report["passed"] is True and report["pending"] == {}


def test_official_open_probe_pends_a_missing_or_old_watermark_by_name():
    for latest, shown in ((None, "missing"), ("2026-12-02", "2026-12-02")):
        report, _ = _oo_own_run(_oo_book(latest, []))
        assert report["pending"] == {_OO_PID: [
            f"{_OO_REF}:official_watermark_stale:latest_official_bar={shown}:minimum=2026-12-03"]}
        assert report["skipped"] is True and report["books_checked"] == 0


def test_official_open_probe_pends_an_observation_five_days_old_or_missing():
    report, _ = _oo_own_run(_oo_1210_book(), observed_at="2026-12-05T11:00:00Z")
    assert report["pending"] == {_OO_PID: [
        f"{_OO_REF}:observation_stale:observed_at=2026-12-05T11:00:00+00:00:oldest_accepted=2026-12-06T11:00:00+00:00"]}
    assert report["skipped"] is True and report["books_checked"] == 0
    report, _ = _oo_own_run(_oo_1210_book(), observed_at=None)
    assert report["pending"] == {_OO_PID: [
        f"{_OO_REF}:observation_stale:observed_at=missing:oldest_accepted=2026-12-06T11:00:00+00:00"]}
    report, _ = _oo_own_run(_oo_1210_book(), observed_at="2026-12-06T11:00:00Z")  # exactly 4 days: judged
    assert report["passed"] is True


def test_official_open_probe_fails_a_fill_price_that_differs_from_the_settlement_with_own_watermark():
    book = _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.0)])
    report, _ = _oo_own_run(book, journeys=_oo_hosted_bff(), shipped=False, observed_at="2026-12-08T11:00:00Z")
    assert report["passed"] is False and report["failed"][_OO_PID] == [
        f"fill_price_not_settlement:{_OO_REF}:2317.TW:2026-11-27:member=217.0:settlement=217.5"]


def test_official_open_probe_passes_two_empty_pools_beside_one_checked_book():
    empty = _oo_pool(3, [("a", "removed", 0.1)])
    empty_detail = _oo_pool_detail(empty, [empty], mvb={"status": "ok"}, rows=[])
    report, _ = _oo_own_run(_oo_1210_book(), personas={_OO_OTHER: empty_detail, "persona-3": empty_detail})
    assert report["passed"] is True and report["books_checked"] == 1
    assert report["no_active_members"] == sorted([_OO_OTHER, "persona-3"])


def test_official_open_probe_has_no_source_receipt_code_and_the_docstring_states_the_new_rule():
    shipped = _official_open_probe(shipped=True)
    for gone in ("FIXED_INSTANT", "official_source_receipt", "OFFICIAL_CONNECTOR_ID", "INGEST_JOB_DETAIL",
                 "DATA_SOURCES_LIST", "NO_BOOK", "_evaluate_receipt_snapshot"):
        assert not hasattr(shipped, gone), gone
    text = _OO_PATH.read_text()
    assert "/data-sources" not in text and "job-ingest" not in text and "/runs" not in text.replace("trade-journeys", "")
    assert shipped.MIN_WATERMARK == "2026-12-03" and shipped.MAX_OBSERVATION_AGE_DAYS == 4
    doc = " ".join(shipped.__doc__.split())
    assert "its own official watermark" in doc and "official_open.latest_official_bar" in doc
    assert "Nothing is compared with any data source receipt" in doc



def test_agora_viz_v22_probe_is_discovered_owned_and_executable():
    probes = {p["id"]: p for p in stage.discover_probes(Path(__file__).resolve().parents[1] / "scripts" / "acceptance")}
    entry = probes["probe:agora-viz-v22-hosted-acceptance"]
    assert entry["owner"] == "AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207" and entry["executable"]


def test_agora_viz_v22_probe_skips_without_urls_and_never_claims_acceptance(tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    res = subprocess.run([sys.executable, str(root / "scripts/acceptance/agora-viz-v22-hosted-acceptance")],
                         env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == stage.SKIP_EXIT


def test_default_probe_dirs_discover_both_acceptance_locations():
    root = Path(__file__).resolve().parents[1]
    ids = {p["id"] for p in stage.discover_probes_in([root / d for d in stage.DEFAULT_PROBE_DIRS])}
    assert "probe:agora-viz-v22-hosted-acceptance" in ids
    assert "probe:daily-bars-volume" in ids


_RD_PATH = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "case-file-research-demand-evidence"


def _rd_probe():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    loader = SourceFileLoader("case_file_research_demand_evidence_probe", str(_RD_PATH))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _rd_row(ref_id, kind, demands, redacted=False, *, verified=False):
    """Row in the real cited_evidence shape (_parse_string_ref): search excerpts are knowledge_object/evidence_item."""
    source_id = ref_id.split(":", 2)[2] if ref_id.count(":") >= 2 else ref_id
    if kind == "search_excerpt":
        kind, owner = ("knowledge_object" if source_id.startswith("ko-") else "evidence_item"), "search"
    else:
        kind, owner = kind, "memory"
    return {"id": ref_id, "ref_id": ref_id, "ref_kind": kind, "source_owner": owner, "cited_as": [ref_id],
            "redacted": redacted,
            "cited_by": [{"entity_type": "research_demand", "entity_ref": d, "time": t, "source": "research_demands",
                          **({"search_excerpt_status": "verified"} if verified else {})} for d, t in demands]}


def _rd_page(rows, *, total=None, token=None, truncated=False):
    return {"data": {"items": rows, "summary": {"complete": not truncated, "references_truncated": truncated},
                     "sources": {"research_demands": {"status": "ok", "truncated": False}}},
            "page_info": {"next_page_token": token, "total": len(rows) if total is None else total}}


def test_rd_case_file_probe_passes_on_post_release_non_test_excerpt_and_sends_no_search():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    seen = []
    rows = [_rd_row("evidence:search_excerpt:ko-news-1", "search_excerpt", [("rd-new", "2026-12-09T01:00:00Z")], verified=True),
            _rd_row("evidence:search_excerpt:ko-old", "search_excerpt", [("rd-old", "2026-12-07T01:00:00Z")], verified=True),
            _rd_row("evidence:search_excerpt:urn:pantheon:l12-e2e:h", "search_excerpt",
                    [("rd-e2e", "2026-12-09T02:00:00Z")], verified=True),
            _rd_row("memory:memory_lesson:m1", "memory_lesson", [("rd-new", "2026-12-09T01:00:00Z")])]

    def fetch(path):
        seen.append(path)
        return _rd_page(rows)
    report = module.run(fetch, after)
    assert report["passed"] and not report["skipped"]
    assert report["cited"] == [{"demand_id": "rd-new", "excerpt_ref_ids": ["evidence:search_excerpt:ko-news-1"],
                                "excerpt_count": 1}]
    assert seen == ["/bff/management/evidence?scope=cited&cited_source=research_demands&page_size=100"]
    assert report["counts_complete"]


def test_rd_case_file_probe_matches_real_compose_cited_evidence_rows():
    from services.control_plane.bff.management_read_models import cited_evidence as ce

    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    refs = ["evidence:search_excerpt:ko-evi-abc123", "evidence:search_excerpt:news-1"]
    cits = [ce.Citation(ref=r, entity_type="research_demand", entity_ref="rd-new", label=None, route_href=None,
                        time="2026-12-09T01:00:00Z") for r in refs]
    ctx = ce.CitedReadContext(identity=None, tenant_id="t", is_operator=True, caller_user_id="u", read_store=None,
                              snapshot_at="2026-12-09T02:00:00Z")
    out = ce.compose_cited_evidence(ctx, readers={"research_demands": lambda c: ce.SourceResult(citations=cits, read_count=2)})
    items = out["items"] if "items" in out else out["data"]["items"]
    assert {r["ref_kind"] for r in items} == {"knowledge_object", "evidence_item"}
    report = module.run(lambda path: out, after)
    assert not report["passed"] and report["citation_counts"]["unresolved"] == 2
    for citation in cits:
        citation.search_excerpt_status = "verified"
    verified = ce.compose_cited_evidence(ctx, readers={"research_demands": lambda c: ce.SourceResult(citations=cits)})
    report = module.run(lambda path: verified, after)
    assert report["passed"] and not report["skipped"] and report["cited"][0]["excerpt_count"] == 2


def test_rd_case_file_probe_uses_bff_verified_counts_when_redacted():
    from services.control_plane.bff.management_read_models import cited_evidence as ce

    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    refs = [f"evidence:search_excerpt:ko-red-{i}" for i in range(8)]
    redact_all = lambda items: ([{"required_capability": "artifact.read", "reason": "missing"} for _ in items], len(items))  # noqa: E731
    ctx = ce.CitedReadContext(identity=None, tenant_id="t", is_operator=False, caller_user_id="v", read_store=None,
                              snapshot_at="2026-12-24T12:00:00Z")

    def build(status):
        cits = [ce.Citation(ref=r, entity_type="research_demand", entity_ref="rd-new", label=None, route_href=None,
                            time="2026-12-24T10:10:32Z", search_excerpt_status=status) for r in refs]
        return ce.compose_cited_evidence(
            ctx, readers={"research_demands": lambda c: ce.SourceResult(citations=cits, read_count=1)},
            redact=redact_all,
        )

    ok_out = build("verified")
    assert all(row["redacted"] for row in ok_out["data"]["items"])
    assert "search_excerpt_status" not in json.dumps(ok_out)
    ok_report = module.run(lambda path: ok_out, after)
    assert ok_report["passed"] and ok_report["citation_counts"]["redacted"] == 8
    assert ok_report["citation_counts"]["visible"] == 0
    assert ok_report["verified_search_excerpt_count"] == 8 and "rd-new" not in str(ok_report)

    zero_report = module.run(lambda path: build(None), after)
    assert not zero_report["passed"] and zero_report["reason"] == "no_verified_search_excerpt"
    assert zero_report["verified_search_excerpt_count"] == 0


def test_rd_case_file_probe_skips_without_post_release_citation_and_fails_without_excerpt():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    page = lambda rows: (lambda path: _rd_page(rows))
    none_yet = module.run(page([_rd_row("evidence:search_excerpt:x", "search_excerpt",
                                        [("rd-old", "2026-12-07T01:00:00Z")])]), after)
    assert none_yet["skipped"] and not none_yet["passed"] and none_yet["reason"] == module.NO_DEMAND
    memory_only = module.run(page([_rd_row("memory:memory_lesson:m1", "memory_lesson",
                                           [("rd-new", "2026-12-09T01:00:00Z")])]), after)
    assert not memory_only["skipped"] and not memory_only["passed"]


def test_rd_case_file_probe_paginates_and_fails_closed_when_demand_source_not_ok():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    pages = {module.PATH: _rd_page([_rd_row("facts:other:1", "other", [])], total=2, token="t2"),
             module.PATH + "&page_token=t2": _rd_page([
                 _rd_row("evidence:search_excerpt:k", "search_excerpt",
                         [("rd-new", "2026-12-09T01:00:00Z")], verified=True)], total=2)}
    report = module.run(pages.__getitem__, after)
    assert report["passed"]
    bad = _rd_page([])
    bad["data"]["summary"].update(incomplete=True, sources_not_ok=["research_demands"])
    with pytest.raises(RuntimeError, match="research_demands_source_not_ok"):
        module.run(lambda path: bad, after)


@pytest.mark.parametrize("has_demand", [False, True])
def test_rd_case_file_probe_incomplete_negative_never_means_absence(has_demand):
    module = _rd_probe()
    rows = [_rd_row("facts:other:1", "other", [("rd-one", "2026-12-09T01:00:00Z")])] if has_demand else []
    page = _rd_page(rows, truncated=True)
    report = module.run(lambda _: page, module._instant(module.FIXED_AFTER))
    assert not report["passed"] and not report["skipped"] and not report["counts_complete"]
    assert report["reason"] == "incomplete_research_demand_citations"
    assert report["research_demands_citing_after_release"] is None
    assert report["research_demands_citing_non_test_excerpt"] is None
    assert report["observed_demands_citing_after_release"] == int(has_demand)


def test_rd_case_file_probe_rejects_ignored_filter_missing_pages_and_excess_reads():
    module = _rd_probe()
    after = module._instant(module.FIXED_AFTER)
    page = _rd_page([])
    page["data"]["sources"]["meeting_positions"] = {"status": "ok"}
    with pytest.raises(RuntimeError, match="research_demands_scope_unconfirmed"):
        module.run(lambda _: page, after)
    with pytest.raises(RuntimeError, match="research_demands_scope_unconfirmed"):
        module.run(lambda _: {"data": {"items": []}}, after)
    with pytest.raises(RuntimeError, match="inconsistent_cited_pagination"):
        module.run(lambda _: _rd_page([], total=1), after)

    row = _rd_row("facts:other:1", "other", [("rd-one", "2026-12-09T01:00:00Z")])
    pages = [_rd_page([row], total=2, token="1"), _rd_page([row], total=2)]
    report = module.run(lambda _: pages.pop(0), after)
    assert report["citation_counts"]["non_search"] == 1 and not report["counts_complete"]
    assert not report["passed"] and not report["skipped"]

    seen = []

    def fetch(path):
        seen.append(path)
        return _rd_page([_rd_row(f"facts:other:{len(seen)}", "other", [])], total=51, token=str(len(seen)))

    with pytest.raises(RuntimeError, match="pagination_exceeded"):
        module.run(fetch, after)
    assert len(seen) == 50


def test_rd_case_file_probe_is_executable_owned_and_skips_without_variables():
    found = {p["id"]: p for p in stage.discover_probes(_RD_PATH.parent)}
    entry = found["probe:case-file-research-demand-evidence"]
    assert entry["owner"] == "RD-CASE-FILE-SEARCH-GRANT-20261208" and entry["executable"]
    run = subprocess.run([str(_RD_PATH)], capture_output=True, text=True, timeout=30, check=False,
                         env={"PATH": os.environ["PATH"]})
    assert run.returncode == 77 and "ACCEPTANCE_BFF_URL" in run.stdout


def test_rd_case_file_probe_rejects_invalid_override(monkeypatch, capsys):
    module = _rd_probe()
    for k, v in (("ACCEPTANCE_BFF_URL", "http://bff.invalid"), ("ACCEPTANCE_VIEWER_CLIENT_ID", "id"),
                 ("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret"), ("ACCEPTANCE_RD_CASE_FILE_AFTER", "not-a-time")):
        monkeypatch.setenv(k, v)
    assert module.main() == 1
    assert "ACCEPTANCE_RD_CASE_FILE_AFTER" in capsys.readouterr().out


def _oo_legacy_journeys(entries):
    """entries: {journey_id: (symbol, target_bar_start|None, occurred_at|None, price)} served as listing + detail."""
    def journeys(path):
        if path.startswith("/bff/management/trade-journeys?"):
            return {"data": {"items": [{"journey_id": j, "symbol": e[0], "filled_quantity": 10}
                                       for j, e in entries.items()]},
                    "page_info": {"next_page_token": None}, "meta": {"read_state": "formal"}}
        jid = path.split("?")[0].rsplit("/", 1)[1]
        symbol, target, occurred, price = entries[jid]
        fill = {"event_type": "paper_fill_simulated", "stage_status": "succeeded", "symbol": symbol,
                "price": price, "fill_quantity": 10, "side": "buy"}
        if occurred:
            fill["occurred_at"] = occurred
        decision = {"execution_target_bar_start": target} if target else {}
        return {"data": {"symbol": symbol, "read_state": "formal",
                          "stage_events": {"fill_management": fill, "trade_decision": decision}},
                "meta": {"read_state": "formal"}}
    return journeys


_OO_LEGACY = ("0050.TWSE", None, "2026-11-23T23:34:52Z", 190.0)
_OO_NEW = {"tj_a": ("0050.TWSE", "2026-11-27T09:00:00+08:00", "2026-11-28T06:18:23Z", 92.8),
           "tj_b": ("0050.TWSE", "2026-12-03T09:00:00+08:00", "2026-12-03T06:18:23Z", 97.1)}


def _oo_legacy_run(fills, entries, latest="2026-12-03"):
    probe_module = _official_open_probe()
    book = _oo_book(latest, fills)
    for f in book["fills"]:
        f.setdefault("symbol", "0050.TW")
    book["fills"] = [{**f, "symbol": "0050.TWSE"} for f in book["fills"]]
    return probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})}, _oo_legacy_journeys(entries))[0])


def test_official_open_probe_skips_legacy_journeys_and_fills_before_the_attribution_start():
    fills = [_oo_fill("2026-11-24", 180.0, symbol="0050.TWSE"), _oo_fill("2026-11-27", 92.8, symbol="0050.TWSE"),
             _oo_fill("2026-12-03", 97.1, symbol="0050.TWSE")]
    report = _oo_legacy_run(fills, {"tj_old": _OO_LEGACY, **_OO_NEW})
    assert report["failed"] == {}, report["failed"]
    assert report["legacy_not_settlement_judged"][_OO_PID] == {
        "legacy_journeys_skipped": 1, "legacy_fills_not_settlement_judged": 1}


def test_official_open_probe_still_compares_fills_on_or_after_the_attribution_start():
    fills = [_oo_fill("2026-11-27", 92.0, symbol="0050.TWSE")]
    report = _oo_legacy_run(fills, {"tj_old": _OO_LEGACY, **_OO_NEW})
    assert report["failed"][_OO_PID] == [
        f"fill_price_not_settlement:{_OO_REF}:0050.TWSE:2026-11-27:member=92.0:settlement=92.8"]


def test_official_open_probe_blocks_a_targetless_journey_filled_after_the_boundary_or_without_occurred_at():
    fills = [_oo_fill("2026-11-27", 92.8, symbol="0050.TWSE")]
    for bad in (("0050.TWSE", None, "2026-11-27T01:00:00Z", 190.0), ("0050.TWSE", None, None, 190.0)):
        report = _oo_legacy_run(fills, {"tj_bad": bad, **_OO_NEW})
        assert report["failed"][_OO_PID] == [
            f"settlement_unverified:{_OO_REF}:0050.TWSE:2026-11-27:target_session_missing:tj_bad"]


def test_official_open_probe_still_fails_an_unfilled_pre_boundary_fill_without_a_reason():
    fills = [_oo_fill("2026-11-24", None, False, symbol="0050.TWSE")]
    report = _oo_legacy_run(fills, {"tj_old": _OO_LEGACY, **_OO_NEW})
    assert any(f.startswith(f"open_not_completed:{_OO_REF}:0050.TWSE:2026-11-24") for f in report["failed"][_OO_PID])


# --- release vs state probes (DEV-ACCEPTANCE-RELEASE-VS-STATE-PROBES-20261209) ---

REPO = Path(__file__).resolve().parents[1]
VERDICT_FIXTURES = ("48108108342", "48149274124")


def _state():
    return stage.load_state_probes(REPO / "acceptance" / "state_probes.json")


def test_state_probe_ids_match_probe_files_with_owner():
    state = _state()
    probes = {p["id"].removeprefix("probe:"): p for p in stage.discover_probes_in(
        [REPO / d for d in stage.DEFAULT_PROBE_DIRS])}
    assert state and set(state) <= set(probes), sorted(set(state) - set(probes))
    for key, entry in state.items():
        assert entry["owner"] == probes[key]["owner"] and entry["reason"]


def test_load_state_probes_rejects_bad_documents(tmp_path):
    path = tmp_path / "s.json"
    good = {"schemaVersion": stage.STATE_PROBES_SCHEMA, "probes": [{"id": "a", "owner": "OWN-1", "reason": "r"}]}
    path.write_text(json.dumps(good))
    assert list(stage.load_state_probes(path)) == ["a"]
    for bad in ({**good, "schemaVersion": "x"},
                {**good, "probes": [{"id": "a", "owner": "OWN-1", "reason": ""}]},
                {**good, "probes": good["probes"] * 2}):
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            stage.load_state_probes(path)
    assert stage.load_state_probes(tmp_path / "missing.json") == {}


def test_release_mode_does_not_execute_state_probes_and_names_them(tmp_path):
    probes_dir = tmp_path / "probes"
    probes_dir.mkdir()
    probe(probes_dir, "rel", "#!/bin/sh\n# acceptance-owner: OWN-REL\nexit 0\n")
    probe(probes_dir, "st", "#!/bin/sh\n# acceptance-owner: OWN-ST\nexit 1\n")
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"schemaVersion": stage.STATE_PROBES_SCHEMA,
                                      "probes": [{"id": "st", "owner": "OWN-ST", "reason": "waits for the daily cycle"}]}))
    verdict_file = tmp_path / "v.json"
    cmd = [sys.executable, str(Path(stage.__file__)), "run",
           "--probes-dir", str(probes_dir), "--state-probes", str(state_file),
           "--backend-sha", SHA_A, "--frontend-sha", SHA_B, "--fe-url", "http://127.0.0.1:9", "--bff-url", "http://127.0.0.1:9",
           "--verdict-out", str(verdict_file)]
    subprocess.run(cmd, check=True, capture_output=True, cwd=tmp_path)
    verdict = json.loads(verdict_file.read_text())
    ids = {c["id"] for c in verdict["checks"]}
    assert "probe:rel" in ids and "probe:st" not in ids
    assert [item["id"] for item in verdict["stateProbes"]] == ["st"]
    assert verdict["stateProbes"][0]["owner"] == "OWN-ST"


@pytest.mark.parametrize("run_id", VERDICT_FIXTURES)
def test_recorded_release_verdicts_pass_once_state_probes_are_classified(run_id):
    evidence = json.loads((REPO / "docs/deployment/evidence/DEV-ACCEPTANCE-RELEASE-VS-STATE-PROBES-20261209/evidence.json").read_text())
    recorded = evidence["recordedVerdicts"][run_id]
    assert recorded["acceptance"] == "failed"
    state = _state()
    failed_ids = {c["id"].removeprefix("probe:") for c in recorded["checks"] if c["status"] == "failed"}
    assert failed_ids and failed_ids <= set(state)  # every failed probe waits for state, not for the release
    release, moved = [], []
    for item in recorded["checks"]:
        (moved if item["id"].removeprefix("probe:") in state and item["kind"] == "probe" else release).append(item)
    assert stage.verdict_status(release) == "passed"
    assert {m["id"].removeprefix("probe:") for m in moved} >= failed_ids


def _served(backend=SHA_A, frontend=SHA_B):
    def fetch(url):
        if url.endswith("/bff/version"):
            return {"source_commit_sha": backend}
        return {"frontendSha": frontend, "bffCommit": backend, "deploymentState": "accepted"}
    return fetch


def _state_run(tmp_path, fetch):
    probe(tmp_path, "st", "#!/bin/sh\n# acceptance-owner: OWN-ST\n[ \"$ACCEPTANCE_BACKEND_SHA\" = " + SHA_A + " ]\n")
    return stage.run_state(state_probes=stage.discover_probes(tmp_path), fe_url="https://fe", bff_url="https://bff",
                           base_env=dict(os.environ), fetch=fetch)


@pytest.mark.parametrize("name,exit_code,report,expected", [
    ("paper-risk-journey", 77, {"failed": ["no_fresh_governed_decision:private-persona"],
                                "pending": ["no_fresh_governed_decision:private-persona",
                                            "no_fresh_pre_broker_rejection_with_amounts"]},
     ["no_fresh_governed_decision", "no_fresh_pre_broker_rejection_with_amounts"]),
    ("paper-risk-journey", 1, {"failed": ["private-persona:active_tenant_binding_missing",
                                          "source_read_failed:private-event:private-error",
                                          "private-unknown"]},
     ["active_tenant_binding_missing", "source_read_failed"]),
    ("discovery-pipeline", 1, {"stages": [
        {"stage": "external_records", "status": "passed", "reason": "ignored"},
        {"stage": "hypothesis_cards", "status": "failed", "reason": "no_verified_hypothesis_card_last_24h:private"},
        {"stage": "template_search", "status": "failed", "reason": "last_search_unavailable:private"},
        {"stage": "gate_attempts", "status": "failed", "reason": "private_code"},
        {"stage": "templates_evaluated", "status": "failed", "reason": "unreadable:templates_evaluated:private"},
        {"stage": "private_stage", "status": "failed", "reason": "unreadable"},
    ]}, ["hypothesis_cards:no_verified_hypothesis_card_last_24h", "template_search:last_search_unavailable",
         "gate_attempts:other", "templates_evaluated:unreadable:templates_evaluated"]),
])
def test_state_reasons_survive_real_subprocess_clipping(tmp_path, name, exit_code, report, expected):
    secret = "private-viewer-secret"
    first = json.dumps({**report, "values": "x" * 4000 + secret + "z" * 1987})
    output = first + ("\nVERDICT failed" if name == "discovery-pipeline" else "")
    probe(tmp_path, name, f"#!/usr/bin/env python3\n# acceptance-owner: TEST\nprint({output!r})\nexit({exit_code})\n")
    outcome = stage.run_state(state_probes=stage.discover_probes(tmp_path), fe_url="fe", bff_url="bff",
                              base_env={"PATH": os.defpath, "ACCEPTANCE_VIEWER_CLIENT_SECRET": secret},
                              fetch=_served())
    verdict = stage.build_state_verdict(outcome, state={}, run={})
    row, = verdict["probes"]
    assert row["reasonCodes"] == expected
    assert row["exit_code"] == exit_code
    assert row["detail"] == output.replace(secret, "[redacted]")[-2000:]
    assert "private" not in json.dumps(verdict)
    if exit_code == 77:
        assert (
            row["status"] == "skipped"
            and verdict["acceptance"] == "pending"
            and verdict["pendingReason"] == "all_probes_skipped"
            and verdict["pendingDetail"]
            and verdict["skipped"] == [{"id": row["id"], "owner": row["owner"], "exit_code": 77}]
            and not verdict["failed"]
        )
    else:
        assert row["status"] == verdict["acceptance"] == "failed" and verdict["failed"] == [row]


def test_state_reason_bounds_and_invalid_reports():
    name = "probe:paper-risk-journey"
    for output in ("not JSON", "[]", '{"failed":1}', '{"failed":[{},null]}', "[" * 2000):
        assert stage._reason_codes(name, output) == []
    report = json.dumps({"failed": ["http_" + str(n) for n in range(400, 500)]})
    assert len(stage._reason_codes(name, report)) == stage.MAX_REASON_CODES
    assert stage._reason_codes(name, "x" * (stage.MAX_REPORT_CHARS + 1)) == ["report_too_large"]


def test_private_state_inputs_are_scoped_to_pinned_entry_points():
    root = Path(stage.__file__).resolve().parents[1]
    probes = stage.discover_probes_in([root / path for path in stage.DEFAULT_PROBE_DIRS])
    targets = {stage.OWNER_PROBE, stage.PROFILE_PROBE, "probe:paper-risk-journey", "probe:persona-tool-gap-intake-readback"}
    probes = [p for p in probes if p["id"] in targets]
    private = {k: "private-" + k for k in stage.OWNER_INPUTS}
    env = {**private, stage.PERSONA_IDS: "private-A, private-B", "ACCEPTANCE_BACKEND_SHA": SHA_A,
           "ACCEPTANCE_FRONTEND_SHA": SHA_B}
    seen = {}

    def runner(argv, received, timeout):
        name = "probe:" + Path(argv[-1]).name
        seen[name] = stage.PRIVATE_INPUTS.intersection(received)
        if seen[name]:
            assert argv[1:4] == ["-I", "-S", "-B"]
        if name == stage.PROFILE_PROBE:
            return 1, json.dumps({"failed": ["private-A"], "personas": {
                "private-A": {"failed": ["persona_scope_invalid"], "pool_id": "private-pool"},
                "private-B": {"approvalId": "private-approval"}}})
        return 1, " ".join(private.values())

    def transport(command, *, stdin_text, env, timeout):
        seen["probe:persona-tool-gap-intake-readback"] = stage.PRIVATE_INPUTS.intersection(env)
        assert "private-" not in command + stdin_text
        return 0, "", ""

    outcome = stage.run_state(state_probes=[], fe_url="fe", bff_url="bff", fetch=_served(),
                              resolve_probes=lambda sha: (probes, {}, {"probeRevision": sha}),
                              base_env=env, runner=runner, container_transport=transport)
    assert seen == {stage.OWNER_PROBE: set(private), stage.PROFILE_PROBE: {stage.PERSONA_IDS},
                    "probe:paper-risk-journey": set(), "probe:persona-tool-gap-intake-readback": set()}
    assert "private-" not in json.dumps(outcome) and "persona_scope_invalid" in json.dumps(outcome)
    for p in probes:
        if p["id"] in (stage.OWNER_PROBE, stage.PROFILE_PROBE):
            for bad in (dict(p, owner="OTHER"), dict(p, path=Path("other") / p["path"].name)):
                assert stage._state_inputs(bad, env, IDENT, SHA_A) == ({}, "input_source_unverified")
            assert stage._state_inputs(p, env, IDENT, None) == ({}, "input_source_unverified")
        if p["id"] == stage.OWNER_PROBE:
            unpaired = {**env, "EVOLUTION_RECOUNT_OWNER_URL": "/"}
            inputs, _ = stage._state_inputs(p, unpaired, IDENT, SHA_A)
            assert "EVOLUTION_RECOUNT_OWNER_TOKEN" not in inputs
            assert "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN" in inputs


def test_state_mode_runs_listed_probes_against_served_pair(tmp_path):
    outcome = _state_run(tmp_path, _served())
    assert outcome["status"] == "passed" and outcome["served"]["backend_sha"] == SHA_A
    document = stage.build_state_verdict(outcome, state={"st": {"id": "st", "owner": "OWN-ST", "reason": "r"}}, run={})
    assert document["servedPair"] == {"backendSha": SHA_A, "frontendSha": SHA_B}
    assert [(p["id"], p["owner"], p["status"]) for p in document["probes"]] == [("probe:st", "OWN-ST", "passed")]


def test_state_mode_identity_drift_makes_run_pending(tmp_path):
    calls = {"n": 0}

    def drifting(url):
        calls["n"] += 1
        return _served(backend=SHA_A if calls["n"] <= 2 else "c" * 40)(url)

    outcome = _state_run(tmp_path, drifting)
    assert outcome["status"] == "pending" and outcome["reason"] == "identity_changed"


def test_state_mode_unreadable_identity_is_pending_and_failed_probe_fails(tmp_path):
    def broken(url):
        raise OSError("down")

    assert _state_run(tmp_path, broken)["status"] == "pending"
    probe(tmp_path, "bad", "#!/bin/sh\n# acceptance-owner: OWN-B\nexit 3\n")
    outcome = stage.run_state(state_probes=stage.discover_probes(tmp_path), fe_url="https://fe", bff_url="https://bff",
                              base_env=dict(os.environ), fetch=_served())
    assert outcome["status"] == "failed"


def test_state_mode_manifest_and_bff_backend_mismatch_is_pending_without_running_probes(tmp_path):
    def split(url):
        if url.endswith("/bff/version"):
            return {"source_commit_sha": SHA_A}
        return {"frontendSha": SHA_B, "bffCommit": "c" * 40}

    ran = tmp_path / "ran"
    probe(tmp_path, "st", f"#!/bin/sh\n# acceptance-owner: OWN-ST\ntouch {ran}\n")
    outcome = stage.run_state(state_probes=stage.discover_probes(tmp_path), fe_url="https://fe", bff_url="https://bff",
                              base_env=dict(os.environ), fetch=split)
    assert outcome["status"] == "pending" and outcome["reason"] == "identity_split"
    assert outcome["results"] == [] and not ran.exists()


def test_state_mode_identity_error_is_redacted():
    def leaking(url):
        raise OSError("boom TOPSECRETVALUE")

    outcome = stage.run_state(state_probes=[], fe_url="https://fe", bff_url="https://bff",
                              base_env={"ACCEPTANCE_VIEWER_CLIENT_SECRET": "TOPSECRETVALUE"}, fetch=leaking)
    assert outcome["status"] == "pending"
    assert "TOPSECRETVALUE" not in outcome["detail"] and "[redacted]" in outcome["detail"]


def test_state_mode_compose_service_probe_uses_container_transport_with_redaction(tmp_path):
    probe(tmp_path, "cs", "#!/usr/bin/env python3\n# acceptance-owner: OWN-CS\n# acceptance-compose-service: svc-x\nprint('x')\n")
    seen = []

    def transport(remote_command, *, stdin_text, env, timeout):
        seen.append(remote_command)
        return 0, "ok TOPSECRETVALUE", ""

    env = dict(os.environ, ACCEPTANCE_VIEWER_CLIENT_SECRET="TOPSECRETVALUE")
    outcome = stage.run_state(state_probes=stage.discover_probes(tmp_path), fe_url="https://fe", bff_url="https://bff",
                              base_env=env, fetch=_served(), container_transport=transport)
    assert seen and "com.docker.compose.service=svc-x" in seen[0]
    assert "TOPSECRETVALUE" not in json.dumps(outcome["results"])


# --- the settled decision is the one the book fills (MEMBER-BOOK-DECISION-SESSION-MARKS-20261210) -----


def _oo_recorded(tmp_path, symbol, corrected):
    """The served book of a recorded hosted member (2026-12-10) and its paper settlements as journeys."""
    from services.execution.lean_runtime import test_member_book_decision_session as recorded
    from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks

    fixture = recorded.FIXTURE
    path = tmp_path / f"{symbol}-{corrected}.json"
    book = recorded._recorded_book(symbol)
    if not corrected:
        book["official_open"] = {"latest_official_bar": "2026-12-09"}
    recorded._write(path, book)
    if corrected:
        MemberVirtualBooks(path, official_open_source=recorded._fixture_bars()).complete_official_opens()
    [served] = MemberVirtualBooks(path).snapshot()
    runtime = {"0050.TWSE": "rt-3b65a843", "2317.TWSE": "rt-3252fa75", "2330.TWSE": "rt-ad81501b"}[symbol]
    entries, sides = {}, {}
    for number, paper in enumerate(f for f in fixture["paper_fills"] if f["runtime"] == runtime):
        # The settled session is the newest one, up to the recording day, that opened at the fill price.
        session = max(d for d, bar in fixture["prices"][symbol].items()
                      if d <= paper["recorded_at"][:10] and bar["open"] == paper["price"])
        jid = f"tj_{number}"
        entries[jid] = (symbol, f"{session}T09:00:00+08:00", paper["recorded_at"], paper["price"])
        sides[jid] = "buy" if paper["quantity"] > 0 else "sell"
    journeys = _oo_legacy_journeys(entries)

    def fetch_journeys(request):
        body = journeys(request)
        if not request.startswith("/bff/management/trade-journeys?"):
            body["data"]["stage_events"]["fill_management"]["side"] = sides[request.split("?")[0].rsplit("/", 1)[1]]
        return body

    return served, fetch_journeys


@pytest.mark.parametrize("symbol", ["0050.TWSE", "2317.TWSE", "2330.TWSE"])
def test_official_open_probe_fails_the_stored_books_and_passes_the_corrected_ones(tmp_path, symbol):
    probe_module = _official_open_probe(shipped=True)
    reports = {}
    for corrected in (False, True):
        book, journeys = _oo_recorded(tmp_path, symbol, corrected)
        fetch = _oo_fetch({_OO_PID: _oo_detail({_OO_REF: book}, observed_at="2026-12-10T00:00:00Z")}, journeys)[0]
        reports[corrected] = probe_module.run(fetch, now=_oo_dt("2026-12-10T01:00:00Z"))
    assert reports[True]["passed"] is True and reports[True]["failed"] == {}, reports[True]["failed"]
    assert reports[False]["passed"] is False
    assert any(f.startswith(("fill_not_the_settled_decision:", "settled_decision_not_in_book:"))
               for f in reports[False]["failed"][_OO_PID]), reports[False]["failed"]


def test_official_open_probe_does_not_judge_direction_for_several_trading_members(tmp_path):
    probe_module = _official_open_probe(shipped=True)
    book, journeys = _oo_recorded(tmp_path, "2330.TWSE", False)
    detail = _oo_detail({_OO_REF: book, "other": book}, observed_at="2026-12-10T00:00:00Z")
    report = probe_module.run(_oo_fetch({_OO_PID: detail}, journeys)[0], now=_oo_dt("2026-12-10T01:00:00Z"))
    assert report["decision_not_judged_multi_member"] == [_OO_PID]
    assert not any("settled_decision" in f for f in report["failed"].get(_OO_PID, []))


# --- state probes pinned to the served backend revision (DEV-STATE-PROBE-REVISION-20261211) ---

def _git_repo(tmp_path, probe_body):
    repo = tmp_path / "repo"
    (repo / "acceptance" / "probes").mkdir(parents=True)
    (repo / "acceptance" / "helper.py").write_text("VALUE = 1\n")
    path = repo / "acceptance" / "probes" / "st"
    path.write_text("#!/bin/sh\n# acceptance-owner: OWN-ST\n" + probe_body)
    path.chmod(0o755)
    (repo / "acceptance" / "state_probes.json").write_text(json.dumps(
        {"schemaVersion": stage.STATE_PROBES_SCHEMA, "probes": [{"id": "st", "owner": "OWN-ST", "reason": "r"}]}))
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}

    def git(*argv):
        return subprocess.run(["git", "-C", str(repo), *argv], env=env, check=True, capture_output=True,
                              text=True).stdout.strip()
    git("init", "-q", "-b", "dev")
    git("add", "-A")
    git("commit", "-q", "-m", "served")
    served = git("rev-parse", "HEAD")
    return repo, served, git, env


def _offline_runner(repo, *, fetch_ok=True):
    """Runs git/tar for real, but treats the origin fetch as already satisfied (or failing)."""
    def run(argv, env, timeout):
        if "fetch" in argv:
            if not fetch_ok:
                return 128, "unable to access origin"
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/dev", "dev"], check=True)
            return 0, ""
        return stage._run(argv, {**os.environ}, timeout)
    return run


def test_pinned_state_uses_served_revision_probe_not_newer_checkout(tmp_path):
    repo, served, git, _ = _git_repo(tmp_path, "[ \"$ACCEPTANCE_BACKEND_SHA\" = " + SHA_A + " ]\n")
    probe_path = repo / "acceptance" / "probes" / "st"
    probe_path.write_text("#!/bin/sh\n# acceptance-owner: OWN-ST\nexit 9\n")  # newer checkout probe would fail
    git("commit", "-aq", "-m", "newer probe")
    assert git("rev-parse", "HEAD") != served
    runner = _offline_runner(repo)
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=served),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w", runner=runner))
    assert outcome["probeRevision"] == served and outcome["probeSource"] == "served-revision"
    # the served-revision probe compares against SHA_A, the served sha is different: genuine same-revision failure
    assert outcome["status"] == "failed"
    document = stage.build_state_verdict(outcome, state={}, run={})
    assert document["probeRevision"] == served and document["servedPair"]["backendSha"] == served
    assert [p["id"] for p in document["probes"]] == ["probe:st"]


def test_pinned_state_passes_with_served_revision_probe_even_if_checkout_probe_is_newer(tmp_path):
    repo, served, git, _ = _git_repo(tmp_path, "exit 0\n")
    (repo / "acceptance" / "probes" / "st").write_text("#!/bin/sh\n# acceptance-owner: OWN-ST\nexit 9\n")
    git("commit", "-aq", "-m", "newer")
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=served),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w",
                                                            runner=_offline_runner(repo)))
    assert outcome["status"] == "passed", outcome["detail"]


def test_pinned_state_matching_checkout_uses_checkout_without_fetch(tmp_path):
    repo, served, _, _ = _git_repo(tmp_path, "exit 0\n")

    def no_fetch(argv, env, timeout):
        assert "fetch" not in argv
        return stage._run(argv, {**os.environ}, timeout)
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=served),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w", runner=no_fetch))
    assert outcome["status"] == "passed" and outcome["probeSource"] == "checkout"


def test_pinned_state_unavailable_source_is_pending_without_running_probes(tmp_path):
    repo, served, git, _ = _git_repo(tmp_path, "exit 0\n")
    (repo / "x").write_text("x")
    git("add", "-A")
    git("commit", "-q", "-m", "later")
    for runner, why in ((_offline_runner(repo, fetch_ok=False), "fetch"),):
        outcome = stage.run_state(
            state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
            fetch=_served(backend=served),
            resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w", runner=runner))
        assert outcome["status"] == "pending" and outcome["reason"] == "probe_source_unavailable", why
        assert outcome["results"] == []


def test_pinned_state_rejects_revision_off_the_dev_line(tmp_path):
    repo, served, git, _ = _git_repo(tmp_path, "exit 0\n")
    git("checkout", "-q", "-b", "side")
    (repo / "y").write_text("y")
    git("add", "-A")
    git("commit", "-q", "-m", "side")
    side = git("rev-parse", "HEAD")
    git("checkout", "-q", "dev")
    (repo / "z").write_text("z")
    git("add", "-A")
    git("commit", "-q", "-m", "dev tip")
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=side),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w",
                                                            runner=_offline_runner(repo)))
    assert outcome["status"] == "pending" and outcome["reason"] == "probe_source_unavailable"


def test_pinned_state_identity_change_stays_pending_with_probe_revision(tmp_path):
    repo, served, _, _ = _git_repo(tmp_path, "exit 0\n")
    calls = {"n": 0}

    def drifting(url):
        calls["n"] += 1
        return _served(backend=served if calls["n"] <= 2 else "c" * 40)(url)
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ), fetch=drifting,
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w",
                                                            runner=_offline_runner(repo)))
    assert outcome["status"] == "pending" and outcome["reason"] == "identity_changed"
    assert outcome["probeRevision"] == served


def test_pinned_state_materializes_same_revision_scripts_helper_for_existing_caller(tmp_path):
    """A scripts/acceptance caller importing a scripts/ helper runs against the served revision's helper."""
    repo, served, git, _ = _git_repo(tmp_path, "exit 0\n")
    (repo / "scripts" / "acceptance").mkdir(parents=True)
    (repo / "scripts" / "helper_mod.py").write_text("VALUE = 'served'\n")
    caller = repo / "scripts" / "acceptance" / "caller"
    caller.write_text("#!/usr/bin/env python3\n# acceptance-owner: OWN-CALLER\nimport sys\nfrom pathlib import Path\n"
                      "REPO = Path(__file__).resolve().parents[2]\nsys.path.insert(0, str(REPO / 'scripts'))\n"
                      "import helper_mod\nsys.exit(0 if helper_mod.VALUE == 'served' else 9)\n")
    caller.chmod(0o755)
    manifest = repo / "acceptance" / "state_probes.json"
    manifest.write_text(json.dumps({"schemaVersion": stage.STATE_PROBES_SCHEMA, "probes": [
        {"id": "st", "owner": "OWN-ST", "reason": "r"}, {"id": "caller", "owner": "OWN-CALLER", "reason": "r"}]}))
    git("add", "-A")
    git("commit", "-q", "-m", "served with caller")
    served = git("rev-parse", "HEAD")
    (repo / "scripts" / "helper_mod.py").write_text("VALUE = 'newer'\n")
    git("commit", "-aq", "-m", "newer helper")
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=served),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w",
                                                            runner=_offline_runner(repo)))
    assert outcome["status"] == "passed", outcome
    assert any(r["id"] == "probe:caller" and r["status"] == "passed" for r in outcome["results"])


def test_pinned_state_missing_served_manifest_is_pending_not_passed(tmp_path):
    repo, served, git, _ = _git_repo(tmp_path, "exit 0\n")
    git("rm", "-q", "acceptance/state_probes.json")
    git("commit", "-q", "-m", "no manifest")
    served = git("rev-parse", "HEAD")
    outcome = stage.run_state(
        state_probes=[], fe_url="https://fe", bff_url="https://bff", base_env=dict(os.environ),
        fetch=_served(backend=served),
        resolve_probes=lambda sha: stage.load_served_probes(sha, repo=repo, dest=tmp_path / "w",
                                                            runner=_offline_runner(repo)))
    assert outcome["status"] == "pending" and outcome["reason"] == "probe_source_unavailable", outcome
    assert outcome["results"] == []


def test_pinned_state_ships_real_agora_entrypoint_inputs(tmp_path):
    """The actual selected Agora caller + helper find the served revision's storage manifest and git context."""
    repo, _, git, _ = _git_repo(tmp_path, "exit 0\n")
    real = Path(stage.__file__).resolve().parents[1]
    (repo / "scripts" / "acceptance").mkdir(parents=True)
    for rel in ("scripts/acceptance/agora-viz-v22-hosted-acceptance",
                "scripts/verify_agora_viz_v22_hosted_acceptance.py", "docs/operations/storage-manifest.json"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(real / rel, repo / rel)
    git("add", "-A")
    git("commit", "-q", "-m", "agora served")
    served = git("rev-parse", "HEAD")
    (repo / "docs" / "operations" / "storage-manifest.json").write_text("{}")
    git("commit", "-aq", "-m", "newer manifest")
    source = stage.materialize_probe_source(served, repo=repo, dest=tmp_path / "w", runner=_offline_runner(repo))
    root = source["state_probes"].parents[1]
    assert (root / "docs" / "operations" / "storage-manifest.json").read_text() != "{}"
    code = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, 'scripts'); import verify_agora_viz_v22_hosted_acceptance as v; "
         "assert v.STORAGE_MANIFEST.is_file(); "
         f"assert v._git_is_ancestor(v.REPO_ROOT, '{served}', '{served}') is True"],
        cwd=root, capture_output=True, text=True)
    assert code.returncode == 0, code.stderr


# --- offline before/after replacement continuity (PAPER-LEDGER-CARRY-ACROSS-BINDINGS-20261202-DEV) ---


def _continuity_fill(
    event_id: str,
    *,
    binding_id: str,
    runtime_id: str,
    pool_id: str,
    symbol: str,
    quantity: float,
    price: float,
    created_at: str,
    ledger_fill_count: int,
    fee: float = 10.0,
    tax: float = 0.0,
    tenant_id: str = "tenant-dev",
    initial_cash: float = 100000.0,
    paper_account: dict | None = None,
    position_quantity_before: float | None = None,
    position_quantity_after: float | None = None,
    position_quantity: float | None = None,
    cash_before: float | None = None,
    cash_after: float | None = None,
    ledger_cash: float | None = None,
):
    meta = {
        "symbol": symbol,
        "kind": "cash_share",
        "ledger_committed": True,
        "ledger_fill_count": ledger_fill_count,
        "fee": fee,
        "tax": tax,
        "ledger_initial_cash": initial_cash,
    }
    if paper_account is not None:
        meta["paper_account"] = paper_account
    for key, val in (
        ("position_quantity_before", position_quantity_before),
        ("position_quantity_after", position_quantity_after),
        ("position_quantity", position_quantity),
        ("cash_before", cash_before),
        ("cash_after", cash_after),
        ("ledger_cash", ledger_cash),
    ):
        if val is not None:
            meta[key] = float(val)
    return {
        "event_id": event_id,
        "event_type": "paper_fill_simulated",
        "binding_id": binding_id,
        "runtime_binding_id": binding_id,
        "tenant_id": tenant_id,
        "runtime_id": runtime_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "created_at": created_at,
        "metadata": meta,
        "metrics": {"fill_quantity": float(quantity), "fill_price": float(price)},
    }


def _continuity_binding(
    binding_id: str,
    *,
    runtime_id: str,
    pool_id: str,
    persona_id: str,
    status: str,
    effective_at: str,
    tenant_id: str = "tenant-dev",
    deployment_mode: str = "paper",
    retired_at: str | None = None,
    parent_id: str | None = None,
    replacement_kind: str | None = None,
    replacement_binding_id: str | None = None,
):
    meta = {"persona_id": persona_id}
    if tenant_id is not None:
        meta["tenant_id"] = tenant_id
    if parent_id is not None:
        meta["replacement_parent_binding_id"] = parent_id
    if replacement_kind is not None:
        meta["replacement_kind"] = replacement_kind
    rec = {
        "binding_id": binding_id,
        "runtime_id": runtime_id,
        "capital_pool_id": pool_id,
        "deployment_mode": deployment_mode,
        "status": status,
        "effective_at": effective_at,
        "metadata": meta,
    }
    if retired_at is not None:
        rec["retired_at"] = retired_at
    if replacement_binding_id is not None:
        rec["replacement_binding_id"] = replacement_binding_id
    return rec


def _write_continuity_ledger(state_root: Path, binding: dict, catalog: list[dict], history: dict):
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm, paper_account_state_filename,
    )
    state_root.mkdir(parents=True, exist_ok=True)
    path = state_root / paper_account_state_filename(binding)
    algo = PaperExecutionAlgorithm(initial_cash=history["initial_cash"], state_path=str(path))
    assert algo.BindPerformanceAccount(binding, catalog, history=history)
    if not history.get("events"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        earliest_eff = min(
            (str(b.get("effective_at")) for b in catalog
             if b.get("runtime_id") == binding.get("runtime_id") and b.get("effective_at")),
            default=binding["effective_at"],
        )
        payload["ledger_started_at"] = earliest_eff
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        ledger = algo.performance_ledger()
        ledger["ledger_started_at"] = earliest_eff
        return ledger, path
    return algo.performance_ledger(), path


def _build_bff_bundle(
    accounts: list[dict],
    *,
    snapshot_at: str,
    holdings_filters: dict | None = None,
):
    """Build BFF trading-pulse, portfolio-book, and portfolio-book/holdings payloads matching production shapes."""
    tp_rows = []
    pb_rows = []
    pbh_items = []
    fill_times = []
    for acc in accounts:
        binding = acc["binding"]
        ledger = acc["ledger"]
        rid = binding["runtime_id"]
        bid = binding["binding_id"]
        pool_id = binding["capital_pool_id"]
        persona_id = (binding.get("metadata") or {}).get("persona_id")
        tenant_id = (binding.get("metadata") or {}).get("tenant_id")
        fill_count = int(ledger["fill_count"])
        last_fill_at = ledger.get("last_fill_at")
        if last_fill_at:
            fill_times.append(str(last_fill_at))
        raw_positions = (
            ledger.get("positions")
            if "positions" in ledger
            else (ledger.get("instrument_positions") or [])
        )
        raw_inst_positions = ledger.get("instrument_positions")
        inst_list = (
            list(raw_inst_positions.values())
            if isinstance(raw_inst_positions, dict)
            else (raw_inst_positions if isinstance(raw_inst_positions, list) else [])
        )
        avg_by_sym = {
            str(ip.get("symbol")): float(ip["average_entry_price"])
            for ip in inst_list
            if isinstance(ip, dict)
            and ip.get("symbol")
            and isinstance(ip.get("average_entry_price"), (int, float))
            and not isinstance(ip.get("average_entry_price"), bool)
            and float(ip.get("average_entry_price")) > 0
        }
        tp_positions = [
            {
                "symbol": pos["symbol"],
                "quantity": float(pos["quantity"]),
                "average_price": float(
                    avg_by_sym.get(pos["symbol"])
                    or pos.get("average_entry_price")
                    or pos.get("price")
                    or 100.0
                ),
            }
            for pos in raw_positions
            if abs(float(pos.get("quantity", 0.0))) > 1e-12
        ]
        holdings = {p["symbol"]: p["quantity"] for p in tp_positions}
        gross_exposure = sum(
            abs(
                float(pos["quantity"])
                * float(pos.get("price") or pos.get("mark_price") or pos.get("average_entry_price") or 100.0)
            )
            for pos in raw_positions
            if abs(float(pos.get("quantity", 0.0))) > 1e-12
        )
        tp_rows.append({
            "runtime_id": rid,
            "runtime_binding_id": bid,
            "tenant_id": tenant_id,
            "capital_pool_id": pool_id,
            "persona_id": persona_id,
            "deployment_stage": "paper",
            "status": binding["status"],
            "initial_cash": float(ledger["initial_cash"]),
            "cash": float(ledger["cash"]),
            "fill_count": fill_count,
            "total_trades": fill_count,
            "executed_trade_count": fill_count,
            "position_count": len(tp_positions),
            "positions": tp_positions,
            "last_fill": {"at": last_fill_at} if last_fill_at else None,
            "as_of": snapshot_at,
            "telemetry_summary": {
                "runtime_binding_id": bid,
                "deployment_stage": "paper",
                "collected_at": snapshot_at,
                "last_event_at": snapshot_at,
                "projection_updated_at": snapshot_at,
                "executed_trade_count": fill_count,
                "metrics": {"total_trades": fill_count},
                "position_count": len(tp_positions),
                "positions": tp_positions,
                "positions_status": "known",
            },
            "performance_context": {
                "ledger_fill_count": fill_count,
                "initial_cash": float(ledger["initial_cash"]),
                "cash": float(ledger["cash"]),
                "as_of": snapshot_at,
                "last_fill_at": last_fill_at,
                "snapshot_at": snapshot_at,
                "latest_report_at": snapshot_at,
                "source_status": "available",
                "valuation_status": "current",
            },
        })
        pb_rows.append({
            "persona_id": persona_id,
            "runtime_id": rid,
            "runtime_binding_id": bid,
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "status": binding["status"],
            "cash": float(ledger["cash"]),
            "initial_cash": float(ledger["initial_cash"]),
            "gross_exposure": float(gross_exposure),
            "fill_count": fill_count,
            "last_fill_at": last_fill_at,
            "as_of": snapshot_at,
            "valuation_status": "current",
            "currency": "TWD",
        })
        for pos in raw_positions:
            qty = float(pos.get("quantity", 0.0))
            if abs(qty) <= 1e-12:
                continue
            pbh_items.append({
                "holding_id": f"{rid}:{pos['symbol']}",
                "runtime_id": rid,
                "runtime_binding_id": bid,
                "capital_pool_id": pool_id,
                "persona_id": persona_id,
                "symbol": pos["symbol"],
                "instrument_id": f"eq:{pos['symbol'].split('.')[0]}",
                "instrument_kind": "cash_share",
                "multiplier": 1.0,
                "asset_class": "equity",
                "quantity": qty,
                "average_price": float(
                    avg_by_sym.get(pos["symbol"])
                    or pos.get("average_entry_price")
                    or pos.get("price")
                    or 100.0
                ),
                "deployment_stage": "paper",
                "capital_scope": {
                    "stage": "paper",
                    "scope_kind": "paper_ledger",
                    "scope_id": None,
                },
                "positions_status": "available",
                "source_status": "ok",
                "telemetry_available": True,
            })
        if not holdings:
            # Explicitly flat books omit holding rows from data.items while keeping surface status ok.
            pass
    covered_runtime_count = len(accounts)
    pbh_rt_counts = {}
    for item in pbh_items:
        rid = str(item.get("runtime_id") or "").strip()
        if rid:
            pbh_rt_counts[rid] = pbh_rt_counts.get(rid, 0) + 1
    pbh_source_row_count = sum(cnt * cnt for cnt in pbh_rt_counts.values())
    pbh_source_coverage = {
        "source_row_count": pbh_source_row_count,
        "runtime_count": covered_runtime_count,
        "telemetry_runtime_count": covered_runtime_count,
        "stale_row_count": 0,
        "missing_binding_count": 0,
        "degraded_source_count": 0,
    }
    pbh_summary = {
        "holding_count": len(pbh_items),
        "positions_unavailable_runtime_count": 0,
        "incident_count": 0,
        "source_coverage": pbh_source_coverage,
        **pbh_source_coverage,
    }
    tenant_ids = {
        (acc["binding"].get("metadata") or {}).get("tenant_id") or acc["binding"].get("tenant_id")
        for acc in accounts
    }
    tp_summary = {
        "operator_scope": {
            "status": "verified",
            "tenant_id": next(iter(tenant_ids)) if len(tenant_ids) == 1 else None,
            "runtime_count": len(tp_rows),
        },
        "snapshot_at": snapshot_at,
        "runtime_count": len(tp_rows),
        "total_trades": sum(r["telemetry_summary"]["metrics"]["total_trades"] for r in tp_rows),
    }
    return {
        "trading_pulse": {
            "data": {"summary": tp_summary, "runtime_rows": tp_rows},
            "meta": {
                "snapshot_at": snapshot_at,
                "read_state": "formal",
                "surfaces": {"trading_pulse": {"status": "ok"}},
            },
        },
        "portfolio_book": {
            "data": {
                "totalCash": round(sum(float(r["cash"]) for r in pb_rows), 6),
                "currency": "TWD",
                "summary": {
                    "runtime_count": len(pb_rows),
                    "active_runtime_count": sum(
                        1 for r in pb_rows if r.get("status") in {"active", "running", "healthy"}
                    ),
                    "paused_runtime_count": sum(
                        1 for r in pb_rows if r.get("status") in {"paused", "pending_pause"}
                    ),
                    "paper_runtime_count": sum(
                        1 for r in pb_rows if r.get("deployment_stage") == "paper"
                    ),
                    "live_runtime_count": sum(
                        1 for r in pb_rows if r.get("deployment_stage") == "live"
                    ),
                    "telemetry_runtime_count": len(pb_rows),
                    "total_cash": round(sum(float(r["cash"]) for r in pb_rows), 6),
                    "currency": "TWD",
                    "pnl_currency": "TWD",
                    "as_of": snapshot_at,
                    "total_trades": sum(int(r["fill_count"]) for r in pb_rows),
                },
                "persona_breakdown": pb_rows,
                "last_fill_at": max(fill_times) if fill_times else None,
                "as_of": snapshot_at,
            },
            "meta": {
                "snapshot_at": snapshot_at,
                "surfaces": {"portfolio_book": {"status": "ok"}},
            },
        },
        "portfolio_book_holdings": {
            "data": {"summary": pbh_summary, "items": pbh_items},
            "page_info": {"next_page_token": None, "total": len(pbh_items)},
            "meta": {
                "snapshot_at": snapshot_at,
                "filters": dict(holdings_filters or {}),
                "surfaces": {"portfolio_book_holdings": {"status": "ok"}},
            },
        },
    }


def _zero_fill_pnl_snapshot(
    event_id: str,
    *,
    binding_id: str,
    runtime_id: str,
    pool_id: str,
    created_at: str,
    initial_cash: float = 100000.0,
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "pnl_snapshot",
        "binding_id": binding_id,
        "runtime_binding_id": binding_id,
        "tenant_id": "tenant-dev",
        "runtime_id": runtime_id,
        "capital_pool_id": pool_id,
        "deployment_stage": "paper",
        "created_at": created_at,
        "metadata": {
            "runtime_binding_id": binding_id,
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "deployment_mode": "paper",
            },
        },
        "metrics": {
            "fill_count": 0,
            "cash": float(initial_cash),
            "open_position_count": 0,
            "initial_cash": float(initial_cash),
            "pnl": 0.0,
        },
    }


def _build_three_account_replacement_scenario(tmp_path: Path, *, zero_fill_flat: bool = False):
    """Create offline before/after snapshots, ledger state roots, and BFF bundles for the 3 default runtimes."""
    before_root = tmp_path / "before_state"
    after_root = tmp_path / "after_state"
    before_captured = "2026-12-08T10:00:00Z"
    retired_at = "2026-12-09T10:00:00Z"
    after_captured = "2026-12-10T10:00:00Z"

    # 1. rt-3b65a843 (衡岳): non-flat holdings carried across natural replacement, no post-replacement fills.
    b1_old = _continuity_binding(
        "rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy", persona_id="persona-hy",
        status="active", effective_at="2026-12-01T01:00:00Z",
    )
    b1_ret = {**b1_old, "status": "retired", "retired_at": retired_at, "replacement_binding_id": "rb-hy-new"}
    b1_new = _continuity_binding(
        "rb-hy-new", runtime_id="rt-3b65a843", pool_id="pool-hy", persona_id="persona-hy",
        status="paused", effective_at="2026-12-09T09:59:59Z",
        parent_id="rb-hy-old", replacement_kind="forward",
    )
    f1 = _continuity_fill(
        "ev-hy-1", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=215.0, price=200.0, created_at="2026-12-02T02:00:00Z",
        ledger_fill_count=1, fee=61.27,
        position_quantity_before=0.0, position_quantity_after=215.0, position_quantity=215.0,
        cash_before=100000.0, cash_after=56938.73, ledger_cash=56938.73,
    )

    # 2. rt-3252fa75 (澄川): flat book (either closed BUY+SELL or 0-fill flat).
    b2_old = _continuity_binding(
        "rb-cc-old", runtime_id="rt-3252fa75", pool_id="pool-cc", persona_id="persona-cc",
        status="paused", effective_at="2026-12-01T01:00:00Z",
    )
    b2_ret = {**b2_old, "status": "retired", "retired_at": retired_at}
    b2_new = _continuity_binding(
        "rb-cc-new", runtime_id="rt-3252fa75", pool_id="pool-cc", persona_id="persona-cc",
        status="paused", effective_at="2026-12-09T10:00:00Z",
        parent_id="rb-cc-old", replacement_kind="forward",
    )
    f2_list = [] if zero_fill_flat else [
        _continuity_fill(
            "ev-cc-1", binding_id="rb-cc-old", runtime_id="rt-3252fa75", pool_id="pool-cc",
            symbol="2317.TWSE", quantity=45.0, price=200.0, created_at="2026-12-02T02:00:00Z",
            ledger_fill_count=1, fee=12.8,
            position_quantity_before=0.0, position_quantity_after=45.0, position_quantity=45.0,
            cash_before=100000.0, cash_after=90987.2, ledger_cash=90987.2,
        ),
        _continuity_fill(
            "ev-cc-2", binding_id="rb-cc-old", runtime_id="rt-3252fa75", pool_id="pool-cc",
            symbol="2317.TWSE", quantity=-45.0, price=210.0, created_at="2026-12-03T02:00:00Z",
            ledger_fill_count=2, fee=13.4, tax=28.35,
            position_quantity_before=45.0, position_quantity_after=0.0, position_quantity=0.0,
            cash_before=90987.2, cash_after=100395.45, ledger_cash=100395.45,
        ),
    ]

    # 3. rt-ad81501b (青禾): non-flat at retired_at (2330.TWSE x 10), then cross-binding SELL on successor closes flat.
    b3_old = _continuity_binding(
        "rb-qh-old", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
        status="active", effective_at="2026-12-01T01:00:00Z",
    )
    b3_ret = {**b3_old, "status": "retired", "retired_at": retired_at}
    b3_new = _continuity_binding(
        "rb-qh-new", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
        status="active", effective_at="2026-12-09T10:00:00Z",
        parent_id="rb-qh-old", replacement_kind="forward",
    )
    f3_1 = _continuity_fill(
        "ev-qh-1", binding_id="rb-qh-old", runtime_id="rt-ad81501b", pool_id="pool-qh",
        symbol="2330.TWSE", quantity=10.0, price=1000.0, created_at="2026-12-02T02:00:00Z",
        ledger_fill_count=1, fee=14.25,
        position_quantity_before=0.0, position_quantity_after=10.0, position_quantity=10.0,
        cash_before=100000.0, cash_after=89985.75, ledger_cash=89985.75,
    )
    f3_2 = _continuity_fill(
        "ev-qh-2", binding_id="rb-qh-new", runtime_id="rt-ad81501b", pool_id="pool-qh",
        symbol="2330.TWSE", quantity=-10.0, price=1050.0, created_at="2026-12-10T02:00:00Z",
        ledger_fill_count=2, fee=14.96, tax=31.5,
        paper_account={
            "tenant_id": "tenant-dev", "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh", "deployment_mode": "paper",
        },
        position_quantity_before=10.0, position_quantity_after=0.0, position_quantity=0.0,
        cash_before=89985.75, cash_after=100439.29, ledger_cash=100439.29,
    )

    before_catalog = [b1_old, b2_old, b3_old]
    after_catalog = [b1_ret, b1_new, b2_ret, b2_new, b3_ret, b3_new]

    def _owner_history(
        rid: str,
        pool_id: str,
        lineage_bindings: list[dict],
        events: list[dict],
        pnl_snapshots: dict | None = None,
    ):
        payload = {
            "complete": True,
            "initial_cash": 100000.0,
            "events": list(events),
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": rid,
                "capital_pool_id": pool_id,
                "deployment_mode": "paper",
            },
            "binding_lineage": [b["binding_id"] for b in lineage_bindings],
            "bindings": [dict(b) for b in lineage_bindings],
        }
        if pnl_snapshots is not None:
            payload["pnl_snapshots"] = pnl_snapshots
        return payload

    cc_before_snaps = (
        {
            "rb-cc-old": _zero_fill_pnl_snapshot(
                "ev-cc-snap-old",
                binding_id="rb-cc-old",
                runtime_id="rt-3252fa75",
                pool_id="pool-cc",
                created_at="2026-12-08T09:00:00Z",
            ),
        }
        if zero_fill_flat
        else None
    )
    cc_after_snaps = (
        {
            "rb-cc-old": _zero_fill_pnl_snapshot(
                "ev-cc-snap-old",
                binding_id="rb-cc-old",
                runtime_id="rt-3252fa75",
                pool_id="pool-cc",
                created_at="2026-12-08T09:00:00Z",
            ),
            "rb-cc-new": _zero_fill_pnl_snapshot(
                "ev-cc-snap-new",
                binding_id="rb-cc-new",
                runtime_id="rt-3252fa75",
                pool_id="pool-cc",
                created_at="2026-12-09T10:00:01Z",
            ),
        }
        if zero_fill_flat
        else None
    )

    before_histories = {
        "rt-3b65a843": _owner_history("rt-3b65a843", "pool-hy", [b1_old], [f1]),
        "rt-3252fa75": _owner_history("rt-3252fa75", "pool-cc", [b2_old], f2_list, cc_before_snaps),
        "rt-ad81501b": _owner_history("rt-ad81501b", "pool-qh", [b3_old], [f3_1]),
    }
    after_histories = {
        "rt-3b65a843": _owner_history("rt-3b65a843", "pool-hy", [b1_ret, b1_new], [f1]),
        "rt-3252fa75": _owner_history("rt-3252fa75", "pool-cc", [b2_ret, b2_new], f2_list, cc_after_snaps),
        "rt-ad81501b": _owner_history("rt-ad81501b", "pool-qh", [b3_ret, b3_new], [f3_1, f3_2]),
    }

    before_accounts = []
    for b, rid in ((b1_old, "rt-3b65a843"), (b2_old, "rt-3252fa75"), (b3_old, "rt-ad81501b")):
        ledger, _ = _write_continuity_ledger(before_root, b, before_catalog, before_histories[rid])
        before_accounts.append({"binding": b, "ledger": ledger})

    after_accounts = []
    for b, rid in ((b1_new, "rt-3b65a843"), (b2_new, "rt-3252fa75"), (b3_new, "rt-ad81501b")):
        ledger, _ = _write_continuity_ledger(after_root, b, after_catalog, after_histories[rid])
        after_accounts.append({"binding": b, "ledger": ledger})

    before_bff = _build_bff_bundle(before_accounts, snapshot_at=before_captured)
    after_bff = _build_bff_bundle(after_accounts, snapshot_at=after_captured)
    before_snapshot = {
        "captured_at": before_captured,
        "bindings": before_catalog,
        "histories": before_histories,
        **before_bff,
    }
    after_snapshot = {
        "captured_at": after_captured,
        "bindings": after_catalog,
        "histories": after_histories,
        **after_bff,
    }
    return {
        "before_snapshot": before_snapshot,
        "after_snapshot": after_snapshot,
        "before_root": before_root,
        "after_root": after_root,
        "before_bff": before_bff,
        "after_bff": after_bff,
        "retired_at": retired_at,
        "before_captured": before_captured,
        "after_captured": after_captured,
    }


_PAPER_LEDGER_PROBE_PATH = (
    Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"
)


@functools.lru_cache(maxsize=None)
def _paper_ledger_probe_code():
    return compile(_PAPER_LEDGER_PROBE_PATH.read_bytes(), str(_PAPER_LEDGER_PROBE_PATH), "exec", dont_inherit=True)


def _run_probe_in_process(argv: list[str], *, cwd: Path, env: dict) -> subprocess.CompletedProcess:
    """Run the continuity probe as ``__main__`` in this process, as ``subprocess.run(text=True)`` would.

    Each call executes the probe in a new namespace, so its module globals never outlive the call.
    Environment, argv, sys.path, cwd and root logging handlers are restored afterwards.
    """
    saved_env, saved_argv, saved_path, saved_cwd = dict(os.environ), sys.argv, list(sys.path), os.getcwd()
    root_logger = logging.getLogger()
    saved_handlers, saved_level = root_logger.handlers, root_logger.level
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        os.environ.clear()
        os.environ.update(env)
        sys.argv = list(argv)
        os.chdir(cwd)
        # A new interpreter has no root handlers: log warnings reach stderr, not pytest's capture.
        root_logger.handlers, root_logger.level = [], logging.WARNING
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("default")
            for hidden in (DeprecationWarning, PendingDeprecationWarning, ImportWarning, ResourceWarning):
                warnings.simplefilter("ignore", hidden)
            try:
                exec(_paper_ledger_probe_code(), {"__name__": "__main__", "__file__": argv[0]})
                returncode = 0
            except SystemExit as exc:
                returncode = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
                if exc.code is not None and not isinstance(exc.code, int):
                    print(exc.code, file=sys.stderr)
            except Exception:
                traceback.print_exc()
                returncode = 1
            for item in caught:
                stderr.write(warnings.formatwarning(item.message, item.category, item.filename, item.lineno))
    finally:
        root_logger.handlers, root_logger.level = saved_handlers, saved_level
        os.chdir(saved_cwd)
        sys.path[:] = saved_path
        sys.argv = saved_argv
        os.environ.clear()
        os.environ.update(saved_env)
    return subprocess.CompletedProcess(argv, returncode, stdout.getvalue(), stderr.getvalue())


def _continuity_cli_args(tmp_path: Path, scenario: dict, *, runtime_ids: list[str] | None = None,
                         extra_args: list[str] | None = None) -> list[str]:
    before_snap_path = tmp_path / "before_snapshot.json"
    after_snap_path = tmp_path / "after_snapshot.json"
    before_snap_path.write_text(json.dumps(scenario["before_snapshot"]), encoding="utf-8")
    after_snap_path.write_text(json.dumps(scenario["after_snapshot"]), encoding="utf-8")
    args = [
        "--verify-replacement",
        "--before-snapshot", str(before_snap_path),
        "--before-state-root", str(scenario["before_root"]),
        "--after-snapshot", str(after_snap_path),
        "--after-state-root", str(scenario["after_root"]),
    ]
    for rid in runtime_ids or []:
        args.extend(["--runtime-id", rid])
    if extra_args:
        args.extend(extra_args)
    return args


def _run_continuity_cli(tmp_path: Path, scenario: dict, *, runtime_ids: list[str] | None = None,
                        extra_args: list[str] | None = None, env: dict | None = None):
    args = _continuity_cli_args(tmp_path, scenario, runtime_ids=runtime_ids, extra_args=extra_args)
    run_env = {"PATH": os.environ.get("PATH", "")} if env is None else env
    return _run_probe_in_process(
        [str(_PAPER_LEDGER_PROBE_PATH), *args], cwd=_PAPER_LEDGER_PROBE_PATH.parents[2], env=run_env,
    )


def _fail_one_continuity_account(scenario: dict) -> dict:
    """One unverifiable and one mismatched account on the real three-account rows: overall ``failed``."""
    scenario["after_snapshot"]["histories"]["rt-3b65a843"]["complete"] = False
    scenario["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][1]["executed_trade_count"] = 999
    return scenario


def test_paper_ledger_in_process_probe_runs_do_not_leak_state_in_either_order(tmp_path):
    from services.execution.lean_runtime import paper_runtime

    passing = _build_three_account_replacement_scenario(tmp_path / "passing")
    failing = _fail_one_continuity_account(_build_three_account_replacement_scenario(tmp_path / "failing"))
    runs = {
        "passing": lambda: _run_continuity_cli(tmp_path / "passing", passing),
        "failing": lambda: _run_continuity_cli(
            tmp_path / "failing", failing, runtime_ids=["rt-3b65a843", "rt-3252fa75"],
            env={"PANTHEON_TENANT_ID": "tenant-other", "PANTHEON_PERFORMANCE_STATE_ROOT": str(tmp_path)},
        ),
    }

    def _process_state():
        return (dict(os.environ), list(sys.argv), list(sys.path), os.getcwd(), sys.stdout, sys.stderr,
                list(logging.getLogger().handlers), logging.getLogger().level, list(warnings.filters),
                {name: id(value) for name, value in vars(paper_runtime).items()})

    def _run_in_order(*names):
        results = {}
        for name in names:
            before = _process_state()
            done = runs[name]()
            assert _process_state() == before, name
            results[name] = (done.returncode, done.stdout, done.stderr)
        return results

    forward = _run_in_order("passing", "failing")
    assert forward["passing"][0] == 0 and forward["failing"][0] == 1, forward
    assert _run_in_order("failing", "passing") == forward


@pytest.mark.parametrize("case, expected_exit", [("pass", 0), ("failure", 1), ("bad_argument", 2)])
def test_paper_ledger_probe_executable_runs_with_empty_environment(tmp_path, case, expected_exit):
    """The real file, started through its shebang, agrees with the in-process helper."""
    scenario = _build_three_account_replacement_scenario(tmp_path)
    if case == "failure":
        _fail_one_continuity_account(scenario)
    extra_args = ["--snapshot", str(tmp_path / "after_snapshot.json")] if case == "bad_argument" else None

    args = _continuity_cli_args(tmp_path, scenario, extra_args=extra_args)
    real = subprocess.run([str(_PAPER_LEDGER_PROBE_PATH), *args], cwd=tmp_path, env={},
                          capture_output=True, text=True, timeout=30, check=False)
    in_process = _run_continuity_cli(tmp_path, scenario, extra_args=extra_args, env={})

    assert real.returncode == expected_exit, real.stdout + real.stderr
    assert (in_process.returncode, in_process.stdout, in_process.stderr) == (real.returncode, real.stdout, real.stderr)


def test_paper_ledger_replacement_continuity_catches_single_point_pass_reset_counterexample(tmp_path):
    """Reproduces the gap where single-point ledger_invariants passes even though replacement reset the account."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    mod = _load_paper_ledger_probe()
    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"

    # Subcase A: after replacement, ledger and standalone catalog/history were reset to 100000 cash / 0 fills / {} holdings.
    scenario = _build_three_account_replacement_scenario(tmp_path / "subcase_a")
    b3_old = _continuity_binding(
        "rb-qh-old", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
        status="active", effective_at="2026-12-01T01:00:00Z",
    )
    b3_reset_new = _continuity_binding(
        "rb-qh-new", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
        status="active", effective_at="2026-12-09T10:00:00Z",
    )
    reset_root = tmp_path / "subcase_a" / "reset_after_state"
    reset_history = {
        "complete": True,
        "initial_cash": 100000.0,
        "events": [],
        "paper_account": {
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "deployment_mode": "paper",
        },
        "binding_lineage": ["rb-qh-new"],
        "bindings": [b3_reset_new],
    }
    reset_ledger, _ = _write_continuity_ledger(reset_root, b3_reset_new, [b3_reset_new], reset_history)
    assert reset_ledger["positions"] == [] and reset_ledger["fill_count"] == 0 and reset_ledger["cash"] == 100000.0

    # Single-point audit() and CLI pass on the reset account because it looks self-consistent in isolation.
    reset_single_snap = {"bindings": [b3_reset_new], "histories": {"rt-ad81501b": reset_history}}
    single_res = mod.audit(reset_single_snap, str(reset_root), ["rt-ad81501b"])
    assert single_res[0]["status"] == "passed"
    single_snap_file = tmp_path / "subcase_a" / "single_snap.json"
    single_snap_file.write_text(json.dumps(reset_single_snap), encoding="utf-8")
    single_cli = subprocess.run(
        [sys.executable, str(probe_path), "--snapshot", str(single_snap_file),
         "--state-root", str(reset_root), "--runtime-id", "rt-ad81501b"],
        cwd=probe_path.parents[2], capture_output=True, text=True, timeout=30, check=False,
    )
    assert single_cli.returncode == 0
    assert json.loads(single_cli.stdout)["scope"] == "ledger_invariants"

    # Replacement continuity catches the reset (broken lineage + lost position/fills) and fails closed.
    scenario_a = {
        **scenario,
        "after_root": reset_root,
        "after_snapshot": {
            "captured_at": scenario["after_captured"],
            "bindings": [b3_reset_new],
            "histories": {"rt-ad81501b": reset_history},
            **_build_bff_bundle([{"binding": b3_reset_new, "ledger": reset_ledger}], snapshot_at=scenario["after_captured"]),
        },
    }
    fail_a = _run_continuity_cli(tmp_path / "subcase_a", scenario_a, runtime_ids=["rt-ad81501b"])
    assert fail_a.returncode == 1, fail_a.stdout + fail_a.stderr
    payload_a = json.loads(fail_a.stdout)
    assert payload_a["status"] == "failed" and payload_a["scope"] == "replacement_continuity_subset"
    assert payload_a["complete_proof"] is False
    assert b3_old["binding_id"] != b3_reset_new["binding_id"]

    # Subcase B: after ledger + lineage carry correctly (single-point passes), but BFF trading-pulse/holdings were reset.
    scenario_b = _build_three_account_replacement_scenario(tmp_path / "subcase_b")
    single_b = mod.audit(
        {"bindings": scenario_b["after_snapshot"]["bindings"], "histories": scenario_b["after_snapshot"]["histories"]},
        str(scenario_b["after_root"]),
        ["rt-3b65a843"],
    )
    assert single_b[0]["status"] == "passed"
    assert (scenario_b["after_root"] / paper_account_state_filename(scenario_b["after_snapshot"]["bindings"][1])).is_file()
    scenario_b["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["executed_trade_count"] = 0
    scenario_b["after_snapshot"]["portfolio_book_holdings"]["data"]["items"] = []
    fail_b = _run_continuity_cli(tmp_path / "subcase_b", scenario_b, runtime_ids=["rt-3b65a843"])
    assert fail_b.returncode == 1, fail_b.stdout + fail_b.stderr
    payload_b = json.loads(fail_b.stdout)
    assert payload_b["status"] == "failed" and payload_b["scope"] == "replacement_continuity_subset"
    assert payload_b["complete_proof"] is False
    assert payload_b["accounts"][0]["code"] == "bff_trading_pulse_trade_count_mismatch"


def test_paper_ledger_replacement_continuity_passes_three_named_accounts_non_flat_flat_and_cross_binding_fill(tmp_path):
    """Covers rt-3b65a843 (non-flat), rt-3252fa75 (flat + 0-fill variant), and rt-ad81501b (cross-binding SELL)."""
    mod = _load_paper_ledger_probe()
    for variant, zero_fill_flat in (("closed_flat", False), ("zero_fill_flat", True)):
        sub = tmp_path / variant
        sub.mkdir()
        scenario = _build_three_account_replacement_scenario(sub, zero_fill_flat=zero_fill_flat)
        before_bytes = {p.name: p.read_bytes() for p in scenario["before_root"].iterdir()}
        after_bytes = {p.name: p.read_bytes() for p in scenario["after_root"].iterdir()}

        # Test standalone BFF CLI override flags as well as embedded snapshot BFF fields.
        tp_path = sub / "after_tp.json"
        pb_path = sub / "after_pb.json"
        pbh_path = sub / "after_pbh.json"
        tp_path.write_text(json.dumps(scenario["after_snapshot"].pop("trading_pulse")), encoding="utf-8")
        pb_path.write_text(json.dumps(scenario["after_snapshot"].pop("portfolio_book")), encoding="utf-8")
        pbh_path.write_text(json.dumps(scenario["after_snapshot"].pop("portfolio_book_holdings")), encoding="utf-8")

        run = _run_continuity_cli(
            sub,
            scenario,
            extra_args=[
                "--after-trading-pulse", str(tp_path),
                "--after-portfolio-book", str(pb_path),
                "--after-portfolio-book-holdings", str(pbh_path),
            ],
            # Ambient single-point env vars must not cause conflict in continuity mode.
            env={
                "PATH": os.environ.get("PATH", ""),
                "PANTHEON_PERFORMANCE_STATE_ROOT": "/nonexistent-ambient-root",
                "PANTHEON_RUNTIME_MANAGER_URL": "http://ambient.invalid",
                "PANTHEON_TELEMETRY_URL": "http://ambient.invalid",
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "secret-tok-leak-guard",
            },
        )
        assert run.returncode == 0, run.stdout + run.stderr
        assert run.stderr == ""
        report = json.loads(run.stdout)
        assert report["status"] == "passed" and report["scope"] == "replacement_continuity"
        assert report["complete_proof"] is True
        assert report["missing_designated_runtime_ids"] == []
        assert [a["runtime_id"] for a in report["accounts"]] == list(mod.DEFAULT_RUNTIMES)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}

        # rt-3b65a843: non-flat 0050.TWSE x 215 carried unchanged.
        assert by_rt["rt-3b65a843"]["retired_holdings"] == {"0050.TWSE": 215.0}
        assert by_rt["rt-3b65a843"]["after_holdings"] == {"0050.TWSE": 215.0}
        assert by_rt["rt-3b65a843"]["retired_fill_count"] == 1
        assert by_rt["rt-3b65a843"]["post_retirement_fill_count"] == 0
        assert by_rt["rt-3b65a843"]["after_fill_count"] == 1

        # rt-3252fa75: flat book preserved (either 2 closed fills or 0 fills).
        expected_cc_fills = 0 if zero_fill_flat else 2
        assert by_rt["rt-3252fa75"]["retired_holdings"] == {}
        assert by_rt["rt-3252fa75"]["after_holdings"] == {}
        assert by_rt["rt-3252fa75"]["retired_fill_count"] == expected_cc_fills
        assert by_rt["rt-3252fa75"]["after_fill_count"] == expected_cc_fills

        # rt-ad81501b: non-flat 2330.TWSE x 10 at retired_at closed to {} by successor SELL (never -10 short).
        assert by_rt["rt-ad81501b"]["retired_holdings"] == {"2330.TWSE": 10.0}
        assert by_rt["rt-ad81501b"]["after_holdings"] == {}
        assert by_rt["rt-ad81501b"]["retired_fill_count"] == 1
        assert by_rt["rt-ad81501b"]["post_retirement_fill_count"] == 1
        assert by_rt["rt-ad81501b"]["after_fill_count"] == 2

        # Read-only guarantee and zero credential/path leakage.
        assert {p.name: p.read_bytes() for p in scenario["before_root"].iterdir()} == before_bytes
        assert {p.name: p.read_bytes() for p in scenario["after_root"].iterdir()} == after_bytes
        for forbidden in ("secret-tok-leak-guard", str(sub), str(scenario["after_root"])):
            assert forbidden not in run.stdout


def test_paper_ledger_replacement_continuity_handles_inter_snapshot_fills_and_time_skew(tmp_path):
    """Covers fills between before_snapshot and retired_at, fills between after_snapshot and BFF, and boundary violations."""
    # 1. Predecessor gets a new fill in [before_captured_at, retired_at] -> retired_at state reflects 2 fills, passes.
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    s1 = _build_three_account_replacement_scenario(tmp_path / "pre_retire_fill")
    extra_fill = _continuity_fill(
        "ev-hy-2", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=10.0, price=205.0, created_at="2026-12-09T05:00:00Z",
        ledger_fill_count=2, fee=10.0,
        position_quantity_before=215.0, position_quantity_after=225.0, position_quantity=225.0,
        cash_before=56938.73, cash_after=54878.73, ledger_cash=54878.73,
    )
    s1["after_snapshot"]["histories"]["rt-3b65a843"]["events"].append(extra_fill)
    after_b1 = s1["after_snapshot"]["bindings"][1]
    after_b2 = s1["after_snapshot"]["bindings"][3]
    after_b3 = s1["after_snapshot"]["bindings"][5]
    after_ledger1, _ = _write_continuity_ledger(
        s1["after_root"], after_b1, s1["after_snapshot"]["bindings"],
        s1["after_snapshot"]["histories"]["rt-3b65a843"],
    )
    after_ledger2 = json.loads((s1["after_root"] / paper_account_state_filename(after_b2)).read_text(encoding="utf-8"))
    after_ledger3 = json.loads((s1["after_root"] / paper_account_state_filename(after_b3)).read_text(encoding="utf-8"))
    # Refresh BFF for all three accounts to reflect updated rt-3b65a843 fills and cash/holdings.
    refreshed_bff = _build_bff_bundle(
        [
            {"binding": after_b1, "ledger": after_ledger1},
            {"binding": after_b2, "ledger": after_ledger2},
            {"binding": after_b3, "ledger": after_ledger3},
        ],
        snapshot_at=s1["after_captured"],
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        s1["after_snapshot"][key] = refreshed_bff[key]
    res1 = _run_continuity_cli(tmp_path / "pre_retire_fill", s1)
    assert res1.returncode == 0, res1.stdout + res1.stderr
    report1 = json.loads(res1.stdout)
    assert report1["status"] == "passed" and report1["scope"] == "replacement_continuity"
    assert report1["complete_proof"] is True
    acc1 = {a["runtime_id"]: a for a in report1["accounts"]}["rt-3b65a843"]
    assert acc1["retired_fill_count"] == 2 and acc1["after_fill_count"] == 2
    assert acc1["retired_holdings"] == {"0050.TWSE": 225.0}

    # 2. New fill occurs after after_captured_at (BFF last_fill_at > after_captured_at) -> exit 77 unverifiable.
    s2 = _build_three_account_replacement_scenario(tmp_path / "post_capture_fill")
    s2["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["performance_context"]["last_fill_at"] = "2026-12-10T10:05:00Z"
    res2 = _run_continuity_cli(tmp_path / "post_capture_fill", s2, runtime_ids=["rt-ad81501b"])
    assert res2.returncode == 77, res2.stdout + res2.stderr
    assert json.loads(res2.stdout)["accounts"][0] == {
        "runtime_id": "rt-ad81501b", "status": "unverifiable", "code": "bff_snapshot_time_unaligned",
    }

    # 3. Predecessor fill stamped strictly after retired_at -> exit 1 failed.
    s3 = _build_three_account_replacement_scenario(tmp_path / "pred_after_retire")
    bad_ev = _continuity_fill(
        "ev-hy-late", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=1.0, price=200.0, created_at="2026-12-09T10:05:00Z",
        ledger_fill_count=2, fee=5.0,
    )
    s3["after_snapshot"]["histories"]["rt-3b65a843"]["events"].append(bad_ev)
    res3 = _run_continuity_cli(tmp_path / "pred_after_retire", s3, runtime_ids=["rt-3b65a843"])
    assert res3.returncode == 1
    assert json.loads(res3.stdout)["accounts"][0]["code"] == "predecessor_fill_after_retired_at"

    # 4. Successor fill stamped strictly before retired_at -> exit 1 failed.
    s4 = _build_three_account_replacement_scenario(tmp_path / "succ_before_retire")
    s4["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["created_at"] = "2026-12-09T09:55:00Z"
    res4 = _run_continuity_cli(tmp_path / "succ_before_retire", s4, runtime_ids=["rt-ad81501b"])
    assert res4.returncode == 1
    assert json.loads(res4.stdout)["accounts"][0]["code"] == "successor_fill_before_retired_at"


def test_paper_ledger_replacement_continuity_fails_on_ledger_or_bff_reset(tmp_path):
    """Detects ledger reset to initial cash / 0 fills as well as BFF cash, fill_count, exposure, and holdings resets."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    # 1. Ledger file tampered/reset to 100000 cash, {} holdings, 0 fill_count while lineage/history intact.
    s1 = _build_three_account_replacement_scenario(tmp_path / "ledger_reset")
    b1_new = s1["after_snapshot"]["bindings"][1]
    lpath = s1["after_root"] / paper_account_state_filename(b1_new)
    tampered = json.loads(lpath.read_text(encoding="utf-8"))
    tampered.update(cash=100000.0, holdings={}, fill_count=0, total_costs=0.0, realized_pnl=0.0)
    lpath.write_text(json.dumps(tampered), encoding="utf-8")
    r1 = _run_continuity_cli(tmp_path / "ledger_reset", s1, runtime_ids=["rt-3b65a843"])
    assert r1.returncode == 1
    assert json.loads(r1.stdout)["accounts"][0]["status"] == "failed"

    # 2. BFF trading-pulse executed_trade_count reset to 0.
    s2 = _build_three_account_replacement_scenario(tmp_path / "tp_reset")
    s2["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["executed_trade_count"] = 0
    r2 = _run_continuity_cli(tmp_path / "tp_reset", s2, runtime_ids=["rt-3b65a843"])
    assert r2.returncode == 1
    assert json.loads(r2.stdout)["accounts"][0]["code"] == "bff_trading_pulse_trade_count_mismatch"

    # 3. BFF portfolio-book cash / fill_count / gross_exposure reset on non-flat account.
    for field, value, expected_code in (
        ("cash", 100000.0, "bff_portfolio_book_cash_mismatch"),
        ("fill_count", 0, "bff_portfolio_book_fill_count_mismatch"),
        ("gross_exposure", 0.0, "bff_portfolio_book_exposure_mismatch"),
    ):
        sub = tmp_path / f"pb_{field}"
        s3 = _build_three_account_replacement_scenario(sub)
        s3["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0][field] = value
        r3 = _run_continuity_cli(sub, s3, runtime_ids=["rt-3b65a843"])
        assert r3.returncode == 1
        assert json.loads(r3.stdout)["accounts"][0]["code"] == expected_code

    # 4. BFF portfolio-book/holdings dropped or wrong quantity on non-flat account.
    s4 = _build_three_account_replacement_scenario(tmp_path / "pbh_empty")
    pbh4 = s4["after_snapshot"]["portfolio_book_holdings"]
    pbh4["data"]["items"] = []
    pbh4["data"]["summary"]["holding_count"] = 0
    pbh4["page_info"]["total"] = 0
    r4 = _run_continuity_cli(tmp_path / "pbh_empty", s4, runtime_ids=["rt-3b65a843"])
    assert r4.returncode == 1
    assert json.loads(r4.stdout)["accounts"][0]["code"] == "bff_portfolio_book_holdings_mismatch"

    s5 = _build_three_account_replacement_scenario(tmp_path / "pbh_qty")
    s5["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0]["quantity"] = 1.0
    r5 = _run_continuity_cli(tmp_path / "pbh_qty", s5, runtime_ids=["rt-3b65a843"])
    assert r5.returncode == 1
    assert json.loads(r5.stdout)["accounts"][0]["code"] == "bff_portfolio_book_holdings_mismatch"


def test_paper_ledger_replacement_continuity_fails_on_wrong_attribution_and_invalid_lineage(tmp_path):
    """Rejects tenant/pool/mode/persona mismatches, rollback/fork/disconnected/bad-inverse lineage, and BFF misattribution."""
    def _mutate_and_run(name: str, mutator, runtime_id: str = "rt-3b65a843"):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc, runtime_ids=[runtime_id])
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        assert payload["status"] == "failed", (name, payload)
        assert payload["accounts"][0]["status"] == "failed", (name, payload)
        return payload["accounts"][0]["code"]

    # Tenant mismatch on successor binding.
    assert _mutate_and_run(
        "wrong_tenant",
        lambda sc: sc["after_snapshot"]["bindings"][1]["metadata"].__setitem__("tenant_id", "tenant-other"),
    ) == "replacement_identity_mismatch"

    # Capital pool mismatch on successor binding.
    assert _mutate_and_run(
        "wrong_pool",
        lambda sc: sc["after_snapshot"]["bindings"][1].__setitem__("capital_pool_id", "pool-other"),
    ) == "replacement_identity_mismatch"

    # Non-paper deployment mode.
    assert _mutate_and_run(
        "non_paper",
        lambda sc: sc["after_snapshot"]["bindings"][1].__setitem__("deployment_mode", "live"),
    ) == "active_binding_ambiguous"

    # Rollback lineage disguised with forward metadata.
    assert _mutate_and_run(
        "rollback_lineage",
        lambda sc: sc["after_snapshot"]["bindings"][1].__setitem__("rollback_parent", "rb-hy-old"),
    ) == "forward_lineage_mismatch"

    # Non-forward replacement_kind.
    assert _mutate_and_run(
        "non_forward_kind",
        lambda sc: sc["after_snapshot"]["bindings"][1]["metadata"].__setitem__("replacement_kind", "rollback"),
    ) == "forward_lineage_mismatch"

    # Conflicting inverse replacement_binding_id on retired parent.
    assert _mutate_and_run(
        "bad_inverse_ptr",
        lambda sc: sc["after_snapshot"]["bindings"][0].__setitem__("replacement_binding_id", "rb-hy-other"),
    ) == "forward_lineage_mismatch"

    # Fork: second child pointing to same parent.
    assert _mutate_and_run(
        "fork_child",
        lambda sc: sc["after_snapshot"]["bindings"].append(
            _continuity_binding(
                "rb-hy-fork", runtime_id="rt-3b65a843", pool_id="pool-hy", persona_id="persona-hy",
                status="retired", effective_at="2026-12-09T10:00:00Z", retired_at="2026-12-09T10:01:00Z",
                parent_id="rb-hy-old", replacement_kind="forward",
            )
        ),
    ) == "forward_lineage_mismatch"

    # Disconnected sibling in same account.
    assert _mutate_and_run(
        "disconnected_binding",
        lambda sc: sc["after_snapshot"]["bindings"].append(
            _continuity_binding(
                "rb-hy-stray", runtime_id="rt-3b65a843", pool_id="pool-hy", persona_id="persona-hy",
                status="retired", effective_at="2026-12-01T00:00:00Z", retired_at="2026-12-01T00:30:00Z",
            )
        ),
    ) == "forward_lineage_mismatch"

    # Persona mismatch across replacement.
    assert _mutate_and_run(
        "persona_mismatch",
        lambda sc: sc["after_snapshot"]["bindings"][1]["metadata"].__setitem__("persona_id", "persona-other"),
    ) == "forward_lineage_mismatch"

    # BFF attribution mismatches (wrong tenant / wrong pool / non-paper stage / foreign binding_id).
    assert _mutate_and_run(
        "bff_wrong_tenant",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("tenant_id", "tenant-other"),
    ) == "bff_attribution_mismatch"
    assert _mutate_and_run(
        "bff_wrong_pool",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0].__setitem__("capital_pool_id", "pool-other"),
    ) == "bff_attribution_mismatch"
    assert _mutate_and_run(
        "bff_non_paper",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__("deployment_stage", "live"),
    ) == "bff_attribution_mismatch"
    assert _mutate_and_run(
        "bff_foreign_binding",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("runtime_binding_id", "rb-foreign"),
    ) == "bff_attribution_mismatch"


def test_paper_ledger_replacement_continuity_distinguishes_unverifiable_from_failed(tmp_path):
    """Missing pieces, unaligned clocks, incomplete samples, unknown attribution, and mixed-account precedence."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"

    # 1. --verify-replacement alone or partial args -> exit 77 unverifiable, NEVER falls back to ledger_invariants.
    for argv in (
        ["--verify-replacement"],
        ["--before-snapshot", str(tmp_path / "missing.json")],
    ):
        res = subprocess.run(
            [sys.executable, str(probe_path), *argv],
            cwd=probe_path.parents[2], capture_output=True, text=True, timeout=30, check=False,
        )
        assert res.returncode == 77, (argv, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        assert payload["status"] == "unverifiable" and payload["scope"] == "replacement_continuity"
        assert payload["code"] == "missing_before_or_after_snapshot"

    def _run_unverifiable(name: str, mutator, runtime_id: str = "rt-3b65a843"):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc, runtime_ids=[runtime_id])
        assert res.returncode == 77, (name, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        assert payload["status"] == "unverifiable" and payload["scope"] == "replacement_continuity_subset"
        assert payload["complete_proof"] is False
        return payload

    # 2. Same binding before and after -> replacement not observed.
    p = _run_unverifiable(
        "no_replacement",
        lambda sc: (
            sc["after_snapshot"].__setitem__("bindings", list(sc["before_snapshot"]["bindings"])),
            sc["after_snapshot"].__setitem__("histories", dict(sc["before_snapshot"]["histories"])),
            sc.__setitem__("after_root", sc["before_root"]),
        ),
    )
    assert p["accounts"][0]["code"] == "replacement_not_observed"

    # 3. Missing retired_at on retired predecessor -> unverifiable.
    p = _run_unverifiable(
        "missing_retired_at",
        lambda sc: sc["after_snapshot"]["bindings"][0].pop("retired_at"),
    )
    assert p["accounts"][0]["code"] == "retired_at_missing_or_invalid"

    # 4. Unaligned snapshot timestamps (before > retired_at, after < retired_at, or missing observation timestamps).
    p = _run_unverifiable(
        "before_after_retired",
        lambda sc: sc["before_snapshot"].__setitem__("captured_at", "2026-12-09T11:00:00Z"),
    )
    assert p["accounts"][0]["code"] == "snapshot_time_unaligned"
    p = _run_unverifiable(
        "after_before_retired",
        lambda sc: sc["after_snapshot"].__setitem__("captured_at", "2026-12-09T09:00:00Z"),
    )
    assert p["accounts"][0]["code"] == "snapshot_time_unaligned"
    p = _run_unverifiable(
        "missing_timestamps",
        lambda sc: (
            sc["before_snapshot"].pop("captured_at"),
            sc["before_snapshot"]["trading_pulse"]["meta"].pop("snapshot_at"),
            sc["before_snapshot"]["portfolio_book"]["meta"].pop("snapshot_at"),
            sc["before_snapshot"]["portfolio_book_holdings"]["meta"].pop("snapshot_at"),
        ),
    )
    assert p["code"] == "snapshot_time_unaligned"

    # 5. Incomplete history, missing runtime sample, missing ledger file.
    p = _run_unverifiable(
        "incomplete_history",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__("complete", False),
    )
    assert p["accounts"][0]["code"] == "history_incomplete"
    p = _run_unverifiable(
        "missing_runtime_sample",
        lambda sc: sc["after_snapshot"].__setitem__(
            "bindings", [b for b in sc["after_snapshot"]["bindings"] if b["runtime_id"] != "rt-3b65a843"],
        ),
    )
    assert p["accounts"][0]["code"] == "missing_runtime_sample"
    p = _run_unverifiable(
        "missing_ledger_file",
        lambda sc: (sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][1])).unlink(),
    )
    assert p["accounts"][0]["code"] == "missing_ledger_file"

    # 6. Missing explicit tenant_id on binding (never falls back silently to "default").
    p = _run_unverifiable(
        "missing_tenant_id",
        lambda sc: sc["before_snapshot"]["bindings"][0]["metadata"].pop("tenant_id"),
    )
    assert p["accounts"][0]["code"] == "attribution_missing"

    # 7. Missing BFF readback, degraded surface, truncated holdings, unavailable placeholder row, pre-switch BFF binding.
    p = _run_unverifiable(
        "missing_bff",
        lambda sc: sc["after_snapshot"].pop("portfolio_book_holdings"),
    )
    assert p["accounts"][0]["code"] == "bff_readback_missing"
    p = _run_unverifiable(
        "unavailable_bff_surface",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["meta"]["surfaces"]["trading_pulse"].__setitem__("status", "degraded"),
    )
    assert p["accounts"][0]["code"] == "bff_surface_unavailable"
    p = _run_unverifiable(
        "truncated_holdings",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["page_info"].__setitem__("next_page_token", "page-2"),
    )
    assert p["accounts"][0]["code"] == "bff_portfolio_book_holdings_truncated"
    def _mutate_unavailable_placeholder_flat(sc):
        pbh = sc["after_snapshot"]["portfolio_book_holdings"]
        pbh["data"]["items"].append({
            "holding_id": "rt-3252fa75:", "runtime_id": "rt-3252fa75", "capital_pool_id": "pool-cc",
            "symbol": "", "quantity": None, "deployment_stage": "paper",
            "positions_status": "unavailable", "source_status": "unavailable", "telemetry_available": False,
        })
        pbh["data"]["summary"]["positions_unavailable_runtime_count"] = 1
        pbh["data"]["summary"]["degraded_source_count"] = 1
        pbh["data"]["summary"]["telemetry_runtime_count"] = 2
        pbh["data"]["summary"]["source_coverage"]["degraded_source_count"] = 1
        pbh["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = 2
        pbh["meta"]["surfaces"]["portfolio_book_holdings"]["status"] = "degraded"

    p = _run_unverifiable(
        "unavailable_placeholder_flat",
        _mutate_unavailable_placeholder_flat,
        runtime_id="rt-3252fa75",
    )
    assert p["accounts"][0]["code"] == "bff_surface_unavailable"
    p = _run_unverifiable(
        "bff_still_old_binding",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("runtime_binding_id", "rb-hy-old"),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__("runtime_binding_id", "rb-hy-old"),
        ),
    )
    assert p["accounts"][0]["code"] == "bff_successor_not_observed"

    # 8. Mixed precedence: 1 unverifiable account + 1 failed account -> overall status=failed, exit 1.
    mixed = _build_three_account_replacement_scenario(tmp_path / "mixed_precedence")
    mixed["after_snapshot"]["histories"]["rt-3b65a843"]["complete"] = False  # unverifiable
    mixed["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][1]["executed_trade_count"] = 999  # failed
    mixed_res = _run_continuity_cli(tmp_path / "mixed_precedence", mixed)
    assert mixed_res.returncode == 1
    mixed_payload = json.loads(mixed_res.stdout)
    assert mixed_payload["status"] == "failed"
    by_rt = {a["runtime_id"]: a for a in mixed_payload["accounts"]}
    assert by_rt["rt-3b65a843"]["status"] == "unverifiable"
    assert by_rt["rt-3252fa75"]["status"] == "failed"
    assert by_rt["rt-ad81501b"]["status"] == "passed"


def test_paper_ledger_replacement_continuity_verifies_history_attribution_and_lineage(tmp_path):
    """Covers Codex finding (1): owner history paper_account, binding_lineage, and bindings cross-check."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, zero_fill_flat: bool = True):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub, zero_fill_flat=zero_fill_flat)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in payload["accounts"]}
        assert by_rt["rt-3252fa75"]["code"] == expected_code, (name, payload)
        if expected_exit == 0:
            assert payload["status"] == "passed"
        elif expected_exit == 77:
            assert payload["status"] == "unverifiable"
        else:
            assert payload["status"] == "failed"
        return payload

    # Foreign tenant in after history paper_account on 0-fill flat rt-3252fa75 -> exit 1 failed.
    _run_case(
        "history_foreign_tenant",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"]["paper_account"].__setitem__("tenant_id", "tenant-foreign"),
        expected_exit=1,
        expected_code="history_attribution_mismatch",
    )
    # Stale history binding_lineage keeping only predecessor binding -> exit 1 failed.
    _run_case(
        "history_stale_lineage",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"].__setitem__("binding_lineage", ["rb-cc-old"]),
        expected_exit=1,
        expected_code="history_lineage_mismatch",
    )
    # Stale history bindings omitting successor binding -> exit 1 failed.
    _run_case(
        "history_stale_bindings",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"].__setitem__(
            "bindings", sc["after_snapshot"]["histories"]["rt-3252fa75"]["bindings"][:1],
        ),
        expected_exit=1,
        expected_code="history_lineage_mismatch",
    )
    # Missing paper_account / binding_lineage / bindings -> exit 77 unverifiable (never inferred).
    for field in ("paper_account", "binding_lineage", "bindings"):
        _run_case(
            f"missing_{field}",
            lambda sc, f=field: sc["after_snapshot"]["histories"]["rt-3252fa75"].pop(f),
            expected_exit=77,
            expected_code="attribution_missing",
        )


def test_paper_ledger_replacement_continuity_verifies_trading_pulse_ledger_parity(tmp_path):
    """Covers Codex finding (2): trading-pulse row cash, initial_cash, positions, position_count, fill_count."""
    def _mutate_tp(name: str, mutator, *, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        row = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]  # rt-3b65a843
        mutator(row)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in payload["accounts"]}
        assert by_rt["rt-3b65a843"]["code"] == expected_code, (name, payload)
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert by_rt["rt-ad81501b"]["status"] == "passed"

    # Exact Codex counterexample: trade count stays 1 while cash=100000, positions=[], position_count=0.
    _mutate_tp(
        "tp_counterexample_reset",
        lambda row: (
            row.__setitem__("cash", 100000.0),
            row.__setitem__("positions", []),
            row.__setitem__("position_count", 0),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_cash_mismatch",
    )
    # Individual mismatches on trading-pulse.
    _mutate_tp(
        "tp_cash_mismatch",
        lambda row: row.__setitem__("cash", 100000.0),
        expected_exit=1,
        expected_code="bff_trading_pulse_cash_mismatch",
    )
    _mutate_tp(
        "tp_positions_mismatch",
        lambda row: row.__setitem__("positions", []),
        expected_exit=1,
        expected_code="bff_trading_pulse_positions_mismatch",
    )
    _mutate_tp(
        "tp_position_count_mismatch",
        lambda row: row.__setitem__("position_count", 0),
        expected_exit=1,
        expected_code="bff_trading_pulse_positions_mismatch",
    )
    _mutate_tp(
        "tp_fill_count_mismatch",
        lambda row: row.__setitem__("fill_count", 0),
        expected_exit=1,
        expected_code="bff_trading_pulse_trade_count_mismatch",
    )
    # Missing cash or positions -> exit 77 unverifiable.
    _mutate_tp(
        "tp_cash_missing",
        lambda row: row.__setitem__("cash", None),
        expected_exit=77,
        expected_code="bff_trading_pulse_cash_missing",
    )
    _mutate_tp(
        "tp_positions_missing",
        lambda row: row.__setitem__("positions", None),
        expected_exit=77,
        expected_code="bff_trading_pulse_positions_missing",
    )


def test_paper_ledger_replacement_continuity_verifies_holdings_filters_and_source_coverage(tmp_path):
    """Covers Codex finding (3): holdings meta.filters and data.summary.source_coverage proof."""
    # 1. Filtered to rt-3b65a843 only (runtime_count=telemetry_runtime_count=1): rt-3b65a843 passes, other two exit 77.
    s1 = _build_three_account_replacement_scenario(tmp_path / "filtered_single")
    pbh1 = s1["after_snapshot"]["portfolio_book_holdings"]
    pbh1["meta"]["filters"] = {"runtime_id": "rt-3b65a843"}
    pbh1["data"]["summary"]["source_coverage"]["runtime_count"] = 1
    pbh1["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = 1
    pbh1["data"]["summary"]["runtime_count"] = 1
    pbh1["data"]["summary"]["telemetry_runtime_count"] = 1
    res1 = _run_continuity_cli(tmp_path / "filtered_single", s1)
    assert res1.returncode == 77, res1.stdout + res1.stderr
    p1 = json.loads(res1.stdout)
    assert p1["status"] == "unverifiable"
    by_rt1 = {a["runtime_id"]: a for a in p1["accounts"]}
    assert by_rt1["rt-3b65a843"]["status"] == "passed"
    assert by_rt1["rt-3252fa75"]["code"] == "bff_holdings_filter_excludes_target"
    assert by_rt1["rt-ad81501b"]["code"] == "bff_holdings_filter_excludes_target"

    # 2. Unfiltered (filters={}) but source_coverage only covers 1 runtime -> exit 77 coverage incomplete.
    s2 = _build_three_account_replacement_scenario(tmp_path / "unfiltered_incomplete")
    pbh2 = s2["after_snapshot"]["portfolio_book_holdings"]
    pbh2["data"]["summary"]["source_coverage"]["runtime_count"] = 1
    pbh2["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = 1
    pbh2["data"]["summary"]["runtime_count"] = 1
    pbh2["data"]["summary"]["telemetry_runtime_count"] = 1
    res2 = _run_continuity_cli(tmp_path / "unfiltered_incomplete", s2)
    assert res2.returncode == 77, res2.stdout + res2.stderr
    p2 = json.loads(res2.stdout)
    assert all(a["code"] == "bff_holdings_coverage_incomplete" for a in p2["accounts"])

    # 3. Telemetry missing for 1 of 3 runtimes (runtime_count=3, telemetry_runtime_count=2) -> exit 77.
    s3 = _build_three_account_replacement_scenario(tmp_path / "partial_telemetry")
    pbh3 = s3["after_snapshot"]["portfolio_book_holdings"]
    pbh3["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = 2
    pbh3["data"]["summary"]["telemetry_runtime_count"] = 2
    res3 = _run_continuity_cli(tmp_path / "partial_telemetry", s3)
    assert res3.returncode == 77, res3.stdout + res3.stderr
    assert all(a["code"] == "bff_holdings_coverage_incomplete" for a in json.loads(res3.stdout)["accounts"])

    # 4. Missing meta.filters or missing source_coverage -> exit 77 unverified.
    s4 = _build_three_account_replacement_scenario(tmp_path / "missing_filters")
    s4["after_snapshot"]["portfolio_book_holdings"]["meta"].pop("filters")
    res4 = _run_continuity_cli(tmp_path / "missing_filters", s4)
    assert res4.returncode == 77
    assert all(a["code"] == "bff_holdings_coverage_unverified" for a in json.loads(res4.stdout)["accounts"])

    s5 = _build_three_account_replacement_scenario(tmp_path / "missing_coverage")
    s5["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"].pop("source_coverage")
    res5 = _run_continuity_cli(tmp_path / "missing_coverage", s5)
    assert res5.returncode == 77
    assert all(a["code"] == "bff_holdings_coverage_unverified" for a in json.loads(res5.stdout)["accounts"])

    # 5. Multi-runtime filter covering all 3 runtimes with runtime_count=telemetry_runtime_count=3 -> exit 0.
    s6 = _build_three_account_replacement_scenario(tmp_path / "multi_filter_pass")
    s6["after_snapshot"]["portfolio_book_holdings"]["meta"]["filters"] = {
        "runtime_id": "rt-3b65a843,rt-3252fa75,rt-ad81501b",
    }
    res6 = _run_continuity_cli(tmp_path / "multi_filter_pass", s6)
    assert res6.returncode == 0, res6.stdout + res6.stderr
    assert json.loads(res6.stdout)["status"] == "passed"


def test_paper_ledger_replacement_continuity_enforces_segment_and_bff_timestamps(tmp_path):
    """Covers Codex finding (4): per-segment effective_at, strict owner captured_at, BFF last_fill_at and as_of."""
    # 1. rt-ad81501b successor effective_at moved to 12/12 (after 12/10 SELL and after_captured_at) -> exit 1 failed.
    s1 = _build_three_account_replacement_scenario(tmp_path / "eff_after_sell")
    s1["after_snapshot"]["bindings"][5]["effective_at"] = "2026-12-12T00:00:00Z"
    s1["after_snapshot"]["histories"]["rt-ad81501b"]["bindings"][1]["effective_at"] = "2026-12-12T00:00:00Z"
    r1 = _run_continuity_cli(tmp_path / "eff_after_sell", s1)
    assert r1.returncode == 1, r1.stdout + r1.stderr
    p1 = json.loads(r1.stdout)
    by_rt1 = {a["runtime_id"]: a for a in p1["accounts"]}
    assert by_rt1["rt-ad81501b"]["code"] == "fill_before_binding_effective_at"

    # 2. rt-3b65a843 (no post-retirement fill) successor effective_at after after_captured_at -> exit 77 unaligned.
    s2 = _build_three_account_replacement_scenario(tmp_path / "eff_after_capture")
    s2["after_snapshot"]["bindings"][1]["effective_at"] = "2026-12-12T00:00:00Z"
    s2["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][1]["effective_at"] = "2026-12-12T00:00:00Z"
    r2 = _run_continuity_cli(tmp_path / "eff_after_capture", s2)
    assert r2.returncode == 77, r2.stdout + r2.stderr
    by_rt2 = {a["runtime_id"]: a for a in json.loads(r2.stdout)["accounts"]}
    assert by_rt2["rt-3b65a843"]["code"] == "snapshot_time_unaligned"

    # 3. Missing effective_at on successor -> exit 77.
    s3 = _build_three_account_replacement_scenario(tmp_path / "missing_eff")
    s3["after_snapshot"]["bindings"][1].pop("effective_at")
    r3 = _run_continuity_cli(tmp_path / "missing_eff", s3)
    assert r3.returncode == 77
    assert json.loads(r3.stdout)["accounts"][0]["code"] == "binding_effective_at_missing_or_invalid"

    # 4. Both owner snapshots missing captured_at while BFF meta.snapshot_at is intact -> exit 77 (never borrow BFF time).
    s4 = _build_three_account_replacement_scenario(tmp_path / "owner_captured_missing")
    s4["before_snapshot"].pop("captured_at")
    s4["after_snapshot"].pop("captured_at")
    r4 = _run_continuity_cli(tmp_path / "owner_captured_missing", s4)
    assert r4.returncode == 77
    p4 = json.loads(r4.stdout)
    assert p4["status"] == "unverifiable" and p4["code"] == "snapshot_time_unaligned"

    # 5. Post-SELL rt-ad81501b with stale BFF last_fill_at=12/02 (with or without stale as_of) -> exit 1 mismatch.
    for case_name, set_stale_as_of in (("tp_stale_last_fill", False), ("tp_stale_last_fill_and_as_of", True)):
        sub = tmp_path / case_name
        sc = _build_three_account_replacement_scenario(sub)
        tp_row = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
        tp_row["performance_context"]["last_fill_at"] = "2026-12-02T02:00:00Z"
        tp_row["last_fill"]["at"] = "2026-12-02T02:00:00Z"
        if set_stale_as_of:
            tp_row["as_of"] = "2026-12-08T10:00:00Z"
            tp_row["performance_context"]["as_of"] = "2026-12-08T10:00:00Z"
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (case_name, res.stdout, res.stderr)
        by_rt = {a["runtime_id"]: a for a in json.loads(res.stdout)["accounts"]}
        assert by_rt["rt-ad81501b"]["code"] == "bff_last_fill_at_mismatch"

    # 6. Post-SELL rt-ad81501b with stale portfolio_book last_fill_at=12/02 -> exit 1 mismatch.
    s6 = _build_three_account_replacement_scenario(tmp_path / "pb_stale_last_fill")
    s6["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][2]["last_fill_at"] = "2026-12-02T02:00:00Z"
    r6 = _run_continuity_cli(tmp_path / "pb_stale_last_fill", s6)
    assert r6.returncode == 1, r6.stdout + r6.stderr
    by_rt6 = {a["runtime_id"]: a for a in json.loads(r6.stdout)["accounts"]}
    assert by_rt6["rt-ad81501b"]["code"] == "bff_last_fill_at_mismatch"

    # 7. Pre-replacement as_of (12/08 < retired_at 12/09) on after BFF -> exit 77 unaligned.
    s7 = _build_three_account_replacement_scenario(tmp_path / "pb_pre_retire_as_of")
    s7["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][2]["as_of"] = "2026-12-08T10:00:00Z"
    r7 = _run_continuity_cli(tmp_path / "pb_pre_retire_as_of", s7)
    assert r7.returncode == 77
    by_rt7 = {a["runtime_id"]: a for a in json.loads(r7.stdout)["accounts"]}
    assert by_rt7["rt-ad81501b"]["code"] == "bff_snapshot_time_unaligned"

    # 8. Zero-fill flat rt-3252fa75 falsely reporting a last_fill_at -> exit 1 mismatch.
    s8 = _build_three_account_replacement_scenario(tmp_path / "zero_fill_false_last_fill", zero_fill_flat=True)
    s8["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][1]["performance_context"]["last_fill_at"] = "2026-12-02T02:00:00Z"
    r8 = _run_continuity_cli(tmp_path / "zero_fill_false_last_fill", s8)
    assert r8.returncode == 1
    by_rt8 = {a["runtime_id"]: a for a in json.loads(r8.stdout)["accounts"]}
    assert by_rt8["rt-3252fa75"]["code"] == "bff_last_fill_at_mismatch"


def test_paper_ledger_replacement_continuity_verifies_corporate_actions_carry_and_timing(tmp_path):
    """Covers PR #8916 finding (1): corporate_actions carry, immutability, ex-date partition, and missing evidence."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _split_action(
        *, action_id: str = "ca-0050-20261204-split", effective_date: str = "2026-12-04",
        quantity_factor: float = 2.0, price_factor: float = 0.5, reference_price: float = 100.0,
    ):
        return {
            "action_id": action_id,
            "venue": "TWSE",
            "symbol": "0050",
            "action_type": "split",
            "effective_date": effective_date,
            "quantity_factor": quantity_factor,
            "price_factor": price_factor,
            "reference_price": reference_price,
        }

    def _rebuild_before_with_split(sc: dict, root: Path, split_action: dict):
        b1_old, b2_old, b3_old = sc["before_snapshot"]["bindings"]
        sc["before_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"] = [split_action]
        orig_root = sc["before_root"]
        sc["before_root"] = root
        accounts_before = []
        for b, rid in ((b1_old, "rt-3b65a843"), (b2_old, "rt-3252fa75"), (b3_old, "rt-ad81501b")):
            orig_path = orig_root / paper_account_state_filename(b)
            orig_rev = (
                json.loads(orig_path.read_text(encoding="utf-8")).get("ledger_revision")
                if orig_path.is_file() else None
            )
            ledger, new_path = _write_continuity_ledger(
                root, b, sc["before_snapshot"]["bindings"], sc["before_snapshot"]["histories"][rid],
            )
            if orig_rev is not None:
                payload = json.loads(new_path.read_text(encoding="utf-8"))
                payload["ledger_revision"] = orig_rev
                new_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
                ledger["ledger_revision"] = orig_rev
            accounts_before.append({"binding": b, "ledger": ledger})
        before_bff = _build_bff_bundle(accounts_before, snapshot_at=sc["before_captured"])
        for k, v in before_bff.items():
            sc["before_snapshot"][k] = v

    def _rebuild_after_with_split(sc: dict, root: Path, split_actions: list[dict]):
        bindings = sc["after_snapshot"]["bindings"]
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"] = list(split_actions)
        sc["after_root"] = root
        accounts_after = []
        for b, rid in ((bindings[1], "rt-3b65a843"), (bindings[3], "rt-3252fa75"), (bindings[5], "rt-ad81501b")):
            ledger, _ = _write_continuity_ledger(
                root, b, bindings, sc["after_snapshot"]["histories"][rid],
            )
            accounts_after.append({"binding": b, "ledger": ledger})
        after_bff = _build_bff_bundle(accounts_after, snapshot_at=sc["after_captured"])
        for k, v in after_bff.items():
            sc["after_snapshot"][k] = v

    # 1. Exact Codex counterexample: 12/04 split in before (430 shares), omitted in after (back to 215 shares) -> exit 1.
    s1 = _build_three_account_replacement_scenario(tmp_path / "ca_dropped_in_after")
    split_1204 = _split_action()
    _rebuild_before_with_split(s1, tmp_path / "ca_dropped_in_after" / "before_split_state", split_1204)
    assert s1["before_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0]["quantity"] == 430.0
    r1 = _run_continuity_cli(tmp_path / "ca_dropped_in_after", s1)
    assert r1.returncode == 1, r1.stdout + r1.stderr
    by_rt1 = {a["runtime_id"]: a for a in json.loads(r1.stdout)["accounts"]}
    assert by_rt1["rt-3b65a843"]["status"] == "failed"
    assert by_rt1["rt-3b65a843"]["code"] == "corporate_action_prefix_mismatch"
    assert by_rt1["rt-3252fa75"]["status"] == "passed"
    assert by_rt1["rt-ad81501b"]["status"] == "passed"

    # 2. Same action_id mutated in after (e.g. 4:1 instead of 2:1) -> exit 1 corporate_action_prefix_mismatch.
    s2 = _build_three_account_replacement_scenario(tmp_path / "ca_mutated_in_after")
    _rebuild_before_with_split(s2, tmp_path / "ca_mutated_in_after" / "before_split_state", split_1204)
    _rebuild_after_with_split(
        s2,
        tmp_path / "ca_mutated_in_after" / "after_split_state",
        [_split_action(quantity_factor=4.0, price_factor=0.25, reference_price=50.0)],
    )
    r2 = _run_continuity_cli(tmp_path / "ca_mutated_in_after", s2)
    assert r2.returncode == 1, r2.stdout + r2.stderr
    by_rt2 = {a["runtime_id"]: a for a in json.loads(r2.stdout)["accounts"]}
    assert by_rt2["rt-3b65a843"]["code"] == "corporate_action_prefix_mismatch"

    # 3. Split carried faithfully across replacement (430 -> 430) -> exit 0 passed.
    booked_1204 = {**split_1204, "applied_at": "2026-12-04T01:00:00Z"}
    s3 = _build_three_account_replacement_scenario(tmp_path / "ca_carried_pass")
    _rebuild_before_with_split(s3, tmp_path / "ca_carried_pass" / "before_split_state", booked_1204)
    _rebuild_after_with_split(s3, tmp_path / "ca_carried_pass" / "after_split_state", [booked_1204])
    r3 = _run_continuity_cli(tmp_path / "ca_carried_pass", s3)
    assert r3.returncode == 0, r3.stdout + r3.stderr
    by_rt3 = {a["runtime_id"]: a for a in json.loads(r3.stdout)["accounts"]}
    assert by_rt3["rt-3b65a843"]["retired_holdings"] == {"0050.TWSE": 430.0}
    assert by_rt3["rt-3b65a843"]["after_holdings"] == {"0050.TWSE": 430.0}

    # 4. Post-retirement split (12/10 > retired_tw_date 12/09) -> retired=215, after=430, exit 0 passed.
    s4 = _build_three_account_replacement_scenario(tmp_path / "ca_post_retire_pass")
    split_1210 = _split_action(action_id="ca-0050-20261210-split", effective_date="2026-12-10")
    split_1210["applied_at"] = "2026-12-10T01:00:00Z"
    _rebuild_after_with_split(s4, tmp_path / "ca_post_retire_pass" / "after_split_state", [split_1210])
    r4 = _run_continuity_cli(tmp_path / "ca_post_retire_pass", s4)
    assert r4.returncode == 0, r4.stdout + r4.stderr
    by_rt4 = {a["runtime_id"]: a for a in json.loads(r4.stdout)["accounts"]}
    assert by_rt4["rt-3b65a843"]["retired_holdings"] == {"0050.TWSE": 215.0}
    assert by_rt4["rt-3b65a843"]["after_holdings"] == {"0050.TWSE": 430.0}

    # 5. Same-day split on retired_tw_date (12/09) without timestamp -> exit 77 corporate_action_time_ambiguous.
    s5 = _build_three_account_replacement_scenario(tmp_path / "ca_ambiguous_date")
    split_1209 = _split_action(action_id="ca-0050-20261209-split", effective_date="2026-12-09")
    _rebuild_after_with_split(s5, tmp_path / "ca_ambiguous_date" / "after_split_state", [split_1209])
    r5 = _run_continuity_cli(tmp_path / "ca_ambiguous_date", s5)
    assert r5.returncode == 77, r5.stdout + r5.stderr
    by_rt5 = {a["runtime_id"]: a for a in json.loads(r5.stdout)["accounts"]}
    assert by_rt5["rt-3b65a843"]["code"] == "corporate_action_time_ambiguous"

    # 6. Ledger records applied_corporate_action_ids while history omits corporate_actions -> exit 77 missing evidence.
    s6 = _build_three_account_replacement_scenario(tmp_path / "ca_missing_evidence")
    _rebuild_before_with_split(s6, tmp_path / "ca_missing_evidence" / "before_split_state", split_1204)
    _rebuild_after_with_split(s6, tmp_path / "ca_missing_evidence" / "after_split_state", [split_1204])
    s6["after_snapshot"]["histories"]["rt-3b65a843"].pop("corporate_actions")
    r6 = _run_continuity_cli(tmp_path / "ca_missing_evidence", s6)
    assert r6.returncode == 77, r6.stdout + r6.stderr
    by_rt6 = {a["runtime_id"]: a for a in json.loads(r6.stdout)["accounts"]}
    assert by_rt6["rt-3b65a843"]["code"] == "corporate_action_evidence_missing"


def test_paper_ledger_replacement_continuity_rejects_event_metadata_and_bff_source_attribution_conflicts(tmp_path):
    """Covers PR #8916 finding (2): event metadata.{tenant_id,binding_id,...} and BFF telemetry_summary/context identity."""
    def _run_case(name: str, mutator, *, target_rt: str, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        assert payload["status"] == "failed", (name, payload)
        by_rt = {a["runtime_id"]: a for a in payload["accounts"]}
        assert by_rt[target_rt]["status"] == "failed", (name, payload)
        assert by_rt[target_rt]["code"] == expected_code, (name, payload)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, payload)

    # Exact Codex counterexamples on rt-ad81501b successor SELL metadata.
    _run_case(
        "sell_meta_other_tenant",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__("tenant_id", "other"),
        target_rt="rt-ad81501b",
        expected_code="history_attribution_mismatch",
    )
    _run_case(
        "sell_meta_old_binding",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__("binding_id", "rb-qh-old"),
        target_rt="rt-ad81501b",
        expected_code="history_attribution_mismatch",
    )
    _run_case(
        "sell_meta_other_pool",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__("capital_pool_id", "pool-other"),
        target_rt="rt-ad81501b",
        expected_code="history_attribution_mismatch",
    )
    _run_case(
        "sell_meta_live_stage",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__("deployment_stage", "live"),
        target_rt="rt-ad81501b",
        expected_code="history_attribution_mismatch",
    )

    # Exact Codex counterexamples on rt-3b65a843 after trading_pulse.telemetry_summary & performance_context.
    _run_case(
        "tp_telemetry_summary_old_binding",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__("runtime_binding_id", "rb-hy-old"),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )
    _run_case(
        "tp_telemetry_summary_live_stage",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__("deployment_stage", "live"),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )
    _run_case(
        "tp_performance_context_old_binding",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"].__setitem__("runtime_binding_id", "rb-hy-old"),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )


def test_paper_ledger_replacement_continuity_aligns_persisted_ledger_timestamps(tmp_path):
    """Covers PR #8916 finding (3): persisted ledger ledger_started_at, first_fill_at, and last_fill_at alignment."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _mutate_after_ledger(name: str, target_rt: str, binding_idx: int, updater, *, expected_exit: int, expected_code: str, zero_fill_flat: bool = False):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub, zero_fill_flat=zero_fill_flat)
        target_binding = sc["after_snapshot"]["bindings"][binding_idx]
        lpath = sc["after_root"] / paper_account_state_filename(target_binding)
        payload = json.loads(lpath.read_text(encoding="utf-8"))
        updater(payload)
        lpath.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample: rt-ad81501b after ledger last_fill_at=12/14 10:00Z while captured_at=12/10 10:00Z, last fill=12/10 02:00Z.
    _mutate_after_ledger(
        "after_ledger_future_last_fill",
        "rt-ad81501b",
        5,
        lambda p: p.__setitem__("last_fill_at", "2026-12-14T10:00:00Z"),
        expected_exit=1,
        expected_code="ledger_last_fill_at_mismatch",
    )
    # Stale after ledger last_fill_at=12/02 02:00Z -> exit 1 ledger_last_fill_at_mismatch.
    _mutate_after_ledger(
        "after_ledger_stale_last_fill",
        "rt-ad81501b",
        5,
        lambda p: p.__setitem__("last_fill_at", "2026-12-02T02:00:00Z"),
        expected_exit=1,
        expected_code="ledger_last_fill_at_mismatch",
    )
    # Wrong first_fill_at -> exit 1 ledger_first_fill_at_mismatch.
    _mutate_after_ledger(
        "after_ledger_wrong_first_fill",
        "rt-ad81501b",
        5,
        lambda p: p.__setitem__("first_fill_at", "2026-12-02T03:00:00Z"),
        expected_exit=1,
        expected_code="ledger_first_fill_at_mismatch",
    )
    # Missing last_fill_at on filled ledger -> exit 77 ledger_timestamp_missing.
    _mutate_after_ledger(
        "after_ledger_missing_last_fill",
        "rt-ad81501b",
        5,
        lambda p: p.__setitem__("last_fill_at", None),
        expected_exit=77,
        expected_code="ledger_timestamp_missing",
    )
    # Zero-fill flat ledger with non-null last_fill_at -> exit 1 ledger_last_fill_at_mismatch.
    _mutate_after_ledger(
        "zero_fill_ledger_spurious_last_fill",
        "rt-3252fa75",
        3,
        lambda p: p.__setitem__("last_fill_at", "2026-12-02T02:00:00Z"),
        expected_exit=1,
        expected_code="ledger_last_fill_at_mismatch",
        zero_fill_flat=True,
    )
    # Zero-fill flat ledger with ledger_started_at after captured_at -> exit 77 snapshot_time_unaligned.
    _mutate_after_ledger(
        "zero_fill_ledger_future_started",
        "rt-3252fa75",
        3,
        lambda p: p.__setitem__("ledger_started_at", "2026-12-14T10:00:00Z"),
        expected_exit=77,
        expected_code="snapshot_time_unaligned",
        zero_fill_flat=True,
    )


def test_paper_ledger_replacement_continuity_rejects_unattributed_holdings_and_splits_77_vs_1(tmp_path):
    """Covers PR #8916 finding (4): unattributed holdings (missing runtime_id) exit 77 vs attributed contradictions exit 1."""
    def _add_holding_row(sc: dict, extra_item: dict):
        pbh = sc["after_snapshot"]["portfolio_book_holdings"]
        pbh["data"]["items"].append(extra_item)
        new_total = len(pbh["data"]["items"])
        pbh["page_info"]["total"] = new_total
        pbh["data"]["summary"]["holding_count"] = new_total
        pbh["data"]["summary"]["source_row_count"] = new_total
        pbh["data"]["summary"]["source_coverage"]["source_row_count"] = new_total

    # 1. Exact Codex counterexample: pool-qh/persona-qh/2330.TWSE x 10 without runtime_id (total/counts updated to 2) -> exit 77 attribution_missing.
    s1 = _build_three_account_replacement_scenario(tmp_path / "missing_rid_pool_persona")
    _add_holding_row(s1, {
        "holding_id": ":2330.TWSE",
        "capital_pool_id": "pool-qh",
        "persona_id": "persona-qh",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    r1 = _run_continuity_cli(tmp_path / "missing_rid_pool_persona", s1)
    assert r1.returncode == 77, r1.stdout + r1.stderr
    p1 = json.loads(r1.stdout)
    assert p1["status"] == "unverifiable"
    by_rt1 = {a["runtime_id"]: a for a in p1["accounts"]}
    assert by_rt1["rt-3b65a843"]["status"] == "passed"
    assert by_rt1["rt-3252fa75"]["status"] == "passed"
    assert by_rt1["rt-ad81501b"]["status"] == "unverifiable"
    assert by_rt1["rt-ad81501b"]["code"] == "attribution_missing"

    # 2. Completely unattributed holding row (no runtime_id/pool/persona) -> exit 77 attribution_missing for all 3 accounts.
    s2 = _build_three_account_replacement_scenario(tmp_path / "missing_rid_completely_unattributed")
    _add_holding_row(s2, {
        "holding_id": ":2330.TWSE",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    r2 = _run_continuity_cli(tmp_path / "missing_rid_completely_unattributed", s2)
    assert r2.returncode == 77, r2.stdout + r2.stderr
    p2 = json.loads(r2.stdout)
    assert all(a["status"] == "unverifiable" and a["code"] == "attribution_missing" for a in p2["accounts"])

    # 3. Missing runtime_id BUT explicitly attributed to rt-ad81501b successor binding -> contradicts flat book, exit 1 failed.
    s3 = _build_three_account_replacement_scenario(tmp_path / "missing_rid_with_binding_contradiction")
    _add_holding_row(s3, {
        "holding_id": ":2330.TWSE",
        "runtime_binding_id": "rb-qh-new",
        "capital_pool_id": "pool-qh",
        "persona_id": "persona-qh",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    r3 = _run_continuity_cli(tmp_path / "missing_rid_with_binding_contradiction", s3)
    assert r3.returncode == 1, r3.stdout + r3.stderr
    by_rt3 = {a["runtime_id"]: a for a in json.loads(r3.stdout)["accounts"]}
    assert by_rt3["rt-ad81501b"]["status"] == "failed"
    assert by_rt3["rt-ad81501b"]["code"] == "bff_portfolio_book_holdings_mismatch"

    # 4. Attributed with runtime_id=rt-ad81501b on flat account -> exit 1 bff_portfolio_book_holdings_mismatch.
    s4 = _build_three_account_replacement_scenario(tmp_path / "attributed_contradiction")
    _add_holding_row(s4, {
        "holding_id": "rt-ad81501b:2330.TWSE",
        "runtime_id": "rt-ad81501b",
        "runtime_binding_id": "rb-qh-new",
        "capital_pool_id": "pool-qh",
        "persona_id": "persona-qh",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    r4 = _run_continuity_cli(tmp_path / "attributed_contradiction", s4)
    assert r4.returncode == 1, r4.stdout + r4.stderr
    by_rt4 = {a["runtime_id"]: a for a in json.loads(r4.stdout)["accounts"]}
    assert by_rt4["rt-ad81501b"]["code"] == "bff_portfolio_book_holdings_mismatch"

    # 5. Conflicting runtime_id=rt-other + runtime_binding_id=rb-qh-new -> exit 1 bff_attribution_mismatch.
    s5 = _build_three_account_replacement_scenario(tmp_path / "conflicting_rid_and_bid")
    _add_holding_row(s5, {
        "holding_id": "rt-other:2330.TWSE",
        "runtime_id": "rt-other",
        "runtime_binding_id": "rb-qh-new",
        "capital_pool_id": "pool-qh",
        "persona_id": "persona-qh",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    r5 = _run_continuity_cli(tmp_path / "conflicting_rid_and_bid", s5)
    assert r5.returncode == 1, r5.stdout + r5.stderr
    by_rt5 = {a["runtime_id"]: a for a in json.loads(r5.stdout)["accounts"]}
    assert by_rt5["rt-ad81501b"]["code"] == "bff_attribution_mismatch"


def test_paper_ledger_replacement_continuity_verifies_instrument_positions_and_integer_fill_count(tmp_path):
    """Covers PR #8916 round-3 finding (1): persisted instrument_positions/ledger_book_from_state & non-bool fill_count."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _mutate_ledger(name: str, *, use_before: bool, binding_idx: int, target_rt: str, mutator, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        snap = sc["before_snapshot"] if use_before else sc["after_snapshot"]
        root = sc["before_root"] if use_before else sc["after_root"]
        lpath = root / paper_account_state_filename(snap["bindings"][binding_idx])
        payload = json.loads(lpath.read_text(encoding="utf-8"))
        mutator(payload)
        lpath.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == "failed", (name, report)
        assert by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    _mutate_ledger(
        "after_empty_instrument_positions",
        use_before=False,
        binding_idx=1,
        target_rt="rt-3b65a843",
        mutator=lambda p: p.__setitem__("instrument_positions", []),
        expected_code="ledger_instrument_positions_mismatch",
    )
    _mutate_ledger(
        "before_empty_instrument_positions",
        use_before=True,
        binding_idx=0,
        target_rt="rt-3b65a843",
        mutator=lambda p: p.__setitem__("instrument_positions", []),
        expected_code="ledger_instrument_positions_mismatch",
    )
    _mutate_ledger(
        "after_wrong_instrument_binding",
        use_before=False,
        binding_idx=1,
        target_rt="rt-3b65a843",
        mutator=lambda p: p["instrument_positions"][0].__setitem__("persona_binding_id", "rb-cc-new"),
        expected_code="ledger_instrument_positions_mismatch",
    )
    _mutate_ledger(
        "after_wrong_instrument_qty",
        use_before=False,
        binding_idx=1,
        target_rt="rt-3b65a843",
        mutator=lambda p: p["instrument_positions"][0].__setitem__("quantity", 100.0),
        expected_code="ledger_instrument_positions_mismatch",
    )
    _mutate_ledger(
        "after_bool_fill_count",
        use_before=False,
        binding_idx=1,
        target_rt="rt-3b65a843",
        mutator=lambda p: p.__setitem__("fill_count", True),
        expected_code="ledger_fill_count_mismatch",
    )


def test_paper_ledger_replacement_continuity_verifies_pnl_snapshots_and_recorded_initial_cash(tmp_path):
    """Covers PR #8916 round-3 finding (2): pnl_snapshots attribution/counts/time & metadata.ledger_initial_cash."""
    def _hy_pnl_snap(
        *,
        fill_count: int = 1,
        pool_id: str = "pool-hy",
        created_at: str = "2026-12-10T09:00:00Z",
        include_paper_account: bool = True,
        initial_cash: float | None = 100000.0,
    ):
        meta = {"runtime_binding_id": "rb-hy-new"}
        if include_paper_account:
            meta["paper_account"] = {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-3b65a843",
                "capital_pool_id": "pool-hy",
                "deployment_mode": "paper",
            }
        metrics = {"fill_count": fill_count, "cash": 56938.73, "open_position_count": 1, "pnl": 0.0}
        if initial_cash is not None:
            metrics["initial_cash"] = initial_cash
        return {
            "event_id": "ev-hy-snap-new",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-new",
            "runtime_binding_id": "rb-hy-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "created_at": created_at,
            "metadata": meta,
            "metrics": metrics,
        }

    def _run_case(name: str, mutator, *, target_rt: str, expected_exit: int, expected_code: str | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        if expected_exit == 0:
            assert report["status"] == "passed", (name, report)
            assert all(a["status"] == "passed" for a in report["accounts"]), (name, report)
            return
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        assert by_rt[target_rt]["status"] == expected_status, (name, report)
        assert by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    _run_case(
        "valid_hy_pnl_snapshot_control",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=0,
    )
    _run_case(
        "hy_pnl_snapshot_global_fill_gap",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=2)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="committed_fill_history_gap",
    )
    _run_case(
        "hy_pnl_snapshot_pool_mismatch",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, pool_id="pool-cc")},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_attribution_mismatch",
    )
    _run_case(
        "hy_pnl_snapshot_per_binding_fill_gap",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, include_paper_account=False)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="committed_fill_history_gap",
    )
    _run_case(
        "qh_sell_ledger_initial_cash_mismatch",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__(
            "ledger_initial_cash", 99999.0,
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="ledger_initial_cash_mismatch",
    )
    _run_case(
        "hy_missing_recorded_starting_cash",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"]["events"][0]["metadata"].pop("ledger_initial_cash"),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="recorded_starting_cash_unavailable",
    )
    _run_case(
        "hy_pnl_snapshot_missing_initial_cash",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, initial_cash=None)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="recorded_starting_cash_unavailable",
    )
    _run_case(
        "hy_pnl_snapshot_future_created_at",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, created_at="2026-12-14T09:00:00Z")},
        ),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="snapshot_time_unaligned",
    )


def test_paper_ledger_replacement_continuity_verifies_bff_nested_snapshot_time_and_trade_count(tmp_path):
    """Covers PR #8916 round-3 finding (3): performance_context.snapshot_at & telemetry_summary.executed_trade_count."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0])
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["code"] == expected_code, (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed", (name, report)
        assert by_rt["rt-ad81501b"]["status"] == "passed", (name, report)

    _run_case(
        "pc_snapshot_at_pre_retirement",
        lambda row: row["performance_context"].__setitem__("snapshot_at", "2026-12-08T10:00:00Z"),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )
    _run_case(
        "pc_snapshot_at_missing",
        lambda row: row["performance_context"].pop("snapshot_at"),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )
    _run_case(
        "ts_executed_trade_count_zero",
        lambda row: row["telemetry_summary"].__setitem__("executed_trade_count", 0),
        expected_exit=1,
        expected_code="bff_trading_pulse_trade_count_mismatch",
    )
    _run_case(
        "ts_executed_trade_count_bool",
        lambda row: row["telemetry_summary"].__setitem__("executed_trade_count", True),
        expected_exit=1,
        expected_code="bff_trading_pulse_trade_count_mismatch",
    )


def test_paper_ledger_replacement_continuity_distinguishes_missing_runtime_id_77_from_row_ambiguity_1(tmp_path):
    """Covers PR #8916 round-3 finding (4): missing runtime_id with unique binding exits 77; duplicate/conflict exits 1."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["code"] == expected_code, (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed", (name, report)
        assert by_rt["rt-ad81501b"]["status"] == "passed", (name, report)

    _run_case(
        "tp_missing_runtime_id_only",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].pop("runtime_id"),
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "pb_missing_runtime_id_only",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0].pop("runtime_id"),
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_missing_runtime_id_with_cash_contradiction",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].pop("runtime_id"),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("cash", 100000.0),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_cash_mismatch",
    )
    _run_case(
        "tp_duplicate_binding_row_without_runtime_id",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"].append({
                **dict(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]),
                "runtime_id": None,
            }),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__(
                "runtime_count",
                len(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]),
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
                "runtime_count",
                len(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]),
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__(
                "total_trades",
                sum(
                    r["telemetry_summary"]["metrics"]["total_trades"]
                    for r in sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]
                ),
            ),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_row_ambiguous",
    )
    _run_case(
        "pb_duplicate_binding_row_without_runtime_id",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"].append({
                **dict(sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0]),
                "runtime_id": None,
            }),
            sc["after_snapshot"]["portfolio_book"]["data"].__setitem__(
                "totalCash",
                round(
                    sum(
                        float(r["cash"])
                        for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
                    ),
                    6,
                ),
            ),
            sc["after_snapshot"]["portfolio_book"]["data"]["summary"].update({
                "total_cash": sc["after_snapshot"]["portfolio_book"]["data"]["totalCash"],
                "runtime_count": 4,
                "paper_runtime_count": 4,
                "telemetry_runtime_count": 4,
                "paused_runtime_count": 3,
                "total_trades": sum(
                    int(r["fill_count"])
                    for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
                ),
            }),
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_row_ambiguous",
    )


def test_paper_ledger_replacement_continuity_verifies_pnl_snapshot_event_id_and_time_aligned_metrics(tmp_path):
    """Covers PR #8916 round-4 finding (1): pnl_snapshots event_id required & time-aligned global/local metrics."""
    def _hy_pnl_snap(
        *,
        event_id: str | None = "ev-hy-snap-new",
        fill_count: int = 1,
        cash: float | None = 56938.73,
        open_position_count: int | None = 1,
        created_at: str = "2026-12-10T09:00:00Z",
        include_paper_account: bool = True,
    ):
        meta = {"runtime_binding_id": "rb-hy-new"}
        if include_paper_account:
            meta["paper_account"] = {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-3b65a843",
                "capital_pool_id": "pool-hy",
                "deployment_mode": "paper",
            }
        metrics = {"initial_cash": 100000.0, "fill_count": fill_count, "pnl": 0.0}
        if cash is not None:
            metrics["cash"] = cash
        if open_position_count is not None:
            metrics["open_position_count"] = open_position_count
        snap = {
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-new",
            "runtime_binding_id": "rb-hy-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_stage": "paper",
            "created_at": created_at,
            "metadata": meta,
            "metrics": metrics,
        }
        if event_id is not None:
            snap["event_id"] = event_id
        return snap

    def _qh_old_pnl_snap(*, fill_count: int = 1, cash: float = 89985.75, open_position_count: int = 1):
        return {
            "event_id": "ev-qh-snap-old",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-qh-old",
            "runtime_binding_id": "rb-qh-old",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "deployment_stage": "paper",
            "created_at": "2026-12-09T09:59:00Z",
            "metadata": {
                "runtime_binding_id": "rb-qh-old",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-ad81501b",
                    "capital_pool_id": "pool-qh",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": cash,
                "fill_count": fill_count,
                "open_position_count": open_position_count,
                "pnl": 0.0,
            },
        }

    def _run_case(name: str, mutator, *, target_rt: str, expected_exit: int, expected_code: str | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        if expected_exit == 0:
            assert report["status"] == "passed" and report["complete_proof"] is True, (name, report)
            return
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        assert by_rt[target_rt]["status"] == expected_status, (name, report)
        assert by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    _run_case(
        "qh_pre_retirement_valid_snapshot",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"].__setitem__(
            "pnl_snapshots", {"rb-qh-old": _qh_old_pnl_snap(fill_count=1)},
        ),
        target_rt="rt-ad81501b",
        expected_exit=0,
    )
    _run_case(
        "hy_missing_event_id",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(event_id=None)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="history_checkpoint_incomplete",
    )
    _run_case(
        "hy_duplicate_fill_event_id",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(event_id="ev-hy-1")},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_checkpoint_invalid",
    )
    _run_case(
        "hy_reset_metrics_fill_zero_cash_100k_open_zero",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=0, cash=100000.0, open_position_count=0)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_checkpoint_mismatch",
    )
    _run_case(
        "hy_reset_cash_100k_only",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, cash=100000.0, open_position_count=1)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_checkpoint_mismatch",
    )
    _run_case(
        "hy_reset_open_position_count_zero",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(fill_count=1, cash=56938.73, open_position_count=0)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_checkpoint_mismatch",
    )
    _run_case(
        "hy_local_scope_reset_metrics_contradicts_carried_book",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {
                "rb-hy-new": _hy_pnl_snap(
                    fill_count=0, cash=100000.0, open_position_count=0, include_paper_account=False,
                ),
            },
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="history_checkpoint_mismatch",
    )
    _run_case(
        "qh_old_snapshot_borrows_future_successor_fill",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"].__setitem__(
            "pnl_snapshots", {"rb-qh-old": _qh_old_pnl_snap(fill_count=2)},
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="committed_fill_history_gap",
    )
    _run_case(
        "hy_missing_cash_metric",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots", {"rb-hy-new": _hy_pnl_snap(cash=None)},
        ),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="history_checkpoint_incomplete",
    )


def test_paper_ledger_replacement_continuity_verifies_bff_summary_scope_telemetry_times_and_predecessor_rows(tmp_path):
    """Covers PR #8916 round-4 finding (2): summary.operator_scope, summary.snapshot_at, row.tenant_id, telemetry times, predecessor rows."""
    def _run_case(name: str, mutator, *, target_rt: str | None, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        if target_rt is None:
            assert all(a["status"] == expected_status and a["code"] == expected_code for a in report["accounts"]), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == expected_status, (name, report)
            assert by_rt[target_rt]["code"] == expected_code, (name, report)
            for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
                if other_rt != target_rt:
                    assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    _run_case(
        "tp_summary_operator_scope_other_tenant",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__("tenant_id", "tenant-other"),
        target_rt=None,
        expected_exit=1,
        expected_code="bff_attribution_mismatch",
    )
    _run_case(
        "tp_summary_operator_scope_missing_tenant",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].pop("tenant_id"),
        target_rt=None,
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_row_missing_tenant_id",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].pop("tenant_id"),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_row_missing_tenant_id_with_cash_contradiction",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].pop("tenant_id"),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("cash", 100000.0),
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="bff_trading_pulse_cash_mismatch",
    )
    _run_case(
        "tp_summary_snapshot_at_before_captured",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__("snapshot_at", sc["before_captured"]),
        target_rt=None,
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )

    # All four telemetry/report timestamps pre-effective_at (12/08 10:00Z) on rb-hy-new -> exit 1 bff_telemetry_time_mismatch.
    _run_case(
        "hy_all_telemetry_timestamps_pre_effective",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].update({
                "collected_at": "2026-12-08T10:00:00Z",
                "last_event_at": "2026-12-08T10:00:00Z",
                "projection_updated_at": "2026-12-08T10:00:00Z",
            }),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"].__setitem__(
                "latest_report_at", "2026-12-08T10:00:00Z",
            ),
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )
    for container_key, ts_field in (
        ("telemetry_summary", "collected_at"),
        ("telemetry_summary", "last_event_at"),
        ("telemetry_summary", "projection_updated_at"),
        ("performance_context", "latest_report_at"),
    ):
        _run_case(
            f"hy_{ts_field}_pre_effective",
            lambda sc, ck=container_key, tf=ts_field: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0][ck].__setitem__(
                tf, "2026-12-08T10:00:00Z",
            ),
            target_rt="rt-3b65a843",
            expected_exit=1,
            expected_code="bff_telemetry_time_mismatch",
        )

    # Telemetry timestamp >= effective_at (12/09 09:59:59Z) but < retired_at (12/09 10:00:00Z) -> exit 77 unaligned.
    _run_case(
        "hy_collected_at_pre_retirement",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "collected_at", "2026-12-09T09:59:59Z",
        ),
        target_rt="rt-3b65a843",
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )

    # Adding rb-hy-old row lacking runtime_id alongside rb-hy-new row in TP or PB must fail closed (exit 1).
    _run_case(
        "tp_predecessor_row_without_runtime_id_coexists_with_successor",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"].append({
                **dict(sc["before_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]),
                "runtime_id": None,
            }),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__(
                "runtime_count",
                len(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]),
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
                "runtime_count",
                len(sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]),
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__(
                "total_trades",
                sum(
                    r["telemetry_summary"]["metrics"]["total_trades"]
                    for r in sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]
                ),
            ),
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="bff_trading_pulse_row_ambiguous",
    )
    _run_case(
        "pb_predecessor_row_without_runtime_id_coexists_with_successor",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"].append({
                **dict(sc["before_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0]),
                "runtime_id": None,
            }),
            sc["after_snapshot"]["portfolio_book"]["data"].__setitem__(
                "totalCash",
                round(
                    sum(
                        float(r["cash"])
                        for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
                    ),
                    6,
                ),
            ),
            sc["after_snapshot"]["portfolio_book"]["data"]["summary"].update({
                "total_cash": sc["after_snapshot"]["portfolio_book"]["data"]["totalCash"],
                "runtime_count": 4,
                "paper_runtime_count": 4,
                "telemetry_runtime_count": 4,
                "active_runtime_count": 2,
                "total_trades": sum(
                    int(r["fill_count"])
                    for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
                ),
            }),
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="bff_portfolio_book_row_ambiguous",
    )
    _run_case(
        "pbh_predecessor_item_without_runtime_id_coexists_with_successor",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"].append({
                **dict(sc["before_snapshot"]["portfolio_book_holdings"]["data"]["items"][0]),
                "runtime_id": None,
            }),
            sc["after_snapshot"]["portfolio_book_holdings"]["page_info"].__setitem__("total", 2),
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"].__setitem__("holding_count", 2),
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"].__setitem__("source_row_count", 2),
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_coverage"].__setitem__(
                "source_row_count", 2,
            ),
        ),
        target_rt="rt-3b65a843",
        expected_exit=1,
        expected_code="bff_portfolio_book_holdings_mismatch",
    )


def test_paper_ledger_replacement_continuity_rejects_duplicate_runtime_ids_and_separates_subset_diagnostic(tmp_path):
    """Covers PR #8916 round-4 finding (3): reject duplicate --runtime-id and separate subset diagnostics from 3-account proof."""
    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"

    # 1. Delete other two after histories + repeat --runtime-id rt-3b65a843 x3 -> exit 1 failed (duplicate_runtime_id).
    s_dup = _build_three_account_replacement_scenario(tmp_path / "dup_rid")
    s_dup["after_snapshot"]["histories"].pop("rt-3252fa75")
    s_dup["after_snapshot"]["histories"].pop("rt-ad81501b")
    res_dup = _run_continuity_cli(tmp_path / "dup_rid", s_dup, runtime_ids=["rt-3b65a843", "rt-3b65a843", "rt-3b65a843"])
    assert res_dup.returncode == 1, res_dup.stdout + res_dup.stderr
    rep_dup = json.loads(res_dup.stdout)
    assert rep_dup["status"] == "failed"
    assert rep_dup["code"] == "duplicate_runtime_id"
    assert rep_dup["complete_proof"] is False
    assert rep_dup["accounts"] == []

    # 2. Single --runtime-id rt-3b65a843 diagnostic subset -> exit 77 unverifiable, scope='replacement_continuity_subset', complete_proof=False.
    s_sub = _build_three_account_replacement_scenario(tmp_path / "subset_only")
    s_sub["after_snapshot"]["histories"].pop("rt-3252fa75")
    s_sub["after_snapshot"]["histories"].pop("rt-ad81501b")
    res_sub = _run_continuity_cli(tmp_path / "subset_only", s_sub, runtime_ids=["rt-3b65a843"])
    assert res_sub.returncode == 77, res_sub.stdout + res_sub.stderr
    rep_sub = json.loads(res_sub.stdout)
    assert rep_sub["status"] == "unverifiable"
    assert rep_sub["scope"] == "replacement_continuity_subset"
    assert rep_sub["code"] == "incomplete_designated_runtime_sample"
    assert rep_sub["complete_proof"] is False
    assert rep_sub["missing_designated_runtime_ids"] == ["rt-3252fa75", "rt-ad81501b"]
    assert rep_sub["accounts"][0]["status"] == "passed"

    # 3. All 3 unique designated runtime IDs (reversed order) -> exit 0 passed, scope='replacement_continuity', complete_proof=True.
    s_full = _build_three_account_replacement_scenario(tmp_path / "all_three_explicit")
    res_full = _run_continuity_cli(
        tmp_path / "all_three_explicit", s_full,
        runtime_ids=["rt-ad81501b", "rt-3252fa75", "rt-3b65a843"],
    )
    assert res_full.returncode == 0, res_full.stdout + res_full.stderr
    rep_full = json.loads(res_full.stdout)
    assert rep_full["status"] == "passed"
    assert rep_full["scope"] == "replacement_continuity"
    assert rep_full["complete_proof"] is True
    assert rep_full["missing_designated_runtime_ids"] == []

    # 4. Single-point CLI also rejects duplicate --runtime-id.
    single_snap = tmp_path / "single_dup_snap.json"
    single_snap.write_text(json.dumps({
        "bindings": s_full["after_snapshot"]["bindings"],
        "histories": s_full["after_snapshot"]["histories"],
    }), encoding="utf-8")
    res_single_dup = subprocess.run(
        [
            sys.executable, str(probe_path),
            "--snapshot", str(single_snap),
            "--state-root", str(s_full["after_root"]),
            "--runtime-id", "rt-3b65a843",
            "--runtime-id", "rt-3b65a843",
        ],
        cwd=probe_path.parents[2], capture_output=True, text=True, timeout=30, check=False,
    )
    assert res_single_dup.returncode == 1
    assert json.loads(res_single_dup.stdout)["code"] == "paper_account_ledger_audit_failed"


def test_paper_ledger_replacement_continuity_verifies_fill_booked_state_and_successor_cumulative_count(tmp_path):
    """Covers PR #8916 round-4 finding (1): per-fill booked cash/position state & successor cumulative fill count."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _run_case(name: str, mutator, *, target_rt: str, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == expected_status, (name, report)
        assert by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # 1a. Exact Codex counterexample: ev-qh-2 position_quantity_before/after/position_quantity set to 0/-10/-10 -> exit 1.
    _run_case(
        "qh_sell_booked_position_reset",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].update({
            "position_quantity_before": 0.0,
            "position_quantity_after": -10.0,
            "position_quantity": -10.0,
        }),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="fill_booked_state_mismatch",
    )

    # 1b. Exact Codex counterexample: ev-qh-2 metadata.ledger_cash=0 -> exit 1.
    _run_case(
        "qh_sell_ledger_cash_zero",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__(
            "ledger_cash", 0.0,
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="fill_booked_state_mismatch",
    )

    # 1c. ev-qh-2 cash_before or cash_after mismatch -> exit 1.
    _run_case(
        "qh_sell_cash_before_wrong",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__(
            "cash_before", 100000.0,
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="fill_booked_state_mismatch",
    )
    _run_case(
        "qh_sell_cash_after_wrong",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__(
            "cash_after", 0.0,
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="fill_booked_state_mismatch",
    )

    # 1d. Exact Codex counterexample: remove ev-qh-2 metadata.paper_account and reset ledger_fill_count 2 -> 1 -> exit 1.
    _run_case(
        "qh_sell_removed_paper_account_and_local_count",
        lambda sc: (
            sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].pop("paper_account"),
            sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].__setitem__("ledger_fill_count", 1),
        ),
        target_rt="rt-ad81501b",
        expected_exit=1,
        expected_code="retired_state_carry_mismatch",
    )

    # 1e. Successor fill missing paper_account when predecessor had 0 fills (count=1 matches local & cum) -> exit 77 attribution_missing.
    sub_e = tmp_path / "cc_succ_missing_paper_account"
    sc_e = _build_three_account_replacement_scenario(sub_e, zero_fill_flat=True)
    cc_succ_fill = _continuity_fill(
        "ev-cc-succ-1", binding_id="rb-cc-new", runtime_id="rt-3252fa75", pool_id="pool-cc",
        symbol="2317.TWSE", quantity=10.0, price=200.0, created_at="2026-12-10T02:00:00Z",
        ledger_fill_count=1, fee=10.0,
        position_quantity_before=0.0, position_quantity_after=10.0, position_quantity=10.0,
        cash_before=100000.0, cash_after=97990.0, ledger_cash=97990.0,
    )
    sc_e["after_snapshot"]["histories"]["rt-3252fa75"]["events"].append(cc_succ_fill)
    after_b1 = sc_e["after_snapshot"]["bindings"][1]
    after_b2 = sc_e["after_snapshot"]["bindings"][3]
    after_b3 = sc_e["after_snapshot"]["bindings"][5]
    after_l2, _ = _write_continuity_ledger(
        sc_e["after_root"], after_b2, sc_e["after_snapshot"]["bindings"],
        sc_e["after_snapshot"]["histories"]["rt-3252fa75"],
    )
    after_l1 = json.loads((sc_e["after_root"] / paper_account_state_filename(after_b1)).read_text(encoding="utf-8"))
    after_l3 = json.loads((sc_e["after_root"] / paper_account_state_filename(after_b3)).read_text(encoding="utf-8"))
    refreshed_e = _build_bff_bundle(
        [
            {"binding": after_b1, "ledger": after_l1},
            {"binding": after_b2, "ledger": after_l2},
            {"binding": after_b3, "ledger": after_l3},
        ],
        snapshot_at=sc_e["after_captured"],
    )
    for k in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc_e["after_snapshot"][k] = refreshed_e[k]
    res_e = _run_continuity_cli(sub_e, sc_e)
    assert res_e.returncode == 77, res_e.stdout + res_e.stderr
    by_rt_e = {a["runtime_id"]: a for a in json.loads(res_e.stdout)["accounts"]}
    assert by_rt_e["rt-3252fa75"] == {"runtime_id": "rt-3252fa75", "status": "unverifiable", "code": "attribution_missing"}
    assert by_rt_e["rt-3b65a843"]["status"] == "passed"
    assert by_rt_e["rt-ad81501b"]["status"] == "passed"

    # 1f. Successor fill missing metadata.ledger_cash -> exit 77 fill_booked_state_missing.
    _run_case(
        "qh_sell_missing_ledger_cash",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].pop("ledger_cash"),
        target_rt="rt-ad81501b",
        expected_exit=77,
        expected_code="fill_booked_state_missing",
    )


def test_paper_ledger_replacement_continuity_aligns_before_bff_to_readback_time(tmp_path):
    """Covers PR #8916 round-4 finding (2): compare each BFF readback against known history at its readback timestamp."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _build_inter_fill_scenario(sub: Path):
        sc = _build_three_account_replacement_scenario(sub)
        extra_fill = _continuity_fill(
            "ev-hy-2", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
            symbol="0050.TWSE", quantity=10.0, price=205.0, created_at="2026-12-09T05:00:00Z",
            ledger_fill_count=2, fee=10.0,
            position_quantity_before=215.0, position_quantity_after=225.0, position_quantity=225.0,
            cash_before=56938.73, cash_after=54878.73, ledger_cash=54878.73,
        )
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["events"].append(extra_fill)
        after_b1 = sc["after_snapshot"]["bindings"][1]
        after_b2 = sc["after_snapshot"]["bindings"][3]
        after_b3 = sc["after_snapshot"]["bindings"][5]
        after_l1, _ = _write_continuity_ledger(
            sc["after_root"], after_b1, sc["after_snapshot"]["bindings"],
            sc["after_snapshot"]["histories"]["rt-3b65a843"],
        )
        after_l2 = json.loads((sc["after_root"] / paper_account_state_filename(after_b2)).read_text(encoding="utf-8"))
        after_l3 = json.loads((sc["after_root"] / paper_account_state_filename(after_b3)).read_text(encoding="utf-8"))
        refreshed_after_bff = _build_bff_bundle(
            [
                {"binding": after_b1, "ledger": after_l1},
                {"binding": after_b2, "ledger": after_l2},
                {"binding": after_b3, "ledger": after_l3},
            ],
            snapshot_at=sc["after_captured"],
        )
        for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
            sc["after_snapshot"][key] = refreshed_after_bff[key]
        return sc

    def _rewrite_timestamps(obj, old_ts: str, new_ts: str):
        if isinstance(obj, dict):
            return {k: _rewrite_timestamps(v, old_ts, new_ts) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_rewrite_timestamps(v, old_ts, new_ts) for v in obj]
        if obj == old_ts:
            return new_ts
        return obj

    # 2a. Exact Codex counterexample: shift all 12/08 10:00Z timestamps in the 3 before BFF payloads to 12/09 06:00Z
    # while keeping stale 215 shares / 1 fill (real state at 12/09 06:00Z is 225 shares / 2 fills) -> exit 1 failed.
    sub_a = tmp_path / "late_before_bff_stale_values"
    sc_a = _build_inter_fill_scenario(sub_a)
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc_a["before_snapshot"][key] = _rewrite_timestamps(
            sc_a["before_snapshot"][key], "2026-12-08T10:00:00Z", "2026-12-09T06:00:00Z",
        )
    res_a = _run_continuity_cli(sub_a, sc_a)
    assert res_a.returncode == 1, res_a.stdout + res_a.stderr
    rep_a = json.loads(res_a.stdout)
    assert rep_a["status"] == "failed"
    by_rt_a = {a["runtime_id"]: a for a in rep_a["accounts"]}
    assert by_rt_a["rt-3b65a843"]["status"] == "failed"
    assert by_rt_a["rt-3252fa75"]["status"] == "passed"
    assert by_rt_a["rt-ad81501b"]["status"] == "passed"

    # 2b. Consistent before BFF at 12/09 06:00Z reflecting 225 shares, 2 fills, cash 54878.73, last_fill_at 12/09 05:00Z -> exit 0.
    sub_b = tmp_path / "late_before_bff_consistent_values"
    sc_b = _build_inter_fill_scenario(sub_b)
    b1_old, b2_old, b3_old = sc_b["before_snapshot"]["bindings"]
    tmp_state_0600 = sub_b / "tmp_state_0600"
    l1_0600, _ = _write_continuity_ledger(
        tmp_state_0600, b1_old, sc_b["before_snapshot"]["bindings"],
        {
            **sc_b["before_snapshot"]["histories"]["rt-3b65a843"],
            "events": list(sc_b["after_snapshot"]["histories"]["rt-3b65a843"]["events"]),
        },
    )
    l2_old = json.loads((sc_b["before_root"] / paper_account_state_filename(b2_old)).read_text(encoding="utf-8"))
    l3_old = json.loads((sc_b["before_root"] / paper_account_state_filename(b3_old)).read_text(encoding="utf-8"))
    late_before_bff = _build_bff_bundle(
        [
            {"binding": b1_old, "ledger": l1_0600},
            {"binding": b2_old, "ledger": l2_old},
            {"binding": b3_old, "ledger": l3_old},
        ],
        snapshot_at="2026-12-09T06:00:00Z",
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc_b["before_snapshot"][key] = late_before_bff[key]
    res_b = _run_continuity_cli(sub_b, sc_b)
    assert res_b.returncode == 0, res_b.stdout + res_b.stderr
    rep_b = json.loads(res_b.stdout)
    assert rep_b["status"] == "passed" and rep_b["complete_proof"] is True

    # 2c. Ambiguous same-second before BFF (meta.snapshot_at == ev-hy-2 created_at 12/09 05:00:00Z):
    # matching pre-fill state exits 77 (unaligned), while contradicting BOTH candidates exits 1 (failed).
    sub_c1 = tmp_path / "ambiguous_before_bff_77"
    sc_c1 = _build_inter_fill_scenario(sub_c1)
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc_c1["before_snapshot"][key] = _rewrite_timestamps(
            sc_c1["before_snapshot"][key], "2026-12-08T10:00:00Z", "2026-12-09T05:00:00Z",
        )
    res_c1 = _run_continuity_cli(sub_c1, sc_c1)
    assert res_c1.returncode == 77, res_c1.stdout + res_c1.stderr
    by_rt_c1 = {a["runtime_id"]: a for a in json.loads(res_c1.stdout)["accounts"]}
    assert by_rt_c1["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843", "status": "unverifiable", "code": "bff_snapshot_time_unaligned",
    }
    assert by_rt_c1["rt-3252fa75"]["status"] == "passed"
    assert by_rt_c1["rt-ad81501b"]["status"] == "passed"

    sub_c2 = tmp_path / "ambiguous_before_bff_contradict_both_1"
    sc_c2 = _build_inter_fill_scenario(sub_c2)
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc_c2["before_snapshot"][key] = _rewrite_timestamps(
            sc_c2["before_snapshot"][key], "2026-12-08T10:00:00Z", "2026-12-09T05:00:00Z",
        )
    sc_c2["before_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["cash"] = 0.0
    res_c2 = _run_continuity_cli(sub_c2, sc_c2)
    assert res_c2.returncode == 1, res_c2.stdout + res_c2.stderr
    by_rt_c2 = {a["runtime_id"]: a for a in json.loads(res_c2.stdout)["accounts"]}
    assert by_rt_c2["rt-3b65a843"]["code"] == "bff_trading_pulse_cash_mismatch"

    # 2d. after_bff captured strictly after after_captured_at (12/10 11:00Z > 12/10 10:00Z) -> exit 77 unaligned.
    sub_d = tmp_path / "after_bff_past_owner_capture"
    sc_d = _build_three_account_replacement_scenario(sub_d)
    sc_d["after_snapshot"]["trading_pulse"]["meta"]["snapshot_at"] = "2026-12-10T11:00:00Z"
    res_d = _run_continuity_cli(sub_d, sc_d)
    assert res_d.returncode == 77, res_d.stdout + res_d.stderr
    assert all(
        a["status"] == "unverifiable" and a["code"] == "bff_snapshot_time_unaligned"
        for a in json.loads(res_d.stdout)["accounts"]
    )


def test_paper_ledger_replacement_continuity_rejects_holding_scope_instrument_and_total_cash_conflicts(tmp_path):
    """Covers PR #8916 round-4 finding (3): capital_scope, holding instrument/kind/multiplier, and portfolio_book totalCash."""
    # 3a. pm12/service.py L1382 shape: after holdings first row omits runtime_binding_id while carrying valid paper capital_scope & cash_share -> exit 0.
    sub_a = tmp_path / "pm12_holding_shape_pass"
    sc_a = _build_three_account_replacement_scenario(sub_a)
    sc_a["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].pop("runtime_binding_id")
    res_a = _run_continuity_cli(sub_a, sc_a)
    assert res_a.returncode == 0, res_a.stdout + res_a.stderr
    rep_a = json.loads(res_a.stdout)
    assert rep_a["status"] == "passed" and rep_a["complete_proof"] is True

    def _run_case(name: str, mutator, *, target_rt: str | None, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        if target_rt is None:
            assert all(a["status"] == "failed" and a["code"] == expected_code for a in report["accounts"]), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == "failed", (name, report)
            assert by_rt[target_rt]["code"] == expected_code, (name, report)
            for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
                if other_rt != target_rt:
                    assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # 3b. Exact Codex counterexample: remove runtime_binding_id & inject live capital_scope -> exit 1 bff_attribution_mismatch.
    _run_case(
        "holding_live_capital_scope_conflict",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].pop("runtime_binding_id"),
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__(
                "capital_scope",
                {"stage": "live", "scope_kind": "live_capital_pool", "scope_id": "pool-other"},
            ),
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )

    # 3c. Exact Codex counterexample: remove runtime_binding_id & change holding to stock_future / ssf:other / multiplier=2000 -> exit 1.
    _run_case(
        "holding_stock_future_conflict_combined",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].pop("runtime_binding_id"),
            sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].update({
                "instrument_kind": "stock_future",
                "instrument_id": "ssf:other",
                "multiplier": 2000,
            }),
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_portfolio_book_holdings_mismatch",
    )
    _run_case(
        "holding_instrument_id_ssf_only",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__(
            "instrument_id", "ssf:2330:202612",
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_portfolio_book_holdings_mismatch",
    )
    _run_case(
        "holding_multiplier_2000_only",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__(
            "multiplier", 2000,
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_portfolio_book_holdings_mismatch",
    )

    # 3d. trading_pulse position instrument conflict -> exit 1 bff_trading_pulse_positions_mismatch.
    _run_case(
        "tp_position_stock_future_conflict",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].update({
            "kind": "stock_future",
            "multiplier": 2000,
        }),
        target_rt="rt-3b65a843",
        expected_code="bff_trading_pulse_positions_mismatch",
    )

    # 3e. Exact Codex counterexample: TWD 3 rows sum to 257773.47 while data.totalCash=0 and summary.total_cash=0 -> exit 1.
    _run_case(
        "pb_total_cash_and_summary_both_zero",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book"]["data"].__setitem__("totalCash", 0.0),
            sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__("total_cash", 0.0),
        ),
        target_rt=None,
        expected_code="bff_portfolio_book_total_cash_mismatch",
    )
    _run_case(
        "pb_total_cash_zero_only",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"].__setitem__("totalCash", 0.0),
        target_rt=None,
        expected_code="bff_portfolio_book_total_cash_mismatch",
    )

    # 3f. Mixed currency rows with null totalCash/summary.total_cash are not comparable and do not false-fail -> exit 0.
    sub_f = tmp_path / "pb_mixed_currency_null_totals_ok"
    sc_f = _build_three_account_replacement_scenario(sub_f)
    pb_data_f = sc_f["after_snapshot"]["portfolio_book"]["data"]
    pb_data_f["currency"] = None
    pb_data_f["currency_status"] = "mixed"
    pb_data_f["totalCash"] = None
    pb_data_f["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})
    _switch_account_currency(sc_f, 1, "USD")
    res_f = _run_continuity_cli(sub_f, sc_f)
    assert res_f.returncode == 0, res_f.stdout + res_f.stderr
    assert json.loads(res_f.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_pnl_snapshot_position_facts_per_symbol(tmp_path):
    """Covers PR #8916 round-6 finding (1): verify metadata.position_facts per symbol, not just open_position_count."""
    def _hy_pnl_snap_with_facts(position_facts):
        return {
            "event_id": "ev-hy-snap-pos-facts",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-new",
            "runtime_binding_id": "rb-hy-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T09:00:00Z",
            "metadata": {
                "runtime_binding_id": "rb-hy-new",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3b65a843",
                    "capital_pool_id": "pool-hy",
                    "deployment_mode": "paper",
                },
                "position_facts": position_facts,
            },
            "metrics": {
                "fill_count": 1,
                "cash": 56938.73,
                "open_position_count": 1,
                "initial_cash": 100000.0,
                "pnl": 0.0,
            },
        }

    # Positive control: exact position_facts matching replay -> exit 0.
    sub_ok = tmp_path / "pf_valid"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    sc_ok["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {
        "rb-hy-new": _hy_pnl_snap_with_facts([
            {"symbol": "0050.TWSE", "quantity": 215.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 43000.0},
        ]),
    }
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_fail(name: str, position_facts):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {
            "rb-hy-new": _hy_pnl_snap_with_facts(position_facts),
        }
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["code"] == "history_checkpoint_mismatch", (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert by_rt["rt-ad81501b"]["status"] == "passed"

    # Exact Codex counterexample: 0050.TWSE 215 -> 1 share while cash & open_position_count=1 unchanged -> exit 1.
    _run_fail(
        "pf_0050_qty_1",
        [{"symbol": "0050.TWSE", "quantity": 1.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 200.0}],
    )
    _run_fail(
        "pf_wrong_symbol_2330",
        [{"symbol": "2330.TWSE", "quantity": 215.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 43000.0}],
    )
    _run_fail(
        "pf_wrong_multiplier_2000",
        [{"symbol": "0050.TWSE", "quantity": 215.0, "multiplier": 2000.0, "mark_price": 200.0, "notional": 86000000.0}],
    )
    _run_fail("pf_empty_list", [])
    held = {"symbol": "0050.TWSE", "quantity": 215.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 43000.0}
    alias_zero = {"symbol": "0050.TW", "quantity": 0.0}
    _run_fail("pf_alias_zero_first", [alias_zero, held])
    _run_fail("pf_alias_zero_last", [held, alias_zero])


def test_paper_ledger_replacement_continuity_verifies_bff_summary_last_fill_status_avg_price_and_pb_last_fill_at(tmp_path):
    """Covers PR #8916 round-6 finding (2): TP summary totals, last_fill facts, status, average_price, PB last_fill_at."""
    # 2a. Positive control: full production last_fill on rt-ad81501b + 4th-account table growth in TP and PB -> exit 0.
    sub_ok = tmp_path / "r6_f2_positive_4th_account"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    qh_tp = sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
    qh_lf = {
        "symbol": "2330.TWSE",
        "instrument_id": "eq:2330",
        "quantity": -10.0,
        "fill_price": 1050.0,
        "action": "sell",
        "submitted_to_broker": False,
        "at": "2026-12-10T02:00:00Z",
    }
    qh_tp["last_fill"] = dict(qh_lf)
    qh_tp["telemetry_summary"]["last_fill"] = dict(qh_lf)
    # Extra 4th account row in TP and PB (outside the 3 audited accounts) must compute totals from actual rows.
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"].append({
        "runtime_id": "rt-extra-4",
        "runtime_binding_id": "rb-extra-4",
        "tenant_id": "tenant-dev",
        "capital_pool_id": "pool-extra",
        "persona_id": "persona-extra",
        "deployment_stage": "paper",
        "status": "active",
        "telemetry_summary": {"metrics": {"total_trades": 3}},
    })
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["summary"]["runtime_count"] = 4
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"]["runtime_count"] = 4
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["summary"]["total_trades"] = 8
    sc_ok["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"].append({
        "persona_id": "persona-extra",
        "runtime_id": "rt-extra-4",
        "runtime_binding_id": "rb-extra-4",
        "capital_pool_id": "pool-extra",
        "deployment_stage": "paper",
        "status": "active",
        "cash": 50000.0,
        "fill_count": 3,
        "last_fill_at": "2026-12-10T09:00:00Z",
        "currency": "TWD",
    })
    sc_ok["after_snapshot"]["portfolio_book"]["data"]["totalCash"] = round(
        sum(r["cash"] for r in sc_ok["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]), 6,
    )
    sc_ok["after_snapshot"]["portfolio_book"]["data"]["summary"].update({
        "total_cash": sc_ok["after_snapshot"]["portfolio_book"]["data"]["totalCash"],
        "runtime_count": 4,
        "paper_runtime_count": 4,
        "telemetry_runtime_count": 4,
        "active_runtime_count": 2,
        "total_trades": 8,
    })
    sc_ok["after_snapshot"]["portfolio_book"]["data"]["last_fill_at"] = "2026-12-10T09:00:00Z"
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_fail(name: str, mutator, *, target_rt: str | None, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        if target_rt is None:
            assert report.get("code") == expected_code or all(
                a["status"] == "failed" and a["code"] == expected_code for a in report["accounts"]
            ), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == "failed", (name, report)
            assert by_rt[target_rt]["code"] == expected_code, (name, report)
            for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
                if other_rt != target_rt:
                    assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # 2b. TP summary.total_trades=0 while rows are 1/2/2 -> exit 1.
    _run_fail(
        "tp_summary_total_trades_zero",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__("total_trades", 0),
        target_rt=None,
        expected_code="bff_trading_pulse_trade_count_mismatch",
    )

    # 2c. rt-ad81501b row.last_fill & telemetry_summary.last_fill keep at=02:00Z but 0050.TWSE +215 @200 -> exit 1.
    wrong_lf = {
        "symbol": "0050.TWSE",
        "quantity": 215.0,
        "fill_price": 200.0,
        "action": "buy",
        "at": "2026-12-10T02:00:00Z",
    }
    _run_fail(
        "qh_last_fill_wrong_symbol_qty_price",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2].__setitem__("last_fill", dict(wrong_lf)),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["telemetry_summary"].__setitem__(
                "last_fill", dict(wrong_lf),
            ),
        ),
        target_rt="rt-ad81501b",
        expected_code="bff_last_fill_mismatch",
    )
    _run_fail(
        "qh_telemetry_last_fill_wrong_price_only",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["telemetry_summary"].__setitem__(
            "last_fill", {"symbol": "2330.TWSE", "quantity": -10.0, "fill_price": 999.0, "at": "2026-12-10T02:00:00Z"},
        ),
        target_rt="rt-ad81501b",
        expected_code="bff_last_fill_mismatch",
    )

    # 2d. Successor TP or PB row status set to retired -> exit 1.
    _run_fail(
        "tp_successor_status_retired",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("status", "retired"),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )
    _run_fail(
        "pb_successor_status_retired",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0].__setitem__(
                "status", "retired",
            ),
            sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__(
                "paused_runtime_count", 1,
            ),
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_attribution_mismatch",
    )

    # 2e. TP or holdings 0050.TWSE average_price zeroed from 200 -> exit 1.
    _run_fail(
        "tp_0050_average_price_zero",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].__setitem__(
            "average_price", 0.0,
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_trading_pulse_positions_mismatch",
    )
    _run_fail(
        "pbh_0050_average_price_zero",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__(
            "average_price", 0.0,
        ),
        target_rt="rt-3b65a843",
        expected_code="bff_portfolio_book_holdings_mismatch",
    )

    # 2f. TP summary.runtime_count and operator_scope.runtime_count zeroed -> exit 1.
    _run_fail(
        "tp_summary_and_scope_runtime_count_zero",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__("runtime_count", 0),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__("runtime_count", 0),
        ),
        target_rt=None,
        expected_code="bff_trading_pulse_scope_mismatch",
    )

    # 2g. 3-account PB last_fill_at changed 02:00Z -> 09:00Z (both with row last_fill_at and omitting row last_fill_at) -> exit 1.
    _run_fail(
        "pb_agg_last_fill_at_0900Z_with_row_times",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"].__setitem__("last_fill_at", "2026-12-10T09:00:00Z"),
        target_rt=None,
        expected_code="bff_last_fill_at_mismatch",
    )
    _run_fail(
        "pb_agg_last_fill_at_0900Z_without_row_times",
        lambda sc: (
            [r.pop("last_fill_at", None) for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]],
            sc["after_snapshot"]["portfolio_book"]["data"].__setitem__("last_fill_at", "2026-12-10T09:00:00Z"),
        ),
        target_rt=None,
        expected_code="bff_last_fill_at_mismatch",
    )


def test_paper_ledger_replacement_continuity_requires_holdings_pagination_and_prioritizes_failures(tmp_path):
    """Covers PR #8916 round-6 finding (3): holdings pagination/count proof (77) and failure-over-missing precedence (1)."""
    # 3a. Exact Codex counterexample: remove after holdings page_info & shrink summary to source_coverage only -> exit 77.
    sub_a = tmp_path / "pbh_missing_page_info_and_holding_count"
    sc_a = _build_three_account_replacement_scenario(sub_a)
    pbh_a = sc_a["after_snapshot"]["portfolio_book_holdings"]
    pbh_a.pop("page_info")
    pbh_a["data"]["summary"] = {"source_coverage": {"runtime_count": 3, "telemetry_runtime_count": 3}}
    res_a = _run_continuity_cli(sub_a, sc_a)
    assert res_a.returncode == 77, res_a.stdout + res_a.stderr
    rep_a = json.loads(res_a.stdout)
    assert rep_a["status"] == "unverifiable" and rep_a["complete_proof"] is False
    assert all(a["code"] == "bff_holdings_coverage_unverified" for a in rep_a["accounts"])

    # 3a variant: missing page_info/holding_count with items=[] cannot treat missing rows as flat -> exit 77.
    sub_a2 = tmp_path / "pbh_missing_page_info_empty_items"
    sc_a2 = _build_three_account_replacement_scenario(sub_a2)
    pbh_a2 = sc_a2["after_snapshot"]["portfolio_book_holdings"]
    pbh_a2.pop("page_info")
    pbh_a2["data"]["items"] = []
    pbh_a2["data"]["summary"] = {"source_coverage": {"runtime_count": 3, "telemetry_runtime_count": 3}}
    res_a2 = _run_continuity_cli(sub_a2, sc_a2)
    assert res_a2.returncode == 77, res_a2.stdout + res_a2.stderr
    assert all(a["code"] == "bff_holdings_coverage_unverified" for a in json.loads(res_a2.stdout)["accounts"])

    # 3b. Exact Codex counterexample: remove entire after holdings AND zero rt-ad81501b TP executed_trade_count -> exit 1!
    sub_b = tmp_path / "missing_after_holdings_plus_qh_tp_reset"
    sc_b = _build_three_account_replacement_scenario(sub_b)
    sc_b["after_snapshot"].pop("portfolio_book_holdings")
    sc_b["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["executed_trade_count"] = 0
    res_b = _run_continuity_cli(sub_b, sc_b)
    assert res_b.returncode == 1, res_b.stdout + res_b.stderr
    rep_b = json.loads(res_b.stdout)
    assert rep_b["status"] == "failed" and rep_b["complete_proof"] is False
    by_rt_b = {a["runtime_id"]: a for a in rep_b["accounts"]}
    assert by_rt_b["rt-ad81501b"]["status"] == "failed"
    assert by_rt_b["rt-ad81501b"]["code"] == "bff_trading_pulse_trade_count_mismatch"
    assert by_rt_b["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843", "status": "unverifiable", "code": "bff_readback_missing",
    }
    assert by_rt_b["rt-3252fa75"] == {
        "runtime_id": "rt-3252fa75", "status": "unverifiable", "code": "bff_readback_missing",
    }

    # 3b CLI missing-file variant: --after-portfolio-book-holdings pointing to nonexistent file + TP reset -> exit 1;
    # pure missing file without contradictions -> exit 77.
    sub_c1 = tmp_path / "cli_missing_holdings_file_plus_tp_reset"
    sc_c1 = _build_three_account_replacement_scenario(sub_c1)
    sc_c1["after_snapshot"].pop("portfolio_book_holdings")
    sc_c1["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["executed_trade_count"] = 0
    res_c1 = _run_continuity_cli(
        sub_c1, sc_c1, extra_args=["--after-portfolio-book-holdings", str(sub_c1 / "nonexistent_pbh.json")],
    )
    assert res_c1.returncode == 1, res_c1.stdout + res_c1.stderr
    rep_c1 = json.loads(res_c1.stdout)
    assert rep_c1["status"] == "failed"
    assert {a["runtime_id"]: a for a in rep_c1["accounts"]}["rt-ad81501b"]["code"] == "bff_trading_pulse_trade_count_mismatch"

    sub_c2 = tmp_path / "cli_missing_holdings_file_pure_77"
    sc_c2 = _build_three_account_replacement_scenario(sub_c2)
    res_c2 = _run_continuity_cli(
        sub_c2, sc_c2, extra_args=["--after-portfolio-book-holdings", str(sub_c2 / "nonexistent_pbh.json")],
    )
    assert res_c2.returncode == 77, res_c2.stdout + res_c2.stderr
    rep_c2 = json.loads(res_c2.stdout)
    assert rep_c2["status"] == "unverifiable"
    assert all(a["code"] == "bff_readback_missing" for a in rep_c2["accounts"])

    # 3c. Pure missing after holdings (no contradictions) -> exit 77 bff_readback_missing.
    sub_d = tmp_path / "pure_missing_after_holdings"
    sc_d = _build_three_account_replacement_scenario(sub_d)
    sc_d["after_snapshot"].pop("portfolio_book_holdings")
    res_d = _run_continuity_cli(sub_d, sc_d)
    assert res_d.returncode == 77, res_d.stdout + res_d.stderr
    rep_d = json.loads(res_d.stdout)
    assert rep_d["status"] == "unverifiable"
    assert all(a["code"] == "bff_readback_missing" for a in rep_d["accounts"])


def test_paper_ledger_replacement_continuity_separates_valuation_as_of_from_readback_time(tmp_path):
    """Covers PR #8916 round-6 finding (1): carried flat valuation as_of vs readback time & pnl_snapshot valuation_as_of."""
    from services.control_plane.bff.management_read_models.service import _pulse_performance
    from services.control_plane.bff.management_read_models.trading_performance import (
        compute_trading_portfolio_totals,
        extract_binding_ledger_performance,
    )
    from services.execution.lean_runtime.performance_telemetry import value_portfolio

    def _build_carried_flat_cc_bff_payload(sc):
        val_res = value_portfolio(
            cash=100395.45,
            initial_cash=100000.0,
            fill_count=2,
            positions=[],
            marks={},
            last_fill_at="2026-12-03T02:00:00Z",
        )
        assert val_res.status == "valued" and val_res.sample is not None
        sample = val_res.sample
        assert sample.as_of == "2026-12-03T02:00:00Z"

        cc_obs = {
            "runtime_id": "rt-3252fa75",
            "binding_id": "rb-cc-old",
            "status": "known",
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "as_of": sample.as_of,
            "pnl": sample.pnl,
            "equity": sample.portfolio_value,
            "portfolio_value": sample.portfolio_value,
            "initial_cash": sample.initial_cash,
            "cash": sample.cash,
            "fill_count": sample.fill_count,
            "currency": "TWD",
        }
        cc_raw = {
            "runtime_id": "rt-3252fa75",
            "runtime_binding_id": "rb-cc-new",
            "binding_id": "rb-cc-new",
            "tenant_id": "tenant-dev",
            "capital_pool_id": "pool-cc",
            "persona_id": "persona-cc",
            "deployment_stage": "paper",
            "ledger_fill_count": 2,
            "ledger_cash": 100395.45,
            "initial_cash": 100000.0,
            "pnl_currency": "TWD",
            "positions": [],
            "position_count": 0,
            "last_fill": {"at": "2026-12-03T02:00:00Z"},
            "collected_at": sc["after_captured"],
            "last_event_at": sc["after_captured"],
            "projection_updated_at": sc["after_captured"],
            "executed_trade_count": 2,
            "metrics": {"total_trades": 2},
            "positions_status": "known",
            "paper_account_lineage_binding_ids": ["rb-cc-old", "rb-cc-new"],
            "quarter_equity_observations": [cc_obs],
        }
        tp_row = {
            "runtime_id": "rt-3252fa75",
            "runtime_binding_id": "rb-cc-new",
            "tenant_id": "tenant-dev",
            "capital_pool_id": "pool-cc",
            "persona_id": "persona-cc",
            "deployment_stage": "paper",
            "status": "paused",
            "positions": [],
            "position_count": 0,
            "last_fill": {"at": "2026-12-03T02:00:00Z"},
            "telemetry_summary": {
                "runtime_binding_id": "rb-cc-new",
                "deployment_stage": "paper",
                "collected_at": sc["after_captured"],
                "last_event_at": sc["after_captured"],
                "projection_updated_at": sc["after_captured"],
                "executed_trade_count": 2,
                "metrics": {"total_trades": 2},
                "position_count": 0,
                "positions": [],
                "positions_status": "known",
                "last_fill": {"at": "2026-12-03T02:00:00Z"},
            },
            "metrics": {},
        }
        _pulse_performance(tp_row, cc_raw, sc["after_captured"])
        assert tp_row["as_of"] == "2026-12-03T02:00:00Z"
        assert tp_row["performance_context"]["as_of"] == "2026-12-03T02:00:00Z"
        assert tp_row["performance_context"]["pnl_at"] == "2026-12-03T02:00:00Z"
        assert tp_row["performance_context"]["snapshot_at"] == sc["after_captured"]
        assert tp_row["performance_context"]["valuation_status"] == "current"

        b_cc_new = next(
            b for b in sc["after_snapshot"]["bindings"] if b["binding_id"] == "rb-cc-new"
        )
        cc_perf = extract_binding_ledger_performance(
            b_cc_new, cc_raw, snapshot_at=sc["after_captured"], persona={"persona_id": "persona-cc"},
        )
        assert cc_perf["as_of"] == "2026-12-03T02:00:00Z"
        assert cc_perf["cash"] == 100395.45
        assert cc_perf["fill_count"] == 2

        pb_perf_rows = [
            {
                "persona_id": r["persona_id"],
                "runtime_id": r["runtime_id"],
                "runtime_binding_id": r["runtime_binding_id"],
                "capital_pool_id": r["capital_pool_id"],
                "deployment_stage": r["deployment_stage"],
                "status": r["status"],
                "portfolio_value": r["cash"] + r["gross_exposure"],
                "cash": r["cash"],
                "initial_cash": r["initial_cash"],
                "gross_exposure": r["gross_exposure"],
                "pnl": 0.0,
                "return": 0.0,
                "return_on_capital": 0.0,
                "realized_pnl": 0.0,
                "unrealized_pnl": 0.0,
                "pnl_today": 0.0,
                "fill_count": r["fill_count"],
                "currency": "TWD",
                "as_of": r["as_of"],
                "last_fill_at": r["last_fill_at"],
                "valuation_status": r["valuation_status"],
            }
            for r in sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
        ]
        pb_perf_rows[1] = cc_perf
        pb_totals = compute_trading_portfolio_totals(pb_perf_rows)
        pb_row_cc = dict(pb_totals["persona_breakdown"][1])
        pb_row_cc["last_fill_at"] = cc_perf["last_fill_at"]
        pb_row_cc["tenant_id"] = "tenant-dev"
        return tp_row, pb_row_cc, pb_totals

    # 1a-1. Replace only TP row for rb-cc-new -> exit 0.
    sub_tp = tmp_path / "cc_carried_flat_tp_only"
    sc_tp = _build_three_account_replacement_scenario(sub_tp)
    tp_row_cc, _pb_row_cc, _pb_totals = _build_carried_flat_cc_bff_payload(sc_tp)
    sc_tp["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][1] = tp_row_cc
    res_tp = _run_continuity_cli(sub_tp, sc_tp)
    assert res_tp.returncode == 0, res_tp.stdout + res_tp.stderr
    assert json.loads(res_tp.stdout)["complete_proof"] is True

    # 1a-2. Replace only PB row / totals for rb-cc-new -> exit 0.
    sub_pb = tmp_path / "cc_carried_flat_pb_only"
    sc_pb = _build_three_account_replacement_scenario(sub_pb)
    _tp_row_cc, pb_row_cc, pb_totals = _build_carried_flat_cc_bff_payload(sc_pb)
    pb_data = sc_pb["after_snapshot"]["portfolio_book"]["data"]
    pb_data["persona_breakdown"][1] = pb_row_cc
    pb_data["totalCash"] = pb_totals["totalCash"]
    pb_data["as_of"] = pb_totals["as_of"]
    pb_data["summary"].update({"total_cash": pb_totals["totalCash"], "as_of": pb_totals["as_of"]})
    res_pb = _run_continuity_cli(sub_pb, sc_pb)
    assert res_pb.returncode == 0, res_pb.stdout + res_pb.stderr
    assert json.loads(res_pb.stdout)["complete_proof"] is True

    # 1a-3. Replace both TP and PB -> exit 0.
    sub_both = tmp_path / "cc_carried_flat_tp_and_pb"
    sc_both = _build_three_account_replacement_scenario(sub_both)
    tp_row_both, pb_row_both, pb_totals_both = _build_carried_flat_cc_bff_payload(sc_both)
    sc_both["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][1] = tp_row_both
    pb_data_both = sc_both["after_snapshot"]["portfolio_book"]["data"]
    pb_data_both["persona_breakdown"][1] = pb_row_both
    pb_data_both["totalCash"] = pb_totals_both["totalCash"]
    pb_data_both["as_of"] = pb_totals_both["as_of"]
    pb_data_both["summary"].update({"total_cash": pb_totals_both["totalCash"], "as_of": pb_totals_both["as_of"]})
    res_both = _run_continuity_cli(sub_both, sc_both)
    assert res_both.returncode == 0, res_both.stdout + res_both.stderr
    assert json.loads(res_both.stdout)["complete_proof"] is True

    # 1a-4. Negative guards: non-flat rt-3b65a843 with pre-retirement as_of=12/02 02Z or flat rt-3252fa75 with arbitrary 12/08 as_of -> exit 77.
    sub_nf = tmp_path / "hy_non_flat_carried_as_of_rejected"
    sc_nf = _build_three_account_replacement_scenario(sub_nf)
    sc_nf["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["as_of"] = "2026-12-02T02:00:00Z"
    sc_nf["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"]["as_of"] = "2026-12-02T02:00:00Z"
    res_nf = _run_continuity_cli(sub_nf, sc_nf)
    assert res_nf.returncode == 77, res_nf.stdout + res_nf.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_nf.stdout)["accounts"]}["rt-3b65a843"]["code"] == "bff_snapshot_time_unaligned"

    sub_flat_bad = tmp_path / "cc_flat_arbitrary_pre_retire_as_of_rejected"
    sc_flat_bad = _build_three_account_replacement_scenario(sub_flat_bad)
    sc_flat_bad["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][1]["as_of"] = "2026-12-08T10:00:00Z"
    res_flat_bad = _run_continuity_cli(sub_flat_bad, sc_flat_bad)
    assert res_flat_bad.returncode == 77, res_flat_bad.stdout + res_flat_bad.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_flat_bad.stdout)["accounts"]}["rt-3252fa75"]["code"] == "bff_snapshot_time_unaligned"

    # 1b. Reverse direction: pnl_snapshot metrics.pnl_as_of & metadata.valuation_as_of on rt-ad81501b & rt-3252fa75.
    def _qh_new_pnl_snap(*, pnl_as_of: str, valuation_as_of: str):
        return {
            "event_id": "ev-qh-snap-new",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-qh-new",
            "runtime_binding_id": "rb-qh-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T09:59:58Z",
            "metadata": {
                "runtime_binding_id": "rb-qh-new",
                "valuation_as_of": valuation_as_of,
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-ad81501b",
                    "capital_pool_id": "pool-qh",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 100439.29,
                "fill_count": 2,
                "open_position_count": 0,
                "pnl": 439.29,
                "pnl_as_of": pnl_as_of,
            },
        }

    # Pre-fill valuation_as_of (01Z) cannot borrow future 02Z fill -> exit 1.
    sub_early = tmp_path / "qh_pnl_as_of_01z_borrows_02z_fill"
    sc_early = _build_three_account_replacement_scenario(sub_early)
    sc_early["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_new_pnl_snap(pnl_as_of="2026-12-10T01:00:00Z", valuation_as_of="2026-12-10T01:00:00Z"),
    }
    res_early = _run_continuity_cli(sub_early, sc_early)
    assert res_early.returncode == 1, res_early.stdout + res_early.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_early.stdout)["accounts"]}["rt-ad81501b"]["code"] == "committed_fill_history_gap"

    # Future valuation_as_of after created_at (12/11 03Z > 12/10 09:59:58Z) -> exit 1 history_checkpoint_time_mismatch.
    sub_future = tmp_path / "qh_pnl_as_of_next_day_03z"
    sc_future = _build_three_account_replacement_scenario(sub_future)
    sc_future["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_new_pnl_snap(pnl_as_of="2026-12-11T03:00:00Z", valuation_as_of="2026-12-11T03:00:00Z"),
    }
    res_future = _run_continuity_cli(sub_future, sc_future)
    assert res_future.returncode == 1, res_future.stdout + res_future.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_future.stdout)["accounts"]}["rt-ad81501b"]["code"] == "history_checkpoint_time_mismatch"

    # Mismatched pnl_as_of vs valuation_as_of -> exit 1 history_checkpoint_mismatch.
    sub_mismatch = tmp_path / "qh_pnl_as_of_vs_valuation_as_of_mismatch"
    sc_mismatch = _build_three_account_replacement_scenario(sub_mismatch)
    sc_mismatch["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_new_pnl_snap(pnl_as_of="2026-12-10T02:00:00Z", valuation_as_of="2026-12-10T03:00:00Z"),
    }
    res_mismatch = _run_continuity_cli(sub_mismatch, sc_mismatch)
    assert res_mismatch.returncode == 1, res_mismatch.stdout + res_mismatch.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_mismatch.stdout)["accounts"]}["rt-ad81501b"]["code"] == "history_checkpoint_mismatch"

    # Valid aligned valuation_as_of == 12/10 02Z (rt-ad81501b) & 12/03 02Z (carried flat rt-3252fa75) -> exit 0.
    sub_valid = tmp_path / "qh_and_cc_valid_valuation_as_of"
    sc_valid = _build_three_account_replacement_scenario(sub_valid)
    sc_valid["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_new_pnl_snap(pnl_as_of="2026-12-10T02:00:00Z", valuation_as_of="2026-12-10T02:00:00Z"),
    }
    sc_valid["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"] = {
        "rb-cc-new": {
            "event_id": "ev-cc-snap-new",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-cc-new",
            "runtime_binding_id": "rb-cc-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3252fa75",
            "capital_pool_id": "pool-cc",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T09:59:58Z",
            "metadata": {
                "runtime_binding_id": "rb-cc-new",
                "valuation_as_of": "2026-12-03T02:00:00Z",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3252fa75",
                    "capital_pool_id": "pool-cc",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 100395.45,
                "fill_count": 2,
                "open_position_count": 0,
                "pnl": 395.45,
                "pnl_as_of": "2026-12-03T02:00:00Z",
            },
        },
    }
    res_valid = _run_continuity_cli(sub_valid, sc_valid)
    assert res_valid.returncode == 0, res_valid.stdout + res_valid.stderr
    assert json.loads(res_valid.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_enforces_direct_parent_retirement_on_multihop_lineage(tmp_path):
    """Covers PR #8916 round-6 finding (2): A->B->C multi-hop enforces direct parent retirement for fills and checkpoints."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _build_abc_scenario(
        name: str,
        *,
        c_fill_at: str,
        c_snap: dict | None = None,
    ):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        retired_a = "2026-12-09T10:00:00Z"
        retired_b = "2026-12-10T03:00:00Z"

        # Rebuild rt-ad81501b after catalog/history/ledger as A (rb-qh-old) -> B (rb-qh-mid) -> C (rb-qh-new).
        b3_a = next(b for b in sc["after_snapshot"]["bindings"] if b["binding_id"] == "rb-qh-old")
        b3_a["retired_at"] = retired_a
        b3_a["replacement_binding_id"] = "rb-qh-mid"
        b3_b = _continuity_binding(
            "rb-qh-mid", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
            status="retired", effective_at=retired_a, retired_at=retired_b,
            parent_id="rb-qh-old", replacement_kind="forward", replacement_binding_id="rb-qh-new",
        )
        b3_c = _continuity_binding(
            "rb-qh-new", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
            status="active", effective_at="2026-12-10T01:59:59Z",
            parent_id="rb-qh-mid", replacement_kind="forward",
        )
        other_after = [b for b in sc["after_snapshot"]["bindings"] if b["runtime_id"] != "rt-ad81501b"]
        sc["after_snapshot"]["bindings"] = [*other_after, b3_a, b3_b, b3_c]

        qh_hist = sc["after_snapshot"]["histories"]["rt-ad81501b"]
        qh_hist["binding_lineage"] = ["rb-qh-old", "rb-qh-mid", "rb-qh-new"]
        qh_hist["bindings"] = [dict(b3_a), dict(b3_b), dict(b3_c)]
        qh_hist["events"][1]["created_at"] = c_fill_at
        if c_snap is not None:
            qh_hist["pnl_snapshots"] = {"rb-qh-new": c_snap}

        old_ledger_path = sc["after_root"] / paper_account_state_filename(b3_c)
        if old_ledger_path.exists():
            old_ledger_path.unlink()
        new_ledger, _ = _write_continuity_ledger(
            sc["after_root"], b3_c, sc["after_snapshot"]["bindings"], qh_hist,
        )
        pb_row = sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][2]
        pb_row["last_fill_at"] = new_ledger["last_fill_at"]
        tp_row = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
        tp_row["last_fill"]["at"] = new_ledger["last_fill_at"]
        tp_row["performance_context"]["last_fill_at"] = new_ledger["last_fill_at"]
        sc["after_snapshot"]["portfolio_book"]["data"]["last_fill_at"] = new_ledger["last_fill_at"]
        return sub, sc

    # Exact Codex counterexample: C effective 01:59:59Z, C fill 02:00:00Z while B retired at 03:00:00Z -> exit 1.
    sub_early_fill, sc_early_fill = _build_abc_scenario("abc_c_fill_before_b_retired", c_fill_at="2026-12-10T02:00:00Z")
    res_early_fill = _run_continuity_cli(sub_early_fill, sc_early_fill)
    assert res_early_fill.returncode == 1, res_early_fill.stdout + res_early_fill.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_early_fill.stdout)["accounts"]}["rt-ad81501b"]["code"] == "successor_fill_before_retired_at"

    # C pnl_snapshot created before direct parent B retired (02:30Z < 03:00Z) -> exit 1.
    early_snap = {
        "event_id": "ev-qh-c-early-snap",
        "event_type": "pnl_snapshot",
        "binding_id": "rb-qh-new",
        "runtime_binding_id": "rb-qh-new",
        "tenant_id": "tenant-dev",
        "runtime_id": "rt-ad81501b",
        "capital_pool_id": "pool-qh",
        "deployment_stage": "paper",
        "created_at": "2026-12-10T02:30:00Z",
        "metadata": {
            "runtime_binding_id": "rb-qh-new",
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qh",
                "deployment_mode": "paper",
            },
        },
        "metrics": {
            "initial_cash": 100000.0,
            "cash": 89985.75,
            "fill_count": 1,
            "open_position_count": 1,
            "pnl": 0.0,
        },
    }
    sub_early_snap, sc_early_snap = _build_abc_scenario(
        "abc_c_snap_before_b_retired", c_fill_at="2026-12-10T03:05:00Z", c_snap=early_snap,
    )
    res_early_snap = _run_continuity_cli(sub_early_snap, sc_early_snap)
    assert res_early_snap.returncode == 1, res_early_snap.stdout + res_early_snap.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_early_snap.stdout)["accounts"]}["rt-ad81501b"]["code"] == "history_checkpoint_time_mismatch"

    # Legal slight effective_at overlap (C effective 01:59:59Z < B retired 03Z) with fill after B retired (03:05Z) -> exit 0.
    sub_ok, sc_ok = _build_abc_scenario("abc_legal_overlap_fill_after_b_retired", c_fill_at="2026-12-10T03:05:00Z")
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_local_predecessor_pnl_snapshot_with_ancestor(tmp_path):
    """Covers PR #8916 round-6 finding (3): map_idx>0 predecessor pnl_snapshots lacking metadata.paper_account."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _build_hy_with_ancestor(name: str, *, include_anc_fill: bool = False, old_snap: dict | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        b_anc_before = _continuity_binding(
            "rb-hy-anc", runtime_id="rt-3b65a843", pool_id="pool-hy", persona_id="persona-hy",
            status="retired", effective_at="2026-11-15T01:00:00Z", retired_at="2026-12-01T01:00:00Z",
            replacement_binding_id="rb-hy-old",
        )
        b_anc_after = dict(b_anc_before)

        for snap_key in ("before_snapshot", "after_snapshot"):
            cat = sc[snap_key]["bindings"]
            old_b = next(b for b in cat if b["binding_id"] == "rb-hy-old")
            old_b["metadata"]["replacement_kind"] = "forward"
            old_b["metadata"]["replacement_parent_binding_id"] = "rb-hy-anc"
            cat.insert(0, b_anc_before if snap_key == "before_snapshot" else b_anc_after)

            hist = sc[snap_key]["histories"]["rt-3b65a843"]
            hist["binding_lineage"] = ["rb-hy-anc", *hist["binding_lineage"]]
            anc_copy = dict(b_anc_before if snap_key == "before_snapshot" else b_anc_after)
            hist["bindings"] = [anc_copy, *hist["bindings"]]
            if include_anc_fill:
                anc_fill = _continuity_fill(
                    "ev-hy-anc-1", binding_id="rb-hy-anc", runtime_id="rt-3b65a843", pool_id="pool-hy",
                    symbol="0050.TWSE", quantity=10.0, price=190.0, created_at="2026-11-16T02:00:00Z",
                    ledger_fill_count=1, fee=2.7,
                    position_quantity_before=0.0, position_quantity_after=10.0, position_quantity=10.0,
                    cash_before=100000.0, cash_after=98097.3, ledger_cash=98097.3,
                )
                hist["events"] = [anc_fill, *hist["events"]]
                f1 = hist["events"][1]
                f1["metadata"]["ledger_fill_count"] = 2
                f1["metadata"]["position_quantity_before"] = 10.0
                f1["metadata"]["position_quantity_after"] = 225.0
                f1["metadata"]["position_quantity"] = 225.0
                f1["metadata"]["cash_before"] = 98097.3
                f1["metadata"]["cash_after"] = 55036.03
                f1["metadata"]["ledger_cash"] = 55036.03
                f1["metadata"]["paper_account"] = {
                    "tenant_id": "tenant-dev", "runtime_id": "rt-3b65a843",
                    "capital_pool_id": "pool-hy", "deployment_mode": "paper",
                }

        for snap_key, root_key in (("before_snapshot", "before_root"), ("after_snapshot", "after_root")):
            cur_b = next(
                b for b in sc[snap_key]["bindings"]
                if b["runtime_id"] == "rt-3b65a843" and b["status"] in {"active", "paused"}
            )
            cur_p = sc[root_key] / paper_account_state_filename(cur_b)
            if cur_p.exists():
                cur_p.unlink()
            _write_continuity_ledger(
                sc[root_key], cur_b, sc[snap_key]["bindings"], sc[snap_key]["histories"]["rt-3b65a843"],
            )

        if old_snap is not None:
            sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-old": old_snap}
        return sub, sc

    # 3a. Positive baseline without pnl_snapshots -> exit 0.
    sub_base, sc_base = _build_hy_with_ancestor("hy_anc_zero_fill_baseline")
    res_base = _run_continuity_cli(sub_base, sc_base)
    assert res_base.returncode == 0, res_base.stdout + res_base.stderr
    assert json.loads(res_base.stdout)["complete_proof"] is True

    # 3b. Valid local rb-hy-old pnl_snapshot without paper_account (0-fill ancestor) -> exit 0.
    valid_local_snap = {
        "event_id": "ev-hy-old-local-snap",
        "event_type": "pnl_snapshot",
        "binding_id": "rb-hy-old",
        "runtime_binding_id": "rb-hy-old",
        "tenant_id": "tenant-dev",
        "runtime_id": "rt-3b65a843",
        "capital_pool_id": "pool-hy",
        "deployment_stage": "paper",
        "created_at": "2026-12-09T09:59:58Z",
        "metadata": {
            "runtime_binding_id": "rb-hy-old",
            "position_facts": [
                {"symbol": "0050.TWSE", "quantity": 215.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 43000.0},
            ],
        },
        "metrics": {
            "initial_cash": 100000.0,
            "cash": 56938.73,
            "fill_count": 1,
            "open_position_count": 1,
            "pnl": -61.27,
        },
    }
    sub_ok, sc_ok = _build_hy_with_ancestor("hy_anc_valid_local_snap", old_snap=valid_local_snap)
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    # 3c. Exact Codex counterexample: bogus local rb-hy-old pnl_snapshot (cash=100k, open=0, position_facts=[]) -> exit 1.
    bogus_local_snap = {
        "event_id": "ev-hy-old-bogus-local-snap",
        "event_type": "pnl_snapshot",
        "binding_id": "rb-hy-old",
        "runtime_binding_id": "rb-hy-old",
        "tenant_id": "tenant-dev",
        "runtime_id": "rt-3b65a843",
        "capital_pool_id": "pool-hy",
        "deployment_stage": "paper",
        "created_at": "2026-12-09T09:59:58Z",
        "metadata": {
            "runtime_binding_id": "rb-hy-old",
            "position_facts": [],
        },
        "metrics": {
            "initial_cash": 100000.0,
            "cash": 100000.0,
            "fill_count": 1,
            "open_position_count": 0,
            "pnl": 0.0,
        },
    }
    sub_bogus, sc_bogus = _build_hy_with_ancestor("hy_anc_bogus_local_snap", old_snap=bogus_local_snap)
    res_bogus = _run_continuity_cli(sub_bogus, sc_bogus)
    assert res_bogus.returncode == 1, res_bogus.stdout + res_bogus.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_bogus.stdout)["accounts"]}["rt-3b65a843"]["code"] == "history_checkpoint_mismatch"

    # 3d. Ancestor HAS a fill + rb-hy-old lacks paper_account:
    # matching carried state exits 77 attribution_missing, while contradicting both local & global exits 1.
    def _sync_hy_bff_with_anc_fill(sc):
        for snap_key in ("before_snapshot", "after_snapshot"):
            tp_r = sc[snap_key]["trading_pulse"]["data"]["runtime_rows"][0]
            tp_r["cash"] = 55036.03
            tp_r["fill_count"] = 2
            tp_r["total_trades"] = 2
            tp_r["executed_trade_count"] = 2
            tp_r["positions"] = [{"symbol": "0050.TWSE", "quantity": 225.0, "average_price": 199.555556}]
            tp_r["telemetry_summary"]["executed_trade_count"] = 2
            tp_r["telemetry_summary"]["metrics"]["total_trades"] = 2
            tp_r["telemetry_summary"]["positions"] = tp_r["positions"]
            tp_r["performance_context"]["cash"] = 55036.03
            tp_r["performance_context"]["ledger_fill_count"] = 2
            sc[snap_key]["trading_pulse"]["data"]["summary"]["total_trades"] = (
                5 if snap_key == "before_snapshot" else 6
            )
            pb_r = sc[snap_key]["portfolio_book"]["data"]["persona_breakdown"][0]
            pb_r["cash"] = 55036.03
            pb_r["fill_count"] = 2
            new_tot = round(
                sum(r["cash"] for r in sc[snap_key]["portfolio_book"]["data"]["persona_breakdown"]), 6,
            )
            sc[snap_key]["portfolio_book"]["data"]["totalCash"] = new_tot
            sc[snap_key]["portfolio_book"]["data"]["summary"]["total_cash"] = new_tot
            sc[snap_key]["portfolio_book"]["data"]["summary"]["total_trades"] = sum(
                int(r["fill_count"])
                for r in sc[snap_key]["portfolio_book"]["data"]["persona_breakdown"]
            )
            sc[snap_key]["portfolio_book_holdings"]["data"]["items"][0]["quantity"] = 225.0
            sc[snap_key]["portfolio_book_holdings"]["data"]["items"][0]["average_price"] = 199.555556

    carried_snap_missing_pa = {
        "event_id": "ev-hy-old-unattributed-snap",
        "event_type": "pnl_snapshot",
        "binding_id": "rb-hy-old",
        "runtime_binding_id": "rb-hy-old",
        "tenant_id": "tenant-dev",
        "runtime_id": "rt-3b65a843",
        "capital_pool_id": "pool-hy",
        "deployment_stage": "paper",
        "created_at": "2026-12-09T09:59:58Z",
        "metadata": {
            "runtime_binding_id": "rb-hy-old",
            "position_facts": [
                {"symbol": "0050.TWSE", "quantity": 225.0, "multiplier": 1.0, "mark_price": 200.0, "notional": 45000.0},
            ],
        },
        "metrics": {
            "initial_cash": 100000.0,
            "cash": 55036.03,
            "fill_count": 1,
            "open_position_count": 1,
            "pnl": -63.97,
        },
    }
    sub_unattr, sc_unattr = _build_hy_with_ancestor(
        "hy_anc_fill_plus_unattributed_old_snap", include_anc_fill=True, old_snap=carried_snap_missing_pa,
    )
    _sync_hy_bff_with_anc_fill(sc_unattr)
    res_unattr = _run_continuity_cli(sub_unattr, sc_unattr)
    assert res_unattr.returncode == 77, res_unattr.stdout + res_unattr.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_unattr.stdout)["accounts"]}["rt-3b65a843"]["code"] == "attribution_missing"

    sub_both_bad, sc_both_bad = _build_hy_with_ancestor(
        "hy_anc_fill_plus_bogus_old_snap", include_anc_fill=True, old_snap=bogus_local_snap,
    )
    _sync_hy_bff_with_anc_fill(sc_both_bad)
    res_both_bad = _run_continuity_cli(sub_both_bad, sc_both_bad)
    assert res_both_bad.returncode == 1, res_both_bad.stdout + res_both_bad.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_both_bad.stdout)["accounts"]}["rt-3b65a843"]["code"] == "history_checkpoint_mismatch"


def test_paper_ledger_replacement_continuity_enforces_ledger_execution_prices_load_contract(tmp_path):
    """Covers PR #8916 round-6 finding (4): persisted ledger must satisfy PaperExecutionAlgorithm._load_state execution_prices."""
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm,
        paper_account_state_filename,
    )

    # 4a. Exact Codex counterexample: execution_prices={} on non-flat rt-3b65a843 successor ledger -> state_load_error & exit 1.
    sub_empty = tmp_path / "hy_empty_execution_prices"
    sc_empty = _build_three_account_replacement_scenario(sub_empty)
    hy_new_b = next(b for b in sc_empty["after_snapshot"]["bindings"] if b["binding_id"] == "rb-hy-new")
    hy_ledger_path = sc_empty["after_root"] / paper_account_state_filename(hy_new_b)
    hy_payload = json.loads(hy_ledger_path.read_text(encoding="utf-8"))
    hy_payload["execution_prices"] = {}
    hy_ledger_path.write_text(json.dumps(hy_payload, sort_keys=True), encoding="utf-8")

    # Confirm real PaperExecutionAlgorithm rejects the exact same ledger file with state_load_error.
    algo = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(hy_ledger_path))
    load_err = algo.performance_ledger().get("state_load_error") or ""
    assert "execution prices" in load_err and "0050.TWSE" in load_err, load_err

    res_empty = _run_continuity_cli(sub_empty, sc_empty)
    assert res_empty.returncode == 1, res_empty.stdout + res_empty.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_empty.stdout)["accounts"]}["rt-3b65a843"]["code"] == "ledger_execution_prices_mismatch"

    # Single-point mode also rejects the unloadable ledger file.
    probe_path = Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"
    after_snap_file = sub_empty / "single_after.json"
    after_snap_file.write_text(json.dumps(sc_empty["after_snapshot"]), encoding="utf-8")
    res_single = subprocess.run(
        [
            sys.executable, str(probe_path),
            "--snapshot", str(after_snap_file),
            "--state-root", str(sc_empty["after_root"]),
        ],
        cwd=probe_path.parents[2],
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert res_single.returncode == 1, res_single.stdout + res_single.stderr

    # 4b. Non-positive execution_prices value -> exit 1 ledger_execution_prices_mismatch.
    sub_zero_px = tmp_path / "hy_zero_execution_price"
    sc_zero_px = _build_three_account_replacement_scenario(sub_zero_px)
    hy_new_b2 = next(b for b in sc_zero_px["after_snapshot"]["bindings"] if b["binding_id"] == "rb-hy-new")
    hy_ledger_path2 = sc_zero_px["after_root"] / paper_account_state_filename(hy_new_b2)
    hy_payload2 = json.loads(hy_ledger_path2.read_text(encoding="utf-8"))
    hy_payload2["execution_prices"] = {"0050.TWSE": 0.0}
    hy_ledger_path2.write_text(json.dumps(hy_payload2, sort_keys=True), encoding="utf-8")
    res_zero_px = _run_continuity_cli(sub_zero_px, sc_zero_px)
    assert res_zero_px.returncode == 1, res_zero_px.stdout + res_zero_px.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_zero_px.stdout)["accounts"]}["rt-3b65a843"]["code"] == "ledger_execution_prices_mismatch"

    # 4c. Flat rt-3252fa75 successor ledger with execution_prices={} remains valid -> exit 0.
    sub_flat_ok = tmp_path / "cc_flat_empty_execution_prices_ok"
    sc_flat_ok = _build_three_account_replacement_scenario(sub_flat_ok)
    cc_new_b = next(b for b in sc_flat_ok["after_snapshot"]["bindings"] if b["binding_id"] == "rb-cc-new")
    cc_ledger_path = sc_flat_ok["after_root"] / paper_account_state_filename(cc_new_b)
    cc_payload = json.loads(cc_ledger_path.read_text(encoding="utf-8"))
    cc_payload["execution_prices"] = {}
    cc_ledger_path.write_text(json.dumps(cc_payload, sort_keys=True), encoding="utf-8")
    res_flat_ok = _run_continuity_cli(sub_flat_ok, sc_flat_ok)
    assert res_flat_ok.returncode == 0, res_flat_ok.stdout + res_flat_ok.stderr
    assert json.loads(res_flat_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_portfolio_book_summary_scope_as_of_and_coverage(tmp_path):
    """Covers PR #8916 round-6 finding (5): portfolio_book.data.summary scope, as_of, and coverage verification."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        rep = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert rep["status"] == expected_status, (name, rep)
        assert all(a["status"] == expected_status and a["code"] == expected_code for a in rep["accounts"]), (name, rep)

    # Exact Codex counterexamples: zeroed runtime_count / paper_runtime_count / telemetry_runtime_count -> exit 1.
    for count_field in ("runtime_count", "paper_runtime_count", "telemetry_runtime_count"):
        _run_case(
            f"pb_summary_{count_field}_zero",
            lambda sc, f=count_field: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__(f, 0),
            expected_exit=1,
            expected_code="bff_portfolio_book_scope_mismatch",
        )

    # Exact Codex counterexample: summary.as_of 2026-11-11 contradicts data.as_of -> exit 1.
    _run_case(
        "pb_summary_as_of_contradicts_data_as_of",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__(
            "as_of", "2026-11-11T10:00:00Z",
        ),
        expected_exit=1,
        expected_code="bff_as_of_mismatch",
    )

    # Contradictory partial telemetry_runtime_count=2 while all 3 rows are valued current -> exit 1.
    _run_case(
        "pb_summary_telemetry_count_2_contradicts_3_valued_rows",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__(
            "telemetry_runtime_count", 2,
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_scope_mismatch",
    )

    # Missing coverage metadata -> exit 77 bff_portfolio_book_coverage_unverified.
    _run_case(
        "pb_summary_missing",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"].pop("summary"),
        expected_exit=77,
        expected_code="bff_portfolio_book_coverage_unverified",
    )
    _run_case(
        "pb_summary_missing_runtime_count",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].pop("runtime_count"),
        expected_exit=77,
        expected_code="bff_portfolio_book_coverage_unverified",
    )

    # Partial coverage with an extra unvalued 4th row (runtime_count=4, telemetry_runtime_count=3) -> exit 77 incomplete.
    def _mutate_partial_coverage(sc):
        pb_data = sc["after_snapshot"]["portfolio_book"]["data"]
        pb_data["persona_breakdown"].append({
            "persona_id": "persona-extra",
            "runtime_id": "rt-extra-4",
            "runtime_binding_id": "rb-extra-4",
            "capital_pool_id": "pool-extra",
            "deployment_stage": "paper",
            "status": "paused",
            "cash": None,
            "fill_count": None,
            "valuation_status": "unavailable",
        })
        pb_data["totalCash"] = None
        pb_data["currency"] = None
        pb_data["summary"].update({
            "runtime_count": 4,
            "paper_runtime_count": 4,
            "paused_runtime_count": 3,
            "telemetry_runtime_count": 3,
            "total_cash": None,
            "currency": None,
            "pnl_currency": None,
        })

    _run_case(
        "pb_summary_partial_coverage_4_vs_3",
        _mutate_partial_coverage,
        expected_exit=77,
        expected_code="bff_portfolio_book_coverage_incomplete",
    )


def test_paper_ledger_replacement_continuity_rejects_execution_mode_conflicts(tmp_path):
    """Covers PR #8916 round-7 finding (1): enforce execution_mode consistency across catalog & history."""
    # Positive control 1: legacy omitted execution_mode passes.
    sub_legacy = tmp_path / "r7_f1_legacy_omitted"
    sc_legacy = _build_three_account_replacement_scenario(sub_legacy)
    res_legacy = _run_continuity_cli(sub_legacy, sc_legacy)
    assert res_legacy.returncode == 0, res_legacy.stdout + res_legacy.stderr
    assert json.loads(res_legacy.stdout)["complete_proof"] is True

    # Positive control 2: explicit execution_mode="paper" across catalog & history passes.
    sub_paper = tmp_path / "r7_f1_explicit_paper"
    sc_paper = _build_three_account_replacement_scenario(sub_paper)
    for snap_key in ("before_snapshot", "after_snapshot"):
        for b in sc_paper[snap_key]["bindings"]:
            b["execution_mode"] = "paper"
        for hist in sc_paper[snap_key]["histories"].values():
            hist["paper_account"]["execution_mode"] = "paper"
            for hb in hist["bindings"]:
                hb["execution_mode"] = "paper"
    res_paper = _run_continuity_cli(sub_paper, sc_paper)
    assert res_paper.returncode == 0, res_paper.stdout + res_paper.stderr
    assert json.loads(res_paper.stdout)["complete_proof"] is True

    def _run_conflict(name: str, mutator):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        assert report["complete_proof"] is False
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == "failed", (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed", (name, report)
        assert by_rt["rt-ad81501b"]["status"] == "passed", (name, report)

    _run_conflict(
        "after_binding_and_history_live",
        lambda sc: (
            sc["after_snapshot"]["bindings"][1].__setitem__("execution_mode", "live"),
            sc["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][1].__setitem__("execution_mode", "live"),
        ),
    )
    _run_conflict(
        "after_history_only_live",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][1].__setitem__("execution_mode", "live"),
    )
    _run_conflict(
        "before_binding_only_live",
        lambda sc: sc["before_snapshot"]["bindings"][0].__setitem__("execution_mode", "live"),
    )
    _run_conflict(
        "after_predecessor_binding_only_live",
        lambda sc: sc["after_snapshot"]["bindings"][0].__setitem__("execution_mode", "live"),
    )
    _run_conflict(
        "before_history_only_live",
        lambda sc: sc["before_snapshot"]["histories"]["rt-3b65a843"]["bindings"][0].__setitem__("execution_mode", "live"),
    )
    _run_conflict(
        "after_binding_metadata_canary",
        lambda sc: sc["after_snapshot"]["bindings"][1]["metadata"].__setitem__("execution_mode", "canary"),
    )
    _run_conflict(
        "after_binding_non_str_execution_mode",
        lambda sc: sc["after_snapshot"]["bindings"][1].__setitem__("execution_mode", 123),
    )


def test_paper_ledger_replacement_continuity_verifies_tp_telemetry_coverage_pb_total_trades_and_rankings(tmp_path):
    """Covers PR #8916 round-7 finding (2): TP telemetry coverage, PB summary.total_trades, and TP data.rankings."""
    def _recompute_tp_coverage_and_rankings(sc, *, include_rankings: bool = True):
        tp_data = sc["after_snapshot"]["trading_pulse"]["data"]
        tp_meta = sc["after_snapshot"]["trading_pulse"]["meta"]
        rows = tp_data["runtime_rows"]
        all_rids = [str(r.get("runtime_id") or "").strip() for r in rows if r.get("runtime_id")]
        tel_rids = [
            str(r.get("runtime_id") or "").strip()
            for r in rows
            if isinstance(r.get("telemetry_summary"), dict)
        ]
        missing_tel_rids = sorted(set(all_rids) - set(tel_rids))
        cov = {
            "runtime_count": len(rows),
            "paper_runtime_count": len(rows),
            "telemetry_coverage_count": len(tel_rids),
            "missing_telemetry_runtime_ids": missing_tel_rids,
        }
        trade_vals = [
            r["telemetry_summary"]["metrics"]["total_trades"]
            for r in rows
            if isinstance(r.get("telemetry_summary"), dict)
            and isinstance((r["telemetry_summary"].get("metrics") or {}).get("total_trades"), int)
        ]
        tp_data["summary"].update({
            "runtime_count": len(rows),
            "telemetry_coverage_count": len(tel_rids),
            "missing_telemetry_runtime_ids": missing_tel_rids,
            "total_trades": sum(trade_vals) if trade_vals else None,
            "coverage": dict(cov),
        })
        tp_data["summary"]["operator_scope"]["runtime_count"] = len(rows)
        tp_meta["coverage"] = dict(cov)
        if include_rankings:
            rankings = []
            for r in rows:
                tel = r.get("telemetry_summary") if isinstance(r.get("telemetry_summary"), dict) else {}
                metrics = tel.get("metrics") if isinstance(tel.get("metrics"), dict) else {}
                rankings.append({
                    "runtime_id": r["runtime_id"],
                    "runtime_binding_id": r["runtime_binding_id"],
                    "tenant_id": r["tenant_id"],
                    "capital_pool_id": r["capital_pool_id"],
                    "persona_id": r["persona_id"],
                    "deployment_stage": r["deployment_stage"],
                    "status": r["status"],
                    "initial_cash": r["initial_cash"],
                    "cash": r["cash"],
                    "fill_count": r["fill_count"],
                    "total_trades": metrics.get("total_trades"),
                    "last_fill_at": (r.get("performance_context") or {}).get("last_fill_at"),
                    "as_of": r["as_of"],
                    "performance_context": dict(r["performance_context"]),
                })
            tp_data["rankings"] = rankings

    # Positive control: full TP coverage + rankings + PB summary.total_trades=5 passes.
    sub_ok = tmp_path / "r7_f2_positive"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    _recompute_tp_coverage_and_rankings(sc_ok)
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        _recompute_tp_coverage_and_rankings(sc)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["complete_proof"] is False, (name, report)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        if target_rt is None:
            assert report.get("code") == expected_code or any(
                a.get("code") == expected_code for a in report["accounts"]
            ), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == expected_status, (name, report)
            assert by_rt[target_rt]["code"] == expected_code, (name, report)

    # 2A. Remove after trading_pulse runtime_rows[0].telemetry_summary and recompute coverage -> exit 77.
    def _drop_hy_telemetry(sc):
        sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].pop("telemetry_summary")
        _recompute_tp_coverage_and_rankings(sc)

    _run_case(
        "tp_missing_telemetry_summary_recomputed_77",
        _drop_hy_telemetry,
        expected_exit=77,
        expected_code="bff_trading_pulse_telemetry_missing",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_missing_telemetry_stale_coverage_count_1",
        lambda sc: (
            _drop_hy_telemetry(sc),
            sc["after_snapshot"]["trading_pulse"]["data"]["summary"].__setitem__("telemetry_coverage_count", 3),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )
    _run_case(
        "tp_missing_telemetry_stale_missing_ids_1",
        lambda sc: (
            _drop_hy_telemetry(sc),
            sc["after_snapshot"]["trading_pulse"]["meta"]["coverage"].__setitem__(
                "missing_telemetry_runtime_ids", [],
            ),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )
    _run_case(
        "tp_missing_telemetry_plus_cash_contradiction_1",
        lambda sc: (
            _drop_hy_telemetry(sc),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__("cash", 100000.0),
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_cash_mismatch",
        target_rt="rt-3b65a843",
    )

    # 2B. portfolio_book.data.summary.total_trades=0 while persona_breakdown=[1,2,2] and TP=5 -> exit 1.
    _run_case(
        "pb_summary_total_trades_zero_contradicts_rows_1",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__("total_trades", 0),
        expected_exit=1,
        expected_code="bff_portfolio_book_trade_count_mismatch",
    )
    _run_case(
        "pb_summary_total_trades_none_1",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__("total_trades", None),
        expected_exit=1,
        expected_code="bff_portfolio_book_trade_count_mismatch",
    )
    _run_case(
        "pb_summary_total_trades_omitted_77",
        lambda sc: sc["after_snapshot"]["portfolio_book"]["data"]["summary"].pop("total_trades"),
        expected_exit=77,
        expected_code="bff_portfolio_book_coverage_unverified",
    )
    _run_case(
        "pb_summary_total_trades_cross_surface_tp_5_pb_4_1",
        lambda sc: (
            sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][0].pop("fill_count"),
            sc["after_snapshot"]["portfolio_book"]["data"]["summary"].__setitem__("total_trades", 4),
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_trade_count_mismatch",
    )

    # 2C. TP data.rankings zeroed cash/fill_count/total_trades on same binding -> exit 1.
    _run_case(
        "tp_rankings_zeroed_cash_and_trades_1",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0].update({
            "cash": 0.0,
            "fill_count": 0,
            "total_trades": 0,
        }),
        expected_exit=1,
        expected_code="bff_trading_pulse_rankings_mismatch",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_rankings_predecessor_binding_1",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0].__setitem__(
            "runtime_binding_id", "rb-hy-old",
        ),
        expected_exit=1,
        expected_code="bff_attribution_mismatch",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_rankings_predecessor_binding_without_runtime_id_1",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0].update({
            "runtime_id": None,
            "runtime_binding_id": "rb-hy-old",
        }),
        expected_exit=1,
        expected_code="bff_trading_pulse_rankings_mismatch",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_rankings_missing_target_row_77",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"].pop(0),
        expected_exit=77,
        expected_code="bff_trading_pulse_rankings_incomplete",
        target_rt="rt-3b65a843",
    )


def test_paper_ledger_replacement_continuity_enforces_readonly_ledger_load_state_contract(tmp_path):
    """Covers PR #8916 round-7 finding (3): reject unloadable ledgers matching PaperExecutionAlgorithm._load_state."""
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm, paper_account_state_filename,
    )

    mod = _load_paper_ledger_probe()

    # Positive control: valid optional _load_state metadata passes.
    sub_ok = tmp_path / "r7_f3_positive"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    hy_binding = sc_ok["after_snapshot"]["bindings"][1]
    hy_ledger_path = sc_ok["after_root"] / paper_account_state_filename(hy_binding)
    hy_payload = json.loads(hy_ledger_path.read_text(encoding="utf-8"))
    hy_payload["ledger_revision"] = int(hy_payload.get("ledger_revision") or 0) + 1
    hy_payload["drawdown_ladder"] = {"state": "normal"}
    hy_payload["turnover_by_session"] = {"2026-12-09": 43000.0}
    hy_ledger_path.write_text(json.dumps(hy_payload, sort_keys=True), encoding="utf-8")
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    # Confirm actual PaperExecutionAlgorithm._load_state + BindPerformanceAccount rejects these on a temp copy.
    for tag, bad_fields in (
        ("neg_rev", {"ledger_revision": -1}),
        ("bad_pair", {"pending_performance_pair": {"binding_id": "rb-cc-new"}}),
    ):
        tmp_copy = tmp_path / f"direct_load_{tag}.json"
        copy_payload = dict(hy_payload)
        copy_payload.update(bad_fields)
        tmp_copy.write_text(json.dumps(copy_payload), encoding="utf-8")
        algo = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(tmp_copy))
        assert algo._state_error is not None
        assert algo.BindPerformanceAccount(
            hy_binding,
            sc_ok["after_snapshot"]["bindings"],
            history=sc_ok["after_snapshot"]["histories"]["rt-3b65a843"],
        ) is False

    # CLI must reject every unloadable ledger with exit 1 without mutating the file.
    bad_cases = (
        ("ledger_revision_negative", {"ledger_revision": -1}),
        ("ledger_revision_bool", {"ledger_revision": True}),
        ("pending_performance_pair_mismatch", {"pending_performance_pair": {"binding_id": "rb-cc-new"}}),
        ("pending_fill_publications_malformed", {"pending_fill_publications": [{"event_id": 123, "event_type": "unknown"}]}),
        ("drawdown_ladder_invalid", {"drawdown_ladder": {"state": "bogus"}}),
        ("turnover_by_session_invalid_key", {"turnover_by_session": {"not-a-date": 100.0}}),
        ("performance_window_non_dict", {"performance_window": "invalid"}),
    )
    for name, bad_fields in bad_cases:
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        ledger_path = sc["after_root"] / paper_account_state_filename(hy_binding)
        payload = json.loads(ledger_path.read_text(encoding="utf-8"))
        payload.update(bad_fields)
        written_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
        ledger_path.write_bytes(written_bytes)

        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == "failed", (name, report)
        assert by_rt["rt-3b65a843"]["code"] == "ledger_load_state_mismatch", (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed", (name, report)
        assert by_rt["rt-ad81501b"]["status"] == "passed", (name, report)
        # Read-only guarantee: original file bytes remain untouched.
        assert ledger_path.read_bytes() == written_bytes

        # Single-point audit() also rejects the unloadable ledger.
        single_snap = {
            "bindings": sc["after_snapshot"]["bindings"],
            "histories": {"rt-3b65a843": sc["after_snapshot"]["histories"]["rt-3b65a843"]},
        }
        with pytest.raises(ValueError, match="paper_account_probe_load_state_mismatch"):
            mod.audit(single_snap, str(sc["after_root"]), ["rt-3b65a843"])


def test_paper_ledger_replacement_continuity_rejects_cross_account_and_cross_snapshot_event_id_conflicts(tmp_path):
    """Covers PR #8916 round-8 finding (1): enforce globally unique immutable event_id across accounts and snapshots."""
    mod = _load_paper_ledger_probe()

    def _hy_old_snap(*, pnl: float = -61.27):
        return {
            "event_id": "ev-hy-old-snap",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-old",
            "runtime_binding_id": "rb-hy-old",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_stage": "paper",
            "created_at": "2026-12-08T09:59:58Z",
            "metadata": {
                "runtime_binding_id": "rb-hy-old",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3b65a843",
                    "capital_pool_id": "pool-hy",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 56938.73,
                "fill_count": 1,
                "open_position_count": 1,
                "pnl": pnl,
            },
        }

    # Positive control: unchanged repeated fill (ev-hy-1) and unchanged repeated pnl_snapshot (ev-hy-old-snap) pass.
    sub_ok = tmp_path / "r8_f1_repeated_unchanged_ok"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    sc_ok["before_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-old": _hy_old_snap()}
    sc_ok["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-old": _hy_old_snap()}
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    rep_ok = json.loads(res_ok.stdout)
    assert rep_ok["status"] == "passed" and rep_ok["complete_proof"] is True

    def _run_conflict(name: str, mutator, *, failed_rids: set[str]):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed", (name, report)
        assert report["complete_proof"] is False, (name, report)
        assert report.get("code") == "history_event_id_conflict", (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        for rid, acc in by_rt.items():
            if rid in failed_rids:
                assert acc["status"] == "failed", (name, rid, report)
                assert acc["code"] == "history_event_id_conflict", (name, rid, report)
            else:
                assert acc["status"] == "passed", (name, rid, report)

    # Exact Codex counterexample 1a: after rt-ad81501b events[-1].event_id changed ev-qh-2 -> ev-hy-1.
    _run_conflict(
        "qh_after_fill_reuses_hy_event_id",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1].__setitem__("event_id", "ev-hy-1"),
        failed_rids={"rt-3b65a843", "rt-ad81501b"},
    )

    # Exact Codex counterexample 1b: HY pnl_snapshot reuses ev-qh-2 used by rt-ad81501b.
    _run_conflict(
        "hy_after_pnl_snapshot_reuses_qh_event_id",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots",
            {
                "rb-hy-new": {
                    **_hy_old_snap(),
                    "event_id": "ev-qh-2",
                    "binding_id": "rb-hy-new",
                    "runtime_binding_id": "rb-hy-new",
                    "created_at": "2026-12-10T09:00:00Z",
                    "metadata": {
                        "runtime_binding_id": "rb-hy-new",
                        "paper_account": {
                            "tenant_id": "tenant-dev",
                            "runtime_id": "rt-3b65a843",
                            "capital_pool_id": "pool-hy",
                            "deployment_mode": "paper",
                        },
                    },
                },
            },
        ),
        failed_rids={"rt-3b65a843", "rt-ad81501b"},
    )

    # Cross-snapshot content conflict on same account's pnl_snapshot event_id.
    _run_conflict(
        "hy_cross_snapshot_pnl_snapshot_content_conflict",
        lambda sc: (
            sc["before_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
                "pnl_snapshots", {"rb-hy-old": _hy_old_snap(pnl=-61.27)},
            ),
            sc["after_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
                "pnl_snapshots", {"rb-hy-old": _hy_old_snap(pnl=123.45)},
            ),
        ),
        failed_rids={"rt-3b65a843"},
    )

    # Cross-snapshot cross-account conflict: before HY pnl_snapshot uses ev-qh-2 (only in after QH fill).
    _run_conflict(
        "hy_before_pnl_snapshot_conflicts_with_qh_after_fill",
        lambda sc: sc["before_snapshot"]["histories"]["rt-3b65a843"].__setitem__(
            "pnl_snapshots",
            {"rb-hy-old": {**_hy_old_snap(), "event_id": "ev-qh-2"}},
        ),
        failed_rids={"rt-3b65a843", "rt-ad81501b"},
    )

    # Single-point audit() also rejects cross-account duplicate event_id.
    sub_single = tmp_path / "r8_f1_single_point"
    sc_single = _build_three_account_replacement_scenario(sub_single)
    sc_single["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["event_id"] = "ev-hy-1"
    with pytest.raises(ValueError, match="paper_account_probe_event_id_conflict"):
        mod.audit(
            {
                "bindings": sc_single["after_snapshot"]["bindings"],
                "histories": sc_single["after_snapshot"]["histories"],
            },
            str(sc_single["after_root"]),
            ["rt-3b65a843", "rt-ad81501b"],
        )


def test_paper_ledger_replacement_continuity_rejects_pnl_snapshot_execution_mode_conflicts(tmp_path):
    """Covers PR #8916 round-8 finding (2): explicit paper execution_mode validation on pnl_snapshots."""
    mod = _load_paper_ledger_probe()

    def _hy_new_snap(*, snap_mode=None, meta_mode=None, pa_mode=None):
        pa = {
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_mode": "paper",
        }
        if pa_mode is not None:
            pa["execution_mode"] = pa_mode
        meta = {"runtime_binding_id": "rb-hy-new", "paper_account": pa}
        if meta_mode is not None:
            meta["execution_mode"] = meta_mode
        snap = {
            "event_id": "ev-hy-snap-new",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-new",
            "runtime_binding_id": "rb-hy-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T09:00:00Z",
            "metadata": meta,
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 56938.73,
                "fill_count": 1,
                "open_position_count": 1,
                "pnl": 0.0,
            },
        }
        if snap_mode is not None:
            snap["execution_mode"] = snap_mode
        return snap

    # Positive controls: legacy omitted mode and explicit paper mode pass.
    for tag, snap in (
        ("omitted_legacy", _hy_new_snap()),
        ("explicit_paper", _hy_new_snap(snap_mode="paper", meta_mode="paper", pa_mode="paper")),
    ):
        sub = tmp_path / f"r8_f2_{tag}"
        sc = _build_three_account_replacement_scenario(sub)
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-new": snap}
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 0, (tag, res.stdout, res.stderr)
        assert json.loads(res.stdout)["complete_proof"] is True

    # Exact Codex counterexamples: execution_mode="live" on snapshot, metadata, or metadata.paper_account separately.
    for tag, snap in (
        ("snap_live", _hy_new_snap(snap_mode="live")),
        ("metadata_live", _hy_new_snap(meta_mode="live")),
        ("paper_account_live", _hy_new_snap(pa_mode="live")),
        ("snap_non_str_mode", _hy_new_snap(snap_mode=123)),
    ):
        sub = tmp_path / f"r8_f2_{tag}"
        sc = _build_three_account_replacement_scenario(sub)
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-new": snap}
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (tag, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == "failed", (tag, report)
        assert by_rt["rt-3b65a843"]["code"] == "history_attribution_mismatch", (tag, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed", (tag, report)
        assert by_rt["rt-ad81501b"]["status"] == "passed", (tag, report)

        # Single-point audit() also rejects live/invalid execution_mode on pnl_snapshots.
        with pytest.raises(ValueError, match="paper_account_probe_execution_mode_mismatch"):
            mod.audit(
                {
                    "bindings": sc["after_snapshot"]["bindings"],
                    "histories": {"rt-3b65a843": sc["after_snapshot"]["histories"]["rt-3b65a843"]},
                },
                str(sc["after_root"]),
                ["rt-3b65a843"],
            )


def test_paper_ledger_replacement_continuity_verifies_tp_operator_scope_and_pm12_holdings_evidence(tmp_path):
    """Covers PR #8916 round-8 finding (3): TP operator_scope.by_stage/verified_runtime_count & pm12 holding evidence."""
    def _set_full_tp_scope(sc):
        tp_sum = sc["after_snapshot"]["trading_pulse"]["data"]["summary"]
        tp_sum["by_stage"] = {"paper": 3}
        tp_sum["operator_scope"].update({
            "persona_count": 3,
            "runtime_count": 3,
            "verified_runtime_count": 3,
            "by_stage": {"paper": {"runtime_count": 3, "persona_count": 3}},
        })

    def _set_pm12_holding_shape(sc, *, item_updates: dict, summary_updates: dict | None = None, surface_status: str = "ok", incidents: list | None = None):
        pbh = sc["after_snapshot"]["portfolio_book_holdings"]
        item = pbh["data"]["items"][0]
        item.pop("runtime_binding_id", None)
        item.update(item_updates)
        if summary_updates:
            pbh["data"]["summary"].update(summary_updates)
            for k in ("source_row_count", "runtime_count", "telemetry_runtime_count", "stale_row_count", "missing_binding_count", "degraded_source_count"):
                if k in summary_updates:
                    pbh["data"]["summary"]["source_coverage"][k] = summary_updates[k]
        pbh["meta"]["surfaces"]["portfolio_book_holdings"]["status"] = surface_status
        if incidents is not None:
            pbh["meta"]["incidents"] = incidents

    # Positive controls: full operator_scope + healthy pm12-shaped holding omitting runtime_binding_id -> exit 0.
    sub_ok = tmp_path / "r8_f3_positive"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    _set_full_tp_scope(sc_ok)
    _set_pm12_holding_shape(
        sc_ok,
        item_updates={
            "source_status": "ok",
            "source_issues": [],
            "telemetry_available": True,
            "telemetry_stale": False,
            "risk_state": "paper_exposure",
        },
        incidents=[],
    )
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        _set_full_tp_scope(sc)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["complete_proof"] is False, (name, report)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["status"] == expected_status, (name, report)
        if target_rt is None:
            assert all(a["status"] == expected_status and a["code"] == expected_code for a in report["accounts"]), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == expected_status, (name, report)
            assert by_rt[target_rt]["code"] == expected_code, (name, report)

    # 3A. Exact Codex counterexamples: TP operator_scope.by_stage={live:...} or verified_runtime_count=0 -> exit 1.
    _run_case(
        "tp_operator_scope_by_stage_live_conflict",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "by_stage", {"live": {"runtime_count": 3, "persona_count": 3}},
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )
    _run_case(
        "tp_operator_scope_verified_runtime_count_zero",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "verified_runtime_count", 0,
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )
    _run_case(
        "tp_operator_scope_by_stage_empty_conflict",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "by_stage", {},
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )
    _run_case(
        "tp_operator_scope_persona_count_zero",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "persona_count", 0,
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )

    # 3B-1. Exact Codex counterexample: pm12 holding MISSING_PERSONA_BINDING with missing_binding_count=1 & degraded_source_count=0 -> exit 1.
    _run_case(
        "pm12_missing_binding_contradicts_zero_degraded",
        lambda sc: _set_pm12_holding_shape(
            sc,
            item_updates={
                "source_status": "degraded",
                "source_issues": [{"source_name": "persona_bindings", "code": "MISSING_PERSONA_BINDING"}],
                "risk_state": "missing_binding",
            },
            summary_updates={"missing_binding_count": 1, "degraded_source_count": 0},
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_holdings_mismatch",
    )

    # 3B-2. Consistent pm12 MISSING_PERSONA_BINDING -> exit 77 bff_surface_unavailable.
    _run_case(
        "pm12_missing_binding_consistent_77",
        lambda sc: _set_pm12_holding_shape(
            sc,
            item_updates={
                "source_status": "degraded",
                "source_issues": [{"source_name": "persona_bindings", "code": "MISSING_PERSONA_BINDING"}],
                "telemetry_stale": False,
                "risk_state": "missing_binding",
            },
            summary_updates={
                "missing_binding_count": 1,
                "degraded_source_count": 1,
                "incident_count": 1,
            },
            surface_status="degraded",
            incidents=[{"id": "portfolio-risk-missing_binding-rt-3b65a843:0050.TWSE", "risk_state": "missing_binding"}],
        ),
        expected_exit=77,
        expected_code="bff_surface_unavailable",
    )

    # 3B-3. Exact Codex counterexample: pm12 holding source_status=stale + STALE_TELEMETRY with zero stale/degraded counts -> exit 1.
    _run_case(
        "pm12_stale_telemetry_contradicts_zero_counts",
        lambda sc: _set_pm12_holding_shape(
            sc,
            item_updates={
                "source_status": "stale",
                "source_issues": [{"source_name": "telemetry_summaries", "code": "STALE_TELEMETRY"}],
                "telemetry_stale": True,
                "risk_state": "stale_telemetry",
            },
            summary_updates={"stale_row_count": 0, "degraded_source_count": 0},
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_holdings_mismatch",
    )

    # 3B-4. Consistent pm12 STALE_TELEMETRY -> exit 77 bff_surface_unavailable.
    _run_case(
        "pm12_stale_telemetry_consistent_77",
        lambda sc: _set_pm12_holding_shape(
            sc,
            item_updates={
                "source_status": "stale",
                "source_issues": [{"source_name": "telemetry_summaries", "code": "STALE_TELEMETRY"}],
                "telemetry_stale": True,
                "risk_state": "stale_telemetry",
            },
            summary_updates={
                "stale_row_count": 1,
                "degraded_source_count": 1,
                "incident_count": 1,
            },
            surface_status="degraded",
            incidents=[{"id": "portfolio-risk-stale_telemetry-rt-3b65a843:0050.TWSE", "risk_state": "stale_telemetry"}],
        ),
        expected_exit=77,
        expected_code="bff_surface_unavailable",
    )

    # 3B-5. Item-internal contradiction: source_status=stale + STALE_TELEMETRY with telemetry_stale=False -> exit 1.
    _run_case(
        "pm12_stale_telemetry_bool_contradiction",
        lambda sc: _set_pm12_holding_shape(
            sc,
            item_updates={
                "source_status": "stale",
                "source_issues": [{"source_name": "telemetry_summaries", "code": "STALE_TELEMETRY"}],
                "telemetry_stale": False,
                "risk_state": "stale_telemetry",
            },
            summary_updates={
                "stale_row_count": 1,
                "degraded_source_count": 1,
                "incident_count": 1,
            },
            surface_status="degraded",
            incidents=[{"id": "portfolio-risk-stale_telemetry-rt-3b65a843:0050.TWSE", "risk_state": "stale_telemetry"}],
        ),
        expected_exit=1,
        expected_code="bff_portfolio_book_holdings_mismatch",
    )

    # 3B-6. Unavailable placeholder contradicting degraded_source_count=0 and surface ok -> exit 1.
    _run_case(
        "pm12_unavailable_placeholder_contradicts_ok_coverage",
        lambda sc: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"].append({
            "holding_id": "rt-3252fa75:", "runtime_id": "rt-3252fa75", "capital_pool_id": "pool-cc",
            "symbol": "", "quantity": None, "deployment_stage": "paper",
            "positions_status": "unavailable", "source_status": "unavailable", "telemetry_available": False,
        }),
        expected_exit=1,
        expected_code="bff_portfolio_book_holdings_mismatch",
    )


def test_paper_ledger_replacement_continuity_enforces_ledger_revision_monotonicity(tmp_path):
    """Covers PR #8916 round-9 finding (1): non-regressing ledger_revision matching _store_ledger_book."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
    from services.telemetry.runtime_summary import _store_ledger_book

    # Direct check against runtime_summary._store_ledger_book: 101 -> 0 is refused while 101 -> 102 is accepted.
    stored_state = {}
    _store_ledger_book(
        stored_state,
        {"ledger_revision": 101, "binding_lineage": ["rb-hy-old"]},
        event_time="2026-12-08T10:00:00Z",
        binding_id="rb-hy-old",
    )
    _store_ledger_book(
        stored_state,
        {"ledger_revision": 0, "binding_lineage": ["rb-hy-old", "rb-hy-new"]},
        event_time="2026-12-10T10:00:00Z",
        binding_id="rb-hy-new",
    )
    assert stored_state["ledger_book"]["binding_id"] == "rb-hy-old"
    assert stored_state["ledger_book"]["revision"] == 101
    _store_ledger_book(
        stored_state,
        {"ledger_revision": 102, "binding_lineage": ["rb-hy-old", "rb-hy-new"]},
        event_time="2026-12-10T10:01:00Z",
        binding_id="rb-hy-new",
    )
    assert stored_state["ledger_book"]["binding_id"] == "rb-hy-new"
    assert stored_state["ledger_book"]["revision"] == 102

    def _set_hy_revs(sc: dict, before_rev: int | None, after_rev: int | None):
        b_old = sc["before_snapshot"]["bindings"][0]
        b_new = sc["after_snapshot"]["bindings"][1]
        for path, rev in (
            (sc["before_root"] / paper_account_state_filename(b_old), before_rev),
            (sc["after_root"] / paper_account_state_filename(b_new), after_rev),
        ):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if rev is None:
                payload.pop("ledger_revision", None)
            else:
                payload["ledger_revision"] = rev
            path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    # Positive controls: increasing (101->102), equal (101->101), and legacy omitted formats pass.
    for tag, b_rev, a_rev in (
        ("rev_101_to_102", 101, 102),
        ("rev_101_to_101", 101, 101),
        ("rev_none_to_102", None, 102),
        ("rev_101_to_none", 101, None),
    ):
        sub = tmp_path / tag
        sc = _build_three_account_replacement_scenario(sub)
        _set_hy_revs(sc, b_rev, a_rev)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 0, (tag, res.stdout, res.stderr)
        assert json.loads(res.stdout)["complete_proof"] is True

    # Negative cases: 101 -> 0 (exact Codex counterexample) and 101 -> 100 fail with exit 1.
    for tag, b_rev, a_rev in (("rev_101_to_0", 101, 0), ("rev_101_to_100", 101, 100)):
        sub = tmp_path / tag
        sc = _build_three_account_replacement_scenario(sub)
        _set_hy_revs(sc, b_rev, a_rev)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (tag, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["complete_proof"] is False and report["status"] == "failed"
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == "failed"
        assert by_rt["rt-3b65a843"]["code"] == "ledger_revision_regression"
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert by_rt["rt-ad81501b"]["status"] == "passed"


def test_paper_ledger_replacement_continuity_enforces_pnl_snapshot_preservation_and_monotonicity(tmp_path):
    """Covers PR #8916 round-9 finding (2): observed predecessor pnl_snapshots cannot vanish or regress."""
    def _hy_old_snap(*, event_id: str = "ev-hy-snap-1207", created_at: str = "2026-12-07T02:00:00Z"):
        return {
            "event_id": event_id,
            "event_type": "pnl_snapshot",
            "binding_id": "rb-hy-old",
            "runtime_binding_id": "rb-hy-old",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_stage": "paper",
            "created_at": created_at,
            "metadata": {
                "runtime_binding_id": "rb-hy-old",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3b65a843",
                    "capital_pool_id": "pool-hy",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "fill_count": 1,
                "cash": 56938.73,
                "open_position_count": 1,
                "pnl": 0.0,
            },
        }

    # Positive controls: identical checkpoint, newer created_at, or same created_at with greater event_id -> exit 0.
    for tag, before_snap, after_snap in (
        ("same_checkpoint", _hy_old_snap(), _hy_old_snap()),
        (
            "newer_created_at",
            _hy_old_snap(event_id="ev-hy-snap-1207", created_at="2026-12-07T02:00:00Z"),
            _hy_old_snap(event_id="ev-hy-snap-1208", created_at="2026-12-08T02:00:00Z"),
        ),
        (
            "same_created_at_higher_event_id",
            _hy_old_snap(event_id="ev-hy-snap-1207-a", created_at="2026-12-07T02:00:00Z"),
            _hy_old_snap(event_id="ev-hy-snap-1207-z", created_at="2026-12-07T02:00:00Z"),
        ),
    ):
        sub = tmp_path / tag
        sc = _build_three_account_replacement_scenario(sub)
        sc["before_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-old": before_snap}
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {"rb-hy-old": after_snap}
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 0, (tag, res.stdout, res.stderr)
        assert json.loads(res.stdout)["complete_proof"] is True

    def _run_neg(tag: str, after_snaps: dict | None, *, before_snap=None, expected_exit: int, expected_code: str):
        sub = tmp_path / tag
        sc = _build_three_account_replacement_scenario(sub)
        sc["before_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = {
            "rb-hy-old": before_snap or _hy_old_snap(),
        }
        if after_snaps is not None:
            sc["after_snapshot"]["histories"]["rt-3b65a843"]["pnl_snapshots"] = after_snaps
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (tag, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["complete_proof"] is False and report["status"] == expected_status
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == expected_status
        assert by_rt["rt-3b65a843"]["code"] == expected_code
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert by_rt["rt-ad81501b"]["status"] == "passed"

    # Disappeared observed predecessor checkpoint -> exit 77 history_checkpoint_missing.
    _run_neg(
        "after_omits_pnl_snapshots",
        None,
        expected_exit=77,
        expected_code="history_checkpoint_missing",
    )
    _run_neg(
        "after_empty_pnl_snapshots",
        {},
        expected_exit=77,
        expected_code="history_checkpoint_missing",
    )
    # Exact Codex counterexample: 12/07 checkpoint replaced by 12/06 checkpoint -> exit 1.
    _run_neg(
        "after_regressed_1206_checkpoint",
        {"rb-hy-old": _hy_old_snap(event_id="ev-hy-snap-1206", created_at="2026-12-06T02:00:00Z")},
        expected_exit=1,
        expected_code="history_checkpoint_regression",
    )
    # Same created_at with smaller event_id -> exit 1.
    _run_neg(
        "after_regressed_event_id_tiebreak",
        {"rb-hy-old": _hy_old_snap(event_id="ev-hy-snap-a", created_at="2026-12-07T02:00:00Z")},
        before_snap=_hy_old_snap(event_id="ev-hy-snap-z", created_at="2026-12-07T02:00:00Z"),
        expected_exit=1,
        expected_code="history_checkpoint_regression",
    )


def test_paper_ledger_replacement_continuity_reconciles_pm12_source_row_count(tmp_path):
    """Covers PR #8916 round-9 finding (3): reconcile pm12 item source_row_count vs summary/source_coverage."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _build_multi_holding_scenario(sub: Path):
        sc = _build_three_account_replacement_scenario(sub)
        f1_second = _continuity_fill(
            "ev-hy-2-2330", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
            symbol="2330.TWSE", quantity=10.0, price=1000.0, created_at="2026-12-02T03:00:00Z",
            ledger_fill_count=2, fee=14.25,
            position_quantity_before=0.0, position_quantity_after=10.0, position_quantity=10.0,
            cash_before=56938.73, cash_after=46924.48, ledger_cash=46924.48,
        )
        for snap_key, root_key, bind_idx in (
            ("before_snapshot", "before_root", 0),
            ("after_snapshot", "after_root", 1),
        ):
            sc[snap_key]["histories"]["rt-3b65a843"]["events"].append(dict(f1_second))
            b_hy = sc[snap_key]["bindings"][bind_idx]
            p_hy = sc[root_key] / paper_account_state_filename(b_hy)
            if p_hy.exists():
                p_hy.unlink()
            l_hy, _ = _write_continuity_ledger(
                sc[root_key], b_hy, sc[snap_key]["bindings"], sc[snap_key]["histories"]["rt-3b65a843"],
            )
            accounts = []
            for idx, rid in enumerate(("rt-3b65a843", "rt-3252fa75", "rt-ad81501b")):
                b_obj = sc[snap_key]["bindings"][idx if snap_key == "before_snapshot" else (idx * 2 + 1)]
                l_obj = l_hy if rid == "rt-3b65a843" else json.loads(
                    (sc[root_key] / paper_account_state_filename(b_obj)).read_text(encoding="utf-8"),
                )
                accounts.append({"binding": b_obj, "ledger": l_obj})
            bff = _build_bff_bundle(accounts, snapshot_at=sc[snap_key]["captured_at"])
            for k, v in bff.items():
                sc[snap_key][k] = v
        return sc

    # Positive single-holding pm12 shape: runtime_binding_id omitted, item source_row_count=1, summary=1 -> exit 0.
    sub_single_ok = tmp_path / "single_holding_ok"
    sc_single_ok = _build_three_account_replacement_scenario(sub_single_ok)
    pbh_s = sc_single_ok["after_snapshot"]["portfolio_book_holdings"]
    pbh_s["data"]["items"][0].pop("runtime_binding_id", None)
    pbh_s["data"]["items"][0]["source_row_count"] = 1
    res_single_ok = _run_continuity_cli(sub_single_ok, sc_single_ok)
    assert res_single_ok.returncode == 0, res_single_ok.stdout + res_single_ok.stderr
    assert json.loads(res_single_ok.stdout)["complete_proof"] is True

    # Positive multi-holding pm12 shape: 2 holdings on rt-3b65a843, each item source_row_count=2 -> sum=4 != holding_count=2.
    sub_multi_ok = tmp_path / "multi_holding_ok"
    sc_multi_ok = _build_multi_holding_scenario(sub_multi_ok)
    pbh_m = sc_multi_ok["after_snapshot"]["portfolio_book_holdings"]
    assert len(pbh_m["data"]["items"]) == 2
    for item in pbh_m["data"]["items"]:
        item.pop("runtime_binding_id", None)
        item["source_row_count"] = 2
    pbh_m["data"]["summary"]["holding_count"] = 2
    pbh_m["page_info"]["total"] = 2
    pbh_m["data"]["summary"]["source_row_count"] = 4
    pbh_m["data"]["summary"]["source_coverage"]["source_row_count"] = 4
    res_multi_ok = _run_continuity_cli(sub_multi_ok, sc_multi_ok)
    assert res_multi_ok.returncode == 0, res_multi_ok.stdout + res_multi_ok.stderr
    assert json.loads(res_multi_ok.stdout)["complete_proof"] is True

    # Negative multi-holding false assumption: summary/source_coverage.source_row_count=2 (instead of sum 4) -> exit 1.
    sub_multi_bad = tmp_path / "multi_holding_assumed_holding_count"
    sc_multi_bad = _build_multi_holding_scenario(sub_multi_bad)
    pbh_mb = sc_multi_bad["after_snapshot"]["portfolio_book_holdings"]
    for item in pbh_mb["data"]["items"]:
        item.pop("runtime_binding_id", None)
        item["source_row_count"] = 2
    pbh_mb["data"]["summary"]["source_row_count"] = 2
    pbh_mb["data"]["summary"]["source_coverage"]["source_row_count"] = 2
    res_multi_bad = _run_continuity_cli(sub_multi_bad, sc_multi_bad)
    assert res_multi_bad.returncode == 1, res_multi_bad.stdout + res_multi_bad.stderr
    assert all(
        a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_multi_bad.stdout)["accounts"]
    )

    # Exact Codex counterexample: item omits runtime_binding_id with source_row_count=1 while summary & coverage=0 -> exit 1.
    sub_cex = tmp_path / "codex_source_row_count_zero_summary"
    sc_cex = _build_three_account_replacement_scenario(sub_cex)
    pbh_c = sc_cex["after_snapshot"]["portfolio_book_holdings"]
    pbh_c["data"]["items"][0].pop("runtime_binding_id", None)
    pbh_c["data"]["items"][0]["source_row_count"] = 1
    pbh_c["data"]["summary"]["source_row_count"] = 0
    pbh_c["data"]["summary"]["source_coverage"]["source_row_count"] = 0
    res_cex = _run_continuity_cli(sub_cex, sc_cex)
    assert res_cex.returncode == 1, res_cex.stdout + res_cex.stderr
    assert all(
        a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_cex.stdout)["accounts"]
    )

    # Healthy item with source_row_count=0 and summary=0 -> exit 1; omitted summary/coverage source_row_count -> exit 77.
    sub_zero_item = tmp_path / "healthy_item_zero_source_rows"
    sc_zero_item = _build_three_account_replacement_scenario(sub_zero_item)
    pbh_z = sc_zero_item["after_snapshot"]["portfolio_book_holdings"]
    pbh_z["data"]["items"][0]["source_row_count"] = 0
    pbh_z["data"]["summary"]["source_row_count"] = 0
    pbh_z["data"]["summary"]["source_coverage"]["source_row_count"] = 0
    res_zero_item = _run_continuity_cli(sub_zero_item, sc_zero_item)
    assert res_zero_item.returncode == 1
    assert all(
        a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_zero_item.stdout)["accounts"]
    )

    sub_omit = tmp_path / "summary_source_row_count_omitted"
    sc_omit = _build_three_account_replacement_scenario(sub_omit)
    pbh_o = sc_omit["after_snapshot"]["portfolio_book_holdings"]
    pbh_o["data"]["summary"].pop("source_row_count")
    pbh_o["data"]["summary"]["source_coverage"].pop("source_row_count")
    res_omit = _run_continuity_cli(sub_omit, sc_omit)
    assert res_omit.returncode == 77
    assert all(
        a["code"] == "bff_holdings_coverage_unverified"
        for a in json.loads(res_omit.stdout)["accounts"]
    )


def test_paper_ledger_replacement_continuity_enforces_tp_operator_scope_status_and_rankings_timestamps(tmp_path):
    """Covers PR #8916 round-9 finding (4): operator_scope.status=='verified' and rankings performance_context timestamps."""
    def _project_rankings(sc: dict):
        tp_data = sc["after_snapshot"]["trading_pulse"]["data"]
        rankings = []
        for r in tp_data["runtime_rows"]:
            tel = r.get("telemetry_summary") if isinstance(r.get("telemetry_summary"), dict) else {}
            metrics = tel.get("metrics") if isinstance(tel.get("metrics"), dict) else {}
            rankings.append({
                "runtime_id": r["runtime_id"],
                "runtime_binding_id": r["runtime_binding_id"],
                "tenant_id": r["tenant_id"],
                "capital_pool_id": r["capital_pool_id"],
                "persona_id": r["persona_id"],
                "deployment_stage": r["deployment_stage"],
                "status": r["status"],
                "initial_cash": r["initial_cash"],
                "cash": r["cash"],
                "fill_count": r["fill_count"],
                "total_trades": metrics.get("total_trades"),
                "last_fill_at": (r.get("performance_context") or {}).get("last_fill_at"),
                "as_of": r["as_of"],
                "performance_context": dict(r["performance_context"]),
            })
        tp_data["rankings"] = rankings

    # Positive control: operator_scope.status=='verified' + rankings projected with aligned snapshot_at -> exit 0.
    sub_ok = tmp_path / "r9_f4_positive"
    sc_ok = _build_three_account_replacement_scenario(sub_ok)
    _project_rankings(sc_ok)
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str | None = None):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        _project_rankings(sc)
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["complete_proof"] is False and report["status"] == expected_status, (name, report)
        if target_rt is None:
            assert all(a["status"] == expected_status and a["code"] == expected_code for a in report["accounts"]), (name, report)
        else:
            by_rt = {a["runtime_id"]: a for a in report["accounts"]}
            assert by_rt[target_rt]["status"] == expected_status and by_rt[target_rt]["code"] == expected_code, (name, report)
            for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
                if other_rt != target_rt:
                    assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexamples for operator_scope.status: missing or "unverified" -> exit 77 attribution_missing.
    _run_case(
        "tp_operator_scope_status_missing",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].pop("status"),
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_operator_scope_status_unverified",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "status", "unverified",
        ),
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_operator_scope_status_empty",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "status", "",
        ),
        expected_exit=77,
        expected_code="attribution_missing",
    )
    _run_case(
        "tp_operator_scope_status_partial",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "status", "partial",
        ),
        expected_exit=77,
        expected_code="bff_surface_unavailable",
    )
    _run_case(
        "tp_operator_scope_verified_with_error_reason",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["summary"]["operator_scope"].__setitem__(
            "reason", "binding_identity_unverified",
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_scope_mismatch",
    )

    # Exact Codex counterexample: rankings[0].performance_context.snapshot_at = before.captured_at -> exit 1 mismatch.
    _run_case(
        "tp_rankings_perf_ctx_snapshot_at_before_captured",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0]["performance_context"].__setitem__(
            "snapshot_at", sc["before_captured"],
        ),
        expected_exit=1,
        expected_code="bff_trading_pulse_rankings_mismatch",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_rankings_perf_ctx_snapshot_at_missing",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0]["performance_context"].pop(
            "snapshot_at",
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "tp_rankings_perf_ctx_latest_report_at_pre_effective",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0]["performance_context"].__setitem__(
            "latest_report_at", sc["before_captured"],
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
        target_rt="rt-3b65a843",
    )


def _switch_account_currency(sc: dict, index: int, code: str) -> None:
    """Redenominate one account everywhere its before/after BFF rows declare a currency."""
    runtime_id = sc["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"][index]["runtime_id"]
    for name in ("before_snapshot", "after_snapshot"):
        rows = []
        for surface, key in (("portfolio_book", "persona_breakdown"), ("trading_pulse", "runtime_rows")):
            rows += ((sc[name].get(surface) or {}).get("data") or {}).get(key) or []
        for row in rows:
            if row.get("runtime_id") == runtime_id:
                for obj in (row, row.get("performance_context"), row.get("telemetry_summary")):
                    for field in ("currency", "pnl_currency"):
                        if obj and obj.get(field):
                            obj[field] = code
    # The unchanged before book now mixes currencies too, so its cross-account totals must be null.
    pb = sc["before_snapshot"]["portfolio_book"]["data"]
    pb.update({"totalCash": None, "currency": None, "currency_status": "mixed"})
    pb["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})


def _detach_scenario_snapshots(sc: dict) -> dict:
    sc["before_snapshot"] = json.loads(json.dumps(sc["before_snapshot"]))
    sc["after_snapshot"] = json.loads(json.dumps(sc["after_snapshot"]))
    return sc


def test_paper_ledger_replacement_continuity_verifies_all_explicit_inverse_pointers(tmp_path):
    """Covers PR #8916 round-10 finding (1): check every explicit inverse pointer across catalogs and histories."""
    mod = _load_paper_ledger_probe()

    # Positive control: cutover omits inverse pointers on rb-cc-old / rb-qh-old while rb-hy-old keeps valid pointer.
    sub_ok = tmp_path / "r10_f1_positive"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_case(name: str, mutator, *, expected_code: str = "forward_lineage_mismatch", target_rt: str = "rt-3b65a843"):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["complete_proof"] is False and report["status"] == "failed", (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == "failed" and by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample 1: after.bindings[1] (active tip rb-hy-new) points back to predecessor rb-hy-old.
    _run_case(
        "after_tip_metadata_points_back_to_predecessor",
        lambda sc: sc["after_snapshot"]["bindings"][1]["metadata"].__setitem__(
            "replacement_binding_id", "rb-hy-old",
        ),
        expected_code="forward_lineage_mismatch",
        target_rt="rt-3b65a843",
    )
    # Exact Codex counterexample 2: before.bindings[0] (before tip rb-hy-old) points across accounts to rb-cc-new.
    _run_case(
        "before_tip_metadata_points_cross_account",
        lambda sc: sc["before_snapshot"]["bindings"][0]["metadata"].__setitem__(
            "replacement_binding_id", "rb-cc-new",
        ),
        expected_code="forward_lineage_mismatch",
        target_rt="rt-3b65a843",
    )
    # History-only explicit inverse pointer contradictions (catalog left valid).
    _run_case(
        "after_history_tip_metadata_points_back",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][1]["metadata"].__setitem__(
            "replacement_binding_id", "rb-hy-old",
        ),
        expected_code="history_lineage_mismatch",
        target_rt="rt-3b65a843",
    )
    _run_case(
        "before_history_tip_metadata_points_cross_account",
        lambda sc: sc["before_snapshot"]["histories"]["rt-3b65a843"]["bindings"][0]["metadata"].__setitem__(
            "replacement_binding_id", "rb-cc-new",
        ),
        expected_code="history_lineage_mismatch",
        target_rt="rt-3b65a843",
    )
    # Catalog-only predecessor metadata wrong pointer while history omits top-level replacement_binding_id.
    _run_case(
        "after_catalog_predecessor_metadata_wrong_unrelated",
        lambda sc: (
            sc["after_snapshot"]["bindings"][0]["metadata"].__setitem__("replacement_binding_id", "rb-unrelated"),
            sc["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][0].pop("replacement_binding_id", None),
        ),
        expected_code="forward_lineage_mismatch",
        target_rt="rt-3b65a843",
    )
    # Cross-account pointer into rb-cc-new fails both source (rt-3b65a843) and target (rt-3252fa75).
    sub_cross = tmp_path / "after_catalog_predecessor_metadata_cross_account"
    sc_cross = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_cross))
    sc_cross["after_snapshot"]["bindings"][0]["metadata"]["replacement_binding_id"] = "rb-cc-new"
    sc_cross["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][0].pop("replacement_binding_id", None)
    res_cross = _run_continuity_cli(sub_cross, sc_cross)
    assert res_cross.returncode == 1, res_cross.stdout + res_cross.stderr
    by_rt_cross = {a["runtime_id"]: a for a in json.loads(res_cross.stdout)["accounts"]}
    assert by_rt_cross["rt-3b65a843"]["code"] == "forward_lineage_mismatch"
    assert by_rt_cross["rt-3252fa75"]["code"] == "forward_lineage_mismatch"
    assert by_rt_cross["rt-ad81501b"]["status"] == "passed"

    # Single-point audit() also rejects explicit inverse pointer contradictions.
    sub_sp = tmp_path / "single_point_inverse_ptr"
    sc_sp = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_sp))
    sc_sp["after_snapshot"]["bindings"][1]["metadata"]["replacement_binding_id"] = "rb-hy-old"
    with pytest.raises(ValueError, match="paper_account_forward_lineage_unverified"):
        mod.audit(sc_sp["after_snapshot"], str(sc_sp["after_root"]), ["rt-3b65a843", "rt-3252fa75", "rt-ad81501b"])


def test_paper_ledger_replacement_continuity_reconciles_pm12_source_row_count_without_item_field(tmp_path):
    """Covers PR #8916 round-10 finding (2): exact pm12 k*k source_row_count check even when item field is omitted."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    # Exact Codex counterexample: remove runtime_binding_id, keep item.source_row_count omitted, set summary & coverage to 99 -> exit 1.
    sub_cex = tmp_path / "r10_f2_codex_99_omitted_item_src"
    sc_cex = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_cex))
    pbh_cex = sc_cex["after_snapshot"]["portfolio_book_holdings"]
    pbh_cex["data"]["items"][0].pop("runtime_binding_id", None)
    assert "source_row_count" not in pbh_cex["data"]["items"][0]
    pbh_cex["data"]["summary"]["source_row_count"] = 99
    pbh_cex["data"]["summary"]["source_coverage"]["source_row_count"] = 99
    res_cex = _run_continuity_cli(sub_cex, sc_cex)
    assert res_cex.returncode == 1, res_cex.stdout + res_cex.stderr
    assert all(
        a["status"] == "failed" and a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_cex.stdout)["accounts"]
    )

    # Multi-holding book (k=2 on rt-3b65a843) with item.source_row_count omitted: 4 passes (exit 0), 2 or 99 fails (exit 1).
    def _build_multi_no_item_src(sub: Path):
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        f1_second = _continuity_fill(
            "ev-hy-2-2330", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
            symbol="2330.TWSE", quantity=10.0, price=1000.0, created_at="2026-12-02T03:00:00Z",
            ledger_fill_count=2, fee=14.25,
            position_quantity_before=0.0, position_quantity_after=10.0, position_quantity=10.0,
            cash_before=56938.73, cash_after=46924.48, ledger_cash=46924.48,
        )
        for snap_key, root_key, bind_idx in (
            ("before_snapshot", "before_root", 0),
            ("after_snapshot", "after_root", 1),
        ):
            sc[snap_key]["histories"]["rt-3b65a843"]["events"].append(dict(f1_second))
            b_hy = sc[snap_key]["bindings"][bind_idx]
            p_hy = sc[root_key] / paper_account_state_filename(b_hy)
            if p_hy.exists():
                p_hy.unlink()
            l_hy, _ = _write_continuity_ledger(
                sc[root_key], b_hy, sc[snap_key]["bindings"], sc[snap_key]["histories"]["rt-3b65a843"],
            )
            accounts = []
            for idx, rid in enumerate(("rt-3b65a843", "rt-3252fa75", "rt-ad81501b")):
                b_obj = sc[snap_key]["bindings"][idx if snap_key == "before_snapshot" else (idx * 2 + 1)]
                l_obj = l_hy if rid == "rt-3b65a843" else json.loads(
                    (sc[root_key] / paper_account_state_filename(b_obj)).read_text(encoding="utf-8"),
                )
                accounts.append({"binding": b_obj, "ledger": l_obj})
            bff = _build_bff_bundle(accounts, snapshot_at=sc[snap_key]["captured_at"])
            for k, v in bff.items():
                sc[snap_key][k] = v
        return _detach_scenario_snapshots(sc)

    sub_multi_ok = tmp_path / "r10_f2_multi_k2_ok"
    sc_multi_ok = _build_multi_no_item_src(sub_multi_ok)
    assert sc_multi_ok["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_row_count"] == 4
    res_multi_ok = _run_continuity_cli(sub_multi_ok, sc_multi_ok)
    assert res_multi_ok.returncode == 0, res_multi_ok.stdout + res_multi_ok.stderr
    assert json.loads(res_multi_ok.stdout)["complete_proof"] is True

    sub_multi_bad = tmp_path / "r10_f2_multi_k2_bad_2"
    sc_multi_bad = _build_multi_no_item_src(sub_multi_bad)
    sc_multi_bad["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_row_count"] = 2
    sc_multi_bad["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_coverage"]["source_row_count"] = 2
    res_multi_bad = _run_continuity_cli(sub_multi_bad, sc_multi_bad)
    assert res_multi_bad.returncode == 1, res_multi_bad.stdout + res_multi_bad.stderr
    assert all(
        a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_multi_bad.stdout)["accounts"]
    )

    # Empty/flat book: summary source_row_count == 0 passes (exit 0), 1 fails (exit 1).
    def _build_all_flat_scenario(sub: Path):
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub, zero_fill_flat=True))
        for snap_key, root_key, bind_idx in (
            ("before_snapshot", "before_root", 0),
            ("after_snapshot", "after_root", 1),
        ):
            sc[snap_key]["histories"]["rt-3b65a843"]["events"] = []
            hy_snaps = {
                "rb-hy-old": _zero_fill_pnl_snapshot(
                    "ev-hy-snap-old",
                    binding_id="rb-hy-old",
                    runtime_id="rt-3b65a843",
                    pool_id="pool-hy",
                    created_at="2026-12-08T09:00:00Z",
                ),
            }
            if snap_key == "after_snapshot":
                hy_snaps["rb-hy-new"] = _zero_fill_pnl_snapshot(
                    "ev-hy-snap-new",
                    binding_id="rb-hy-new",
                    runtime_id="rt-3b65a843",
                    pool_id="pool-hy",
                    created_at="2026-12-09T10:00:01Z",
                )
            sc[snap_key]["histories"]["rt-3b65a843"]["pnl_snapshots"] = hy_snaps
            b_hy = sc[snap_key]["bindings"][bind_idx]
            p_hy = sc[root_key] / paper_account_state_filename(b_hy)
            if p_hy.exists():
                p_hy.unlink()
            l_hy, _ = _write_continuity_ledger(
                sc[root_key], b_hy, sc[snap_key]["bindings"], sc[snap_key]["histories"]["rt-3b65a843"],
            )
            accounts = []
            for idx, rid in enumerate(("rt-3b65a843", "rt-3252fa75", "rt-ad81501b")):
                b_obj = sc[snap_key]["bindings"][idx if snap_key == "before_snapshot" else (idx * 2 + 1)]
                l_obj = l_hy if rid == "rt-3b65a843" else json.loads(
                    (sc[root_key] / paper_account_state_filename(b_obj)).read_text(encoding="utf-8"),
                )
                accounts.append({"binding": b_obj, "ledger": l_obj})
            bff = _build_bff_bundle(accounts, snapshot_at=sc[snap_key]["captured_at"])
            for k, v in bff.items():
                sc[snap_key][k] = v
        return _detach_scenario_snapshots(sc)

    sub_flat_ok = tmp_path / "r10_f2_all_flat_0_ok"
    sc_flat_ok = _build_all_flat_scenario(sub_flat_ok)
    assert sc_flat_ok["after_snapshot"]["portfolio_book_holdings"]["data"]["items"] == []
    assert sc_flat_ok["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_row_count"] == 0
    res_flat_ok = _run_continuity_cli(sub_flat_ok, sc_flat_ok)
    assert res_flat_ok.returncode == 0, res_flat_ok.stdout + res_flat_ok.stderr
    assert json.loads(res_flat_ok.stdout)["complete_proof"] is True

    sub_flat_bad = tmp_path / "r10_f2_all_flat_1_bad"
    sc_flat_bad = _build_all_flat_scenario(sub_flat_bad)
    sc_flat_bad["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_row_count"] = 1
    sc_flat_bad["after_snapshot"]["portfolio_book_holdings"]["data"]["summary"]["source_coverage"]["source_row_count"] = 1
    res_flat_bad = _run_continuity_cli(sub_flat_bad, sc_flat_bad)
    assert res_flat_bad.returncode == 1, res_flat_bad.stdout + res_flat_bad.stderr
    assert all(
        a["code"] == "bff_portfolio_book_holdings_mismatch"
        for a in json.loads(res_flat_bad.stdout)["accounts"]
    )

    # Unattributed holding omitting source_row_count -> exit 77 attribution_missing.
    sub_unattr_77 = tmp_path / "r10_f2_unattr_omitted_77"
    sc_unattr_77 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_unattr_77))
    pbh_u = sc_unattr_77["after_snapshot"]["portfolio_book_holdings"]
    pbh_u["data"]["items"].append({
        "holding_id": ":2330.TWSE",
        "symbol": "2330.TWSE",
        "quantity": 10.0,
        "deployment_stage": "paper",
        "positions_status": "available",
        "source_status": "ok",
        "telemetry_available": True,
    })
    pbh_u["page_info"]["total"] = 2
    pbh_u["data"]["summary"]["holding_count"] = 2
    pbh_u["data"]["summary"]["source_row_count"] = 4
    pbh_u["data"]["summary"]["source_coverage"]["source_row_count"] = 4
    res_u77 = _run_continuity_cli(sub_unattr_77, sc_unattr_77)
    assert res_u77.returncode == 77, res_u77.stdout + res_u77.stderr
    assert all(
        a["status"] == "unverifiable" and a["code"] == "attribution_missing"
        for a in json.loads(res_u77.stdout)["accounts"]
    )


def test_paper_ledger_replacement_continuity_verifies_tp_last_updated_at_independently(tmp_path):
    """Covers PR #8916 round-10 finding (3): validate trading_pulse last_updated_at against sources, fills, and snapshot."""
    def _attach_rankings(sc: dict, *, last_updated_at: str):
        tp_data = sc["after_snapshot"]["trading_pulse"]["data"]
        rankings = []
        for r in tp_data["runtime_rows"]:
            r["last_updated_at"] = last_updated_at
            tel = r.get("telemetry_summary") if isinstance(r.get("telemetry_summary"), dict) else {}
            metrics = tel.get("metrics") if isinstance(tel.get("metrics"), dict) else {}
            rankings.append({
                "runtime_id": r["runtime_id"],
                "runtime_binding_id": r["runtime_binding_id"],
                "tenant_id": r["tenant_id"],
                "capital_pool_id": r["capital_pool_id"],
                "persona_id": r["persona_id"],
                "deployment_stage": r["deployment_stage"],
                "status": r["status"],
                "initial_cash": r["initial_cash"],
                "cash": r["cash"],
                "fill_count": r["fill_count"],
                "total_trades": metrics.get("total_trades"),
                "last_fill_at": (r.get("performance_context") or {}).get("last_fill_at"),
                "as_of": r["as_of"],
                "last_updated_at": last_updated_at,
                "performance_context": dict(r["performance_context"]),
            })
        tp_data["rankings"] = rankings

    # Positive control: last_updated_at matches after_captured (2026-12-10T10:00:00Z) -> exit 0.
    sub_ok = tmp_path / "r10_f3_positive"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    _attach_rankings(sc_ok, last_updated_at=sc_ok["after_captured"])
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        _attach_rankings(sc, last_updated_at=sc["after_captured"])
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["complete_proof"] is False and report["status"] == expected_status, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == expected_status and by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample: set BOTH rt-ad81501b runtime_rows[2] and rankings[2] last_updated_at to 2026-12-09T11:00:00Z.
    _run_case(
        "qh_row_and_ranking_stale_2026_12_09T11",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2].__setitem__(
                "last_updated_at", "2026-12-09T11:00:00Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][2].__setitem__(
                "last_updated_at", "2026-12-09T11:00:00Z",
            ),
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
        target_rt="rt-ad81501b",
    )
    # Even without rankings, stale row.last_updated_at < fill/collected_at fails closed -> exit 1.
    _run_case(
        "qh_row_only_stale_without_rankings",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"].pop("rankings", None),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2].__setitem__(
                "last_updated_at", "2026-12-09T11:00:00Z",
            ),
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
        target_rt="rt-ad81501b",
    )
    # rt-3b65a843 (no post-retirement fill) with last_updated_at earlier than telemetry collected_at -> exit 1.
    _run_case(
        "hy_row_and_ranking_earlier_than_telemetry_collected_at",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__(
                "last_updated_at", "2026-12-09T11:00:00Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][0].__setitem__(
                "last_updated_at", "2026-12-09T11:00:00Z",
            ),
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
        target_rt="rt-3b65a843",
    )
    # Future last_updated_at beyond tp_snap_at -> exit 77 bff_snapshot_time_unaligned.
    _run_case(
        "qh_row_and_ranking_future_after_snapshot",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2].__setitem__(
                "last_updated_at", "2026-12-10T12:00:00Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["rankings"][2].__setitem__(
                "last_updated_at", "2026-12-10T12:00:00Z",
            ),
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
        target_rt="rt-ad81501b",
    )


def test_paper_ledger_replacement_continuity_rejects_unfunded_and_submitted_to_broker_conflicts(tmp_path):
    """Covers PR #8916 round-10 finding (4): unfunded history conflicts and last_fill submitted_to_broker parity."""
    mod = _load_paper_ledger_probe()

    # Exact Codex counterexample 1: after.histories["rt-3b65a843"].unfunded = True with fills & initial_cash -> exit 1.
    sub_unf_after = tmp_path / "r10_f4_after_unfunded_conflict"
    sc_unf_after = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_unf_after))
    sc_unf_after["after_snapshot"]["histories"]["rt-3b65a843"]["unfunded"] = True
    res_unf_after = _run_continuity_cli(sub_unf_after, sc_unf_after)
    assert res_unf_after.returncode == 1, res_unf_after.stdout + res_unf_after.stderr
    by_rt_ua = {a["runtime_id"]: a for a in json.loads(res_unf_after.stdout)["accounts"]}
    assert by_rt_ua["rt-3b65a843"]["status"] == "failed" and by_rt_ua["rt-3b65a843"]["code"] == "history_unfunded_conflict"
    assert by_rt_ua["rt-3252fa75"]["status"] == "passed" and by_rt_ua["rt-ad81501b"]["status"] == "passed"

    # Before history unfunded=True with fills & initial_cash -> exit 1 history_unfunded_conflict.
    sub_unf_before = tmp_path / "r10_f4_before_unfunded_conflict"
    sc_unf_before = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_unf_before))
    sc_unf_before["before_snapshot"]["histories"]["rt-3b65a843"]["unfunded"] = True
    res_unf_before = _run_continuity_cli(sub_unf_before, sc_unf_before)
    assert res_unf_before.returncode == 1, res_unf_before.stdout + res_unf_before.stderr
    by_rt_ub = {a["runtime_id"]: a for a in json.loads(res_unf_before.stdout)["accounts"]}
    assert by_rt_ub["rt-3b65a843"]["code"] == "history_unfunded_conflict"

    # Replaced multi-binding zero-fill account cannot claim unfunded=True even with initial_cash=None -> exit 1 (not 77).
    sub_unf_zero = tmp_path / "r10_f4_replaced_zero_fill_unfunded"
    sc_unf_zero = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_unf_zero, zero_fill_flat=True))
    sc_unf_zero["after_snapshot"]["histories"]["rt-3252fa75"]["unfunded"] = True
    sc_unf_zero["after_snapshot"]["histories"]["rt-3252fa75"]["initial_cash"] = None
    res_unf_zero = _run_continuity_cli(sub_unf_zero, sc_unf_zero)
    assert res_unf_zero.returncode == 1, res_unf_zero.stdout + res_unf_zero.stderr
    by_rt_uz = {a["runtime_id"]: a for a in json.loads(res_unf_zero.stdout)["accounts"]}
    assert by_rt_uz["rt-3252fa75"]["code"] == "history_unfunded_conflict"

    # Single-point audit() also rejects unfunded=True on funded/fill history.
    with pytest.raises(ValueError, match="paper_account_unfunded_history_conflict"):
        mod.audit(
            sc_unf_after["after_snapshot"],
            str(sc_unf_after["after_root"]),
            ["rt-3b65a843", "rt-3252fa75", "rt-ad81501b"],
        )

    # Exact Codex counterexample 2: rt-ad81501b last fill metrics.submitted_to_broker=False vs row.last_fill.submitted_to_broker=True -> exit 1.
    sub_sb_bad = tmp_path / "r10_f4_submitted_to_broker_conflict"
    sc_sb_bad = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_sb_bad))
    sc_sb_bad["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metrics"]["submitted_to_broker"] = False
    sc_sb_bad["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["last_fill"]["submitted_to_broker"] = True
    res_sb_bad = _run_continuity_cli(sub_sb_bad, sc_sb_bad)
    assert res_sb_bad.returncode == 1, res_sb_bad.stdout + res_sb_bad.stderr
    by_rt_sb = {a["runtime_id"]: a for a in json.loads(res_sb_bad.stdout)["accounts"]}
    assert by_rt_sb["rt-ad81501b"]["status"] == "failed" and by_rt_sb["rt-ad81501b"]["code"] == "bff_last_fill_mismatch"
    assert by_rt_sb["rt-3b65a843"]["status"] == "passed" and by_rt_sb["rt-3252fa75"]["status"] == "passed"

    # Reverse conflict: paper sandbox fill submitted_to_broker=True vs BFF last_fill submitted_to_broker=False -> exit 1.
    sub_sb_rev = tmp_path / "r10_f4_submitted_to_broker_reverse_conflict"
    sc_sb_rev = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_sb_rev))
    sc_sb_rev["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metrics"]["submitted_to_broker"] = True
    sc_sb_rev["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["last_fill"]["submitted_to_broker"] = False
    res_sb_rev = _run_continuity_cli(sub_sb_rev, sc_sb_rev)
    assert res_sb_rev.returncode == 1, res_sb_rev.stdout + res_sb_rev.stderr
    by_rt_sr = {a["runtime_id"]: a for a in json.loads(res_sb_rev.stdout)["accounts"]}
    assert by_rt_sr["rt-ad81501b"]["code"] == "bff_last_fill_mismatch"

    # Positive paper sandbox control: metrics.submitted_to_broker=True matches row.last_fill and telemetry_summary.last_fill -> exit 0.
    sub_sb_ok = tmp_path / "r10_f4_paper_sandbox_positive"
    sc_sb_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_sb_ok))
    sc_sb_ok["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metrics"]["submitted_to_broker"] = True
    sc_sb_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["last_fill"]["submitted_to_broker"] = True
    sc_sb_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["telemetry_summary"]["last_fill"] = {
        "at": sc_sb_ok["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["created_at"],
        "submitted_to_broker": True,
    }
    res_sb_ok = _run_continuity_cli(sub_sb_ok, sc_sb_ok)
    assert res_sb_ok.returncode == 0, res_sb_ok.stdout + res_sb_ok.stderr
    assert json.loads(res_sb_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_catalog_id_reuse_and_active_tip_parent_claim(tmp_path):
    """Covers PR #8916 round-11 finding (1): full-catalog unique binding IDs and active-tip replacement_parent_binding_id conflicts."""
    mod = _load_paper_ledger_probe()

    # Counterexample 1A: before.bindings contains retired rb-hy-new (rt-3b65a843, pool-other, 11/01..11/03); after reuses rb-hy-new for pool-hy.
    sub_reuse = tmp_path / "r11_f1_catalog_id_reuse"
    sc_reuse = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_reuse))
    sc_reuse["before_snapshot"]["bindings"].append(
        _continuity_binding(
            "rb-hy-new",
            runtime_id="rt-3b65a843",
            pool_id="pool-other",
            persona_id="persona-hy",
            status="retired",
            effective_at="2026-11-01T00:00:00Z",
            retired_at="2026-11-03T00:00:00Z",
        )
    )
    res_reuse = _run_continuity_cli(sub_reuse, sc_reuse)
    assert res_reuse.returncode == 1, res_reuse.stdout + res_reuse.stderr
    rep_reuse = json.loads(res_reuse.stdout)
    assert rep_reuse["status"] == "failed" and rep_reuse["complete_proof"] is False
    by_rt_reuse = {a["runtime_id"]: a for a in rep_reuse["accounts"]}
    assert by_rt_reuse["rt-3b65a843"]["status"] == "failed" and by_rt_reuse["rt-3b65a843"]["code"] == "forward_lineage_mismatch"
    assert by_rt_reuse["rt-3252fa75"]["status"] == "passed" and by_rt_reuse["rt-ad81501b"]["status"] == "passed"

    # Counterexample 1B: after.bindings adds retired rb-other (rt-other, pool-other) claiming active/paused rb-hy-new as forward parent.
    sub_claim = tmp_path / "r11_f1_active_tip_parent_claim"
    sc_claim = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_claim))
    sc_claim["after_snapshot"]["bindings"].append(
        _continuity_binding(
            "rb-other",
            runtime_id="rt-other",
            pool_id="pool-other",
            persona_id="persona-other",
            status="retired",
            effective_at="2026-12-09T11:00:00Z",
            retired_at="2026-12-09T12:00:00Z",
            parent_id="rb-hy-new",
            replacement_kind="forward",
        )
    )
    res_claim = _run_continuity_cli(sub_claim, sc_claim)
    assert res_claim.returncode == 1, res_claim.stdout + res_claim.stderr
    rep_claim = json.loads(res_claim.stdout)
    assert rep_claim["status"] == "failed" and rep_claim["complete_proof"] is False
    by_rt_claim = {a["runtime_id"]: a for a in rep_claim["accounts"]}
    assert by_rt_claim["rt-3b65a843"]["status"] == "failed" and by_rt_claim["rt-3b65a843"]["code"] == "forward_lineage_mismatch"
    assert by_rt_claim["rt-3252fa75"]["status"] == "passed" and by_rt_claim["rt-ad81501b"]["status"] == "passed"

    # Single-point audit() also rejects Counterexample 1B.
    with pytest.raises(ValueError, match="paper_account_forward_lineage_unverified"):
        mod.audit(
            sc_claim["after_snapshot"],
            str(sc_claim["after_root"]),
            ["rt-3b65a843", "rt-3252fa75", "rt-ad81501b"],
        )

    # Positive control: omit inverse replacement_binding_id on rb-hy-old and add unrelated retired rb-unrelated (11/01..11/03) in both catalogs -> exit 0.
    sub_ok = tmp_path / "r11_f1_positive_omitted_inverse_and_unrelated_retired"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    sc_ok["after_snapshot"]["bindings"][0].pop("replacement_binding_id", None)
    unrelated_retired = _continuity_binding(
        "rb-unrelated",
        runtime_id="rt-3b65a843",
        pool_id="pool-other",
        persona_id="persona-hy",
        status="retired",
        effective_at="2026-11-01T00:00:00Z",
        retired_at="2026-11-03T00:00:00Z",
    )
    sc_ok["before_snapshot"]["bindings"].append(dict(unrelated_retired))
    sc_ok["after_snapshot"]["bindings"].append(dict(unrelated_retired))
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_unaligned_heartbeat_and_age_threshold_staleness(tmp_path):
    """Covers PR #8916 round-11 finding (2): telemetry last_heartbeat_at alignment even when last_updated_at is null, and staleness age>threshold."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str = "rt-3b65a843"):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["complete_proof"] is False and report["status"] == expected_status, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == expected_status and by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Counterexample 2A-1: last_heartbeat_at 1s after snapshot + matching derived last_updated_at -> exit 77.
    _run_case(
        "hb_1s_after_with_derived_last_updated_at",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
                "last_heartbeat_at", "2026-12-10T10:00:01Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__(
                "last_updated_at", "2026-12-10T10:00:01Z",
            ),
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )

    # Counterexample 2A-2: last_heartbeat_at 1s after snapshot with last_updated_at=None (and omitted) -> exit 77.
    _run_case(
        "hb_1s_after_with_null_last_updated_at",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
                "last_heartbeat_at", "2026-12-10T10:00:01Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__(
                "last_updated_at", None,
            ),
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )
    _run_case(
        "hb_1s_after_with_omitted_last_updated_at",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "last_heartbeat_at", "2026-12-10T10:00:01Z",
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )

    # Contradiction separation 2A-3: last_updated_at earlier than last_heartbeat_at -> exit 1; pre-effective_at heartbeat with null last_updated_at -> exit 1.
    _run_case(
        "hb_1s_after_contradicts_earlier_last_updated_at",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
                "last_heartbeat_at", "2026-12-10T10:00:01Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__(
                "last_updated_at", "2026-12-10T10:00:00Z",
            ),
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )
    _run_case(
        "hb_pre_effective_with_null_last_updated_at",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
                "last_heartbeat_at", "2026-12-08T10:00:00Z",
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0].__setitem__(
                "last_updated_at", None,
            ),
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )

    # Counterexample 2B-1 & 2B-2: staleness {age_seconds: 301, threshold_seconds: 300} -> exit 77 bff_surface_unavailable.
    _run_case(
        "staleness_age_gt_threshold_both",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
                "staleness", {"age_seconds": 301, "threshold_seconds": 300},
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"].__setitem__(
                "staleness", {"age_seconds": 301, "threshold_seconds": 300},
            ),
        ),
        expected_exit=77,
        expected_code="bff_surface_unavailable",
    )
    _run_case(
        "staleness_age_gt_threshold_perf_ctx_only",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"].__setitem__(
            "staleness", {"age_seconds": 301, "threshold_seconds": 300},
        ),
        expected_exit=77,
        expected_code="bff_surface_unavailable",
    )

    # Contradiction separation 2B-3: is_stale=False contradicts age_seconds=301 > threshold_seconds=300 -> exit 1.
    _run_case(
        "staleness_is_stale_false_contradicts_age_gt_threshold",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "staleness", {"is_stale": False, "age_seconds": 301, "threshold_seconds": 300},
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )

    # Positive control: last_heartbeat_at == snapshot_at, last_updated_at=None, age_seconds == threshold_seconds (300 == 300) -> exit 0.
    sub_ok = tmp_path / "r11_f2_positive"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    row0_ok = sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]
    row0_ok["last_updated_at"] = None
    row0_ok["telemetry_summary"]["last_heartbeat_at"] = sc_ok["after_captured"]
    row0_ok["telemetry_summary"]["staleness"] = {"age_seconds": 300, "threshold_seconds": 300}
    row0_ok["performance_context"]["staleness"] = {"age_seconds": 300, "threshold_seconds": 300}
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_tp_position_attribution_conflicts(tmp_path):
    """Covers PR #8916 round-11 finding (3): reject explicit attribution conflicts on trading_pulse positions while keeping omitted fields valid."""
    def _run_conflict(name: str, mutator):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["status"] == "failed" and by_rt["rt-3b65a843"]["code"] == "bff_attribution_mismatch", (name, report)
        assert by_rt["rt-3252fa75"]["status"] == "passed" and by_rt["rt-ad81501b"]["status"] == "passed", (name, report)

    bad_attrs = {
        "tenant_id": "another",
        "runtime_binding_id": "rb-cc-new",
        "deployment_stage": "live",
    }
    # Counterexample 3A: both positions[0] and telemetry_summary.positions[0] carry conflicting attribution.
    _run_conflict(
        "both_row_and_telemetry_positions_conflict",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].update(bad_attrs),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"]["positions"][0].update(bad_attrs),
        ),
    )
    # Individual conflicts on positions[0] alone and telemetry_summary.positions[0] alone.
    _run_conflict(
        "row_position_only_conflict",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].update(bad_attrs),
    )
    _run_conflict(
        "telemetry_position_only_conflict",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"]["positions"][0].update(bad_attrs),
    )

    # Positive control: explicit matching attribution passes (and default omitted fields pass).
    sub_ok = tmp_path / "r11_f3_positive_explicit_attrs"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    good_attrs = {
        "tenant_id": "tenant-dev",
        "runtime_binding_id": "rb-hy-new",
        "deployment_stage": "paper",
    }
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].update(good_attrs)
    sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"]["positions"][0].update(good_attrs)
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_holdings_counts_exceeding_runtime_filter(tmp_path):
    """Covers PR #8916 round-11 finding (4): holdings runtime_count/telemetry_runtime_count cannot exceed explicit meta.filters.runtime_id."""
    def _set_filtered_counts(sc: dict, *, filter_key: str, filter_val: str, count: int):
        pbh = sc["after_snapshot"]["portfolio_book_holdings"]
        pbh["meta"]["filters"] = {filter_key: filter_val}
        pbh["data"]["summary"]["runtime_count"] = count
        pbh["data"]["summary"]["telemetry_runtime_count"] = count
        pbh["data"]["summary"]["source_coverage"]["runtime_count"] = count
        pbh["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = count

    # Counterexample 4A: 3-ID CSV runtime_id filter with runtime_count=telemetry_runtime_count=4 -> exit 1.
    for case_name, fkey, fval in (
        ("csv_runtime_id_exceeds_3_with_4", "runtime_id", "rt-3b65a843,rt-3252fa75,rt-ad81501b"),
        ("camel_runtimeId_exceeds_3_with_4", "runtimeId", "rt-3b65a843,rt-3252fa75,rt-ad81501b"),
        ("duplicate_csv_runtime_id_exceeds_3_distinct_with_4", "runtime_id", "rt-3b65a843,rt-3b65a843,rt-3252fa75,rt-ad81501b"),
    ):
        sub = tmp_path / case_name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        _set_filtered_counts(sc, filter_key=fkey, filter_val=fval, count=4)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (case_name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (case_name, report)
        assert all(
            a["status"] == "failed" and a["code"] == "bff_portfolio_book_holdings_mismatch"
            for a in report["accounts"]
        ), (case_name, report)

    # Positive control 1: 3-ID CSV filter with runtime_count=telemetry_runtime_count=3 -> exit 0.
    sub_ok3 = tmp_path / "r11_f4_positive_filtered_3"
    sc_ok3 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok3))
    _set_filtered_counts(sc_ok3, filter_key="runtime_id", filter_val="rt-3b65a843,rt-3252fa75,rt-ad81501b", count=3)
    res_ok3 = _run_continuity_cli(sub_ok3, sc_ok3)
    assert res_ok3.returncode == 0, res_ok3.stdout + res_ok3.stderr
    assert json.loads(res_ok3.stdout)["complete_proof"] is True

    # Positive control 2: unfiltered (filters={}) with runtime_count=telemetry_runtime_count=4 -> exit 0.
    sub_ok4 = tmp_path / "r11_f4_positive_unfiltered_4"
    sc_ok4 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok4))
    pbh_ok4 = sc_ok4["after_snapshot"]["portfolio_book_holdings"]
    pbh_ok4["meta"]["filters"] = {}
    pbh_ok4["data"]["summary"]["runtime_count"] = 4
    pbh_ok4["data"]["summary"]["telemetry_runtime_count"] = 4
    pbh_ok4["data"]["summary"]["source_coverage"]["runtime_count"] = 4
    pbh_ok4["data"]["summary"]["source_coverage"]["telemetry_runtime_count"] = 4
    res_ok4 = _run_continuity_cli(sub_ok4, sc_ok4)
    assert res_ok4.returncode == 0, res_ok4.stdout + res_ok4.stderr
    assert json.loads(res_ok4.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_cash_share_instrument_id_and_side_conflicts(tmp_path):
    """Covers PR #8916 round-12 finding (1): cash-share instrument_id vs symbol conflicts and position side contradictions."""
    from services.telemetry.ingest_svc import CanonicalFillHistoryReader

    mod = _load_paper_ledger_probe()

    def _run_fail(name: str, mutator, *, target_rt: str, expected_code: str):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == "failed" and by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample 1A: rt-ad81501b 2nd fill symbol=2330.TWSE with metadata.instrument_id='eq:0050',
    # rebuilt with CanonicalFillHistoryReader, and BFF row/telemetry_summary.last_fill also reporting eq:0050 -> exit 1.
    def _mutate_fill_and_bff_eq0050(sc: dict):
        qh_hist = sc["after_snapshot"]["histories"]["rt-ad81501b"]
        qh_hist["events"][1]["metadata"]["instrument_id"] = "eq:0050"

        class _Source:
            def paper_account_snapshot(self, binding_ids, tenant_id):
                return {"complete": True, "events": [dict(e) for e in qh_hist["events"]]}

        rebuilt = CanonicalFillHistoryReader(None, _Source()).complete_paper_account_history(
            qh_hist["bindings"][-1], sc["after_snapshot"]["bindings"],
        )
        assert rebuilt["complete"] is True
        sc["after_snapshot"]["histories"]["rt-ad81501b"] = rebuilt
        row_qh = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
        last_fill_payload = {
            "at": qh_hist["events"][1]["created_at"],
            "symbol": "2330.TWSE",
            "instrument_id": "eq:0050",
            "quantity": -10.0,
            "fill_price": 1050.0,
            "action": "sell",
        }
        row_qh["last_fill"] = dict(last_fill_payload)
        row_qh["telemetry_summary"]["last_fill"] = dict(last_fill_payload)

    _run_fail(
        "qh_fill_and_bff_instrument_id_eq0050_conflict",
        _mutate_fill_and_bff_eq0050,
        target_rt="rt-ad81501b",
        expected_code="fill_booked_state_mismatch",
    )

    # Single-point audit() also rejects cash-share fill instrument_id conflict.
    sub_sp = tmp_path / "r12_f1_single_point_eq0050"
    sc_sp = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_sp))
    sc_sp["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"]["instrument_id"] = "eq:0050"
    with pytest.raises(ValueError, match="paper_account_probe_fill_instrument_mismatch"):
        mod.audit(sc_sp["after_snapshot"], str(sc_sp["after_root"]), ["rt-3b65a843", "rt-3252fa75", "rt-ad81501b"])

    # BFF last_fill alone reporting symbol=2330.TWSE + instrument_id=eq:0050 while fill omits instrument_id -> exit 1.
    _run_fail(
        "qh_bff_last_fill_only_eq0050_conflict",
        lambda sc: (
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2].__setitem__(
                "last_fill",
                {
                    "at": sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["created_at"],
                    "symbol": "2330.TWSE",
                    "instrument_id": "eq:0050",
                },
            ),
            sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]["telemetry_summary"].__setitem__(
                "last_fill",
                {
                    "at": sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["created_at"],
                    "symbol": "2330.TWSE",
                    "instrument_id": "eq:0050",
                },
            ),
        ),
        target_rt="rt-ad81501b",
        expected_code="bff_last_fill_mismatch",
    )

    # Positive controls: legal cash-share aliases ('eq:2330', '2330.TW', '2330', '2330.TWSE') pass exit 0.
    for alias in ("eq:2330", "2330.TW", "2330", "2330.TWSE"):
        sub_ok = tmp_path / f"r12_f1_alias_{alias.replace(':', '_')}"
        sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
        sc_ok["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"]["instrument_id"] = alias
        row_ok = sc_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
        lf_ok = {
            "at": sc_ok["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["created_at"],
            "symbol": "2330.TWSE",
            "instrument_id": alias,
            "quantity": -10.0,
            "fill_price": 1050.0,
            "action": "sell",
        }
        row_ok["last_fill"] = dict(lf_ok)
        row_ok["telemetry_summary"]["last_fill"] = dict(lf_ok)
        res_ok = _run_continuity_cli(sub_ok, sc_ok)
        assert res_ok.returncode == 0, (alias, res_ok.stdout, res_ok.stderr)
        assert json.loads(res_ok.stdout)["complete_proof"] is True

    # Exact Codex counterexample 1B: PM12 items[0] quantity=215 with side='flat' (plus 'short'/'unknown' and TP positions) -> exit 1.
    for bad_side in ("flat", "short", "unknown"):
        _run_fail(
            f"pbh_item_side_{bad_side}_contradicts_215",
            lambda sc, s=bad_side: sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0].__setitem__("side", s),
            target_rt="rt-3b65a843",
            expected_code="bff_portfolio_book_holdings_mismatch",
        )
    _run_fail(
        "tp_position_side_flat_contradicts_215",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0].__setitem__("side", "flat"),
        target_rt="rt-3b65a843",
        expected_code="bff_trading_pulse_positions_mismatch",
    )

    # Positive control: PM12 items[0] and TP positions[0] with side='long' -> exit 0.
    sub_side_ok = tmp_path / "r12_f1_side_long_ok"
    sc_side_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_side_ok))
    sc_side_ok["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0]["side"] = "long"
    sc_side_ok["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["positions"][0]["side"] = "long"
    res_side_ok = _run_continuity_cli(sub_side_ok, sc_side_ok)
    assert res_side_ok.returncode == 0, res_side_ok.stdout + res_side_ok.stderr
    assert json.loads(res_side_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_mixed_currency_numeric_total_cash(tmp_path):
    """Covers PR #8916 round-12 finding (2): reject numeric totalCash/summary.total_cash on mixed-currency portfolio_book."""
    from services.control_plane.bff.management_read_models.trading_performance import (
        compute_trading_portfolio_totals,
    )

    # Confirm real compute_trading_portfolio_totals returns null totals & mixed_currency_without_fx on USD/TWD rows.
    sub_real = tmp_path / "r12_f2_real_compute"
    sc_real = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_real))
    pb_rows_real = [dict(r) for r in sc_real["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]]
    pb_rows_real[1]["currency"] = "USD"
    computed = compute_trading_portfolio_totals(pb_rows_real)
    assert computed["totalCash"] is None
    assert computed["currency"] is None
    assert computed["currency_status"] == "mixed"
    assert computed["unavailable_reasons"]["totalCash"] == "mixed_currency_without_fx"

    def _run_fail(name: str, mutator):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        pb_data = sc["after_snapshot"]["portfolio_book"]["data"]
        pb_data["currency"] = None
        pb_data["currency_status"] = "mixed"
        pb_data["summary"].update({"currency": None, "pnl_currency": None})
        _switch_account_currency(sc, 1, "USD")
        mutator(pb_data)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        assert all(
            a["status"] == "failed" and a["code"] == "bff_portfolio_book_total_cash_mismatch"
            for a in report["accounts"]
        ), (name, report)

    # Exact Codex counterexamples: mixed USD/TWD + currency=None with data.totalCash=0.0 & summary.total_cash=0.0,
    # both without and with unavailable_reasons.totalCash=mixed_currency_without_fx -> exit 1.
    _run_fail(
        "mixed_currency_both_zero_without_reasons",
        lambda pb_data: (
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
        ),
    )
    _run_fail(
        "mixed_currency_both_zero_with_unavailable_reason",
        lambda pb_data: (
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
            pb_data.__setitem__("unavailable_reasons", {"totalCash": "mixed_currency_without_fx"}),
        ),
    )
    _run_fail(
        "mixed_currency_both_zero_omitted_currency_status",
        lambda pb_data: (
            pb_data.pop("currency_status", None),
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
        ),
    )

    # Positive control: legal null totalCash & summary.total_cash with unavailable_reasons -> exit 0.
    sub_ok = tmp_path / "r12_f2_mixed_null_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    pb_ok = sc_ok["after_snapshot"]["portfolio_book"]["data"]
    pb_ok["currency"] = None
    pb_ok["currency_status"] = "mixed"
    pb_ok["totalCash"] = None
    pb_ok["unavailable_reasons"] = {"totalCash": "mixed_currency_without_fx", "currency": "mixed_currency_without_fx"}
    pb_ok["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})
    _switch_account_currency(sc_ok, 1, "USD")
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_requires_recorded_funding_on_zero_fill_accounts(tmp_path):
    """Covers PR #8916 round-12 finding (3): zero-fill account without recorded funding source exits 77, valid snapshot passes."""
    from services.telemetry.ingest_svc import CanonicalFillHistoryReader

    # Exact Codex counterexample: zero_fill_flat rt-3252fa75 with all pnl_snapshots deleted in both before & after -> exit 77.
    def _run_unverifiable(name: str, mutator, *, expected_code: str):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub, zero_fill_flat=True))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 77, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "unverifiable" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3252fa75"] == {
            "runtime_id": "rt-3252fa75",
            "status": "unverifiable",
            "code": expected_code,
        }, (name, report)
        assert by_rt["rt-3b65a843"]["status"] == "passed"
        assert by_rt["rt-ad81501b"]["status"] == "passed"

    _run_unverifiable(
        "zero_fill_both_exports_drop_pnl_snapshots",
        lambda sc: (
            sc["before_snapshot"]["histories"]["rt-3252fa75"].pop("pnl_snapshots", None),
            sc["after_snapshot"]["histories"]["rt-3252fa75"].pop("pnl_snapshots", None),
        ),
        expected_code="recorded_starting_cash_unavailable",
    )
    _run_unverifiable(
        "zero_fill_after_export_drops_pnl_snapshots",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"].pop("pnl_snapshots", None),
        expected_code="recorded_starting_cash_unavailable",
    )
    _run_unverifiable(
        "zero_fill_before_export_drops_pnl_snapshots",
        lambda sc: sc["before_snapshot"]["histories"]["rt-3252fa75"].pop("pnl_snapshots", None),
        expected_code="recorded_starting_cash_unavailable",
    )

    # Real CanonicalFillHistoryReader empty-source outputs (before unfunded, after recorded_starting_cash_unavailable) -> exit 77.
    class _EmptySource:
        def paper_account_snapshot(self, binding_ids, tenant_id):
            return {"complete": True, "events": []}

    def _run_real_reader_empty(sc: dict):
        reader = CanonicalFillHistoryReader(None, _EmptySource())
        before_cc = reader.complete_paper_account_history(
            sc["before_snapshot"]["bindings"][1], sc["before_snapshot"]["bindings"],
        )
        after_cc = reader.complete_paper_account_history(
            sc["after_snapshot"]["bindings"][3], sc["after_snapshot"]["bindings"],
        )
        assert before_cc["unfunded"] is True and before_cc["initial_cash"] is None
        assert after_cc["complete"] is False and after_cc["reason"] == "paper_account_recorded_starting_cash_unavailable"
        sc["before_snapshot"]["histories"]["rt-3252fa75"] = before_cc
        sc["after_snapshot"]["histories"]["rt-3252fa75"] = after_cc

    _run_unverifiable(
        "zero_fill_real_reader_empty_sources",
        _run_real_reader_empty,
        expected_code="history_incomplete",
    )

    # Positive controls: valid zero-fill pnl_snapshot (both carried predecessor-only and successor+predecessor) -> exit 0.
    sub_ok1 = tmp_path / "r12_f3_zero_fill_both_snaps_ok"
    sc_ok1 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok1, zero_fill_flat=True))
    res_ok1 = _run_continuity_cli(sub_ok1, sc_ok1)
    assert res_ok1.returncode == 0, res_ok1.stdout + res_ok1.stderr
    assert json.loads(res_ok1.stdout)["complete_proof"] is True

    sub_ok2 = tmp_path / "r12_f3_zero_fill_predecessor_snap_carried_ok"
    sc_ok2 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok2, zero_fill_flat=True))
    sc_ok2["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"].pop("rb-cc-new", None)
    res_ok2 = _run_continuity_cli(sub_ok2, sc_ok2)
    assert res_ok2.returncode == 0, res_ok2.stdout + res_ok2.stderr
    assert json.loads(res_ok2.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_enforces_tp_telemetry_positions_and_latest_report_at(tmp_path):
    """Covers PR #8916 round-12 finding (4): TP telemetry_summary positions missing vs mismatch & latest_report_at parity."""
    def _run_case(name: str, mutator, *, expected_exit: int, expected_code: str, target_rt: str = "rt-3b65a843"):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == expected_exit, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        expected_status = "unverifiable" if expected_exit == 77 else "failed"
        assert report["complete_proof"] is False and report["status"] == expected_status, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt]["status"] == expected_status and by_rt[target_rt]["code"] == expected_code, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample 4A: TP row[0] keeps 215 shares while telemetry_summary.positions and position_count are null -> exit 77.
    _run_case(
        "tp_telemetry_positions_and_count_both_null",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].update({
            "positions": None,
            "position_count": None,
        }),
        expected_exit=77,
        expected_code="bff_trading_pulse_positions_missing",
    )
    _run_case(
        "tp_telemetry_positions_only_null",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "positions", None,
        ),
        expected_exit=77,
        expected_code="bff_trading_pulse_positions_missing",
    )
    _run_case(
        "tp_telemetry_position_count_only_null",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "position_count", None,
        ),
        expected_exit=77,
        expected_code="bff_trading_pulse_positions_missing",
    )
    # Contradiction precedence: telemetry_summary.positions=[] with position_count=None -> exit 1 mismatch (not 77).
    _run_case(
        "tp_telemetry_positions_empty_count_null_mismatch",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].update({
            "positions": [],
            "position_count": None,
        }),
        expected_exit=1,
        expected_code="bff_trading_pulse_positions_mismatch",
    )

    # Exact Codex counterexample 4B: telemetry_summary.last_event_at=09:00Z while performance_context.latest_report_at=10:00Z -> exit 1.
    _run_case(
        "tp_last_event_at_contradicts_latest_report_at",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].__setitem__(
            "last_event_at", "2026-12-10T09:00:00Z",
        ),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )
    # Fallback contradiction: last_event_at=None, collected_at=09:00Z, latest_report_at=10:00Z -> exit 1.
    _run_case(
        "tp_collected_at_fallback_contradicts_latest_report_at",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].update({
            "last_event_at": None,
            "collected_at": "2026-12-10T09:00:00Z",
        }),
        expected_exit=1,
        expected_code="bff_telemetry_time_mismatch",
    )
    # Missing report timestamps -> exit 77 bff_snapshot_time_unaligned.
    _run_case(
        "tp_latest_report_at_missing_77",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["performance_context"].__setitem__(
            "latest_report_at", None,
        ),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )
    _run_case(
        "tp_last_event_and_collected_both_missing_77",
        lambda sc: sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]["telemetry_summary"].update({
            "last_event_at": None,
            "collected_at": None,
        }),
        expected_exit=77,
        expected_code="bff_snapshot_time_unaligned",
    )

    # Positive controls: latest_report_at == (last_event_at or collected_at) -> exit 0.
    sub_ok1 = tmp_path / "r12_f4_last_event_matches_latest_report_ok"
    sc_ok1 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok1))
    row_ok1 = sc_ok1["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]
    row_ok1["telemetry_summary"]["last_event_at"] = "2026-12-10T09:00:00Z"
    row_ok1["performance_context"]["latest_report_at"] = "2026-12-10T09:00:00Z"
    res_ok1 = _run_continuity_cli(sub_ok1, sc_ok1)
    assert res_ok1.returncode == 0, res_ok1.stdout + res_ok1.stderr
    assert json.loads(res_ok1.stdout)["complete_proof"] is True

    sub_ok2 = tmp_path / "r12_f4_collected_at_fallback_matches_ok"
    sc_ok2 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok2))
    row_ok2 = sc_ok2["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]
    row_ok2["telemetry_summary"]["last_event_at"] = None
    row_ok2["telemetry_summary"]["collected_at"] = "2026-12-10T10:00:00Z"
    row_ok2["performance_context"]["latest_report_at"] = "2026-12-10T10:00:00Z"
    res_ok2 = _run_continuity_cli(sub_ok2, sc_ok2)
    assert res_ok2.returncode == 0, res_ok2.stdout + res_ok2.stderr
    assert json.loads(res_ok2.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_non_paper_safety_flags(tmp_path):
    """Covers PR #8916 round-13 finding (1): reject non-paper safety flags on fill events and pnl_snapshots."""

    def _run_fail(name: str, mutator, *, target_rt: str, zero_fill_flat: bool = False):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub, zero_fill_flat=zero_fill_flat))
        mutator(sc)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt] == {
            "runtime_id": target_rt,
            "status": "failed",
            "code": "history_attribution_mismatch",
        }, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexamples on rt-ad81501b last successor fill metadata.
    _run_fail(
        "r13_f1_fill_is_real_capital_true",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metadata"].__setitem__(
            "is_real_capital", True,
        ),
        target_rt="rt-ad81501b",
    )
    _run_fail(
        "r13_f1_fill_is_real_order_true",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metadata"].__setitem__(
            "is_real_order", True,
        ),
        target_rt="rt-ad81501b",
    )
    _run_fail(
        "r13_f1_fill_capital_scale_pct_nonzero",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metadata"].__setitem__(
            "capital_scale_pct", 10,
        ),
        target_rt="rt-ad81501b",
    )
    _run_fail(
        "r13_f1_fill_sim_fill_flag_false",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metadata"].__setitem__(
            "sim_fill_flag", False,
        ),
        target_rt="rt-ad81501b",
    )
    _run_fail(
        "r13_f1_fill_runtime_package_live",
        lambda sc: sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]["metadata"].__setitem__(
            "runtime_package", "live_execution_runtime",
        ),
        target_rt="rt-ad81501b",
    )

    # Exact Codex counterexample on zero_fill_flat rb-cc-new pnl_snapshot.metadata.
    _run_fail(
        "r13_f1_zero_fill_snap_is_real_capital_true",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"]["rb-cc-new"]["metadata"].__setitem__(
            "is_real_capital", True,
        ),
        target_rt="rt-3252fa75",
        zero_fill_flat=True,
    )
    _run_fail(
        "r13_f1_zero_fill_snap_is_real_order_true",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"]["rb-cc-new"]["metadata"].__setitem__(
            "is_real_order", True,
        ),
        target_rt="rt-3252fa75",
        zero_fill_flat=True,
    )
    _run_fail(
        "r13_f1_zero_fill_snap_capital_scale_pct_nonzero",
        lambda sc: sc["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"]["rb-cc-new"]["metadata"].__setitem__(
            "capital_scale_pct", 5,
        ),
        target_rt="rt-3252fa75",
        zero_fill_flat=True,
    )

    # Positive controls: legacy omitted fields pass, and explicit paper flags + legal sandbox submitted_to_broker pass.
    sub_omitted = tmp_path / "r13_f1_omitted_legacy_ok"
    sc_omitted = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_omitted))
    res_omitted = _run_continuity_cli(sub_omitted, sc_omitted)
    assert res_omitted.returncode == 0, res_omitted.stdout + res_omitted.stderr
    assert json.loads(res_omitted.stdout)["complete_proof"] is True

    sub_explicit = tmp_path / "r13_f1_explicit_paper_and_sandbox_ok"
    sc_explicit = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_explicit))
    last_ev = sc_explicit["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]
    last_ev["submitted_to_broker"] = True
    last_ev["metrics"]["submitted_to_broker"] = True
    last_ev["metadata"].update({
        "is_real_capital": False,
        "is_real_order": False,
        "capital_scale_pct": 0,
        "sim_fill_flag": True,
        "runtime_package": "paper_execution_runtime",
        "submitted_to_broker": True,
    })
    tp_row = sc_explicit["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][2]
    tp_row["last_fill"]["submitted_to_broker"] = True
    tp_row["telemetry_summary"]["last_fill"] = {
        "at": last_ev["created_at"],
        "submitted_to_broker": True,
    }
    res_explicit = _run_continuity_cli(sub_explicit, sc_explicit)
    assert res_explicit.returncode == 0, res_explicit.stdout + res_explicit.stderr
    assert json.loads(res_explicit.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_enforces_effective_cash_and_reconciliation(tmp_path):
    """Covers PR #8916 round-13 finding (2): verify effective cash and read-only assert_ledger_reconciliation parity."""
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm, paper_account_state_filename,
    )

    # Confirm real PaperExecutionAlgorithm._load_state + assert_ledger_reconciliation() passes on original
    # rb-hy-new and raises AssertionError when injected_equity_capital=56938.73.
    sub_real = tmp_path / "r13_f2_real_reconciliation"
    sc_real = _build_three_account_replacement_scenario(sub_real)
    hy_new_binding = sc_real["after_snapshot"]["bindings"][1]
    hy_new_path = sc_real["after_root"] / paper_account_state_filename(hy_new_binding)
    hy_new_orig_payload = json.loads(hy_new_path.read_text(encoding="utf-8"))

    tmp_ok_copy = tmp_path / "rb_hy_new_ok_copy.json"
    tmp_ok_copy.write_text(json.dumps(hy_new_orig_payload), encoding="utf-8")
    algo_ok = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(tmp_ok_copy))
    assert algo_ok._state_error is None
    algo_ok.assert_ledger_reconciliation()

    tmp_bad_copy = tmp_path / "rb_hy_new_bad_copy.json"
    bad_payload = dict(hy_new_orig_payload, injected_equity_capital=56938.73)
    tmp_bad_copy.write_text(json.dumps(bad_payload), encoding="utf-8")
    algo_bad = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(tmp_bad_copy))
    assert algo_bad._state_error is None
    with pytest.raises(AssertionError, match="Paper ledger reconciliation failed"):
        algo_bad.assert_ledger_reconciliation()

    def _run_fail(name: str, *, root_key: str, binding_idx: int, target_rt: str, injected_val: float, zero_fill_flat: bool = False):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub, zero_fill_flat=zero_fill_flat)
        snap_key = "before_snapshot" if root_key == "before_root" else "after_snapshot"
        lpath = sc[root_key] / paper_account_state_filename(sc[snap_key]["bindings"][binding_idx])
        payload = json.loads(lpath.read_text(encoding="utf-8"))
        payload["injected_equity_capital"] = injected_val
        written_bytes = json.dumps(payload, sort_keys=True).encode("utf-8")
        lpath.write_bytes(written_bytes)

        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt] == {
            "runtime_id": target_rt,
            "status": "failed",
            "code": "ledger_reconciliation_mismatch",
        }, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)
        assert lpath.read_bytes() == written_bytes

    # Exact Codex counterexample: rb-hy-new only sets injected_equity_capital=56938.73 -> exit 1.
    _run_fail(
        "r13_f2_rb_hy_new_injected_equity_56938_73",
        root_key="after_root",
        binding_idx=1,
        target_rt="rt-3b65a843",
        injected_val=56938.73,
    )
    # Before ledger rb-hy-old sets injected_equity_capital=100.0 -> exit 1.
    _run_fail(
        "r13_f2_rb_hy_old_injected_equity_100",
        root_key="before_root",
        binding_idx=0,
        target_rt="rt-3b65a843",
        injected_val=100.0,
    )
    # Zero-fill rb-cc-new sets injected_equity_capital=100.0 -> exit 1.
    _run_fail(
        "r13_f2_zero_fill_rb_cc_new_injected_equity_100",
        root_key="after_root",
        binding_idx=3,
        target_rt="rt-3252fa75",
        injected_val=100.0,
        zero_fill_flat=True,
    )

    # Positive controls: injected_equity_capital=0.0 and omitted injected_equity_capital -> exit 0.
    sub_zero = tmp_path / "r13_f2_injected_zero_ok"
    sc_zero = _build_three_account_replacement_scenario(sub_zero)
    lpath_zero = sc_zero["after_root"] / paper_account_state_filename(sc_zero["after_snapshot"]["bindings"][1])
    p_zero = json.loads(lpath_zero.read_text(encoding="utf-8"))
    p_zero["injected_equity_capital"] = 0.0
    lpath_zero.write_text(json.dumps(p_zero, sort_keys=True), encoding="utf-8")
    res_zero = _run_continuity_cli(sub_zero, sc_zero)
    assert res_zero.returncode == 0, res_zero.stdout + res_zero.stderr
    assert json.loads(res_zero.stdout)["complete_proof"] is True

    sub_omitted = tmp_path / "r13_f2_injected_omitted_ok"
    sc_omitted = _build_three_account_replacement_scenario(sub_omitted)
    lpath_omitted = sc_omitted["after_root"] / paper_account_state_filename(sc_omitted["after_snapshot"]["bindings"][1])
    p_omitted = json.loads(lpath_omitted.read_text(encoding="utf-8"))
    p_omitted.pop("injected_equity_capital", None)
    lpath_omitted.write_text(json.dumps(p_omitted, sort_keys=True), encoding="utf-8")
    res_omitted = _run_continuity_cli(sub_omitted, sc_omitted)
    assert res_omitted.returncode == 0, res_omitted.stdout + res_omitted.stderr
    assert json.loads(res_omitted.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_ledger_fill_replay(tmp_path):
    """Covers PR #8916 round-13 finding (3): verify persisted fill_replay against ordered account fill history."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    def _run_fail(name: str, *, binding_idx: int, target_rt: str, fill_replay_val):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        lpath = sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][binding_idx])
        payload = json.loads(lpath.read_text(encoding="utf-8"))
        payload["fill_replay"] = fill_replay_val
        lpath.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt[target_rt] == {
            "runtime_id": target_rt,
            "status": "failed",
            "code": "ledger_fill_replay_mismatch",
        }, (name, report)
        for other_rt in ("rt-3b65a843", "rt-3252fa75", "rt-ad81501b"):
            if other_rt != target_rt:
                assert by_rt[other_rt]["status"] == "passed", (name, other_rt, report)

    # Exact Codex counterexample: rb-hy-new keeps event_count=1 and points to ev-cc-1 -> exit 1.
    _run_fail(
        "r13_f3_rb_hy_new_cross_account_ev_cc_1",
        binding_idx=1,
        target_rt="rt-3b65a843",
        fill_replay_val={"event_count": 1, "first_event_id": "ev-cc-1", "last_event_id": "ev-cc-1"},
    )
    _run_fail(
        "r13_f3_rb_hy_new_count_2_impossible",
        binding_idx=1,
        target_rt="rt-3b65a843",
        fill_replay_val={"event_count": 2, "first_event_id": "ev-hy-1", "last_event_id": "ev-hy-1"},
    )
    _run_fail(
        "r13_f3_rb_hy_new_count_negative",
        binding_idx=1,
        target_rt="rt-3b65a843",
        fill_replay_val={"event_count": -1, "first_event_id": None, "last_event_id": None},
    )
    _run_fail(
        "r13_f3_rb_hy_new_count_0_non_null_ids",
        binding_idx=1,
        target_rt="rt-3b65a843",
        fill_replay_val={"event_count": 0, "first_event_id": "ev-hy-1", "last_event_id": "ev-hy-1"},
    )
    _run_fail(
        "r13_f3_rt_ad81501b_count_1_with_last_ev_qh_2",
        binding_idx=5,
        target_rt="rt-ad81501b",
        fill_replay_val={"event_count": 1, "first_event_id": "ev-qh-1", "last_event_id": "ev-qh-2"},
    )
    _run_fail(
        "r13_f3_rb_hy_new_invalid_verified_closed_segments",
        binding_idx=1,
        target_rt="rt-3b65a843",
        fill_replay_val={
            "event_count": 1,
            "first_event_id": "ev-hy-1",
            "last_event_id": "ev-hy-1",
            "verified_closed_segments": ["rb-cc-old"],
        },
    )

    # Positive controls: omitted/None fill_replay -> exit 0; valid older prefix on rt-ad81501b -> exit 0;
    # zero_fill_flat rb-cc-new with event_count=0 and None IDs -> exit 0.
    sub_none = tmp_path / "r13_f3_fill_replay_none_ok"
    sc_none = _build_three_account_replacement_scenario(sub_none)
    lpath_none = sc_none["after_root"] / paper_account_state_filename(sc_none["after_snapshot"]["bindings"][1])
    p_none = json.loads(lpath_none.read_text(encoding="utf-8"))
    p_none["fill_replay"] = None
    lpath_none.write_text(json.dumps(p_none, sort_keys=True), encoding="utf-8")
    res_none = _run_continuity_cli(sub_none, sc_none)
    assert res_none.returncode == 0, res_none.stdout + res_none.stderr
    assert json.loads(res_none.stdout)["complete_proof"] is True

    sub_prefix = tmp_path / "r13_f3_rt_ad81501b_valid_prefix_ok"
    sc_prefix = _build_three_account_replacement_scenario(sub_prefix)
    lpath_prefix = sc_prefix["after_root"] / paper_account_state_filename(sc_prefix["after_snapshot"]["bindings"][5])
    p_prefix = json.loads(lpath_prefix.read_text(encoding="utf-8"))
    p_prefix["fill_replay"] = {"event_count": 1, "first_event_id": "ev-qh-1", "last_event_id": "ev-qh-1"}
    lpath_prefix.write_text(json.dumps(p_prefix, sort_keys=True), encoding="utf-8")
    res_prefix = _run_continuity_cli(sub_prefix, sc_prefix)
    assert res_prefix.returncode == 0, res_prefix.stdout + res_prefix.stderr
    assert json.loads(res_prefix.stdout)["complete_proof"] is True

    sub_zero = tmp_path / "r13_f3_zero_fill_ok"
    sc_zero = _build_three_account_replacement_scenario(sub_zero, zero_fill_flat=True)
    lpath_zero = sc_zero["after_root"] / paper_account_state_filename(sc_zero["after_snapshot"]["bindings"][3])
    p_zero = json.loads(lpath_zero.read_text(encoding="utf-8"))
    p_zero["fill_replay"] = {"event_count": 0, "first_event_id": None, "last_event_id": None}
    lpath_zero.write_text(json.dumps(p_zero, sort_keys=True), encoding="utf-8")
    res_zero = _run_continuity_cli(sub_zero, sc_zero)
    assert res_zero.returncode == 0, res_zero.stdout + res_zero.stderr
    assert json.loads(res_zero.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_rejects_partial_missing_currency_numeric_total_cash(tmp_path):
    """Covers PR #8916 round-13 finding (4): reject numeric totalCash/summary.total_cash when row currency is missing."""
    from services.control_plane.bff.management_read_models.trading_performance import (
        compute_trading_portfolio_totals,
    )

    # Confirm real compute_trading_portfolio_totals returns null totals and missing_currency when row 1 currency is None.
    sub_real = tmp_path / "r13_f4_real_compute"
    sc_real = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_real))
    pb_rows_real = [dict(r) for r in sc_real["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]]
    pb_rows_real[1]["currency"] = None
    computed = compute_trading_portfolio_totals(pb_rows_real)
    assert computed["totalCash"] is None
    assert computed["currency"] is None
    assert computed["currency_status"] == "unknown"
    assert computed["currency_reason"] == "missing_currency"
    assert computed["unavailable_reasons"]["totalCash"] == "missing_currency"

    def _run_fail(name: str, mutator):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        pb_data = sc["after_snapshot"]["portfolio_book"]["data"]
        pb_data["currency"] = None
        pb_data["summary"].update({"currency": None, "pnl_currency": None})
        pb_data["persona_breakdown"][1]["currency"] = None
        mutator(pb_data)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        assert all(
            a["status"] == "failed" and a["code"] == "bff_portfolio_book_total_cash_mismatch"
            for a in report["accounts"]
        ), (name, report)

    # Exact Codex counterexample: row[1].currency=None, others TWD, data/summary currencies=None,
    # totalCash=0.0 and summary.total_cash=0.0, without currency_status or unavailable_reasons -> exit 1.
    _run_fail(
        "r13_f4_partial_missing_currency_zero_totals_no_reasons",
        lambda pb_data: (
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
        ),
    )
    _run_fail(
        "r13_f4_partial_popped_currency_zero_totals",
        lambda pb_data: (
            pb_data["persona_breakdown"][1].pop("currency", None),
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
        ),
    )
    _run_fail(
        "r13_f4_partial_missing_currency_nonzero_sum_totals",
        lambda pb_data: (
            pb_data.__setitem__("totalCash", round(sum(float(r["cash"]) for r in pb_data["persona_breakdown"]), 6)),
            pb_data["summary"].__setitem__("total_cash", round(sum(float(r["cash"]) for r in pb_data["persona_breakdown"]), 6)),
        ),
    )
    _run_fail(
        "r13_f4_all_rows_missing_currency_zero_totals",
        lambda pb_data: (
            [r.__setitem__("currency", None) for r in pb_data["persona_breakdown"]],
            pb_data.__setitem__("totalCash", 0.0),
            pb_data["summary"].__setitem__("total_cash", 0.0),
        ),
    )

    # Positive controls: partial missing currency with legal null totals (without and with reasons) -> exit 0.
    sub_ok1 = tmp_path / "r13_f4_partial_missing_null_no_reasons_ok"
    sc_ok1 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok1))
    pb_ok1 = sc_ok1["after_snapshot"]["portfolio_book"]["data"]
    pb_ok1["currency"] = None
    pb_ok1["totalCash"] = None
    pb_ok1["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})
    pb_ok1["persona_breakdown"][1]["currency"] = None
    res_ok1 = _run_continuity_cli(sub_ok1, sc_ok1)
    assert res_ok1.returncode == 0, res_ok1.stdout + res_ok1.stderr
    assert json.loads(res_ok1.stdout)["complete_proof"] is True

    sub_ok2 = tmp_path / "r13_f4_partial_missing_null_with_reasons_ok"
    sc_ok2 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok2))
    pb_ok2 = sc_ok2["after_snapshot"]["portfolio_book"]["data"]
    pb_ok2["currency"] = None
    pb_ok2["currency_status"] = "unknown"
    pb_ok2["currency_reason"] = "missing_currency"
    pb_ok2["totalCash"] = None
    pb_ok2["unavailable_reasons"] = {"totalCash": "missing_currency", "currency": "missing_currency"}
    pb_ok2["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})
    pb_ok2["persona_breakdown"][1]["currency"] = None
    res_ok2 = _run_continuity_cli(sub_ok2, sc_ok2)
    assert res_ok2.returncode == 0, res_ok2.stdout + res_ok2.stderr
    assert json.loads(res_ok2.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_pending_fill_publications(tmp_path):
    """Covers PR #8916 round-14 finding (1): read-only pending_fill_publications attribution, ID uniqueness, and redelivery."""
    from services.execution.lean_runtime.paper_runtime import (
        OrderEvent, PaperExecutionAlgorithm, paper_account_state_filename,
    )

    def _order_event_dict_from_history(
        ev: dict,
        *,
        event_id: str | None = None,
        fill_price: float | None = None,
        metadata: dict | None = None,
    ) -> dict:
        ev_meta = dict(ev.get("metadata") or {})
        if metadata is not None:
            ev_meta = dict(metadata)
        else:
            ev_meta.setdefault(
                "paper_account",
                {
                    "tenant_id": ev["tenant_id"],
                    "runtime_id": ev["runtime_id"],
                    "capital_pool_id": ev["capital_pool_id"],
                    "deployment_mode": "paper",
                },
            )
        qty = float(ev["metrics"]["fill_quantity"])
        px = float(fill_price if fill_price is not None else ev["metrics"]["fill_price"])
        return OrderEvent(
            event_type="paper_fill_simulated",
            symbol=str(ev_meta.get("symbol") or "2317.TWSE"),
            quantity=qty,
            fill_price=px,
            action="buy" if qty > 0 else "sell",
            submitted_to_broker=False,
            metadata=ev_meta,
            created_at=ev["created_at"],
            event_id=str(event_id or ev["event_id"]),
        ).to_dict()

    def _write_hy_pending(sc: dict, records: list[dict]) -> Path:
        hy_binding = sc["after_snapshot"]["bindings"][1]
        hy_path = sc["after_root"] / paper_account_state_filename(hy_binding)
        payload = json.loads(hy_path.read_text(encoding="utf-8"))
        payload["pending_fill_publications"] = records
        hy_path.write_bytes(json.dumps(payload, sort_keys=True).encode("utf-8"))
        return hy_path

    # Exact Codex counterexample 1a: rb-hy-new contains rt-3252fa75's ev-cc-1 OrderEvent.to_dict()
    # with metadata.paper_account naming rt-3252fa75/pool-cc -> exit 1 (both account conflict & cross-account ID reuse).
    sub_1a = tmp_path / "r14_f1_cc_event_in_hy"
    sc_1a = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_1a))
    cc_ev1 = sc_1a["before_snapshot"]["histories"]["rt-3252fa75"]["events"][0]
    hy_path_1a = _write_hy_pending(sc_1a, [_order_event_dict_from_history(cc_ev1)])
    written_1a = hy_path_1a.read_bytes()
    res_1a = _run_continuity_cli(sub_1a, sc_1a)
    assert res_1a.returncode == 1, res_1a.stdout + res_1a.stderr
    rep_1a = json.loads(res_1a.stdout)
    assert rep_1a["status"] == "failed" and rep_1a["complete_proof"] is False
    by_rt_1a = {a["runtime_id"]: a for a in rep_1a["accounts"]}
    assert by_rt_1a["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "ledger_pending_fill_publication_mismatch",
    }
    assert by_rt_1a["rt-3252fa75"] == {
        "runtime_id": "rt-3252fa75",
        "status": "failed",
        "code": "history_event_id_conflict",
    }
    assert by_rt_1a["rt-ad81501b"]["status"] == "passed"
    assert hy_path_1a.read_bytes() == written_1a

    # Exact Codex counterexample 1b: same foreign OrderEvent.to_dict() with a brand-new event_id -> exit 1.
    sub_1b = tmp_path / "r14_f1_cc_foreign_new_eid"
    sc_1b = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_1b))
    cc_ev1_b = sc_1b["before_snapshot"]["histories"]["rt-3252fa75"]["events"][0]
    hy_path_1b = _write_hy_pending(
        sc_1b, [_order_event_dict_from_history(cc_ev1_b, event_id="ev-hy-foreign-new")],
    )
    written_1b = hy_path_1b.read_bytes()
    res_1b = _run_continuity_cli(sub_1b, sc_1b)
    assert res_1b.returncode == 1, res_1b.stdout + res_1b.stderr
    rep_1b = json.loads(res_1b.stdout)
    assert rep_1b["status"] == "failed" and rep_1b["complete_proof"] is False
    by_rt_1b = {a["runtime_id"]: a for a in rep_1b["accounts"]}
    assert by_rt_1b["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "ledger_pending_fill_publication_mismatch",
    }
    assert by_rt_1b["rt-3252fa75"]["status"] == "passed"
    assert by_rt_1b["rt-ad81501b"]["status"] == "passed"
    assert hy_path_1b.read_bytes() == written_1b

    # Counterexample 1c: stripped account metadata + cross-account event_id reuse (ev-cc-1) -> exit 1.
    sub_1c = tmp_path / "r14_f1_stripped_meta_reused_id"
    sc_1c = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_1c))
    cc_ev1_c = sc_1c["before_snapshot"]["histories"]["rt-3252fa75"]["events"][0]
    _write_hy_pending(sc_1c, [_order_event_dict_from_history(cc_ev1_c, metadata={})])
    res_1c = _run_continuity_cli(sub_1c, sc_1c)
    assert res_1c.returncode == 1, res_1c.stdout + res_1c.stderr
    rep_1c = json.loads(res_1c.stdout)
    assert rep_1c["status"] == "failed" and rep_1c["complete_proof"] is False
    assert rep_1c.get("code") == "history_event_id_conflict"
    by_rt_1c = {a["runtime_id"]: a for a in rep_1c["accounts"]}
    assert by_rt_1c["rt-3b65a843"]["status"] == "failed"
    assert by_rt_1c["rt-3252fa75"] == {
        "runtime_id": "rt-3252fa75",
        "status": "failed",
        "code": "history_event_id_conflict",
    }
    assert by_rt_1c["rt-ad81501b"]["status"] == "passed"

    # Counterexample 1d: same-account ev-hy-1 redelivery with contradictory fill_price -> exit 1.
    sub_1d = tmp_path / "r14_f1_hy_redelivery_price_mismatch"
    sc_1d = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_1d))
    hy_ev1_d = sc_1d["after_snapshot"]["histories"]["rt-3b65a843"]["events"][0]
    _write_hy_pending(sc_1d, [_order_event_dict_from_history(hy_ev1_d, fill_price=250.0)])
    res_1d = _run_continuity_cli(sub_1d, sc_1d)
    assert res_1d.returncode == 1, res_1d.stdout + res_1d.stderr
    rep_1d = json.loads(res_1d.stdout)
    by_rt_1d = {a["runtime_id"]: a for a in rep_1d["accounts"]}
    assert by_rt_1d["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "ledger_pending_fill_publication_mismatch",
    }
    assert by_rt_1d["rt-3252fa75"]["status"] == "passed"
    assert by_rt_1d["rt-ad81501b"]["status"] == "passed"

    # Counterexample 1e: unmatched extra event_id on rb-hy-new while fill_count == 1 -> exit 1.
    sub_1e = tmp_path / "r14_f1_extra_unmatched_eid"
    sc_1e = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_1e))
    hy_ev1_e = sc_1e["after_snapshot"]["histories"]["rt-3b65a843"]["events"][0]
    _write_hy_pending(
        sc_1e, [_order_event_dict_from_history(hy_ev1_e, event_id="ev-hy-unmatched-extra")],
    )
    res_1e = _run_continuity_cli(sub_1e, sc_1e)
    assert res_1e.returncode == 1, res_1e.stdout + res_1e.stderr
    by_rt_1e = {a["runtime_id"]: a for a in json.loads(res_1e.stdout)["accounts"]}
    assert by_rt_1e["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "ledger_pending_fill_publication_mismatch",
    }

    # Unverifiable exit 77: rb-hy-new legitimately committed a 2nd local fill ev-hy-2 (pending telemetry admission)
    # while after_history and after_bff still only contain admitted ev-hy-1 -> exit 77, read-only untouched.
    sub_77 = tmp_path / "r14_f1_unadmitted_local_fill_77"
    sc_77 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_77))
    hy_binding_77 = sc_77["after_snapshot"]["bindings"][1]
    hy_history_77 = sc_77["after_snapshot"]["histories"]["rt-3b65a843"]
    hy_f2 = _continuity_fill(
        "ev-hy-2",
        binding_id="rb-hy-new",
        runtime_id="rt-3b65a843",
        pool_id="pool-hy",
        symbol="0050.TWSE",
        quantity=10.0,
        price=200.0,
        created_at="2026-12-09T12:00:00Z",
        ledger_fill_count=2,
        fee=10.0,
        paper_account={
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3b65a843",
            "capital_pool_id": "pool-hy",
            "deployment_mode": "paper",
        },
        position_quantity_before=215.0,
        position_quantity_after=225.0,
        position_quantity=225.0,
        cash_before=56938.73,
        cash_after=54928.73,
        ledger_cash=54928.73,
    )
    hy_path_77 = sc_77["after_root"] / paper_account_state_filename(hy_binding_77)
    hy_path_77.unlink()
    rebuilt_algo = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(hy_path_77))
    assert rebuilt_algo.BindPerformanceAccount(
        hy_binding_77,
        sc_77["after_snapshot"]["bindings"],
        history={**hy_history_77, "events": [*hy_history_77["events"], hy_f2]},
    )
    rebuilt_payload = json.loads(hy_path_77.read_text(encoding="utf-8"))
    rebuilt_payload["pending_fill_publications"] = [_order_event_dict_from_history(hy_f2)]
    written_77 = json.dumps(rebuilt_payload, sort_keys=True).encode("utf-8")
    hy_path_77.write_bytes(written_77)
    res_77 = _run_continuity_cli(sub_77, sc_77)
    assert res_77.returncode == 77, res_77.stdout + res_77.stderr
    rep_77 = json.loads(res_77.stdout)
    assert rep_77["status"] == "unverifiable" and rep_77["complete_proof"] is False
    by_rt_77 = {a["runtime_id"]: a for a in rep_77["accounts"]}
    assert by_rt_77["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "unverifiable",
        "code": "ledger_pending_fill_publications_unadmitted",
    }
    assert by_rt_77["rt-3252fa75"]["status"] == "passed"
    assert by_rt_77["rt-ad81501b"]["status"] == "passed"
    assert hy_path_77.read_bytes() == written_77

    # Positive control: valid same-account redelivery of ev-hy-1 in rb-hy-new's pending_fill_publications
    # passes and is NOT double-counted (after_fill_count remains 1).
    sub_ok = tmp_path / "r14_f1_same_account_redelivery_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    hy_ev1_ok = sc_ok["after_snapshot"]["histories"]["rt-3b65a843"]["events"][0]
    _write_hy_pending(sc_ok, [_order_event_dict_from_history(hy_ev1_ok)])
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    rep_ok = json.loads(res_ok.stdout)
    assert rep_ok["status"] == "passed" and rep_ok["complete_proof"] is True
    by_rt_ok = {a["runtime_id"]: a for a in rep_ok["accounts"]}
    assert by_rt_ok["rt-3b65a843"]["after_fill_count"] == 1


def test_paper_ledger_replacement_continuity_verifies_persona_capital_binding_id(tmp_path):
    """Covers PR #8916 round-14 finding (2): reject same-binding_id persona_capital_binding_id conflicts."""
    def _populate_pcbs(sc: dict, *, overrides: dict[tuple[str, str], str] | None = None) -> None:
        ovr = overrides or {}
        for snap_key in ("before_snapshot", "after_snapshot"):
            snap = sc[snap_key]
            for b in snap["bindings"]:
                b["persona_capital_binding_id"] = ovr.get(
                    (b["binding_id"], snap_key), f"pcb-{b['runtime_id']}",
                )
            for rid, hist in snap["histories"].items():
                for hb in hist["bindings"]:
                    hb["persona_capital_binding_id"] = ovr.get(
                        (hb["binding_id"], snap_key), f"pcb-{rid}",
                    )

    # Positive control 2a: consistent pcb-<runtime_id> across before/after catalogs & histories -> exit 0.
    sub_ok1 = tmp_path / "r14_f2_consistent_pcb_ok"
    sc_ok1 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok1))
    _populate_pcbs(sc_ok1)
    res_ok1 = _run_continuity_cli(sub_ok1, sc_ok1)
    assert res_ok1.returncode == 0, res_ok1.stdout + res_ok1.stderr
    assert json.loads(res_ok1.stdout)["complete_proof"] is True

    # A forward replacement must carry the parent's authorization unchanged -> exit 1.
    sub_ok2 = tmp_path / "r14_f2_forward_child_changes_pcb"
    sc_ok2 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok2))
    _populate_pcbs(
        sc_ok2,
        overrides={("rb-hy-new", "after_snapshot"): "pcb-rt-3b65a843-v2"},
    )
    res_ok2 = _run_continuity_cli(sub_ok2, sc_ok2)
    assert res_ok2.returncode == 1, res_ok2.stdout + res_ok2.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_ok2.stdout)["accounts"]}["rt-3b65a843"]["code"] == (
        "replacement_identity_mismatch"
    )

    # Exact Codex counterexample 2a: only after.histories['rt-3b65a843'].bindings[1] changed to pcb-rt-3252fa75 -> exit 1.
    sub_f1 = tmp_path / "r14_f2_after_history_new_binding_pcb_conflict"
    sc_f1 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_f1))
    _populate_pcbs(sc_f1)
    sc_f1["after_snapshot"]["histories"]["rt-3b65a843"]["bindings"][1]["persona_capital_binding_id"] = "pcb-rt-3252fa75"
    res_f1 = _run_continuity_cli(sub_f1, sc_f1)
    assert res_f1.returncode == 1, res_f1.stdout + res_f1.stderr
    rep_f1 = json.loads(res_f1.stdout)
    assert rep_f1["status"] == "failed" and rep_f1["complete_proof"] is False
    by_rt_f1 = {a["runtime_id"]: a for a in rep_f1["accounts"]}
    assert by_rt_f1["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "history_attribution_mismatch",
    }
    assert by_rt_f1["rt-3252fa75"]["status"] == "passed"
    assert by_rt_f1["rt-ad81501b"]["status"] == "passed"

    # Exact Codex counterexample 2b: rb-hy-old authorization replaced synchronously in after catalog & after history -> exit 1.
    sub_f2 = tmp_path / "r14_f2_rb_hy_old_replaced_across_snapshots"
    sc_f2 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_f2))
    _populate_pcbs(
        sc_f2,
        overrides={("rb-hy-old", "after_snapshot"): "pcb-rt-3252fa75"},
    )
    res_f2 = _run_continuity_cli(sub_f2, sc_f2)
    assert res_f2.returncode == 1, res_f2.stdout + res_f2.stderr
    rep_f2 = json.loads(res_f2.stdout)
    assert rep_f2["status"] == "failed" and rep_f2["complete_proof"] is False
    by_rt_f2 = {a["runtime_id"]: a for a in rep_f2["accounts"]}
    assert by_rt_f2["rt-3b65a843"] == {
        "runtime_id": "rt-3b65a843",
        "status": "failed",
        "code": "replacement_identity_mismatch",
    }
    assert by_rt_f2["rt-3252fa75"]["status"] == "passed"
    assert by_rt_f2["rt-ad81501b"]["status"] == "passed"


def test_paper_ledger_replacement_continuity_enforces_portfolio_book_formal_aggregation(tmp_path):
    """Covers PR #8916 round-14 finding (3): align portfolio-book currency/totals aggregation with trading_performance."""
    import math
    from services.control_plane.bff.management_read_models.trading_performance import (
        compute_trading_portfolio_totals,
    )

    # Verify real compute_trading_portfolio_totals ground truth on the 3-account rows.
    sub_real = tmp_path / "r14_f3_real_compute"
    sc_real = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_real))
    orig_rows = [dict(r) for r in sc_real["after_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]]
    orig_totals = compute_trading_portfolio_totals(orig_rows)
    assert math.isclose(orig_totals["totalCash"], 257773.47, rel_tol=1e-9, abs_tol=1e-5)
    assert math.isclose(orig_totals["grossExposure"], 43000.0, rel_tol=1e-9, abs_tol=1e-5)
    assert orig_totals["currency"] == "TWD"

    rows_deleted_curr = [{k: v for k, v in r.items() if k != "currency"} for r in orig_rows]
    del_totals = compute_trading_portfolio_totals(rows_deleted_curr)
    assert del_totals["totalCash"] is None and del_totals["grossExposure"] is None and del_totals["currency"] is None
    assert del_totals["currency_status"] == "unknown"

    rows_unknown_curr = [{**r, "currency": "UNKNOWN"} for r in orig_rows]
    unk_totals = compute_trading_portfolio_totals(rows_unknown_curr)
    assert unk_totals["totalCash"] is None and unk_totals["grossExposure"] is None and unk_totals["currency"] is None
    assert unk_totals["currency_status"] == "unknown"

    def _run_fail(name: str, mutator, *, expected_code: str):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        pb_data = sc["after_snapshot"]["portfolio_book"]["data"]
        mutator(pb_data)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        assert all(
            a["status"] == "failed" and a["code"] == expected_code
            for a in report["accounts"]
        ), (name, report)

    # Exact Codex counterexample 3a: all rows delete currency, data/summary currency=None, totalCash=257773.47 -> exit 1.
    _run_fail(
        "r14_f3_all_rows_deleted_currency_numeric_total_cash",
        lambda pb_data: (
            [r.pop("currency", None) for r in pb_data["persona_breakdown"]],
            pb_data.__setitem__("currency", None),
            pb_data["summary"].update({"currency": None, "pnl_currency": None}),
        ),
        expected_code="bff_portfolio_book_total_cash_mismatch",
    )

    # Exact Codex counterexample 3b: all rows currency="UNKNOWN", data/summary currency=None, totalCash=257773.47 -> exit 1.
    _run_fail(
        "r14_f3_all_rows_unknown_currency_numeric_total_cash",
        lambda pb_data: (
            [r.__setitem__("currency", "UNKNOWN") for r in pb_data["persona_breakdown"]],
            pb_data.__setitem__("currency", None),
            pb_data["summary"].update({"currency": None, "pnl_currency": None}),
        ),
        expected_code="bff_portfolio_book_total_cash_mismatch",
    )

    # Exact Codex counterexample 3c: original scenario with grossExposure=0 and summary.gross_exposure=0 -> exit 1.
    _run_fail(
        "r14_f3_gross_exposure_both_zero_vs_43000",
        lambda pb_data: (
            pb_data.__setitem__("grossExposure", 0.0),
            pb_data["summary"].__setitem__("gross_exposure", 0.0),
        ),
        expected_code="bff_portfolio_book_scope_mismatch",
    )

    # Counterexample 3d: portfolio_value present on all rows, mismatched totalNav / leverage -> exit 1.
    def _mutate_wrong_nav(pb_data: dict):
        for r in pb_data["persona_breakdown"]:
            r["portfolio_value"] = round(float(r["cash"]) + float(r["gross_exposure"]), 6)
        pb_data["grossExposure"] = 43000.0
        pb_data["summary"]["gross_exposure"] = 43000.0
        pb_data["totalNav"] = 100000.0
        pb_data["summary"]["total_nav"] = 100000.0

    _run_fail("r14_f3_wrong_total_nav", _mutate_wrong_nav, expected_code="bff_portfolio_book_scope_mismatch")

    def _mutate_wrong_leverage(pb_data: dict):
        for r in pb_data["persona_breakdown"]:
            r["portfolio_value"] = round(float(r["cash"]) + float(r["gross_exposure"]), 6)
        total_nav = round(sum(float(r["portfolio_value"]) for r in pb_data["persona_breakdown"]), 6)
        pb_data["grossExposure"] = 43000.0
        pb_data["summary"]["gross_exposure"] = 43000.0
        pb_data["totalNav"] = total_nav
        pb_data["summary"]["total_nav"] = total_nav
        pb_data["leverage"] = 0.0
        pb_data["summary"]["leverage"] = 0.0

    _run_fail("r14_f3_wrong_leverage", _mutate_wrong_leverage, expected_code="bff_portfolio_book_scope_mismatch")

    # Positive controls: deleted / UNKNOWN currency with legal null totals -> exit 0.
    for tag, row_curr_val in (("deleted", None), ("unknown", "UNKNOWN")):
        sub_ok_null = tmp_path / f"r14_f3_{tag}_currency_legal_null_ok"
        sc_ok_null = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok_null))
        pb_null = sc_ok_null["after_snapshot"]["portfolio_book"]["data"]
        for r in pb_null["persona_breakdown"]:
            if row_curr_val is None:
                r.pop("currency", None)
            else:
                r["currency"] = row_curr_val
        pb_null.update({"currency": None, "totalCash": None, "grossExposure": None})
        pb_null["summary"].update({
            "currency": None,
            "pnl_currency": None,
            "total_cash": None,
            "gross_exposure": None,
        })
        res_ok_null = _run_continuity_cli(sub_ok_null, sc_ok_null)
        assert res_ok_null.returncode == 0, res_ok_null.stdout + res_ok_null.stderr
        assert json.loads(res_ok_null.stdout)["complete_proof"] is True

    # Positive control: original scenario with exact formal totals (43000.0 grossExposure, totalNav, leverage) -> exit 0.
    sub_ok_num = tmp_path / "r14_f3_formal_numeric_totals_ok"
    sc_ok_num = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok_num))
    pb_num = sc_ok_num["after_snapshot"]["portfolio_book"]["data"]
    for r in pb_num["persona_breakdown"]:
        r["portfolio_value"] = round(float(r["cash"]) + float(r["gross_exposure"]), 6)
    exp_nav = round(sum(float(r["portfolio_value"]) for r in pb_num["persona_breakdown"]), 6)
    exp_lev = round(43000.0 / exp_nav, 6)
    pb_num.update({"grossExposure": 43000.0, "totalNav": exp_nav, "leverage": exp_lev})
    pb_num["summary"].update({"gross_exposure": 43000.0, "total_nav": exp_nav, "leverage": exp_lev})
    res_ok_num = _run_continuity_cli(sub_ok_num, sc_ok_num)
    assert res_ok_num.returncode == 0, res_ok_num.stdout + res_ok_num.stderr
    assert json.loads(res_ok_num.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_enforces_top_level_pnl_as_of(tmp_path):
    """Covers PR #8916 round-15 finding (1): read formal top-level pnl_as_of and reject cross-source time conflicts."""
    from services.telemetry.ingest_svc import CanonicalFillHistoryReader

    def _qh_top_level_pnl_snap(
        *,
        top_pnl_as_of: str | None = None,
        metrics_pnl_as_of: str | None = None,
        valuation_as_of: str | None = None,
        created_at: str = "2026-12-10T04:00:00Z",
        fill_count: int = 2,
        cash: float = 100439.29,
        open_position_count: int = 0,
        pnl: float = 439.29,
    ) -> dict:
        meta = {
            "runtime_binding_id": "rb-qh-new",
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qh",
                "deployment_mode": "paper",
            },
        }
        if valuation_as_of is not None:
            meta["valuation_as_of"] = valuation_as_of
        metrics = {
            "initial_cash": 100000.0,
            "cash": cash,
            "fill_count": fill_count,
            "open_position_count": open_position_count,
            "pnl": pnl,
        }
        if metrics_pnl_as_of is not None:
            metrics["pnl_as_of"] = metrics_pnl_as_of
        snap = {
            "event_id": "ev-qh-snap-top",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-qh-new",
            "runtime_binding_id": "rb-qh-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "deployment_stage": "paper",
            "created_at": created_at,
            "metadata": meta,
            "metrics": metrics,
        }
        if top_pnl_as_of is not None:
            snap["pnl_as_of"] = top_pnl_as_of
        return snap

    def _run_qh_fail(name: str, snap_obj: dict, *, via_reader: bool = False, expected_code: str):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        qh_hist = sc["after_snapshot"]["histories"]["rt-ad81501b"]
        if via_reader:
            raw_events = [*qh_hist["events"], snap_obj]

            class _Source:
                def paper_account_snapshot(self, binding_ids, tenant_id):
                    return {"complete": True, "events": [dict(e) for e in raw_events]}

            rebuilt = CanonicalFillHistoryReader(None, _Source()).complete_paper_account_history(
                qh_hist["bindings"][-1], sc["after_snapshot"]["bindings"],
            )
            assert rebuilt["complete"] is True
            assert "pnl_as_of" in rebuilt["pnl_snapshots"]["rb-qh-new"]
            sc["after_snapshot"]["histories"]["rt-ad81501b"] = rebuilt
        else:
            qh_hist["pnl_snapshots"] = {"rb-qh-new": snap_obj}
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-ad81501b"] == {
            "runtime_id": "rt-ad81501b",
            "status": "failed",
            "code": expected_code,
        }, (name, report)
        assert by_rt["rt-3b65a843"]["status"] == "passed"
        assert by_rt["rt-3252fa75"]["status"] == "passed"

    # Exact Codex counterexample 1a (direct & via CanonicalFillHistoryReader):
    # top-level pnl_as_of=01:00Z, no metrics.pnl_as_of, no metadata.valuation_as_of, borrows 02:00Z sell -> exit 1.
    for via_reader in (False, True):
        _run_qh_fail(
            f"r15_f1_top_pnl_as_of_01z_borrows_02z_reader_{via_reader}",
            _qh_top_level_pnl_snap(top_pnl_as_of="2026-12-10T01:00:00Z"),
            via_reader=via_reader,
            expected_code="committed_fill_history_gap",
        )

    # Counterexample 1b: top-level pnl_as_of conflicts with metadata.valuation_as_of or metrics.pnl_as_of -> exit 1.
    _run_qh_fail(
        "r15_f1_top_vs_meta_valuation_conflict",
        _qh_top_level_pnl_snap(
            top_pnl_as_of="2026-12-10T01:00:00Z",
            valuation_as_of="2026-12-10T02:00:00Z",
        ),
        expected_code="history_checkpoint_mismatch",
    )
    _run_qh_fail(
        "r15_f1_top_vs_metrics_pnl_as_of_conflict",
        _qh_top_level_pnl_snap(
            top_pnl_as_of="2026-12-10T01:00:00Z",
            metrics_pnl_as_of="2026-12-10T02:00:00Z",
        ),
        expected_code="history_checkpoint_mismatch",
    )

    # Counterexample 1c: top-level pnl_as_of=01:00Z with 01:00Z state but created_at=04:00Z after 02:00Z fill -> exit 1.
    _run_qh_fail(
        "r15_f1_stale_top_pnl_as_of_after_02z_fill",
        _qh_top_level_pnl_snap(
            top_pnl_as_of="2026-12-10T01:00:00Z",
            created_at="2026-12-10T04:00:00Z",
            fill_count=1,
            cash=89985.75,
            open_position_count=1,
            pnl=-14.25,
        ),
        expected_code="history_checkpoint_time_mismatch",
    )

    # Unverifiable exit 77: top-level pnl_as_of and created_at both 11:00Z (> after_captured_at 10:00Z) -> exit 77.
    sub_77 = tmp_path / "r15_f1_top_pnl_as_of_unaligned_77"
    sc_77 = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_77))
    sc_77["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_top_level_pnl_snap(
            top_pnl_as_of="2026-12-10T11:00:00Z",
            created_at="2026-12-10T11:00:00Z",
        ),
    }
    res_77 = _run_continuity_cli(sub_77, sc_77)
    assert res_77.returncode == 77, res_77.stdout + res_77.stderr
    rep_77 = json.loads(res_77.stdout)
    assert {a["runtime_id"]: a for a in rep_77["accounts"]}["rt-ad81501b"] == {
        "runtime_id": "rt-ad81501b",
        "status": "unverifiable",
        "code": "snapshot_time_unaligned",
    }

    # Positive control: formal top-level pnl_as_of (no metadata.valuation_as_of) on rb-qh-new (02Z) and carried flat rb-cc-new (12/03 02Z) -> exit 0.
    sub_ok = tmp_path / "r15_f1_top_pnl_as_of_carried_flat_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    sc_ok["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {
        "rb-qh-new": _qh_top_level_pnl_snap(top_pnl_as_of="2026-12-10T02:00:00Z"),
    }
    sc_ok["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"] = {
        "rb-cc-new": {
            "event_id": "ev-cc-snap-top",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-cc-new",
            "runtime_binding_id": "rb-cc-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3252fa75",
            "capital_pool_id": "pool-cc",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T04:00:00Z",
            "pnl_as_of": "2026-12-03T02:00:00Z",
            "metadata": {
                "runtime_binding_id": "rb-cc-new",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3252fa75",
                    "capital_pool_id": "pool-cc",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 100395.45,
                "fill_count": 2,
                "open_position_count": 0,
                "pnl": 395.45,
            },
        },
    }
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True


def test_paper_ledger_replacement_continuity_verifies_per_binding_event_and_checkpoint_identity(tmp_path):
    """Covers PR #8916 round-15 finding (2): enforce per-binding governance/artifact identity on events & checkpoints."""
    def _gov_for_binding(binding_id: str) -> dict[str, str]:
        return {
            "persona_capital_binding_id": f"pcb-{binding_id.rsplit('-', 1)[0]}",
            "plan_id": f"plan-{binding_id}",
            "artifact_id": f"art-{binding_id}",
            "artifact_version": "2.0.0" if binding_id.endswith("-new") else "1.0.0",
        }

    def _populate_per_binding_gov(sc: dict) -> None:
        for snap_key in ("before_snapshot", "after_snapshot"):
            snap = sc[snap_key]
            for b in snap["bindings"]:
                b.update(_gov_for_binding(b["binding_id"]))
            for hist in snap["histories"].values():
                for hb in hist["bindings"]:
                    hb.update(_gov_for_binding(hb["binding_id"]))
                for ev in hist["events"]:
                    bid = ev["binding_id"]
                    gov = _gov_for_binding(bid)
                    ev.update(gov)
                    ev["target"] = {
                        "registry_id": gov["artifact_id"],
                        "artifact_version": gov["artifact_version"],
                        "promotion_state": "paper",
                    }
        qh_snap = {
            "event_id": "ev-qh-snap-gov",
            "event_type": "pnl_snapshot",
            "binding_id": "rb-qh-new",
            "runtime_binding_id": "rb-qh-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T04:00:00Z",
            "pnl_as_of": "2026-12-10T02:00:00Z",
            **_gov_for_binding("rb-qh-new"),
            "target": {
                "registry_id": "art-rb-qh-new",
                "artifact_version": "2.0.0",
                "promotion_state": "paper",
            },
            "metadata": {
                "runtime_binding_id": "rb-qh-new",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-ad81501b",
                    "capital_pool_id": "pool-qh",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 100439.29,
                "fill_count": 2,
                "open_position_count": 0,
                "pnl": 439.29,
            },
        }
        sc["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {"rb-qh-new": qh_snap}

    # Positive control: one authorization per forward chain, distinct plans/artifacts/versions, matching events/snapshots -> exit 0.
    sub_ok = tmp_path / "r15_f2_distinct_binding_gov_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    _populate_per_binding_gov(sc_ok)
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True

    # Exact Codex counterexamples: mutate one governance field at a time on ev-qh-2 or rb-qh-new pnl_snapshot
    # while leaving both catalog and history.bindings untouched -> exit 1 history_attribution_mismatch.
    mutations = [
        ("ev_pcb", lambda qh: qh["events"][1].__setitem__("persona_capital_binding_id", "pcb-rb-cc-new")),
        ("ev_plan", lambda qh: qh["events"][1].__setitem__("plan_id", "plan-rb-cc-new")),
        ("ev_artifact_id", lambda qh: qh["events"][1].__setitem__("artifact_id", "art-rb-cc-new")),
        ("ev_artifact_version", lambda qh: qh["events"][1].__setitem__("artifact_version", "9.9.9")),
        ("ev_target_registry_id", lambda qh: qh["events"][1]["target"].__setitem__("registry_id", "art-rb-cc-new")),
        ("snap_pcb", lambda qh: qh["pnl_snapshots"]["rb-qh-new"].__setitem__("persona_capital_binding_id", "pcb-rb-cc-new")),
        ("snap_plan", lambda qh: qh["pnl_snapshots"]["rb-qh-new"].__setitem__("plan_id", "plan-rb-cc-new")),
        ("snap_artifact_id", lambda qh: qh["pnl_snapshots"]["rb-qh-new"].__setitem__("artifact_id", "art-rb-cc-new")),
        ("snap_artifact_version", lambda qh: qh["pnl_snapshots"]["rb-qh-new"].__setitem__("artifact_version", "9.9.9")),
    ]
    for name, mutator in mutations:
        sub = tmp_path / f"r15_f2_{name}"
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        _populate_per_binding_gov(sc)
        mutator(sc["after_snapshot"]["histories"]["rt-ad81501b"])
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-ad81501b"] == {
            "runtime_id": "rt-ad81501b",
            "status": "failed",
            "code": "history_attribution_mismatch",
        }, (name, report)
        assert by_rt["rt-3b65a843"]["status"] == "passed"
        assert by_rt["rt-3252fa75"]["status"] == "passed"


def test_paper_ledger_replacement_continuity_verifies_pending_fill_redelivery_metadata(tmp_path):
    """Covers PR #8916 round-15 finding (3): inspect replay-affecting metadata on same-ID pending fill redeliveries."""
    from services.execution.lean_runtime.paper_runtime import OrderEvent, paper_account_state_filename

    def _qh_ev2_order_dict(ev_qh2: dict) -> dict:
        ev_meta = dict(ev_qh2["metadata"])
        qty = float(ev_qh2["metrics"]["fill_quantity"])
        px = float(ev_qh2["metrics"]["fill_price"])
        return OrderEvent(
            event_type="paper_fill_simulated",
            symbol=str(ev_meta["symbol"]),
            quantity=qty,
            fill_price=px,
            action="sell",
            submitted_to_broker=False,
            metadata=ev_meta,
            created_at=ev_qh2["created_at"],
            event_id=ev_qh2["event_id"],
        ).to_dict()

    def _write_qh_pending(sc: dict, rec: dict) -> tuple[Path, bytes]:
        qh_binding = sc["after_snapshot"]["bindings"][5]
        assert qh_binding["binding_id"] == "rb-qh-new"
        qh_path = sc["after_root"] / paper_account_state_filename(qh_binding)
        payload = json.loads(qh_path.read_text(encoding="utf-8"))
        payload["pending_fill_publications"] = [rec]
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        qh_path.write_bytes(raw)
        return qh_path, raw

    # Positive control: exact same-account redelivery of ev-qh-2 -> exit 0, after_fill_count == 2, file untouched.
    sub_ok = tmp_path / "r15_f3_exact_redelivery_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    ev_qh2_ok = sc_ok["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]
    qh_path_ok, written_ok = _write_qh_pending(sc_ok, _qh_ev2_order_dict(ev_qh2_ok))
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    rep_ok = json.loads(res_ok.stdout)
    assert rep_ok["status"] == "passed" and rep_ok["complete_proof"] is True
    assert {a["runtime_id"]: a for a in rep_ok["accounts"]}["rt-ad81501b"]["after_fill_count"] == 2
    assert qh_path_ok.read_bytes() == written_ok

    # Exact Codex counterexamples + additional replay-affecting metadata mutations -> exit 1.
    mutations = [
        ("meta_symbol_0050", lambda rec: rec["metadata"].__setitem__("symbol", "0050.TWSE")),
        ("meta_fee_9999", lambda rec: rec["metadata"].__setitem__("fee", 9999.0)),
        ("meta_tax_9999", lambda rec: rec["metadata"].__setitem__("tax", 9999.0)),
        ("meta_fee_omitted", lambda rec: rec["metadata"].pop("fee", None)),
        ("meta_order_type_limit", lambda rec: rec["metadata"].__setitem__("order_type", "limit")),
        ("meta_paper_account_stripped", lambda rec: rec["metadata"].pop("paper_account", None)),
        ("meta_ledger_fill_count_stripped", lambda rec: rec["metadata"].pop("ledger_fill_count", None)),
        ("meta_binding_effective_at_conflict", lambda rec: rec["metadata"].__setitem__(
            "runtime_binding_effective_at", "2026-12-10T03:00:00Z")),
    ]
    for name, mutator in mutations:
        sub = tmp_path / f"r15_f3_{name}"
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        ev_qh2 = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]
        rec = _qh_ev2_order_dict(ev_qh2)
        mutator(rec)
        qh_path, written = _write_qh_pending(sc, rec)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-ad81501b"] == {
            "runtime_id": "rt-ad81501b",
            "status": "failed",
            "code": (
                "binding_effective_at_mismatch" if name == "meta_binding_effective_at_conflict"
                else "ledger_pending_fill_publication_mismatch"
            ),
        }, (name, report)
        assert by_rt["rt-3b65a843"]["status"] == "passed"
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert qh_path.read_bytes() == written


def test_paper_ledger_replacement_continuity_verifies_pending_performance_pair_facts(tmp_path):
    """Covers PR #8916 round-15 finding (4): verify pending_performance_pair attribution and time-aligned ledger facts."""
    from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm, paper_account_state_filename

    def _build_valid_qh_pair(*, valuation_as_of: str = "2026-12-10T03:00:00Z", staged_at: str = "2026-12-10T03:00:00Z") -> dict:
        pair_id = "11111111-1111-4111-8111-111111111111"
        base_meta = {
            "runtime_package": "paper_execution_runtime",
            "runtime_binding_id": "rb-qh-new",
            "is_real_order": False,
            "is_real_capital": False,
            "capital_scale_pct": 0,
            "valuation_as_of": valuation_as_of,
            "position_facts": [],
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qh",
                "deployment_mode": "paper",
            },
            "performance_pair_id": pair_id,
        }
        common_metrics = {
            "initial_cash": 100000.0,
            "cash": 100439.29,
            "portfolio_value": 100439.29,
            "fill_count": 2,
            "open_position_count": 0,
            "valuation_mark_count": 0,
        }
        pnl_payload = {
            "event_id": "22222222-2222-4222-8222-222222222222",
            "event_type": "pnl_snapshot",
            "created_at": staged_at,
            "execution_mode": "paper",
            "environment": "paper",
            "deployment_stage": "paper",
            "binding_id": "rb-qh-new",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "pnl_as_of": valuation_as_of,
            "metrics": {"pnl": 439.29, **common_metrics},
            "metadata": {**base_meta, "performance_pair_leg": "pnl_snapshot"},
        }
        dd_payload = {
            "event_id": "33333333-3333-4333-8333-333333333333",
            "event_type": "drawdown_snapshot",
            "created_at": staged_at,
            "execution_mode": "paper",
            "environment": "paper",
            "deployment_stage": "paper",
            "binding_id": "rb-qh-new",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh",
            "drawdown_as_of": valuation_as_of,
            "metrics": {"drawdown_pct": 0.0, **common_metrics},
            "metadata": {**base_meta, "performance_pair_leg": "drawdown_snapshot"},
        }
        pair = {
            "schema_version": "paper_performance_pair.v1",
            "pair_id": pair_id,
            "binding_id": "rb-qh-new",
            "valuation_as_of": valuation_as_of,
            "staged_at": staged_at,
            "next_window": {
                "schema_version": "rolling_drawdown.v1",
                "values": [{"as_of": valuation_as_of, "portfolio_value": 100439.29}],
                "latest_as_of": valuation_as_of,
            },
            "events": {
                "pnl_snapshot": {"payload": pnl_payload, "acked": False},
                "drawdown_snapshot": {"payload": dd_payload, "acked": False},
            },
        }
        PaperExecutionAlgorithm._validated_performance_pair(pair, binding_id="rb-qh-new")
        return pair

    def _write_qh_pair(sc: dict, pair: dict) -> tuple[Path, bytes]:
        qh_binding = sc["after_snapshot"]["bindings"][5]
        qh_path = sc["after_root"] / paper_account_state_filename(qh_binding)
        payload = json.loads(qh_path.read_text(encoding="utf-8"))
        payload["pending_performance_pair"] = pair
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        qh_path.write_bytes(raw)
        return qh_path, raw

    # Positive control: valid 03:00Z pending_performance_pair (matching PaperExecutionRuntime shape) -> exit 0.
    sub_ok = tmp_path / "r15_f4_valid_pair_ok"
    sc_ok = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_ok))
    qh_path_ok, written_ok = _write_qh_pair(sc_ok, _build_valid_qh_pair())
    res_ok = _run_continuity_cli(sub_ok, sc_ok)
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
    assert json.loads(res_ok.stdout)["complete_proof"] is True
    assert qh_path_ok.read_bytes() == written_ok

    for name, declared, expected in (
        ("same_instant_offset", "2026-12-09T18:00:00+08:00", (0, True)),
        ("conflict", "2026-12-10T04:00:00Z", (1, False)),
        ("unreadable", "not-a-time", (77, False)),
    ):
        for leg_name in ("pnl_snapshot", "drawdown_snapshot"):
            sub_eff = tmp_path / f"pair_effective_at_{name}_{leg_name}"
            sc_eff = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_eff))
            pair_eff = _build_valid_qh_pair()
            pair_eff["events"][leg_name]["payload"]["metadata"]["runtime_binding_effective_at"] = declared
            _write_qh_pair(sc_eff, pair_eff)
            res_eff = _run_continuity_cli(sub_eff, sc_eff)
            report_eff = json.loads(res_eff.stdout)
            assert (res_eff.returncode, report_eff["complete_proof"]) == expected, (name, leg_name, report_eff)

    # Exact Codex counterexamples -> exit 1 ledger_pending_performance_pair_mismatch, ledger file untouched.
    def _set_cc_top(leg_name: str):
        def _mut(pair: dict) -> None:
            pair["events"][leg_name]["payload"].update({
                "runtime_id": "rt-3252fa75",
                "capital_pool_id": "pool-cc",
            })
        return _mut

    def _set_cc_pa(leg_name: str):
        def _mut(pair: dict) -> None:
            pair["events"][leg_name]["payload"]["metadata"]["paper_account"].update({
                "runtime_id": "rt-3252fa75",
                "capital_pool_id": "pool-cc",
            })
        return _mut

    def _set_reset_metrics(leg_name: str):
        def _mut(pair: dict) -> None:
            m = pair["events"][leg_name]["payload"]["metrics"]
            m.update({"fill_count": 0, "cash": 100000.0, "portfolio_value": 100000.0})
            if leg_name == "pnl_snapshot":
                m["pnl"] = 0.0
        return _mut

    mutations = [
        ("pnl_leg_wrong_runtime_pool", _set_cc_top("pnl_snapshot")),
        ("dd_leg_wrong_runtime_pool", _set_cc_top("drawdown_snapshot")),
        ("pnl_leg_wrong_paper_account", _set_cc_pa("pnl_snapshot")),
        ("dd_leg_wrong_paper_account", _set_cc_pa("drawdown_snapshot")),
        ("pnl_leg_reset_cash_fill_count", _set_reset_metrics("pnl_snapshot")),
        ("dd_leg_reset_cash_fill_count", _set_reset_metrics("drawdown_snapshot")),
        (
            "cross_leg_cash_discrepancy",
            lambda pair: pair["events"]["drawdown_snapshot"]["payload"]["metrics"].__setitem__("cash", 100000.0),
        ),
    ]
    for name, mutator in mutations:
        sub = tmp_path / f"r15_f4_{name}"
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        pair = _build_valid_qh_pair()
        mutator(pair)
        PaperExecutionAlgorithm._validated_performance_pair(pair, binding_id="rb-qh-new")
        qh_path, written = _write_qh_pair(sc, pair)
        res = _run_continuity_cli(sub, sc)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        report = json.loads(res.stdout)
        assert report["status"] == "failed" and report["complete_proof"] is False, (name, report)
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-ad81501b"] == {
            "runtime_id": "rt-ad81501b",
            "status": "failed",
            "code": "ledger_pending_performance_pair_mismatch",
        }, (name, report)
        assert by_rt["rt-3b65a843"]["status"] == "passed"
        assert by_rt["rt-3252fa75"]["status"] == "passed"
        assert qh_path.read_bytes() == written

    # Cross-account event_id collision inside pending_performance_pair (valid UUID colliding with rb-cc-new pnl_snapshot) -> exit 1 history_event_id_conflict.
    sub_eid = tmp_path / "r15_f4_pair_event_id_collision"
    sc_eid = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_eid))
    shared_uuid = "44444444-4444-4444-8444-444444444444"
    sc_eid["after_snapshot"]["histories"]["rt-3252fa75"]["pnl_snapshots"] = {
        "rb-cc-new": {
            "event_id": shared_uuid,
            "event_type": "pnl_snapshot",
            "binding_id": "rb-cc-new",
            "runtime_binding_id": "rb-cc-new",
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-3252fa75",
            "capital_pool_id": "pool-cc",
            "deployment_stage": "paper",
            "created_at": "2026-12-10T04:00:00Z",
            "pnl_as_of": "2026-12-03T02:00:00Z",
            "metadata": {
                "runtime_binding_id": "rb-cc-new",
                "paper_account": {
                    "tenant_id": "tenant-dev",
                    "runtime_id": "rt-3252fa75",
                    "capital_pool_id": "pool-cc",
                    "deployment_mode": "paper",
                },
            },
            "metrics": {
                "initial_cash": 100000.0,
                "cash": 100395.45,
                "fill_count": 2,
                "open_position_count": 0,
                "pnl": 395.45,
            },
        },
    }
    pair_eid = _build_valid_qh_pair()
    pair_eid["events"]["pnl_snapshot"]["payload"]["event_id"] = shared_uuid
    PaperExecutionAlgorithm._validated_performance_pair(pair_eid, binding_id="rb-qh-new")
    _write_qh_pair(sc_eid, pair_eid)
    res_eid = _run_continuity_cli(sub_eid, sc_eid)
    assert res_eid.returncode == 1, res_eid.stdout + res_eid.stderr
    rep_eid = json.loads(res_eid.stdout)
    assert rep_eid["complete_proof"] is False
    assert rep_eid.get("code") == "history_event_id_conflict"
    by_rt_eid = {a["runtime_id"]: a for a in rep_eid["accounts"]}
    assert by_rt_eid["rt-ad81501b"] == {
        "runtime_id": "rt-ad81501b",
        "status": "failed",
        "code": "history_event_id_conflict",
    }
    assert by_rt_eid["rt-3252fa75"] == {
        "runtime_id": "rt-3252fa75",
        "status": "failed",
        "code": "history_event_id_conflict",
    }
    assert by_rt_eid["rt-3b65a843"]["status"] == "passed"

    # Unverifiable exit 77a: valid pair dated 11:00Z (> after_captured_at 10:00Z) -> exit 77 snapshot_time_unaligned.
    sub_77a = tmp_path / "r15_f4_pair_time_unaligned_77"
    sc_77a = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_77a))
    _write_qh_pair(
        sc_77a,
        _build_valid_qh_pair(valuation_as_of="2026-12-10T11:00:00Z", staged_at="2026-12-10T11:00:00Z"),
    )
    res_77a = _run_continuity_cli(sub_77a, sc_77a)
    assert res_77a.returncode == 77, res_77a.stdout + res_77a.stderr
    assert {a["runtime_id"]: a for a in json.loads(res_77a.stdout)["accounts"]}["rt-ad81501b"] == {
        "runtime_id": "rt-ad81501b",
        "status": "unverifiable",
        "code": "snapshot_time_unaligned",
    }

    # Unverifiable exit 77b: valid 03:00Z pair on successor rb-qh-new with incomplete paper_account (or omitted paper_account & fill_count) -> exit 77 attribution_missing.
    for tag, omit_all_pa in (("partial_pa", False), ("omitted_pa_and_fill_count", True)):
        sub_77b = tmp_path / f"r15_f4_pair_missing_pa_77_{tag}"
        sc_77b = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub_77b))
        pair_77b = _build_valid_qh_pair()
        for leg_name in ("pnl_snapshot", "drawdown_snapshot"):
            leg_p = pair_77b["events"][leg_name]["payload"]
            leg_p["tenant_id"] = "tenant-dev"
            if omit_all_pa:
                leg_p["metadata"].pop("paper_account", None)
                leg_p["metrics"].pop("fill_count", None)
            else:
                leg_p["metadata"]["paper_account"].pop("tenant_id", None)
        _write_qh_pair(sc_77b, pair_77b)
        res_77b = _run_continuity_cli(sub_77b, sc_77b)
        assert res_77b.returncode == 77, (tag, res_77b.stdout + res_77b.stderr)
        assert {a["runtime_id"]: a for a in json.loads(res_77b.stdout)["accounts"]}["rt-ad81501b"] == {
            "runtime_id": "rt-ad81501b",
            "status": "unverifiable",
            "code": "attribution_missing",
        }


def test_paper_ledger_pending_fill_redelivery_keeps_futures_records_and_rejects_kind_change():
    """A pending stock-future fill is loadable by the runtime; only a kind change against history conflicts."""
    mod = _load_paper_ledger_probe()
    identity = {
        "tenant_id": "tenant-dev", "runtime_id": "rt-fut",
        "capital_pool_id": "pool-fut", "deployment_mode": "paper",
    }
    meta = {"kind": "stock_future", "instrument_id": "ssf:2330:202612", "multiplier": 2000.0, "fee": 20.0, "tax": 4.0}
    record = {
        "event_id": "ev-fut-1", "event_type": "paper_fill_simulated", "symbol": "2330.TWSE",
        "quantity": 1.0, "fill_price": 1000.0, "action": "buy", "submitted_to_broker": False,
        "broker_submission_status": None, "metadata": meta, "created_at": "2026-12-02T02:00:00Z",
    }
    mod._validate_pending_fill_publication_record(record, identity=identity, ids=["rb-fut"])

    event = {
        "event_id": "ev-fut-1", "symbol": "2330.TWSE", "created_at": record["created_at"],
        "metadata": dict(meta), "metrics": {"fill_quantity": 1.0, "fill_price": 1000.0},
    }
    event_ts = mod._parse_utc_timestamp(event["created_at"])
    mod._check_pending_fill_matches_history_event(record, event_ts, event)
    cash_record = {**record, "metadata": {"fee": 20.0, "tax": 4.0}}
    with pytest.raises(ValueError, match="paper_account_probe_load_state_mismatch"):
        mod._check_pending_fill_matches_history_event(cash_record, event_ts, event)


def _qh_valuation_leg(leg_name: str, *, valuation_as_of: str, recorded_at: str, stale: bool = False) -> dict:
    """A rt-ad81501b performance event, before (stale) or after the 02:00Z exit fill."""
    pnl = leg_name == "pnl_snapshot"
    cash = 89985.75 if stale else 100439.29
    value = 99985.75 if stale else 100439.29
    metrics = {
        "initial_cash": 100000.0,
        "cash": cash,
        "portfolio_value": value,
        "fill_count": 1 if stale else 2,
        "open_position_count": 1 if stale else 0,
        "valuation_mark_count": 1 if stale else 0,
        **({"pnl": value - 100000.0} if pnl else {"drawdown_pct": 0.0}),
    }
    return {
        "event_id": "22222222-2222-4222-8222-222222222222" if pnl else "33333333-3333-4333-8333-333333333333",
        "event_type": leg_name,
        "created_at": recorded_at,
        "execution_mode": "paper",
        "environment": "paper",
        "deployment_stage": "paper",
        "binding_id": "rb-qh-new",
        "runtime_id": "rt-ad81501b",
        "capital_pool_id": "pool-qh",
        ("pnl_as_of" if pnl else "drawdown_as_of"): valuation_as_of,
        "metrics": metrics,
        "metadata": {
            "runtime_package": "paper_execution_runtime",
            "runtime_binding_id": "rb-qh-new",
            "ledger_initial_cash": 100000.0,
            "valuation_as_of": valuation_as_of,
            "performance_pair_id": "11111111-1111-4111-8111-111111111111",
            "performance_pair_leg": leg_name,
            "paper_account": {
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qh",
                "deployment_mode": "paper",
            },
        },
    }


def _qh_outbox(*, valuation_as_of: str, staged_at: str, stale: bool = False, pnl_acked: bool = False) -> dict:
    legs = {
        name: _qh_valuation_leg(name, valuation_as_of=valuation_as_of, recorded_at=staged_at, stale=stale)
        for name in ("pnl_snapshot", "drawdown_snapshot")
    }
    return {
        "schema_version": "paper_performance_pair.v1",
        "pair_id": "11111111-1111-4111-8111-111111111111",
        "binding_id": "rb-qh-new",
        "valuation_as_of": valuation_as_of,
        "staged_at": staged_at,
        "next_window": {
            "schema_version": "rolling_drawdown.v1",
            "values": [{"as_of": valuation_as_of, "portfolio_value": legs["pnl_snapshot"]["metrics"]["portfolio_value"]}],
            "latest_as_of": valuation_as_of,
        },
        "events": {
            "pnl_snapshot": {"payload": legs["pnl_snapshot"], "acked": pnl_acked},
            "drawdown_snapshot": {"payload": legs["drawdown_snapshot"], "acked": False},
        },
    }


def _r17_run(sub: Path, *, snapshot: dict | None = None, outbox: dict | None = None, mutate=None):
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
    after = sc["after_snapshot"]
    if snapshot is not None:
        after["histories"]["rt-ad81501b"]["pnl_snapshots"] = {"rb-qh-new": snapshot}
    if outbox is not None:
        path = sc["after_root"] / paper_account_state_filename(after["bindings"][5])
        ledger = json.loads(path.read_text(encoding="utf-8"))
        ledger["pending_performance_pair"] = outbox
        path.write_text(json.dumps(ledger), encoding="utf-8")
    if mutate is not None:
        mutate(sc)
    return sc, _run_continuity_cli(sub, sc)


def _r17_assert_pass(res) -> None:
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["complete_proof"] is True


def _r17_assert_fail(res, *codes: str) -> None:
    assert res.returncode == 1, res.stdout + res.stderr
    assert any(code in res.stdout for code in codes), res.stdout


def test_paper_ledger_replacement_continuity_requires_fills_committed_before_the_record(tmp_path):
    """PR #8916 round-16 (1): sharing the valuation second does not hide an already committed fill."""
    times = {"valuation_as_of": "2026-12-10T02:00:00Z"}
    for stale in (False, True):
        _sc, res = _r17_run(
            tmp_path / f"checkpoint_{stale}",
            snapshot={
                "tenant_id": "tenant-dev",
                **_qh_valuation_leg("pnl_snapshot", recorded_at="2026-12-10T04:00:00Z", stale=stale, **times),
            },
        )
        if stale:
            _r17_assert_fail(res, "history_checkpoint_mismatch")
        else:
            _r17_assert_pass(res)
        _sc, res = _r17_run(
            tmp_path / f"outbox_{stale}",
            outbox=_qh_outbox(staged_at="2026-12-10T04:00:00Z", stale=stale, **times),
        )
        if stale:
            _r17_assert_fail(res, "ledger_pending_performance_pair_mismatch")
        else:
            _r17_assert_pass(res)


def test_paper_ledger_replacement_continuity_accepts_owner_tenant_stamped_redelivery(tmp_path):
    """PR #8916 round-16 (2): owner-added tenant_id is not a conflict; a foreign tenant or changed fact is."""
    from services.telemetry.auth import bind_event_tenant

    outbox = _qh_outbox(
        valuation_as_of="2026-12-10T03:00:00Z", staged_at="2026-12-10T03:00:00Z", pnl_acked=True,
    )
    leg = outbox["events"]["pnl_snapshot"]["payload"]
    assert "tenant_id" not in leg
    admitted = bind_event_tenant(leg, "tenant-dev")

    sub = tmp_path / "same_tenant"
    sc, res = _r17_run(sub, snapshot=admitted, outbox=outbox)
    _r17_assert_pass(res)
    single = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parent.parent / "acceptance" / "probes" / "paper-ledger-carry-across-bindings"),
            "--snapshot", str(sub / "after_snapshot.json"), "--state-root", str(sc["after_root"]),
        ],
        env={"PATH": os.environ.get("PATH", "")}, capture_output=True, text=True, timeout=30, check=False,
    )
    assert single.returncode == 0, single.stdout + single.stderr

    for name, changed in (
        ("foreign_tenant", {**admitted, "tenant_id": "tenant-other"}),
        ("changed_fact", {**admitted, "metrics": {**admitted["metrics"], "valuation_mark_count": 1}}),
    ):
        _sc, res = _r17_run(tmp_path / name, snapshot=changed, outbox=outbox)
        assert res.returncode == 1, name + res.stdout + res.stderr


def test_paper_ledger_replacement_continuity_rejects_contradicting_formal_sources(tmp_path):
    """PR #8916 round-16 (3): envelope, environment, authority and symbol claims must agree."""
    consistent = {
        "correlation_envelope": {"tenant_id": "tenant-dev", "environment": "paper"},
        "environment": "paper",
        "authority_refs": {"persona_id": "persona-qh", "runtime_mode": "paper"},
        "symbol": "2330.TWSE",
    }
    conflicts = {
        "envelope_tenant": {"correlation_envelope": {"tenant_id": "tenant-other", "environment": "paper"}},
        "envelope_environment": {"correlation_envelope": {"tenant_id": "tenant-dev", "environment": "live"}},
        "environment": {"environment": "live"},
        "persona": {"authority_refs": {"persona_id": "persona-cc"}},
        "runtime_mode": {"authority_refs": {"runtime_mode": "live"}},
        "symbol": {"symbol": "0050.TWSE"},
    }
    for name, patch in {"consistent": consistent, **conflicts}.items():
        def _mutate(sc, patch=patch):
            sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1].update(patch)

        _sc, res = _r17_run(tmp_path / f"fill_{name}", mutate=_mutate)
        if name == "consistent":
            _r17_assert_pass(res)
        else:
            _r17_assert_fail(res, "history_attribution_mismatch")

    times = {"valuation_as_of": "2026-12-10T03:00:00Z"}
    for name in ("envelope_tenant", "environment", "persona"):
        snapshot = _qh_valuation_leg("pnl_snapshot", recorded_at="2026-12-10T03:00:00Z", **times)
        snapshot.update(tenant_id="tenant-dev", **conflicts[name])
        _sc, res = _r17_run(tmp_path / f"checkpoint_{name}", snapshot=snapshot)
        _r17_assert_fail(res, "history_attribution_mismatch")
        outbox = _qh_outbox(staged_at="2026-12-10T03:00:00Z", **times)
        outbox["events"]["drawdown_snapshot"]["payload"].update(conflicts[name])
        _sc, res = _r17_run(tmp_path / f"outbox_{name}", outbox=outbox)
        _r17_assert_fail(res, "ledger_pending_performance_pair_mismatch")


def test_paper_ledger_replacement_continuity_checks_trading_pulse_governance_refs(tmp_path):
    """PR #8916 round-16 (4): plan_ref/artifact_ref must match the binding's declared identity."""

    def _declare(borrow: str | None):
        def _mutate(sc):
            def _gov(bid: str) -> dict:
                return {"plan_id": f"plan-{bid}", "artifact_id": f"artifact-{bid}", "artifact_version": f"v-{bid}"}

            for snapshot in (sc["before_snapshot"], sc["after_snapshot"]):
                bindings = list(snapshot["bindings"])
                for history in snapshot["histories"].values():
                    bindings.extend(history["bindings"])
                for binding in bindings:
                    binding.update(_gov(binding["binding_id"]))
                for row in snapshot["trading_pulse"]["data"]["runtime_rows"]:
                    bid = row.get("runtime_binding_id") or row.get("binding_id")
                    gov = _gov(bid)
                    if borrow and snapshot is sc["after_snapshot"] and bid == "rb-qh-new":
                        other = _gov("rb-cc-new")
                        for field in (("plan_id",) if borrow == "plan_ref" else ("artifact_id", "artifact_version")):
                            gov[field] = other[field]
                    row["plan_ref"] = {"plan_id": gov["plan_id"]}
                    row["artifact_ref"] = {key: gov[key] for key in ("artifact_id", "artifact_version")}

        return _mutate

    _sc, res = _r17_run(tmp_path / "own_refs", mutate=_declare(None))
    _r17_assert_pass(res)
    for borrow in ("plan_ref", "artifact_ref"):
        _sc, res = _r17_run(tmp_path / borrow, mutate=_declare(borrow))
        _r17_assert_fail(res, "bff_attribution_mismatch")


def test_paper_ledger_replacement_continuity_checks_redelivery_owner_and_own_envelope(tmp_path):
    """Covers PR #8916 round-17: redelivery ownership, this-event envelope, missing vs. conflict."""
    from services.execution.lean_runtime.paper_runtime import OrderEvent, paper_account_state_filename
    import copy

    from services.trade_journey.correlation_envelope import SCHEMA_VERSION, propagate_envelope

    def _run(name, mutate):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        history = sc["after_snapshot"]["histories"]["rt-ad81501b"]
        mutate(sc, history["events"][1], history["paper_account"]["tenant_id"])
        res = _run_continuity_cli(sub, sc)
        report = json.loads(res.stdout)
        return res.returncode, report, {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]

    def _upstream(tenant_id):
        return {
            "schema_version": SCHEMA_VERSION, "tenant_id": tenant_id, "environment": "paper",
            "journey_id": "journey-1", "correlation_id": "corr-1", "trace_id": "trace-1",
            "event_id": "ev-upstream", "causation_event_id": "ev-root", "producer": "signal",
            "event_time": "2026-12-01T02:00:00Z", "received_at": "2026-12-01T02:00:00Z",
            "producer_revision": 1,
        }

    def _redeliver(edit):
        def mutate(sc, ev, tenant_id):
            ev["metadata"].update(
                run_id="run-1", signal_id="sig-1", correlation_envelope=_upstream(tenant_id),
            )
            meta = copy.deepcopy(ev["metadata"])
            edit(meta)
            record = OrderEvent(
                event_type="paper_fill_simulated", symbol=meta["symbol"],
                quantity=float(ev["metrics"]["fill_quantity"]),
                fill_price=float(ev["metrics"]["fill_price"]), action="sell",
                submitted_to_broker=False, metadata=meta,
                created_at=ev["created_at"], event_id=ev["event_id"],
            ).to_dict()
            binding = sc["after_snapshot"]["bindings"][5]
            path = sc["after_root"] / paper_account_state_filename(binding)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["pending_fill_publications"] = [record]
            path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        return mutate

    code, report, row = _run("redeliver_ok", _redeliver(lambda meta: None))
    assert (code, report["complete_proof"], row["after_fill_count"]) == (0, True, 2), report
    for name, edit in (
        ("envelope_tenant", lambda m: m["correlation_envelope"].__setitem__("tenant_id", "tenant-other")),
        ("envelope_live", lambda m: m["correlation_envelope"].__setitem__("environment", "live")),
        ("meta_live", lambda m: m.__setitem__("environment", "live")),
    ):
        code, report, row = _run(name, _redeliver(edit))
        assert (code, report["complete_proof"]) == (1, False), (name, report)
        assert row["code"] == "ledger_pending_fill_publication_mismatch", (name, report)

    def _own_envelope(**overrides):
        def mutate(_sc, ev, tenant_id):
            envelope = propagate_envelope(
                _upstream(tenant_id), producer="execution.paper_runtime",
                event_id=ev["event_id"], event_time=ev["created_at"],
            )
            ev["correlation_envelope"] = {**envelope, **overrides}
        return mutate

    code, report, _row = _run("own_ok", _own_envelope())
    assert (code, report["complete_proof"]) == (0, True), report
    for name, overrides in (
        ("own_event_id", {"event_id": "ev-cc-1"}),
        ("own_event_time", {"event_time": "2026-12-02T02:00:00Z"}),
    ):
        code, report, row = _run(name, _own_envelope(**overrides))
        assert (code, report["complete_proof"]) == (1, False), (name, report)
        assert row["code"] == "history_attribution_mismatch", (name, report)

    for key in ("tenant_id", "runtime_id", "capital_pool_id"):
        code, report, row = _run(f"missing_{key}", lambda _sc, ev, _t, key=key: ev.pop(key))
        assert (code, report["complete_proof"]) == (77, False), (key, report)
        assert (row["status"], row["code"]) == ("unverifiable", "attribution_missing"), (key, report)
        code, report, row = _run(f"wrong_{key}", lambda _sc, ev, _t, key=key: ev.__setitem__(key, "other"))
        assert (code, report["complete_proof"]) == (1, False), (key, report)


def _append_qh_third_binding(sc: dict) -> None:
    """Extend rt-ad81501b's after snapshot to a two-segment forward chain (old -> new -> third)."""
    snap = sc["after_snapshot"]
    history = snap["histories"]["rt-ad81501b"]
    cut = "2026-12-10T05:00:00Z"
    third = _continuity_binding(
        "rb-qh-third", runtime_id="rt-ad81501b", pool_id="pool-qh", persona_id="persona-qh",
        status="active", effective_at=cut, parent_id="rb-qh-new", replacement_kind="forward",
    )
    for rows in (snap["bindings"], history["bindings"]):
        for row in rows:
            if row["binding_id"] == "rb-qh-new":
                row.update(status="retired", retired_at=cut)
        rows.append(dict(third))
    history["binding_lineage"].append("rb-qh-third")

    accounts = []
    for bid, rid in (
        ("rb-hy-new", "rt-3b65a843"), ("rb-cc-new", "rt-3252fa75"), ("rb-qh-third", "rt-ad81501b"),
    ):
        binding = next(b for b in snap["bindings"] if b["binding_id"] == bid)
        ledger, _ = _write_continuity_ledger(
            sc["after_root"], binding, snap["bindings"], snap["histories"][rid],
        )
        accounts.append({"binding": binding, "ledger": ledger})
    snap.update(_build_bff_bundle(accounts, snapshot_at=sc["after_captured"]))


def test_paper_ledger_replacement_continuity_enforces_forward_edge_governance(tmp_path):
    """Covers PR #8916 round-19 finding (1): every new forward edge keeps authorization and changes the artifact pair."""
    def _run(name: str, gov_by_binding: dict[str, dict], *, sources=("catalog", "history", "events"), chain=False):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        if chain:
            _append_qh_third_binding(sc)
        for snap_key in ("before_snapshot", "after_snapshot"):
            snap = sc[snap_key]
            history = snap["histories"]["rt-ad81501b"]
            rows = []
            if "catalog" in sources:
                rows += snap["bindings"]
            if "history" in sources:
                rows += history["bindings"]
            if "events" in sources:
                rows += history["events"]
            for row in rows:
                row.update(gov_by_binding.get(row["binding_id"], {}))
        res = _run_continuity_cli(sub, sc)
        report = json.loads(res.stdout)
        return res.returncode, {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"], report

    def _gov(pcb: str | None, version: str | None) -> dict:
        gov = {"artifact_id": "artifact-qh"}
        if pcb is not None:
            gov["persona_capital_binding_id"] = pcb
        if version is not None:
            gov["artifact_version"] = version
        return gov

    code, _row, report = _run("edge_ok", {"rb-qh-old": _gov("pcb-qh", "1"), "rb-qh-new": _gov("pcb-qh", "2")})
    assert code == 0 and report["complete_proof"] is True, report

    conflicts = {"pcb": _gov("pcb-cc", "2"), "artifact_pair": _gov("pcb-qh", "1")}
    for label, child in conflicts.items():
        for sources in (("catalog", "history", "events"), ("catalog",), ("history",), ("events",)):
            code, row, report = _run(
                f"edge_{label}_{'_'.join(sources)}",
                {"rb-qh-old": _gov("pcb-qh", "1"), "rb-qh-new": child},
                sources=sources,
            )
            assert code == 1 and report["complete_proof"] is False, (label, sources, report)
            assert row["status"] == "failed" and row["code"] == "replacement_identity_mismatch", (label, sources, row)

    # A -> B -> C: only direct parent/child pairs must differ, so C may redeploy A's pair.
    good_a, good_b, good_c = _gov("pcb-qh", "1"), _gov("pcb-qh", "2"), _gov("pcb-qh", "1")
    code, _row, report = _run(
        "chain_ok", {"rb-qh-old": good_a, "rb-qh-new": good_b, "rb-qh-third": good_c}, chain=True,
    )
    assert code == 0 and report["complete_proof"] is True, report
    chain_conflicts = {
        "b_pcb": (_gov("pcb-cc", "2"), good_c),
        "b_reuses_a_pair": (_gov("pcb-qh", "1"), _gov("pcb-qh", "3")),
        "c_reuses_b_pair": (good_b, _gov("pcb-qh", "2")),
        "c_pcb_across_undeclared_b": (_gov(None, "2"), _gov("pcb-cc", "1")),
    }
    for label, (gov_b, gov_c) in chain_conflicts.items():
        code, row, report = _run(
            f"chain_{label}", {"rb-qh-old": good_a, "rb-qh-new": gov_b, "rb-qh-third": gov_c}, chain=True,
        )
        assert code == 1 and row["code"] == "replacement_identity_mismatch", (label, report)


@pytest.mark.parametrize(
    "conflict",
    [
        {"tenant_id": "other"},
        {"deployment_stage": "live"},
        {"runtime_id": "rt-other"},
        {"capital_pool_id": "pool-other"},
        {"execution_mode": "live"},
        {"is_real_order": True},
    ],
)
def test_paper_ledger_replacement_continuity_conflict_beats_missing_binding_id(tmp_path, conflict):
    """Covers PR #8916 round-19 finding (2): explicit contradictions fail even when the binding id is absent."""
    def _run(name: str, updates: dict):
        sub = tmp_path / name
        sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(sub))
        event = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][-1]
        event.pop("binding_id", None)
        event.pop("runtime_binding_id", None)
        event.update(updates)
        res = _run_continuity_cli(sub, sc)
        report = json.loads(res.stdout)
        return res.returncode, {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]

    code, row = _run("missing_only", {})
    assert (code, row["status"], row["code"]) == (77, "unverifiable", "attribution_missing")
    code, row = _run("missing_and_conflict", conflict)
    assert code == 1 and row["status"] == "failed", row


@pytest.mark.parametrize(
    "declare, expected",
    [
        ({"runtime_binding_effective_at": "{same}"}, (0, "passed")),
        ({"runtime_binding_effective_at": "{offset}"}, (0, "passed")),
        ({"runtime_binding_effective_at": ""}, (0, "passed")),
        ({"runtime_binding_effective_at": "{late}"}, (1, "failed")),
        ({"runtime_binding_effective_at": "2026-11-30T00:00:00Z"}, (1, "failed")),
        ({"binding_effective_at": "{late}"}, (1, "failed")),
        ({"runtime_binding": {"effective_at": "{late}"}}, (1, "failed")),
        ({"binding": {"effective_at": "{late}"}}, (1, "failed")),
        ({"runtime_binding_effective_at": "2026-12-09T10:00:00"}, (77, "unverifiable")),
        ({"runtime_binding_effective_at": 1}, (77, "unverifiable")),
    ],
)
@pytest.mark.parametrize("surface", ["fill", "pnl_snapshot"])
def test_paper_ledger_replacement_continuity_aligns_declared_binding_effective_at(
    tmp_path, surface, declare, expected,
):
    """Covers PR #8916 round-20: a declared binding effective time must match the event's own binding."""
    zero_fill = surface == "pnl_snapshot"
    sc = _detach_scenario_snapshots(
        _build_three_account_replacement_scenario(tmp_path, zero_fill_flat=zero_fill)
    )
    runtime_id = "rt-3252fa75" if zero_fill else "rt-ad81501b"
    history = sc["after_snapshot"]["histories"][runtime_id]
    if zero_fill:
        event = history["pnl_snapshots"]["rb-cc-new"]
    else:
        event = history["events"][-1]
        assert event["event_id"] == "ev-qh-2"
    effective = {"same": "2026-12-09T10:00:00Z", "offset": "2026-12-09T18:00:00+08:00",
                 "late": "2026-12-10T03:00:00Z"}

    def _fill(value):
        if isinstance(value, dict):
            return {key: _fill(item) for key, item in value.items()}
        return value.format(**effective) if isinstance(value, str) else value

    event["metadata"].update(_fill(declare))
    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    row = {a["runtime_id"]: a for a in report["accounts"]}[runtime_id]
    assert (res.returncode, row["status"]) == expected, report
    assert report["complete_proof"] is (expected[0] == 0), report
    if expected[0] == 1:
        assert row["code"] == "binding_effective_at_mismatch", report
    elif expected[0] == 77:
        assert row["code"] == "attribution_missing", report


def _declare_tp_row_currency(row: dict, code: str) -> None:
    row["currency"] = code
    for obj in (row, row.setdefault("performance_context", {}), row.setdefault("telemetry_summary", {})):
        obj.update({"pnl_currency": code, "pnl_currency_status": "single_currency", "pnl_currency_reason": None})


@pytest.mark.parametrize(
    "name, expected_exit",
    [
        ("aligned_twd", 0),
        ("undeclared", 0),
        ("tp_usd_pb_twd", 1),
        ("perf_ctx_only", 1),
        ("telemetry_only", 1),
        ("metric_units_only", 1),
        ("usd_without_binding_id", 1),
        ("currency_changes_across_rebinding", 1),
    ],
)
def test_paper_ledger_replacement_continuity_rejects_bff_cash_currency_conflict(tmp_path, name, expected_exit):
    """Covers PR #8916 round-21: equal cash amounts in different declared currencies are not continuity."""
    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    after = sc["after_snapshot"]
    row = after["trading_pulse"]["data"]["runtime_rows"][0]
    runtime_id = row["runtime_id"]
    if name == "aligned_twd":
        _declare_tp_row_currency(row, "TWD")
    elif name == "undeclared":
        for obj in (row, row.get("performance_context") or {}, row.get("telemetry_summary") or {}):
            obj.pop("currency", None)
            obj.pop("pnl_currency", None)
    elif name == "tp_usd_pb_twd":
        _declare_tp_row_currency(row, "USD")
    elif name == "perf_ctx_only":
        row.setdefault("performance_context", {})["pnl_currency"] = "USD"
    elif name == "telemetry_only":
        row.setdefault("telemetry_summary", {})["pnl_currency"] = "USD"
    elif name == "metric_units_only":
        row.setdefault("performance_context", {})["metric_units"] = {"pnl": "USD"}
    elif name == "usd_without_binding_id":
        _declare_tp_row_currency(row, "USD")
        for key in ("binding_id", "runtime_binding_id"):
            row.pop(key, None)
    else:
        before_rows = sc["before_snapshot"]["portfolio_book"]["data"]["persona_breakdown"]
        next(r for r in before_rows if r["runtime_id"] == runtime_id)["currency"] = "TWD"
        _declare_tp_row_currency(row, "USD")
        pb = after["portfolio_book"]["data"]
        next(r for r in pb["persona_breakdown"] if r["runtime_id"] == runtime_id)["currency"] = "USD"
        pb.update({"totalCash": None, "currency": None, "currency_status": "mixed"})
        pb["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    account = {a["runtime_id"]: a for a in report["accounts"]}[runtime_id]
    assert res.returncode == expected_exit, report
    assert report["complete_proof"] is (expected_exit == 0), report
    if expected_exit:
        assert account["code"] == "bff_cash_currency_mismatch", report


@pytest.mark.parametrize("side", ["before_snapshot", "after_snapshot"])
@pytest.mark.parametrize(
    "name, expected_exit",
    [
        ("aligned_twd", 0),
        ("undeclared", 0),
        ("other_account_usd", 0),
        ("currency_only", 1),
        ("all_ranking_fields", 1),
        ("perf_ctx_only", 1),
        ("metric_units_only", 1),
        ("usd_without_runtime_id", 1),
        ("usd_with_runtime_row_deferred", 1),
    ],
)
def test_paper_ledger_replacement_continuity_rejects_bff_ranking_currency_conflict(tmp_path, side, name, expected_exit):
    """Covers PR #8916 round-22: Trading Pulse rankings repeat the account's cash and currency."""
    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    tp_data = sc[side]["trading_pulse"]["data"]
    rows = tp_data["runtime_rows"]
    for item in rows:
        _declare_tp_row_currency(item, "TWD")
    tp_data["rankings"] = json.loads(json.dumps([
        {**item, "last_fill_at": item["performance_context"].get("last_fill_at"),
         "total_trades": item["telemetry_summary"]["metrics"].get("total_trades")}
        for item in rows
    ]))
    for ranked in tp_data["rankings"]:
        ranked.pop("telemetry_summary", None)
        ranked.pop("positions", None)
    ranked = tp_data["rankings"][0]
    runtime_id = ranked["runtime_id"]
    if name == "undeclared":
        for obj in (ranked, ranked["performance_context"]):
            obj.pop("currency", None)
            obj.pop("pnl_currency", None)
    elif name == "other_account_usd":
        # A different account may hold a different currency, unchanged across the rebinding.
        other = tp_data["rankings"][1]["runtime_id"]
        other_side = "after_snapshot" if side == "before_snapshot" else "before_snapshot"
        other_tp = sc[other_side]["trading_pulse"]["data"]
        for item in (rows[1], tp_data["rankings"][1],
                     next(r for r in other_tp["runtime_rows"] if r["runtime_id"] == other)):
            _declare_tp_row_currency(item, "USD")
        for snapshot_side in ("before_snapshot", "after_snapshot"):
            pb = sc[snapshot_side]["portfolio_book"]["data"]
            next(r for r in pb["persona_breakdown"] if r["runtime_id"] == other)["currency"] = "USD"
            pb.update({"totalCash": None, "currency": None, "currency_status": "mixed"})
            pb["summary"].update({"total_cash": None, "currency": None, "pnl_currency": None})
    elif name == "currency_only":
        ranked["currency"] = "USD"
    elif name == "all_ranking_fields":
        ranked.update({"currency": "USD", "pnl_currency": "USD"})
        ranked["performance_context"].update({"pnl_currency": "USD", "metric_units": {"pnl": "USD"}})
    elif name == "perf_ctx_only":
        ranked["performance_context"]["pnl_currency"] = "USD"
    elif name == "metric_units_only":
        ranked["performance_context"]["metric_units"] = {"pnl": "USD"}
    elif name == "usd_without_runtime_id":
        ranked["currency"] = "USD"
        ranked.pop("runtime_id")
    elif name == "usd_with_runtime_row_deferred":
        ranked["currency"] = "USD"
        rows[0].pop("executed_trade_count")

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    account = {a["runtime_id"]: a for a in report["accounts"]}[runtime_id]
    assert res.returncode == expected_exit, report
    assert report["complete_proof"] is (expected_exit == 0), report
    if expected_exit:
        assert account["code"] == "bff_cash_currency_mismatch", report


@pytest.mark.parametrize("side, dates, expected_exit", [
    ("after", {}, 0),
    ("after", {"opened_session": "2026-12-09", "last_fill_session": "2026-12-09"}, 1),
    ("after", {"opened_session": "2026-12-09"}, 1),
    ("after", {"last_fill_session": "2026-12-09"}, 1),
    ("after", {"opened_session": "2026-12-30", "last_fill_session": "2026-12-30"}, 1),
    ("after", {"opened_session": "not-a-date"}, 1),
    ("after", {"opened_session": None, "last_fill_session": None}, 0),
    ("after", {"opened_session": "2026-12-01"}, 77),
    # Not yet adopted: the old commit-clock date is still legal before replacement.
    ("before", {"opened_session": "2026-12-03", "last_fill_session": "2026-12-03"}, 0),
    ("before", {"last_fill_session": "2026-12-30"}, 1),
])
def test_paper_ledger_replacement_continuity_verifies_position_sessions(tmp_path, side, dates, expected_exit):
    """Covers PR #8916 round-23: rewritten trade dates change corporate-action entitlement."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    sc = _build_three_account_replacement_scenario(tmp_path)
    binding = next(
        item for item in sc[f"{side}_snapshot"]["bindings"]
        if item["runtime_id"] == "rt-3b65a843" and item["status"] != "retired"
    )
    path = sc[f"{side}_root"] / paper_account_state_filename(binding)
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger["instrument_positions"][0].update(dates)
    path.write_text(json.dumps(ledger), encoding="utf-8")

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == expected_exit, report
    assert report["complete_proof"] is (expected_exit == 0), report
    if expected_exit:
        account = {a["runtime_id"]: a for a in report["accounts"]}["rt-3b65a843"]
        assert account["code"] == (
            "ledger_position_session_mismatch" if expected_exit == 1
            else "ledger_position_session_unverifiable"
        ), report


@pytest.mark.parametrize("dates, expected_exit", [
    ({}, 0),
    ({"last_fill_session": "2026-12-02"}, 1),
    ({"opened_session": "2026-12-10"}, 1),
    ({"opened_session": "2026-12-01"}, 1),
])
def test_paper_ledger_replacement_continuity_position_sessions_with_new_fill(tmp_path, dates, expected_exit):
    """A successor BUY keeps the opening date and advances the last fill date."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    sc = _build_three_account_replacement_scenario(tmp_path)
    after = sc["after_snapshot"]
    history = after["histories"]["rt-3b65a843"]
    history["events"][0]["metadata"]["market_price_as_of"] = "2026-12-02T01:00:00Z"
    history["events"].append(_continuity_fill(
        "ev-hy-2", binding_id="rb-hy-new", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=5.0, price=200.0, created_at="2026-12-10T02:00:00Z",
        ledger_fill_count=2, fee=1.43,
        paper_account=dict(history["paper_account"]),
        position_quantity_before=215.0, position_quantity_after=220.0, position_quantity=220.0,
        cash_before=56938.73, cash_after=55937.3, ledger_cash=55937.3,
    ))
    history["events"][-1]["metadata"]["market_price_as_of"] = "2026-12-10T01:00:00Z"
    accounts = []
    for binding in after["bindings"]:
        if binding["status"] == "retired":
            continue
        ledger, _ = _write_continuity_ledger(
            sc["after_root"], binding, after["bindings"], after["histories"][binding["runtime_id"]],
        )
        accounts.append({"binding": binding, "ledger": ledger})
    after.update(_build_bff_bundle(accounts, snapshot_at=sc["after_captured"]))
    path = sc["after_root"] / paper_account_state_filename(accounts[0]["binding"])
    ledger = json.loads(path.read_text(encoding="utf-8"))
    position = ledger["instrument_positions"][0]
    assert (position["opened_session"], position["last_fill_session"]) == ("2026-12-02", "2026-12-10")
    position.update(dates)
    path.write_text(json.dumps(ledger), encoding="utf-8")

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == expected_exit, report
    if expected_exit:
        account = {a["runtime_id"]: a for a in report["accounts"]}["rt-3b65a843"]
        assert account["code"] == "ledger_position_session_mismatch", report


@pytest.mark.parametrize("priced_at,order_type,expected_exit,code", [
    ("2026-12-09T04:00:00Z", "market", 0, None),
    ("2026-12-09T05:00:00.500Z", "market", 0, None),
    ("2026-12-09", "market", 0, None),
    ("2026-12-10T01:00:00Z", "limit", 0, None),
    ("2026-12-09T06:00:00Z", "market", 1, "market_price_after_fill"),
    ("2026-12-09T11:00:00Z", "market", 1, "market_price_after_fill"),
    ("2026-12-10T01:00:00Z", None, 1, "market_price_after_fill"),
    ("2026-12-10", "market", 1, "market_price_after_fill"),
    ("2026-12-09T04:00:00", "market", 77, "market_price_time_unverifiable"),
])
def test_paper_ledger_replacement_continuity_retired_fill_market_price_time(
    tmp_path, priced_at, order_type, expected_exit, code,
):
    """A retired fill cannot be priced after its own record, even across sessions."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    after = sc["after_snapshot"]
    fill = _continuity_fill(
        "ev-hy-2", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=10.0, price=205.0, created_at="2026-12-09T05:00:00Z",
        ledger_fill_count=2, fee=10.0,
        position_quantity_before=215.0, position_quantity_after=225.0, position_quantity=225.0,
        cash_before=56938.73, cash_after=54878.73, ledger_cash=54878.73,
    )
    fill["metadata"]["market_price_as_of"] = priced_at
    if order_type:
        fill["metadata"]["order_type"] = order_type
    after["histories"]["rt-3b65a843"]["events"].append(fill)
    accounts = []
    for binding in after["bindings"]:
        if binding["status"] == "retired":
            continue
        ledger, _ = _write_continuity_ledger(
            sc["after_root"], binding, after["bindings"], after["histories"][binding["runtime_id"]],
        )
        accounts.append({"binding": binding, "ledger": ledger})
    after.update(_build_bff_bundle(accounts, snapshot_at=sc["after_captured"]))

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == expected_exit, report
    if code:
        account = {a["runtime_id"]: a for a in report["accounts"]}["rt-3b65a843"]
        assert account["code"] == code, report


def test_paper_ledger_replacement_continuity_closed_fill_market_price_time(tmp_path):
    """A closing fill is checked even though no open position keeps its date."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    meta = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"]
    meta.update(order_type="market", market_price_as_of="2026-12-30T01:00:00Z")

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == 1, report
    account = {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]
    assert account["code"] == "market_price_after_fill", report


def test_paper_ledger_replacement_continuity_redelivery_market_price_time(tmp_path):
    """Redelivery metadata may add a price time that history omits; it is checked too."""
    from services.execution.lean_runtime.paper_runtime import OrderEvent, paper_account_state_filename

    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    event = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]
    record = OrderEvent(
        event_type="paper_fill_simulated", symbol=event["metadata"]["symbol"],
        quantity=float(event["metrics"]["fill_quantity"]), fill_price=float(event["metrics"]["fill_price"]),
        action="sell", submitted_to_broker=False,
        metadata={**event["metadata"], "market_price_as_of": "2026-12-30T01:00:00Z"},
        created_at=event["created_at"], event_id=event["event_id"],
    ).to_dict()
    path = sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][5])
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger["pending_fill_publications"] = [record]
    path.write_text(json.dumps(ledger), encoding="utf-8")

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == 1, report
    account = {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]
    assert account["code"] == "market_price_after_fill", report


@pytest.mark.parametrize("surface", ["trading-pulse", "portfolio-book", "portfolio-book-holdings"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_paper_ledger_replacement_continuity_explicit_null_bff_override(tmp_path, side, surface):
    """An explicit empty readback must not fall back to the embedded BFF surface."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    null_file = tmp_path / "null.json"
    null_file.write_text("null", encoding="utf-8")

    res = _run_continuity_cli(tmp_path, sc, extra_args=[f"--{side}-{surface}", str(null_file)])
    report = json.loads(res.stdout)
    assert res.returncode == 77, report
    assert report["complete_proof"] is False


def _market_price_redelivery_scenario(tmp_path: Path, *, history_price: str, pending_price: str):
    """Same-ID pending redelivery of the successor sell, with chosen price times."""
    from services.execution.lean_runtime.paper_runtime import OrderEvent, paper_account_state_filename

    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    event = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]
    assert event["event_id"] == "ev-qh-2"
    event["metadata"].update(order_type="market", market_price_as_of=history_price)
    record = OrderEvent(
        event_type="paper_fill_simulated", symbol=event["metadata"]["symbol"],
        quantity=float(event["metrics"]["fill_quantity"]), fill_price=float(event["metrics"]["fill_price"]),
        action="sell", submitted_to_broker=False,
        metadata={**event["metadata"], "market_price_as_of": pending_price},
        created_at=event["created_at"], event_id=event["event_id"],
    ).to_dict()
    path = sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][5])
    ledger = json.loads(path.read_text(encoding="utf-8"))
    ledger["pending_fill_publications"] = [record]
    path.write_text(json.dumps(ledger), encoding="utf-8")
    return sc


@pytest.mark.parametrize("history_price,pending_price,expected_exit,code", [
    ("2026-12-10", "2026-12-10", 0, None),
    ("2026-12-10", "2026-12-10T01:00:00Z", 0, None),
    ("2026-12-10T01:00:00Z", "2026-12-10", 0, None),
    ("2026-12-10", "2026-12-11", 1, "market_price_after_fill"),
    ("2026-12-10", "2026-12-09", 1, "ledger_pending_fill_publication_mismatch"),
    ("2026-12-10", "2026-12-10T01:00:00", 77, "market_price_time_unverifiable"),
    ("2026-12-10", "bad", 77, "market_price_time_unverifiable"),
    ("2026-12-10T01:00:00", "2026-12-10", 77, "market_price_time_unverifiable"),
    ("bad", "bad", 77, "market_price_time_unverifiable"),
])
def test_paper_ledger_replacement_continuity_redelivery_price_time_precision(
    tmp_path, history_price, pending_price, expected_exit, code,
):
    sc = _market_price_redelivery_scenario(tmp_path, history_price=history_price, pending_price=pending_price)

    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == expected_exit, report
    if code:
        account = {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]
        assert account["code"] == code, report

    if expected_exit == 1:
        return
    # Legacy date-only and unreadable values keep passing single-point invariants.
    mod = _load_paper_ledger_probe()
    single = mod.audit(sc["after_snapshot"], str(sc["after_root"]), ["rt-ad81501b"])
    assert single[0]["status"] == "passed", single


@pytest.mark.parametrize("conflict,code", [
    ("before_cash", "ledger_cash_mismatch"),
    ("trade_count", None),
])
def test_paper_ledger_replacement_continuity_unreadable_price_time_keeps_conflicts(tmp_path, conflict, code):
    """An unverifiable price time must not hide a reset that is provable on its own."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    if conflict == "before_cash":
        path = sc["before_root"] / paper_account_state_filename(sc["before_snapshot"]["bindings"][2])
        ledger = json.loads(path.read_text(encoding="utf-8"))
        assert ledger["paper_account"]["runtime_id"] == "rt-ad81501b"
        ledger["cash"] = 0.0
        path.write_text(json.dumps(ledger), encoding="utf-8")
    else:
        rows = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"]
        row = next(r for r in rows if r["runtime_id"] == "rt-ad81501b")
        row["telemetry_summary"]["executed_trade_count"] = 0

    def account():
        res = _run_continuity_cli(tmp_path, sc)
        report = json.loads(res.stdout)
        assert res.returncode == 1, report
        return {a["runtime_id"]: a for a in report["accounts"]}["rt-ad81501b"]

    baseline = account()
    if code:
        assert baseline["code"] == code, baseline
    sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"][1]["metadata"].update(
        order_type="market", market_price_as_of="2026-12-10T01:00:00",
    )
    assert account() == baseline


def _adopted_split_scenario(
    tmp_path: Path, *, effective_date: str, booked_at: str, ack: bool = False,
    pending_meta: dict | None = None, extra_mark: tuple[str, str] | None = None,
):
    """rb-hy-new adopts rb-hy-old's ledger (215 shares), then the owner books a 2:1 split live."""
    from services.execution.lean_runtime.paper_runtime import (
        PaperExecutionAlgorithm, paper_account_state_filename,
    )
    from services.telemetry.ingest_svc import CanonicalFillHistoryReader

    before_captured = "2026-12-07T10:00:00Z"
    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    before_bindings = sc["before_snapshot"]["bindings"]
    after_bindings = sc["after_snapshot"]["bindings"]
    before_accounts = [
        {
            "binding": b,
            "ledger": json.loads((sc["before_root"] / paper_account_state_filename(b)).read_text(encoding="utf-8")),
        }
        for b in before_bindings
    ]
    sc["before_snapshot"].update(_build_bff_bundle(before_accounts, snapshot_at=before_captured))
    sc["before_snapshot"]["captured_at"] = before_captured

    old, new = after_bindings[0], after_bindings[1]
    new_path = sc["after_root"] / paper_account_state_filename(new)
    new_path.write_bytes((sc["before_root"] / paper_account_state_filename(before_bindings[0])).read_bytes())
    events = []
    algo = PaperExecutionAlgorithm(
        initial_cash=100000.0, state_path=str(new_path), event_sink=events.append,
        durable_fill_publication=True,
    )
    history = sc["after_snapshot"]["histories"]["rt-3b65a843"]
    assert algo.BindPerformanceAccount(new, after_bindings, history=history), algo._state_binding_error
    action = {
        "action_id": "ca-0050-split", "venue": "TWSE", "symbol": "0050", "action_type": "split",
        "effective_date": effective_date, "quantity_factor": 2.0, "price_factor": 0.5,
        "reference_price": 100.0,
    }
    assert algo.ApplyCorporateAction(action, applied_at=booked_at)["status"] == "applied"
    assert [e.event_type for e in events] == ["paper_corporate_action_adjusted"]

    admitted = {
        **events[0].to_dict(), "binding_id": "rb-hy-new", "runtime_binding_id": "rb-hy-new",
        "tenant_id": "tenant-dev", "runtime_id": "rt-3b65a843", "capital_pool_id": "pool-hy",
        "deployment_stage": "paper",
    }
    raw_events = [*history["events"], json.loads(json.dumps(admitted))]

    class _Source:
        def paper_account_snapshot(self, binding_ids, tenant_id):
            return {"complete": True, "events": [dict(e) for e in raw_events]}

    rebuilt = CanonicalFillHistoryReader(None, _Source()).complete_paper_account_history(new, after_bindings)
    assert rebuilt["complete"] is True, rebuilt
    sc["after_snapshot"]["histories"]["rt-3b65a843"] = rebuilt

    if ack:
        assert algo.ack_fill_publication(events[0].event_id)
    accounts = [{"binding": new, "ledger": algo.performance_ledger()}]
    for b in (after_bindings[3], after_bindings[5]):
        accounts.append({
            "binding": b,
            "ledger": json.loads((sc["after_root"] / paper_account_state_filename(b)).read_text(encoding="utf-8")),
        })
    sc["after_snapshot"].update(_build_bff_bundle(accounts, snapshot_at=sc["after_captured"]))
    if pending_meta or extra_mark:
        payload = json.loads(new_path.read_text(encoding="utf-8"))
        if pending_meta:
            payload["pending_fill_publications"][0]["metadata"].update(pending_meta)
        if extra_mark:
            positions = payload["instrument_positions"]
            for pos in positions.values() if isinstance(positions, dict) else positions:
                pos["mark_source"], pos["mark_as_of"] = extra_mark
        new_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    return sc


def _split_account(tmp_path: Path, sc: dict, expected_exit: int) -> dict:
    res = _run_continuity_cli(tmp_path, sc)
    report = json.loads(res.stdout)
    assert res.returncode == expected_exit, report
    assert report["complete_proof"] is (expected_exit == 0), report
    return {a["runtime_id"]: a for a in report["accounts"]}["rt-3b65a843"]


@pytest.mark.parametrize("ack", [False, True])
def test_paper_ledger_replacement_continuity_late_booked_split_uses_booking_time(tmp_path, ack):
    """Effective before retirement but booked after it: retired 215, successor 430."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T01:00:00Z", ack=ack,
    )
    account = _split_account(tmp_path, sc, 0)
    assert account["retired_holdings"] == {"0050.TWSE": 215.0}, account
    assert account["after_holdings"] == {"0050.TWSE": 430.0}, account


def test_paper_ledger_replacement_continuity_split_without_booking_time_is_unverifiable(tmp_path):
    """Once the event is acked and the mark overwritten, the effective date cannot order it."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T01:00:00Z", ack=True,
        extra_mark=("runtime_price", "2026-12-10T02:00:00Z"),
    )
    account = _split_account(tmp_path, sc, 77)
    assert account["code"] == "corporate_action_time_ambiguous", account


@pytest.mark.parametrize("ack", [False, True])
@pytest.mark.parametrize("readback_at, stale, applied_at, code", [
    ("2026-12-10T08:00:00Z", True, None, None),
    ("2026-12-10T08:00:00Z", False, None, "bff_trading_pulse_positions_mismatch"),
    ("2026-12-10T08:00:00Z", False, "2026-12-10T09:00:00Z", "bff_trading_pulse_positions_mismatch"),
    ("2026-12-10T09:30:00Z", False, None, None),
])
def test_paper_ledger_replacement_continuity_bff_replay_uses_ledger_booking_time(
    tmp_path, ack, readback_at, stale, applied_at, code,
):
    """Booked 09:00 from the ledger: an earlier readback holds 215 shares, a later one 430."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T09:00:00Z", ack=ack,
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        surface = sc["after_bff"][key] if stale else sc["after_snapshot"][key]
        sc["after_snapshot"][key] = json.loads(
            json.dumps(surface).replace(sc["after_captured"], readback_at)
        )
    if applied_at:
        sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"][0]["applied_at"] = applied_at
    account = _split_account(tmp_path, sc, 1 if code else 0)
    if code:
        assert account["code"] == code, account


@pytest.mark.parametrize("binding_id, expected_exit", [("rb-hy-old", 1), ("rb-hy-new", 0)])
def test_paper_ledger_replacement_continuity_pending_owner_interval(tmp_path, binding_id, expected_exit):
    """A record booked after rb-hy-old retired cannot be attributed to it."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T09:00:00Z",
        pending_meta={"binding_id": binding_id, "runtime_binding_id": binding_id},
    )
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit:
        assert account["code"] == "ledger_pending_fill_publication_mismatch", account


@pytest.mark.parametrize("booked_at, ack, binding_id, retired_qty", [
    ("2026-12-09T10:00:00Z", False, "rb-hy-new", 215.0),
    ("2026-12-09T10:00:01Z", False, "rb-hy-new", 215.0),
    ("2026-12-09T10:00:00Z", False, "rb-hy-old", 430.0),
    ("2026-12-09T10:00:00Z", True, None, None),
])
def test_paper_ledger_replacement_continuity_split_at_retirement_instant(
    tmp_path, booked_at, ack, binding_id, retired_qty,
):
    """Booked in the retirement second: only explicit attribution says who booked it."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at=booked_at, ack=ack,
        pending_meta={"binding_id": binding_id, "runtime_binding_id": binding_id} if binding_id else None,
    )
    account = _split_account(tmp_path, sc, 77 if retired_qty is None else 0)
    if retired_qty is None:
        assert account["code"] == "corporate_action_time_ambiguous", account
    else:
        assert account["retired_holdings"] == {"0050.TWSE": retired_qty}, account
        assert account["after_holdings"] == {"0050.TWSE": 430.0}, account


@pytest.mark.parametrize("binding_id, retired_qty", [("rb-hy-new", 215.0), ("rb-hy-old", 430.0)])
def test_paper_ledger_replacement_continuity_split_in_fractional_retirement_second(
    tmp_path, binding_id, retired_qty,
):
    """The owner truncates booking times, so a fractional retired_at shares that second."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z",
        pending_meta={"binding_id": binding_id, "runtime_binding_id": binding_id},
    )
    for snapshot in (sc["before_snapshot"], sc["after_snapshot"]):
        catalogs = [snapshot["bindings"], *(h.get("bindings") or [] for h in snapshot["histories"].values())]
        for binding in [b for rows in catalogs for b in rows]:
            if binding["binding_id"] == "rb-hy-old" and binding.get("retired_at"):
                binding["retired_at"] = "2026-12-09T10:00:00.500000Z"
    account = _split_account(tmp_path, sc, 0)
    assert account["retired_at"] == "2026-12-09T10:00:00.500000Z", account
    assert account["retired_holdings"] == {"0050.TWSE": retired_qty}, account
    assert account["after_holdings"] == {"0050.TWSE": 430.0}, account


@pytest.mark.parametrize("booked_at, expected_exit", [
    ("2026-12-09T09:30:00Z", 1),  # Taiwan 12/09 17:30, before the effective date.
    ("2026-12-09T16:00:00Z", 0),  # Taiwan 12/10 00:00.
])
def test_paper_ledger_replacement_continuity_split_booked_before_effective_date(
    tmp_path, booked_at, expected_exit,
):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-10", booked_at=booked_at, ack=True,
    )
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit:
        assert account["code"] == "corporate_action_booked_before_effective", account


@pytest.mark.parametrize("pending_meta", [
    None,
    {"ledger_cash": 0.0},
    {"ledger_fill_count": 0},
    {"quantity_after": 0.0},
    {"quantity_before": 0.0},
    {"cash_delta": 5.0},
    {"execution_price_after": 1.0},
    {"applied_corporate_action_ids": []},
])
def test_paper_ledger_replacement_continuity_pending_split_redelivery_facts(tmp_path, pending_meta):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-10", booked_at="2026-12-10T01:00:00Z",
        pending_meta=pending_meta,
    )
    account = _split_account(tmp_path, sc, 1 if pending_meta else 0)
    if pending_meta:
        assert account["code"] == "ledger_pending_fill_publication_mismatch", account
    else:
        assert account["retired_holdings"] == {"0050.TWSE": 215.0}, account
        assert account["after_holdings"] == {"0050.TWSE": 430.0}, account


def _successor_ledger_path(sc: dict) -> Path:
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    return sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][1])


@pytest.mark.parametrize("changes, expected_exit", [
    ({}, 0),
    (None, 0),  # History truncated to no retained unit.
    ({"quantity_factor_numerator": 4, "price_factor": 0.25}, 1),
    ({"quantity_factor_numerator": 4}, 1),
    ({"price_factor": 0.25}, 1),
    ({"effective_date": "2026-12-09"}, 1),
    ({"symbol": "0056"}, 1),
    ({"quantity_factor_denominator": 0}, 1),
    ({"action_id": "ca-unknown"}, 1),
])
def test_paper_ledger_replacement_continuity_stored_split_unit(tmp_path, changes, expected_exit):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T09:00:00Z", ack=True,
    )
    path = _successor_ledger_path(sc)
    ledger = json.loads(path.read_text(encoding="utf-8"))
    if changes is None:
        ledger["applied_corporate_action_units"] = []
    else:
        ledger["applied_corporate_action_units"][0].update(changes)
    path.write_text(json.dumps(ledger, sort_keys=True), encoding="utf-8")
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit:
        assert account["code"] == "ledger_corporate_actions_mismatch", account


@pytest.mark.parametrize("booked_at, claim, expected_exit", [
    ("2026-12-10T09:00:00Z", "rb-hy-new", 0),
    ("2026-12-10T09:00:00Z", "rb-hy-old", 1),
    ("2026-12-10T09:00:00Z", "rb-unrelated", 1),
    ("2026-12-09T09:30:00Z", "rb-hy-old", 0),
    ("2026-12-09T09:30:00Z", "rb-hy-new", 1),
])
def test_paper_ledger_replacement_continuity_history_split_claim_interval(
    tmp_path, booked_at, claim, expected_exit,
):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at=booked_at, ack=True,
    )
    row = sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"][0]
    row.update({"binding_id": claim, "runtime_binding_id": claim})
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit:
        assert account["code"] == "corporate_action_conflict", account


def test_paper_ledger_replacement_continuity_history_split_claim_disagrees_with_pending(tmp_path):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z",
        pending_meta={"binding_id": "rb-hy-old", "runtime_binding_id": "rb-hy-old"},
    )
    row = sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"][0]
    row.update({"binding_id": "rb-hy-new", "runtime_binding_id": "rb-hy-new"})
    account = _split_account(tmp_path, sc, 1)
    assert account["code"] == "corporate_action_conflict", account


@pytest.mark.parametrize("trade_count, expected_exit", [(1, 77), (0, 1)])
def test_paper_ledger_replacement_continuity_unordered_split_keeps_independent_conflicts(
    tmp_path, trade_count, expected_exit,
):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z", ack=True,
    )
    row = sc["after_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]
    assert row["executed_trade_count"] == 1
    row["executed_trade_count"] = trade_count
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit == 77:
        assert account["code"] == "corporate_action_time_ambiguous", account


def test_paper_ledger_replacement_continuity_split_in_before_capture_second(tmp_path):
    """A truncated booking second shared with the before capture is not a prefix conflict."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z",
        pending_meta={"binding_id": "rb-hy-new", "runtime_binding_id": "rb-hy-new"},
    )
    for snapshot in (sc["before_snapshot"], sc["after_snapshot"]):
        catalogs = [snapshot["bindings"], *(h.get("bindings") or [] for h in snapshot["histories"].values())]
        for binding in [b for rows in catalogs for b in rows]:
            if binding["binding_id"] == "rb-hy-old" and binding.get("retired_at"):
                binding["retired_at"] = "2026-12-09T10:00:00.500000Z"
    before = sc["before_snapshot"]
    captured = "2026-12-09T10:00:00.100000Z"
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        before[key] = json.loads(json.dumps(before[key]).replace(before["captured_at"], captured))
    before["captured_at"] = captured
    # The other two accounts retired at 10:00:00 exactly, before this capture; only rt-3b65a843 applies.
    report = json.loads(_run_continuity_cli(tmp_path, sc).stdout)
    account = {a["runtime_id"]: a for a in report["accounts"]}["rt-3b65a843"]
    assert account["status"] == "passed", account
    assert account["retired_holdings"] == {"0050.TWSE": 215.0}, account


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("readback_at, expected_exit", [
    ("2026-12-10T09:00:00.100000Z", 77),
    ("2026-12-10T09:00:01Z", None),
])
def test_paper_ledger_replacement_continuity_bff_readback_in_booking_second(
    tmp_path, stale, readback_at, expected_exit,
):
    """430 and 215 shares are both possible inside the booking second, not after it."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T09:00:00Z", ack=True,
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        surface = sc["after_bff"][key] if stale else sc["after_snapshot"][key]
        sc["after_snapshot"][key] = json.loads(
            json.dumps(surface).replace(sc["after_captured"], readback_at)
        )
    if expected_exit is None:
        expected_exit = 1 if stale else 0
    _split_account(tmp_path, sc, expected_exit)


@pytest.mark.parametrize("fields, expected_exit", [
    ({}, 77),
    ({
        "binding_id": "rb-hy-new", "tenant_id": "tenant-dev", "runtime_id": "rt-3b65a843",
        "capital_pool_id": "pool-hy", "deployment_stage": "paper",
    }, 0),
    ({"binding_id": "rb-hy-new", "tenant_id": "other"}, 1),
    ({"binding_id": "rb-hy-old", "tenant_id": "other"}, 1),
    ({"runtime_id": "rt-3252fa75"}, 1),
    ({"capital_pool_id": "pool-cc"}, 1),
    ({"deployment_mode": "live"}, 1),
    ({"paper_account": {"tenant_id": "other"}}, 1),
    ({"metadata": {"tenant_id": "other"}}, 1),
    ({"binding_id": "rb-hy-new", "persona_binding_id": "rb-hy-old"}, 1),
])
def test_paper_ledger_replacement_continuity_history_split_row_attribution(
    tmp_path, fields, expected_exit,
):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z", ack=True,
    )
    sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"][0].update(fields)
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit == 1:
        assert account["code"] == "corporate_action_conflict", account


def test_paper_ledger_replacement_continuity_split_owner_disagrees_with_pending_persona_binding(tmp_path):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-09T10:00:00Z",
        pending_meta={"persona_binding_id": "rb-hy-new"},
    )
    sc["after_snapshot"]["histories"]["rt-3b65a843"]["corporate_actions"][0]["binding_id"] = "rb-hy-old"
    account = _split_account(tmp_path, sc, 1)
    assert account["code"] == "corporate_action_conflict", account


@pytest.mark.parametrize("stale", [False, True])
def test_paper_ledger_replacement_continuity_equal_capture_stamp_does_not_order_split(tmp_path, stale):
    """BFF snapshot_at == owner captured_at == booking second: 430 and 215 are both possible."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T10:00:00Z", ack=True,
    )
    if stale:
        for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
            sc["after_snapshot"][key] = sc["after_bff"][key]
    account = _split_account(tmp_path, sc, 77)
    assert account["code"] == "corporate_action_time_ambiguous", account


@pytest.mark.parametrize("pre_quantities, expected_exit", [
    ({"eq:0050": 215.0}, 0),
    ({}, 0),
    (None, 0),
    ({"eq:0050": 0.0}, 1),
    ({"eq:0050": 214.0}, 1),
    ({"eq:0050": "215"}, 1),
    ({"eq:0056": 215.0}, 1),
])
def test_paper_ledger_replacement_continuity_retained_pre_split_quantity(
    tmp_path, pre_quantities, expected_exit,
):
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-08", booked_at="2026-12-10T09:00:00Z", ack=True,
    )
    path = _successor_ledger_path(sc)
    ledger = json.loads(path.read_text(encoding="utf-8"))
    unit = ledger["applied_corporate_action_units"][0]
    if pre_quantities is None:
        del unit["pre_quantities"]
    else:
        unit["pre_quantities"] = pre_quantities
    path.write_text(json.dumps(ledger, sort_keys=True), encoding="utf-8")
    account = _split_account(tmp_path, sc, expected_exit)
    if expected_exit:
        assert account["code"] == "ledger_corporate_actions_mismatch", account


@pytest.mark.parametrize("stored, raises", [
    (220.0, False),  # Booked first in ex-date order.
    (215.0, False),  # Retained by live booking; two later actions suppress late adjustment.
    (0.0, True),
    (217.0, True),
])
def test_paper_ledger_retained_pre_split_quantity_admits_live_booking_order(stored, raises):
    """A late pre-ex fill after two live actions leaves the older unit's live quantity behind."""
    mod = _load_paper_ledger_probe()
    identity = {
        "tenant_id": "tenant-dev", "runtime_id": "rt-a", "capital_pool_id": "pool-a",
        "deployment_mode": "paper",
    }

    def _fill(eid, created_at, price_as_of, quantity):
        return (mod._parse_utc_timestamp(created_at), eid, {
            "event_id": eid, "created_at": created_at,
            "metrics": {"fill_quantity": quantity, "fill_price": 10.0},
            "metadata": {"symbol": "0050.TWSE", "market_price_as_of": price_as_of},
        })

    events = [
        _fill("a", "2026-12-02T02:00:00Z", "2026-12-02T02:00:00Z", 215.0),
        _fill("b", "2026-12-11T02:00:00Z", "2026-12-02T03:00:00Z", 5.0),
    ]
    actions = {}
    for aid, effective, booked in (
        ("s1", "2026-12-04", "2026-12-04T01:00:00Z"), ("s2", "2026-12-08", "2026-12-08T01:00:00Z"),
    ):
        at = mod._parse_utc_timestamp(booked)
        actions[aid] = ({
            "action_id": aid, "venue": "TWSE", "symbol": "0050", "action_type": "split",
            "effective_date": effective, "quantity_factor": 2.0, "price_factor": 0.5,
            "reference_price": 100.0,
        }, (at, at))
    ledger = {"applied_corporate_action_units": [{"action_id": "s1", "pre_quantities": {"eq:0050": stored}}]}

    def _verify():
        return mod._verify_retained_pre_action_quantities(
            ledger, identity, ["rb-a"], 100000.0, events, applied_ids=["s1", "s2"],
            corporate_actions_by_id=actions,
            replayed_units=[{"action_id": "s1", "pre_quantities": {"eq:0050": 220.0}}],
        )

    if raises:
        with pytest.raises(mod._ContinuityFailure):
            _verify()
    else:
        assert _verify() is None


def test_paper_ledger_equal_capture_stamp_does_not_order_fill():
    """An independent BFF read stamped like the fill and the owner capture may precede the fill."""
    mod = _load_paper_ledger_probe()
    at = mod._parse_utc_timestamp("2026-12-10T10:00:00Z")
    identity = {
        "tenant_id": "tenant-dev", "runtime_id": "rt-a", "capital_pool_id": "pool-a",
        "deployment_mode": "paper",
    }
    events = [(at, "a", {
        "event_id": "a", "event_type": "paper_fill_simulated", "binding_id": "rb-a",
        "created_at": "2026-12-10T10:00:00Z",
    })]
    ledger = {"instrument_positions": [], "binding_lineage": ["rb-a"]}
    candidates, time_ambiguous, ca_ambiguous = mod._resolve_bff_expected_candidates(
        snap_at=at, identity=identity, lineage_ids=["rb-a"], initial_cash=100000.0,
        known_events=events, known_ca_list=[], known_ca_by_id={}, known_pnl_snapshots=None,
        baseline_sorted_events=events, baseline_ca_list=[], baseline_ledger=ledger, baseline_holdings={},
    )
    assert (time_ambiguous, ca_ambiguous, len(candidates)) == (True, False, 2)


def test_paper_ledger_replacement_continuity_unknown_booking_bound_does_not_order_readback(tmp_path):
    """Losing the mark that dates a split must not make a readback at the capture stamp definite."""
    sc = _adopted_split_scenario(
        tmp_path, effective_date="2026-12-10", booked_at="2026-12-10T10:00:00Z", ack=True,
        extra_mark=("runtime_price", "2026-12-10T10:00:00Z"),
    )
    assert _split_account(tmp_path, sc, 77)["code"] == "corporate_action_time_ambiguous"
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc["after_snapshot"][key] = sc["after_bff"][key]
    assert _split_account(tmp_path, sc, 77)["code"] == "corporate_action_time_ambiguous"


@pytest.mark.parametrize("pre_fill_readback", [False, True])
@pytest.mark.parametrize("readback_at", ["2026-12-10T02:00:00Z", "2026-12-10T02:00:00.100000Z"])
def test_paper_ledger_replacement_continuity_bff_readback_in_fill_second(
    tmp_path, pre_fill_readback, readback_at,
):
    """The owner truncates fill times, so a fractional readback in that second may precede it."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    sc = _build_three_account_replacement_scenario(tmp_path)
    bindings = sc["after_snapshot"]["bindings"]
    ledgers = [
        json.loads((sc["after_root"] / paper_account_state_filename(b)).read_text(encoding="utf-8"))
        for b in (bindings[1], bindings[3], bindings[5])
    ]
    if pre_fill_readback:
        history = sc["after_snapshot"]["histories"]["rt-ad81501b"]
        ledgers[2], _ = _write_continuity_ledger(
            tmp_path / "pre_fill", bindings[5], bindings, {**history, "events": history["events"][:1]},
        )
    bff = _build_bff_bundle(
        [{"binding": b, "ledger": l} for b, l in zip((bindings[1], bindings[3], bindings[5]), ledgers)],
        snapshot_at=readback_at,
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc["after_snapshot"][key] = bff[key]
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 77, res.stdout + res.stderr


@pytest.mark.parametrize("seen, cash_drift, expected_exit", [
    (0, 0.0, 77), (1, 0.0, 77), (2, 0.0, 77), (1, 1.0, 1),
])
def test_paper_ledger_replacement_continuity_bff_sees_prefix_of_same_second_fills(
    tmp_path, seen, cash_drift, expected_exit,
):
    """Two buys share a second: the before readback may hold neither, the first, or both."""
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    at = "2026-12-09T05:00:00Z"
    sc = _build_three_account_replacement_scenario(tmp_path)
    fills = [
        _continuity_fill(
            event_id, binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
            symbol="0050.TWSE", quantity=10.0, price=205.0, created_at=at,
            ledger_fill_count=2 + n, fee=10.0,
            position_quantity_before=215.0 + 10 * n, position_quantity_after=225.0 + 10 * n,
            position_quantity=225.0 + 10 * n, cash_before=56938.73 - 2060 * n,
            cash_after=54878.73 - 2060 * n, ledger_cash=54878.73 - 2060 * n,
        )
        for n, event_id in enumerate(("ev-hy-2", "ev-hy-3"))
    ]
    history = sc["after_snapshot"]["histories"]["rt-3b65a843"]
    base_events = list(history["events"])
    history["events"] = base_events + fills
    after_bindings = sc["after_snapshot"]["bindings"]
    ledger, _ = _write_continuity_ledger(sc["after_root"], after_bindings[1], after_bindings, history)
    assert ledger["positions"][0]["quantity"] == 235.0
    others = [
        {"binding": b, "ledger": json.loads(
            (sc["after_root"] / paper_account_state_filename(b)).read_text(encoding="utf-8"))}
        for b in (after_bindings[3], after_bindings[5])
    ]
    refreshed = _build_bff_bundle(
        [{"binding": after_bindings[1], "ledger": ledger}, *others], snapshot_at=sc["after_captured"],
    )
    before_bindings = sc["before_snapshot"]["bindings"]
    partial, _ = _write_continuity_ledger(
        tmp_path / "partial", before_bindings[0], before_bindings,
        {**sc["before_snapshot"]["histories"]["rt-3b65a843"], "events": base_events + fills[:seen]},
    )
    partial["cash"] += cash_drift
    before_others = [
        {"binding": b, "ledger": json.loads(
            (sc["before_root"] / paper_account_state_filename(b)).read_text(encoding="utf-8"))}
        for b in before_bindings[1:]
    ]
    late = _build_bff_bundle(
        [{"binding": before_bindings[0], "ledger": partial}, *before_others], snapshot_at=at,
    )
    for key in ("trading_pulse", "portfolio_book", "portfolio_book_holdings"):
        sc["after_snapshot"][key] = refreshed[key]
        sc["before_snapshot"][key] = late[key]
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == expected_exit, res.stdout + res.stderr


def _r32_refresh_after(sc: dict, *, snapshot_at: str) -> dict:
    """Rewrite the three successor ledgers and BFF bundle from the after histories."""
    after = sc["after_snapshot"]
    accounts = []
    for index, runtime_id in ((1, "rt-3b65a843"), (3, "rt-3252fa75"), (5, "rt-ad81501b")):
        binding = after["bindings"][index]
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

        (sc["after_root"] / paper_account_state_filename(binding)).unlink(missing_ok=True)
        ledger, _ = _write_continuity_ledger(
            sc["after_root"], binding, after["bindings"], after["histories"][runtime_id],
        )
        accounts.append({"binding": binding, "ledger": ledger})
    bundle = _build_bff_bundle(accounts, snapshot_at=snapshot_at)
    after.update(bundle)
    return bundle


@pytest.mark.parametrize(("captured_at", "expected"), [
    ("2026-12-09T04:59:59Z", 0),
    ("2026-12-09T05:00:00Z", 77),
    ("2026-12-09T05:00:00.100000Z", 77),
    ("2026-12-09T05:00:01Z", 1),
])
def test_paper_ledger_replacement_continuity_before_capture_within_fill_second(tmp_path, captured_at, expected):
    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    sc["after_snapshot"]["histories"]["rt-3b65a843"]["events"].append(_continuity_fill(
        "ev-hy-2", binding_id="rb-hy-old", runtime_id="rt-3b65a843", pool_id="pool-hy",
        symbol="0050.TWSE", quantity=10.0, price=205.0, created_at="2026-12-09T05:00:00Z",
        ledger_fill_count=2, fee=10.0,
        position_quantity_before=215.0, position_quantity_after=225.0, position_quantity=225.0,
        cash_before=56938.73, cash_after=54878.73, ledger_cash=54878.73,
    ))
    _r32_refresh_after(sc, snapshot_at=sc["after_captured"])
    sc["before_snapshot"] = json.loads(
        json.dumps(sc["before_snapshot"]).replace(sc["before_captured"], captured_at)
    )
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == expected, res.stdout + res.stderr


def _r32_qh_same_second_buy(sc: dict, event_id: str) -> None:
    sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"].append(_continuity_fill(
        event_id, binding_id="rb-qh-new", runtime_id="rt-ad81501b", pool_id="pool-qh",
        symbol="2330.TWSE", quantity=1.0, price=1050.0, created_at="2026-12-10T02:00:00Z",
        ledger_fill_count=3, fee=1.0,
        paper_account={
            "tenant_id": "tenant-dev", "runtime_id": "rt-ad81501b",
            "capital_pool_id": "pool-qh", "deployment_mode": "paper",
        },
        position_quantity_before=0.0, position_quantity_after=1.0, position_quantity=1.0,
        cash_before=100439.29, cash_after=99388.29, ledger_cash=99388.29,
    ))
    _r32_refresh_after(sc, snapshot_at=sc["after_captured"])


@pytest.mark.parametrize("record", ["checkpoint", "outbox"])
@pytest.mark.parametrize(("cash_offset", "expected"), [(0.0, 0), (1.0, 1)])
def test_paper_ledger_replacement_continuity_valuation_between_same_second_fills(
    tmp_path, record, cash_offset, expected,
):
    from services.execution.lean_runtime.paper_runtime import paper_account_state_filename

    at = "2026-12-10T02:00:00Z"
    if record == "checkpoint":
        legs = [_qh_valuation_leg("pnl_snapshot", valuation_as_of=at, recorded_at=at)]
        value = legs[0]
    else:
        value = _qh_outbox(valuation_as_of=at, staged_at=at)
        legs = [leg["payload"] for leg in value["events"].values()]
    for leg in legs:
        if record == "checkpoint":
            leg["tenant_id"] = "tenant-dev"
        leg["metrics"]["cash"] += cash_offset
        leg["metrics"]["portfolio_value"] += cash_offset
        if "pnl" in leg["metrics"]:
            leg["metrics"]["pnl"] += cash_offset

    def mutate(sc):
        _r32_qh_same_second_buy(sc, "ev-qh-3")
        if record == "checkpoint":
            sc["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {"rb-qh-new": value}
            return
        path = sc["after_root"] / paper_account_state_filename(sc["after_snapshot"]["bindings"][5])
        ledger = json.loads(path.read_text(encoding="utf-8"))
        ledger["pending_performance_pair"] = value
        path.write_text(json.dumps(ledger), encoding="utf-8")

    sc, res = _r17_run(tmp_path, mutate=mutate)
    assert res.returncode == expected, res.stdout + res.stderr
    if record == "outbox":
        probe = _load_paper_ledger_probe()
        snapshot = {
            "bindings": sc["after_snapshot"]["bindings"], "histories": sc["after_snapshot"]["histories"],
        }
        if expected:
            with pytest.raises(ValueError, match="pending_performance_pair_mismatch"):
                probe.audit(snapshot, str(sc["after_root"]), ["rt-ad81501b"])
        else:
            assert probe.audit(snapshot, str(sc["after_root"]), ["rt-ad81501b"])[0]["status"] == "passed"


def test_paper_ledger_replacement_continuity_uncounted_checkpoint_between_same_second_fills(tmp_path):
    at = "2026-12-10T02:00:00Z"
    checkpoint = _qh_valuation_leg("pnl_snapshot", valuation_as_of=at, recorded_at=at)
    checkpoint["tenant_id"] = "tenant-dev"
    del checkpoint["metrics"]["fill_count"]

    def mutate(sc):
        _r32_qh_same_second_buy(sc, "ev-qh-3")
        sc["after_snapshot"]["histories"]["rt-ad81501b"]["pnl_snapshots"] = {"rb-qh-new": checkpoint}

    _sc, res = _r17_run(tmp_path, mutate=mutate)
    assert res.returncode == 77, res.stdout + res.stderr


@pytest.mark.parametrize("stale_surfaces", [
    ("trading_pulse",),
    ("portfolio_book", "portfolio_book_holdings"),
])
@pytest.mark.parametrize(("read_at", "expected"), [
    ("2026-12-10T02:00:00Z", 77),
    ("2026-12-10T02:00:00.100000Z", 77),
    ("2026-12-10T02:00:01Z", 1),
])
def test_paper_ledger_replacement_continuity_independent_reads_within_fill_second(
    tmp_path, stale_surfaces, read_at, expected,
):
    sc = _detach_scenario_snapshots(_build_three_account_replacement_scenario(tmp_path))
    events = sc["after_snapshot"]["histories"]["rt-ad81501b"]["events"]
    exit_fill = events.pop()
    stale = _r32_refresh_after(sc, snapshot_at=read_at)
    events.append(exit_fill)
    _r32_refresh_after(sc, snapshot_at=read_at)
    sc["after_snapshot"]["captured_at"] = read_at
    for surface in stale_surfaces:
        sc["after_snapshot"][surface] = stale[surface]
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == expected, res.stdout + res.stderr


@pytest.mark.parametrize("side", ["before", "after"])
def test_paper_ledger_replacement_continuity_checks_holding_row_identity(tmp_path, side):
    """PR #8916: id/holding_id must agree with each other and with an explicit runtime_id."""
    own, other = "rt-3b65a843:0050.TWSE", "rt-ad81501b:0050.TWSE"

    def _run(name: str, fields: dict):
        sub = tmp_path / name
        sc = _build_three_account_replacement_scenario(sub)
        row = sc[f"{side}_snapshot"]["portfolio_book_holdings"]["data"]["items"][0]
        assert row["runtime_id"] == "rt-3b65a843"
        row.pop("runtime_binding_id")
        row.pop("holding_id")
        row.update(fields)
        res = _run_continuity_cli(sub, sc)
        return res, json.loads(res.stdout)

    for name, fields in (
        ("pm12_shape", {"id": own, "holding_id": own}),
        ("key_with_colons", {"id": "rt-3b65a843:eq:0050", "holding_id": "rt-3b65a843:eq:0050"}),
        ("id_only", {"id": own}),
    ):
        res, report = _run(name, fields)
        assert res.returncode == 0, (name, res.stdout, res.stderr)
        assert report["complete_proof"] is True

    for name, fields in (
        ("holding_id_other", {"id": own, "holding_id": other}),
        ("id_other", {"id": other, "holding_id": own}),
        ("both_other", {"id": other, "holding_id": other}),
        ("only_id_other", {"id": other}),
        ("fields_disagree", {"id": own, "holding_id": "rt-3b65a843:2330.TWSE"}),
        ("non_string", {"holding_id": 7}),
    ):
        res, report = _run(name, fields)
        assert res.returncode == 1, (name, res.stdout, res.stderr)
        assert report["complete_proof"] is False
        by_rt = {a["runtime_id"]: a for a in report["accounts"]}
        assert by_rt["rt-3b65a843"]["code"] == "bff_attribution_mismatch", (name, report)


def test_paper_ledger_replacement_continuity_never_infers_runtime_id_from_holding_key(tmp_path):
    sc = _build_three_account_replacement_scenario(tmp_path)
    row = sc["after_snapshot"]["portfolio_book_holdings"]["data"]["items"][0]
    row.pop("runtime_id")
    row["id"] = row["holding_id"] = "rt-ad81501b:0050.TWSE"
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 77, res.stdout + res.stderr
    by_rt = {a["runtime_id"]: a for a in json.loads(res.stdout)["accounts"]}
    assert by_rt["rt-3b65a843"]["code"] == "attribution_missing"


def _cover_extra_holding_row(pbh, runtime_id):
    """Recount coverage after adding one row, as PM12 does (n rows each report n sources)."""
    rows = sum(1 for item in pbh["data"]["items"] if item.get("runtime_id") == runtime_id)
    pbh["page_info"]["total"] += 1
    summary = pbh["data"]["summary"]
    summary["holding_count"] += 1
    for counts in (summary, summary["source_coverage"]):
        counts["source_row_count"] += rows ** 2 - (rows - 1) ** 2


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("surface", ["runtime_rows", "telemetry_summary", "holdings"])
@pytest.mark.parametrize("zero_first", [True, False])
@pytest.mark.parametrize("zero_symbol", ["0050.TWSE", "0050.TW"])
def test_paper_ledger_replacement_continuity_rejects_zero_duplicate_position(
    tmp_path, side, surface, zero_first, zero_symbol
):
    """PR #8916: a zero row beside the held row of one position (or its alias) contradicts it in either order."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    snap = sc[f"{side}_snapshot"]
    if surface == "holdings":
        pbh = snap["portfolio_book_holdings"]
        rows = pbh["data"]["items"]
    else:
        row = snap["trading_pulse"]["data"]["runtime_rows"][0]
        assert row["runtime_id"] == "rt-3b65a843"
        rows = (row if surface == "runtime_rows" else row["telemetry_summary"])["positions"]
    held = next(r for r in rows if r.get("symbol") == "0050.TWSE")
    assert held["quantity"] != 0
    at = rows.index(held)
    zero = {**held, "symbol": zero_symbol, "quantity": 0}
    if surface == "holdings" and zero_symbol != held["symbol"]:
        # A distinct holding id, so only the holding identity can expose the alias.
        zero["id"] = zero["holding_id"] = f"{held['runtime_id']}:{zero_symbol}"
    rows.insert(at if zero_first else at + 1, zero)
    if surface == "holdings":
        # PM12 counts the extra row in its coverage totals.
        _cover_extra_holding_row(pbh, held["runtime_id"])
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 1, res.stdout + res.stderr
    report = json.loads(res.stdout)
    assert report["complete_proof"] is False
    by_rt = {a["runtime_id"]: a for a in report["accounts"]}
    expected_code = (
        "bff_portfolio_book_holdings_mismatch" if surface == "holdings" else "bff_trading_pulse_positions_mismatch"
    )
    assert by_rt["rt-3b65a843"]["code"] == expected_code, report


@pytest.mark.parametrize("side", ["before", "after"])
def test_paper_ledger_replacement_continuity_rejects_reused_holding_id(tmp_path, side):
    sc = _build_three_account_replacement_scenario(tmp_path)
    pbh = sc[f"{side}_snapshot"]["portfolio_book_holdings"]
    rows = pbh["data"]["items"]
    held = rows[0]
    assert held["holding_id"].startswith("rt-3b65a843:")
    rows.insert(0, {**held, "symbol": "2454.TWSE", "quantity": 0})
    _cover_extra_holding_row(pbh, held["runtime_id"])
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 1, res.stdout + res.stderr
    by_rt = {a["runtime_id"]: a for a in json.loads(res.stdout)["accounts"]}
    assert by_rt["rt-3b65a843"]["code"] == "bff_portfolio_book_holdings_mismatch"


@pytest.mark.parametrize("side", ["before", "after"])
def test_paper_ledger_replacement_continuity_allows_single_zero_position_row(tmp_path, side):
    """A lone zero row for a symbol the account no longer holds stays a normal flat row."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    row = sc[f"{side}_snapshot"]["trading_pulse"]["data"]["runtime_rows"][0]
    for holder in (row, row["telemetry_summary"]):
        # The fixture may share one list between both fields, so assign fresh ones.
        holder["positions"] = [{"symbol": "2454.TWSE", "quantity": 0}, *[dict(p) for p in holder["positions"] if p["quantity"] != 0]]
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["complete_proof"] is True


@pytest.mark.parametrize("surface", ["runtime_rows", "telemetry_summary", "holdings"])
def test_paper_ledger_replacement_continuity_keeps_other_exchange_zero_row(tmp_path, surface):
    """The same code on another exchange is another holding, so its flat row is not a duplicate."""
    sc = _build_three_account_replacement_scenario(tmp_path)
    snap = sc["after_snapshot"]
    if surface == "holdings":
        pbh = snap["portfolio_book_holdings"]
        rows = pbh["data"]["items"]
    else:
        row = snap["trading_pulse"]["data"]["runtime_rows"][0]
        holder = row if surface == "runtime_rows" else row["telemetry_summary"]
        rows = holder["positions"] = [dict(p) for p in holder["positions"]]
    held = next(r for r in rows if r.get("symbol") == "0050.TWSE")
    other = {"symbol": "0050.TWO", "quantity": 0}
    if surface == "holdings":
        other = {**held, **other, "instrument_id": "eq:0050.TWO"}
        other["id"] = other["holding_id"] = f"{held['runtime_id']}:0050.TWO"
    rows.append(other)
    if surface == "holdings":
        _cover_extra_holding_row(pbh, held["runtime_id"])
    res = _run_continuity_cli(tmp_path, sc)
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["complete_proof"] is True


def _state_workflow_steps():
    import yaml

    workflow = yaml.safe_load((REPO / ".github/workflows/dev-state-probes-acceptance.yml").read_text())
    return workflow["jobs"]["state-probes"]["steps"]


def _state_fe_history(tmp_path, source, *, shallow=False):
    """Run the workflow shell with a local upload-pack in place of the public remote."""
    steps = _state_workflow_steps()
    prepare = steps[0]
    assert prepare["id"] == "fe_history" and prepare["continue-on-error"] is True
    assert prepare["working-directory"] == "${{ runner.temp }}"
    assert "env" not in prepare and "secrets." not in str(prepare)
    state = next(s for s in steps if s.get("id") == "state")
    assert state["env"]["ACCEPTANCE_FE_REPO"] == "${{ steps.fe_history.outputs.repo }}"
    assert all("ACCEPTANCE_FE_REPO" not in str(s) for s in steps if s != state)
    public = "https://github.com/ajoe734/execute-plans.git"
    script = prepare["run"]
    assert script.count(public) == 1 and "env -i " in script and "GIT_TERMINAL_PROMPT=0" in script
    assert "timeout --kill-after=5s 90s" in script and "ulimit -f 65536" in script
    runner = tmp_path / "runner temp"
    runner.mkdir()
    output = tmp_path / "outputs"
    output.touch()
    env = {"RUNNER_TEMP": str(runner), "GITHUB_OUTPUT": str(output), "GITHUB_RUN_ID": "1",
           "GITHUB_RUN_ATTEMPT": "2", "GIT_ALLOW_PROTOCOL": "none", "PATH": os.environ["PATH"]}
    shell = ["/bin/bash", "--noprofile", "--norc", "-euo", "pipefail", "-c"]
    if shallow:
        script = script.replace("git clone", "git clone --depth=1")
    subprocess.run([*shell, script.replace(public, source.as_uri())], cwd=runner, env=env, check=True, timeout=105)
    repo = dict(line.split("=", 1) for line in output.read_text().splitlines()).get("repo", "")
    if repo:
        assert Path(repo).parent == runner
    return repo, env


def test_state_fe_history_only_keeps_dev_commits(tmp_path):
    source, _, git, _ = _git_repo(tmp_path, "exit 0\n")
    git("config", "uploadpack.allowfilter", "true")
    git("tag", "unwanted")
    git("branch", "other")
    git("commit", "--allow-empty", "-qm", "tip")
    repo, env = _state_fe_history(tmp_path, source)

    def read(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()

    assert repo and read("rev-parse", "--is-bare-repository") == "true"
    assert read("rev-parse", "--is-shallow-repository") == "false"
    assert read("for-each-ref", "--format=%(refname)") == "refs/heads/dev"
    assert read("rev-list", "dev") == git("rev-list", "dev")
    assert read("remote") == ""
    assert read("cat-file", "--batch-all-objects", "--batch-check=%(objecttype)").split() == ["commit"] * 2
    cleanup = _state_workflow_steps()[-1]
    assert cleanup["if"] == "always()"
    subprocess.run(["bash", "-uo", "pipefail", "-c", cleanup["run"]], cwd=tmp_path, env=env, check=True)
    assert not Path(repo).exists()


def test_state_fe_history_rejects_shallow_result(tmp_path):
    source, _, git, _ = _git_repo(tmp_path, "exit 0\n")
    git("config", "uploadpack.allowfilter", "true")
    git("commit", "--allow-empty", "-qm", "tip")
    repo, _ = _state_fe_history(tmp_path, source, shallow=True)
    assert not repo


@pytest.mark.parametrize("case, anchor", [
    ("successor", True), ("reverse", False), ("diverged", False), ("missing", None),
    ("clone_failed", None), ("compare_available", True), ("live_failure", True),
])
def test_state_fe_history_agora_offline(tmp_path, monkeypatch, case, anchor):
    import runpy
    from unittest.mock import patch

    from scripts import test_verify_agora_viz_v22_hosted_acceptance as agora

    source, root, git, _ = _git_repo(tmp_path, "exit 0\n")
    git("config", "uploadpack.allowfilter", "true")
    left = git("commit-tree", "HEAD^{tree}", "-p", root, "-m", "left")
    right = git("commit-tree", "HEAD^{tree}", "-p", root, "-m", "right")
    tip = git("commit-tree", "HEAD^{tree}", "-p", left, "-p", right, "-m", "merge")
    git("update-ref", "refs/heads/dev", tip)
    unavailable = case in ("clone_failed", "compare_available")
    repo, _ = _state_fe_history(tmp_path, tmp_path / "absent" if unavailable else source)
    assert bool(repo) != unavailable
    tested, served = {"reverse": (tip, right), "diverged": (left, right),
                      "missing": (right, SHA_A)}.get(case, (right, tip))
    evidence = agora._program_card_evidence()
    for pair in [evidence["exact_pair"], evidence["observed_identity"],
                 *(area["exact_pair"] for area in evidence["areas"].values())]:
        pair["frontend_sha"] = tested
    card = tmp_path / "card.json"
    card.write_text(json.dumps(evidence))
    comparisons = []

    def raw(url):
        if url.startswith("https://api.github.com/"):
            comparisons.append(url)
            if case == "compare_available":
                return 200, {}, json.dumps(agora._comparison(url, tested)).encode()
            return 429, {}, b""
        if case == "live_failure" and url == "https://fe/":
            return 500, {}, b""
        return agora._healthy_raw(url)

    main = agora.v.main
    fetch = agora._fetch_with(fe={"frontendSha": served})
    monkeypatch.setitem(sys.modules, "verify_agora_viz_v22_hosted_acceptance", agora.v)
    monkeypatch.setattr(agora.v, "main", lambda args: main([*args, "--evidence", str(card)], fetch=fetch, raw=raw))
    monkeypatch.setattr(sys, "path", sys.path.copy())

    def run(argv, env, timeout):
        assert not stage.PRIVATE_INPUTS.intersection(env)
        if argv[-1].endswith("sibling"):
            return stage._run_probe(argv, env, timeout)
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()) as output:
            with pytest.raises(SystemExit) as result:
                runpy.run_path(argv[-1])
        return result.value.code, output.getvalue()

    target = next(p for p in stage.discover_probes(REPO / "scripts/acceptance")
                  if p["id"] == "probe:agora-viz-v22-hosted-acceptance")
    probe(tmp_path, "sibling", "#!/bin/sh\n# acceptance-owner: OTHER\nexit 0\n")
    sibling = next(p for p in stage.discover_probes(tmp_path) if p["id"] == "probe:sibling")
    results = stage.run_stage(probes=[target, sibling], identity={**IDENT, "frontend_sha": served},
                              base_env={"ACCEPTANCE_FE_REPO": repo, stage.OWNER_READ_TOKEN: "private-fixture"},
                              identity_fn=OK, runner=run)
    assert results[-1]["status"] == "passed"
    report = json.loads(results[1]["detail"])
    success = case in ("successor", "compare_available")
    assert results[1]["status"] == ("passed" if success else "failed")
    assert report["overall_status"] == ("live_passed" if success else "failed")
    assert report["pair_anchor"] == {"frontend_sha": anchor, "backend_sha": True, "exact": False}
    assert report["delivery_states"]["accepted"] == "no"
    assert report["evidence_pair"]["frontend_sha"] == tested and report["observed_pair"]["frontend_sha"] == served
    url = f"https://api.github.com/repos/ajoe734/execute-plans/compare/{tested}...{served}?per_page=1&page=2"
    assert comparisons == ([url] if unavailable or case == "missing" else [])
    if anchor is None:
        assert "ancestry unknown" in str(report["problems"])


def test_state_workflow_prepares_owner_inputs_only_at_pinned_state_step():
    import yaml
    path = Path(stage.__file__).resolve().parents[1] / ".github/workflows/dev-state-probes-acceptance.yml"
    job = yaml.safe_load(path.read_text())["jobs"]["state-probes"]
    step = next(s for s in job["steps"] if s.get("id") == "state")
    env = step["env"]
    prefix = "${{ github.ref == 'refs/heads/dev' && vars."
    for key in (stage.OWNER_CAPTURE, stage.OWNER_TENANT, stage.OWNER_READ_URL, stage.OWNER_READ_TOKEN,
                *stage.OWNER_INPUTS[1:]):
        if key.endswith("_TOKEN"):
            assert env[key] == prefix + key[:-6] + "_URL && secrets." + key + " || '' }}"
        else:
            assert env[key] == prefix + key + " || '' }}"
        assert key not in json.dumps(job["env"])
        assert all(key not in json.dumps(s) for s in job["steps"] if s != step)
    assert '--pin-served-source "${GITHUB_WORKSPACE}" --prepare-owner-inputs' in step["run"]
    assert not any(key in env for key in ("ACCEPTANCE_BACKEND_SHA", "ACCEPTANCE_FRONTEND_SHA",
                                          "RESEARCH_ALPHA_OWNER_EXPORT"))
    assert "GITHUB_SHA" not in step["run"] and "GITHUB_ENV" not in step["run"]
    assert [s["with"]["path"] for s in job["steps"] if "upload-artifact" in s.get("uses", "")] == [
        "acceptance-state-verdict.json"]
    with pytest.raises(SystemExit):
        stage.main(["state", "--prepare-owner-inputs"])


@pytest.mark.parametrize("bad", ["revision", "frontend", "backend", "changed", "unreadable", "owner", "path",
                                 "no_url", "no_capture", "ssh_failed", "partial", "other_tenant", "mid_capture",
                                 "partial_pair", "ok", "collect", "wrong_origin", "no_token", "shared",
                                 "recount_failed", "empty_success", "inconsistent", "denied"])
def test_workflow_owner_inputs_are_bound_scoped_and_ephemeral(tmp_path, bad, monkeypatch):
    import base64
    root = Path(stage.__file__).resolve().parents[1]
    owner = next(p for p in stage.discover_probes(root / "scripts/acceptance") if p["id"] == stage.OWNER_PROBE)
    if bad == "owner":
        owner["owner"] = "WRONG"
    if bad == "path":
        owner["path"] = tmp_path / owner["path"].name
    other = dict(owner, id="probe:other", path=tmp_path / "other")
    env = {k: "private-" + k for k in stage.OWNER_INPUTS}
    env.update({stage.OWNER_CAPTURE: "/private-capture.json", stage.OWNER_TENANT: "private-tenant",
                "GITHUB_SHA": "c" * 40, "ACCEPTANCE_VIEWER_CLIENT_SECRET": "private-secret",
                "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer"})
    env.update(EVOLUTION_RECOUNT_OWNER_URL="http://evolution:8093",
               EVOLUTION_RECOUNT_POSTMORTEMS_URL="http://postmortems:8091")
    if bad == "collect":
        del env[stage.OWNER_CAPTURE]
        env.update(RESEARCH_OWNER_READ_URL="http://research-orchestrator-svc:8101",
                   RESEARCH_OWNER_READ_TOKEN="private-research")
    if bad == "wrong_origin":
        env["EVOLUTION_RECOUNT_OWNER_URL"] += "@other"
    if bad == "no_token":
        del env["EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN"]
    if bad == "shared":
        env["EVOLUTION_RECOUNT_OWNER_TOKEN"] = env["EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN"]
    if bad in ("frontend", "backend"):
        env.update(ACCEPTANCE_BACKEND_SHA=SHA_A, ACCEPTANCE_FRONTEND_SHA=SHA_B)
        env["ACCEPTANCE_" + bad.upper() + "_SHA"] = "c" * 40
    if bad == "partial_pair":
        env["ACCEPTANCE_BACKEND_SHA"] = SHA_A
    if bad == "no_url":
        del env["EVOLUTION_RECOUNT_OWNER_URL"]
        env["EVOLUTION_RECOUNT_POSTMORTEMS_URL"] = "///"
    if bad == "no_capture":
        del env[stage.OWNER_CAPTURE]
    claims = base64.urlsafe_b64encode(b'{"tenant_id":"private-tenant"}').decode()
    monkeypatch.setattr(stage, "mint_viewer_token", lambda *_: f"h.{claims}.s")
    calls, received = [], []
    payload = json.dumps({k: {"tenant_id": "private-tenant"} for k in ("tasks", "runs", "entries")})

    def transport(command, *, stdin_text, env, timeout):
        calls.append((command, stdin_text, env))
        if len(calls) == 2:
            if bad == "recount_failed":
                raise OSError("sensitive-capture-content")
            if bad == "empty_success":
                return 0, "sensitive-capture-content", "sensitive-capture-content"
            items = {k: {"status": "passed"} for k in ("AC1", "AC2", "AC3", "AC4", "AC6")}
            if bad in ("denied", "inconsistent"):
                items["AC3"] = {"status": "missing", "codes": ["http_read_failed"]}
            return int(bad == "denied"), json.dumps({
                "schema": "pantheon.evolution-research-owner-readback.v1", "items": items,
            }), "sensitive-capture-content"
        if bad == "ssh_failed":
            raise OSError("sensitive-capture-content")
        if bad == "partial":
            return 0, "sensitive-capture-content", "sensitive-capture-content"
        if bad == "other_tenant":
            return 0, payload.replace("private-tenant", "other-tenant"), ""
        return 0, payload, "sensitive-capture-content"

    def runner(argv, received_env, timeout):
        received.append(received_env)
        if Path(argv[-1]).name == "other":
            assert not stage.PRIVATE_INPUTS.intersection(received_env)
            return 0, ""
        assert argv[1:4] == ["-I", "-S", "-B"]
        assert received_env["ACCEPTANCE_BACKEND_SHA"] == SHA_A
        assert received_env["ACCEPTANCE_FRONTEND_SHA"] == SHA_B
        # Even a successful process cannot attest to reads the stage withheld.
        return 0, " ".join(received_env.values())

    reads = []

    def fetch(url):
        reads.append(url)
        if bad == "mid_capture" and calls and len(reads) <= 6:
            return _served(frontend="d" * 40)(url)
        if len(reads) > 2:
            if bad == "unreadable":
                raise OSError("private-secret")
            if bad == "changed":
                return _served(frontend="d" * 40)(url)
        return _served()(url)

    outcome = stage.run_state(
        state_probes=[], base_env=env, fe_url="fe", bff_url="bff", fetch=fetch, runner=runner,
        resolve_probes=lambda sha: ([owner, other], {}, {"probeRevision": "c" * 40 if bad == "revision" else sha}),
        container_transport=transport, prepare_owner_inputs=True)
    verdict = stage.build_state_verdict(outcome, state={}, run={})
    assert "private-" not in json.dumps(verdict) and "sensitive-capture-content" not in json.dumps(verdict)
    success = bad in ("ok", "collect")
    assert verdict["acceptance"] == ("passed" if success else
                                     "pending" if bad in ("changed", "unreadable") else "failed")
    row = verdict["probes"][0]
    assert row["status"] == ("passed" if success else "failed")
    assert all(not stage.PRIVATE_INPUTS.intersection(e) for e in received)
    recount = success or bad in ("recount_failed", "empty_success", "inconsistent", "denied")
    assert len(received) == (1 if recount else 2)
    assert len(calls) == (2 if recount else int(bad in ("ssh_failed", "partial", "other_tenant", "mid_capture")))
    if calls:
        command, stdin_text, transport_env = calls[0]
        assert not transport_env and stdin_text == ("private-research\n" if bad == "collect" else "/private-capture.json\n")
        assert "TOKEN" not in command and "private-secret" not in command
        assert "--served-pair " + SHA_A + " " + SHA_B in command
    if recount:
        command, stdin_text, transport_env = calls[1]
        assert not transport_env and "private-" not in command
        assert "service=operator-bff" in command and SHA_A in command
        private, export = json.loads(stdin_text)
        assert private == {**{k: env[k] for k in stage.OWNER_INPUTS[1:]},
                           "ACCEPTANCE_BFF_URL": "http://127.0.0.1:8001",
                           "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
                           "ACCEPTANCE_VIEWER_CLIENT_SECRET": "private-secret"}
        assert payload == export
        if bad == "denied":
            assert "http_read_failed" in row["detail"]
        elif not success:
            assert row["reason"] == "owner_recount_unavailable"
    elif bad in ("no_capture", "ssh_failed", "partial", "other_tenant"):
        assert row["reason"].startswith("owner_capture_")
    elif bad in ("no_url", "no_token", "shared", "wrong_origin"):
        assert row["reason"].startswith("owner_")
    else:
        assert row["reason"].startswith("input_")


@pytest.mark.parametrize("key", list(stage.OWNER_ORIGINS))
def test_prepared_owner_grants_require_exact_origins_and_distinct_bearers(key):
    env = {**stage.OWNER_ORIGINS, "ACCEPTANCE_VIEWER_CLIENT_SECRET": "viewer-secret"}
    env.update({k.replace("_URL", "_TOKEN"): "read-" + k for k in stage.OWNER_ORIGINS})
    assert not stage._owner_config_error(env)
    assert stage._owner_config_error({**env, key: env[key] + "/write"}) == "owner_origin_invalid"
    token = key.replace("_URL", "_TOKEN")
    other = "EVOLUTION_RECOUNT_OWNER_TOKEN" if key == stage.OWNER_READ_URL else stage.OWNER_READ_TOKEN
    for unsafe in ("", "  ", "viewer-secret", "read\nextra", env[other]):
        assert stage._owner_config_error({**env, token: unsafe})


def test_loopback_replay_cannot_select_runner_for_hosted_or_mixed_origins():
    base = "http://127.0.0.1:8070"
    pair = {"fe_url": base, "bff_url": base}
    env = {"EVOLUTION_RECOUNT_OWNER_URL": base + "/evo"}
    assert stage._local_owner_recount(pair, env)
    assert not stage._local_owner_recount(pair, dict(env, GITHUB_ACTIONS="true"))
    assert not stage._local_owner_recount(IDENT, env)
    assert not stage._local_owner_recount(pair, dict(env, EVOLUTION_RECOUNT_POSTMORTEMS_URL=base + "@other"))
    assert not stage._local_owner_recount(pair, dict(env, EVOLUTION_RECOUNT_OWNER_URL="http://evolution:8093"))


def test_owner_bootstrap_runs_real_served_probe_and_rejects_wrong_image(owner_server, tmp_path):
    world, url = owner_server
    root = Path(stage.__file__).resolve().parents[1]
    bootstrap = stage.OWNER_BOOTSTRAP.replace("/workspace/", str(root) + "/")
    export = world.export(tmp_path / "fixture.json").read_text()
    private = {"ACCEPTANCE_BFF_URL": url, "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
               "ACCEPTANCE_VIEWER_CLIENT_SECRET": "private-viewer",
               "EVOLUTION_RECOUNT_OWNER_URL": url + "/evo", "EVOLUTION_RECOUNT_OWNER_TOKEN": "private-evo",
               "EVOLUTION_RECOUNT_POSTMORTEMS_URL": url + "/pm", "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN": "private-pm"}

    def run(sha):
        return subprocess.run([sys.executable, "-I", "-S", "-B", "-c", bootstrap, sha],
                              input=json.dumps([private, export]), env={"GIT_SHA": world.backend_sha},
                              capture_output=True, text=True, timeout=30)

    assert run("c" * 40).returncode == 2 and not world.calls
    result = run(world.backend_sha)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "private-" not in result.stdout + result.stderr
    assert json.loads(result.stdout)["items"]["AC3"]["counts"]["auto_total"] == 7
    assert [path for method, path in world.calls if method != "GET"] == ["/bff/auth/dev-login"]
    assert ("GET", "/evo/api/evolution/proposals") in world.calls
    assert ("GET", "/pm/api/postmortems") in world.calls


def test_owner_capture_is_collected_by_the_served_builder_with_a_stdin_only_read_token(monkeypatch):
    import base64
    claims = base64.urlsafe_b64encode(b'{"tenant_id":"tenant-a"}').decode()
    monkeypatch.setattr(stage, "mint_viewer_token", lambda *_: f"h.{claims}.s")
    identity = {"backend_sha": SHA_A, "frontend_sha": SHA_B, "bff_url": "bff", "fe_url": "fe"}
    env = {stage.OWNER_TENANT: "tenant-a", stage.OWNER_READ_URL: "http://research:8000/",
           stage.OWNER_READ_TOKEN: "research-read-secret",
           "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "viewer-secret"}
    calls = []
    payload = json.dumps({k: {"tenant_id": "tenant-a"} for k in ("tasks", "runs", "entries")})

    def transport(command, *, stdin_text, env, timeout):
        calls.append((command, stdin_text))
        return 0, payload, ""

    export, reason = stage._research_export(env, identity, transport)
    assert (export, reason) == (payload, "")
    (command, stdin_text), = calls
    assert stdin_text == "research-read-secret\n"
    assert "research-read-secret" not in command and "--collect-url http://research:8000" in command
    assert "--served-pair " + SHA_A + " " + SHA_B in command and "read -r file" not in command

    # Neither a file nor a complete read credential: still unconfigured, never an empty success.
    for missing in (stage.OWNER_READ_URL, stage.OWNER_READ_TOKEN):
        partial = {k: v for k, v in env.items() if k != missing}
        assert stage._research_export(partial, identity, transport) == (None, "owner_capture_unconfigured")
    bad = dict(env, **{stage.OWNER_READ_URL: "file:///etc/passwd"})
    assert stage._research_export(bad, identity, transport) == (None, "owner_capture_invalid")
    assert len(calls) == 1
