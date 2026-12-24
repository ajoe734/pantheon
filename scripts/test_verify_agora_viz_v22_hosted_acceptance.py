import copy
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_agora_viz_v22_hosted_acceptance as v  # noqa: E402

sys.path.append(str(v.REPO_ROOT / "services" / "control-plane" / "bff"))
from agora.widget_runtime_records import compute_artifact_digest  # noqa: E402

BE, FE = "a" * 40, "b" * 40
NOW = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
PAIR = {"backend_sha": BE, "frontend_sha": FE, "registry_release": "reg-2.2.0",
        "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}
OBSERVED = {"frontend_sha": FE, "backend_sha": BE, "bff_version_sha": BE, "deployment_state": "deployed",
            "registry_release": "reg-2.2.0", "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}],
            "identity_conflicts": []}
PASS = lambda *keys: {k: {"passed": True} for k in keys}  # noqa: E731


def area(**extra):
    base = {"result": "passed", "observed_at": NOW, "evidence_refs": ["run:1"],
            "exact_pair": dict(PAIR),
            "checks": PASS("complete")}
    base.update(extra)
    return base


def good():
    j = lambda a, b: PASS(*[f"journey_{i}" for i in range(a, b + 1)])  # noqa: E731
    areas = {a: area() for a in v.AREAS}
    areas["plugin_runtime"] = area(d1_trace=PASS(*v.PLUGIN_TRACE), cases=PASS(
        "lifecycle", "data", "cleanup", "private_access", "pinned_artifacts"))
    areas["library_experience"] = area(assets=PASS(*v.LIBRARY_ASSET_KINDS), journeys=j(1, 5), flows=PASS(
        "personal_collection", "search", "save_reuse", "share_publish", "install", "export_import", "recipient_binding"))
    areas["version_lifecycle"] = area(journeys=j(6, 7), flows=PASS(
        "immutable_pins", "no_silent_upgrade", "upgrade_preview_apply", "rollback", "deprecation",
        "access_withdrawal", "revocation"))
    areas["workspace_lifecycle"] = area(strategy_lenses=["momentum", "value"], flows=PASS(
        "library_template_same_path", "no_unsolicited_mutation"))
    areas["product_boundaries"] = area(journeys=PASS("journey_2", "journey_3", "journey_8"), negative_controls=PASS(
        "no_refresh_via_openclaw_mcp", "no_source_access_escalation", "no_internal_identity_leak_ui",
        "no_internal_identity_leak_errors", "no_internal_identity_leak_plugins", "no_internal_identity_leak_shared_recipes"))
    areas["canonical_contracts"] = area(checks=PASS("checksum_agreement_fe_bff_openclaw", "old_recipe_compat",
                                                    "unsupported_version_explicit"))
    areas["data_and_calculation"] = area(checks=PASS("source_query_identity_fe_be_cache", "per_bar_pit", "null_vs_zero",
                                                     "factor_parity_versioned", "cold_request_bounds"))
    areas["vega_lite"] = area(checks=PASS("adapter", "composition_selection_widgets", "csp_allowlist",
                                          "resize_cleanup", "measured_budget"))
    areas["resource_operation"] = area(journeys=PASS("journey_9", "journey_10"), checks=PASS(
        "normalized_sql_index_counts", "indexed_plans", "concurrent_tenants", "migration_backfill", "cleanup_quota",
        "factor_cpu_queue_bounds", "per_route_renderer_build_costs"))
    ledger = {r: {"disposition": "DELETED", "owner_task": "T", "caller_trace": ["x"], "evidence_commit": "d" * 40,
                  "remaining_active_writers": 0} for r in v.RETIREMENT_ROWS}
    ledger.update({r: {"disposition": "KEEP"} for r in v.KEEP_ROWS})
    return {"schema_version": v.EVIDENCE_SCHEMA, "exact_pair": PAIR, "areas": areas,
            "observed_identity": copy.deepcopy(OBSERVED),
            "merged": {"pull_requests": [{"merged": True, "merge_commit": "e" * 40}]},
            "writer_budget": {"hosted_active_users": 3, "measured": {k: 1 for k in v.WRITER_CEILINGS}},
            "storage_manifest": {"registered": True, "manifest_sha256": hashlib.sha256(v.STORAGE_MANIFEST.read_bytes()).hexdigest(), "commit": "1" * 40},
            "retirement_ledger": ledger}


ANC = lambda tested, live, key=None: tested == live  # noqa: E731 - fake ancestry: only equality


def run(evidence, observed=OBSERVED, ancestry=ANC):
    return v.verify(evidence, observed, ancestry=ancestry)


def test_complete_evidence_passes_with_separate_states():
    r = run(good())
    assert r["problems"] == [] and r["overall_status"] == "accepted"
    assert r["delivery_states"] == {"merged": "yes", "deployed": "yes", "accepted": "yes"}
    assert set(r["areas"]) == set(v.AREAS) and len(v.AREAS) == 13


def test_storage_manifest_in_repo_registers_library_writer():
    rep = v.Report()
    v.check_storage_manifest(rep, good(), v.STORAGE_MANIFEST)
    assert rep.problems == []


def test_deployed_without_merged_is_not_accepted():
    e = good()
    del e["merged"]
    r = run(e)
    assert r["delivery_states"] == {"merged": "no", "deployed": "yes", "accepted": "no"}
    assert r["overall_status"] == "failed"


def test_manifest_sha_must_be_64hex():
    for bad in ("zz", ""):
        e = good()
        e["storage_manifest"]["manifest_sha256"] = bad
        assert run(e)["overall_status"] == "failed"


def test_hosted_sha_mismatch_fails_and_is_not_deployed():
    r = run(good(), {**OBSERVED, "backend_sha": "9" * 40})
    assert r["overall_status"] == "failed" and r["delivery_states"]["deployed"] == "no"


def test_registry_release_mismatch_fails():
    assert run(good(), {**OBSERVED, "registry_release": "other"})["overall_status"] == "failed"


@pytest.mark.parametrize("name", v.AREAS)
def test_missing_area_fails_closed(name):
    e = good()
    del e["areas"][name]
    r = run(e)
    assert r["overall_status"] == "failed" and r["areas"][name]["status"] == "failed"


def test_future_and_unbound_area_evidence_fail():
    e = good()
    e["areas"]["vega_lite"]["observed_at"] = "2999-01-01T00:00:00Z"
    e["areas"]["sd_closure"]["exact_pair"]["frontend_sha"] = "0" * 40
    e["areas"]["delivery_truth"]["evidence_refs"] = []
    r = run(e)
    for a in ("vega_lite", "sd_closure", "delivery_truth"):
        assert r["areas"][a]["status"] == "failed"


def test_plugin_trace_gap_fails():
    e = good()
    e["areas"]["plugin_runtime"]["d1_trace"]["revocation"] = False
    assert run(e)["areas"]["plugin_runtime"]["status"] == "failed"


def test_single_strategy_lens_fails():
    e = good()
    e["areas"]["workspace_lifecycle"]["strategy_lenses"] = ["momentum"]
    assert run(e)["areas"]["workspace_lifecycle"]["status"] == "failed"


def test_writer_budget_over_ceiling_and_unmeasured_fail():
    e = good()
    e["writer_budget"]["measured"]["payload_writes_per_user_per_day"] = 21
    del e["writer_budget"]["measured"]["audit_record_bytes"]
    r = run(e)
    assert any("payload_writes_per_user_per_day=21" in p for p in r["problems"])
    assert any("audit_record_bytes" in p for p in r["problems"])


def test_ceiling_override_requires_evidence_ref():
    e = good()
    e["writer_budget"]["measured"]["saved_assets_per_user"] = 60
    e["writer_budget"]["ceiling_override"] = {"saved_assets_per_user": {"ceiling": 80}}
    assert run(e)["overall_status"] == "failed"
    e["writer_budget"]["ceiling_override"]["saved_assets_per_user"]["evidence_ref"] = "run:9"
    assert run(e)["overall_status"] == "accepted"


def test_unregistered_library_writer_fails(tmp_path):
    m = tmp_path / "m.json"
    m.write_text(json.dumps({"entries": []}))
    r = v.verify(good(), OBSERVED, manifest_path=m)
    assert any("no Library writer registered" in p for p in r["problems"])


def test_retirement_incomplete_or_deferred_fails():
    e = good()
    e["retirement_ledger"]["workspace_alias_a"]["disposition"] = "TEMP_COMPAT"
    e["retirement_ledger"]["recharts_renderer_dispatch"]["deferred_to_future_cleanup"] = True
    e["retirement_ledger"]["workspace_lifecycle_cas_receipt"]["disposition"] = "DELETED"
    r = run(e)
    assert sum("canonical_entry_points_retirement" in p for p in r["problems"]) == 3


def test_main_pending_and_missing_evidence_skip(tmp_path, capsys):
    fetch, raw = _healthy_fetch, _healthy_raw
    args = ["--fe-url", "https://fe", "--bff-url", "https://bff"]
    assert v.main(args + ["--evidence", str(tmp_path / "none.json")], fetch=fetch, raw=raw) == v.SKIP_EXIT
    p = tmp_path / "e.json"
    p.write_text(json.dumps({"status": "pending"}))
    assert v.main(args + ["--evidence", str(p)], fetch=fetch, raw=raw) == v.SKIP_EXIT
    # live regression is a hard failure even while evidence is pending
    bad_raw = lambda url: (200, {}, b"<html></html>") if url.endswith("/") else raw(url)  # noqa: E731
    assert v.main(args + ["--evidence", str(p)], fetch=fetch, raw=bad_raw) == 1
    assert v.main(["--fe-url", "http://fe", "--bff-url", "https://bff"]) == 2


CSP = ("default-src 'self'; script-src 'self' https://apis.google.com https://www.gstatic.com/recaptcha/ "
       "https://www.google.com/recaptcha/; connect-src 'self' https://identitytoolkit.googleapis.com "
       "https://securetoken.googleapis.com https://www.googleapis.com https://*.firebaseapp.com; "
       "frame-src 'self' https://accounts.google.com https://*.firebaseapp.com https://www.google.com/recaptcha/; "
       "worker-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")


def _healthy_fetch(url):
    return ({"frontendSha": FE, "bffCommit": BE, "deploymentState": "deployed", "registryRelease": "reg-2.2.0",
             "pluginArtifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}
            if url.endswith("deployment.json") else {"source_commit_sha": BE})


def _healthy_raw(url):
    if url == "https://fe/":
        return 200, {"content-security-policy": CSP}, b'<script type="module" src="/assets/index-1.js"></script>'
    if url.endswith("/assets/index-1.js"):
        return 200, {"content-type": "text/javascript"}, b'import("./assets/vega-9.js")'
    if "/assets/vega-9.js" in url:
        return 200, {"content-type": "text/javascript"}, b"x"
    if "/bff/agora/" in url:
        return 401, {}, b""
    return 404, {}, b""


def test_main_end_to_end_with_fetch(tmp_path, capsys):
    p = tmp_path / "e.json"
    p.write_text(json.dumps(good()))
    code = v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(p)],
                  fetch=_healthy_fetch, raw=_healthy_raw, ancestry=ANC)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["overall_status"] == "accepted"
    assert all(x["status"] == "passed" for x in out["live_assertions"].values()) and len(out["live_assertions"]) == 5


