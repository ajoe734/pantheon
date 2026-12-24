#!/usr/bin/env python3
"""Read-only hosted acceptance probe for Agora Visualization v2.2 (R2: live assertions + ancestry-anchored evidence).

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
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "AGORA-VIZ-PROGRAM-HOSTED-ACCEPTANCE-20261207"
SCHEMA = "pantheon.agora.viz-v22-hosted-acceptance.v1"
EVIDENCE_SCHEMA = "pantheon.agora.viz-v22-hosted-evidence.v1"
R2_TASK_ID = "AGORA-VIZ-R2-LIVE-PROBE-UPGRADE-20261209"
# Evidence artifact owned by the downstream real-journey task; absent/pending => exit 77 once live checks pass.
PROGRAM_EVIDENCE_TASK_ID = "AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208"
DEFAULT_EVIDENCE = REPO_ROOT / "docs" / "deployment" / "evidence" / PROGRAM_EVIDENCE_TASK_ID / "evidence.json"
STORAGE_MANIFEST = REPO_ROOT / "docs" / "operations" / "storage-manifest.json"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
ARTIFACT_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
SKIP_EXIT = 77
FUTURE_SKEW_SECONDS = 300  # evidence is revision-anchored proof, not a ticking clock: only future stamps are rejected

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
# (status, lower-cased headers, body) for a read-only GET; never raises on HTTP error statuses.
RawFetch = Callable[[str], "tuple[int, Mapping[str, str], bytes]"]
# (tested_sha, live_sha, repo_key) -> tested is ancestor-or-equal of live; None = unknown.
# repo_key is "frontend_sha" (ajoe734/execute-plans) or "backend_sha" (this repository): they are different repos.
Ancestry = Callable[[str, str, str], "bool | None"]

CSP_REQUIRED = {
    "script-src": ("https://apis.google.com", "https://www.gstatic.com/recaptcha/", "https://www.google.com/recaptcha/"),
    "connect-src": ("https://identitytoolkit.googleapis.com", "https://securetoken.googleapis.com",
                    "https://www.googleapis.com", "https://*.firebaseapp.com"),
    "frame-src": ("https://accounts.google.com", "https://*.firebaseapp.com", "https://www.google.com/recaptcha/"),
}
# Directives that must exist so Vega (interpreter, no eval) and sandboxed plugins stay confined.
CSP_REQUIRED_DIRECTIVES = ("default-src", "script-src", "worker-src", "object-src", "base-uri", "frame-ancestors")
# Read-only Agora routes: unauthenticated requests must be refused (fail-closed), never served or 5xx.
AGORA_FAIL_CLOSED_ROUTES = ("/bff/agora/widget-runtime/status", "/bff/agora/workshops", "/bff/agora/journal")


def _fetch_json(url: str) -> Mapping[str, Any]:
    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Cache-Control": "no-cache",
        "User-Agent": "pantheon-agora-viz-v22-acceptance/1"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https only, validated by caller
        return json.loads(response.read().decode("utf-8"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any):  # noqa: D401 - surface redirects as statuses
        return None


def _fetch_raw(url: str) -> "tuple[int, Mapping[str, str], bytes]":
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache",
                                                    "User-Agent": "pantheon-agora-viz-v22-acceptance/1"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=30) as response:  # noqa: S310 - https only
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read(4 * MIB)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read(64 * KIB)


def _git_is_ancestor(repo: Path, tested: str, live: str) -> "bool | None":
    try:
        proc = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", tested, live],
                              capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    return None  # object missing (shallow clone / unfetched / wrong repo) -> unknown, caller fails closed


def make_git_ancestry(be_repo: Path = REPO_ROOT, fe_repo: "Path | None" = None) -> Ancestry:
    """Ancestry resolver using the right repository per SHA kind; no FE checkout => only exact equality is provable."""
    def ancestry(tested: str, live: str, key: str) -> "bool | None":
        if tested == live:
            return True
        repo = fe_repo if key == "frontend_sha" else be_repo
        return None if repo is None else _git_is_ancestor(repo, tested, live)
    return ancestry


_git_ancestry = make_git_ancestry()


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

# Published provenance must stay stable across runner reads and verifier replay.
OBSERVED_PROVENANCE = ("pair_id", "profile", "registry_release_sha256", "bff_base_url", "bff_commit_evidence")


def one_claim(conflicts: list[str], label: str, *fields: tuple[Mapping[str, Any], str]) -> Any:
    """Only absent aliases may be ignored. Explicit nulls and blank claims invalidate the observation."""
    supplied = [doc[key] for doc, key in fields if key in doc]
    if any(not isinstance(x, str) or not x.strip() for x in supplied):
        conflicts.append(f"invalid {label} claim (expected a nonblank string)")
    distinct = sorted({str(x) for x in supplied})
    if len(distinct) > 1:
        conflicts.append(f"served documents publish contradictory {label} values {distinct!r}")
    return supplied[0] if supplied else None


def plugin_identities(raw: Any, conflicts: list[str] | None = None) -> list[dict[str, Any]]:
    """Normalise a plugin list to ``{plugin_id, plugin_version, artifact_digest}`` rows (missing fields stay ``None``).

    Disagreeing spellings, missing or malformed pins and one plugin version pinned to two digests are appended
    to ``conflicts``."""
    conflicts = [] if conflicts is None else conflicts
    rows: list[dict[str, Any]] = []
    pins: dict[tuple[str, str], str] = {}
    if raw is not None and not isinstance(raw, list):
        conflicts.append("published plugin artifact list is not a list")
    for p in raw if isinstance(raw, list) else []:
        m = p if isinstance(p, Mapping) else {}
        row = {key: one_claim(conflicts, f"{key}/{alias}", (m, key), (m, alias)) for key, alias in (
            ("plugin_id", "pluginId"), ("plugin_version", "pluginVersion"), ("artifact_digest", "artifactDigest"))}
        rows.append(row)
        plugin_id, version, digest = row.values()
        named = True
        for key, value in (("plugin_id", plugin_id), ("plugin_version", version)):
            if not isinstance(value, str) or not value.strip():
                conflicts.append(f"plugin artifact {key} {value!r} is not a nonblank string")
                named = False
        if not ARTIFACT_DIGEST.fullmatch(str(digest)):
            conflicts.append(f"plugin artifact artifact_digest {digest!r} is not sha256:<64-hex>")
        elif named and pins.setdefault((plugin_id, version), digest) != digest:
            conflicts.append(f"plugin {plugin_id} {version} is pinned to different digests")
    return rows


PLUGIN_MANIFEST_VERSION = "plugin_build_manifest.v2"


def parse_plugin_manifest(document: Any) -> list[dict[str, Any]]:
    """One identity row per artifact of the FE build manifest; malformed or ambiguous ones raise.

    Each artifact is a ``PluginArtifactManifestV1``; its digest is the BFF's canonical one over the whole
    approved graph (SD_FREEZE_PLUGIN_RUNTIME §2.1)."""
    if not isinstance(document, Mapping) or document.get("manifest_version") != PLUGIN_MANIFEST_VERSION:
        raise ValueError(f"not a {PLUGIN_MANIFEST_VERSION} document")
    artifacts = document.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise ValueError("artifacts must be a non-empty list")
    # Imported on use: release probes extract scripts/ without services/, and only this path needs it.
    bff_root = str(REPO_ROOT / "services" / "control-plane" / "bff")
    if bff_root not in sys.path:
        sys.path.append(bff_root)
    from agora.widget_runtime_records import compute_artifact_digest

    rows: list[dict[str, Any]] = []
    for index, artifact in enumerate(artifacts):
        try:
            digest = compute_artifact_digest(artifact)
        except ValueError as exc:
            raise ValueError(f"artifacts[{index}] {exc}") from exc
        rows.append({"plugin_id": artifact["plugin_id"], "plugin_version": artifact["plugin_version"],
                     "artifact_digest": digest})
    conflicts: list[str] = []
    plugin_identities(rows, conflicts)
    if conflicts:
        raise ValueError(conflicts[0])
    return rows


def observe_deployment(fe_url: str, bff_url: str, fetch: Fetch, *, manifest: Mapping[str, Any] | None = None,
                       version: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Direct read-only observation of the deployed pair (pre-fetched documents are reused, not refetched).

    Facts come only from the two served documents.  Where both publish the same fact and disagree, the
    disagreement is recorded in ``identity_conflicts`` instead of picking one."""
    manifest = manifest if manifest is not None else fetch(f"{fe_url.rstrip('/')}/deployment.json")
    version = version if version is not None else fetch(f"{bff_url.rstrip('/')}/bff/version")
    conflicts: list[str] = []
    release = one_claim(conflicts, "Registry release", (manifest, "registryRelease"), (version, "registry_release"))
    # The BFF publishes explicit nulls for an unreadable or checksum-mismatched Registry; FE cannot stand in for it.
    checksum = version.get("registry_release_sha256")
    registry_failed = ("registry_release" in version and not version["registry_release"]) or (
        "registry_release_sha256" in version and
        (not isinstance(checksum, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", checksum)))
    if registry_failed:
        conflicts.append("/bff/version reports no verified Registry release (unreadable or checksum mismatch)")
    one_claim(conflicts, "/bff/version source commit", (version, "source_commit_sha"), (version, "commit"))
    if version.get("source_commit_known", True) is not True:
        conflicts.append("/bff/version reports its source commit as unknown (source_commit_known is not true)")
    m_plug = plugin_identities(manifest.get("pluginArtifacts"), conflicts)
    v_plug = plugin_identities(version.get("plugin_artifacts"), conflicts)
    if m_plug and v_plug and sorted(map(repr, map(sorted_items, m_plug))) != sorted(map(repr, map(sorted_items, v_plug))):
        conflicts.append("FE manifest pluginArtifacts contradict /bff/version plugin_artifacts")
    for section, nested, primary, alias in (("frontend", "commitSha", "frontendSha", "commit"),
                                             ("bff", "sourceCommitSha", "bffCommit", "bffSourceCommitSha")):
        block = manifest.get(section, {})
        if not isinstance(block, Mapping) or (section in manifest and nested not in block):
            conflicts.append(f"invalid deployment.json {section}.{nested} release identity")
            block = {}
        one_claim(conflicts, f"{section} release SHA", (manifest, primary), (manifest, alias), (block, nested))
    if manifest.get("bffCommitEvidence", True) is not True:
        conflicts.append("deployment.json bffCommitEvidence is not true")
    bff = manifest.get("bff")
    endpoint = None
    if "bffCommitEvidence" in manifest or (isinstance(bff, Mapping) and "baseUrl" in bff):
        declared = bff.get("baseUrl") if isinstance(bff, Mapping) else None
        if isinstance(declared, str) and declared.rstrip("/") == bff_url.rstrip("/"):
            endpoint = declared.rstrip("/")
        else:
            conflicts.append("deployment.json bff.baseUrl does not match the observed BFF endpoint")
    pair_id = one_claim(conflicts, "pair_id", (manifest, "pairId"), (version, "pair_id"))
    profile = one_claim(conflicts, "profile", (manifest, "profile"), (manifest, "deploymentProfile"),
                        (version, "profile"))
    plugins = m_plug or v_plug
    if not plugins:  # no inline identities: the served FE build manifest is the remaining existing source
        try:
            plugins = parse_plugin_manifest(fetch(f"{fe_url.rstrip('/')}/plugin-manifest.json"))
        except (ImportError, OSError, ValueError, urllib.error.URLError, json.JSONDecodeError, KeyError) as exc:
            conflicts.append(f"/plugin-manifest.json rejected: {exc}")
    return {
        "frontend_sha": manifest.get("frontendSha"),
        "backend_sha": manifest.get("bffCommit"),
        "bff_version_sha": version.get("source_commit_sha"),
        "deployment_state": manifest.get("deploymentState"),
        "registry_release": None if registry_failed else release,
        "registry_release_sha256": checksum,
        "bff_base_url": endpoint,
        "bff_commit_evidence": manifest.get("bffCommitEvidence"),
        "plugin_artifacts": plugins,
        "pair_id": pair_id,
        "profile": profile,
        "identity_conflicts": conflicts,
    }


def sorted_items(row: Mapping[str, Any]) -> list[tuple[str, Any]]:
    return sorted(row.items())


def pair_anchor(pair: Mapping[str, Any], observed: Mapping[str, Any], ancestry: Ancestry) -> dict[str, Any]:
    """Inclusion diagnostics only: is the tested revision the hosted revision or its git ancestor?

    Ancestry never grants acceptance; ``exact`` (tested == hosted for both repos) is what acceptance requires."""
    out: dict[str, Any] = {}
    for key in ("frontend_sha", "backend_sha"):
        tested, live = str(pair.get(key) or ""), str(observed.get(key) or "")
        out[key] = ancestry(tested, live, key) if SHA40.fullmatch(tested) and SHA40.fullmatch(live) else False
    out["exact"] = (pair.get("frontend_sha") == observed.get("frontend_sha")
                    and pair.get("backend_sha") == observed.get("backend_sha"))
    return out


def identity_problems(pair: Mapping[str, Any], observed: Mapping[str, Any], ancestry: Ancestry) -> list[str]:
    """Every way the served identities differ from the expected pair; empty only for an exact same-pair match."""
    problems: list[str] = []
    anchor = pair_anchor(pair, observed, ancestry)
    for key, label in (("frontend_sha", "FE"), ("backend_sha", "BFF")):
        tested, live = pair.get(key), observed.get(key)
        if tested != live:
            diag = {True: "an ancestor of the hosted revision", False: "not an ancestor of the hosted revision",
                    None: "ancestry unknown (commit not in the local git history)"}[anchor[key]]
            problems.append(f"hosted {label} {key} {live!r} is not the tested {tested!r} ({diag}); "
                            "descendants and ancestors are not the accepted pair")
    if observed.get("bff_version_sha") != observed.get("backend_sha"):
        problems.append("hosted /deployment.json bffCommit differs from /bff/version source_commit_sha")
    expected_rel, live_rel = pair.get("registry_release"), observed.get("registry_release")
    if not isinstance(live_rel, str) or not live_rel.strip():
        problems.append("no Registry release observed on the served pair")
    elif live_rel != expected_rel:
        problems.append(f"hosted Registry release {live_rel!r} differs from evidence exact_pair.registry_release {expected_rel!r}")
    problems.extend(str(c) for c in observed.get("identity_conflicts") or [])
    seen = plugin_identities(observed.get("plugin_artifacts"), problems)
    want = plugin_identities(pair.get("plugin_artifacts"), problems)
    if not seen:
        problems.append("no plugin artifact identities observed on the served pair")
    else:
        if sorted(map(repr, map(sorted_items, seen))) != sorted(map(repr, map(sorted_items, want))):
            problems.append("served plugin artifact identities/digests differ from evidence exact_pair.plugin_artifacts")
    if observed.get("deployment_state") not in ("accepted", "functional-accepted", "deployed"):
        problems.append(f"deploymentState={observed.get('deployment_state')!r} is not a deployed state")
    return problems


def check_identity(rep: Report, evidence: Mapping[str, Any], observed: Mapping[str, Any],
                   ancestry: Ancestry = _git_ancestry) -> None:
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
    if not isinstance(plugins, list) or not plugins:  # row contents are judged by identity_problems
        rep.fail("delivery_truth", "exact_pair.plugin_artifacts needs >=1 {plugin_id, plugin_version, artifact_digest}")
    for problem in identity_problems(pair, observed, ancestry):
        rep.fail("delivery_truth", problem)
    record = evidence.get("observed_identity")
    if not isinstance(record, Mapping):
        rep.fail("delivery_truth", "evidence.observed_identity record missing")
        return
    for problem in identity_problems(pair, record, ancestry):
        rep.fail("delivery_truth", f"recorded observation: {problem}")
    drift = record.get("drift")
    if drift not in (None, []):  # recorded repeat-read drift is contradictory evidence whatever the summary flags say
        rows = drift if isinstance(drift, list) else [drift]
        rep.fail("delivery_truth", f"recorded observation carries {len(rows)} drifted repeat read(s); "
                                   "served identities were not stable across reads")
        for row in rows:
            for problem in identity_problems(pair, row, ancestry) if isinstance(row, Mapping) else ["malformed drift entry"]:
                rep.fail("delivery_truth", f"recorded drift: {problem}")
    for key in OBSERVED_PROVENANCE:
        if type(record.get(key)) is not type(observed.get(key)) or record.get(key) != observed.get(key):
            rep.fail("delivery_truth", f"recorded observation {key} {record.get(key)!r} "
                                       f"differs from served {observed.get(key)!r}")


def delivery_states(evidence: Mapping[str, Any], observed: Mapping[str, Any], area_failed: bool,
                    ancestry: Ancestry = _git_ancestry) -> dict[str, str]:
    """Merged / deployed / accepted are separate; none implies another.

    ``deployed`` = the served FE/BFF are exactly the tested pair; ``accepted`` additionally needs the Registry
    release and plugin identities to match and every proof area to pass."""
    merged = evidence.get("merged") if isinstance(evidence.get("merged"), Mapping) else {}
    prs = merged.get("pull_requests")
    merged_ok = isinstance(prs, list) and bool(prs) and all(
        isinstance(p, Mapping) and p.get("merged") is True and SHA40.fullmatch(str(p.get("merge_commit") or ""))
        for p in prs)
    pair = evidence.get("exact_pair") if isinstance(evidence.get("exact_pair"), Mapping) else {}
    anchor = pair_anchor(pair, observed, ancestry) if pair else {}
    deployed_ok = bool(pair) and anchor.get("exact") is True \
        and bool(SHA40.fullmatch(str(observed.get("backend_sha") or ""))) \
        and observed.get("bff_version_sha") == observed.get("backend_sha")
    identity_ok = deployed_ok and not identity_problems(pair, observed, ancestry)
    return {
        "merged": "yes" if merged_ok else "no",
        "deployed": "yes" if deployed_ok else "no",
        "accepted": "yes" if (merged_ok and identity_ok and not area_failed) else "no",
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
    elif (_now() - observed_at).total_seconds() < -FUTURE_SKEW_SECONDS:
        rep.fail(area, "observed_at is in the future")
    pair = entry.get("exact_pair")
    top = evidence.get("exact_pair")
    top = top if isinstance(top, Mapping) else {}
    conflicts: list[str] = []
    if not isinstance(pair, Mapping) or any(pair.get(k) != top.get(k) for k in (
            "backend_sha", "frontend_sha", "registry_release")) or (
            sorted(map(repr, map(sorted_items, plugin_identities(pair.get("plugin_artifacts"), conflicts))))
            != sorted(map(repr, map(sorted_items, plugin_identities(top.get("plugin_artifacts")))))):
        rep.fail(area, "area evidence is not bound to the exact FE/BFF/Registry identity")
    for problem in conflicts:
        rep.fail(area, f"area exact_pair: {problem}")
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
        if isinstance(value, Mapping) and (value.get("skipped") or value.get("blocked") or value.get("pending")
                                           or str(value.get("status") or "passed").lower() != "passed"):
            rep.fail(area, f"{field}.{key} is skipped/blocked/not passed ({value.get('status')!r}); a pass flag cannot override it")
        elif not (value is True or (isinstance(value, Mapping) and value.get("passed") is True)):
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
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            rep.fail(area, "evidence.storage_manifest.manifest_sha256 must be 64-hex")
        # The recorded SHA documents the manifest the evidence was captured against; later manifest edits are
        # legitimate, so the live registration check above (not byte equality) is the gate.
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


# --------------------------------------------------------------------------- live read-only hosted assertions

def parse_csp(value: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for part in value.split(";"):
        tokens = part.split()
        if tokens:
            out.setdefault(tokens[0].lower(), []).extend(tokens[1:])
    return out


def check_live_csp(headers: Mapping[str, str]) -> list[str]:
    raw = headers.get("content-security-policy")
    if not raw:
        return ["FE response has no Content-Security-Policy header"]
    csp = parse_csp(raw)
    problems = [f"CSP missing directive {d}" for d in CSP_REQUIRED_DIRECTIVES if d not in csp]
    script = [t.lower() for t in csp.get("script-src", csp.get("default-src", []))]
    for bad in ("'unsafe-eval'", "'unsafe-inline'"):
        if bad in script:
            problems.append(f"CSP script-src allows {bad}")
    if "*" in script or any(t in ("http:", "https:", "data:") for t in script):
        problems.append("CSP script-src allows arbitrary remote/data script origins")
    for directive, origins in CSP_REQUIRED.items():
        have = csp.get(directive, [])
        problems += [f"CSP {directive} lacks {o}" for o in origins if o not in have]
    return problems


_ASSET_RE = re.compile(r"""["'(=](/?(?:\./)?assets/[\w./@-]+?\.js)""")


def _asset_url(fe: str, ref: str) -> str:
    return f"{fe}/{ref.lstrip('./').lstrip('/')}"


def check_live_lazy_bundle(fe: str, raw: RawFetch, html: str) -> list[str]:
    entries = _ASSET_RE.findall(html)
    if not entries:
        return ["FE index.html references no /assets/*.js entry bundle"]
    status, _, body = raw(_asset_url(fe, entries[0]))
    if status != 200:
        return [f"FE entry bundle {entries[0]} returned HTTP {status}"]
    chunks = sorted(set(_ASSET_RE.findall(body.decode("utf-8", "replace"))) - set(entries))
    if not chunks:
        return ["FE entry bundle references no lazy /assets/*.js chunk"]
    pick = next((c for c in chunks if re.search(r"vega|plugin|library|agora", c, re.I)), chunks[0])
    status, headers, _ = raw(_asset_url(fe, pick))
    if status != 200:
        return [f"FE lazy chunk {pick} returned HTTP {status}"]
    ctype = headers.get("content-type", "").lower()
    if "javascript" not in ctype:
        return [f"FE lazy chunk {pick} served as {ctype or 'no content-type'}"]
    return []


def live_checks(fe_url: str, bff_url: str, fetch: Fetch, raw: RawFetch,
                manifest_path: Path = STORAGE_MANIFEST, *, manifest: Mapping[str, Any] | None = None,
                version: Mapping[str, Any] | None = None,
                expected: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read-only assertions executed against the live hosted origins on every run.

    With ``expected``, this read's identities are also held to it and returned as ``identity_parity.observed``."""
    fe, bff = fe_url.rstrip("/"), bff_url.rstrip("/")
    results: dict[str, list[str]] = {}
    manifest = manifest if manifest is not None else fetch(f"{fe}/deployment.json")
    version = version if version is not None else fetch(f"{bff}/bff/version")
    ident: list[str] = []
    for key, val in (("frontendSha", manifest.get("frontendSha")), ("bffCommit", manifest.get("bffCommit")),
                     ("source_commit_sha", version.get("source_commit_sha"))):
        if not SHA40.fullmatch(str(val or "")):
            ident.append(f"{key} is not a 40-hex SHA")
    if manifest.get("bffCommit") != version.get("source_commit_sha"):
        ident.append("/deployment.json bffCommit != /bff/version source_commit_sha")
    seen = None
    if expected is not None:
        seen = observe_deployment(fe, bff, fetch, manifest=manifest, version=version)
        ident.extend(identity_problems(expected, seen, lambda *_: None))
    results["identity_parity"] = ident
    status, headers, body = raw(f"{fe}/")
    if status != 200:
        results["csp_baseline"] = [f"FE root returned HTTP {status}"]
        results["lazy_bundle"] = [f"FE root returned HTTP {status}"]
    else:
        results["csp_baseline"] = check_live_csp(headers)
        results["lazy_bundle"] = check_live_lazy_bundle(fe, raw, body.decode("utf-8", "replace"))
    routes: list[str] = []
    for path in AGORA_FAIL_CLOSED_ROUTES:
        code, _, _ = raw(f"{bff}{path}")
        if code not in (401, 403):
            routes.append(f"unauthenticated GET {path} returned HTTP {code}; expected 401/403 (fail closed)")
    results["agora_routes_fail_closed"] = routes
    sm = ["storage manifest missing"]
    if manifest_path.is_file():
        rep = Report()
        check_storage_manifest(rep, {"storage_manifest": {"registered": True, "manifest_sha256": hashlib.sha256(
            manifest_path.read_bytes()).hexdigest(), "commit": "0" * 40}}, manifest_path)
        sm = rep.problems
    results["storage_manifest_library_writer"] = sm
    out: dict[str, Any] = {name: {"status": "failed" if probs else "passed", "problems": probs}
                           for name, probs in results.items()}
    if seen is not None:
        out["identity_parity"]["observed"] = seen
    return out


# --------------------------------------------------------------------------- driver

def verify(evidence: Mapping[str, Any], observed: Mapping[str, Any], *, manifest_path: Path = STORAGE_MANIFEST,
           live: Mapping[str, Any] | None = None, ancestry: Ancestry = _git_ancestry) -> dict[str, Any]:
    rep = Report()
    if evidence.get("schema_version") != EVIDENCE_SCHEMA:
        rep.fail("delivery_truth", f"evidence schema_version must be {EVIDENCE_SCHEMA}")
    check_identity(rep, evidence, observed, ancestry)
    check_areas(rep, evidence)
    check_writer_budget(rep, evidence)
    check_storage_manifest(rep, evidence, manifest_path)
    check_retirement(rep, evidence)
    for area in AREAS:
        rep.areas.setdefault(area, {"status": "failed", "problems": ["not evaluated"]})
    live_failed = [f"live:{k}: {m}" for k, v in (live or {}).items() for m in v.get("problems", [])]
    rep.problems.extend(live_failed)
    failed = bool(rep.problems)
    states = delivery_states(evidence, observed, failed, ancestry)
    if states["merged"] != "yes":
        rep.fail("delivery_truth", "evidence.merged lacks merged pull_requests with 40-hex merge_commit")
        failed = True
    # Single formal success contract: "accepted" only when nothing failed AND delivery_states.accepted == "yes".
    # A clean problem list with a non-accepted state is a contradiction and stays failed.
    if not failed and states.get("accepted") != "yes":
        rep.fail("delivery_truth", f"delivery_states.accepted={states.get('accepted')!r} contradicts a clean verification")
        failed = True
    return {
        "schema_version": SCHEMA, "task_id": TASK_ID, "verified_at": _now().isoformat().replace("+00:00", "Z"),
        "overall_status": "failed" if failed else "accepted",
        "delivery_states": states,
        "observed": dict(observed),
        "live_assertions": dict(live or {}),
        "areas": rep.areas,
        "problems": rep.problems,
    }


def is_accepted(report: Mapping[str, Any]) -> bool:
    """The only success predicate shared by verifier and proof runner."""
    states = report.get("delivery_states")
    return (report.get("overall_status") == "accepted" and not report.get("problems")
            and isinstance(states, Mapping) and states.get("accepted") == "yes")


def _other_release_pair(evidence: Mapping[str, Any], observed: Mapping[str, Any]
                        ) -> "tuple[dict[str, str], dict[str, Any]] | None":
    """(evidence pair, observed pair) when a well-formed document names another FE or BFF revision, else None.

    Malformed documents, a wrong schema and an identical pair return None so verify() judges them (exit 1)."""
    if evidence.get("schema_version") != EVIDENCE_SCHEMA:
        return None
    pair = evidence.get("exact_pair")
    if not isinstance(pair, Mapping):
        return None
    tested = {k: pair.get(k) for k in ("frontend_sha", "backend_sha")}
    if not all(isinstance(x, str) and SHA40.fullmatch(x) for x in tested.values()):
        return None
    live = {k: observed.get(k) for k in ("frontend_sha", "backend_sha")}
    if tested == live:
        return None
    return {k: str(x) for k, x in tested.items()}, live


def main(argv: list[str] | None = None, *, fetch: Fetch = _fetch_json, raw: RawFetch = _fetch_raw,
         ancestry: Ancestry | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fe-url", required=False)
    parser.add_argument("--bff-url", required=False)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--fe-repo", type=Path, default=Path(os.environ["ACCEPTANCE_FE_REPO"])
                        if os.environ.get("ACCEPTANCE_FE_REPO") else None,
                        help="local checkout of the frontend repo (ajoe734/execute-plans) for FE ancestry")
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
    try:
        manifest = fetch(f"{args.fe_url.rstrip('/')}/deployment.json")
        version = fetch(f"{args.bff_url.rstrip('/')}/bff/version")
        observed = observe_deployment(args.fe_url, args.bff_url, fetch, manifest=manifest, version=version)
        live = live_checks(args.fe_url, args.bff_url, fetch, raw, args.storage_manifest,
                           manifest=manifest, version=version)
    except (OSError, json.JSONDecodeError, urllib.error.URLError, TimeoutError) as exc:
        print(f"cannot observe: {exc}", file=sys.stderr)
        return 1
    live_problems = [f"{k}: {m}" for k, v in live.items() for m in v["problems"]]
    pending_reason = None
    held_status = "pending"
    evidence: Any = None
    if not args.evidence.is_file():
        pending_reason = f"evidence file absent: {args.evidence}"
    else:
        try:
            evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"cannot read evidence: {exc}", file=sys.stderr)
            return 1
        if isinstance(evidence, Mapping) and evidence.get("status") in ("pending", "blocked"):
            held_status = evidence["status"]  # branch on status alone; a missing reason never grants acceptance
            pending_reason = evidence.get("reason") or f"evidence {held_status}"
    if pending_reason is not None:
        # Live assertions still ran: a hosted regression is a hard failure; absent evidence only withholds acceptance.
        print(json.dumps({"overall_status": "failed" if live_problems else held_status, "reason": pending_reason,
                          "live_assertions": live, "problems": live_problems,
                          "delivery_states": {"merged": "unknown", "deployed": "unknown", "accepted": "no"}}))
        return 1 if live_problems or held_status == "blocked" else SKIP_EXIT
    if not isinstance(evidence, Mapping):
        print("evidence must be a JSON object", file=sys.stderr)
        return 1
    other = _other_release_pair(evidence, observed)
    if other is not None and not live_problems:
        # Well-formed evidence proves another release: this release is unverified, not failed. Never accepted.
        print(json.dumps({"overall_status": "pending", "reason": "evidence_for_other_release",
                          "evidence_pair": other[0], "observed_pair": other[1],
                          "live_assertions": live, "problems": [],
                          "delivery_states": {"merged": "unknown", "deployed": "unknown", "accepted": "no"}}))
        return SKIP_EXIT
    report = verify(evidence, observed, manifest_path=args.storage_manifest, live=live,
                    ancestry=ancestry or make_git_ancestry(REPO_ROOT, args.fe_repo))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if is_accepted(report) else 1


if __name__ == "__main__":
    sys.exit(main())
