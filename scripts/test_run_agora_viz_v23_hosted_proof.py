"""Mocked tests for the Agora Viz v2.3 hosted proof runner (no network, no secrets)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_agora_viz_v23_hosted_proof as runner  # noqa: E402
import verify_agora_viz_v22_hosted_acceptance as verifier  # noqa: E402

BE, FE = "a" * 40, "b" * 40
BFF_URL, FE_URL = "https://bff.dev.example", "https://fe.dev.example"
CSP = ("default-src 'self'; script-src 'self' https://apis.google.com https://www.gstatic.com/recaptcha/ "
       "https://www.google.com/recaptcha/; connect-src 'self' https://identitytoolkit.googleapis.com "
       "https://securetoken.googleapis.com https://www.googleapis.com https://*.firebaseapp.com; "
       "frame-src https://accounts.google.com https://*.firebaseapp.com https://www.google.com/recaptcha/; "
       "worker-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
SECRETS = {"AGORA_HOSTED_OPERATOR_CLIENT_SECRET": "op-secret-value", "AGORA_HOSTED_PEER_CLIENT_SECRET": "peer-secret-value",
           "AGORA_HOSTED_VIEWER_CLIENT_SECRET": "viewer-secret-value"}
DOCS = {
    f"{FE_URL}/deployment.json": {"frontendSha": FE, "bffCommit": BE, "deploymentState": "deployed",
                                  "registryRelease": "reg-1",
                                  "pluginArtifacts": [{"plugin_id": "p1", "digest_sha256": "c" * 64}]},
    f"{BFF_URL}/bff/version": {"source_commit_sha": BE},
}


def fetch(url):
    return DOCS[url]


def raw(url):
    if url == f"{FE_URL}/":
        return 200, {"content-security-policy": CSP}, b'<script src="/assets/index-1.js"></script>'
    if url.endswith("index-1.js"):
        return 200, {"content-type": "text/javascript"}, b'import("/assets/vega-2.js")'
    if url.endswith("vega-2.js"):
        return 200, {"content-type": "text/javascript"}, b""
    return 401, {}, b""


class FakeBff:
    """Minimal stateful stand-in for the BFF: tenant/owner isolation, idempotency, viewer read-only."""

    def __init__(self, *, leak_private_to_peer: bool = False, break_login: bool = False):
        self.assets: dict[str, dict] = {}
        self.idem: dict[str, tuple] = {}
        self.leak = leak_private_to_peer
        self.break_login = break_login
        self.calls: list[tuple[str, str]] = []
        self.n = 0

    def __call__(self, method, url, headers, body):
        path = url.replace(BFF_URL, "")
        self.calls.append((method, path))
        if path == "/bff/auth/dev-login":
            if self.break_login:
                return 401, {}, {"error": "bad"}
            return 200, {}, {"access_token": f"tok-{body['client_id']}"}
        who = headers.get("Authorization", "").replace("Bearer tok-", "")
        role = "viewer" if "viewer" in who else ("peer" if "operator-b" in who else "operator")
        tenant = headers.get("X-Tenant-Id")
        if path == "/bff/agora/me":
            return 200, {}, {"data": {"user_id": f"user-{role}", "tenant_id": "tenant-dev"}}
        if path == "/bff/agora/widget-runtime/status":
            return 200, {}, {"data": {"checked_at": "2026-12-09T06:00:00Z", "valid_until": "2026-12-09T06:02:00Z"}}
        if tenant != "tenant-dev":
            return 403, {}, {"error": "tenant"}
        if path.startswith("/bff/agora/library/search"):
            q = re.search(r"q=([^&]+)", path).group(1)
            hits = [a for a, v in self.assets.items() if q in v["title"] and (v["owner"] == role or self.leak)]
            return 200, {}, {"data": {"items": hits}}
        if path == "/bff/agora/library/assets" and method == "POST":
            if role == "viewer":
                return 403, {}, {}
            key = headers["Idempotency-Key"]
            if key in self.idem:
                return 200, {"idempotency-replayed": "true"}, self.idem[key][1]
            self.n += 1
            aid = f"liba-{self.n}"
            self.assets[aid] = {"owner": role, "title": body["title"]}
            reply = {"data": {"asset": {"assetId": aid}}}
            self.idem[key] = (201, reply)
            return 201, {"etag": f'"{aid}-1"'}, reply
        m = re.fullmatch(r"/bff/agora/library/assets/([\w-]+)", path)
        if m:
            asset = self.assets.get(m.group(1))
            if asset is None:
                return 404, {}, {}
            if asset["owner"] != role and not self.leak:
                return 404, {}, {}
            if method == "DELETE":
                del self.assets[m.group(1)]
                return 200, {}, {}
            return 200, {"etag": f'"{m.group(1)}-1"'}, {"data": {"asset": {"assetId": m.group(1)}}}
        if path == "/bff/agora/library/collections":
            return 201, {}, {"data": {}}
        return 404, {}, {}


def make_ctx(transport, fixtures=None):
    client = runner.Client(BFF_URL, transport)
    return runner.Context(bff=BFF_URL, fe=FE_URL, expected_bff_sha=BE, expected_fe_sha=FE, tenant_id="tenant-dev",
                          foreign_tenant_id="tenant-dev-forbidden-proof", client=client, fixtures=fixtures or {},
                          browser=lambda url: [])


CREDS = {"operator": ("pantheon-dev-operator-a-v1", "x" * 8), "peer": ("pantheon-dev-operator-b-v1", "y" * 8),
         "viewer": ("pantheon-dev-viewer-v1", "z" * 8)}


def anc(tested, live, key):
    return True


def run_execute(transport, fixtures=None, static=None, tmp=None):
    ctx = make_ctx(transport, fixtures)
    return runner.execute(ctx, fetch=fetch, raw=raw, static=static or {}, creds=CREDS,
                          manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc), ctx


def true_leaves(node):
    if isinstance(node, dict):
        if node.get("passed") is True:
            yield node
        for v in node.values():
            yield from true_leaves(v)


# --------------------------------------------------------------------------- tests

def test_required_keys_mirror_verifier_exactly():
    """Every required key must be one the verifier inspects, and every area is covered."""
    assert set(runner.REQUIRED) == set(verifier.AREAS)
    assert len(runner.all_keys()) == len(set(runner.all_keys()))


def test_nothing_is_fabricated_without_fixtures():
    (evidence, report), _ = run_execute(FakeBff())
    assert report["overall_status"] == "failed"
    assert evidence["unproven_keys"], "unprobed keys must be listed"
    passed = {n for n, a in evidence["areas"].items() if a["result"] == "passed"}
    assert passed <= {"delivery_truth"}, passed  # only the area its live identity probes genuinely prove
    for name in ("library_experience", "version_lifecycle", "resource_operation", "plugin_runtime", "vega_lite"):
        assert evidence["areas"][name]["result"] == "failed"
    # unproven keys are literally false, never true
    unproven = evidence["unproven_keys"]
    assert "product_boundaries.negative_controls.no_refresh_via_openclaw_mcp" in unproven
    area, fld, key = "product_boundaries", "negative_controls", "no_refresh_via_openclaw_mcp"
    assert evidence["areas"][area][fld][key] is False


def test_missing_fixtures_fail_library_journey_closed():
    (evidence, _), _ = run_execute(FakeBff())
    journey = evidence["areas"]["library_experience"]["journeys"]["journey_1"]
    assert journey is False
    refs = " ".join(evidence["areas"]["library_experience"]["evidence_refs"])
    assert "FAILED" in refs and "fixtures" in refs


def test_journeys_1_and_2_pass_against_isolating_backend_and_cleanup_runs():
    fx = {"widget_payload": {"widgetType": "w"}, "template_payload": {"views": [{}]}}
    bff = FakeBff()
    (evidence, _), ctx = run_execute(bff, fx)
    lib = evidence["areas"]["library_experience"]
    assert lib["journeys"]["journey_1"]["passed"] is True
    assert lib["journeys"]["journey_2"]["passed"] is True
    assert lib["flows"]["search"]["passed"] is True
    assert lib["assets"]["widget"]["passed"] is True
    assert bff.assets == {}, "proof-owned assets must be deleted"
    assert any(m == "DELETE" for m, _ in bff.calls)
    assert ctx.created_assets
    assert evidence["areas"]["resource_operation"]["checks"]["cleanup_quota"]["passed"] is True


def test_private_leak_to_peer_is_detected_and_fails_journey_2():
    fx = {"widget_payload": {"widgetType": "w"}, "template_payload": {"views": [{}]}}
    (evidence, report), _ = run_execute(FakeBff(leak_private_to_peer=True), fx)
    assert evidence["areas"]["library_experience"]["journeys"]["journey_2"] is False
    assert report["overall_status"] == "failed"
    assert any("could read a private asset" in r for r in evidence["areas"]["library_experience"]["evidence_refs"])


def test_idempotent_replay_is_observed_not_assumed():
    fx = {"widget_payload": {"widgetType": "w"}, "template_payload": {"views": [{}]}}
    (evidence, _), _ = run_execute(FakeBff(), fx)
    # the fake has no PATCH route, so the concurrency half fails: the journey must NOT pass on replay alone.
    assert evidence["areas"]["resource_operation"]["journeys"]["journey_9"] is False


def test_identity_mismatch_stops_before_any_login():
    bad = dict(DOCS)
    bad[f"{BFF_URL}/bff/version"] = {"source_commit_sha": "d" * 40}
    bff = FakeBff()
    ctx = make_ctx(bff)
    (evidence, report) = runner.execute(ctx, fetch=lambda u: bad[u], raw=raw, static={}, creds=CREDS,
                                        manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert report["overall_status"] == "failed"
    assert not [c for c in bff.calls if c[1] == "/bff/auth/dev-login"], "no credentials sent to a mismatched pair"
    assert evidence["areas"]["delivery_truth"]["result"] == "failed"


def test_login_failure_fails_closed_and_runs_cleanup_path():
    (evidence, report), _ = run_execute(FakeBff(break_login=True))
    assert report["overall_status"] == "failed"
    assert evidence["areas"]["resource_operation"]["checks"]["cleanup_quota"] is False


def test_browser_unavailable_fails_csp_allowlist_closed():
    ctx = make_ctx(FakeBff())
    ctx.browser = None
    ledger = runner.Ledger()
    runner.check_edge(ctx, ledger, fetch, raw)
    assert not ledger.proven("vega_lite.checks.csp_allowlist")
    assert any("no headless browser" in o.detail for o in ledger.outcomes["vega_lite.checks.csp_allowlist"])


def test_browser_csp_violation_fails():
    ctx = make_ctx(FakeBff())
    ctx.browser = lambda url: ["Refused to load script: Content Security Policy"]
    ledger = runner.Ledger()
    runner.check_edge(ctx, ledger, fetch, raw)
    assert not ledger.proven("vega_lite.checks.csp_allowlist")


def test_browser_clean_and_live_csp_pass():
    ledger = runner.Ledger()
    runner.check_edge(make_ctx(FakeBff()), ledger, fetch, raw)
    assert ledger.proven("vega_lite.checks.csp_allowlist")


def test_plugin_status_lease_must_be_exactly_120s():
    ctx = make_ctx(FakeBff(), {"plugin_widget_ids": ["w1"]})
    ctx.operator = runner.Actor("operator", "tok-op", "tenant-dev")
    ledger = runner.Ledger()
    runner.check_plugin_status_lease(ctx, ledger)
    assert ledger.proven("plugin_runtime.cases.lifecycle")

    def long_lease(method, url, headers, body):
        return 200, {}, {"data": {"checked_at": "2026-12-09T06:00:00Z", "valid_until": "2026-12-09T06:10:00Z"}}
    ctx2 = make_ctx(long_lease, {"plugin_widget_ids": ["w1"]})
    ctx2.operator = runner.Actor("operator", "t", "tenant-dev")
    ledger2 = runner.Ledger()
    runner.check_plugin_status_lease(ctx2, ledger2)
    assert not ledger2.proven("plugin_runtime.cases.lifecycle")


def test_postgres_without_transport_is_unproven_and_with_plan_is_proven():
    ledger = runner.Ledger()
    runner.check_postgres(make_ctx(FakeBff()), ledger)
    assert not ledger.proven("resource_operation.checks.indexed_plans")

    ctx = make_ctx(FakeBff())
    plan = json.dumps([{"Plan": {"Node Type": "Index Scan"}}])
    ctx.shell = lambda cmd: (0, "7\n" if "pg_indexes" in cmd else f"SET\n{plan}\n")
    ledger2 = runner.Ledger()
    runner.check_postgres(ctx, ledger2)
    assert ledger2.proven("resource_operation.checks.normalized_sql_index_counts")
    assert ledger2.proven("resource_operation.checks.indexed_plans")

    ctx.shell = lambda cmd: (0, "7\n" if "pg_indexes" in cmd else json.dumps([{"Plan": {"Node Type": "Seq Scan"}}]))
    ledger3 = runner.Ledger()
    runner.check_postgres(ctx, ledger3)
    assert not ledger3.proven("resource_operation.checks.indexed_plans")


def test_fixture_probe_assertions_and_unknown_keys():
    def t(method, url, headers, body):
        return 200, {}, {"data": {"n": 3}}
    ctx = make_ctx(t, {"probes": [
        {"id": "ok", "keys": ["data_and_calculation.checks.per_bar_pit"], "path": "/x", "actor": "anonymous",
         "assert": [{"path": "data.n", "equals": 3}]},
        {"id": "bad", "keys": ["data_and_calculation.checks.null_vs_zero"], "path": "/x", "actor": "anonymous",
         "assert": [{"path": "data.n", "equals": 4}]},
        {"id": "junk", "keys": ["not.a.key"], "path": "/x", "actor": "anonymous"}]})
    ledger = runner.Ledger()
    runner.run_fixture_probes(ctx, ledger)
    assert ledger.proven("data_and_calculation.checks.per_bar_pit")
    assert not ledger.proven("data_and_calculation.checks.null_vs_zero")
    assert any("junk" in n for n in ledger.notes)


def test_every_key_proven_yields_evidence_accepted_by_verifier(tmp_path):
    """Schema contract: with all keys genuinely 'observed' the verifier accepts the document."""
    ledger = runner.Ledger()
    for key in runner.all_keys():
        ledger.record([key], True, f"observed {key}")
    observed = {"frontend_sha": FE, "backend_sha": BE, "bff_version_sha": BE, "deployment_state": "deployed",
                "registry_release": "reg-1", "plugin_artifacts": [{"plugin_id": "p", "digest_sha256": "c" * 64}]}
    static = {"strategy_lenses": ["trend", "mean_reversion"],
              "merged": {"pull_requests": [{"merged": True, "merge_commit": "e" * 40}]},
              "retirement_ledger": {
                  **{row: {"disposition": "RETIRED_IN_SOURCE", "evidence_commit": "e" * 40, "owner_task": "T",
                           "caller_trace": ["x"], "remaining_active_writers": 0} for row in verifier.RETIREMENT_ROWS},
                  **{row: {"disposition": "KEEP"} for row in verifier.KEEP_ROWS}}}
    budget = {"hosted_active_users": 3, "measured": {k: 0 for k in verifier.WRITER_CEILINGS}}
    evidence = runner.build_evidence(ledger, observed, static=static, writer_budget=budget,
                                     manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE)
    report = verifier.verify(evidence, observed, ancestry=anc)
    assert report["overall_status"] == "passed", report["problems"]
    assert evidence["unproven_keys"] == []


def test_one_unproven_key_fails_its_area_and_the_verifier():
    ledger = runner.Ledger()
    for key in runner.all_keys():
        if key != "vega_lite.checks.adapter":
            ledger.record([key], True, "ok")
    observed = {"frontend_sha": FE, "backend_sha": BE, "bff_version_sha": BE, "deployment_state": "deployed",
                "registry_release": "r", "plugin_artifacts": [{"plugin_id": "p", "digest_sha256": "c" * 64}]}
    evidence = runner.build_evidence(ledger, observed, static={}, writer_budget={},
                                     manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE)
    assert evidence["areas"]["vega_lite"]["result"] == "failed"
    assert evidence["areas"]["vega_lite"]["checks"]["adapter"] is False
    assert verifier.verify(evidence, observed, ancestry=anc)["overall_status"] == "failed"


def test_failed_outcome_beats_a_passing_one_for_same_key():
    ledger = runner.Ledger()
    ledger.record(["a.b.c"], True, "x")
    ledger.record(["a.b.c"], False, "y")
    assert not ledger.proven("a.b.c")


def test_redaction_strips_secrets_and_bearer_tokens():
    out = runner.redact({"client_secret": "s", "note": "Bearer abcdefghijklmnop and op-secret-value"},
                        ["op-secret-value"])
    assert out["client_secret"] == "[REDACTED]"
    assert "abcdefghijklmnop" not in out["note"] and "op-secret-value" not in out["note"]


def test_default_transport_refuses_plain_http():
    with pytest.raises(runner.ProofError):
        runner.default_transport("GET", "http://insecure.example/x", {}, None)


def test_main_exit_codes_and_redacted_output(tmp_path, monkeypatch, capsys):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    out = tmp_path / "evidence.json"
    argv = ["--bff-base-url", BFF_URL, "--fe-base-url", FE_URL, "--expected-bff-sha", BE,
            "--expected-fe-sha", FE, "--output", str(out)]
    rc = runner.main(argv, transport=FakeBff(), fetch=fetch, raw=raw, shell=None, browser=lambda u: [], ancestry=anc)
    assert rc == 1, "unproven areas must fail the exit code"
    text = out.read_text(encoding="utf-8")
    assert not any(s in text for s in SECRETS.values())
    assert json.loads(text)["schema_version"] == verifier.EVIDENCE_SCHEMA
    assert "tok-" not in capsys.readouterr().out


def test_main_rejects_http_origins_bad_sha_and_missing_secrets(tmp_path, monkeypatch):
    for k in SECRETS:
        monkeypatch.delenv(k, raising=False)
    base = ["--expected-bff-sha", BE, "--expected-fe-sha", FE, "--output", str(tmp_path / "e.json")]
    assert runner.main(["--bff-base-url", "http://x", "--fe-base-url", FE_URL, *base]) == 2
    assert runner.main(["--bff-base-url", BFF_URL, "--fe-base-url", FE_URL, "--expected-bff-sha", "abc",
                        "--expected-fe-sha", FE]) == 2
    assert runner.main(["--bff-base-url", BFF_URL, "--fe-base-url", FE_URL, *base]) == 2


def test_runner_does_not_modify_verifier_and_imports_it():
    assert runner.verifier is verifier