@pytest.mark.parametrize("ancestor", [True, False, None])
def test_descendant_or_unrelated_hosted_pair_is_never_accepted(ancestor):
    newer = {**OBSERVED, "frontend_sha": "7" * 40, "backend_sha": "8" * 40, "bff_version_sha": "8" * 40}
    r = run(good(), newer, ancestry=lambda t, l, k: ancestor)
    assert r["overall_status"] == "failed" and r["delivery_states"]["accepted"] == "no"
    assert r["delivery_states"]["deployed"] == "no"


@pytest.mark.parametrize("side", ["frontend_sha", "backend_sha"])
def test_one_sided_descendant_is_never_accepted_even_with_ancestry_true(side):
    sha = "7" * 40
    obs = {**OBSERVED, side: sha, **({"bff_version_sha": sha} if side == "backend_sha" else {})}
    r = run(good(), obs, ancestry=lambda t, l, k: True)
    assert r["overall_status"] == "failed" and r["delivery_states"]["accepted"] == "no"
    assert any("not the tested" in p for p in r["problems"])


def test_exact_same_pair_still_accepted():
    r = run(good())
    assert r["overall_status"] == "accepted" and r["delivery_states"] == {"merged": "yes", "deployed": "yes", "accepted": "yes"}


@pytest.mark.parametrize("registry", [None, "", "  ", "reg-other", "reg-2.2.0 "])
def test_registry_absent_or_drifted_is_never_accepted(registry):
    r = run(good(), {**OBSERVED, "registry_release": registry})
    assert r["overall_status"] == "failed" and r["delivery_states"]["accepted"] == "no"


