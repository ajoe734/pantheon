#!/usr/bin/env python3
"""Replay actual, read-only source-ingest journals without constructing stores.

Run in the served source-ingest image with --network none and read-only mounts.
No provider call, ingestion, store lock, runtime constructor or file write occurs.
Exit 0: pinned baseline stale / served implementation fresh. Exit 77: the
retained snapshot lacks the historical incident. Exit 1: verdict mismatch.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path

from services.source_ingestion import runtime as runtime_module
from services.source_ingestion.configured import ConnectorScheduleConfig
from services.source_ingestion.connectors.base import IngestRun
from services.source_ingestion.pipeline import _parse_utc_datetime
from services.source_ingestion.scheduler import IngestReceipt, SourceWatermark

CONNECTOR = "collector-tw-twse-price-history"
INCIDENT_RUN = "ingest-3ec22b9a1f2f"
INCIDENT_RUN_LABEL = "status-recollect-2025-12-02"
BASELINE_COMMIT = "61046bd01bead95fa84aff1bfc37f2f676f61e84"
BASELINE_SHA256 = "0229e1bbe6b5454e0421cc4d0987623cab37480c438be1a5fdcfc246b72e81f3"
METHOD = "_connector_freshness_summary_from_snapshot"


def _watermark_run_label(watermark):
    """Return the collector bundle run label after the final '#', or None if absent."""
    if not isinstance(watermark, str):
        return None
    _, sep, label = watermark.rpartition("#")
    if not sep:
        return None
    return label


def read_snapshot(root, now):
    """Stream each journal once; replay last row per identity at/before now.

    Only the target connector is retained. File hashes identify the immutable
    snapshot. No store constructors: their lock files would violate read-only.
    """
    runs, receipts = {}, {}
    watermark = schedule = metadata = None
    hashes = {}
    for name in ("ingest_schedule.jsonl", "connector_config.jsonl", "connector_schedule.jsonl"):
        path = root / name
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for line_no, line in enumerate(stream, 1):
                digest.update(line)
                if not line.strip():
                    continue
                if not line.endswith(b"\n"):
                    raise ValueError(f"Incomplete snapshot tail: {name}:{line_no}")
                row = json.loads(line)
                payload = row["payload"]
                kind = row["record_type"]
                cid = (payload.get("connector") or {}).get("connector_id") if kind == "connector_config" else payload.get("connector_id")
                if cid != CONNECTOR:
                    continue
                if kind in {"ingest_run", "ingest_receipt"}:
                    at = _parse_utc_datetime(payload.get("finished_at") or payload.get("started_at"))
                    if at is None or at > now:
                        continue
                    if kind == "ingest_run":
                        runs[payload["ingest_run_id"]] = IngestRun.from_dict(payload)
                    else:
                        # Evidence bodies are irrelevant; don't retain full-market snapshots.
                        slim = {**payload, "evidence_refs": {}, "storage_refs": {}}
                        receipts[payload["ingest_run_id"]] = IngestReceipt.from_dict(slim)
                elif kind == "source_watermark":
                    at = _parse_utc_datetime(payload.get("updated_at"))
                    if at is not None and at <= now:
                        watermark = SourceWatermark.from_dict(payload)
                elif kind == "connector_config":
                    metadata = dict(payload["connector"].get("metadata") or {})
                elif kind == "connector_schedule":
                    schedule = ConnectorScheduleConfig.from_dict(payload)
        hashes[name] = digest.hexdigest()
    return dict(runs=list(runs.values()), receipts=list(receipts.values()),
                watermark=watermark, schedule=schedule, connector_metadata=metadata), hashes


def baseline_method(path):
    """Execute only the pinned original method, using unchanged service helpers."""
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != BASELINE_SHA256:
        raise ValueError("Baseline runtime.py is not the pinned origin/dev file")
    tree = ast.parse(source)
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "SourceIngestionRuntime")
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == METHOD)
    namespace = dict(vars(runtime_module))
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[METHOD]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", type=Path, required=True)
    parser.add_argument("--baseline-runtime", type=Path, required=True)
    parser.add_argument("--default-stale-threshold-seconds", type=int, default=86400)
    parser.add_argument("--future-tolerance-seconds", type=int, default=300)
    args = parser.parse_args()
    now = _parse_utc_datetime("2026-12-02T16:10:00Z")
    baseline = baseline_method(args.baseline_runtime)
    inputs, hashes = read_snapshot(args.snapshot_dir, now)
    incident = next((r for r in inputs["receipts"] if r.ingest_run_id == INCIDENT_RUN), None)
    if (incident is None or incident.status != "completed"
            or _watermark_run_label(incident.watermark) != INCIDENT_RUN_LABEL
            or inputs["connector_metadata"] is None or inputs["schedule"] is None):
        print(json.dumps({"verdict": "unavailable", "exit_code": 77, "snapshot_sha256": hashes,
                          "reason": "Retained snapshot lacks incident receipt/config/schedule; use the incident snapshot, do not trigger a backfill."}))
        return 77
    runtime = runtime_module.SourceIngestionRuntime.__new__(runtime_module.SourceIngestionRuntime)
    runtime.DEFAULT_STALE_THRESHOLD_SECONDS = max(1, args.default_stale_threshold_seconds)
    runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = max(0, args.future_tolerance_seconds)
    kwargs = dict(inputs, now=now)
    before = baseline(runtime, CONNECTOR, **kwargs)
    after = getattr(runtime, METHOD)(CONNECTOR, **kwargs)
    keys = ("status", "stale", "source_timestamp", "source_timestamp_status", "age_seconds",
            "last_success_at", "latest_run", "stale_threshold_seconds")
    changed = {key for key in before if before[key] != after[key]}
    allowed = {"status", "stale", "source_timestamp", "source_timestamp_status", "age_seconds"}
    passed = (before["stale"] is True and before["status"] == "stale"
              and after["stale"] is False and after["status"] == "fresh"
              and _parse_utc_datetime(after["source_timestamp"]).date() == now.date()
              and changed <= allowed)
    print(json.dumps({
        "verdict": "passed" if passed else "failed", "connector_id": CONNECTOR,
        "now": now.isoformat(), "baseline_commit": BASELINE_COMMIT,
        "baseline_runtime_sha256": BASELINE_SHA256,
        "served_runtime_sha256": hashlib.sha256(Path(runtime_module.__file__).read_bytes()).hexdigest(),
        "snapshot_sha256": hashes, "receipt_count": len(inputs["receipts"]),
        "changed_fields": sorted(changed),
        "before": {key: before[key] for key in keys}, "after": {key: after[key] for key in keys},
        "read_only": True, "network_required": False,
    }, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
