"""Mocked tests for the Agora Viz v2.3 hosted proof runner (no network, no secrets)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_agora_viz_v23_hosted_proof as runner  # noqa: E402
import verify_agora_viz_v22_hosted_acceptance as verifier  # noqa: E402

sys.path.append(str(verifier.REPO_ROOT / "services" / "control-plane" / "bff"))
from agora.widget_runtime_records import compute_artifact_digest  # noqa: E402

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
                                  "pluginArtifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]},
    f"{BFF_URL}/bff/version": {"source_commit_sha": BE},
}


EXPECTED_IDENTITY = {"registry_release": "reg-1", "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}


EXP_PAIR = {"frontend_sha": FE, "backend_sha": BE, **EXPECTED_IDENTITY}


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
        role = "viewer" if "viewer" in who else ("admin" if "admin" in who else ("peer" if "operator-b" in who else "operator"))
        tenant = headers.get("X-Tenant-Id")
        if path == "/bff/agora/me":
            if tenant != "tenant-dev":
                return 403, {}, {"error": "tenant"}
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


def make_ctx(transport, fixtures=None, expected=None):
    client = runner.Client(BFF_URL, transport)
    return runner.Context(static={"expected_identity": expected or EXPECTED_IDENTITY}, bff=BFF_URL, fe=FE_URL, expected_bff_sha=BE, expected_fe_sha=FE, tenant_id="tenant-dev",
                          foreign_tenant_id="tenant-dev-forbidden-proof", client=client, fixtures=fixtures or {},
                          browser=lambda url: [])


CREDS = {"operator": ("pantheon-dev-operator-a-v1", "x" * 8), "peer": ("pantheon-dev-operator-b-v1", "y" * 8),
         "viewer": ("pantheon-dev-viewer-v1", "z" * 8)}


def anc(tested, live, key):
    return True


ADMIN_CREDS = {**CREDS, "admin": ("pantheon-dev-admin-test", "a" * 8)}


def run_execute(transport, fixtures=None, static=None, tmp=None, creds=ADMIN_CREDS):
    ctx = make_ctx(transport, fixtures)
    return runner.execute(ctx, fetch=fetch, raw=raw, static={"expected_identity": EXPECTED_IDENTITY, **(static or {})}, creds=creds,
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
    assert len(verifier.AREAS) == 13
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


PLUGIN_CTX = {"kind": "workspace", "id": "ws-1", "revision": "r1"}


def test_plugin_status_lease_must_be_exactly_120s_and_request_matches_schema():
    seen = []

    def ok(method, url, headers, body):
        seen.append(body)
        return 200, {}, {"data": {"checked_at": "2026-12-09T06:00:00Z", "valid_until": "2026-12-09T06:02:00Z"}}
    ctx = make_ctx(ok, {"plugin_widget_ids": ["w1"], "plugin_status_context": PLUGIN_CTX})
    ctx.operator = runner.Actor("operator", "tok-op", "tenant-dev")
    ledger = runner.Ledger()
    runner.check_plugin_status_lease(ctx, ledger)
    assert ledger.proven("plugin_runtime.cases.lifecycle")
    assert seen == [{"request_version": "1.0", "context": PLUGIN_CTX, "widget_ids": ["w1"]}]
    schema = json.loads((Path(__file__).resolve().parents[1] / "services/control-plane/specs/agora/v3_1/plugin_v1.schema.json")
                        .read_text(encoding="utf-8"))
    req = schema["definitions"]["PluginRuntimeStatusRequestV1"]
    assert set(req["required"]) <= set(seen[0]) and set(seen[0]) <= set(req["properties"])

    def long_lease(method, url, headers, body):
        return 200, {}, {"data": {"checked_at": "2026-12-09T06:00:00Z", "valid_until": "2026-12-09T06:10:00Z"}}
    ctx2 = make_ctx(long_lease, {"plugin_widget_ids": ["w1"], "plugin_status_context": PLUGIN_CTX})
    ctx2.operator = runner.Actor("operator", "t", "tenant-dev")
    ledger2 = runner.Ledger()
    runner.check_plugin_status_lease(ctx2, ledger2)
    assert not ledger2.proven("plugin_runtime.cases.lifecycle")


def test_plugin_status_without_context_fixture_is_unproven_and_sends_nothing():
    ctx = make_ctx(FakeBff(), {"plugin_widget_ids": ["w1"]})
    ctx.operator = runner.Actor("operator", "t", "tenant-dev")
    ledger = runner.Ledger()
    runner.check_plugin_status_lease(ctx, ledger)
    assert not ledger.proven("plugin_runtime.cases.lifecycle")
    assert not [c for c in ctx.client.log if "widget-runtime" in c]


def test_postgres_without_transport_is_unproven_and_with_plan_is_proven(monkeypatch):
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/pantheon dev")
    ledger = runner.Ledger()
    runner.check_postgres(make_ctx(FakeBff()), ledger)
    assert not ledger.proven("resource_operation.checks.indexed_plans")

    ctx = make_ctx(FakeBff())
    plan = json.dumps([{"Plan": {"Node Type": "Index Scan"}}])
    cmds = []

    def shell(cmd):
        cmds.append(cmd)
        return 0, "7\n" if "pg_indexes" in cmd else f"SET\n{plan}\n"
    ctx.shell = shell
    ledger2 = runner.Ledger()
    runner.check_postgres(ctx, ledger2)
    assert ledger2.proven("resource_operation.checks.normalized_sql_index_counts")
    assert ledger2.proven("resource_operation.checks.indexed_plans")
    for cmd in cmds:  # remote shell must receive a locally expanded, quoted dir and the real compose defaults
        assert cmd.startswith("cd '/srv/pantheon dev' && "), cmd
        assert "$DEV_REMOTE_DIR" not in cmd
        assert "-U postgres" in cmd and "-U pantheon" not in cmd
    import shlex
    sqls = [shlex.split(c)[-1] for c in cmds]  # the SQL travels as exactly one shell-quoted argument
    assert any("agora.library_search_index" in q for q in sqls)
    assert any("schemaname = 'agora'" in q for q in sqls)

    ctx.shell = lambda cmd: (0, "7\n" if "pg_indexes" in cmd else json.dumps([{"Plan": {"Node Type": "Seq Scan"}}]))
    ledger3 = runner.Ledger()
    runner.check_postgres(ctx, ledger3)
    assert not ledger3.proven("resource_operation.checks.indexed_plans")


def test_postgres_without_remote_dir_fails_closed(monkeypatch):
    monkeypatch.delenv("DEV_REMOTE_DIR", raising=False)
    ctx = make_ctx(FakeBff())
    ctx.shell = lambda cmd: (0, "7\n")
    ledger = runner.Ledger()
    runner.check_postgres(ctx, ledger)
    assert not ledger.proven("resource_operation.checks.normalized_sql_index_counts")
    assert not ledger.proven("resource_operation.checks.indexed_plans")


def test_writer_budget_uses_quoted_remote_dir(monkeypatch):
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/x y")
    key = next(iter(verifier.WRITER_CEILINGS))
    cmds = []
    ctx = make_ctx(FakeBff(), {"writer_budget_sql": {key: "select 3"}, "hosted_active_users": 2})
    ctx.shell = lambda cmd: (cmds.append(cmd) or (0, "3\n"))
    out = runner.run_writer_budget(ctx, runner.Ledger())
    assert out["measured"] == {key: 3.0}
    assert cmds[0].startswith("cd '/srv/x y' && ") and "$DEV_REMOTE_DIR" not in cmds[0]


def test_check_edge_uses_supplied_manifest_path(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(verifier, "live_checks", lambda fe, bff, f, r, m, **_: seen.append(m) or {})
    mp = tmp_path / "manifest.json"
    runner.check_edge(make_ctx(FakeBff()), runner.Ledger(), fetch, raw, mp)
    assert seen == [mp]


def test_workflow_sets_target_env_dev_for_lease_wrapper():
    wf = (Path(__file__).resolve().parents[1] / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text("utf-8")
    proof_step = wf[wf.index("id: proof"):wf.index("Upload redacted")]
    assert "TARGET_ENV: dev" in proof_step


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
                "registry_release": "reg-1", "plugin_artifacts": [{"plugin_id": "p", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}
    static = {"strategy_lenses": ["trend", "mean_reversion"],
              "merged": {"pull_requests": [{"merged": True, "merge_commit": "e" * 40}]},
              "retirement_ledger": {
                  **{row: {"disposition": "RETIRED_IN_SOURCE", "evidence_commit": "e" * 40, "owner_task": "T",
                           "caller_trace": ["x"], "remaining_active_writers": 0} for row in verifier.RETIREMENT_ROWS},
                  **{row: {"disposition": "KEEP"} for row in verifier.KEEP_ROWS}}}
    budget = {"hosted_active_users": 3, "measured": {k: 0 for k in verifier.WRITER_CEILINGS}}
    evidence = runner.build_evidence(ledger, observed, static=static, writer_budget=budget,
                                     manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE,
                                     expected={"frontend_sha": FE, "backend_sha": BE, **{k: observed[k] for k in ("registry_release", "plugin_artifacts")}})
    report = verifier.verify(evidence, observed, ancestry=anc)
    assert report["overall_status"] == "accepted", report["problems"]
    assert evidence["unproven_keys"] == []


def test_one_unproven_key_fails_its_area_and_the_verifier():
    ledger = runner.Ledger()
    for key in runner.all_keys():
        if key != "vega_lite.checks.adapter":
            ledger.record([key], True, "ok")
    observed = {"frontend_sha": FE, "backend_sha": BE, "bff_version_sha": BE, "deployment_state": "deployed",
                "registry_release": "r", "plugin_artifacts": [{"plugin_id": "p", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}
    evidence = runner.build_evidence(ledger, observed, static={}, writer_budget={},
                                     manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, expected={**EXP_PAIR, "registry_release": "r", "plugin_artifacts": observed["plugin_artifacts"]})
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


# --------------------------------------------------------------------------- BFF request/response contracts (j3-j9)

class ContractBff(FakeBff):
    """Strict stand-in mirroring library_service.py contracts the reviewer cited: canExport gate, targetReleaseId,
    superseded installations cannot roll back, If-Match CAS (412), unlist/revoke gates, foreign tenant on /me."""

    def __init__(self, **kw):
        super().__init__(**kw)
        import threading
        self.lock = threading.Lock()
        self.ver: dict[str, int] = {}
        self.releases: dict[str, dict] = {}
        self.previews: dict[str, dict] = {}
        self.installs: dict[str, dict] = {}
        self.seq = 0
        self.rejected: list[str] = []

    def nid(self, p):
        self.seq += 1
        return f"{p}-{self.seq}"

    def __call__(self, method, url, headers, body):
        path = url.replace(BFF_URL, "")
        base = "/bff/agora/library"
        if not path.startswith(base) or path.startswith(base + "/search") or path == base + "/collections":
            return super().__call__(method, url, headers, body)
        who = headers.get("Authorization", "").replace("Bearer tok-", "")
        role = "viewer" if "viewer" in who else ("admin" if "admin" in who else ("peer" if "operator-b" in who else "operator"))
        tail = path[len(base):]
        with self.lock:
            self.calls.append((method, path))
            reply = self._route(method, tail, headers, body, role)
        return reply if reply is not None else super().__call__(method, url, headers, body)

    def _etag(self, aid):
        return f'"{aid}-{self.ver[aid]}"'

    def _route(self, method, tail, headers, body, role):
        if tail == "/assets" and method == "POST":
            if role == "viewer":
                return 403, {}, {}
            key = headers["Idempotency-Key"]
            if key in self.idem:
                return 200, {"idempotency-replayed": "true"}, self.idem[key][1]
            aid = self.nid("liba")
            self.assets[aid] = {"owner": role, "title": body["title"], "can_export": bool(body.get("canExport", False))}
            self.ver[aid] = 1
            reply = {"data": {"asset": {"assetId": aid}}}
            self.idem[key] = (201, reply)
            return 201, {"etag": self._etag(aid)}, reply
        m = re.fullmatch(r"/assets/([\w-]+)", tail)
        if m and method in ("GET", "PATCH", "DELETE"):
            aid = m.group(1)
            a = self.assets.get(aid)
            if a is None or a["owner"] != role:
                return 404, {}, {}
            if method == "GET":
                return 200, {"etag": self._etag(aid)}, {"data": {"asset": {"assetId": aid}}}
            if method == "DELETE":
                del self.assets[aid]
                return 200, {}, {}
            if headers.get("If-Match") != self._etag(aid):
                return 412, {}, {"error": "PRECONDITION_FAILED"}
            self.ver[aid] += 1
            return 200, {"etag": self._etag(aid)}, {"data": {"asset": {"assetId": aid}}}
        m = re.fullmatch(r"/assets/([\w-]+)/publish-preview", tail)
        if m:
            return 200, {}, {"data": {"confirmationToken": "ct", "previewDigest": "pd"}}
        m = re.fullmatch(r"/assets/([\w-]+)/releases", tail)
        if m:
            aid = m.group(1)
            if headers.get("If-Match") != self._etag(aid) or body.get("confirmationToken") != "ct":
                return 412, {}, {}
            rid = self.nid("librel")
            n = 1 + sum(1 for r in self.releases.values() if r["asset"] == aid)
            self.releases[rid] = {"asset": aid, "n": n, "state": "published"}
            return 201, {}, {"data": {"release": {"releaseId": rid}}}
        m = re.fullmatch(r"/releases/([\w-]+)", tail)
        if m and method == "GET":
            return (200, {}, {"data": {"releaseId": m.group(1)}}) if m.group(1) in self.releases else (404, {}, {})
        m = re.fullmatch(r"/releases/([\w-]+)/(unlist|deprecate|revoke)", tail)
        if m:
            if m.group(2) == "revoke" and role != "admin":
                return 403, {}, {"error": "library_admin_required"}
            self.releases[m.group(1)]["state"] = m.group(2)
            return 200, {}, {"data": {}}
        if tail == "/installations/preview":
            rel = self.releases.get(body.get("releaseId"))
            if rel is None or rel["state"] in ("unlist", "revoke") or not body.get("workspaceId"):
                return 409, {}, {"error": "library_release_unavailable"}
            pid = self.nid("prev")
            self.previews[pid] = {"kind": "install", "release": body["releaseId"]}
            return 201, {"etag": '"w"'}, {"data": {"previewId": pid}}
        if tail == "/installations/apply":
            pv = self.previews.get(body.get("previewId"))
            if pv is None or self.releases[pv["release"]]["state"] in ("unlist", "revoke"):
                return 409, {}, {}
            iid = self.nid("libins")
            self.installs[iid] = {"release": pv["release"], "status": "active", "prev": None}
            return 201, {}, {"data": {"installationId": iid, "installation": {"installationId": iid}}}
        m = re.fullmatch(r"/installations/([\w-]+)", tail)
        if m and method == "GET":
            ins = self.installs.get(m.group(1))
            return (200, {}, {"data": {"installation": {"releaseId": ins["release"]}}}) if ins else (404, {}, {})
        m = re.fullmatch(r"/installations/([\w-]+)/(upgrade|rollback)-preview", tail)
        if m:
            ins = self.installs.get(m.group(1))
            if ins is None or ins["status"] != "active":
                self.rejected.append(f"{m.group(2)}-preview on non-active installation")
                return 409, {}, {"error": "library_no_rollback_target" if m.group(2) == "rollback" else "state"}
            if m.group(2) == "upgrade":
                tgt = body.get("targetReleaseId")
                if tgt not in self.releases or self.releases[tgt]["asset"] != self.releases[ins["release"]]["asset"]:
                    return 422, {}, {"error": "library_upgrade_target_invalid"}
            elif ins["prev"] is None:
                return 409, {}, {"error": "library_no_rollback_target"}
            pid = self.nid("prev")
            self.previews[pid] = {"kind": m.group(2), "ins": m.group(1), "target": body.get("targetReleaseId")}
            return 201, {"etag": '"w"'}, {"data": {"previewId": pid}}
        m = re.fullmatch(r"/installations/([\w-]+)/(upgrade|rollback)-apply", tail)
        if m:
            pv = self.previews.get(body.get("previewId"))
            old = self.installs[m.group(1)]
            if pv is None or old["status"] != "active":
                return 409, {}, {}
            iid = self.nid("libins")
            if m.group(2) == "upgrade":
                old["status"] = "upgraded"
                self.installs[iid] = {"release": pv["target"], "status": "active", "prev": m.group(1)}
            else:
                old["status"] = "rolled_back"
                self.installs[iid] = {"release": self.installs[old["prev"]]["release"], "status": "active", "prev": None}
            return 200, {}, {"data": {"installationId": iid}}
        m = re.fullmatch(r"/assets/([\w-]+)/export", tail)
        if m:
            a = self.assets.get(m.group(1))
            if a is None or a["owner"] != role:
                return 404, {}, {}
            if not a["can_export"]:
                return 403, {}, {"error": "library_export_not_permitted"}
            return 200, {}, {"data": {"package": {"title": a["title"], "payload_digest": "d" * 64, "dependency_lock": {}}}}
        if tail == "/import":
            pkg = body["package"]
            if pkg.get("payload_digest") != "d" * 64 or pkg.get("dependency_lock") != {} or "script" in pkg:
                return 422, {}, {}
            aid = self.nid("liba")
            self.assets[aid] = {"owner": role, "title": pkg["title"], "can_export": False}
            self.ver[aid] = 1
            return 201, {}, {"data": {"asset": {"assetId": aid}}}
        return None


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    """Isolated successor with just the selected graph approved. Keep all three versions in the build."""
    from agora import widget_registry

    widget = _load("fixtures.json")["plugin_widget_payload"]
    identity = _load("static-evidence.json")["expected_identity"]
    manifest = _release_evidence()["frontend"]["plugin_manifest"]
    version = "widget_registry.v99"
    entries, _ = widget_registry.load_registry(widget["registryVersion"])
    entry = entries[widget["widgetType"]]
    desc = entry["plugin"]
    del desc["approved_versions"]
    path = tmp_path / f"{version}.json"
    path.write_text(json.dumps({"registry_version": version, "entries": [entry]}))
    monkeypatch.setitem(widget_registry.REGISTRY_RELEASE_FILES, version, str(path))
    checksum = widget_registry.registry_file_checksum(version)
    index = tmp_path / "widget_registry.release.json"
    index.write_text(json.dumps({"releases": [{"registry_version": version, "file": path.name,
                                               "sha256": checksum, "state": "active"}]}))
    monkeypatch.setattr(widget_registry, "_RELEASE_MANIFEST_PATH", str(index))
    widget.update(registryVersion=version, registryChecksum=checksum)
    widget["dependencyPins"]["registry"] = {"version": version, "checksum": checksum}
    monkeypatch.setitem(EXPECTED_IDENTITY, "registry_release", version)
    monkeypatch.setitem(EXPECTED_IDENTITY, "plugin_artifacts", identity["plugin_artifacts"])
    monkeypatch.setitem(DOCS, f"{FE_URL}/deployment.json",
                        {"frontendSha": FE, "bffCommit": BE, "deploymentState": "deployed"})
    monkeypatch.setitem(DOCS, f"{BFF_URL}/bff/version",
                        {"source_commit_sha": BE, "registry_release": version, "registry_release_sha256": checksum})
    monkeypatch.setitem(DOCS, PLUGIN_MANIFEST_URL, manifest)
    return widget


@pytest.fixture
def full_fx(candidate):
    return {"widget_payload": {"widgetType": "w"}, "template_payload": {"views": [{}]},
            "vega_widget_payload": {"widgetType": "vega"}, "plugin_widget_payload": candidate,
            "workspace_ids": {"peer": "ws-peer"}}


def test_journeys_3_to_9_pass_against_strict_contract_backend(full_fx):
    bff = ContractBff()
    (evidence, _), _ = run_execute(bff, full_fx)
    lib, ver, res = (evidence["areas"][n] for n in ("library_experience", "version_lifecycle", "resource_operation"))
    refs = " ".join(lib["evidence_refs"] + ver["evidence_refs"] + res["evidence_refs"])
    for j in range(1, 6):
        assert lib["journeys"][f"journey_{j}"] is not False, refs
    assert lib["flows"]["export_import"]["passed"] is True, refs  # needs canExport=True
    assert ver["journeys"]["journey_6"]["passed"] is True, refs  # targetReleaseId + rollback on NEW installation
    assert ver["journeys"]["journey_7"]["passed"] is True, refs
    assert res["journeys"]["journey_9"]["passed"] is True, refs
    assert not bff.rejected, bff.rejected
    assert bff.assets == {}


def test_create_requests_carry_can_export_true(full_fx):
    bodies = []

    class Spy(ContractBff):
        def _route(self, method, tail, headers, body, role):
            if tail == "/assets" and method == "POST":
                bodies.append(body)
            return super()._route(method, tail, headers, body, role)
    run_execute(Spy(), full_fx)
    authored = [b for b in bodies if b["title"].endswith(("-widget", "-template"))]
    assert len(authored) == 2 and all(b.get("canExport") is True for b in authored)


def test_upgrade_preview_uses_target_release_id_and_rollback_uses_new_installation(full_fx):
    bff = ContractBff()
    run_execute(bff, full_fx)
    ups = [p for m, p in bff.calls if p.endswith("/upgrade-preview")]
    rbs = [p for m, p in bff.calls if p.endswith("/rollback-preview")]
    assert ups and rbs
    assert rbs[0] != ups[0].replace("upgrade-preview", "rollback-preview"), "rollback must use the new installation id"


def test_export_without_can_export_is_unproven(full_fx):
    class NoExport(ContractBff):
        def _route(self, method, tail, headers, body, role):
            if tail == "/assets" and method == "POST":
                body = {k: v for k, v in body.items() if k != "canExport"}
            return super()._route(method, tail, headers, body, role)
    (evidence, _), _ = run_execute(NoExport(), full_fx)
    assert evidence["areas"]["library_experience"]["flows"]["export_import"] is False


def _cas_ctx(codes):
    class Cas(ContractBff):
        def _route(self, method, tail, headers, body, role):
            if method == "PATCH" and tail.startswith("/assets/") and str(body.get("description", "")).startswith("race"):
                code = codes.pop(0)
                return code, {}, {}
            return super()._route(method, tail, headers, body, role)
    return Cas()


@pytest.mark.parametrize("codes,ok", [([200, 412, 412, 412], True), ([404, 404, 404, 404], False),
                                      ([412, 412, 412, 412], False), ([200, 200, 412, 412], False),
                                      ([200, 412, 412, 500], False)])
def test_concurrent_cas_requires_exactly_one_200_and_rest_412(codes, ok, full_fx):
    (evidence, _), _ = run_execute(_cas_ctx(list(codes)), full_fx)
    j9 = evidence["areas"]["resource_operation"]["journeys"]["journey_9"]
    assert (j9 is not False) == ok


def test_library_cleanup_does_not_prove_plugin_cleanup(full_fx):
    (evidence, _), _ = run_execute(ContractBff(), full_fx)
    assert evidence["areas"]["resource_operation"]["checks"]["cleanup_quota"]["passed"] is True
    assert evidence["areas"]["plugin_runtime"]["cases"]["cleanup"] is False


def test_foreign_tenant_negative_control_uses_enforcing_route_and_exact_403(full_fx):
    bff = ContractBff()
    (evidence, _), ctx = run_execute(bff, full_fx)
    assert evidence["areas"]["library_experience"]["journeys"]["journey_2"]["passed"] is True
    assert ("GET", "/bff/agora/me") in bff.calls
    assert not [c for c in ctx.client.log if "/library/" in c and "-> 403" in c and "tenant" in c]

    class Open(ContractBff):  # a backend that ignores the tenant header must FAIL the control
        def __call__(self, method, url, headers, body):
            if url.endswith("/bff/agora/me"):
                return 200, {}, {"data": {"user_id": "u-" + headers.get("Authorization", ""), "tenant_id": "tenant-dev"}}
            return super().__call__(method, url, headers, body)
    (ev2, _), _ = run_execute(Open(), full_fx)
    assert ev2["areas"]["library_experience"]["journeys"]["journey_2"] is False
    assert ev2["areas"]["resource_operation"]["checks"]["concurrent_tenants"] is False


def test_revoke_is_admin_only_and_operator_is_refused(full_fx):
    bff = ContractBff()
    (evidence, _), ctx = run_execute(bff, full_fx)
    assert evidence["areas"]["version_lifecycle"]["journeys"]["journey_7"]["passed"] is True
    assert evidence["areas"]["resource_operation"]["checks"]["cleanup_quota"]["passed"] is True
    assert ctx.admin is not None


def test_without_admin_session_j7_fails_closed_but_cleanup_does_not_403(full_fx):
    bff = ContractBff()
    (evidence, _), _ = run_execute(bff, full_fx, creds=CREDS)
    j7 = evidence["areas"]["version_lifecycle"]["journeys"]["journey_7"]
    assert j7 is False or j7.get("passed") is not True
    assert evidence["areas"]["resource_operation"]["checks"]["cleanup_quota"]["passed"] is True
    assert bff.assets == {}


def test_workflow_wires_admin_dev_login():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text()
    assert "DEV_BFF_DEV_LOGIN_TEST_ADMIN_CLIENT_SECRET" in wf and "pantheon-dev-admin-test" in wf


# --------------------------------------------------------------------------- live workspace auto-discovery + committed fixtures

EVIDENCE_DIR = Path(__file__).resolve().parents[1] / "docs/deployment/evidence/AGORA-VIZ-R2-HOSTED-PROOF-RUNNER-20261209"


class DeskBff(ContractBff):
    """ContractBff plus the real desk-workspace lookup, Data V2 version gate, and a status route that enforces context."""

    def __init__(self, *, lookup_status=200, **kw):
        super().__init__(**kw)
        self.lookup_status = lookup_status

    def __call__(self, method, url, headers, body):
        path = url.replace(BFF_URL, "")
        if path == "/bff/agora/trading-room/workspaces/lookup":
            self.calls.append((method, path))
            if self.lookup_status != 200:
                return self.lookup_status, {}, {}
            who = headers.get("Authorization", "").replace("Bearer tok-", "")
            return 200, {"etag": f'"tr-workspace:ws-{who}:v1:abcd1234"'}, {"data": {"id": f"ws-{who}"}}
        if path == "/bff/agora/trading-data/query":
            self.calls.append((method, path))
            return (422, {}, {}) if body.get("request_version") != "2.0" else (200, {}, {"data": {}})
        if path == "/bff/agora/widget-runtime/status":
            ctx = body.get("context") or {}
            who = headers.get("Authorization", "").replace("Bearer tok-", "")
            if ctx.get("id") != f"ws-{who}" or not str(ctx.get("revision", "")).startswith('"tr-workspace:'):
                return 404, {}, {}
        return super().__call__(method, url, headers, body)


def _load(name):
    return json.loads((EVIDENCE_DIR / name).read_text(encoding="utf-8"))


def test_peer_workspace_and_plugin_context_are_auto_discovered_from_live_lookup(full_fx):
    bff = DeskBff()
    fx = {**full_fx, "workspace_ids": {"peer": "auto"}, "plugin_widget_ids": ["w1"], "plugin_status_context": "auto"}
    (evidence, _), ctx = run_execute(bff, fx)
    assert ctx.fixtures["workspace_ids"]["peer"] == "ws-pantheon-dev-operator-b-v1"
    assert ctx.fixtures["plugin_status_context"] == {
        "kind": "workspace", "id": "ws-pantheon-dev-operator-a-v1",
        "revision": '"tr-workspace:ws-pantheon-dev-operator-a-v1:v1:abcd1234"'}
    assert evidence["areas"]["plugin_runtime"]["cases"]["lifecycle"]["passed"] is True
    assert evidence["areas"]["version_lifecycle"]["journeys"]["journey_6"]["passed"] is True
    assert ("GET", "/bff/agora/trading-room/workspaces/lookup") in bff.calls
    assert not [c for c in bff.calls if c[0] == "POST" and c[1].endswith("/trading-room/workspaces")], "no fabricated create route"


def test_absent_peer_workspace_is_discovered_but_explicit_value_is_kept(full_fx):
    fx = {k: v for k, v in full_fx.items() if k != "workspace_ids"}
    _, ctx = run_execute(DeskBff(), fx)[0], run_execute(DeskBff(), fx)[1]
    assert ctx.fixtures["workspace_ids"]["peer"].startswith("ws-")
    (_, _), kept = run_execute(DeskBff(), full_fx)
    assert kept.fixtures["workspace_ids"]["peer"] == "ws-peer"


def test_failed_discovery_fails_closed_without_inventing_ids(full_fx):
    fx = {**full_fx, "workspace_ids": {"peer": "auto"}, "plugin_widget_ids": ["w1"], "plugin_status_context": "auto"}
    (evidence, _), ctx = run_execute(DeskBff(lookup_status=500), fx)
    assert "peer" not in ctx.fixtures["workspace_ids"] and "plugin_status_context" not in ctx.fixtures
    assert evidence["areas"]["library_experience"]["journeys"]["journey_3"] is False
    assert evidence["areas"]["plugin_runtime"]["cases"]["lifecycle"] is False
    assert any("discovery FAILED" in n for n in evidence["notes"])


def _desk_lookup(created_at, *, views=None, patch_status=200, patch_etag='"desk:v2"'):
    """(ctx, actor, requests) over a transport serving one desk workspace lookup and its layout PATCH."""
    if views is None:
        views = [{"widgets": [{"id": "desk_position_action_queue", "placement": {"x": 2, "y": 1}}]}]
    requests = []

    def transport(method, url, headers, body):
        requests.append((method, url.replace(BFF_URL, ""), dict(headers), body))
        if method == "GET":
            return 200, {"etag": '"desk:v1"'}, {"data": {"id": "ws-desk", "createdAt": created_at, "views": views}}
        return patch_status, ({"etag": patch_etag} if patch_etag else {}), {}
    return make_ctx(transport), runner.Actor("operator", "tok-op", "tenant-dev"), requests


def test_default_desk_created_at_matches_the_bff_constant():
    common = (Path(__file__).resolve().parents[1]
              / "services/control-plane/bff/agora/trading_room/routes/common.py").read_text(encoding="utf-8")
    assert f'DESK_WORKSPACE_DEFAULT_CREATED_AT = "{runner.DEFAULT_DESK_CREATED_AT}"' in common


def test_unpersisted_desk_workspace_is_persisted_and_returns_post_patch_etag():
    ctx, actor, requests = _desk_lookup(runner.DEFAULT_DESK_CREATED_AT)
    assert runner.lookup_desk_workspace(ctx, actor) == ("ws-desk", '"desk:v2"')
    assert [r[0] for r in requests] == ["GET", "PATCH"]
    _, path, headers, body = requests[1]
    assert path == "/bff/agora/trading-room/workspaces/ws-desk/layout"
    assert headers["If-Match"] == '"desk:v1"' and headers["Idempotency-Key"]
    assert body == {"operations": [{"kind": "move_widget", "widgetId": "desk_position_action_queue",
                                    "payload": {"x": 2, "y": 1}}]}


def test_unpersisted_desk_widget_without_placement_defaults_to_origin():
    ctx, actor, requests = _desk_lookup(runner.DEFAULT_DESK_CREATED_AT,
                                        views=[{"widgets": []}, {"widgets": [{"id": "w2"}]}])
    runner.lookup_desk_workspace(ctx, actor)
    assert requests[1][3]["operations"][0] == {"kind": "move_widget", "widgetId": "w2", "payload": {"x": 0, "y": 0}}


def test_persisted_desk_workspace_is_returned_without_any_write():
    ctx, actor, requests = _desk_lookup("2026-12-10T08:00:00Z")
    assert runner.lookup_desk_workspace(ctx, actor) == ("ws-desk", '"desk:v1"')
    assert [r[0] for r in requests] == ["GET"]


@pytest.mark.parametrize("views", [[], [{"widgets": []}], [{"widgets": [{"placement": {}}]}]])
def test_unpersisted_desk_workspace_without_widget_fails_closed(views):
    ctx, actor, requests = _desk_lookup(runner.DEFAULT_DESK_CREATED_AT, views=views)
    with pytest.raises(runner.ProofError, match="no widget"):
        runner.lookup_desk_workspace(ctx, actor)
    assert [r[0] for r in requests] == ["GET"]


@pytest.mark.parametrize("kwargs,message", [({"patch_status": 412}, "HTTP 412"), ({"patch_etag": ""}, "no etag")])
def test_unpersisted_desk_workspace_failed_persist_fails_closed(kwargs, message):
    ctx, actor, _ = _desk_lookup(runner.DEFAULT_DESK_CREATED_AT, **kwargs)
    with pytest.raises(runner.ProofError, match=message):
        runner.lookup_desk_workspace(ctx, actor)


def test_committed_fixtures_are_well_formed_and_target_only_known_keys():
    fx = _load("fixtures.json")
    assert set(fx["writer_budget_sql"]) == set(verifier.WRITER_CEILINGS)
    assert all(sql.strip().lower().startswith("select") and "agora." in sql or "agora.library" in sql or "agora.trading_room_idempotency" in sql
               for sql in fx["writer_budget_sql"].values())
    assert fx["workspace_ids"]["peer"] == "auto" and fx["plugin_status_context"] == "auto"
    keys = set(runner.all_keys())
    for probe in fx["probes"]:
        assert probe["keys"] and set(probe["keys"]) <= keys, probe["id"]
        assert probe["path"].startswith("/bff/"), probe["id"]
    # Library payloads must be accepted by the strict contract double (shape: widget object / template with views).
    assert fx["widget_payload"]["widgetType"] == "candidate_funnel"
    assert fx["template_payload"]["views"][0]["widgets"]


def test_committed_static_evidence_satisfies_verifier_static_checks():
    static = _load("static-evidence.json")
    prs = static["merged"]["pull_requests"]
    assert len(prs) == 20 and {p["repo"] for p in prs} == {"ajoe734/pantheon", "ajoe734/execute-plans"}
    assert all(p["merged"] is True and verifier.SHA40.fullmatch(p["merge_commit"]) for p in prs)
    rep = verifier.Report()
    verifier.check_retirement(rep, {"retirement_ledger": static["retirement_ledger"]})
    assert rep.problems == []
    assert len(set(static["strategy_lenses"])) >= 2


def test_candidate_fixtures_fail_closed_when_checkouts_do_not_match_the_deployed_shas(monkeypatch):
    """Runs the committed fixtures and static evidence through ContractBff.  Source checks that need the real deployed
    checkouts fail closed here (the stub SHAs are not the checkouts' HEADs), so nothing is flipped without observation."""
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/pantheon")
    # hermetic: never reach a real browser / network even when playwright is installed
    monkeypatch.setattr(runner, "playwright_page_probe", lambda url, steps: [])
    monkeypatch.setattr(runner, "playwright_browser_check", lambda url: [])
    fx, static = _load("fixtures.json"), _load("static-evidence.json")
    ctx = make_ctx(DeskBff(), fx)
    plan = json.dumps([{"Plan": {"Node Type": "Index Scan"}}])
    ctx.shell = lambda cmd: (0, "7\n" if "pg_indexes" in cmd else (plan if "explain" in cmd else "1\n"))
    evidence, report = runner.execute(ctx, fetch=_release_docs().__getitem__, raw=raw, static=static, creds=ADMIN_CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert evidence["merged"] == static["merged"] and evidence["retirement_ledger"] == static["retirement_ledger"]
    assert evidence["writer_budget"]["measured"].keys() == verifier.WRITER_CEILINGS.keys()
    assert evidence["areas"]["library_experience"]["journeys"]["journey_5"]["passed"] is True  # v5 Vega + Plugin
    assert report["overall_status"] == "failed"
    # Every key bound to a source check is failed (never unproven-by-omission, never true) without matching checkouts.
    bound = {k for c in fx["source_checks"] for k in c["keys"]}
    for key in bound:
        area, fld, name = key.split(".")
        assert evidence["areas"][area][fld][name] is False, key
    assert not [k for k in evidence["unproven_keys"] if k in bound]
    assert not (set(evidence["unproven_keys"]) & bound), "every committed binding is observed (failed here), none unproven"


def test_every_source_check_key_is_a_real_evidence_key_and_ids_are_unique():
    fx = _load("fixtures.json")
    keys = set(runner.all_keys())
    ids = [c["id"] for c in fx["source_checks"]]
    assert len(ids) == len(set(ids))
    for check in fx["source_checks"] + fx["pg_checks"]:
        assert check["keys"] and set(check["keys"]) <= keys, check["id"]
    for check in fx["source_checks"]:
        assert check["type"] in {"files_sha_equal", "grep_present", "grep_absent", "path_exists", "json_equals",
                                 "ancestor", "merged_prs_ancestors", "pytest", "fe_vitest", "fe_plugin_manifest_parity",
                                 "fe_build_budget"}


def test_committed_v5_payloads_pin_the_exact_registry_vega_and_plugin():
    from agora import widget_registry

    fx = _load("fixtures.json")
    release = _release_evidence()["registry"]
    checks = {c["id"]: c for c in fx["source_checks"]}
    assert checks["registry-v5-bytes-be-fe"]["files"] == [
        {"repo": "be", "path": "services/control-plane/specs/agora/widget_registry.v5.json"},
        {"repo": "fe", "path": "src/agora/widgets/widget_registry.v5.json"}]
    version, checksum = release["registry_version"], release["sha256"]
    entries, _ = widget_registry.resolve_registry_pin(version, checksum)
    vega, plugin = fx["vega_widget_payload"], fx["plugin_widget_payload"]
    assert vega["registryVersion"] == vega["registry_version"] == plugin["registryVersion"] == version
    assert vega["registryChecksum"] == plugin["registryChecksum"] == checksum
    assert vega["dependency_pins"]["registry"] == plugin["dependencyPins"]["registry"] == {
        "version": version, "checksum": checksum}
    assert vega["rendererAdapter"] == vega["renderer_adapter"] == "vega_lite"
    assert "vega_lite" in entries[vega["widgetType"]]["allowed_renderer_adapters"]
    assert vega["dependency_pins"]["vega"] == {
        "vega_lite": "6.5.0", "vega": "6.4.0", "vega_interpreter": "2.3.2"}
    desc = entries["candidate_funnel"]["plugin"]
    approved = {v["plugin_version"]: v["artifact_digest"] for v in desc["approved_versions"]}
    assert approved[plugin["plugin"]["plugin_version"]] == plugin["plugin"]["artifact_digest"]
    assert fx["plugin_widget_ids"] == [plugin["id"]]


# --------------------------------------------------------------------------- source / pg / browser verifiers (fail closed)

def _git_repo(tmp_path, name, files):
    import subprocess
    repo = tmp_path / name
    repo.mkdir()
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "PATH": __import__("os").environ["PATH"], "HOME": str(tmp_path)}
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, env=env)
    return repo, subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def _src_ctx(tmp_path, checks, static=None):
    be, be_sha = _git_repo(tmp_path, "be", {"a/reg.json": '{"v": 1, "k": [1]}', "a/code.py": "def f(): pass\n"})
    fe, fe_sha = _git_repo(tmp_path, "fe", {"reg.json": '{"k":[1],  "v":1}', "src/x.ts": "const a = 1;\n"})
    ctx = runner.Context(bff=BFF_URL, fe=FE_URL, expected_bff_sha=be_sha, expected_fe_sha=fe_sha, tenant_id="t",
                         foreign_tenant_id="f", client=None, fixtures={"source_checks": checks}, be_repo=be, fe_repo=fe,
                         static=static or {})
    return ctx, be_sha, fe_sha