@pytest.mark.parametrize("plugins", [
    None, [], [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "d" * 64}], [{"plugin_id": "p2", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}],
    [{"plugin_id": "p1"}], [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}, {"plugin_id": "p9", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}],
    [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}, {"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "d" * 64}]])
def test_changed_missing_or_extra_plugin_identity_is_never_accepted(plugins):
    r = run(good(), {**OBSERVED, "plugin_artifacts": plugins})
    assert r["overall_status"] == "failed" and r["delivery_states"]["accepted"] == "no"


def test_plugin_digest_shape_alone_is_not_identity():
    e = good()
    e["exact_pair"] = {**PAIR, "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "e" * 64}]}
    assert run(e)["overall_status"] == "failed"


def test_contradictory_served_manifests_are_recorded_and_fail():
    fetch = lambda url: ({"frontendSha": FE, "bffCommit": BE, "deploymentState": "deployed", "registryRelease": "reg-2.2.0",  # noqa: E731
                          "pluginArtifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "c" * 64}]}
                         if url.endswith("deployment.json") else
                         {"source_commit_sha": BE, "registry_release": "reg-other",
                          "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "d" * 64}]})
    obs = v.observe_deployment("https://fe", "https://bff", fetch)
    assert len(obs["identity_conflicts"]) == 2
    assert run(good(), obs)["overall_status"] == "failed"


def test_observed_facts_are_not_backfilled_from_evidence():
    obs = v.observe_deployment("https://fe", "https://bff", lambda u: {"frontendSha": FE, "bffCommit": BE}
                               if u.endswith("deployment.json") else {"source_commit_sha": BE})
    assert obs["registry_release"] is None and obs["plugin_artifacts"] == []


def test_ancestry_is_diagnostic_only():
    r = run(good(), {**OBSERVED, "frontend_sha": "7" * 40}, ancestry=lambda t, l, k: True)
    assert any("an ancestor of the hosted revision" in p for p in r["problems"])


def test_live_csp_rejects_unsafe_and_missing_directives():
    assert v.check_live_csp({"content-security-policy": CSP}) == []
    assert v.check_live_csp({}) != []
    for bad in (CSP.replace("script-src 'self'", "script-src 'self' 'unsafe-eval'"),
                CSP.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'"),
                CSP.replace("https://accounts.google.com ", ""),
                CSP.replace("worker-src 'self'; ", "")):
        assert v.check_live_csp({"content-security-policy": bad}) != []


def test_live_checks_catch_each_regression(tmp_path):
    def status(raw=_healthy_raw, fetch=_healthy_fetch):
        return {k: x["status"] for k, x in v.live_checks("https://fe", "https://bff", fetch, raw).items()}
    assert set(status().values()) == {"passed"}
    assert status(fetch=lambda u: {**_healthy_fetch(u), "source_commit_sha": "0" * 40} if "bff" in u else _healthy_fetch(u)
                  )["identity_parity"] == "failed"
    assert status(raw=lambda u: (200, {}, b"") if "/bff/agora/" in u else _healthy_raw(u))["agora_routes_fail_closed"] == "failed"
    assert status(raw=lambda u: (500, {}, b"") if "/bff/agora/" in u else _healthy_raw(u))["agora_routes_fail_closed"] == "failed"
    assert status(raw=lambda u: (404, {}, b"") if "vega" in u else _healthy_raw(u))["lazy_bundle"] == "failed"
    assert status(raw=lambda u: (200, {"content-security-policy": "default-src *"}, b"") if u == "https://fe/" else _healthy_raw(u)
                  )["csp_baseline"] == "failed"


def test_checked_in_evidence_is_pending_not_accepted():
    # Default evidence is owned by the downstream real-journey task; absent/pending must never mean accepted.
    assert "R2-PROGRAM-HOSTED-ACCEPTANCE-20261208" in str(v.DEFAULT_EVIDENCE)
    if v.DEFAULT_EVIDENCE.is_file():
        data = json.loads(v.DEFAULT_EVIDENCE.read_text())
        assert data.get("status") == "pending" or data.get("schema_version") == v.EVIDENCE_SCHEMA
    own = json.loads((v.REPO_ROOT / "docs/deployment/evidence" / v.R2_TASK_ID / "evidence.json").read_text())
    assert own["status"] == "pending" and own["delivery_states"]["accepted"] == "no"


def test_absent_default_evidence_is_exit_77_when_live_passes(tmp_path, capsys):
    code = v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(tmp_path / "nope.json")],
                  fetch=_healthy_fetch, raw=_healthy_raw, ancestry=ANC)
    assert code == v.SKIP_EXIT and json.loads(capsys.readouterr().out)["overall_status"] == "pending"


def test_main_fetches_identity_documents_once(tmp_path):
    calls = []
    def fetch(u):
        calls.append(u)
        return _healthy_fetch(u)
    v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(tmp_path / "x.json")],
           fetch=fetch, raw=_healthy_raw, ancestry=ANC)
    assert len(calls) == 2


def test_lazy_chunk_missing_content_type_fails():
    raw = lambda u: (200, {}, b"x") if "vega" in u else _healthy_raw(u)  # noqa: E731
    assert v.check_live_lazy_bundle("https://fe", raw, '<script src="/assets/index-1.js">') != []
    raw = lambda u: (200, {"content-type": "Text/JavaScript; charset=utf-8"}, b"x") if "vega" in u else _healthy_raw(u)  # noqa: E731
    assert v.check_live_lazy_bundle("https://fe", raw, '<script src="/assets/index-1.js">') == []


def _git(repo, *a):
    import subprocess
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


def _mkrepo(path, n=2, tag=""):
    path.mkdir()
    _git(path, "init", "-q")
    shas = []
    for i in range(n):
        (path / "f").write_text(f"{tag}{i}")
        _git(path, "add", "f")
        _git(path, "commit", "-q", "-m", f"c{i}")
        shas.append(_git(path, "rev-parse", "HEAD"))
    return shas


def test_real_two_repo_ancestry(tmp_path):
    be, fe = tmp_path / "be", tmp_path / "fe"
    be1, be2 = _mkrepo(be)
    fe1, fe2 = _mkrepo(fe, tag="fe")
    anc = v.make_git_ancestry(be, fe)
    assert anc(be1, be2, "backend_sha") is True and anc(be2, be1, "backend_sha") is False
    assert anc(fe1, fe2, "frontend_sha") is True and anc(fe2, fe1, "frontend_sha") is False
    # the FE SHA is unknown to the BE repo and vice versa: never cross-resolved, fails closed as unknown
    assert anc(fe1, fe2, "backend_sha") is None and anc(be1, be2, "frontend_sha") is None
    # no FE checkout: only exact equality is provable
    nofe = v.make_git_ancestry(be, None)
    assert nofe(fe1, fe1, "frontend_sha") is True and nofe(fe1, fe2, "frontend_sha") is None
    pair = {"frontend_sha": fe1, "backend_sha": be1}
    assert v.pair_anchor(pair, {"frontend_sha": fe2, "backend_sha": be2}, anc)["frontend_sha"] is True
    assert v.pair_anchor(pair, {"frontend_sha": fe2, "backend_sha": be2}, nofe)["frontend_sha"] is None


def test_area_plugin_identity_conflicting_with_top_level_is_never_accepted():
    ev = good()
    ev["areas"]["plugin_runtime"]["exact_pair"]["plugin_artifacts"] = [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": "sha256:" + "9" * 64}]
    report = run(ev)
    assert report["delivery_states"]["accepted"] == "no" and report["overall_status"] == "failed"


@pytest.mark.parametrize("flags", [{"status": "skipped", "skipped": True}, {"status": "blocked"}, {"blocked": True},
                                   {"pending": True}, {"status": "pending"}])
def test_skipped_or_blocked_required_journey_is_never_accepted_even_with_pass_flag(flags):
    ev = good()
    ev["areas"]["library_experience"]["journeys"]["journey_1"] = {"passed": True, **flags}
    report = run(ev)
    assert report["delivery_states"]["accepted"] == "no" and report["overall_status"] == "failed"


def test_cli_observe_reads_plugin_manifest_and_keeps_provenance():
    artifact = _artifact(ENTRY)
    manifest = {"manifest_version": "plugin_build_manifest.v2", "artifacts": [artifact]}
    pair = {**PAIR, "plugin_artifacts": [{"plugin_id": "p1", "plugin_version": "1.0.0",
                                          "artifact_digest": compute_artifact_digest(artifact)}]}
    docs = {"https://fe/deployment.json": {"frontendSha": FE, "bffCommit": BE, "registryRelease": "reg-2.2.0", "pairId": "pr1",
                                           "profile": "dev", "deploymentState": "deployed"},
            "https://bff/bff/version": {"source_commit_sha": BE},
            "https://fe/plugin-manifest.json": manifest}
    observed = v.observe_deployment("https://fe", "https://bff", docs.__getitem__)
    assert observed["plugin_artifacts"] == pair["plugin_artifacts"] and observed["pair_id"] == "pr1" and observed["profile"] == "dev"
    assert v.identity_problems(pair, observed, ANC) == []
    del docs["https://fe/plugin-manifest.json"]
    observed = v.observe_deployment("https://fe", "https://bff", docs.__getitem__)
    assert observed["plugin_artifacts"] == [] and any("plugin-manifest.json" in c for c in observed["identity_conflicts"])


@pytest.mark.parametrize("change", [
    {"registry_release": "other"}, {"plugin_artifacts": []}, {"bff_version_sha": "9" * 40},
    {"frontend_sha": None}, {"deployment_state": None}, {"identity_conflicts": ["drifted"]},
    {"pair_id": "other"}, {"profile": "other"}, None])
def test_cli_rejects_contradictory_or_missing_recorded_observation(tmp_path, capsys, change):
    evidence = good()
    if change is None:
        del evidence["observed_identity"]
    else:
        evidence["observed_identity"].update(change)
    p = tmp_path / "e.json"
    p.write_text(json.dumps(evidence))
    code = v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(p)],
                  fetch=_healthy_fetch, raw=_healthy_raw, ancestry=ANC)
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["delivery_states"]["accepted"] == "no"
    assert any(("observed_identity record missing" if change is None else "recorded observation") in m for m in out["problems"])


