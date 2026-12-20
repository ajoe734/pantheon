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
    check.require(isinstance(raw, dict) and set(raw) == fields and raw["source"] == SOURCES[name]
                  and raw["tenant_id"] == tenant and raw["request"] == {}, name + ".source")
    body = check.rows(raw["body"], name)
    check.require(check.number(raw["total"], name) == len(body), name + ".total")
    total = check.number(raw["export_total"], name) if unscoped else raw["total"]
    check.require(total > 0, name + ".empty")
    return {k: raw[k] for k in ("tenant_id", "captured_at", "http_status", "request")} | {
        "total": total, "body": [],
    }


def _pick(row, *fields):
    check.require(isinstance(row, dict), "record")
    result = {k: row[k] for k in fields if k in row}
    check.require(all(v is None or isinstance(v, str) for v in result.values()), "scalar_field")
    return result


def _stamp(*records):
    check.require(all(isinstance(row, dict) for row in records), "tenant_record")
    stamps = {check.identifier(row[key], "tenant_id") for row in records
              for key in ("tenant_id", "tenantId") if row.get(key) is not None}
    check.require(len(stamps) <= 1, "conflicting_tenant")
    return next(iter(stamps), None)


def _gate(row, out):
    if "replication_gate" in row:
        gate = row["replication_gate"]
        out["replication_gate"] = None if gate is None else {"passed": check.gate_passed(row)}


def _lineage(row, out):
    if "dataset_lineage" not in row:
        return
    lineage = row["dataset_lineage"]
    if lineage is None:
        out["dataset_lineage"] = None
        return
    check.require(isinstance(lineage, dict), "dataset_lineage")
    reduced = _pick(lineage, "persona_id")
    if "persona_ids" in lineage:
        reduced["persona_ids"] = lineage["persona_ids"]
    check.lineage_ids({"dataset_lineage": reduced}, {})
    out["dataset_lineage"] = reduced


def _research_row(row, *, task):
    check.require(not {"is_non_real", "latest_run", "run_count"} & row.keys(), "viewer_projection")
    out = _pick(row, "id", "task_id", "status", "created_at", "data_scope")
    if row.get("tenant_id") is not None:
        out["tenant_id"] = row["tenant_id"]
    if task:
        out.update(_pick(row, "task_type"))
        check.require("constraints" in row, "tasks.constraints")
        out["constraints"] = _pick(row["constraints"], "data_scope")
        if row["constraints"].get("tenant_id") is not None:
            out["constraints"]["tenant_id"] = row["constraints"]["tenant_id"]
        if "title" in row:
            marker = "ACCEPTANCE TEST"
            title = _pick(row, "title")["title"] or ""
            out["title"] = marker if title.strip().upper().startswith(marker) else None
    else:
        out.update(_pick(row, "run_id", "adapter", "dispatch_mode", "requested_mode", "updated_at"))
        if "parameters" in row:
            out["parameters"] = _pick(row["parameters"], "data_scope")
    _lineage(row, out)
    if row.get("metadata") is not None:
        check.require(isinstance(row["metadata"], dict), "metadata")
        meta = {}
        _lineage(row["metadata"], meta)
        if not task:
            _gate(row["metadata"], meta)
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
        owner = _stamp(row, constraints, row.get("metadata") or {})
        check.require(owner == (row.get("tenant_id") or constraints.get("tenant_id")), "task.tenant")
        owners[row.get("task_id", row.get("id"))] = owner
        if owner is None:
            excluded += 1
        elif owner == tenant:
            export["tasks"]["body"].append(_research_row(row, task=True))
    export["tasks"]["excluded_unscoped_count"] = excluded
    for row in runs:
        tid = check.identifier(row["task_id"], "run.task_id")
        owner = owners.get(tid)
        stamp = _stamp(row, row.get("parameters") or {}, row.get("metadata") or {})
        check.require(owner and stamp in (None, owner), "run.ownership")
        if owner == tenant:
            # A null stamp from dispatch_run is an unstamped historical run.
            # Never promote it to the stamped Alpha population.
            export["runs"]["body"].append(_research_row(row, task=False))


def _entry(row, tenant):
    check.require(set(ENTRY_FIELDS) <= row.keys() and "lane" not in row, "entries.fields")
    check.require(_stamp(row) == tenant, "entries.tenant")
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
        check.require(_stamp(row, row.get("metadata") or {}) == tenant and "release_probe" not in row,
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


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--authorized", action="store_true", required=True,
                        help="confirm authorization for these previously captured owner reads")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--served-pair", nargs=2, metavar=("BACKEND", "FRONTEND"),
                        help="require the deployed image revision and a pair-bound authorized capture")
    args = parser.parse_args()
    try:
        if args.served_pair:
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