KEY = "canonical_contracts.checks.old_recipe_compat"


def _run_src(tmp_path, checks, static=None):
    ctx, be_sha, fe_sha = _src_ctx(tmp_path, checks, static)
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    return ledger, be_sha, fe_sha


def test_source_checks_pass_only_on_real_observations(tmp_path):
    ledger, be_sha, _ = _run_src(tmp_path, [
        {"id": "a", "keys": [KEY], "type": "files_sha_equal", "files": [
            {"repo": "be", "path": "a/reg.json", "json": True}, {"repo": "fe", "path": "reg.json", "json": True}]},
        {"id": "b", "keys": [KEY], "type": "grep_present", "repo": "be", "path": "a/code.py", "patterns": ["def f"]},
        {"id": "c", "keys": [KEY], "type": "grep_absent", "repo": "fe", "pattern": "getWidgetData", "paths": ["src"]},
        {"id": "d", "keys": [KEY], "type": "path_exists", "repo": "fe", "paths": ["src/x.ts"]},
        {"id": "e", "keys": [KEY], "type": "json_equals", "repo": "be", "path": "a/reg.json", "pointer": "k/0", "equals": 1},
    ])
    assert ledger.proven(KEY) and len(ledger.outcomes[KEY]) == 5


@pytest.mark.parametrize("check", [
    {"type": "files_sha_equal", "files": [{"repo": "be", "path": "a/code.py"}, {"repo": "fe", "path": "src/x.ts"}]},
    {"type": "grep_present", "repo": "be", "path": "a/code.py", "patterns": ["def missing"]},
    {"type": "grep_absent", "repo": "fe", "pattern": "const a", "paths": ["src"]},
    {"type": "path_exists", "repo": "fe", "paths": ["src/nope.ts"]},
    {"type": "grep_absent", "repo": "fe", "pattern": "zzz_never", "paths": ["src_missing"]},
    {"type": "json_equals", "repo": "be", "path": "a/reg.json", "pointer": "v", "equals": 2},
    {"type": "ancestor", "repo": "be", "commit": "1" * 40},
    {"type": "path_exists", "repo": "be", "paths": ["../etc/passwd"]},
    {"type": "mystery"},
    {"type": "merged_prs_ancestors"},
])
def test_source_checks_fail_closed_on_contradiction(tmp_path, check):
    ledger, _, _ = _run_src(tmp_path, [{"id": "x", "keys": [KEY], **check}])
    assert not ledger.proven(KEY) and KEY in ledger.outcomes