def _cli(tmp_path, evidence, fetch=_healthy_fetch):
    p = tmp_path / "e.json"
    p.write_text(json.dumps(evidence))
    return v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(p)],
                  fetch=fetch, raw=_healthy_raw, ancestry=ANC)


def _fetch_with(**extra):
    def fetch(url):
        doc = dict(_healthy_fetch(url))
        doc.update(extra.get("fe" if url.endswith("deployment.json") else "bff", {}))
        return doc
    return fetch


@pytest.mark.parametrize("fe,bff", [
    ({"pairId": "pair-A"}, {"pair_id": "pair-B"}), ({"profile": "dev"}, {"profile": "staging"}),
    ({"deploymentProfile": "dev"}, {"profile": "staging"}), ({"profile": "dev", "deploymentProfile": "prod"}, {})])
def test_cli_contradictory_pair_or_profile_between_served_documents_is_never_accepted(tmp_path, capsys, fe, bff):
    evidence = good()
    evidence["observed_identity"].update(pair_id=fe.get("pairId"), profile=fe.get("profile") or fe.get("deploymentProfile"))
    assert _cli(tmp_path, evidence, _fetch_with(fe=fe, bff=bff)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no"
    assert any("contradictory" in m for m in out["problems"])


def test_cli_agreeing_pair_and_profile_keep_the_positive_control(tmp_path, capsys):
    evidence = good()
    evidence["observed_identity"].update(pair_id="pair-A", profile="dev")
    assert _cli(tmp_path, evidence, _fetch_with(fe={"pairId": "pair-A", "profile": "dev"},
                                                bff={"pair_id": "pair-A", "profile": "dev"})) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


ROW = PAIR["plugin_artifacts"][0]
CONFLICTING_CLAIMS = {
    "commit": {"commit": "9" * 40}, "frontend.commitSha": {"frontend": {"commitSha": "9" * 40}},
    "bffSourceCommitSha": {"bffSourceCommitSha": "9" * 40}, "bff.sourceCommitSha": {"bff": {"sourceCommitSha": "9" * 40}},
    "pluginId": {"pluginArtifacts": [{**ROW, "pluginId": "other"}]},
    "artifactDigest": {"pluginArtifacts": [{**ROW, "artifactDigest": "sha256:" + "d" * 64}]},
    "pluginVersion": {"pluginArtifacts": [{**ROW, "pluginVersion": "2.0.0"}]},
}
AGREEING_CLAIMS = {
    "commit": FE, "frontend": {"commitSha": FE}, "bffSourceCommitSha": BE, "bff": {"sourceCommitSha": BE},
    "pluginArtifacts": [{**ROW, "pluginId": ROW["plugin_id"], "pluginVersion": ROW["plugin_version"],
                         "artifactDigest": ROW["artifact_digest"]}],
}


@pytest.mark.parametrize("kind", sorted(CONFLICTING_CLAIMS))
def test_cli_conflicting_release_or_plugin_alias_is_never_accepted(tmp_path, capsys, kind):
    assert _cli(tmp_path, good(), _fetch_with(fe=CONFLICTING_CLAIMS[kind])) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and any("contradictory" in m for m in out["problems"])


def test_cli_agreeing_release_and_plugin_aliases_are_the_positive_control(tmp_path, capsys):
    assert _cli(tmp_path, good(), _fetch_with(fe=AGREEING_CLAIMS)) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


@pytest.mark.parametrize("claim", [
    {"commit": None}, {"frontend": {}}, {"frontend": {"commitSha": ""}}, {"bffSourceCommitSha": None},
    {"bff": None}, {"bff": {"sourceCommitSha": None}}, {"bff": {"sourceCommitSha": BE, "baseUrl": None}},
    {"bffCommitEvidence": 1, "bff": {"sourceCommitSha": BE, "baseUrl": "https://bff"}},
    {"pluginArtifacts": [{**ROW, "artifactDigest": None}]},
])
def test_cli_rejects_invalid_supplied_claims_even_with_good_primary_fields(tmp_path, capsys, claim):
    assert _cli(tmp_path, good(), _fetch_with(fe=claim)) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no"
    assert out["observed"]["identity_conflicts"]


@pytest.mark.parametrize("drift", [[{**OBSERVED, "registry_release": "changed"}], [{**OBSERVED}], ["x"], "bad"])
def test_cli_recorded_drift_is_rejected_independently_of_summary_flags(tmp_path, capsys, drift):
    evidence = good()
    evidence["observed_identity"].update(drift=drift, identity_conflicts=[])
    assert _cli(tmp_path, evidence) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and any("drift" in m for m in out["problems"])


def test_cli_empty_recorded_drift_is_the_positive_control(tmp_path, capsys):
    evidence = good()
    evidence["observed_identity"]["drift"] = []
    assert _cli(tmp_path, evidence) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


@pytest.mark.parametrize("held,reason,code", [("blocked", None, 1), ("blocked", "why", 1),
                                              ("pending", None, v.SKIP_EXIT), ("pending", "why", v.SKIP_EXIT)])
def test_cli_status_is_branched_independently_of_reason(tmp_path, capsys, held, reason, code):
    evidence = good()
    evidence["status"] = held
    evidence["reason"] = reason
    assert _cli(tmp_path, evidence) == code
    out = json.loads(capsys.readouterr().out)
    assert out["overall_status"] == held and out["delivery_states"]["accepted"] == "no" and out["reason"]


def _fetch_manifest(*artifacts):
    """Served pair with no inline plugin list, so identities come from /plugin-manifest.json."""
    def fetch(url):
        if url.endswith("plugin-manifest.json"):
            return {"manifest_version": "plugin_build_manifest.v2", "artifacts": list(artifacts)}
        return {k: val for k, val in _healthy_fetch(url).items() if k not in ("pluginArtifacts", "plugin_artifacts")}
    return fetch


def _artifact(*files, **extra):
    return {"manifest_version": "1.0", "plugin_id": "p1", "plugin_version": "1.0.0", "host_api_version": "1.0.0",
            "source_digest": "sha256:" + "9" * 64, "build_recipe_digest": "sha256:" + "8" * 64,
            "entry": "assets/plugin.js",
            "files": [{"path": path, "kind": "css" if path.endswith(".css") else "js", "bytes": 1, "sha256": char * 64}
                      for path, char in files], **extra}


ENTRY = ("assets/plugin.js", "c")
AMBIGUOUS_MANIFESTS = {
    "two_entry_digests": [_artifact(ENTRY, ("assets/plugin.js", "d"))],
    "no_entry_match_two_digests": [_artifact(("a.js", "c"), ("b.js", "d"))],
    "plugin_id_alias": [_artifact(ENTRY, pluginId="other")],
    "one_version_two_digests": [_artifact(ENTRY), _artifact(("assets/plugin.js", "d"))],
}


@pytest.mark.parametrize("kind", sorted(AMBIGUOUS_MANIFESTS))
def test_cli_ambiguous_build_manifest_is_never_accepted(tmp_path, capsys, kind):
    assert _cli(tmp_path, good(), _fetch_manifest(*AMBIGUOUS_MANIFESTS[kind])) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no"
    assert any("plugin-manifest.json rejected" in m for m in out["problems"])


def test_cli_unambiguous_build_manifest_is_the_positive_control(tmp_path, capsys):
    artifact = _artifact(("assets/plugin.css", "f"), ENTRY)
    evidence = good()
    rows = [{"plugin_id": "p1", "plugin_version": "1.0.0", "artifact_digest": compute_artifact_digest(artifact)}]
    evidence["exact_pair"] = {**PAIR, "plugin_artifacts": rows}
    evidence["observed_identity"]["plugin_artifacts"] = rows
    for entry in evidence["areas"].values():
        entry["exact_pair"] = dict(evidence["exact_pair"])
    assert _cli(tmp_path, evidence, _fetch_manifest(artifact)) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


@pytest.mark.parametrize("pin", ["plugin_version", "artifact_digest"])
@pytest.mark.parametrize("where", ["expected", "area", "recorded"])
def test_cli_missing_immutable_pin_is_never_accepted(tmp_path, capsys, where, pin):
    evidence = good()
    rows = [{k: val for k, val in ROW.items() if k != pin}]
    if where == "expected":
        evidence["exact_pair"] = {**PAIR, "plugin_artifacts": rows}
    elif where == "area":
        evidence["areas"]["plugin_runtime"]["exact_pair"] = {**PAIR, "plugin_artifacts": rows}
    else:
        evidence["observed_identity"]["plugin_artifacts"] = rows
    assert _cli(tmp_path, evidence) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and any(pin in m for m in out["problems"])


@pytest.mark.parametrize("plugin_id", ["  ", 7])
def test_cli_blank_or_non_string_plugin_id_is_never_accepted_even_when_expected(tmp_path, capsys, plugin_id):
    evidence = good()
    rows = [{**ROW, "plugin_id": plugin_id}]
    evidence["exact_pair"] = {**PAIR, "plugin_artifacts": rows}
    evidence["observed_identity"]["plugin_artifacts"] = rows
    assert _cli(tmp_path, evidence, _fetch_with(fe={"pluginArtifacts": rows}, bff={"plugin_artifacts": rows})) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and any("nonblank string" in m for m in out["problems"])


@pytest.mark.parametrize("alias", [{"artifactDigest": "sha256:" + "d" * 64}, {"pluginId": "other"},
                                   {"pluginVersion": "2.0.0"}])
def test_cli_area_plugin_alias_conflict_fails_that_area(tmp_path, capsys, alias):
    evidence = good()
    evidence["areas"]["plugin_runtime"]["exact_pair"]["plugin_artifacts"] = [{**ROW, **alias}]
    assert _cli(tmp_path, evidence) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and out["areas"]["plugin_runtime"]["status"] == "failed"
    assert any("contradictory" in m for m in out["areas"]["plugin_runtime"]["problems"])


def test_cli_agreeing_area_plugin_aliases_are_the_positive_control(tmp_path, capsys):
    evidence = good()
    evidence["areas"]["plugin_runtime"]["exact_pair"]["plugin_artifacts"] = AGREEING_CLAIMS["pluginArtifacts"]
    assert _cli(tmp_path, evidence) == 0
    assert json.loads(capsys.readouterr().out)["delivery_states"]["accepted"] == "yes"


@pytest.mark.parametrize("malformed", [{"plugin_id": "other"}, "other", 0])
def test_cli_non_list_served_plugin_list_is_not_silently_dropped(tmp_path, capsys, malformed):
    assert _cli(tmp_path, good(), _fetch_with(bff={"plugin_artifacts": malformed})) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["delivery_states"]["accepted"] == "no" and any("not a list" in m for m in out["problems"])


# --------------------------------------------------------------------------- unified success contract

def test_is_accepted_requires_accepted_status_clean_problems_and_state():
    ok = {"overall_status": "accepted", "problems": [], "delivery_states": {"accepted": "yes"}}
    assert v.is_accepted(ok)
    assert not v.is_accepted({**ok, "overall_status": "passed"})  # legacy string is no longer a success
    assert not v.is_accepted({**ok, "problems": ["x"]})
    assert not v.is_accepted({**ok, "delivery_states": {"accepted": "no"}})
    assert not v.is_accepted({**ok, "delivery_states": None})
    for held in ("pending", "blocked", "failed", "skipped"):
        assert not v.is_accepted({**ok, "overall_status": held})


def test_verify_never_emits_legacy_passed_and_accepted_matches_state():
    r = run(good())
    assert r["overall_status"] == "accepted" and r["delivery_states"]["accepted"] == "yes"
    bad = run(good(), {**OBSERVED, "registry_release": "other"})
    assert bad["overall_status"] == "failed" and bad["delivery_states"]["accepted"] == "no"
    assert not v.is_accepted(bad)


def test_state_contradiction_is_failed(monkeypatch):
    monkeypatch.setattr(v, "delivery_states", lambda *a, **k: {"merged": "yes", "deployed": "yes", "accepted": "no"})
    r = run(good())
    assert r["overall_status"] == "failed" and r["problems"] and not v.is_accepted(r)


# --- evidence for another release: pending (77), never accepted, never a live-failure mask ---
NEW_BE, NEW_FE = "d" * 40, "e" * 40


def _program_card_evidence():
    """Shape of the program card: good() with the exact pair tested earlier and its observation record."""
    return copy.deepcopy(good())


def _newer_fetch(url, **over):
    doc = dict(_healthy_fetch(url))
    if url.endswith("deployment.json"):
        doc.update(frontendSha=NEW_FE, bffCommit=NEW_BE)
    else:
        doc.update(source_commit_sha=NEW_BE)
    return doc


def _run_cli(tmp_path, evidence, fetch, raw=_healthy_raw):
    p = tmp_path / "e.json"
    p.write_text(json.dumps(evidence))
    return v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(p)],
                  fetch=fetch, raw=raw, ancestry=ANC)


