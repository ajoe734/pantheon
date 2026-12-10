import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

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
    results = stage.run_stage(checks=[], probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=dict(os.environ), lease_held=False, identity_fn=OK)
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
    results = stage.run_stage(checks=[], probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=dict(os.environ), lease_held=False, identity_fn=OK)
    assert results[-1]["status"] == "passed"


def test_mutating_check_needs_lease_and_leaves_verdict_pending():
    calls = []
    check = {"id": "check:m", "kind": "check", "owner": "OWN", "mutates": True, "argv": ["x"], "timeout": 5}
    run = lambda argv, env, timeout: calls.append(argv) or (0, "")  # noqa: E731
    res = stage.run_stage(checks=[check], probes=[], identity=IDENT, base_env={}, lease_held=False,
                          runner=run, identity_fn=OK)
    assert calls == [] and res[-1]["status"] == "skipped"
    assert stage.verdict_status(res) == "pending"
    res = stage.run_stage(checks=[check], probes=[], identity=IDENT, base_env={}, lease_held=True,
                          runner=run, identity_fn=OK)
    assert calls == [["x"]] and stage.verdict_status(res) == "passed"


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
    res = stage.run_stage(checks=[], probes=[], identity=IDENT, base_env={}, lease_held=False, identity_fn=boom)
    assert res[0]["status"] == "failed" and "down" in res[0]["detail"]


def test_load_checks_validates(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"checks": [{"id": "x", "owner": "OWN-1", "argv": ["true"], "mutates": True}]}))
    assert stage.load_checks(path)[0]["mutates"] is True
    assert stage.plan(stage.load_checks(path), [])["mutating"] is True
    path.write_text(json.dumps({"checks": [{"id": "x", "argv": ["true"]}]}))
    with pytest.raises(ValueError):
        stage.load_checks(path)


def test_cli_never_fails_and_bounds_growth(tmp_path, monkeypatch):
    out = tmp_path / "v.json"
    bad = tmp_path / "checks.json"
    bad.write_text("{not json")
    monkeypatch.setattr(stage, "identity_check", OK)
    argv = ["run", "--checks", str(bad), "--probes-dir", str(tmp_path / "none"), "--backend-sha", SHA_A,
            "--frontend-sha", SHA_B, "--fe-url", "https://fe", "--bff-url", "https://bff", "--verdict-out", str(out)]
    assert stage.main(argv) == 0  # a broken declaration is a failed verdict, never a crash
    first = json.loads(out.read_text())
    assert first["acceptance"] == "failed" and first["failed"][0]["owner"] == stage.SELF_OWNER
    assert stage.main(argv) == 0
    assert out.read_text().count("schemaVersion") == 1  # replaced, not appended
    assert stage.main(["pending", *argv[1:]]) == 0
    assert json.loads(out.read_text())["acceptance"] == "pending"


def test_detail_is_truncated_and_checks_capped(tmp_path):
    big = stage._result({"id": "c", "kind": "check", "owner": "O"}, "failed", detail="x" * 10000)
    assert len(big["detail"]) == stage.DETAIL_LIMIT
    probes = [{"id": f"probe:{i}", "kind": "probe", "path": tmp_path / "p", "owner": "O", "executable": True}
              for i in range(300)]
    res = stage.run_stage(checks=[], probes=probes, identity=IDENT, base_env={}, lease_held=False,
                          runner=lambda *a: (0, ""), identity_fn=OK)
    assert len(res) == stage.MAX_CHECKS


def test_missing_declarations_mean_no_extra_checks():
    root = Path(__file__).resolve().parent.parent / "acceptance"
    assert stage.discover_probes(root / "probes") == [] or all(p["owner"] and p["executable"] for p in stage.discover_probes(root / "probes"))
    assert stage.load_checks(root / "no-such-checks.json") == []


def test_readme_example_probe_satisfies_contract(tmp_path):
    readme = (Path(__file__).resolve().parent.parent / "acceptance" / "README.md").read_text()
    body = readme.split("```bash\n", 1)[1].split("```", 1)[0]
    probe(tmp_path, "example", body)
    found = stage.discover_probes(tmp_path)
    assert found[0]["owner"] and found[0]["executable"]


def test_repo_probes_dir_has_no_daily_state_probe():
    repo_probes = Path(__file__).resolve().parent.parent / "acceptance" / "probes"
    assert "probe:persona-day" not in {p["id"] for p in stage.discover_probes(repo_probes)}