def test_source_check_requires_checkout_head_to_equal_expected_sha(tmp_path):
    ctx, _, _ = _src_ctx(tmp_path, [{"id": "x", "keys": [KEY], "type": "path_exists", "repo": "be", "paths": ["a/code.py"]}])
    ctx.expected_bff_sha = "f" * 40
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    assert not ledger.proven(KEY) and "expected" in ledger.refs(KEY)[0]
    ctx.fe_repo = None
    ctx.fixtures = {"source_checks": [{"id": "y", "keys": [KEY], "type": "path_exists", "repo": "fe", "paths": ["src/x.ts"]}]}
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    assert not ledger.proven(KEY) and "--fe-repo" in ledger.refs(KEY)[0]


def test_merged_prs_must_be_ancestors_of_their_own_repository(tmp_path):
    ctx, be_sha, fe_sha = _src_ctx(tmp_path, [{"id": "m", "keys": [KEY], "type": "merged_prs_ancestors"}])
    ok = {"merged": {"pull_requests": [{"repo": "ajoe734/pantheon", "number": 1, "merge_commit": be_sha},
                                        {"repo": "ajoe734/execute-plans", "number": 2, "merge_commit": fe_sha}]}}
    ctx.static = ok
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    assert ledger.proven(KEY)
    ctx.static = {"merged": {"pull_requests": [{"repo": "ajoe734/pantheon", "number": 1, "merge_commit": fe_sha}]}}
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    assert not ledger.proven(KEY)  # an FE commit is not in the BFF history