def test_evidence_for_other_release_is_exit_77_pending(tmp_path, capsys):
    code = _run_cli(tmp_path, _program_card_evidence(), _newer_fetch)
    out = json.loads(capsys.readouterr().out)
    assert code == v.SKIP_EXIT and out["overall_status"] == "pending" and out["reason"] == "evidence_for_other_release"
    assert out["evidence_pair"] == {"frontend_sha": FE, "backend_sha": BE}
    assert out["observed_pair"] == {"frontend_sha": NEW_FE, "backend_sha": NEW_BE}
    assert out["delivery_states"]["accepted"] == "no" and not v.is_accepted(out)


@pytest.mark.parametrize("side", ["frontend_sha", "backend_sha"])
def test_one_sided_other_release_is_pending(tmp_path, capsys, side):
    evidence = _program_card_evidence()
    evidence["exact_pair"][side] = "f" * 40
    assert _run_cli(tmp_path, evidence, _healthy_fetch) == v.SKIP_EXIT
    assert json.loads(capsys.readouterr().out)["reason"] == "evidence_for_other_release"


def test_other_release_with_failed_live_assertion_exits_1(tmp_path, capsys):
    def raw(url):
        return (200, {"content-security-policy": "default-src *"}, b"") if url == "https://fe/" else _healthy_raw(url)
    code = _run_cli(tmp_path, _program_card_evidence(), _newer_fetch, raw)
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["overall_status"] != "pending" and out["delivery_states"]["accepted"] == "no"


