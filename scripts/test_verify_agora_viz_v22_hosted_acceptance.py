import copy
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_agora_viz_v22_hosted_acceptance as v  # noqa: E402

BE, FE = "a" * 40, "b" * 40
NOW = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
PAIR = {"backend_sha": BE, "frontend_sha": FE, "registry_release": "reg-2.2.0",
        "plugin_artifacts": [{"plugin_id": "p1", "digest_sha256": "c" * 64}]}
OBSERVED = {"frontend_sha": FE, "backend_sha": BE, "bff_version_sha": BE, "deployment_state": "deployed",
            "registry_release": "reg-2.2.0"}
PASS = lambda *keys: {k: {"passed": True} for k in keys}  # noqa: E731


def area(**extra):
    base = {"result": "passed", "observed_at": NOW, "evidence_refs": ["run:1"],
            "exact_pair": {k: PAIR[k] for k in ("backend_sha", "frontend_sha", "registry_release")},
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
            "merged": {"pull_requests": [{"merged": True, "merge_commit": "e" * 40}]},
            "writer_budget": {"hosted_active_users": 3, "measured": {k: 1 for k in v.WRITER_CEILINGS}},
            "storage_manifest": {"registered": True, "manifest_sha256": hashlib.sha256(v.STORAGE_MANIFEST.read_bytes()).hexdigest(), "commit": "1" * 40},
            "retirement_ledger": ledger}


def run(evidence, observed=OBSERVED):
    return v.verify(evidence, observed)


def test_complete_evidence_passes_with_separate_states():
    r = run(good())
    assert r["problems"] == [] and r["overall_status"] == "passed"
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


def test_manifest_sha_must_be_64hex_and_match_actual():
    for bad in ("f" * 64, "zz", ""):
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


def test_stale_and_unbound_area_evidence_fail():
    e = good()
    e["areas"]["vega_lite"]["observed_at"] = "2020-01-01T00:00:00Z"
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
    assert run(e)["overall_status"] == "passed"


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
    fetch = lambda url: pytest.fail("must not fetch")  # noqa: E731
    args = ["--fe-url", "https://fe", "--bff-url", "https://bff"]
    assert v.main(args + ["--evidence", str(tmp_path / "none.json")], fetch=fetch) == v.SKIP_EXIT
    p = tmp_path / "e.json"
    p.write_text(json.dumps({"status": "pending"}))
    # pending is read before observation so no hosted fetch is needed
    assert v.main(args + ["--evidence", str(p)], fetch=fetch) == v.SKIP_EXIT
    assert v.main(["--fe-url", "http://fe", "--bff-url", "https://bff"]) == 2


def test_main_end_to_end_with_fetch(tmp_path, capsys):
    p = tmp_path / "e.json"
    p.write_text(json.dumps(good()))
    fetch = lambda url: ({"frontendSha": FE, "bffCommit": BE, "deploymentState": "deployed",  # noqa: E731
                          "registryRelease": "reg-2.2.0"} if url.endswith("deployment.json")
                         else {"source_commit_sha": BE})
    code = v.main(["--fe-url", "https://fe", "--bff-url", "https://bff", "--evidence", str(p)], fetch=fetch)
    assert code == 0 and json.loads(capsys.readouterr().out)["overall_status"] == "passed"


def test_checked_in_evidence_is_pending_not_accepted():
    data = json.loads(v.DEFAULT_EVIDENCE.read_text())
    assert data["status"] == "pending" and data["delivery_states"]["accepted"] == "no"