def test_replay_root_44247825979_daily_probe_failure_does_not_fail_release():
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
        for svc in ("source-ingest-scheduler", "paper-fleet-reconciler", "paper-signal-producer",
                    "persona", "research-orchestrator-svc"):
            if f"com.docker.compose.service={svc}" in remote_command:
                container_services_seen.append(svc)
                break
        done = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=stdin_text, env=stripped_env, cwd=repo_root,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        return done.returncode, done.stdout, done.stderr

    results = stage.run_stage(checks=[], probes=stage.discover_probes(
        repo_root / "acceptance" / "probes"), identity=IDENT,
        base_env=stripped_env, lease_held=False,
        container_transport=local_container_transport, identity_fn=OK)
    # Feature probes shipped in acceptance/probes skip without viewer credentials (exit 77).
    assert [r["id"] for r in results] == [
        "check:deployed-pair-identity",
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
        "probe:paper-parked-decision-superseded",
        "probe:paper-parked-operator-pause",
        "probe:paper-pool-drawdown-ladder",
        "probe:paper-producer-functional",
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
        "probe:trade-journey-parked-expired",
        "probe:trade-journey-quantity-adjustment",
        "probe:trade-journey-readable",
        "probe:trading-pulse-operator",
    ]
    assert container_services_seen == [
        "source-ingest-scheduler",
        "paper-fleet-reconciler",
        "paper-fleet-reconciler",
        "paper-signal-producer",
        "paper-signal-producer",
        "paper-signal-producer",
        "research-orchestrator-svc",
        "persona",
        "persona",
        "persona",
        "persona",
    ]
    for probe_id in ("probe:cockpit-roster-under-concurrent-reads",
                     "probe:paper-corporate-action-quantity",
                     "probe:paper-ledger-carry-across-bindings",
                     "probe:paper-parked-decision-superseded", "probe:paper-parked-operator-pause",
                     "probe:paper-pool-drawdown-ladder", "probe:paper-producer-functional",
                     "probe:paper-risk-journey", "probe:paper-risk-policy-binding",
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
    results = stage.run_stage(checks=[], probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=env, lease_held=False, identity_fn=OK)
    verdict = stage.build_verdict(status=stage.verdict_status(results), results=results, identity=IDENT, run={})
    text = json.dumps(verdict)
    assert secret not in text and other not in text
    assert "[redacted]" in results[-1]["detail"]


def test_redaction_applies_to_custom_runner_output():
    env = {"ACCEPTANCE_VIEWER_CLIENT_SECRET": "abc-secret-9", "X_PASSWORD": "pw-77", "EMPTY_TOKEN": ""}
    runner = lambda argv, e, t: (1, "got abc-secret-9 and pw-77")  # noqa: E731
    check = {"id": "check:x", "kind": "check", "owner": "OWN-x", "mutates": False, "argv": ["x"], "timeout": 1}
    results = stage.run_stage(checks=[check], probes=[], identity=IDENT, base_env=env, lease_held=False,
                              runner=runner, identity_fn=OK)
    assert "abc-secret-9" not in results[-1]["detail"] and "pw-77" not in results[-1]["detail"]


def test_probe_environment_carries_viewer_identity(tmp_path):
    probe(tmp_path, "viewer", "#!/bin/sh\n# acceptance-owner: OWN\n[ \"$ACCEPTANCE_VIEWER_CLIENT_ID\" = vid ] && [ \"$ACCEPTANCE_VIEWER_CLIENT_SECRET\" = vsec ]\n")
    env = {**os.environ, "ACCEPTANCE_VIEWER_CLIENT_ID": "vid", "ACCEPTANCE_VIEWER_CLIENT_SECRET": "vsec"}
    results = stage.run_stage(checks=[], probes=stage.discover_probes(tmp_path), identity=IDENT,
                              base_env=env, lease_held=False, identity_fn=OK)
    assert results[-1]["status"] == "passed"


def test_plan_declares_redaction():
    assert stage.plan([], [])["redacts_output"] is True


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
    return ["run", "--checks", str(tmp_path / "none.json"), "--probes-dir", str(tmp_path / "none"),
            "--backend-sha", SHA_A, "--frontend-sha", SHA_B, "--fe-url", "https://app.dev.mvl-cap.tw",
            "--bff-url", "https://api.dev.mvl-cap.tw", "--verdict-out", str(out), *extra]


@pytest.mark.parametrize("case, expected", [("passed", "passed"), ("failed", "failed"), ("skipped", "pending")])
def test_cli_exit_code_is_unchanged_in_all_three_crawl_cases(tmp_path, monkeypatch, case, expected):
    _identity_ok(monkeypatch)
    for key, value in VIEWER_ENV.items():
        monkeypatch.setenv(key, value)
    manifest = REPLAY_45684275970 if case == "failed" else _manifest([_route("/management/cockpit")], True)
    original = stage.crawl_check
    monkeypatch.setattr(stage, "crawl_check", lambda **kw: original(
        **kw, minter=lambda *a: TOKEN, runner=_writer(manifest, code=0 if case == "passed" else 1)))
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


def test_without_crawl_flag_the_release_probe_stage_is_unchanged(tmp_path, monkeypatch):
    _identity_ok(monkeypatch)
    out = tmp_path / "v.json"
    assert stage.main(_cli_argv(tmp_path, out, [])) == 0
    verdict = json.loads(out.read_text())
    assert verdict["acceptance"] == "passed"
    assert [c["id"] for c in verdict["checks"]] == ["check:deployed-pair-identity"]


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


def _official_open_probe(fixed=None):
    """Load the probe; scenarios pin FIXED_INSTANT to their own anchor (default _OO_BUILD) so each keeps its
    shape; test_official_open_probe_fixed_instant_constant_and_source reads the shipped constant."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader

    loader = SourceFileLoader("persona_member_book_official_open_probe", str(_OO_PATH))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    module.FIXED_INSTANT = _oo_dt(fixed or _OO_BUILD)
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
            "price": price, "filled": filled, "reason": None if filled else "no_open_price"}
    if reason:
        fill["no_official_open_reason"] = reason
    return fill


def _oo_detail(books, *, lifecycle="paper_running", surfaces=None, members=None, observed_at=None):
    """GET /bff/personas/{id} body: ``books`` is {artifact_ref: book | None (unavailable row)}."""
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


def _oo_official_observed(*, finished_at, source_timestamp, run_id="ingest-official-1", row_count=100,
                          run_status="completed", run_completed_at=None,
                          source_id="tw-official:tw_price_daily:TWSE:0050:f008aad477eaba7b",
                          reasons=None, observed_revision=2, include_freshness_input=True, fi_run_id=None):
    usage = {"credential": {"required": False, "present": True, "valid": True}}
    if include_freshness_input:
        usage["freshness_input"] = {"run_id": fi_run_id or run_id, "source_id": source_id}
    return {
        "source_instance_id": "src-tw-twse-tpex-official-market",
        "observed_revision": observed_revision,
        "freshness": {
            "last_success_at": finished_at,
            "source_timestamp": source_timestamp,
            "status": "fresh",
            "stale": False,
        },
        "last_run": {
            "ingest_run_id": run_id,
            "status": run_status,
            "row_count": row_count,
            "rejected_count": 0,
            "completed_at": run_completed_at or finished_at,
        },
        "usage": usage,
        "reasons": list(reasons) if reasons is not None else ["source:run_derived", "freshness:fresh"],
    }


def _oo_source_detail(observed, *, source_instance_id="src-tw-twse-tpex-official-market",
                      connector_id="tw-twse-tpex-official-market", status="ok"):
    return {
        "data": {
            "id": f"source-detail-{source_instance_id}",
            "source_instance_id": source_instance_id,
            "instance": {"data_source_id": source_instance_id, "connector_id": connector_id},
            "definition": {"definition_id": connector_id},
            "observed": observed,
            "status": status,
            "source": "service_client",
        },
        "meta": {
            "status": status,
            "source": "service_client",
            "surfaces": {"data_source_detail": {"status": status, "source": "service_client"}},
        },
    }


def _oo_default_source(details, build):
    from datetime import datetime, timedelta, timezone

    built = datetime.fromisoformat(build.replace("Z", "+00:00"))
    build_day = built.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    bars = []
    for detail in details.values():
        rows = ((detail.get("data") or {}).get("strategyPool") or {}).get("memberVirtualBooks") or []
        for row in rows:
            latest = ((row.get("book") or {}).get("official_open") or {}).get("latest_official_bar")
            if isinstance(latest, str) and latest:
                bars.append(latest)
    newest = max(bars) if bars else None
    if newest is not None and newest > build_day:
        obs = _oo_official_observed(
            finished_at=f"{newest}T23:35:25Z",
            source_timestamp=f"{newest}T06:30:00Z",
        )
    else:
        prior = (built - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        session = newest or (built.astimezone(timezone(timedelta(hours=8))).date() - timedelta(days=1)).isoformat()
        obs = _oo_official_observed(
            finished_at=prior,
            source_timestamp=f"{session}T06:30:00Z",
            run_id="ingest-pre-deploy",
        )
    return _oo_source_detail(obs)


def _oo_fetch(details, journeys=None, build=_OO_BUILD, *, source=None, source_runs=None, source_list=None, jobs=None):
    """``details`` is {persona_id: detail body}; ``journeys`` serves /bff/management/trade-journeys*."""
    seen = []
    default_source = _oo_default_source(details, build) if source is None else source

    def fetch(path):
        seen.append(path)
        if path == "/bff/version":
            return {"data": {"build_time": build}}
        if path.startswith("/bff/management/data-sources?") or path == "/bff/management/data-sources":
            if callable(source_list):
                return source_list(path)
            if isinstance(source_list, Exception):
                raise source_list
            if source_list is not None:
                return source_list
            return {"data": {"items": [], "status": "ok"}, "page_info": {"next_page_token": None},
                    "meta": {"status": "ok", "surfaces": {"data_sources": {"status": "ok"}}}}
        if path.startswith("/bff/management/data-sources/") and "/runs" in path:
            if callable(source_runs):
                return source_runs(path)
            if isinstance(source_runs, Exception):
                raise source_runs
            if source_runs is not None:
                return source_runs
            obs = (default_source.get("data") or {}).get("observed") if isinstance(default_source, dict) else None
            return {"data": {"observations": [obs] if isinstance(obs, dict) else [], "canaries": [], "status": "ok"},
                    "meta": {"status": "ok", "surfaces": {"data_source_runs": {"status": "ok"}}}}
        if path.startswith("/bff/management/data-sources/"):
            if callable(default_source):
                return default_source(path)
            if isinstance(default_source, Exception):
                raise default_source
            return default_source
        if path.startswith("/bff/jobs/"):
            if callable(jobs):
                return jobs(path)
            if isinstance(jobs, Exception):
                raise jobs
            if isinstance(jobs, dict):
                job_id = path.rsplit("/", 1)[1]
                if job_id in jobs:
                    val = jobs[job_id]
                    if isinstance(val, Exception):
                        raise val
                    return val
            raise RuntimeError("http_404")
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


def test_official_open_probe_is_pending_while_a_book_has_not_read_the_latest_official_bar():
    probe_module = _official_open_probe()
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-11-30", [_oo_fill("2026-11-27", 217.5)])}),
               _OO_OTHER: _oo_detail({"artifact-b": _oo_book("2026-11-26", [])})}
    report = probe_module.run(_oo_fetch(details, _oo_hosted_bff())[0])
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == probe_module.PENDING
    assert report["pending"] == {_OO_OTHER: ["artifact-b:latest_official_bar=2026-11-26:newest=2026-11-30"]}
    assert report["results"][_OO_OTHER] == "pending"


def test_official_open_probe_keeps_a_book_behind_the_newest_official_bar_pending_even_after_the_build():
    """Review P1: a book whose watermark is after the build but older than the newest official bar must not
    be judged against its own stale watermark (that hides a null open older than the available bar)."""
    probe_module = _official_open_probe()
    stale = _oo_book("2026-11-30", [_oo_fill("2026-11-30", None, False)])  # null open, no named reason
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-02", [_oo_fill("2026-11-27", 217.5)])}),
               _OO_OTHER: _oo_detail({"artifact-b": stale})}
    report = probe_module.run(_oo_fetch(details, _oo_hosted_bff())[0])
    assert report["passed"] is False
    assert report["skipped"] is True and report["reason"] == probe_module.PENDING
    assert report["latest_official_bar"] == "2026-12-02" and report["books_checked"] == 1
    assert report["pending"] == {_OO_OTHER: ["artifact-b:latest_official_bar=2026-11-30:newest=2026-12-02"]}
    assert report["results"] == {_OO_OTHER: "pending", _OO_PID: "ok"}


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


def test_official_open_probe_skips_before_the_first_official_bar_after_deploy():
    probe_module = _official_open_probe()
    for book in (_oo_book("2026-11-26", [_oo_fill("2026-11-25", None, False)]),  # build session itself
                 _oo_book(None, [_oo_fill("2026-11-25", None, False)])):  # official reader has no bar yet
        report = probe_module.run(_oo_fetch({_OO_PID: _oo_detail({_OO_REF: book})})[0])
        assert report["skipped"] is True and report["passed"] is False
        assert report["reason"] == probe_module.NO_BOOK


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


def _oo_main(monkeypatch, capsys, probe_module, details, *, journeys=None, build=_OO_BUILD,
             deployed_at=None, source=None, source_runs=None, source_list=None, jobs=None, manifest=None):
    """Run probe_module.main() with mocked BFF/FE responses and return (exit_code, report)."""
    fetch, _ = _oo_fetch(details, journeys, build=build, source=source,
                         source_runs=source_runs, source_list=source_list, jobs=jobs)
    base = "https://bff.example"
    fe_base = "https://fe.example"
    monkeypatch.setenv("ACCEPTANCE_BFF_URL", base)
    monkeypatch.setenv("ACCEPTANCE_FE_URL", fe_base)
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_ID", "viewer")
    monkeypatch.setenv("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")
    dep_manifest = {"deployedAt": deployed_at or build} if manifest is None else manifest
    # the probe no longer reads build_time or deployment.json: the scenario anchor is its fixed instant
    probe_module.FIXED_INSTANT = max(_oo_dt(build), _oo_dt(deployed_at or build))

    def fake_request(req):
        url = req.full_url
        if url == fe_base + "/deployment.json":
            if isinstance(dep_manifest, Exception):
                raise dep_manifest
            return dep_manifest
        assert url.startswith(base)
        path = url[len(base):]
        if path == "/bff/auth/dev-login":
            return {"access_token": "tok"}
        return fetch(path)

    monkeypatch.setattr(probe_module, "_request", fake_request)
    rc = probe_module.main()
    out = capsys.readouterr().out
    return rc, json.loads(out)


def test_official_open_probe_fails_structural_errors_even_without_a_post_build_bar(monkeypatch, capsys):
    """Root 46939789344 regression: structural failures (such as official_open_summary_missing) must exit 1
    even when latest_official_bar is None or not after the Taipei build session; never mask as exit 77."""
    probe_module = _official_open_probe()
    build = "2026-12-02T18:28:10Z"  # 2026-12-03 02:28:10 Asia/Taipei -> build_session 2026-12-03
    third = "persona-2448c7053e33ea48da47"
    stale = {"fills": [_oo_fill("2026-12-02", None, False)]}
    root_details = {
        third: _oo_detail({"artifact-persona-paper-06d4775a9b6a8f63b311": stale}),
        _OO_PID: _oo_detail({"artifact-persona-paper-039ad01f8bcd2b4aa466": stale}),
        _OO_OTHER: _oo_detail({"artifact-persona-paper-a81b4fd15944698341aa": stale}),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, root_details, build=build)
    assert rc == 1
    assert report["skipped"] is False and report["passed"] is False and "reason" not in report
    assert report["fixed_instant"] == "2026-12-02T18:28:10+00:00" and report["latest_official_bar"] is None
    assert report["trading_personas"] == 3 and report["books_checked"] == 0
    assert report["failed"] == {
        third: ["official_open_summary_missing:artifact-persona-paper-06d4775a9b6a8f63b311"],
        _OO_PID: ["official_open_summary_missing:artifact-persona-paper-039ad01f8bcd2b4aa466"],
        _OO_OTHER: ["official_open_summary_missing:artifact-persona-paper-a81b4fd15944698341aa"],
    }
    assert report["results"] == {third: "failed", _OO_PID: "failed", _OO_OTHER: "failed"}

    # Even when another trading persona is validly waiting on the build session, every structural failure
    # still takes precedence over the NO_BOOK skip.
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
        rc, report = _oo_main(monkeypatch, capsys, probe_module, {_OO_PID: waiting, _OO_OTHER: bad_detail}, build=build)
        assert rc == 1, name
        assert report["skipped"] is False and report["passed"] is False and "reason" not in report, name
        assert report["failed"] == {_OO_OTHER: expected}, name
        assert report["results"] == {_OO_PID: "ok", _OO_OTHER: "failed"}, name


def test_official_open_probe_waiting_and_qualifying_bar_controls(monkeypatch, capsys):
    """Focused controls for valid waiting (77), structural failure with qualifying bar elsewhere (1),
    and complete structures with a qualifying bar after the Taipei build session (0)."""
    probe_module = _official_open_probe()
    build = "2026-12-02T18:28:10Z"  # 2026-12-03 02:28:10 Asia/Taipei
    third = "persona-2448c7053e33ea48da47"

    # Complete structures still waiting on the Taipei build session itself (2026-12-03) -> skip 77.
    for bar in ("2026-12-03", None):
        details = {
            third: _oo_detail({"artifact-a": _oo_book(bar, [])}),
            _OO_PID: _oo_detail({"artifact-b": _oo_book(bar, [])}),
            _OO_OTHER: _oo_detail({"artifact-c": _oo_book(bar, [])}),
        }
        rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build)
        assert rc == 77
        assert report["skipped"] is True and report["passed"] is False
        assert report["reason"] == probe_module.NO_BOOK
        assert report["fixed_instant"] and report["latest_official_bar"] == bar
        assert report["failed"] == {} and report["books_checked"] == 0

    # One structural error while two other books already have a qualifying bar (2026-12-04 > 2026-12-03) -> fail 1.
    qualifying = _oo_book("2026-12-04", [])
    mixed = {
        third: _oo_detail({"artifact-a": {"fills": []}}),
        _OO_PID: _oo_detail({"artifact-b": qualifying}),
        _OO_OTHER: _oo_detail({"artifact-c": qualifying}),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, mixed, build=build)
    assert rc == 1
    assert report["skipped"] is False and report["passed"] is False and "reason" not in report
    assert report["books_checked"] == 2 and report["latest_official_bar"] == "2026-12-04"
    assert report["failed"] == {third: ["official_open_summary_missing:artifact-a"]}

    # All three complete structures with a qualifying bar (2026-12-04 > 2026-12-03) -> pass 0.
    ready = {
        third: _oo_detail({"artifact-a": qualifying}),
        _OO_PID: _oo_detail({"artifact-b": qualifying}),
        _OO_OTHER: _oo_detail({"artifact-c": qualifying}),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, ready, build=build)
    assert rc == 0
    assert report["skipped"] is False and report["passed"] is True and "reason" not in report
    assert report["books_checked"] == 3 and report["latest_official_bar"] == "2026-12-04"
    assert report["failed"] == {}


def test_official_open_probe_without_credentials_exits_77():
    env = {k: v for k, v in os.environ.items() if not k.startswith("ACCEPTANCE_")}
    done = subprocess.run([sys.executable, str(_OO_PATH)], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 77 and "skipped" in done.stdout


def _oo_real_datasources_bff(observations):
    """Real BFF create_datasources_router (viewer role) serving authentic SourceObservedState rows."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.control_plane.bff.auth.policy import (
        bff_error,
        require_operator_role,
        require_read_role,
    )
    from services.control_plane.bff.console_gap.datasources import create_datasources_router
    from services.control_plane.bff.core.errors import register_error_handlers
    from services.control_plane.bff.management_read_models.router import _default_snapshot_meta
    from services.control_plane.bff.models import OperatorIdentity, utc_now
    from services.control_plane.bff.source_management_client import SourceManagementClientError

    sid = "src-tw-twse-tpex-official-market"
    cid = "tw-twse-tpex-official-market"
    instance = {
        "data_source_id": sid, "source_instance_id": sid, "connector_id": cid,
        "definition_id": cid, "provider": "TWSE/TPEX", "source_class": "market_daily",
        "datasets": [{"dataset_id": "tw_price_daily", "dataset_class": "market_daily"}],
        "markets": ["TW"], "lifecycle_state": "enabled", "revision": 1,
    }
    desired = {
        "source_instance_id": sid, "revision": 1, "desired_lifecycle": "enabled",
        "definition_id": cid, "definition_deployment_sha": "8090f759",
        "connector_config": {}, "schedule": {"enabled": True, "interval_seconds": 86400},
    }
    defn = {"definition_id": cid, "provider": "TWSE/TPEX", "definition_state": "supported",
            "deployment_sha": "8090f759"}

    class FakeClient:
        configured = True

        def get_source(self, source_instance_id):
            if source_instance_id != sid:
                raise SourceManagementClientError("not found", status_code=404)
            return {"source": instance, "desired": desired,
                    "observed": observations[0] if observations else None}

        def get_connector_definition(self, def_id):
            return {"definition": defn}

        def list_source_observations(self, source_instance_id, limit=50):
            if source_instance_id != sid:
                raise SourceManagementClientError("not found", status_code=404)
            return {"observations": list(observations)[:limit]}

        def list_source_canaries(self, source_instance_id, limit=50):
            return {"canaries": []}

    def viewer_identity(auth):
        assert auth == "Bearer viewer-001:viewer"
        return OperatorIdentity(operator_id="viewer-001", roles=["viewer"])

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(create_datasources_router(
        extract_identity=viewer_identity,
        require_read_role=require_read_role,
        require_operator_role=require_operator_role,
        snapshot_meta=_default_snapshot_meta,
        utc_now=utc_now,
        get_source_management_client=lambda: FakeClient(),
        bff_error=bff_error,
    ))
    http = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": "Bearer viewer-001:viewer"}

    def call(path):
        resp = http.get(path, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"http_{resp.status_code}")
        return resp.json()

    return call


