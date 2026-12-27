#!/usr/bin/env python3
"""Reduce authorized, already captured owner reads on stdin to DEV-3 JSON on stdout.

Supply --authorized --tenant-id TENANT. See the DEV-5 evidence manifest for
capture fields. The collector must supply independent raw and scoped totals.
Only the DEV-4 probe judges agreement with the viewer.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    # Importing the directory predicates initializes a store whose constructor
    # ensures its parent exists. Use the existing cwd, never a runtime data dir.
    # Served persona inputs come from the HTTP owner and Postgres, never local files.
    os.environ["BFF_DATA_DIR"] = "."

if not __package__:
    # Direct execution puts scripts/ on the path, but the persona classifiers
    # live under services/. Resolve both from this checkout regardless of cwd.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import verify_research_alpha_owner_reads as check


SOURCES = {
    "tasks": "/api/research-orchestrator/tasks",
    "runs": "/api/research-orchestrator/runs",
    "entries": "/api/research-orchestrator/alpha-replication/entries",
    "personas": "persona_directory",
}
ENTRY_FIELDS = (
    "admission_id", "tenant_id", "strategy_id", "strategy_spec_id", "approval_decision_id",
    "status", "admission_status", "queue_status", "experiment_task_id", "experiment_run_ids",
    "authority_task_id", "authority_run_ids",
)
MAX_CAPTURE_BYTES = 64 * 1024 * 1024
MAX_EXPORT_BYTES = 8 * 1024 * 1024  # DEV-4 _owner_export


def _capture(raw, name, tenant):
    fields = {"source", "tenant_id", "captured_at", "http_status", "request", "total", "body"}
    unscoped = name in ("tasks", "runs")
    if unscoped:
        fields.add("export_total")
        if isinstance(raw, dict) and "source_total" in raw:
            fields.add("source_total")
    # A tenant-scoped owner read cannot show unstamped rows, so it reports their count itself.
    reported_excluded = name == "tasks" and isinstance(raw, dict) and "excluded_unscoped_count" in raw
    if reported_excluded:
        fields.add("excluded_unscoped_count")
    check.require(isinstance(raw, dict) and set(raw) == fields and raw["source"] == SOURCES[name]
                  and raw["tenant_id"] == tenant and raw["request"] == {}, name + ".source")
    body = check.rows(raw["body"], name)
    check.require(check.number(raw["total"], name) == len(body), name + ".total")
    total = check.number(raw["export_total"], name) if unscoped else raw["total"]
    check.require(total > 0, name + ".empty")
    if "source_total" in fields:
        # Pre-filter source count from the scoped read: never below the tenant's own count.
        check.require(check.number(raw["source_total"], name) >= total, name + ".source_total")
    if reported_excluded:
        check.number(raw["excluded_unscoped_count"], name)
    return {k: raw[k] for k in ("tenant_id", "captured_at", "http_status", "request")} | {
        "total": total, "body": [],
    }


def _pick(row, *fields):
    check.require(isinstance(row, dict), "record")
    result = {k: row[k] for k in fields if k in row}
    check.require(all(v is None or isinstance(v, str) for v in result.values()), "scalar_field")
    return result


def _gate(row, out):
    if "replication_gate" in row:
        gate = row["replication_gate"]
        out["replication_gate"] = None if gate is None else {"passed": check.gate_passed(row)}


def _lineage(row, out, owner):
    if "dataset_lineage" not in row:
        return
    lineage = row["dataset_lineage"]
    if lineage is None:
        out["dataset_lineage"] = None
        return
    check.require(isinstance(lineage, dict), "dataset_lineage")
    # Validate before redaction. Lineage must never supply the row's owner.
    check.require(check.tenant_stamp(lineage) in (None, owner), "conflicting_tenant")
    reduced = _pick(lineage, "persona_id")
    if "persona_ids" in lineage:
        reduced["persona_ids"] = lineage["persona_ids"]
    check.lineage_ids({"dataset_lineage": reduced}, {})
    out["dataset_lineage"] = reduced


def _research_row(row, *, task, owner):
    check.require(not {"is_non_real", "latest_run", "run_count"} & row.keys(), "viewer_projection")
    out = _pick(row, "id", "task_id", "status", "created_at", "data_scope")
    for key in ("tenant_id", "tenantId"):
        if row.get(key) is not None:
            out[key] = row[key]
    if task:
        out.update(_pick(row, "task_type"))
        if "constraints" in row:
            out["constraints"] = _pick(row["constraints"], "data_scope")
            if row["constraints"].get("tenant_id") is not None:
                out["constraints"]["tenant_id"] = row["constraints"]["tenant_id"]
        else:
            # Only imitation intake and query-plan projections omit this block.
            # DEV-3 needs a scope map, but ownership stays on the original row.
            tenant = check.identifier(row.get("tenant_id"), "tasks.tenant_id")
            if row.get("task_type") == "rapid_eval":
                metadata = row.get("metadata")
                check.require(isinstance(metadata, dict) and metadata.get("policy_learning_handoff") is True
                              and isinstance(metadata.get("dataset_lineage"), dict), "tasks.constraints")
                candidate = check.identifier(metadata.get("candidate_id"), "tasks.candidate_id")
                check.require(row.get("task_id") == f"rtask-exp-{candidate}", "tasks.candidate_id")
            else:
                plan = row.get("query_plan")
                check.require(row.get("task_type") == "collector_query_plan" and isinstance(plan, dict)
                              and plan.get("schema_version") == "collector_query_plan.v1"
                              and plan.get("tenant_id") == tenant, "tasks.constraints")
                check.tenant_stamp(row, plan)
            out["constraints"] = {}
        if "title" in row:
            marker = "ACCEPTANCE TEST"
            title = _pick(row, "title")["title"] or ""
            out["title"] = marker if title.strip().upper().startswith(marker) else None
    else:
        out.update(_pick(row, "run_id", "adapter", "dispatch_mode", "requested_mode", "updated_at"))
        if "parameters" in row:
            params = _pick(row["parameters"], "data_scope")
            for key in ("tenant_id", "tenantId"):
                if row["parameters"].get(key) is not None:
                    params[key] = check.identifier(row["parameters"][key], "tenant_id")
            out["parameters"] = params
    _lineage(row, out, owner)
    if row.get("metadata") is not None:
        check.require(isinstance(row["metadata"], dict), "metadata")
        meta = {}
        _lineage(row["metadata"], meta, owner)
        if not task:
            _gate(row["metadata"], meta)
            for key in ("tenant_id", "tenantId"):
                if row["metadata"].get(key) is not None:
                    meta[key] = check.identifier(row["metadata"][key], "tenant_id")
        if meta:
            out["metadata"] = meta
    return out


def _research(raw, export, tenant):
    # Resolve identity against the entire unfiltered list BEFORE removing any
    # tenants. Otherwise duplicate task IDs could silently acquire legacy runs.
    tasks, runs = raw["tasks"]["body"], raw["runs"]["body"]
    check.index_by(tasks, "task_id", "tasks", owner_ids=True)
    check.index_by(runs, "run_id", "runs", owner_ids=True)
    owners = {}
    excluded = 0
    for row in tasks:
        constraints = row.get("constraints", {})
        owner = check.tenant_stamp(row, constraints, row.get("metadata") or {})
        check.require(owner == (row.get("tenant_id") or constraints.get("tenant_id")), "task.tenant")
        owners[row.get("task_id", row.get("id"))] = owner
        if owner is None:
            excluded += 1
        elif owner == tenant:
            export["tasks"]["body"].append(_research_row(row, task=True, owner=owner))
    if "excluded_unscoped_count" in raw["tasks"]:
        check.require(
            check.number(raw["tasks"]["excluded_unscoped_count"], "tasks.excluded_unscoped_count") >= excluded,
            "tasks.excluded_unscoped_count",
        )
        excluded = raw["tasks"]["excluded_unscoped_count"]
    export["tasks"]["excluded_unscoped_count"] = excluded
    for row, owner in zip(runs, check.resolve_run_owners(runs, owners, tenant, excluded)):
        if owner == tenant:
            # A null stamp from dispatch_run is an unstamped historical run.
            # Never promote it to the stamped Alpha population.
            export["runs"]["body"].append(_research_row(row, task=False, owner=owner))


def _entry(row, tenant):
    check.require(set(ENTRY_FIELDS) <= row.keys() and "lane" not in row, "entries.fields")
    check.require(check.tenant_stamp(row) == tenant, "entries.tenant")
    check.identifier(row["strategy_id"], "entries.strategy_id")
    out = _pick(row, *(k for k in ENTRY_FIELDS if not k.endswith("_run_ids")))
    for key in ("experiment_run_ids", "authority_run_ids"):
        ids = row[key]
        if ids is not None:
            check.require(isinstance(ids, list), key)
            for rid in ids:
                check.identifier(rid, key)
        out[key] = ids
    _gate(row, out)
    return out


def _personas(records, tenant):
    from services.control_plane.bff.personas.fleet_classification import classify_persona_data_scope
    from services.control_plane.bff.strategies.routes.common import (
        STUB_TEST_PERSONA_PROBE, _persona_label, strategy_stub_reason,
    )

    for pid, row in check.index_by(records, "persona_id", "personas", owner_ids=True).items():
        check.require(check.tenant_stamp(row, row.get("metadata") or {}) == tenant and "release_probe" not in row,
                      "personas.owner")
        label = _persona_label(row)
        yield {"persona_id": pid, "data_scope": classify_persona_data_scope(row)[0],
               "release_probe": strategy_stub_reason({"title": label}, None) == STUB_TEST_PERSONA_PROBE}


class _OwnerCheck(check.Check):
    """Use DEV-3's capture, ID, run ordering and lineage validation without viewer reads."""

    def research(self, snapshot, tasks, grouped, personas):
        for tid, task in tasks.items():
            if task.get("task_type") != "collector_query_plan":
                check.hidden(task, grouped[tid], personas)

    def alpha(self, snapshot, runs):
        entries = self.read(snapshot["entries"], "entries", {})
        check.index_by(entries, "strategy_spec_id", "entries")


