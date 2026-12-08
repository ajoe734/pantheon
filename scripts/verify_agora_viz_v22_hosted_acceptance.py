#!/usr/bin/env python3
"""Read-only hosted acceptance probe for Agora Visualization v2.2.

Task: AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207.  Sources:
  * 03_IMPLEMENTATION_ROADMAP_AND_ACCEPTANCE §6 (13 acceptance rows, all required here),
  * 06_SCOPE_DECISION_AND_LIBRARY_CONTRACT §10 (writer/retention budgets) and §11,
  * 07_EXISTING_ENTRYPOINTS_AND_RETIREMENT §6-7 (mandatory disposition ledger).

It never mutates hosted state.  It (1) observes the deployed FE manifest and BFF
identity directly, (2) checks the repository storage manifest registers the Library
writers, and (3) fail-closed validates a structured evidence document: per-area results
bound to the exact FE/BFF/Registry/plugin identities, measured writer budgets and the
retirement ledger.  Merged, deployed and accepted are reported as three separate states;
only ``accepted`` requires every area to pass.  Merge/doc publication is never acceptance.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207"
SCHEMA = "pantheon.agora.viz-v22-hosted-acceptance.v1"
EVIDENCE_SCHEMA = "pantheon.agora.viz-v22-hosted-evidence.v1"
DEFAULT_EVIDENCE = REPO_ROOT / "docs" / "deployment" / "evidence" / TASK_ID / "evidence.json"
STORAGE_MANIFEST = REPO_ROOT / "docs" / "operations" / "storage-manifest.json"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SKIP_EXIT = 77
MAX_AGE_SECONDS = 6 * 3600

# Roadmap §6, one id per row, in document order.
AREAS = (
    "sd_closure", "canonical_entry_points_retirement", "parallel_integration",
    "canonical_contracts", "data_and_calculation", "vega_lite", "plugin_runtime",
    "library_experience", "version_lifecycle", "workspace_lifecycle",
    "product_boundaries", "resource_operation", "delivery_truth",
)
# Library §11 journeys 1-10 must each be evidenced under library_experience/version_lifecycle/resource_operation.
LIBRARY_JOURNEYS = tuple(f"journey_{i}" for i in range(1, 11))
PLUGIN_TRACE = ("proposal", "review", "ci", "build_allowlist", "host", "activation", "revocation")
LIBRARY_ASSET_KINDS = ("widget", "workspace_template")

KIB, MIB, GIB = 1024, 1024 ** 2, 1024 ** 3
# Doc 06 §10 ceilings: measured value must be <= ceiling (the doc allows tightening/raising only with evidence,
# recorded as ``ceiling_override`` with an evidence reference).
WRITER_CEILINGS: dict[str, int] = {
    "mutations_per_user_per_day": 200,
    "payload_writes_per_user_per_day": 20,
    "metadata_bytes_per_operation": 16 * KIB,
    "collection_entries_per_user": 200,
    "installation_refs_per_user": 200,
    "collection_record_bytes": 4 * KIB,
    "saved_assets_per_user": 50,
    "revisions_per_asset": 20,
    "portable_payload_bytes": 256 * KIB,
    "retained_payload_bytes_per_user": 32 * MIB,
    "retained_release_records_per_tenant": 10_000,
    "release_listing_bytes": 8 * KIB,
    "search_row_bytes": 2 * KIB,
    "search_row_changes_per_mutation": 8,
    "idempotency_receipt_bytes": 4 * KIB,
    "idempotency_records_per_user_per_day": 200,
    "idempotency_records_retained_per_user": 1_400,
    "replay_payloads_retained_per_user": 1_400,
    "audit_record_bytes": 2 * KIB,
    "audit_records_per_user_per_day": 200,
    "tenant_aggregate_bytes": 64 * GIB,
}
# Source-level retirement rows (doc 07 §6) that must be CLOSED, not merely assigned.
RETIREMENT_ROWS = (
    "editor_getwidgetdata_switch", "handwritten_chartspecv1", "resolver_type_only_identity",
    "factor_tail_alignment_invalid_zero", "library_jsonb_writer_and_full_state_search",
    "workspace_alias_a", "recharts_renderer_dispatch", "hardcoded_supplemental_schema_list",
    "d1_proposal_to_revocation_chain",
)
KEEP_ROWS = ("workspace_lifecycle_cas_receipt", "supported_saved_version_readers")
RETIREMENT_CLOSED = {"RETIRED_IN_SOURCE", "DELETED", "CLOSED"}
LIBRARY_STORAGE_MARKER = "AGORA-VIZ-P0-LIBRARY-POSTGRES-MIGRATION-20261208"

Fetch = Callable[[str], Mapping[str, Any]]


def _fetch_json(url: str) -> Mapping[str, Any]:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Cache-Control": "no-cache",
        "User-Agent": "pantheon-agora-viz-v22-acceptance/1"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https only, validated by caller
        return json.loads(response.read().decode("utf-8"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


class Report:
    def __init__(self) -> None:
        self.problems: list[str] = []
        self.areas: dict[str, dict[str, Any]] = {}

    def fail(self, area: str, message: str) -> None:
        self.problems.append(f"{area}: {message}")
        self.areas.setdefault(area, {"status": "failed", "problems": []})
        self.areas[area]["status"] = "failed"
        self.areas[area].setdefault("problems", []).append(message)

    def ok(self, area: str) -> None:
        self.areas.setdefault(area, {"status": "passed", "problems": []})


# --------------------------------------------------------------------------- identity / delivery states

def observe_deployment(fe_url: str, bff_url: str, fetch: Fetch) -> dict[str, Any]:
    """Direct read-only observation of the deployed pair."""
    manifest = fetch(f"{fe_url.rstrip('/')}/deployment.json")
    version = fetch(f"{bff_url.rstrip('/')}/bff/version")
    return {
        "frontend_sha": manifest.get("frontendSha"),
        "backend_sha": manifest.get("bffCommit"),
        "bff_version_sha": version.get("source_commit_sha"),
        "deployment_state": manifest.get("deploymentState"),
        "registry_release": manifest.get("registryRelease") or version.get("registry_release"),
    }


def check_identity(rep: Report, evidence: Mapping[str, Any], observed: Mapping[str, Any]) -> None:
    pair = evidence.get("exact_pair")
    if not isinstance(pair, Mapping):
        rep.fail("delivery_truth", "evidence.exact_pair missing")
        return
    for key in ("backend_sha", "frontend_sha"):
        if not SHA40.fullmatch(str(pair.get(key) or "")):
            rep.fail("delivery_truth", f"exact_pair.{key} must be a 40-hex commit SHA")
    if not str(pair.get("registry_release") or "").strip():
        rep.fail("delivery_truth", "exact_pair.registry_release missing")
    plugins = pair.get("plugin_artifacts")
    if not isinstance(plugins, list) or not plugins or not all(
            isinstance(p, Mapping) and SHA256.fullmatch(str(p.get("digest_sha256") or "")) and p.get("plugin_id")
            for p in plugins):
        rep.fail("delivery_truth", "exact_pair.plugin_artifacts needs >=1 {plugin_id, digest_sha256}")
    if observed.get("frontend_sha") != pair.get("frontend_sha"):
        rep.fail("delivery_truth", "hosted FE manifest SHA differs from evidence exact_pair.frontend_sha")
    if observed.get("backend_sha") != pair.get("backend_sha") or observed.get("bff_version_sha") != pair.get("backend_sha"):
        rep.fail("delivery_truth", "hosted BFF identity differs from evidence exact_pair.backend_sha")
    if observed.get("registry_release") and observed["registry_release"] != pair.get("registry_release"):
        rep.fail("delivery_truth", "hosted Registry release differs from evidence exact_pair.registry_release")
    if observed.get("deployment_state") not in {"accepted", "functional-accepted", "deployed"}:
        rep.fail("delivery_truth", f"deploymentState={observed.get('deployment_state')!r} is not a deployed state")


def delivery_states(evidence: Mapping[str, Any], observed: Mapping[str, Any], area_failed: bool) -> dict[str, str]:
    """Merged / deployed / accepted are separate; none implies another."""
    merged = evidence.get("merged") if isinstance(evidence.get("merged"), Mapping) else {}
    prs = merged.get("pull_requests")
    merged_ok = isinstance(prs, list) and bool(prs) and all(
        isinstance(p, Mapping) and p.get("merged") is True and SHA40.fullmatch(str(p.get("merge_commit") or ""))
        for p in prs)
    pair = evidence.get("exact_pair") if isinstance(evidence.get("exact_pair"), Mapping) else {}
    deployed_ok = bool(pair) and observed.get("backend_sha") == pair.get("backend_sha") \
        and observed.get("frontend_sha") == pair.get("frontend_sha") \
        and observed.get("bff_version_sha") == pair.get("backend_sha")
    return {
        "merged": "yes" if merged_ok else "no",
        "deployed": "yes" if deployed_ok else "no",
        "accepted": "yes" if (merged_ok and deployed_ok and not area_failed) else "no",
    }


# --------------------------------------------------------------------------- per-area evidence

def _area_entry(rep: Report, evidence: Mapping[str, Any], area: str) -> Mapping[str, Any] | None:
    entry = (evidence.get("areas") or {}).get(area)
    if not isinstance(entry, Mapping):
        rep.fail(area, "no evidence entry")
        return None
    if entry.get("result") != "passed":
        rep.fail(area, f"result={entry.get('result')!r}, expected 'passed'")
    observed_at = _ts(entry.get("observed_at"))
    if observed_at is None:
        rep.fail(area, "observed_at must be a timezone-aware timestamp")
    elif not -300 <= (_now() - observed_at).total_seconds() <= MAX_AGE_SECONDS:
        rep.fail(area, "evidence is outside the freshness window")
    pair = entry.get("exact_pair")
    top = evidence.get("exact_pair") or {}
    if not isinstance(pair, Mapping) or any(pair.get(k) != top.get(k) for k in ("backend_sha", "frontend_sha", "registry_release")):
        rep.fail(area, "area evidence is not bound to the exact FE/BFF/Registry identity")
    refs = entry.get("evidence_refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs):
        rep.fail(area, "evidence_refs (run ids / probe outputs) required; prose is not evidence")
    return entry


def _require_keys(rep: Report, area: str, entry: Mapping[str, Any], field: str, keys: tuple[str, ...]) -> None:
    block = entry.get(field)
    if not isinstance(block, Mapping):
        rep.fail(area, f"{field} missing")
        return
    for key in keys:
        value = block.get(key)
        if not (value is True or (isinstance(value, Mapping) and value.get("passed") is True)):
            rep.fail(area, f"{field}.{key} not proven (must be true or {{passed:true}})")


def check_areas(rep: Report, evidence: Mapping[str, Any]) -> None:
    for area in AREAS:
        entry = _area_entry(rep, evidence, area)
        if entry is None:
            continue
        if area == "plugin_runtime":
            _require_keys(rep, area, entry, "d1_trace", PLUGIN_TRACE)
            _require_keys(rep, area, entry, "cases", ("lifecycle", "data", "cleanup", "private_access", "pinned_artifacts"))
        elif area == "library_experience":
            _require_keys(rep, area, entry, "assets", LIBRARY_ASSET_KINDS)
            _require_keys(rep, area, entry, "journeys", LIBRARY_JOURNEYS[:5])
            _require_keys(rep, area, entry, "flows", ("personal_collection", "search", "save_reuse", "share_publish",
                                                       "install", "export_import", "recipient_binding"))
        elif area == "version_lifecycle":
            _require_keys(rep, area, entry, "journeys", LIBRARY_JOURNEYS[5:7])
            _require_keys(rep, area, entry, "flows", ("immutable_pins", "no_silent_upgrade", "upgrade_preview_apply",
                                                       "rollback", "deprecation", "access_withdrawal", "revocation"))
        elif area == "workspace_lifecycle":
            lenses = entry.get("strategy_lenses")
            if not isinstance(lenses, list) or len({str(x) for x in lenses}) < 2:
                rep.fail(area, "needs >=2 distinct strategy lenses on the same proposal/preview/apply/revision path")
            _require_keys(rep, area, entry, "flows", ("library_template_same_path", "no_unsolicited_mutation"))
        elif area == "product_boundaries":
            _require_keys(rep, area, entry, "negative_controls", (
                "no_refresh_via_openclaw_mcp", "no_source_access_escalation", "no_internal_identity_leak_ui",
                "no_internal_identity_leak_errors", "no_internal_identity_leak_plugins", "no_internal_identity_leak_shared_recipes"))
            _require_keys(rep, area, entry, "journeys", LIBRARY_JOURNEYS[1:3] + LIBRARY_JOURNEYS[7:8])
        elif area == "canonical_contracts":
            _require_keys(rep, area, entry, "checks", ("checksum_agreement_fe_bff_openclaw", "old_recipe_compat",
                                                        "unsupported_version_explicit"))
        elif area == "data_and_calculation":
            _require_keys(rep, area, entry, "checks", ("source_query_identity_fe_be_cache", "per_bar_pit", "null_vs_zero",
                                                        "factor_parity_versioned", "cold_request_bounds"))
        elif area == "vega_lite":
            _require_keys(rep, area, entry, "checks", ("adapter", "composition_selection_widgets", "csp_allowlist",
                                                        "resize_cleanup", "measured_budget"))
        elif area == "resource_operation":
            _require_keys(rep, area, entry, "checks", ("normalized_sql_index_counts", "indexed_plans", "concurrent_tenants",
                                                        "migration_backfill", "cleanup_quota", "factor_cpu_queue_bounds",
                                                        "per_route_renderer_build_costs"))
            _require_keys(rep, area, entry, "journeys", LIBRARY_JOURNEYS[8:])
        else:
            _require_keys(rep, area, entry, "checks", ("complete",))
        rep.ok(area)


# --------------------------------------------------------------------------- budgets, storage manifest, retirement

def check_writer_budget(rep: Report, evidence: Mapping[str, Any]) -> None:
    area = "resource_operation"
    block = evidence.get("writer_budget")
    if not isinstance(block, Mapping):
        rep.fail(area, "writer_budget measurements missing (doc 06 §10)")
        return
    load = block.get("hosted_active_users")
    if not isinstance(load, int) or isinstance(load, bool) or load < 0:
        rep.fail(area, "writer_budget.hosted_active_users (actual count) required")
    measured = block.get("measured")
    overrides = block.get("ceiling_override") or {}
    if not isinstance(measured, Mapping):
        rep.fail(area, "writer_budget.measured missing")
        return
    for key, ceiling in WRITER_CEILINGS.items():
        value = measured.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            rep.fail(area, f"writer_budget.measured.{key} must be a non-negative number (measured, not assumed)")
            continue
        limit = ceiling
        override = overrides.get(key) if isinstance(overrides, Mapping) else None
        if override is not None:
            if not (isinstance(override, Mapping) and isinstance(override.get("ceiling"), (int, float))
                    and str(override.get("evidence_ref") or "").strip()):
                rep.fail(area, f"ceiling_override.{key} needs ceiling and evidence_ref")
                continue
            limit = override["ceiling"]
        if value > limit:
            rep.fail(area, f"{key}={value} exceeds ceiling {limit}")


def check_storage_manifest(rep: Report, evidence: Mapping[str, Any], manifest_path: Path) -> None:
    area = "resource_operation"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        rep.fail(area, f"storage-manifest.json unreadable: {exc}")
        return
    entries = [e for e in manifest.get("entries", []) if isinstance(e, Mapping)]
    library = [e for e in entries if e.get("task") == LIBRARY_STORAGE_MARKER or "library_pg.py" in json.dumps(e)]
    if not library:
        rep.fail(area, "no Library writer registered in storage-manifest.json")
    for entry in library:
        if entry.get("bound_status") != "bounded":
            rep.fail(area, f"storage-manifest Library entry bound_status={entry.get('bound_status')!r}")
        for key in ("cap", "cleanup", "growth_per_day", "owner"):
            if not str(entry.get(key) or "").strip():
                rep.fail(area, f"storage-manifest Library entry lacks {key}")
    declared = evidence.get("storage_manifest")
    if isinstance(declared, Mapping):
        sha = str(declared.get("manifest_sha256") or "")
        actual = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            rep.fail(area, "evidence.storage_manifest.manifest_sha256 must be 64-hex")
        elif sha != actual:
            rep.fail(area, "evidence.storage_manifest.manifest_sha256 differs from actual manifest SHA-256")
    if not isinstance(declared, Mapping) or declared.get("registered") is not True \
            or not str(declared.get("manifest_sha256") or "") or not SHA40.fullmatch(str(declared.get("commit") or "")):
        rep.fail(area, "evidence.storage_manifest must state registered=true with manifest_sha256 and commit")


def check_retirement(rep: Report, evidence: Mapping[str, Any]) -> None:
    area = "canonical_entry_points_retirement"
    ledger = evidence.get("retirement_ledger")
    if not isinstance(ledger, Mapping):
        rep.fail(area, "retirement_ledger missing (doc 07 §6)")
        return
    for row in RETIREMENT_ROWS:
        item = ledger.get(row)
        if not isinstance(item, Mapping):
            rep.fail(area, f"{row}: no ledger row")
            continue
        if item.get("disposition") not in RETIREMENT_CLOSED:
            rep.fail(area, f"{row}: disposition={item.get('disposition')!r}; retirement is not complete")
        if not SHA40.fullmatch(str(item.get("evidence_commit") or "")) or not str(item.get("owner_task") or "").strip() \
                or not item.get("caller_trace"):
            rep.fail(area, f"{row}: needs owner_task, caller_trace and evidence_commit")
        if item.get("remaining_active_writers") not in (0, [], None) or item.get("deferred_to_future_cleanup"):
            rep.fail(area, f"{row}: obsolete writer/alias still active or deferred to unnamed cleanup")
    for row in KEEP_ROWS:
        item = ledger.get(row)
        if not isinstance(item, Mapping) or not str(item.get("disposition", "")).startswith("KEEP"):
            rep.fail(area, f"{row}: must be recorded as KEEP/KEEP_EXTEND, not deleted")


# --------------------------------------------------------------------------- driver

def verify(evidence: Mapping[str, Any], observed: Mapping[str, Any], *, manifest_path: Path = STORAGE_MANIFEST) -> dict[str, Any]:
    rep = Report()
    if evidence.get("schema_version") != EVIDENCE_SCHEMA:
        rep.fail("delivery_truth", f"evidence schema_version must be {EVIDENCE_SCHEMA}")
    check_identity(rep, evidence, observed)
    check_areas(rep, evidence)
    check_writer_budget(rep, evidence)
    check_storage_manifest(rep, evidence, manifest_path)
    check_retirement(rep, evidence)
    for area in AREAS:
        rep.areas.setdefault(area, {"status": "failed", "problems": ["not evaluated"]})
    failed = bool(rep.problems)
    states = delivery_states(evidence, observed, failed)
    if states["merged"] != "yes":
        rep.fail("delivery_truth", "evidence.merged lacks merged pull_requests with 40-hex merge_commit")
        failed = True
    return {
        "schema_version": SCHEMA, "task_id": TASK_ID, "verified_at": _now().isoformat().replace("+00:00", "Z"),
        "overall_status": "failed" if failed else "passed",
        "delivery_states": states,
        "observed": dict(observed),
        "areas": rep.areas,
        "problems": rep.problems,
    }


def main(argv: list[str] | None = None, *, fetch: Fetch = _fetch_json) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fe-url", required=False)
    parser.add_argument("--bff-url", required=False)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--storage-manifest", type=Path, default=STORAGE_MANIFEST)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not args.fe_url or not args.bff_url:
        print("--fe-url and --bff-url are required", file=sys.stderr)
        return 2
    for url in (args.fe_url, args.bff_url):
        if not url.startswith("https://"):
            print(f"refusing non-https origin: {url}", file=sys.stderr)
            return 2
    if not args.evidence.is_file():
        print(json.dumps({"overall_status": "pending", "reason": f"evidence file absent: {args.evidence}",
                          "delivery_states": {"merged": "unknown", "deployed": "unknown", "accepted": "no"}}))
        return SKIP_EXIT
    try:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        if isinstance(evidence, Mapping) and evidence.get("status") == "pending":
            print(json.dumps({"overall_status": "pending", "reason": evidence.get("reason", "evidence pending"),
                              "delivery_states": {"merged": "unknown", "deployed": "unknown", "accepted": "no"}}))
            return SKIP_EXIT
        observed = observe_deployment(args.fe_url, args.bff_url, fetch)
    except (OSError, json.JSONDecodeError, urllib.error.URLError, TimeoutError) as exc:
        print(f"cannot observe: {exc}", file=sys.stderr)
        return 1
    if not isinstance(evidence, Mapping):
        print("evidence must be a JSON object", file=sys.stderr)
        return 1
    report = verify(evidence, observed, manifest_path=args.storage_manifest)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["overall_status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