def test_official_open_probe_root_47182018543_post_switch_prior_session_receipt_via_real_bff(monkeypatch, capsys):
    """DEC04 Root 47182018543 regression through real build_run_derived_observed_state + real BFF datasources
    router (viewer role) + real BFF trade-journey detail router.

    Build: 2026-12-03T19:30:26Z (Taipei build_session 2026-12-04).
    Hosted switch/activation: 2026-12-03T21:00:33Z.
    Scheduled ingest-31008487183c finished 2026-12-03T23:35:25Z (9292s after activation) with real
    Taipei 2026-12-03 official bars (0050, 2317, 2330). Session-date cutoff (newest > build_day) used to
    falsely skip this genuinely post-deploy evidence.
    """
    from types import SimpleNamespace
    from services.source_ingestion.source_management_commands import build_run_derived_observed_state
    from services.source_ingestion.source_management_models import (
        CanaryState, CredentialState, EffectiveLifecycleState, HealthState,
        ReconciliationStatus, SourceObservedState, ValidationState,
    )

    probe_module = _official_open_probe()
    build = "2026-12-03T19:30:26Z"       # Taipei 2026-12-04 03:30:26
    deployed_at = "2026-12-03T21:00:33Z"  # Root 47182018543 hosted activation
    third = "persona-2448c7053e33ea48da47"
    instance = SimpleNamespace(data_source_id="src-tw-twse-tpex-official-market",
                               definition_id="tw-twse-tpex-official-market")
    desired = SimpleNamespace(revision=1, desired_lifecycle="enabled")

    def build_obs(*, run_id, finished_at, source_ts, source_id, normalized_count=100):
        return build_run_derived_observed_state(
            prior=None, desired=desired, instance=instance,
            freshness={
                "status": "fresh", "stale": False, "last_success_at": finished_at,
                "source_timestamp": source_ts, "last_watermark": source_ts[:10],
                "age_seconds": 10, "stale_threshold_seconds": 86400,
                "latest_run": {"ingest_run_id": run_id, "status": "completed", "trigger_type": "scheduled",
                               "normalized_count": normalized_count, "rejected_count": 0, "finished_at": finished_at},
                "latest_receipt": {"started_at": finished_at, "finished_at": finished_at},
            },
            run_status="completed",
            observed_at=finished_at,
            freshness_input={"run_id": run_id, "source_id": source_id},
        ).to_dict()

    # A. Pre-arrival (ingest-aea8b29b2398 from 2026-12-02T23:36:51Z <= deploy_cutoff): legitimate wait (77).
    pre_obs = build_obs(
        run_id="ingest-aea8b29b2398", finished_at="2026-12-02T23:36:51Z",
        source_ts="2026-12-02T06:30:00Z", source_id="tw-official:tw_price_daily:TWSE:0050:eb897e7817ca9f9b",
    )
    pre_ds = _oo_real_datasources_bff([pre_obs])
    stale_details = {
        third: _oo_detail({"artifact-a": _oo_book("2026-12-02", [])}, observed_at="2026-12-03T10:05:00Z"),
        _OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-02", [_oo_fill("2026-11-27", 217.5)])},
                            observed_at="2026-12-03T10:05:00Z"),
        _OO_OTHER: _oo_detail({"artifact-c": _oo_book("2026-12-02", [])}, observed_at="2026-12-03T10:05:00Z"),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, stale_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=pre_ds, source_runs=pre_ds)
    assert rc == 77
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == probe_module.NO_BOOK
    assert report["fixed_instant"] == "2026-12-03T21:00:33+00:00"
    assert report["official_receipt"]["arrived_after_deploy"] is False and report["books_checked"] == 0

    # B. Post-switch ingest-31008487183c arrived at 23:35:25Z (session 2026-12-03), books still on 2026-12-02 -> pending (77).
    post_obs = build_obs(
        run_id="ingest-31008487183c", finished_at="2026-12-03T23:35:25Z",
        source_ts="2026-12-03T06:30:00Z", source_id="tw-official:tw_price_daily:TWSE:0050:f008aad477eaba7b",
    )
    post_ds = _oo_real_datasources_bff([post_obs])
    rc, report = _oo_main(monkeypatch, capsys, probe_module, stale_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=post_ds, source_runs=post_ds)
    assert rc == 77
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == probe_module.PENDING
    assert report["target_official_bar"] == "2026-12-03"
    assert report["official_receipt"]["qualifies"] is True
    assert report["official_receipt"]["ingest_run_id"] == "ingest-31008487183c"
    assert set(report["pending"]) == {third, _OO_PID, _OO_OTHER}

    # C. Books refreshed post-switch with 2026-12-03 (even though build_session is 2026-12-04!) -> PASS (0).
    fresh_details = {
        third: _oo_detail({"artifact-a": _oo_book("2026-12-03", [_oo_fill("2026-12-02", 95.35, symbol="0050.TW")])},
                          observed_at="2026-12-04T00:05:00Z"),
        _OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                            observed_at="2026-12-04T00:05:00Z"),
        _OO_OTHER: _oo_detail({"artifact-c": _oo_book("2026-12-03", [_oo_fill("2026-12-02", 2225.0, symbol="2330.TW")])},
                              observed_at="2026-12-04T00:05:00Z"),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, fresh_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=post_ds, source_runs=post_ds)
    assert rc == 0
    assert report["passed"] is True and report["skipped"] is False and report["failed"] == {}
    assert report["fixed_instant"] == "2026-12-03T21:00:33+00:00" and report["target_official_bar"] == "2026-12-03"
    assert report["books_checked"] == 3 and report["results"] == {third: "ok", _OO_PID: "ok", _OO_OTHER: "ok"}

    # D. Same post-switch ingest with a wrong settlement price -> FAIL (1), never skipped.
    bad_details = {
        **fresh_details,
        _OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.0)])},
                            observed_at="2026-12-04T00:05:00Z"),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, bad_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=post_ds, source_runs=post_ds)
    assert rc == 1 and report["passed"] is False and report["skipped"] is False
    assert report["failed"][_OO_PID] == [
        f"fill_price_not_settlement:{_OO_REF}:2317.TW:2026-11-27:member=217.0:settlement=217.5"]

    # E. Command snapshot sitting above the run-derived observation -> falls back to real /runs?limit=50 and PASSES (0).
    cmd_snap = SourceObservedState(
        source_instance_id="src-tw-twse-tpex-official-market", desired_revision=1, observed_revision=2,
        reconciliation_status=ReconciliationStatus.CONVERGED, effective_lifecycle=EffectiveLifecycleState.ENABLED,
        definition={"definition_id": "tw-twse-tpex-official-market", "deployment_sha": "8090f759", "state": "supported"},
        credential_state=CredentialState.NOT_REQUIRED, validation_state=ValidationState.PASSED,
        canary_state=CanaryState.PASSED, health_state=HealthState.HEALTHY,
        freshness={}, last_run={}, usage={}, reasons=(), observed_at="2026-12-03T23:40:00Z",
    ).to_dict()
    cmd_ds = _oo_real_datasources_bff([cmd_snap, post_obs])
    rc, report = _oo_main(monkeypatch, capsys, probe_module, fresh_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=cmd_ds, source_runs=cmd_ds)
    assert rc == 0 and report["passed"] is True and report["books_checked"] == 3