def test_pytest_check_counts_a_skip_or_failure_as_unproven(tmp_path):
    ctx, be_sha, _ = _src_ctx(tmp_path, [])
    (ctx.be_repo / "test_ok.py").write_text("def test_a():\n    assert True\n")
    (ctx.be_repo / "test_skip.py").write_text("import pytest\n@pytest.mark.skip\ndef test_s():\n    pass\n")
    (ctx.be_repo / "test_bad.py").write_text("def test_b():\n    assert False\n")
    import subprocess
    subprocess.run(["git", "-C", str(ctx.be_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(ctx.be_repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "t"], check=True)
    ctx.expected_bff_sha = subprocess.run(["git", "-C", str(ctx.be_repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    out = {}
    for name in ("test_ok.py", "test_skip.py", "test_bad.py"):
        ctx.fixtures = {"source_checks": [{"id": name, "keys": [KEY], "type": "pytest", "repo": "be", "nodes": [name]}]}
        ledger = runner.Ledger()
        runner.run_source_checks(ctx, ledger)
        out[name] = ledger.proven(KEY)
    assert out == {"test_ok.py": True, "test_skip.py": False, "test_bad.py": False}


def test_fe_vitest_without_installed_dependencies_fails_closed(tmp_path):
    ledger, _, _ = _run_src(tmp_path, [{"id": "v", "keys": [KEY], "type": "fe_vitest", "repo": "fe", "files": ["src/x.test.ts"]}])
    assert not ledger.proven(KEY) and "npm ci" in ledger.refs(KEY)[0]


def test_fe_vitest_failure_without_summary_keeps_the_error_headline(tmp_path, monkeypatch):
    ctx, _, _ = _src_ctx(tmp_path, [{"id": "v", "keys": [KEY], "type": "fe_vitest", "repo": "fe", "files": ["src/x.test.ts"]}])
    vitest = ctx.fe_repo / "node_modules" / ".bin" / "vitest"
    vitest.parent.mkdir(parents=True)
    vitest.write_text("")
    stderr = "Error: Playwright browser executable(s) missing\n" + "    at file:///node_modules/cac/dist/cac.js:1:1\n" * 40
    real_run = runner.subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd[0] == "npx":
            return runner.subprocess.CompletedProcess(cmd, 1, "", stderr)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    ledger = runner.Ledger()
    runner.run_source_checks(ctx, ledger)
    ref = ledger.refs(KEY)[0]
    assert not ledger.proven(KEY)
    assert "vitest rc=1: Error: Playwright browser executable(s) missing" in ref and "cac.js" in ref


def test_pg_checks_are_read_only_and_assert_the_scalar(monkeypatch):
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/pantheon")
    key = "resource_operation.journeys.journey_10"
    seen = []

    def run(cmd):
        seen.append(cmd)
        return 0, "10\n"
    fixtures = {"pg_checks": [
        {"id": "ok", "keys": [key], "sql": "select count(*) from t", "gte": 10},
        {"id": "low", "keys": [key], "sql": "select count(*) from t", "lte": 9},
        {"id": "write", "keys": [key], "sql": "delete from t returning 10", "equals": 10},
        {"id": "cte-write", "keys": [key], "sql": "with x as (select 1) update t set a=1", "equals": 10}]}
    ctx = make_ctx(None, fixtures)
    ctx.shell = run
    ledger = runner.Ledger()
    runner.run_pg_checks(ctx, ledger)
    assert [o.passed for o in ledger.outcomes[key]] == [True, False, False, False]
    assert len(seen) == 2  # the two mutating statements never reach the shell
    ctx.shell = None
    ledger = runner.Ledger()
    runner.run_pg_checks(ctx, ledger)
    assert not ledger.proven(key)


def test_browser_checks_need_a_browser_and_report_failures():
    key = "vega_lite.checks.adapter"
    fixtures = {"browser_checks": [{"id": "p", "keys": [key], "path": "/agora", "selectors_present": ["#x"]}]}
    ctx = make_ctx(None, fixtures)
    ledger = runner.Ledger()
    runner.run_browser_checks(ctx, ledger, probe=lambda url, steps: [])
    assert ledger.proven(key)
    ledger = runner.Ledger()
    runner.run_browser_checks(ctx, ledger, probe=lambda url, steps: ["selector #x absent"])
    assert not ledger.proven(key)
    ctx.browser = None
    ledger = runner.Ledger()
    runner.run_browser_checks(ctx, ledger, probe=lambda url, steps: [])
    assert not ledger.proven(key)


def test_workflow_checks_out_fe_sha_and_passes_fe_repo():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text()
    assert "repository: ajoe734/execute-plans" in wf and "ref: ${{ inputs.expected_fe_sha }}" in wf
    assert "token: ${{ secrets.COORDINATION_REPO_TOKEN }}" in wf and "path: .fe-repo" in wf
    assert "fetch-depth: 0" in wf and "persist-credentials: false" in wf
    assert '--fe-repo "${GITHUB_WORKSPACE}/.fe-repo"' in wf and "npm ci --ignore-scripts" in wf


def test_committed_pg_checks_pass_against_the_migrations_real_library_table_count(monkeypatch):
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/pantheon")
    """The hosted threshold must match what 001_agora_library_and_idempotency.sql actually creates."""
    sql = (Path(__file__).resolve().parents[1] / "services/control-plane/bff/agora/trading_room/migrations/001_agora_library_and_idempotency.sql").read_text()
    created = len(set(re.findall(r'CREATE TABLE IF NOT EXISTS "\$\{AGORA_SCHEMA\}"\."(library_[a-z_]+)"', sql)))
    fx = _load("fixtures.json")
    ctx = make_ctx(None, {"pg_checks": fx["pg_checks"]})
    ctx.shell = lambda cmd: (0, f"{created}\n" if "information_schema" in cmd else "0\n")
    ledger = runner.Ledger()
    runner.run_pg_checks(ctx, ledger)
    for key in {k for c in fx["pg_checks"] for k in c["keys"]}:
        assert ledger.proven(key), (key, [o.detail for o in ledger.outcomes[key]])


def test_static_evidence_records_lib_v3_and_registry_v4_sync_prs():
    prs = {(p["repo"], p["number"]): p["merge_commit"] for p in _load("static-evidence.json")["merged"]["pull_requests"]}
    assert prs[("ajoe734/pantheon", 8715)] == "dcb6686a85143a496a3c1ffd46ad1d32d9112a62"
    assert prs[("ajoe734/execute-plans", 1222)] == "08933480e0df4b027f4e2cf99792fb6da029c2c0"


# --------------------------------------------------------------------------- real-checkout contract + new verifiers

def _fe_checkout():
    import os
    import subprocess
    for cand in (os.environ.get("AGORA_VIZ_FE_REPO"), str(runner.REPO_ROOT / ".fe-repo")):
        if cand and (Path(cand) / "node_modules" / ".bin" / "vitest").is_file():
            sha = subprocess.run(["git", "-C", cand, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
            return Path(cand), sha
    return None, None


def test_candidate_fixtures_pass_against_real_checkouts_with_zero_unproven_keys(monkeypatch):
    """Needs the real execute-plans checkout (npm ci done) from AGORA_VIZ_FE_REPO or ./.fe-repo; runs the committed
    inputs through the contract BFF double and real source checks (pytest, vitest, Vite build, bundle budget,
    plugin allowlist). Database and browser observations are simulated."""
    import os
    import subprocess
    fe_repo, fe_sha = _fe_checkout()
    if fe_repo is None:
        pytest.skip("no execute-plans checkout with node_modules (set AGORA_VIZ_FE_REPO)")
    be_sha = subprocess.run(["git", "-C", str(runner.REPO_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv("DEV_REMOTE_DIR", "/srv/pantheon")
    for name, val in (("VITE_GCP_IDENTITY_API_KEY", "AIza" + "a" * 35), ("VITE_GCP_IDENTITY_PROJECT_ID", "proof-build"),
                      ("VITE_GCP_IDENTITY_AUTH_DOMAIN", "proof-build.firebaseapp.com")):
        monkeypatch.setenv(name, os.environ.get(name) or val)  # build input only: chunk sizes do not depend on the key
    docs = _release_docs(fe_sha, be_sha)
    fx, static = _load("fixtures.json"), _load("static-evidence.json")
    probed = []
    monkeypatch.setattr(runner, "playwright_page_probe", lambda url, steps: probed.append(steps["path"]) or [])  # no served FE here
    ctx = make_ctx(DeskBff(), fx)
    ctx.expected_bff_sha, ctx.expected_fe_sha, ctx.fe_repo = be_sha, fe_sha, fe_repo
    plan = json.dumps([{"Plan": {"Node Type": "Index Scan"}}])
    ctx.shell = lambda cmd: (0, "9\n" if "information_schema.tables" in cmd else ("0\n" if "library-v1" in cmd else
                                                                                   ("7\n" if "pg_indexes" in cmd else (plan if "explain" in cmd else "1\n"))))
    evidence, report = runner.execute(ctx, fetch=docs.__getitem__, raw=raw, static=static, creds=ADMIN_CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=be_sha, ancestry=anc)
    assert [n for n in json.dumps(evidence).split("\"") if "FAILED" in n] == []
    assert probed == ["/", "/agora"]
    dist = runner._fe_production_build(fe_repo, 900)
    assert json.loads((dist / "plugin-manifest.json").read_bytes()) == docs[PLUGIN_MANIFEST_URL]
    assert evidence["unproven_keys"] == []
    assert report["overall_status"] == "accepted", report.get("problems")


def test_committed_fixtures_bind_the_four_formerly_unproven_keys_to_executable_verifiers():
    fx = _load("fixtures.json")
    by_key = {}
    for check in fx["source_checks"] + fx["pg_checks"] + fx.get("browser_checks", []):
        for key in check["keys"]:
            by_key.setdefault(key, []).append(check)
    assert {c["type"] for c in by_key["plugin_runtime.d1_trace.ci"]} >= {"fe_plugin_manifest_parity", "grep_present"}
    assert any(c["type"] == "fe_build_budget" for c in by_key["vega_lite.checks.measured_budget"])
    per_route = [c for c in by_key["resource_operation.checks.per_route_renderer_build_costs"] if c["type"] == "fe_build_budget"]
    assert per_route and {"vega_lite_adapter", "echarts_adapter", "plugin_host", "agora_route"} <= set(per_route[0]["chunks"])
    ui = by_key["product_boundaries.negative_controls.no_internal_identity_leak_ui"]
    assert ui and all(c["text_absent_regex"] for c in ui)
    assert re.search(ui[0]["text_absent_regex"][0], "powered by OpenClaw", re.I)
    # weak path_exists-only bindings for proposal/review are gone
    for key in ("plugin_runtime.d1_trace.proposal", "plugin_runtime.d1_trace.review"):
        assert not [c for c in by_key[key] if c["type"] == "path_exists"]
        assert any(c["type"] == "pytest" for c in by_key[key])


def test_every_retired_ledger_row_has_an_executable_check():
    fx, static = _load("fixtures.json"), _load("static-evidence.json")
    key = "canonical_entry_points_retirement.checks.complete"
    ids = {c["id"] for c in fx["source_checks"] if key in c["keys"]}
    retired = [r for r, v in static["retirement_ledger"].items() if v["disposition"] == "RETIRED_IN_SOURCE"]
    assert len(retired) == 9
    expected = {"editor_getwidgetdata_switch": "retire-getwidgetdata-fe", "handwritten_chartspecv1": "retire-handwritten-chartspecv1",
                "resolver_type_only_identity": "data-v2-fe-resolver-identity", "factor_tail_alignment_invalid_zero": "retire-factor-v1-default",
                "library_jsonb_writer_and_full_state_search": "retire-library-jsonb-writer", "workspace_alias_a": "retire-workspace-alias-a",
                "recharts_renderer_dispatch": "retire-recharts-agora-imports", "hardcoded_supplemental_schema_list": "retire-hardcoded-schema-list",
                "d1_proposal_to_revocation_chain": "plugin-records-lifecycle-revocation"}
    assert set(expected) == set(retired)
    assert set(expected.values()) <= ids
    assert {"keep-workspace-cas-receipt", "old-recipe-v3-pin-compat"} <= ids  # KEEP rows


def _fake_fe(tmp_path, *, eager=False, drop=None):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    names = {"index-AAA.js": b"console.log(1)" + (b';import"./VegaLiteChartAdapter-X.js"' if eager else b""),
             "evidence-AAA.js": b"x", "VegaLiteChartAdapter-X.js": b"vega" * 100, "EChartsAdapter-X.js": b"ec" * 100,
             "PluginWidgetHost-X.js": b"ph" * 100, "agora-X.js": b"ag" * 100}
    names.pop(drop, None)
    for n, b in names.items():
        (dist / "assets" / n).write_bytes(b)
    (dist / "index.html").write_text('<script src="/assets/index-AAA.js"></script>')
    return dist


GATE_OK = ("| Chunk | File | Gzip | Budget | Pass |\n|---|---|---:|---:|---|\n"
           "| Initial management entry | index-AAA.js | 419360 | 819200 | true |\n"
           "| Evidence route chunk | evidence-AAA.js | 47904 | 153600 | true |\n")


def _run_budget(monkeypatch, tmp_path, *, gate=GATE_OK, rc=0, **kw):
    import subprocess
    monkeypatch.setattr(runner, "_fe_production_build", lambda repo, timeout: _fake_fe(tmp_path, **kw))
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, rc, gate, ""))
    check = {"type": "fe_build_budget", "chunks": {"vega_lite_adapter": "^VegaLiteChartAdapter-.*\\.js$",
                                                   "agora_route": "^agora-.*\\.js$"}}
    return runner._fe_build_budget(tmp_path, check)


def test_build_budget_reports_measured_lazy_chunks(monkeypatch, tmp_path):
    out = _run_budget(monkeypatch, tmp_path)
    assert "419360B gzip" in out and "vega_lite_adapter=VegaLiteChartAdapter-X.js" in out and "(lazy)" in out


@pytest.mark.parametrize("kw,msg", [({"eager": True}, "eagerly loaded"), ({"drop": "VegaLiteChartAdapter-X.js"}, "not emitted"),
                                    ({"rc": 1}, "gate failed"), ({"gate": GATE_OK.replace("| true |\n|", "| false |\n|", 1).replace("153600 | true", "153600 | false")}, "gate failed"),
                                    ({"gate": ""}, "gate failed")])
def test_build_budget_fails_closed(monkeypatch, tmp_path, kw, msg):
    with pytest.raises(runner.ProofError, match=msg):
        _run_budget(monkeypatch, tmp_path, **kw)


def test_build_budget_without_public_build_config_fails_closed(monkeypatch, tmp_path):
    runner._FE_BUILD_CACHE.clear()
    for name in ("VITE_GCP_IDENTITY_API_KEY", "VITE_GCP_IDENTITY_PROJECT_ID", "VITE_GCP_IDENTITY_AUTH_DOMAIN"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(runner.ProofError, match="public FE build config missing"):
        runner._fe_production_build(tmp_path, 5)


def test_plugin_manifest_parity_fails_when_the_build_lacks_a_manifest(monkeypatch, tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "x"], check=True)
    ctx = make_ctx(FakeBff())
    ctx.fe_repo = tmp_path
    ctx.expected_fe_sha = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(runner, "_fe_production_build", lambda repo, timeout: _fake_fe(tmp_path))
    with pytest.raises(runner.ProofError, match="plugin manifest parity"):  # no scripts/ in this checkout -> never passes
        runner.run_source_check(ctx, {"type": "fe_plugin_manifest_parity", "repo": "fe"})


def test_browser_check_records_a_leak_as_failure():
    ledger = runner.Ledger()
    ctx = make_ctx(FakeBff(), {"browser_checks": [{"id": "ui", "keys": ["product_boundaries.negative_controls.no_internal_identity_leak_ui"], "path": "/"}]})
    runner.run_browser_checks(ctx, ledger, probe=lambda url, steps: ["internal token 'openclaw' present"])
    assert ledger.proven("product_boundaries.negative_controls.no_internal_identity_leak_ui") is False


def _fake_playwright(monkeypatch, *, goto_error):
    """Install a fake ``playwright.sync_api`` whose page.goto raises a playwright-style Error (a plain Exception)."""
    import sys
    import types

    class PwError(Exception):
        pass

    closed = []

    class Page:
        def on(self, *a):
            pass

        def goto(self, *a, **k):
            if goto_error:
                raise PwError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://fe.dev.example/\nCall log: ...")

    class Browser:
        def new_page(self):
            return Page()

        def close(self):
            closed.append(True)

    class Pw:
        chromium = types.SimpleNamespace(launch=lambda: Browser())

    class Ctx:
        def __enter__(self):
            return Pw()

        def __exit__(self, *a):
            return False

    mod = types.ModuleType("playwright.sync_api")
    mod.Error, mod.sync_playwright = PwError, lambda: Ctx()
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", mod)
    return closed


def test_playwright_page_probe_converts_playwright_errors_to_proof_error_and_closes_browser(monkeypatch):
    closed = _fake_playwright(monkeypatch, goto_error=True)
    with pytest.raises(runner.ProofError, match="ERR_NAME_NOT_RESOLVED"):
        runner.playwright_page_probe("https://fe.dev.example/", {})
    assert closed == [True]


def test_playwright_browser_check_converts_playwright_errors_to_proof_error_and_closes_browser(monkeypatch):
    closed = _fake_playwright(monkeypatch, goto_error=True)
    with pytest.raises(runner.ProofError):
        runner.playwright_browser_check("https://fe.dev.example/")
    assert closed == [True]


def test_run_browser_checks_fails_closed_when_probe_raises_proof_error_from_playwright():
    key = "vega_lite.checks.adapter"
    ctx = make_ctx(None, {"browser_checks": [{"id": "p", "keys": [key], "path": "/agora"}]})
    ctx.browser = lambda url: []

    def probe(url, steps):
        raise runner.ProofError("playwright probe failed: ERR_NAME_NOT_RESOLVED")

    ledger = runner.Ledger()
    runner.run_browser_checks(ctx, ledger, probe=probe)
    assert not ledger.proven(key)
    assert any("ERR_NAME_NOT_RESOLVED" in o.detail for o in ledger.outcomes[key])


# --------------------------------------------------------------------------- plugin-manifest.json identity

PLUGIN_MANIFEST_URL = f"{FE_URL}/plugin-manifest.json"


def _release_evidence():
    path = EVIDENCE_DIR.parent / "BE-PLUGIN-120-REGISTRY-RELEASE-20261221" / "evidence.json"
    return json.loads(path.read_bytes())


def _release_docs(fe_sha=FE, be_sha=BE):
    """Simulate the observed side independently of both workflow inputs."""
    proof = _release_evidence()
    return _deployment_docs(fe_sha, be_sha, proof["registry"], proof["frontend"]["plugin_manifest"])


def _deployment_docs(fe_sha, be_sha, release, build):
    return {
        f"{FE_URL}/deployment.json": {"frontendSha": fe_sha, "bffCommit": be_sha, "deploymentState": "deployed"},
        f"{BFF_URL}/bff/version": {"source_commit_sha": be_sha, "registry_release": release["registry_version"],
                                   "registry_release_sha256": release["sha256"]},
        PLUGIN_MANIFEST_URL: build,
    }


def test_v5_fixture_matches_the_complete_plugin_120_build():
    """Exercise preflight with the unmodified workflow inputs and the reviewed #1247 build."""
    from agora import widget_registry

    workflow = _proof_workflow()
    for var, name in (("PROOF_FIXTURES", "fixtures.json"), ("PROOF_STATIC_EVIDENCE", "static-evidence.json")):
        assert f"{var}: {(EVIDENCE_DIR / name).relative_to(runner.REPO_ROOT)}" in workflow
    fx, static = _load("fixtures.json"), _load("static-evidence.json")
    ctx = make_ctx(ContractBff(), fx, static["expected_identity"])
    docs = _release_docs()
    observed, problems = runner.check_identity(ctx, docs.__getitem__)
    assert problems == []
    build = docs[PLUGIN_MANIFEST_URL]
    runner.check_plugin_fixture(ctx, observed, build)

    graph = build["artifacts"][2]
    frontend = _release_evidence()["frontend"]
    entries, _ = widget_registry.resolve_registry_pin("widget_registry.v5", observed["registry_release_sha256"])
    desc = entries["candidate_funnel"]["plugin"]
    assert desc["source_digest"] == graph["source_digest"] == frontend["source_digest"]
    assert desc["artifact_digest"] == compute_artifact_digest(graph) == frontend["artifact_digest"]
    assert desc["artifact_digest"] != desc["source_digest"]
    assert desc["host_api_version"] == graph["host_api_version"] == build["host_api_version"] == "1.0.0"
    widget = fx["plugin_widget_payload"]
    assert widget["plugin"] == {**static["expected_identity"]["plugin_artifacts"][2],
                                "host_api_version": "1.0.0", "config": {}}
    assert widget["dependencyPins"]["plugin"] == {k: desc[k] for k in (
        "plugin_id", "plugin_version", "artifact_digest", "host_api_version")}


def test_committed_identity_matches_registry_and_complete_push_build():
    proof = _release_evidence()
    static = _load("static-evidence.json")
    release = proof["registry"]
    index = runner.REPO_ROOT / "services/control-plane/specs/agora/widget_registry.release.json"
    assert release in json.loads(index.read_bytes())["releases"]
    assert release["state"] == "active" and release["registry_version"] == "widget_registry.v5"
    data = index.with_name(release["file"]).read_bytes()
    assert release["sha256"] == "sha256:" + hashlib.sha256(data).hexdigest()

    # The Vite emitter uses two-space JSON with a final newline for the build
    # document. Each graph inside it uses WP7 canonical bytes for its own digest.
    manifest = proof["frontend"]["plugin_manifest"]
    emitted = (json.dumps(manifest, indent=2) + "\n").encode()
    assert hashlib.sha256(emitted).hexdigest() == proof["frontend"]["build_manifest_sha256"]
    assert static["expected_identity"] == {
        "registry_release": release["registry_version"],
        "plugin_artifacts": verifier.parse_plugin_manifest(manifest),
    }
    assert [(a["plugin_id"], a["plugin_version"]) for a in manifest["artifacts"]] == [
        ("candidate-funnel-bars", "1.0.0"), ("candidate-funnel-bars", "1.1.0"), ("candidate-funnel-bars", "1.2.0")]


@pytest.mark.parametrize("change", [
    "match", "undeclared", "frontend", "backend", "registry", "missing", "extra",
    "version", "swapped_files", "source_pin", "entry_pin", "abi", "source_fixture", "wrong_version", "checksum",
])
def test_committed_identity_before_login(change):
    """Stop the matching case at the first fake login and all mismatches before it."""
    fx, static = _load("fixtures.json"), _load("static-evidence.json")
    bff = FakeBff(break_login=True)
    ctx = make_ctx(bff, fx)
    docs = _release_docs()
    deployment = docs[f"{FE_URL}/deployment.json"]
    version = docs[f"{BFF_URL}/bff/version"]
    manifest = docs[PLUGIN_MANIFEST_URL]
    artifacts = manifest["artifacts"]
    widget = fx["plugin_widget_payload"]
    if change == "undeclared":
        del static["expected_identity"]
    elif change == "frontend":
        deployment["frontendSha"] = "d" * 40
    elif change == "backend":
        deployment["bffCommit"] = version["source_commit_sha"] = "d" * 40
    elif change == "registry":
        version["registry_release"] = "widget_registry.v4"
    elif change == "missing":
        artifacts.pop()
    elif change == "extra":
        artifacts.append({**artifacts[2], "plugin_version": "1.3.0"})
    elif change == "version":
        artifacts[2]["plugin_version"] = "1.2.1"
    elif change == "swapped_files":
        first, second = artifacts[1]["files"][0], artifacts[2]["files"][0]
        first["sha256"], second["sha256"] = second["sha256"], first["sha256"]
    elif change in ("source_pin", "entry_pin"):
        pin = artifacts[2]["source_digest"] if change == "source_pin" else "sha256:" + artifacts[2]["files"][0]["sha256"]
        static["expected_identity"]["plugin_artifacts"][2]["artifact_digest"] = pin
    elif change == "abi":
        manifest["host_api_version"] = "2.0.0"
    elif change == "source_fixture":
        widget["plugin"]["artifact_digest"] = widget["dependencyPins"]["plugin"]["artifact_digest"] = artifacts[2]["source_digest"]
    elif change == "wrong_version":
        widget["plugin"]["plugin_version"] = widget["dependencyPins"]["plugin"]["plugin_version"] = "1.1.0"
    elif change == "checksum":
        version["registry_release_sha256"] = "sha256:" + "0" * 64

    evidence, report = runner.execute(ctx, fetch=docs.__getitem__, raw=raw, static=static, creds=CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert bff.calls == ([("POST", "/bff/auth/dev-login")] if change == "match" else [])
    assert report["overall_status"] == "failed"
    identity = evidence["areas"]["delivery_truth"]["checks"]["complete"]
    fixture_errors = {"abi": "build ABI", "source_fixture": "PLUGIN_DIGEST_MISMATCH",
                      "wrong_version": "PLUGIN_DIGEST_MISMATCH", "checksum": "registry_release_sha256"}
    if change in fixture_errors:
        assert identity["passed"] is True
        assert fixture_errors[change] in report["problems"][0]
        assert evidence["areas"]["library_experience"]["journeys"]["journey_5"] is False
        assert evidence["areas"]["plugin_runtime"]["cases"]["pinned_artifacts"] is False
    elif change == "match":
        assert identity["passed"] is True
    else:
        assert identity is False


def test_historical_v4_source_pin_still_fails_before_login():
    from agora import widget_registry

    path = EVIDENCE_DIR.parent / "AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208-DEV" / "evidence.json"
    proof = json.loads(path.read_bytes())
    release, build = proof["registry"]["release"], proof["build"]["plugin_manifest"]
    version, checksum = release["registry_version"], release["sha256"]
    entries, _ = widget_registry.resolve_registry_pin(version, checksum)
    desc = entries["candidate_funnel"]["plugin"]
    pin = {k: desc[k] for k in ("plugin_id", "plugin_version", "artifact_digest", "host_api_version")}
    widget = {"widgetType": "candidate_funnel", "renderMode": "plugin", "plugin": {**pin, "config": {}},
              "registryVersion": version, "registryChecksum": checksum,
              "dependencyPins": {"registry": {"version": version, "checksum": checksum}, "plugin": pin}}
    emitted = (json.dumps(build, indent=2) + "\n").encode()
    assert hashlib.sha256(emitted).hexdigest() == proof["build"]["manifest_sha256"]
    rows = verifier.parse_plugin_manifest(build)
    assert [r["plugin_version"] for r in rows] == ["1.0.0", "1.1.0"]
    bff = FakeBff(break_login=True)
    ctx = make_ctx(bff, {"plugin_widget_payload": widget})
    ctx.expected_fe_sha, ctx.expected_bff_sha = proof["frontend_sha"], proof["backend_sha"]
    docs = _deployment_docs(ctx.expected_fe_sha, ctx.expected_bff_sha, release, build)
    static = {"expected_identity": {"registry_release": version, "plugin_artifacts": rows}}
    evidence, report = runner.execute(ctx, fetch=docs.__getitem__, raw=raw, static=static, creds=CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=ctx.expected_bff_sha, ancestry=anc)
    assert bff.calls == []
    assert report["overall_status"] == "failed"
    assert evidence["areas"]["delivery_truth"]["checks"]["complete"]["passed"] is True
    detail = report["problems"][0]
    assert "widget_registry.v4 candidate-funnel-bars@1.1.0" in detail
    assert "source_digest " + build["artifacts"][1]["source_digest"] in detail
    assert "whole-graph artifact_digest " + rows[1]["artifact_digest"] in detail
    assert detail in evidence["areas"]["plugin_runtime"]["evidence_refs"]
    assert evidence["areas"]["library_experience"]["journeys"]["journey_5"] is False
    assert evidence["exact_pair"]["plugin_artifacts"] == rows
    assert evidence["observed_identity"]["identity_conflicts"] == []


@pytest.mark.parametrize("change,reason", [
    ("no_registry", "active Registry release"), ("checksum", "REGISTRY_CHECKSUM_MISMATCH"),
    ("served_checksum", "registry_release_sha256"), ("registry_pin", "dependencyPins.registry"),
    ("no_widget", "plugin and dependencyPins"), ("no_dependency", "dependencyPins.plugin"),
    ("alias", "conflicting dependency_pins"), ("no_entry", "active plugin widget"),
    ("plugin_id", "plugin.plugin_id"), ("plugin_version", "plugin.plugin_version"),
    ("host_api_version", "plugin.host_api_version"), ("entry_digest", "PLUGIN_DIGEST_MISMATCH"),
    ("build_abi", "build ABI"), ("missing_graph", "found 0"), ("duplicate_graph", "found 2"),
    ("inline_substitution", "plugin-manifest.json"),
    *[(f"dependency_{k}", "dependencyPins.plugin")
      for k in ("plugin_id", "plugin_version", "host_api_version", "artifact_digest")],
])
def test_plugin_fixture_stops_before_login(full_fx, change, reason):
    from agora import widget_registry

    widget = full_fx["plugin_widget_payload"]
    pins = widget["dependencyPins"]
    build = DOCS[PLUGIN_MANIFEST_URL]
    inventory = EXPECTED_IDENTITY["plugin_artifacts"]
    if change == "no_registry":
        Path(widget_registry._RELEASE_MANIFEST_PATH).write_text('{"releases":[]}')
    elif change == "checksum":
        widget["registryChecksum"] = pins["registry"]["checksum"] = "sha256:" + "0" * 64
    elif change == "served_checksum":
        DOCS[f"{BFF_URL}/bff/version"]["registry_release_sha256"] = "sha256:" + "0" * 64
    elif change == "registry_pin":
        pins["registry"]["version"] = "widget_registry.v4"
    elif change == "no_widget":
        del full_fx["plugin_widget_payload"]
    elif change == "no_dependency":
        del pins["plugin"]
    elif change.startswith("dependency_"):
        pins["plugin"][change.removeprefix("dependency_")] = "other"
    elif change == "alias":
        widget["dependency_pins"] = {"plugin": {}}
    elif change == "no_entry":
        widget["widgetType"] = "unknown"
    elif change == "entry_digest":
        digest = "sha256:" + build["artifacts"][2]["files"][0]["sha256"]
        widget["plugin"]["artifact_digest"] = pins["plugin"]["artifact_digest"] = digest
    elif change == "build_abi":
        build["host_api_version"] = "2.0.0"
    elif change == "missing_graph":
        inventory.pop()
        build["artifacts"].pop()
    elif change == "duplicate_graph":
        inventory.append(inventory[2])
        build["artifacts"].append(build["artifacts"][2])
    elif change == "inline_substitution":
        DOCS[f"{FE_URL}/deployment.json"]["pluginArtifacts"] = inventory
        build["artifacts"][2]["files"][0]["sha256"] = "1" * 64
    else:
        widget["plugin"][change] = pins["plugin"][change] = "1.2.1"

    bff = ContractBff()
    (evidence, report), _ = run_execute(bff, full_fx)
    assert bff.calls == []
    assert report["overall_status"] == "failed"
    assert reason in report["problems"][0]
    assert evidence["areas"]["plugin_runtime"]["cases"]["pinned_artifacts"] is False
    assert evidence["areas"]["library_experience"]["journeys"]["journey_5"] is False
    assert evidence["exact_pair"]["plugin_artifacts"] == inventory
    assert evidence["observed_identity"]["plugin_artifacts"] == inventory


def _build_manifest():
    """Shape of the deployed FE's plugin_build_manifest.v2 (two versions of one plugin)."""
    def artifact(version, digest):
        entry = f"assets/candidateFunnelBars.{version}-abc.js"
        return {"manifest_version": "1.0", "plugin_id": "candidate-funnel-bars", "plugin_version": version,
                "host_api_version": "1.0.0", "source_digest": "sha256:" + "9" * 64,
                "build_recipe_digest": "sha256:" + "8" * 64, "entry": entry,
                "files": [{"path": entry, "kind": "js", "bytes": 1365, "sha256": digest}]}
    return {"manifest_version": "plugin_build_manifest.v2", "catalog_version": "widget_plugin_catalog.v1",
            "host_api_version": "1.0.0", "artifacts": [artifact("1.0.0", "d" * 64), artifact("1.1.0", "e" * 64)]}


def _rows(manifest):
    return [{"plugin_id": a["plugin_id"], "plugin_version": a["plugin_version"],
             "artifact_digest": compute_artifact_digest(a)} for a in manifest["artifacts"]]


BUILD_EXPECTED = {"registry_release": "reg-1", "plugin_artifacts": _rows(_build_manifest())}


def _docs_without_inline_plugins(plugin_manifest=None):
    deployment = {k: v for k, v in DOCS[f"{FE_URL}/deployment.json"].items() if k != "pluginArtifacts"}
    docs = {**DOCS, f"{FE_URL}/deployment.json": deployment}
    if plugin_manifest is not None:
        docs[PLUGIN_MANIFEST_URL] = plugin_manifest
    return docs


def _fetch_from(docs):
    def get(url):
        if url not in docs:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        if isinstance(docs[url], Exception):
            raise docs[url]
        return docs[url]
    return get


def test_identity_reads_canonical_digests_from_plugin_build_manifest():
    observed, problems = runner.check_identity(make_ctx(FakeBff(), expected=BUILD_EXPECTED),
                                               _fetch_from(_docs_without_inline_plugins(_build_manifest())))
    assert problems == []
    assert observed["plugin_artifacts"] == BUILD_EXPECTED["plugin_artifacts"]
    assert all(row["artifact_digest"].startswith("sha256:") for row in observed["plugin_artifacts"])


@pytest.mark.parametrize("empty", [None, []])
def test_identity_falls_back_when_inline_plugin_list_is_empty(empty):
    docs = _docs_without_inline_plugins(_build_manifest())
    docs[f"{BFF_URL}/bff/version"] = {**docs[f"{BFF_URL}/bff/version"], "plugin_artifacts": empty}
    observed, problems = runner.check_identity(make_ctx(FakeBff(), expected=BUILD_EXPECTED), _fetch_from(docs))
    assert problems == [] and len(observed["plugin_artifacts"]) == 2


def test_identity_prefers_inline_plugin_artifacts_without_fetching_build_manifest():
    observed, problems = runner.check_identity(make_ctx(FakeBff()), _fetch_from(DOCS))  # no manifest URL served
    assert problems == []
    assert observed["plugin_artifacts"] == [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]


def _mutated(mutate):
    manifest = _build_manifest()
    mutate(manifest)
    return manifest


@pytest.mark.parametrize("served", [
    None,  # 404
    OSError("connection reset"),
    urllib.error.URLError("unreachable"),
    json.JSONDecodeError("Expecting value", "<html>", 0),
    [],
    {},
    _mutated(lambda m: m.update(manifest_version="plugin_build_manifest.v1")),
    _mutated(lambda m: m.update(artifacts=[])),
    _mutated(lambda m: m.update(artifacts={"a": 1})),
    _mutated(lambda m: m["artifacts"].append("junk")),
    _mutated(lambda m: m["artifacts"][1].pop("plugin_id")),
    _mutated(lambda m: m["artifacts"][1].update(plugin_id="  ")),
    _mutated(lambda m: m["artifacts"][1].update(plugin_id=7)),
    _mutated(lambda m: m["artifacts"][1].pop("files")),
    _mutated(lambda m: m["artifacts"][1].update(files=[])),
    _mutated(lambda m: m["artifacts"][1].update(files=["x"])),
    _mutated(lambda m: m["artifacts"][1]["files"][0].pop("sha256")),
    _mutated(lambda m: m["artifacts"][1]["files"][0].update(sha256="e" * 63)),
    _mutated(lambda m: m["artifacts"][1]["files"][0].update(sha256="E" * 64)),
    _mutated(lambda m: m["artifacts"][1]["files"][0].update(sha256="sha384-" + "e" * 64)),
    _mutated(lambda m: m["artifacts"][1]["files"][0].update(sha256="sha256:" + "e" * 64)),
    _mutated(lambda m: m["artifacts"][1].pop("plugin_version")),
    _mutated(lambda m: m["artifacts"][1].pop("host_api_version")),
    _mutated(lambda m: m["artifacts"][1]["files"].append({"path": "a.css", "kind": "css", "bytes": 1, "sha256": "f" * 64})),
])
def test_missing_or_malformed_plugin_manifest_fails_closed_before_login(served):
    docs = _docs_without_inline_plugins(served)
    observed, problems = runner.check_identity(make_ctx(FakeBff()), _fetch_from(docs))
    assert observed["plugin_artifacts"] == []
    assert len(problems) == 1 and "/plugin-manifest.json rejected" in problems[0]
    bff = FakeBff()
    evidence, report = runner.execute(make_ctx(bff), fetch=_fetch_from(docs), raw=raw, static={}, creds=CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert report["overall_status"] == "failed"
    assert evidence["areas"]["delivery_truth"]["result"] == "failed"
    assert not [c for c in bff.calls if c[1] == "/bff/auth/dev-login"]


# --------------------------------------------------------------------------- --be-repo binding

def _main_bindings(monkeypatch, tmp_path, extra):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    seen = {}

    def fake_execute(ctx, **kwargs):
        seen.update(kwargs, be_repo=ctx.be_repo)
        return {"unproven_keys": []}, {"overall_status": "accepted", "problems": [], "delivery_states": {"accepted": "yes"}}

    def fake_make_ancestry(be_repo, fe_repo):
        seen["ancestry_repos"] = (be_repo, fe_repo)
        return anc

    monkeypatch.setattr(runner, "execute", fake_execute)
    monkeypatch.setattr(runner.verifier, "make_git_ancestry", fake_make_ancestry)
    argv = ["--bff-base-url", BFF_URL, "--fe-base-url", FE_URL, "--expected-bff-sha", BE,
            "--expected-fe-sha", FE, "--output", str(tmp_path / "e.json"), *extra]
    assert runner.main(argv, transport=FakeBff(), shell=lambda c: (0, ""), browser=lambda u: []) == 0
    return seen


def test_be_repo_binds_context_storage_manifest_head_and_ancestry(tmp_path, monkeypatch):
    be, head = _git_repo(tmp_path, "be-deployed", {"docs/operations/storage-manifest.json": "{}"})
    seen = _main_bindings(monkeypatch, tmp_path, ["--be-repo", str(be), "--fe-repo", str(tmp_path / "fe")])
    assert seen["be_repo"] == be
    assert seen["manifest_path"] == be / "docs" / "operations" / "storage-manifest.json"
    assert seen["head_sha"] == head
    assert seen["ancestry_repos"] == (be, tmp_path / "fe")


def test_be_repo_defaults_to_runner_checkout(tmp_path, monkeypatch):
    seen = _main_bindings(monkeypatch, tmp_path, [])
    assert seen["be_repo"] == runner.REPO_ROOT
    assert seen["manifest_path"] == verifier.STORAGE_MANIFEST
    assert seen["ancestry_repos"][0] == runner.REPO_ROOT


def test_be_repo_that_is_not_a_checkout_records_no_head(tmp_path, monkeypatch):
    seen = _main_bindings(monkeypatch, tmp_path, ["--be-repo", str(tmp_path / "missing")])
    assert seen["head_sha"] == "0" * 40


def test_workflow_runs_dev_runner_against_exact_backend_checkout():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text()
    runner_step = wf[wf.index("Checkout dispatched proof runner"):wf.index("Checkout deployed backend revision")]
    be_step = wf[wf.index("Checkout deployed backend revision"):wf.index("Checkout deployed execute-plans revision")]
    assert "ref: ${{ github.sha }}" in runner_step and "path:" not in runner_step
    assert "ref: ${{ inputs.expected_bff_sha }}" in be_step and "path: .be-repo" in be_step
    for step in (runner_step, be_step):
        assert "fetch-depth: 0" in step and "persist-credentials: false" in step
    assert '[[ "$(git -C .be-repo rev-parse HEAD)" == "${EXPECTED_BFF_SHA}" ]]' in wf
    assert 'git merge-base --is-ancestor "${EXPECTED_BFF_SHA}" HEAD' in wf
    assert '--be-repo "${GITHUB_WORKSPACE}/.be-repo"' in wf


def test_workflow_installs_fe_node_playwright_browsers_on_node_22():
    wf = (Path(__file__).resolve().parent.parent / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text()
    node = wf.index("uses: actions/setup-node@v4")
    install = wf.index("- name: Install execute-plans test dependencies")
    assert node < install
    assert "node-version: '22'" in wf[node:install]
    step = wf[install:wf.index("- name: Require the dispatched revision")]
    assert ("(cd .fe-repo && npm ci --ignore-scripts --no-audit --no-fund && "
            "npx --no-install playwright install chromium chromium-headless-shell)") in step


@pytest.mark.parametrize("key,table,user_column", [
    ("mutations_per_user_per_day", "library_audit_events", "actor_user_id"),
    ("payload_writes_per_user_per_day", "library_audit_events", "actor_user_id"),
    ("idempotency_records_per_user_per_day", "trading_room_idempotency", "user_id"),
    ("audit_records_per_user_per_day", "library_audit_events", "actor_user_id"),
])
def test_per_day_writer_budget_sql_aggregates_per_utc_calendar_day(key, table, user_column):
    sql = _load("fixtures.json")["writer_budget_sql"][key]
    assert sql.startswith("select coalesce(max(v),0) from (select count(*) from agora." + table + " where ")
    assert "created_at >= now() - interval '24 hours'" in sql  # bounded window
    assert sql.endswith(f"group by tenant_id, {user_column}, ((created_at at time zone 'UTC')::date)) t(v)")


def test_per_day_writer_budget_sql_covers_every_per_day_ceiling():
    per_day = {k for k in verifier.WRITER_CEILINGS if k.endswith("_per_user_per_day")}
    assert len(per_day) == 4
    sqls = _load("fixtures.json")["writer_budget_sql"]
    assert all("(created_at at time zone 'UTC')::date" in sqls[k] for k in per_day)
    assert verifier.WRITER_CEILINGS["payload_writes_per_user_per_day"] == 20


def _proof_workflow():
    return (Path(__file__).resolve().parent.parent / ".github/workflows/agora-viz-v23-hosted-proof.yml").read_text()


def test_workflow_declares_optional_swap_operator_peer_input_defaulting_off():
    wf = _proof_workflow()
    inputs = wf[wf.index("workflow_dispatch:"):wf.index("\npermissions:")]
    block = inputs[inputs.index("      swap_operator_peer:"):]
    for line in ("required: false", "default: false", "type: boolean"):
        assert line in block
    proof_step = wf[wf.index("id: proof"):wf.index("Upload redacted")]
    assert "SWAP_OPERATOR_PEER: ${{ inputs.swap_operator_peer }}" in proof_step
    # The swap must take effect before the runner is launched.
    assert proof_step.index('"${SWAP_OPERATOR_PEER}" == "true"') < proof_step.index("run_with_dev_environment_lease.sh")


@pytest.mark.parametrize("flag,swapped", [("true", True), ("false", False), ("", False)])
def test_workflow_swap_operator_peer_exchanges_only_operator_and_peer_credentials(flag, swapped):
    wf = _proof_workflow()
    proof_step = wf[wf.index("id: proof"):wf.index("Upload redacted")]
    start = proof_step.index('          if [[ "${SWAP_OPERATOR_PEER}" == "true" ]]; then')
    end = proof_step.index("\n          fi\n", start) + len("\n          fi\n")
    names = [f"AGORA_HOSTED_{role}_CLIENT_{part}" for role in ("OPERATOR", "PEER", "VIEWER", "ADMIN")
             for part in ("ID", "SECRET")]
    env = {name: f"value-of-{name}" for name in names}
    env.update(PATH=os.environ["PATH"], SWAP_OPERATOR_PEER=flag)
    # Read the values from a child process: that is how the runner receives them.
    script = textwrap.dedent(proof_step[start:end]) + "env -0\n"
    out = subprocess.run(["bash", "--noprofile", "--norc", "-euo", "pipefail", "-c", script],
                         env=env, capture_output=True, text=True, check=True).stdout
    seen = dict(item.split("=", 1) for item in out.split("\0") if item)
    exchange = {"OPERATOR": "PEER", "PEER": "OPERATOR"} if swapped else {}
    for name in names:
        role = name.split("_")[2]
        assert seen[name] == env[name.replace(f"_{role}_", f"_{exchange.get(role, role)}_")], name
    assert "operator_secret" not in seen and "operator_id" not in seen



@pytest.mark.parametrize("expected", [
    {"registry_release": "reg-other", "plugin_artifacts": EXPECTED_IDENTITY["plugin_artifacts"]},
    {"registry_release": "reg-1", "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "d" * 64}]},
    {"registry_release": "reg-1", "plugin_artifacts": [{"plugin_id": "p2", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]},
    {"registry_release": None, "plugin_artifacts": []},
])
def test_served_registry_or_plugin_identity_must_match_declared_expectation_before_login(expected):
    bff = FakeBff()
    evidence, report = runner.execute(make_ctx(bff, expected=expected), fetch=fetch, raw=raw, static={}, creds=CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert report["overall_status"] == "failed"
    assert not [c for c in bff.calls if c[1] == "/bff/auth/dev-login"]
    assert evidence["areas"]["delivery_truth"]["result"] == "failed"


def test_evidence_exact_pair_is_the_expectation_not_the_served_facts():
    docs = {**DOCS, f"{FE_URL}/deployment.json": {**DOCS[f"{FE_URL}/deployment.json"], "registryRelease": "reg-served"}}
    evidence, report = runner.execute(make_ctx(FakeBff()), fetch=_fetch_from(docs), raw=raw, static={}, creds=CREDS,
                                      manifest_path=verifier.STORAGE_MANIFEST, head_sha=BE, ancestry=anc)
    assert evidence["exact_pair"]["registry_release"] == "reg-1" and report["overall_status"] == "failed"


def test_verifier_cli_path_reads_plugin_manifest_when_no_inline_plugins():
    """Same shared read as the runner: observe_deployment itself consumes /plugin-manifest.json."""
    docs = _docs_without_inline_plugins(_build_manifest())
    observed = verifier.observe_deployment(FE_URL, BFF_URL, _fetch_from(docs))
    assert observed["plugin_artifacts"] == runner.check_identity(make_ctx(FakeBff(), expected=BUILD_EXPECTED), _fetch_from(docs))[0]["plugin_artifacts"]
    assert len(observed["plugin_artifacts"]) == 2 and observed["identity_conflicts"] == []


def test_observed_provenance_is_preserved_and_not_backfilled_into_expectation():
    docs = {**DOCS, f"{FE_URL}/deployment.json": {**DOCS[f"{FE_URL}/deployment.json"], "pairId": "pair-7", "deploymentProfile": "dev"}}
    observed, problems = runner.check_identity(make_ctx(FakeBff()), _fetch_from(docs))
    assert problems == [] and observed["pair_id"] == "pair-7" and observed["profile"] == "dev"
    ledger = runner.Ledger()
    ev = runner.build_evidence(ledger, observed, static={}, writer_budget={}, manifest_path=verifier.STORAGE_MANIFEST,
                               head_sha="0" * 40, expected=EXP_PAIR)
    assert ev["observed_identity"]["pair_id"] == "pair-7" and ev["observed_identity"]["registry_release"] == observed["registry_release"]
    assert "pair_id" not in ev["exact_pair"]


def _green_probes(monkeypatch):
    """Every non-identity probe passes, so only the identity reads decide the verdict."""
    def green(ctx, ledger, *_):
        for key in runner.all_keys():
            if key != "delivery_truth.checks.complete":
                ledger.record([key], True, "green")
    monkeypatch.setattr(runner, "run_source_checks", green)
    for name in ("resolve_auto_fixtures", "check_library", "check_concurrent_tenants", "check_plugin_status_lease",
                 "check_postgres", "run_fixture_probes", "run_pg_checks", "run_browser_checks", "cleanup"):
        monkeypatch.setattr(runner, name, lambda *_: None)
    monkeypatch.setattr(runner, "run_writer_budget", lambda ctx, ledger: {
        "hosted_active_users": 3, "measured": {k: 0 for k in verifier.WRITER_CEILINGS}})


def _run_main(tmp_path, monkeypatch, *, read=None, change=None, docs=DOCS, expected=EXPECTED_IDENTITY):
    """``runner.main`` where only the ``read``-th /deployment.json + /bff/version pair is altered by ``change``."""
    for k, val in SECRETS.items():
        monkeypatch.setenv(k, val)
    _green_probes(monkeypatch)
    static = tmp_path / "static.json"
    static.write_text(json.dumps({
        "expected_identity": expected, "strategy_lenses": ["trend", "mean_reversion"],
        "merged": {"pull_requests": [{"merged": True, "merge_commit": "e" * 40}]},
        "retirement_ledger": {
            **{row: {"disposition": "RETIRED_IN_SOURCE", "evidence_commit": "e" * 40, "owner_task": "T",
                     "caller_trace": ["x"], "remaining_active_writers": 0} for row in verifier.RETIREMENT_ROWS},
            **{row: {"disposition": "KEEP"} for row in verifier.KEEP_ROWS}}}))
    reads: dict[str, int] = {}

    def drifting(url):
        reads[url] = reads.get(url, 0) + 1
        doc = json.loads(json.dumps(docs[url]))
        if reads[url] == read:
            change(url, doc)
        return doc

    out = tmp_path / "evidence.json"
    rc = runner.main(["--bff-base-url", BFF_URL, "--fe-base-url", FE_URL, "--expected-bff-sha", BE,
                      "--expected-fe-sha", FE, "--static-evidence", str(static), "--output", str(out)],
                     transport=FakeBff(), fetch=drifting, raw=raw, shell=None, browser=lambda u: [], ancestry=anc)
    return rc, json.loads(out.read_text(encoding="utf-8"))


def _fe(**fields):
    return lambda url, doc: doc.update(fields) if url.endswith("deployment.json") else None


def _both_bff(url, doc):
    doc.update({"bffCommit" if url.endswith("deployment.json") else "source_commit_sha": "9" * 40})


DRIFTS = {
    "fe_sha": _fe(frontendSha="7" * 40), "registry": _fe(registryRelease="other"),
    "plugin": _fe(pluginArtifacts=[{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "d" * 64}]),
    "bff_sha": _both_bff, "pair_id": _fe(pairId="other"), "profile": _fe(profile="other"),
    "bff_pair_id": lambda url, doc: None if url.endswith("deployment.json") else doc.update(pair_id="other"),
    "bff_profile": lambda url, doc: None if url.endswith("deployment.json") else doc.update(profile="other"),
}


def test_main_stable_reads_pass(tmp_path, monkeypatch):
    rc, evidence = _run_main(tmp_path, monkeypatch)
    assert rc == 0, evidence
    assert evidence["observed_identity"]["drift"] is None


@pytest.mark.parametrize("read", [2, 3])
@pytest.mark.parametrize("kind", sorted(DRIFTS))
def test_main_fails_and_records_drift_on_repeat_reads(tmp_path, monkeypatch, read, kind):
    rc, evidence = _run_main(tmp_path, monkeypatch, read=read, change=DRIFTS[kind])
    assert rc == 1
    assert len(evidence["observed_identity"]["drift"]) == 1
    assert evidence["observed_identity"]["identity_conflicts"]
    assert evidence["areas"]["delivery_truth"]["checks"]["complete"] is False
    assert verifier.verify(evidence, evidence["observed_identity"], ancestry=anc)["delivery_states"]["accepted"] == "no"


_ROW = EXPECTED_IDENTITY["plugin_artifacts"][0]
ALIAS_DRIFTS = {
    "commit": _fe(commit="9" * 40), "frontend.commitSha": _fe(frontend={"commitSha": "9" * 40}),
    "bffSourceCommitSha": _fe(bffSourceCommitSha="9" * 40), "bff.sourceCommitSha": _fe(bff={"sourceCommitSha": "9" * 40}),
    "pluginId": _fe(pluginArtifacts=[{**_ROW, "pluginId": "other"}]),
    "artifactDigest": _fe(pluginArtifacts=[{**_ROW, "artifactDigest": "sha256:" + "d" * 64}]),
    "pluginVersion": _fe(pluginArtifacts=[{**_ROW, "pluginVersion": "2.0.0"}]),
}


@pytest.mark.parametrize("read", [1, 2, 3])
@pytest.mark.parametrize("kind", sorted(ALIAS_DRIFTS))
def test_main_conflicting_release_or_plugin_alias_fails_on_any_read(tmp_path, monkeypatch, read, kind):
    rc, evidence = _run_main(tmp_path, monkeypatch, read=read, change=ALIAS_DRIFTS[kind])
    assert rc == 1
    assert any("contradictory" in m for m in evidence["observed_identity"]["identity_conflicts"])
    assert verifier.verify(evidence, evidence["observed_identity"], ancestry=anc)["delivery_states"]["accepted"] == "no"


def test_main_agreeing_release_and_plugin_aliases_pass(tmp_path, monkeypatch):
    agreeing = _fe(commit=FE, frontend={"commitSha": FE}, bffSourceCommitSha=BE, bff={"sourceCommitSha": BE},
                   pluginArtifacts=[{**_ROW, "pluginId": _ROW["plugin_id"], "pluginVersion": _ROW["plugin_version"],
                                     "artifactDigest": _ROW["artifact_digest"]}])
    for read in (1, 2, 3):
        rc, evidence = _run_main(tmp_path, monkeypatch, read=read, change=agreeing)
        assert rc == 0, evidence["observed_identity"]


def _bff(**fields):
    return lambda url, doc: doc.update(fields) if url.endswith("/bff/version") else None


BFF_CLAIMS = {"commit": BE, "source_commit_known": True, "registry_release": "reg-1", "registry_release_sha256": "f" * 64}
BFF_FAILURES = {
    "commit": {"commit": "9" * 40}, "unknown_source": {"source_commit_known": False},
    "commit_null": {"commit": None}, "registry_digest_invalid": {"registry_release_sha256": "bad"},
    "registry_unreadable": {"registry_release": None, "registry_release_sha256": None},
    "registry_digest_missing": {"registry_release_sha256": None},
}


BOUND_BFF = {"baseUrl": BFF_URL, "sourceCommitSha": BE}
RELEASE_FAILURES = {
    "endpoint": {"bff": {**BOUND_BFF, "baseUrl": "https://other.example"}},
    "missing_endpoint": {"bff": {"sourceCommitSha": BE}},
    "unverified": {"bffCommitEvidence": False},
    "null_commit": {"bff": {**BOUND_BFF, "sourceCommitSha": None}},
    "missing_commit": {"bff": {"baseUrl": BFF_URL}},
}


def _bff_docs(*, deployment=None, **fields):
    url = f"{BFF_URL}/bff/version"
    fe = f"{FE_URL}/deployment.json"
    return {url: {**DOCS[url], **BFF_CLAIMS, **fields},
            fe: {**DOCS[fe], "deploymentState": "accepted", "bffCommitEvidence": True,
                 "bff": BOUND_BFF, **(deployment or {})}}


@pytest.mark.parametrize("read", [None, 1, 2, 3])
@pytest.mark.parametrize("kind", sorted(RELEASE_FAILURES))
def test_runner_rejects_invalid_release_binding(tmp_path, monkeypatch, read, kind):
    change = RELEASE_FAILURES[kind]
    docs = _bff_docs(deployment=change if read is None else None)
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=docs, read=read, change=_fe(**change))
    assert rc == 1
    assert evidence["observed_identity"]["identity_conflicts"]
    assert evidence["areas"]["delivery_truth"]["checks"]["complete"] is False


@pytest.mark.parametrize("read", [1, 2, 3])
@pytest.mark.parametrize("digest", ["a" * 64, None])
def test_runner_records_registry_checksum_drift_under_same_name(tmp_path, monkeypatch, read, digest):
    def change(url, doc):
        if url.endswith("/bff/version"):
            if digest is None:
                del doc["registry_release_sha256"]
            else:
                doc["registry_release_sha256"] = digest

    rc, evidence = _run_main(tmp_path, monkeypatch, docs=_bff_docs(), read=read, change=change)
    assert rc == 1
    record = evidence["observed_identity"]
    assert record["registry_release_sha256"] == (digest if read == 1 else "f" * 64)
    assert record["drift"][0]["registry_release_sha256"] == ("f" * 64 if read == 1 else digest)
    assert any("registry_release_sha256 changed" in msg for msg in record["identity_conflicts"])


@pytest.mark.parametrize("kind", [*RELEASE_FAILURES, "checksum_changed", "checksum_omitted", "checksum_unrecorded",
                                   "numeric_evidence"])
def test_verifier_rejects_release_or_checksum_drift_on_replay(tmp_path, monkeypatch, capsys, kind):
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=_bff_docs())
    assert rc == 0
    docs = _bff_docs(deployment=RELEASE_FAILURES.get(kind))
    version = docs[f"{BFF_URL}/bff/version"]
    if kind == "checksum_changed":
        version["registry_release_sha256"] = "a" * 64
    elif kind == "checksum_omitted":
        del version["registry_release_sha256"]
    elif kind == "checksum_unrecorded":
        del evidence["observed_identity"]["registry_release_sha256"]
    elif kind == "numeric_evidence":
        evidence["observed_identity"]["bff_commit_evidence"] = 1
    capsys.readouterr()
    assert _verifier_cli(tmp_path, evidence, docs) == 1
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "no"


@pytest.mark.parametrize("read", [None, 1, 2, 3])  # None: the contradiction persists across every read
@pytest.mark.parametrize("kind", sorted(BFF_FAILURES))
def test_runner_cli_rejects_a_failed_bff_claim(tmp_path, monkeypatch, read, kind):
    docs = _bff_docs(**BFF_FAILURES[kind]) if read is None else _bff_docs()
    rc, evidence = _run_main(tmp_path, monkeypatch, read=read, change=_bff(**BFF_FAILURES[kind]), docs=docs)
    assert rc == 1
    assert any("/bff/version" in m for m in evidence["observed_identity"]["identity_conflicts"])
    assert evidence["areas"]["delivery_truth"]["checks"]["complete"] is False


@pytest.mark.parametrize("kind", sorted(BFF_FAILURES))
def test_verifier_cli_rejects_a_failed_bff_claim(tmp_path, monkeypatch, capsys, kind):
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=_bff_docs())
    assert rc == 0
    capsys.readouterr()
    assert _verifier_cli(tmp_path, evidence, _bff_docs(**BFF_FAILURES[kind])) == 1
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "no"


@pytest.mark.parametrize("checksum", ["f" * 64, "sha256:" + "f" * 64])
def test_both_cli_paths_accept_agreeing_bff_claims(tmp_path, monkeypatch, capsys, checksum):
    docs = _bff_docs(registry_release_sha256=checksum)
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=docs)
    assert rc == 0, evidence["observed_identity"]
    assert evidence["observed_identity"]["registry_release_sha256"] == checksum
    assert "registry_release_sha256" not in evidence["exact_pair"]
    docs[f"{FE_URL}/deployment.json"]["bff"] = {**BOUND_BFF, "baseUrl": BFF_URL + "/"}
    capsys.readouterr()
    assert _verifier_cli(tmp_path, evidence, docs) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


def _manifest_docs(*artifacts):
    served = {url: {k: v for k, v in doc.items() if k not in ("pluginArtifacts", "plugin_artifacts")}
              for url, doc in DOCS.items()}
    return {**served, PLUGIN_MANIFEST_URL: {"manifest_version": "plugin_build_manifest.v2", "artifacts": list(artifacts)}}


def _artifact(*digests, **extra):
    return {"manifest_version": "1.0", "plugin_id": "p1", "plugin_version": "1.0.0", "host_api_version": "1.0.0",
            "source_digest": "sha256:" + "9" * 64, "build_recipe_digest": "sha256:" + "8" * 64,
            "entry": "assets/plugin.js",
            "files": [{"path": "assets/plugin.js", "kind": "js", "bytes": 1, "sha256": char * 64} for char in digests],
            **extra}


@pytest.mark.parametrize("artifact", [_artifact("c", "d"), _artifact("c", pluginId="other")])
def test_main_ambiguous_build_manifest_fails(tmp_path, monkeypatch, artifact):
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=_manifest_docs(artifact))
    assert rc == 1
    assert any("plugin-manifest.json rejected" in m for m in evidence["observed_identity"]["identity_conflicts"])


def test_main_unambiguous_build_manifest_passes(tmp_path, monkeypatch):
    artifact = _artifact("c")
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=_manifest_docs(artifact),
                             expected={"registry_release": "reg-1", "plugin_artifacts": _rows({"artifacts": [artifact]})})
    assert rc == 0, evidence["observed_identity"]


def test_main_blank_plugin_id_fails_even_when_it_matches_the_expectation(tmp_path, monkeypatch):
    rows = [{**_ROW, "plugin_id": "  "}]
    docs = {url: {**doc, **{k: rows for k in ("pluginArtifacts", "plugin_artifacts") if k in doc}}
            for url, doc in DOCS.items()}
    rc, evidence = _run_main(tmp_path, monkeypatch, docs=docs,
                             expected={**EXPECTED_IDENTITY, "plugin_artifacts": rows})
    assert rc == 1 and evidence["areas"]["delivery_truth"]["checks"]["complete"] is False


# --------------------------------------------------------------------------- immutable graph pins (both CLI paths)

def _graph_manifest():
    manifest = _build_manifest()
    manifest["artifacts"][0]["files"].append({"path": "assets/theme.css", "kind": "css", "bytes": 123, "sha256": "2" * 64})
    return manifest


def _swap_entry_hashes(manifest):
    first, second = (a["files"][0] for a in manifest["artifacts"])
    first["sha256"], second["sha256"] = second["sha256"], first["sha256"]


GRAPH_DRIFTS = {
    "css_hash": lambda m: m["artifacts"][0]["files"][1].update(sha256="3" * 64),
    "version": lambda m: m["artifacts"][0].update(plugin_version="1.0.1"),
    "swapped_entries": _swap_entry_hashes,
}


def _graph_run(tmp_path, monkeypatch, *, read=None, change=None):
    docs = _docs_without_inline_plugins(_graph_manifest())
    expected = {"registry_release": "reg-1", "plugin_artifacts": _rows(_graph_manifest())}
    on_manifest = None if change is None else lambda url, doc: change(doc) if url == PLUGIN_MANIFEST_URL else None
    rc, evidence = _run_main(tmp_path, monkeypatch, read=read, change=on_manifest, docs=docs, expected=expected)
    return rc, evidence, docs


def _verifier_cli(tmp_path, evidence, docs):
    path = tmp_path / "replayed.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return verifier.main(["--fe-url", FE_URL, "--bff-url", BFF_URL, "--evidence", str(path)],
                         fetch=_fetch_from(docs), raw=raw, ancestry=anc)


def test_both_cli_paths_accept_the_same_artifact_graph(tmp_path, monkeypatch, capsys):
    rc, evidence, docs = _graph_run(tmp_path, monkeypatch)
    assert rc == 0, evidence["observed_identity"]
    capsys.readouterr()
    assert _verifier_cli(tmp_path, evidence, docs) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


@pytest.mark.parametrize("read", [1, 2, 3])
@pytest.mark.parametrize("kind", sorted(GRAPH_DRIFTS))
def test_runner_cli_rejects_a_changed_artifact_graph_or_version(tmp_path, monkeypatch, read, kind):
    rc, evidence, _ = _graph_run(tmp_path, monkeypatch, read=read, change=GRAPH_DRIFTS[kind])
    assert rc == 1
    assert evidence["areas"]["delivery_truth"]["checks"]["complete"] is False


@pytest.mark.parametrize("kind", sorted(GRAPH_DRIFTS))
def test_verifier_cli_rejects_a_changed_artifact_graph_or_version(tmp_path, monkeypatch, capsys, kind):
    rc, evidence, docs = _graph_run(tmp_path, monkeypatch)
    assert rc == 0
    capsys.readouterr()
    GRAPH_DRIFTS[kind](docs[PLUGIN_MANIFEST_URL])
    assert _verifier_cli(tmp_path, evidence, docs) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no"
    assert any("artifact identities/digests differ" in m for m in out["problems"])


@pytest.mark.parametrize("pin", ["plugin_version", "artifact_digest"])
def test_runner_cli_rejects_an_expectation_missing_an_immutable_pin(tmp_path, monkeypatch, pin):
    rows = [{k: val for k, val in _ROW.items() if k != pin}]
    rc, evidence = _run_main(tmp_path, monkeypatch, expected={**EXPECTED_IDENTITY, "plugin_artifacts": rows})
    assert rc == 1 and evidence["areas"]["delivery_truth"]["checks"]["complete"] is False