@pytest.mark.parametrize("change", ["registry", "plugin"])
def test_same_pair_with_other_registry_or_plugin_still_exits_1(tmp_path, capsys, change):
    def fetch(url):
        doc = dict(_healthy_fetch(url))
        if url.endswith("deployment.json"):
            if change == "registry":
                doc["registryRelease"] = "reg-9.9.9"
            else:
                doc["pluginArtifacts"] = [{"plugin_id": "p1", "plugin_version": "2.0.0", "artifact_digest": "sha256:" + "1" * 64}]
        return doc
    assert _run_cli(tmp_path, _program_card_evidence(), fetch) == 1
    assert json.loads(capsys.readouterr().out)["overall_status"] == "failed"


def test_verify_never_accepts_other_release_pair():
    report = v.verify(_program_card_evidence(), dict(OBSERVED, frontend_sha=NEW_FE, backend_sha=NEW_BE, bff_version_sha=NEW_BE),
                      ancestry=ANC)
    assert report["overall_status"] == "failed" and not v.is_accepted(report)


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(schema_version="wrong.v0"),
    lambda e: e.pop("exact_pair"),
    lambda e: e["exact_pair"].update(backend_sha="short"),
    lambda e: e["exact_pair"].pop("frontend_sha"),
    lambda e: e.update(exact_pair="x"),
])
def test_malformed_evidence_is_failure_not_other_release(tmp_path, capsys, mutate):
    evidence = _program_card_evidence()
    mutate(evidence)
    assert _run_cli(tmp_path, evidence, _newer_fetch) == 1
    assert json.loads(capsys.readouterr().out).get("reason") != "evidence_for_other_release"