def test_official_open_probe_same_session_bar_after_deploy_passes_and_stale_observed_at_waits(monkeypatch, capsys):
    """A same-session official bar delivered after deploy passes once books refresh post-deploy;
    a persona whose member_virtual_books.observed_at is at/before the qualifying receipt's finished_at stays
    pending even if its latest_official_bar already matches receipt_session."""
    probe_module = _official_open_probe()
    build = "2026-12-03T01:00:00Z"       # Taipei 2026-12-03 09:00
    deployed_at = "2026-12-03T02:00:00Z"  # Taipei 2026-12-03 10:00
    obs = _oo_official_observed(
        finished_at="2026-12-03T07:00:00Z", source_timestamp="2026-12-03T06:30:00Z", run_id="ingest-same-day",
    )
    src = _oo_source_detail(obs)

    # observed_at before the receipt's finished_at (07:00Z) -> pending (77) even though latest_official_bar == 2026-12-03.
    stale_obs_details = {
        _OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                            observed_at="2026-12-03T01:30:00Z"),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, stale_obs_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=src)
    assert rc == 77 and report["reason"] == probe_module.PENDING
    assert any(item.endswith("observation_before_latest_official_receipt:observed_at=2026-12-03T01:30:00+00:00"
                             ":receipt_finished_at=2026-12-03T07:00:00+00:00")
               for item in report["pending"][_OO_PID])

    # observed_at after the receipt's finished_at -> same-session bar passes (0).
    fresh_obs_details = {
        _OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                            observed_at="2026-12-03T10:00:00Z"),
    }
    rc, report = _oo_main(monkeypatch, capsys, probe_module, fresh_obs_details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=src)
    assert rc == 0 and report["passed"] is True
    assert report["target_official_bar"] == "2026-12-03" and report["books_checked"] == 1