def build_export(raw, tenant):
    check.identifier(tenant, "tenant_id")
    check.require(isinstance(raw, dict) and {"tasks", "runs", "entries"} <= raw.keys() <= SOURCES.keys(),
                  "sources")
    export = {k: _capture(v, k, tenant) for k, v in raw.items()}
    _research(raw, export, tenant)
    export["entries"]["body"] = [_entry(row, tenant) for row in raw["entries"]["body"]]
    if "personas" in raw:
        export["personas"]["body"] = list(_personas(raw["personas"]["body"], tenant))
    validator = _OwnerCheck(tenant)
    validator.verify(dict(export, research_pages=[], details=[], alpha_pages=[]))
    now = datetime.now(timezone.utc)
    check.require(now - timedelta(seconds=300) <= validator.earliest <= validator.latest <= now, "window")
    return export


def _http_get(url, token, tenant):
    """One bounded GET with the Research read credential. Returns (status, headers, parsed JSON)."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, headers={
        "Accept": "application/json", "Authorization": "Bearer " + token, "X-Tenant-Id": tenant,
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - http(s) checked by caller
            data = response.read(MAX_CAPTURE_BYTES + 1)
            check.require(len(data) <= MAX_CAPTURE_BYTES, "capture_size")
            return response.status, response.headers, json.loads(
                data, object_pairs_hook=check.unique_object, parse_constant=check.invalid_constant)
    except urllib.error.HTTPError as exc:
        raise check.Invalid("owner_read_http_%d" % exc.code) from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise check.Invalid("owner_read_unavailable") from None


def _count_header(headers, header, name):
    target = header.lower()
    if callable(getattr(type(headers), "multi_items", None)):
        pairs = headers.multi_items()
    else:
        items = getattr(headers, "items", None)
        if not callable(items):
            raise check.Invalid("%s.%s_missing" % (name, target))
        pairs = items()
    matches = [value for key, value in pairs if isinstance(key, str) and key.lower() == target]
    if not matches:
        raise check.Invalid("%s.%s_missing" % (name, target))
    if len(matches) != 1:
        raise check.Invalid("%s.%s_duplicate" % (name, target))
    raw_value = matches[0]
    if not isinstance(raw_value, str) or not raw_value.isascii() or not raw_value.isdecimal():
        raise check.Invalid("%s.%s" % (name, target))
    try:
        value = int(raw_value)
    except ValueError:
        raise check.Invalid("%s.%s" % (name, target)) from None
    check.require(value >= 0, name + "." + target)
    return value


class _PersonaReadStore:
    """Only the two persona reads of the container's configured Persona owner.

    The BFF's composite read surface turns an owner failure into an empty list; this read must raise.
    """

    def __init__(self, owner):
        self._owner = owner

    def list_personas(self, **filters):
        return self._owner.list_personas(**filters)

    def get_persona(self, persona_id):
        return self._owner.get_persona(persona_id)


def served_persona_records(tenant):
    """The tenant's persona lineage directory from this same served image, with its independent count.

    This process never composes the BFF app, so the read store is built here from the container's own
    Persona configuration. Any failure is a named refusal, never an empty or partial directory.
    """
    check.identifier(tenant, "tenant_id")
    try:
        from types import SimpleNamespace

        from services.control_plane.bff.core.owner_reads import selected_tenant
        from services.control_plane.bff.persona_provisioning import (
            PostgresPersonaProvisioningStore, make_persona_provisioning_store,
        )
        from services.control_plane.bff.personas import service
        from services.control_plane.bff.ports import create_persona_registry_write_owner

        # A memory ledger belongs to the BFF process; from here it would only ever look empty.
        ledger = make_persona_provisioning_store(bootstrap=False)
        check.require(isinstance(ledger, PostgresPersonaProvisioningStore), "persona_directory_not_durable")
        # The directory resolves its ledger through the lazy service singleton. Only bind
        # an unused slot in this standalone process, exposing just the READ ONLY transaction.
        check.require(service._PERSONA_PROVISIONING_STORE is None, "persona_directory_already_initialized")
        scope = selected_tenant.set(tenant)
        try:
            service._PERSONA_PROVISIONING_STORE = SimpleNamespace(list_for_directory=ledger.list_for_directory)
            snapshot = service._get_persona_directory_snapshot(
                tenant, read_store=_PersonaReadStore(create_persona_registry_write_owner()))
        finally:
            service._PERSONA_PROVISIONING_STORE = None
            selected_tenant.reset(scope)
    except check.Invalid:
        raise
    except Exception as exc:  # owner HTTP, ledger and configuration errors share no base class
        raise check.Invalid("persona_directory_unavailable." + type(exc).__name__) from None
    return list(snapshot.records_by_id.values()), snapshot.total


def collect_reads(base_url, token, tenant, fetch=_http_get, now=None, personas=None):
    """Read the three Research owner sources as ``tenant`` and return the capture ``build_export`` reduces.

    Uses only the Research service's own tenant-scoped read credential. A missing or disagreeing server
    total is a failure, never an empty or partial success.
    """
    check.identifier(tenant, "tenant_id")
    check.require(isinstance(base_url, str) and re.fullmatch(r"https?://[^\s/?#]+(?::\d+)?", base_url.rstrip("/")),
                  "research_url")
    check.require(isinstance(token, str) and token and token == token.strip(), "research_token")
    base = base_url.rstrip("/")
    reads = {}
    for name in ("tasks", "runs", "entries"):
        status, headers, body = fetch(base + SOURCES[name], token, tenant)
        captured_at = (now() if now else datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        check.require(status == 200, name + ".http_status")
        rows = check.rows(body, name)
        scoped = _count_header(headers, "X-Total-Count", name)
        check.require(scoped == len(rows), name + ".total_header")
        capture = {"source": SOURCES[name], "tenant_id": tenant, "captured_at": captured_at,
                   "http_status": status, "request": {}, "total": len(rows), "body": rows}
        if name in ("tasks", "runs"):
            # The tenant count and the pre-filter source count are separate headers; neither is inferred
            # from the other. The source count is carried so build_export can bound it.
            capture["export_total"] = scoped
            capture["source_total"] = _count_header(headers, "X-Export-Total-Count", name)
            check.require(capture["source_total"] >= scoped, name + ".source_total")
        if name == "tasks":
            capture["excluded_unscoped_count"] = _count_header(headers, "X-Excluded-Unscoped-Count", name)
            check.require(capture["excluded_unscoped_count"] <= capture["source_total"] - scoped,
                          "tasks.excluded_unscoped_count")
        reads[name] = capture
    if personas is not None:
        # Same tenant, same image version and the same capture window as the three HTTP reads.
        records, total = personas(tenant)
        check.require(isinstance(records, list) and total == len(records), "personas.total")
        reads["personas"] = {
            "source": SOURCES["personas"], "tenant_id": tenant,
            "captured_at": (now() if now else datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "http_status": 200, "request": {}, "total": total, "body": records}
    return reads


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--authorized", action="store_true", required=True,
                        help="confirm authorization for these previously captured owner reads")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--collect-url", metavar="RESEARCH_URL",
                        help="read the owner sources from the Research service; the read-only token is the "
                             "first stdin line (never an argument or environment value)")
    parser.add_argument("--served-pair", nargs=2, metavar=("BACKEND", "FRONTEND"),
                        help="require the deployed image revision and a pair-bound authorized capture")
    args = parser.parse_args()
    try:
        if args.collect_url:
            check.require(args.served_pair is not None, "collect_requires_served_pair")
            backend, frontend = args.served_pair
            check.require(all(re.fullmatch("[0-9a-f]{40}", sha) for sha in args.served_pair)
                          and os.environ.get("GIT_SHA") == backend, "image_revision")
            raw = collect_reads(args.collect_url, sys.stdin.readline().rstrip("\r\n"), args.tenant_id,
                                personas=served_persona_records)
        elif args.served_pair:
            backend, frontend = args.served_pair
            check.require(all(re.fullmatch("[0-9a-f]{40}", sha) for sha in args.served_pair)
                          and os.environ.get("GIT_SHA") == backend, "image_revision")
            data = sys.stdin.buffer.read(MAX_CAPTURE_BYTES + 1)
            check.require(len(data) <= MAX_CAPTURE_BYTES, "capture_size")
            envelope = json.loads(data, object_pairs_hook=check.unique_object, parse_constant=check.invalid_constant)
            check.require(isinstance(envelope, dict)
                          and set(envelope) == {"backend_sha", "frontend_sha", "tenant_id", "reads"}
                          and envelope["backend_sha"] == backend and envelope["frontend_sha"] == frontend
                          and envelope["tenant_id"] == args.tenant_id, "capture_binding")
            raw = envelope["reads"]
        else:
            raw = json.load(sys.stdin, object_pairs_hook=check.unique_object, parse_constant=check.invalid_constant)
        export = build_export(raw, args.tenant_id)
        line = json.dumps(export, separators=(",", ":"), allow_nan=False)
        check.require(len(line) + 1 <= MAX_EXPORT_BYTES, "export_size")
    except check.Invalid as exc:
        print(f"invalid owner capture: {exc}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError, OSError):
        print("missing or malformed owner field", file=sys.stderr)
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