def _oo_real_jobs_bff(monkeypatch, jobs_by_run_id, *, unavailable=False):
    """Real BFF create_jobs_router + JobReadPort (viewer role) serving authentic IngestRun/IngestReceipt."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.control_plane.bff.auth.policy import bff_error, require_operator_role, require_read_role
    from services.control_plane.bff.core.errors import register_error_handlers
    from services.control_plane.bff.jobs.router import create_jobs_router
    from services.control_plane.bff.models import OperatorIdentity, utc_now
    from services.control_plane.bff.ports.job_read import JobReadPort

    monkeypatch.setenv("PANTHEON_SOURCE_INGEST_API_URL", "http://source-ingest.test")

    def fake_http_get(url):
        if unavailable:
            return False, None
        prefix = "http://source-ingest.test/api/source-ingest/jobs/"
        if url.startswith(prefix):
            rid = url[len(prefix):]
            return True, jobs_by_run_id.get(rid)
        return True, None

    port = JobReadPort(http_get=fake_http_get)

    def viewer_identity(auth):
        assert auth == "Bearer viewer-001:viewer"
        return OperatorIdentity(operator_id="viewer-001", roles=["viewer"])

    def read_surface_meta(_dataset, surface_key, *, snapshot_at, surface=None, has_data=True, **_kw):
        status = "ok" if has_data else "unavailable"
        return {"snapshot_at": snapshot_at, "status": status, "surfaces": {surface_key: surface or {"status": status}}}

    def dataset_surface_status(_dataset, *, source="source_ingestion", has_data=True, **_kw):
        return {"status": "ok" if has_data else "unavailable", "source": source}

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(create_jobs_router(
        read_surface=port,
        extract_identity=viewer_identity,
        require_read_role=require_read_role,
        require_operator_role=require_operator_role,
        bff_error=bff_error,
        utc_now=utc_now,
        page_slice=lambda items, _tok, size: (items[:size], None),
        read_surface_meta=read_surface_meta,
        dataset_surface_status=dataset_surface_status,
        raise_if_read_surface_unavailable=lambda *_a, **_kw: None,
        reject_body_idempotency_key=lambda _b: None,
        resolve_final_idempotency_key=lambda k: k or "idem",
        submit_job_action=lambda *_a, **_kw: {},
    ))
    http = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": "Bearer viewer-001:viewer"}

    def call(path):
        resp = http.get(path, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"http_{resp.status_code}")
        return resp.json()

    return call


def _oo_ingest_job_payload(
    *, run_id, finished_at, normalized_count, connector_id="tw-twse-tpex-official-market",
    run_status="completed", receipt_status="completed", source_timestamp="2026-12-03T06:30:00Z",
    source_timestamp_status="valid", typed_failure=None, source_ids=None,
):
    from services.source_ingestion.connectors.base import IngestRun, IngestRunStatus, SourceType
    from services.source_ingestion.scheduler import IngestReceipt

    run = IngestRun(
        ingest_run_id=run_id, connector_id=connector_id, source_type=SourceType.MARKET,
        trigger_type="scheduled", trace_id=f"trace-{run_id}", status=IngestRunStatus(run_status),
        started_at=finished_at, finished_at=finished_at,
        raw_count=normalized_count, normalized_count=normalized_count, rejected_count=0,
    )
    evidence_refs = {"source_ids": source_ids} if source_ids is not None else {}
    receipt = IngestReceipt(
        ingest_run_id=run_id, connector_id=connector_id, status=receipt_status,
        trigger_type="scheduled", trace_id=f"trace-{run_id}",
        started_at=finished_at, finished_at=finished_at,
        raw_count=normalized_count, normalized_count=normalized_count, rejected_count=0,
        watermark=source_timestamp[:10] if isinstance(source_timestamp, str) and len(source_timestamp) >= 10 else None,
        source_timestamp=source_timestamp, source_timestamp_status=source_timestamp_status,
        evidence_refs=evidence_refs, typed_failure=typed_failure,
    )
    return {"run": run.to_dict(), "receipt": receipt.to_dict()}


def test_official_open_probe_rejects_empty_non_official_pending_or_failed_receipts_and_handles_later_failure(
    monkeypatch, capsys,
):
    """0-row completed runs, non-tw-official lineage, pending_next_completed_run, and same-run
    post-processing failures never qualify; a different later failed run requires independent positive
    run-bound proof (via /runs observation or /bff/jobs/job-ingest-{id}) and stays pending without it."""
    probe_module = _official_open_probe()
    build = "2026-12-03T19:30:26Z"
    deployed_at = "2026-12-03T21:00:33Z"
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                                   observed_at="2026-12-04T00:05:00Z")}

    non_qualifying = {
        "empty_delivery": _oo_official_observed(
            finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z", row_count=0,
        ),
        "collector_lineage": _oo_official_observed(
            finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z",
            source_id="collector:collector-tw-twse-price-history:2026-12-03",
        ),
        "pending_next_run": _oo_official_observed(
            finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z",
            reasons=["source:run_derived", "freshness:fresh", "pending_next_completed_run"],
        ),
        "same_run_post_proc_failed": _oo_official_observed(
            finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z",
            run_id="ingest-same", fi_run_id="ingest-same", run_status="failed", row_count=100,
        ),
    }
    for name, obs in non_qualifying.items():
        rc, report = _oo_main(monkeypatch, capsys, probe_module, details, journeys=_oo_hosted_bff(),
                              build=build, deployed_at=deployed_at, source=_oo_source_detail(obs))
        assert rc == 77, name
        assert report["skipped"] is True and report["passed"] is False and report["reason"] == probe_module.NO_BOOK, name
        assert report["official_receipt"]["qualifies"] is False, name

    # A DIFFERENT later failed run cannot bypass row_count on its own: without independent proof -> PENDING (77).
    later_failed = _oo_official_observed(
        finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z",
        run_id="ingest-later-failed", fi_run_id="ingest-31008487183c",
        run_status="failed", run_completed_at="2026-12-03T23:55:00Z", row_count=0,
    )
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=_oo_source_detail(later_failed))
    assert rc == 77 and report["skipped"] is True and report["passed"] is False
    assert report["reason"] == probe_module.NO_BOOK
    assert report["official_receipt"]["qualifies"] is False
    assert report["official_receipt"]["reason"] == "run_delivery_unverified"

    # With an earlier qualifying observation preserved in /runs?limit=50 -> PASS (0).
    from types import SimpleNamespace
    from services.source_ingestion.source_management_commands import build_run_derived_observed_state

    inst = SimpleNamespace(data_source_id="src-tw-twse-tpex-official-market",
                           definition_id="tw-twse-tpex-official-market")
    desired = SimpleNamespace(revision=1, desired_lifecycle="enabled")
    earlier_pos = {**build_run_derived_observed_state(
        prior=None, desired=desired, instance=inst,
        freshness={"status": "fresh", "stale": False, "last_success_at": "2026-12-03T23:35:25Z",
                   "source_timestamp": "2026-12-03T06:30:00Z",
                   "latest_run": {"ingest_run_id": "ingest-31008487183c", "status": "completed",
                                  "finished_at": "2026-12-03T23:35:25Z", "normalized_count": 100}},
        run_status="completed", observed_at="2026-12-03T23:35:25Z",
        freshness_input={"run_id": "ingest-31008487183c",
                         "source_id": "tw-official:tw_price_daily:TWSE:0050:f008aad477eaba7b"},
    ).to_dict(), "observed_revision": 1}
    later_failed_obs = {**build_run_derived_observed_state(
        prior=None, desired=desired, instance=inst,
        freshness={"status": "fresh", "stale": False, "last_success_at": "2026-12-03T23:35:25Z",
                   "source_timestamp": "2026-12-03T06:30:00Z",
                   "latest_run": {"ingest_run_id": "ingest-later-failed", "status": "failed",
                                  "finished_at": "2026-12-03T23:55:00Z", "normalized_count": 0}},
        run_status="failed", observed_at="2026-12-03T23:55:00Z",
        freshness_input={"run_id": "ingest-31008487183c",
                         "source_id": "tw-official:tw_price_daily:TWSE:0050:f008aad477eaba7b"},
    ).to_dict(), "observed_revision": 2}
    runs_ds = _oo_real_datasources_bff([later_failed_obs, earlier_pos])
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=runs_ds, source_runs=runs_ds)
    assert rc == 0 and report["passed"] is True
    assert report["official_receipt"]["ingest_run_id"] == "ingest-31008487183c"
    assert report["official_receipt"]["delivery_proof"] == "observed_last_run"

    # With overwritten single revision in /runs and real BFF /bff/jobs/job-ingest-{run_id} proving positive delivery -> PASS (0).
    single_ds = _oo_real_datasources_bff([later_failed_obs])
    real_jobs = _oo_real_jobs_bff(monkeypatch, {
        "ingest-31008487183c": _oo_ingest_job_payload(
            run_id="ingest-31008487183c", finished_at="2026-12-03T23:35:25Z", normalized_count=100,
            source_timestamp="2026-12-03T06:30:00Z",
            source_ids=["tw-official:tw_price_daily:TWSE:0050:f008aad477eaba7b"],
        ),
    })
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=single_ds, source_runs=single_ds,
                          jobs=real_jobs)
    assert rc == 0 and report["passed"] is True and report["books_checked"] == 1
    assert report["official_receipt"]["ingest_run_id"] == "ingest-31008487183c"
    assert report["official_receipt"]["delivery_proof"] == "bff_ingest_job"
    assert report["official_receipt"]["row_count"] == 100


def test_official_open_probe_retained_winner_counterexample_and_independent_job_proof(monkeypatch, capsys):
    """DEC04_MEMBER_PROBE_RETAINED_WINNER_COUNTEREXAMPLE regression using real
    SourceIngestionRuntime._note_run_winner_record, build_run_derived_observed_state, real BFF
    datasources router, and real BFF jobs router (IngestRun + IngestReceipt).

    An empty post-deploy completed ingest carries forward the prior pre-deploy TWSE winner record.
    Even after a different later failed run overwrites last_run, the probe must never bypass row_count
    or pass on an old member book; it must read /runs and /bff/jobs/job-ingest-{run_id} (never
    command /receipts), reject empty/failed/mismatched/pre-deploy jobs, fail closed on 503 job outage,
    and keep unrecovered proof pending (exit 77).
    """
    from threading import RLock
    from types import SimpleNamespace
    from services.source_ingestion.runtime import SourceIngestionRuntime
    from services.source_ingestion.source_management_commands import build_run_derived_observed_state

    probe_module = _official_open_probe()
    connector = "tw-twse-tpex-official-market"
    record = SimpleNamespace(source_id="tw-official:tw_price_daily:TWSE:2317:retained-fixture", is_rejected=False)
    runtime = SimpleNamespace(_registry_cache_lock=RLock(), _run_winner_records={connector: ("ingest-before-deploy", record)})
    empty_run = "ingest-empty-post-deploy"
    SourceIngestionRuntime._note_run_winner_record(runtime, connector, empty_run, [])
    assert runtime._run_winner_records[connector] == (empty_run, record)

    before, after, later = "2026-12-03T12:00:00Z", "2026-12-03T23:35:25Z", "2026-12-03T23:55:00Z"
    deployed_at = "2026-12-03T21:00:33Z"
    old_book_details = {
        "member-book-replay-persona": _oo_detail({"retained-member": _oo_book("2026-12-02", [])},
                                                 observed_at="2026-12-04T00:05:00Z"),
    }

    def make_state(success, proof, latest, status, completed, count):
        return build_run_derived_observed_state(
            prior=None, desired=SimpleNamespace(revision=1, desired_lifecycle="enabled"),
            instance=SimpleNamespace(data_source_id="src-" + connector, definition_id=connector),
            freshness={"status": "stale", "last_success_at": success, "source_timestamp": "2026-12-02T06:30:00Z",
                       "latest_run": {"ingest_run_id": latest, "status": status, "finished_at": completed,
                                      "normalized_count": count}},
            run_status=status, observed_at="2026-12-04T00:00:00Z",
            freshness_input={"run_id": proof, "source_id": record.source_id},
        ).to_dict()

    # 1. Exact verify-carry.py replay: all 3 cases skip (never pass on an old member book); never read /receipts.
    empty_job_bff = _oo_real_jobs_bff(monkeypatch, {
        empty_run: _oo_ingest_job_payload(
            run_id=empty_run, finished_at=after, normalized_count=0,
            source_timestamp=None, source_timestamp_status="missing", source_ids=[],
        ),
    })
    replay_cases = {
        "before_deploy_receipt": (before, "ingest-before-deploy", "ingest-before-deploy", "completed", before, 100, "before_deploy_cutoff", False, False),
        "empty_latest": (after, empty_run, empty_run, "completed", after, 0, "empty_official_delivery", True, False),
        "empty_then_later_failed": (after, empty_run, "ingest-later-failed", "failed", later, 0, "empty_official_delivery", True, True),
    }
    for name, (success, proof, latest, status, completed, count, exp_reason, exp_runs, exp_job) in replay_cases.items():
        state = make_state(success, proof, latest, status, completed, count)
        ds = _oo_real_datasources_bff([state])
        fetch, seen = _oo_fetch(old_book_details, source=ds, source_runs=ds, jobs=empty_job_bff)
        probe_module.FIXED_INSTANT = _oo_dt(deployed_at)
        verdict = probe_module.run(fetch)
        assert verdict["passed"] is False and verdict["skipped"] is True and verdict["books_checked"] == 0, name
        assert verdict["reason"] == probe_module.NO_BOOK, name
        assert verdict["official_receipt"]["qualifies"] is False and verdict["official_receipt"]["reason"] == exp_reason, name
        assert any("/runs?" in url for url in seen) is exp_runs, name
        assert any(f"/bff/jobs/job-ingest-{empty_run}" == url for url in seen) is exp_job, name
        assert not any("/receipts" in url for url in seen), name

    # 2. empty_then_later_failed with 404 job lookup (no recoverable intake evidence) stays pending (exit 77).
    later_state = make_state(after, empty_run, "ingest-later-failed", "failed", later, 0)
    later_ds = _oo_real_datasources_bff([later_state])
    rc, report = _oo_main(monkeypatch, capsys, probe_module, old_book_details,
                          deployed_at=deployed_at, source=later_ds, source_runs=later_ds,
                          jobs=_oo_real_jobs_bff(monkeypatch, {}))
    assert rc == 77 and report["passed"] is False and report["skipped"] is True and report["books_checked"] == 0
    assert report["official_receipt"]["reason"] == "run_delivery_unverified"

    # 3. Negative job-proof controls via real BFF jobs router: post-proc failure, wrong connector, pre-deploy time, non-official source_ids.
    pos_state = make_state(after, "ingest-pos-1", "ingest-later-failed", "failed", later, 0)
    pos_ds = _oo_real_datasources_bff([pos_state])
    bad_jobs = {
        "post_proc_failed": (_oo_ingest_job_payload(
            run_id="ingest-pos-1", finished_at=after, normalized_count=100,
            run_status="completed", receipt_status="failed", typed_failure={"code": "ack_failed"},
        ), "receipt_run_failed"),
        "wrong_connector": (_oo_ingest_job_payload(
            run_id="ingest-pos-1", finished_at=after, normalized_count=100, connector_id="other-connector",
        ), "job_connector_mismatch"),
        "pre_deploy_job": (_oo_ingest_job_payload(
            run_id="ingest-pos-1", finished_at=before, normalized_count=100,
        ), "before_deploy_cutoff"),
        "collector_source_ids": (_oo_ingest_job_payload(
            run_id="ingest-pos-1", finished_at=after, normalized_count=100,
            source_ids=["collector:collector-tw-twse-price-history:2026-12-03"],
        ), "non_official_lineage"),
    }
    for name, (payload, exp_reason) in bad_jobs.items():
        jobs_bff = _oo_real_jobs_bff(monkeypatch, {"ingest-pos-1": payload})
        rc, report = _oo_main(monkeypatch, capsys, probe_module, old_book_details,
                              deployed_at=deployed_at, source=pos_ds, source_runs=pos_ds, jobs=jobs_bff)
        assert rc == 77 and report["passed"] is False and report["skipped"] is True, name
        assert report["official_receipt"]["qualifies"] is False and report["official_receipt"]["reason"] == exp_reason, name

    # 4. Outage (HTTP 503 JobSourceUnavailableError) on /bff/jobs/job-ingest-{run_id} fails closed (exit 1).
    unavail_jobs = _oo_real_jobs_bff(monkeypatch, {}, unavailable=True)
    rc, report = _oo_main(monkeypatch, capsys, probe_module, old_book_details,
                          deployed_at=deployed_at, source=pos_ds, source_runs=pos_ds, jobs=unavail_jobs)
    assert rc == 1 and report["passed"] is False and report["skipped"] is False
    assert report["failed"]["official_source"] == ["official_source_job_unavailable:http_503"]


def test_official_open_probe_fails_on_unavailable_or_missing_official_source_and_supports_list_fallback(
    monkeypatch, capsys,
):
    """Unavailable/missing official source surfaces or missing deployedAt fail (exit 1), never skip;
    HTTP 404 on the direct detail path falls back to paginated /bff/management/data-sources."""
    probe_module = _official_open_probe()
    build = "2026-12-03T19:30:26Z"
    deployed_at = "2026-12-03T21:00:33Z"
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                                   observed_at="2026-12-04T00:05:00Z")}

    # 1. Detail returns HTTP 503 -> fail (1).
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build, deployed_at=deployed_at,
                          source=RuntimeError("http_503"))
    assert rc == 1 and report["skipped"] is False and report["failed"]["official_source"] == ["official_source_unavailable:http_503"]

    # 2. Detail returns 404 and list has no matching connector -> fail (1).
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build, deployed_at=deployed_at,
                          source=RuntimeError("http_404"))
    assert rc == 1 and report["skipped"] is False and report["failed"]["official_source"] == ["official_source_missing"]

    # 3. Detail returns 404 and paginated list finds tw-twse-tpex-official-market on page 2 -> PASS (0).
    post_obs = _oo_official_observed(finished_at="2026-12-03T23:35:25Z", source_timestamp="2026-12-03T06:30:00Z")

    def paged_list(path):
        if "page_token=p2" not in path:
            return {"data": {"items": [{"source_instance_id": "src-other", "connector_id": "other"}], "status": "ok"},
                    "page_info": {"next_page_token": "p2"},
                    "meta": {"status": "ok", "surfaces": {"data_sources": {"status": "ok"}}}}
        return {"data": {"items": [{"source_instance_id": "src-alt-official",
                                    "connector_id": "tw-twse-tpex-official-market", "observed": post_obs}],
                         "status": "ok"},
                "page_info": {"next_page_token": None},
                "meta": {"status": "ok", "surfaces": {"data_sources": {"status": "ok"}}}}

    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, journeys=_oo_hosted_bff(),
                          build=build, deployed_at=deployed_at, source=RuntimeError("http_404"),
                          source_list=paged_list)
    assert rc == 0 and report["passed"] is True and report["official_receipt"]["source_instance_id"] == "src-alt-official"

    # 4. Qualifying post-deploy run missing source_timestamp -> fail (1), never silently skipped.
    no_ts = _oo_official_observed(finished_at="2026-12-03T23:35:25Z", source_timestamp=None)
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build, deployed_at=deployed_at,
                          source=_oo_source_detail(no_ts))
    assert rc == 1 and report["failed"]["official_source"] == ["official_source_timestamp_missing"]

    # 5. deployment.json is no longer read (FIXED_INSTANT anchors the probe): a manifest without deployedAt
    #    no longer fails with deployed_at_unknown (changed assertion, see evidence.json).
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build, manifest={"frontendSha": "abc"})
    assert "reason" not in report or report["reason"] != "deployed_at_unknown"

    # 6. BFF PR #8400 degraded observation_unavailable payload (via real create_datasources_router) -> fail (1).
    real_unavail_ds = _oo_real_datasources_bff([])
    rc, report = _oo_main(monkeypatch, capsys, probe_module, details, build=build, deployed_at=deployed_at,
                          source=real_unavail_ds, source_runs=real_unavail_ds)
    assert rc == 1 and report["skipped"] is False
    assert report["failed"]["official_source"] == ["official_source_observation_unavailable"]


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
    assert stage.read_compose_service(tmp_path / "p_hash") == "paper-fleet-reconciler"

    # Invalid/conflicting compose headers fail closed and never silently fall back to the runner.
    runner_calls = []
    results = stage.run_stage(
        checks=[], probes=[found["probe:p_bad"], found["probe:p_conflict"]],
        identity=IDENT, base_env=_SSH_ENV, lease_held=False,
        runner=lambda argv, env, timeout: runner_calls.append(argv) or (0, ""),
        identity_fn=OK,
    )
    assert runner_calls == []
    assert all(r["status"] == "failed" for r in results[1:])

    # The hosted-input probes in the repository declare their exact compose services; all others stay runner-side.
    repo_probes = {p["id"]: p for p in stage.discover_probes(Path(__file__).resolve().parent.parent / "acceptance" / "probes")}
    expected_container = {
        "probe:paper-corporate-action-quantity": "paper-fleet-reconciler",
        "probe:paper-ledger-carry-across-bindings": "paper-fleet-reconciler",
        "probe:paper-parked-decision-superseded": "paper-signal-producer",
        "probe:paper-parked-operator-pause": "paper-signal-producer",
        "probe:paper-pool-drawdown-ladder": "paper-signal-producer",
        "probe:daily-bars-volume": "source-ingest-scheduler",
        # PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208: hosted-internal persona tool probes.
        "probe:persona-tool-capability-request-readback": "persona",
        "probe:persona-tool-profile-revision-readback": "persona",
        "probe:persona-tool-gap-intake-readback": "persona",
        "probe:persona-tool-mcp-registration-readback": "persona",
        "probe:persona-research-authority-readback": "research-orchestrator-svc",
    }
    assert {pid: p["compose_service"] for pid, p in repo_probes.items() if p["compose_service"]} == expected_container
    assert stage.plan([], list(repo_probes.values()))["container_probes"] == 11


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
        checks=[], probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV, lease_held=False,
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
        checks=[], probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV, lease_held=False, container_transport=fake_transport, identity_fn=OK,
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
        checks=[], probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV, lease_held=False,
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
        checks=[], probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, lease_held=False, identity_fn=OK,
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
        checks=[], probes=stage.discover_probes(probes_dir), identity=IDENT,
        base_env=_SSH_ENV, lease_held=False,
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
        # 1. daily-bars-volume streamed on stdin with source-ingest-scheduler's SOURCE_INGEST_API_URL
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
        led_run = subprocess.run(
            [sys.executable, "-c", stage.CONTAINER_PYTHON_BOOTSTRAP],
            input=led_stdin, cwd=fake_ws,
            env={
                "PATH": os.environ.get("PATH", ""),
                "PANTHEON_PERFORMANCE_STATE_ROOT": str(tmp_path),
                "PANTHEON_RUNTIME_MANAGER_URL": base_url,
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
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
        assert any(path == "/api/runtime-bindings" and auth == "Bearer runtime-control-internal" and tid == "tenant-dev"
                   for path, auth, tid in seen_requests)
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


def _cf_fetch(meetings, packets):
    """Fake read-only BFF: lists plus per-id details; records every path asked."""
    seen = []

    def fetch(path):
        seen.append(path)
        if path.startswith("/bff/meetings?"):
            return {"items": [{"meeting_id": m["id"], "created_at": m["at"]} for m in meetings]}
        if path.startswith("/bff/ooda/packets?"):
            return {"items": [{"packet_id": p["id"], "created_at": p["at"]} for p in packets]}
        if path.startswith("/bff/meetings/"):
            m = next(x for x in meetings if x["id"] == path.rsplit("/", 1)[1])
            return {"data": {"case_file_items": m["items"]}}
        p = next(x for x in packets if x["id"] == path.rsplit("/", 1)[1])
        return {"data": {"case_file_view": {"case_files": [{"groups": {"evidence": {"items": p["items"]}}}]}}}
    fetch.seen = seen
    return fetch


def _cf_item(item_id, kind="search_excerpt", text="Taiwan news excerpt"):
    return {"item_id": item_id, "kind": kind, "text": text}


def test_case_file_research_probe_passes_on_post_release_non_test_excerpt():
    probe_module = _case_file_probe()
    after = probe_module._instant("2026-12-08T00:00:00Z")
    fetch = _cf_fetch(
        [{"id": "mt-old", "at": "2026-12-03T10:00:00Z", "items": [_cf_item("ko-old")]}],
        [{"id": "pk-new", "at": "2026-12-08T10:00:30Z", "items": [_cf_item("ko-news-1"), _cf_item("m-1", "memory")]}])
    report = probe_module.run(fetch, after)
    assert report["passed"] and not report["skipped"]
    assert report["cited"][0]["ref"] == "pk-new" and report["cited"][0]["excerpt_item_ids"] == ["ko-news-1"]
    assert all(not p.startswith("/api/search") for p in fetch.seen)  # no Search query is ever sent


def test_case_file_research_probe_skips_without_natural_case_file_and_fails_without_excerpt():
    probe_module = _case_file_probe()
    after = probe_module._instant("2026-12-08T00:00:00Z")
    none_yet = probe_module.run(_cf_fetch([{"id": "mt-old", "at": "2026-12-03T10:00:00Z", "items": [_cf_item("ko-old")]}], []), after)
    assert none_yet["skipped"] and none_yet["reason"] == "no_natural_case_file_after_release" and not none_yet["passed"]
    e2e_only = probe_module.run(_cf_fetch([], [{"id": "pk", "at": "2026-12-08T10:00:00Z",
                                                 "items": [_cf_item("ko-1", text="urn:pantheon:l12-e2e:h12-1"),
                                                           _cf_item("m-1", "memory")]}]), after)
    assert not e2e_only["skipped"] and not e2e_only["passed"] and e2e_only["case_files_composed_after_release"] == 1


def test_case_file_research_probe_paginates_page_info_and_fails_closed_on_unavailable():
    probe_module = _case_file_probe()
    after = probe_module._instant("2026-12-08T00:00:00Z")
    pages = {
        None: {"items": [{"meeting_id": "mt-old", "created_at": "2026-12-03T10:00:00Z"}],
               "page_info": {"next_page_token": "tok2", "has_more": True}},
        "tok2": {"items": [{"meeting_id": "mt-new", "created_at": "2026-12-08T10:00:00Z"}],
                 "page_info": {"next_page_token": None, "has_more": False}},
    }

    def fetch(path):
        if path.startswith("/bff/meetings?"):
            token = path.split("page_token=")[1] if "page_token=" in path else None
            return pages[token]
        if path.startswith("/bff/meetings/"):
            return {"data": {"case_file_view": {"case_file": {"groups": {"evidence": {"items": [_cf_item("ko-news-9")]}}}}}}
        return {"items": []}
    report = probe_module.run(fetch, after)
    assert report["passed"] and report["cited"][0]["ref"] == "mt-new"

    for body in ({"items": [], "status": "unavailable"},
                 {"items": [], "meta": {"surfaces": {"meetings": {"status": "unavailable"}}}}):
        try:
            probe_module.run(lambda path, b=body: b, after)
        except RuntimeError as exc:
            assert str(exc).startswith("bff_surface_unavailable:")
        else:
            raise AssertionError("unavailable surface must fail, not skip")


def test_case_file_research_probe_is_executable_owned_and_skips_without_variables(tmp_path):
    found = {p["id"]: p for p in stage.discover_probes(_CF_PATH.parent)}
    entry = found["probe:case-file-research-evidence"]
    assert entry["owner"] == "CASE-FILE-COLLECTOR-RESEARCH-GRANT-20261207" and entry["executable"]
    run = subprocess.run([str(_CF_PATH)], capture_output=True, text=True, timeout=30, check=False,
                         env={"PATH": os.environ["PATH"]})
    assert run.returncode == 77 and "ACCEPTANCE_BFF_URL" in run.stdout
    assert "ACCEPTANCE_CASE_FILE_AFTER" not in run.stdout


def _cf_main_run(monkeypatch, capsys, after_env):
    module = _case_file_probe()
    for k, v in (("ACCEPTANCE_BFF_URL", "http://bff.invalid"), ("ACCEPTANCE_VIEWER_CLIENT_ID", "id"),
                 ("ACCEPTANCE_VIEWER_CLIENT_SECRET", "secret")):
        monkeypatch.setenv(k, v)
    if after_env is None:
        monkeypatch.delenv("ACCEPTANCE_CASE_FILE_AFTER", raising=False)
    else:
        monkeypatch.setenv("ACCEPTANCE_CASE_FILE_AFTER", after_env)

    def fake_request(request):
        if request.full_url.endswith("/bff/auth/dev-login"):
            return {"access_token": "t"}
        return {"items": []}
    monkeypatch.setattr(module, "_request", fake_request)
    code = module.main()
    return code, capsys.readouterr().out, module


def test_case_file_probe_uses_fixed_instant_without_variable(monkeypatch, capsys):
    code, out, module = _cf_main_run(monkeypatch, capsys, None)
    report = json.loads(out)
    assert code == 77 and report["reason"] == module.NO_CASE_FILE
    assert report["after_source"] == "constant" and report["after"].startswith("2026-12-07T19:21:26")


def test_case_file_probe_variable_overrides_constant(monkeypatch, capsys):
    code, out, _ = _cf_main_run(monkeypatch, capsys, "2026-12-08T00:00:00Z")
    report = json.loads(out)
    assert code == 77 and report["after_source"] == "variable" and report["after"].startswith("2026-12-08T00:00:00")


def test_case_file_probe_invalid_variable_fails(monkeypatch, capsys):
    code, out, _ = _cf_main_run(monkeypatch, capsys, "not-a-time")
    assert code == 1 and "ACCEPTANCE_CASE_FILE_AFTER" in out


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
    detail["meta"]["surfaces"]["member_virtual_books"] = mvb
    return detail


def _oo_ok_row(ref, latest="2026-11-30"):
    return {"artifact_ref": ref, "status": "ok", "reason": None,
            "book": _oo_book(latest, [_oo_fill("2026-11-27", 217.5)])}


def _oo_mismatch_surface(observed):
    return {"status": "unavailable", "reason": "cycle_pool_snapshot_mismatch", "observed_pool_version": observed}


def _oo_run(details):
    # a qualifying post-switch official receipt (session 2026-11-30) so pending/empty states are reached
    source = _oo_source_detail(_oo_official_observed(finished_at="2026-11-30T23:35:25Z",
                                                     source_timestamp="2026-11-30T06:30:00Z"))
    return _official_open_probe().run(_oo_fetch(details, _oo_hosted_bff(), source=source)[0])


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
                 "no_member_books_to_check"):
        assert text in doc


def test_official_open_probe_fixed_instant_constant_and_source():
    """The shipped constant is the first successful hosted switch of 4c18bfa08 + ec057cff3 (GitHub deployment
    8243075421, Root 47007488353) and cites its source; build_time and deployedAt no longer set it."""
    shipped = _official_open_probe()
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    loader = SourceFileLoader("oo_shipped", str(_OO_PATH))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    assert module.FIXED_INSTANT.isoformat() == "2026-12-03T01:52:06+00:00"
    doc = module.__doc__
    assert "8243075421" in doc and "47007488353" in doc and "4c18bfa08" in doc and "ec057cff3" in doc
    assert shipped is not module


def _oo_fixed_scenario(*, build, deployed_at, receipt_at, observed_at, fixed="2026-12-03T01:52:06Z"):
    probe_module = _official_open_probe(fixed)
    source = _oo_source_detail(_oo_official_observed(
        finished_at=receipt_at, source_timestamp="2026-12-03T06:30:00Z", run_id="ingest-fixed"))
    details = {_OO_PID: _oo_detail({_OO_REF: _oo_book("2026-12-03", [_oo_fill("2026-11-27", 217.5)])},
                                   observed_at=observed_at)}
    fetch, seen = _oo_fetch(details, _oo_hosted_bff(), build=build, source=source)
    return probe_module.run(fetch), seen


def test_official_open_probe_later_build_time_and_deployed_at_do_not_make_it_pending():
    # build_time and deployedAt are later than both the receipt and the observation (Root-like): still judged
    report, seen = _oo_fixed_scenario(build="2026-12-08T19:00:00Z", deployed_at="2026-12-08T19:13:58Z",
                                      receipt_at="2026-12-08T00:28:52Z", observed_at="2026-12-08T10:05:00Z")
    assert report["passed"] is True and report["skipped"] is False and report["books_checked"] == 1
    assert "/bff/version" not in seen and not any("deployment.json" in url for url in seen)


def test_official_open_probe_observation_older_than_latest_receipt_is_pending():
    report, _ = _oo_fixed_scenario(build="2026-12-03T02:00:00Z", deployed_at=None,
                                   receipt_at="2026-12-08T00:28:52Z", observed_at="2026-12-07T10:05:00Z")
    assert report["skipped"] is True and report["passed"] is False and report["reason"] == "member_books_pending_the_latest_official_bar"
    assert report["pending"][_OO_PID] == [
        f"{_OO_REF}:observation_before_latest_official_receipt:observed_at=2026-12-07T10:05:00+00:00"
        ":receipt_finished_at=2026-12-08T00:28:52+00:00"]
    assert report["failed"] == {} and report["results"][_OO_PID] == "pending"


def test_official_open_probe_receipt_finished_before_fixed_instant_does_not_qualify():
    report, _ = _oo_fixed_scenario(build="2026-11-01T00:00:00Z", deployed_at=None,
                                   receipt_at="2026-12-03T00:28:52Z", observed_at="2026-12-03T10:05:00Z")
    assert report["official_receipt"]["qualifies"] is False
    assert report["official_receipt"]["reason"] == "before_deploy_cutoff"
    assert report["skipped"] is True and report["reason"] == "no_official_bar_delivered_after_deploy"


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


def _rd_row(ref_id, kind, demands, redacted=False):
    """Row in the real cited_evidence shape (_parse_string_ref): search excerpts are knowledge_object/evidence_item."""
    source_id = ref_id.split(":", 2)[2] if ref_id.count(":") >= 2 else ref_id
    if kind == "search_excerpt":
        kind, owner = ("knowledge_object" if source_id.startswith("ko-") else "evidence_item"), "search"
    else:
        kind, owner = kind, "memory"
    return {"id": ref_id, "ref_id": ref_id, "ref_kind": kind, "source_owner": owner, "cited_as": [ref_id],
            "redacted": redacted,
            "cited_by": [{"entity_type": "research_demand", "entity_ref": d, "time": t} for d, t in demands]}


def test_rd_case_file_probe_passes_on_post_release_non_test_excerpt_and_sends_no_search():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    seen = []
    rows = [_rd_row("evidence:search_excerpt:ko-news-1", "search_excerpt", [("rd-new", "2026-12-09T01:00:00Z")]),
            _rd_row("evidence:search_excerpt:ko-old", "search_excerpt", [("rd-old", "2026-12-07T01:00:00Z")]),
            _rd_row("evidence:search_excerpt:urn:pantheon:l12-e2e:h", "search_excerpt",
                    [("rd-e2e", "2026-12-09T02:00:00Z")]),
            _rd_row("memory:memory_lesson:m1", "memory_lesson", [("rd-new", "2026-12-09T01:00:00Z")])]

    def fetch(path):
        seen.append(path)
        return {"data": {"items": rows, "summary": {}}, "page_info": {"next_page_token": None}}
    report = module.run(fetch, after)
    assert report["passed"] and not report["skipped"]
    assert report["cited"] == [{"demand_id": "rd-new", "excerpt_ref_ids": ["evidence:search_excerpt:ko-news-1"],
                                "excerpt_count": 1}]
    assert seen == [module.PATH] and all("/api/search" not in p for p in seen)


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
    report = module.run(lambda path: {"data": {"items": items, "summary": {}}, "page_info": {}}, after)
    assert report["passed"] and not report["skipped"] and report["cited"][0]["excerpt_count"] == 2


def test_rd_case_file_probe_skips_without_post_release_citation_and_fails_without_excerpt():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    page = lambda rows: (lambda path: {"data": {"items": rows}, "page_info": {}})
    none_yet = module.run(page([_rd_row("evidence:search_excerpt:x", "search_excerpt",
                                        [("rd-old", "2026-12-07T01:00:00Z")])]), after)
    assert none_yet["skipped"] and not none_yet["passed"] and none_yet["reason"] == module.NO_DEMAND
    memory_only = module.run(page([_rd_row("memory:memory_lesson:m1", "memory_lesson",
                                           [("rd-new", "2026-12-09T01:00:00Z")])]), after)
    assert not memory_only["skipped"] and not memory_only["passed"]


def test_rd_case_file_probe_paginates_and_fails_closed_when_demand_source_not_ok():
    module = _rd_probe()
    after = module._instant("2026-12-08T13:00:00Z")
    pages = {None: {"data": {"items": []}, "page_info": {"next_page_token": "t2"}},
             "t2": {"data": {"items": [_rd_row("evidence:search_excerpt:k", "search_excerpt",
                                               [("rd-new", "2026-12-09T01:00:00Z")])]}, "page_info": {}}}
    report = module.run(lambda path: pages[path.split("page_token=")[1] if "page_token=" in path else None], after)
    assert report["passed"]
    bad = {"data": {"items": [], "summary": {"incomplete": True, "sources_not_ok": ["research_demands"]}}}
    with pytest.raises(RuntimeError, match="research_demands_source_not_ok"):
        module.run(lambda path: bad, after)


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
                "price": price, "fill_quantity": 10}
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
    cmd = [sys.executable, str(Path(stage.__file__)), "run", "--checks", str(tmp_path / "none.json"),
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
